#!/usr/bin/env python3
# Hash every Pokemon rom on the card (No-Intro convention: hash the INNER file of zips).
# Output: JSON {stem: {sha1, md5, crc32, size, file}} on stdout.
import hashlib
import json
import os
import sys
import zipfile
import zlib

ROOTS = ["/storage/roms/gb", "/storage/roms/gbc", "/storage/roms/gba", "/storage/roms/nds"]
out = {}

def digest(fh):
    s1, m5, crc, size = hashlib.sha1(), hashlib.md5(), 0, 0
    while True:
        b = fh.read(1 << 20)
        if not b:
            break
        s1.update(b)
        m5.update(b)
        crc = zlib.crc32(b, crc)
        size += len(b)
    return s1.hexdigest(), m5.hexdigest(), "%08x" % (crc & 0xFFFFFFFF), size

for root in ROOTS:
    if not os.path.isdir(root):
        continue
    for fn in sorted(os.listdir(root)):
        if "pokemon" not in fn.lower():
            continue
        path = os.path.join(root, fn)
        if not os.path.isfile(path):
            continue
        stem = os.path.splitext(fn)[0]
        try:
            if fn.lower().endswith(".zip"):
                with zipfile.ZipFile(path) as z:
                    inner = max(z.infolist(), key=lambda i: i.file_size)
                    with z.open(inner) as fh:
                        sha1, md5, crc, size = digest(fh)
                    inner_name = inner.filename
            else:
                with open(path, "rb") as fh:
                    sha1, md5, crc, size = digest(fh)
                inner_name = fn
        except Exception as e:
            print("!! %s: %s" % (fn, e), file=sys.stderr)
            continue
        out[stem] = {"sha1": sha1, "md5": md5, "crc32": crc, "size": size,
                     "file": fn, "inner": inner_name}
        print("hashed %s (%d MB)" % (stem, size >> 20), file=sys.stderr)

json.dump(out, sys.stdout, indent=1, sort_keys=True)
