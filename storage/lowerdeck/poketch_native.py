# SPDX-License-Identifier: GPL-2.0-or-later
# poketch_native.py -- GAME-NATIVE rendering for the pkmn deck page.
#
# Approved look (mockup round 4, 2026-07-16): fullscreen
# deck (no device bezel), the game's own menu-white screen, panels drawn with
# the game's OWN message-box frames, ALL text in the game's OWN font, gen3
# two-tone HP bars, real healthbox as the wild header, bottom tab strip with
# the FRLG red menu-cursor marking the active tab.
#
# Assets come from the per-ROM skin cache chrome/ dir (poketch_chrome.ChromeSet,
# extracted by tools/poketch_extract_gen3.py). No chrome => chrome_for() is
# None and poketch_view falls back to the theme-engine path: skins are
# costumes, never capability tiers.

import ctypes
import os
import time

import sdl2 as sdl

import poketch_chrome

_DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "poketch", "data")

BG = (248, 248, 248)            # gen3 menu white
CURSOR = (200, 64, 48)          # FRLG menu-cursor red
TRACK = (57, 57, 57)
BAR = {                         # gBattleInterface_Healthbar_Pal two-tone pairs
    "green": ((115, 255, 172), (90, 213, 131)),
    "yellow": ((255, 230, 57), (205, 172, 8)),
    "red": ((255, 90, 57), (172, 65, 74)),
}
TAB_H = 48
S = 2                           # GBA-pixel scale on the 640x480 panel

_cache = {}                     # cache_dir -> ChromeSet (None = tried, absent)
_charmap = None


def chrome_for(view, skin):
    """ChromeSet for the resolved skin's cache, or None (=> caller falls back)."""
    global _charmap
    if skin is None or not skin.cache_dir:
        return None
    cs = _cache.get(skin.cache_dir, 0)
    if cs == 0:
        if _charmap is None:
            _charmap = poketch_chrome.load_charmap_gen3(_DATA)
        cs = poketch_chrome.ChromeSet(view.renderer, skin.cache_dir, _charmap)
        cs = cs if cs.ok else None
        _cache[skin.cache_dir] = cs
    return cs


def _bar_color(frac):
    return "green" if frac > 0.5 else ("yellow" if frac > 0.2 else "red")


def _hp_bar(view, x, y, w, frac, color=None):
    """Gen3 two-tone bar at 2x: 2px light row over 4px dark, on a dark track."""
    frac = max(0.0, min(1.0, frac))
    view._fill(x - 2, y - 2, w + 4, 10, TRACK)
    fill = int(w * frac)
    if fill > 0:
        light, dark = BAR[color or _bar_color(frac)]
        view._fill(x, y, fill, 2, light)
        view._fill(x, y + 2, fill, 4, dark)


