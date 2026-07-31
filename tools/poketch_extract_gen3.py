#!/usr/bin/env python3
"""poketch_extract_gen3.py -- runtime asset extraction from a gen3 (GBA) Pokemon ROM.

Extracts colorized mon front sprites (normal + shiny) from the user's own ROM into a
per-gamecode skin cache. NOTHING is shipped: assets are derived on-device from the ROM
the player already has. Works on ROM hacks (Radical Red etc.) because nothing is
hardcoded -- pointer tables are DISCOVERED, not assumed:

  1. Scan the ROM for GBA BIOS LZ77 (0x10) blobs with sprite-sized (2048 = 64x64 4bpp)
     and palette-sized (32/64 byte) payloads.
  2. Find little-endian u32 references (0x08000000|offset) to those blobs, cluster the
     reference sites into stride-8 runs -> those runs ARE gMonFrontPicTable /
     gMonBackPicTable / gMonPaletteTable / gMonShinyPaletteTable.
  3. Pair sprite[i] with palette[i] by table index (= internal species id), decode
     4bpp + BGR555, write RGBA PNGs (color 0 transparent) + manifest.json.

Usage:
  python3 poketch_extract_gen3.py <rom.gba|rom.zip> [--out DIR] [--sheet N] [--back]
Out default: ./skins/<GAMECODE>/  (on device pass --out /storage/poketch/skins)
Pure stdlib decode; PNG save via PIL if present else pygame (device has pygame).
"""
import argparse
import binascii
import json
import os
import struct
import sys
import zipfile

GBA_ROM_BASE = 0x08000000
SPRITE_SIZE = 2048          # 64x64 4bpp
PAL_SIZES = (32, 64)        # 16 colors BGR555 (some hacks pad to 32 colors)
MIN_TABLE_RUN = 64          # a real species table has hundreds of entries


# ---------------------------------------------------------------- ROM loading

def load_rom(path):
    if path.lower().endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.lower().endswith(".gba")]
            if not names:
                raise SystemExit("no .gba inside zip")
            return z.read(names[0])
    with open(path, "rb") as f:
        return f.read()


def rom_gamecode(rom):
    try:
        return rom[0xAC:0xB0].decode("ascii")
    except Exception:
        return "UNKNOWN"


# ---------------------------------------------------------------- LZ77 (0x10)

def lz77_decompress(data, pos, expect=None, max_out=32768):
    """GBA BIOS LZ77 (SWI 0x11). Returns bytes or None. Strict bounds, fast bail."""
    if pos + 4 > len(data) or data[pos] != 0x10:
        return None
    out_size = data[pos + 1] | (data[pos + 2] << 8) | (data[pos + 3] << 16)
    if out_size == 0 or out_size > max_out:
        return None
    if expect is not None and out_size != expect:
        return None
    out = bytearray()
    p = pos + 4
    n = len(data)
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
                b1 = data[p]
                b2 = data[p + 1]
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


def scan_lz77(rom, wanted_sizes, aligned=True):
    """Find LZ77 blobs whose decompressed size is in wanted_sizes. Uses bytes.find()
    to jump between 0x10 bytes (C-speed skip). Sprites are 4-aligned in practice;
    mon PALETTES are packed unaligned -- pass aligned=False for those."""
    hits = {s: [] for s in wanted_sizes}
    i = rom.find(b"\x10")
    n = len(rom)
    while 0 <= i < n - 4:
        if not aligned or i % 4 == 0:
            size = rom[i + 1] | (rom[i + 2] << 8) | (rom[i + 3] << 16)
            if size in hits and lz77_decompress(rom, i, expect=size) is not None:
                hits[size].append(i)
        i = rom.find(b"\x10", i + 1)
    return hits


# ------------------------------------------------------- pointer table finder

