#!/bin/sh
# 063-shotd.sh -- launch the screenshot hotkey daemon (2026-07-17).
# Hold FUNCTION + tap L2 anywhere in the lowerdeck UI -> both panels are grabbed
# to /storage/screenshots and the LED blips. Reads the pad node non-grabbing
# (evdev multi-reader), so it never disturbs the frontend or a running game.
# Full rationale: storage/lowerdeck/shotd.py.
pgrep -f /storage/lowerdeck/shotd.py >/dev/null 2>&1 || \
  setsid python3 /storage/lowerdeck/shotd.py >/dev/null 2>&1 &
