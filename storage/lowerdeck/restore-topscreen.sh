#!/bin/bash
# restore-topscreen.sh -- the ONE proven sequence that returns DSI-2 (top) to the tiled
# lowerdeck-menu splash after ANY game/port quits. Extracted verbatim from relaunch-catalog.sh
# (lessons 18/29/31): the splash is an SDL FULLSCREEN_DESKTOP window; to FILL DSI-2 it must be
# sway-TILED with fullscreen DISABLED, and `fullscreen disable` MUST land as its OWN command
# BEFORE `floating disable` (sway refuses to tile a still-fullscreen window). Idempotent.
#
# DEVICE-WIDE PRIMITIVE: every standalone/PortMaster launcher cleanup AND the fe-watchdog
# top-screen invariant call THIS, so the restore is defined ONCE, not patched per game.
# NEVER touches a running game's own window (that deadlocks the game's swapBuffers) -- it only
# repositions the menu/catalog windows, and is only invoked AFTER the game has exited.
export SWAYSOCK=/var/run/0-runtime-dir/sway-ipc.0.sock
export XDG_RUNTIME_DIR=/var/run/0-runtime-dir
export WAYLAND_DISPLAY=wayland-1
swaymsg '[app_id="lowerdeck-menu"] move container to output DSI-2' >/dev/null 2>&1
swaymsg '[app_id="lowerdeck-menu"] fullscreen disable' >/dev/null 2>&1
swaymsg '[app_id="lowerdeck-menu"] floating disable' >/dev/null 2>&1
sleep 0.3
swaymsg '[app_id="lowerdeck-catalog"] focus' >/dev/null 2>&1
