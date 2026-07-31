#!/usr/bin/env python3
"""ON-DEVICE weapon-icon generator -- stdlib only (struct/zlib/zipfile, no Pillow).

One file = every supported engine family + the per-game weapon-ID tables (facts).
Ships with rgOS; icons are regenerated at first-run FROM THE USER'S OWN game zips
in /storage/roms/pc -- no art is ever redistributed.

  python3 fficons.py            # extract every owned+known game
  python3 fficons.py <game>     # one game (see GAMES keys)
  python3 fficons.py list       # known games + owned status

Engines / formats (all verified against real assets):
  doom-WAD   IWAD/PWAD dir; picture lump = w,h,loff,toff (i16) + i32 colofs[w];
             posts = (topdelta, len, pad, len px, pad), 0xFF ends; tall-patch rel
             topdelta when <= last. Palette = PLAYPAL (768B, 8-bit).
  rott-WAD   same container, DIFFERENT picture: patch_t = origsize,w,h,loff,toff
             (i16) + u16 colofs[w]; posts = (top,count,count px) NO pads, 0xFF
             ends. Palette lump = "PAL" (768B, pre-shifted 8-bit). The P_* lumps
             are VOC sounds -- not pickups.
  BUILD      GRP = b"KenSilverman" + u32 n + (12B name + u32 size)*n + data.
             ART = <4i ver,numtiles,localtilestart,localtileend + i16 sizx[N] +
             i16 sizy[N] + i32 picanm[N] + column-major bytes; idx 255 clear.
             PALETTE.DAT 768B: 6-bit VGA unless max>63 (Blood ships 8-bit).
             Blood: palette BLOOD.PAL lives INSIDE BLOOD.RFF; TILES ART loose in
             zip; ART version 69 (don't assert). RFF: 32B hdr [RFF\\x1a, u16 ver,
             pad2, u32 fatOfs, u32 n]; dir n*48B, ver>=0x301 XOR byte[i]^=(seed+
             (i>>1))&0xFF seed=fatOfs&0xFF; entry [16 pad, u32 ofs, u32 size, u32
             unused, u32 mtime, u8 flags, ext3, base8, u32 id]; flags&0x10 = first
             256B XOR seed 0.
  WOLF       VSWAP: u16 chunks,spriteStart,soundStart + u32 ofs[] + u16 len[].
             Compiled sprite: u16 leftpix,rightpix + u16 dataofs[ncols]; posts =
             u16 endy(<<1), i16 newstart(pre-biased), u16 starty(<<1), 0 ends;
             pixel = chunk[newstart+y]. Fixed 64x64, embedded 1992 VGA palette.
"""
import zipfile, struct, zlib, os, sys, time, json

PC = os.environ.get("FFICONS_PC", "/storage/roms/pc")
OUTROOT = os.environ.get("FFICONS_OUT", "/storage/lowerdeck/strip-icons")

