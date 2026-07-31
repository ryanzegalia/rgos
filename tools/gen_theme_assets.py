# SPDX-License-Identifier: GPL-2.0-or-later
"""gen_theme_assets.py -- workstation-side generator for the lowerdeck visual theme.

Renders every procedural PNG the frontend's theme layer consumes (9-slice rounded
cards, pre-blurred shadows, gradients, gloss overlays, focus rings, inset wells,
glass dock) into storage/lowerdeck/assets/theme/.

Design rule: chrome assets are emitted WHITE with an alpha channel wherever they
should be tintable -- the device recolors one texture into any accent with
SDL_SetTextureColorMod, so we ship ONE card asset, not one per color.

Everything is supersampled 4x then downsampled (LANCZOS) so 640x480 corners stay
crisp. Run: python tools/gen_theme_assets.py   (writes + prints a manifest)
"""

from __future__ import annotations

import json
import math
import os
import sys

from PIL import Image, ImageDraw, ImageFilter

SS = 4  # supersample factor

OUT_DIR = os.path.join(os.path.dirname(__file__), "..", "storage", "lowerdeck", "assets", "theme")

# ---------------------------------------------------------------- primitives


def _canvas(w: int, h: int) -> Image.Image:
    return Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))


def _down(im: Image.Image, w: int, h: int) -> Image.Image:
    return im.resize((w, h), Image.LANCZOS)


def rounded_rect(w: int, h: int, radius: int, fill=(255, 255, 255, 255),
                 outline=None, outline_w: int = 0) -> Image.Image:
    """Solid rounded rect (default white = runtime-tintable)."""
    im = _canvas(w, h)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([0, 0, w * SS - 1, h * SS - 1], radius=radius * SS,
                        fill=fill, outline=outline, width=outline_w * SS)
    return _down(im, w, h)


def ring(w: int, h: int, radius: int, width: int, color=(255, 255, 255, 255)) -> Image.Image:
    """Rounded outline only (focus ring; tint + alpha-pulse at runtime)."""
    im = _canvas(w, h)
    d = ImageDraw.Draw(im)
    inset = width * SS // 2
    d.rounded_rectangle([inset, inset, w * SS - 1 - inset, h * SS - 1 - inset],
                        radius=radius * SS, outline=color, width=width * SS)
    return _down(im, w, h)


def soft_shadow(radius: int, blur: int, alpha: int, spread: int = 0) -> Image.Image:
    """Pre-blurred black rounded shadow, padded by `blur` on every side.
    9-slice corner = radius + blur (+spread)."""
    pad = blur + spread
    core = 2 * (radius + blur) + 8  # minimal stretchable center
    w = h = core + 2 * pad
    im = _canvas(w, h)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([pad * SS, pad * SS, (w - pad) * SS - 1, (h - pad) * SS - 1],
                        radius=(radius + spread) * SS, fill=(0, 0, 0, alpha))
    im = im.filter(ImageFilter.GaussianBlur(blur * SS / 2.2))
    return _down(im, w, h)


def vgrad(w: int, h: int, stops: list[tuple[float, tuple[int, int, int, int]]]) -> Image.Image:
    """Vertical gradient. stops = [(pos 0..1, RGBA), ...] sorted."""
    im = Image.new("RGBA", (w, h))
    px = im.load()
    for y in range(h):
        t = y / max(1, h - 1)
        # find bracketing stops
        lo = stops[0]
        hi = stops[-1]
        for i in range(len(stops) - 1):
            if stops[i][0] <= t <= stops[i + 1][0]:
                lo, hi = stops[i], stops[i + 1]
                break
        span = max(1e-6, hi[0] - lo[0])
        f = (t - lo[0]) / span
        c = tuple(int(lo[1][k] + (hi[1][k] - lo[1][k]) * f) for k in range(4))
        for x in range(w):
            px[x, y] = c
    return im


