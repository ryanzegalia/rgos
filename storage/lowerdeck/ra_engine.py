# SPDX-License-Identifier: GPL-2.0-or-later
# ra_engine.py -- RetroAchievements EVALUATION ENGINE for DraStic (RGStic).
#
# DraStic has no rcheevos. This engine adds it from the OUTSIDE: it runs as a
# daemon thread inside ra_proxy.py's process, self-discovers the live DraStic
# process, locates the emulated DS Main RAM via the proven header-mirror "gate"
# (no injection, no offsets -- reads /proc/<pid>/mem), and drives rcheevos'
# rc_client (via ctypes against librcheevos.so) once per frame. When an
# achievement triggers, rc_client submits the unlock to the RA account AND we
# write it into the shared STATE.unlocks, which the EXISTING catalog.py toast +
# achievements_view page consume with zero UI changes.
#
# Design notes:
#   * rc_client owns the wire protocol (hash->gameid->patch->startsession->award
#     incl. the award validation hash) -- we never hand-roll it.
#   * Server calls are driven SYNCHRONOUSLY: our server-call callback performs the
#     HTTP inline and invokes rc_client's completion callback before returning, so
#     begin_login / begin_load_game complete within the call (no async machinery).
#   * The read_memory callback serves DS System RAM (RA 0x000000-0x3FFFFF -> hw
#     0x02000000) from a 4 MB snapshot taken once per frame -- so rcheevos' many
#     per-frame peeks are pure in-process memmoves, not syscalls. (Data TCM,
#     RA 0x1000000.., is not served in v1 -- rare in DS sets.)
#   * Softcore for v1 (savestates via the overlay + approximate external cadence
#     make hardcore unsafe until validated).

import ctypes
import fcntl
import glob
import os
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

LIB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "librcheevos.so")
PEEK_LIB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "librgstic_peek.so")

# ---- DS / rcheevos constants ----
RC_CONSOLE_NINTENDO_DS = 18
DS_MAIN_RAM_SIZE = 0x00400000          # 4 MB System RAM
HDR_PHYS_OFF = 0x003FFE00              # header mirror offset inside the 4 MB buffer
HDR_LEN = 0x160
RC_OK = 0
RC_NO_GAME_LOADED = -29                # rc_client load callback code for an unknown ROM hash
RC_CLIENT_EVENT_ACHIEVEMENT_TRIGGERED = 1
RC_CLIENT_EVENT_SERVER_ERROR = 16
RC_CLIENT_EVENT_DISCONNECTED = 17
RC_CLIENT_EVENT_RECONNECTED = 18
RC_CLIENT_ACHIEVEMENT_CATEGORY_CORE = 1 << 0
RC_CLIENT_ACHIEVEMENT_LIST_GROUPING_LOCK_STATE = 0
RC_CLIENT_ACHIEVEMENT_UNLOCKED_HARDCORE = 1 << 1
RC_API_SERVER_RESPONSE_CLIENT_ERROR = -1

FRAME_HZ = 30.0                        # eval cadence (tuning knob; DS is 60fps)
RGSTIC_VERSION = "0.1"                 # numeric; RA User-Agent rule (semver, must increase)


def _log(msg):
    line = f"[ra-engine] {msg}"
    print(line, file=sys.stderr, flush=True)
    # catalog spawns ra_proxy with stderr->DEVNULL, so also tee to a file for diagnosis
    try:
        with open("/tmp/ra_engine.log", "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ============================================================================
# ctypes structs / callback types  (layouts verified against rcheevos headers,
# commit 2ac45d3; aarch64 LP64, RC_CCONV == cdecl == default)
# ============================================================================

class rc_api_request_t(ctypes.Structure):
    # We only ever READ url/post_data/content_type from a pointer rcheevos owns;
    # the trailing rc_buffer_t is not declared (never accessed).
    _fields_ = [
        ("url", ctypes.c_char_p),
        ("post_data", ctypes.c_char_p),
        ("content_type", ctypes.c_char_p),
    ]


class rc_api_server_response_t(ctypes.Structure):
    _fields_ = [
        ("body", ctypes.c_char_p),
        ("body_length", ctypes.c_size_t),
        ("http_status_code", ctypes.c_int),
    ]


class rc_client_game_t(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint32),
        ("console_id", ctypes.c_uint32),
        ("title", ctypes.c_char_p),
        ("hash", ctypes.c_char_p),
        ("badge_name", ctypes.c_char_p),
        ("badge_url", ctypes.c_char_p),
    ]


