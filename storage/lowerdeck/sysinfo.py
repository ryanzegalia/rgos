# SPDX-License-Identifier: GPL-2.0-or-later
"""
sysinfo.py -- read-only device facts for the Settings ABOUT category (INFO rows).

Each getter returns a short display string and never raises -- an INFO row must render
something even when a source file is missing. Called by settings_model.effective() on every
draw of a visible row, so anything beyond a trivial read is TTL-cached. All sources are
plain file reads (no subprocess): /etc/os-release, /proc, /sys, devicetree, statvfs.

Device-verified sources (RG DS, ROCKNIX 20260601, 2026-07-02):
  /etc/os-release            OS_NAME / OS_VERSION / BUILD_ID
  /sys/firmware/devicetree/base/model   "Anbernic RG DS" (NUL-terminated)
  /sys/class/power_supply/battery/{capacity,status}
  /proc/uptime               "1989.98 6944.56"
"""

import os
import time

_TTL = 2.0
_cache = {}


def _cached(name, fn, fallback="-"):
    now = time.monotonic()
    hit = _cache.get(name)
    if hit is not None and hit[0] > now:
        return hit[1]
    try:
        val = fn() or fallback
    except Exception:
        val = fallback
    _cache[name] = (now + _TTL, val)
    return val


def _read(path):
    with open(path, "r", errors="ignore") as f:
        return f.read()


def _os_release():
    kv = {}
    for line in _read("/etc/os-release").splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            kv[k.strip()] = v.strip().strip('"')
    return kv


def os_version():
    """'ROCKNIX 20260601 (e7b9e9a)' -- name, version, short build id."""
    def fetch():
        kv = _os_release()
        name = kv.get("OS_NAME") or kv.get("NAME") or "?"
        ver = kv.get("OS_VERSION") or kv.get("VERSION") or "?"
        build = kv.get("BUILD_ID", "")[:9]
        return "%s %s%s" % (name, ver, (" (%s)" % build) if build else "")
    return _cached("osver", fetch)


def device_model():
    def fetch():
        return _read("/sys/firmware/devicetree/base/model").strip("\x00").strip()
    return _cached("model", fetch)


def kernel():
    def fetch():
        u = os.uname()
        return "%s (%s)" % (u.release, u.machine)
    return _cached("kernel", fetch)


def hostname():
    def fetch():
        return os.uname().nodename
    return _cached("host", fetch)


def storage():
    """'68.8G free of 230.3G' for /storage (games + saves + everything user-owned)."""
    def fetch():
        st = os.statvfs("/storage")
        free = st.f_bavail * st.f_frsize / (1024 ** 3)
        total = st.f_blocks * st.f_frsize / (1024 ** 3)
        return "%.1fG free of %.1fG" % (free, total)
    return _cached("disk", fetch)


def battery():
    """'100%  (Full)' / '73%  (Discharging)' from the kernel battery class."""
    def fetch():
        base = "/sys/class/power_supply/battery"
        cap = _read(base + "/capacity").strip()
        status = _read(base + "/status").strip()
        return "%s%%  (%s)" % (cap, status)
    return _cached("batt", fetch)


def uptime():
    def fetch():
        secs = float(_read("/proc/uptime").split()[0])
        m = int(secs // 60)
        if m < 60:
            return "%dm" % m
        return "%dh %02dm" % (m // 60, m % 60)
    return _cached("uptime", fetch)