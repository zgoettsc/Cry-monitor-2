#!/usr/bin/env bash
# Builds the ready-made hub card image: official Raspberry Pi OS Lite (64-bit)
# plus a first-boot service that installs the hub. Also writes the small JSON
# file that makes it show up in Raspberry Pi Imager with WiFi setup.
#
# Usage: build.sh <repo owner/name> <output dir> <public base URL for assets>
# Needs root (loop mount). Run by .github/workflows/hub-image.yml.
set -euo pipefail
REPO="$1"; OUT="$2"; BASE_URL="$3"
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
WORK="$(mktemp -d)"
mkdir -p "$OUT"

curl -fsSL https://downloads.raspberrypi.com/os_list_imagingutility_v4.json -o "$WORK/official.json"
python3 - "$WORK/official.json" > "$WORK/base.env" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
def walk(items):
    for it in items:
        if "subitems" in it:
            yield from walk(it["subitems"])
        else:
            yield it
picks = [i for i in walk(data["os_list"])
         if "lite" in i.get("name", "").lower() and "64-bit" in i.get("name", "")
         and "raspberry pi os" in i.get("name", "").lower() and "legacy" not in i.get("name", "").lower()]
if not picks:
    sys.exit("Could not find Raspberry Pi OS Lite (64-bit) in the official list")
p = picks[0]
json.dump(p, open(sys.argv[1] + ".base", "w"))
print(f'BASE_URL_IMG="{p["url"]}"')
print(f'BASE_SHA="{p.get("image_download_sha256", "")}"')
print(f'BASE_NAME="{p["name"]}"')
PY
. "$WORK/base.env"
echo "Base image: $BASE_NAME"

curl -fL "$BASE_URL_IMG" -o "$WORK/base.img.xz"
if [ -n "$BASE_SHA" ]; then echo "$BASE_SHA  $WORK/base.img.xz" | sha256sum -c -; fi
xz -d -T0 "$WORK/base.img.xz"
IMG="$WORK/base.img"

LOOP="$(losetup --find --show --partscan "$IMG")"
trap 'umount "$WORK/mnt" 2>/dev/null || true; losetup -d "$LOOP" 2>/dev/null || true' EXIT
mkdir -p "$WORK/mnt"
mount "${LOOP}p2" "$WORK/mnt"
M="$WORK/mnt"

mkdir -p "$M/opt/wren/src" "$M/etc/wren" "$M/usr/local/sbin"
cp -r "$ROOT/hub" "$M/opt/wren/src/hub"
rm -rf "$M/opt/wren/src/hub/tests" "$M/opt/wren/src/hub/.pytest_cache"
find "$M/opt/wren/src" -name __pycache__ -prune -exec rm -rf {} +
printf '%s\n' "$REPO" > "$M/etc/wren/repo"
install -m 0755 "$HERE/wren-firstboot" "$M/usr/local/sbin/wren-firstboot"
install -m 0644 "$HERE/wren-firstboot.service" "$M/etc/systemd/system/wren-firstboot.service"
mkdir -p "$M/etc/systemd/system/multi-user.target.wants"
ln -sf /etc/systemd/system/wren-firstboot.service "$M/etc/systemd/system/multi-user.target.wants/wren-firstboot.service"

echo "--- files added ---"
ls -la "$M/opt/wren/src/hub" "$M/etc/systemd/system/multi-user.target.wants/wren-firstboot.service" "$M/usr/local/sbin/wren-firstboot"
test -x "$M/usr/bin/cloud-init" && echo "cloud-init present" || echo "WARNING: cloud-init not found in base image"
sync
umount "$M"
losetup -d "$LOOP"
trap - EXIT

EXTRACT_SIZE="$(stat -c %s "$IMG")"
EXTRACT_SHA="$(sha256sum "$IMG" | cut -d' ' -f1)"
mv "$IMG" "$OUT/wren-hub.img"
xz -T0 -6 "$OUT/wren-hub.img"
DL_SIZE="$(stat -c %s "$OUT/wren-hub.img.xz")"
DL_SHA="$(sha256sum "$OUT/wren-hub.img.xz" | cut -d' ' -f1)"

python3 - "$WORK/official.json" "$OUT/wren-imager.json" "$BASE_URL/wren-hub.img.xz" \
  "$EXTRACT_SIZE" "$EXTRACT_SHA" "$DL_SIZE" "$DL_SHA" <<'PY'
import datetime, json, sys
official, out, url, esize, esha, dsize, dsha = sys.argv[1:]
data = json.load(open(official))
base = json.load(open(official + ".base"))
entry = dict(base)   # keeps init_format, devices, capabilities exactly as the official image declares them
entry.update({
    "name": "Wren hub",
    "description": "Raspberry Pi OS Lite (64-bit) that installs the Wren hub by itself on first boot",
    "url": url,
    "extract_size": int(esize), "extract_sha256": esha,
    "image_download_size": int(dsize), "image_download_sha256": dsha,
    "release_date": datetime.date.today().isoformat(),
})
entry.pop("subitems", None)
json.dump({"imager": data.get("imager", {}), "os_list": [entry]}, open(out, "w"), indent=2)
print(json.dumps({k: entry[k] for k in ("name", "init_format", "devices") if k in entry}))
PY
ls -la "$OUT"