class rc_client_achievement_t(ctypes.Structure):
    _fields_ = [
        ("title", ctypes.c_char_p),
        ("description", ctypes.c_char_p),
        ("badge_name", ctypes.c_char * 8),
        ("measured_progress", ctypes.c_char * 24),
        ("measured_percent", ctypes.c_float),
        ("id", ctypes.c_uint32),
        ("points", ctypes.c_uint32),
        ("unlock_time", ctypes.c_int64),     # time_t (8 bytes on aarch64)
        ("state", ctypes.c_uint8),
        ("category", ctypes.c_uint8),
        ("bucket", ctypes.c_uint8),
        ("unlocked", ctypes.c_uint8),
        ("rarity", ctypes.c_float),
        ("rarity_hardcore", ctypes.c_float),
        ("type", ctypes.c_uint8),
        ("badge_url", ctypes.c_char_p),
        ("badge_locked_url", ctypes.c_char_p),
    ]


class rc_client_achievement_bucket_t(ctypes.Structure):
    _fields_ = [
        ("achievements", ctypes.POINTER(ctypes.POINTER(rc_client_achievement_t))),
        ("num_achievements", ctypes.c_uint32),
        ("label", ctypes.c_char_p),
        ("subset_id", ctypes.c_uint32),
        ("bucket_type", ctypes.c_uint8),
    ]


class rc_client_achievement_list_t(ctypes.Structure):
    _fields_ = [
        ("buckets", ctypes.POINTER(rc_client_achievement_bucket_t)),
        ("num_buckets", ctypes.c_uint32),
    ]


class rc_client_event_t(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("achievement", ctypes.POINTER(rc_client_achievement_t)),
        ("leaderboard", ctypes.c_void_p),
        ("leaderboard_tracker", ctypes.c_void_p),
        ("leaderboard_scoreboard", ctypes.c_void_p),
        ("server_error", ctypes.c_void_p),
        ("subset", ctypes.c_void_p),
    ]


# callback function types
RC_READ_MEMORY = ctypes.CFUNCTYPE(
    ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint8),
    ctypes.c_uint32, ctypes.c_void_p)
RC_SERVER_CALLBACK = ctypes.CFUNCTYPE(
    None, ctypes.POINTER(rc_api_server_response_t), ctypes.c_void_p)
RC_SERVER_CALL = ctypes.CFUNCTYPE(
    None, ctypes.POINTER(rc_api_request_t), RC_SERVER_CALLBACK,
    ctypes.c_void_p, ctypes.c_void_p)
RC_CLIENT_CALLBACK = ctypes.CFUNCTYPE(
    None, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p)
RC_EVENT_HANDLER = ctypes.CFUNCTYPE(
    None, ctypes.POINTER(rc_client_event_t), ctypes.c_void_p)


def _bind(lib):
    """Declare arg/return types for the librcheevos symbols we call."""
    lib.rc_client_create.restype = ctypes.c_void_p
    lib.rc_client_create.argtypes = [RC_READ_MEMORY, RC_SERVER_CALL]
    lib.rc_client_destroy.argtypes = [ctypes.c_void_p]
    lib.rc_client_set_event_handler.argtypes = [ctypes.c_void_p, RC_EVENT_HANDLER]
    lib.rc_client_set_hardcore_enabled.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.rc_client_set_host.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.rc_client_begin_login_with_token.restype = ctypes.c_void_p
    lib.rc_client_begin_login_with_token.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p,
        RC_CLIENT_CALLBACK, ctypes.c_void_p]
    lib.rc_client_begin_load_game.restype = ctypes.c_void_p
    lib.rc_client_begin_load_game.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, RC_CLIENT_CALLBACK, ctypes.c_void_p]
    lib.rc_client_unload_game.argtypes = [ctypes.c_void_p]
    lib.rc_client_is_game_loaded.restype = ctypes.c_int
    lib.rc_client_is_game_loaded.argtypes = [ctypes.c_void_p]
    lib.rc_client_do_frame.argtypes = [ctypes.c_void_p]
    lib.rc_client_idle.argtypes = [ctypes.c_void_p]
    lib.rc_client_get_game_info.restype = ctypes.POINTER(rc_client_game_t)
    lib.rc_client_get_game_info.argtypes = [ctypes.c_void_p]
    lib.rc_client_create_achievement_list.restype = ctypes.POINTER(rc_client_achievement_list_t)
    lib.rc_client_create_achievement_list.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.rc_client_destroy_achievement_list.argtypes = [ctypes.POINTER(rc_client_achievement_list_t)]
    lib.rc_hash_generate_from_buffer.restype = ctypes.c_int
    lib.rc_hash_generate_from_buffer.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t]
    lib.rc_error_str.restype = ctypes.c_char_p
    lib.rc_error_str.argtypes = [ctypes.c_int]


# ============================================================================
# The "gate": locate live DS Main RAM from outside the DraStic process.
# (Ported from rgstic/tools/ds_ram_gate.py -- the PROVEN primitive.)
# ============================================================================

