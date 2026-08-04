#!/bin/bash
# Boot-wire for the lowerdeck catalog: wait for the sway socket + headless ES's :1234 IPC
# (the launch backend), then bring the catalog up via the SAME relaunch path used in dev
# (spawn-then-move placement + splash tiling included). Installed as catalog.service in
# /storage/.config/system.d/ (WantedBy=rocknix.target, same pattern as lowerdeck-menu).
for i in $(seq 1 120); do
    if [ -S /var/run/0-runtime-dir/sway-ipc.0.sock ] && \
       curl -s --max-time 1 http://127.0.0.1:1234/caps >/dev/null 2>&1; then
        break
    fi
    sleep 1
done
sleep 2
exec bash /storage/lowerdeck/relaunch-catalog.sh
