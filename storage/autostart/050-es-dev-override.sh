#!/bin/bash
# Wave 1.7 - persist the from-source EmulationStation (letter-overlay patch) across reboot.
# The patched binary lives in /storage/bin/emulationstation; /usr is a read-only squashfs,
# so we shadow the stock binary via a non-destructive bind-mount. ROCKNIX runs everything
# in /storage/.config/autostart/* at boot BEFORE essway starts, so the override is in place
# before the UI launches. Boot-safe: NO essway restart (essway starts fresh right after).
# Reverting = delete this script (reboot then runs stock ES) or: umount /usr/bin/emulationstation.
SRC=/storage/bin/emulationstation
DST=/usr/bin/emulationstation
[ -x "$SRC" ] || exit 0
# only bind if our patched binary is not already the one mounted over the stock path
if ! mount | grep -q ' /usr/bin/emulationstation '; then
    mount --bind "$SRC" "$DST"
fi
exit 0
