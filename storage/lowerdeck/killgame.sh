#!/bin/bash
# Safe game-kill for the RG DS dual-screen frontend.  Run as:  bash /storage/lowerdeck/killgame.sh
#
# WHY A SCRIPT (not an inline plink command): a plink / pgrep / pkill command line that CONTAINS the
# text "runemu.sh" (or "retroarch") will SELF-MATCH under `pkill -f` / `pgrep -f` and kill the SSH
# shell running it -> plink exit 128, AND a detached `systemd-run ... pkill -f runemu.sh` kills its
# own bash mid-run. (Hit twice on 2026-06-10.) A script's process cmdline is just THIS path, so its
# internal `pkill -f runemu.sh` matches only the REAL launch wrappers, never itself.
#
# Order matters (lesson 21): kill the WRAPPERS FIRST (proc name "sh", cmdline has runemu.sh) so
# runemu.sh can't RESPAWN retroarch on each kill, THEN kill retroarch.  A stacked launch queue
# otherwise survives everything short of a reboot.
# DraStic stack: kill ITS wrappers first too (start_drastic.sh respawns like runemu),
# then the helper + binary. NB busybox pgrep/pkill -x SILENTLY MATCH NOTHING on this
# build (lesson 57) - use -f with cmdline patterns (this script's own cmdline contains
# only "killgame.sh", so none of these self-match) and ps+awk for the verify counts.
pkill -9 -f runemu.sh
pkill -9 -f start_drastic.sh
pkill -9 -f start_ppsspp.sh
pkill -9 -f start_azahar.sh
sleep 1
killall -9 retroarch 2>/dev/null
killall -9 drastic 2>/dev/null
killall -9 ppsspp 2>/dev/null
killall -9 azahar 2>/dev/null
killall -9 moonlight 2>/dev/null
pkill -9 -f 'gptokeyb -sudokill drastic'
sleep 1
killall -9 retroarch 2>/dev/null
killall -9 drastic 2>/dev/null
killall -9 ppsspp 2>/dev/null
killall -9 azahar 2>/dev/null
killall -9 moonlight 2>/dev/null
pkill -9 -f dolphin-emu-nogui
# the dolphin start script kills gptokeyb only AFTER dolphin exits cleanly; killing the
# wrapper first (above) orphans it -> reap any leftover translator here
killall -9 gptokeyb 2>/dev/null
ra=$(ps | awk '$NF=="retroarch"' | wc -l)
sa=$(ps | awk '$NF=="drastic"' | wc -l)
az=$(ps | awk '$NF=="azahar"' | wc -l)
dol=$(ps | awk '$NF=="dolphin-emu-nog"' | wc -l)
echo "killgame done: retroarch_procs=$ra drastic_procs=$sa azahar_procs=$az dolphin_procs=$dol  game=$(curl -s 127.0.0.1:1234/runningGame)"
# governor restore backstop (2026-07-07): a SIGKILLed runemu chain never runs its own
# CPU/GPU restores -> without this, quitting a performance-pinned game (e.g. NDS) leaves
# the whole menu stuck at max clock. es_shim.py does the same on child exit; this covers
# the case where the shim itself is down.
( . /etc/profile.d/001-functions; . /etc/profile.d/099-freqfunctions
  G=$(get_setting system.cpugovernor); [ -n "$G" ] && $G
  GP=$(get_setting system.gpuperf); gpu_performance_level ${GP:-auto} ) 2>/dev/null
