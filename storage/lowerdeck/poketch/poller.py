#!/usr/bin/env python3
"""Poketch poller -- background thread that finds the running Pokemon game,
decodes its live RAM ~1/s, and raises events (shiny / egg / repel / new-dex).

Runs whether or not the deck page is visible, so shiny alerts fire even during
DS games (DraStic owns both screens; alerts go through the mako toast that
already paints OVER games -- the proven cheevos path via ra_toast.py).

Usage (from the deck page / catalog):
    p = PoketchPoller(haptic=cat._haptic_play_or_None)
    p.start()            # idempotent
    p.snapshot           # latest decoded snapshot dict (or None)
    p.session            # encounter counters for this game session
    p.stop()
"""
import json
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import maprender
import pokemath
import registry
import touchconv
from border_link import BorderLink, find_skin_cache
from decoders import decode, map_grid_gen3
from encounters import AreaIndex
from readers import RAClient, DrasticGate

ART = "/storage/palpark/art"
# the encounter LOG persists per ROM (2026-07-19: it's a journal, not a
# session stat) -- keyed by crc (RA) / gamecode (DS), reloaded on attach
LOG_DIR = "/storage/poketch/logs"
LOG_MAX = 150
MAP_DIR = "/storage/poketch/maps"       # real-tile map PNGs, lazy-baked per ROM
OW_DIRNAME = "ow"                        # OW sprite PNGs cached under MAP_DIR/<crc>
GBA_ROMS = "/storage/roms/gba"          # ROM root for the direct-file fast bake
# Live MAP overlay flag reads (FR/LG). SaveBlock1.flags[] holds the general
# event-flag bitfield; a hidden item is collected / a trainer is beaten when its
# flag bit is set. Offsets are pokefirered struct constants (global.h /
# constants/flags.h, verified 2026-07-19) -- gated on the FR/LG tile_enc chase,
# which is the same gate the map itself uses, so they never fire on Emerald.
SB1_FLAGS_OFF = 0x0EE0                   # SaveBlock1.flags[] byte offset
FLAGS_BYTES = 0x140                      # covers flags 0..0x9FF (past trainers)
FLAG_HIDDEN_ITEMS_START = 0x3E8          # got = flag(0x3E8 + hiddenItemId)
TRAINER_FLAGS_START = 0x500             # beaten = flag(0x500 + trainerId)
# RetroArch content history (top entry = the running content, full path). The
# location moves across ROCKNIX/RA builds -- ROCKNIX points playlist_directory
# at ~/playlists and keeps history under builtin/; older layouts use the config
# dir. First that parses wins.
RA_HISTORY_PATHS = (
    "/storage/playlists/builtin/content_history.lpl",
    "/storage/.config/retroarch/content_history.lpl",
    "/storage/.config/retroarch/playlists/content_history.lpl",
    "/storage/playlists/content_history.lpl",
)


