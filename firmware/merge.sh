#!/usr/bin/env bash
# Builds the firmware and the single-file image used by the browser installer.
# Usage: FW_VERSION=2.0.5 ./merge.sh <output dir>
# Makes: node.bin (over-the-air update), wren-node-full.bin (16 MB boards),
# wren-node-full-8mb.bin (8 MB boards, and fine on 16 MB ones too).
set -euo pipefail
OUT="${1:?output dir}"
cd "$(dirname "$0")"
pio run -e node -e node8
B=.pio/build/node
B8=.pio/build/node8
BOOT_APP0="$HOME/.platformio/packages/framework-arduinoespressif32/tools/partitions/boot_app0.bin"
mkdir -p "$OUT"
# Installer image for 16 MB boards (the first two monitors).
pio pkg exec -p tool-esptoolpy -- esptool.py --chip esp32s3 merge_bin -o "$OUT/wren-node-full.bin" \
  --flash_mode dio --flash_size 16MB \
  0x0 "$B/bootloader.bin" 0x8000 "$B/partitions.bin" 0xe000 "$BOOT_APP0" 0x10000 "$B/firmware.bin"
# Installer image that fits 8 MB boards (XIAO ESP32S3). It also works on 16 MB
# boards, which then use only their first 8 MB. Same program as above.
pio pkg exec -p tool-esptoolpy -- esptool.py --chip esp32s3 merge_bin -o "$OUT/wren-node-full-8mb.bin" \
  --flash_mode dio --flash_size 8MB \
  0x0 "$B8/bootloader.bin" 0x8000 "$B8/partitions.bin" 0xe000 "$BOOT_APP0" 0x10000 "$B/firmware.bin"
# The program must fit one update slot of the 8 MB layout (0x330000 bytes).
SIZE=$(stat -c %s "$B/firmware.bin")
[ "$SIZE" -lt $((0x330000)) ] || { echo "firmware.bin ($SIZE bytes) no longer fits an 8 MB board's update slot" >&2; exit 1; }
cp "$B/firmware.bin" "$OUT/node.bin"
printf '%s' "${FW_VERSION:-dev}" > "$OUT/version.txt"
