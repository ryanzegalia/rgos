# SPDX-License-Identifier: GPL-2.0-or-later
"""fx_registry.py -- the curated shader + overlay catalog behind the in-game FX browser.

Pure data + selection logic (no SDL, unit-testable off-device). catalog.py renders it.

Design contract (from the 2026-07-07 shader + overlay research doc):
  * CURATED, not a dump -- the full 1800-preset tree stays behind the menu-side picker
    (choices.py). The browser shows only chips we can stand behind on THIS GPU.
  * Every chip that names a creator got that name from the shader file's own header
    (verified on-device 2026-07-07) -- we ship other people's work, so we credit it.
  * perf is the honest cost tier ON THIS DEVICE (Mali GPU, dual 640x480):
    1 = light (full speed), 2 = med (fine for most cores), 3 = heavy (measured pain).
    Tiers seeded from research + prior measurements (xbrz 6-9fps); recalibrate with
    tools/fx_bench.sh whenever a chip is added.
  * live=True applies instantly (DS hook ctl file / RA netcmd SET_SHADER);
    live=False is honest about applying at next launch (overlays via <sys>.overlayset).
  * RA values are paths RELATIVE to /tmp/shaders (what setsettings.sh stores); DS values
    are libdrastouch-next DSHOOK_SHADER names; overlay values are files under
    /storage/overlays (what setsettings.sh set_overlay expects).
  * A chip pointing at a missing file is a lying chip: verify_values() exists so the
    deploy loop can assert every value resolves on-device.
"""

import collections
import os

Cat = collections.namedtuple("Cat", "key label")
Fx = collections.namedtuple("Fx", "value label blurb credit perf live")

PERF_LABEL = {1: "light", 2: "med", 3: "heavy"}

CAT_SHARP = Cat("sharp", "SHARP")
CAT_CRT = Cat("crt", "CRT")
CAT_LCD = Cat("lcd", "LCD")
CAT_COLOR = Cat("color", "COLOR")
CAT_BLEND = Cat("blend", "BLEND")
CAT_SIGNAL = Cat("signal", "SIGNAL")
CAT_OVERLAY = Cat("overlay", "OVERLAY")

# ---------------------------------------------------------------- DraStic (DS hook)
# Names must match libdrastouch-next's DSHOOK_SHADER lookup table exactly.

_DS = (
    (CAT_SHARP, (
        Fx("sharp-bilinear", "Sharp Bilinear", "crisp pixels, smooth scrolling",
           "Themaister", 1, True),
        Fx("sharp-shimmerless", "Shimmerless", "sharpest, zero scroll shimmer",
           "", 1, True),
        Fx("quilez", "Quilez", "gently smoothed, no blur",
           "Inigo Quilez", 1, True),
        Fx("omniscale", "OmniScale", "light smart upscale",
           "SameBoy project", 2, True),
        Fx("xbrz", "xBRZ", "gorgeous 2D smoothing - ~8fps here",
           "Zenju", 3, True),
    )),
    (CAT_LCD, (
        Fx("lcd3x", "LCD 3x", "RGB subpixel + row gaps",
           "Gigaherz", 1, True),
        Fx("lcd1x-nds-color", "DS Phat", "original DS Phat look",
           "jdgleaver", 1, True),
    )),
    (CAT_CRT, (
        Fx("scanlines", "Scanlines", "darkened alternate rows",
           "", 1, True),
    )),
)

# ---------------------------------------------------------------- RetroArch shaders
# Every path verified present under /tmp/shaders (glslp only -- gl driver) 2026-07-07.

_RA_SHARP = (
    Fx("interpolation/sharp-bilinear.glslp", "Sharp Bilinear",
       "crisp pixels, smooth scrolling", "Themaister", 1, True),
    Fx("pixel-art-scaling/pixel_aa.glslp", "Pixel AA",
       "sharp edges, zero shimmer", "fishku", 1, True),
    Fx("interpolation/pixellate.glslp", "Pixellate",
       "clean blocky pixels at any scale", "Fes", 1, True),
    Fx("interpolation/bandlimit-pixel.glslp", "Bandlimit",
       "smooth odd-size scaling, no blur", "Themaister", 1, True),
    Fx("2xScaleHQ.glslp", "ScaleHQ 2x",
       "smart 2D smoothing", "", 1, True),
)

