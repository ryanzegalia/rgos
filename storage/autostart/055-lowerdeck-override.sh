#!/bin/bash
# Bind-mount our WRITABLE lowerdeck copy over the read-only squashfs /usr/share/lowerdeck,
# so the in-game lowerdeck (launched by /usr/bin/vertical-check -> main.py) picks up our
# changes (scroll.py iOS-grade physics, achievements_view, future savestate shelf, etc.).
# /usr is RO squashfs and scroll.py is a NEW file, so a per-file bind won't work - we bind
# the whole dir. Idempotent + reversible (umount /usr/share/lowerdeck). Runs before any game.
SRC="/storage/lowerdeck"
DST="/usr/share/lowerdeck"
[ -d "$SRC" ] || exit 0
if ! mount | grep -q "on $DST "; then
    mount --bind "$SRC" "$DST"
fi
exit 0
