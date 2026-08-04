#!/usr/bin/env python3
# ds_ram_dump.py -- dump the live 4 MB DS Main RAM of the running DraStic to a file.
# Read-only (attaches via /proc/<pid>/mem like ds_ram_gate.py, which it imports).
# Usage: python3 ds_ram_dump.py <outfile.bin>
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ds_ram_gate import (DS_MAIN_RAM_SIZE, HDR_LEN, HDR_PHYS_OFF, find_drastic_pids,
                         looks_like_ds_header, parse_anon_rw_regions, read_mem,
                         read_rom_header_and_arm9, rom_path_of)


def locate(pid):
    """Return (mem_fd, base_va, gamecode) of DS Main RAM, or None."""
    rom = rom_path_of(pid)
    want_hdr = None
    if rom and os.path.exists(rom):
        got = read_rom_header_and_arm9(rom)
        if got:
            want_hdr = got[0]
    fd = os.open(f"/proc/{pid}/mem", os.O_RDONLY)
    needle = want_hdr[0x00:0x40] if want_hdr else None
    found = []
    for (a, b, _tag) in parse_anon_rw_regions(pid, DS_MAIN_RAM_SIZE):
        data = read_mem(fd, a, b - a)
        n = len(data)
        cand = []
        if needle:
            pos = 0
            while True:
                i = data.find(needle, pos)
                if i < 0:
                    break
                pos = i + 1
                if i - HDR_PHYS_OFF >= 0:
                    cand.append(i)
        else:
            for m in range(0, n, DS_MAIN_RAM_SIZE):
                if m + HDR_PHYS_OFF + HDR_LEN <= n:
                    cand.append(m + HDR_PHYS_OFF)
        for hoff in cand:
            win = data[hoff:hoff + HDR_LEN]
            if not looks_like_ds_header(win):
                continue
            if want_hdr and win[0x0C:0x10] != want_hdr[0x0C:0x10]:
                continue
            base = a + (hoff - HDR_PHYS_OFF)
            score = (base % 4096 == 0) * 2 + (hoff == HDR_PHYS_OFF)
            found.append((score, base, win[0x0C:0x10].decode("ascii", "replace")))
    if found:
        found.sort(reverse=True)
        return fd, found[0][1], found[0][2]
    os.close(fd)
    return None


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: ds_ram_dump.py <outfile.bin>")
    pids = find_drastic_pids()
    if not pids:
        sys.exit("FAIL: no running drastic")
    pids = sorted(pids, key=lambda p: len(parse_anon_rw_regions(p, DS_MAIN_RAM_SIZE)),
                  reverse=True)
    got = locate(pids[0])
    if not got:
        sys.exit("FAIL: DS Main RAM not located")
    fd, base, gc = got
    ram = os.pread(fd, DS_MAIN_RAM_SIZE, base)
    os.close(fd)
    with open(sys.argv[1], "wb") as f:
        f.write(ram)
    print(f"OK pid={pids[0]} gamecode={gc} base=0x{base:012X} "
          f"wrote {len(ram)} bytes -> {sys.argv[1]}")


if __name__ == "__main__":
    main()
