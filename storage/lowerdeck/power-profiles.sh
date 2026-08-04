# lowerdeck power profiles (2026-07-07) -- per-system CPU frequency brackets.
# LOADED via one appended line in /storage/.config/profile.d/010-governors (which
# /etc/profile.d/099-freqfunctions sources before defining set_cpu_gov -- definitions
# here only CALL set_cpu_gov at runtime, by which point 099 is fully loaded).
# ROCKNIX updates regenerate 010-governors; autostart 058-power-tier0.sh re-appends
# the source line if missing.
#
# Selected per system via <system>.cpugovernor keys in system.cfg; runemu executes the
# value as a shell function at launch and executes system.cpugovernor's value on quit.
# EVERY profile sets BOTH min and max: a profile that only set the governor would
# inherit the previous context's clamp (e.g. NDS pinned at the menu's 1104 cap).
#
# RK3566 OPP steps (kHz): 408000 600000 816000 1104000 1416000 1608000 1800000 1992000
# Floors at 600 for games, never 408: the lowest OPP saturates and limit-cycles
# (MinUI-Zero D14); 600 wins via race-to-idle. Measured draw under load:
# 2.2W @600 / 2.4W @816 / 3.2W @1104 / 4.6W @1416 / 5.8W @1608 (aenertia RK3566 gist).

_ld_clamp() {
  # $1=min_khz $2=max_khz (RK3566: policy0 covers all 4 cores; loop stays generic)
  local P
  for P in /sys/devices/system/cpu/cpufreq/policy*; do
    echo $2 > $P/scaling_max_freq 2>/dev/null
    echo $1 > $P/scaling_min_freq 2>/dev/null
  done
}

eco8()      { set_cpu_gov ondemand; _ld_clamp 600000 1104000; }   # GB/GBC/NES/Atari/SMS...
eco16()     { set_cpu_gov ondemand; _ld_clamp 600000 1416000; }   # SNES/GBA/Genesis/PCE...
ecopsx()    { set_cpu_gov ondemand; _ld_clamp 600000 1800000; }   # PSX-class
menu_eco()  { set_cpu_gov ondemand; _ld_clamp 408000 1608000; }   # catalog/menu -- 1608 ceiling: the catalog render loop needs ~0.5 core, so a 1104 cap saturated it and janked nav (2026-07-07 eve). idle still floors to 408.
perf_full() { _ld_clamp 408000 1992000; set_cpu_gov performance; } # NDS/3DS/PSP/DC/GC/N64/ports
