#!/bin/bash
# Wave 2: persist the browse-feed forward script (tmpfs, lost on reboot) and set
# the default menu placement (ES=bottom DSI-1, splash=top DSI-2). Runs at boot
# before essway. The lowerdeck-menu.service brings up the splash daemon itself.
GSDIR=/var/run/emulationstation/scripts/game-selected
mkdir -p "$GSDIR"
cat > "$GSDIR/10-forward.sh" << "FWD"
#!/bin/bash
# game-selected -> browse feed -> lowerdeck-menu splash (UDP :55356). busybox nc
# has no UDP, so emit via bash /dev/udp. Also tee a timestamped settle-cadence log.
LOG=/storage/.config/es-browse-feed.log
TS=$(date "+%Y-%m-%d %H:%M:%S.%3N")
echo "$TS sys=$1 name=$3 rom=$2" >> "$LOG"
printf "%s" "{\"ev\":\"game-selected\",\"sys\":\"$1\",\"name\":\"$3\",\"rom\":\"$2\"}" > /dev/udp/127.0.0.1/55356 2>/dev/null || true
exit 0
FWD
chmod 0755 "$GSDIR/10-forward.sh"


# system-selected forward (moving between consoles updates the TOP system splash)
SSDIR=/var/run/emulationstation/scripts/system-selected
mkdir -p "$SSDIR"
cat > "$SSDIR/10-forward.sh" << "SFWD"
#!/bin/bash
LOG=/storage/.config/es-browse-feed.log
TS=$(date "+%Y-%m-%d %H:%M:%S.%3N")
echo "$TS SYSTEM-SELECTED argc=$# args=[$*]" >> "$LOG"
printf "%s" "{\"ev\":\"system-selected\",\"sys\":\"$1\",\"name\":\"\",\"rom\":\"\"}" > /dev/udp/127.0.0.1/55356 2>/dev/null || true
exit 0
SFWD
chmod 0755 "$SSDIR/10-forward.sh"

# --- sleep parity: re-create the screensaver/sleep/wake event scripts (tmpfs) ---
if [ -x /storage/lowerdeck-menu/make-parity-scripts.sh ]; then
    bash /storage/lowerdeck-menu/make-parity-scripts.sh >/dev/null 2>&1
fi
