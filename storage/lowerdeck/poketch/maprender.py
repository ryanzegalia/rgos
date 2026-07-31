# SPDX-License-Identifier: GPL-2.0-or-later
# maprender.py -- render a gen3 (FRLG) overworld map to a real-tile PNG from
# the game's OWN tilesets, read live out of ROM space (0x08xxxxxx) via the
# poller's read_bus. Runs ONCE per map (lazy, off the poll thread), caches the
# PNG; the deck then loads it like any sprite. Nothing copyrighted ships -- the
# tiles come from the user's own ROM at runtime, same principle as the sprites.
#
# Reuses the exact decode shapes as tools/poketch_extract_gen3.py (BIOS LZ77 +
# 4bpp + BGR555) but self-contained so it lives in the runtime poketch/ set.
# Proven pixel-perfect on FR Route 1 (spike 2026-07-19).
import binascii
import os
import struct
import time
import zipfile
import zlib

ROM_LO, ROM_HI = 0x08000000, 0x0A000000
# FR/LG tile + metatile + palette splits (pret/pokefirered)
NUM_TILES_IN_PRIMARY = 640
NUM_METATILES_IN_PRIMARY = 640
NUM_PALS_IN_PRIMARY = 7
MAX_CELLS = 1 << 18                # 512x512 metatiles -- refuse garbage layouts


def _log(msg):
    try:
        with open("/tmp/poketch.log", "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} maprender: {msg}\n")
    except OSError:
        pass


def _rom(addr):
    return ROM_LO <= addr < ROM_HI


def _lz77(data):
    """BIOS LZ77 (SWI 0x11) over a window that covers the compressed blob."""
    if len(data) < 4 or data[0] != 0x10:
        return None
    out_size = data[1] | (data[2] << 8) | (data[3] << 16)
    if out_size == 0 or out_size > (1 << 21):
        return None
    out = bytearray()
    p, n = 4, len(data)
    while len(out) < out_size:
        if p >= n:
            return None
        flags = data[p]
        p += 1
        for bit in range(8):
            if len(out) >= out_size:
                break
            if flags & (0x80 >> bit):
                if p + 1 >= n:
                    return None
                b1, b2 = data[p], data[p + 1]
                p += 2
                length = ((b1 >> 4) & 0xF) + 3
                src = len(out) - (((b1 & 0xF) << 8) | b2) - 1
                if src < 0:
                    return None
                for _ in range(length):
                    out.append(out[src])
                    src += 1
            else:
                out.append(data[p])
                p += 1
    return bytes(out[:out_size])


