#!/usr/bin/env python3
"""dos_surface -- bespoke bottom-screen surface for MS-DOS games (ES system 'pc').

The first per-system bespoke in-game page. ONE surface, THREE modes behind a
slim tab bar:

  KBD  -- full-screen 5-row QWERTY, tap-to-latch modifiers, Fn row toggle.
          LIVE in v1 (uinput kbd -> Sway -> RA wayland -> DBP, proven 07-10).
  PAD  -- full-screen relative trackpad (DBP touchpad mode does the gesture
          logic: drag=move, tap=left, hold+drag=held) + LEFT-edge R/L click
          buttons (grip doctrine: right thumb points, left thumb clicks).
          Gated on the patched RA (autostart 061 flag); VERIFIED 07-10.
  BOTH -- trackpad on top + 2-row hotkey strip below. Per-game strips from
          /storage/lowerdeck/dos-hotkey-strips.json (keyb2joypad DB + hand
          curation + popular-classics seeds; tools/dos-hotkeys/build_strips.py),
          placed per the 07-10 grip doctrine; generic default as fallback.

Integration contract with catalog.py (all additive, wrappers in catalog):
  _page_kinds()            appends "kbd" when available(cat)
  fmap["kbd"]              -> cat._draw_kbd_page -> draw_page(cat, with_strip)
  _ig_touch release        zone "kbd" + no axis lock -> key_tap(cat, x, y)
  _tick_ingame             -> tick(cat)  (arm/disarm, device + Game Focus)
  _end_game                -> end_game(cat)

All state lives in cat._dos_surface (created lazily) so catalog.py gains no
new fields. Token-only rendering (theme.T) per the 2026-07-10 deck doctrine.

Game Focus: while the page is current we toggle RA Game Focus ON (netcmd
GAME_FOCUS_TOGGLE) so RA hotkey binds can't eat typed keys, and toggle it back
OFF when the user swipes away / the game ends. GAME_FOCUS_TOGGLE is a raw
toggle -- st["focus"] tracks our belief; an RA restart mid-game resets RA's
side to OFF, matching a fresh arm.
"""
import os
import re
import subprocess
import sys
import threading
import time

import json

import theme
import dos_input
import dbp_cfg

TAB_H = 30          # mode tab bar height
TOP_Y = 46          # below the pinned status strip band
GAP = 4
MODES = ("KBD", "PAD", "BOTH")
FLASH_S = 0.18      # key press flash duration

# --- touch lane (PAD/BOTH) wiring -----------------------------------------
# PAD/BOTH need the wayland-touch-patched RA (bind-mounted by autostart 061,
# gated on FLAG) + input_driver=wayland for the launch. on_launch() flips the
# main cfg for pc launches only and end_game()/import-time recovery restore it,
# so every other system keeps the stock udev driver.
FLAG = "/storage/lowerdeck/bin/touchfix-enabled"
RA_CFG = "/storage/.config/retroarch/retroarch.cfg"
CO_CFG = "/storage/.config/retroarch/retroarch-core-options.cfg"
CO_OPT = "/storage/.config/retroarch/config/DOSBox-pure/DOSBox-pure.opt"
CFG_MARKER = "/storage/lowerdeck/.dos-cfg-orig"
PAUSE_MARKER = "/storage/lowerdeck/.dos-cfg-orig-pause"

EDGE_W = 52           # right-edge L/R click button strip width
BOTH_PAD_BOTTOM = 296 # BOTH mode: pad area ends here, hotkey strip below


def modes_enabled():
    """PAD/BOTH are live only while the patched-RA gate flag exists."""
    return os.path.exists(FLAG)


def _set_cfg_key(path, key, value):
    """Set `key = "value"` in an RA-style cfg file. Returns prior value."""
    with open(path) as f:
        lines = f.readlines()
    old, out, hit = None, [], False
    for ln in lines:
        if ln.startswith(key + " ") or ln.startswith(key + "="):
            old = ln.split("=", 1)[1].strip().strip('"')
            out.append('%s = "%s"\n' % (key, value))
            hit = True
        else:
            out.append(ln)
    if not hit:
        out.append('%s = "%s"\n' % (key, value))
    with open(path, "w") as f:
        f.writelines(out)
    return old


