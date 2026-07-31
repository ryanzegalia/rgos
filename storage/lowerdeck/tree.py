#!/usr/bin/env python3
# Compact sway tree dump: per-output app_id / focus / fullscreen / visible / size.
import sys, json
t = json.load(sys.stdin)
def walk(n, out):
    for c in n.get("nodes", []) + n.get("floating_nodes", []):
        if c.get("app_id"):
            r = c.get("rect", {})
            print(f"  {out}: {c.get('app_id')} focus={c.get('focused')} "
                  f"fs={c.get('fullscreen_mode')} vis={c.get('visible')} "
                  f"{r.get('width')}x{r.get('height')}")
        walk(c, out)
for o in t.get("nodes", []):
    nm = o.get("name")
    if nm in ("DSI-1", "DSI-2", "__i3_scratch"):
        print(f"OUTPUT {nm}")
        walk(o, nm)