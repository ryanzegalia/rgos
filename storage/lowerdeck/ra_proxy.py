# SPDX-License-Identifier: GPL-2.0-or-later
# Local proxy between RetroArch and retroachievements.org.

import argparse
import http.server
import json
import os
import queue
import socketserver
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
import urllib.error

ROOT = os.path.dirname(os.path.abspath(__file__))


# ---------- config ----------

DEFAULTS = {
    "listen_host": "127.0.0.1",
    "listen_port": 8080,
    "upstream": "https://retroachievements.org",
    "badges_dir": "/storage/thumbnails/cheevos/badges",
    "retroarch_process_match": "/usr/bin/retroarch",
}


def load_config(config_path):
    cfg = dict(DEFAULTS)
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            top = json.load(f)
        section = top.get("ra_proxy") or {}
        cfg.update({k: v for k, v in section.items() if k in DEFAULTS})
    except (OSError, ValueError) as e:
        print(f"warning: {config_path}: {e}; using defaults", file=sys.stderr)

    local = os.path.join(os.path.dirname(config_path), "config.local.json")
    if os.path.exists(local):
        try:
            with open(local, "r", encoding="utf-8") as f:
                top = json.load(f)
            section = top.get("ra_proxy") or {}
            cfg.update({k: v for k, v in section.items() if k in DEFAULTS})
        except (OSError, ValueError) as e:
            print(f"warning: ignoring {local}: {e}", file=sys.stderr)
    return cfg


# ---------- shared state (in-memory only) ----------

class State:

    def __init__(self):
        self.lock = threading.Lock()
        self.user = {}                       # {name, score, softcore_score, token, avatar_url}
        self.game = {}                       # {id, title, icon_url, console_id}
        self.achievements = []               # list[dict] in API order
        self.unlocks = {}                    # {ach_id: {"when": int, "hardcore": bool}}
        self.login_status = "unknown"        # "ok" | "failed" | "unknown"
        self.upstream_status = "unknown"     # "ok" | "down" | "unknown"
        self.updated_at = 0                  # epoch seconds
        self.mode = "proxy"                  # "proxy" (RA MITM) | "account" (standalone DS shim)
        self.emulator = ""                   # standalone emu name ("drastic"|"ppsspp") for captions
        self.game_status = ""                # per-game RA status published by the standalone DraStic
                                             # engine (independent of mode -- the UI reads this first):
                                             #   ""           no per-game status (no DS game / engine idle)
                                             #   "checking"   engine located the game, resolving the set
                                             #   "ok"         set loaded (the list renders)
                                             #   "empty"      recognised by RA, but no achievements exist
                                             #   "unsupported" ROM hash not in RA's database
                                             #   "unavailable" engine couldn't start/reach RA this session

    def snapshot(self):
        with self.lock:
            return {
                "user": dict(self.user),
                "game": dict(self.game),
                "achievements": list(self.achievements),
                "unlocks": {str(k): v for k, v in self.unlocks.items()},
                "login_status": self.login_status,
                "upstream_status": self.upstream_status,
                "updated_at": self.updated_at,
                "mode": self.mode,
                "emulator": self.emulator,
                "game_status": self.game_status,
            }

    def touch(self):
        self.updated_at = int(time.time())


STATE = State()

# Which FLAVOR of proxy this process is (set once in main(), read-only after): the catalog's
# _health_spawn adopts a live proxy ONLY when the flavor matches the game it's launching --
# adopting a mismatched one (MITM proxy for a DS game, or a dying drastic shim for an RA game)
# left the new game with no engine/login (live 2026-07-08: back-to-back DS launches lost the
# second game's achievements because the first game's shim answered the health check).
FLAVOR = {"standalone": False, "emu": ""}


# ---------- badge downloader ----------

_dl_queue: "queue.Queue[tuple[str, str]]" = queue.Queue()
_dl_seen: set[str] = set()
_dl_seen_lock = threading.Lock()


def queue_download(url, dest_path):
    if not url or not dest_path:
        return
    if os.path.exists(dest_path):
        return
    with _dl_seen_lock:
        if dest_path in _dl_seen:
            return
        _dl_seen.add(dest_path)
    _dl_queue.put((url, dest_path))


