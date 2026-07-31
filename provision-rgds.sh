#!/bin/sh
# provision-rgds.sh -- lay the RGOS /storage drop-ins onto a device and wire them in.
#
# Runs ON the RG DS, after the repo's files are present (deploy.sh syncs them to
# /storage/rgos-src and calls this). Idempotent: safe to re-run.
#
# This is the on-device "lay files + read config" step. A dev deploy feeds it today;
# a first-boot onboarding wizard (or a flasher that pre-seeds the card) will feed the
# same step later -- both just drop a config file and run this. See docs/distribution.md.
#
# What it does:
#   1. copies storage/* into the live /storage locations
#   2. installs the autostart overrides + systemd units and enables the units
#   3. runs the self-healing input_sense patcher once
#   4. fills config placeholders (mediamtx LAN IP) from local.config or autodetect
#   5. seeds per-user files (profile.json) from their .example if missing
set -eu

SRC="${RGOS_SRC:-$(cd "$(dirname "$0")" && pwd)}"   # repo root (this script's dir)
CFG=/storage/.config

# optional gitignored overrides (RGDS_LAN_IP, etc.)
[ -f "$SRC/local.config" ] && . "$SRC/local.config"
LAN_IP="${RGDS_LAN_IP:-$(ip route get 1.1.1.1 2>/dev/null | awk '{print $7; exit}')}"

echo "[provision] source : $SRC"
echo "[provision] LAN IP : ${LAN_IP:-<unknown>}"

copy_dir () { # $1 = path under repo, $2 = dest
  [ -d "$SRC/$1" ] || return 0
  mkdir -p "$2"; cp -a "$SRC/$1/." "$2/"
  echo "[provision] laid $1 -> $2"
}

# --- 1. frontend + drop-ins ------------------------------------------------
copy_dir storage/lowerdeck      /storage/lowerdeck
copy_dir storage/lowerdeck-menu /storage/lowerdeck-menu
copy_dir storage/bootanim       /storage/bootanim
copy_dir storage/stream         /storage/stream

# --- 2. autostart overrides + systemd units --------------------------------
mkdir -p "$CFG/autostart" "$CFG/system.d"
cp -a "$SRC/storage/autostart/." "$CFG/autostart/" 2>/dev/null || true
chmod +x "$CFG"/autostart/*.sh 2>/dev/null || true
cp -a "$SRC/image/systemd/." "$CFG/system.d/" 2>/dev/null || true
cp -a "$SRC"/storage/lowerdeck/*.service "$CFG/system.d/" 2>/dev/null || true
cp -a "$SRC"/storage/save-mesh/*.service "$SRC"/storage/save-mesh/*.path "$CFG/system.d/" 2>/dev/null || true
for u in fe-watchdog.timer catalog.service lowerdeck-menu.service \
         bootanim.service handoff.service rgds-audio.service ds-save-mesh-sync.path; do
  systemctl enable "$u" 2>/dev/null || true
done

# --- 3. self-healing input_sense screen-swap patcher -----------------------
if [ -f "$SRC/storage/input/screen-swap-patch.sh" ]; then
  cp -a "$SRC/storage/input/screen-swap-patch.sh" "$CFG/screen-swap-patch.sh"
  cp -a "$SRC/storage/input/screen-swap.sh"       "$CFG/screen-swap.sh" 2>/dev/null || true
  mkdir -p "$CFG/system.d/input.service.d"
  cp -a "$SRC/storage/input/input.service.d/." "$CFG/system.d/input.service.d/" 2>/dev/null || true
  chmod +x "$CFG/screen-swap-patch.sh" "$CFG/screen-swap.sh" 2>/dev/null || true
  sh "$CFG/screen-swap-patch.sh" || true
  echo "[provision] input_sense patcher installed + run"
fi

# --- 4. fill config placeholders -------------------------------------------
if [ -n "${LAN_IP:-}" ] && [ -f /storage/stream/mediamtx.yml ]; then
  sed -i "s/__RGDS_LAN_IP__/$LAN_IP/g" /storage/stream/mediamtx.yml
  echo "[provision] mediamtx LAN IP -> $LAN_IP"
fi

# --- 5. seed per-user files (never clobber an existing one) -----------------
[ -f /storage/lowerdeck/profile.json ] || \
  cp -a "$SRC/storage/lowerdeck/profile.json.example" /storage/lowerdeck/profile.json 2>/dev/null || true

echo "[provision] done. reboot to bring the frontend up cleanly."