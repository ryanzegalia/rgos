# SPDX-License-Identifier: GPL-2.0-or-later
"""
ppsspp_cfg.py -- read/write PPSSPP's sectioned ppsspp.ini, the store behind the lowerdeck Settings
PPSSPP-class rows. Separate from syscfg.py (ROCKNIX system.cfg) and drastic_cfg.py (DraStic's flat
config): PPSSPP's ini is INI-sectioned ("[Graphics]", "[Sound]", ...) with "Key = Value" lines and
True/False booleans, so a row addresses a (section, key) pair (the section rides in Row.store).

PPSSPP loads its ini at launch and rewrites the whole file on exit, so a write here applies at the
NEXT launch (the row's "applies" copy says so) and survives because PPSSPP re-serializes the value
it loaded. We therefore only write while PPSSPP is NOT running (between games). The edit is in
place: the target "Key = " line within the target section is replaced, everything else (other
sections, keys, comments, ordering) preserved. Writes are atomic (temp + os.replace). An
mtime-gated module cache keeps the per-frame reads in the Settings view cheap.
"""

import os

PPSSPP_INI = "/storage/.config/ppsspp/PSP/SYSTEM/ppsspp.ini"

_SEP = " = "

_cache = {}
_cache_mtime = None
_cache_path = None


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _parse(path):
    out = {}                       # (section, key) -> value
    section = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if s.startswith("[") and s.endswith("]"):
                    section = s[1:-1]
                    continue
                if not s or s.startswith("#") or s.startswith(";"):
                    continue
                if _SEP in line:
                    k, _, v = line.partition(_SEP)
                    out[(section, k.strip())] = v.strip()
    except OSError:
        pass
    return out


def _refresh(path):
    global _cache, _cache_mtime, _cache_path
    m = _mtime(path)
    if path != _cache_path or m != _cache_mtime:
        _cache = _parse(path)
        _cache_mtime = m
        _cache_path = path
    return _cache


def get(section, key, path=PPSSPP_INI):
    """Current value (string) of [section] key, or None if absent."""
    return _refresh(path).get((section, key))


def set_key(section, key, value, path=PPSSPP_INI):
    """Atomically set [section] key = value, preserving every other line. Replaces the existing
    key line WITHIN the section; if the key is absent it is inserted at the end of the section
    (the section is created at EOF if it does not exist). Invalidates the cache."""
    global _cache_mtime
    value = str(value)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    new_line = key + _SEP + value
    in_section = False
    sec_start = sec_end = key_idx = -1
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            if in_section:                 # reached the header AFTER our section -> it ends here
                sec_end = i
                break
            in_section = (s[1:-1] == section)
            if in_section:
                sec_start = i
            continue
        if in_section and _SEP in line and line.partition(_SEP)[0].strip() == key:
            key_idx = i
            break
    if key_idx >= 0:
        lines[key_idx] = new_line
    elif sec_start >= 0:                    # section exists, key absent -> insert at its end
        insert_at = sec_end if sec_end >= 0 else len(lines)
        while insert_at - 1 > sec_start and lines[insert_at - 1].strip() == "":
            insert_at -= 1                  # skip trailing blank lines inside the section
        lines.insert(insert_at, new_line)
    else:                                  # section absent -> append a fresh section
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.append("[%s]" % section)
        lines.append(new_line)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)
    _cache_mtime = None                    # force a reload on the next get()