def _cursor(view, x, cy):
    """Right-pointing red menu cursor (the FRLG selection triangle)."""
    for i in range(10):
        hh = max(2, 18 - 2 * i)
        view._fill(x + i, cy - hh // 2, 1, hh, CURSOR)


def _panel(chrome, frame_idx, view, x, y, w, h):
    """frame_idx <= 0 means 'the player's own OPTIONS->FRAME choice'."""
    if frame_idx <= 0:
        frame_idx = getattr(view, "_native_frame", 1)
    np = chrome.frame(frame_idx)
    if np:
        np.draw(int(x), int(y), int(w), int(h), scale=S)


def _healthbox(view, chrome, x, y, name, level, hp_frac, gender=None):
    """The game's own opponent healthbox at 2x with live name/level/bar."""
    tex = chrome.healthbox.get("opponent")
    f = chrome.font_dark
    if tex:
        dst = sdl.Rect(int(x), int(y), 128 * S, 32 * S)
        sdl.RenderCopy(view.renderer, tex, None, ctypes.byref(dst))
    # decoder emits "M"/"F"; the game's own gender glyphs live in the charmap
    sym = {"M": chr(0x2642), "F": chr(0x2640)}.get(gender, gender or "")
    if not sym or sym not in (_charmap or {}):
        sym = ""
    # name field ends where the box art bakes its "Lv" (rel x56 @1x = 112);
    # truncate by MEASURED width so nothing ever runs into the label. The
    # gender glyph gets a 6px gap after the name, like the game draws it.
    gap = 4 if sym else 0
    label = name[:10]
    while label and f.measure(label, S) + gap + f.measure(sym, S) > 102:
        label = label[:-1]
    end = f.draw(label, x + 10, y + 10, S)
    if sym:
        f.draw(sym, end + gap, y + 10, S)
    f.draw(str(level), x + 132, y + 10, S)      # just past the baked "Lv"
    _hp_bar(view, x + 82, y + 37, 92, hp_frac)


def draw(view, chrome, rect, snap, with_strip=True):
    """Full native page. Extends view._hits with the same actions the theme
    path uses, so tap() needs no changes."""
    x0, y0, w, h = rect
    view._fill(x0, y0, w, h, BG)
    view._native_frame = snap.get("frame_type") or 1
    f = chrome.font_dark

    # bottom tab strip removed 2026-07-19: the top-screen border nav owns view
    # switching (WILD/PARTY/CARD/LOG/MAP + BACK), so every deck view reclaims
    # that row as body room.
    bottom = y0 + h - 6
    # session/info strip is a WILD-page thing (2026-07-19); every other
    # view gets its 72px back as body room
    strip_on = view.view == "wild"
    strip_y = bottom - 72 if strip_on else bottom
    body_h = strip_y - 8 - (y0 + 104)

    if view.view == "wild":
        _wild(view, chrome, x0, y0, w, body_h, strip_y, snap)
    elif view.view == "party":
        _party(view, chrome, x0, y0, w, strip_y, snap)
    elif view.view == "trainer":
        _trainer(view, chrome, x0, y0, w, strip_y, snap)
    elif view.view == "map":
        _map(view, chrome, x0, y0, w, strip_y, snap)
    else:
        _log(view, chrome, x0, y0, w, strip_y, snap)

    if strip_on:
        _info_strip(view, chrome, x0, strip_y, w, snap)


# ---------------------------------------------------------------- sections --

def _tabs(view, chrome, x0, ty, w, snap):
    f = chrome.font_dark
    labels = (("WILD", "wild"), ("PARTY", "party"),
              ("CARD", "trainer"), ("LOG", "log"), ("MAP", "map"))
    gap = 8
    tw = (w - 32 - gap * (len(labels) - 1)) // len(labels)
    tx = x0 + 16
    for label, key in labels:
        active = view.view == key
        _panel(chrome, 0, view, tx, ty, tw, TAB_H)
        if not active:                           # dim: game grays inactive rows
            view._fill(tx + 6, ty + 6, tw - 12, TAB_H - 12, (200, 200, 200), 110)
        lw = f.measure(label, S)
        lx = tx + (tw - lw + 24) // 2            # 24 = reserved cursor slot
        if active:
            _cursor(view, lx - 20, ty + TAB_H // 2)
        f.draw(label, lx, ty + (TAB_H - 16 * S) // 2 + 2, S)
        view._hits.append((tx, ty, tw, TAB_H, ("view", key)))
        tx += tw + gap


def _info_strip(view, chrome, x0, sy, w, snap):
    """Bottom message-box: contextual live line, full width (the skin is
    tied to the running game -- no toggle button)."""
    f = chrome.font_dark
    _panel(chrome, 0, view, x0 + 16, sy, w - 32, 64)
    s = view.poller.session
    bits = []
    if snap and not snap.get("verified", True):
        bits.append("UNVERIFIED?")
    enemies = snap.get("enemy") or []
    e = enemies[0] if enemies else None
    if e and e.get("hidden_power"):
        bits.append("HIDDEN POWER: %s %d" % (e["hidden_power"][0].upper(),
                                             e["hidden_power"][1]))
    if e and e.get("nature"):
        bits.append(e["nature"].upper())
    if e and e.get("chain", 0) > 1:
        bits.append("CHAIN x%d" % e["chain"])
    if not bits:
        mins = max(1.0, (time.time() - s["started"]) / 60.0)
        bits = ["%d ENCOUNTERS" % s["encounters"],
                "%.0f/HR" % (s["encounters"] / (mins / 60.0))]
        if s["shinies"]:
            bits.append("%d SHINY!" % s["shinies"])
    f.draw(" / ".join(bits)[:52], x0 + 34, sy + 18, S)


# dex marker colors (per species): caught / seen / not-yet-seen
_MARK = {"caught": (222, 186, 70), "seen": (150, 145, 135), "new": (200, 64, 48)}
_SHORT = {"land": "GRASS", "water": "WATER", "fish": "FISH", "rock": "ROCK"}


def _dexdot(view, dstate, x, cy):
    """Small pokedex marker to the left of a species: gold=caught,
    grey=seen, red=not seen. None (no dex data) draws nothing."""
    c = _MARK.get(dstate)
    if c:
        view._fill(x, cy - 6, 12, 12, c)


def _scrollbar(view, sc, x, y, h):
    """Right-edge thumb in the game's menu greys; hidden when content fits."""
    if sc is None or sc.max <= 0:
        return
    view._fill(x, y, 4, h, (200, 200, 200))
    th = max(24, int(h * h / float(h + sc.max)))
    off = max(0.0, min(sc.max, sc.offset))
    view._fill(x, y + int((h - th) * (off / sc.max)), 4, th, TRACK)


def _legend(view, chrome, x, y):
    """Compact key for the dex markers, drawn at 1x so all three fit."""
    f = chrome.font_dark
    cx = x
    for state, lab in (("caught", "CAUGHT"), ("seen", "SEEN"), ("new", "NEW")):
        view._fill(cx, y, 12, 12, _MARK[state])
        f.draw(lab, cx + 16, y - 2, 1)
        cx += 16 + f.measure(lab, 1) + 22


def _area(view, chrome, x0, y0, w, strip_y, snap):
    """No battle on screen -> show what LIVES here, ROM-extracted.

    Header is the MAP'S OWN NAME (read live from ROM). Roaming the area
    (off any encounter tile) the deck shows the WHOLE roster -- every habitat
    the area holds, each labeled, with a pokedex marker per species (gold
    caught / grey seen / red new). Step onto grass or water and it DIALS DOWN
    to just that habitat in detail (the tile under you), the others kept as a
    one-line hint. Zone comes from the tile's own encounter field (FR/LG);
    Emerald has no such field -> stays in roster mode (fail open)."""
    f = chrome.font_dark
    import pokemath
    area = snap.get("area")
    ow = snap.get("overworld") or {}
    zone = ow.get("enc_zone")
    dex = snap.get("dex") or {}
    ob, sb = dex.get("owned_bits"), dex.get("seen_bits")
    if not area:
        _panel(chrome, 0, view, x0 + 16, y0 + 8, w - 32, 64)
        f.draw("No wild POK%sMON around here." % chr(0xE9),
               x0 + 34, y0 + 26, S)
        return
    kind = "land" if (zone == "land" and area.get("land")) else \
           "water" if (zone == "water" and area.get("water")) else None
    here = kind is not None
    # header = the map's real name; when you're standing in a habitat, say so
    mapname = (ow.get("map_name") or "").upper() or "THIS AREA"
    _panel(chrome, 0, view, x0 + 16, y0 + 8, w - 32, 64)
    f.draw(mapname, x0 + 34, y0 + 26, S)
    if here:
        hx = x0 + 34 + f.measure(mapname, S) + 30
        _cursor(view, hx - 22, y0 + 26 + 14)
        f.draw("IN %s" % _SHORT[kind], hx, y0 + 26, S)
    gy = y0 + 84
    leg_h = 26 if (ob or sb) else 0        # reserve a row for the dex legend
    gh = strip_y - 8 - gy - leg_h
    right = x0 + 16 + (w - 32)
    _panel(chrome, 0, view, x0 + 16, gy, w - 32, gh)
    if leg_h:
        _legend(view, chrome, x0 + 34, gy + gh + 8)
    # ACCORDION: one header row per habitat (fishing = one per rod), collapsed
    # by default; the habitat under your feet and single-section maps start
    # open; tapping a header folds/unfolds. Scroll covers tall open sections.
    sc = view._scr["wild"]
    off = int(round(sc.offset))
    top, bot = gy + 6, gy + gh - 6
    view._clip(x0 + 18, top, w - 36, gh - 12)
    start = gy + 12 - off
    yy = start
    secs, zk = view._area_secs(area, zone)
    focus_rel = focus_end = None
    for key, lab, mons, open_ in secs:
        hot = key == zk
        if key == view._area_focus:
            focus_rel = yy - start
        if hot:
            _cursor(view, x0 + 30, yy + 14)
        f.draw(("- " if open_ else "+ ") + lab, x0 + 48, yy, S)
        cnt = "%d" % len(mons)
        f.draw(cnt, right - f.measure(cnt, S) - 44, yy, S)
        if top - 30 < yy < bot:             # only visible headers are tappable
            view._hits.append((x0 + 16, yy - 4, w - 32, 34,
                               ("asec", key, open_)))
        yy += 38
        if not open_:
            continue
        for m in mons:
            view._draw_icon(m["dex"], False, x0 + 44, yy - 6, scale=0.55)
            nm = pokemath.species_name(m["dex"])[:10].upper()
            f.draw(nm, x0 + 90, yy, S)
            _dexdot(view, pokemath.dex_state(m["dex"], ob, sb),
                    x0 + 90 + f.measure(nm, S) + 8, yy + 14)
            lv = "LV%d-%d" % (m["min"], m["max"]) if m["min"] != m["max"] \
                else "LV%d" % m["min"]
            f.draw(lv, x0 + 330, yy, S)
            pw = f.measure("%d%%" % m["pct"], S)
            f.draw("%d%%" % m["pct"], right - pw - 24, yy, S)
            yy += 32
        if key == view._area_focus:
            focus_end = yy - start
        yy += 6
    view._unclip()
    m = (yy - start) - (gh - 24)
    sc.set_max(m if m > 8 else 0)           # micro-overflow reads as jitter
    if view._area_focus is not None:
        # expand-reveal: if the just-opened section runs past the fold,
        # scroll the minimum that shows it (header pinned when it's taller
        # than the panel). Sections already fully visible don't move.
        vp = gh - 24
        if focus_rel is not None and focus_end is not None \
                and focus_end - sc.offset > vp:
            want = min(float(focus_rel), float(focus_end - vp))
            sc.offset = max(0.0, min(want, sc.max))
            sc.v = 0.0
        view._area_focus = None
    _scrollbar(view, sc, right - 14, gy + 8, gh - 16)


def _wild(view, chrome, x0, y0, w, body_h, strip_y, snap):
    f = chrome.font_dark
    enemies = snap.get("enemy") or []
    if not snap.get("in_battle") or not enemies:
        _area(view, chrome, x0, y0, w, strip_y, snap)
        return
    kind = snap.get("battle_kind", "wild")
    # trainer battles: the card follows the mon that's actually OUT --
    # gBattlerPartyIndexes[1] when the profile carries it (exact, tracks
    # mid-battle switches); first non-fainted slot as the fallback
    e = enemies[0]
    if kind == "trainer":
        idx = snap.get("enemy_active")
        if isinstance(idx, int) and 0 <= idx < len(enemies):
            e = enemies[idx]
        else:
            e = next((m for m in enemies if m.get("hp", 0) > 0), enemies[0])
    import pokemath

    # header: the game's own healthbox, live
    _healthbox(view, chrome, x0 + 16, y0 + 8, e["name"].upper(), e["level"],
               0.0 if e["max_hp"] <= 0 else e["hp"] / e["max_hp"],
               gender=e.get("gender"))
    st = e.get("status", "")
    if st:
        from poketch_view import STATUS_LABEL
        f.draw(STATUS_LABEL.get(st, st.upper()), x0 + 180, y0 + 52, S)
    # dex badge (from your Pokedex owned/seen flags, not per-encounter):
    # NEW! = never seen before, UNCAUGHT = seen but not yet owned.
    dex = snap.get("dex") or {}
    dstate = pokemath.dex_state(e["dex"], dex.get("owned_bits"),
                                dex.get("seen_bits"))
    badge = ("NEW!", CURSOR) if dstate == "new" else \
            ("UNCAUGHT", (210, 150, 40)) if dstate == "seen" else None
    if badge:
        lbl, col = badge
        fw = chrome.font_white or f
        bw = fw.measure(lbl, S) + 20
        view._fill(x0 + 20, y0 + 54, bw, 30, col)
        fw.draw(lbl, x0 + 30, y0 + 58, S)

    # catch / asleep tiles (wild) or trainer tag
    if kind == "wild":
        pct = pokemath.catch_pct(snap["era"], e["dex"], e["max_hp"],
                                 max(1, e["hp"]), e.get("status", ""))
        _panel(chrome, 0, view, x0 + 288, y0 + 2, 160, 96)
        f.draw("CATCH", x0 + 312, y0 + 12, S)
        f.draw("%s%%" % pct if pct is not None else "--", x0 + 312, y0 + 40, 3)
        if not st:
            slp = pokemath.catch_pct(snap["era"], e["dex"], e["max_hp"],
                                     max(1, e["hp"]), "slp")
            _panel(chrome, 0, view, x0 + 464, y0 + 2, 160, 96)
            f.draw("ASLEEP", x0 + 488, y0 + 12, S)
            f.draw("%s%%" % slp if slp is not None else "--",
                   x0 + 488, y0 + 40, 3)
    else:
        # trainer battle: the WHOLE enemy team, live -- icons, levels, KOs,
        # red cursor on the mon that's out (its full card is drawn around it)
        _panel(chrome, 0, view, x0 + 288, y0 + 2, 336, 96)
        f.draw("TRAINER BATTLE", x0 + 312, y0 + 10, S)
        iy = y0 + 40
        for i, em in enumerate(enemies[:6]):
            exx = x0 + 316 + i * 52
            fainted = em.get("hp", 0) <= 0
            view._draw_icon(em["dex"], em.get("shiny"), exx, iy - 8, scale=0.55)
            if fainted:
                view._fill(exx, iy - 8, 36, 36, BG, 180)
            f.draw("KO" if fainted else "L%d" % em["level"], exx, iy + 30, 1)
            if em is e:
                _cursor(view, exx - 12, iy + 8)

    # left: the ROM's own front sprite at 2x
    view._draw_icon(e["dex"], e.get("shiny"), x0 + 28, y0 + 112, scale=2.0)
    if e.get("shiny"):
        f.draw("SHINY!", x0 + 52, y0 + 112 + 132, S)
    if e.get("item"):
        f.draw("HOLDS ITEM", x0 + 28, y0 + 112 + 156, S)

    # right: JUDGE panel -- IVs in two columns, two-tone bars
    px, py = x0 + 176, y0 + 104
    ph = max(140, body_h)
    _panel(chrome, 0, view, px, py, w - 176 - 16, ph)
    ivs = e.get("ivs") or {}
    mx = 15 if snap["era"] <= 2 else 31
    order = ["hp", "atk", "def", "spa", "spd", "spe"]
    tot = sum(ivs.get(k, 0) for k in (order if snap["era"] > 2 else order[:4]))
    f.draw("JUDGE> " + pokemath.iv_judge(tot, snap["era"]).upper(),
           px + 18, py + 10, S)
    col_w = (w - 176 - 16 - 36) // 2
    for i, k in enumerate(order):
        v = ivs.get(k, 0)
        cx = px + 18 + (i // 3) * col_w
        cy = py + 44 + (i % 3) * 42
        f.draw(k.upper(), cx, cy, S)
        _hp_bar(view, cx + 78, cy + 12, 80,
                v / mx, "green" if v >= mx - 1 else
                ("yellow" if v >= mx // 2 else "red"))
        f.draw(str(v), cx + 172, cy, S)


def _party(view, chrome, x0, y0, w, strip_y, snap):
    f = chrome.font_dark
    import pokemath
    party = snap.get("party") or []
    if not party:
        _panel(chrome, 0, view, x0 + 16, y0 + 8, w - 32, 64)
        f.draw("No POK%sMON in party." % chr(0xE9), x0 + 34, y0 + 26, S)
        return
    view.party_sel = min(view.party_sel, len(party) - 1)
    lh = strip_y - 8 - (y0 + 8)
    _panel(chrome, 0, view, x0 + 16, y0 + 8, 368, lh)
    row_h = max(44, min(56, (lh - 32) // max(1, len(party))))
    for i, m in enumerate(party):
        ry = y0 + 22 + i * row_h
        sel = i == view.party_sel
        if sel:
            _cursor(view, x0 + 34, ry + 20)
        view._draw_icon(m["dex"], m.get("shiny"), x0 + 46, ry - 6, scale=0.75)
        f.draw((m.get("nick") or m["name"])[:10].upper(), x0 + 104, ry, S)
        f.draw("Lv%d" % m["level"], x0 + 240, ry, S)
        _hp_bar(view, x0 + 104, ry + 30, 96,
                0.0 if m["max_hp"] <= 0 else m["hp"] / m["max_hp"])
        st = m.get("status", "")
        if st:
            from poketch_view import STATUS_LABEL
            f.draw(STATUS_LABEL.get(st, ""), x0 + 306, ry, S)
        view._hits.append((x0 + 16, ry - 6, 368, row_h, ("party", i)))

    # detail panel: selected mon
    m = party[view.party_sel]
    dx = x0 + 392
    _panel(chrome, 0, view, dx, y0 + 8, w - 392 - 16, lh)
    f.draw((m.get("nick") or m["name"])[:10].upper(), dx + 18, y0 + 20, S)
    f.draw("%d/%d" % (m["hp"], m["max_hp"]), dx + 18, y0 + 48, S)
    yy = y0 + 82
    for mid, pp in (m.get("moves") or [])[:4]:
        if not mid:
            continue
        f.draw(pokemath.move_name(mid)[:14].upper(), dx + 18, yy, S)
        yy += 30
    nx = pokemath.next_moves(m["dex"], min(snap["era"], 5), m["level"], 1)
    if nx:
        f.draw("Lv%d: %s" % (nx[0][0], pokemath.move_name(nx[0][1])[:10]),
               dx + 18, yy + 6, S)
        yy += 34
    if m.get("nature"):
        f.draw(m["nature"].upper(), dx + 18, yy + 4, S)


def _trainer(view, chrome, x0, y0, w, strip_y, snap):
    f = chrome.font_dark
    t = snap.get("trainer") or {}
    ow = snap.get("overworld") or {}
    dexs = snap.get("dex") or {}
    lh = strip_y - 8 - (y0 + 8)
    _panel(chrome, 0, view, x0 + 16, y0 + 8, 368, lh)
    yy = y0 + 22
    if t.get("name"):
        f.draw(t["name"].upper(), x0 + 34, yy, S)
        if t.get("tid") is not None:
            f.draw("ID %05d" % t["tid"], x0 + 220, yy, S)
        yy += 38
    rows = []
    if t.get("money") is not None:
        # the game's own money glyph (Pokedollar, gen3 code 0xB7) -- "$" is not
        # in the ROM font so it rendered as the missing-glyph "?"
        rows.append(("MONEY", "%s%d" % (chr(0xA5), t["money"])))
    if t.get("badges") is not None:
        rows.append(("BADGES", str(t["badges"])))
    if ow.get("map_id") is not None:
        loc = str(ow["map_id"])
        if ow.get("map_group") is not None:
            loc = "%s-%s" % (ow["map_group"], loc)
        rows.append(("WHERE", loc))
    if ow.get("tod"):
        rows.append(("TIME", ow["tod"].upper()))
    for lab, val in rows:
        f.draw(lab, x0 + 34, yy, S)
        f.draw(val[:16], x0 + 170, yy, S)
        yy += 34
    rep = ow.get("repel")
    if rep is not None:
        f.draw("REPEL", x0 + 34, yy, S)
        _hp_bar(view, x0 + 170, yy + 12, 120, min(1.0, rep / 250.0),
                "green" if rep else "red")
        f.draw(str(rep), x0 + 306, yy, S)

    # SAVE button -- drives the game's own START->SAVE->YES flow via the
    # injection pipeline. Only offered when that flow is armed (FR/LG) and
    # no battle is on screen; the sequence itself re-checks everything.
    if view.poller.save_available() and not snap.get("in_battle"):
        by = y0 + 8 + lh - 72               # clear of the panel's frame border
        _panel(chrome, 0, view, x0 + 34, by, 150, 48)
        lab = "SAVING" if view.poller.saving() else "SAVE"
        f.draw(lab, x0 + 34 + (150 - f.measure(lab, S)) // 2,
               by + (48 - 16 * S) // 2 + 2, S)
        view._hits.append((x0 + 34, by, 150, 48, ("save",)))

    dx = x0 + 392
    _panel(chrome, 0, view, dx, y0 + 8, w - 392 - 16, lh)
    f.draw("POK%sDEX" % chr(0xE9), dx + 18, y0 + 22, S)
    yy = y0 + 60
    for lab, key in (("SEEN", "seen"), ("CAUGHT", "caught")):
        if dexs.get(key) is not None:
            f.draw(lab, dx + 18, yy, S)
            f.draw(str(dexs[key]), dx + 130, yy, S)
            yy += 34


def _map(view, chrome, x0, y0, w, strip_y, snap):
    """Navigable map of the current area: pan / zoom / follow over the real-tile
    render (pixel) or the collision grid (block). The pannable surface + toolbar
    are the shared PoketchView body (view._draw_map_body); the native skin draws
    only its header panel + framed map panel around it."""
    f = chrome.font_dark
    ow = snap.get("overworld") or {}
    mapname = (ow.get("map_name") or "").upper() or "THIS AREA"
    _panel(chrome, 0, view, x0 + 16, y0 + 8, w - 32, 64)
    f.draw(mapname, x0 + 34, y0 + 26, S)
    gy = y0 + 84
    tb_h = view.MAP_TOOLBAR_H
    # map panel fills the space above a SEPARATE toolbar frame at the bottom
    # (its own menu box -- no frame-in-frame collisions with the controls)
    map_h = max(80, strip_y - 8 - gy - tb_h - 8)
    _panel(chrome, 0, view, x0 + 16, gy, w - 32, map_h)
    view._draw_map_body(x0 + 24, gy + 8, w - 48, map_h - 16, snap, chrome)
    view._draw_map_toolbar(x0 + 16, gy + map_h + 8, w - 32, tb_h,
                           view._mapview, chrome)


def _log(view, chrome, x0, y0, w, strip_y, snap):
    f = chrome.font_dark
    import pokemath
    lh = strip_y - 8 - (y0 + 8)
    _panel(chrome, 0, view, x0 + 16, y0 + 8, w - 32, lh)
    rows = view.poller.session["log"]
    if not rows:
        f.draw("Encounters will be logged here.", x0 + 34, y0 + 26, S)
        return
    sc = view._scr["log"]
    view._clip(x0 + 18, y0 + 14, w - 36, lh - 12)
    now = time.time()
    yy = y0 + 22 - int(round(sc.offset))
    step = max(40, (lh - 28) // 6)
    for (ts, dex, shiny, lvl) in rows:
        view._draw_icon(dex, shiny, x0 + 30, yy - 6, scale=0.6)
        nm = pokemath.species_name(dex).upper()
        f.draw(nm + ("  SHINY!" if shiny else ""), x0 + 86, yy, S)
        f.draw("Lv%d" % lvl, x0 + 330, yy, S)
        f.draw(pokemath.fmt_ago(now - ts).upper() + " AGO", x0 + 430, yy, S)
        yy += step
    view._unclip()
    m = len(rows) * step - (lh - 22)
    sc.set_max(m if m > 8 else 0)
    _scrollbar(view, sc, x0 + 16 + (w - 32) - 14, y0 + 16, lh - 16)