def _ra_history_top(path):
    """Absolute path of RetroArch's most-recent content (its history's first
    item), or None. Handles both the modern JSON .lpl and the legacy 6-line
    text format. zip content keeps its `#member` suffix for the reader."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read()          # history is RA-capped (~100 entries), small
    except OSError:
        return None
    head = head.lstrip()
    if head.startswith("{"):
        try:
            items = json.loads(head).get("items") or []
            return (items[0].get("path") or "").strip() or None
        except (ValueError, TypeError, IndexError):
            return None
    # legacy: line 1 = path, then label/core/... in 6-line records
    line = head.split("\n", 1)[0].strip()
    return line or None
_TOAST = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "ra_toast.py")
if not os.path.exists(_TOAST):
    _TOAST = "/storage/lowerdeck/ra_toast.py"


def _log(msg):
    try:
        with open("/tmp/poketch.log", "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except OSError:
        pass


class PoketchPoller:
    POLL_S = 1.2
    BATTLE_POLL_S = 0.7
    MAP_POLL_S = 0.45           # MAP view open: track the walking player smoothly

    def __init__(self, haptic=None, toast=True):
        self._haptic = haptic          # callable(name) or None
        self._toast_enabled = toast
        self._thread = None
        self._stop = threading.Event()
        self.snapshot = None           # latest good snapshot | None
        self.profile = None
        self.source = ""               # "ra" | "ds" | ""
        self.rom_key = {}              # {"crc": 8-hex|"", "gamecode": ""|4ch}
        self.session = self._fresh_session()
        self._ra = None
        self._ds = DrasticGate()
        self._prev = {}                # event edge-detection state
        self._probe_logged = False
        # total touch conversion (top-screen taps -> dpad+A); arms itself only
        # on era-3 RA profiles that carry a "touch" block
        self._touch_conv = touchconv.TouchConverter()
        # Pillar 2: nav bar over the game's letterbox border (JSON + daemon)
        self.border = BorderLink()
        # per-ROM wild-encounter tables (skin cache encounters.json)
        self._area = None                  # AreaIndex | None
        self._area_key = None              # rom_key it was built for
        # MAP view minimap cache (built only while the deck shows MAP)
        self._deck_view = ""
        self._map_grid = None              # decoders.map_grid_gen3 result
        self._map_key = None               # (map_group, map_id) it covers
        self._map_retry = 0.0              # failed-build backoff
        self._log_key = None               # ROM key the loaded log belongs to
        self._baking = False               # one real-tile map bake at a time
        self._bake_off = {}                # (group,map) -> retry-after epoch
        self._map_events = None            # maprender.read_map_events result
        self._map_events_key = None        # (map_group, map_id) it covers
        self._ow_baking = False            # one OW-sprite bake pass at a time
        self._ow_off = 0.0                 # failed OW-sprite bake backoff epoch

    # ---------------------------------------------------------- deck sync --

    def set_deck_view(self, view_key):
        """poketch_view reports every view change so the top-screen nav
        cursor tracks the bottom deck (and MAP builds its grid on entry)."""
        self._deck_view = view_key
        self.border.set_view(view_key)

    def set_nav_cb(self, cb):
        """cb(panel_x, panel_w) fired when a top-screen tap lands in the
        border nav band (touchconv routes it there instead of the game)."""
        self._touch_conv.nav_cb = cb

    def press_back(self):
        """Border BACK cell -> inject the game's B button."""
        self._touch_conv.press_back()

    def save_available(self):
        """True when the deck may offer its SAVE button (FR/LG armed)."""
        return self._touch_conv.save_available()

    def saving(self):
        """True while a conversion/save sequence is in flight (label flip)."""
        return self._touch_conv._busy.is_set()

    def request_save(self):
        """Deck SAVE button -> touchconv's fully-gated save sequence."""
        return self._touch_conv.request_save()

    # ---------------------------------------------------------------- api --

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        _log("poller start (pid %d)" % os.getpid())
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="poketch-poller")
        self._thread.start()

    def stop(self):
        self._stop.set()
        self.snapshot = None
        self.profile = None
        self.rom_key = {}
        self._ds.detach()
        self._touch_conv.stop()
        self.border.stop()
        self._area = None
        self._area_key = None
        self.session = self._fresh_session()
        self._log_key = None               # reattach reloads the ROM's journal
        self._prev = {}

    def active(self):
        return self.profile is not None and self.snapshot is not None

    # ------------------------------------------------------------ session --

    @staticmethod
    def _fresh_session():
        return {"started": time.time(), "encounters": 0, "species_seen": {},
                "chain_species": 0, "chain_len": 0, "shinies": 0,
                "log": []}      # log: newest-first [(t, dex, shiny, level)]

    # -- encounter LOG persistence (per ROM; the journal outlives the session)

    def _log_rom(self):
        """Stable per-ROM key for the journal file, or None if not attached."""
        k = self.rom_key.get("crc") or self.rom_key.get("gamecode")
        return k or None

    def _log_path(self, key):
        return os.path.join(LOG_DIR, "%s.json" % key)

    def _load_log(self):
        """On attach (or ROM change), reload this ROM's saved encounter log
        into the live session so it survives relaunches + catalog restarts.
        Session STATS stay session-scoped (they drive the WILD rate strip);
        only the journal is durable."""
        key = self._log_rom()
        if not key or key == self._log_key:
            return
        self._log_key = key
        rows = []
        try:
            with open(self._log_path(key), encoding="utf-8") as f:
                data = json.load(f)
            for r in (data.get("log") or [])[:LOG_MAX]:
                if isinstance(r, list) and len(r) == 4:
                    rows.append([float(r[0]), int(r[1]), bool(r[2]), int(r[3])])
        except (OSError, ValueError, TypeError):
            rows = []
        self.session["log"] = rows
        if rows:
            _log(f"loaded {len(rows)} log entries for {key}")

    def _persist_log(self):
        """Write the journal after an encounter is appended. Tiny file, atomic
        rename so a power-yank can't truncate it; never throws into the poll."""
        key = self._log_key
        if not key:
            return
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            path = self._log_path(key)
            rows = [list(r) for r in self.session["log"][:LOG_MAX]]
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"log": rows}, f)
            os.replace(tmp, path)
        except OSError as e:
            _log(f"log persist failed: {e!r}")

    # -------------------------------------------------------------- loop ---

    def _run(self):
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as e:
                _log(f"tick error: {e!r}")
            if (self.snapshot or {}).get("in_battle"):
                dt = self.BATTLE_POLL_S
            elif self._deck_view == "map":
                dt = self.MAP_POLL_S       # follow the walking player smoothly
            else:
                dt = self.POLL_S
            self._stop.wait(dt)

    def _attach(self):
        """Find a running Pokemon game. Sets self.profile/source; returns reader fn."""
        # DraStic first (it's unambiguous), then RetroArch.
        if self._ds.alive() or self._ds.attach():
            prof = registry.resolve_ds(self._ds.gamecode, self._ds.rom_path())
            if prof:
                self.profile = prof
                self.source = "ds"
                self.rom_key = {"crc": "", "gamecode": self._ds.gamecode or ""}
                return lambda addr, n: self._ds.read_bus(addr, n)
            self._ds.detach()
        if self._ra is None:
            self._ra = RAClient()
        st = self._ra.get_status()
        if st and st.get("state") in ("PLAYING", "PAUSED"):
            prof = registry.resolve_ra(st)
            if prof:
                self.profile = prof
                self.source = "ra"
                crc = (st.get("crc32") or "").lower().replace("0x", "")
                self.rom_key = {"crc": crc.rjust(8, "0") if crc else "",
                                "gamecode": ""}
                era = prof.get("era", 1)
                if era == 3:
                    return lambda addr, n: self._ra.read_bus(addr, n)
                return lambda addr, n: self._ra.read_wram(addr, n)
        self.profile = None
        self.source = ""
        return None

    def _tick(self):
        read = self._attach()
        state = "detached" if read is None else \
            f"attached:{(self.profile or {}).get('id')}"
        if state != self._prev.get("_attach_state"):
            _log(f"attach state -> {state}")
            self._prev["_attach_state"] = state
        self._touch_conv.ensure(self.profile, self.source)
        if read is None:
            self.border.update(None, "", {}, None)
            if self.snapshot is not None:
                self.snapshot = None
                self.session = self._fresh_session()
                self._log_key = None       # reattach reloads the journal
                self._prev = {}
            return
        self._load_log()                   # restore this ROM's journal on attach
        snap = decode(read, self.profile)
        if not snap.get("ok"):
            if self._prev.get("_decode_state") != "bad":
                _log(f"decode not ok: {snap.get('why', '?')}")
                self._prev["_decode_state"] = "bad"
            self.snapshot = None
            return
        self._prev["_decode_state"] = "ok"
        # sanity probe -> verified persistence (esp. for rom hacks)
        if not self.profile.get("verified") and self._sane(snap):
            registry.mark_verified(self.profile.get("vkey", self.profile["id"]),
                                   True)
            self.profile["verified"] = True
            snap["verified"] = True
            _log(f"profile {self.profile['id']} live-verified "
                 f"({self.profile.get('label')})")
        snap["t"] = time.time()
        snap["source"] = self.source
        self._attach_area(snap)
        self._attach_map(snap, read)
        self._events(snap)
        self.snapshot = snap
        self.border.update(self.profile, self.source, self.rom_key, snap)

    def _attach_map(self, snap, read):
        """Feed the MAP view while it's open. Attach BOTH surfaces the deck can
        show: the live collision block grid (block mode + the pixel-mode
        fallback while a bake runs) AND a REAL-TILE PNG baked once per map from
        the ROM's own tilesets (pixel mode). Both are poller-cached per map, so
        toggling modes is instant. Every other view pays nothing."""
        if self._deck_view != "map" or snap.get("era") != 3 \
                or self.source != "ra":
            return
        te = (self.profile.get("addrs") or {}).get("tile_enc")
        if not isinstance(te, dict):
            return
        ow = snap.get("overworld") or {}
        key = (ow.get("map_group"), ow.get("map_id"))
        if key[0] is None or key[1] is None:
            return
        if key != self._map_key:
            self._map_key = key
            self._map_grid = None
            self._map_retry = 0.0

        # block grid: both the block-mode surface AND the pixel-mode fallback
        # until the PNG is baked. Built once per map, then cached.
        if self._map_grid is None and time.time() >= self._map_retry:
            self._map_grid = map_grid_gen3(read, te)
            if self._map_grid is None:
                self._map_retry = time.time() + 4.0
        if self._map_grid:
            snap["map_grid"] = self._map_grid

        # real-tile PNG (pixel mode): cached -> attach; else kick one bake.
        crc = self.rom_key.get("crc") or ""
        if crc:
            png = os.path.join(MAP_DIR, crc, "%d.%d.png" % key)
            if os.path.isfile(png):
                snap["map_png"] = png
            else:
                self._ensure_map_bake(read, te, key, png)

        # live overlays: trainers / hidden items / warps (ROM-static tables +
        # live got/beaten flags). Tables cached per map; flags re-read each tick.
        self._attach_map_events(snap, read, te, key)
        # real ROM sprites for the overlay markers (item ball / trainers / HM
        # objects) -- baked once per graphicsId, attached as a gfx->png map.
        self._attach_ow_sprites(snap, read)

    def _attach_map_events(self, snap, read, te, key):
        """Attach snap["map_events"] = the map's TRAINERS / hidden ITEMS / WARPS,
        each annotated with its live collected/beaten state. The static event
        tables (from ROM) are cached per map; the flag bitfield is a single bulk
        read per tick (cheap) so beaten/collected flip the instant they change.
        FR/LG only -- rides the tile_enc gate. Never raises into the poll."""
        try:
            if key != self._map_events_key:
                self._map_events_key = key
                self._map_events = maprender.read_map_events(
                    read, te["map_header"])
            ev = self._map_events
            if not ev:
                return
            # live flag bitfield (collected items / beaten trainers)
            flags = b""
            A = self.profile.get("addrs") or {}
            sb1 = None
            if "saveblock1_ptr" in A:
                p = read(A["saveblock1_ptr"], 4)
                sb1 = int.from_bytes(p, "little") if p and len(p) == 4 else None
            elif "saveblock1" in A:
                sb1 = A["saveblock1"]
            if sb1 and 0x02000000 <= sb1 < 0x02040000:
                flags = read(sb1 + SB1_FLAGS_OFF, FLAGS_BYTES) or b""

            def _flag(fid):
                i = fid >> 3
                return i < len(flags) and bool(flags[i] & (1 << (fid & 7)))

            for it in ev["items"]:
                # hidden items key off FLAG_HIDDEN_ITEMS_START + id; a visible
                # pokeball ObjectEvent uses its OWN flagId (set once picked up).
                if it.get("hidden"):
                    it["got"] = _flag(FLAG_HIDDEN_ITEMS_START + it["flag"])
                else:
                    it["got"] = bool(it["flag"]) and _flag(it["flag"])
            for tr in ev["trainers"]:
                tr["beaten"] = _flag(TRAINER_FLAGS_START + tr["tid"]) \
                    if "tid" in tr else None
            snap["map_events"] = ev
        except Exception as e:
            _log(f"map events error: {e!r}")

    def _attach_ow_sprites(self, snap, read):
        """Bake + attach the map's overworld object SPRITES (real ROM assets) for
        the overlay markers: the item-ball pickup (gfx 0x5C), each trainer's OWN
        overworld graphic, and the HM field objects (cut tree / rock / boulder).
        Sprites are UNCOMPRESSED + symbol-located, so they come from ROM via the
        ow_sprites addrs (FR/LG only). One PNG per graphicsId, keyed by crc;
        snap["ow_sprites"] maps graphicsId -> its cached PNG so the view draws the
        game's own sprite instead of a colored box. Never raises into the poll."""
        try:
            A = self.profile.get("addrs") or {}
            ow = A.get("ow_sprites")
            crc = self.rom_key.get("crc") or ""
            ev = self._map_events
            if not (isinstance(ow, dict) and crc and ev):
                return
            want = set()
            if any(it.get("ball") for it in ev.get("items", [])):
                want.add(maprender.GFX_ITEM_BALL)
            for e in ev.get("trainers", []) + ev.get("hm", []):
                g = e.get("gfx")
                if isinstance(g, int):
                    want.add(g)
            if not want:
                return
            outdir = os.path.join(MAP_DIR, crc, OW_DIRNAME)
            paths, missing = {}, []
            for g in want:
                p = os.path.join(outdir, "gfx_%02x.png" % g)
                if os.path.isfile(p):
                    paths[g] = p
                else:
                    missing.append((g, p))
            if missing and not self._ow_baking and time.time() >= self._ow_off:
                self._bake_ow_sprites(read, ow, missing)
            if paths:
                snap["ow_sprites"] = paths
        except Exception as e:
            _log(f"ow sprites error: {e!r}")

    def _bake_ow_sprites(self, read, ow_addrs, missing):
        """Decode the missing OW sprites off the poll thread. Prefer the fast
        ROM-file reader (sprites are ROM-static); fall back to a FRESH RAClient
        socket (never the poll's, which the poll thread owns). A failed pass
        backs off so we don't spin. One pass in flight."""
        crc = self.rom_key.get("crc") or ""
        rom_file = self._resolve_rom_file() if self.source == "ra" else None
        self._ow_baking = True

        def worker():
            ok = True
            try:
                reader = maprender.rom_file_reader(rom_file, crc) \
                    if rom_file else None
                if reader is None:
                    reader = RAClient().read_bus     # own socket, slow path
                for g, p in missing:
                    if maprender.bake_ow_sprite(reader, ow_addrs, p, g) is None:
                        ok = False
            finally:
                if not ok:
                    self._ow_off = time.time() + 30.0
                self._ow_baking = False

        threading.Thread(target=worker, daemon=True,
                         name="poketch-owbake").start()

    def _ensure_map_bake(self, read, te, key, png):
        """Kick a ONE-TIME background render of this map from ROM tiles. Off the
        poll thread; one bake in flight; failed maps back off so we don't spin.

        SPEED: prefer reading the ROM FILE directly (unzip once, mmap) -- the
        lazy netcmd read is ~1KB/chunk = ~26s for a big route; the file is
        near-instant and is the prerequisite for a first-launch prebake-all
        pass. render_map takes a generic read(addr,n), so a ROM-file reader
        (addr - 0x08000000) is the SAME decode path. The file is crc-GATED
        against the running content, so a wrong ROM can never bake a bad map;
        if resolution/crc fails we fall back to the live RAClient bus read."""
        if self._baking or time.time() < self._bake_off.get(key, 0.0):
            return
        mh = read(te["map_header"], 4)                 # gMapHeader -> mapLayout
        layout = int.from_bytes(mh, "little") if mh else 0
        if not (0x08000000 <= layout < 0x0A000000):
            self._bake_off[key] = time.time() + 8.0
            return
        crc = self.rom_key.get("crc") or ""
        rom_file = self._resolve_rom_file() if self.source == "ra" else None
        self._baking = True

        def worker():
            try:
                reader = maprender.rom_file_reader(rom_file, crc) \
                    if rom_file else None
                if reader is None:
                    reader = RAClient().read_bus       # own socket, slow path
                if not maprender.bake(reader, layout, png):
                    self._bake_off[key] = time.time() + 30.0
            finally:
                self._baking = False

        threading.Thread(target=worker, daemon=True,
                         name="poketch-mapbake").start()

    def _resolve_rom_file(self):
        """Best-effort absolute path to the running GBA ROM file (for the fast
        ROM-file bake). RetroArch's content history first (its top entry is the
        running content, full path incl. zip#member), then the romindex file
        name under the gba roms root. None if nothing resolves -- the caller
        falls back to the netcmd read. Never raises."""
        try:
            for path in RA_HISTORY_PATHS:
                p = _ra_history_top(path)
                if p and os.path.isfile(p.split("#", 1)[0]):
                    return p
        except Exception:
            pass
        try:
            crc = self.rom_key.get("crc") or ""
            hit = registry.romindex().get("roms", {}).get(crc) or {}
            fn = hit.get("file")
            if fn:
                cand = os.path.join(GBA_ROMS, fn)
                if os.path.isfile(cand):
                    return cand
        except Exception:
            pass
        return None

    def _attach_area(self, snap):
        """snap["area"] = this map's wild encounters (from the skin cache's
        ROM-extracted tables). Absent cache / map -> no key, deck copes."""
        key = (self.rom_key.get("crc", ""), self.rom_key.get("gamecode", ""))
        if self._area is None or key != self._area_key:
            self._area_key = key
            self._area = AreaIndex(find_skin_cache(self.rom_key))
            if self._area.ok:
                _log("area encounter tables loaded")
        ow = snap.get("overworld") or {}
        area = self._area.for_map(ow.get("map_group"), ow.get("map_id"))
        if area:
            snap["area"] = area

    @staticmethod
    def _sane(snap):
        party = snap.get("party", [])
        if not party:
            return False
        for m in party:
            if not (1 <= m["dex"] <= 905 and 1 <= m["level"] <= 100
                    and m["hp"] <= m["max_hp"] and m["max_hp"] <= 999):
                return False
        return True

    # ------------------------------------------------------------- events --

    def _events(self, snap):
        prev = self._prev
        s = self.session

        # encounter edge
        was = prev.get("in_battle", False)
        now = snap.get("in_battle", False)
        enemy = (snap.get("enemy") or [None])[0]
        if now and not was and enemy:
            s["encounters"] += 1
            dex = enemy["dex"]
            s["species_seen"][dex] = s["species_seen"].get(dex, 0) + 1
            if s["chain_species"] == dex:
                s["chain_len"] += 1
            else:
                s["chain_species"] = dex
                s["chain_len"] = 1
            s["log"].insert(0, [snap["t"], dex, enemy.get("shiny", False),
                                enemy.get("level", 0)])
            del s["log"][LOG_MAX:]
            self._persist_log()             # journal survives relaunches
            if enemy.get("shiny"):
                s["shinies"] += 1
                self._alert_shiny(enemy)
        # shiny appearing later in the same battle (roamer switch-in etc.)
        if now and enemy and enemy.get("shiny") and \
                prev.get("enemy_pid") != enemy.get("pid"):
            if was:      # not already handled by the encounter edge above
                s["shinies"] += 1
                self._alert_shiny(enemy)
        prev["enemy_pid"] = enemy.get("pid") if enemy else None
        prev["in_battle"] = now

        # egg ready edge
        egg = snap.get("daycare", {}).get("egg_ready", False)
        if egg and not prev.get("egg", False):
            self._toast("", "Day Care", "An EGG is waiting at the Day Care!")
            self._buzz("success")
        prev["egg"] = egg

        # repel expiry edge
        rep = snap.get("overworld", {}).get("repel")
        if rep is not None:
            if prev.get("repel", 0) > 0 and rep == 0:
                self._toast("", "Repel", "Repel wore off.")
            prev["repel"] = rep

        # "would be NEW" marker for the battle view (species not yet caught)
        if enemy:
            enemy["chain"] = s["chain_len"] if s["chain_species"] == enemy["dex"] \
                else 1

    def _alert_shiny(self, mon):
        icon = os.path.join(ART, "icons", "shiny", f"{mon['dex']}.png")
        self._toast(icon, "SHINY!",
                    f"A shiny {mon['name']} appeared! (Lv {mon['level']})",
                    ms=10000)
        self._buzz("achievement")
        _log(f"SHINY {mon['name']} dex={mon['dex']} pid={mon.get('pid')}")

    def _toast(self, icon, title, body, ms=6000):
        if not self._toast_enabled:
            return
        try:
            subprocess.Popen(
                [sys.executable, _TOAST, icon or "", title, body, str(ms)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
        except OSError as e:
            _log(f"toast failed: {e!r}")

    def _buzz(self, name):
        if self._haptic:
            try:
                self._haptic(name)
            except Exception:
                pass