def on_launch(cat, sysname):
    """catalog._launch_game hook: pc launches get input_driver=wayland (the
    only route that delivers RETRO_POINTER touch) + DBP touchpad mode while
    the patched RA is enabled. Restored at end_game / import recovery."""
    if sysname != "pc" or not modes_enabled():
        return
    try:
        old = _set_cfg_key(RA_CFG, "input_driver", "wayland")
        if old and old != "wayland" and not os.path.exists(CFG_MARKER):
            with open(CFG_MARKER, "w") as f:
                f.write(old)
        # pause_nonactive defaults TRUE: a real finger on the bottom panel
        # focuses the catalog window, RA loses seat focus and PAUSES on
        # every pad gesture (saw the "Paused" toast live 07-10).
        oldp = _set_cfg_key(RA_CFG, "pause_nonactive", "false")
        if oldp != "false" and not os.path.exists(PAUSE_MARKER):
            with open(PAUSE_MARKER, "w") as f:
                f.write(oldp or "true")
        # Touch-mouse mode is the player's to keep (dbp_cfg writes .opt AND
        # global -- the stale .opt masking the global file was the 07-12
        # trackpad-dead bug #3). Only MIGRATE the legacy
        # never-chosen value "true"/unset to touchpad; pad/direct/false are
        # deliberate player choices and must survive launches.
        if dbp_cfg.get("dosbox_pure_mouse_input") not in ("pad", "direct", "false"):
            dbp_cfg.set_key("dosbox_pure_mouse_input", "pad")
    except Exception as e:
        print(f"[dos_surface] cfg flip failed: {e}", file=sys.stderr, flush=True)


def _restore_cfg():
    try:
        if os.path.exists(CFG_MARKER):
            with open(CFG_MARKER) as f:
                old = f.read().strip() or "udev"
            _set_cfg_key(RA_CFG, "input_driver", old)
            os.unlink(CFG_MARKER)
        if os.path.exists(PAUSE_MARKER):
            with open(PAUSE_MARKER) as f:
                oldp = f.read().strip() or "true"
            _set_cfg_key(RA_CFG, "pause_nonactive", oldp)
            os.unlink(PAUSE_MARKER)
    except Exception as e:
        print(f"[dos_surface] cfg restore failed: {e}", file=sys.stderr, flush=True)


def _st(cat):
    st = getattr(cat, "_dos_surface", None)
    if st is None:
        st = {"kbd": None, "kbd_pending": False, "latched": set(),
              "frow": False, "armed": False, "focus": False,
              "flash": {}, "rects": None, "rects_frow": None, "mode": "KBD",
              "touch": None, "touch_pending": False, "pad_gest": None,
              "mode_loaded": False, "strip": None, "strip_loaded": False}
        cat._dos_surface = st
    return st


def available(cat):
    """True while a DOS (ES system 'pc') game is the running/launching game."""
    if not (cat._game_running or cat._queued_launch is not None):
        return False
    info = getattr(cat, "_game_info", None) or {}
    if info.get("systemName") == "pc":
        return True
    cs = getattr(cat, "cur_sys", None)
    return bool(cs is not None and getattr(cs, "name", "") == "pc")


def _kbd_index(cat):
    kinds = cat._page_kinds()
    try:
        return kinds.index("kbd")
    except ValueError:
        return -1


def is_current(cat):
    idx = _kbd_index(cat)
    return idx >= 0 and int(round(cat._page_pos)) == idx


# ---------------------------------------------------------------------------
# arm / disarm lifecycle (driven from _tick_ingame every frame)
# ---------------------------------------------------------------------------

def tick(cat):
    st = _st(cat)
    if not available(cat):
        if st["armed"]:
            _disarm(cat, st)
        return
    cur = is_current(cat)
    if cur and not st["armed"]:
        _arm(cat, st)
    elif not cur and st["armed"]:
        _disarm(cat, st)
    if st["flash"]:
        now = time.monotonic()
        st["flash"] = {k: t for k, t in st["flash"].items() if t > now}


