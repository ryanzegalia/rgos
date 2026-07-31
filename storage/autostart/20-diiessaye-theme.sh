#!/bin/bash
# Auto-enable the dii-ess-aye dual-screen theme on every boot.
# The theme's changes (bind-mount of start_es.sh + sway config) are non-persistent,
# so they must be re-applied each boot BEFORE essway starts. ROCKNIX runs this
# (and everything in /storage/.config/autostart/) before launching the UI service.
# Boot-safe: NO swaymsg reload / NO essway restart (essway starts fresh right after).

THEME="/storage/.config/emulationstation/themes/dii-ess-aye"
[ -d "$THEME" ] || exit 0

# 1) Bind-mount the theme's 1920x480 dual-screen launcher over the stock one.
chmod +x "${THEME}/scripts/start_es_rgds.sh"
if ! mountpoint -q /usr/bin/start_es.sh 2>/dev/null && ! mount | grep -q "start_es.sh"; then
    mount --bind "${THEME}/scripts/start_es_rgds.sh" "/usr/bin/start_es.sh"
fi

# NOTE on per-panel touch routing (2026-06-09): Sway-native per-panel map_to_output
# is IMPOSSIBLE here. Both Goodix panels share an identical kernel evdev name, so Sway
# builds ONE identifier for both. The name libinput reports = the kernel EVIOCGNAME,
# which NO userspace lever changes: libinput has no name-override quirk (the spike's
# "AttrNameOverride" is NOT a real libinput key -- verified rejected by libinput 1.26.2),
# and udev cannot rewrite EVIOCGNAME. Therefore lowerdeck does per-panel touch via
# ROUTE B: read the panel's evdev node directly (event2=BOTTOM/fe5e, event1=TOP/fe5c)
# -- entirely app-side, no Sway/libinput change needed here. See lowerdeck-fork/touch-routing/.

