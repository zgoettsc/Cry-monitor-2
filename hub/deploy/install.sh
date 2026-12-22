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

export DEBIAN_FRONTEND=noninteractive
apt-get -o DPkg::Lock::Timeout=600 update -y
apt-get -o DPkg::Lock::Timeout=600 install -y python3-venv python3-pip libsndfile1 curl ca-certificates

id wren >/dev/null 2>&1 || useradd --system --home "$DATA" --shell /usr/sbin/nologin wren
# Lets the hub read its own log and the Pi's power flags for the app's diagnostics report.
for g in systemd-journal video; do getent group "$g" >/dev/null && usermod -aG "$g" wren || true; done
mkdir -p "$APP" "$DATA" /etc/wren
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
rm -rf "$APP/hub"
cp -r "$TMP/src/hub" "$APP/hub"

# ---- python environment ----
[ -d "$APP/venv" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install --upgrade pip
"$APP/venv/bin/pip" install "$APP/hub"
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
# wren-remote <cloudflare tunnel token> : turn on away-from-home access.
set -euo pipefail
if ! command -v cloudflared >/dev/null; then
  curl -fsSL "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$(dpkg --print-architecture).deb" -o /tmp/cloudflared.deb
  dpkg -i /tmp/cloudflared.deb
fi
cloudflared service uninstall >/dev/null 2>&1 || true
cloudflared service install "$1"
SH
chmod 0755 /usr/local/bin/wren-remote
cat > /etc/sudoers.d/wren <<'SU'
wren ALL=(root) NOPASSWD: /usr/local/bin/wren-update, /usr/local/bin/wren-remote
SU
chmod 0440 /etc/sudoers.d/wren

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

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable wren-hub
systemctl restart wren-hub
rm -rf "$TMP"
echo "Wren hub installed."
