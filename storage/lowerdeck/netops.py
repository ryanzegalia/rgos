# SPDX-License-Identifier: GPL-2.0-or-later
"""
netops.py -- NetworkManager (nmcli) wrapper for the lowerdeck Network settings.

SDL-free, like devapply/syscfg. Two calling shapes:
  * INFO getters (status_line / ip_line) are called by settings_model.effective() on EVERY
    draw of a visible row, so they are TTL-cached (_cached) and always use --rescan no --
    NM's own background scan cache answers instantly; we never block a frame on a radio scan.
  * connect() can take many seconds (DHCP, WPA handshake) -- the VIEW runs it on a background
    thread (settings_view._wifi_connect); it must never be called from the touch handler.

Device-verified formats (RG DS, ROCKNIX 20260601, NetworkManager, 2026-07-02):
  nmcli -t -f IN-USE,SSID,SIGNAL,SECURITY dev wifi list  ->  "*:homewifi:80:WPA2"
  nmcli -t -f NAME,TYPE connection show                  ->  "homewifi:802-11-wireless"
  nmcli -t radio wifi                                    ->  "enabled"
  nmcli -t -f IP4.ADDRESS dev show wlan0                 ->  "IP4.ADDRESS[1]:<ip>/24"

-t values escape ':' as '\\:' (an SSID can contain colons), so splitting goes through
_tsplit, never str.split. The WiFi toggle also persists wifi.enabled to system.cfg (the
firmware's boot-time radio state) so the row reads back the truth via the normal DEVICE path.
"""

import subprocess
import sys
import threading
import time

import syscfg

NMCLI = "nmcli"           # in PATH on ROCKNIX; keep unqualified so tests can stub PATH
WIFI_DEV = "wlan0"

_TTL = 5.0                # INFO getter cache: nmcli round-trip is ~50-150ms, not per-frame
_cache = {}


class NetError(Exception):
    """nmcli failed (missing, non-zero exit, timeout). Message is the last stderr line,
    trimmed -- shown verbatim in the view's toast, so keep it short and honest."""


def _run(args, timeout=10.0):
    try:
        r = subprocess.run([NMCLI] + args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        raise NetError("nmcli: %s" % type(e).__name__)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "nmcli failed").strip().splitlines()
        raise NetError((msg[-1] if msg else "nmcli failed")[:96])
    return r.stdout


def _cached(name, fn):
    now = time.monotonic()
    hit = _cache.get(name)
    if hit is not None and hit[0] > now:
        return hit[1]
    val = fn()
    _cache[name] = (now + _TTL, val)
    return val


def invalidate():
    """Drop all cached reads -- call after any state change (toggle, connect, forget)."""
    _cache.clear()


def _tsplit(line):
    """Split one nmcli -t line on unescaped ':' and unescape '\\:' / '\\\\' in the fields."""
    out, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


# ---------- radio ----------

def wifi_enabled():
    try:
        prefetch_networks()   # network rows are visible -> keep the picker's scan warm
        return _cached("radio", lambda: _run(["-t", "radio", "wifi"]).strip() == "enabled")
    except NetError:
        return False


def set_wifi_enabled(value):
    """DEVICE-row apply: value is the row's '0'/'1' choice string. Flips the radio live and
    persists wifi.enabled (the firmware's boot radio state) so the row reads back truth.

    Runs OFF-THREAD (latency audit 2026-07-10 #2): nmcli can stall for seconds on a wedged
    driver and this is wired straight into the settings tap handler (render thread). The
    worker persists only after the flip lands (apply-before-persist, same contract as the
    sync version); on failure nothing persists and the toggle self-corrects on the next
    TTL-cached readback."""
    on = str(value).strip() in ("1", "true", "on")

    def _work():
        try:
            _run(["radio", "wifi", "on" if on else "off"])
            syscfg.set_key("wifi.enabled", "1" if on else "0")
        except Exception as e:
            print("netops: wifi toggle failed: %s" % e, file=sys.stderr, flush=True)
        finally:
            invalidate()
    threading.Thread(target=_work, daemon=True, name="wifi-toggle").start()


# ---------- reads (INFO getters -- TTL-cached, never rescan) ----------

def _wifi_rows():
    """[(in_use, ssid, signal, security)] from NM's cached scan list (instant, no rescan)."""
    rows = []
    for line in _run(["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY",
                      "dev", "wifi", "list", "--rescan", "no"]).splitlines():
        f = _tsplit(line)
        if len(f) < 4 or not f[1]:
            continue                      # hidden SSID or malformed -- nothing to show
        rows.append((f[0].strip() == "*", f[1], f[2], f[3]))
    return rows