def _arm(cat, st):
    st["armed"] = True
    if not st["mode_loaded"]:
        st["mode_loaded"] = True
        mode = _load_mode(cat)
        if mode in MODES and (mode == "KBD" or modes_enabled()):
            st["mode"] = mode
    if not st["strip_loaded"] and cat._fx_rom():
        # _fx_rom() is None until the game is actually running -- retry each
        # arm until the rom is known, then latch for the session.
        st["strip_loaded"] = True
        st["strip"] = _load_strip(cat)
    try:
        import syscfg
        _cfg = syscfg.SystemCfg()
        st["lefty"] = _cfg.get_raw("dostouch.left_handed") == "1"
        st["keep_lit"] = _cfg.get_raw("dostouch.keep_lit") != "0"
    except Exception:
        st.setdefault("lefty", False)
        st.setdefault("keep_lit", True)
    if st["mode"] != "KBD":
        _ensure_touch(cat, st)
    if st["kbd"] is None and not st["kbd_pending"]:
        st["kbd_pending"] = True

        def _mk():
            try:
                st["kbd"] = dos_input.UinputKeyboard()
            except Exception as e:
                print(f"[dos_surface] uinput kbd create failed: {e}",
                      file=sys.stderr, flush=True)
            finally:
                st["kbd_pending"] = False

        threading.Thread(target=_mk, daemon=True).start()
    _set_game_focus(cat, st, True)


def _disarm(cat, st):
    st["armed"] = False
    st["latched"].clear()
    _set_game_focus(cat, st, False)
    # keep the uinput device for the rest of the game: re-creating costs a ~1s
    # seat-adoption settle; end_game() closes it.


def _set_game_focus(cat, st, on):
    if st["focus"] == on:
        return
    st["focus"] = on
    if not getattr(cat, "_ra_started", False):
        return
    try:
        cat._ra._send("GAME_FOCUS_TOGGLE")
    except Exception as e:
        print(f"[dos_surface] game-focus toggle failed: {e}",
              file=sys.stderr, flush=True)


def _ensure_touch(cat, st):
    if st["touch"] is not None or st["touch_pending"] or not modes_enabled():
        return
    st["touch_pending"] = True

    def _mk():
        try:
            st["touch"] = dos_input.UinputTouch()
        except Exception as e:
            print(f"[dos_surface] uinput touch create failed: {e}",
                  file=sys.stderr, flush=True)
        else:
            # Sway maps a fresh absolute touchscreen to the BOTTOM panel by
            # default, so the re-emitted gestures would hit the catalog, not
            # RA -- the 07-12 "trackpad dead in every game" bug (the 07-10
            # spike ran this by hand and it died with the session/reboot).
            # The sway config rule covers boot; this covers a live session
            # and a hand-edited config. Belt and suspenders.
            try:
                subprocess.run(["swaymsg", "input",
                                "4617:19531:lowerdeck-dos-touch",
                                "map_to_output", "DSI-2"],
                               capture_output=True, timeout=5)
            except Exception as e:
                print(f"[dos_surface] touch map_to_output failed: {e}",
                      file=sys.stderr, flush=True)
        finally:
            st["touch_pending"] = False

    threading.Thread(target=_mk, daemon=True).start()


def end_game(cat):
    st = getattr(cat, "_dos_surface", None)
    _restore_cfg()
    if st is None:
        return
    if st["armed"]:
        _disarm(cat, st)
    for dev_key in ("kbd", "touch"):
        dev, st[dev_key] = st[dev_key], None
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass
    st["pad_gest"] = None
    st["mode_loaded"] = False
    st["strip"], st["strip_loaded"] = None, False
    st["flash"].clear()
    st["rects"] = st["rects_frow"] = None


# ---------------------------------------------------------------------------
# geometry
# ---------------------------------------------------------------------------

def _key_rects(cat, frow):
    """(x, y, w, h, label, keyname) for the current layout. Cached per Fn state."""
    st = _st(cat)
    cache_key = "rects_frow" if frow else "rects"
    if st[cache_key] is not None:
        return st[cache_key]
    rows = list(dos_input.LAYOUT_MAIN)
    if frow:
        rows = [dos_input.LAYOUT_FROW] + rows
    y0 = TOP_Y + TAB_H + GAP
    n = len(rows)
    kh = (cat.H - y0 - 6 - GAP * (n - 1)) // n
    out = []
    for r, row in enumerate(rows):
        weight = sum(k[2] for k in row)
        unit = (cat.W - 8 - GAP * (len(row) - 1)) / float(weight)
        x = 4.0
        ry = y0 + r * (kh + GAP)
        for (label, keyname, w) in row:
            kw = unit * w
            out.append((int(x), ry, int(kw), kh, label, keyname))
            x += kw + GAP
    st[cache_key] = out
    return out


