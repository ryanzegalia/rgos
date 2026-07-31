#!/bin/bash
export SWAYSOCK=$(find /run -maxdepth 3 -name "sway-ipc*" 2>/dev/null | head -1)
export XDG_RUNTIME_DIR=$(dirname "$SWAYSOCK")
export WAYLAND_DISPLAY=$(ls "$XDG_RUNTIME_DIR" 2>/dev/null | grep -E "^wayland-[0-9]+$" | head -1)
export SDL_VIDEODRIVER=wayland
cd /storage/lowerdeck-menu
exec timeout 12 python3 menu_splash.py