_RA_CRT = (
    Fx("crt/zfast-crt.glslp", "zFast CRT",
       "light CRT, built for handheld GPUs", "Greg Hogan", 1, True),
    Fx("crt/crt-pi.glslp", "CRT Pi",
       "scanlines + curve, Pi-class cheap", "davej", 1, True),
    Fx("crt/crt-1tap.glslp", "CRT 1-Tap",
       "one-pass scanline, sharp + punchy", "fishku", 1, True),
    Fx("interpolation/sharp-bilinear-scanlines.glslp", "Sharp Scanlines",
       "crisp pixels + light scanlines", "rsn8887", 1, True),
    Fx("crt/fakelottes.glslp", "Fakelottes",
       "scanlines + curve + mask, cheap", "hunterk", 1, True),
    Fx("crt/crt-lottes-fast.glslp", "Lottes Fast",
       "the full CRT feel in one pass", "Timothy Lottes", 1, True),
    Fx("crt/crt-easymode.glslp", "Easymode",
       "clean CRT mask + scanlines", "EasyMode", 1, True),
    Fx("crt/crt-geom.glslp", "CRT Geom",
       "curved-glass CRT classic - ~40fps here", "cgwg", 3, True),
)

_RA_LCD = (
    Fx("handheld/zfast-lcd.glslp", "zFast LCD",
       "light LCD grid, full speed", "Greg Hogan", 1, True),
    Fx("handheld/lcd3x.glslp", "LCD 3x",
       "RGB subpixel + row gaps", "Gigaherz", 1, True),
    Fx("handheld/dot.glslp", "Dot Matrix",
       "chunky dot grid, DMG vibe", "Themaister", 1, True),
    # sideloaded 2026-era (lives on the card: /storage/shaders = /tmp/shaders upperdir)
    Fx("sideload/pixel_transparency/presets/pixel_transparency/"
       "pixel_transparency-zfast_lcd.glslp", "Shimmer LCD",
       "zFast grid + sunlight shimmer physics", "Matt Akins", 1, True),
)

# dither-blend: melts mesh/checkerboard dithering into the transparency the
# original composite-video output implied (Genesis waterfalls, PS1 shadows).
_RA_BLEND = (
    Fx("dithering/sgenpt-mix.glslp", "Dither Mix",
       "melts dither into transparency", "Hyllian", 1, True),
    Fx("dithering/gdapt.glslp", "GDAPT",
       "Genesis dither blend, stronger", "Sp00kyFox", 1, True),
    Fx("dithering/cbod_v1.glslp", "CBOD",
       "blends only inside dither zones", "Alexander Kulagin", 1, True),
    Fx("dithering/mdapt.glslp", "MDAPT",
       "smartest dither detect, 5 passes", "Sp00kyFox", 2, True),
)

# ---------------------------------------------------------------- SIGNAL (CPU filters)
# RA video filters: run on the Cortex-A55, ZERO GPU cost -- they bypass the shader
# pipeline entirely, so they stack with any shader chip. value = bare filename;
# setsettings.sh resolves <FILTER_PATH>/<bits>bit/video/<name> per core bitness
# (choices.list_video_filters proved the 32/64-bit sets are identical here).
# Applies at next launch (<sys>.videofilter) -- honest live=False. perf=0 (no badge)
# until measured on-device: CPU cost is real but invisible to the GPU fps story.

FILTER_ROOT = "/usr/share/retroarch/filters"

_RA_SIGNAL = (
    Fx("Blargg_NTSC_SNES_Composite.filt", "Composite",
       "real composite-cable color bleed", "Blargg", 0, False),
    Fx("Blargg_NTSC_SNES_S-Video.filt", "S-Video",
       "cleaner cable: mild bleed, sharp", "Blargg", 0, False),
    Fx("Blargg_NTSC_SNES_RF.filt", "RF Antenna",
       "worst-case antenna: noise + fringing", "Blargg", 0, False),
    Fx("Phosphor2x.filt", "Phosphor",
       "soft phosphor glow, CPU-side", "", 0, False),
)

# the CPU take on dither-melt (the BLEND shaders' zero-GPU sibling) -- blend systems only
_RA_SIGNAL_BLEND = (
    Fx("Blargg_NTSC_SNES_Custom_pseudo_MD_Composite.filt", "MD Composite",
       "Genesis composite: dither melts away", "Cyber, after Blargg", 0, False),
)

