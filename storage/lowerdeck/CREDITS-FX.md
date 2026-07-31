# FX browser credits (shaders + overlays)

The in-game FX browser (fx_registry.py) ships and applies other people's work.
This file is the canonical credit map; the browser also shows a per-chip
"by <creator>" line, and the on-device overlay art carries its own
/storage/overlays/fx/CREDITS.txt.

## RetroArch shader presets (from libretro/glsl-shaders, baked into ROCKNIX
## at /tmp/shaders; credits verified from each file's own header, 2026-07-07)

| Chip | File | Creator | License |
|---|---|---|---|
| Sharp Bilinear | interpolation/sharp-bilinear.glslp | Themaister | Public domain |
| Sharp Scanlines | interpolation/sharp-bilinear-scanlines.glslp | rsn8887 (based on Themaister) | Public domain |
| Pixel AA | pixel-art-scaling/pixel_aa.glslp | fishku | CC0 |
| Pixellate | interpolation/pixellate.glslp | Fes | ISC-style |
| Bandlimit | interpolation/bandlimit-pixel.glslp | Themaister | MIT |
| ScaleHQ 2x | 2xScaleHQ.glslp | (no header credit) | -- |
| zFast CRT / zFast LCD | crt/zfast-crt, handheld/zfast-lcd | Greg Hogan (SoltanGris42) | GPLv2+ |
| CRT Pi | crt/crt-pi.glslp | davej | GPLv2+ |
| CRT 1-Tap | crt/crt-1tap.glslp | fishku (GLSL port: DariusG) | CC0 |
| Fakelottes | crt/fakelottes.glslp | hunterk, after Timothy Lottes | (crt-lottes is public domain) |
| Lottes Fast | crt/crt-lottes-fast.glslp | Timothy Lottes, adapted by hunterk | Public domain |
| Easymode | crt/crt-easymode.glslp | EasyMode | GPL |
| CRT Geom | crt/crt-geom.glslp | cgwg, Themaister, DOLLS | GPL-family |
| LCD 3x | handheld/lcd3x.glslp | Gigaherz | Public domain |
| Dot Matrix | handheld/dot.glslp | Themaister | Public domain |
| DMG Green | handheld/gameboy.glslp | Harlequin (Gameboy Classic Shader) | GPL |
| GBC/GBA Replica | handheld/lcd-grid-v2-*.glslp | cgwg (grid) + hunterk (color) | -- |
| GBC/GBA Colors | handheld/gbc-color, gba-color | hunterk | Public domain |
| Dither Mix | dithering/sgenpt-mix.glslp | Hyllian | MIT |
| GDAPT / MDAPT | dithering/gdapt, mdapt | Sp00kyFox | -- |
| CBOD | dithering/cbod_v1.glslp | Alexander Kulagin | BSD 2-clause |

## DraStic hook shaders (GLES ports embedded in libdrastouch-next.so)

| Chip | Lineage |
|---|---|
| Sharp Bilinear | Themaister |
| Shimmerless | (community sharp-shimmerless) |
| Quilez | Inigo Quilez (smooth Hermite interpolation) |
| Scanlines | (generic) |
| LCD 3x | Gigaherz |
| DS Phat (lcd1x-nds-color) | jdgleaver's lcd1x family |
| xBRZ | Zenju (algorithm); libretro GLSL port lineage |
| OmniScale | SameBoy project (Lior Halphon) |

## Overlay art (/storage/overlays/fx/)

All per-system shells trace to **1playerinsertcoin**'s Perfect overlay
designs, adapted to 640x480 by **mugwomp93** (muOS_Customization). Generic
CRT/scanline/grid art by **Jeltr0n** (Retro-Overlays; GB base art by
@creamydips). See /storage/overlays/fx/CREDITS.txt for the per-file map.

Community norm (verified 2026-07-07 research): bundle-with-credit is how
Onion OS / muOS / Knulli ship these same packs. No pack in this set carries
a formal license; keep attribution wherever the art goes.
## SIGNAL chips: CPU video filters (baked into ROCKNIX at
## /usr/share/retroarch/filters/{32bit,64bit}/video/; added 2026-07-07)

| Chip | File | Creator |
|---|---|---|
| Composite / S-Video / RF Antenna | Blargg_NTSC_SNES_*.filt | Blargg (Shay Green)'s NTSC filter library |
| MD Composite | Blargg_NTSC_SNES_Custom_pseudo_MD_Composite.filt | preset by Cyber, on Blargg's library (credit from the .filt's own header) |
| Phosphor | Phosphor2x.filt | (no header credit; libretro common filters) |

## Sideloaded shaders (/storage/shaders/sideload/ = the /tmp/shaders
## overlayfs upperdir, so they persist on the card and load by relative path)

| Chip | File | Creator | Source |
|---|---|---|---|
| Shimmer LCD | sideload/pixel_transparency/.../pixel_transparency-zfast_lcd.glslp | Matt Akins (final pass) over Greg Hogan's zfast_lcd | github.com/mattakins/Pixel_Transparency v2.0 "Sunlight Shimmer" (Mar 2026) |
| Sunlight GBC | sideload/pixel_transparency/.../pixel_transparency-authentic_gbc_fast.glslp | Matt Akins (authentic_gbc fast variant + transparency pass) | same repo |

No license file on the repo (copyright Matt Akins); personal-use with
attribution, same norm as the overlay packs.

Considered + SKIPPED 2026-07-07: hunterk's Frontlit-Reflective LCD (Apr 2026,
filthypants.blogspot.com) -- slang-only (hunterk/slang-shaders). Our RA video
driver is gl: .slangp is a silent no-op (= a lying chip). Revisit only with a
real GLSL port.
