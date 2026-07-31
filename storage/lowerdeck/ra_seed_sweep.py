# SPDX-License-Identifier: GPL-2.0-or-later
"""ra_seed_sweep -- keep the RetroAchievements OFFLINE cache complete, on-device.

The RAOfflineProxy (:8081) serves cached login/gameid/patch/unlocks so every
softcore emulator (RetroArch, PPSSPP, and the DraStic RGStic engine) works with
ZERO internet. The 2026-07-03 workstation pre-seed covered the library as it
stood; this sweeper closes the remaining gap FOREVER: any ROM added later
(dlplay upload, SD copy, romm sync) gets its RA data pulled through the proxy
the next time the device is online -- no game ever needs an online FIRST BOOT,
and the cache ships as plain files (proxy.sqlite3) in a future flashable image.

How it stays cheap: every ROM is hashed ONCE (librcheevos rc_hash -- the exact
algorithms RA uses, NDS quirks included) and remembered in a state file keyed
by path+size+mtime. A daily/boot timer run with no new files does a single
directory scan and exits in well under a second, no network, no SD churn.

Never runs while a game is up; exits quietly when offline (retries next timer).
"""

import ctypes
import json
import os
import sys
import time
import urllib.parse
import shutil
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
LIB_PATH = os.path.join(ROOT, "librcheevos.so")
ROMS_ROOT = "/storage/roms"
PROXY = "http://127.0.0.1:8081"
PROXY_DB = "/storage/.config/raofflineproxy/proxy.sqlite3"
STATE_PATH = "/storage/.config/raofflineproxy/seed_sweep_state.json"
STATUS_PATH = "/storage/.config/raofflineproxy/seed_sweep_status.json"

# system dir -> RA console id (rcheevos rc_consoles.h). Only dirs listed here are
# swept; everything else is skipped silently (no RA support or arrives via the
# workstation seed path). Hash correctness depends on the RIGHT console id --
# add new rows only with the id confirmed against rc_consoles.h.
CONSOLES = {
    "megadrive": 1, "genesis": 1, "n64": 2, "snes": 3, "sfc": 3, "gb": 4,
    "gba": 5, "gbc": 6, "nes": 7, "famicom": 7, "fds": 7, "pcengine": 8,
    "segacd": 9, "sega32x": 10, "mastersystem": 11, "psx": 12,
    "atarilynx": 13, "ngp": 14, "ngpc": 14, "gamegear": 15, "atarijaguar": 17,
    "nds": 18, "pokemini": 24, "atari2600": 25, "arcade": 27, "fbneo": 27,
    "virtualboy": 28, "msx": 29, "sg1000": 33, "saturn": 39, "dreamcast": 40,
    "psp": 41, "colecovision": 44, "intellivision": 45, "vectrex": 46,
    "atari7800": 51, "wonderswan": 53, "wonderswancolor": 53,
}
ROM_EXT_SKIP = {".txt", ".xml", ".png", ".jpg", ".cfg", ".sav", ".srm", ".m3u",
                ".bak", ".dat", ".json", ".db", ".state", ".auto", ".ips",
                ".ups", ".bps", ".sh", ".log"}
# Disc systems: RA hashes the disc via its ENTRY POINT (cue/gdi/chd/...) -- the
# raw .bin/.img/.sub tracks alongside are not independently hashable games and
# hashing them wastes a gameid lookup each. Whitelist instead of blacklist.
DISC_CONSOLES = {9, 12, 39, 40, 43, 76, 77, 56}
DISC_EXT_OK = {".cue", ".gdi", ".chd", ".iso", ".pbp", ".m3u"}
ZIP_MAX_BYTES = 320 * 1024 * 1024   # decompress-to-RAM guard (largest NDS is 512MB
                                    # but nothing in a handheld library comes close)
MAX_SEEDS_PER_RUN = 300             # backstop: a hash-divergence bug must never turn
                                    # into a thousand-request burst at RA
EMU_COMMS = ("drastic", "retroarch", "ppsspp", "PPSSPPSDL", "azahar")


def _log(msg):
    print(f"[seed-sweep] {msg}", file=sys.stderr, flush=True)


def _game_running():
    try:
        for e in os.listdir("/proc"):
            if not e.isdigit():
                continue
            try:
                with open(f"/proc/{e}/comm") as f:
                    if f.read().strip() in EMU_COMMS:
                        return True
            except OSError:
                continue
    except OSError:
        pass
    return False