# per-system authentic extras, keyed by es_systems slug
_RA_SYS = {
    "gb": ((CAT_LCD, (
        Fx("handheld/gameboy.glslp", "DMG Green", "original DMG green + shadow",
           "Harlequin", 1, True),)),),
    "gbc": ((CAT_LCD, (
        Fx("handheld/lcd-grid-v2-gbc-color.glslp", "GBC Replica",
           "real GBC screen: grid + colors", "cgwg + hunterk", 1, True),
        Fx("sideload/pixel_transparency/presets/pixel_transparency/"
           "pixel_transparency-authentic_gbc_fast.glslp", "Sunlight GBC",
           "GBC in sunlight: shimmer + glare", "Matt Akins", 1, True),)),
            (CAT_COLOR, (
        Fx("handheld/gbc-color.glslp", "GBC Colors",
           "GBC color response, no grid", "hunterk", 1, True),)),),
    "gba": ((CAT_LCD, (
        Fx("handheld/lcd-grid-v2-gba-color.glslp", "GBA Replica",
           "real GBA screen: grid + colors", "cgwg + hunterk", 1, True),)),
            (CAT_COLOR, (
        Fx("handheld/gba-color.glslp", "GBA Colors",
           "GBA color response, no grid", "hunterk", 1, True),)),),
}

# systems whose original display was an LCD panel -> LCD-first browser
HANDHELD_SYS = {"gb", "gbc", "gba", "gamegear", "gamegearh", "atarilynx",
                "wonderswan", "wonderswancolor", "ngp", "ngpc", "virtualboy"}

# systems whose games leaned on composite dither-blending -> BLEND category shows
BLEND_SYS = {"megadrive", "segacd", "sega32x", "saturn", "psx", "mastersystem"}

# ---------------------------------------------------------------- overlays
# value = path under /storage/overlays (setsettings set_overlay writes
# input_overlay=/storage/overlays/<value> at next launch -- honest live=False).
# Art curated 2026-07-07 from the community 640x480 packs; full lineage in
# /storage/overlays/fx/CREDITS.txt and the repo's CREDITS-FX.md. perf=0: an
# overlay is a composited PNG, effectively free.

OVERLAY_ROOT = "/storage/overlays"

# alignment-insensitive full-screen art (scanline pitch matches 240p cores at
# this panel's exact 2x) -- safe for every console system
_OVL_CONSOLE = (
    Fx("fx/crt/scanline-50.cfg", "Scanlines 50", "soft scanlines, every other row",
       "Jeltr0n", 0, False),
    Fx("fx/crt/scanline-100.cfg", "Scanlines 100", "full-strength scanlines",
       "Jeltr0n", 0, False),
    Fx("fx/crt/scanline-vignette.cfg", "Vignette", "scanlines + darkened corners",
       "Jeltr0n", 0, False),
    Fx("fx/crt/grid-fine.cfg", "Fine Grid", "faint pixel grid",
       "Jeltr0n", 0, False),
    Fx("fx/crt/crt-frame.cfg", "CRT Frame", "tube bezel frame only",
       "Jeltr0n", 0, False),
    Fx("fx/crt/crt-full.cfg", "CRT Full", "bezel frame + shadow mask",
       "Jeltr0n", 0, False),
)

# per-system shells ("_533" packs frame the core-provided aspect at full height,
# so they align with stock scaling; GBA shell alignment verified live)
OVERLAYS = {
    "gb": (
        Fx("fx/gb/dmg-shell.cfg", "DMG Shell", "framed DMG shell + pixel grid",
           "1playerinsertcoin + mugwomp93", 0, False),
        Fx("fx/gb/dmg-grid.cfg", "DMG Grid", "the grid only, no frame",
           "1playerinsertcoin + mugwomp93", 0, False),
        Fx("fx/gb/gbp-shell.cfg", "Pocket Shell", "GB Pocket shell frame",
           "1playerinsertcoin + mugwomp93", 0, False),
        Fx("fx/gb/bivert.cfg", "Bivert", "backlit bivert-mod glow",
           "mugwomp93", 0, False),
    ),
    "gbc": (
        Fx("fx/gbc/gbc-shell.cfg", "GBC Shell", "framed GBC shell + grid",
           "1playerinsertcoin + mugwomp93", 0, False),
        Fx("fx/gbc/gbc-shell-nogrid.cfg", "GBC Clean", "GBC shell, no grid",
           "1playerinsertcoin + mugwomp93", 0, False),
    ),
    # gba: needs viewport wiring (OVERLAY_WIRING below) -- the Perfect_GBA art
    # expects the game integer-scaled + anchored into its cutout; the catalog
    # materializes an RA override while these are active. Re-added 2026-07-07.
    "gba": (
        Fx("fx/gba/gba-shell.cfg", "GBA Shell", "framed GBA shell around the game",
           "1playerinsertcoin + mugwomp93", 0, False),
        Fx("fx/gba/gba-shell-dim.cfg", "GBA Dim", "GBA shell, dimmed frame",
           "1playerinsertcoin + mugwomp93", 0, False),
    ),
    # ngpc: staged + wired 2026-07-07; ZERO ngpc ROMs on the card today, so the
    # browser can't reach these until games land -- verify alignment on the
    # first real launch (same recipe as the GBA shells).
    "ngpc": (
        Fx("fx/ngpc/ngpc-shell.cfg", "NGPC Shell", "framed NGPC shell around the game",
           "mugwomp93", 0, False),
    ),
}

