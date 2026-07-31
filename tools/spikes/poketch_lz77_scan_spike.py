"""Spike: offset-free asset extraction from a GBA Pokemon ROM.

Scans for GBA BIOS LZ77 (type 0x10) compressed blobs, decompresses candidates,
keeps ones whose decompressed size == 2048 bytes (64x64 4bpp = mon front pic),
renders a gallery sheet as grayscale PNG. Zero shipped assets, zero offsets.
"""
import sys, zipfile, io, struct
from PIL import Image

ROM_ZIP = r"Y:\emulation\roms\gba\Pokemon - Emerald Version (USA, Europe).zip"
OUT = sys.argv[1] if len(sys.argv) > 1 else "emerald_gallery.png"

def load_rom(path):
    with zipfile.ZipFile(path) as z:
        name = [n for n in z.namelist() if n.lower().endswith(".gba")][0]
        return z.read(name)

def lz77_decompress(data, pos, max_out=65536):
    """GBA BIOS LZ77 (SWI 0x11). Returns bytes or None."""
    if data[pos] != 0x10:
        return None
    out_size = data[pos+1] | (data[pos+2] << 8) | (data[pos+3] << 16)
    if out_size == 0 or out_size > max_out:
        return None
    out = bytearray()
    p = pos + 4
    n = len(data)
    while len(out) < out_size:
        if p >= n:
            return None
        flags = data[p]; p += 1
        for bit in range(8):
            if len(out) >= out_size:
                break
            if flags & (0x80 >> bit):
                if p + 1 >= n:
                    return None
                b1, b2 = data[p], data[p+1]; p += 2
                length = ((b1 >> 4) & 0xF) + 3
                disp = ((b1 & 0xF) << 8) | b2
                src = len(out) - disp - 1
                if src < 0:
                    return None
                for _ in range(length):
                    out.append(out[src]); src += 1
            else:
                out.append(data[p]); p += 1
    return bytes(out[:out_size])

def render_4bpp_tiles(data, tiles_w, tiles_h):
    """Decode GBA 4bpp linear tiles to a grayscale PIL image."""
    img = Image.new("L", (tiles_w * 8, tiles_h * 8))
    px = img.load()
    ntiles = min(len(data) // 32, tiles_w * tiles_h)
    for t in range(ntiles):
        tx, ty = (t % tiles_w) * 8, (t // tiles_w) * 8
        base = t * 32
        for row in range(8):
            for col in range(4):
                b = data[base + row * 4 + col]
                lo, hi = b & 0xF, b >> 4
                px[tx + col*2,     ty + row] = lo * 17
                px[tx + col*2 + 1, ty + row] = hi * 17
    return img

rom = load_rom(ROM_ZIP)
print(f"ROM loaded: {len(rom)} bytes")

hits = []
i = 0
n = len(rom)
while i < n - 4:
    if rom[i] == 0x10 and i % 4 == 0:
        size = rom[i+1] | (rom[i+2] << 8) | (rom[i+3] << 16)
        if size == 2048:  # 64x64 4bpp mon pic
            d = lz77_decompress(rom, i)
            if d is not None:
                hits.append((i, d))
                if len(hits) >= 96:
                    break
    i += 4

print(f"LZ77 blobs with 2048-byte payload found: {len(hits)}")

# gallery: each hit is a 64x64 sprite (8x8 tiles), lay out 12 per row
cols = 12
rows = (len(hits) + cols - 1) // cols
sheet = Image.new("L", (cols * 66, rows * 66), 40)
for idx, (off, d) in enumerate(hits):
    spr = render_4bpp_tiles(d, 8, 8)
    sheet.paste(spr, ((idx % cols) * 66 + 1, (idx // cols) * 66 + 1))
sheet = sheet.resize((sheet.width * 2, sheet.height * 2), Image.NEAREST)
sheet.save(OUT)
print(f"first hit offset: {hits[0][0]:#x}" if hits else "no hits")
print(f"saved {OUT}")