def _saved_names():
    names = set()
    for line in _run(["-t", "-f", "NAME,TYPE", "connection", "show"]).splitlines():
        f = _tsplit(line)
        if len(f) >= 2 and f[1] == "802-11-wireless":
            names.add(f[0])
    return names


def status_line():
    """'homewifi  (80%)' or 'Not connected' / 'WiFi off' -- the Connected-to INFO row."""
    def fetch():
        if not _run(["-t", "radio", "wifi"]).strip() == "enabled":
            return "WiFi off"
        for in_use, ssid, sig, _sec in _wifi_rows():
            if in_use:
                return "%s  (%s%%)" % (ssid, sig)
        return "Not connected"
    try:
        return _cached("status", fetch)
    except NetError:
        return "unavailable"


def ip_line():
    """This device's IPv4 on the WiFi interface, or '-'."""
    def fetch():
        for line in _run(["-t", "-f", "IP4.ADDRESS", "dev", "show", WIFI_DEV]).splitlines():
            f = _tsplit(line)
            if len(f) >= 2 and f[1]:
                return f[1].split("/")[0]
        return "-"
    try:
        return _cached("ip", fetch)
    except NetError:
        return "-"


# ---------- the network picker + join ----------

def pick_networks():
    """Networks for the picker: [(ssid, label, secured, saved)] sorted strongest-first,
    deduped by SSID (an AP with 2.4+5GHz shows once, at its best signal). TTL-cached like
    the INFO getters (latency audit 2026-07-10 #7): opening the picker runs on the tap
    stack, and this was the one nmcli read path that paid two process spawns every open.
    prefetch_networks() warms the cache off-thread while the Network rows are visible."""
    return _cached("scan", _scan_networks)


_scan_busy = False


def prefetch_networks():
    """Warm the picker's scan cache off-thread (no-op while fresh or already scanning).
    Piggybacked on wifi_enabled() -- i.e. it fires only while a Network row is drawn --
    so the first picker open is served from cache instead of spawning nmcli on the tap."""
    global _scan_busy
    hit = _cache.get("scan")
    if _scan_busy or (hit is not None and hit[0] > time.monotonic()):
        return
    _scan_busy = True

    def _w():
        global _scan_busy
        try:
            pick_networks()
        except NetError:
            pass
        finally:
            _scan_busy = False
    threading.Thread(target=_w, daemon=True, name="wifi-prefetch").start()


def _scan_networks():
    rows = _wifi_rows()
    saved = _saved_names()
    best = {}
    for in_use, ssid, sig, sec in rows:
        try:
            sigi = int(sig)
        except ValueError:
            sigi = 0
        cur = best.get(ssid)
        if cur is None or sigi > cur[0]:
            best[ssid] = (sigi, in_use, sec)
    out = []
    for ssid, (sigi, in_use, sec) in sorted(best.items(), key=lambda kv: -kv[1][0]):
        secured = bool(sec.strip()) and sec.strip() != "--"
        tags = []
        if in_use:
            tags.append("connected")
        elif ssid in saved:
            tags.append("saved")
        if secured and not tags:
            tags.append("locked")
        label = "%s   %d%%%s" % (ssid, sigi, ("   [%s]" % ", ".join(tags)) if tags else "")
        out.append((ssid, label, secured, ssid in saved))
    return out


def needs_password(ssid):
    """WARNING (no callers today): synchronous nmcli -- if this gets wired to a UI
    action, run it off the tap thread like connect()/set_wifi_enabled().
    True when joining `ssid` requires a passphrase we don't have (secured + not saved)."""
    saved = _saved_names()
    if ssid in saved:
        return False
    for _in_use, name, _sig, sec in _wifi_rows():
        if name == ssid:
            return bool(sec.strip()) and sec.strip() != "--"
    return False


def connect(ssid, password=None):
    """Join a network. Saved profile -> bring it up; new -> create it (nmcli saves it on
    success). SLOW (up to ~30s) -- background thread only. On a failed NEW join, delete the
    half-created profile so the next attempt starts clean instead of 'up'-ing a broken save."""
    if ssid in _saved_names() and not password:
        _run(["connection", "up", "id", ssid], timeout=35.0)
    else:
        args = ["dev", "wifi", "connect", ssid]
        if password:
            args += ["password", password]
        try:
            _run(args, timeout=35.0)
        except NetError:
            try:
                _run(["connection", "delete", "id", ssid], timeout=10.0)
            except NetError:
                pass
            raise
    invalidate()


def forget(ssid):
    _run(["connection", "delete", "id", ssid], timeout=10.0)
    invalidate()
