#!/bin/bash
# Bind-mount the wayland-touch-patched RetroArch over the read-only squashfs
# /usr/bin/retroarch. Stock 1.22.2 has two upstream bugs that break touch ->
# RETRO_POINTER delivery (ghost-finger slot bug in wayland_common.c +
# (0,0)-sentinel swallow in wayland_input.c) needed by the DOS bottom-screen
# trackpad surface. Patch: patches/0100-wayland-touch-fixes.patch.
# Idempotent + reversible: umount /usr/bin/retroarch reverts to stock live;
# deleting the binary or this script reverts on next boot.
SRC="/storage/lowerdeck/bin/retroarch-touchfix"
DST="/usr/bin/retroarch"
# Gated: enable with `touch /storage/lowerdeck/bin/touchfix-enabled` once the
# touch lane is verified (2026-07-10: kbd surface needs NO patched RA; touch
# delivery on this build still under investigation).
[ -f /storage/lowerdeck/bin/touchfix-enabled ] || exit 0
[ -x "$SRC" ] || exit 0
if ! mount | grep -q " on $DST "; then
    mount --bind "$SRC" "$DST"
fi
exit 0