def _load_lib():
    lib = ctypes.CDLL(LIB_PATH)
    lib.rc_hash_generate_from_buffer.restype = ctypes.c_int
    lib.rc_hash_generate_from_buffer.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t]
    lib.rc_hash_generate_from_file.restype = ctypes.c_int
    lib.rc_hash_generate_from_file.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p]
    try:
        lib.rc_hash_init_default_cdreader()   # cue/gdi support for disc systems
    except Exception:
        pass
    return lib


def _hash_rom(lib, path, console_id):
    """RA hash for one ROM, exactly as emulators compute it. Zips are decompressed
    to RAM first (rc_hash doesn't read archives; largest entry = the ROM). Returns
    hex string or None (unhashable here -> workstation seed path covers it)."""
    buf = ctypes.create_string_buffer(33)
    if path.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(path) as z:
                infos = [i for i in z.infolist() if not i.is_dir()]
                if not infos:
                    return None
                entry = max(infos, key=lambda i: i.file_size)
                if entry.file_size > ZIP_MAX_BYTES:
                    # full-size carts (B2W2 = 512MB) are too big to inflate on a 1GB
                    # device: stream-extract to the SD (NOT /tmp -- tmpfs is RAM) and
                    # hash the file, then delete it.
                    tmp = os.path.join(os.path.dirname(STATE_PATH), ".seed_extract.tmp")
                    ok = 0
                    try:
                        with z.open(entry) as srcf, open(tmp, "wb") as out:
                            shutil.copyfileobj(srcf, out, 1 << 20)
                        ok = lib.rc_hash_generate_from_file(buf, console_id, tmp.encode())
                    finally:
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
                    return buf.value.decode("ascii", "replace") if ok else None
                data = z.read(entry)
        except zipfile.BadZipFile:
            # mislabeled: a bare ROM wearing a .zip name -- hash it as-is
            if lib.rc_hash_generate_from_file(buf, console_id, path.encode()):
                return buf.value.decode("ascii", "replace")
            _log(f"skip (not a zip, not hashable raw): {os.path.basename(path)}")
            return None
        except OSError as e:
            _log(f"skip (unreadable zip {e!r}): {os.path.basename(path)}")
            return None
        if not lib.rc_hash_generate_from_buffer(buf, console_id, data, len(data)):
            return None
        return buf.value.decode("ascii", "replace")
    if not lib.rc_hash_generate_from_file(buf, console_id, path.encode()):
        return None                     # e.g. .chd (needs libchdr) -> seeded from the workstation
    return buf.value.decode("ascii", "replace")


def _cached_keys():
    """All gameid:* cacheKeys, read-only. sqlite3 stdlib is present on ROCKNIX."""
    import sqlite3
    db = sqlite3.connect(f"file:{PROXY_DB}?mode=ro", uri=True)
    try:
        return {k.split(":", 1)[1] for (k,) in
                db.execute("SELECT cacheKey FROM api_cache WHERE cacheKey LIKE 'gameid:%'")}
    finally:
        db.close()


