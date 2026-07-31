#!/usr/bin/env python3
# Verify the card's Pokemon roms against the Hasheous signature DB (No-Intro et al):
# a byte-identical clean dump matches its known sha1; hacks/trims/bad dumps do not.
# Writes /storage/palpark/rom-verified.json {stem: {status, sha1, name}}.
#   verified  = hash matched a signature entry
#   modified  = hash unknown to the signature DB (hack / bad dump / trim)
#   (census still forces 'hack' for "(Hack)"-named saves; this file adds the proof layer)
import json
import os
import sys
import time
import urllib.request

SRC = "/tmp/rom-hashes.json"
DST = "/storage/palpark/rom-verified.json"
DAT = "/storage/palpark/rom-dat.json"   # baked No-Intro sha1 set (offline, complete)

roms = json.load(open(SRC))
dat = {}
try:
    dat = json.load(open(DAT))
    print("offline dat: %d sha1s" % len(dat), file=sys.stderr)
except Exception:
    print("offline dat missing - Hasheous only", file=sys.stderr)
out = {}
for stem, info in sorted(roms.items()):
    # offline first: the baked dat IS the catalog of every legitimate dump
    hit = dat.get(info["sha1"])
    if hit:
        out[stem] = {"status": "verified", "sha1": info["sha1"], "name": hit.get("name", "")}
        print("verified  %s (dat)" % stem, file=sys.stderr)
        continue
    url = "https://hasheous.org/api/v1/Lookup/ByHash/sha1/" + info["sha1"]
    status, name = "unknown", ""
    contact = os.environ.get("PALPARK_CONTACT", "")
    ua = "palpark-rom-verify/1.0 (personal handheld%s)" % (
        "; contact: " + contact if contact else "")
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            hit = json.loads(r.read().decode("utf-8"))
            status = "verified"
            name = hit.get("name") or ""
    except urllib.error.HTTPError as e:
        status = "modified" if e.code == 404 else "unknown"
    except Exception:
        # network down: the offline dat is the complete catalog for these
        # platforms, so a dat miss already means modified -- Hasheous only
        # upgrades edge cases (dumps known to other signature DBs).
        status = "modified" if dat else "unknown"
    out[stem] = {"status": status, "sha1": info["sha1"], "name": name}
    print("%-9s %s" % (status, stem), file=sys.stderr)
    time.sleep(0.4)

json.dump(out, open(DST, "w"), indent=1, sort_keys=True)
counts = {}
for v in out.values():
    counts[v["status"]] = counts.get(v["status"], 0) + 1
print(json.dumps({"written": DST, "counts": counts}))
