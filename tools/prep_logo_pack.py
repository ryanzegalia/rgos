# SPDX-License-Identifier: GPL-2.0-or-later
"""prep_logo_pack.py -- extract per-system logos from Dan Patrick's professionally
redrawn pack (tools/logo-pack-recommended.zip, the archive.org "Recommended
Versions (Normal)" zip) into the frontend's logo dirs:

  Light - Color  ->  storage/lowerdeck/assets/theme/systems/<slug>.png
  Dark - Color   ->  storage/lowerdeck/assets/theme/systems-dark/<slug>.png

The pack ships true transparency, so unlike prep_system_logos.py there is no
background keying -- just alpha bbox-trim + LANCZOS downscale to the device
budget. Sources are the 3840x2160-max exports (extracted from the full-collection
zip download), so one LANCZOS from 4K = vector-grade edges at 480px;
the true SVG set (tools/logo-pack-svgs.zip) is reserved for arbitrary-size needs
(theme editor) since its file naming has no per-platform curated marker. Slugs missing from the map (moonlight, ports) keep their existing
hand-made logos untouched.
"""

import io
import os
import zipfile

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ZIP = os.path.join(HERE, "logo-pack-recommended-large.zip")   # 4K exports of the same curated picks
ROOT = "v2.1_Recommended_Versions_(Large)_(1_Per_Platform)_(Created_By_Dan_Patrick)"
OUT_LIGHT = os.path.join(HERE, "..", "storage", "lowerdeck", "assets", "theme", "systems")
OUT_DARK = os.path.join(HERE, "..", "storage", "lowerdeck", "assets", "theme", "systems-dark")
MAX_W, MAX_H = 480, 240   # plenty for 640x480 draws (cards ~190px, splash ~333px wide)

# device slug -> pack "Category/Filename.png" (US branding where the pack offers both)
SLUG_MAP = {
    "nes":          "Consoles/Nintendo Entertainment System.png",
    "snes":         "Consoles/Super Nintendo Entertainment System.png",
    "n64":          "Consoles/Nintendo 64.png",
    "gamecube":     "Consoles/Nintendo GameCube.png",
    "virtualboy":   "Consoles/Nintendo Virtual Boy.png",
    "gb":           "Handhelds/Nintendo Game Boy.png",
    "gbc":          "Handhelds/Nintendo Game Boy Color.png",
    "gba":          "Handhelds/Nintendo Game Boy Advance.png",
    "nds":          "Handhelds/Nintendo DS.png",
    "3ds":          "Handhelds/Nintendo 3DS.png",
    "psx":          "Consoles/Sony Playstation.png",
    "ps2":          "Consoles/Sony Playstation 2.png",
    "psp":          "Handhelds/Sony PSP.png",
    "megadrive":    "Consoles/Sega Genesis.png",
    "mastersystem": "Consoles/Sega Master System.png",
    "segacd":       "Consoles/Sega CD.png",
    "saturn":       "Consoles/Sega Saturn.png",
    "dreamcast":    "Consoles/Sega Dreamcast.png",
    "gamegear":     "Handhelds/Sega Game Gear.png",
    "pcenginecd":   "Consoles/NEC TurboGrafx-CD.png",
    "atari2600":    "Consoles/Atari 2600.png",
    "vectrex":      "Consoles/GCE Vectrex.png",
    "neogeo":       "Consoles/SNK Neo Geo.png",
    "wonderswan":   "Handhelds/WonderSwan.png",
    "arcade":       "Arcade/Arcade Classics.png",
    "pc":           "Computers/MS-DOS.png",
    "dos":          "Computers/MS-DOS.png",
}


def _prep(data: bytes) -> Image.Image:
    im = Image.open(io.BytesIO(data)).convert("RGBA")
    box = im.getbbox()
    if box:
        im = im.crop(box)
    if im.width > MAX_W or im.height > MAX_H:
        s = min(MAX_W / im.width, MAX_H / im.height)
        im = im.resize((max(1, int(im.width * s)), max(1, int(im.height * s))),
                       Image.LANCZOS)
    return im


def main() -> None:
    z = zipfile.ZipFile(ZIP)
    os.makedirs(OUT_LIGHT, exist_ok=True)
    os.makedirs(OUT_DARK, exist_ok=True)
    variants = (("Light - Color", OUT_LIGHT), ("Dark - Color", OUT_DARK),
                ("Light - Black & White", OUT_LIGHT + "-bw"),
                ("Dark - Black & White", OUT_DARK.replace("systems-dark", "systems-bw-dark")))
    for variant, out in variants:
        os.makedirs(out, exist_ok=True)
        done = missing = 0
        for slug, rel in sorted(SLUG_MAP.items()):
            name = f"{ROOT}/{variant}/{rel}"
            try:
                data = z.read(name)
            except KeyError:
                print(f"  MISSING in pack: {name}")
                missing += 1
                continue
            im = _prep(data)
            im.save(os.path.join(out, f"{slug}.png"))
            done += 1
        print(f"{variant}: {done} written, {missing} missing -> {os.path.normpath(out)}")


if __name__ == "__main__":
    main()
