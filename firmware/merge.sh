#!/usr/bin/env bash
# Builds the firmware and the single-file image used by the browser installer.
# Usage: FW_VERSION=2.0.5 ./merge.sh <output dir>
set -euo pipefail
OUT="${1:?output dir}"
cd "$(dirname "$0")"
pio run
B=.pio/build/node
BOOT_APP0="$HOME/.platformio/packages/framework-arduinoespressif32/tools/partitions/boot_app0.bin"
mkdir -p "$OUT"
pio pkg exec -p tool-esptoolpy -- esptool.py --chip esp32s3 merge_bin -o "$OUT/wren-node-full.bin" \
  --flash_mode dio --flash_size 16MB \
  0x0 "$B/bootloader.bin" 0x8000 "$B/partitions.bin" 0xe000 "$BOOT_APP0" 0x10000 "$B/firmware.bin"
cp "$B/firmware.bin" "$OUT/node.bin"
printf '%s' "${FW_VERSION:-dev}" > "$OUT/version.txt"
