#!/bin/bash
# Relaunch the transient catalog-test unit + re-assert dual-screen placement (lesson 18:
# an SDL fullscreen-desktop window maps on DSI-2 regardless of focus output, so spawn then
# MOVE it to DSI-1). NOT boot-wired - this is the test-iteration helper.
export SWAYSOCK=/var/run/0-runtime-dir/sway-ipc.0.sock
export XDG_RUNTIME_DIR=/var/run/0-runtime-dir
export WAYLAND_DISPLAY=wayland-1

# Bottom-screen-off guard: the catalog owns the wake path (first touch -> bl_power 0), so a
# catalog restart while the bottom panel is dark would strand it dark. Re-light on relaunch.
echo 0 > /sys/class/backlight/backlight0/bl_power 2>/dev/null
echo 0 > /sys/class/backlight/backlight1/bl_power 2>/dev/null

# MAKO-1 guard: /usr/bin/mako-notify (still referenced by the patched input_sense) rewrites
# /storage/.config/mako/config with a bare built-in default when it runs -- which turns the
# themed OSD/achievement transport invisible. /storage/lowerdeck/mako-config is the source
# of truth; re-assert it on every boot/relaunch and hot-reload mako if it was drifting.
if [ -f /storage/lowerdeck/mako-config ]; then
  # md5 compare, not cmp: ROCKNIX busybox has no cmp (a silent cmp failure made this
  # guard "restore" on every run, verified live 2026-07-03)
  want=$(md5sum /storage/lowerdeck/mako-config | cut -d' ' -f1)
  have=$(md5sum /storage/.config/mako/config 2>/dev/null | cut -d' ' -f1)
  if [ "$want" != "$have" ]; then
    mkdir -p /storage/.config/mako
    cp /storage/lowerdeck/mako-config /storage/.config/mako/config
    DBUS_SESSION_BUS_ADDRESS=unix:path=/var/run/0-runtime-dir/bus makoctl reload 2>/dev/null
    echo "MAKO_CONFIG_RESTORED"
  fi
fi

systemctl stop catalog-test 2>/dev/null
systemctl reset-failed catalog-test 2>/dev/null
systemd-run --collect --unit=catalog-test \
  --setenv=XDG_RUNTIME_DIR=/var/run/0-runtime-dir \
  --setenv=WAYLAND_DISPLAY=wayland-1 \
  --setenv=SWAYSOCK=/var/run/0-runtime-dir/sway-ipc.0.sock \
  --setenv=SDL_VIDEODRIVER=wayland \
  /usr/bin/python3 /storage/lowerdeck/catalog.py

# wait for the window to map (it lands on DSI-2), then move it to the bottom + focus
for i in $(seq 1 24); do
  swaymsg -t get_tree | grep -q lowerdeck-catalog && break
  sleep 0.25
done
sleep 0.5
swaymsg '[app_id="lowerdeck-catalog"] move container to output DSI-1, fullscreen enable, focus' >/dev/null 2>&1
# TILE the splash (do NOT restart it). The quit-return-parity fix needs the splash TILED so RA's
# in-game fullscreen on DSI-2 can't squish it. A `systemctl restart` brings the splash back FLOATING
# (SDL WINDOW_FULLSCREEN_DESKTOP + the config's `floating disable` is a no-op on a fullscreen window)
# -> squish-prone again. So tile the LIVE splash instead: fullscreen disable MUST come BEFORE floating
# disable (sway refuses to tile a fullscreen window). Tiled+fs0 still fills DSI-2 (640x480), survives
# RA, and returns full-size instantly on quit (verified live 2026-06-10).
swaymsg '[app_id="lowerdeck-menu"] move container to output DSI-2' >/dev/null 2>&1
swaymsg '[app_id="lowerdeck-menu"] fullscreen disable' >/dev/null 2>&1
swaymsg '[app_id="lowerdeck-menu"] floating disable' >/dev/null 2>&1
sleep 0.3
swaymsg '[app_id="lowerdeck-catalog"] focus' >/dev/null 2>&1

echo "RELAUNCH_DONE catalog-test=$(systemctl is-active catalog-test)"
