#!/usr/bin/env python3
"""Discover which DOS-library games are icon-extractable, by format.

Runs ON the RG DS. For every game archive under /storage/roms/pc/, peeks inside
(filenames + magic bytes of the biggest members) and classifies it by asset
format -> which decoder (if any) can already lift its weapon icons.

  WAD   -> extract_wad_icons.py   (DOOM/DOOM2/Heretic/Hexen/Strife + mods)
  BUILD -> extract_build_icons.py (Duke/SW/Blood/Redneck)
  WOLF  -> extract_wolf_icons.py  (Wolfenstein 3D/Spear/Blake Stone)
  EGA/SHP/MIX/PAK/MPQ/HOG = needs a new decoder (roadmap)
"""
import zipfile, glob, json, os
from collections import Counter

ROOT = "/storage/roms/pc"

# decoder we already have vs. "needs a new decoder"
HAVE = {"WAD", "BUILD", "WOLF"}


def classify(names, magics):
    fmt = set()
    for n in names:
        if n.endswith(".grp") or n.endswith(".rff"):
            fmt.add("BUILD")
        elif n.endswith(".wad"):
            fmt.add("WAD")
        elif n.startswith("vswap"):
            fmt.add("WOLF")
        elif n.startswith(("gamemaps", "egagraph", "vgagraph", "audiot", "maptemp")):
            fmt.add("EGA")            # Apogee/id Galaxy (Keen, Cosmo, Bio Menace)
        elif n.endswith(".mix"):
            fmt.add("WESTWOOD")       # C&C, Red Alert, Dune II era
        elif n.endswith(".shp") or n.endswith(".cps"):
            fmt.add("SHP")            # Westwood SHP (Dune II, Lands of Lore)
        elif n.endswith(".pak"):
            fmt.add("PAK")            # Quake / id PAK
        elif n.endswith((".hog", ".pig")):
            fmt.add("DESCENT")
        elif n.endswith(".mpq"):
            fmt.add("MPQ")            # Diablo/Blizzard
    for m in magics:
        if m[:12] == b"KenSilverman":
            fmt.add("BUILD")
        elif m[:4] in (b"IWAD", b"PWAD"):
            fmt.add("WAD")
        elif m[:4] == b"MPQ\x1a":
            fmt.add("MPQ")
    return fmt


def main():
    paths = sorted(glob.glob(ROOT + "/*.dosz") + glob.glob(ROOT + "/*.zip"))
    out = {}
    for p in paths:
        base = os.path.basename(p)
        try:
            z = zipfile.ZipFile(p)
            infos = [i for i in z.infolist() if not i.is_dir()]
            names = [i.filename.rsplit("/", 1)[-1].lower() for i in infos]
            magics = []
            for i in sorted(infos, key=lambda i: -i.file_size)[:8]:
                try:
                    with z.open(i) as f:
                        magics.append(f.read(12))
                except Exception:
                    pass
            fmt = sorted(classify(names, magics)) or ["other"]
        except Exception as e:
            fmt = ["ERR:" + str(e)[:30]]
        out[base] = fmt

    by_fmt = Counter()
    for f in out.values():
        for x in f:
            by_fmt[x] += 1
    have_games = sorted(g for g, f in out.items() if HAVE & set(f))
    summary = {
        "total": len(out),
        "extractable_now": len(have_games),
        "by_format": dict(by_fmt.most_common()),
        "have_now": have_games,
        "all": out,
    }
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
