#!/bin/sh
# RETIRED 2026-07-02 -- the volume/brightness OSD now comes from the lowerdeck itself:
# in-menu, catalog._draw_osd draws a DSi pill; in-game, catalog._tick_osd routes through
# osd_toast.py -> mako [app-name="OSD"] (image pill with replace-id). This stub keeps the
# input_sense.patched call sites harmless (screen-swap-patch.sh regenerates them each boot
# and still points here). All 6 call sites are volume/brightness only (verified 2026-07-02)
# -- nothing else routes through this script.
# Restore the old text popup: cp /storage/.config/osd-notify.sh.bak-20260702 /storage/.config/osd-notify.sh
exit 0
