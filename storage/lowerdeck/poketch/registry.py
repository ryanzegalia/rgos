#!/usr/bin/env python3
"""Poketch game registry -- which running game is this, and which profile reads it.

Resolution order (RetroArch):  crc32 exact -> romindex sha1/crc -> name fuzzy.
Resolution order (DraStic):    NDS gamecode -> romindex (rom path sha1).

A profile = {id, era, game, device (header brand), decoder, addrs{...}, verified}.
Vanilla profiles ship in data/profiles.json. ROM hacks resolve through
data/romindex.json (built by tools/poketch_scan_roms.py) onto a base profile;
every attach runs a live sanity probe, and probe results persist to
/storage/poketch/verified.json so a hack that reads clean stops being "unverified".
"""
import json
import os

_here = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = "/storage/poketch"
_reg = None
_romidx = None

_E = chr(0xE9)   # e-acute (kept out of literals for the mojibake guard)
DEVICE_BY_ERA = {1: "POK" + _E + "DEX", 2: "POK" + _E + "GEAR",
                 3: "POK" + _E + "NAV", 4: "POK" + _E + "TCH", 5: "C-GEAR"}


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def registry():
    global _reg
    if _reg is None:
        _reg = _load_json(os.path.join(_here, "data", "profiles.json"), {})
    return _reg


def romindex():
    global _romidx
    if _romidx is None:
        _romidx = _load_json(os.path.join(_here, "data", "romindex.json"),
                             {"roms": {}})
    return _romidx


def _verified_store():
    return _load_json(os.path.join(STATE_DIR, "verified.json"), {})


def mark_verified(key, ok):
    os.makedirs(STATE_DIR, exist_ok=True)
    store = _verified_store()
    store[key] = bool(ok)
    tmp = os.path.join(STATE_DIR, "verified.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f)
    os.replace(tmp, os.path.join(STATE_DIR, "verified.json"))


def profile_by_id(pid):
    p = registry().get("profiles", {}).get(pid)
    if p is not None:
        p = dict(p)
        p["id"] = pid
        p.setdefault("device", DEVICE_BY_ERA.get(p.get("era", 0),
                                                 DEVICE_BY_ERA[1]))
    return p


def _finish(p, label, quality, vkey):
    if p is None:
        return None
    p["label"] = label or p.get("game", p["id"])
    p["match"] = quality                       # exact | hack | fuzzy
    p["vkey"] = vkey                           # persistence key for probe result
    p["verified"] = bool(_verified_store().get(vkey, quality == "exact"))
    return p


def resolve_ra(status):
    """status = RAClient.get_status() dict. -> profile | None."""
    if not status or status.get("state") in (None, "CONTENTLESS"):
        return None
    crc = ""
    if status.get("crc32"):
        crc = status["crc32"].lower().replace("0x", "").rjust(8, "0")
    content = status.get("content") or ""
    reg = registry()
    if crc and crc in reg.get("ra_crc32", {}):
        pid = reg["ra_crc32"][crc]
        return _finish(profile_by_id(pid), None, "exact", pid)
    hit = romindex().get("roms", {}).get(crc)
    if hit:
        p = profile_by_id(hit["profile"])
        return _finish(p, hit.get("label"), hit.get("status", "hack"), crc)
    low = content.lower()
    for needle, pid in reg.get("ra_name", []):
        if needle in low:
            return _finish(profile_by_id(pid), content, "fuzzy", crc or low)
    return None


def resolve_ds(gamecode, rom_path=None):
    reg = registry()
    pid = reg.get("ds_gamecode", {}).get(gamecode)
    if pid:
        return _finish(profile_by_id(pid), None, "exact", pid)
    if rom_path:
        base = os.path.basename(rom_path).lower()
        for needle, pid in reg.get("ds_name", []):
            if needle in base:
                return _finish(profile_by_id(pid), os.path.basename(rom_path),
                               "hack", gamecode or base)
    return None
