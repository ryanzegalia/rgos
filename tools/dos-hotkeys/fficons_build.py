#!/usr/bin/env python3
"""ON-DEVICE stdlib BUILD-engine weapon-icon generator (no Pillow).
Handles Ken Silverman GRP, loose .ART, and Blood's RFF container (incl. the
XOR-crypt on registered directories). Reads staged assets; ships in rgOS.

  python3 fficons_build.py <game>     game in {duke, sw, blood, redneck}
"""
import struct, zlib, os, sys

STAGE = os.environ.get("FFICONS_STAGE", "/storage/lowerdeck/stage-assets")
OUTROOT = os.environ.get("FFICONS_OUT", "/storage/lowerdeck/strip-icons")

GAMES = {
    "redneck": {
        "art": ("grp", STAGE + "/redneck/REDNECK.GRP"),
        "pal": ("file", STAGE + "/redneck/PALETTE.DAT"),
        # TILES013 = HELD/viewmodel frames (hands in frame) -- Redneck's icon style.
        # slingblade = Rides Again weapon, no art in base RR -> key 7 text fallback.
        "tiles": {"1_crowbar": 3340, "2_shotgun": 3350, "3_rifle": 3380,
                  "4_dynamite": 3360, "5_crossbow": 3452, "6_ripsaw": 3395,
                  "8_bowling": 3427, "x_powderkeg": 3438},
    },
    "blood": {
        "art": ("dir", STAGE + "/blood"),
        "pal": ("rff", STAGE + "/blood/BLOOD.RFF", "BLOOD", "PAL"),
        # 1 = pitchfork (no pickup -> text). keys 2..0:
        "tiles": {"2_flare": 524, "3_sawedoff": 559, "4_tommy": 558,
                  "5_napalm": 526, "6_dynamite": 589, "7_spray": 618,
                  "8_tesla": 539, "9_lifeleech": 800, "0_voodoo": 525},
    },
}


def read_member(path, off, size):
    with open(path, "rb") as f:
        f.seek(off); return f.read(size)


def grp_dir(path):
    with open(path, "rb") as f:
        sig, n = struct.unpack("<12sI", f.read(16))
        assert sig == b"KenSilverman", sig
        ents = [struct.unpack("<12sI", f.read(16)) for _ in range(n)]
    off, idx = 16 + n * 16, {}
    for raw, sz in ents:
        idx[raw.rstrip(b"\x00").decode("ascii", "replace").upper()] = (off, sz)
        off += sz
    return idx


def rff_extract(path, base, ext):
    data = open(path, "rb").read()
    sig, ver = data[:4], struct.unpack_from("<H", data, 4)[0]
    fat_off, nfiles = struct.unpack_from("<II", data, 8)
    fat = bytearray(data[fat_off:fat_off + nfiles * 48])
    if ver >= 0x301:
        seed = fat_off & 0xFF
        for i in range(len(fat)):
            fat[i] ^= (seed + (i >> 1)) & 0xFF
    for k in range(nfiles):
        e = fat[k * 48:(k + 1) * 48]
        off, sz = struct.unpack_from("<II", e, 16)
        flags = e[32]
        ext3 = e[33:36].split(b"\x00")[0].decode("ascii", "replace")
        base8 = e[36:44].split(b"\x00")[0].decode("ascii", "replace")
        if base8.upper() == base.upper() and ext3.upper() == ext.upper():
            fdata = bytearray(data[off:off + sz])
            if flags & 0x10:                      # first 256 bytes encrypted, seed 0
                for i in range(min(256, len(fdata))):
                    fdata[i] ^= (i >> 1) & 0xFF
            return bytes(fdata)
    return None


def palette(cfg):
    kind = cfg["pal"][0]
    if kind == "file":
        pal = open(cfg["pal"][1], "rb").read()[:768]
    else:                                          # rff
        pal = rff_extract(cfg["pal"][1], cfg["pal"][2], cfg["pal"][3])[:768]
    if max(pal) > 63:                              # already 8-bit (Blood)
        conv = lambda c: c
    else:                                          # VGA 6-bit (Duke/SW/Redneck)
        conv = lambda c: (c << 2) | (c >> 4)
    return [(conv(pal[i * 3]), conv(pal[i * 3 + 1]), conv(pal[i * 3 + 2])) for i in range(256)]


def art_blob(cfg, artname, _cache={}):
    key = (cfg["art"], artname)
    if key in _cache:
        return _cache[key]
    kind, loc = cfg["art"][0], cfg["art"][1]
    if kind == "grp":
        idx = _cache.get(("grpdir", loc))
        if idx is None:
            idx = grp_dir(loc); _cache[("grpdir", loc)] = idx
        blob = read_member(loc, *idx[artname]) if artname in idx else None
    else:                                          # loose dir
        p = os.path.join(loc, artname)
        blob = open(p, "rb").read() if os.path.exists(p) else None
    _cache[key] = blob
    return blob


def load_art(blob):
    ver, ntiles, start, end = struct.unpack("<4i", blob[:16])
    N = end - start + 1
    p = 16
    sx = struct.unpack("<%dh" % N, blob[p:p + 2 * N]); p += 2 * N
    sy = struct.unpack("<%dh" % N, blob[p:p + 2 * N]); p += 2 * N
    p += 4 * N
    tiles, cur = {}, p
    for i in range(N):
        tiles[start + i] = (cur, sx[i], sy[i]); cur += sx[i] * sy[i]
    return tiles


def decode_tile(blob, off, w, h, pal):
    buf = bytearray(w * h * 4)
    k = off
    for x in range(w):                             # column-major
        base = x
        for y in range(h):
            v = blob[k]; k += 1
            if v != 255:
                r, g, b = pal[v]
                o = (y * w + x) * 4
                buf[o] = r; buf[o + 1] = g; buf[o + 2] = b; buf[o + 3] = 255
    return w, h, buf


def trim(w, h, buf):
    minx, miny, maxx, maxy = w, h, -1, -1
    for y in range(h):
        row = y * w
        for x in range(w):
            if buf[(row + x) * 4 + 3]:
                minx = min(minx, x); maxx = max(maxx, x)
                miny = min(miny, y); maxy = max(maxy, y)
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
        raw.append(0); raw += rgba[y * w * 4:(y + 1) * w * 4]
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        f.write(chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)))
        f.write(chunk(b"IDAT", zlib.compress(bytes(raw), 9)))
        f.write(chunk(b"IEND", b""))


def main():
    game = sys.argv[1]
    cfg = GAMES[game]
    pal = palette(cfg)
    out = os.path.join(OUTROOT, game)
    os.makedirs(out, exist_ok=True)
    print("%s:" % game)
    art_tiles = {}
    for slot, tn in cfg["tiles"].items():
        artname = "TILES%03d.ART" % (tn // 256)
        if artname not in art_tiles:
            blob = art_blob(cfg, artname)
            if blob is None:
                print("  %-13s tile %d -> %s MISSING" % (slot, tn, artname)); continue
            art_tiles[artname] = (blob, load_art(blob))
        blob, tmap = art_tiles[artname]
        if tn not in tmap:
            print("  %-13s tile %d not in %s" % (slot, tn, artname)); continue
        off, w, h = tmap[tn]
        if w <= 0 or h <= 0:
            print("  %-13s tile %d EMPTY (%dx%d)" % (slot, tn, w, h)); continue
        w, h, buf = trim(*decode_tile(blob, off, w, h, pal))
        write_png(os.path.join(out, slot + ".png"), w, h, buf)
        print("  %-13s tile %d (%s) %dx%d" % (slot, tn, artname, w, h))


main()
