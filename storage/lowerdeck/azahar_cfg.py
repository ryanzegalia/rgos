# SPDX-License-Identifier: GPL-2.0-or-later
"""
azahar_cfg.py -- read/write Azahar's (Citra-fork, 3DS) sectioned qt-config.ini, the store behind
the lowerdeck Settings AZAHAR-class rows. Qt QSettings INI format, which differs from PPSSPP's ini:
  * bare "key=value" (NO spaces around =), lowercase true/false booleans;
  * EVERY key carries a companion "key\\default=true|false" line. When we set a value we ALSO set
    its "\\default" companion to false, mirroring the Qt frontend's "the user changed this" marker,
    so Azahar keeps our value instead of re-asserting its compiled default;
  * some values are "@Variant(...)" Qt-escaped blobs (init_time, render-thread delay, ...). We never
    address those keys; the file is read/written with errors="surrogateescape" so any byte
    round-trips verbatim and those lines are preserved untouched.

Azahar loads qt-config.ini at launch and rewrites it on exit, so a write here applies at the NEXT
launch (the row's "applies" copy says so) and we only write while Azahar is NOT running. The edit
is in place (the target key line within its section), atomic (temp + os.replace), and an
mtime-gated cache keeps the per-frame Settings-view reads cheap.
"""

import os

AZAHAR_INI = "/storage/.config/azahar/qt-config.ini"

_SEP = "="

# A few settings carry a legacy alias key the build still emits alongside the current one; we write
# BOTH (each with its \\default companion) so the value takes regardless of which key this Azahar
# build actually reads. Verified on-device 2026-07-09: use_vsync (current) + use_vsync_new (legacy)
# both live in [Renderer]; writing only one left VSync a no-op.  (section, key) -> (alias, ...)
_MIRROR = {
    ("Renderer", "use_vsync"): ("use_vsync_new",),
}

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
        with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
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


def get(section, key, path=AZAHAR_INI):
    """Current value (string) of [section] key, or None if absent."""
    return _refresh(path).get((section, key))


def _set_within(lines, section, key, value):
    """Replace [section] key=value in place (or insert at the section's end, creating the section
    at EOF if absent). Mutates `lines`."""
    new_line = key + _SEP + value
    in_section = False
    sec_start = sec_end = key_idx = -1
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            if in_section:                 # header AFTER our section -> it ends here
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
    elif sec_start >= 0:
        insert_at = sec_end if sec_end >= 0 else len(lines)
        while insert_at - 1 > sec_start and lines[insert_at - 1].strip() == "":
            insert_at -= 1
        lines.insert(insert_at, new_line)
    else:
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.append("[%s]" % section)
        lines.append(new_line)


def set_key(section, key, value, path=AZAHAR_INI):
    """Atomically set [section] key = value AND its "key\\default" companion to false (marking the
    value user-set), preserving every other line. Invalidates the cache."""
    global _cache_mtime
    value = str(value)
    try:
        with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    _set_within(lines, section, key, value)
    _set_within(lines, section, key + "\\default", "false")   # Qt "user changed it" marker
    for alias in _MIRROR.get((section, key), ()):             # keep legacy alias keys in lockstep
        _set_within(lines, section, alias, value)
        _set_within(lines, section, alias + "\\default", "false")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)
    _cache_mtime = None                    # force a reload on the next get()
