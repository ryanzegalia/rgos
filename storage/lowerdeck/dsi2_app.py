#!/usr/bin/env python3
# Reads a `swaymsg -t get_tree` JSON on stdin, prints the app_id of the VISIBLE window
# currently filling the TOP screen (DSI-2), or empty string if none. Used by fe-watchdog.sh
# to enforce the device-wide top-screen invariant (no game running => DSI-2 must be the menu).
import json, sys
try:
    t = json.load(sys.stdin)
except Exception:
    print(""); sys.exit(0)
def vis(n, out):
    if n.get("type") == "output":
        out = n.get("name")
    if out == "DSI-2" and n.get("app_id") and n.get("visible"):
        return n["app_id"]
    for c in n.get("nodes", []) + n.get("floating_nodes", []):
        r = vis(c, out)
        if r:
            return r
    return None
print(vis(t, None) or "")