def gloss_overlay(w: int, h: int, radius: int, top_alpha: int = 90,
                  mid: float = 0.48, low_alpha: int = 0) -> Image.Image:
    """DSi/Wii glass: white sheen strongest at top, falls to 0 by `mid`,
    clipped to the rounded silhouette."""
    grad = vgrad(w, h, [(0.0, (255, 255, 255, top_alpha)),
                        (mid, (255, 255, 255, 14)),
                        (mid + 0.001, (255, 255, 255, low_alpha)),
                        (1.0, (255, 255, 255, low_alpha))])
    mask = rounded_rect(w, h, radius).split()[3]
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    out.paste(grad, (0, 0), mask)
    return out


def inset_well(w: int, h: int, radius: int, depth_alpha: int = 70,
               blur: int = 4) -> Image.Image:
    """DSi cartridge-slot inner shadow: darkens the top/inner edge of a well."""
    im = _canvas(w, h)
    d = ImageDraw.Draw(im)
    # full dark fill, then punch out an offset-down rounded hole -> rim shadow
    d.rounded_rectangle([0, 0, w * SS - 1, h * SS - 1], radius=radius * SS,
                        fill=(0, 0, 0, depth_alpha))
    hole = Image.new("L", im.size, 0)
    dh = ImageDraw.Draw(hole)
    dh.rounded_rectangle([0, int(blur * SS * 0.9), w * SS - 1, h * SS - 1 + blur * SS],
                         radius=radius * SS, fill=255)
    hole = hole.filter(ImageFilter.GaussianBlur(blur * SS / 2))
    im.putalpha(Image.composite(Image.new("L", im.size, 0),
                                im.split()[3], hole))
    mask = Image.new("L", im.size, 0)
    dm = ImageDraw.Draw(mask)
    dm.rounded_rectangle([0, 0, w * SS - 1, h * SS - 1], radius=radius * SS, fill=255)
    im.putalpha(Image.composite(im.split()[3], Image.new("L", im.size, 0), mask))
    return _down(im, w, h)


# ---------------------------------------------------------------- manifest

ASSETS: dict[str, dict] = {}


def emit(name: str, im: Image.Image, meta: dict | None = None) -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, name + ".png")
    im.save(path)
    ASSETS[name] = {"size": im.size, **(meta or {})}
    print(f"  {name}.png  {im.size[0]}x{im.size[1]}")


SHADOW_B = 8  # blur pad baked into shadow assets (keep = theme.py SHADOW_B)

RADII = [4, 6, 8, 10, 12, 14, 16, 20, 24]


def radial_bg(w: int, h: int, center, edge) -> Image.Image:
    """Opaque canvas: center-bright radial falloff to a darker edge (the Wii-canvas warmth)."""
    im = Image.new("RGB", (w, h))
    px = im.load()
    cx, cy = w / 2, h / 2
    maxd = math.hypot(cx, cy)
    for y in range(h):
        for x in range(w):
            t = min(1.0, math.hypot(x - cx, y - cy) / maxd) ** 1.6
            px[x, y] = (int(center[0] + (edge[0] - center[0]) * t),
                        int(center[1] + (edge[1] - center[1]) * t),
                        int(center[2] + (edge[2] - center[2]) * t))
    return im


def radial_glow(w: int, h: int) -> Image.Image:
    """WHITE center-glow with radial alpha falloff (same 1.6 curve as radial_bg).
    Composited over a flat T[bg.edge] fill and tinted T[bg.center] at runtime this
    reproduces radial_bg exactly -- but with both colors coming from live tokens,
    so deck themes reach the background field."""
    im = Image.new("RGBA", (w, h), (255, 255, 255, 0))
    px = im.load()
    cx, cy = w / 2, h / 2
    maxd = math.hypot(cx, cy)
    for y in range(h):
        for x in range(w):
            t = min(1.0, math.hypot(x - cx, y - cy) / maxd) ** 1.6
            px[x, y] = (255, 255, 255, int(255 * (1.0 - t)))
    return im


def diag_ramp(w: int, h: int, radius: int, a0: int = 235, a1: int = 0) -> Image.Image:
    """White diagonal alpha ramp (TL -> BR), clipped to a rounded silhouette.
    Tinted lite(accent) at runtime over a deep(accent) base = the channel gradient."""
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    px = im.load()
    span = w + h
    for y in range(h):
        for x in range(w):
            t = (x + y) / span
            px[x, y] = (255, 255, 255, int(a0 + (a1 - a0) * t))
    mask = rounded_rect(w, h, radius).split()[3]
    im.putalpha(Image.composite(im.split()[3], Image.new("L", (w, h), 0), mask))
    return im