def find_tables(rom, blob_offsets):
    """Find stride-8 pointer-table runs referencing the given blob offsets.

    For each blob, locate u32 references (0x08000000|off, little-endian) via
    bytes.find. Reference sites that chain at +8 strides form the species tables.
    Run extension tolerates entries pointing at other valid LZ77 blobs (Castform /
    Deoxys multi-frame quirks) as long as they rejoin the known set within a few
    entries. Returns list of (table_rom_offset, [entry_target_offset, ...]).
    """
    targets = set(blob_offsets)
    ref_sites = {}  # position of the u32 -> blob offset it points at
    for off in blob_offsets:
        needle = struct.pack("<I", GBA_ROM_BASE | off)
        j = rom.find(needle)
        while j != -1:
            if j % 4 == 0:
                ref_sites[j] = off
            j = rom.find(needle, j + 1)

    def entry_target(pos):
        if pos + 4 > len(rom):
            return None
        v = struct.unpack_from("<I", rom, pos)[0]
        off = v & ~GBA_ROM_BASE
        if (v >> 24) != 0x08 or off >= len(rom):
            return None
        return off

    used = set()
    tables = []
    for start in sorted(ref_sites):
        if start in used:
            continue
        # walk backwards to true table start -- bounded by ref membership: a bare
        # "any valid blob" rule glues adjacent tables together (front/back/palette
        # sit back-to-back in gen3), so misses only bridge small gaps between refs
        s = start
        misses = 0
        pos = start
        while True:
            prev = pos - 8
            t = entry_target(prev)
            if prev in ref_sites:
                s = prev
                misses = 0
            elif t is not None and misses < 8 and lz77_decompress(rom, t) is not None:
                misses += 1
            else:
                break
            pos = prev
        # walk forward collecting entries
        entries = []
        pos = s
        misses = 0
        while True:
            t = entry_target(pos)
            if pos in ref_sites:
                entries.append(ref_sites[pos])
                misses = 0
                used.add(pos)
            elif t is not None and lz77_decompress(rom, t) is not None:
                entries.append(t)  # valid blob outside our size class (Castform etc.)
                misses += 1
                if misses > 8:
                    break
            else:
                break
            pos += 8
        # trim out-of-class entries at both ends (keeps index 0 = species 0)
        while entries and entries[-1] not in targets:
            entries.pop()
        while entries and entries[0] not in targets:
            entries.pop(0)
            s += 8
        for sub_s, sub_entries in _split_by_tag(rom, s, entries):
            if len(sub_entries) >= MIN_TABLE_RUN:
                tables.append((sub_s, sub_entries))
    tables.sort(key=lambda t: t[0])
    return tables


def _split_by_tag(rom, s, entries):
    """Adjacent same-shape tables (normal/shiny palettes) glue into one run. Each
    entry carries a u16 species tag (offset +4 in palette structs, +6 in sprite
    structs) counting 0,1,2,... -- split the run where the sequence resets."""
    for field in (4, 6):
        tags = [struct.unpack_from("<H", rom, s + i * 8 + field)[0]
                for i in range(len(entries))]
        n_seq = min(8, len(tags))
        if n_seq >= 2 and tags[:n_seq] == list(range(tags[0], tags[0] + n_seq)):
            runs = []
            cur_s, cur = s, [entries[0]]
            for i in range(1, len(entries)):
                if tags[i] == tags[i - 1] + 1:
                    cur.append(entries[i])
                else:
                    runs.append((cur_s, cur))
                    cur_s, cur = s + i * 8, [entries[i]]
            runs.append((cur_s, cur))
            return runs
    return [(s, entries)]


# ---------------------------------------------------------------- image output

