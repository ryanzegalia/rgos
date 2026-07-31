#!/bin/sh
# Replace the stock black swaybg with the RGDS handoff wallpaper.
# Lives in a script file so the pkill pattern can't self-match the unit's
# command line (lesson 32: inline pkill -f kills its own shell).
#
# Event-driven swap: poll for the stock swaybg and kill it the instant it
# exists, then exec ours. The old fixed `sleep 1.0` left the stock BLACK
# background on both panels for a full second every boot -- one of the
# "flashing between black screens" seams in the boot chain.
i=0
while ! pkill -f 'swaybg.*#000000'; do
    i=$((i+1))
    [ $i -ge 100 ] && break     # ~5s and it never appeared (config changed?) -> just paint ours
    sleep 0.05
done
# The ROCKNIX image ships gdk-pixbuf with a loaders.cache but NO loader .so
# files, so swaybg could never decode ANY image: the wallpaper silently never
# rendered and swaybg spammed the journal with a load-failure on every output
# configure (~3s, drowning real logs -- found 2026-07-10). Fix: ship our own
# BMP loader (ubuntu arm64 .so, same trick as the RA touchfix binary) + a
# cache pointing at it, and feed swaybg a BMP.
export GDK_PIXBUF_MODULE_FILE=/storage/bootanim/pixbuf-loaders/loaders.cache
# Solid-color FLOOR under the image (2026-07-11): the ubuntu BMP loader still fails
# to decode at boot on this build (exec bit fixed + deps resolve per ldd -- deeper
# ABI issue; RC2 = bake real pixbuf loaders into the from-source image). swaybg
# paints -c even when -i fails, and the handoff frame is white (#ffffff, sampled
# corners+center), so the degraded seam is a matched white screen instead of black.
exec /usr/bin/swaybg \
  -o DSI-1 -c '#ffffff' -i /storage/bootanim/handoff.bmp -m fill \
  -o DSI-2 -c '#ffffff' -i /storage/bootanim/handoff.bmp -m fill
