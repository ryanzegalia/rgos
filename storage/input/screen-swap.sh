#!/bin/sh
# True dual-screen SWAP for RG DS (FUNCTION+R3).  RG DS fork, 2026-06-09.
#
# OLD behavior (bug): moved ES to the other panel and powered the vacated panel
# OFF -> one screen dark.  That is a one-way MOVE, not a swap.
#
# NEW behavior: swap WHATEVER is on each panel, keeping BOTH panels powered.
#   * 2 surfaces (e.g. in-game: RetroArch on DSI-2 + lowerdeck on DSI-1, or later
#     menu-mode: ES on DSI-2 + lowerdeck-menu on DSI-1) -> swap them with two
#     move calls fired back-to-back.  Neither panel powers off; both stay live.
#   * 1 surface (menu today, before lowerdeck-menu exists) -> move it to the
#     other panel and leave the vacated panel POWERED ON (Sway bg), never blank.
# Never powers a panel off.  Idempotent app discovery via the Sway tree.

export SWAYSOCK=$(find /run -maxdepth 3 -name 'sway-ipc*' 2>/dev/null | head -1)
[ -z "$SWAYSOCK" ] && exit 1

# Collect (app_key, output) for every app surface we care about. app_key is a
# stable selector usable in swaymsg. RetroArch has no app_id, so match by title.
SURF=$(swaymsg -t get_tree --raw 2>/dev/null | python3 -c '
import json,sys
t=json.load(sys.stdin); rows=[]
def sel(n):
    aid=n.get("app_id")
    if aid: return ("app_id", aid)
    ttl=n.get("name") or ""
    if ttl.startswith("RetroArch"): return ("title", "RetroArch.*")
    return None
def walk(n,o=None):
    if n.get("type")=="output": o=n.get("name")
    s=sel(n)
    if s and o: rows.append((s[0], s[1], o))
    for c in n.get("nodes",[])+n.get("floating_nodes",[]): walk(c,o)
walk(t)
# dedupe by (kind,key) keeping first output
seen=set(); out=[]
for k,v,o in rows:
    if (k,v) in seen: continue
    seen.add((k,v)); out.append("%s\t%s\t%s" % (k,v,o))
print("\n".join(out))
')

# Parse into arrays (POSIX sh: use newline-separated, count lines).
N=$(printf '%s\n' "$SURF" | grep -c . )

other() { [ "$1" = "DSI-2" ] && echo DSI-1 || echo DSI-2; }
move() { # kind key output
    if [ "$1" = "app_id" ]; then
        swaymsg "[app_id=\"$2\"] move container to output $3, focus" >/dev/null 2>&1
    else
        swaymsg "[title=\"$2\"] move container to output $3, focus" >/dev/null 2>&1
    fi
}

if [ "$N" -ge 2 ]; then
    # Take the first two distinct surfaces and swap their outputs.
    L1=$(printf '%s\n' "$SURF" | sed -n '1p')
    L2=$(printf '%s\n' "$SURF" | sed -n '2p')
    K1=$(printf '%s' "$L1" | cut -f1); V1=$(printf '%s' "$L1" | cut -f2); O1=$(printf '%s' "$L1" | cut -f3)
    K2=$(printf '%s' "$L2" | cut -f1); V2=$(printf '%s' "$L2" | cut -f2); O2=$(printf '%s' "$L2" | cut -f3)
    # ensure both panels are on, then swap (both move calls, no power-off)
    swaymsg "output DSI-1 power on" >/dev/null 2>&1
    swaymsg "output DSI-2 power on" >/dev/null 2>&1
    if [ "$O1" = "$O2" ]; then
        # both on the same panel (shouldn't happen in dual-screen) -> push 2nd to other
        move "$K2" "$V2" "$(other "$O1")"
    else
        move "$K1" "$V1" "$O2"
        move "$K2" "$V2" "$O1"
    fi
elif [ "$N" -eq 1 ]; then
    # single surface (menu today): move it across, keep the vacated panel ON.
    L1=$(printf '%s\n' "$SURF" | sed -n '1p')
    K1=$(printf '%s' "$L1" | cut -f1); V1=$(printf '%s' "$L1" | cut -f2); O1=$(printf '%s' "$L1" | cut -f3)
    DST=$(other "$O1")
    swaymsg "output $DST power on" >/dev/null 2>&1
    move "$K1" "$V1" "$DST"
    # NOTE: deliberately do NOT power off $O1 - leave both panels lit.
fi
exit 0