def _pal16(data, off):
    cols = []
    for i in range(16):
        v = data[off + i * 2] | (data[off + i * 2 + 1] << 8)
        cols.append(((v & 0x1F) * 255 // 31, ((v >> 5) & 0x1F) * 255 // 31,
                     ((v >> 10) & 0x1F) * 255 // 31))
    return cols


def _tileset(read, ts_addr):
    if not _rom(ts_addr):
        return None
    b = read(ts_addr, 0x18)
    if not b or len(b) < 0x18:
        return None
    tiles_ptr, pal_ptr, meta_ptr = struct.unpack_from("<III", b, 4)
    if not (_rom(tiles_ptr) and _rom(pal_ptr) and _rom(meta_ptr)):
        return None
    hdr = read(tiles_ptr, 4)
    if not hdr or len(hdr) < 4:
        return None
    # BIOS compression header: byte 0 = 0x10 for LZ77 (type 1), the 24-bit
    # decompressed size is bytes 1..3 -- NOT byte 0. Parsing size from byte 0
    # folded the 0x10 type byte into the low byte (out_size ~5.2M for the 20KB
    # primary tileset), which blew the sanity cap and silently read the raw
    # COMPRESSED stream as tile pixels -> scrambled/speckled tiles. (verified
    # live vs FR Route 2: primary header 10 00 50 00 = LZ77, size 0x5000.)
    if hdr[0] == 0x10:
        out_size = hdr[1] | (hdr[2] << 8) | (hdr[3] << 16)
        if out_size == 0 or out_size > (1 << 21):
            return None
        window = out_size + (out_size >> 3) + 32
        comp = read(tiles_ptr, window)
        tiles = _lz77(comp) if comp else None
        if tiles is None:
            return None
    else:
        # not LZ77 at +0 -> treat as raw (rare); read a primary-sized slab
        raw = read(tiles_ptr, NUM_TILES_IN_PRIMARY * 32)
        tiles = raw or b""
    pals = read(pal_ptr, 16 * 32) or b"\x00" * 512
    return {"tiles": tiles, "pals": [_pal16(pals, p * 32) for p in range(16)],
            "meta_ptr": meta_ptr}


def render_map(read, layout_addr):
    """-> (w_px, h_px, rgba bytes) or None. Full 16px/metatile resolution."""
    if not _rom(layout_addr):
        return None
    lay = read(layout_addr, 0x18)
    if not lay or len(lay) < 0x18:
        return None
    w, h = struct.unpack_from("<ii", lay, 0)
    map_ptr, prim_addr, sec_addr = struct.unpack_from("<III", lay, 0x0C)
    if not (0 < w <= 512 and 0 < h <= 512 and w * h <= MAX_CELLS):
        return None
    prim = _tileset(read, prim_addr)
    sec = _tileset(read, sec_addr) or {"tiles": b"", "pals": [[(0, 0, 0)] * 16] * 16,
                                       "meta_ptr": 0}
    if prim is None:
        return None
    grid = read(map_ptr, w * h * 2)
    if not grid or len(grid) < w * h * 2:
        return None

    max_mid = 0
    for i in range(w * h):
        max_mid = max(max_mid, (grid[2 * i] | (grid[2 * i + 1] << 8)) & 0x3FF)
    pm_n = min(NUM_METATILES_IN_PRIMARY, max_mid + 1)
    pmeta = read(prim["meta_ptr"], pm_n * 16) or b""
    smeta = b""
    if max_mid >= NUM_METATILES_IN_PRIMARY and _rom(sec["meta_ptr"]):
        smeta = read(sec["meta_ptr"],
                     (max_mid - NUM_METATILES_IN_PRIMARY + 1) * 16) or b""

    def metatile(mid):
        if mid < NUM_METATILES_IN_PRIMARY:
            o = mid * 16
            return struct.unpack_from("<8H", pmeta, o) if o + 16 <= len(pmeta) \
                else None
        o = (mid - NUM_METATILES_IN_PRIMARY) * 16
        return struct.unpack_from("<8H", smeta, o) if o + 16 <= len(smeta) \
            else None

    def tile(idx):
        if idx < NUM_TILES_IN_PRIMARY:
            t, base = prim["tiles"], idx * 32
        else:
            t, base = sec["tiles"], (idx - NUM_TILES_IN_PRIMARY) * 32
        return t[base:base + 32] if base + 32 <= len(t) else None

    def pal(pn):
        return prim["pals"][pn] if pn < NUM_PALS_IN_PRIMARY else sec["pals"][pn]

    W, H = w * 16, h * 16
    buf = bytearray(b"\x00\x00\x00\xff" * (W * H))    # opaque RGBA

    def blit(entry, ox, oy, top):
        tb = tile(entry & 0x3FF)
        if tb is None:
            return
        hf, vf = (entry >> 10) & 1, (entry >> 11) & 1
        pl = pal((entry >> 12) & 0xF)
        for py in range(8):
            row = py * 4
            yy = oy + ((7 - py) if vf else py)
            if not (0 <= yy < H):
                continue
            for px in range(8):
                b = tb[row + (px >> 1)]
                ci = (b >> 4) if (px & 1) else (b & 0xF)
                if ci == 0 and top:
                    continue
                xx = ox + ((7 - px) if hf else px)
                if not (0 <= xx < W):
                    continue
                r, g, bb = pl[ci]
                q = (yy * W + xx) * 4
                buf[q] = r
                buf[q + 1] = g
                buf[q + 2] = bb

    # 8 metatile entries = bottom layer (0-3) then top layer (4-7); BOTH are a
    # 2x2 of 8px tiles over the SAME 16x16, top drawn over bottom (0 = clear)
    for ty in range(h):
        for tx in range(w):
            cell = grid[2 * (ty * w + tx)] | (grid[2 * (ty * w + tx) + 1] << 8)
            ent = metatile(cell & 0x3FF)
            if ent is None:
                continue
            ox, oy = tx * 16, ty * 16
            for i in range(8):
                s = i & 3
                blit(ent[i], ox + (s & 1) * 8, oy + (s >> 1) * 8, i >= 4)
    return W, H, bytes(buf)


def _write_png(path, w, h, rgba):
    def chunk(tag, payload):
        return (struct.pack(">I", len(payload)) + tag + payload +
                struct.pack(">I", binascii.crc32(tag + payload) & 0xFFFFFFFF))

    raw = b"".join(b"\x00" + rgba[y * w * 4:(y + 1) * w * 4] for y in range(h))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) +
                chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))
    os.replace(tmp, path)


