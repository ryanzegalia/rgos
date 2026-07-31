#!/usr/bin/env python3
"""Extract weapon pickup sprites from BUILD-engine games (Ken Silverman GRP +
.ART tiles + PALETTE.DAT). Multi-game: `python extract_build_icons.py <game>`.

  duke -> Duke Nukem 3D (DUKE3D.GRP)   tiles verified vs EDuke32 names.h
  sw   -> Shadow Warrior (SW.GRP)      tiles verified vs jonof/jfsw names2.h

Format (identical across both, confirmed vs jfbuild engine source):
  GRP  = b"KenSilverman"(12) + u32 numfiles + [12-byte name + u32 size]*n + data
  ART  = <4i (ver, numtiles[ignore], localtilestart, localtileend)
         + N int16 sizx + N int16 sizy + N int32 picanm + column-major pixels
  PAL  = PALETTE.DAT first 768 bytes, 6-bit VGA -> 8-bit (c<<2)|(c>>4)
  idx 255 = transparent.
"""
import struct, os, io, base64, json, sys
from PIL import Image, ImageDraw

# Point these at your own copies. FFICONS_OUT is where the PNGs land; each game's
# GRP comes from its own env var, or from argv[2].
OUTROOT = os.environ.get("FFICONS_OUT", "strip-icons")

GAMES = {
    "duke": {
        "grp": os.environ.get("DUKE3D_GRP", "DUKE3D.GRP"),
        "out": "duke3d",
        # strip slot (digit_name) -> tile ; foot has no pickup (text fallback)
        "tiles": {"2_pistol": 21, "3_shotgun": 28, "4_chaingun": 22, "5_rpg": 23,
                  "6_pipebomb": 26, "7_shrinker": 25, "8_devastator": 29,
                  "9_tripbomb": 27, "0_freeze": 24},
    },
    "sw": {
        "grp": os.environ.get("SW_GRP", "SW.GRP"),
        "out": "sw",
        # keys 1-0; 1 = Fist/Sword (no pickup, text). Verified jfsw names2.h ICON_*.
        "tiles": {"2_shuriken": 1793, "3_riotgun": 1794, "4_uzi": 1797,
                  "5_grenade": 1817, "6_missile": 1818, "7_sticky": 1842,
                  "8_guardhead": 1814, "9_heart": 1824, "0_railgun": 1811,
                  # extras (not on the 10-key strip, shown in contact sheet):
                  "x_nuke": 1809, "x_caltrops": 1829, "x_napalm": 3046},
    },
}


def grp_index(path):
    with open(path, "rb") as f:
        sig, numfiles = struct.unpack("<12sI", f.read(16))
        assert sig == b"KenSilverman", sig
        entries = [struct.unpack("<12sI", f.read(16)) for _ in range(numfiles)]
    offset = 16 + numfiles * 16
    index = {}
    for raw, size in entries:
        name = raw.rstrip(b"\x00").decode("ascii", "replace").upper()
        index[name] = (offset, size)
        offset += size
    return index


def read_bytes(path, off, size):
    with open(path, "rb") as f:
        f.seek(off)
        return f.read(size)


def palette(grp, idx):
    off, _ = idx["PALETTE.DAT"]
    pal = read_bytes(grp, off, 768)
    conv = lambda c: (c << 2) | (c >> 4)
    return [(conv(pal[i*3]), conv(pal[i*3+1]), conv(pal[i*3+2])) for i in range(256)]


def load_art(grp, idx, artname):
    off, size = idx[artname]
    b = read_bytes(grp, off, size)
    ver, numtiles, start, end = struct.unpack("<4i", b[:16])
    N = end - start + 1
    p = 16
    sx = struct.unpack("<%dh" % N, b[p:p+2*N]); p += 2*N
    sy = struct.unpack("<%dh" % N, b[p:p+2*N]); p += 2*N
    p += 4*N
    tiles, cur = {}, p
    for i in range(N):
        tiles[start+i] = (cur, sx[i], sy[i])
        cur += sx[i] * sy[i]
    return b, tiles, start, end


