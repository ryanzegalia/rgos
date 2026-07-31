# SPDX-License-Identifier: GPL-2.0-or-later
# bake_palpark_sprites.py - bake the Pal Park deck's Pokemon art bundle (P4 slice 2, M1).
#
# Two free community sprite sets, keyed by NATIONAL DEX NUMBER (== PKHeX pk.Species):
#   - GRID icons:   msikma/pokesprite  pokemon-gen8/{regular,shiny}/<slug>.png  (68x56)
#   - DETAIL art:   PokeAPI/sprites    official-artwork/{,shiny/}<dex>.png       (475x475 -> <=256)
#
# These are ripped game assets (NOT AI-generated -- honors the device art rule), redistributed
# by the community under a code-MIT / art-(c)-Nintendo fan-use posture. A CREDITS.md is written
# alongside the bundle recording the sources + license, same discipline as fetch_collection_logos.
#
# Output (default: a build dir, NOT committed -- this is bulk runtime data like vault.db):
#   <out>/icons/{regular,shiny}/<dex>.png
#   <out>/detail/{regular,shiny}/<dex>.png
#   <out>/manifest.json    {max_dex, detail_max_px, mons:{dex:{name,icon,icon_shiny,detail,detail_shiny}}}
#   <out>/CREDITS.md
# then deploy to the device at /storage/palpark/art/ (HTTP-pull or scp).
#
# Usage:  python tools/bake_palpark_sprites.py [out_dir]
# Env: PALPARK_MAXDEX (cap for smoke tests), PALPARK_DETAIL_PX (default 256).
# Resumable: existing outputs are skipped.
import concurrent.futures as cf
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
PS_DIR = os.path.join(HERE, ".pokesprite-cache")            # shallow clone, gitignored by name
MAXDEX = int(os.environ.get("PALPARK_MAXDEX", "1025"))
DETAIL_MAX = int(os.environ.get("PALPARK_DETAIL_PX", "256"))
CDN = "https://cdn.jsdelivr.net/gh/PokeAPI/sprites@master/sprites/pokemon/other/official-artwork"
UA = "rgOS-palpark-sprites/1.0 (personal emulation frontend asset bake)"


def log(m):
    print(m, flush=True)


def ensure_pokesprite():
    if os.path.isdir(os.path.join(PS_DIR, "pokemon-gen8")):
        log("pokesprite: cache present")
        return
    log("pokesprite: cloning (shallow, ~25MB)...")
    subprocess.run(["git", "clone", "--depth", "1",
                    "https://github.com/msikma/pokesprite.git", PS_DIR], check=True)


def load_dex_slugs():
    """dex(int) -> english slug, from pokesprite data/pokemon.json (defensive to shape)."""
    with open(os.path.join(PS_DIR, "data", "pokemon.json"), encoding="utf-8") as f:
        data = json.load(f)
    entries = data.values() if isinstance(data, dict) else data
    out = {}
    for e in entries:
        try:
            idx = e.get("idx")
            dex = int(idx) if isinstance(idx, (str, int)) else int(str(list(idx.values())[0]))
            slug = e["slug"]["eng"]
            if 1 <= dex <= MAXDEX:
                out[dex] = slug
        except Exception:
            continue
    log("pokesprite: %d dex->slug entries" % len(out))
    return out


def copy_icons(out, dex_slug):
    reg_src = os.path.join(PS_DIR, "pokemon-gen8", "regular")
    shi_src = os.path.join(PS_DIR, "pokemon-gen8", "shiny")
    for kind in ("regular", "shiny"):
        os.makedirs(os.path.join(out, "icons", kind), exist_ok=True)
    have = {"regular": 0, "shiny": 0}
    got = {}
    for dex, slug in dex_slug.items():
        for kind, src in (("regular", reg_src), ("shiny", shi_src)):
            s = os.path.join(src, slug + ".png")
            d = os.path.join(out, "icons", kind, "%d.png" % dex)
            if os.path.exists(d):
                have[kind] += 1
                got.setdefault(dex, {})[kind] = "icons/%s/%d.png" % (kind, dex)
            elif os.path.isfile(s):
                with open(s, "rb") as a, open(d, "wb") as b:
                    b.write(a.read())
                have[kind] += 1
                got.setdefault(dex, {})[kind] = "icons/%s/%d.png" % (kind, dex)
    log("icons: regular=%d shiny=%d" % (have["regular"], have["shiny"]))
    return got


