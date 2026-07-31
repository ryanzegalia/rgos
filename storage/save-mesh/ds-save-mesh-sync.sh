#!/bin/sh
# ds-save-mesh-sync.sh - bridge ROCKNIX DraStic's flat next-to-ROM .dsv saves
# into the Syncthing-watched mesh dir (advanced_drastic/saves), bidirectionally.
#
# WHY: ROCKNIX DraStic writes SRAM as <rom>.dsv next to the ROM in /storage/roms/nds/.
# Syncthing only watches /storage/roms/savestates/. So DS saves never reach the mesh
# unless bridged. The Brick uses advanced_drastic/saves/ natively; we mirror into that
# so the layout matches across the mesh. Newest-wins both directions (rsync --update).
#
# Triggered by ds-save-mesh-sync.path (on roms/nds change, i.e. DraStic exit) and at boot.

ROM_NDS="/storage/roms/nds"
MESH="/storage/roms/savestates/nds/advanced_drastic/saves"
LOG="/storage/.config/system/logs/ds-save-mesh-sync.log"

mkdir -p "$MESH" "$(dirname "$LOG")"

ts() { date '+%Y-%m-%d %H:%M:%S'; }

# Only .dsv (DraStic SRAM). NOT .nds (ROMs) - never sync those into the mesh.
# --update = skip files that are newer on the receiver (newest-wins).
# Push device -> mesh, then pull mesh -> device. A file newer on one side wins
# in its push pass and is skipped by --update in the reverse pass.

# device -> mesh
rsync -a --update --include='*.dsv' --exclude='*' "$ROM_NDS"/ "$MESH"/ 2>>"$LOG"
# mesh -> device
rsync -a --update --include='*.dsv' --exclude='*' "$MESH"/ "$ROM_NDS"/ 2>>"$LOG"

echo "$(ts) synced ($(ls "$MESH"/*.dsv 2>/dev/null | wc -l) .dsv in mesh)" >> "$LOG"

# Keep log from growing unbounded
tail -n 200 "$LOG" > "$LOG.tmp" 2>/dev/null && mv "$LOG.tmp" "$LOG" 2>/dev/null
