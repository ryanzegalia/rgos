# SPDX-License-Identifier: GPL-2.0-or-later
"""fx_seed_defaults.py -- ONE-SHOT: seed crowd-validated per-system shader defaults.

Writes <sys>.shaderset ONLY where the key is absent from system.cfg -- an explicit
value (including 'none') is somebody's pick and is never clobbered. A system is only
seeded when its ROM dir exists AND the preset file resolves under /tmp/shaders, so a
seeded default can never be a lying key.

Defaults (2026-07-07 research doc, KNULLI/Onion/muOS convergence + RGC guide):
  2D consoles  -> crt/zfast-crt.glslp   (cheapest good CRT; measured 60fps here)
  handheld LCD -> handheld/zfast-lcd.glslp (KNULLI's handheld default; 60fps here)

Deliberately NOT seeded:
  gb            -- already has a deliberate FX identity (DMG shell overlay); adding a
                   grid-ish shader risks doubling the shell art's baked pixel grid
  gbc/gba       -- carry explicit picks already (gbc=none is a pick)
  n64/dreamcast/psx -- 3D cores; shader cost unmeasured there (psx also has a pick)
  nds/psp/3ds/ports -- standalone/non-RA video paths, shaderset never read
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import syscfg  # noqa: E402

SHADER_ROOT = "/tmp/shaders"
ROM_ROOT = "/storage/roms"

ZFAST_CRT = "crt/zfast-crt.glslp"
ZFAST_LCD = "handheld/zfast-lcd.glslp"

SEED = {}
for _s in ("nes", "snes", "mastersystem", "segacd", "sega32x", "megadrive",
           "pcengine", "pcenginecd", "atari2600", "atari7800", "coleco",
           "intellivision", "vectrex"):
    SEED[_s] = ZFAST_CRT
for _s in ("atarilynx", "gamegear", "gamegearh", "wonderswan", "wonderswancolor",
           "ngp", "ngpc", "virtualboy"):
    SEED[_s] = ZFAST_LCD


def main():
    have = {}
    for ln in syscfg.read_lines():
        body = ln.rstrip("\r\n").strip()
        if body.startswith("#") or "=" not in body:
            continue
        k, v = body.split("=", 1)
        if k.strip().endswith(".shaderset"):
            have[k.strip()] = v.strip()      # duplicate keys: last wins, like the OS
    wrote, kept, skipped = [], [], []
    for sysname in sorted(SEED):
        preset = SEED[sysname]
        key = sysname + ".shaderset"
        if key in have:
            kept.append("%s=%s (existing pick, untouched)" % (key, have[key]))
            continue
        if not os.path.isdir(os.path.join(ROM_ROOT, sysname)):
            skipped.append("%s (no ROM dir)" % sysname)
            continue
        if not os.path.isfile(os.path.join(SHADER_ROOT, preset)):
            skipped.append("%s (preset missing: %s)" % (sysname, preset))
            continue
        syscfg.set_key(key, preset)
        wrote.append("%s=%s" % (key, preset))
    print("== fx_seed_defaults record ==")
    for tag, rows in (("WROTE", wrote), ("KEPT", kept), ("SKIPPED", skipped)):
        for r in rows:
            print("%s  %s" % (tag, r))
    print("== %d written, %d kept, %d skipped ==" % (len(wrote), len(kept), len(skipped)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