def _fetch(url):
    """Polite GET with backoff on 429/5xx (CDN tolerates bursts but be a good citizen)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code not in (429, 500, 502, 503):
                raise
            time.sleep(5 * (attempt + 1))
    return None


def fetch_detail(out, dex, kind):
    d = os.path.join(out, "detail", kind, "%d.png" % dex)
    if os.path.exists(d):
        return (dex, kind, "skip")
    url = "%s/%d.png" % (CDN, dex) if kind == "regular" else "%s/shiny/%d.png" % (CDN, dex)
    try:
        raw = _fetch(url)
        if raw is None:
            return (dex, kind, "miss")
        im = Image.open(io.BytesIO(raw)).convert("RGBA")
        im.thumbnail((DETAIL_MAX, DETAIL_MAX), Image.LANCZOS)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        im.save(d, "PNG", optimize=True)
        return (dex, kind, "ok")
    except Exception as ex:
        return (dex, kind, "err:%s" % ex.__class__.__name__)


def write_credits(out):
    with io.open(os.path.join(out, "CREDITS.md"), "w", encoding="utf-8") as f:
        f.write(
            "# Pal Park sprite credits\n\n"
            "Pokemon sprite/box-icon art bundled for the on-device Pal Park deck. These are\n"
            "ripped in-game assets (NOT AI-generated), redistributed by the community for\n"
            "fan use. Trademarks and the artwork itself belong to Nintendo / Creatures Inc. /\n"
            "GAME FREAK / The Pokemon Company; used nominatively on a personal, non-commercial\n"
            "emulation handheld -- no affiliation or endorsement claimed.\n\n"
            "| set | use | source | license posture |\n|:--|:--|:--|:--|\n"
            "| pokesprite (gen-8) | grid box icons 68x56 | https://github.com/msikma/pokesprite "
            "| code MIT; sprite images (c) Nintendo/Creatures/GAME FREAK (stated in repo readme) |\n"
            "| PokeAPI/sprites official-artwork | detail-pane art (downscaled) | "
            "https://github.com/PokeAPI/sprites | repo CC0; art (c) The Pokemon Company "
            "(stated in repo LICENCE) |\n")


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, ".palpark-art-build")
    os.makedirs(out, exist_ok=True)
    log("bake -> %s  (max_dex=%d detail<=%dpx)" % (out, MAXDEX, DETAIL_MAX))
    ensure_pokesprite()
    dex_slug = load_dex_slugs()
    icons = copy_icons(out, dex_slug)

    tasks = [(d, k) for d in range(1, MAXDEX + 1) for k in ("regular", "shiny")]
    ok = skip = miss = 0
    detail = {}
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        for i, (dex, kind, st) in enumerate(
                ex.map(lambda t: fetch_detail(out, *t), tasks), 1):
            if st in ("ok", "skip"):
                (ok if st == "ok" else 0) and None
                if st == "ok":
                    ok += 1
                else:
                    skip += 1
                detail.setdefault(dex, {})[kind] = "detail/%s/%d.png" % (kind, dex)
            else:
                miss += 1
            if i % 200 == 0:
                log("detail %d/%d  ok=%d skip=%d miss=%d" % (i, len(tasks), ok, skip, miss))
    log("detail DONE ok=%d skip=%d miss=%d" % (ok, skip, miss))

    mons = {}
    for dex, slug in dex_slug.items():
        e = {"name": slug}
        ic = icons.get(dex, {})
        if "regular" in ic:
            e["icon"] = ic["regular"]
        if "shiny" in ic:
            e["icon_shiny"] = ic["shiny"]
        dt = detail.get(dex, {})
        if "regular" in dt:
            e["detail"] = dt["regular"]
        if "shiny" in dt:
            e["detail_shiny"] = dt["shiny"]
        mons[str(dex)] = e
    with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"max_dex": MAXDEX, "detail_max_px": DETAIL_MAX, "mons": mons}, f)
    write_credits(out)
    total = sum(os.path.getsize(os.path.join(r, fn))
                for r, _, fs in os.walk(out) for fn in fs)
    log("manifest: %d mons; bundle %.1f MB -> %s" % (len(mons), total / 1e6, out))


if __name__ == "__main__":
    main()