def decode_sprite_rgba(tile_data, pal_rgb, size=64):
    """4bpp linear tiles -> RGBA bytes (color index 0 = transparent)."""
    tw = size // 8
    out = bytearray(size * size * 4)
    ntiles = min(len(tile_data) // 32, tw * tw)
    for t in range(ntiles):
        tx = (t % tw) * 8
        ty = (t // tw) * 8
        base = t * 32
        for row in range(8):
            for col in range(4):
                b = tile_data[base + row * 4 + col]
                for k, idx in enumerate((b & 0xF, b >> 4)):
                    x = tx + col * 2 + k
                    y = ty + row
                    o = (y * size + x) * 4
                    if idx:
                        r, g, bb = pal_rgb[idx]
                        out[o:o + 4] = bytes((r, g, bb, 255))
    return bytes(out)


def decode_palette(pal_data):
    """BGR555 u16 stream -> list of (r,g,b) 8-bit tuples."""
    colors = []
    for i in range(0, min(len(pal_data), 32), 2):
        v = pal_data[i] | (pal_data[i + 1] << 8)
        colors.append((((v & 0x1F) * 255) // 31,
                       (((v >> 5) & 0x1F) * 255) // 31,
                       (((v >> 10) & 0x1F) * 255) // 31))
    while len(colors) < 16:
        colors.append((0, 0, 0))
    return colors


def save_png(path, w, h, rgba):
    try:
        from PIL import Image
        Image.frombytes("RGBA", (w, h), rgba).save(path)
        return
    except ImportError:
        pass
    _write_png_pure(path, w, h, rgba)


def _write_png_pure(path, w, h, rgba):
    """Minimal RGBA8 PNG writer, stdlib only (device has no PIL/pygame)."""
    import zlib

    def chunk(tag, payload):
        return (struct.pack(">I", len(payload)) + tag + payload +
                struct.pack(">I", binascii.crc32(tag + payload) & 0xFFFFFFFF))

    raw = b"".join(b"\x00" + rgba[y * w * 4:(y + 1) * w * 4]
                   for y in range(h))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) +
                chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


# ------------------------------------------------------------------- pipeline

def extract(rom_path, out_root, sheet=0, want_back=False, species_map_path=None):
    rom = load_rom(rom_path)
    gamecode = rom_gamecode(rom)
    crc = binascii.crc32(rom) & 0xFFFFFFFF
    print(f"ROM {os.path.basename(rom_path)}  gamecode={gamecode}  crc32={crc:08x}  {len(rom)} bytes")

    sprites = scan_lz77(rom, (SPRITE_SIZE,))[SPRITE_SIZE]
    ph = scan_lz77(rom, PAL_SIZES, aligned=False)
    pals = sorted(ph[32] + ph[64])
    print(f"scan: {len(sprites)} sprite-size blobs, {len(pals)} palette-size blobs")
    if len(sprites) < MIN_TABLE_RUN:
        raise SystemExit("not a gen3 mon ROM? too few sprite blobs")

    pic_tables = find_tables(rom, sprites)
    pal_tables = find_tables(rom, pals)
    # keep the two longest of each; ROM order: front before back, normal before shiny
    pic_tables = sorted(sorted(pic_tables, key=lambda t: -len(t[1]))[:2], key=lambda t: t[0])
    pal_tables = sorted(sorted(pal_tables, key=lambda t: -len(t[1]))[:2], key=lambda t: t[0])
    if not pic_tables or not pal_tables:
        raise SystemExit("pointer tables not found")
    front_tbl = pic_tables[0]
    back_tbl = pic_tables[1] if len(pic_tables) > 1 else None
    pal_tbl = pal_tables[0]
    shiny_tbl = pal_tables[1] if len(pal_tables) > 1 else None
    def tinfo(label, tbl):
        return f"{label} @{tbl[0]:#x} n={len(tbl[1])}" if tbl else f"{label}: NOT FOUND"
    print(tinfo("front", front_tbl) + " | " + tinfo("back", back_tbl))
    print(tinfo("palette", pal_tbl) + " | " + tinfo("shiny", shiny_tbl))

    # key by gamecode+crc: ROM hacks keep their base gamecode (Rogue = BPEE) and
    # must never clobber the vanilla game's cache
    out_dir = os.path.join(out_root, f"{gamecode}-{crc:08x}")
    for sub in ("front", "shiny") + (("back",) if want_back and back_tbl else ()):
        os.makedirs(os.path.join(out_dir, sub), exist_ok=True)

    internal_to_dex = {}
    if species_map_path and os.path.exists(species_map_path):
        with open(species_map_path) as f:
            internal_to_dex = json.load(f).get("gen3_to_dex", {})

    n = min(len(front_tbl[1]), len(pal_tbl[1]))
    written = 0
    palette_json = {}
    for i in range(n):
        tiles = lz77_decompress(rom, front_tbl[1][i], max_out=SPRITE_SIZE * 4)
        praw = lz77_decompress(rom, pal_tbl[1][i])
        if not tiles or not praw:
            continue
        pal = decode_palette(praw)
        save_png(os.path.join(out_dir, "front", f"{i}.png"), 64, 64,
                 decode_sprite_rgba(tiles[:SPRITE_SIZE], pal))
        palette_json[str(i)] = pal
        if shiny_tbl and i < len(shiny_tbl[1]):
            sraw = lz77_decompress(rom, shiny_tbl[1][i])
            if sraw:
                save_png(os.path.join(out_dir, "shiny", f"{i}.png"), 64, 64,
                         decode_sprite_rgba(tiles[:SPRITE_SIZE], decode_palette(sraw)))
        if want_back and back_tbl and i < len(back_tbl[1]):
            braw = lz77_decompress(rom, back_tbl[1][i], max_out=SPRITE_SIZE * 4)
            if braw:
                save_png(os.path.join(out_dir, "back", f"{i}.png"), 64, 64,
                         decode_sprite_rgba(braw[:SPRITE_SIZE], pal))
        written += 1

    manifest = {
        "source": os.path.basename(rom_path), "gamecode": gamecode,
        "crc32": f"{crc:08x}", "generation": 3, "sprites_written": written,
        "tables": {"front": front_tbl[0], "back": back_tbl[0] if back_tbl else None,
                   "palette": pal_tbl[0], "shiny": shiny_tbl[0] if shiny_tbl else None},
        "internal_to_dex": internal_to_dex,
    }
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f)
    with open(os.path.join(out_dir, "palettes.json"), "w") as f:
        json.dump(palette_json, f)
    print(f"wrote {written} species -> {out_dir}")

    try:
        extract_chrome(rom, out_dir)
    except Exception as e:               # chrome is best-effort, never fatal
        print(f"chrome extraction failed (deck will fall back): {e}")

    try:
        extract_encounters(rom, out_dir)
    except Exception as e:               # encounters are best-effort too
        print(f"encounter extraction failed (deck hides AREA data): {e}")

    if sheet:
        make_sheet(out_dir, min(sheet, written))
    return out_dir


def extract_chrome_only(rom_path, out_root):
    """Re-run just the chrome stage into the existing gamecode-crc cache."""
    rom = load_rom(rom_path)
    gamecode = rom_gamecode(rom)
    crc = binascii.crc32(rom) & 0xFFFFFFFF
    out_dir = os.path.join(out_root, f"{gamecode}-{crc:08x}")
    os.makedirs(out_dir, exist_ok=True)
    print(f"ROM {os.path.basename(rom_path)}  gamecode={gamecode}  crc32={crc:08x}")
    return extract_chrome(rom, out_dir)


# ------------------------------------------------------- UI chrome extraction
# Font glyphs / message-box frames / battle healthbox for the NATIVE deck skin.
# Discovered STRUCTURALLY (no per-game offsets) so hacks + all gen3 games with
# the standard text engine work. Verified against pret pokefirered_rev1.sym
# ground truth (font 0x1ff370, frame table 0x471eec, healthbox 0xd1f340) and
# live on FR/LG/Emerald; R/S use the older engine and Rogue rebuilds frames --
# both simply yield no chrome/ (deck falls back to the theme skin).
#
# Cache additions:  chrome/font_{dark,white,classes}.png  (256x512 atlas,
#   16x16 cells, cell index == gen3 char code)  + font_widths.json (u8[512])
#   chrome/frames/frameNN.png (24x24 3x3 nine-slice sheets) + frames.json
#   chrome/healthbox_{player,opponent}.png (128x32) + healthbox_pal.json
#   chrome/manifest.json  {font, frames, healthbox}

FONT_SCHEMES = {
    "dark": {1: (80, 80, 80, 255), 2: (208, 208, 208, 255), 3: None},
    "white": {1: (248, 248, 248, 255), 2: (112, 112, 112, 255), 3: None},
    # marker colors for future palette-swap renderers
    "classes": {1: (255, 0, 0, 255), 2: (0, 255, 0, 255), 3: (0, 0, 255, 255)},
}


def _glyph_px(glyphs, gi):
    """64B 2bpp glyph -> 16x16 indices. Tiles TL,TR,BL,BR; u16 rows MSB-first."""
    px = [[0] * 16 for _ in range(16)]
    for t in range(4):
        base = gi * 64 + t * 16
        ox, oy = (t % 2) * 8, (t // 2) * 8
        for row in range(8):
            v = glyphs[base + row * 2] | (glyphs[base + row * 2 + 1] << 8)
            for x in range(8):
                px[oy + row][ox + x] = (v >> ((7 - x) * 2)) & 3
    return px


def _glyph_ink_w(glyphs, gi):
    w = 0
    for row in _glyph_px(glyphs, gi):
        for x in range(15, w - 1, -1):
            if row[x]:
                w = max(w, x + 1)
                break
    return w


def find_normal_font(rom):
    """The 512-entry u8 width table (all 1..15, mode 6) sits directly after the
    0x8000-byte glyph block. Validate by requiring ink for A-Z (codes 0xBB..)
    consistent with the table. Returns (glyphs_off, widths_off) or None."""
    import re
    for m in re.finditer(rb"[\x01-\x0f]{500,}", rom):
        for w_off in {m.start(), m.end() - 512}:
            g_off = w_off - 0x8000
            if g_off < 0:
                continue
            if len(rom) - w_off < 512:
                continue
            glyphs = rom[g_off:w_off]
            ok = sum(1 for c in range(0xBB, 0xD5)
                     if 0 < _glyph_ink_w(glyphs, c) <= rom[w_off + c] + 1)
            if ok >= 24:
                return g_off, w_off
    return None


def _rom_ptr(rom, pos):
    if pos + 4 > len(rom):
        return None
    v = struct.unpack_from("<I", rom, pos)[0]
    off = v & ~GBA_ROM_BASE
    return off if (v >> 24) == 0x08 and off < len(rom) else None


def _valid_frame_entry(rom, gfx, pal):
    """Real frame: 16-color BGR555 palette + solid-fill center tile."""
    if pal + 32 > len(rom) or gfx + 0x120 > len(rom):
        return False
    vals = struct.unpack_from("<16H", rom, pal)
    if any(v & 0x8000 for v in vals) or len(set(vals)) < 4:
        return False
    return len(set(rom[gfx + 128:gfx + 160])) == 1


def find_user_frames(rom):
    """The user-selectable frame table: >=8 consecutive {gfx ptr, pal ptr}
    pairs, palette pointers stepping by exactly 0x20 (FR/LG: 10, RSE: 20)."""
    n = len(rom)
    i = 0
    while i < n - 16:
        g0, p0 = _rom_ptr(rom, i), _rom_ptr(rom, i + 4)
        g1, p1 = _rom_ptr(rom, i + 8), _rom_ptr(rom, i + 12)
        if None in (g0, p0, g1, p1) or p1 - p0 != 0x20 \
           or not 0x40 <= g1 - g0 <= 0x400:
            i += 4
            continue
        entries = [(g0, p0), (g1, p1)]
        j = i + 16
        while j < n - 8:
            g, p = _rom_ptr(rom, j), _rom_ptr(rom, j + 4)
            if g is None or p is None or p - entries[-1][1] != 0x20 \
               or not 0x40 <= g - entries[-1][0] <= 0x400:
                break
            entries.append((g, p))
            j += 8
        if len(entries) >= 8 and \
           sum(_valid_frame_entry(rom, g, p) for g, p in entries[:4]) >= 3:
            return entries
        i += 4
    return None


def _lz77_end(data, pos):
    """Offset just past an lz77 blob's compressed bytes (for chain walking)."""
    out_size = data[pos + 1] | (data[pos + 2] << 8) | (data[pos + 3] << 16)
    out, p, n = 0, pos + 4, len(data)
    while out < out_size:
        if p >= n:
            return None
        flags = data[p]
        p += 1
        for bit in range(8):
            if out >= out_size:
                break
            if flags & (0x80 >> bit):
                out += ((data[p] >> 4) & 0xF) + 3
                p += 2
            else:
                out += 1
                p += 1
    return p


def find_healthbox(rom):
    """Singles healthbox pair = the unique chain of lz77 blobs sized
    4096 (player) + 2048 (opponent) + 2048 + 2048, tightly packed."""
    i = rom.find(b"\x10\x00\x10\x00")
    while i != -1:
        if lz77_decompress(rom, i, expect=4096):
            chain, pos = [i], i
            for _ in range(3):
                end = _lz77_end(rom, pos)
                if end is None:
                    break
                nxt = next((k for k in range(end, min(end + 16, len(rom) - 4))
                            if rom[k] == 0x10 and
                            lz77_decompress(rom, k, expect=2048)), None)
                if nxt is None:
                    break
                chain.append(nxt)
                pos = nxt
            if len(chain) >= 4:
                return chain[0], chain[1]
        i = rom.find(b"\x10\x00\x10\x00", i + 1)
    return None


def find_healthbox_pal(rom):
    """Healthbox palette: 16 BGR555 colors with cream (31,31,27) at slot 2 and
    the dark border gray at slot 1."""
    cream = struct.pack("<H", 31 | 31 << 5 | 27 << 10)
    j = rom.find(cream)
    while j != -1:
        off = j - 4                      # cream at slot 2
        if off >= 0:
            vals = struct.unpack_from("<16H", rom, off)
            if all(v & 0x8000 == 0 for v in vals) and vals[1] in (0x2108, 0x1084):
                return off
        j = rom.find(cream, j + 2)
    return None


def _canvas(w, h):
    return bytearray(w * h * 4)


def _put(buf, w, x, y, rgba):
    o = (y * w + x) * 4
    buf[o:o + 4] = bytes(rgba)


def _tile4_blit(buf, w, tile, pal, ox, oy):
    for row in range(8):
        for col in range(4):
            b = tile[row * 4 + col]
            for k, idx in enumerate((b & 0xF, b >> 4)):
                if idx:
                    _put(buf, w, ox + col * 2 + k, oy + row, pal[idx] + (255,))


def extract_chrome(rom, out_dir):
    """Extract font/frames/healthbox into <cache>/chrome/. Never raises --
    anything not found is reported absent and the deck falls back."""
    chrome = os.path.join(out_dir, "chrome")
    os.makedirs(chrome, exist_ok=True)
    manifest = {"font": False, "frames": 0, "healthbox": False}

    font = find_normal_font(rom)
    if font:
        g_off, w_off = font
        glyphs = rom[g_off:w_off]
        aw, ah = 16 * 16, 32 * 16
        for scheme, colors in FONT_SCHEMES.items():
            buf = _canvas(aw, ah)
            for gi in range(512):
                px = _glyph_px(glyphs, gi)
                ox, oy = (gi % 16) * 16, (gi // 16) * 16
                for y in range(16):
                    for x in range(16):
                        c = colors.get(px[y][x])
                        if c:
                            _put(buf, aw, ox + x, oy + y, c)
            save_png(os.path.join(chrome, f"font_{scheme}.png"), aw, ah, bytes(buf))
        with open(os.path.join(chrome, "font_widths.json"), "w") as f:
            json.dump(list(rom[w_off:w_off + 512]), f)
        manifest["font"] = True
        print(f"chrome: font @{g_off:#x} widths @{w_off:#x}")

    frames = find_user_frames(rom)
    if frames:
        fdir = os.path.join(chrome, "frames")
        os.makedirs(fdir, exist_ok=True)
        pals = {}
        for fi, (gfx, pal_off) in enumerate(frames, 1):
            pal = decode_palette(rom[pal_off:pal_off + 32])
            buf = _canvas(24, 24)
            for t in range(9):
                _tile4_blit(buf, 24, rom[gfx + t * 32:gfx + (t + 1) * 32],
                            pal, (t % 3) * 8, (t // 3) * 8)
            save_png(os.path.join(fdir, f"frame{fi:02d}.png"), 24, 24, bytes(buf))
            pals[str(fi)] = pal
        with open(os.path.join(chrome, "frames.json"), "w") as f:
            json.dump({"count": len(frames), "palettes": pals}, f)
        manifest["frames"] = len(frames)
        print(f"chrome: {len(frames)} user frames")

    hb = find_healthbox(rom)
    hb_pal_off = find_healthbox_pal(rom)
    if hb and hb_pal_off is not None:
        pal = decode_palette(rom[hb_pal_off:hb_pal_off + 32])
        for name, off in (("player", hb[0]), ("opponent", hb[1])):
            data = lz77_decompress(rom, off, max_out=4096)
            buf = _canvas(128, 32)
            # two 64x32 OAM sprites (8x4 tiles each), side by side
            for chunk in range(2):
                cbase = chunk * 1024
                if cbase >= len(data):
                    break
                for t in range(32):
                    _tile4_blit(buf, 128, data[cbase + t * 32:cbase + (t + 1) * 32],
                                pal, chunk * 64 + (t % 8) * 8, (t // 8) * 8)
            save_png(os.path.join(chrome, f"healthbox_{name}.png"), 128, 32, bytes(buf))
        with open(os.path.join(chrome, "healthbox_pal.json"), "w") as f:
            json.dump(pal, f)
        manifest["healthbox"] = True
        print(f"chrome: healthbox @{hb[0]:#x}/{hb[1]:#x} pal @{hb_pal_off:#x}")

    with open(os.path.join(chrome, "manifest.json"), "w") as f:
        json.dump(manifest, f)
    return manifest


# ------------------------------------------------- wild encounter extraction
# gWildMonHeaders: 20-byte entries {mapGroup u8, mapNum u8, pad2,
#   landMonsInfo*, waterMonsInfo*, rockSmashMonsInfo*, fishingMonsInfo*},
# terminated by {0xFF, 0xFF, pad2, NULL x4}. Each WildPokemonInfo =
# {encounterRate u8, pad3, WildPokemon*}; WildPokemon = {minLevel u8,
#   maxLevel u8, species u16}. Slot counts are engine-fixed per kind
# (land 12 / water 5 / rock 5 / fishing 10). DISCOVERED, not assumed:
# find the unique terminator, walk backwards validating entries -- works on
# FR/LG/RSE and hacks that keep the standard wild engine (edited tables come
# along for free; a rebuilt engine just yields no encounters.json).

WILD_KINDS = (("land", 12), ("water", 5), ("rock", 5), ("fish", 10))
WILD_TERM = b"\xff\xff\x00\x00" + b"\x00" * 16


def _wild_info_valid(rom, off, nslots):
    """WildPokemonInfo sanity: plausible rate + nslots plausible slots."""
    if off + 8 > len(rom):
        return False
    slots = _rom_ptr(rom, off + 4)
    if slots is None or slots + nslots * 4 > len(rom):
        return False
    for i in range(nslots):
        mn, mx = rom[slots + i * 4], rom[slots + i * 4 + 1]
        species = struct.unpack_from("<H", rom, slots + i * 4 + 2)[0]
        if not (1 <= mn <= 100 and mn <= mx <= 100 and 1 <= species < 2048):
            return False
    return True


def _wild_entry_valid(rom, pos):
    if pos + 20 > len(rom) or rom[pos] == 0xFF or rom[pos + 1] == 0xFF \
            or rom[pos + 2:pos + 4] != b"\x00\x00":
        return False
    seen = 0
    for fi, (_, nslots) in enumerate(WILD_KINDS):
        v = struct.unpack_from("<I", rom, pos + 4 + fi * 4)[0]
        if v == 0:
            continue
        off = v & ~GBA_ROM_BASE
        if (v >> 24) != 0x08 or off >= len(rom) \
                or not _wild_info_valid(rom, off, nslots):
            return False
        seen += 1
    return seen > 0


def find_wild_headers(rom):
    """(table_offset, n_entries) of the longest valid run ending at a
    terminator, or None."""
    best = None
    j = rom.find(WILD_TERM)
    while j != -1:
        pos, n = j, 0
        while pos >= 20 and _wild_entry_valid(rom, pos - 20):
            pos -= 20
            n += 1
        if n >= 20 and (best is None or n > best[1]):
            best = (pos, n)
        j = rom.find(WILD_TERM, j + 4)
    return best


def _parse_wild_info(rom, off, nslots):
    slots_off = _rom_ptr(rom, off + 4)
    slots = []
    for i in range(nslots):
        mn, mx = rom[slots_off + i * 4], rom[slots_off + i * 4 + 1]
        species = struct.unpack_from("<H", rom, slots_off + i * 4 + 2)[0]
        slots.append([mn, mx, species])
    return {"rate": rom[off], "slots": slots}


def extract_encounters(rom, out_dir):
    """Write <cache>/encounters.json: {"maps": {"group.num": {kind: info}}}."""
    hit = find_wild_headers(rom)
    if not hit:
        print("encounters: gWildMonHeaders not found")
        return None
    table, n = hit
    maps = {}
    for e in range(n):
        pos = table + e * 20
        key = "%d.%d" % (rom[pos], rom[pos + 1])
        entry = {}
        for fi, (kind, nslots) in enumerate(WILD_KINDS):
            v = struct.unpack_from("<I", rom, pos + 4 + fi * 4)[0]
            if v:
                entry[kind] = _parse_wild_info(rom, v & ~GBA_ROM_BASE, nslots)
        if entry:
            maps.setdefault(key, entry)
    with open(os.path.join(out_dir, "encounters.json"), "w") as f:
        json.dump({"table": table, "maps": maps}, f)
    print(f"encounters: table @{table:#x}, {n} headers, {len(maps)} maps")
    return maps


def extract_encounters_only(rom_path, out_root):
    """Re-run just the encounter stage into the existing gamecode-crc cache."""
    rom = load_rom(rom_path)
    gamecode = rom_gamecode(rom)
    crc = binascii.crc32(rom) & 0xFFFFFFFF
    out_dir = os.path.join(out_root, f"{gamecode}-{crc:08x}")
    os.makedirs(out_dir, exist_ok=True)
    print(f"ROM {os.path.basename(rom_path)}  gamecode={gamecode}  crc32={crc:08x}")
    return extract_encounters(rom, out_dir)


def make_sheet(out_dir, count, cols=12):
    """Colorized proof sheet from written PNGs (needs PIL; workstation-only aid)."""
    from PIL import Image
    rows = (count + cols - 1) // cols
    sheet = Image.new("RGBA", (cols * 66, rows * 66), (24, 24, 24, 255))
    for i in range(1, count + 1):
        p = os.path.join(out_dir, "front", f"{i}.png")
        if os.path.exists(p):
            sheet.paste(Image.open(p), (((i - 1) % cols) * 66 + 1, ((i - 1) // cols) * 66 + 1))
    dest = os.path.join(out_dir, "proof_sheet.png")
    sheet.resize((sheet.width * 2, sheet.height * 2), Image.NEAREST).save(dest)
    print(f"proof sheet -> {dest}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("rom")
    ap.add_argument("--out", default="skins")
    ap.add_argument("--sheet", type=int, default=0)
    ap.add_argument("--back", action="store_true")
    ap.add_argument("--chrome-only", action="store_true",
                    help="only (re)extract font/frames/healthbox into the cache")
    ap.add_argument("--enc-only", action="store_true",
                    help="only (re)extract wild encounter tables into the cache")
    ap.add_argument("--species-map", default=os.path.join(
        os.path.dirname(__file__), "..", "storage", "lowerdeck", "poketch",
        "data", "species_maps.json"))
    a = ap.parse_args()
    if a.enc_only:
        extract_encounters_only(a.rom, a.out)
    elif a.chrome_only:
        extract_chrome_only(a.rom, a.out)
    else:
        extract(a.rom, a.out, sheet=a.sheet, want_back=a.back,
                species_map_path=a.species_map)


if __name__ == "__main__":
    main()
