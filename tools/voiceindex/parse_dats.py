#!/usr/bin/env python3
"""Parse Retool 1G1R (English) DATs -> unique title universe for the voice index.

Source: Y:/emulation/dats/retool-output/ (Retool output = already 1G1R + English-
filtered + de-duped). We pick ONE preferred DAT per gaming system (right variant,
no e-Reader/Multiboot/PSN/dev-kit noise), strip trailing region/version tags from
each ROM name, and de-dupe to base titles. Output: out/titles.json [{es,title}].
"""
import os, re, json, glob
import xml.etree.ElementTree as ET

DAT_DIR = os.environ.get("DAT_DIR", r"Y:/emulation/dats/retool-output")
OUT = os.path.join(os.path.dirname(__file__), "out", "titles.json")

# (regex matching the ONE preferred DAT filename, es-system name).
# `\(2` = "followed by a date-paren" -> the main set, excluding qualifier variants.
SYSTEMS = [
    (r"^Nintendo - Nintendo Entertainment System \(Headerless\)", "nes"),
    (r"^Nintendo - Super Nintendo Entertainment System \(2", "snes"),
    (r"^Nintendo - Nintendo 64 \(BigEndian\)", "n64"),
    (r"^Nintendo - Game Boy \(2", "gb"),
    (r"^Nintendo - Game Boy Color \(2", "gbc"),
    (r"^Nintendo - Game Boy Advance \(2", "gba"),
    (r"^Nintendo - Nintendo DS \(Decrypted\)", "nds"),
    (r"^Nintendo - Nintendo 3DS \(Decrypted\)", "3ds"),
    (r"^Nintendo - GameCube \(2", "gamecube"),
    (r"^Nintendo - Virtual Boy \(2", "virtualboy"),
    (r"^Nintendo - Pokemon Mini \(2", "pokemini"),
    (r"^Nintendo - Game & Watch \(2", "gameandwatch"),
    (r"^Sega - Mega Drive - Genesis \(2", "megadrive"),
    (r"^Sega - Master System - Mark III \(2", "mastersystem"),
    (r"^Sega - Game Gear \(2", "gamegear"),
    (r"^Sega - 32X \(2", "sega32x"),
    (r"^Sega - Mega CD & Sega CD \(2", "segacd"),
    (r"^Sega - Saturn \(2", "saturn"),
    (r"^Sega - Dreamcast \(2", "dreamcast"),
    (r"^Sega - SG-1000 - SC-3000 \(2", "sg1000"),
    (r"^Sony - PlayStation \(2", "psx"),
    (r"^Sony - PlayStation 2 \(2", "ps2"),
    (r"^Sony - PlayStation 3 \(2", "ps3"),
    (r"^Sony - PlayStation Portable \(2", "psp"),
    (r"^Atari - Atari 2600 \(2", "atari2600"),
    (r"^Atari - Atari 5200 \(2", "atari5200"),
    (r"^Atari - Atari 7800 \(BIN\)", "atari7800"),
    (r"^Atari - Atari Lynx \(LYX\)", "atarilynx"),
    (r"^Atari - Atari Jaguar \(ROM\)", "atarijaguar"),
    (r"^NEC - PC Engine - TurboGrafx-16 \(2", "pcengine"),
    (r"^NEC - PC Engine CD & TurboGrafx CD", "pcenginecd"),
    (r"^NEC - PC Engine SuperGrafx \(2", "supergrafx"),
    (r"^SNK - NeoGeo Pocket \(2", "ngp"),
    (r"^SNK - NeoGeo Pocket Color \(2", "ngpc"),
    (r"^Bandai - WonderSwan \(2", "wonderswan"),
    (r"^Bandai - WonderSwan Color \(2", "wonderswancolor"),
    (r"^Coleco - ColecoVision \(2", "colecovision"),
    (r"^Mattel - Intellivision \(2", "intellivision"),
    (r"^GCE - Vectrex \(2", "vectrex"),
    (r"^Magnavox - Odyssey 2 \(2", "odyssey2"),
    (r"^Watara - Supervision \(2", "supervision"),
]

_TAGS = re.compile(r"\s*[\(\[][^\(\)\[\]]*[\)\]]\s*$")   # one trailing (..)/[..] group

def base_title(name):
    prev = None
    while name != prev:                # strip ALL trailing tag groups
        prev = name
        name = _TAGS.sub("", name).strip()
    return name

def pick_dat(files, pat):
    rx = re.compile(pat)
    hits = sorted(f for f in files if rx.search(os.path.basename(f)))
    return hits[0] if hits else None   # 3x disc dupes are identical -> first

def parse_dat(path):
    titles = set()
    try:
        root = ET.parse(path).getroot()
    except Exception as e:
        print("  PARSE FAIL %s: %s" % (os.path.basename(path), e))
        return titles
    for g in root.iter("game"):
        name = g.get("name") or (g.findtext("description") or "")
        t = base_title(name.strip())
        if t and not t.lower().startswith("[bios]"):
            titles.add(t)
    return titles

def main():
    files = glob.glob(os.path.join(DAT_DIR, "*.dat"))
    print("retool DATs available: %d" % len(files))
    out = []
    grand = 0
    for pat, es in SYSTEMS:
        dat = pick_dat(files, pat)
        if not dat:
            print("  !! NO MATCH for %-14s (%s)" % (es, pat))
            continue
        titles = parse_dat(dat)
        grand += len(titles)
        print("  %-14s %5d titles   <- %s" % (es, len(titles), os.path.basename(dat)[:60]))
        for t in sorted(titles):
            out.append({"es": es, "title": t})
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    sz = os.path.getsize(OUT)
    print("\nTOTAL %d titles across %d systems -> %s (%.1f KB)" %
          (grand, len(SYSTEMS), OUT, sz / 1024))

if __name__ == "__main__":
    main()
