#!/bin/sh
for p in bottom top audrec; do [ -f /storage/stream/run/$p.pid ] && kill $(cat /storage/stream/run/$p.pid) 2>/dev/null; done
pkill -f kmsgrab 2>/dev/null; pkill -f 'parecord --raw' 2>/dev/null
[ -f /storage/stream/run/es.renice ] && renice 0 -p $(cat /storage/stream/run/es.renice) >/dev/null 2>&1
rm -f /storage/stream/run/*.pid /storage/stream/run/aud.raw /storage/stream/run/es.renice
echo 'stream stopped'