# ---------------------------------------------------------------- game tables
# slot "digit_name" -> the digit is the strip key; "x_" = extra (not on strip).
# A tuple of two IDs = composite side-by-side (dual-wield keys).
GAMES = {
    "doom": {"zip": "DOOM (1993).zip", "engine": "wad", "weapons": {
        "1_fists": "PUNGA0", "2_pistol": "PISGA0", "3_shotgun": "SHTGA0",
        "4_chaingun": "CHGGA0", "5_rocket": "MISGA0", "6_plasma": "PLSGA0",
        "7_bfg": "BFGGA0"}},
    "doom2": {"zip": "DOOM II (1994).zip", "engine": "wad", "weapons": {
        "1_fists": "PUNGA0", "2_pistol": "PISGA0", "3_shotgun": "SHTGA0",
        "4_chaingun": "CHGGA0", "5_rocket": "MISGA0", "6_plasma": "PLSGA0",
        "7_bfg": "BFGGA0", "x_supershotgun": "SGN2A0"}},
    "heretic": {"zip": "Heretic (1994).zip", "engine": "wad", "weapons": {
        "1_staff": "STFFA0", "2_wand": "GWNDA0", "3_crossbow": "CRBWA0",
        "4_dragonclaw": "BLSRA0", "5_hellstaff": "HRODA0", "6_phoenix": "PHNXA0",
        "7_firemace": "MACEA0"}},
    "hexen": {"zip": "Hexen - Beyond Heretic (1995).zip", "engine": "wad", "weapons": {
        # Fighter class; fist FPCHA0 is a 308px punch anim -> key 1 text fallback
        "2_axe": "FAXEA0", "3_hammer": "FHMRA0", "4_quietus": "FSRDA0"}},
    "rott": {"zip": "Rise of the Triad - Dark War (1994).zip", "engine": "wad",
             "format": "rott", "pal": "PAL", "weapons": {
        "1_pistol": "BMPIST1", "2_dual": ("LMPIST1", "RMPIST1"),
        "3_mp40": "MP401", "4_missile": "BAZOOKA1"}},
    "duke": {"zip": "Duke Nukem 3D (1996).zip", "engine": "build",
             "grp": "DUKE3D.GRP", "tiles": {   # pickups, TILES000; foot = text
        "2_pistol": 21, "3_shotgun": 28, "4_chaingun": 22, "5_rpg": 23,
        "6_pipebomb": 26, "7_shrinker": 25, "8_devastator": 29,
        "9_tripbomb": 27, "0_freeze": 24}},
    "sw": {"zip": "Shadow Warrior (1997).zip", "engine": "build",
           "grp": "SW.GRP", "tiles": {         # pickups, jfsw ICON_*; 1 = text
        "2_shuriken": 1793, "3_riotgun": 1794, "4_uzi": 1797, "5_grenade": 1817,
        "6_missile": 1818, "7_sticky": 1842, "8_guardhead": 1814,
        "9_heart": 1824, "0_railgun": 1811}},
    "blood": {"zip": "Blood (1997).zip", "engine": "build", "art_loose": True,
              "pal_rff": ("BLOOD.RFF", "BLOOD", "PAL"), "tiles": {
        # pickups; 1 = pitchfork, no pickup -> text
        "2_flare": 524, "3_sawedoff": 559, "4_tommy": 558, "5_napalm": 526,
        "6_dynamite": 589, "7_spray": 618, "8_tesla": 539, "9_lifeleech": 800,
        "0_voodoo": 525}},
    "redneck": {"zip": "Redneck Rampage (1997).zip", "engine": "build",
                "grp": "REDNECK.GRP", "pal_file": "PALETTE.DAT", "tiles": {
        # TILES013 HELD/viewmodel frames (hands in frame) = Redneck's style.
        # slingblade = Rides Again weapon, no art in base RR -> key 7 text.
        "1_crowbar": 3340, "2_shotgun": 3350, "3_rifle": 3380, "4_dynamite": 3360,
        "5_crossbow": 3452, "6_ripsaw": 3395, "8_bowling": 3427,
        "x_powderkeg": 3438}},
    # Wolf sprites: >=0 = spriteStart+rel (statics; MG 29 / gatling 30 pickups are
    # in the common static block, same in WL6+SOD). <0 = from END of the sprite
    # range -- the 20 weapon-viewmodel sprites are always last (WL_DEF.H), and
    # SOD shifts absolute indices: KNIFEATK3 = n-17, PISTOLATK1 = n-14.
    "wolf3d": {"zip": "Wolfenstein 3D (1992).zip", "engine": "wolf", "sprites": {
        "1_knife": -17, "2_pistol": -14, "3_machinegun": 29, "4_chaingun": 30}},
    "spear": {"zip": "Spear of Destiny (1992).zip", "engine": "wolf", "sprites": {
        "1_knife": -17, "2_pistol": -14, "3_machinegun": 29, "4_chaingun": 30}},
}

# ------------------------------------------------------------- shared helpers

def zip_member(z, pred):
    """Largest matching member -- multi-version zips (SW ships registered AND
    shareware SW.GRP) resolve to the fullest copy."""
    hit = None
    for i in z.infolist():
        if not i.is_dir() and pred(i.filename.rsplit("/", 1)[-1].lower()):
            if hit is None or i.file_size > hit.file_size:
                hit = i
    return hit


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


def hpair(a, b, gap=6):
    """Composite two trimmed RGBA buffers side by side, bottom-aligned."""
    aw, ah, _ = a; bw, bh, _ = b
    w, h = aw + gap + bw, max(ah, bh)
    out = bytearray(w * h * 4)
    for (sw, sh, sb), x0 in ((a, 0), (b, aw + gap)):
        y0 = h - sh
        for y in range(sh):
            d = ((y0 + y) * w + x0) * 4
            out[d:d + sw * 4] = sb[y * sw * 4:(y + 1) * sw * 4]
    return w, h, out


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


