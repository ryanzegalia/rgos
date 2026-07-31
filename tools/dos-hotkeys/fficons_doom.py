#!/usr/bin/env python3
"""ON-DEVICE weapon-icon generator -- STDLIB ONLY (no Pillow), so it can ship in
rgOS and regenerate icons on any user's device from THEIR OWN game files. We
distribute this code + the weapon-ID tables, never the sprites themselves.

Proof build: DOOM. Reads DOOM.WAD out of the user's /storage/roms/pc/DOOM zip,
decodes the 7 weapon viewmodel lumps, writes trimmed RGBA PNGs -- all with
struct + zlib + zipfile, nothing external.
"""
import zipfile, struct, zlib, os

ZIP = "/storage/roms/pc/DOOM (1993).zip"
OUT = "/storage/lowerdeck/strip-icons/doom"

# DOOM first-person viewmodel lumps -- the gun as you hold it reads better on a key
# than the floor pickup does. Lump IDs are the only thing shipped per game; the
# pixels all come from the player's own WAD.
WEAPONS = {"1_fists": "PUNGA0", "2_pistol": "PISGA0", "3_shotgun": "SHTGA0",
           "4_chaingun": "CHGGA0", "5_rocket": "MISGA0", "6_plasma": "PLSGA0",
           "7_bfg": "BFGGA0"}


def find_wad(zpath):
    z = zipfile.ZipFile(zpath)
    infos = [i for i in z.infolist() if not i.is_dir()]
    for i in infos:
        if i.filename.rsplit("/", 1)[-1].lower().endswith(".wad"):
            return z.read(i)
    for i in infos:                      # fallback: magic sniff
        with z.open(i) as f:
            if f.read(4) in (b"IWAD", b"PWAD"):
                return z.read(i)
    return None


def wad_dir(data):
    _, n, ofs = struct.unpack("<4sii", data[:12])
    lumps = {}
    for i in range(n):
        o = ofs + i * 16
        fp, sz = struct.unpack("<ii", data[o:o + 8])
        nm = data[o + 8:o + 16].split(b"\x00")[0].decode("ascii", "replace")
        lumps[nm] = (fp, sz)
    return lumps


def palette(data, lumps):
    p, _ = lumps["PLAYPAL"]
    pal = data[p:p + 768]
    return [(pal[i * 3], pal[i * 3 + 1], pal[i * 3 + 2]) for i in range(256)]


def decode_patch(data, lumps, name, pal):
    p, s = lumps[name]
    b = data[p:p + s]
    w, h, _, _ = struct.unpack("<hhhh", b[:8])
    cols = struct.unpack("<%di" % w, b[8:8 + 4 * w])
    buf = bytearray(w * h * 4)
    for x in range(w):
        ptr = cols[x]
        while True:
            td = b[ptr]; ptr += 1
            if td == 0xFF:
                break
            ln = b[ptr]; ptr += 2       # length, then skip 1 pad byte
            for yy in range(ln):
                idx = b[ptr]; ptr += 1
                Y = td + yy
                if 0 <= Y < h:
                    r, g, bl = pal[idx]
                    o = (Y * w + x) * 4
                    buf[o] = r; buf[o + 1] = g; buf[o + 2] = bl; buf[o + 3] = 255
            ptr += 1                     # trailing pad byte
    return w, h, buf


def trim(w, h, buf):
    minx, miny, maxx, maxy = w, h, -1, -1
    for y in range(h):
        row = y * w
        for x in range(w):
            if buf[(row + x) * 4 + 3]:
                if x < minx: minx = x
                if x > maxx: maxx = x
                if y < miny: miny = y
                if y > maxy: maxy = y
    if maxx < 0:
        return w, h, buf
    nw, nh = maxx - minx + 1, maxy - miny + 1
    nb = bytearray(nw * nh * 4)
    for y in range(nh):
        src = ((y + miny) * w + minx) * 4
        nb[y * nw * 4:(y + 1) * nw * 4] = buf[src:src + nw * 4]
    return nw, nh, nb


def write_png(path, w, h, rgba):
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        raw += rgba[y * w * 4:(y + 1) * w * 4]
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        f.write(chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)))
        f.write(chunk(b"IDAT", zlib.compress(bytes(raw), 9)))
        f.write(chunk(b"IEND", b""))


def main():
    os.makedirs(OUT, exist_ok=True)
    data = find_wad(ZIP)
    if not data:
        print("no WAD found in", ZIP); return
    lumps = wad_dir(data)
    pal = palette(data, lumps)
    print("WAD: %d lumps" % len(lumps))
    for slot, lump in WEAPONS.items():
        if lump not in lumps:
            print("  %-11s %-7s MISSING" % (slot, lump)); continue
        w, h, buf = decode_patch(data, lumps, lump, pal)
        w, h, buf = trim(w, h, buf)
        write_png(os.path.join(OUT, slot + ".png"), w, h, buf)
        print("  %-11s %-7s %dx%d" % (slot, lump, w, h))
    print("wrote ->", OUT)


main()
