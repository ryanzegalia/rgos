#!/usr/bin/env python3
"""ON-DEVICE stdlib WAD weapon-icon generator (no Pillow). Generalized over
id-tech-1 games -- same decoder, per-game lump tables (the only thing shipped).

  python3 fficons_wad.py <game>            # extract that game's weapon icons
  python3 fficons_wad.py <game> lumps STR  # list lumps containing STR (verify/explore)
"""
import zipfile, struct, zlib, os, sys

PC = os.environ.get("FFICONS_PC", "/storage/roms/pc")
OUTROOT = os.environ.get("FFICONS_OUT", "/storage/lowerdeck/strip-icons")

GAMES = {
    "doom": {"zip": "DOOM (1993).zip", "weapons": {
        "1_fists": "PUNGA0", "2_pistol": "PISGA0", "3_shotgun": "SHTGA0",
        "4_chaingun": "CHGGA0", "5_rocket": "MISGA0", "6_plasma": "PLSGA0", "7_bfg": "BFGGA0"}},
    "heretic": {"zip": "Heretic (1994).zip", "weapons": {   # first-person ready frames
        "1_staff": "STFFA0", "2_wand": "GWNDA0", "3_crossbow": "CRBWA0", "4_dragonclaw": "BLSRA0",
        "5_hellstaff": "HRODA0", "6_phoenix": "PHNXA0", "7_firemace": "MACEA0"}},
    "hexen": {"zip": "Hexen - Beyond Heretic (1995).zip", "weapons": {  # Fighter class
        "1_fist": "FPCHA0", "2_axe": "FAXEA0", "3_hammer": "FHMRA0", "4_quietus": "FSRDA0"}},
    # ROTT is WAD-contained but NOT doom-format: patch_t = 10B header (origsize,w,h,
    # loff,toff int16) + uint16 colofs[w]; posts = (top,count,pixels) NO pads, 0xFF ends.
    # Palette lump = "PAL" (pre-shifted 8-bit). P_* lumps are VOC SOUNDS, not pickups.
    # Strip keys: 1 pistol / 2 dual / 3 machine / 4 missile. Dual pistols have no single
    # sprite (game draws two singles) -> composite pair. KNIFE1..10 = unused leftovers.
    "rott": {"zip": "Rise of the Triad - Dark War (1994).zip", "format": "rott", "pal": "PAL",
             "weapons": {"1_pistol": "BMPIST1", "2_dual": ("LMPIST1", "RMPIST1"),
                         "3_mp40": "MP401", "4_missile": "BAZOOKA1"}},
}


def find_wad(zpath):
    z = zipfile.ZipFile(zpath)
    infos = [i for i in z.infolist() if not i.is_dir()]
    for i in infos:
        if i.filename.rsplit("/", 1)[-1].lower().endswith(".wad"):
            return z.read(i)
    for i in infos:
        with z.open(i) as f:
            if f.read(4) in (b"IWAD", b"PWAD"):
                return z.read(i)
    return None


def wad_dir(data):
    _, n, ofs = struct.unpack("<4sii", data[:12])
    lumps, order = {}, []
    for i in range(n):
        o = ofs + i * 16
        fp, sz = struct.unpack("<ii", data[o:o + 8])
        nm = data[o + 8:o + 16].split(b"\x00")[0].decode("ascii", "replace")
        lumps[nm] = (fp, sz); order.append(nm)
    return lumps, order


def palette(data, lumps, lump="PLAYPAL"):
    p, _ = lumps[lump]
    pal = data[p:p + 768]
    return [(pal[i * 3], pal[i * 3 + 1], pal[i * 3 + 2]) for i in range(256)]