def emit(out, slot, parts, label):
    w, h, buf = parts[0] if len(parts) == 1 else hpair(*parts[:2])
    write_png(os.path.join(out, slot + ".png"), w, h, buf)
    print("  %-14s %-16s %dx%d" % (slot, label, w, h))


# ------------------------------------------------------------------ WAD family

def wad_dir(data):
    _, n, ofs = struct.unpack("<4sii", data[:12])
    lumps = {}
    for i in range(n):
        o = ofs + i * 16
        fp, sz = struct.unpack("<ii", data[o:o + 8])
        nm = data[o + 8:o + 16].split(b"\x00")[0].decode("ascii", "replace")
        lumps[nm] = (fp, sz)
    return lumps


def decode_doom(data, lumps, name, pal):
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
            top = td if td > last or last < 0 else last + td   # tall-patch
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


def run_wad(key, cfg, out):
    z = zipfile.ZipFile(os.path.join(PC, cfg["zip"]))
    m = None
    for i in z.infolist():                         # prefer real IWAD (DWANGO PWADs!)
        if i.is_dir() or not i.filename.lower().endswith(".wad"):
            continue
        with z.open(i) as f:
            magic = f.read(4)
        if magic == b"IWAD":
            m = i; break
        m = m or i
    if m is None:
        print("  no WAD in zip"); return
    data = z.read(m)
    lumps = wad_dir(data)
    p, _ = lumps[cfg.get("pal", "PLAYPAL")]
    pal = [(data[p + i * 3], data[p + i * 3 + 1], data[p + i * 3 + 2]) for i in range(256)]
    decode = decode_rott if cfg.get("format") == "rott" else decode_doom
    for slot, lump in cfg["weapons"].items():
        pair = lump if isinstance(lump, tuple) else (lump,)
        if any(l not in lumps for l in pair):
            print("  %-14s %-16s MISSING" % (slot, ",".join(pair))); continue
        parts = [trim(*r) for r in (decode(data, lumps, l, pal) for l in pair) if r]
        if not parts:
            print("  %-14s %-16s BAD" % (slot, ",".join(pair))); continue
        emit(out, slot, parts, ",".join(pair))


# ---------------------------------------------------------------- BUILD family

def grp_index(data):
    sig, n = struct.unpack("<12sI", data[:16])
    assert sig == b"KenSilverman", sig
    off, idx = 16 + n * 16, {}
    for k in range(n):
        raw, sz = struct.unpack("<12sI", data[16 + k * 16:32 + k * 16])
        idx[raw.rstrip(b"\x00").decode("ascii", "replace").upper()] = (off, sz)
        off += sz
    return idx


def rff_extract(data, base, ext):
    fat_off, nfiles = struct.unpack_from("<II", data, 8)
    ver = struct.unpack_from("<H", data, 4)[0]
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
            if flags & 0x10:
                for i in range(min(256, len(fdata))):
                    fdata[i] ^= (i >> 1) & 0xFF
            return bytes(fdata)
    return None


def art_tiles(blob):
    _, _, start, end = struct.unpack("<4i", blob[:16])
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
        for y in range(h):
            v = blob[k]; k += 1
            if v != 255:
                r, g, b = pal[v]
                o = (y * w + x) * 4
                buf[o] = r; buf[o + 1] = g; buf[o + 2] = b; buf[o + 3] = 255
    return w, h, buf


def build_pal(raw):
    pal = raw[:768]
    if max(pal) > 63:                              # already 8-bit (Blood)
        conv = lambda c: c
    else:                                          # VGA 6-bit
        conv = lambda c: (c << 2) | (c >> 4)
    return [(conv(pal[i * 3]), conv(pal[i * 3 + 1]), conv(pal[i * 3 + 2])) for i in range(256)]


