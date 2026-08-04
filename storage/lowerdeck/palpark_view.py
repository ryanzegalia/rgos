# SPDX-License-Identifier: GPL-2.0-or-later
# PAL PARK deck -- the card's every Pokemon, visible, and movable between saves.
#
# Bottom-screen SDL view following the SettingsView/AchievementsView contract
# (no shared base class by design; the small text/draw helpers are duplicated).
# Data comes from the on-demand bank service (palpark-cli serve on 127.0.0.1:8490,
# started via palparkctl when the deck opens; idle-stops itself like dlplay).
#
# Browse and the SEND flow are both live: pick a mon -> world map of save-towns -> the
# DARK customs declaration (structured decl, live knobs) -> hold-to-send -> POST
# /api/execute (save-sha 409 guard re-plans automatically). Entry point is _begin_send().

import ctypes
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request

import sdl2 as sdl
import theme as _theme
import theme_tokens as _tk
from layout import Rect
from scroll import Scroll1D

import palparkctl

BASE = "http://127.0.0.1:%d" % palparkctl.PORT
# Decl execute/plan HTTP ceiling: a legit bank op is <5s; 30s bounds a wedged one so the
# user is not stuck staring at a frozen send (server also 503s a busy gate). Was 120s.
_EXEC_TIMEOUT_S = 30

# The TOP screen (menu_splash.py, DSI-2) listens on the browse-feed port; we push the
# selected mon straight to it so the top half becomes "this mon, in full" (dual-screen).
SPLASH = ("127.0.0.1", 55356)
ART_DIR = "/storage/palpark/art"          # baked sprite bundle (icons/<kind>/<dex>.png)
REVEAL_MARK = "/storage/palpark/reveal-shown"   # absent = first-ever deck open -> census reveal

# vault_mon.format (pk1..pk7) -> origin system slug, so the top screen floods the right accent
_FMT_SYS = {"1": "gb", "2": "gbc", "3": "gba", "4": "nds", "5": "nds", "6": "3ds", "7": "3ds"}


def _fmt_sys(fmt):
    d = "".join(c for c in str(fmt or "") if c.isdigit())
    return _FMT_SYS.get(d[-1], "") if d else ""

# game_version (PKHeX display string) -> the system whose signature accent colors its card
_V_SYS = {
    "RD": "gb", "BU": "gb", "GN": "gb", "YW": "gb", "RB": "gb", "RBY": "gb",
    "GD": "gbc", "SI": "gbc", "SV": "gbc", "C": "gbc", "GS": "gbc", "GSC": "gbc",
    "R": "gba", "S": "gba", "E": "gba", "FR": "gba", "LG": "gba", "RS": "gba", "FRLG": "gba",
    "D": "nds", "P": "nds", "Pt": "nds", "HG": "nds", "SS": "nds", "DP": "nds",
    "B": "nds", "W": "nds", "B2": "nds", "W2": "nds", "BW": "nds", "B2W2": "nds",
    "X": "3ds", "Y": "3ds", "AS": "3ds", "OR": "3ds", "XY": "3ds", "ORAS": "3ds",
    "SN": "3ds", "MN": "3ds", "US": "3ds", "UM": "3ds", "SM": "3ds", "USUM": "3ds",
}


def _accent_for(version):
    return _tk.SYS_ACCENT.get(_V_SYS.get(version or "", ""), _tk.T["accent"])


def _color(rgb) -> sdl.Color:
    a = rgb[3] if len(rgb) == 4 else 255
    return sdl.Color(rgb[0], rgb[1], rgb[2], a)


