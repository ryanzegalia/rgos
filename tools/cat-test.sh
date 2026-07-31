#!/bin/bash
# One-shot render test for catalog.py: run it briefly on DSI-1, screenshot, clean up.
# Foreground to the SSH session; manages + kills its own child so the channel closes cleanly.
export SWAYSOCK=/var/run/0-runtime-dir/sway-ipc.0.sock
export XDG_RUNTIME_DIR=/var/run/0-runtime-dir
export WAYLAND_DISPLAY=wayland-1
export SDL_VIDEODRIVER=wayland
cd /usr/share/lowerdeck
python3 catalog.py >/tmp/cat.log 2>&1 &
CAT=$!
sleep 3.5
swaymsg '[app_id="lowerdeck-catalog"]' floating enable >/dev/null 2>&1
swaymsg '[app_id="lowerdeck-catalog"]' border none >/dev/null 2>&1
swaymsg '[app_id="lowerdeck-catalog"]' move container to output DSI-1 >/dev/null 2>&1
sleep 1.5
grim -o DSI-1 /tmp/catalog.png 2>/tmp/grim.log
sleep 0.3
kill "$CAT" 2>/dev/null
wait "$CAT" 2>/dev/null
# restore ES focus so the menu isn't left input-starved
swaymsg '[app_id="emulationstation"]' focus >/dev/null 2>&1
echo "=== catalog.py log (first 20 lines) ==="
head -20 /tmp/cat.log
echo "=== screenshot ==="
ls -la /tmp/catalog.png 2>&1