def render_tile(b, tiles, tn, pal):
    off, w, h = tiles[tn]
    if w <= 0 or h <= 0:
        return None
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    px = img.load()
    k = off
    for x in range(w):
        for y in range(h):
            v = b[k]; k += 1
            if v != 255:
                r, g, bl = pal[v]
                px[x, y] = (r, g, bl, 255)
    return img


def data_uri(img):
    buf = io.BytesIO(); img.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def main():
    game = sys.argv[1] if len(sys.argv) > 1 else "duke"
    cfg = GAMES[game]
    grp = sys.argv[2] if len(sys.argv) > 2 else cfg["grp"]
    if not os.path.exists(grp):
        sys.exit("no GRP at %r -- pass one as argv[2] or set the game's env var" % grp)
    out = os.path.join(OUTROOT, cfg["out"])
    os.makedirs(out, exist_ok=True)

    idx = grp_index(grp)
    arts = sorted(n for n in idx if n.startswith("TILES") and n.endswith(".ART"))
    print("%s: GRP %d files, %d ART files" % (game, len(idx), len(arts)))
    pal = palette(grp, idx)

    ranges = {}
    for a in arts:
        off, _ = idx[a]
        _, _, s, e = struct.unpack("<4i", read_bytes(grp, off, 16))
        ranges[a] = (s, e)
    def art_for(t):
        for a, (s, e) in ranges.items():
            if s <= t <= e:
                return a
        return None

    cache, uris, tiles_meta = {}, {}, []
    for slot, tn in cfg["tiles"].items():
        a = art_for(tn)
        if a is None:
            print("  %-13s tile %d -> NOT IN ANY ART" % (slot, tn)); continue
        if a not in cache:
            cache[a] = load_art(grp, idx, a)
        b, tmap, _, _ = cache[a]
        img = render_tile(b, tmap, tn, pal)
        if img is None:
            print("  %-13s tile %d (%s) -> EMPTY" % (slot, tn, a)); continue
        bbox = img.getbbox()
        if bbox:
            img = img.crop(bbox)
        img.save(os.path.join(out, "%s__t%d.png" % (slot, tn)))
        if not slot.startswith("x_"):
            uris[slot] = data_uri(img)
        tiles_meta.append(("%s t%d (%dx%d)" % (slot, tn, img.width, img.height), img))
        print("  %-13s tile %d (%s): %dx%d" % (slot, tn, a, img.width, img.height))

    with open(os.path.join(out, "icons.json"), "w") as f:
        json.dump(uris, f, indent=1)

    cols = 4
    cw, ch = 190, 150
    rows = (len(tiles_meta) + cols - 1) // cols
    sheet = Image.new("RGB", (cols*cw, rows*ch), (24, 22, 30))
    d = ImageDraw.Draw(sheet)
    for i, (label, img) in enumerate(tiles_meta):
        cx, cy = (i % cols)*cw, (i // cols)*ch
        scale = min((cw-24)/img.width, (ch-40)/img.height, 5)
        w, h = max(1, int(img.width*scale)), max(1, int(img.height*scale))
        big = img.resize((w, h), Image.NEAREST)
        for yy in range(cy+4, cy+ch-34, 8):
            for xx in range(cx+4, cx+cw-4, 8):
                s = 44 if ((xx//8+yy//8) % 2) else 34
                d.rectangle([xx, yy, xx+7, yy+7], fill=(s, s, s+6))
        sheet.paste(big, (cx+(cw-w)//2, cy+4+(ch-40-h)//2), big)
        d.text((cx+6, cy+ch-28), label, fill=(220, 210, 190))
    sheet.save(os.path.join(out, "_contact_sheet.png"))
    print("contact sheet ->", os.path.join(out, "_contact_sheet.png"))


if __name__ == "__main__":
    main()
