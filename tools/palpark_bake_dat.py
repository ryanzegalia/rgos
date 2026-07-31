#!/usr/bin/env python3
# Bake the offline ROM-verification dat: every No-Intro sha1 for GB/GBC/GBA/NDS,
# from the libretro-database mirrors -> tools/palpark-rom-dat.json (deploy to
# /storage/palpark/rom-dat.json). ~16k entries / ~1.8MB; the complete catalog of
# legitimate dumps for every platform Pal Park banks, Pokemon and otherwise.
# Run on the workstation (network); re-run when No-Intro revs matter.
import json
import os
import re
import urllib.request

BASE = "https://raw.githubusercontent.com/libretro/libretro-database/master/metadat/no-intro/"
PLATS = {
    "Nintendo - Game Boy": "gb",
    "Nintendo - Game Boy Color": "gbc",
    "Nintendo - Game Boy Advance": "gba",
    "Nintendo - Nintendo DS": "nds",
}
RX = re.compile(r'rom \( name "([^"]+)".*?sha1 ([0-9A-Fa-f]{40})')

out = {}
for name, sys_slug in PLATS.items():
    url = BASE + urllib.request.quote(name) + ".dat"
    with urllib.request.urlopen(url, timeout=90) as r:
        text = r.read().decode("utf-8", "replace")
    n = 0
    for line in text.splitlines():
        m = RX.search(line)
        if m:
            out[m.group(2).lower()] = {"name": m.group(1).rsplit(".", 1)[0], "sys": sys_slug}
            n += 1
    print(f"{sys_slug}: {n} entries")

dst = os.path.join(os.path.dirname(os.path.abspath(__file__)), "palpark-rom-dat.json")
json.dump(out, open(dst, "w"), separators=(",", ":"))
print(f"{dst}: {len(out)} sha1s, {os.path.getsize(dst) >> 10} KB")