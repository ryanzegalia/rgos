#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# gen_thumbs.py - batch pre-generate the lowerdeck box-art thumbnail cache.
#
# The scraped "-thumb" covers are full ~640px ~480KB PNGs that read ~80ms each off the SD, so the
# catalog's art loader trickles them in one-at-a-time while scrolling. This walks every system's
# gamelist (via library.py - the SAME path logic the catalog uses, so cache keys always agree) and
# turns each cover into a 256px JPG (~27KB, reads ~1ms) at library.thumb_path(). Run it once and the
# first browse is already fast; the catalog also regenerates lazily on a miss, so this is optional
# but makes the cold case fast too.
#
# Idempotent + resumable: skips covers whose thumb is already fresh. Uses the same ffmpeg the stream
# ships. Run on the device:
#   python3 /storage/lowerdeck/gen_thumbs.py            # whole library
#   python3 /storage/lowerdeck/gen_thumbs.py n64        # one system (handy for a quick check)
import os
import shutil
import subprocess
import sys
import time

from library import load_systems, thumb_path, THUMB_PX

FFMPEG = "/storage/stream/bin/ffmpeg"
if not os.path.exists(FFMPEG):
    FFMPEG = shutil.which("ffmpeg") or ""


def gen(src, dst):
    """Return 'gen' | 'skip' | 'fail'. Atomic write so a half-encoded file is never left behind."""
    try:
        if os.path.isfile(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
            return "skip"
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + ".tmp.jpg"   # keep a .jpg ext so ffmpeg picks the JPEG muxer; rename is atomic
        r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", src,
                            "-vf", f"scale={THUMB_PX}:-1", "-q:v", "4", tmp],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if r.returncode == 0 and os.path.isfile(tmp):
            os.replace(tmp, dst)
            return "gen"
        if os.path.isfile(tmp):
            os.remove(tmp)
    except Exception:
        pass
    return "fail"


def main():
    if not FFMPEG:
        print("no ffmpeg found (looked for /storage/stream/bin/ffmpeg and PATH)", file=sys.stderr)
        return 1
    only = sys.argv[1] if len(sys.argv) > 1 else None   # optional single system name
    t0 = time.monotonic()
    n = g = s = f = 0
    for sysm in load_systems():
        if only and sysm.name != only:
            continue
        for game in sysm.games():
            img = game.image
            if not img or not os.path.isfile(img):
                continue
            n += 1
            r = gen(img, thumb_path(img))
            g += (r == "gen")
            s += (r == "skip")
            f += (r == "fail")
            if n % 100 == 0:
                print(f"  {n} covers ({g} gen, {s} skip, {f} fail) {time.monotonic() - t0:.0f}s",
                      flush=True)
    print(f"done: {n} covers, {g} generated, {s} skipped, {f} failed, {time.monotonic() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())