# 2) Write the sway config. WAVE 2 dual-app layout:
#      BOTTOM (DSI-1) = ES catalog (640x480, real launcher), ALWAYS focused.
#      TOP    (DSI-2) = lowerdeck-menu splash, NO_FOCUS (passive display; if it
#                       ever takes focus the gamepad stops reaching ES -> "dead").
# QUOTED delimiter ('EOF') is LOAD-BEARING: the body's comments contain backticked phrases
# (`floating disable` etc.) that an unquoted heredoc COMMAND-SUBSTITUTES -> 6 "command not
# found" lines at every boot + silently blanked comment text in the written config.
cat > /storage/.config/sway/config <<'EOF'
seat * hide_cursor 1000
default_border none
exec_always mako
output DSI-1 bg #000000 solid_color
output DSI-1 max_render_time off
output DSI-2 transform 0
output DSI-2 bg #000000 solid_color
output DSI-2 max_render_time off
# keep both panels powered in menu mode
output DSI-1 power on
output DSI-2 power on
for_window [title=".*(Secondary|\[w2\]|Sub|Bottom|Screen 2|GamePad).*"] move window to output DSI-1
for_window [title="RetroArch\s(melonDS|DeSmuME|VecX|MAME|FinalBurn|FB Alpha).*"] exec /usr/bin/vertical-check
# DraStic (standalone DS): touch must land on the DS BOTTOM screen = the spanning window's
# RIGHT half = DSI-1's layout rect (DSI-2 is at x=0, DSI-1 at x=640 - the old DSI-2 mapping
# predates this output arrangement). The catalog also re-asserts this at span-placement.
for_window [app_id="drastic"] input "1046:911:Goodix_Capacitive_TouchScreen" map_to_output DSI-1
# --- general game window (RetroArch): roadmap #2 (own the TOP through the boot, 2026-06-10).
# RA maps on DSI-2 but is left UNFOCUSED (no_focus) so it loads its ROM yet stays PAUSED behind OUR
# launch art (the catalog fullscreens the splash over it during boot - _hold_launch_visual). RA
# self-fullscreens (video_fullscreen=true) so we DON'T add `fullscreen enable` here; and we MUST NOT
# focus it on map - focusing the hidden game would unpause it early, and sway can't keep a focused
# window hidden behind a fullscreen one (it tiles them side-by-side - verified live). The catalog
# REVEALS the game (fullscreen + focus, in _mark_started) at the ready moment = shown + unpaused =
# now-playing + timer@0, both screens in lockstep. DS/arcade cores ALSO run vertical-check (line
# above) which manages their own split - reconcile that path separately if it regresses. ---
for_window [app_id="com.libretro.RetroArch"] move container to output DSI-2
no_focus [app_id="com.libretro.RetroArch"]
# NOTE: a `for_window [app_id="emulationstation"] reload` rule used to live here. It fired a FULL
# sway reload every time ES's window re-appeared - including on GAME-EXIT - which re-ran the
# exec_always block below, re-FOCUSING ES + re-attaching the gamepad/touch seats TO ES. That stole
# all input back from the catalog the instant you quit a game (carousel returns, OSK on touch, pad
# navigates ES). REMOVED 2026-06-10: ES is a headless launch backend now and must NEVER hold focus
# or input - the lowerdeck-catalog owns that (it EVIOCGRABs the pad). ES placement on DSI-1 is
# handled by the plain for_window rule below; no reload is needed.
# --- splash (top): never focusable, pinned to DSI-2, TILED (NOT floating) ---
# TILED is the quit-return-parity fix (verified live 2026-06-10). A FLOATING splash, when RA
# fullscreens on DSI-2 over it, loses the per-workspace fullscreen slot and reverts to its floating
# geometry - which SDL created at ~0x0 -> the 1x1 squish (lesson 29). The catalog then had to RESTART
# the splash on game-end to un-squish it, and that restart WAS the ~1s top-screen quit-return lag. A
# TILED splash is simply HIDDEN under RA's fullscreen at full 640x480 and reappears full-size the
# instant RA closes -> no restart, both screens restore together off the single RA-close signal.
# CAVEAT: this `floating disable` is BEST-EFFORT only - the splash's SDL window uses
# WINDOW_FULLSCREEN_DESKTOP, and sway CANNOT tile a fullscreen window, so `floating disable` at map
# time (and on a service restart) is a NO-OP -> the splash comes up FLOATING. The RELIABLE tiling is
# enforced in relaunch-catalog.sh AFTER the splash maps: `fullscreen disable` THEN `floating disable`
# (order matters). If the splash is ever floating before a game launch, the squish returns.
no_focus [app_id="lowerdeck-menu"]
for_window [app_id="lowerdeck-menu"] floating disable, border none, move container to output DSI-2
# --- ES catalog (bottom): pinned to DSI-1, always focused ---
for_window [app_id="emulationstation"] floating enable, fullscreen disable, move container to output DSI-1
exec_always swaymsg '[app_id="emulationstation"]' floating enable, fullscreen disable, move container to output DSI-1
exec_always swaymsg '[app_id="lowerdeck-menu"]' floating disable, move container to output DSI-2
exec_always swaymsg '[app_id="emulationstation"]' focus
exec_always swaymsg '[app_id="emulationstation"]' seat seat0 attach "0:0:wlr_virtual_keyboard_v1"
exec_always swaymsg '[app_id="emulationstation"]' seat seat1 attach "0:0:wlr_virtual_keyboard_v1"
exec_always swaymsg '[app_id="emulationstation"]' seat seat1 attach "1046:911:Goodix_Capacitive_TouchScreen"
exec_always swaymsg '[app_id="emulationstation"]' seat seat1 fallback yes
EOF

# 3) Ensure ThemeSet + ES menu settings stay set (idempotent).
ES="/storage/.config/emulationstation/es_settings.cfg"
grep -q 'ThemeSet" value="dii-ess-aye"' "$ES" || \
  sed -i 's|</config>|\t<string name="ThemeSet" value="dii-ess-aye" />\n</config>|' "$ES"

# Wave 2 #1: PowerSaverMode INSTANT blanks the catalog the moment it's idle
# (black-until-input). DISABLED keeps the bottom screen rendered while browsing.
if grep -q 'name="PowerSaverMode"' "$ES"; then
  sed -i 's|<string name="PowerSaverMode" value="[^"]*" />|<string name="PowerSaverMode" value="disabled" />|' "$ES"
else
  sed -i 's|</config>|\t<string name="PowerSaverMode" value="disabled" />\n</config>|' "$ES"
fi

exit 0
