#!/usr/bin/env python3
"""Extract DOOM weapon sprites from a WAD as trimmed transparent PNG icons.

POC for the DOS-surface hotkey strip icon treatment: prove that authentic
in-game art can be lifted straight from the shipped game data (zero scraping).
WAD picture (patch) format is shared by DOOM/DOOM II/Heretic/Hexen/Strife.
"""
import struct, os, io, base64, json, sys
from PIL import Image

# Point it at your own WAD: argv[1], or DOOM_WAD. A registered/Ultimate WAD has all
# seven weapons; shareware DOOM1.WAD is missing the later ones.
WAD = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("DOOM_WAD", "DOOM.WAD")
OUT = os.path.join(os.environ.get("FFICONS_OUT", "strip-icons"), "doom")
if not os.path.exists(WAD):
    sys.exit("no WAD at %r -- pass one as argv[1] or set DOOM_WAD" % WAD)
os.makedirs(OUT, exist_ok=True)

# key slot -> candidate sprite lumps (pickup first, then first-person "ready")
CANDIDATES = {
    "1_fists":    ["PUNGA0", "SAWGA0", "CSAWA0"],   # fist / chainsaw
    "2_pistol":   ["PISGA0"],                        # no pickup exists
    "3_shotgun":  ["SHOTA0", "SHTGA0"],
    "4_chaingun": ["MGUNA0", "CHGGA0"],
    "5_rocket":   ["LAUNA0", "MISGA0"],
    "6_plasma":   ["PLASA0", "PLSGA0"],
    "7_bfg":      ["BFUGA0", "BFGGA0"],
}


def read_wad(path):
    with open(path, "rb") as f:
        data = f.read()
    magic, numlumps, infotableofs = struct.unpack("<4sii", data[:12])
    lumps = {}
    for i in range(numlumps):
        off = infotableofs + i * 16
        filepos, size = struct.unpack("<ii", data[off:off + 8])
        name = data[off + 8:off + 16].split(b"\x00")[0].decode("ascii", "replace")
        lumps[name] = (filepos, size)
    return data, lumps, magic


def palette(data, lumps):
    pos, size = lumps["PLAYPAL"]
    pal = data[pos:pos + 768]
    return [(pal[i * 3], pal[i * 3 + 1], pal[i * 3 + 2]) for i in range(256)]


def render(data, lumps, name, pal):
    pos, size = lumps[name]
    b = data[pos:pos + size]
    width, height, loff, toff = struct.unpack("<hhhh", b[:8])
    colofs = struct.unpack("<%di" % width, b[8:8 + 4 * width])
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    px = img.load()
    for x in range(width):
        ptr = colofs[x]
        while True:
            topdelta = b[ptr]; ptr += 1
            if topdelta == 0xFF:
                break
            length = b[ptr]; ptr += 1
            ptr += 1  # unused pad
            for y in range(length):
                idx = b[ptr]; ptr += 1
                yy = topdelta + y
                if 0 <= yy < height and 0 <= x < width:
                    r, g, bl = pal[idx]
                    px[x, yy] = (r, g, bl, 255)
            ptr += 1  # unused pad
    return img


def data_uri(img):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def main():
    data, lumps, magic = read_wad(WAD)
    print("WAD:", magic, len(lumps), "lumps")
    pal = palette(data, lumps)
    uris = {}
    tiles = []  # (label, img) for a contact sheet
    for slot, cands in CANDIDATES.items():
        for name in cands:
            if name not in lumps:
                print("  %-10s %s: MISSING" % (slot, name))
                continue
            img = render(data, lumps, name, pal)
            bbox = img.getbbox()
            if bbox:
                img = img.crop(bbox)
            fn = "%s__%s.png" % (slot, name)
            img.save(os.path.join(OUT, fn))
            print("  %-10s %s: %dx%d -> %s" % (slot, name, img.width, img.height, fn))
            uris.setdefault(slot, {})[name] = data_uri(img)
            tiles.append(("%s %s (%dx%d)" % (slot, name, img.width, img.height), img))

    with open(os.path.join(OUT, "icons.json"), "w") as f:
        json.dump(uris, f, indent=1)

    # contact sheet: each tile scaled to 96px tall on a dark checker, labelled
    from PIL import ImageDraw, ImageFont
    cols = 4
    cw, ch = 180, 150
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * cw, rows * ch), (24, 22, 30))
    d = ImageDraw.Draw(sheet)
    for i, (label, img) in enumerate(tiles):
        cx, cy = (i % cols) * cw, (i // cols) * ch
        scale = min((cw - 20) / img.width, (ch - 40) / img.height, 5)
        w, h = max(1, int(img.width * scale)), max(1, int(img.height * scale))
        big = img.resize((w, h), Image.NEAREST)
        # checker behind
        for yy in range(cy + 4, cy + ch - 34, 8):
            for xx in range(cx + 4, cx + cw - 4, 8):
                shade = 44 if ((xx // 8 + yy // 8) % 2) else 34
                d.rectangle([xx, yy, xx + 7, yy + 7], fill=(shade, shade, shade + 6))
        sheet.paste(big, (cx + (cw - w) // 2, cy + 4 + (ch - 40 - h) // 2), big)
        d.text((cx + 6, cy + ch - 28), label, fill=(220, 210, 190))
    sheet.save(os.path.join(OUT, "_contact_sheet.png"))
    print("contact sheet ->", os.path.join(OUT, "_contact_sheet.png"))


if __name__ == "__main__":
    main()
