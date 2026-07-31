#!/usr/bin/env python3
"""Poketch ROM scanner -- build data/romindex.json so ANY rom (vanilla or hack)
resolves to a memory profile.

For every rom under the scanned roots (gb/gbc/gba/nds; zips are opened and the
inner rom member is used, matching RetroArch's content crc32):
  - crc32 + sha1 of the rom bytes
  - internal header: GB title / GBA gamecode+title / NDS gamecode+title
  - base-game detection: vanilla crc match first, else header gamecode
    (hacks keep their base cart code: BPRE=FireRed, BPEE=Emerald, ...),
    else header title, else filename heuristics.
Entries whose crc32 already sits in profiles.json ra_crc32 are skipped
(vanilla exact matches need no romindex row).

Usage:
  python tools/poketch_scan_roms.py <roms_root> [more roots...]
  (on device: python3 /storage/lowerdeck/poketch/../../tools/... -- normally
   run from the repo and the baked json deployed with the rest of poketch/)

Writes: storage/lowerdeck/poketch/data/romindex.json
"""
import binascii
import hashlib
import io
import json
import os
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("POKETCH_DATA") or os.path.join(
    HERE, "..", "storage", "lowerdeck", "poketch", "data")

ROM_EXTS = {".gb", ".gbc", ".gba", ".nds"}

# GBA cart gamecode -> base profile id
GBA_CODE = {"BPRE": "firered_us", "BPGE": "leafgreen_us", "BPEE": "emerald_us",
            "AXVE": "ruby_us", "AXPE": "sapphire_us"}
# NDS gamecode -> base profile id (USA codes)
NDS_CODE = {"ADAE": "diamond_us", "APAE": "pearl_us", "CPUE": "platinum_us",
            "IPKE": "heartgold_us", "IPGE": "soulsilver_us",
            "IRBO": "black_us", "IRAO": "white_us",
            "IREO": "black2_us", "IRDO": "white2_us"}
# GB/GBC internal title fragments -> base profile id
GB_TITLE = [("POKEMON RED", "red_blue_us"), ("POKEMON BLUE", "red_blue_us"),
            ("POKEMON YELLOW", "yellow_us"), ("PM_CRYSTAL", "crystal_us"),
            ("POKEMON_GLD", "gold_silver_us"), ("POKEMON_SLV", "gold_silver_us")]
# filename fallbacks (hacks whose headers were fully rewritten)
NAME_HINT = [("crystal clear", "crystal_us"), ("polished crystal", "crystal_us"),
             ("radical red", "firered_us"), ("unbound", "firered_us"),
             ("rogue", "emerald_us"), ("seaglass", "emerald_us"),
             ("theta emerald", "emerald_us"), ("inclement", "emerald_us"),
             ("run and bun", "emerald_us"), ("emerald", "emerald_us"),
             ("firered", "firered_us"), ("crystal", "crystal_us")]


def rom_bytes(path):
    """-> (bytes, inner_name) for plain roms and zip-wrapped roms."""
    if path.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(path) as z:
                for n in z.namelist():
                    if os.path.splitext(n)[1].lower() in ROM_EXTS:
                        return z.read(n), n
        except (zipfile.BadZipFile, OSError):
            return None, None
        return None, None
    try:
        with io.open(path, "rb") as f:
            return f.read(), os.path.basename(path)
    except OSError:
        return None, None


def header_info(data, ext):
    if ext == ".gba" and len(data) > 0xB0:
        title = data[0xA0:0xAC].decode("ascii", "replace").strip("\0 ")
        code = data[0xAC:0xB0].decode("ascii", "replace")
        return {"title": title, "code": code}
    if ext in (".gb", ".gbc") and len(data) > 0x150:
        title = data[0x134:0x144].decode("ascii", "replace").strip("\0 ")
        return {"title": title, "code": ""}
    if ext == ".nds" and len(data) > 0x160:
        title = data[0x00:0x0C].decode("ascii", "replace").strip("\0 ")
        code = data[0x0C:0x10].decode("ascii", "replace")
        return {"title": title, "code": code}
    return {"title": "", "code": ""}


def detect_profile(hdr, ext, fname):
    if ext == ".gba" and hdr["code"] in GBA_CODE:
        return GBA_CODE[hdr["code"]], "header-code"
    if ext == ".nds" and hdr["code"] in NDS_CODE:
        return NDS_CODE[hdr["code"]], "header-code"
    if ext in (".gb", ".gbc"):
        for frag, pid in GB_TITLE:
            if frag in hdr["title"].upper():
                return pid, "header-title"
    low = fname.lower()
    for frag, pid in NAME_HINT:
        if frag in low:
            return pid, "filename"
    return None, None


def main():
    roots = sys.argv[1:] or ["/storage/roms"]
    with open(os.path.join(DATA, "profiles.json"), encoding="utf-8") as f:
        vanilla_crc = set(json.load(f).get("ra_crc32", {}))
    out, skipped = {}, 0
    for root in roots:
        for dirp, _dirs, files in os.walk(root):
            sysdir = os.path.basename(dirp).lower()
            if sysdir not in ("gb", "gbc", "gba", "nds"):
                continue
            for fn in sorted(files):
                ext = os.path.splitext(fn)[1].lower()
                if ext not in ROM_EXTS and ext != ".zip":
                    continue
                if "pokemon" not in fn.lower() and "pkmn" not in fn.lower():
                    continue
                data, inner = rom_bytes(os.path.join(dirp, fn))
                if not data:
                    continue
                iext = os.path.splitext(inner)[1].lower()
                crc = f"{binascii.crc32(data) & 0xFFFFFFFF:08x}"
                if crc in vanilla_crc:
                    skipped += 1
                    continue
                hdr = header_info(data, iext)
                pid, how = detect_profile(hdr, iext, fn)
                if not pid:
                    continue
                is_hack = "(hack)" in fn.lower() or how == "filename"
                out[crc] = {
                    "profile": pid,
                    "label": os.path.splitext(fn)[0],
                    "status": "hack" if is_hack else "vanilla-alt",
                    "sha1": hashlib.sha1(data).hexdigest(),
                    "detect": how, "header": hdr, "file": fn,
                }
                print(f"{crc}  {pid:16s} [{how}] {fn}")
    path = os.path.join(DATA, "romindex.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"roms": out}, f, indent=1)
    print(f"\nwrote {path}: {len(out)} entries ({skipped} vanilla exact skipped)")


if __name__ == "__main__":
    main()
