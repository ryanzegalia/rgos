# SPDX-License-Identifier: GPL-2.0-or-later
"""
choices.py -- the choice SOURCES for the lowerdeck Settings PICKER rows.

A PICKER row (settings_model: kind=PICKER) does NOT cycle a fixed list -- its options come
from files ON THE DEVICE, so they're enumerated live (a firmware update adds/removes presets).
This module is the ONLY place that knows where those files live and exactly what value
setsettings.sh expects for each. It's pure I/O over a root dir -> a sorted list of Choice, so
it's unit-testable off-device by pointing the roots at a fixture tree (no SDL, no device).

Each Choice also carries a plain-language DESC so the picker explains what a preset does instead
of being a blind cycle of names. Descriptions are accurate at the FAMILY level (the folder IS the
style -- crt/, handheld/, ntsc/...); we never fabricate a per-shader claim we can't stand behind,
so an unknown family just has no subtitle (honest) rather than an invented one.

Device-truth (verified on the RG DS, ROCKNIX 7.0.2, 2026-06-14 -- grep of /usr/bin/setsettings.sh
+ ls of the live dirs):

  * Shaders -- set_shader() runs RetroArch with `--set-shader /tmp/shaders/${shaderset}`, so the
    stored VALUE is a path RELATIVE to /tmp/shaders (e.g. "crt/zfast-crt.glslp"). The device's
    `video_driver = "gl"` loads GLSL presets only; .slangp (slang/Vulkan) and .cgp (Cg) do NOT
    apply on the gl driver, so offering them would be a silent no-op -- a lie. We enumerate
    .glslp ONLY. (1822 .slangp + 602 .cgp on disk are deliberately hidden for this reason.)

  * Video filters -- set_filter() builds `${FILTER_PATH}/${BITS}bit/video/${videofilter}`, where
    BITS (32/64) is chosen per-core AT LAUNCH. So the VALUE is a bare ".filt" filename, and a
    filter present in only ONE bitness dir would be a missing file for a core of the other
    bitness (a silent no-op). We offer the INTERSECTION of the 32bit and 64bit dirs.

  * "Off" for both is the literal `none` -- set_shader/set_filter treat none|0|false as disable.
"""

import collections
import os

SHADER_ROOT = "/tmp/shaders"                  # video_shader_dir per setsettings.sh
FILTER_ROOT = "/usr/share/retroarch/filters"  # <root>/{32bit,64bit}/video/*.filt

OFF_VALUE = "none"          # setsettings: none|0|false -> shader/filter disabled
OFF_DESC = "Off -- raw pixels, no effect (crispest, fastest)"

# value: the exact string written to system.cfg (a relpath / filename, or OFF_VALUE).
# label: the friendly name shown in the picker.
# group: the sub-screen this choice belongs under ("" = flat / top level).
# desc:  a plain-language one-liner of what it does ("" = nothing honest to say).
Choice = collections.namedtuple("Choice", "value label group desc")
Choice.__new__.__defaults__ = ("",)   # desc optional (fixtures / off-leaf may omit)

_SHADER_EXT = ".glslp"
_FILTER_EXT = ".filt"
_GENERAL = "General"        # synthetic group for loose (top-level) shader presets
_EXTS = (_SHADER_EXT, ".slangp", ".cgp", _FILTER_EXT)

