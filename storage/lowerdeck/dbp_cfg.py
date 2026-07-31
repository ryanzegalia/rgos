# SPDX-License-Identifier: GPL-2.0-or-later
"""dbp_cfg.py -- DOSBox-pure core-option accessor for the lowerdeck Settings.

RetroArch option precedence (learned the hard way 07-12): a per-core file
`config/DOSBox-pure/DOSBox-pure.opt` OVERRIDES the global
`retroarch-core-options.cfg` -- a stale .opt silently masked weeks of global
writes. So: reads prefer the .opt; writes go to BOTH files so the story stays
coherent whichever one RA consults. If no .opt exists we deliberately do NOT
create one (a fresh .opt would newly mask every OTHER global option).

Values are RA cfg-style lines: key = "value". Options are read by the core at
content load -> every row here honestly applies "on the next DOS game launch".
"""
import os

OPT = "/storage/.config/retroarch/config/DOSBox-pure/DOSBox-pure.opt"
GLOBAL = "/storage/.config/retroarch/retroarch-core-options.cfg"


def _read_key(path, key):
    try:
        with open(path) as f:
            for ln in f:
                if ln.startswith(key + " ") or ln.startswith(key + "="):
                    return ln.split("=", 1)[1].strip().strip('"')
    except OSError:
        return None
    return None


def _write_key(path, key, value):
    try:
        with open(path) as f:
            lines = f.readlines()
    except OSError:
        return False
    out, hit = [], False
    for ln in lines:
        if ln.startswith(key + " ") or ln.startswith(key + "="):
            out.append('%s = "%s"\n' % (key, value))
            hit = True
        else:
            out.append(ln)
    if not hit:
        out.append('%s = "%s"\n' % (key, value))
    with open(path, "w") as f:
        f.writelines(out)
    return True


def get(key):
    """Effective value: the per-core .opt wins when present, else the global."""
    v = _read_key(OPT, key)
    return v if v is not None else _read_key(GLOBAL, key)


def set_key(key, value):
    """Write BOTH stores (.opt only if it already exists -- see module doc)."""
    if os.path.exists(OPT):
        _write_key(OPT, key, value)
    _write_key(GLOBAL, key, value)
