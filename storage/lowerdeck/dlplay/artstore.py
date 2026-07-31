# SPDX-License-Identifier: GPL-2.0-or-later
# dlplay/artstore.py - the art write path: slots, provenance, and the image normalizer.
#
# Art Studio foundation (plan: 2026-07-07-rgos-art-studio-scraping). Three jobs:
#
#   * SLOTS: the frontend consumes fixed art roles (cover/splash/logo/...), each a file
#     suffix under <system>/images/. Providers and user uploads fill slots; the catalog
#     never cares where the pixels came from. `cover` is the only slot the UI needs.
#   * PROVENANCE: images/.artmeta.json records who supplied each slot (user upload,
#     libretro, screenscraper...) and whether it's LOCKED. A locked slot is a human
#     decision -- no scraper may ever overwrite it. This is the "fix it once and it
#     stays fixed" guarantee the stock ES scrapers famously break.
#   * NORMALIZER: freedom in, consistency out. Uploads arrive as whatever (phone photo,
#     webp, huge scan); we auto-orient, downscale to the slot ceiling and convert to PNG
#     via ImageMagick (ffmpeg fallback -- both ship in the OS image; there is no PIL).
#     Stored art carries no chrome; cohesion is the renderer's job.
#
# No auto-trim: cropping a legit white-bordered box scan is worse than keeping it.

import json
import os
import shutil
import subprocess
import tempfile
import time

# slot -> (file suffix, gamelist tag). <thumbnail> is what library.py prefers for the
# shelf; <image> is the ES-era field the top splash tree hangs off; <marquee> is stock ES.
SLOTS = {
    "cover":      ("-thumb",       "thumbnail"),
    "splash":     ("-image",       "image"),
    "logo":       ("-marquee",     "marquee"),
    "screenshot": ("-screenshot",  None),
    "title":      ("-titlescreen", None),
}
SLOT_LABEL = {"cover": "Box cover", "splash": "Top-screen splash", "logo": "Logo",
              "screenshot": "Screenshot", "title": "Title screen"}
# longest-side ceiling per slot ('>' semantics: only ever shrink). Covers match the
# existing ~640px scraped corpus -- bigger just burns SD reads the cache re-shrinks anyway.
SLOT_MAX_PX = {"cover": 640, "splash": 1024, "logo": 640, "screenshot": 640, "title": 640}

MAX_BYTES = 25 * 1024 * 1024          # a 25MB "image" is not a box cover
SOFT_MIN_PX = 200                     # below this we warn (never block) -- it'll look soft

# accepted upload formats by magic bytes (the normalizer converts everything to PNG)
_MAGIC = ((b"\x89PNG", "png"), (b"\xff\xd8\xff", "jpeg"), (b"GIF8", "gif"),
          (b"BM", "bmp"))


def _sniff(path):
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        return None
    for magic, kind in _MAGIC:
        if head.startswith(magic):
            return kind
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


_MAGICK = next((c for c in ("/usr/bin/magick", "/usr/bin/convert")
                if os.path.exists(c)), None) or shutil.which("magick") or shutil.which("convert")
_FFMPEG = ("/storage/stream/bin/ffmpeg" if os.path.exists("/storage/stream/bin/ffmpeg")
           else shutil.which("ffmpeg"))


def _identify_cmd():
    if _MAGICK and _MAGICK.endswith("magick"):
        return [_MAGICK, "identify"]
    ident = shutil.which("identify")  # classic-IM companion of `convert`
    return [ident] if ident else None


def image_size(path):
    """(w, h) via ImageMagick identify, or None when unavailable/unreadable."""
    cmd = _identify_cmd()
    if not cmd:
        return None
    try:
        r = subprocess.run(cmd + ["-format", "%w %h", path + "[0]"],
                           capture_output=True, text=True, timeout=15)
        w, h = r.stdout.split()[:2]
        return int(w), int(h)
    except (OSError, ValueError, subprocess.TimeoutExpired, IndexError):
        return None