def _crc16_modbus(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if (crc & 1) else (crc >> 1)
    return crc & 0xFFFF


def _looks_like_ds_header(buf):
    if len(buf) < HDR_LEN:
        return False
    stored = struct.unpack_from("<H", buf, 0x15E)[0]
    if stored in (0x0000, 0xFFFF):
        return False
    return _crc16_modbus(buf[:0x15E]) == stored


def _find_drastic_pid():
    """The emulator's comm IS 'drastic'; wrappers (start_drastic.sh, runemu) only
    mention it in cmdline. Match comm exactly, like ra_proxy._proc_match_comm."""
    for comm_path in glob.glob("/proc/[0-9]*/comm"):
        try:
            if open(comm_path).read().strip() == "drastic":
                return int(comm_path.split("/")[2])
        except OSError:
            continue
    return None


def _rom_path_of(pid):
    try:
        args = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
    except OSError:
        return None
    for a in args:
        s = a.decode("utf-8", "replace")
        if s.lower().endswith((".nds", ".zip", ".7z", ".rar")):
            return s
    return None


def _load_rom_bytes(path):
    """Raw .nds bytes (decompressing a .zip), for hashing + the header needle."""
    try:
        if path.lower().endswith(".nds"):
            with open(path, "rb") as f:
                return f.read()
        if path.lower().endswith(".zip"):
            import zipfile
            zf = zipfile.ZipFile(path)
            inner = next((n for n in zf.namelist() if n.lower().endswith(".nds")), None)
            if inner:
                return zf.read(inner)
    except Exception as e:
        _log(f"rom read {path}: {e!r}")
    return None


def _anon_rw_regions(pid, min_size):
    out = []
    try:
        lines = open(f"/proc/{pid}/maps").read().splitlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split()
        if len(parts) < 5:
            continue
        rng, perm = parts[0], parts[1]
        path = parts[5] if len(parts) >= 6 else ""
        if "rw" not in perm:
            continue
        is_anon = (not path) or path == "[heap]"
        is_emu_shm = "drastic_mapped_memory.dat" in path   # main RAM (not _vram)
        if not (is_anon or is_emu_shm):
            continue
        a, b = (int(x, 16) for x in rng.split("-"))
        if (b - a) >= min_size:
            out.append((a, b))
    return out


def _pread_all(fd, addr, size):
    out = bytearray()
    while size > 0:
        try:
            d = os.pread(fd, min(size, 0x100000), addr)
        except OSError:
            break
        if not d:
            break
        out += d
        addr += len(d)
        size -= len(d)
    return bytes(out)


def _find_base(fd, pid, rom_bytes):
    """Return the process VA where DS Main RAM (hw 0x02000000) begins, by locating
    the self-validating cart-header mirror at +0x3FFE00. None if not yet present."""
    needle = rom_bytes[0x00:0x40]
    gamecode = rom_bytes[0x0C:0x10]
    for (a, b) in _anon_rw_regions(pid, DS_MAIN_RAM_SIZE):
        data = _pread_all(fd, a, b - a)
        pos = 0
        while True:
            i = data.find(needle, pos)
            if i < 0:
                break
            pos = i + 1
            if i - HDR_PHYS_OFF < 0:
                continue
            win = data[i:i + HDR_LEN]
            if not _looks_like_ds_header(win):
                continue
            if win[0x0C:0x10] != gamecode:
                continue
            return a + (i - HDR_PHYS_OFF)
    return None


# ============================================================================
# Engine
# ============================================================================

class RAEngine:
    def __init__(self, state, cfg):
        self.state = state
        self.cfg = cfg
        self._stop = False
        self.lib = None
        self._fd = None
        self._base = None
        self._client = None
        self._resp_keepalive = b""
        self._cb_result = None
        # honest RA User-Agent; refined with the rcheevos clause once the client exists
        # (this default already covers the very first request). See _build_user_agent.
        self._user_agent = f"RGStic/{RGSTIC_VERSION}"
        # read_memory: prefer the native C peek shim (no Python in the per-peek hot
        # path -> several x cheaper); fall back to the Python callback if absent.
        self.peeklib = None
        if os.path.exists(PEEK_LIB_PATH):
            try:
                self.peeklib = ctypes.CDLL(PEEK_LIB_PATH)
                self.peeklib.rgstic_peek_set.argtypes = [ctypes.c_int, ctypes.c_uint64, ctypes.c_uint32]
                self.peeklib.rgstic_peek_set.restype = None
                self._c_read = ctypes.cast(self.peeklib.rgstic_peek, RC_READ_MEMORY)
                _log("using native C peek shim (librgstic_peek.so)")
            except OSError as e:
                _log(f"peek shim load failed ({e!r}); using Python peek")
                self.peeklib = None
        if self.peeklib is None:
            self._c_read = RC_READ_MEMORY(self._read_memory)
        # keep ctypes callback objects alive for the client's lifetime
        self._c_server = RC_SERVER_CALL(self._server_call)
        self._c_event = RC_EVENT_HANDLER(self._on_event)
        self._c_login = RC_CLIENT_CALLBACK(self._on_async)
        self._c_load = RC_CLIENT_CALLBACK(self._on_async)

    # ---- ctypes callbacks ----

    def _read_memory(self, address, buffer, num_bytes, client):
        # On-demand: rcheevos only peeks the addresses its active achievements
        # reference (a few hundred bytes/frame), so reading exactly those from
        # /proc/<pid>/mem is far cheaper than snapshotting the whole 4 MB/frame.
        # DS System RAM only (RA 0x0..0x3FFFFF -> hw 0x02000000); TCM not served v1.
        if self._fd is None or self._base is None or address >= DS_MAIN_RAM_SIZE:
            return 0
        n = num_bytes
        if address + n > DS_MAIN_RAM_SIZE:
            n = DS_MAIN_RAM_SIZE - address
        if n <= 0:
            return 0
        try:
            data = os.pread(self._fd, n, self._base + address)
        except OSError:
            return 0
        if not data:
            return 0
        ctypes.memmove(buffer, data, len(data))
        return len(data)

    def _build_user_agent(self):
        """Set an honest, RA-spec User-Agent so unlocks are attributed to RGStic instead of a
        bare unrecognized token. Format: <product>/<version> (<system-info>) <rcheevos-clause>;
        product has no spaces, version is numeric. NOTE: hardcore + full de-'Unknown' recognition
        still require RAdmin to validate the client -- this is the honest client id, NOT a
        masquerade as a recognized emulator (which would be unlock fraud)."""
        try:
            u = os.uname()
            sysinfo = f"ROCKNIX; {u.sysname} {u.release}; {u.machine}"
        except Exception:
            sysinfo = "ROCKNIX; Linux; aarch64"
        ua = f"RGStic/{RGSTIC_VERSION} ({sysinfo})"
        try:
            # rcheevos' own version clause (e.g. "rcheevos/11.6"); guarded so a missing
            # symbol in an older librcheevos can never crash the engine.
            fn = self.lib.rc_client_get_user_agent_clause
            fn.restype = ctypes.c_size_t
            fn.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
            buf = ctypes.create_string_buffer(128)
            fn(self._client, buf, len(buf))
            clause = buf.value.decode("ascii", "replace").strip()
            if clause:
                ua = f"{ua} {clause}"
        except Exception as e:
            _log(f"ua clause unavailable: {e!r}")
        self._user_agent = ua
        _log(f"User-Agent = {ua}")

    def _http(self, url, post_data, content_type, timeout=30):
        headers = {"User-Agent": self._user_agent}
        if post_data is not None:
            headers["Content-Type"] = content_type or "application/x-www-form-urlencoded"
            req = urllib.request.Request(url, data=post_data, method="POST", headers=headers)
        else:
            req = urllib.request.Request(url, method="GET", headers=headers)
        ctx = ssl.create_default_context()
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=timeout) as r:
                return r.read(), r.status
        except urllib.error.HTTPError as e:
            return (e.read() or b""), e.code
        except Exception as e:
            _log(f"http {url}: {e!r}")
            return b"", RC_API_SERVER_RESPONSE_CLIENT_ERROR

    def _server_call(self, request_ptr, callback, callback_data, client):
        req = request_ptr.contents
        url = req.url.decode("utf-8", "replace") if req.url else ""
        post = req.post_data                      # bytes or None
        ctype = req.content_type.decode("utf-8", "replace") if req.content_type else None
        body, status = self._http(url, post, ctype)
        self._resp_keepalive = body               # must outlive the callback call
        resp = rc_api_server_response_t()
        resp.body = body
        resp.body_length = len(body)
        resp.http_status_code = status
        callback(ctypes.byref(resp), callback_data)

    def _on_async(self, result, error_message, client, userdata):
        msg = error_message.decode("utf-8", "replace") if error_message else ""
        self._cb_result = (result, msg)

    def _on_event(self, event_ptr, client):
        ev = event_ptr.contents
        if ev.type == RC_CLIENT_EVENT_ACHIEVEMENT_TRIGGERED:
            ach = ev.achievement.contents
            aid = int(ach.id)
            if aid >= 100000000:
                return                       # RA "Unknown Emulator" warning -- not a real unlock
            hardcore = bool(ach.unlocked & RC_CLIENT_ACHIEVEMENT_UNLOCKED_HARDCORE)
            title = ach.title.decode("utf-8", "replace") if ach.title else ""
            badge = ach.badge_name.decode("ascii", "replace") if ach.badge_name else ""
            _log(f"ACHIEVEMENT TRIGGERED #{aid} '{title}' ({ach.points} pts)")
            with self.state.lock:
                self.state.unlocks[aid] = {"when": int(time.time()), "hardcore": hardcore}
                self.state.touch()
            self._notify(title, int(ach.points), badge)
        elif ev.type == RC_CLIENT_EVENT_SERVER_ERROR:
            _log("server error event (award/submit will not be retried)")
        elif ev.type == RC_CLIENT_EVENT_DISCONNECTED:
            _log("disconnected -- unlock pending, will retry")
        elif ev.type == RC_CLIENT_EVENT_RECONNECTED:
            _log("reconnected -- pending unlocks completed")

    def _notify(self, title, points, badge_name):
        """Show the unlock as an RA-style desktop toast OVER the running game via mako
        (Wayland layer-shell). The badge IMAGE is rendered through ra_toast.py, which
        decodes the PNG with libcairo and posts it as the org.freedesktop.Notifications
        'image-data' raw-pixel hint -- ROCKNIX's gdk-pixbuf ships with NO loader modules, so
        mako cannot decode an icon FILE (app_icon/image-path) and would show text only, but
        it CAN paint raw pixels. ra_toast also fetches the badge on-miss (the standalone DS
        badge-download queue is broken). Spawned detached so the rcheevos callback / frame
        loop never blocks; ra_toast itself falls back to a text-only toast if the badge can't
        be decoded. (Was a bare text-only dbus-send before 2026-06-26.)"""
        try:
            badges = self.cfg.get("badges_dir", "/storage/thumbnails/cheevos/badges")
            icon = os.path.join(badges, badge_name + ".png") if badge_name else ""
            body = f"{title} ({points})" if points else title   # RetroArch subtitle: "Name (pts)"
            helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ra_toast.py")
            subprocess.Popen(
                [sys.executable, helper, icon, "Achievement Unlocked", body, "6000"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
        except Exception as e:
            _log(f"notify failed: {e!r}")

    def _ensure_mako(self):
        """Guarantee a HEALTHY mako (Wayland layer-shell notification daemon) is bound
        over the running game, so the unlock toast actually PAINTS.

        Root cause (diagnosed live 2026-06-26): the mako started at sway boot
        ('exec_always mako') comes up while the catalog owns the foreground/overlay
        layer and fails to bind its layer-shell surface -- it then ACCEPTS every D-Bus
        Notify (returns an id) but holds/paints NOTHING (`makoctl list` stays empty,
        grim shows no toast). A mako (re)launched while DraStic owns the foreground
        binds correctly and renders the toast OVER the game (verified: identical Notify
        held + painted top-center of DSI-1 over live Sonic Rush). We reach this point
        only after the game has loaded (DraStic up + foreground), so it is the right
        moment to refresh the renderer for the unlocks we are about to evaluate.
        One-shot per game session; best-effort (never blocks evaluation)."""
        try:
            xdg = os.environ.get("XDG_RUNTIME_DIR", "/var/run/0-runtime-dir")
            wl = os.environ.get("WAYLAND_DISPLAY", "wayland-1")
            # HOME is REQUIRED: without it mako never finds /storage/.config/mako/config
            # and runs on built-in defaults -- 64px max-icon-size crushed the composed
            # toast panel to a sliver (root-caused live 2026-07-02).
            env = dict(os.environ, XDG_RUNTIME_DIR=xdg, WAYLAND_DISPLAY=wl,
                       HOME=os.environ.get("HOME") or "/storage",
                       XDG_CONFIG_HOME="/storage/.config",
                       DBUS_SESSION_BUS_ADDRESS=f"unix:path={xdg}/bus")
            subprocess.run(["pkill", "-x", "mako"], env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.5)
            # detach so the fresh mako outlives this engine/ra_proxy (it stays the
            # session notification daemon for the whole game and beyond)
            subprocess.Popen(["mako"], env=env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            time.sleep(0.4)
            _log("refreshed mako layer-shell overlay for in-game unlock toasts")
        except Exception as e:
            _log(f"mako refresh failed: {e!r}")

    # ---- lifecycle ----

    def stop(self):
        self._stop = True

    def run(self):
        try:
            self.lib = ctypes.CDLL(LIB_PATH)
            _bind(self.lib)
        except OSError as e:
            _log(f"FATAL: cannot load {LIB_PATH}: {e!r} -- engine disabled")
            return
        _log(f"loaded {LIB_PATH}; watching for DraStic")
        while not self._stop:
            pid = _find_drastic_pid()
            if not pid:
                time.sleep(1.0)
                continue
            try:
                self._session(pid)
            except Exception as e:
                _log(f"session error: {e!r}")
            finally:
                self._teardown()
            # wait for the process to actually exit before rescanning. The published
            # game_status must OUTLIVE the session: _session returns early for
            # unrecognized ROMs while DraStic keeps running, and resetting the view
            # state here wiped "unsupported" back to the account view (live 2026-07-02).
            while not self._stop and _find_drastic_pid() == pid:
                time.sleep(0.5)
            self._reset_view_state()

    def _wait_login(self, deadline):
        """Block until ra_proxy's login loop has a user+token, or deadline."""
        while time.monotonic() < deadline and not self._stop:
            with self.state.lock:
                u = dict(self.state.user)
                ok = self.state.login_status == "ok"
            if ok and u.get("name") and u.get("token"):
                return u
            time.sleep(0.5)
        return None

    def _session(self, pid):
        rom = _rom_path_of(pid)
        if not rom or not os.path.exists(rom):
            _log(f"pid {pid}: no readable ROM in cmdline; skipping")
            return
        rom_title = self._rom_title(rom)
        # As soon as we've identified the running DS game, publish a "checking"
        # status so the achievements page shows progress instead of the misleading
        # account-profile view while we resolve the RA set.
        self._publish_status("checking", rom_title)
        rom_bytes = _load_rom_bytes(rom)
        if not rom_bytes or len(rom_bytes) < HDR_LEN:
            _log(f"pid {pid}: could not read ROM bytes; skipping")
            self._publish_status("unavailable", rom_title)
            return

        self._fd = os.open(f"/proc/{pid}/mem", os.O_RDONLY)

        # RAM may not be populated at the instant the process appears -- retry.
        self._base = None
        for _ in range(20):
            if self._stop:
                return
            self._base = _find_base(self._fd, pid, rom_bytes)
            if self._base is not None:
                break
            time.sleep(0.5)
        if self._base is None:
            _log(f"pid {pid}: DS Main RAM not located (gate); skipping this session")
            self._publish_status("unavailable", rom_title)
            return
        _log(f"pid {pid}: DS Main RAM base @ VA 0x{self._base:012X} (ROM {os.path.basename(rom)})")
        if self.peeklib is not None:
            self.peeklib.rgstic_peek_set(self._fd, self._base, DS_MAIN_RAM_SIZE)

        user = self._wait_login(time.monotonic() + 60.0)
        if not user:
            _log("no RA login available; cannot evaluate achievements")
            self._publish_status("unavailable", rom_title)
            return

        # hash the ROM exactly as RA does (NDS algorithm in rcheevos)
        hbuf = ctypes.create_string_buffer(33)
        if not self.lib.rc_hash_generate_from_buffer(
                hbuf, RC_CONSOLE_NINTENDO_DS, rom_bytes, len(rom_bytes)):
            _log("rc_hash failed; skipping")
            self._publish_status("unavailable", rom_title)
            return
        rom_hash = hbuf.value.decode("ascii", "replace")
        _log(f"ROM hash = {rom_hash}")

        # build the client + log in with the token ra_proxy already obtained
        self._client = self.lib.rc_client_create(self._c_read, self._c_server)
        if not self._client:
            _log("rc_client_create returned NULL")
            self._publish_status("unavailable", rom_title)
            return
        self.lib.rc_client_set_event_handler(self._client, self._c_event)
        self.lib.rc_client_set_hardcore_enabled(self._client, 0)   # softcore v1
        self._build_user_agent()   # honest RA User-Agent before the first server call (login)
        # SOFTCORE rides the local proxy chain like every other emulator: point rc_client at
        # ra_proxy's upstream (:8081 RAOfflineProxy) so cached login/gameid/patch/startsession
        # make DS achievements fully OFFLINE-capable (live gap 2026-07-09: engine went direct
        # to retroachievements.org and DS showed "unavailable" offline while the cache had the
        # set). Online awards still land upstream through the forwarder -- the same sanctioned
        # softcore path RetroArch uses. DS can never be hardcore (catalog._ra_hardcore_setting:
        # span layouts are excluded; RGStic is an unvalidated client), so there is no
        # unproxied-hardcore case for this engine. Image URLs must NOT follow the API host onto
        # the proxy: re-pin the media host when the lib exports it, and _publish_game normalizes
        # any proxy-prefixed badge/icon URL back to media.retroachievements.org as the belt.
        host = (self.cfg.get("upstream") or "").strip().rstrip("/")
        if host:
            try:
                fn = self.lib.rc_client_set_host
                fn.restype = None
                fn.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
                fn(self._client, host.encode("ascii"))
                _log(f"rc_client host -> {host} (softcore proxy chain)")
                try:
                    f2 = self.lib.rc_api_set_image_host
                    f2.restype = None
                    f2.argtypes = [ctypes.c_char_p]
                    f2(b"https://media.retroachievements.org")
                except Exception:
                    pass   # _publish_game's URL normalization covers it
            except Exception as e:
                _log(f"rc_client_set_host unavailable ({e!r}); staying direct (online-only)")

        self._cb_result = None
        self.lib.rc_client_begin_login_with_token(
            self._client, user["name"].encode("utf-8"),
            user["token"].encode("utf-8"), self._c_login, None)
        res = self._cb_result
        if not res or res[0] != RC_OK:
            _log(f"rc_client login failed: {res}")
            self._publish_status("unavailable", rom_title)
            return
        _log(f"rc_client logged in as {user['name']}")

        self._cb_result = None
        self.lib.rc_client_begin_load_game(
            self._client, rom_hash.encode("ascii"), self._c_load, None)
        res = self._cb_result
        if not res or res[0] != RC_OK:
            # Distinguish "this ROM isn't in RA's database" (unknown hash -> the user
            # should be told it's unrecognised) from a transient/technical failure.
            unknown = bool(res) and (res[0] == RC_NO_GAME_LOADED
                                     or (res[1] or "").strip().lower() == "unknown game")
            if unknown:
                _log(f"load_game: ROM not in RA database ({res}); marking unsupported")
                self._publish_status("unsupported", rom_title)
            else:
                _log(f"load_game: could not load set ({res}); marking unavailable")
                self._publish_status("unavailable", rom_title)
            return
        if not self.lib.rc_client_is_game_loaded(self._client):
            _log("load_game returned OK but no game loaded; skipping")
            self._publish_status("unavailable", rom_title)
            return

        self._publish_game()
        self._ensure_mako()   # bind a fresh layer-shell mako over the now-foreground game
        _log("evaluating achievements per-frame (softcore) ...")
        self._frame_loop(pid)

    @staticmethod
    def _rom_title(rom):
        """A human-ish display title from the ROM path (drop the dir + extension), so
        the achievements page can NAME the game even when RA doesn't recognise it."""
        return os.path.splitext(os.path.basename(rom or ""))[0]

    def _publish_status(self, status, title=""):
        """Publish a per-game RA status for the standalone DraStic engine WITHOUT
        touching `mode` (the catalog chip/strip key off mode + user, not this). The
        achievements page reads game_status FIRST, so an active DS game with no/unknown
        set reads honestly ("not in the RA database" / "no achievements yet") instead
        of falling through to the account-profile view. STATE.game carries the title so
        the page can name the game; `_publish_game` overwrites it on a successful load."""
        with self.state.lock:
            if title:
                self.state.game = {"id": 0, "title": title, "icon_url": "", "console_id": RC_CONSOLE_NINTENDO_DS}
            self.state.achievements = []
            self.state.unlocks = {}
            self.state.game_status = status
            self.state.touch()

    def _publish_game(self):
        """Fill STATE.game + STATE.achievements + baseline unlocks, flip mode so
        the per-game achievements page renders instead of the account view."""
        gi = self.lib.rc_client_get_game_info(self._client)
        # With rc_client pointed at the local proxy, rcheevos may build image URLs against
        # that host too -- badges/icons are static art that must come from RA's real CDN
        # (the offline proxy only speaks dorequest.php), so rewrite any proxy-prefixed URL.
        up = (self.cfg.get("upstream") or "").strip().rstrip("/")

        def _media(u):
            if u and up and u.startswith(up):
                return "https://media.retroachievements.org" + u[len(up):]
            return u

        game = {}
        if gi:
            g = gi.contents
            game = {
                "id": int(g.id),
                "title": g.title.decode("utf-8", "replace") if g.title else "",
                "icon_url": _media(g.badge_url.decode("utf-8", "replace") if g.badge_url else ""),
                "console_id": int(g.console_id),
            }

        achievements, baseline = [], {}
        # Route badge downloads to the LIVE download workers. ra_proxy runs as __main__
        # (python3 ra_proxy.py), so `from ra_proxy import ...` re-imports a SECOND copy of
        # the module whose worker threads were NEVER started -> badges queue into a dead
        # queue and never download (this broke the per-game achievements-list art for DS
        # games; the only cached badges came from RetroArch proxy mode). Pull
        # queue_download / _badge_paths off the running __main__ so the queued downloads
        # actually run; fall back to a fresh import only if the engine runs outside ra_proxy.
        main_mod = sys.modules.get("__main__")
        queue_download = getattr(main_mod, "queue_download", None)
        _badge_paths = getattr(main_mod, "_badge_paths", None)
        if queue_download is None or _badge_paths is None:
            try:
                from ra_proxy import queue_download, _badge_paths
            except Exception:
                queue_download = _badge_paths = None
        badges_dir = self.cfg.get("badges_dir", "/storage/thumbnails/cheevos/badges")

        lst = self.lib.rc_client_create_achievement_list(
            self._client, RC_CLIENT_ACHIEVEMENT_CATEGORY_CORE,
            RC_CLIENT_ACHIEVEMENT_LIST_GROUPING_LOCK_STATE)
        try:
            if lst:
                L = lst.contents
                nb = min(int(L.num_buckets), 64)
                for bi in range(nb):
                    bucket = L.buckets[bi]
                    na = min(int(bucket.num_achievements), 5000)
                    for ai in range(na):
                        a = bucket.achievements[ai].contents
                        aid = int(a.id)
                        if aid >= 100000000:
                            # RA injects a "Warning: Unknown Emulator" pseudo-achievement
                            # (id 101000001, badge 00000) into the set for clients it doesn't
                            # recognize -- RGStic uses an honest, unregistered User-Agent on
                            # purpose (masquerading as a known emulator would be unlock fraud),
                            # so just drop the nag from our list/toasts. Real cheevo ids are
                            # ~6-7 digits, so the 100M+ range is RA's local/warning space only.
                            continue
                        badge = a.badge_name.decode("ascii", "replace") if a.badge_name else ""
                        badge_url = _media(a.badge_url.decode("utf-8", "replace") if a.badge_url else None)
                        achievements.append({
                            "id": aid,
                            "set_id": None,
                            "set_type": None,
                            "title": a.title.decode("utf-8", "replace") if a.title else "",
                            "desc": a.description.decode("utf-8", "replace") if a.description else "",
                            "points": int(a.points),
                            "badge": badge,
                            "badge_url": badge_url,
                            "badge_locked_url": _media(a.badge_locked_url.decode("utf-8", "replace") if a.badge_locked_url else None),
                            "type": int(a.type),
                            "rarity": float(a.rarity),
                            "rarity_hardcore": float(a.rarity_hardcore),
                            "flags": None,
                        })
                        if a.unlocked:        # already earned -> baseline (no toast)
                            baseline[aid] = {
                                "when": int(a.unlock_time) or None,
                                "hardcore": bool(a.unlocked & RC_CLIENT_ACHIEVEMENT_UNLOCKED_HARDCORE),
                            }
                        if queue_download and badge:
                            # Only the COLORED badge is fetched; locked rows desaturate it
                            # in-app (achievements_view), so RA's separate _lock.png is never
                            # needed -- half the downloads, and no dependency on a (sometimes
                            # null) badge_locked_url. Build the URL from the badge NAME so a
                            # null struct badge_url can't silently skip the fetch.
                            unl, _lck = _badge_paths(badges_dir, badge)
                            colored = badge_url or f"https://media.retroachievements.org/Badge/{badge}.png"
                            queue_download(colored, unl)
        finally:
            if lst:
                self.lib.rc_client_destroy_achievement_list(lst)

        with self.state.lock:
            self.state.game = game
            self.state.achievements = achievements
            self.state.unlocks = baseline
            self.state.mode = "proxy"          # non-"account" -> per-game list view
            self.state.game_status = "ok" if achievements else "empty"
            self.state.touch()
        _log(f"loaded '{game.get('title','?')}' (id {game.get('id')}): "
             f"{len(achievements)} achievements, {len(baseline)} already unlocked")

    def _frame_loop(self, pid):
        period = 1.0 / FRAME_HZ
        check = 0
        while not self._stop:
            t0 = time.monotonic()
            # peeks read on demand via _read_memory (pread per referenced address)
            self.lib.rc_client_do_frame(self._client)
            check += 1
            if check >= int(FRAME_HZ):          # ~once per second
                check = 0
                if _find_drastic_pid() != pid:
                    _log("DraStic exited; ending session")
                    return
            dt = time.monotonic() - t0
            if dt < period:
                time.sleep(period - dt)

    def _teardown(self):
        try:
            if self._client:
                self.lib.rc_client_unload_game(self._client)
                self.lib.rc_client_destroy(self._client)
        except Exception as e:
            _log(f"teardown: {e!r}")
        self._client = None
        if self.peeklib is not None:
            try:
                self.peeklib.rgstic_peek_set(-1, 0, 0)
            except Exception:
                pass
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        self._base = None

    def _reset_view_state(self):
        """Return the UI state to the account view. Called only after DraStic has
        actually exited -- NOT from _teardown, so an early-exit session's honest
        game_status ("unsupported"/"unavailable") stays up while the game runs."""
        with self.state.lock:
            self.state.game = {}
            self.state.achievements = []
            self.state.unlocks = {}
            self.state.mode = "account"
            self.state.game_status = ""
            self.state.touch()


_LOCK_PATH = "/tmp/ra_engine.lock"


def start(state, cfg):
    """Spawn the engine as a daemon thread. Returns the RAEngine (or None).

    A flock singleton guard ensures that even if catalog races and spawns two
    ra_proxy instances, only ONE runs the evaluation engine -- no double-eval,
    no double-award. The lock auto-frees when the owning process exits."""
    if not os.path.exists(LIB_PATH):
        _log(f"{LIB_PATH} missing -- RetroAchievements engine NOT started")
        return None
    try:
        lockf = open(_LOCK_PATH, "w")
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _log("another ra_engine already holds the lock; not starting a duplicate")
        return None
    eng = RAEngine(state, cfg)
    eng._lockf = lockf      # hold the fd open for the process lifetime (keeps the lock)
    threading.Thread(target=eng.run, name="ra-engine", daemon=True).start()
    return eng
