#!/usr/bin/env python3
"""Extract Wolfenstein 3D weapon viewmodel sprites from VSWAP.WL1.

Third asset format: Wolf3D "compiled sprites" (column post-lists + a pre-biased
pixel pointer), decoded per the id 1992 source / Wolf4SDL SimpleScaleShape.
Palette + sprite indices verified against a real VSWAP.WL1 by the research pass.
"""
import struct, os, io, base64, json, sys
from PIL import Image, ImageDraw

# Point it at your own VSWAP: argv[1], or WOLF_VSWAP.
VSWAP = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("WOLF_VSWAP", "VSWAP.WL1")
OUT = os.path.join(os.environ.get("FFICONS_OUT", "strip-icons"), "wolf3d")
if not os.path.exists(VSWAP):
    sys.exit("no VSWAP at %r -- pass one as argv[1] or set WOLF_VSWAP" % VSWAP)
os.makedirs(OUT, exist_ok=True)

# final set: knife/pistol = viewmodel attack frames (starting weapons, no floor
# pickup); machine gun/chaingun = floor pickup sprites (the guns you grab).
WOLF = {
    "1_knife": 419,        # SPR_KNIFEATK3 -- hand + blade, reads clearly
    "2_pistol": 422,       # SPR_PISTOLATK1 -- pistol + hands, firing pose
    "3_machinegun": 29,    # floor machine gun pickup
    "4_chaingun": 30,      # floor gatling pickup
}

WOLF_PALETTE = [
    (0,0,0),(0,0,170),(0,170,0),(0,170,170),(170,0,0),(170,0,170),(170,85,0),(170,170,170),
    (85,85,85),(85,85,255),(85,255,85),(85,255,255),(255,85,85),(255,85,255),(255,255,85),(255,255,255),
    (238,238,238),(222,222,222),(210,210,210),(194,194,194),(182,182,182),(170,170,170),(153,153,153),(141,141,141),
    (125,125,125),(113,113,113),(101,101,101),(85,85,85),(72,72,72),(56,56,56),(44,44,44),(32,32,32),
    (255,0,0),(238,0,0),(226,0,0),(214,0,0),(202,0,0),(190,0,0),(178,0,0),(165,0,0),
    (153,0,0),(137,0,0),(125,0,0),(113,0,0),(101,0,0),(89,0,0),(76,0,0),(64,0,0),
    (255,218,218),(255,186,186),(255,157,157),(255,125,125),(255,93,93),(255,64,64),(255,32,32),(255,0,0),
    (255,170,93),(255,153,64),(255,137,32),(255,121,0),(230,109,0),(206,97,0),(182,85,0),(157,76,0),
    (255,255,218),(255,255,186),(255,255,157),(255,255,125),(255,250,93),(255,246,64),(255,246,32),(255,246,0),
    (230,218,0),(206,198,0),(182,174,0),(157,157,0),(133,133,0),(113,109,0),(89,85,0),(64,64,0),
    (210,255,93),(198,255,64),(182,255,32),(161,255,0),(145,230,0),(129,206,0),(117,182,0),(97,157,0),
    (218,255,218),(190,255,186),(157,255,157),(129,255,125),(97,255,93),(64,255,64),(32,255,32),(0,255,0),
    (0,255,0),(0,238,0),(0,226,0),(0,214,0),(4,202,0),(4,190,0),(4,178,0),(4,165,0),
    (4,153,0),(4,137,0),(4,125,0),(4,113,0),(4,101,0),(4,89,0),(4,76,0),(4,64,0),
    (218,255,255),(186,255,255),(157,255,255),(125,255,250),(93,255,255),(64,255,255),(32,255,255),(0,255,255),
    (0,230,230),(0,206,206),(0,182,182),(0,157,157),(0,133,133),(0,113,113),(0,89,89),(0,64,64),
    (93,190,255),(64,178,255),(32,170,255),(0,157,255),(0,141,230),(0,125,206),(0,109,182),(0,93,157),
    (218,218,255),(186,190,255),(157,157,255),(125,129,255),(93,97,255),(64,64,255),(32,36,255),(0,4,255),
    (0,0,255),(0,0,238),(0,0,226),(0,0,214),(0,0,202),(0,0,190),(0,0,178),(0,0,165),
    (0,0,153),(0,0,137),(0,0,125),(0,0,113),(0,0,101),(0,0,89),(0,0,76),(0,0,64),
    (40,40,40),(255,226,52),(255,214,36),(255,206,24),(255,194,8),(255,182,0),(182,32,255),(170,0,255),
    (153,0,230),(129,0,206),(117,0,182),(97,0,157),(80,0,133),(68,0,113),(52,0,89),(40,0,64),
    (255,218,255),(255,186,255),(255,157,255),(255,125,255),(255,93,255),(255,64,255),(255,32,255),(255,0,255),
    (226,0,230),(202,0,206),(182,0,182),(157,0,157),(133,0,133),(109,0,113),(89,0,89),(64,0,64),
    (255,234,222),(255,226,210),(255,218,198),(255,214,190),(255,206,178),(255,198,165),(255,190,157),(255,186,145),
    (255,178,129),(255,165,113),(255,157,97),(242,149,93),(234,141,89),(222,137,85),(210,129,80),(202,125,76),
    (190,121,72),(182,113,68),(170,105,64),(161,101,60),(157,97,56),(145,93,52),(137,89,48),(129,80,44),
    (117,76,40),(109,72,36),(93,64,32),(85,60,28),(72,56,24),(64,48,24),(56,44,20),(40,32,12),
    (97,0,101),(0,101,101),(0,97,97),(0,0,28),(0,0,44),(48,36,16),(72,0,72),(80,0,80),
    (0,0,52),(28,28,28),(76,76,76),(93,93,93),(64,64,64),(48,48,48),(52,52,52),(218,246,246),
    (186,234,234),(157,222,222),(117,202,202),(72,194,194),(32,182,182),(32,178,178),(0,165,165),(0,153,153),
    (0,141,141),(0,133,133),(0,125,125),(0,121,121),(0,117,117),(0,113,113),(0,109,109),(153,0,137),
]