def rom_file_reader(path, expect_crc=""):
    """Build a read(addr,n) over a ROM FILE (the fast bake source). `path` may
    carry a `#member` suffix for zip content. The ROM bytes are CRC-GATED: if
    `expect_crc` (8-hex, from the running content) is given and does not match
    the file's crc32, return None so the caller falls back to the live bus read
    -- a wrong ROM can never bake a bad map into the cache. Returns None on any
    failure (missing file, empty member, crc miss). Never raises."""
    try:
        member = None
        if "#" in path:
            path, member = path.split("#", 1)
        if not os.path.isfile(path):
            return None
        if path.lower().endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                pick = member if member in names else (
                    max(names, key=lambda n: z.getinfo(n).file_size)
                    if names else None)
                data = z.read(pick) if pick else b""
        else:
            with open(path, "rb") as f:
                data = f.read()
        if not data:
            return None
        if expect_crc:
            got = "%08x" % (binascii.crc32(data) & 0xFFFFFFFF)
            if got.lower() != expect_crc.lower().rjust(8, "0"):
                _log(f"rom-file crc miss {got} != {expect_crc}; bus fallback")
                return None

        def read(addr, n):
            if not (ROM_LO <= addr < ROM_HI):
                return None
            o = addr - ROM_LO
            if o < 0 or o >= len(data):
                return None
            return data[o:o + n]

        _log(f"rom-file reader ready ({len(data)} bytes) "
             f"{os.path.basename(path)}")
        return read
    except Exception as e:
        _log(f"rom-file reader error: {e!r}")
        return None


# --------------------------------------------------------------------------
# MAP EVENT TABLES (trainers / items / warps) -- read the map's OWN static
# event tables straight out of ROM. gMapHeader.events (+4) -> struct MapEvents,
# whose four pointers fan out into the object / warp / coord / bg tables. All
# ROM-static per map (caller caches); the LIVE collected/beaten state is a
# separate flag-bitfield read layered on by the poller. Grounded on
# pret/pokefirered global.fieldmap.h (struct offsets verified 2026-07-19):
#   MapEvents {u8 objCount, warpCount, coordCount, bgCount; ObjEvt* objects@4;
#              WarpEvt* warps@8; CoordEvt* coords@0xC; BgEvt* bg@0x10}  (0x14)
#   ObjectEventTemplate (0x18): graphicsId@1, x(s16)@4, y(s16)@6,
#              movementType@9, trainerType(u16)@0xC, trainerRange(u16)@0xE,
#              script*@0x10, flagId(u16)@0x14
#   WarpEvent (0x08): x(s16)@0, y(s16)@2
#   BgEvent (0x0C): x(u16)@0, y(u16)@2, kind@5, union u32 @8
# Object/Bg x,y are 0-based map metatile coords -- the SAME space as the player
# marker (SaveBlock1 pos), so an event at (x,y) draws at source px (x*16, y*16).
BG_KIND_HIDDEN_ITEM = 7
_EVT_CAP = 96                      # per-table sanity cap (real maps are small)
CMD_TRAINERBATTLE = 0x5C           # gen3 script bytecode: trainerbattle <u8><u16 id>
# FR/LG overworld graphics ids (pret/pokefirered constants/event_objects.h) --
# the objects you can INTERACT with on the field. A visible item ball is an
# ObjectEvent (NOT a BgEvent hidden item), so it needs the gfx match to surface.
GFX_ITEM_BALL = 0x5C               # pokeball on the ground (pickup)
GFX_CUT_TREE = 0x5F                # HM01 Cut
GFX_ROCK_SMASH = 0x60             # HM06 Rock Smash
GFX_STRENGTH_BOULDER = 0x61        # HM04 Strength
_HM_GFX = {GFX_CUT_TREE: "cut", GFX_ROCK_SMASH: "rocksmash",
           GFX_STRENGTH_BOULDER: "strength"}


