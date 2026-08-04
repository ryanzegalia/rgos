#!/bin/bash
# fe-watchdog.sh -- RG DS lowerdeck frontend health watchdog (belt-and-suspenders).
# Fires every ~30s via fe-watchdog.timer. Escalation ladder:
#   L0  ES :1234 healthy + both windows mapped   -> nothing
#   L1  a window missing (ES healthy)            -> relaunch-catalog.sh
#   L2  ES :1234 dead ~90s                       -> restart sway -> essway -> menu -> catalog
#   L2-FAST  cold-boot EGL wedge in essway log   -> immediate compositor restart (no 90s wait)
#   L3  ES :1234 still dead ~180s                -> reboot (ultimate backstop)
# Dev pause: touch /tmp/fe-watchdog.pause   (auto-clears on reboot)
# Log: /var/log/fe-watchdog.log
set +e
LOG=/var/log/fe-watchdog.log
STATE=/tmp/fe-watchdog.fails
PAUSE=/tmp/fe-watchdog.pause
SOCK=/var/run/0-runtime-dir/sway-ipc.0.sock
export SWAYSOCK="$SOCK" XDG_RUNTIME_DIR=/var/run/0-runtime-dir WAYLAND_DISPLAY=wayland-1

log(){ echo "$(date '+%F %T') $*" >> "$LOG" 2>/dev/null; }
caps_ok(){ curl -s --max-time 3 http://127.0.0.1:1234/caps 2>/dev/null | grep -q Version; }

WEDGE_TS=/tmp/fe-watchdog.wedge   # last launch-wedge essway-restart epoch (cooldown guard)
# LAUNCH-WEDGE: ES answers :1234 (caps_ok PASSES) but a launch never actually spawned the
# emulator -- the catalog logged a launch-timeout in the last ~45s AND runemu's log (exec.log)
# did NOT advance. This wedge is invisible to caps_ok (HTTP is alive), so detect it explicitly:
# a real launch updates exec.log within its ~8s window; a wedge leaves it stale. Verified live
# 2026-06-14: ES headless wedges after a game, accepting /launch (HTTP 200) but never exec'ing
# runemu -> games "look like they load then bounce to the menu". Fix = restart essway.
launch_wedge(){
  local lt ex
  lt=$(journalctl -u catalog-test.service --since '45 sec ago' --no-pager -o short-unix 2>/dev/null \
        | grep -a 'game ended (launch-timeout)' | tail -1 | cut -d. -f1)
  [ -z "$lt" ] && return 1
  ex=$(stat -c %Y /var/log/exec.log 2>/dev/null || echo 0)
  [ "$ex" -lt $((lt - 15)) ] && return 0   # runemu never ran for that launch -> ES is wedged
  return 1
}

# L2: the compositor-level restart (the fix a dumb ES retry can't do).
# The EGL wedge lives in sway; essway's own Restart=always can never clear it.
l2_restart(){
  systemctl stop essway lowerdeck-menu 2>/dev/null
  systemctl reset-failed essway 2>/dev/null
  systemctl restart sway 2>/dev/null
  for i in $(seq 1 20); do [ -S "$SOCK" ] && break; sleep 1; done
  sleep 2
  systemctl start essway 2>/dev/null
  for i in $(seq 1 15); do caps_ok && break; sleep 1; done
  if caps_ok; then
    systemctl start lowerdeck-menu 2>/dev/null; sleep 2
    bash /storage/lowerdeck/relaunch-catalog.sh >> "$LOG" 2>&1
    echo 0 > "$STATE"
    systemctl restart handoff 2>/dev/null   # sway restart kills the RGDS wallpaper
    log "L2: stack restored OK"
  else
    log "L2: sway restart did NOT restore :1234 -> will reboot at check 6"
  fi
}

# trim the log if it ever grows large
[ -f "$LOG" ] && [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 1000000 ] && { tail -n 300 "$LOG" > "$LOG.t" 2>/dev/null && mv "$LOG.t" "$LOG"; }

# dev pause -- never fight the user while they iterate
[ -f "$PAUSE" ] && exit 0

fails=$(cat "$STATE" 2>/dev/null); [ -z "$fails" ] && fails=0

if caps_ok; then
  [ "$fails" -ne 0 ] && log "ES :1234 healthy again (was fails=$fails)"
  echo 0 > "$STATE"
  # SELF-HEAL the launch-wedge (ES alive on :1234 but a launch never spawned runemu): restart
  # essway (headless -> the on-screen catalog survives). 120s cooldown so a still-broken retry
  # can't loop-restart. After the restart the next tap launches cleanly on the fresh ES.
  # L2-SEGV (2026-07-07): canary-independent EGL-wedge detection. The old signal was
  # stock ES crash-looping with 'Could not initialize EGL' -- but a caps-answering
  # backend (es_shim) hides that, and L1 then relaunches GL clients into the wedge
  # forever. Detect the client SEGV loop itself early in boot -> compositor restart.
  if [ "$(cut -d. -f1 /proc/uptime)" -lt 300 ] &&      [ "$(journalctl -b --since '90 sec ago' --no-pager 2>/dev/null | grep -c 'status=11/SEGV')" -ge 2 ]; then
    nowts=$(date +%s); lastts=$(cat "$WEDGE_TS" 2>/dev/null || echo 0)
    if [ $((nowts - lastts)) -ge 120 ]; then
      echo "$nowts" > "$WEDGE_TS"
      log "L2-SEGV: GL clients SEGV-looping early in boot -> compositor restart"
      l2_restart
      exit 0
    fi
  fi
  if launch_wedge; then
    nowts=$(date +%s); lastts=$(cat "$WEDGE_TS" 2>/dev/null || echo 0)
    if [ $((nowts - lastts)) -ge 120 ]; then
      echo "$nowts" > "$WEDGE_TS"
      log "LAUNCH-WEDGE: :1234 up but a launch never ran runemu -> restart essway"
      systemctl restart essway 2>/dev/null
    fi
    exit 0
  fi
  # L1: window-presence check (catalog must be on the tree; so must the menu splash)
  tree=$(swaymsg -t get_tree 2>/dev/null)
  if ! echo "$tree" | grep -q lowerdeck-catalog; then
    log "L1: catalog window missing -> relaunch-catalog.sh"
    bash /storage/lowerdeck/relaunch-catalog.sh >> "$LOG" 2>&1
  elif ! echo "$tree" | grep -q lowerdeck-menu; then
    log "L1: menu window missing -> start menu + re-place"
    systemctl start lowerdeck-menu 2>/dev/null
    sleep 2
    bash /storage/lowerdeck/relaunch-catalog.sh >> "$LOG" 2>&1
  else
    # L1b -- DEVICE-WIDE TOP-SCREEN INVARIANT (generic, NOT per-game): when NO game is
    # running, DSI-2 MUST show the lowerdeck-menu splash. ANY game/port that quit and left
    # the top screen black or mis-tiled is self-healed here within one tick (~30s) -- no
    # per-game code, nothing has to register. Gated on /runningGame so a legitimately
    # fullscreen game on DSI-2 is never disturbed. Both windows are present (else branch),
    # so this is the LIGHT re-tile (restore-topscreen.sh), not a catalog relaunch.
    if curl -s --max-time 2 http://127.0.0.1:1234/runningGame 2>/dev/null | grep -q 'NO GAME RUNNING'; then
      on_dsi2=$(echo "$tree" | python3 /storage/lowerdeck/dsi2_app.py 2>/dev/null)
      if [ "$on_dsi2" != "lowerdeck-menu" ]; then
        log "L1b INVARIANT: no game running but DSI-2='$on_dsi2' (!=lowerdeck-menu) -> restore-topscreen.sh"
        bash /storage/lowerdeck/restore-topscreen.sh >> "$LOG" 2>&1
      fi
    fi
  fi
  exit 0
fi

# ES (the launch backend / EGL canary) is DOWN
fails=$((fails+1)); echo "$fails" > "$STATE"
log "ES :1234 DOWN (consecutive=$fails)"

# L3 backstop: still dead after ~180s of trying -> reboot
if [ "$fails" -ge 6 ]; then
  log "L3: ES still down after $fails checks -> REBOOT"
  echo 0 > "$STATE"
  systemctl reboot
  exit 0
fi

# L2-FAST: cold-boot EGL wedge. ES crash-loops with "Could not initialize EGL"
# and CANNOT self-heal when the wedge is sticky (verified 2026-06-12: happens
# with AND without the boot animation; ~50% of cold boots). Don't burn 90s of
# checks -- restart the compositor on the first confirmed sighting.
if [ "$fails" -lt 3 ] && [ "$(cut -d. -f1 /proc/uptime)" -lt 240 ] && \
   journalctl -b -u essway -n 80 --no-pager 2>/dev/null | grep -q 'Could not initialize EGL'; then
  log "L2-FAST: boot EGL wedge -> immediate compositor restart"
  l2_restart
  exit 0
fi

# L2: one compositor-level restart at ~90s
if [ "$fails" -eq 3 ]; then
  log "L2: restart sway -> essway -> menu -> catalog"
  l2_restart
  exit 0
fi

# checks 1,2,4,5: light nudge (essway has Restart=always; just make sure it's not stopped)
systemctl start essway 2>/dev/null
exit 0