def _dorequest(form, timeout=20):
    body = urllib.parse.urlencode(form).encode("ascii")
    req = urllib.request.Request(
        PROXY + "/dorequest.php", data=body, method="POST",
        headers={"User-Agent": "ra-seed-sweep/1",
                 "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _login():
    sys.path.insert(0, ROOT)
    from ra_proxy import _read_credentials
    u, p = _read_credentials()
    if not (u and p):
        return None, None
    try:
        body = _dorequest({"r": "login2", "u": u, "p": p})
    except Exception as e:
        _log(f"login2 failed ({e!r}) -- offline? retrying next run")
        return None, None
    if not body.get("Success"):
        return None, None
    return body.get("User") or u, body.get("Token")


def _seed_game(user, token, rom_hash, name):
    """Pull one game's full offline set through the proxy (which caches it)."""
    body = _dorequest({"r": "gameid", "m": rom_hash})
    gid = int(body.get("GameID") or 0)
    if not body.get("Success"):
        raise RuntimeError(f"gameid: {body.get('Error')}")
    if gid <= 0:
        _log(f"  {name}: not in RA's database (cached as unknown -- honest offline answer)")
        return 0
    for r in ("patch", "unlocks", "startsession"):
        form = {"r": r, "u": user, "t": token, "g": str(gid)}
        if r != "patch":
            form["h"] = "0"             # softcore -- the only mode the offline chain serves
        _dorequest(form)
    _log(f"  {name}: seeded game {gid}")
    return gid


_status_cache = {}


def _status(**kw):
    """Merge-write the public status file the Settings 'Offline cache' row reads.
    Best-effort: status must never break a sweep."""
    _status_cache.update(kw)
    _status_cache["ts"] = int(time.time())
    try:
        tmp = STATUS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_status_cache, f)
        os.replace(tmp, STATUS_PATH)
    except OSError:
        pass


def _load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    check_only = "--check" in args
    # single-instance lock: the boot timer, the daily timer, a dlplay poke and a
    # manual run must never hash concurrently (double SD I/O, racing state writes)
    lock = open("/tmp/ra-seed-sweep.lock", "w")
    try:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _log("another sweep is already running -- exiting")
        return 0
    try:
        with open(STATUS_PATH) as f:
            _status_cache.update(json.load(f))
    except (OSError, ValueError):
        pass
    if _game_running():
        _log("a game is running -- deferring to the next timer run")
        _status(running=False, note="deferred: a game was running")
        return 0
    if not os.path.exists(PROXY_DB):
        _log("no proxy db -- RAOfflineProxy not set up on this device")
        return 0
    _status(running=True, note="sweeping")

    state = _load_state()
    new_files = []

    # pass 1: files the state has never hashed (cheap: stat only). The hash is
    # computed ONCE per path+size+mtime and remembered forever.
    for sysdir, console in sorted(CONSOLES.items()):
        d = os.path.join(ROMS_ROOT, sysdir)
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            ext = os.path.splitext(fn)[1].lower()
            if ext in ROM_EXT_SKIP or fn.startswith("."):
                continue
            if console in DISC_CONSOLES and ext not in DISC_EXT_OK:
                continue
            path = os.path.join(d, fn)
            if not os.path.isfile(path):
                continue
            st = os.stat(path)
            key = f"{path}|{st.st_size}|{int(st.st_mtime)}"
            if state.get(key) is not None:
                continue
            new_files.append((path, console, key))

    if new_files:
        _log(f"{len(new_files)} new/changed file(s) to hash")
        lib = _load_lib()
        for n, (path, console, key) in enumerate(new_files):
            h = _hash_rom(lib, path, console)
            state[key] = h if h is not None else ""   # "" = unhashable, never retried
            if n % 100 == 99:
                _save_state(state)   # checkpoint: an hour-long first pass must survive a crash
                _log(f"  hashed {n + 1}/{len(new_files)}")
        _save_state(state)   # hashes are durable even if seeding below fails

    # pass 2: recompute what's missing from the FULL state every run (a set
    # difference, no file I/O) -- so capped, failed, or offline-skipped games
    # are retried next run instead of being lost behind the "already hashed" mark.
    cached = _cached_keys()
    by_hash = {}
    for key, h in state.items():
        if h and h not in cached:
            by_hash.setdefault(h, key.split("|", 1)[0])
    missing = [(path, None, h) for h, path in sorted(by_hash.items(), key=lambda kv: kv[1])]

    _status(games=sum(1 for h in state.values() if h), missing=len(missing))
    if not missing:
        _log("cache complete -- every hashed ROM is seeded")
        _status(running=False, note="complete")
        return 0
    if check_only:
        for path, _k, h in missing:
            _log(f"MISSING {h}  {os.path.basename(path)}")
        _log(f"--check: {len(missing)} game(s) need seeding")
        return 0

    user, token = _login()
    if not token:
        _status(running=False, note="offline -- will fetch next time the device is online")
        return 0            # offline or no creds -- state kept, next online run seeds
    seeded = unknown = failed = 0
    for n, (path, _k, h) in enumerate(missing):
        if n >= MAX_SEEDS_PER_RUN:
            _log(f"seed cap ({MAX_SEEDS_PER_RUN}) reached -- the rest continues next run")
            break
        name = os.path.splitext(os.path.basename(path))[0]
        try:
            gid = _seed_game(user, token, h, name)
            seeded += 1 if gid else 0
            unknown += 0 if gid else 1
        except Exception as e:
            _log(f"  {name}: seed failed ({e!r})")
            failed += 1
        time.sleep(0.3)     # polite pacing -- never hammer RA's API in a burst
    _log(f"done: {seeded} seeded, {unknown} not in RA, {failed} failed")
    left = len(missing) - seeded - unknown   # failed items are still missing
    _status(running=False, missing=max(0, left),
            note="complete" if left <= 0 and not failed else f"{seeded} fetched this pass")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
