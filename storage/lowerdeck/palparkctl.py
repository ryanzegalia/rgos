# SPDX-License-Identifier: GPL-2.0-or-later
# palparkctl.py - deck-side control for the Pal Park bank service (palpark-cli serve).
#
# The bank is ON-DEMAND like dlplay: a systemd unit (palpark.service, NOT enabled)
# that the PAL PARK deck starts when it opens; the daemon self-exits after ~15 idle
# minutes once no deck is connected, so "forgot to close it" costs nothing.

import subprocess
import time

_UNIT = "palpark.service"
PORT = 8490
_cache = {"t": 0.0, "v": ""}


def _run(args, timeout=8.0):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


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
        _cache["v"] = ("On -- localhost:%d" % PORT) if active() else "Off"
        _cache["t"] = now
    return _cache["v"]
