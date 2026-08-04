#!/bin/sh
# RGDS DSi-style boot animation + jingle.
# Player paints /dev/fb0 (cloned across both DSI panels pre-sway); it dies on
# /tmp/bootanim.stop (touched by catalog.service ExecStartPre), or 45s backstop.
D=/storage/bootanim

$D/bootanim $D/rgds.banim \
  --fb /dev/fb0 --fps 30 --loop-start 91 \
  --max-seconds 45 --stop-file /tmp/bootanim.stop \
  --wait-fb --wait-fb-ms 10000 --min-runtime-ms 1500 \
  > /tmp/bootanim.log 2>&1 &
ANIM=$!

# Jingle: direct hardware (default ALSA dev routes via pulse = not up yet,
# "Host is down"). Retry until the codec accepts the stream.
(
  sleep 1.2
  i=0
  until aplay -q -D plughw:0,0 $D/rgds-boot.wav 2>> /tmp/bootanim.log; do
    i=$((i+1))
    [ $i -ge 40 ] && break
    sleep 0.5
  done
) &

wait $ANIM
