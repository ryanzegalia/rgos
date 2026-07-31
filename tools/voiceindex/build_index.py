#!/usr/bin/env python3
"""Build the shipped voice index from out/index_raw.jsonl.

Uses the DEVICE's exact spoken_form() (imported from voicesearch.py) so the index
keys line up perfectly with what the matcher computes at runtime. Output:
out/voiceindex.json(.gz) = {"v":1, "aliases": { spoken_form(title): [extra keys...] }}
where the value is every alias / pronunciation variant for that title MINUS the
title's own spoken form (which the device already derives from the game name).
"""
import os, sys, json, gzip

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.normpath(os.path.join(HERE, "..", "..", "storage", "lowerdeck")))
from voicesearch import spoken_form   # the SAME normaliser the device runs

RAW = os.path.join(HERE, "out", "index_raw.jsonl")
OUT_JSON = os.path.join(HERE, "out", "voiceindex.json")
OUT_GZ = os.path.join(HERE, "out", "voiceindex.json.gz")

def main():
    aliases = {}            # spoken_form(title) -> set(extra keys)
    n = 0
    for line in open(RAW, encoding="utf-8"):
        try:
            r = json.loads(line)
        except Exception:
            continue
        n += 1
        base = spoken_form(r["title"])
        if not base:
            continue
        extra = set()
        for cand in [r.get("spoken", "")] + list(r.get("aliases", [])):
            k = spoken_form(cand)
            if k and k != base and 1 < len(k) <= 40:
                extra.add(k)
        if extra:
            aliases.setdefault(base, set()).update(extra)
    # serialise (sorted lists for determinism)
    payload = {"v": 1, "aliases": {k: sorted(v) for k, v in sorted(aliases.items())}}
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    open(OUT_JSON, "w", encoding="utf-8").write(blob)
    with gzip.open(OUT_GZ, "wt", encoding="utf-8") as f:
        f.write(blob)
    total_keys = sum(len(v) for v in aliases.values())
    print("raw rows:        %d" % n)
    print("titles w/ alias: %d" % len(aliases))
    print("total alias keys:%d" % total_keys)
    print("json:  %.0f KB  -> %s" % (os.path.getsize(OUT_JSON) / 1024, OUT_JSON))
    print("gz:    %.0f KB  -> %s" % (os.path.getsize(OUT_GZ) / 1024, OUT_GZ))

if __name__ == "__main__":
    main()