def _u32(b, o=0):
    return b[o] | (b[o + 1] << 8) | (b[o + 2] << 16) | (b[o + 3] << 24)


def _s16(b, o):
    v = b[o] | (b[o + 1] << 8)
    return v - 0x10000 if v & 0x8000 else v


def read_map_events(read, header_addr):
    """The map's static TRAINERS / hidden ITEMS / WARPS, from ROM. -> dict
    {"trainers":[...], "items":[...], "warps":[...]} in map metatile coords, or
    None (unreadable header / bad pointers). Every event carries only ROM-static
    fields; the poller layers live got/beaten flags on afterward. Never raises.

    trainer: {x, y, gfx, mv, rng, flag, tid?}  (tid = trainerbattle script arg,
             absent if the script does not start with a trainerbattle command)
    item:    hidden -> {x, y, item, flag, qty, hidden:True}  (BgEvent kind 7)
             ball   -> {x, y, flag, ball:True}   (visible pokeball ObjectEvent;
                       flag = the object's own visibility flag = collected-when-set)
    hm:      {x, y, kind}  (cut / rocksmash / strength field objects)
    warp:    {x, y}
    """
    try:
        hp = read(header_addr + 4, 4)             # MapHeader.events pointer
        if not hp or len(hp) < 4:
            return None
        me_ptr = _u32(hp)
        if not _rom(me_ptr):
            return None
        me = read(me_ptr, 0x14)
        if not me or len(me) < 0x14:
            return None
        obj_n, warp_n, _coord_n, bg_n = me[0], me[1], me[2], me[3]
        obj_p, warp_p, _coord_p, bg_p = struct.unpack_from("<IIII", me, 4)

        trainers, items, warps, hm = [], [], [], []
        if _rom(obj_p):
            for i in range(min(obj_n, _EVT_CAP)):
                t = read(obj_p + i * 0x18, 0x18)
                if not t or len(t) < 0x18:
                    break
                x, y, gfx = _s16(t, 4), _s16(t, 6), t[1]
                ttype = struct.unpack_from("<H", t, 0x0C)[0]
                flag = struct.unpack_from("<H", t, 0x14)[0]
                if ttype != 0:                    # a trainer
                    tr = {"x": x, "y": y, "gfx": gfx, "mv": t[9],
                          "rng": struct.unpack_from("<H", t, 0x0E)[0],
                          "flag": flag}
                    script = _u32(t, 0x10)
                    if _rom(script):              # tiny parse: trainerbattle id
                        sc = read(script, 4)
                        if sc and len(sc) >= 4 and sc[0] == CMD_TRAINERBATTLE:
                            tr["tid"] = struct.unpack_from("<H", sc, 2)[0]
                    trainers.append(tr)
                elif gfx == GFX_ITEM_BALL:        # a visible pokeball pickup
                    items.append({"x": x, "y": y, "flag": flag, "ball": True,
                                  "gfx": gfx})
                elif gfx in _HM_GFX:              # cut tree / rock / boulder
                    hm.append({"x": x, "y": y, "kind": _HM_GFX[gfx],
                               "gfx": gfx})
        if _rom(warp_p):
            for i in range(min(warp_n, _EVT_CAP)):
                wp = read(warp_p + i * 0x08, 0x08)
                if not wp or len(wp) < 0x08:
                    break
                warps.append({"x": _s16(wp, 0), "y": _s16(wp, 2)})
        if _rom(bg_p):
            for i in range(min(bg_n, _EVT_CAP)):
                bg = read(bg_p + i * 0x0C, 0x0C)
                if not bg or len(bg) < 0x0C:
                    break
                if bg[5] != BG_KIND_HIDDEN_ITEM:
                    continue
                hv = _u32(bg, 8)                  # item:0-15 flag:16-23 qty:24-30
                items.append({"x": struct.unpack_from("<H", bg, 0)[0],
                              "y": struct.unpack_from("<H", bg, 2)[0],
                              "item": hv & 0xFFFF, "flag": (hv >> 16) & 0xFF,
                              "qty": (hv >> 24) & 0x7F, "hidden": True})
        return {"trainers": trainers, "items": items, "warps": warps, "hm": hm}
    except Exception as e:
        _log(f"read_map_events error: {e!r}")
        return None