def normalize(src, dest, max_px):
    """Convert `src` (any accepted format) into a PNG at `dest`, auto-oriented and
    downscaled so its longest side <= max_px (never upscaled). Atomic. Returns a list
    of human warnings. Raises ValueError on an unusable file."""
    kind = _sniff(src)
    if kind is None:
        raise ValueError("That doesn't look like an image (PNG/JPG/WebP/GIF/BMP)")
    if os.path.getsize(src) > MAX_BYTES:
        raise ValueError("Image is over 25MB -- that can't be right for box art")

    warnings = []
    dims = image_size(src)
    if dims and min(dims) < SOFT_MIN_PX:
        warnings.append(f"Small source ({dims[0]}x{dims[1]}px) -- may look soft on the shelf")

    os.makedirs(os.path.dirname(dest), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), suffix=".norm.png")
    os.close(fd)
    ok = False
    try:
        if _MAGICK:
            # IM7 `magick in.jpg -ops out.png` and classic `convert ...` share this shape
            r = subprocess.run([_MAGICK, src + "[0]", "-auto-orient", "-strip",
                                "-resize", f"{max_px}x{max_px}>", "PNG:" + tmp],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=60)
            ok = r.returncode == 0 and os.path.getsize(tmp) > 0
        if not ok and _FFMPEG:  # fallback: no EXIF orient, but scales + converts fine
            scale = (f"scale=w='min({max_px},iw)':h='min({max_px},ih)'"
                     ":force_original_aspect_ratio=decrease")
            r = subprocess.run([_FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                                "-i", src, "-frames:v", "1", "-vf", scale, "-f", "image2",
                                "-c:v", "png", tmp],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=60)
            ok = r.returncode == 0 and os.path.getsize(tmp) > 0
        if not ok and kind == "png":  # no tools at all: a real PNG can land as-is
            shutil.copyfile(src, tmp)
            warnings.append("Stored unmodified (no image tools found on this build)")
            ok = True
        if not ok:
            raise ValueError("Couldn't convert that image")
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return warnings


# ---------------------------------------------------------------- provenance

def _meta_path(system_path):
    return os.path.join(system_path, "images", ".artmeta.json")


def load_meta(system_path):
    try:
        with open(_meta_path(system_path), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_meta(system_path, meta):
    p = _meta_path(system_path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), suffix=".artmeta.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=1, sort_keys=True)
        os.replace(tmp, p)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def record(system_path, rom_filename, slot, provider, locked):
    meta = load_meta(system_path)
    meta.setdefault(rom_filename, {})[slot] = {
        "provider": provider, "locked": bool(locked), "ts": int(time.time())}
    _save_meta(system_path, meta)


def slot_info(system_path, rom_filename, slot):
    """{'provider':..,'locked':..,'ts':..} or None if never recorded (pre-Art-Studio art)."""
    return load_meta(system_path).get(rom_filename, {}).get(slot)


def is_locked(system_path, rom_filename, slot):
    info = slot_info(system_path, rom_filename, slot)
    return bool(info and info.get("locked"))


# ---------------------------------------------------------------- slot write

def slot_dest(system_path, rom_filename, slot):
    """Absolute path where this slot's PNG lives for this game."""
    suffix = SLOTS[slot][0]
    stem = os.path.splitext(rom_filename)[0]
    return os.path.join(system_path, "images", f"{stem}{suffix}.png")


def set_slot(system_path, rom_filename, slot, src, provider, locked, backup=None):
    """Normalize `src` into the slot's file, record provenance, and return
    {'rel': gamelist-relative path, 'dest': abs path, 'warnings': [...]}.
    Caller owns gamelist field updates + catalog poke (server-side concerns)."""
    if slot not in SLOTS:
        raise ValueError("unknown art slot")
    dest = slot_dest(system_path, rom_filename, slot)
    if backup:
        backup(dest)  # about-to-be-replaced art goes to the 7-day trash, like ROMs do
    warnings = normalize(src, dest, SLOT_MAX_PX[slot])
    record(system_path, rom_filename, slot, provider, locked)
    rel = "./images/" + os.path.basename(dest)
    return {"rel": rel, "dest": dest, "warnings": warnings}
