#!/bin/bash
# Launch the menu splash daemon fully detached and return immediately.
pkill -f menu_splash.py 2>/dev/null
sleep 1
setsid bash /storage/lowerdeck-menu/run-splash.sh > /tmp/splash-live.log 2>&1 < /dev/null &
