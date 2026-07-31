#!/usr/bin/env python3
"""Stage the container asset files for the newly-discovered extractable games,
pulled out of their /storage/roms/pc/ zips into /storage/lowerdeck/stage-assets/
so they can be scp'd to the workstation for icon extraction."""
import zipfile, os

ROOT = "/storage/roms/pc"
STAGE = "/storage/lowerdeck/stage-assets"
GAMES = {
    "heretic": "Heretic (1994).zip",
    "hexen": "Hexen - Beyond Heretic (1995).zip",
    "rott": "Rise of the Triad - Dark War (1994).zip",
    "blood": "Blood (1997).zip",
    "redneck": "Redneck Rampage (1997).zip",
}
KEEP = (".wad", ".grp", ".rff", ".pal", ".art")
os.makedirs(STAGE, exist_ok=True)
for key, zn in GAMES.items():
    p = os.path.join(ROOT, zn)
    if not os.path.exists(p):
        print("MISSING", zn); continue
    d = os.path.join(STAGE, key); os.makedirs(d, exist_ok=True)
    z = zipfile.ZipFile(p)
    for i in z.infolist():
        if i.is_dir():
            continue
        base = i.filename.rsplit("/", 1)[-1]
        low = base.lower()
        if low.endswith(KEEP) or low.startswith("vswap") or low == "palette.dat":
            with z.open(i) as f, open(os.path.join(d, base), "wb") as o:
                o.write(f.read())
            print("%-9s %-16s %8d" % (key, base, i.file_size))