# Shader FAMILY descriptions, keyed by top-level folder (and the synthetic 'General'). Accurate
# for every preset in that folder -- the folder name IS the visual style. Unknown folders fall
# through to "" (the row shows just its name -- honest, no invented claim).
_GROUP_DESC = {
    _GENERAL:        "Assorted single-file presets",
    "crt":           "CRT TV look -- scanlines, phosphor glow, slight curve",
    "scanlines":     "Simple scanline overlay (no curve)",
    "handheld":      "Handheld LCD -- pixel grid, ghosting, GB/GBA screen tints",
    "ntsc":          "Analog NTSC signal -- colour bleed, dot crawl",
    "pal":           "Analog PAL signal look",
    "vhs":           "VHS tape look -- noise, smear, tracking lines",
    "borders":       "Adds a TV/screen border or bezel around the image",
    "border":        "Adds a TV/screen border or bezel around the image",
    "bezel":         "Adds a device bezel around the screen",
    "blurs":         "Softens / blurs the image",
    "sharpen":       "Sharpens / crispens the image",
    "anti-aliasing": "Smooths jagged pixel edges",
    "edge-smoothing":"Smooths jagged pixel edges",
    "interpolation": "Smooths scaling between pixels",
    "linear":        "Smooth bi-linear scaling",
    "cubic":         "Smooth bi-cubic scaling",
    "xbr":           "Pixel-art upscaler -- smooths sprites, keeps edges sharp",
    "xbrz":          "Pixel-art upscaler -- smooths sprites, keeps edges sharp",
    "xsal":          "Pixel-art upscaler (SaI family)",
    "xsoft":         "Pixel-art upscaler (soft edges)",
    "scalefx":       "Pixel-art upscaler (ScaleFX)",
    "scalenx":       "Pixel-art upscaler (Scale2x/3x family)",
    "scalehq":       "Pixel-art upscaler (high quality)",
    "sabr":          "Pixel-art upscaler (SABR)",
    "hqx":           "Pixel-art upscaler (HQ2x/3x/4x)",
    "eagle":         "Pixel-art upscaler (Eagle/2xSaI)",
    "nnedi3":        "Neural pixel-art upscaler (heavy)",
    "nedi":          "Edge-directed upscaler",
    "omniscale":     "Pixel-art upscaler (OmniScale)",
    "pixel-art-scaling": "Pixel-art upscaler -- smooths sprites, keeps edges sharp",
    "cel":           "Cel-shaded / cartoon outline look",
    "dithering":     "Adds or blends dithering patterns",
    "denoisers":     "Reduces image noise",
    "deblur":        "Reduces blur",
    "deinterlacing": "Removes interlace combing",
    "downsample":    "Downsamples (supersample) for a softer, cleaner image",
    "film":          "Film grain / cinematic look",
    "hdr":           "HDR-style tone mapping (brighter highlights)",
    "motionblur":    "Adds motion blur",
    "motion-interpolation": "Smooths motion between frames",
    "stereoscopic-3d": "3D / anaglyph effect",
    "reshade":       "ReShade-style post-processing effects",
    "presets":       "Curated multi-effect preset packs",
    "misc":          "Miscellaneous effects",
    "gpu":           "GPU-style smoothing",
    "procedural":    "Procedurally generated backgrounds / effects",
    "nes_raw_palette": "Swaps the NES colour palette",
    "anamorphic":    "Anamorphic widescreen stretch",
    "windowed":      "Sharp scaling in a windowed box",
}

# A few well-known individual shaders worth a specific line (everything else uses its family's).
_SHADER_DESC = {
    "crt/zfast-crt.glslp":  "Lightweight CRT -- scanlines + slight curve, runs fast",
    "crt/crt-pi.glslp":     "CRT for low-power GPUs -- scanlines, moderate cost",
    "handheld/lcd3x.glslp": "GB/GBA LCD pixel grid -- the classic handheld look",
    "bilinear.glslp":       "Plain smoothing (bi-linear) -- softens the whole image",
}


def group_desc(group):
    """The family one-liner for a shader folder (or 'General'). '' if we have nothing honest."""
    return _GROUP_DESC.get(group, "")


def pretty_label(value):
    """A friendly display name for a stored picker value. Off -> 'None'; otherwise the file's
    basename with its preset/filter extension stripped and underscores spaced. Pure string op,
    so settings_model.display_value can share it (a row's current value -> what the row shows)."""
    if value is None or value in ("", "none", "0", "false"):
        return "None"
    name = value.replace("\\", "/").rsplit("/", 1)[-1]
    for ext in _EXTS:
        if name.endswith(ext):
            name = name[: -len(ext)]
            break
    return name.replace("_", " ").strip() or "None"


