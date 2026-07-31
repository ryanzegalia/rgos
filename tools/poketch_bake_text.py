#!/usr/bin/env python3
"""Bake Poketch character maps -> storage/lowerdeck/poketch/data/charmaps.json

gen12: the standard GB Pokemon text encoding (identical enough R/B/Y/G/S/C for
       the name/nickname ranges we decode; 0x50 = terminator).
gen3:  parsed from pret/pokeemerald charmap.txt (pass its path as argv[1]).
gen4:  handled in decoder code; gen5 is UTF-16LE, no table needed.

Usage: python tools/poketch_bake_text.py <charmap-gen3.txt>
"""
import json
import os
import re
import sys

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                   "storage", "lowerdeck", "poketch", "data", "charmaps.json")

E_ACUTE = chr(0xE9)   # e-acute, kept out of source literals (mojibake guard)

# --- gen 1/2 ------------------------------------------------------------
G12 = {0x50: "\0", 0x7F: " ", 0x54: "POK" + E_ACUTE, 0x51: " ", 0x55: " ",
       0xE8: ".", 0xE3: "-", 0xE0: "'", 0xE1: "PK", 0xE2: "MN", 0xE6: "?",
       0xE7: "!", 0xE9: "&", 0xEF: "M", 0xF5: "F", 0xF4: ",", 0xF2: ".",
       0xF3: "/", 0xBA: E_ACUTE, 0x9A: "(", 0x9B: ")", 0x9C: ":", 0x9D: ";",
       0x9E: "[", 0x9F: "]", 0xE4: "'r", 0xE5: "'m", 0xD0: "'d", 0xD1: "'l",
       0xD2: "'m", 0xD3: "'r", 0xD4: "'s", 0xD5: "'t", 0xD6: "'v"}
for i in range(26):
    G12[0x80 + i] = chr(ord("A") + i)
    G12[0xA0 + i] = chr(ord("a") + i)
for i in range(10):
    G12[0xF6 + i] = chr(ord("0") + i)


def parse_gen3(path):
    """pret charmap.txt lines look like: 'A' = 0xBB (quoted char = hex byte)."""
    table = {}
    pat = re.compile(r"^'(.+?)'\s*=\s*([0-9A-Fa-f ]+)")
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = pat.match(line.strip())
            if not m:
                continue
            ch, val = m.group(1), m.group(2).split()
            if len(val) != 1:          # multi-byte sequences: not in names
                continue
            try:
                b = int(val[0], 16)
            except ValueError:
                continue
            if b not in table:         # first mapping wins
                table[b] = ch
    table[0xFF] = "\0"                 # EOS
    table[0x00] = " "
    table.setdefault(0xAE, "-")
    return table


def main():
    gen3 = {}
    if len(sys.argv) > 1 and os.path.exists(sys.argv[1]):
        gen3 = parse_gen3(sys.argv[1])
        print(f"gen3 charmap: {len(gen3)} entries")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"gen12": {str(k): v for k, v in G12.items()},
                   "gen3": {str(k): v for k, v in gen3.items()}},
                  f, ensure_ascii=True, separators=(",", ":"))
    print(f"wrote {OUT} ({os.path.getsize(OUT):,} bytes)")


if __name__ == "__main__":
    main()
