# SPDX-License-Identifier: GPL-2.0-or-later
"""
drastic_cfg.py -- read/write DraStic's OWN settings file (drastic.cfg), the store behind the
lowerdeck Settings DRASTIC-class rows. Separate from syscfg.py (which owns ROCKNIX system.cfg).

DraStic reads drastic.cfg only at game launch and has no hot-reload, so a write here applies at
the NEXT launch (the row's "applies" copy says so). The launcher-managed keys
(hires_3d / threaded_3d / fix_main_2d_screen) are NOT written here -- the launcher sed-rewrites
them from system.cfg nds.* every launch, so those route through syscfg as nds.<key>
(settings_model store="sys"); writing them here would just be clobbered.

Format is plain "key = value", one per line. The controls_a[...] / controls_b[...] input-map
lines are left strictly untouched (we never address a bracketed key). Writes are atomic
(temp + os.replace) so a concurrent DraStic launch can never read a half-written file. An
mtime-gated module cache keeps the per-frame reads in the Settings view cheap.
"""

import os

DRASTIC_CFG = "/storage/.config/drastic/config/drastic.cfg"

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
    out = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if _SEP not in line:
                    continue
                k, _, v = line.partition(_SEP)
                k = k.strip()
                if not k or "[" in k:          # skip controls_a[...] / controls_b[...] input maps
                    continue
                out[k] = v.strip()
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


def get(key, path=DRASTIC_CFG):
    """Current value of `key` (string), or None if the file lacks it."""
    return _refresh(path).get(key)


def snapshot(path=DRASTIC_CFG):
    """A dict copy of every non-bracketed key (mtime-cached)."""
    return dict(_refresh(path))


def set_key(key, value, path=DRASTIC_CFG):
    """Atomically set `key = value`, preserving every other line (incl. the controls_* maps).
    Replaces the existing `key = ...` line in place, or appends one if absent. Invalidates the
    cache so the next get() reflects the write."""
    global _cache_mtime
    value = str(value)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    new_line = key + _SEP + value
    found = False
    for i, line in enumerate(lines):
        if _SEP in line and line.split(_SEP, 1)[0].strip() == key:
            lines[i] = new_line
            found = True
            break
    if not found:
        lines.append(new_line)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)
    _cache_mtime = None        # force a reload on the next get()
