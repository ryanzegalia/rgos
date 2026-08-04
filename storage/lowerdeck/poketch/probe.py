#!/usr/bin/env python3
"""Poketch device probe -- attach to the running game ONCE and print the
decoded snapshot as JSON. UI-independent verification + hack profiling.

Usage (on the RG DS):
  python3 /storage/lowerdeck/poketch/probe.py            # one snapshot
  python3 /storage/lowerdeck/poketch/probe.py --watch    # 2s loop, compact
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import registry
from decoders import decode
from readers import RAClient, DrasticGate


def attach():
    ds = DrasticGate()
    if ds.attach():
        prof = registry.resolve_ds(ds.gamecode, ds.rom_path())
        if prof:
            return prof, "ds", lambda a, n: ds.read_bus(a, n), \
                f"drastic gamecode={ds.gamecode} base=0x{ds.base:X}"
        return None, "ds", None, f"drastic {ds.gamecode}: no profile"
    ra = RAClient()
    st = ra.get_status()
    if not st:
        return None, "", None, "retroarch not reachable"
    if st.get("state") not in ("PLAYING", "PAUSED"):
        return None, "ra", None, f"retroarch state={st.get('state')}"
    prof = registry.resolve_ra(st)
    if not prof:
        return None, "ra", None, f"no profile for {st}"
    era = prof.get("era", 1)
    read = (lambda a, n: ra.read_bus(a, n)) if era == 3 else \
        (lambda a, n: ra.read_wram(a, n))
    return prof, "ra", read, f"retroarch {st.get('content')} crc={st.get('crc32')}"


def compact(snap):
    out = {"profile": snap.get("profile"), "in_battle": snap.get("in_battle"),
           "party": ["%s L%d %d/%d%s" % (m.get("nick") or m["name"], m["level"],
                                         m["hp"], m["max_hp"],
                                         " SHINY" if m["shiny"] else "")
                     for m in snap.get("party", [])],
           "enemy": ["%s L%d %d/%d ivs=%s%s" % (m["name"], m["level"], m["hp"],
                                                m["max_hp"], m.get("ivs"),
                                                " SHINY" if m["shiny"] else "")
                     for m in snap.get("enemy", [])],
           "trainer": snap.get("trainer"), "overworld": snap.get("overworld"),
           "dex": snap.get("dex"), "daycare": snap.get("daycare")}
    return out


def main():
    prof, src, read, info = attach()
    print(f"# {info}", file=sys.stderr)
    if prof is None:
        sys.exit(2)
    print(f"# profile={prof['id']} era={prof['era']} match={prof.get('match')}",
          file=sys.stderr)
    watch = "--watch" in sys.argv
    while True:
        snap = decode(read, prof)
        if watch:
            print(json.dumps(compact(snap) if snap.get("ok") else snap))
            sys.stdout.flush()
            time.sleep(2)
        else:
            print(json.dumps(snap if "--full" in sys.argv else compact(snap),
                             indent=1, default=str))
            return


if __name__ == "__main__":
    main()
