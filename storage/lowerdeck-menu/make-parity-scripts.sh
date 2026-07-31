#!/bin/bash
# ES event scripts for SCREEN PARITY in the Option-A architecture.
# (canonical copy lives in the repo: lowerdeck-fork/make-parity-scripts.sh ->
#  deployed to /storage/lowerdeck-menu/make-parity-scripts.sh; re-run each boot by
#  autostart/060-dualscreen-feed.sh. /var/run is tmpfs so the scripts are transient.)
#
# WHY THIS CHANGED (2026-06-09): the catalog (lowerdeck-catalog) is now the ACTIVE
# bottom surface; ES is a HEADLESS launch backend that receives NO user input (touch +
# gamepad drive the catalog). So ES hits its default 5-min SCREENSAVER while the device
# is in active use -> the old `screensaver-start -> swaymsg output DSI-2 power off`
# powered the TOP screen off while you browsed the bottom. That false-idle desync was
# the "top sleeps but bottom doesn't" / "top dark at boot until I touch it" bug.
#
# RULE: ES screensaver = a FALSE idle now -> NEVER change panel power on it (no-op).
#       Only a REAL device sleep/wake changes power, and it powers BOTH panels TOGETHER.
SR=/var/run/emulationstation/scripts

mk_power() {  # mk_power <eventdir> <ev> <on|off> : power BOTH panels together (true parity)
  local d="$SR/$1"; mkdir -p "$d"
  cat > "$d/10-parity.sh" << EOF
#!/bin/bash
export SWAYSOCK=\$(find /run -maxdepth 3 -name "sway-ipc*" 2>/dev/null | head -1)
printf "%s" "{\"ev\":\"$2\"}" > /dev/udp/127.0.0.1/55356 2>/dev/null || true
# both panels in ONE atomic swaymsg ("output *") so they power $3 together, no split-second skew
swaymsg "output * power $3" >/dev/null 2>&1 || true
exit 0
EOF
  chmod 0755 "$d/10-parity.sh"
}

mk_noop() {  # mk_noop <eventdir> : ES screensaver is a false idle -> do NOT touch power
  local d="$SR/$1"; mkdir -p "$d"
  cat > "$d/10-parity.sh" << 'EOF'
#!/bin/bash
# ES screensaver is a FALSE idle in the Option-A architecture (the catalog owns activity,
# ES gets no input). A no-op so the top panel NEVER dies while the device is in active use.
exit 0
EOF
  chmod 0755 "$d/10-parity.sh"
}

# ES gets NO input now (catalog grabs the pad; touch -> catalog), so EVERY ES idle event
# (screensaver-start AND sleep) is a FALSE idle that would power the panels off with no way
# to wake (ES never sees input -> never fires wake). So BOTH power-off events are no-ops.
# Only screensaver-stop/wake POWER ON (harmless recovery). A real system suspend powers the
# panels at the kernel level, not via these scripts.
mk_noop  screensaver-start              # false idle -> NEVER power off
mk_noop  sleep                          # false idle -> NEVER power off (was the stuck-black bug)
mk_power screensaver-stop wake on       # recovery: ensure BOTH on
mk_power wake  wake  on                 # recovery: ensure BOTH on
echo "parity scripts created (start/sleep=no-op, stop/wake=BOTH on):"
ls $SR/*/10-parity.sh