def decode_patch(data, lumps, name, pal):
    p, s = lumps[name]
    b = data[p:p + s]
    w, h, _, _ = struct.unpack("<hhhh", b[:8])
    if w <= 0 or h <= 0 or w > 1024 or h > 1024:
        return None
    cols = struct.unpack("<%di" % w, b[8:8 + 4 * w])
    buf = bytearray(w * h * 4)
    for x in range(w):
        ptr = cols[x]
        last = -1
        while True:
            td = b[ptr]; ptr += 1
            if td == 0xFF:
                break
            ln = b[ptr]; ptr += 2
            # tall-patch (DeepSea) support: topdelta <= last -> relative
            top = td if td > last or last < 0 else last + td
            last = top
            for yy in range(ln):
                idx = b[ptr]; ptr += 1
                Y = top + yy
                if 0 <= Y < h:
                    r, g, bl = pal[idx]
                    o = (Y * w + x) * 4
                    buf[o] = r; buf[o + 1] = g; buf[o + 2] = bl; buf[o + 3] = 255
            ptr += 1
    return w, h, buf


def decode_rott(data, lumps, name, pal):
    p, s = lumps[name]
    b = data[p:p + s]
    _, w, h, _, _ = struct.unpack("<5h", b[:10])
    if w <= 0 or h <= 0 or w > 1024 or h > 1024:
        return None
    cols = struct.unpack("<%dH" % w, b[10:10 + 2 * w])
    buf = bytearray(w * h * 4)
    for x in range(w):
        ptr = cols[x]
        while b[ptr] != 0xFF:
            top = b[ptr]; cnt = b[ptr + 1]; ptr += 2
            for yy in range(cnt):
                Y = top + yy
                if 0 <= Y < h:
                    r, g, bl = pal[b[ptr]]
                    o = (Y * w + x) * 4
                    buf[o] = r; buf[o + 1] = g; buf[o + 2] = bl; buf[o + 3] = 255
                ptr += 1
    return w, h, buf


def hpair(a, b, gap=6):
    """Composite two trimmed RGBA buffers side by side (dual-wield keys)."""
    aw, ah, ab = a; bw, bh, bb = b
    w, h = aw + gap + bw, max(ah, bh)
    out = bytearray(w * h * 4)
    for (sw, sh, sb), x0 in ((a, 0), (b, aw + gap)):
        y0 = h - sh                                # bottom-align
        for y in range(sh):
            d = ((y0 + y) * w + x0) * 4
            out[d:d + sw * 4] = sb[y * sw * 4:(y + 1) * sw * 4]
    return w, h, out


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
    data = find_wad(os.path.join(PC, cfg["zip"]))
    if not data:
        print("no WAD in", cfg["zip"]); return
    lumps, order = wad_dir(data)
    if len(sys.argv) > 3 and sys.argv[2] == "lumps":
        sub = sys.argv[3].upper()
        hits = [n for n in order if sub in n]
        print("%d lumps containing %r:" % (len(hits), sub))
        print(" ".join(hits[:120]))
        return
    pal = palette(data, lumps, cfg.get("pal", "PLAYPAL"))
    decode = decode_rott if cfg.get("format") == "rott" else decode_patch
    out = os.path.join(OUTROOT, game)
    os.makedirs(out, exist_ok=True)
    print("%s: %d lumps" % (game, len(lumps)))
    for slot, lump in cfg["weapons"].items():
        pair = lump if isinstance(lump, tuple) else (lump,)
        missing = [l for l in pair if l not in lumps]
        if missing:
            print("  %-13s %-7s MISSING" % (slot, ",".join(missing))); continue
        parts = []
        for l in pair:
            r = decode(data, lumps, l, pal)
            if r is not None:
                parts.append(trim(*r))
        if not parts:
            print("  %-13s %-7s BAD" % (slot, ",".join(pair))); continue
        w, h, buf = parts[0] if len(parts) == 1 else hpair(*parts[:2])
        write_png(os.path.join(out, slot + ".png"), w, h, buf)
        print("  %-13s %-7s %dx%d" % (slot, ",".join(pair), w, h))


main()
