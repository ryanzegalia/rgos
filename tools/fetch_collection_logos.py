# SPDX-License-Identifier: GPL-2.0-or-later
# fetch_collection_logos.py - pull FRANCHISE wordmark SVGs from Wikimedia Commons for the
# collection (franchise-stack) cards, license-filtered to freely-redistributable only.
#
# Owner rule (2026-07-07): NO AI-generated assets ship on the device -- the community
# rejects them. Commons hosts official classic-game wordmarks as PD ("below threshold of
# originality" / PD-textlogo) or CC0/CC-BY; that is the only source with airtight,
# verifiable licensing. Every accepted file is recorded in CREDITS.md with its source
# page + license; NC/ND/unlicensed candidates are REJECTED outright.
#
# Per franchise: try direct File: titles, then a namespace-6 search; accept the best
# SVG whose license passes; save the original SVG (assets-src/collection-logos/), a
# PNG render whitened to WHITE-ON-ALPHA (storage/lowerdeck/assets/theme/
# collections/<key>.png -- the device tints it with the live theme ink at draw time,
# same trick as the white chrome assets), and a CREDITS.md row.
#
# THROTTLE POSTURE (2026-07-08): upload.wikimedia.org soft-bans an anonymous scripted IP
# after ~40-50 file hits (escalating 429s). Three defenses, in order of value:
#   1. rasterize LOCALLY (resvg-py) from the one small SVG fetch instead of also pulling
#      the ~MB server-rendered thumb -- halves CDN hits and drops the heavy endpoint;
#   2. a descriptive User-Agent with a contact (set LOGO_CONTACT=email) -- Wikimedia's
#      UA policy throttles contactless bot UAs much harder;
#   3. honor Retry-After on 429 instead of guessing.
#
# Usage:  python tools/fetch_collection_logos.py worklist.txt   (one series name/line,
#         optionally "name|count"; blank/# lines skipped)
# Env: LOGO_LIMIT (cap for smoke tests), LOGO_SLEEP (pacing, s), LOGO_CONTACT (UA contact).
import io
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

from PIL import Image

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_PNG = os.path.join(REPO, "storage", "lowerdeck", "assets", "theme", "collections")
OUT_SRC = os.path.join(REPO, "assets-src", "collection-logos")
API = "https://commons.wikimedia.org/w/api.php"
try:
    import resvg_py                      # local SVG rasterizer (pip install resvg-py)
except ImportError:
    resvg_py = None

# Wikimedia UA policy: descriptive product string + a contact. Contactless generic UAs
# are throttled far harder; keep the contact itself out of the repo via env.
_CONTACT = os.environ.get("LOGO_CONTACT", "")
UA = ("rgOS-collection-logos/1.1 (personal emulation frontend asset fetch%s) "
      "python-urllib" % ("; contact: " + _CONTACT if _CONTACT else ""))
PNG_W = 800          # rendered/cropped max width shipped to the device
LIMIT = int(os.environ["LOGO_LIMIT"]) if os.environ.get("LOGO_LIMIT") else None

# LicenseShortName allowlist (lowercased substring tests). NC/ND kill a candidate even
# if another allowed token also matches.
ALLOW = ("public domain", "pd-textlogo", "pd ", "cc0", "cc by")
DENY = ("nc", "nd", "by-sa", "fair use", "non-free")   # by-sa: "cc by" substring must not admit ShareAlike