# ---------------------------------------------------------------- overlay viewports
# Shell art with a window cut into it only reads right when the GAME is pinned
# INTO that window. On this ROCKNIX build the ONLY config RetroArch honors a
# custom_viewport from is the per-launch --appendconfig (/tmp/.retroarch.cfg):
# the firmware writes aspect_ratio_index there EVERY launch but ships its
# custom_viewport writes commented out (setsettings.sh:671-674), and a viewport
# in any lower-priority config is discarded when RA recomputes geometry (proven
# live across 5 attempts, 2026-07-09). Knulli/Batocera solve this by writing
# aspect_ratio_index=custom + custom_viewport TOGETHER into the winning config
# (configgen writeBezelConfig); we replicate that: runemu-fps.sh (already our
# appendconfig inject point for the quit keys) looks the active overlay up in
# /storage/lowerdeck/fx_viewports.tsv and rewrites the aspect block in-place.
#
# This dict is the CANON; the tsv on the card is materialized from it by
# catalog.py (_fx_write_viewports) at boot and on every overlay apply.
# Windows measured 2026-07-09: PIL alpha-bbox of each art PNG. Every window's
# aspect matches its console within 0-2%, so stretch-to-window doesn't distort.
# EFFECT overlays (fx/crt/*) are full-screen and intentionally absent: no row ->
# runemu leaves the firmware's aspect handling alone.

VIEWPORT_TSV = "/storage/lowerdeck/fx_viewports.tsv"

OVERLAY_VIEWPORT = {
    "fx/gba/gba-shell.cfg":      (6, 6, 625, 409),
    "fx/gba/gba-shell-dim.cfg":  (6, 6, 625, 409),
    "fx/gbc/gbc-shell.cfg":      (68, 14, 503, 451),
    "fx/gbc/gbc-shell-nogrid.cfg": (64, 10, 511, 459),
    "fx/gb/dmg-shell.cfg":       (64, 8, 511, 461),
    "fx/gb/gbp-shell.cfg":       (64, 8, 511, 461),
    "fx/gb/dmg-grid.cfg":        (54, 0, 531, 479),
    "fx/gb/bivert.cfg":          (80, 24, 479, 431),
    "fx/ngpc/ngpc-shell.cfg":    (92, 24, 457, 433),
}


def viewport_tsv():
    """The fx_viewports.tsv body runemu-fps.sh greps at launch:
    <overlayset-value> TAB x TAB y TAB w TAB h, one row per pinned art."""
    lines = ["%s\t%d\t%d\t%d\t%d" % ((v,) + OVERLAY_VIEWPORT[v])
             for v in sorted(OVERLAY_VIEWPORT)]
    return "\n".join(lines) + "\n"


# -- legacy cleanup: the first (2026-07-07) attempt materialized RA content-dir
# overrides with bias/integer-scale keys (config/<core>/<sys>.cfg). That approach
# NEVER positioned the game on this firmware and its stale files would now fight
# the appendconfig inject -- purge any managed file on every overlay pick.

RA_CONFIG_DIR = "/storage/.config/retroarch/config"
_WIRING_MARK = "# lowerdeck FX overlay wiring -- managed, removed by the Off chip"
_LEGACY_WIRING_DIRS = {"gba": ("mGBA",), "ngpc": ("Beetle NeoPop",)}