def _download_worker():
    ctx = ssl.create_default_context()
    while True:
        url, dest = _dl_queue.get()
        try:
            tmp = dest + ".part"
            req = urllib.request.Request(url, headers={"User-Agent": "ra-proxy/1"})
            with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
                data = r.read()
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, dest)
        except Exception as e:
            print(f"warning: badge download {url}: {e!r}", file=sys.stderr)
            with _dl_seen_lock:
                _dl_seen.discard(dest)
        finally:
            _dl_queue.task_done()


# ---------- response interceptors ----------

def _badge_paths(badges_dir, badge_name):
    if not badge_name:
        return None, None
    return (
        os.path.join(badges_dir, f"{badge_name}.png"),
        os.path.join(badges_dir, f"{badge_name}_lock.png"),
    )


def on_login2(_req_form, body, _cfg):
    with STATE.lock:
        if body.get("Success"):
            STATE.user = {
                "name": body.get("User"),
                "token": body.get("Token"),
                "score": body.get("Score", 0),
                "softcore_score": body.get("SoftcoreScore", 0),
                "avatar_url": body.get("AvatarUrl"),
            }
            STATE.login_status = "ok"
        else:
            STATE.user = {}
            STATE.login_status = "failed"
        STATE.touch()


def on_achievementsets(_req_form, body, cfg):
    if not body.get("Success"):
        return
    achievements = []
    for set_obj in body.get("Sets") or []:
        for a in set_obj.get("Achievements") or []:
            # Drop RA's "Warning: Unknown Emulator" pseudo-achievement (id >=100000000,
            # real cheevo ids are ~6-7 digits) so it never shows in the list. See ra_engine.
            try:
                if int(a.get("ID") or 0) >= 100000000:
                    continue
            except (TypeError, ValueError):
                pass
            # OFFICIAL only (Flags 3). RA ships unofficial/test achievements (Flags 5 --
            # prototypes, duplicates, demoted) in the same set; emulators never activate
            # them, so listing them is noise (SMW: 60 of 149!). Missing Flags -> keep.
            # Mirrors ra_engine's RC_CLIENT_ACHIEVEMENT_CATEGORY_CORE on the DraStic path.
            if a.get("Flags") not in (3, None):
                continue
            badge = str(a.get("BadgeName") or "")
            achievements.append({
                "id": a.get("ID"),
                "set_id": set_obj.get("AchievementSetId"),
                "set_type": set_obj.get("Type"),
                "title": a.get("Title", ""),
                "desc": a.get("Description", ""),
                "points": a.get("Points", 0),
                "badge": badge,
                "badge_url": a.get("BadgeURL"),
                "badge_locked_url": a.get("BadgeLockedURL"),
                "type": a.get("Type"),
                "rarity": a.get("Rarity"),
                "rarity_hardcore": a.get("RarityHardcore"),
                "flags": a.get("Flags"),
            })
            unl, lck = _badge_paths(cfg["badges_dir"], badge)
            queue_download(a.get("BadgeURL"), unl)
            queue_download(a.get("BadgeLockedURL"), lck)

    icon_url = body.get("ImageIconUrl") or ""
    if icon_url:
        # game icon for the session-start card (catalog spawns ra_toast --summary)
        icons_dir = "/storage/thumbnails/cheevos/icons"
        try:
            os.makedirs(icons_dir, exist_ok=True)
            queue_download(icon_url, os.path.join(icons_dir, os.path.basename(icon_url)))
        except OSError:
            pass

    with STATE.lock:
        STATE.game = {
            "id": body.get("GameId"),
            "title": body.get("Title", ""),
            "icon_url": icon_url,
            "console_id": body.get("ConsoleId"),
        }
        STATE.achievements = achievements
        STATE.unlocks = {}
        STATE.touch()


