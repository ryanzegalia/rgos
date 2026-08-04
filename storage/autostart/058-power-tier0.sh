#!/bin/sh
# 058-power-tier0.sh -- battery tier 0 (2026-07-07)
# 1) wifi power_save on: driver/NM default leaves the radio at full power.
#    Retries in the background because wlan comes up after autostart runs.
# 2) re-assert GPU devfreq governor: ROCKNIX issue #847 -- 008-perfmode
#    reapplies the CPU governor on boot but not the GPU one.
(
  i=0
  while [ $i -lt 30 ]; do
    W=$(iw dev 2>/dev/null | awk '/Interface/{print $2; exit}')
    if [ -n "$W" ]; then
      iw dev "$W" set power_save on 2>/dev/null && break
    fi
    sleep 2
    i=$((i+1))
  done
) &
echo simple_ondemand > /sys/devices/platform/fde60000.gpu/devfreq/fde60000.gpu/governor 2>/dev/null
# 3) re-append the power-profiles hook if a ROCKNIX update regenerated 010-governors
grep -q 'power-profiles.sh' /storage/.config/profile.d/010-governors 2>/dev/null ||   echo '. /storage/lowerdeck/power-profiles.sh' >> /storage/.config/profile.d/010-governors