def _tab_rects(cat):
    tw = 92
    x0 = (cat.W - (tw * len(MODES) + GAP * (len(MODES) - 1))) // 2
    return [(x0 + i * (tw + GAP), TOP_Y, tw, TAB_H, m)
            for i, m in enumerate(MODES)]


# ---------------------------------------------------------------------------
# draw (token-only)
# ---------------------------------------------------------------------------

# ASCII stand-ins: the deck's primary font is a custom OTF -- arrow/emoji
# glyph coverage is not guaranteed.
_ARROWS = {"UP": "^", "DOWN": "v", "LEFT": "<", "RIGHT": ">"}


def draw_page(cat, with_strip=True):
    st = _st(cat)
    now = time.monotonic()
    accent = theme.T["accent"]
    cat._fill(0, 0, cat.W, cat.H, theme.T["ink.bg"])

    for (x, y, w, h, m) in _tab_rects(cat):
        active = (m == st["mode"])
        locked = (m != "KBD" and not modes_enabled())
        bg = accent if active else theme.T["key.dim"]
        cat._fill(x, y, w, h, bg)
        fg = theme.on_color(accent) if active else theme.T["dink1.dim"]
        lab = (m + " soon") if locked else m
        cat._blit_text_c(lab, x + w // 2, y + h // 2, 13, fg)

    if st["mode"] == "KBD":
        _draw_kbd_body(cat, st, now, accent)
    else:
        _draw_pad_body(cat, st, now, accent)

    if with_strip:
        cat._draw_status_strip()
        cat._draw_page_dots()


def _draw_kbd_body(cat, st, now, accent):
    if st["kbd"] is None and not st["kbd_pending"]:
        hint = "keyboard device unavailable"
    elif st["kbd"] is None:
        hint = "arming keyboard..."
    else:
        hint = None

    for (x, y, w, h, label, keyname) in _key_rects(cat, st["frow"]):
        latched = keyname in st["latched"]
        flashed = st["flash"].get(keyname, 0) > now
        frow_on = (keyname == "__frow" and st["frow"])
        special = keyname in dos_input.MODIFIERS or keyname in (
            "__frow", "enter", "space", "backspace", "tab", "esc")
        on = latched or flashed or frow_on
        cat._fill(x, y, w, h,
                  accent if on else (theme.T["key"] if special
                                     else theme.T["key.dim"]))
        lab = _ARROWS.get(label, label)
        fg = theme.on_color(accent) if on else theme.T["key.ink"]
        size = 13 if len(lab) > 2 else 16
        cat._blit_text_c(lab, x + w // 2, y + h // 2, size, fg)

    if hint:
        cat._fill(0, TOP_Y, cat.W, TAB_H, theme.T["ink.scrim"])
        cat._blit_text_c(hint, cat.W // 2, TOP_Y + TAB_H // 2, 13,
                         theme.T["dink1.dim"])


def _pad_rect(cat, st):
    y0 = TOP_Y + TAB_H + GAP
    if st["mode"] == "BOTH":
        return (4, y0, cat.W - 8, BOTH_PAD_BOTTOM - y0)
    return (4, y0, cat.W - 8, cat.H - 6 - y0)


def _edge_btns(cat, st):
    """Click buttons on the pad edge (2026-07-10 grip doctrine): the pointing
    thumb owns the pad, the other thumb clicks. Default LEFT edge (right thumb
    points); `dostouch.left_handed=1` in system.cfg mirrors them to the RIGHT
    edge. R on top, L below: L is the hold-for-drag workhorse (plain pad taps
    already left-click). No Settings row exposes this yet -- see ROADMAP."""
    px, py, pw, ph = _pad_rect(cat, st)
    ex = px + pw - EDGE_W if st.get("lefty") else px
    half = ph // 2
    return [(ex, py, EDGE_W, half - 2, "R"),
            (ex, py + half + 2, EDGE_W, ph - half - 2, "L")]


ICON_ROOT = "/storage/lowerdeck/strip-icons"


def _icons_on():
    """system.cfg `dosstrip.icons`: unset or "1" = on, "0" = off. Read once per
    game (cached in _strip_icons). No Settings row exposes this yet -- see
    ROADMAP."""
    try:
        import syscfg
        return syscfg.SystemCfg().get_raw("dosstrip.icons") != "0"
    except Exception:
        return True


def _strip_icons(cat):
    """keyname -> weapon-icon PNG path for the current rom ({} = none). Built
    ONCE per game (cached in st): the rom's zip basename resolves through
    strip-icons/index.json (written by fficons.py at extraction) to its icon
    dir; "3_shotgun.png" maps to key "3". Icons are the player's own game art,
    regenerated on-device -- see tools/dos-hotkeys/fficons.py."""
    st = _st(cat)
    rom = cat._fx_rom()
    if st.get("icons_rom") == rom:
        return st.get("icons") or {}
    st["icons_rom"] = rom
    st["icons"] = {}
    try:
        if rom and _icons_on():
            with open(os.path.join(ICON_ROOT, "index.json")) as f:
                game = json.load(f).get(os.path.basename(rom))
            d = os.path.join(ICON_ROOT, game) if game else None
            if d and os.path.isdir(d):
                for fn in sorted(os.listdir(d)):
                    if fn.endswith(".png"):
                        st["icons"][fn[:-4].split("_")[0]] = os.path.join(d, fn)
    except (OSError, ValueError):
        pass
    except Exception as e:
        print(f"[dos_surface] strip icons failed: {e}",
              file=sys.stderr, flush=True)
    return st["icons"]


def _strip_rects(cat):
    """(x, y, w, h, label, keyname, sub, icon) for the hotkey strip. Row entries
    are (label, keyname[, weight[, sub]]): weight is a flex width (default 1),
    sub is a small caption under the label. keyname None/"" = spacer (takes
    width, draws nothing, taps nothing) -- the seams between key groups."""
    y0 = BOTH_PAD_BOTTOM + GAP
    icons = _strip_icons(cat)
    rows = _st(cat)["strip"] or dos_input.DEFAULT_HOTKEY_STRIP
    n = len(rows)
    kh = (cat.H - y0 - 6 - GAP * (n - 1)) // n
    out = []
    for r, row in enumerate(rows):
        weight = sum((k[2] if len(k) > 2 and k[2] else 1) for k in row)
        unit = (cat.W - 8 - GAP * (len(row) - 1)) / float(weight)
        x = 4.0
        ry = y0 + r * (kh + GAP)
        for k in row:
            w = k[2] if len(k) > 2 and k[2] else 1
            kw = unit * w
            if k[1]:
                sub = k[3] if len(k) > 3 else None
                out.append((int(x), ry, int(kw), kh, k[0], k[1], sub,
                            icons.get(k[1])))
            x += kw + GAP
    return out


def _draw_pad_body(cat, st, now, accent):
    px, py, pw, ph = _pad_rect(cat, st)
    cat._fill(px, py, pw, ph, theme.T["field"])
    for (bx, by, bw, bh, lab) in _edge_btns(cat, st):
        on = st["flash"].get("__edge" + lab, 0) > now
        cat._fill(bx, by, bw, bh, accent if on else theme.T["key"])
        cat._blit_text_c(lab, bx + bw // 2, by + bh // 2, 15,
                         theme.on_color(accent) if on else theme.T["key.ink"])
    if st["touch"] is None:
        if st["touch_pending"]:
            hint = "arming touchpad..."
        else:
            hint = "touch device unavailable"
    else:
        hint = "drag = move    tap = click    hold+drag = held"
    hx = px + (0 if st.get("lefty") else EDGE_W)
    cat._blit_text_c(hint, hx + (pw - EDGE_W) // 2, py + ph // 2,
                     13, theme.T["dink1.dim"])
    if st["mode"] == "BOTH":
        for (kx, ky, kw, kh, label, keyname, sub, icon) in _strip_rects(cat):
            flashed = st["flash"].get(keyname, 0) > now
            cat._fill(kx, ky, kw, kh,
                      accent if flashed else theme.T["key.dim"])
            fg = theme.on_color(accent) if flashed else theme.T["key.ink"]
            art = cat._art_tex(icon) if icon else None   # non-lazy; cache holds misses
            if art:
                # approved treatment: icon fills the zone, digit = corner badge,
                # name pinned to the key bottom (baseline-aligned across keys)
                cat._blit_fit(art, kx + 6, ky + 4,
                              kw - 12, kh - (24 if sub else 10))
                dim = fg if flashed else theme.T["dink1.dim"]
                cat._blit_text_c(label, kx + 10, ky + 10, 11, dim)
                if sub:
                    cat._blit_text_c(sub, kx + kw // 2, ky + kh - 10, 9, dim)
            elif sub:
                big = 20 if len(label) <= 2 else 13
                cat._blit_text_c(label, kx + kw // 2, ky + kh // 2 - 8,
                                 big, fg)
                cat._blit_text_c(sub, kx + kw // 2, ky + kh // 2 + 13, 9,
                                 fg if flashed else theme.T["dink1.dim"])
            else:
                size = 11 if len(label) > 5 else 15
                cat._blit_text_c(label, kx + kw // 2, ky + kh // 2, size, fg)


# ---------------------------------------------------------------------------
# touch (clean taps only -- horizontal swipes still change pages upstream)
# ---------------------------------------------------------------------------

def key_tap(cat, x, y):
    st = _st(cat)

    for (tx, ty, tw, th, m) in _tab_rects(cat):
        if tx <= x <= tx + tw and ty <= y <= ty + th:
            if m == st["mode"]:
                return
            if m != "KBD" and not modes_enabled():
                _haptic(cat, "back")   # gated on the patched-RA touch build
                return
            st["mode"] = m
            _persist_mode(cat, m)
            if m != "KBD":
                _ensure_touch(cat, st)
            _haptic(cat, "nav")
            return

    if st["mode"] == "KBD":
        for (kx, ky, kw, kh, label, keyname) in _key_rects(cat, st["frow"]):
            if kx <= x <= kx + kw and ky <= y <= ky + kh:
                _press(cat, st, keyname)
                return
    elif st["mode"] == "BOTH":
        for (kx, ky, kw, kh, label, keyname, sub, icon) in _strip_rects(cat):
            if kx <= x <= kx + kw and ky <= y <= ky + kh:
                _press(cat, st, keyname)
                return


MODE_STORE = "/storage/lowerdeck/dos-surface-modes.json"


def _persist_mode(cat, mode):
    """Per-game last-used mode. Own JSON store -- NEVER system.cfg: ROCKNIX
    setsettings HANGS runemu on foreign keys there (learned 07-10; the
    rocknix chapter's setsettings trap)."""
    try:
        rom = cat._fx_rom()
        if not rom:
            return
        try:
            with open(MODE_STORE) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        data[rom] = mode
        with open(MODE_STORE, "w") as f:
            json.dump(data, f, indent=1)
    except Exception as e:
        print(f"[dos_surface] mode persist failed: {e}",
              file=sys.stderr, flush=True)


def _load_mode(cat):
    try:
        rom = cat._fx_rom()
        if not rom:
            return None
        with open(MODE_STORE) as f:
            return json.load(f).get(rom)
    except (OSError, ValueError):
        return None
    except Exception:
        return None


STRIPS_STORE = "/storage/lowerdeck/dos-hotkey-strips.json"


def _norm(s):
    """Rom-name normalizer shared with tools/dos-hotkeys/build_strips.py --
    patterns in strips.json are stored pre-normalized."""
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _load_strip(cat):
    """Per-game hotkey strip for BOTH mode, built offline from keyb2joypad.yml
    by tools/dos-hotkeys/build_strips.py. Exact rom-basename match first, then
    first substring pattern hit (hand-written mouse-heavy classics). Rows are
    validated against dos_input.KEYS; any problem falls back to the default."""
    try:
        rom = cat._fx_rom()
        if not rom:
            return None
        with open(STRIPS_STORE) as f:
            data = json.load(f)
        entry = (data.get("exact") or {}).get(rom)
        if entry is None:
            rl = _norm(rom)
            for pat in data.get("patterns") or []:
                if pat.get("match") and pat["match"] in rl:
                    entry = pat
                    break
        if not entry:
            return None
        rows = []
        for row in entry.get("rows") or []:
            keys = []
            for k in row:
                if not isinstance(k, (list, tuple)) or len(k) < 2:
                    continue
                if k[1] and k[1] not in dos_input.KEYS:
                    continue
                keys.append(tuple(k))
            if keys:
                rows.append(keys)
        if not any(k[1] for r in rows for k in r):
            return None
        return rows
    except (OSError, ValueError):
        return None
    except Exception as e:
        print(f"[dos_surface] strip load failed: {e}",
              file=sys.stderr, flush=True)
        return None


def keep_lit(cat):
    """True while the DOS surface is the current in-game page and
    `dostouch.keep_lit` is not "0" -- the bottom screen IS the controller then,
    so the catalog's idle-dim gate consults this before dimming it out from
    under a player's thumb. No Settings row exposes this yet -- see ROADMAP."""
    st = getattr(cat, "_dos_surface", None)
    return bool(st and st.get("armed") and st.get("keep_lit", True))


def owns_touch(cat, kind, x, y):
    """Raw in-game touch gate (called from _ig_touch ahead of zone routing).
    While PAD/BOTH is armed, gestures that START inside the pad area are
    re-emitted onto the virtual touchscreen (DBP does the gesture logic);
    the tab bar and BOTH's hotkey strip stay catalog-owned."""
    st = getattr(cat, "_dos_surface", None)
    if st is None:
        return False
    g = st.get("pad_gest")
    if kind == "down":
        if not st["armed"] or st["mode"] == "KBD":
            return False
        px, py, pw, ph = _pad_rect(cat, st)
        if not (px <= x <= px + pw and py <= y <= py + ph):
            return False
        for (bx, by, bw, bh, lab) in _edge_btns(cat, st):
            if bx <= x <= bx + bw and by <= y <= by + bh:
                st["pad_gest"] = {"edge": lab}
                st["flash"]["__edge" + lab] = time.monotonic() + FLASH_S
                return True
        st["pad_gest"] = {"edge": None}
        if st["touch"] is not None:
            try:
                st["touch"].down(x, y)
            except Exception:
                pass
        return True
    if g is None:
        return False
    if kind == "motion":
        if g["edge"] is None and st["touch"] is not None:
            try:
                st["touch"].move(x, y)
            except Exception:
                pass
        return True
    # release
    st["pad_gest"] = None
    t = st["touch"]
    if t is not None:
        try:
            if g["edge"] == "L":
                t.tap(300, 240)
            elif g["edge"] == "R":
                t.two_finger_tap()
            else:
                t.up()
        except Exception:
            pass
    if g["edge"]:
        _haptic(cat, "nav")
    return True


def _press(cat, st, keyname):
    if keyname == "__frow":
        st["frow"] = not st["frow"]
        _haptic(cat, "toggle_on" if st["frow"] else "toggle_off")
        return
    if keyname in dos_input.MODIFIERS:
        if keyname in st["latched"]:
            st["latched"].discard(keyname)
            _haptic(cat, "toggle_off")
        else:
            st["latched"].add(keyname)
            _haptic(cat, "toggle_on")
        return
    kbd = st["kbd"]
    if kbd is None:
        _haptic(cat, "back")
        return
    latched = tuple(st["latched"])
    st["latched"].clear()
    st["flash"][keyname] = time.monotonic() + FLASH_S
    for mod in latched:
        st["flash"][mod] = time.monotonic() + FLASH_S
    try:
        kbd.tap(keyname, latched=latched, hold=0.03)
    except Exception as e:
        print(f"[dos_surface] key emit failed ({keyname}): {e}",
              file=sys.stderr, flush=True)
    _haptic(cat, "nav")


def _haptic(cat, name):
    if getattr(cat, "_haptic", None):
        try:
            cat._haptic.play(name)
        except Exception:
            pass


# Crash recovery: if a prior catalog died mid-DOS-game, the input_driver flip
# marker survives -- restore stock on import (harmless for a live RA process).
_restore_cfg()