def key_of(name):
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def _get(url, timeout):
    """Polite GET: fixed pacing + exponential backoff on 429/5xx (Commons rate-limits
    bursts hard -- a batch run must crawl, not sprint)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
            time.sleep(float(os.environ.get("LOGO_SLEEP", "3.5")))
            return data
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503):
                raise
            wait = 20 * (attempt + 1)
            ra = (e.headers.get("Retry-After") or "").strip() if e.headers else ""
            if ra.isdigit():                 # server told us exactly how long -- believe it
                wait = max(wait, int(ra))
            print("   throttled (%d) -> sleep %ds" % (e.code, wait), flush=True)
            time.sleep(wait)
    raise RuntimeError("throttled out after retries: " + url)


def api(params):
    params = dict(params, format="json")
    return json.loads(_get(API + "?" + urllib.parse.urlencode(params), 30))


def fetch(url):
    return _get(url, 60)


def rasterize(svg_bytes):
    """Local SVG->PNG via resvg, replacing the server-rendered thumb fetch (the heavy
    upload.wikimedia.org endpoint that triggers the IP soft-ban). Returns PNG bytes, or
    None to fall back to the thumb (resvg missing, or an SVG it can't render)."""
    if resvg_py is None:
        return None
    try:
        out = resvg_py.svg_to_bytes(
            svg_string=svg_bytes.decode("utf-8", "replace"), width=PNG_W * 2)
        return out if isinstance(out, (bytes, bytearray)) else bytes(out)
    except Exception as e:
        print("   local raster failed (%s) -> server thumb" % e)
        return None


def license_of(ii):
    md = ii.get("extmetadata") or {}
    short = (md.get("LicenseShortName", {}).get("value") or "").strip()
    return short


def license_ok(short):
    s = short.lower()
    if not s or any(d in s for d in DENY):
        return False
    return any(a in s for a in ALLOW)


def imageinfo(title):
    d = api({"action": "query", "titles": title, "prop": "imageinfo",
             "iiprop": "url|extmetadata|size", "iiurlwidth": str(PNG_W * 2)})
    pages = d.get("query", {}).get("pages", {})
    for p in pages.values():
        ii = (p.get("imageinfo") or [None])[0]
        if ii:
            return p.get("title", title), ii
    return None, None


def search_candidates(name):
    """File-namespace search, SVGs whose filename carries every word of the name."""
    d = api({"action": "query", "list": "search", "srnamespace": "6",
             "srsearch": '%s logo' % name, "srlimit": "12"})
    want = [w for w in re.split(r"[^a-z0-9]+", name.lower()) if w and w not in
            ("the", "of", "and")]
    out = []
    for hit in d.get("query", {}).get("search", []):
        t = hit["title"]
        tl = t.lower()
        if not tl.endswith(".svg"):
            continue
        if not all(w in tl for w in want):
            continue
        score = (0 if "wordmark" in tl or "logo" in tl else 2) + len(t) / 100.0
        out.append((score, t))
    return [t for _, t in sorted(out)]


# A wordmark is letterforms (sparse strokes); a badge/emblem is a filled shape. After
# cropping the white-on-alpha to its bbox, letterforms cover a minority of the box while a
# solid badge covers almost all of it. Above this fraction we REJECT rather than ship a
# white blob -- the card falls back to label+fan (see catalog Stack.wordmark). Tuned from a
# 27-logo sample: real wordmarks measured 0.17-0.54, obvious badges 0.72-1.00 (0.60-0.70 is
# a gray zone that still needs a human montage pass -- this only auto-kills the clear blobs).
BLOB_FILL_MAX = 0.80


def _wordmark_score(mask):
    """How letterform-like is this L-mask (255=ink)? Returns (score, cropped_mask).
    Peaks for a wide shape whose ink fills a letterform fraction of its bbox; a solid
    slab (fill ~1.0) or a few specks (fill ~0) score below zero and are rejected."""
    box = mask.getbbox()
    if not box:
        return -1.0, None
    m = mask.crop(box)
    fill = sum(m.histogram()[128:]) / float(m.width * m.height)
    if fill < 0.08 or fill > BLOB_FILL_MAX:
        return -1.0, m
    ar = m.width / float(m.height)
    band = 1.0 - abs(fill - 0.32) / 0.32             # best near a letterform fill
    wide = min(ar / 3.0, 1.0)                         # wordmarks read wide
    return band * 0.7 + wide * 0.3, m


def whiten(png_bytes, out_path):
    """Turn ANY franchise logo into a clean WHITE wordmark, trying several extractions and
    keeping the most letterform-like (owner's ask: "get whatever they have and clean it up
    to the wordmark aesthetic"):
      alpha    -- colored/black text on a transparent bg (silhouette from the alpha channel)
      knockout -- WHITE text KNOCKED OUT of a filled badge (LEGO/Sonic/Pokemon): the light
                  pixels inside the opaque region ARE the letters -> use those
      ink      -- dark ink on an opaque light bg (classic black-on-white wordmark)
    Rejects (returns False, no file) only when NO extraction yields letterforms -- e.g. a
    plain filled emblem with no recoverable text (Marvel's red box). Crops + downscales."""
    im = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    a = im.getchannel("A")
    lum = im.convert("L")
    lo, hi = a.getextrema()
    cands = {"alpha": a}
    if hi - lo > 16:                                 # real transparency
        opaque = a.point(lambda v: 255 if v > 128 else 0).convert("L")
        light = lum.point(lambda v: 255 if v > 150 else 0)
        knock = Image.new("L", im.size, 0)
        knock.paste(light, (0, 0), opaque)
        cands["knockout"] = knock
    else:                                            # opaque bg
        cands["ink"] = lum.point(lambda v: 255 if v < 110 else 0)
        cands["knockout"] = lum.point(lambda v: 255 if v > 150 else 0)
    best_s, best_label, best_m = -2.0, None, None
    for label, mask in cands.items():
        s, m = _wordmark_score(mask)
        if s > best_s:
            best_s, best_label, best_m = s, label, m
    if best_m is None or best_s < 0:
        print("   reject (no wordmark recoverable, best=%.2f)" % best_s)
        return False
    white = Image.new("RGBA", best_m.size, (255, 255, 255, 0))
    white.putalpha(best_m)
    if white.width > PNG_W:
        white = white.resize((PNG_W, max(1, round(white.height * PNG_W / white.width))),
                             Image.LANCZOS)
    white.save(out_path, "PNG", optimize=True)
    print("   extracted via %s (score=%.2f)" % (best_label, best_s))
    return True


# Pinned GOOD source files for iconic franchises whose auto-search picks a wrong-flavor or
# un-extractable variant. Tried FIRST; the multi-extract whiten() recovers the wordmark from
# these colored/badge logos. Keyed by key_of(series). (chr(0xe9)="e-acute" keeps this file
# pure-ASCII while naming the Commons "Pokemon" file exactly.)
PINS = {
    "pokemon": ["File:International Pok" + chr(0xe9) + "mon logo.svg"],
    "donkey-kong": ["File:Donkeykong-logo1.svg"],
    "tony-hawk": ["File:THPS black logo 2025.svg",
                  "File:Tony Hawk's Pro Skater 3+4 - logo.svg"],
    "tony-hawk-s": ["File:THPS black logo 2025.svg",
                    "File:Tony Hawk's Pro Skater 3+4 - logo.svg"],
    "metal-gear": ["File:Metal Gear franchise logo.svg"],
    "tomb-raider": ["File:Tomb Raider Logo 2022.svg",
                    "File:Logo Tomb Raider (2013) zweifarbig.svg"],
    "sonic-the-hedgehog": ["File:Sonic the Hedgehog logo.svg"],
    "sonic": ["File:Sonic the Hedgehog logo.svg"],
    "lego": ["File:LEGO logo.svg"],
    "the-legend-of-zelda": ["File:The Legend of Zelda logo.svg"],
    "kirby": ["File:Kirby logo.svg", "File:Kirby-Logo-New.svg"],
}


def try_series(name):
    cands = list(PINS.get(key_of(name), []))
    cands += ["File:%s logo.svg" % name, "File:%s wordmark.svg" % name]
    cands += [t for t in search_candidates(name) if t not in cands]
    time.sleep(0.4)
    for title in cands:
        t, ii = imageinfo(title)
        time.sleep(0.4)
        if not ii:
            continue
        short = license_of(ii)
        if not license_ok(short):
            if short:
                print("   reject (license: %s): %s" % (short, t))
            continue
        thumb = ii.get("thumburl") or ii.get("url")
        if not thumb:
            continue
        key = key_of(name)
        try:
            svg = fetch(ii["url"])
        except Exception as e:
            print("   fetch failed %s: %s" % (t, e))
            continue
        png = rasterize(svg)
        if png is None:
            try:
                png = fetch(thumb)
            except Exception as e:
                print("   fetch failed %s: %s" % (t, e))
                continue
        if not whiten(png, os.path.join(OUT_PNG, key + ".png")):
            print("   empty render: %s" % t)
            continue
        with open(os.path.join(OUT_SRC, key + ".svg"), "wb") as f:
            f.write(svg)
        page = "https://commons.wikimedia.org/wiki/" + urllib.parse.quote(
            t.replace(" ", "_"))
        return {"series": name, "key": key, "file": t, "page": page,
                "license": short}
    return None


def main():
    wl = sys.argv[1] if len(sys.argv) > 1 else None
    if not wl or not os.path.isfile(wl):
        sys.exit("usage: fetch_collection_logos.py worklist.txt")
    os.makedirs(OUT_PNG, exist_ok=True)
    os.makedirs(OUT_SRC, exist_ok=True)
    names, seen = [], set()
    for ln in io.open(wl, encoding="utf-8"):
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        name = ln.split("|")[0].strip()
        if key_of(name) in seen:
            continue
        seen.add(key_of(name))
        names.append(name)
    if LIMIT:
        names = names[:LIMIT]
    # VETO list: franchises whose only free logo is a blob or a wrong-flavor variant, curated
    # out by hand. One key per line in _vetoed.txt; never re-fetched (skip-existing can't help
    # here because we deleted the bad file, so a bare re-run would just re-download it).
    veto = set()
    vpath = os.path.join(OUT_PNG, "_vetoed.txt")
    if os.path.isfile(vpath):
        for ln in io.open(vpath, encoding="utf-8"):
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                veto.add(ln)
    got, miss, rows = 0, [], []
    for i, name in enumerate(names, 1):
        k = key_of(name)
        if k in veto or os.path.isfile(os.path.join(OUT_PNG, k + ".png")):
            continue                             # vetoed or already have one -> don't re-hit Commons
        print("[%d/%d] %s" % (i, len(names), name), flush=True)
        try:
            row = try_series(name)
        except Exception as e:
            print("   ERROR %s: %s" % (type(e).__name__, e))
            row = None
        if row:
            got += 1
            rows.append(row)
            print("   OK %s  (%s)" % (row["file"], row["license"]))
        else:
            miss.append(name)
    # CREDITS.md -- the shipping license manifest (append-safe rebuild each run)
    cred = os.path.join(OUT_SRC, "CREDITS.md")
    old = {}
    if os.path.isfile(cred):
        for ln in io.open(cred, encoding="utf-8"):
            m = re.match(r"\| *([^|]+?) *\|", ln)
            if m and m.group(1) not in ("series", ":--"):
                # keep an inherited row ONLY if its PNG still ships -- culled/vetoed
                # rows must not resurrect through the append-safe rebuild
                km = re.search(r"\| *([a-z0-9-]+)\.png *\|", ln)
                if km and not os.path.isfile(
                        os.path.join(OUT_PNG, km.group(1) + ".png")):
                    continue
                old[m.group(1)] = ln.rstrip("\n")
    for r in rows:
        old[r["series"]] = ("| %(series)s | %(key)s.png | [%(file)s](%(page)s) | "
                            "%(license)s |" % r)
    with io.open(cred, "w", encoding="utf-8") as f:
        f.write("# Collection wordmark credits\n\n"
                "All franchise wordmarks fetched from Wikimedia Commons, restricted to\n"
                "PD / PD-textlogo / CC0 / CC BY licensing. Trademarks belong to their\n"
                "owners; used nominatively to identify game collections -- no\n"
                "affiliation or endorsement claimed. NO AI-generated assets.\n\n"
                "| series | file | source | license |\n|:--|:--|:--|:--|\n")
        for k in sorted(old):
            f.write(old[k] + "\n")
    print("\nDONE: %d fetched, %d missing" % (got, len(miss)))
    if miss:
        print("missing:", ", ".join(miss))


if __name__ == "__main__":
    main()