class _BankPoller:
    """RAStatePoller-style background poller over the bank's REST API, plus one-shot
    fetches (a region's mons) and the first-run auto-census. SDL never touched here."""

    def __init__(self, interval=2.0):
        self.interval = interval
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._force = threading.Event()
        self._state = {}          # summary / regions / vault
        self._mons = {}           # region_id -> census rows
        self._error = "starting"
        self._censused = False
        self.censusing = False
        self._live = False

    def start(self):
        # restart-safe: a hidden deck stops the poller; reopening starts it again
        if self._live:
            self._force.set()
            return
        self._live = True
        self._stop.clear()
        threading.Thread(target=self._run, name="palpark-poll", daemon=True).start()

    def stop(self):
        self._live = False
        self._stop.set()
        self._force.set()

    def refresh(self):
        self._force.set()

    def get(self):
        with self._lock:
            return dict(self._state), self._error

    def mons(self, region_id):
        with self._lock:
            return self._mons.get(region_id)

    def fetch_mons(self, region_id):
        def work():
            rows = self._get_json("/api/regions/%d/mons" % region_id)
            if rows is not None:
                with self._lock:
                    self._mons[region_id] = rows
        threading.Thread(target=work, name="palpark-mons", daemon=True).start()

    def _get_json(self, path):
        try:
            with urllib.request.urlopen(BASE + path, timeout=4) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            return None

    def _post_json(self, path, body=None):
        try:
            data = json.dumps(body or {}).encode("utf-8")
            req = urllib.request.Request(BASE + path, data=data,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            return None

    def _run(self):
        while not self._stop.is_set():
            summary = self._get_json("/api/summary")
            if summary is None:
                with self._lock:
                    self._error = "down"
            else:
                # first contact with an empty index -> scan the card once, automatically
                if not summary.get("regions") and not self._censused:
                    self._censused = True
                    self.censusing = True
                    self._post_json("/api/census")      # service default roots
                    self.censusing = False
                    summary = self._get_json("/api/summary") or summary
                regions = self._get_json("/api/regions") or []
                vault = self._get_json("/api/vault") or []
                with self._lock:
                    self._state = {"summary": summary, "regions": regions, "vault": vault}
                    self._error = None
                    for rid in list(self._mons):
                        pass    # mons refresh on demand via fetch_mons
            self._force.wait(self.interval)
            self._force.clear()


class PalParkView:
    COLS = 6                      # flat grid, box/slot order -- the Storage System, one wall
    TEXT_CACHE_MAX = 256
    DETAIL_H = 86

    def __init__(self, renderer, cfg, font_provider, haptic=None, on_close=None):
        self.renderer = renderer
        self.cfg = cfg
        self._font = font_provider
        self._haptic = haptic
        self._on_close = on_close

        self.rect = Rect(0, 0, 0, 0)
        self._sc = Scroll1D()
        self._text_tex = {}

        self.mode = "saves"       # "saves" | "box" | "vault" | "map" | "decl"
        self.sel = 0
        self.cur_region = None    # region dict while in "box"
        self._press_xy = None
        self._poller = _BankPoller()
        self._started = False

        self._icon_tex = {}       # (species, shiny) -> (tex, w, h) | None ; grid box icons
        self._top_key = None      # last mon signature pushed to the top screen (dedupe)
        self._tab = "stats"       # top-screen summary pane: info|stats|moves|ribbons
        self._detail = {}         # detail-key -> rich mon detail (from the REST detail endpoint)
        self._detail_pending = set()
        self._journey = {}        # vault id -> ledger rows (the JOURNEY passport tab)
        self._records = {}        # vault id -> records shelf rows (one per era lived)
        self._journey_pending = set()
        self._th = _theme.Theme(renderer)   # the deck's shared card/pill/ring primitives
        self._box_i = 0                     # current box page while in "box" mode
        self._top_sent = 0.0                # last top-screen send (heartbeat pacing)
        self._pager_hits = []               # box-pager touch targets, refreshed per draw
        self._art_icon_tex = {}             # path -> (tex, w, h) | None ; ball/type icons

        # ---- M2 send flow: map -> declaration -> hold-to-send (design K.3 / D4) ----
        self._send_mon = None     # the mon being sent (row snapshot)
        self._send_from = None    # (mode, sel, box_i, region) to restore on finish/cancel
        self._send_sys_slug = ""  # origin accents, snapshotted at send time
        self._send_origin_txt = ""
        self._map_items = []      # destination tiles ({"kind": "vault"|"region"|"home", ...})
        self._dest = None         # chosen tile while in "decl"
        self._plan = None         # /api/plan response {plan_id, declaration, decl}
        self._plan_pending = False
        self._plan_err = None
        self._plan_seq = 0        # drops stale off-thread plan responses
        self._knobs = {"level_cap": None, "trade_evo": False, "adopt_ot": False}
        self._hold = 0.0          # hold-to-send fill progress 0..1
        self._holding = False     # finger is down on the send button
        self._hold_hit = None     # send-button rect (x, y, w, h), refreshed per draw
        self._decl_hits = []      # declaration touch targets (back + knobs), per draw
        self._send_hit = None     # SEND/RETURN pill in the detail strip, per draw
        self._reveal_hit = None   # OPEN THE VAULT pill on the first-run reveal, per draw
        self._exec_state = None   # None | "sending" | "sent" | "failed"
        self._exec_msg = ""
        self._exec_at = 0.0       # when "sent" landed (auto-close timer)
        self._sending_at = 0.0    # when "sending" began (STOP WAITING earns in)

        # ---- safety layer (locks / undo / backup; engine 2026-07-09) ----
        self._undo = None         # {"hint": {op,...}, "summary": ...} from the last execute
        self._lock_hits = []      # saves-row lock pills, refreshed per draw
        self._action_hits = []    # header action pills (UNDO / BACKUP), per draw
        self._flash = None        # (text, color, until) transient header line
        self._busy = False        # an undo/backup POST is in flight

        # ---- bulk send: marked box mons travel together (one map pick, one booth) ----
        self._marks = set()       # marked (box, slot) keys in the open region
        self._marks_region = None # region id the marks belong to
        self._mark_hit = None     # MARK/UNMARK pill in the detail strip, per draw
        self._bulk = []           # the party mid-send ([] = single-mon flow)
        self._bulk_plans = []     # [{mon, plan_id, decl, err}] -- one dry-run per traveler
        self._bulk_prog = (0, 0)  # (done, total) while the commit loop runs

        # withdraw: the booth's VISIT (loan) vs EMIGRATE (permanent) journey switch
        self._emigrate = False

        try:                                # top-screen tab taps arrive here (:55358)
            self._cmd_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._cmd_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._cmd_sock.bind(("127.0.0.1", 55358))
            self._cmd_sock.setblocking(False)
        except OSError:
            self._cmd_sock = None
        try:
            self._splash = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        except OSError:
            self._splash = None

        self.size_title = 18
        self.size_body = 14
        self.size_meta = 11

    # ---------- lifecycle ----------

    def configure(self, rect: Rect, font_size_label: int, font_size_date: int) -> None:
        self.rect = rect
        self.size_title = max(16, font_size_label)
        self.size_body = max(12, int(font_size_label * 0.8))
        self.size_meta = font_size_date

    def on_show(self):
        if not self._started:
            self._started = True
            threading.Thread(target=palparkctl.start, name="palpark-start", daemon=True).start()
        if not os.path.exists(REVEAL_MARK):
            self.mode = "reveal"  # first-ever open: the census reveal moment
            self.sel = 0
        self._poller.start()      # restart-safe: fresh thread after on_hide, refresh if live
        self._sync_top()

    def on_hide(self):
        """Deck dismissed (B/back): stop the top-screen feed and the poller so the
        serve's idle clock can wind down. on_show() restarts both."""
        self._poller.stop()
        self._emit_cleared()

    def teardown(self) -> None:
        self._poller.stop()
        self._emit_cleared()
        for tex, _, _ in self._text_tex.values():
            sdl.DestroyTexture(tex)
        for ent in self._icon_tex.values():
            if ent:
                sdl.DestroyTexture(ent[0])
        for ent in self._art_icon_tex.values():
            if ent:
                sdl.DestroyTexture(ent[0])
        self._icon_tex.clear()
        self._art_icon_tex.clear()
        self._text_tex.clear()
        if self._cmd_sock:
            try:
                self._cmd_sock.close()
            except OSError:
                pass

    # ---------- data ----------

    def _items(self):
        state, _err = self._poller.get()
        if self.mode == "saves":
            return state.get("regions") or []
        if self.mode == "vault":
            return state.get("vault") or []
        if self.mode == "map":
            return self._map_items
        if self.mode in ("decl", "reveal"):
            return []
        if self.cur_region is not None:
            return self._poller.mons(self.cur_region["id"]) or []
        return []

    # ---------- top-screen mirror (the selected mon, in full, on DSI-2) ----------

    def _selected_mon(self):
        items = self._page_items()
        if self.mode in ("box", "vault") and items and 0 <= self.sel < len(items):
            return items[self.sel]
        return None

    def _mon_sys(self, m):
        if self.mode == "box" and self.cur_region is not None:
            return _V_SYS.get(self.cur_region.get("game_version") or "", "")
        return _fmt_sys(m.get("format"))

    def _mon_origin(self, m):
        if self.mode == "box" and self.cur_region is not None:
            return self.cur_region.get("game_version") or ""
        # vault mons: the ACTIVE record's era, in on-screen language -- never pk-codes
        roman = self._gen_badge(m)
        if roman:
            return "GEN %s RECORD%s" % (roman, "*" if self._mon_hack(m) else "")
        return (m.get("format") or "").upper()

    def _mon_hack(self, m):
        """'' / 'modified' / 'hack'. Vault rows carry the latched hack_origin;
        box mons inherit their region's rom_status (their origin IS the region)."""
        if self.mode == "vault":
            v = (m.get("hack_origin") or "").strip().lower()
            return v if v in ("hack", "modified") else ""
        reg = self.cur_region or {}
        rs = (reg.get("rom_status") or "").strip().lower()
        return rs if rs in ("hack", "modified") else ""

    def _born_text(self, m, detail):
        """The BORN: fact. Hack/modified-born mons name their birth region; clean
        mons name the origin game from the detail read. '' = don't draw the chip."""
        if self._mon_hack(m):
            title = ""
            if self.mode == "vault":
                state, _err = self._poller.get()
                for reg in (state.get("regions") or []):
                    if reg.get("id") == m.get("home_region_id"):
                        title = reg.get("game_version") or ""
                        break
            else:
                reg = self.cur_region or {}
                title = reg.get("game_version") or ""
            title = re.sub(r"(?i)^pokemon\s+", "", title)
            title = re.sub(r"\s*\((hack|modified)\)\s*$", "", title, flags=re.I).strip()
            if title:
                return title.upper()[:18]
        og = (detail or {}).get("origin_game") or ""
        return og.upper()[:18] if og else ""

    def _send_top(self, payload):
        if not self._splash:
            return
        try:
            self._splash.sendto(json.dumps(payload).encode("utf-8"), SPLASH)
        except OSError:
            pass

    def _emit_cleared(self):
        if self._top_key == "CLEARED":
            return
        self._top_key = "CLEARED"
        self._send_top({"ev": "mon-cleared"})

    def _detail_key(self, m):
        if self.mode == "box" and self.cur_region is not None:
            return ("r", self.cur_region["id"], m.get("box"), m.get("slot"))
        if self.mode == "vault":
            return ("v", m.get("id"))
        return None

    def _detail_url(self, m):
        if self.mode == "box" and self.cur_region is not None:
            return "/api/regions/%s/mons/%s/%s/detail" % (
                self.cur_region["id"], m.get("box"), m.get("slot"))
        if self.mode == "vault":
            return "/api/vault/%s/detail" % m.get("id")
        return None

    def _ensure_detail(self, m):
        """Fetch the rich detail (stats/moves/ribbons/met) for a mon once, off-thread."""
        k = self._detail_key(m)
        if k is None or k in self._detail or k in self._detail_pending:
            return
        url = self._detail_url(m)
        if not url:
            return
        self._detail_pending.add(k)

        def work():
            try:
                with urllib.request.urlopen(BASE + url, timeout=6) as r:
                    d = json.loads(r.read().decode("utf-8"))
            except Exception:
                d = None
            if isinstance(d, dict) and "error" not in d:
                self._detail[k] = d
            self._detail_pending.discard(k)

        threading.Thread(target=work, name="palpark-detail", daemon=True).start()

    def _ensure_journey(self, m):
        """Fetch a vault mon's ledger history once, off-thread (the JOURNEY passport
        tab). Cleared after every successful op -- each crossing adds a stamp."""
        vid = m.get("id")
        if not vid or vid in self._journey or vid in self._journey_pending:
            return
        self._journey_pending.add(vid)

        def work():
            try:
                with urllib.request.urlopen(BASE + "/api/vault/%s" % vid, timeout=6) as r:
                    d = json.loads(r.read().decode("utf-8"))
            except Exception:
                d = None
            if isinstance(d, dict) and "error" not in d:
                self._journey[vid] = d.get("journey") or []
                self._records[vid] = d.get("records") or []   # the records shelf
            self._journey_pending.discard(vid)

        threading.Thread(target=work, name="palpark-journey", daemon=True).start()

    def _emit_idle(self):
        """Deck open, nothing selected -> the top shows the Park vista, not stale art."""
        state, _err = self._poller.get()
        s = state.get("summary") or {}
        key = ("IDLE", s.get("regions"), s.get("mons"), s.get("vault"), s.get("on_loan"))
        now = time.monotonic()
        if key == self._top_key and (now - self._top_sent) < 2.0:
            return
        self._top_key = key
        self._top_sent = now
        self._send_top({"ev": "palpark-idle", "summary": s})

    def _mini_mon(self):
        """Small identity payload of the mon mid-send (map/decl top-screen mirrors).
        Bulk parties badge the lead traveler with the party size."""
        m = self._send_mon or {}
        d = {"dex": m.get("species"), "shiny": bool(m.get("is_shiny")),
             "nickname": m.get("nickname"), "level": m.get("level"),
             "sys": self._send_sys_slug, "origin": self._send_origin_txt}
        if self._bulk:
            d["party"] = len(self._bulk)
        return d

    def _bulk_decl_mirror(self):
        """Condensed party manifest in the decl shape the splash already renders:
        cleared travelers ride as CARRIES, refused ones as HELD AT BORDER."""
        if not self._bulk_plans:
            return None
        ok = self._bulk_cleared()
        okset = set(id(p) for p in ok)
        return {"carries": [(p["mon"].get("nickname") or "?") for p in ok],
                "held_at_border": [(p["mon"].get("nickname") or "?")
                                   for p in self._bulk_plans if id(p) not in okset],
                "effects": [],
                "legal": not any(p["decl"].get("legal") is False for p in ok),
                "eligible": bool(ok)}

    def _emit_send(self):
        """Heartbeat the send flow to the top screen (same 2s lockstep contract)."""
        now = time.monotonic()
        if self.mode == "map":
            items = self._map_items
            focus = self._dest_desc(items[self.sel]) \
                if items and 0 <= self.sel < len(items) else None
            key = ("MAP", self.sel, len(items))
            payload = {"ev": "palpark-map", "mon": self._mini_mon(), "dest": focus}
        else:
            phase = self._decl_phase()
            if self._bulk:
                decl = self._bulk_decl_mirror()
                key = ("DECL", len(self._bulk_plans), self._bulk_prog, phase)
            else:
                decl = (self._plan or {}).get("decl")
                key = ("DECL", (self._plan or {}).get("plan_id"), phase)
            payload = {"ev": "palpark-decl", "mon": self._mini_mon(),
                       "dest": self._dest_desc(self._dest),
                       "decl": decl, "phase": phase,
                       "summary": (self._exec_msg if phase in ("sent", "failed") else "")
                                  or self._plan_err or ""}
        if key == self._top_key and (now - self._top_sent) < 2.0:
            return
        self._top_key = key
        self._top_sent = now
        self._send_top(payload)

    def _sync_top(self):
        """Push the current selection to the top screen. Deduped, but re-sent every ~2s
        as a heartbeat: the splash treats silence as "deck gone" and self-heals to
        browse, and a restarted splash re-pairs from the next beat."""
        if self.mode in ("map", "decl"):
            self._emit_send()
            return
        m = self._selected_mon()
        if m is None:
            self._emit_idle()
            return
        self._ensure_detail(m)
        detail = self._detail.get(self._detail_key(m))
        journey = None
        if self.mode == "vault":
            self._ensure_journey(m)
            journey = self._journey.get(m.get("id"))
        key = (m.get("species"), bool(m.get("is_shiny")), m.get("nickname"), m.get("level"),
               m.get("state"), self.mode, self._tab, detail is not None,
               len(journey) if journey is not None else -1)
        now = time.monotonic()
        if key == self._top_key and (now - self._top_sent) < 2.0:
            return
        self._top_key = key
        self._top_sent = now
        self._send_top({
            "ev": "mon-selected",
            "dex": m.get("species"),
            "shiny": bool(m.get("is_shiny")),
            "nickname": m.get("nickname"),
            "level": m.get("level"),
            "ot": m.get("ot"),
            "sys": self._mon_sys(m),
            "origin": self._mon_origin(m),
            "state": m.get("state") or "",
            "on_loan_to": m.get("on_loan_to"),
            "tab": self._tab,
            "detail": detail,
            # the two-line truth: the FACT (born where, marked?) + the ANSWER
            # (a fresh vanilla-inspection verdict riding the detail fetch)
            "born": self._born_text(m, detail),
            "hack": self._mon_hack(m),
            "travel": (detail or {}).get("travel"),
            "format": m.get("format"),   # raw pk-format; splash marks CURRENT on the shelf

            # vault mons only: records shelf (one entry per era ever lived)
            "records": self._records.get(m.get("id")) if self.mode == "vault" else None,
            # vault mons only: ledger history for the JOURNEY passport tab
            # (last 40 stamps bounds the UDP datagram; None = still fetching)
            "journey": journey[-40:] if journey is not None else None,
        })

    # ---------- input: touch ----------

    @property
    def scroll_y(self) -> float:
        return self._sc.offset

    def handle_press(self, x, y) -> bool:
        if not self.rect.contains(x, y):
            return False
        self._press_xy = (x, y)
        if self.mode == "decl":
            # press-and-hold the send button: the fill commits, release cancels
            hit = self._hold_hit
            if hit and self._decl_phase() == "ready":
                hx, hy, hw, hh = hit
                if hx - 10 <= x <= hx + hw + 10 and hy - 10 <= y <= hy + hh + 10:
                    self._holding = True
                    if self._haptic:
                        self._haptic.play("nav")
            return True
        if y > self.rect.y + self._header_h():
            self._sc.press(y)
        return True

    def handle_motion(self, x, y) -> bool:
        if self._holding and self._hold_hit:
            hx, hy, hw, hh = self._hold_hit
            if not (hx - 24 <= x <= hx + hw + 24 and hy - 24 <= y <= hy + hh + 24):
                self._holding = False          # finger wandered off: cancel the hold
            return True
        if self._sc.dragging:
            self._sc.drag(y)
            return True
        return False

    def handle_release(self, x, y):
        if self._holding:
            # early release cancels -- the commit only fires from tick() at full fill
            self._holding = False
            self._press_xy = None
            return True, False
        was_tap = self._sc.release() if self._sc.dragging else True
        if was_tap and self._press_xy:
            self._tap(*self._press_xy)
        self._press_xy = None
        return True, was_tap

    def cancel_drag(self) -> None:
        self._sc.cancel()

    def _tap(self, x, y):
        if self.mode == "reveal":                     # one affordance: OPEN THE VAULT
            if self._reveal_hit:
                rx, ry, rw, rh = self._reveal_hit
                if rx - 8 <= x <= rx + rw + 8 and ry - 8 <= y <= ry + rh + 8:
                    self._reveal_done()
            return
        if self.mode == "decl":                       # the booth draws its own chrome
            for kind, r in self._decl_hits:
                rx, ry, rw, rh = r
                if rx - 6 <= x <= rx + rw + 6 and ry - 6 <= y <= ry + rh + 6:
                    if kind == "back":
                        self._decl_back()
                    elif kind == "stopwait":
                        self._stop_waiting()
                    elif kind == "journey_check":
                        self._check_journey()
                    elif kind == "dismiss":
                        self._dismiss_timeout()
                    else:
                        self._knob_tap(kind)
                    return
            return
        hh = self._header_h()
        if y < self.rect.y + 66:                      # header: actions + tabs + back
            for kind, (rx, ry, rw, rh) in self._action_hits:
                if rx - 6 <= x <= rx + rw + 6 and ry - 6 <= y <= ry + rh + 6:
                    if kind == "undo":
                        self._do_undo()
                    else:
                        self._do_backup()
                    return
            for name, r in self._tab_rects():
                rx, ry, rw, rh = r
                if rx - 6 <= x <= rx + rw + 6 and ry - 6 <= y <= ry + rh + 6:
                    self._set_mode(name)
                    return
            back_w = 220 if self.mode == "map" else 90    # map title IS the back control
            if x < self.rect.x + back_w and self._on_close:
                self._back_or_close()
            return
        if y < self.rect.y + hh:                      # box pager strip
            for kind, r in self._pager_hits:
                rx, ry, rw, rh = r
                if rx - 8 <= x <= rx + rw + 8 and ry - 8 <= y <= ry + rh + 8:
                    self._page_box(-1 if kind == "prev" else 1)
                    return
            return
        if self.mode == "saves":
            for rid, (rx, ry, rw, rh) in self._lock_hits:
                if rx - 6 <= x <= rx + rw + 6 and ry - 6 <= y <= ry + rh + 6:
                    for reg in self._items():
                        if reg.get("id") == rid:
                            self._toggle_lock(reg)
                            return
                    return
        idx = self._hit_index(x, y)
        if idx >= 0:
            self.sel = idx
            if self.mode == "saves":
                self._open_region(idx)
            elif self.mode == "map":
                self._enter_decl(self._page_items()[idx])
                return
            if self._haptic:
                self._haptic.play("select")
            return
        if self._mark_hit and self.mode == "box":
            rx, ry, rw, rh = self._mark_hit
            if rx - 5 <= x <= rx + rw + 5 and ry - 8 <= y <= ry + rh + 8:
                self._toggle_mark()
                return
        if self._send_hit and self.mode in ("box", "vault"):
            rx, ry, rw, rh = self._send_hit
            if rx - 5 <= x <= rx + rw + 5 and ry - 8 <= y <= ry + rh + 8:
                self._tap_send()

    def _tap_send(self):
        """SEND pill / A: with marks set, the whole party travels; else the selection."""
        bulk = self._marked_mons()
        if bulk:
            self._begin_send(bulk[0], bulk=bulk)
            return
        m = self._selected_mon()
        if m is not None:
            self._begin_send(m)

    # ---------- input: buttons (BTN_* codes from catalog's reader) ----------

    def handle_button(self, code) -> None:
        BTN_A, BTN_B = 0x131, 0x130
        BTN_X, BTN_Y = 0x133, 0x134
        BTN_L1, BTN_R1 = 0x136, 0x137
        UP, DOWN, LEFT, RIGHT = 0x220, 0x221, 0x222, 0x223

        items = self._page_items()
        n = len(items)
        if self.mode == "decl":               # the booth: B backs out, everything else waits
            ph = self._decl_phase()
            if ph == "timeout":
                if code == BTN_A:
                    self._check_journey()
                elif code == BTN_B:
                    self._dismiss_timeout()
            elif ph == "sending":
                if code == BTN_B and self._sending_at and \
                        time.monotonic() - self._sending_at > self.STOPWAIT_S:
                    self._stop_waiting()
            elif code == BTN_B:
                self._decl_back()
            return
        if self.mode == "reveal":             # A opens the vault, B closes the deck
            if code == BTN_A:
                self._reveal_done()
            elif code == BTN_B and self._on_close:
                self._on_close()
            return
        if code == BTN_X and self.mode in ("saves", "box", "vault"):
            self._set_mode("vault" if self.mode == "saves" else "saves")
            return
        if code == BTN_Y and self.mode == "box" and n:
            self._toggle_mark()               # mark the focused mon for a bulk send
            return
        if code in (BTN_L1, BTN_R1) and self.mode in ("box", "vault"):
            self._cycle_tab(-1 if code == BTN_L1 else 1)
            return
        if code == BTN_A and n:
            if self.mode == "saves":
                self._open_region(self.sel)
                return
            if self.mode == "map":
                self._enter_decl(items[self.sel])
                return
            self._tap_send()
            return
        if code == BTN_B:
            self._back_or_close()
            return

        if code == UP and n:
            self.sel = self._row_jump(-1)
        elif code == DOWN and n:
            self.sel = self._row_jump(1)
        elif code == LEFT and n:
            if self.mode == "saves":
                return
            if self.sel == 0 and self.mode == "box":
                if self._page_box(-1, select_last=True):
                    return
            self.sel = max(0, self.sel - 1)
        elif code == RIGHT and n:
            if self.mode == "saves":
                return
            if self.sel >= n - 1 and self.mode == "box":
                if self._page_box(1):
                    return
            self.sel = min(n - 1, self.sel + 1)
        else:
            return
        self._ensure_visible()
        if self._haptic:
            self._haptic.play("nav")

    def _row_jump(self, d):
        """UP/DOWN in the slot grid: nearest occupied slot in the adjacent row(s);
        list modes just step by one (saves) or by row width (vault)."""
        items = self._page_items()
        if self.mode == "saves":
            return max(0, min(len(items) - 1, self.sel + d))
        if self.mode == "map":
            return max(0, min(len(items) - 1, self.sel + d * 2))
        if self.mode == "vault":
            return max(0, min(len(items) - 1, self.sel + d * self.COLS))
        cur = items[self.sel].get("slot", 0) or 0
        col, row = cur % self.COLS, cur // self.COLS
        best = None
        for i, m in enumerate(items):
            s = m.get("slot", 0) or 0
            r = s // self.COLS
            if (d < 0 and r >= row) or (d > 0 and r <= row):
                continue
            key = (abs(r - row), abs(s % self.COLS - col))
            if best is None or key < best[0]:
                best = (key, i)
        return best[1] if best else self.sel

    def _reveal_done(self):
        """OPEN THE VAULT: stamp the marker (the reveal is a once-ever moment) and
        drop into the vault the line just promised."""
        try:
            os.makedirs(os.path.dirname(REVEAL_MARK), exist_ok=True)
            with open(REVEAL_MARK, "w") as f:
                f.write(time.strftime("%Y-%m-%dT%H:%M:%S"))
        except OSError:
            pass
        self.mode = "vault"
        self.sel = 0
        self._sc.reset()
        self._top_key = None
        if self._haptic:
            self._haptic.play("select")

    def _set_mode(self, mode):
        if mode == self.mode:
            return
        self.mode = mode
        if mode != "vault" and self._tab == "journey":
            self._tab = "stats"       # the passport tab only exists for vault mons
        self.sel = 0
        self.cur_region = None
        self._box_i = 0
        self._sc.reset()
        if self._haptic:
            self._haptic.play("nav_sys")

    def _open_region(self, idx):
        items = self._items()
        if not (0 <= idx < len(items)):
            return
        self.cur_region = items[idx]
        self._poller.fetch_mons(self.cur_region["id"])
        self.mode = "box"
        self.sel = 0
        self._box_i = 0
        self._sc.reset()

    # ---------- safety layer: lock toggle / undo / backup ----------

    def _set_flash(self, text, color=None, secs=4.0):
        self._flash = (text, color or _tk.T["ink1"], time.monotonic() + secs)

    def _toggle_lock(self, reg):
        """Per-save write protection (engine births real saves locked)."""
        rid = reg.get("id")
        want = not bool(reg.get("writable"))
        if self._busy or rid is None:
            return
        self._busy = True
        if self._haptic:
            self._haptic.play("nav_sys")

        def work():
            ok, resp = self._api_post("/api/regions/%s/writable" % rid, {"on": want})
            if ok:
                self._set_flash("bank ops ALLOWED for this save" if want
                                else "save locked - bank ops refused",
                                _tk.T["gold0"] if want else _tk.T["ink1"])
            else:
                self._set_flash(str(resp)[:70], _tk.T["danger"])
            self._poller.refresh()
            self._busy = False

        threading.Thread(target=work, name="palpark-lock", daemon=True).start()

    def _do_undo(self):
        """The Undo ribbon: the last op's INVERSE runs through the same plan/execute
        pipeline (deposit<->withdraw, loan<->return) -- ledger-true, never a raw
        file restore."""
        u = self._undo
        if not u or self._busy:
            return
        self._busy = True

        def work():
            ok, plan = self._api_post("/api/plan", dict(u["hint"]))
            if not ok:
                self._set_flash("undo blocked: %s" % str(plan)[:60], _tk.T["danger"])
                self._busy = False
                return
            ok2, resp = self._api_post("/api/execute", {"plan_id": plan.get("plan_id")})
            if ok2:
                self._undo = None
                self._set_flash("undone - %s" % (resp.get("summary") or "")[:64], _tk.T["gold0"])
                self._poller.refresh()
                self._journey.clear(); self._records.clear()     # rollback stamps the passport too
                if self.mode == "box" and self.cur_region is not None:
                    self._poller.fetch_mons(self.cur_region["id"])
            else:
                self._set_flash("undo failed: %s" % str(resp)[:60], _tk.T["danger"])
            self._busy = False

        threading.Thread(target=work, name="palpark-undo", daemon=True).start()

    def _do_backup(self):
        if self._busy:
            return
        self._busy = True
        self._set_flash("backing up the vault...", _tk.T["ink1"], secs=30)

        def work():
            ok, resp = self._api_post("/api/backup", {})
            if ok:
                path = resp.get("path") or "?"
                kb = int((resp.get("bytes") or 0) / 1024)
                where = "USB" if path.startswith("/media/") else "card"
                self._set_flash("backed up (%d KB, %s) - %s" % (kb, where, path.rsplit("/", 1)[-1]),
                                _tk.T["gold0"], secs=6)
            else:
                self._set_flash("backup failed: %s" % str(resp)[:60], _tk.T["danger"])
            self._poller.refresh()
            self._busy = False

        threading.Thread(target=work, name="palpark-backup", daemon=True).start()

    def _backup_stale(self, summary):
        """Amber-dot rule: mons are banked and the newest write postdates the newest backup."""
        if not summary.get("vault"):
            return False
        lb, lw = summary.get("last_backup_utc"), summary.get("last_write_utc")
        return lb is None or (lw is not None and str(lb) < str(lw))

    # ---------- bulk send: marks (Y / MARK pill toggles; the party travels together) ----------

    @staticmethod
    def _mark_key(m):
        return (m.get("box"), m.get("slot"))

    def _marks_live(self):
        """The marks belong to exactly one open region; anywhere else they're inert."""
        return (self.mode == "box" and self.cur_region is not None
                and self._marks and self._marks_region == self.cur_region.get("id"))

    def _marked_mons(self):
        if not self._marks_live():
            return []
        items = self._poller.mons(self.cur_region["id"]) or []
        return [m for m in items if self._mark_key(m) in self._marks]

    def _clear_marks(self):
        self._marks.clear()
        self._marks_region = None

    def _toggle_mark(self, m=None):
        """Mark/unmark a box mon for bulk send. Party mons can't leave a save (engine
        rule) -- refuse the mark up front with the same sentence the booth would use."""
        if self.mode != "box" or self.cur_region is None:
            return
        m = m or self._selected_mon()
        if m is None:
            return
        box = m.get("box")
        if isinstance(box, int) and box < 0:
            self._set_flash("party mons can't be sent - box the mon in-game first",
                            _tk.T["warn"])
            return
        rid = self.cur_region.get("id")
        if self._marks_region != rid:
            self._marks.clear()
            self._marks_region = rid
        k = self._mark_key(m)
        if k in self._marks:
            self._marks.discard(k)
        else:
            self._marks.add(k)
        if self._haptic:
            self._haptic.play("nav")

    # ---------- M2 send flow: map -> declaration -> hold-to-send ----------

    def _begin_send(self, m, bulk=None):
        """Front door of the send flow (SEND pill / A on a mon). Vault mons on loan
        skip the map -- their only journey is home (op 'return'). With marks set,
        `bulk` carries the whole party; the map is picked once for all of them."""
        self._bulk = [dict(b) for b in (bulk or [])]
        self._bulk_plans = []
        self._bulk_prog = (0, 0)
        self._send_mon = dict(m)
        self._send_from = (self.mode, self.sel, self._box_i, self.cur_region)
        self._send_sys_slug = self._mon_sys(m)
        self._send_origin_txt = self._mon_origin(m)
        if self._haptic:
            self._haptic.play("select")
        if self.mode == "vault" and (m.get("state") or "") == "ON_LOAN":
            self._enter_decl({"kind": "home"})
            return
        self._build_map_items()
        self.mode = "map"
        self.sel = 0
        self._sc.reset()

    def _build_map_items(self):
        """The world map's town tiles: THE VAULT (box sources only) + every other save.
        'visiting' = how many of your vault mons are on loan into that save right now."""
        state, _ = self._poller.get()
        visiting = {}
        for v in (state.get("vault") or []):
            to = v.get("on_loan_to")
            if to:
                visiting[to] = visiting.get(to, 0) + 1
        items = []
        src_mode = self._send_from[0] if self._send_from else self.mode
        src_region = self._send_from[3] if self._send_from else None
        if src_mode == "box":
            items.append({"kind": "vault"})
        for r in (state.get("regions") or []):
            if src_region is not None and r.get("id") == src_region.get("id"):
                continue
            items.append({"kind": "region", "region": r,
                          "visiting": visiting.get(r.get("game_version"), 0)})
        self._map_items = items

    def _send_op(self):
        if not self._send_from:
            return ""
        if self._send_from[0] == "vault":
            if (self._dest or {}).get("kind") == "home":
                return "return"
            return "withdraw" if self._emigrate else "loan"
        return "deposit" if (self._dest or {}).get("kind") == "vault" else "transfer"

    def _plan_args(self, m=None):
        """Wire args for /api/plan, straight off Serve.cs's RunOp contract.
        `m` overrides the traveler (the bulk loop plans each mon in turn)."""
        m = m if m is not None else (self._send_mon or {})
        src_region = self._send_from[3] if self._send_from else None
        op = self._send_op()
        if op == "return":
            return op, {"lease": m.get("active_lease")}
        if op == "withdraw":
            return op, {"vault_id": m.get("id"), "region": (self._dest or {})["region"]["id"]}
        if op == "loan":
            args = {"vault_id": m.get("id"), "region": (self._dest or {})["region"]["id"]}
            if self._knobs["level_cap"]:
                args["level_cap"] = self._knobs["level_cap"]
            if self._knobs["trade_evo"]:
                args["trade_evo"] = True
            if self._knobs["adopt_ot"]:
                args["adopt_ot"] = True
            return op, args
        if op == "deposit":
            return op, {"region": src_region["id"], "box": m.get("box"), "slot": m.get("slot")}
        return op, {"src_region": src_region["id"], "box": m.get("box"),
                    "slot": m.get("slot"), "dst_region": (self._dest or {})["region"]["id"]}

    def _dest_desc(self, dest):
        """Presentation shape of a destination tile (bottom tiles + top-screen postcard)."""
        if dest is None:
            return None
        if dest.get("kind") == "vault":
            return {"label": "THE VAULT", "sys": "", "vault": True}
        if dest.get("kind") == "home":
            return {"label": "HOME", "sys": "", "vault": True}
        r = dest.get("region") or {}
        return {"label": r.get("game_version") or "?",
                "sys": _V_SYS.get(r.get("game_version") or "", ""),
                "ot": r.get("ot") or "", "mons": r.get("mons"),
                "visiting": dest.get("visiting") or 0,
                "sandbox": bool(r.get("sandbox")),
                "rom_status": r.get("rom_status") or ""}

    def _enter_decl(self, dest):
        self._dest = dest
        self.mode = "decl"
        self._knobs = {"level_cap": None, "trade_evo": False, "adopt_ot": False}
        self._emigrate = False
        self._bulk_plans = []
        self._hold = 0.0
        self._holding = False
        self._exec_state = None
        self._exec_msg = ""
        self._sc.reset()
        if self._haptic:
            self._haptic.play("select")
        self._replan()

    def _api_post(self, path, body):
        """POST that surfaces the engine's error text (409 save-drift, 404 stale plan)."""
        data = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(BASE + path, data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=_EXEC_TIMEOUT_S) as r:
                return True, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode("utf-8")).get("error") or str(e)
            except Exception:
                err = str(e)
            return False, err
        except Exception as e:
            return False, str(e)

    def _replan(self):
        """POST /api/plan off-thread. The dry-run IS the declaration; knobs re-enter here.
        Bulk parties get one dry-run per traveler -- every mon is inspected."""
        self._plan = None
        self._plan_err = None
        self._plan_pending = True
        self._hold = 0.0
        self._plan_seq += 1
        seq = self._plan_seq
        if self._bulk:
            party = [(m, self._plan_args(m)) for m in self._bulk]

            def work_bulk():
                out = []
                for m, (op, args) in party:
                    body = dict(args)
                    body["op"] = op
                    ok, resp = self._api_post("/api/plan", body)
                    if seq != self._plan_seq:
                        return
                    if ok:
                        out.append({"mon": m, "plan_id": resp.get("plan_id"),
                                    "decl": resp.get("decl") or {}, "err": None})
                    else:
                        out.append({"mon": m, "plan_id": None, "decl": {},
                                    "err": str(resp)[:80]})
                self._bulk_plans = out
                self._plan_pending = False

            threading.Thread(target=work_bulk, name="palpark-plan", daemon=True).start()
            return
        op, args = self._plan_args()
        body = dict(args)
        body["op"] = op

        def work():
            ok, resp = self._api_post("/api/plan", body)
            if seq != self._plan_seq:
                return
            if ok:
                self._plan = resp
            else:
                self._plan_err = str(resp)[:120]
            self._plan_pending = False

        threading.Thread(target=work, name="palpark-plan", daemon=True).start()

    def _bulk_cleared(self):
        """Travelers whose papers came back stamped: a plan exists and it's eligible."""
        return [p for p in self._bulk_plans
                if p["plan_id"] and (p["decl"].get("eligible", True))]

    def _decl_phase(self):
        if self._exec_state:                       # "sending" | "sent" | "failed"
            return self._exec_state
        if self._bulk:
            if self._plan_pending or not self._bulk_plans:
                return "plan"
            return "ready" if self._bulk_cleared() else "blocked"
        if self._plan_err:
            return "failed"
        if self._plan_pending or self._plan is None:
            return "plan"
        d = self._plan.get("decl") or {}
        return "ready" if d.get("eligible", True) else "blocked"

    def _execute_bulk(self):
        """The committed party send: execute each cleared traveler in turn with live
        progress. A drifted save re-plans that one traveler once; a refusal doesn't
        stop the rest. Bulk clears the UNDO pill -- one inverse can't undo N ops."""
        if self._exec_state == "sending":
            return
        todo = self._bulk_cleared()
        if not todo:
            return
        self._exec_state = "sending"
        self._bulk_prog = (0, len(todo))
        seq = self._plan_seq
        if self._haptic:
            self._haptic.play("select")

        def work():
            sent, failed = 0, 0
            for i, p in enumerate(todo):
                if seq != self._plan_seq:
                    return
                ok, resp = self._api_post("/api/execute", {"plan_id": p["plan_id"]})
                if not ok:
                    msg = str(resp or "")
                    if "changed since preview" in msg or "expired" in msg \
                            or "unknown or already" in msg:
                        # earlier travelers changed the save under this plan -- re-check
                        # this one's papers once and send it on the fresh stamp
                        op, args = self._plan_args(p["mon"])
                        body = dict(args)
                        body["op"] = op
                        ok2, plan2 = self._api_post("/api/plan", body)
                        if ok2 and (plan2.get("decl") or {}).get("eligible", True):
                            ok, resp = self._api_post(
                                "/api/execute", {"plan_id": plan2.get("plan_id")})
                        elif ok2:                # fresh papers say no: report THAT reason
                            d2 = plan2.get("decl") or {}
                            resp = d2.get("block") or (d2.get("report") or [""])[0] \
                                or "refused on re-check"
                        else:
                            resp = plan2
                if ok:
                    sent += 1
                else:
                    failed += 1
                    p["err"] = str(resp)[:80]
                self._bulk_prog = (i + 1, len(todo))
            if seq != self._plan_seq:
                return
            self._undo = None
            self._exec_msg = "%d sent" % sent + (" - %d refused" % failed if failed else "")
            self._exec_state = "sent" if sent else "failed"
            self._exec_at = time.monotonic()
            self._poller.refresh()
            self._journey.clear(); self._records.clear()     # every op stamps the passport -- refetch
            for reg in (self._send_from[3] if self._send_from else None,
                        (self._dest or {}).get("region")):
                if reg:
                    self._poller.fetch_mons(reg["id"])
            if sent:
                self._clear_marks()

        threading.Thread(target=work, name="palpark-exec", daemon=True).start()

    def _execute(self):
        """The committed send. 409 (save drifted / plan expired) re-plans automatically --
        the booth re-checks the papers instead of erroring out."""
        if self._bulk:
            self._execute_bulk()
            return
        if not self._plan or self._exec_state == "sending":
            return
        pid = self._plan.get("plan_id")
        self._exec_state = "sending"
        self._sending_at = time.monotonic()
        seq = self._plan_seq
        if self._haptic:
            self._haptic.play("select")

        def work():
            ok, resp = self._api_post("/api/execute", {"plan_id": pid})
            if seq != self._plan_seq:
                return
            if ok:
                self._exec_state = "sent"
                self._exec_msg = (resp or {}).get("summary") or "sent"
                self._exec_at = time.monotonic()
                # every execute REPLACES the undo state: ops without an inverse hint
                # (return/withdraw/transfer) clear it, so the pill can never offer the
                # inverse of an op that is no longer the last thing that happened
                u = (resp or {}).get("undo")
                self._undo = {"hint": u, "summary": self._exec_msg} if u else None
                self._poller.refresh()
                self._journey.clear(); self._records.clear()     # every op stamps the passport -- refetch
                for reg in (self._send_from[3] if self._send_from else None,
                            (self._dest or {}).get("region")):
                    if reg:
                        self._poller.fetch_mons(reg["id"])
                return
            msg = str(resp or "")
            self._exec_state = None
            self._hold = 0.0
            if "changed since preview" in msg or "expired" in msg or "unknown or already" in msg:
                self._exec_msg = "Save changed - papers re-checked. Hold again."
                self._replan()
            elif "timed out" in msg.lower() or "timeout" in msg.lower():
                # the client gave up, but the write may have landed -- never say "failed"
                self._exec_state = "timeout"
                self._exec_msg = "The move may already be done - open JOURNEY to check before trying again."
                self._exec_at = time.monotonic()
            else:
                self._exec_msg = msg[:90] or "send failed"
                self._exec_state = "failed"

        threading.Thread(target=work, name="palpark-exec", daemon=True).start()

    def _leave_after_send(self, mode=None, tab=None, flash=None):
        """Bail out of a committed send without lying about it: neutralize the in-flight
        execute (seq bump), refresh from the engine, and land back in browse. The op stays
        crash-safe via the ledger, so whatever it did -- or did not -- is already true."""
        self._plan_seq += 1
        self._exec_state = None
        self._exec_msg = ""
        self._hold = 0.0
        self._poller.refresh()
        self._end_send()
        if mode:
            self._set_mode(mode)
        if tab:
            self._tab = tab
        if flash:
            self._set_flash(flash, _tk.T["gold1"])
        if self._haptic:
            self._haptic.play("back")

    def _stop_waiting(self):
        self._leave_after_send(flash="Still finishing in the background - check the JOURNEY.")

    def _check_journey(self):
        self._leave_after_send(mode="vault", tab="journey",
                               flash="Opened the JOURNEY - the last stamp is the truth.")

    def _dismiss_timeout(self):
        self._leave_after_send()

    def _end_send(self):
        """Finish or cancel the flow: restore the browse context we left from."""
        src = self._send_from
        self._send_mon = None
        self._send_from = None
        self._dest = None
        self._map_items = []
        self._plan = None
        self._plan_pending = False
        self._plan_err = None
        self._plan_seq += 1
        self._hold = 0.0
        self._holding = False
        self._exec_state = None
        self._exec_msg = ""
        self._bulk = []
        self._bulk_plans = []
        self._bulk_prog = (0, 0)
        self._emigrate = False
        self._sc.reset()
        if src:
            mode, sel, box_i, region = src
            self.mode = mode
            self.cur_region = region
            self._box_i = box_i
            self.sel = sel
            if mode == "box" and region is not None:
                self._poller.fetch_mons(region["id"])
        else:
            self.mode = "vault"
        self._top_key = None      # force a fresh top-screen sync

    def _decl_back(self):
        if self._exec_state == "sending":
            return
        if self._exec_state == "sent" or (self._dest or {}).get("kind") == "home":
            self._end_send()
            return
        self.mode = "map"
        self._dest = None
        self._plan = None
        self._plan_pending = False
        self._plan_err = None
        self._plan_seq += 1
        self._hold = 0.0
        self._exec_state = None
        self._exec_msg = ""
        if self._haptic:
            self._haptic.play("back")

    def _knob_tap(self, kind):
        """Declaration knobs (loan terms). Every change re-plans live -- the manifest
        and the stamp answer the knob, never local guesswork."""
        if kind in ("visit", "emigrate"):
            # the journey switch: VISIT projects a loan copy (canon stays banked);
            # EMIGRATE is the permanent withdraw -- no lease, no homecoming
            want = kind == "emigrate"
            if want == self._emigrate:
                return
            self._emigrate = want
            self._knobs = {"level_cap": None, "trade_evo": False, "adopt_ot": False}
            if self._haptic:
                self._haptic.play("nav_sys")
            self._replan()
            return
        k = self._knobs
        if kind == "cap-":
            if k["level_cap"] is None:
                return
            k["level_cap"] = None if k["level_cap"] <= 5 else k["level_cap"] - 5
        elif kind == "cap+":
            if k["level_cap"] is None:
                lv = self._send_mon.get("level") if self._send_mon else None
                k["level_cap"] = min(100, max(5, ((int(lv or 50) + 4) // 5) * 5))
            else:
                k["level_cap"] = min(100, k["level_cap"] + 5)
        elif kind == "evo":
            k["trade_evo"] = not k["trade_evo"]
        elif kind == "ot":
            k["adopt_ot"] = not k["adopt_ot"]
        else:
            return
        if self._haptic:
            self._haptic.play("nav")
        self._replan()

    def _back_or_close(self):
        if self.mode == "decl":
            self._decl_back()
            return
        if self.mode == "map":
            self._end_send()
            if self._haptic:
                self._haptic.play("back")
            return
        if self.mode == "box":
            self.mode = "saves"
            self.cur_region = None
            self.sel = 0
            self._box_i = 0
            self._sc.reset()
            if self._haptic:
                self._haptic.play("back")
        elif self._on_close:
            self._on_close()

    # ---------- per-frame ----------

    def _cycle_tab(self, d):
        tabs = ("info", "stats", "moves", "ribbons") \
            + (("journey",) if self.mode == "vault" else ())
        if self._tab not in tabs:
            self._tab = "stats"
        self._tab = tabs[(tabs.index(self._tab) + d) % len(tabs)]
        if self._haptic:
            self._haptic.play("nav")

    def _drain_cmds(self):
        """Top-screen tab taps arrive on our own UDP port (:55358) -- adopt them so
        both screens keep one notion of the active tab."""
        if not self._cmd_sock:
            return
        while True:
            try:
                data, _ = self._cmd_sock.recvfrom(2048)
            except (BlockingIOError, OSError):
                break
            try:
                msg = json.loads(data.decode("utf-8", "replace"))
            except ValueError:
                continue
            if msg.get("ev") == "palpark-tab" and msg.get("tab") in ("info", "stats", "moves", "ribbons", "journey"):
                self._tab = msg["tab"]
                if self._haptic:
                    self._haptic.play("nav")

    def tick(self, dt: float) -> None:
        self._sc.set_max(self._max_scroll())
        self._sc.tick(dt)
        self._drain_cmds()
        if self.mode == "decl":
            if self._holding and self._exec_state is None and self._decl_phase() == "ready":
                self._hold = min(1.0, self._hold + dt / self.HOLD_S)
                if self._hold >= 1.0:
                    self._holding = False        # full fill: the deliberate commit
                    self._execute()
            elif self._exec_state is None and 0.0 < self._hold < 1.0:
                self._hold = max(0.0, self._hold - dt * 3.0)   # drain the fill back
            if self._exec_state == "sent" and time.monotonic() - self._exec_at > 2.6:
                self._end_send()
        self._sync_top()      # mirror the selection to the top screen (deduped + heartbeat)

    # ---------- layout ----------

    PAGER_H = 32

    def _header_h(self):
        if self.mode == "decl":
            return 0                                    # the booth draws its own chrome
        return 66 + (self.PAGER_H if self.mode == "box" else 0)

    def _boxes(self):
        """Distinct box numbers of the open region, PARTY (-1) first."""
        mons = self._poller.mons(self.cur_region["id"]) if self.cur_region is not None else None
        return sorted({m.get("box", 0) for m in (mons or [])})

    def _page_items(self):
        """The rows the grid operates on: one box page in box mode, everything else verbatim."""
        items = self._items()
        if self.mode != "box":
            return items
        boxes = self._boxes()
        if not boxes:
            return []
        self._box_i = max(0, min(self._box_i, len(boxes) - 1))
        b = boxes[self._box_i]
        return [m for m in items if m.get("box", 0) == b]

    def _page_box(self, d, select_last=False):
        boxes = self._boxes()
        if len(boxes) < 2:
            return False
        ni = self._box_i + d
        if not (0 <= ni < len(boxes)):
            return False
        self._box_i = ni
        n = len(self._page_items())
        self.sel = max(0, n - 1) if select_last else 0
        if self._haptic:
            self._haptic.play("nav_sys")
        return True

    def _box_slots(self):
        """Slot count of the current box page (the real PC wall: empty slots ARE slots)."""
        boxes = self._boxes()
        b = boxes[self._box_i] if boxes else 0
        if b < 0:
            slots = 6                                   # party
        else:
            sys_slug = _V_SYS.get((self.cur_region or {}).get("game_version") or "", "")
            slots = 20 if sys_slug in ("gb", "gbc") else 30
        mx = max((m.get("slot", 0) or 0 for m in self._page_items()), default=0)
        while slots <= mx:
            slots += self.COLS
        return slots

    def _body_rect(self):
        hh = self._header_h()
        dh = self.DETAIL_H if self.mode in ("box", "vault") else 0
        return Rect(self.rect.x, self.rect.y + hh, self.rect.w, self.rect.h - hh - dh)

    def _row_h(self):
        return 56 if self.mode == "saves" else 64

    def _slot_rect(self, slot):
        """Box mode: a cell rect by SLOT position (the fixed 6-wide wall)."""
        body = self._body_rect()
        pad = _tk.SP["md"]
        cols = self.COLS
        gap = 6
        slots = self._box_slots()
        rows = max(1, (slots + cols - 1) // cols)
        cw = (body.w - 2 * pad - (cols - 1) * gap) // cols
        ch = min(64, (body.h - 2 * pad - (rows - 1) * gap) // rows)
        r, c = divmod(slot, cols)
        return (body.x + pad + c * (cw + gap), body.y + pad + r * (ch + gap), cw, ch)

    def _cell_rect(self, i):
        items = self._page_items()
        if self.mode == "box":
            slot = items[i].get("slot", 0) or 0 if 0 <= i < len(items) else 0
            return self._slot_rect(slot)
        body = self._body_rect()
        pad = _tk.SP["md"]
        if self.mode == "map":
            gap = 10
            cw = (body.w - 2 * pad - gap) // 2
            rr, c = divmod(i, 2)
            return (body.x + pad + c * (cw + gap),
                    body.y + pad + rr * (84 + gap) - int(self.scroll_y), cw, 84)
        if self.mode == "saves":
            rh = self._row_h()
            return (body.x + pad, body.y + pad + i * (rh + 8) - int(self.scroll_y),
                    body.w - 2 * pad, rh)
        cols = self.COLS
        gap = 6
        cw = (body.w - 2 * pad - (cols - 1) * gap) // cols
        ch = self._row_h()
        r, c = divmod(i, cols)
        return (body.x + pad + c * (cw + gap),
                body.y + pad + r * (ch + gap) - int(self.scroll_y), cw, ch)

    def _max_scroll(self):
        if self.mode in ("box", "decl"):
            return 0.0                                  # a box page / the booth always fits
        n = len(self._items())
        body = self._body_rect()
        pad = _tk.SP["md"]
        if self.mode == "saves":
            total = pad + n * (self._row_h() + 8)
        elif self.mode == "map":
            total = pad + ((n + 1) // 2) * (84 + 10)
        else:
            rows = (n + self.COLS - 1) // self.COLS
            total = pad + rows * (self._row_h() + 6)
        return max(0.0, total + pad - body.h)

    def _hit_index(self, x, y):
        for i in range(len(self._page_items())):
            cx, cy, cw, ch = self._cell_rect(i)
            if cx <= x <= cx + cw and cy <= y <= cy + ch:
                return i
        return -1

    def _ensure_visible(self):
        if self.mode == "box":
            return
        body = self._body_rect()
        _x, cy, _w, ch = self._cell_rect(self.sel)
        if cy < body.y:
            self._sc.offset = max(0.0, self._sc.offset - (body.y - cy) - _tk.SP["md"])
        elif cy + ch > body.y + body.h:
            self._sc.offset = min(self._max_scroll(),
                                  self._sc.offset + (cy + ch - body.y - body.h) + _tk.SP["md"])
        self._sc.cancel()

    # ---------- drawing ----------

    def draw(self) -> None:
        state, err = self._poller.get()
        self._send_hit = None
        self._mark_hit = None
        self._lock_hits = []
        if self.mode == "decl":
            self._draw_decl()
            return
        if self.mode == "reveal":
            self._draw_reveal(state, err)
            return
        self._draw_header(state)
        body = self._body_rect()

        if err:
            msg = "Opening the bank..." if err in ("starting", "down") else err
            self._centered(body, msg + "\n(first open takes a few seconds)")
            return
        if self._poller.censusing:
            self._centered(body, "Scanning your card...")
            return

        items = self._page_items()
        if self.mode == "box" and self.cur_region is not None and self._poller.mons(self.cur_region["id"]) is None:
            self._centered(body, "Opening %s..." % (self.cur_region.get("game_version") or "save"))
            return
        if not items:
            if self.mode == "vault":
                self._centered(body, "Nothing banked yet.\nEvery mon still lives in its save.")
            elif self.mode == "saves":
                self._centered(body, "No Pokemon saves found on this card.")
            elif self.mode == "map":
                self._centered(body, "Nowhere to send it.\nNo other saves on this card.")
            else:
                self._centered(body, "This save has no box Pokemon.")
            return

        self.sel = max(0, min(self.sel, len(items) - 1))
        clip = sdl.Rect(body.x, body.y, body.w, body.h)
        sdl.RenderSetClipRect(self.renderer, ctypes.byref(clip))
        if self.mode == "box":
            occupied = {m.get("slot", 0) or 0: m for m in items}
            sel_slot = items[self.sel].get("slot", 0) or 0
            for slot in range(self._box_slots()):
                cx, cy, cw, ch = self._slot_rect(slot)
                m = occupied.get(slot)
                if m is None:
                    self._th.nine("card_r8", cx, cy, cw, ch, 8,
                                  tint=_tk.T["surface.dim"], alpha=95)
                    self._th.well(cx, cy, cw, ch, r=8, alpha=130)
                else:
                    self._draw_mon_cell(m, cx, cy, cw, ch, slot == sel_slot)
        else:
            for i, it in enumerate(items):
                cx, cy, cw, ch = self._cell_rect(i)
                if cy + ch < body.y or cy > body.y + body.h:
                    continue
                if self.mode == "saves":
                    self._draw_save_row(it, cx, cy, cw, ch, i == self.sel)
                elif self.mode == "map":
                    self._draw_town_tile(it, cx, cy, cw, ch, i == self.sel)
                else:
                    self._draw_mon_cell(it, cx, cy, cw, ch, i == self.sel,
                                        badge=self._gen_badge(it))
        sdl.RenderSetClipRect(self.renderer, None)

        if self.mode in ("box", "vault") and items:
            self._draw_detail(items[self.sel])

    @staticmethod
    def _gen_badge(m):
        d = "".join(c for c in str(m.get("format") or "") if c.isdigit())
        return {"1": "I", "2": "II", "3": "III", "4": "IV", "5": "V",
                "6": "VI", "7": "VII"}.get(d[-1] if d else "", "")

    def _draw_reveal(self, state, err):
        """First-ever deck open: the census reveal. The card's whole collection in
        three lines and one button (design section 1's zero-config moment). The
        marker file makes this once-per-card; the poller's auto-census covers the
        truly-fresh-card case while this screen shows "Scanning..."."""
        r = self.rect
        self._reveal_hit = None
        self._fill(r.x, r.y, r.w, r.h, _tk.T["header.bg"])
        cx = r.x + r.w // 2
        self._blit_center("PAL PARK", 32, _tk.T["ink0"], cx, r.y + 56)
        self._blit_center("every Pokemon on this card, one vault", self.size_meta,
                          _tk.T["ink2"], cx, r.y + 98)
        s = state.get("summary") or {}
        if err or self._poller.censusing or not s:
            self._blit_center("Scanning your card...", self.size_body, _tk.T["ink1"],
                              cx, r.y + 210)
            self._blit_center("(first open takes a few seconds)", self.size_meta,
                              _tk.T["ink2"], cx, r.y + 238)
            return
        regions = s.get("regions") or 0
        gens = s.get("generations") or 0
        mons = s.get("mons") or 0
        shinies = s.get("shinies") or 0
        card_y = r.y + 150
        self._th.card(r.x + 60, card_y, r.w - 120, 170, r=16, fill=_tk.T["surface"],
                      shadow=2)
        y = card_y + 26
        self._blit_center("Found %d Pokemon game%s  ·  %d generation%s" % (
            regions, "" if regions == 1 else "s", gens, "" if gens == 1 else "s"),
            self.size_title, _tk.T["ink0"], cx, y)
        y += self._skip(self.size_title) + 12
        self._blit_center("%s Pokemon%s" % ("{:,}".format(mons),
                          ("  ·  %d shiny" % shinies) if shinies else ""),
                          self.size_title, _tk.T["ink0"], cx, y)
        y += self._skip(self.size_title) + 16
        old = s.get("oldest") or {}
        if old.get("met_year"):
            self._blit_center("Your oldest: %s, met %s in %s" % (
                old.get("nickname") or "?", old.get("met_year"),
                old.get("origin_game") or "?"),
                self.size_body, _tk.T["gold0"], cx, y)
        bw, bh = 280, 48
        bx, by = cx - bw // 2, r.y + r.h - 96
        self._th.pill(bx, by, bw, bh, fill=_tk.T["accent"], alpha=255, gloss=True,
                      shadow=2)
        self._blit_center("OPEN THE VAULT  »", self.size_title, (255, 255, 255),
                          cx, by + (bh - self._skip(self.size_title)) // 2 + 2)
        self._reveal_hit = (bx, by, bw, bh)

    def _draw_header(self, state):
        r = self.rect
        self._fill(r.x, r.y, r.w, 66, _tk.T["header.bg"])

        if self.mode == "map":
            m = self._send_mon or {}
            who = ("%d travelers" % len(self._bulk)) if self._bulk \
                else (m.get("nickname") or "?")
            self._blit("< SEND %s" % who, self.size_title,
                       _tk.T["ink0"], r.x + 14, r.y + 10)
            self._blit("Where to? Pick a destination town.", self.size_meta, _tk.T["ink1"],
                       r.x + 14, r.y + 14 + self._skip(self.size_title))
            self._pager_hits = []
            self._fill(r.x, r.y + 65, r.w, 1, _tk.T["surface.dim"])
            return

        self._blit("PAL PARK", self.size_title, _tk.T["ink0"], r.x + 14, r.y + 10)
        summary = state.get("summary") or {}
        sub_y = r.y + 14 + self._skip(self.size_title)
        flash = self._flash if self._flash and self._flash[2] > time.monotonic() else None
        if flash:
            self._blit(flash[0], self.size_meta, flash[1], r.x + 14, sub_y, max_w=r.w - 240)
        elif summary.get("game_running"):
            self._blit("game running (%s) - bank ops paused" % summary["game_running"],
                       self.size_meta, _tk.T["warn"], r.x + 14, sub_y)
        elif summary:
            line = "%s saves  ·  %s Pokemon  ·  %s banked" % (
                summary.get("regions", 0), summary.get("mons", 0), summary.get("vault", 0))
            if summary.get("on_loan"):
                line += "  ·  %s on loan" % summary["on_loan"]
            self._blit(line, self.size_meta, _tk.T["ink1"], r.x + 14, sub_y)

        # action pills left of the tabs: UNDO (after any send) + BACKUP (vault view)
        self._action_hits = []
        tabs = self._tab_rects()
        ax = (tabs[0][1][0] if tabs else r.x + r.w - 14) - 10
        ah, ay = 26, r.y + (66 - 26) // 2
        if self.mode == "vault":
            ent = self._text("BACKUP", self.size_meta, _tk.T["ink.inv"])
            aw = (ent[1] if ent else 60) + 20
            ax -= aw
            self._th.pill(ax, ay, aw, ah, fill=_tk.T["surface.ink"], alpha=235)
            self._blit_center("BACKUP", self.size_meta, _tk.T["dink1"], ax + aw // 2, ay + 6)
            if self._backup_stale(summary):
                self._round(Rect(ax + aw - 9, ay - 2, 10, 10), 5, _tk.T["warn"])
            self._action_hits.append(("backup", (ax, ay, aw, ah)))
            ax -= 8
        if self._undo and self.mode in ("saves", "box", "vault"):
            ent = self._text("UNDO", self.size_meta, _tk.T["ink.inv"])
            aw = (ent[1] if ent else 46) + 20
            ax -= aw
            self._th.pill(ax, ay, aw, ah, fill=_tk.T["gold1"], alpha=245, gloss=True)
            self._blit_center("UNDO", self.size_meta, _tk.T["surface.ink"], ax + aw // 2, ay + 6)
            self._action_hits.append(("undo", (ax, ay, aw, ah)))

        for name, (tx, ty, tw, th) in self._tab_rects():
            on = (self.mode == name) or (name == "saves" and self.mode == "box")
            if on:
                self._th.pill(tx, ty, tw, th, fill=_tk.T["accent"], gloss=True)
            else:
                self._th.pill(tx, ty, tw, th, fill=_tk.T["surface.dim"])
            ink = _tk.T["ink.inv"] if on else _tk.T["ink1"]
            ent = self._text(name.upper(), self.size_meta, ink)
            if ent:
                tex, w, h = ent
                dst = sdl.Rect(tx + (tw - w) // 2, ty + (th - h) // 2, w, h)
                sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))

        self._pager_hits = []
        if self.mode == "box":
            py = r.y + 66
            self._fill(r.x, py, r.w, self.PAGER_H, _tk.T["header.bg"])
            self._fill(r.x, py + self.PAGER_H - 1, r.w, 1, _tk.T["surface.dim"])
            boxes = self._boxes()
            b = boxes[self._box_i] if boxes else 0
            label = "PARTY" if b < 0 else "BOX %d" % (b + 1)
            if len(boxes) > 1:
                label += "  ·  %d/%d" % (self._box_i + 1, len(boxes))
            if self._marks_live():
                label += "  ·  %d marked" % len(self._marks)
            ent = self._text(label, self.size_body, _tk.T["ink0"])
            lw = ent[1] if ent else 60
            cx = r.x + r.w // 2
            if ent:
                tex, w, h = ent
                dst = sdl.Rect(cx - w // 2, py + (self.PAGER_H - h) // 2, w, h)
                sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
            ah, aw = 22, 30
            ay = py + (self.PAGER_H - ah) // 2
            if self._box_i > 0:
                ax = cx - lw // 2 - aw - 14
                self._th.pill(ax, ay, aw, ah, fill=_tk.T["surface"], alpha=235)
                self._blit("<", self.size_body, _tk.T["ink1"], ax + 11, ay + 2)
                self._pager_hits.append(("prev", (ax, ay, aw, ah)))
            if self._box_i < len(boxes) - 1:
                ax = cx + lw // 2 + 14
                self._th.pill(ax, ay, aw, ah, fill=_tk.T["surface"], alpha=235)
                self._blit(">", self.size_body, _tk.T["ink1"], ax + 11, ay + 2)
                self._pager_hits.append(("next", (ax, ay, aw, ah)))
        else:
            self._fill(r.x, r.y + 65, r.w, 1, _tk.T["surface.dim"])

    def _tab_rects(self):
        if self.mode in ("map", "decl"):
            return []
        r = self.rect
        tw, th, gap = 84, 26, 8
        y = r.y + (66 - th) // 2
        x1 = r.x + r.w - 2 * tw - gap - 14
        return [("saves", (x1, y, tw, th)), ("vault", (x1 + tw + gap, y, tw, th))]

    def _draw_save_row(self, reg, x, y, w, h, focused):
        acc = _accent_for(reg.get("game_version"))
        self._th.card(x, y, w, h, r=12, fill=_tk.T["surface"],
                      shadow=2 if focused else 1)
        # (no left accent bar -- the colored stripe is dashboard slop, not print; the
        # per-version accent lives on the mon count)
        rescue = (reg.get("status") or "") == "corrupt"
        name = reg.get("game_version") or "?"
        ot = reg.get("ot") or "?"
        mons = reg.get("mons", 0)
        self._blit(name, self.size_body,
                   _tk.T["danger"] if rescue else _tk.T["ink0"], x + 18, y + 8)
        self._blit("OT %s" % ot, self.size_meta, _tk.T["ink1"], x + 18, y + 10 + self._skip(self.size_body))
        cnt = self._text("%d" % mons, self.size_title, acc)
        if cnt:
            tex, cw2, ch2 = cnt
            dst = sdl.Rect(x + w - cw2 - 46, y + (h - ch2) // 2, cw2, ch2)
            sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
        self._blit("mons", self.size_meta, _tk.T["ink2"], x + w - 40, y + h // 2 - 6)
        base = reg.get("source_path") or ""
        fn = "stopped reading -- write-locked, copies held" if rescue \
            else base.rsplit("/", 1)[-1]
        self._blit(fn, self.size_meta, _tk.T["danger"] if rescue else _tk.T["ink2"],
                   x + 120, y + 10 + self._skip(self.size_body), max_w=w - 320)
        # write-protection tag (tap to toggle) + status tags, right-aligned under the
        # count. Printed tags are square (paper grammar); actions stay pill-round.
        px = x + w - 12
        locked = not bool(reg.get("writable"))
        lt = "LOCKED" if locked else "OPEN"
        ent = self._text(lt, self.size_meta, _tk.T["dink1"] if locked else _tk.T["surface.ink"])
        pw = (ent[1] if ent else 44) + 16
        px -= pw
        self._round(Rect(px, y + h - 24, pw, 18), 2,
                    _tk.T["surface.ink"] if locked else _tk.T["gold1"])
        self._blit_center(lt, self.size_meta,
                          _tk.T["dink1"] if locked else _tk.T["surface.ink"],
                          px + pw // 2, y + h - 22)
        self._lock_hits.append((reg.get("id"), (px, y + h - 24, pw, 18)))
        if rescue:
            # T3 tripwire surface: the one red thing on the screen
            ent = self._text("NEEDS RESCUE", self.size_meta, _tk.T["ink.inv"])
            rw2 = (ent[1] if ent else 88) + 14
            px -= rw2 + 6
            self._round(Rect(px, y + h - 24, rw2, 18), 2, _tk.T["danger"])
            self._blit_center("NEEDS RESCUE", self.size_meta, _tk.T["ink.inv"],
                              px + rw2 // 2, y + h - 22)
        rs = reg.get("rom_status") or ""
        if not rescue and rs in ("hack", "modified", "verified"):
            bt = {"hack": "HACK", "modified": "MODIFIED", "verified": "CLEAN"}[rs]
            fill = _tk.T["success"] if rs == "verified" else _tk.T["warn"]
            ent = self._text(bt, self.size_meta, _tk.T["surface.ink"])
            hw = (ent[1] if ent else 36) + 14
            px -= hw + 6
            self._round(Rect(px, y + h - 24, hw, 18), 2, fill)
            self._blit_center(bt, self.size_meta, _tk.T["surface.ink"],
                              px + hw // 2, y + h - 22)
        # a diverged sandbox copy renders identically to its real twin without this
        # (the two-Alpha-Sapphires confusion) -- cyan SANDBOX tag tells them apart
        if reg.get("sandbox"):
            ent = self._text("SANDBOX", self.size_meta, _tk.T["surface.ink"])
            sw = (ent[1] if ent else 60) + 14
            px -= sw + 6
            self._round(Rect(px, y + h - 24, sw, 18), 2, _tk.T["accent"])
            self._blit_center("SANDBOX", self.size_meta, _tk.T["surface.ink"],
                              px + sw // 2, y + h - 22)
        # NOW PLAYING: your vault mons visiting this save right now (the map tiles'
        # 'N visiting', surfaced where you actually pick a game to play)
        state, _ = self._poller.get()
        visiting = sum(1 for v in (state.get("vault") or [])
                       if v.get("on_loan_to")
                       and v.get("on_loan_to") == reg.get("game_version"))
        if visiting:
            vt = "%d VISITING" % visiting
            ent = self._text(vt, self.size_meta, _tk.T["surface.ink"])
            vw = (ent[1] if ent else 70) + 14
            px -= vw + 6
            self._round(Rect(px, y + h - 24, vw, 18), 2, _tk.T["gold1"])
            self._blit_center(vt, self.size_meta, _tk.T["surface.ink"],
                              px + vw // 2, y + h - 22)
        if rescue:
            self._border(x + 1, y + 1, w - 2, h - 2, _tk.T["danger"])
        if focused:
            if not self._th.nine("ring_r12", x - 2, y - 2, w + 4, h + 4, 13, tint=_tk.T["focus"]):
                self._border(x, y, w, h, _tk.T["focus"])

    def _icon_for(self, species, shiny):
        """Grid box-icon sprite (species, shiny) -> (tex, w, h) | None, cached. Missing
        art (e.g. Gen 9 has no pokesprite icon) returns None -> the text fallback draws."""
        key = (species, shiny)
        if key in self._icon_tex:
            return self._icon_tex[key]
        ent = None
        if species is not None:
            path = "%s/icons/%s/%s.png" % (ART_DIR, "shiny" if shiny else "regular", species)
            if os.path.isfile(path):
                surf = sdl.IMG_Load(path.encode("utf-8"))
                if surf:
                    try:
                        tex = sdl.CreateTextureFromSurface(self.renderer, surf)
                        if tex:
                            ent = (tex, surf.contents.w, surf.contents.h)
                    finally:
                        sdl.FreeSurface(surf)
        self._icon_tex[key] = ent
        return ent

    def _draw_mon_cell(self, m, x, y, w, h, focused, badge=""):
        shiny = bool(m.get("is_shiny"))
        state = m.get("state") or ""            # vault rows only
        on_loan = state == "ON_LOAN"
        self._th.nine("card_r8", x, y, w, h, 8,
                      tint=_tk.T["gold2"] if shiny else _tk.T["surface"],
                      alpha=255 if focused else 235)
        icon = self._icon_for(m.get("species"), shiny)
        if icon:
            tex, iw, ih = icon
            scale = min((w - 8) / iw, (h - 14) / ih, 2.0)
            dw, dh = max(1, int(iw * scale)), max(1, int(ih * scale))
            dst = sdl.Rect(x + (w - dw) // 2, y + 1 + (h - 12 - dh) // 2, dw, dh)
            if on_loan:
                sdl.SetTextureAlphaMod(tex, 97)   # not home -- the faded slot says so
            sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
            if on_loan:
                sdl.SetTextureAlphaMod(tex, 255)  # texture is cache-shared; restore
            self._blit("L%s" % m.get("level", "?"), self.size_meta, _tk.T["ink1"],
                       x + 5, y + h - self._skip(self.size_meta) - 2)
        else:
            name = (m.get("nickname") or "?")[:9]
            self._blit(name, self.size_meta, _tk.T["ink0"], x + 6, y + 4, max_w=w - 12)
            self._blit("#%s L%s" % (m.get("species", "?"), m.get("level", "?")),
                       self.size_meta, _tk.T["ink2"], x + 6, y + 6 + self._skip(self.size_meta))
        if badge:
            # the gen tag = the ACTIVE record's era; hack/modified-born wears the
            # record-book asterisk on an amber tag. Printed tags are square (paper
            # grammar) -- only tappable things stay pill-round.
            mark = self._mon_hack(m)
            if mark:
                badge += "*"
            ink = _tk.T["surface.ink"] if mark else _tk.T["ink.inv"]
            ent = self._text(badge, self.size_meta, ink)
            if ent:
                bw = ent[1] + 10
                acc = _tk.T["warn"] if mark else \
                    _tk.SYS_ACCENT.get(_fmt_sys(m.get("format")), _tk.T["accent.deep"])
                self._round(Rect(x + w - bw - 4, y + h - 18, bw, 15), 2, acc)
                dst = sdl.Rect(x + w - bw - 4 + 5, y + h - 17, ent[1], ent[2])
                sdl.RenderCopy(self.renderer, ent[0], None, ctypes.byref(dst))
        if shiny:
            self._th.nine("ring_r8", x, y, w, h, 9, tint=_tk.T["gold.pip"])
        if on_loan:
            self._round(Rect(x + w - 13, y + 4, 9, 9), 4, _tk.T["gold.pip"])
        if self._marks_live() and self._mark_key(m) in self._marks:
            # marked for the bulk send: accent ring + corner pip (shiny gold stays gold)
            self._th.nine("ring_r8", x + 2, y + 2, w - 4, h - 4, 9, tint=_tk.T["accent"])
            self._round(Rect(x + 4, y + 4, 9, 9), 4, _tk.T["accent"])
        if focused:
            if not self._th.nine("ring_r8", x - 2, y - 2, w + 4, h + 4, 9, tint=_tk.T["focus"]):
                self._border(x, y, w, h, _tk.T["focus"])

    def _draw_detail(self, m):
        r = self.rect
        dh = self.DETAIL_H
        y0 = r.y + r.h - dh
        self._fill(r.x, y0, r.w, dh, _tk.T["ink.bg"])
        self._fill(r.x, y0, r.w, 1, _tk.T["line.dark"])
        pad = 14
        d = self._detail.get(self._detail_key(m)) or {}
        x = r.x + pad
        slug = d.get("ball_slug") or ""
        if slug:
            ent = self._art_icon("%s/balls/%s.png" % (ART_DIR, slug))
            if ent:
                tex, iw, ih = ent
                bw = max(1, int(iw * 20 / ih))
                dst = sdl.Rect(x, y0 + 10, bw, 20)
                sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
                x += bw + 8
        name = m.get("nickname") or "?"
        shiny = " ★" if m.get("is_shiny") else ""
        nent = self._text(name + shiny, self.size_title,
                          _tk.T["gold1"] if m.get("is_shiny") else _tk.T["dink0"])
        if nent:
            tex, nw, nh = nent
            dst = sdl.Rect(x, y0 + 8, nw, nh)
            sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
            x += nw + 12
        # meta rides the name line -- the bottom band belongs to the pills
        line2 = "#%s  ·  L%s  ·  OT %s" % (m.get("species", "?"), m.get("level", "?"), m.get("ot", "?"))
        self._blit(line2, self.size_body, _tk.T["dink2"], x, y0 + 13,
                   max_w=max(40, r.x + r.w - x - 120))

        tx = r.x + r.w - pad
        for slug in reversed(d.get("types") or []):
            ent = self._art_icon("%s/types/%s.png" % (ART_DIR, slug))
            if ent:
                tex, iw, ih = ent
                tw2 = max(1, int(iw * 16 / ih))
                tx -= tw2
                dst = sdl.Rect(tx, y0 + 10, tw2, 16)
                sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
                tx -= 5

        if self.mode == "vault":
            state = m.get("state") or ""
            right = state
            if state == "ON_LOAN" and m.get("on_loan_to"):
                right = "ON LOAN → %s" % m["on_loan_to"]
            col = _tk.T["gold1"] if state == "ON_LOAN" else _tk.T["success"]
            rx = r.x + r.w - pad
            ent = self._text(right, self.size_body, col)
            if ent:
                tex, sw2, sh2 = ent
                rx -= sw2
                dst = sdl.Rect(rx, y0 + 34, sw2, sh2)
                sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
            # the two-line truth, line 1: the FACT -- BORN: <game>, amber only when
            # the birth world was a ROM hack / modified game (square = printed tag)
            born = self._born_text(m, d)
            if born:
                mark = self._mon_hack(m)
                bink = _tk.T["surface.ink"] if mark else _tk.T["dink2"]
                bent = self._text("BORN: " + born, self.size_meta, bink)
                if bent:
                    bw2 = bent[1] + 12
                    rx -= bw2 + 8
                    self._round(Rect(rx, y0 + 33, bw2, 16), 2,
                                _tk.T["warn"] if mark else _tk.T["surface.ink"])
                    dst = sdl.Rect(rx + 6, y0 + 35, bent[1], bent[2])
                    sdl.RenderCopy(self.renderer, bent[0], None, ctypes.byref(dst))
            # line 2: the record's era + the ANSWER (fresh vanilla-inspection verdict)
            y2 = y0 + 40 + self._skip(self.size_body)
            rx2 = r.x + r.w - pad
            trav = (d or {}).get("travel")
            if isinstance(trav, dict):
                ok = bool(trav.get("passes_inspection"))
                vent = self._text("CAN TRAVEL" if ok else "CAN'T TRAVEL",
                                  self.size_meta,
                                  _tk.T["success"] if ok else _tk.T["danger"])
                if vent:
                    rx2 -= vent[1]
                    dst = sdl.Rect(rx2, y2, vent[1], vent[2])
                    sdl.RenderCopy(self.renderer, vent[0], None, ctypes.byref(dst))
            roman = self._gen_badge(m)
            fmt = ("GEN %s RECORD%s" % (roman, "*" if self._mon_hack(m) else "")) \
                if roman else (m.get("format") or "").upper()
            if fmt:
                sep = "  ·  " if rx2 < r.x + r.w - pad else ""
                fent = self._text(fmt + sep, self.size_meta, _tk.T["dink3"])
                if fent:
                    rx2 -= fent[1]
                    dst = sdl.Rect(rx2, y2, fent[1], fent[2])
                    sdl.RenderCopy(self.renderer, fent[0], None, ctypes.byref(dst))
        else:
            box = m.get("box", 0)
            pos = ("PARTY · slot %s" % m.get("slot", "?")) if isinstance(box, int) and box < 0 \
                else "BOX %s · slot %s" % ((box + 1) if isinstance(box, int) else box, m.get("slot", "?"))
            ent = self._text(pos, self.size_body, _tk.T["dink2"])
            if ent:
                tex, w, h = ent
                dst = sdl.Rect(r.x + r.w - w - pad, y0 + 34, w, h)
                sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))

        # SEND / RETURN pill -- the send flow's front door (M2). A button does the same.
        # With marks set the pill sends the whole party; MARK/UNMARK sits beside it.
        self._mark_hit = None
        st = m.get("state") or ""
        if st != "ON_LOAN" or m.get("active_lease"):
            party = len(self._marked_mons()) if self.mode == "box" else 0
            label = ("RETURN HOME" if st == "ON_LOAN"
                     else "SEND %d" % party if party else "SEND") + "  \u00bb"
            ent2 = self._text(label, self.size_body, _tk.T["ink.inv"])
            if ent2:
                bw2 = ent2[1] + 28
                bx, by = r.x + pad, y0 + dh - 38
                self._th.pill(bx, by, bw2, 30, fill=_tk.T["accent"], gloss=True)
                dst = sdl.Rect(bx + 14, by + (30 - ent2[2]) // 2, ent2[1], ent2[2])
                sdl.RenderCopy(self.renderer, ent2[0], None, ctypes.byref(dst))
                self._send_hit = (bx, by, bw2, 30)
            if self.mode == "box":
                marked = self._marks_live() and self._mark_key(m) in self._marks
                mlabel = "UNMARK" if marked else "MARK"
                ent3 = self._text(mlabel, self.size_body,
                                  _tk.T["ink.inv"] if marked else _tk.T["dink1"])
                if ent3 and ent2:
                    mw = ent3[1] + 28
                    mx = bx + bw2 + 14
                    self._th.pill(mx, by, mw, 30,
                                  fill=_tk.T["accent"] if marked else _tk.T["surface.ink"],
                                  alpha=245, gloss=marked)
                    dst = sdl.Rect(mx + 14, by + (30 - ent3[2]) // 2, ent3[1], ent3[2])
                    sdl.RenderCopy(self.renderer, ent3[0], None, ctypes.byref(dst))
                    self._mark_hit = (mx, by, mw, 30)

    def _art_icon(self, path):
        """Small art-bundle icon (ball/type) -> (tex, w, h) | None, cached by path."""
        if path in self._art_icon_tex:
            return self._art_icon_tex[path]
        ent = None
        if os.path.isfile(path):
            surf = sdl.IMG_Load(path.encode("utf-8"))
            if surf:
                try:
                    tex = sdl.CreateTextureFromSurface(self.renderer, surf)
                    if tex:
                        ent = (tex, surf.contents.w, surf.contents.h)
                finally:
                    sdl.FreeSurface(surf)
        self._art_icon_tex[path] = ent
        return ent

    # ---------- M2 drawing: world-map town tiles + the dark customs booth ----------

    SEND_H = 46               # hold-to-send button height
    HOLD_S = 0.9              # seconds of held touch to commit a send
    STOPWAIT_S = 4.0          # a send this slow earns a STOP WAITING escape

    def _draw_town_tile(self, it, x, y, w, h, focused):
        """A destination on the world map: THE VAULT (dark, gold) or a save-town card
        in its system's accent, with mon count + 'N visiting' chip (design K.3 #2)."""
        if it.get("kind") == "vault":
            self._th.card(x, y, w, h, r=14, fill=_tk.T["surface.ink"],
                          shadow=2 if focused else 1)
            self._blit("THE VAULT", self.size_body, _tk.T["gold1"], x + 16, y + 14)
            self._blit("bank it - safe forever", self.size_meta, _tk.T["dink2"],
                       x + 16, y + 18 + self._skip(self.size_body))
            ball = self._art_icon("%s/balls/poke.png" % ART_DIR)
            if ball:
                tex, iw, ih = ball
                bw = max(1, int(iw * 30 / ih))
                dst = sdl.Rect(x + w - bw - 16, y + (h - 30) // 2, bw, 30)
                sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
        else:
            reg = it.get("region") or {}
            acc = _accent_for(reg.get("game_version"))
            self._th.card(x, y, w, h, r=14, fill=_tk.T["surface"],
                          shadow=2 if focused else 1)
            self._fill(x + 2, y + 6, 5, h - 12, acc)
            self._blit(reg.get("game_version") or "?", self.size_title, _tk.T["ink0"],
                       x + 18, y + 10)
            self._blit("OT %s" % (reg.get("ot") or "?"), self.size_meta, _tk.T["ink1"],
                       x + 18, y + 14 + self._skip(self.size_title))
            cnt = self._text("%d" % reg.get("mons", 0), self.size_title, acc)
            if cnt:
                tex, cw2, ch2 = cnt
                dst = sdl.Rect(x + w - cw2 - 52, y + 12, cw2, ch2)
                sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
            self._blit("mons", self.size_meta, _tk.T["ink2"], x + w - 46, y + 18)
            visiting = it.get("visiting") or 0
            vleft = x + w - 12
            if visiting:
                vt = "%d visiting" % visiting
                ve = self._text(vt, self.size_meta, _tk.T["surface.ink"])
                vw = (ve[1] if ve else 60) + 14
                vleft = x + w - vw - 12
                self._th.pill(vleft, y + h - 26, vw, 18, fill=_tk.T["gold1"],
                              alpha=235)
                self._blit_center(vt, self.size_meta, _tk.T["surface.ink"],
                                  vleft + vw // 2, y + h - 24)
            bx = x + 18
            if reg.get("sandbox"):
                se = self._text("SANDBOX", self.size_meta, _tk.T["surface.ink"])
                sw = (se[1] if se else 60) + 14
                self._th.pill(bx, y + h - 26, sw, 18, fill=_tk.T["accent"], alpha=235)
                self._blit_center("SANDBOX", self.size_meta, _tk.T["surface.ink"],
                                  bx + sw // 2, y + h - 24)
                bx += sw + 6
            if not reg.get("writable"):
                # honest expectations: picking it still works, but the booth will refuse
                # until the save's lock is opened in the saves list
                le = self._text("LOCKED", self.size_meta, _tk.T["dink1"])
                lw = (le[1] if le else 52) + 14
                self._th.pill(bx, y + h - 26, lw, 18, fill=_tk.T["surface.ink"], alpha=230)
                self._blit_center("LOCKED", self.size_meta, _tk.T["dink1"],
                                  bx + lw // 2, y + h - 24)
                bx += lw + 6
            rs = reg.get("rom_status") or ""
            if rs in ("hack", "modified"):
                # same pick-time honesty as LOCKED: the booth will WARN on this dest,
                # but two bare "E" tiles (sandbox E vs Emerald Rogue) must not read alike
                bt = "HACK" if rs == "hack" else "MODIFIED"
                he = self._text(bt, self.size_meta, _tk.T["surface.ink"])
                hw = (he[1] if he else 44) + 14
                if bx + hw <= vleft - 6:
                    self._th.pill(bx, y + h - 26, hw, 18, fill=_tk.T["warn"], alpha=235)
                    self._blit_center(bt, self.size_meta, _tk.T["surface.ink"],
                                      bx + hw // 2, y + h - 24)
        if focused:
            if not self._th.nine("ring_r12", x - 2, y - 2, w + 4, h + 4, 13,
                                 tint=_tk.T["focus"]):
                self._border(x, y, w, h, _tk.T["focus"])

    def _stamp(self, cx, y, text, color):
        """The customs stamp: double-ring frame + verdict text. Returns its height."""
        ent = self._text(text, self.size_title, color)
        w = (ent[1] if ent else 140) + 40
        h = 42
        x = int(cx - w // 2)
        self._border(x, y, w, h, color, px=3)
        self._border(x + 5, y + 5, w - 10, h - 10, color, px=1)
        if ent:
            tex, tw, th = ent
            dst = sdl.Rect(int(cx - tw // 2), y + (h - th) // 2, tw, th)
            sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
        return h

    def _draw_decl(self):
        """The customs booth at night (design K.3 #3): deliberate DARK chrome, the
        structured decl color-coded, a stamp verdict, live knobs, hold-to-send."""
        r = self.rect
        self._fill(r.x, r.y, r.w, r.h, _tk.T["ink.bg"])
        self._decl_hits = []
        self._hold_hit = None
        m = self._send_mon or {}
        dest = self._dest_desc(self._dest) or {}
        acc = _tk.SYS_ACCENT.get(dest.get("sys") or "", _tk.T["accent"])
        pad = 16
        phase = self._decl_phase()
        d = (self._plan or {}).get("decl") or {}
        show_stopwait = (phase == "sending" and self._sending_at
                         and time.monotonic() - self._sending_at > self.STOPWAIT_S)

        # top band: back pill + booth label
        self._th.pill(r.x + pad, r.y + 12, 78, 26, fill=_tk.T["surface.ink"], alpha=235)
        self._blit("< BACK", self.size_meta, _tk.T["dink1"], r.x + pad + 14, r.y + 18)
        self._decl_hits.append(("back", (r.x + pad, r.y + 12, 78, 26)))
        if show_stopwait:
            sw_w = 138
            swx = r.x + r.w - pad - sw_w
            self._th.pill(swx, r.y + 12, sw_w, 26, fill=_tk.T["surface.ink"], alpha=235)
            self._blit_center("STOP WAITING", self.size_meta, _tk.T["dink1"], swx + sw_w // 2, r.y + 18)
            self._decl_hits.append(("stopwait", (swx, r.y + 12, sw_w, 26)))
        else:
            self._blit("CUSTOMS", self.size_meta, _tk.T["dink3"], r.x + r.w - pad - 64, r.y + 18)

        nbulk = len(self._bulk)
        cleared = self._bulk_cleared() if nbulk else []

        # the route: traveler(s) -> destination, underlined in the destination's accent
        who = ("%d travelers" % nbulk) if nbulk else (m.get("nickname") or "?")
        route = "%s   \u2192   %s" % (who, dest.get("label") or "?")
        self._blit_center(route, self.size_title, _tk.T["dink0"], r.x + r.w // 2, r.y + 44)
        self._fill(r.x + r.w // 2 - 90, r.y + 72, 180, 2, acc)

        # the stamp: a verdict, never a raw code (pain #6)
        stamp_y = r.y + 84
        txt, col = {
            "plan": ("INSPECTING...", _tk.T["dink3"]),
            "ready": ("CLEARED - LEGAL", _tk.T["success"]),
            "blocked": ("BLOCKED", _tk.T["danger"]),
            "sending": ("STAMPING...", _tk.T["gold1"]),
            "sent": ("SENT", _tk.T["gold1"]),
            "failed": ("REFUSED", _tk.T["danger"]),
            "timeout": ("STILL FINISHING", _tk.T["warn"]),
        }[phase]
        if nbulk:
            if phase == "ready" and len(cleared) < len(self._bulk_plans):
                txt, col = "CLEARED - %d OF %d" % (len(cleared), len(self._bulk_plans)), \
                    _tk.T["warn"]
            elif phase == "ready" and any(p["decl"].get("legal") is False for p in cleared):
                txt, col = "CLEARED - FLAGGED", _tk.T["warn"]
            elif phase == "sending" and self._bulk_prog[1]:
                txt = "STAMPING %d/%d..." % self._bulk_prog
        elif phase == "ready" and d and d.get("legal") is False:
            txt, col = "CLEARED - FLAGGED", _tk.T["warn"]
        sh = self._stamp(r.x + r.w // 2, stamp_y, txt, col)

        # one-sentence story under the stamp
        story = ""
        if nbulk and phase in ("ready", "blocked"):
            held = len(self._bulk_plans) - len(cleared)
            story = "%d cleared to travel" % len(cleared) \
                + (" - %d stay home" % held if held else "")
        elif phase == "blocked":
            story = d.get("block") or (d.get("report") or [""])[0] or ""
        elif phase == "failed":
            story = self._exec_msg or self._plan_err or ""
        elif phase == "timeout":
            story = self._exec_msg
        elif phase == "sent":
            story = self._exec_msg
        elif phase == "ready":
            story = self._exec_msg or ((d.get("report") or [""])[0] if d.get("report") else "")
        if story:
            self._blit_center(str(story), self.size_body,
                              _tk.T["warn"] if (phase == "ready" and self._exec_msg)
                              else _tk.T["dink2"],
                              r.x + r.w // 2, stamp_y + sh + 8, max_w=r.w - 2 * pad)

        # layout below the stamp: manifest, then (journey switch +) knobs, then the button
        y = stamp_y + sh + 34
        send_y = r.y + r.h - 14 - self.SEND_H
        op = self._send_op()
        knobs = op == "loan" and not nbulk
        journey = (not nbulk and self._send_from and self._send_from[0] == "vault"
                   and (self._dest or {}).get("kind") == "region")
        next_y = send_y
        if knobs:
            next_y -= 40
        knob_y = next_y
        if journey:
            next_y -= 40
        journey_y = next_y
        clip = sdl.Rect(r.x, int(y), r.w, max(0, int(next_y - 8 - y)))
        sdl.RenderSetClipRect(self.renderer, ctypes.byref(clip))
        if nbulk:
            # the party manifest: every traveler, each with its own verdict
            body_skip = self._skip(self.size_body) + 2
            self._blit("TRAVELERS", self.size_meta, _tk.T["dink3"], r.x + pad, y)
            y += self._skip(self.size_meta) + 3
            rows = self._bulk_plans or [{"mon": b, "plan_id": None, "decl": None,
                                         "err": None} for b in self._bulk]
            for i, p in enumerate(rows):
                if y > next_y - 8 - body_skip - self._skip(self.size_meta):
                    self._blit("+%d more" % (len(rows) - i), self.size_meta,
                               _tk.T["dink3"], r.x + pad + 26, y)
                    break
                pm, pd = p["mon"], p.get("decl")
                if pd is None:                              # still inspecting
                    glyph, gcol, note = "·", _tk.T["dink3"], ""
                elif p["plan_id"] and pd.get("eligible", True):
                    if pd.get("legal") is False:
                        glyph, gcol, note = "!", _tk.T["warn"], "flagged"
                    else:
                        glyph, gcol, note = "+", _tk.T["success"], ""
                else:
                    glyph, gcol = "-", _tk.T["danger"]
                    note = p.get("err") or pd.get("block") \
                        or (pd.get("report") or [""])[0] or "refused"
                line = "%s  L%s" % (pm.get("nickname") or "?", pm.get("level", "?"))
                if note:
                    line += "  -  %s" % note
                self._blit(glyph, self.size_body, gcol, r.x + pad + 8, y)
                self._blit(line, self.size_body, _tk.T["dink1"], r.x + pad + 26, y,
                           max_w=r.w - 2 * pad - 26)
                y += body_skip
        else:
            # the manifest: green carries / amber held-at-border / cyan effects
            for key_, label, glyph, tok in (("carries", "CARRIES", "+", "success"),
                                            ("held_at_border", "HELD AT BORDER", "-", "warn"),
                                            ("warnings", "WARNINGS", "!", "warn"),
                                            ("effects", "EFFECTS", "i", "accent")):
                rows = d.get(key_) or []
                if not rows:
                    continue
                col2 = _tk.T[tok]
                self._blit(label, self.size_meta, _tk.T["dink3"], r.x + pad, y)
                y += self._skip(self.size_meta) + 1
                for ln in rows[:3]:
                    self._blit(glyph, self.size_body, col2, r.x + pad + 8, y)
                    self._blit(str(ln), self.size_body, _tk.T["dink1"], r.x + pad + 26, y,
                               max_w=r.w - 2 * pad - 26)
                    y += self._skip(self.size_body) + 2
                if len(rows) > 3:
                    self._blit("+%d more" % (len(rows) - 3), self.size_meta, _tk.T["dink3"],
                               r.x + pad + 26, y)
                    y += self._skip(self.size_meta) + 2
                y += 6
        sdl.RenderSetClipRect(self.renderer, None)

        # the journey switch: VISIT (a loan -- comes home) vs EMIGRATE (permanent).
        # The deliberate choice lives here, where the declaration is already being read.
        if journey and phase in ("ready", "blocked", "failed", "plan"):
            jh = 28
            jx = r.x + pad
            for kind, lbl, on in (("visit", "VISIT", not self._emigrate),
                                  ("emigrate", "EMIGRATE", self._emigrate)):
                je = self._text(lbl, self.size_meta,
                                _tk.T["ink.inv"] if on else _tk.T["dink1"])
                jw = (je[1] if je else 60) + 20
                self._th.pill(jx, journey_y, jw, jh,
                              fill=(_tk.T["gold1"] if kind == "emigrate" else _tk.T["accent"])
                              if on else _tk.T["surface.ink"],
                              alpha=245, gloss=on)
                self._blit_center(lbl, self.size_meta,
                                  _tk.T["surface.ink"] if (on and kind == "emigrate")
                                  else (_tk.T["ink.inv"] if on else _tk.T["dink1"]),
                                  jx + jw // 2, journey_y + 7)
                self._decl_hits.append((kind, (jx, journey_y, jw, jh)))
                jx += jw + 8
            caption = "moves out for good - no lease, no homecoming" if self._emigrate \
                else "comes home later - canon stays banked"
            self._blit(caption, self.size_meta, _tk.T["dink3"], jx + 6, journey_y + 7,
                       max_w=r.x + r.w - pad - jx - 6)

        # knobs (loan terms) -- every tap re-plans; the booth answers, not the UI
        if knobs and phase in ("ready", "blocked", "failed", "plan"):
            k = self._knobs
            kh = 28
            ky = knob_y
            kx = r.x + pad
            self._th.pill(kx, ky, 30, kh, fill=_tk.T["surface.ink"], alpha=235)
            self._blit_center("-", self.size_body, _tk.T["dink0"], kx + 15, ky + 5)
            self._decl_hits.append(("cap-", (kx, ky, 30, kh)))
            cap_txt = "CAP %s" % (k["level_cap"] if k["level_cap"] else "off")
            ce = self._text(cap_txt, self.size_meta, _tk.T["dink1"])
            tx2 = kx + 38
            self._blit(cap_txt, self.size_meta, _tk.T["dink1"], tx2, ky + 7)
            bx2 = tx2 + (ce[1] if ce else 50) + 8
            self._th.pill(bx2, ky, 30, kh, fill=_tk.T["surface.ink"], alpha=235)
            self._blit_center("+", self.size_body, _tk.T["dink0"], bx2 + 15, ky + 5)
            self._decl_hits.append(("cap+", (bx2, ky, 30, kh)))
            ex = bx2 + 44
            et = "TRADE-EVO %s" % ("ON" if k["trade_evo"] else "OFF")
            ee = self._text(et, self.size_meta, _tk.T["ink.inv"])
            ew = (ee[1] if ee else 90) + 20
            self._th.pill(ex, ky, ew, kh,
                          fill=_tk.T["accent"] if k["trade_evo"] else _tk.T["surface.ink"],
                          alpha=245, gloss=k["trade_evo"])
            self._blit_center(et, self.size_meta,
                              _tk.T["ink.inv"] if k["trade_evo"] else _tk.T["dink1"],
                              ex + ew // 2, ky + 7)
            self._decl_hits.append(("evo", (ex, ky, ew, kh)))
            ox = ex + ew + 10
            ot = "OT %s" % ("ADOPT" if k["adopt_ot"] else "VISIT")
            oe = self._text(ot, self.size_meta, _tk.T["dink1"])
            ow = (oe[1] if oe else 70) + 20
            self._th.pill(ox, ky, ow, kh,
                          fill=_tk.T["gold1"] if k["adopt_ot"] else _tk.T["surface.ink"],
                          alpha=245, gloss=k["adopt_ot"])
            self._blit_center(ot, self.size_meta,
                              _tk.T["surface.ink"] if k["adopt_ot"] else _tk.T["dink1"],
                              ox + ow // 2, ky + 7)
            self._decl_hits.append(("ot", (ox, ky, ow, kh)))

        # hold to send: press and hold, the fill commits (a held, deliberate commit).
        # on a 30s timeout the send row becomes an honest exit: CHECK JOURNEY | DISMISS.
        tx3, tw3 = r.x + pad, r.w - 2 * pad
        if phase == "timeout":
            bw = (tw3 - 12) // 2
            self._th.pill(tx3, send_y, bw, self.SEND_H, r=24, fill=_tk.T["accent"], alpha=255, gloss=True)
            self._blit_center("CHECK JOURNEY", self.size_body, _tk.T["ink.inv"], tx3 + bw // 2, send_y + 13)
            self._decl_hits.append(("journey_check", (tx3, send_y, bw, self.SEND_H)))
            dx = tx3 + bw + 12
            self._th.pill(dx, send_y, bw, self.SEND_H, r=24, fill=_tk.T["surface.ink"], alpha=235)
            self._blit_center("DISMISS", self.size_body, _tk.T["dink1"], dx + bw // 2, send_y + 13)
            self._decl_hits.append(("dismiss", (dx, send_y, bw, self.SEND_H)))
            return
        self._th.card(tx3, send_y, tw3, self.SEND_H, r=24, fill=_tk.T["surface.ink"],
                      alpha=255 if phase in ("ready", "sending", "sent") else 120)
        if phase == "blocked":
            self._blit_center("BLOCKED", self.size_body, _tk.T["danger"],
                              tx3 + tw3 // 2, send_y + 13)
        elif phase == "sent":
            self._blit_center("\u2605 SENT \u2605", self.size_body, _tk.T["gold1"],
                              tx3 + tw3 // 2, send_y + 13)
        elif phase in ("plan", "failed"):
            self._blit_center("...", self.size_body, _tk.T["dink3"],
                              tx3 + tw3 // 2, send_y + 13)
        else:
            frac = self._hold
            if phase == "sending" and nbulk and self._bulk_prog[1]:
                frac = self._bulk_prog[0] / float(self._bulk_prog[1])   # commit progress
            if frac > 0:                      # the fill sweeps left -> right
                self._th.card(tx3, send_y, max(48, int(tw3 * frac)), self.SEND_H,
                              r=24, fill=_tk.T["accent.deep"],
                              alpha=min(210, 90 + int(120 * frac)))
            if phase == "sending":
                label = ("SENDING %d/%d..." % self._bulk_prog) if nbulk and \
                    self._bulk_prog[1] else "SENDING..."
                lcol = _tk.T["dink0"]
            elif self._holding:
                label, lcol = "KEEP HOLDING...", _tk.T["ink.inv"]
            else:
                label = ("HOLD TO SEND %d" % len(cleared)) if nbulk else "HOLD TO SEND"
                lcol = _tk.T["dink0"]
            self._blit_center(label, self.size_body, lcol,
                              tx3 + tw3 // 2, send_y + 13)
            if phase == "ready" and self._hold < 0.05:
                self._blit("every step undoable", self.size_meta, _tk.T["dink3"],
                           tx3 + tw3 - 148, send_y + 16)
            if phase == "ready":
                self._hold_hit = (tx3, send_y, tw3, self.SEND_H)

    def _blit_center(self, text, size, color, cx, y, max_w=None):
        ent = self._text(text, size, color)
        if ent is None:
            return
        tex, w, h = ent
        if max_w is not None and w > max_w:
            src2 = sdl.Rect(0, 0, max_w, h)
            dst = sdl.Rect(int(cx - max_w // 2), int(y), max_w, h)
            sdl.RenderCopy(self.renderer, tex, ctypes.byref(src2), ctypes.byref(dst))
        else:
            dst = sdl.Rect(int(cx - w // 2), int(y), w, h)
            sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))

    # ---------- tiny draw/text helpers (duplicated per-view by design) ----------

    def _fill(self, x, y, w, h, color):
        sdl.SetRenderDrawColor(self.renderer, color[0], color[1], color[2], 255)
        rect = sdl.Rect(int(x), int(y), int(w), int(h))
        sdl.RenderFillRect(self.renderer, ctypes.byref(rect))

    def _border(self, x, y, w, h, color, px=2):
        sdl.SetRenderDrawColor(self.renderer, color[0], color[1], color[2], 255)
        for i in range(px):
            rect = sdl.Rect(int(x) + i, int(y) + i, int(w) - 2 * i, int(h) - 2 * i)
            sdl.RenderDrawRect(self.renderer, ctypes.byref(rect))

    def _round(self, rect: Rect, radius, color):
        sdl.SetRenderDrawColor(self.renderer, color[0], color[1], color[2], 255)
        r = max(0, min(radius, rect.w // 2, rect.h // 2))
        if r <= 0:
            full = sdl.Rect(rect.x, rect.y, rect.w, rect.h)
            sdl.RenderFillRect(self.renderer, ctypes.byref(full))
            return
        x0, y0, w, h = rect.x, rect.y, rect.w, rect.h
        for sr in (sdl.Rect(x0 + r, y0, w - 2 * r, r),
                   sdl.Rect(x0 + r, y0 + h - r, w - 2 * r, r),
                   sdl.Rect(x0, y0 + r, w, h - 2 * r)):
            sdl.RenderFillRect(self.renderer, ctypes.byref(sr))
        for yy in range(r):
            dy = r - yy - 0.5
            dx_sq = r * r - dy * dy
            if dx_sq <= 0:
                continue
            dx = int(dx_sq ** 0.5)
            if dx <= 0:
                continue
            xl, xr = x0 + r - dx, x0 + w - r
            ty, by = y0 + yy, y0 + h - 1 - yy
            for sr in (sdl.Rect(xl, ty, dx, 1), sdl.Rect(xr, ty, dx, 1),
                       sdl.Rect(xl, by, dx, 1), sdl.Rect(xr, by, dx, 1)):
                sdl.RenderFillRect(self.renderer, ctypes.byref(sr))

    def _skip(self, size):
        font = self._font(size)
        if not font:
            return size
        return sdl.TTF_FontLineSkip(font) or size

    def _text(self, text, size, color):
        if not text:
            return None
        key = (text, size, tuple(color))
        cached = self._text_tex.get(key)
        if cached is not None:
            return cached
        font = self._font(size)
        if not font:
            return None
        surf = sdl.TTF_RenderUTF8_Blended(font, str(text).encode("utf-8"), _color(color))
        if not surf:
            return None
        try:
            tex = sdl.CreateTextureFromSurface(self.renderer, surf)
            if not tex:
                return None
            entry = (tex, surf.contents.w, surf.contents.h)
            self._text_tex[key] = entry
            if len(self._text_tex) > self.TEXT_CACHE_MAX:
                k, (t, _, _) = next(iter(self._text_tex.items()))
                sdl.DestroyTexture(t)
                del self._text_tex[k]
            return entry
        finally:
            sdl.FreeSurface(surf)

    def _blit(self, text, size, color, x, y, max_w=None):
        entry = self._text(text, size, color)
        if entry is None:
            return
        tex, w, h = entry
        if max_w is not None and max_w < w:
            src = sdl.Rect(0, 0, max_w, h)
            dst = sdl.Rect(int(x), int(y), max_w, h)
            sdl.RenderCopy(self.renderer, tex, ctypes.byref(src), ctypes.byref(dst))
        else:
            dst = sdl.Rect(int(x), int(y), w, h)
            sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))

    def _centered(self, rect: Rect, text):
        size = self.size_body
        skip = self._skip(size)
        lines = text.split("\n")
        y = rect.y + (rect.h - len(lines) * skip) // 2
        for i, ln in enumerate(lines):
            ent = self._text(ln, size, _tk.T["ink1"])
            if not ent:
                continue
            tex, w, h = ent
            dst = sdl.Rect(rect.x + (rect.w - w) // 2, y + i * skip, w, h)
            sdl.RenderCopy(self.renderer, tex, None, ctypes.byref(dst))
