# SPDX-License-Identifier: GPL-2.0-or-later
"""ra_login.py -- verify RetroAchievements credentials and go offline-ready.

The offline seed serves achievements for any game, but AUTH still needs one online
login (RA has to hand back a token; it can't be pre-shipped). This is that step,
run from Settings -> Achievements: read the username+password the user typed into
system.cfg, call RA's login2, and on success:
  * write ra_login_status.json (the Settings 'Status' row + the in-game 'not logged
    in' surface both read it) -> green "Logged in as X",
  * cache the login2 response into the offline proxy DB (login2::<user>) so every
    later game works OFFLINE immediately, without waiting for a game launch to seed it.

Standalone + best-effort: any failure writes a 'failed' status and never raises.

  python3 ra_login.py            # verify the creds currently in system.cfg
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request

SYSTEM_CFG = "/storage/.config/system/configs/system.cfg"
STATUS_PATH = "/storage/lowerdeck/ra_login_status.json"
PROXY_DB = "/storage/.config/raofflineproxy/proxy.sqlite3"
RA = "https://retroachievements.org"


def _cfg_value(path, key):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                k, sep, v = line.partition("=")
                if sep and k.strip() == key:
                    return v.strip()
    except OSError:
        pass
    return None


def _read_credentials():
    return (_cfg_value(SYSTEM_CFG, "global.retroachievements.username"),
            _cfg_value(SYSTEM_CFG, "global.retroachievements.password"))


def write_status(**kw):
    kw["ts"] = int(time.time())
    try:
        tmp = STATUS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(kw, f)
        os.replace(tmp, STATUS_PATH)
    except OSError:
        pass


def _login2(username, password):
    body = urllib.parse.urlencode({"r": "login2", "u": username, "p": password}).encode("ascii")
    req = urllib.request.Request(RA + "/dorequest.php", data=body, method="POST",
                                 headers={"User-Agent": "rgos-ra-login/1",
                                          "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = r.read().decode("utf-8", "replace")
    return raw, json.loads(raw)


def _cache_login2(username, raw_body):
    """Seed login2::<user> into the offline proxy so offline login works right away."""
    if not os.path.exists(PROXY_DB):
        return
    try:
        import sqlite3
        db = sqlite3.connect(PROXY_DB, timeout=5)
        now = int(time.time())
        db.execute("""INSERT INTO api_cache (cacheKey, responseBody, cachedAt, firstCachedAt)
                      VALUES (?, ?, ?, ?)
                      ON CONFLICT(cacheKey) DO UPDATE SET
                        responseBody=excluded.responseBody, cachedAt=excluded.cachedAt""",
                   (f"login2::{username}", raw_body, now, now))
        db.commit()
        db.close()
    except Exception as e:
        print(f"[ra-login] proxy cache failed: {e!r}", file=sys.stderr)


def verify():
    user, pw = _read_credentials()
    if not user or not pw:
        write_status(status="nocreds")
        print("[ra-login] no username/password set", file=sys.stderr)
        return 1
    write_status(status="checking", user=user)
    try:
        raw, body = _login2(user, pw)
    except Exception as e:
        write_status(status="offline", user=user, error=str(e))
        print(f"[ra-login] login error (offline?): {e!r}", file=sys.stderr)
        return 2
    if body.get("Success"):
        name = body.get("User") or user
        write_status(status="ok", user=name,
                     score=body.get("Score", 0),
                     softcore=body.get("SoftcoreScore", 0))
        _cache_login2(name, raw)
        print(f"[ra-login] logged in as {name}", file=sys.stderr)
        return 0
    write_status(status="failed", user=user, error=body.get("Error") or "rejected")
    print(f"[ra-login] rejected: {body.get('Error')}", file=sys.stderr)
    return 3


def read_status():
    try:
        with open(STATUS_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


if __name__ == "__main__":
    sys.exit(verify())