def halo(w: int, h: int, radius: int, blur: int, alpha: int = 230) -> Image.Image:
    """Soft white halo AROUND a rounded rect (selector glow; tint gold/accent at runtime).
    Padded `blur` per side; the interior is punched out so art stays clean."""
    pad = blur
    W2, H2 = w + 2 * pad, h + 2 * pad
    im = _canvas(W2, H2)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([pad * SS, pad * SS, (W2 - pad) * SS - 1, (H2 - pad) * SS - 1],
                        radius=radius * SS, fill=(255, 255, 255, alpha))
    im = im.filter(ImageFilter.GaussianBlur(blur * SS / 2.4))
    # punch the interior back out (keep the bloom outside the card edge)
    hole = Image.new("L", im.size, 255)
    dh = ImageDraw.Draw(hole)
    inset = 2 * SS
    dh.rounded_rectangle([pad * SS + inset, pad * SS + inset,
                          (W2 - pad) * SS - 1 - inset, (H2 - pad) * SS - 1 - inset],
                         radius=radius * SS, fill=0)
    im.putalpha(Image.composite(im.split()[3], Image.new("L", im.size, 0), hole))
    return _down(im, W2, H2)


def channel_family(prefix: str, tw: int, th: int, radius: int) -> None:
    """The exact-size baked layer set for one tile geometry (rendered 2x)."""
    w2, h2, r2 = tw * 2, th * 2, radius * 2
    emit(f"{prefix}_base", rounded_rect(w2, h2, r2))
    emit(f"{prefix}_ramp", diag_ramp(w2, h2, r2))
    emit(f"{prefix}_gloss", gloss_overlay(w2, h2, r2, top_alpha=80, mid=0.46))
    emit(f"{prefix}_ring", ring(w2, h2, r2, 5))
    emit(f"{prefix}_shadow", soft_shadow(radius, SHADOW_B, 190))
    emit(f"{prefix}_glow", halo(w2 // 2, h2 // 2, radius, 18))


def main() -> None:
    print(f"-> {os.path.normpath(OUT_DIR)}")
    for r in RADII:
        s = 2 * r + 16  # minimal stretchable asset
        emit(f"card_r{r}", rounded_rect(s, s, r), {"corner": r + 1})
        emit(f"ring_r{r}", ring(s, s, r, 2), {"corner": r + 1})
        emit(f"fring_r{r}", ring(s + 8, s + 8, r, 3), {"corner": r + 2})
        emit(f"gloss_r{r}", gloss_overlay(s, max(s, 48), r), {"corner": r + 1})
        emit(f"well_r{r}", inset_well(s + 8, s + 8, r), {"corner": r + 4})
        emit(f"shadow_r{r}", soft_shadow(r, SHADOW_B, 200), {"corner": r + 2 * SHADOW_B})
    # capsule family (3-slice horizontal; canonical height 64)
    emit("pill", rounded_rect(128, 64, 32))
    emit("pill_gloss", gloss_overlay(128, 64, 32))
    emit("pill_ring", ring(128, 64, 32, 3))
    emit("pill_shadow", soft_shadow(28, SHADOW_B, 200))
    # backgrounds (640x480 panels)
    emit("bg_light", radial_bg(640, 480, (242, 240, 248), (218, 214, 228)))
    emit("bg_glow", radial_glow(640, 480))
    # channel-card layer sets at the EXACT grid tile sizes (640px grid, 3 cols,
    # pad 10 / gap 8 -> tile_w 201; systems aspect .78 -> 156, games .92 -> 184)
    channel_family("chan", 201, 156, 24)
    channel_family("game", 201, 184, 16)
    with open(os.path.join(OUT_DIR, "manifest.json"), "w") as f:
        json.dump(ASSETS, f, indent=1)
    print(f"{len(ASSETS)} assets written")


if __name__ == "__main__":
    main()
