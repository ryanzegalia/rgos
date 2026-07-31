# SPDX-License-Identifier: GPL-2.0-or-later
# dlplayctl.py - Settings-side control for the Download Play portal (dlplay/server.py).
#
# The portal is ON-DEMAND: a systemd unit (dlplay.service, NOT enabled) that Settings
# starts and stops; the daemon also self-exits after ~15 idle minutes, so "forgot to
# turn it off" costs nothing. status_line() is the INFO-row getter -- TTL-cached like
# sysinfo/netops getters because effective() runs on every draw of a visible row.

import socket
import subprocess
import time

_UNIT = "dlplay.service"
_PORT = 8480
_cache = {"t": 0.0, "v": ""}


def _run(args, timeout=8.0):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.1.1", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def active():
    return _run(["systemctl", "is-active", _UNIT]) == "active"


def start():
    _run(["systemctl", "start", _UNIT])
    _cache["t"] = 0.0


def stop():
    _run(["systemctl", "stop", _UNIT])
    _cache["t"] = 0.0


def status_line():
    now = time.monotonic()
    if now - _cache["t"] > 3.0:
        if active():
            _cache["v"] = "On -- http://%s:%d" % (_ip() or "?", _PORT)
        else:
            _cache["v"] = "Off"
        _cache["t"] = now
    return _cache["v"]
