#!/usr/bin/env python3
"""Poketch border link -- the poller side of Pillar 2's nav bar.

Owns everything between "a gen3 game is attached with the border viewport
live" and "the layer-shell nav bar is on screen showing the right chrome":

  * resolves the running game's skin cache (crc -> gamecode, same order the
    SkinManager uses, but SDL-free so it can live in the poller thread)
  * writes the daemon's JSON control file /tmp/poketch_border.json
    {chrome, frame, tabs, active} whenever any of it changes
  * starts poketch_border.py --wl when the border viewport is actually live
    (the runemu-fps.sh runtime marker, NOT the armed flag -- the flag only
    says "next launch", the marker says "THIS launch") and stops it when the
    game detaches or the next launch comes up borderless.

The deck view <-> nav `active` sync goes through set_view(); poketch_view
calls it on every view change (user tap, border tap, battle auto-jump), so
the red cursor on the top screen always points at what the bottom deck shows.
"""
import json
import os
import subprocess
import sys
import time

SKINS_ROOT = "/storage/poketch/skins"
CTL_JSON = "/tmp/poketch_border.json"
LIVE_MARKER = "/tmp/poketch_border.applied"   # written by runemu-fps.sh at inject
NAV_TABS = ["WILD", "PARTY", "CARD", "LOG", "MAP"]
VIEW_TO_TAB = {"wild": 0, "party": 1, "trainer": 2, "log": 3, "map": 4}
_WL_LOG = "/tmp/pbwl.log"


def _log(msg):
    try:
        with open("/tmp/poketch.log", "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} border: {msg}\n")
    except OSError:
        pass


def live_viewport():
    """(x, y, w, h) of the game rect if THIS launch injected the border
    viewport, else None. Source of truth = the runemu-fps.sh marker."""
    try:
        with open(LIVE_MARKER) as f:
            parts = f.read().split()
        if len(parts) >= 5:
            return tuple(int(v) for v in parts[1:5])
    except (OSError, ValueError):
        pass
    return None


def find_skin_cache(rom_key):
    """Skin cache dir for {"crc":..., "gamecode":...}, or None. Mirrors
    SkinManager resolution (crc exact first, then gamecode) without SDL."""
    crc = (rom_key or {}).get("crc", "")
    gamecode = ((rom_key or {}).get("gamecode", "") or "").upper()
    by_code = None
    try:
        entries = sorted(os.listdir(SKINS_ROOT))
    except OSError:
        return None
    for d in entries:
        full = os.path.join(SKINS_ROOT, d)
        try:
            with open(os.path.join(full, "manifest.json")) as f:
                man = json.load(f)
        except (OSError, ValueError):
            continue
        if crc and (man.get("crc32") or "").lower() == crc:
            return full
        if gamecode and by_code is None and \
                (man.get("gamecode") or "").upper() == gamecode:
            by_code = full
    return by_code


class BorderLink:
    """Poller-owned Pillar-2 controller: JSON control file + --wl daemon."""

    SPAWN_BACKOFF_S = 5.0                # crash-looping daemon respawn floor

    def __init__(self):
        self._proc = None
        self._spawned_t = 0.0
        self._last = None                # last JSON written (dict)
        self._cache_dir = 0              # 0 = unresolved, None = no cache
        self._rom_key = None
        self.view = "party"              # deck's current view key

    # ------------------------------------------------------------- daemon --

    def _daemon_alive(self):
        return self._proc is not None and self._proc.poll() is None

    def _start_daemon(self):
        if self._daemon_alive():
            return
        if time.time() - self._spawned_t < self.SPAWN_BACKOFF_S:
            return
        self._spawned_t = time.time()
        # sweep orphans first: a daemon from a crashed/previous catalog is in
        # its own session and survives us -- spawning next to it stacks two
        # layer surfaces on the output
        try:
            subprocess.call(["pkill", "-f", "poketch_border.py --wl"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass
        border_py = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "poketch_border.py")
        env = dict(os.environ)
        env.setdefault("XDG_RUNTIME_DIR", "/run/0-runtime-dir")
        env.setdefault("WAYLAND_DISPLAY", "wayland-1")
        try:
            log = open(_WL_LOG, "ab")
        except OSError:
            log = subprocess.DEVNULL
        try:
            self._proc = subprocess.Popen(
                [sys.executable, border_py, "--wl"],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                env=env, start_new_session=True)
            _log(f"wl daemon started pid={self._proc.pid}")
        except OSError as e:
            self._proc = None
            _log(f"wl daemon spawn failed: {e!r}")
        finally:
            if log is not subprocess.DEVNULL:
                log.close()

    def _stop_daemon(self):
        if self._proc is None:
            return
        if self._proc.poll() is None:
            try:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            except OSError:
                pass
            _log("wl daemon stopped")
        self._proc = None

    # ------------------------------------------------------------ control --

    def _write_ctl(self, cfg):
        if cfg == self._last:
            return
        tmp = CTL_JSON + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(cfg, f)
            os.replace(tmp, CTL_JSON)
            self._last = cfg
        except OSError as e:
            _log(f"ctl write failed: {e!r}")

    def _resolve_cache(self, rom_key):
        if rom_key != self._rom_key or self._cache_dir == 0:
            self._rom_key = dict(rom_key or {})
            self._cache_dir = find_skin_cache(rom_key)
        return self._cache_dir

    # ---------------------------------------------------------------- api --

    def update(self, profile, source, rom_key, snap):
        """Called every poller tick (attached or not). Idempotent."""
        want = bool(profile and source == "ra" and profile.get("era") == 3
                    and live_viewport() is not None)
        if not want:
            if self._daemon_alive():
                self._stop_daemon()
            return
        self._start_daemon()
        frame = (snap or {}).get("frame_type") or 1
        self._write_ctl({
            "chrome": self._resolve_cache(rom_key),
            "frame": int(frame),
            "tabs": NAV_TABS,
            "active": VIEW_TO_TAB.get(self.view, 0),
        })

    def set_view(self, view_key):
        """Deck view changed -> repaint the nav cursor immediately."""
        self.view = view_key
        if self._last is not None and self._daemon_alive():
            cfg = dict(self._last)
            cfg["active"] = VIEW_TO_TAB.get(view_key, 0)
            self._write_ctl(cfg)

    def stop(self):
        self._stop_daemon()
        self._last = None
        self._cache_dir = 0
        self._rom_key = None