def on_startsession(_req_form, body, _cfg):
    if not body.get("Success"):
        return
    unlocks = {}
    for u in body.get("HardcoreUnlocks") or []:
        if int(u.get("ID") or 0) >= 100000000:   # skip the "Unknown Emulator" warning unlock
            continue
        unlocks[u["ID"]] = {"when": u.get("When"), "hardcore": True}
    for u in body.get("Unlocks") or []:
        if int(u.get("ID") or 0) >= 100000000:
            continue
        unlocks.setdefault(u["ID"], {"when": u.get("When"), "hardcore": False})
    with STATE.lock:
        STATE.unlocks = unlocks
        STATE.touch()


def on_awardachievement(req_form, body, _cfg):
    if not body.get("Success"):
        return
    ach_id = body.get("AchievementID")
    if ach_id is None:
        try:
            ach_id = int(req_form.get("a", [""])[0])
        except (ValueError, TypeError):
            return
    hardcore = (req_form.get("h", ["0"])[0] == "1")
    with STATE.lock:
        STATE.unlocks[ach_id] = {"when": int(time.time()), "hardcore": hardcore}
        if "Score" in body:
            STATE.user["score"] = body["Score"]
        if "SoftcoreScore" in body:
            STATE.user["softcore_score"] = body["SoftcoreScore"]
        STATE.touch()


INTERCEPTORS = {
    "login2": on_login2,
    "achievementsets": on_achievementsets,
    "startsession": on_startsession,
    "awardachievement": on_awardachievement,
}


def intercept(req_body_bytes, resp_body_bytes, resp_ctype, cfg):
    if "json" not in resp_ctype:
        return
    try:
        form = urllib.parse.parse_qs(req_body_bytes.decode("utf-8", "replace"))
    except Exception:
        return
    r = form.get("r", [""])[0]
    handler = INTERCEPTORS.get(r)
    if not handler:
        return
    try:
        body = json.loads(resp_body_bytes.decode("utf-8", "replace"))
    except Exception as e:
        print(f"warning: intercept {r}: bad json: {e!r}", file=sys.stderr)
        return
    try:
        handler(form, body, cfg)
    except Exception as e:
        print(f"warning: intercept {r}: {e!r}", file=sys.stderr)


# ---------- HTTP server (proxy + UI read endpoint) ----------

HOP_HEADERS = {"transfer-encoding", "connection", "keep-alive",
               "proxy-authenticate", "proxy-authorization", "te",
               "trailers", "upgrade", "content-length"}