def run_build(key, cfg, out):
    z = zipfile.ZipFile(os.path.join(PC, cfg["zip"]))
    grp = idx = None
    if cfg.get("grp"):
        m = zip_member(z, lambda n: n == cfg["grp"].lower())
        if not m:
            print("  no %s in zip" % cfg["grp"]); return
        grp = z.read(m)                            # one-shot, released after game
        idx = grp_index(grp)
    if cfg.get("pal_rff"):
        rffname, base, ext = cfg["pal_rff"]
        m = zip_member(z, lambda n: n == rffname.lower())
        pal = build_pal(rff_extract(z.read(m), base, ext))
    elif cfg.get("pal_file") :
        m = zip_member(z, lambda n: n == cfg["pal_file"].lower())
        raw = z.read(m) if m else grp[idx["PALETTE.DAT"][0]:]
        pal = build_pal(raw)
    else:
        off, _ = idx["PALETTE.DAT"]
        pal = build_pal(grp[off:off + 768])
    arts = {}
    for slot, tn in cfg["tiles"].items():
        artname = "TILES%03d.ART" % (tn // 256)
        if artname not in arts:
            if cfg.get("art_loose"):
                m = zip_member(z, lambda n: n == artname.lower())
                blob = z.read(m) if m else None
            else:
                blob = grp[idx[artname][0]:idx[artname][0] + idx[artname][1]] if artname in idx else None
            arts[artname] = (blob, art_tiles(blob)) if blob else None
        if not arts[artname]:
            print("  %-14s tile %-11d %s MISSING" % (slot, tn, artname)); continue
        blob, tmap = arts[artname]
        if tn not in tmap:
            print("  %-14s tile %-11d not in %s" % (slot, tn, artname)); continue
        off, w, h = tmap[tn]
        if w <= 0 or h <= 0:
            print("  %-14s tile %-11d EMPTY" % (slot, tn)); continue
        emit(out, slot, [trim(*decode_tile(blob, off, w, h, pal))], "tile %d" % tn)


# ----------------------------------------------------------------- WOLF family

def wolf_palette():
    """Standard 1992 Wolf3D VGA palette, packed (v*255//63 pre-applied)."""
    hexdata = WOLF_PAL_HEX
    raw = bytes.fromhex(hexdata)
    return [(raw[i * 3], raw[i * 3 + 1], raw[i * 3 + 2]) for i in range(256)]


def decode_wolf(chunk, pal):
    leftpix, rightpix = struct.unpack_from("<HH", chunk, 0)
    ncols = rightpix - leftpix + 1
    dataofs = struct.unpack_from("<%dH" % ncols, chunk, 4)
    w = h = 64
    buf = bytearray(w * h * 4)
    for i in range(ncols):
        x = leftpix + i
        p = dataofs[i]
        while True:
            endy = struct.unpack_from("<H", chunk, p)[0]
            if endy == 0:
                break
            endy >>= 1
            newstart = struct.unpack_from("<h", chunk, p + 2)[0]
            starty = struct.unpack_from("<H", chunk, p + 4)[0] >> 1
            p += 6
            for y in range(starty, endy):
                r, g, b = pal[chunk[newstart + y]]
                o = (y * w + x) * 4
                buf[o] = r; buf[o + 1] = g; buf[o + 2] = b; buf[o + 3] = 255
    return w, h, buf


def run_wolf(key, cfg, out):
    z = zipfile.ZipFile(os.path.join(PC, cfg["zip"]))
    m = None
    for i in z.infolist():                         # first VSWAP.* (Spear: M1)
        if not i.is_dir() and i.filename.rsplit("/", 1)[-1].lower().startswith("vswap"):
            m = i; break
    if not m:
        print("  no VSWAP in zip"); return
    data = z.read(m)
    chunks, sprite_start, sound_start = struct.unpack_from("<HHH", data, 0)
    offsets = struct.unpack_from("<%dI" % chunks, data, 6)
    lengths = struct.unpack_from("<%dH" % chunks, data, 6 + 4 * chunks)
    pal = wolf_palette()
    nsprites = sound_start - sprite_start
    for slot, rel in cfg["sprites"].items():
        i = sprite_start + (rel if rel >= 0 else nsprites + rel)
        off, ln = offsets[i], lengths[i]
        if off == 0:
            print("  %-14s rel %-12d SPARSE" % (slot, rel)); continue
        emit(out, slot, [trim(*decode_wolf(data[off:off + ln], pal))], "rel %d" % rel)


WOLF_PAL_HEX = (
    "000000"
    "0000aa" "00aa00" "00aaaa" "aa0000" "aa00aa" "aa5500" "aaaaaa" "555555"
    "5555ff" "55ff55" "55ffff" "ff5555" "ff55ff" "ffff55" "ffffff" "eeeeee"
    "dedede" "d2d2d2" "c2c2c2" "b6b6b6" "aaaaaa" "999999" "8d8d8d" "7d7d7d"
    "717171" "656565" "555555" "484848" "383838" "2c2c2c" "202020" "ff0000"
    "ee0000" "e20000" "d60000" "ca0000" "be0000" "b20000" "a50000" "990000"
    "890000" "7d0000" "710000" "650000" "590000" "4c0000" "400000" "ffdada"
    "ffbaba" "ff9d9d" "ff7d7d" "ff5d5d" "ff4040" "ff2020" "ff0000" "ffaa5d"
    "ff9940" "ff8920" "ff7900" "e66d00" "ce6100" "b65500" "9d4c00" "ffffda"
    "ffffba" "ffff9d" "ffff7d" "fffa5d" "fff640" "fff620" "fff600" "e6da00"
    "cec600" "b6ae00" "9d9d00" "858500" "716d00" "595500" "404000" "d2ff5d"
    "c6ff40" "b6ff20" "a1ff00" "91e600" "81ce00" "75b600" "619d00" "daffda"
    "beffba" "9dff9d" "81ff7d" "61ff5d" "40ff40" "20ff20" "00ff00" "00ff00"
    "00ee00" "00e200" "00d600" "04ca00" "04be00" "04b200" "04a500" "049900"
    "048900" "047d00" "047100" "046500" "045900" "044c00" "044000" "daffff"
    "baffff" "9dffff" "7dfffa" "5dffff" "40ffff" "20ffff" "00ffff" "00e6e6"
    "00cece" "00b6b6" "009d9d" "008585" "007171" "005959" "004040" "5dbeff"
    "40b2ff" "20aaff" "009dff" "008de6" "007dce" "006db6" "005d9d" "dadaff"
    "babeff" "9d9dff" "7d81ff" "5d61ff" "4040ff" "2024ff" "0004ff" "0000ff"
    "0000ee" "0000e2" "0000d6" "0000ca" "0000be" "0000b2" "0000a5" "000099"
    "000089" "00007d" "000071" "000065" "000059" "00004c" "000040" "282828"
    "ffe234" "ffd624" "ffce18" "ffc208" "ffb600" "b620ff" "aa00ff" "9900e6"
    "8100ce" "7500b6" "61009d" "500085" "440071" "340059" "280040" "ffdaff"
    "ffbaff" "ff9dff" "ff7dff" "ff5dff" "ff40ff" "ff20ff" "ff00ff" "e200e6"
    "ca00ce" "b600b6" "9d009d" "850085" "6d0071" "590059" "400040" "ffeade"
    "ffe2d2" "ffdac6" "ffd6be" "ffceb2" "ffc6a5" "ffbe9d" "ffba91" "ffb281"
    "ffa571" "ff9d61" "f2955d" "ea8d59" "de8955" "d28150" "ca7d4c" "be7948"
    "b67144" "aa6940" "a1653c" "9d6138" "915d34" "895930" "81502c" "754c28"
    "6d4824" "5d4020" "553c1c" "483818" "403018" "382c14" "28200c" "610065"
    "006565" "006161" "00001c" "00002c" "302410" "480048" "500050" "000034"
    "1c1c1c" "4c4c4c" "5d5d5d" "404040" "303030" "343434" "daf6f6" "baeaea"
    "9ddede" "75caca" "48c2c2" "20b6b6" "20b2b2" "00a5a5" "009999" "008d8d"
    "008585" "007d7d" "007979" "007575" "007171" "006d6d" "990089"
)


# ------------------------------------------------------------------------ main

RUN = {"wad": run_wad, "build": run_build, "wolf": run_wolf}


def owned(cfg):
    return os.path.exists(os.path.join(PC, cfg["zip"]))


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "list":
        for k, cfg in GAMES.items():
            print("%-9s %-7s %-38s %s" % (k, cfg["engine"], cfg["zip"],
                                          "owned" if owned(cfg) else "--"))
        return
    keys = [arg] if arg else [k for k, c in GAMES.items() if owned(c)]
    t0 = time.time()
    for k in keys:
        cfg = GAMES[k]
        if not owned(cfg):
            print("%s: zip not present" % k); continue
        out = os.path.join(OUTROOT, k)
        os.makedirs(out, exist_ok=True)
        print("%s:" % k)
        RUN[cfg["engine"]](k, cfg, out)
    # rom-zip -> icon-dir map so dos_surface can resolve the running game
    os.makedirs(OUTROOT, exist_ok=True)
    with open(os.path.join(OUTROOT, "index.json"), "w") as f:
        json.dump({cfg["zip"]: k for k, cfg in GAMES.items()}, f, indent=1)
    print("done in %.2fs" % (time.time() - t0))


main()
