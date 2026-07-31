#!/bin/bash
# 057-runemu-fps-override: bind the fps_tap-patched runemu.sh over the RO squashfs one
# (adds LD_PRELOAD=fps_tap.so to the retroarch) case so RA games export per-frame FPS to
# /tmp/game_fps for the lowerdeck status strip). Same bind pattern as 056-drastic-override.
#
# HASH GUARD: the patched copy was generated FROM a specific baked runemu.sh. After a
# firmware update the baked script may change; binding a stale patch over it would silently
# revert upstream fixes. So bind ONLY while the baked file still matches the hash recorded
# at patch time (runemu-base.sha1). On mismatch: skip the bind (FPS strip just goes blank
# for RA) and leave a breadcrumb -- regenerate with the recipe in lowerdeck-settings.md.
PATCHED=/storage/lowerdeck/runemu-fps.sh
BASEHASH=/storage/lowerdeck/runemu-base.sha1
if [ -f "$PATCHED" ] && [ -f "$BASEHASH" ]; then
  CUR=$(sha1sum /usr/bin/runemu.sh | cut -d' ' -f1)
  if [ "$CUR" = "$(cat "$BASEHASH")" ]; then
    mount --bind "$PATCHED" /usr/bin/runemu.sh
  else
    echo "runemu.sh changed upstream (hash mismatch) - fps bind SKIPPED, regenerate runemu-fps.sh" \
      > /storage/lowerdeck/runemu-fps.SKIPPED
  fi
fi