#!/bin/bash
pkill -f menu_splash.py 2>/dev/null
sleep 1
export SWAYSOCK=$(find /run -maxdepth 3 -name "sway-ipc*" 2>/dev/null | head -1)
export XDG_RUNTIME_DIR=$(dirname "$SWAYSOCK")
export WAYLAND_DISPLAY=$(ls "$XDG_RUNTIME_DIR" 2>/dev/null | grep -E "^wayland-[0-9]+$" | head -1)
export SDL_VIDEODRIVER=wayland
cd /storage/lowerdeck-menu
echo "ENV: RT=$XDG_RUNTIME_DIR WL=$WAYLAND_DISPLAY"
timeout 4 python3 menu_splash.py > /tmp/splash-test.log 2>&1
echo "exit=$?" >> /tmp/splash-test.log