def _walk_ext(root, ext):
    """[(relpath, top_group)] for every *ext file under root. relpath uses forward slashes (the
    value setsettings wants); top_group is the first path component ('' if the file is loose at
    the root). Tolerant: a missing/unreadable root yields []."""
    out = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            for fn in sorted(filenames):
                if not fn.endswith(ext):
                    continue
                rel = os.path.relpath(os.path.join(dirpath, fn), root).replace(os.sep, "/")
                top = rel.split("/", 1)[0] if "/" in rel else ""
                out.append((rel, top))
    except OSError:
        pass
    return out


def list_shaders(root=SHADER_ROOT):
    """Every loadable GLSL shader preset under `root`, as Choice(value=relpath, label, group, desc).
    Loose top-level presets fall under the synthetic 'General' group; desc is the per-shader line
    if we have one, else the family line. Sorted (group, label). Excludes the OFF entry -- the
    picker prepends 'None (off)' itself."""
    items = []
    for rel, top in _walk_ext(root, _SHADER_EXT):
        group = top or _GENERAL
        desc = _SHADER_DESC.get(rel) or _GROUP_DESC.get(group, "")
        items.append(Choice(rel, pretty_label(rel), group, desc))
    items.sort(key=lambda c: (c.group.lower(), c.label.lower()))
    return items


def _filter_desc(name):
    """A plain-language line for a CPU video filter, by filename family. '' if unrecognised."""
    n = name.lower()
    if n.startswith("blargg_ntsc"):
        return "NTSC analog signal -- composite/RF colour bleed"
    if n.startswith("dot_matrix") or n.startswith("gameboy"):
        return "Game Boy dot-matrix LCD grid"
    if n.startswith("upscale") or n.startswith("picoscale"):
        return "Resolution upscaler / stretch"
    if n.startswith("scanline") or n.startswith("grid") or n.startswith("phosphor"):
        return "Grid / scanline overlay"
    if n.startswith("normal"):
        return "Plain integer scaler (no effect)"
    if n.startswith("darken"):
        return "Darkens the image"
    if n.startswith("null"):
        return "No-op -- passes the image through unchanged"
    if any(n.startswith(p) for p in ("2xbr", "2xsai", "super2xsai", "supereagle", "epx",
                                     "scale2x", "lq2x", "hq")):
        return "Pixel-art upscaler -- smooths sprites, keeps edges sharp"
    return "CPU image filter"


def _filter_names(root, bits):
    d = os.path.join(root, "%dbit" % bits, "video")
    try:
        return {fn for fn in os.listdir(d) if fn.endswith(_FILTER_EXT)}
    except OSError:
        return set()


def list_deck_themes():
    """Every installed deck theme (themes/<name>/deck.json) as flat Choices, Stock first.
    Values are the deck dir names theme_tokens.set_deck() takes; the picker's swatch strip
    (settings_view) previews each deck's palette next to its label. No OFF leaf -- 'Stock'
    IS the off state, provided by list_decks() itself."""
    import theme_tokens
    return [Choice(value, label, "",
                   "The built-in light look" if value == theme_tokens.STOCK_DECK else "")
            for value, label in theme_tokens.list_decks()]


def list_video_filters(root=FILTER_ROOT):
    """Every CPU video filter present in BOTH the 32bit and 64bit dirs (guaranteed to apply for
    any core's bitness), as flat Choice(value=filename, label, group='', desc). Sorted by label.
    Excludes the OFF entry."""
    common = _filter_names(root, 32) & _filter_names(root, 64)
    items = [Choice(fn, pretty_label(fn), "", _filter_desc(fn)) for fn in common]
    items.sort(key=lambda c: c.label.lower())
    return items