def load_vswap(path):
    with open(path, "rb") as f:
        data = f.read()
    chunks, sprite_start, sound_start = struct.unpack_from("<HHH", data, 0)
    offsets = struct.unpack_from("<%dI" % chunks, data, 6)
    lengths = struct.unpack_from("<%dH" % chunks, data, 6 + 4 * chunks)
    return data, chunks, sprite_start, sound_start, offsets, lengths


def decode_sprite(chunk):
    leftpix, rightpix = struct.unpack_from("<HH", chunk, 0)
    ncols = rightpix - leftpix + 1
    dataofs = struct.unpack_from("<%dH" % ncols, chunk, 4)
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    px = img.load()
    for i, col in enumerate(range(leftpix, rightpix + 1)):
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
                r, g, b = WOLF_PALETTE[chunk[newstart + y]]
                px[col, y] = (r, g, b, 255)
    return img


def data_uri(img):
    buf = io.BytesIO(); img.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def main():
    data, chunks, sprite_start, sound_start, offsets, lengths = load_vswap(VSWAP)
    print("VSWAP: %d chunks, sprite_start=%d, sound_start=%d (%d sprites)"
          % (chunks, sprite_start, sound_start, sound_start - sprite_start))
    uris, tiles = {}, []
    for slot, rel in WOLF.items():
        idx = sprite_start + rel
        off, ln = offsets[idx], lengths[idx]
        if off == 0:
            print("  %-15s rel %d -> SPARSE (absent)" % (slot, rel)); continue
        img = decode_sprite(data[off:off + ln])
        bbox = img.getbbox()
        if bbox:
            img = img.crop(bbox)
        img.save(os.path.join(OUT, "%s.png" % slot))
        if not slot.startswith("x_"):
            uris[slot] = data_uri(img)
        tiles.append(("%s r%d (%dx%d)" % (slot, rel, img.width, img.height), img))
        print("  %-15s rel %d abs %d: %dx%d" % (slot, rel, idx, img.width, img.height))

    with open(os.path.join(OUT, "icons.json"), "w") as f:
        json.dump(uris, f, indent=1)

    cols = 4
    cw, ch = 190, 150
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols*cw, rows*ch), (24, 22, 30))
    d = ImageDraw.Draw(sheet)
    for i, (label, img) in enumerate(tiles):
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
    sheet.save(os.path.join(OUT, "_contact_sheet.png"))
    print("contact sheet ->", os.path.join(OUT, "_contact_sheet.png"))


if __name__ == "__main__":
    main()
