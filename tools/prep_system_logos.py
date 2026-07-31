# SPDX-License-Identifier: GPL-2.0-or-later
"""prep_system_logos.py -- strip the baked light-gray background from the
dii-ess-aye per-system logo PNGs so they composite cleanly onto the tinted
channel cards. Corner-sampled key color, distance-feathered alpha, bbox trim.

Input:  tools/_logos_raw/<slug>.png   (scp'd from the device theme dir)
Output: storage/lowerdeck/assets/theme/systems/<slug>.png
"""

import os
import sys

from PIL import Image

RAW = os.path.join(os.path.dirname(__file__), "_logos_raw")
OUT = os.path.join(os.path.dirname(__file__), "..", "storage", "lowerdeck",
                   "assets", "theme", "systems")

T0 = 12    # dist <= T0 -> fully transparent (background)
T1 = 56    # dist >= T1 -> fully opaque (logo ink)


def key_out(src: str, dst: str) -> None:
    im = Image.open(src).convert("RGBA")
    px = im.load()
    w, h = im.size
    # key = average of the 4 corners (they are all background in this set)
    corners = [px[1, 1], px[w - 2, 1], px[1, h - 2], px[w - 2, h - 2]]
    kr = sum(c[0] for c in corners) // 4
    kg = sum(c[1] for c in corners) // 4
    kb = sum(c[2] for c in corners) // 4
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            d = max(abs(r - kr), abs(g - kg), abs(b - kb))
            if d <= T0:
                px[x, y] = (r, g, b, 0)
            elif d < T1:
                px[x, y] = (r, g, b, int(a * (d - T0) / (T1 - T0)))
    box = im.getbbox()
    if box:
        im = im.crop(box)
    im.save(dst)


def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    names = [f for f in os.listdir(RAW) if f.endswith(".png")]
    for f in sorted(names):
        key_out(os.path.join(RAW, f), os.path.join(OUT, f))
        print(" ", f)
    print(f"{len(names)} logos keyed -> {os.path.normpath(OUT)}")


if __name__ == "__main__":
    main()