def make_handler(cfg):

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, payload, status=200):
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _serve_internal(self):
            if self.command == "GET" and self.path == "/_ui/state":
                self._send_json(STATE.snapshot())
                return True
            if self.command == "GET" and self.path == "/_ui/health":
                # flavor fields let the catalog adopt only a MATCHING live proxy
                self._send_json({"ok": True, "ts": int(time.time()),
                                 "standalone": FLAVOR["standalone"],
                                 "emu": FLAVOR["emu"]})
                return True
            if self.command in ("GET", "POST") and self.path == "/_ui/quit":
                # graceful replace: the catalog asks a mismatched proxy to step aside
                # before spawning the right flavor on the same port. shutdown() must run
                # off the handler thread (it joins serve_forever).
                self._send_json({"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return True
            return False

        def _handle(self):
            if self.path.startswith("/_ui/"):
                if self._serve_internal():
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            method = self.command
            path = self.path
            length = int(self.headers.get("Content-Length", "0") or "0")
            req_body = self.rfile.read(length) if length else b""
            fwd_headers = {k: v for k, v in self.headers.items() if k.lower() != "host"}
            fwd_headers.setdefault("User-Agent", "ra-proxy/1")

            upstream_url = cfg["upstream"] + path
            req = urllib.request.Request(upstream_url, data=req_body if req_body else None, headers=fwd_headers,
                                         method=method)
            status = 0
            resp_headers = {}
            resp_body = b""
            err = None
            try:
                ctx = ssl.create_default_context()
                with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
                    status = r.status
                    resp_headers = dict(r.headers.items())
                    resp_body = r.read()
            except urllib.error.HTTPError as e:
                status = e.code
                resp_headers = dict(e.headers.items()) if e.headers else {}
                resp_body = e.read() or b""
            except Exception as e:
                err = repr(e)

            if path.startswith("/dorequest.php"):
                with STATE.lock:
                    STATE.upstream_status = "down" if err else "ok"

            if err:
                print(f"warning: upstream {method} {path}: {err}", file=sys.stderr)
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if path.startswith("/dorequest.php") and method == "POST":
                intercept(req_body, resp_body, resp_headers.get("Content-Type", ""), cfg)

            self.send_response(status)
            for k, v in resp_headers.items():
                if k.lower() in HOP_HEADERS:
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            if resp_body:
                self.wfile.write(resp_body)

        def do_GET(self):    self._handle()
        def do_POST(self):   self._handle()
        def do_PUT(self):    self._handle()
        def do_DELETE(self): self._handle()
        def do_HEAD(self):   self._handle()

        def log_message(self, *a, **k):
            pass

    return Handler


class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------- standalone account shim (DS / DraStic: no RetroArch to MITM) ----------
#
# DraStic has no rcheevos, so the proxy never sees any RA traffic for a DS game. To still
# light up the gamer chip + an achievements PAGE on DS games, --standalone runs the SAME
# /_ui/state server but actively logs in to RetroAchievements ONCE (the CONNECT API r=login2,
# the exact call RetroArch makes) using the same credentials RA uses -> STATE.user (name,
# score, avatar) + login_status="ok" + mode="account". No game, no per-game achievements
# (DraStic earns none) -> the page renders the ACCOUNT view (see achievements_view.py).

SYSTEM_CFG = "/storage/.config/system/configs/system.cfg"
TMP_RA_CFG = "/tmp/.retroarch.cfg"          # live creds RA wrote this boot (setsettings)
PPSSPP_INI = "/storage/.config/ppsspp/PSP/SYSTEM/ppsspp.ini"


def _sync_ppsspp_ra(cfg, token, username):
    """Point PPSSPP at THIS proxy and log it in (rcheevos token), so PPSSPP earns achievements
    natively AND routes its RA traffic through us -> the existing interceptors populate the
    per-game list the achievements page renders. Best-effort: any failure never breaks the proxy.
    PPSSPP reads ppsspp.ini at launch and rewrites it on exit keeping these, so the write applies
    to the NEXT PSP launch (the persistent values cover the current one); this just keeps the token
    fresh and the config durable across a reflash (ra_proxy + ppsspp_cfg are repo-tracked)."""
    if not token:
        return
    try:
        sys.path.insert(0, ROOT)
        import ppsspp_cfg
        host = "http://%s:%s" % (cfg["listen_host"], cfg["listen_port"])
        ppsspp_cfg.set_key("Achievements", "AchievementsHost", host, path=PPSSPP_INI)
        ppsspp_cfg.set_key("Achievements", "AchievementsToken", token, path=PPSSPP_INI)
        ppsspp_cfg.set_key("Achievements", "AchievementsEnable", "True", path=PPSSPP_INI)
        if username:
            ppsspp_cfg.set_key("Achievements", "AchievementsUserName", username, path=PPSSPP_INI)
    except Exception as e:
        print(f"standalone: ppsspp RA sync failed: {e!r}", file=sys.stderr)


def _cfg_value(path, key, *, quoted):
    """Pull a single `key = value` (or `key=value`) out of a flat config file. quoted=True
    strips RetroArch's surrounding double-quotes; system.cfg values are bare."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                k, sep, v = line.partition("=")
                if sep and k.strip() == key:
                    v = v.strip()
                    if quoted and len(v) >= 2 and v[0] == '"' and v[-1] == '"':
                        v = v[1:-1]
                    return v
    except OSError:
        pass
    return None


def _read_credentials():
    """RA username+password, in priority order: ROCKNIX system.cfg (the durable source,
    always present) then the live /tmp/.retroarch.cfg setsettings wrote on the last RA
    launch. NB retroarch.cfg itself only carries an (often empty) cheevos_token here."""
    u = _cfg_value(SYSTEM_CFG, "global.retroachievements.username", quoted=False)
    p = _cfg_value(SYSTEM_CFG, "global.retroachievements.password", quoted=False)
    if u and p:
        return u, p
    u = u or _cfg_value(TMP_RA_CFG, "cheevos_username", quoted=True)
    p = p or _cfg_value(TMP_RA_CFG, "cheevos_password", quoted=True)
    return u, p


def _ra_login2(cfg, username, password):
    """RA CONNECT API login2 -> the same JSON shape on_login2() already parses. POST the
    form to <upstream>/dorequest.php (exactly what RetroArch does)."""
    body = urllib.parse.urlencode({"r": "login2", "u": username, "p": password}).encode("ascii")
    url = cfg["upstream"].rstrip("/") + "/dorequest.php"
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"User-Agent": "ra-proxy/1",
                                          "Content-Type": "application/x-www-form-urlencoded"})
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, context=ctx, timeout=15) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _standalone_login_loop(cfg):
    """Log in once at startup (retry on transient failure), then refresh slowly so a long DS
    session keeps a live 'online' dot + picks up score changes earned on other devices."""
    with STATE.lock:
        STATE.mode = "account"
    username, password = _read_credentials()
    if not username or not password:
        print("standalone: no RetroAchievements credentials found", file=sys.stderr)
        with STATE.lock:
            STATE.login_status = "failed"
            STATE.touch()
        return
    backoff = 3.0
    while True:
        try:
            body = _ra_login2(cfg, username, password)
            on_login2({}, body, cfg)            # populates STATE.user + login_status
            with STATE.lock:
                if not STATE.game:              # don't clobber the RA engine's per-game view
                    STATE.mode = "account"
                STATE.upstream_status = "ok"
                ok = STATE.login_status == "ok"
            if ok:
                print(f"standalone: logged in as {username}", file=sys.stderr)
                if STATE.emulator == "ppsspp":
                    # PPSSPP earns achievements itself -> hand it this proxy + a fresh token so its
                    # per-game set + live unlocks flow through our interceptors to the panel.
                    with STATE.lock:
                        tok, nm = STATE.user.get("token"), STATE.user.get("name")
                    _sync_ppsspp_ra(cfg, tok, nm or username)
                time.sleep(120.0)               # refresh cadence once established
                backoff = 3.0
                continue
            print("standalone: login rejected", file=sys.stderr)
        except Exception as e:
            print(f"standalone: login error: {e!r}", file=sys.stderr)
            with STATE.lock:
                STATE.upstream_status = "down"
                STATE.touch()
        time.sleep(backoff)
        backoff = min(backoff * 2, 60.0)


# ---------- entry point ----------

RETROARCH_GRACE_SEC = 15.0   # quit if the watched process is missing this long AFTER being seen.
                             # 15s (was 3.0) so a quit->relaunch survives the ES round-trip: the
                             # engine's rescan loop adopts the next same-flavor game instead of the
                             # proxy dying in the ~5s gap (live 2026-07-08, Sonic Rush back-to-back).
FIRST_SIGHT_SEC = 20.0       # ...and how long we wait for it to appear at ALL. The old code armed
                             # the 3s grace at proxy start, racing the emulator's own boot (a slow
                             # ROM unzip could kill the proxy before DraStic ever ran).


def _proc_match_cmdline(match: bytes) -> bool:
    try:
        entries = os.listdir("/proc")
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                if match in f.read():
                    return True
        except OSError:
            continue
    return False


def _proc_match_comm(comm: str) -> bool:
    """True if any process's /proc/PID/comm equals comm exactly. Used for 'drastic' -
    a cmdline-substring match is too broad (start_drastic.sh, gptokeyb '-sudokill drastic'
    and runemu '--emulator=drastic' all contain the word; only the emulator's comm IS it)."""
    try:
        entries = os.listdir("/proc")
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/comm", "r") as f:
                if f.read().strip() == comm:
                    return True
        except OSError:
            continue
    return False


def _watch_process(srv: "ThreadingServer", alive_fn, label: str) -> None:
    """Shut the server down once alive_fn() has been False for RETROARCH_GRACE_SEC --
    but only AFTER the process has been seen at least once (FIRST_SIGHT_SEC deadline
    for that). Arming the grace at proxy start raced the emulator's own boot."""
    if not os.path.isdir("/proc"):
        return
    started = time.monotonic()
    seen = False
    last_seen = 0.0
    while True:
        if alive_fn():
            seen = True
            last_seen = time.monotonic()
        elif seen:
            if time.monotonic() - last_seen >= RETROARCH_GRACE_SEC:
                print(f"{label} gone for {RETROARCH_GRACE_SEC:.0f}s; shutting down", file=sys.stderr)
                srv.shutdown()
                return
        elif time.monotonic() - started >= FIRST_SIGHT_SEC:
            print(f"{label} never appeared within {FIRST_SIGHT_SEC:.0f}s; shutting down", file=sys.stderr)
            srv.shutdown()
            return
        time.sleep(0.5)


def parse_args(argv):
    p = argparse.ArgumentParser(description="RetroAchievements local proxy")
    p.add_argument("--config", default=os.path.join(ROOT, "config.json"),
                   help="path to config.json (default: alongside ra_proxy.py)")
    p.add_argument("--listen-host", help="override config.ra_proxy.listen_host")
    p.add_argument("--listen-port", type=int, help="override config.ra_proxy.listen_port")
    p.add_argument("--upstream", help="override config.ra_proxy.upstream")
    p.add_argument("--badges-dir", help="override config.ra_proxy.badges_dir")
    p.add_argument("--retroarch-process-match",
                   help="cmdline substring used to detect retroarch (empty disables watch)")
    p.add_argument("--standalone", action="store_true",
                   help="DS/PSP account shim: actively log in to RA (no MITM traffic) and "
                        "self-terminate when the standalone emulator process exits")
    p.add_argument("--standalone-emu", default="drastic",
                   help="standalone emulator comm to watch + caption the account page "
                        "('drastic' or 'ppsspp'; default drastic for back-compat)")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    cfg = load_config(args.config)
    for k_cli in ("listen_host", "listen_port", "upstream", "badges_dir", "retroarch_process_match"):
        v = getattr(args, k_cli)
        if v is not None:
            cfg[k_cli] = v

    os.makedirs(cfg["badges_dir"], exist_ok=True)
    for i in range(2):
        threading.Thread(target=_download_worker, name=f"badge-dl-{i}", daemon=True).start()

    addr = (cfg["listen_host"], int(cfg["listen_port"]))
    srv = ThreadingServer(addr, make_handler(cfg))
    mode = "standalone account shim" if args.standalone else "proxy"
    print(f"listening on http://{addr[0]}:{addr[1]} -> {cfg['upstream']} ({mode})")
    print(f"badges -> {cfg['badges_dir']}")
    if args.standalone:
        # DS/PSP game: no RetroArch MITM. Actively log in for the chip + account page, and tie our
        # lifetime to the standalone emulator process (matched by comm, not cmdline). The emu name
        # also captions the account page (DraStic has no engine; PPSSPP earns achievements natively).
        emu = (args.standalone_emu or "drastic").strip()
        STATE.emulator = emu
        FLAVOR["standalone"] = True
        FLAVOR["emu"] = emu
        threading.Thread(target=_standalone_login_loop, args=(cfg,),
                         name="ra-account-login", daemon=True).start()
        threading.Thread(target=_watch_process,
                         args=(srv, lambda: _proc_match_comm(emu), emu),
                         name=f"{emu}-watcher", daemon=True).start()
        if emu == "drastic":
            # RGStic: add the rcheevos evaluation engine DraStic itself lacks. It
            # self-discovers the live process, reads DS RAM via /proc, and feeds
            # STATE.unlocks -> the existing toast + per-game achievements page.
            try:
                import ra_engine
                if ra_engine.start(STATE, cfg):
                    print("standalone: RetroAchievements engine started (drastic)",
                          file=sys.stderr)
            except Exception as e:
                print(f"standalone: RA engine failed to start: {e!r}", file=sys.stderr)
    else:
        match = cfg.get("retroarch_process_match", "")
        if match:
            needle = match.encode("utf-8")
            threading.Thread(target=_watch_process,
                             args=(srv, lambda: _proc_match_cmdline(needle), "retroarch"),
                             name="retroarch-watcher", daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