# --------------------------------------------------------------------------
# OVERWORLD OBJECT SPRITES -- the real game assets behind the map-overlay
# markers. gObjectEventGraphicsInfoPointers[graphicsId] -> ObjectEventGraphicsInfo
# -> the uncompressed 4bpp frame-0 tiles + a 16-colour BGR555 palette (colour 0
# transparent). Overworld sprites are UNCOMPRESSED and symbol-located, so the mon
# extractor's LZ77-blob discovery scan will NOT find them -- these two ROM table
# addresses come through the sym pipeline (profiles addrs["ow_sprites"]). Nothing
# copyrighted ships: the tiles come from the user's own ROM at runtime, same as
# the map tiles. Struct offsets (pret/pokefirered global.fieldmap.h, verified
# live 2026-07-19 against the known ground truth gObjectEventPic_ItemBall
# @0x0838BA98 size 0x80 = a 16x16 / 4-tile sprite):
#   ObjectEventGraphicsInfo: paletteTag(u16)@0x02, width(s16)@0x08,
#       height(s16)@0x0A, images(SpriteFrameImage*)@0x1C
#   SpriteFrameImage: const u8* data@0x00, u16 size@0x04
#   sObjectEventSpritePalettes[]: SpritePalette{const u16* data@0, u16 tag@4} (8B)
OEGI_PAL_TAG = 0x02
OEGI_WIDTH = 0x08
OEGI_HEIGHT = 0x0A
OEGI_IMAGES = 0x1C
OEGI_SIZE = 0x20                   # bytes to cover through images@0x1C
SPRITE_PAL_STRIDE = 8             # SpritePalette struct: u16* data + u16 tag
_OW_PAL_CAP = 40                   # scan cap for the sprite-palette table


def _ow_palette(read, pal_table_addr, want_tag):
    """Find the 16-colour palette whose tag == want_tag in the OW sprite palette
    table -> [(r,g,b) x16] or None."""
    for i in range(_OW_PAL_CAP):
        e = read(pal_table_addr + i * SPRITE_PAL_STRIDE, SPRITE_PAL_STRIDE)
        if not e or len(e) < SPRITE_PAL_STRIDE:
            break
        data_ptr = _u32(e, 0)
        tag = e[4] | (e[5] << 8)
        if data_ptr == 0 and tag == 0:
            break                          # NULL terminator
        if tag == want_tag and _rom(data_ptr):
            praw = read(data_ptr, 32)
            if praw and len(praw) >= 32:
                return _pal16(praw, 0)
    return None


