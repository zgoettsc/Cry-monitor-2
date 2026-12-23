#!/usr/bin/env bash
# Installs or updates the Wren hub on a Raspberry Pi (Raspberry Pi OS, 64-bit).
# Run by the first-boot service on a freshly imaged card, and by wren-update.
# Safe to run again at any time.
set -euo pipefail

REPO="${WREN_REPO:-$(cat /etc/wren/repo 2>/dev/null || echo zgoettsc/Cry-monitor-2)}"
REF="${WREN_REF:-main}"
APP=/opt/wren
DATA=/var/lib/crymonitor
TOKEN_FILE=/etc/wren/github_token      # only needed while the repo is private

if [ "$(id -u)" -ne 0 ]; then echo "Run as root"; exit 1; fi

# When the app starts an update, this script begins life inside the hub's own
# service group. Restarting the hub at the end would then kill the update (and
# any second update still in progress) halfway through. So move out first.
if [ -z "${WREN_DETACHED:-}" ] && grep -q "wren-hub" /proc/self/cgroup 2>/dev/null \
   && command -v systemd-run >/dev/null; then
  exec systemd-run --quiet --collect --unit "wren-update-$(date +%s)" \
       --setenv=WREN_DETACHED=1 /bin/bash /usr/local/bin/wren-update
fi

# One update at a time.
exec 9>/run/wren-update.lock
if ! flock -n 9; then echo "An update is already running."; exit 0; fi

export DEBIAN_FRONTEND=noninteractive
apt-get -o DPkg::Lock::Timeout=600 update -y
apt-get -o DPkg::Lock::Timeout=600 install -y python3-venv python3-pip libsndfile1 curl ca-certificates

id wren >/dev/null 2>&1 || useradd --system --home "$DATA" --shell /usr/sbin/nologin wren
# Lets the hub read its own log and the Pi's power flags for the app's diagnostics report.
for g in systemd-journal video; do getent group "$g" >/dev/null && usermod -aG "$g" wren || true; done
mkdir -p "$APP" "$DATA" /etc/wren

# Keep the system log across restarts and power cuts (Raspberry Pi OS keeps it
# in memory by default), so the cause of a crash is still there afterwards.
mkdir -p /etc/systemd/journald.conf.d /var/log/journal
if [ ! -f /etc/systemd/journald.conf.d/50-wren.conf ]; then
  printf '[Journal]\nStorage=persistent\nSystemMaxUse=100M\n' > /etc/systemd/journald.conf.d/50-wren.conf
  systemctl restart systemd-journald || true
fi
journalctl --flush >/dev/null 2>&1 || true
chown -R wren:wren "$DATA"

# ---- fetch the code ----
AUTH=()
if [ -s "$TOKEN_FILE" ]; then AUTH=(-H "Authorization: Bearer $(cat "$TOKEN_FILE")"); fi
TMP="$(mktemp -d)"
mkdir -p "$TMP/src"
if curl -fsSL "${AUTH[@]}" "https://api.github.com/repos/$REPO/tarball/$REF" -o "$TMP/src.tgz"; then
  tar -xzf "$TMP/src.tgz" -C "$TMP/src" --strip-components=1
elif [ -d "${WREN_SRC:-/opt/wren/src}/hub" ]; then
  # First boot of the ready-made card image: use the copy baked into it.
  cp -r "${WREN_SRC:-/opt/wren/src}/." "$TMP/src/"
else
  echo "Could not download the hub software and no local copy exists."; exit 1
fi

# ---- python environment ----
# Install from the fresh download first and only then replace the copy on disk,
# so a failed or interrupted update leaves the working hub in place.
[ -x "$APP/venv/bin/pip" ] || { rm -rf "$APP/venv"; python3 -m venv "$APP/venv"; }
"$APP/venv/bin/pip" install --upgrade pip || true
"$APP/venv/bin/pip" install "$TMP/src/hub"
CRYMON_DATA_DIR="$DATA" "$APP/venv/bin/python" -c "import crymonitor.main"      # refuse to restart into a broken install
rm -rf "$APP/hub.new"
cp -r "$TMP/src/hub" "$APP/hub.new"
rm -rf "$APP/hub"
mv "$APP/hub.new" "$APP/hub"
"$APP/venv/bin/pip" install "ai-edge-litert>=1.0" || echo "Sound-model runtime not available for this Python; events will be logged without a class until it is."
sudo -u wren CRYMON_DATA_DIR="$DATA" "$APP/venv/bin/wren-fetch-model" || echo "Model download failed; will retry on next update"

# ---- firmware for the monitors (served to them for over-the-air updates) ----
mkdir -p "$DATA/firmware"
if curl -fsSL "${AUTH[@]}" -H "Accept: application/vnd.github+json" \
     "https://api.github.com/repos/$REPO/releases/tags/firmware-latest" -o "$TMP/rel.json"; then
  python3 - "$TMP/rel.json" > "$TMP/assets.txt" <<'PY'
import json, sys
for a in json.load(open(sys.argv[1])).get("assets", []):
    if a["name"] in ("node.bin", "version.txt"):
        print(a["name"], a["url"])
PY
  while read -r name url; do
    curl -fsSL "${AUTH[@]}" -H "Accept: application/octet-stream" "$url" -o "$DATA/firmware/$name" || true
  done < "$TMP/assets.txt"
fi
chown -R wren:wren "$DATA"

# ---- helper commands the app can trigger (no terminal needed later) ----
install -m 0755 "$TMP/src/hub/deploy/install.sh" /usr/local/bin/wren-update
cat > /usr/local/bin/wren-remote <<'SH'
#!/usr/bin/env bash
# wren-remote : turn on away-from-home access. The Cloudflare tunnel token is
# read from standard input so it never appears in a command line or a log.
set -euo pipefail
TOKEN="${1:-}"
if [ -z "$TOKEN" ]; then read -r TOKEN; fi
[ -n "$TOKEN" ] || { echo "No tunnel token given" >&2; exit 2; }
if ! command -v cloudflared >/dev/null; then
  curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$(dpkg --print-architecture).deb" -o /tmp/cloudflared.deb
  dpkg -i /tmp/cloudflared.deb
fi
cloudflared service uninstall >/dev/null 2>&1 || true
cloudflared service install "$TOKEN" >/dev/null 2>&1
SH
chmod 0755 /usr/local/bin/wren-remote
cat > /etc/sudoers.d/wren <<'SU'
wren ALL=(root) NOPASSWD: /usr/local/bin/wren-update, /usr/local/bin/wren-remote
SU
chmod 0440 /etc/sudoers.d/wren

# ---- network: a cabled hub with WiFi also up ----
# With both on the same home network, Linux by default answers "who has this
# address?" on either one, so a monitor can end up sending a room's audio to
# the hub's WiFi side even when it was given the cabled address. Answer only on
# the interface that owns the address.
cat > /etc/sysctl.d/90-wren.conf <<'SYS'
net.ipv4.conf.all.arp_ignore = 1
net.ipv4.conf.all.arp_announce = 2
SYS
sysctl -q -p /etc/sysctl.d/90-wren.conf || true

# ---- service ----
cat > /etc/systemd/system/wren-hub.service <<UNIT
[Unit]
Description=Wren hub
After=network-online.target
Wants=network-online.target

[Service]
User=wren
Environment=CRYMON_DATA_DIR=$DATA
ExecStart=$APP/venv/bin/wren-hub
Restart=always
RestartSec=3
TimeoutStopSec=10

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable wren-hub
systemctl restart wren-hub
rm -rf "$TMP"
echo "Wren hub installed."
