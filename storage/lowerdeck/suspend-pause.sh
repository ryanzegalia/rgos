#!/bin/sh
# PWR-1: SIGSTOP every running emulator before suspend, SIGCONT on resume.
# ROCKNIX ships this protection for DraStic only (sleep.d quirk 99-drastic-stop); every
# other core suspended mid-JIT with live audio -- savestate/audio corruption risk on wake.
# /usr is RO squashfs, so instead of a sleep.d quirk this runs as ExecStart/ExecStop of
# emu-pause-sleep.service (Before=sleep.target + StopWhenUnneeded): start = pre-suspend,
# stop = post-resume. Actions echo to stdout -> journalctl -u emu-pause-sleep.
#
# A pid the FRONTEND already SIGSTOPped (deck pause, state T) goes on the KEEP list and is
# RE-stopped after resume instead of resumed: the stock 99-drastic-cont quirk CONTs drastic
# unconditionally, which would silently unpause a deliberately paused game across a sleep.

EMUS="drastic retroarch retroarch32 ppsspp dolphin-emu-nogui azahar melonDS flycast duckstation-sa mednafen gzdoom hatari"
STOPPED=/run/emu-pause.stopped
KEEP=/run/emu-pause.keep

state() { awk '/^State:/{print $2}' "/proc/$1/status" 2>/dev/null; }

case "$1" in
  pre)
    : > "$STOPPED"; : > "$KEEP"
    for e in $EMUS; do
      for pid in $(pidof "$e" 2>/dev/null); do
        if [ "$(state "$pid")" = "T" ]; then
          echo "keep-stopped $e $pid"
          echo "$pid" >> "$KEEP"
        elif kill -STOP "$pid" 2>/dev/null; then
          echo "stopped $e $pid"
          echo "$pid" >> "$STOPPED"
        fi
      done
    done
    ;;
  post)
    if [ -f "$STOPPED" ]; then
      while read -r pid; do
        kill -CONT "$pid" 2>/dev/null && echo "resumed $pid"
      done < "$STOPPED"
    fi
    # runs AFTER the sleep.d post quirks -> wins the race: re-assert deliberate pauses
    # that 99-drastic-cont just blind-CONTed
    if [ -f "$KEEP" ]; then
      while read -r pid; do
        kill -STOP "$pid" 2>/dev/null && echo "re-stopped $pid"
      done < "$KEEP"
    fi
    rm -f "$STOPPED" "$KEEP"
    ;;
  *)
    echo "usage: $0 pre|post" >&2
    exit 1
    ;;
esac
exit 0
