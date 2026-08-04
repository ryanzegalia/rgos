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

# --- 1b. compositor config -------------------------------------------------
# The sway config is not cosmetic: it carries the two-screen contract (which app_id lands on
# DSI-1 vs DSI-2), the Goodix touch->output mapping, and max_render_time 8. Without it the
# catalog and menu come up on the wrong panels and touch lands in the wrong place.
# sway.service and essway.service themselves are STOCK ROCKNIX units -- RGOS only overrides
# essway's ExecStart (image/systemd/essway.service.d) to run es_shim.py instead of headless ES.
copy_dir storage/.config/sway         "$CFG/sway"

# WirePlumber drop-ins. Both are load-bearing on this hardware, not tuning:
#   99-rgds-no-volume-restore -- the rk817 "Pro Audio" profile enumerates with an unstable
#     channel map, so WP's volume-restore key keeps changing and it re-imposes a stale volume
#     that beats every runtime re-assert. Disabling the volume-state hooks is what lets
#     rgds-audio-fix.py set the level authoritatively. Streams stay at 1.0 and the SINK is the
#     single level control -- both defaulting low is what made the device silent once before.
#   95-rgds-never-suspend -- keeps the audio node from suspending.
copy_dir storage/.config/wireplumber  "$CFG/wireplumber"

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

# --- 2b. restore execute bits ----------------------------------------------
# Git records the mode, but a checkout on a filesystem without POSIX permissions
# (any Windows dev box) materialises everything as 0644, and `cp -a` above then
# faithfully copies that 0644 onto the device -- overwriting modes that were
# correct. Most of the tree survives that because units invoke scripts as
# `sh <file>` or `python3 <file>`, which ignores the bit; what does NOT survive
# is anything exec'd directly, e.g. /storage/bootanim/bootanim (systemd exits
# 126) and the systemd-sleep hooks, which systemd skips silently unless +x.
# So: anything that starts with a shebang or is an ELF gets +x, every run.
for d in /storage/lowerdeck /storage/lowerdeck-menu /storage/bootanim \
         /storage/stream "$CFG/autostart"; do
  [ -d "$d" ] || continue
  find "$d" -type f 2>/dev/null | while IFS= read -r f; do
    case "$f" in *__pycache__*|*.pyc) continue ;; esac
    if head -c 4 "$f" 2>/dev/null | grep -qE '^#!|ELF'; then
      [ -x "$f" ] || chmod +x "$f"
    fi
  done
done
echo "[provision] execute bits restored (shebang + ELF)"

# --- 3. self-healing input_sense screen-swap patcher -----------------------
if [ -f "$SRC/storage/input/screen-swap-patch.sh" ]; then
  cp -a "$SRC/storage/input/screen-swap-patch.sh" "$CFG/screen-swap-patch.sh"
  cp -a "$SRC/storage/input/screen-swap.sh"       "$CFG/screen-swap.sh" 2>/dev/null || true
  # These two must be in place BEFORE the patcher runs: its step 2.6 injects
  # osd-push.snippet into the regenerated input_sense daemon, and the daemon's
  # rewritten OSD call sites point at osd-notify.sh. Without them the patcher
  # silently produces a daemon with no instant OSD push.
  cp -a "$SRC/storage/input/osd-push.snippet" "$CFG/osd-push.snippet" 2>/dev/null || true
  cp -a "$SRC/storage/input/osd-notify.sh"    "$CFG/osd-notify.sh"    2>/dev/null || true
  chmod +x "$CFG/osd-notify.sh" 2>/dev/null || true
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