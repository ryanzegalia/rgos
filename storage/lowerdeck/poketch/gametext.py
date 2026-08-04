#!/usr/bin/env python3
"""Poketch in-game text decoding (nicknames, OT names) per era.

gen 1/2 + gen 3 tables come from data/charmaps.json (baked from pret).
gen 5 is UTF-16LE with 0xFFFF terminator.
gen 4 uses a proprietary 16-bit table; we decode the common windows
(digits, upper, lower, space) and fall back to '?' -- enough for names.
"""
import json
import os

_here = os.path.dirname(os.path.abspath(__file__))
_maps = None


def _load():
    global _maps
    if _maps is None:
        with open(os.path.join(_here, "data", "charmaps.json"),
                  encoding="utf-8") as f:
            raw = json.load(f)
        _maps = {k: {int(b): ch for b, ch in v.items()} for k, v in raw.items()}
    return _maps


def gen12(buf):
    t = _load()["gen12"]
    out = []
    for b in buf:
        ch = t.get(b)
        if ch == "\0" or b == 0x50:
            break
        out.append(ch if ch else "?")
    return "".join(out).strip()


def gen3(buf):
    t = _load()["gen3"]
    out = []
    for b in buf:
        if b == 0xFF:
            break
        ch = t.get(b)
        out.append(ch if ch else "?")
    return "".join(out).strip()


# gen 4 proprietary table: the windows we care about for names.
# 0x0121..0x012A = '0'..'9', 0x012B..0x0144 = 'A'..'Z',
# 0x0145..0x015E = 'a'..'z', 0x01DE = ' ' (also 0xE001..).  Verified against
# pokebot-nds/ProjectPokemon gen-4 text docs; anything else renders '?'.
def gen4(buf):
    out = []
    for i in range(0, len(buf) - 1, 2):
        v = buf[i] | (buf[i + 1] << 8)
        if v in (0xFFFF, 0x0000):
            break
        if 0x0121 <= v <= 0x012A:
            out.append(chr(ord("0") + v - 0x0121))
        elif 0x012B <= v <= 0x0144:
            out.append(chr(ord("A") + v - 0x012B))
        elif 0x0145 <= v <= 0x015E:
            out.append(chr(ord("a") + v - 0x0145))
        elif v == 0x01DE:
            out.append(" ")
        else:
            out.append("?")
    return "".join(out).strip()


def gen5(buf):
    out = []
    for i in range(0, len(buf) - 1, 2):
        v = buf[i] | (buf[i + 1] << 8)
        if v == 0xFFFF:
            break
        try:
            out.append(chr(v))
        except ValueError:
            out.append("?")
    return "".join(out).strip()


def decode(era, buf):
    if buf is None:
        return ""
    if era <= 2:
        return gen12(buf)
    if era == 3:
        return gen3(buf)
    if era == 4:
        return gen4(buf)
    return gen5(buf)