def apply_overlay_wiring(sysname, value, config_dir=RA_CONFIG_DIR, game_stem=None):
    """Legacy-purge only (the override/bias mechanism is dead): remove any
    managed override file this system ever materialized, for BOTH the system
    and the current game scope. The real positioning now rides the appendconfig
    inject (OVERLAY_VIEWPORT above); `value` is unused but kept so catalog's
    call sites don't change. Never touches a file we didn't write (marker
    check). Returns the list of paths removed."""
    del value  # positioning no longer depends on the pick; always purge
    touched = []
    for core in _LEGACY_WIRING_DIRS.get(sysname, ()):
        stems = {sysname}
        if game_stem:
            stems.add(game_stem)
        for stem in stems:
            path = os.path.join(config_dir, core, stem + ".cfg")
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    managed = f.readline().rstrip("\n") == _WIRING_MARK
            except OSError:
                managed = False
            if managed:
                os.remove(path)
                touched.append(path)
    return touched


def overlays_for(sysname):
    """Curated art for this system: per-system shells where they exist; the
    alignment-safe generic CRT set for consoles; nothing for handhelds without
    purpose-built art (a console-pitched grid on a 3.33x handheld = moire)."""
    sysname = sysname or ""
    if sysname in OVERLAYS:
        return OVERLAYS[sysname]
    if sysname in HANDHELD_SYS:
        return ()
    return _OVL_CONSOLE


# ---------------------------------------------------------------- selection

def ds_browser():
    """DraStic context: ordered ((Cat, (Fx...)), ...)."""
    return _DS


def ra_browser(sysname):
    """RetroArch context for one system: curated categories, family-ordered
    (handhelds lead with LCD, consoles with CRT), per-system extras merged in,
    OVERLAY appended when art exists for this system."""
    sysname = sysname or ""
    extra = {}
    for cat, entries in _RA_SYS.get(sysname, ()):
        extra.setdefault(cat.key, []).extend(entries)

    def cat_block(cat, base):
        merged = tuple(extra.pop(cat.key, ())) + tuple(base)
        return (cat, merged) if merged else None

    if sysname in HANDHELD_SYS:
        order = (cat_block(CAT_LCD, _RA_LCD),
                 cat_block(CAT_COLOR, ()),
                 cat_block(CAT_SHARP, _RA_SHARP))
    else:
        blend = _RA_BLEND if sysname in BLEND_SYS else ()
        signal = (_RA_SIGNAL_BLEND + _RA_SIGNAL) if sysname in BLEND_SYS else _RA_SIGNAL
        order = (cat_block(CAT_CRT, _RA_CRT),
                 cat_block(CAT_SHARP, _RA_SHARP),
                 cat_block(CAT_BLEND, blend),
                 cat_block(CAT_SIGNAL, signal))
    out = [b for b in order if b]
    ovl = overlays_for(sysname)
    if ovl:
        out.append((CAT_OVERLAY, ovl))
    return tuple(out)


# ---------------------------------------------------------------- deploy checks

def verify_values(shader_root="/tmp/shaders", overlay_root=OVERLAY_ROOT,
                  filter_root=FILTER_ROOT):
    """Return the list of chip values whose backing file is MISSING on this box.
    Run on-device after deploy: a non-empty result means a lying chip shipped."""
    missing = []
    ra_vals = {fx.value for _, entries in ra_browser("gb") for fx in entries}
    for sysname in list(_RA_SYS) + ["snes", "megadrive"]:
        for _, entries in ra_browser(sysname):
            for fx in entries:
                ra_vals.add(fx.value)
    for v in sorted(ra_vals):
        if v.endswith(".glslp") and not os.path.isfile(os.path.join(shader_root, v)):
            missing.append(v)
        elif v.endswith(".filt"):
            # a filter chip must resolve for EVERY core bitness or it lies on some cores
            for bits in ("32", "64"):
                if not os.path.isfile(os.path.join(
                        filter_root, bits + "bit", "video", v)):
                    missing.append("%sbit/%s" % (bits, v))
    shell_vals = set()
    for entries in OVERLAYS.values():
        for fx in entries:
            shell_vals.add(fx.value)
            if not os.path.isfile(os.path.join(overlay_root, fx.value)):
                missing.append(fx.value)
    # viewport rows must point at real chips (typo in a key = shell silently
    # unpinned), and the tsv runemu greps must exist and match this canon
    for v in sorted(OVERLAY_VIEWPORT):
        if v not in shell_vals:
            missing.append("viewport-orphan:" + v)
    try:
        with open(VIEWPORT_TSV, "r", encoding="utf-8") as f:
            if f.read() != viewport_tsv():
                missing.append("stale:" + VIEWPORT_TSV)
    except OSError:
        missing.append("absent:" + VIEWPORT_TSV)
    return missing
