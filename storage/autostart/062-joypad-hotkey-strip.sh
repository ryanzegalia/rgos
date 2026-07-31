#!/bin/sh
# 062-joypad-hotkey-strip.sh -- kill RetroArch's NATIVE pad hotkey combos.
#
# The pad autoconf profiles (/tmp/joypads/retrogame_joypad*.cfg) bind hotkey
# ACTIONS that bypass every config-level unbind (autoconf wins over
# appendconfig "nul"): FN+START=exit emulator, FN+X=RA menu, FN+L/R=load/save
# native state, FN+L2=rewind, FN+R2=fast-forward, FN+Y=fps. That is how a
# single FN+START chord quit DOOM while the lowerdeck showed its FIRST-press
# "press again to quit" card (found live 2026-07-10): the append config sets
# quit_press_twice=false, so the autoconf exit bind fired on press ONE.
#
# The lowerdeck owns ALL of that UX (themed two-press quit via netcmd, save
# states via the save-mesh UI) -- so strip every hotkey ACTION here.
# input_enable_hotkey_btn is KEPT on purpose: while FN is held RA blocks pad
# input from the core, which keeps the START of our quit chord from leaking
# into the game.
#
# /tmp/joypads is tmpfs, repopulated every boot -> this runs each autostart,
# waiting briefly in the background in case the copy lands after us.
(
  for _ in $(seq 1 120); do
    [ -f /tmp/joypads/retrogame_joypad.cfg ] && break
    sleep 1
  done
  for f in /tmp/joypads/retrogame_joypad*.cfg; do
    [ -f "$f" ] || continue
    sed -i -E 's/^input_(exit_emulator|menu_toggle|fps_toggle|load_state|save_state|rewind|toggle_fast_forward)_btn = .*/input_\1_btn = "nul"/' "$f"
  done
) &