def read_ow_sprite(read, gfx_ptrs_addr, pal_table_addr, gfx_id):
    """Decode a gen3 overworld object sprite (frame 0) -> (w, h, rgba) or None.
    rgba is straight RGBA (colour 0 -> alpha 0). Fails closed (None) on any bad
    pointer / out-of-range size so a garbage id can never bake a bad sprite.
    Never raises."""
    try:
        if not (_rom(gfx_ptrs_addr) and _rom(pal_table_addr)) or gfx_id < 0:
            return None
        pp = read(gfx_ptrs_addr + gfx_id * 4, 4)
        if not pp or len(pp) < 4:
            return None
        info = _u32(pp)
        if not _rom(info):
            return None
        st = read(info, OEGI_SIZE)
        if not st or len(st) < OEGI_SIZE:
            return None
        pal_tag = st[OEGI_PAL_TAG] | (st[OEGI_PAL_TAG + 1] << 8)
        w = st[OEGI_WIDTH] | (st[OEGI_WIDTH + 1] << 8)
        h = st[OEGI_HEIGHT] | (st[OEGI_HEIGHT + 1] << 8)
        images = _u32(st, OEGI_IMAGES)
        if not (_rom(images) and 8 <= w <= 64 and 8 <= h <= 64
                and w % 8 == 0 and h % 8 == 0):
            return None
        fr = read(images, 8)                       # SpriteFrameImage[0]
        if not fr or len(fr) < 8:
            return None
        data_ptr, size = _u32(fr, 0), _u32(fr, 4)
        ntx, nty = w // 8, h // 8
        need = ntx * nty * 32                      # 4bpp: 32 bytes per 8x8 tile
        if not _rom(data_ptr) or size < need:
            return None
        tiles = read(data_ptr, need)
        if not tiles or len(tiles) < need:
            return None
        pal = _ow_palette(read, pal_table_addr, pal_tag)
        if pal is None:
            return None
        buf = bytearray(w * h * 4)                 # zero = transparent RGBA
        for t in range(ntx * nty):                 # tiles row-major (1D mapping)
            bx, by = (t % ntx) * 8, (t // ntx) * 8
            base = t * 32
            for py in range(8):
                row = base + py * 4
                for px in range(8):
                    b = tiles[row + (px >> 1)]
                    ci = (b >> 4) if (px & 1) else (b & 0xF)
                    if ci == 0:
                        continue                   # colour 0 = transparent
                    r, g, bb = pal[ci]
                    q = ((by + py) * w + (bx + px)) * 4
                    buf[q] = r
                    buf[q + 1] = g
                    buf[q + 2] = bb
                    buf[q + 3] = 255
        return w, h, bytes(buf)
    except Exception as e:
        _log(f"read_ow_sprite {gfx_id:#x} error: {e!r}")
        return None


def bake_ow_sprite(read, ow_addrs, out_path, gfx_id):
    """Decode + cache one overworld object sprite PNG. -> out_path or None.
    ow_addrs = {"gfx_ptrs", "palettes"} (profiles addrs['ow_sprites'])."""
    try:
        res = read_ow_sprite(read, ow_addrs["gfx_ptrs"], ow_addrs["palettes"],
                             gfx_id)
        if res is None:
            return None
        w, h, rgba = res
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        _write_png(out_path, w, h, rgba)
        _log(f"baked ow sprite gfx {gfx_id:#x} {w}x{h}")
        return out_path
    except Exception as e:
        _log(f"bake_ow_sprite error: {e!r}")
        return None


def bake(read, layout_addr, out_path):
    """Render + cache one map. Returns out_path on success, None otherwise.
    Never raises into the caller."""
    try:
        t0 = time.time()
        res = render_map(read, layout_addr)
        if res is None:
            _log(f"render failed for layout {layout_addr:#x}")
            return None
        w, h, rgba = res
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        _write_png(out_path, w, h, rgba)
        _log(f"baked {os.path.basename(out_path)} {w}x{h} "
             f"({int((time.time() - t0) * 1000)} ms)")
        return out_path
    except Exception as e:
        _log(f"bake error: {e!r}")
        return None
