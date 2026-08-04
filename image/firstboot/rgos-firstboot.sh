#!/bin/bash
# rgos-firstboot.sh -- consume the one-time setup file that the RGOS setup page (or
# the on-device wizard) drops on the card, apply it, then delete the file so the
# credentials don't sit on the card afterward. Runs once at first boot via
# rgos-firstboot.service. Image build installs this at /usr/lib/rgos/.
#
# The file is plain KEY=VALUE (see docs/distribution.md for the schema). It is parsed
# line by line, never sourced -- a Wi-Fi password can contain $, `, etc., and sourcing
# would execute it.
#
# Sinks:
#   Wi-Fi  -> ROCKNIX settings (system.cfg) + its own wifictl helper (NetworkManager/iwd).
#   ScreenScraper + RetroAchievements logins -> /storage/lowerdeck/config.local.json (the
#     frontend's gitignored per-user override; see storage/lowerdeck/main.py).
#   RetroAchievements also -> retroarch.cfg, where RetroArch actually reads it to unlock.

. /etc/profile 2>/dev/null || true   # brings in get_setting/set_setting (same as wifictl)

LOG=/storage/.config/rgos-firstboot.log
DONE=/storage/.config/.rgos-setup-done
exec >>"$LOG" 2>&1
echo "=== rgos-firstboot $(date) ==="

# 1. find the setup file: FAT boot partition first, /storage fallback (wizard writes there).
CONF=""
for c in /flash/rgos-setup.conf /storage/rgos-setup.conf; do
  [ -f "$c" ] && { CONF="$c"; break; }
done
[ -z "$CONF" ] && { echo "no rgos-setup.conf found; nothing to do"; exit 0; }
echo "reading $CONF"

# 2. parse KEY=VALUE (split on the first =, keep the rest; strip a trailing CR from
#    Windows-written files). No eval.
WIFI_SSID=; WIFI_PSK=; WIFI_COUNTRY=; SS_USER=; SS_PASSWORD=; RA_USERNAME=; RA_PASSWORD=; TIMEZONE=
while IFS='=' read -r key val; do
  key=${key%$'\r'}; val=${val%$'\r'}
  case "$key" in ''|\#*) continue ;; esac
  case "$key" in
    WIFI_SSID)    WIFI_SSID=$val ;;
    WIFI_PSK)     WIFI_PSK=$val ;;
    WIFI_COUNTRY) WIFI_COUNTRY=$val ;;
    SS_USER)      SS_USER=$val ;;
    SS_PASSWORD)  SS_PASSWORD=$val ;;
    RA_USERNAME)  RA_USERNAME=$val ;;
    RA_PASSWORD)  RA_PASSWORD=$val ;;
    TIMEZONE)     TIMEZONE=$val ;;
  esac
done < "$CONF"

# 3. Wi-Fi via ROCKNIX's own settings + helper (NetworkManager/iwd backend).
if [ -n "$WIFI_SSID" ]; then
  set_setting wifi.ssid "$WIFI_SSID"
  set_setting wifi.key  "$WIFI_PSK"
  [ -n "$WIFI_COUNTRY" ] && set_setting wifi.country "$WIFI_COUNTRY"
  set_setting wifi.enabled 1
  echo "wifi: ssid set, connecting via wifictl"
  /usr/bin/wifictl enable  || true
  /usr/bin/wifictl connect || true
fi

# 4. timezone (optional, best effort).
[ -n "$TIMEZONE" ] && { set_setting system.timezone "$TIMEZONE" || true; }

# 5. logins -> config.local.json. python3 is the frontend's runtime, so it's always
#    present, and json.dump handles quoting/odd characters that shell would mangle.
if [ -n "$SS_USER$RA_USERNAME" ]; then
  SS_USER="$SS_USER" SS_PASSWORD="$SS_PASSWORD" \
  RA_USERNAME="$RA_USERNAME" RA_PASSWORD="$RA_PASSWORD" \
  python3 - <<'PY'
import json, os
p = "/storage/lowerdeck/config.local.json"
try:
    cfg = json.load(open(p))
    cfg = cfg if isinstance(cfg, dict) else {}
except Exception:
    cfg = {}
ss_u = os.environ.get("SS_USER", "")
ra_u = os.environ.get("RA_USERNAME", "")
if ss_u:
    cfg["screenscraper"] = {"user": ss_u, "password": os.environ.get("SS_PASSWORD", "")}
if ra_u:
    cfg["retroachievements"] = {"username": ra_u, "password": os.environ.get("RA_PASSWORD", "")}
json.dump(cfg, open(p, "w"), indent=2)
try: os.chmod(p, 0o600)
except OSError: pass
print("seeded config.local.json:", [k for k in ("screenscraper", "retroachievements") if k in cfg])
PY
fi

# 6. RetroAchievements also lives in retroarch.cfg -- that's where RetroArch reads it to
#    unlock achievements at runtime. Update the keys in place, append any that are missing.
RA_CFG=/storage/.config/retroarch/retroarch.cfg
if [ -n "$RA_USERNAME" ] && [ -f "$RA_CFG" ]; then
  RA_USERNAME="$RA_USERNAME" RA_PASSWORD="$RA_PASSWORD" RA_CFG="$RA_CFG" python3 - <<'PY'
import os, re
p = os.environ["RA_CFG"]
want = {
    "cheevos_enable": "true",
    "cheevos_username": os.environ["RA_USERNAME"],
    "cheevos_password": os.environ.get("RA_PASSWORD", ""),
}
seen, out = set(), []
for ln in open(p).read().splitlines():
    m = re.match(r'\s*([a-z0-9_]+)\s*=', ln)
    k = m.group(1) if m else None
    if k in want:
        out.append('%s = "%s"' % (k, want[k])); seen.add(k)
    else:
        out.append(ln)
for k, v in want.items():
    if k not in seen:
        out.append('%s = "%s"' % (k, v))
open(p, "w").write("\n".join(out) + "\n")
print("updated retroarch.cfg cheevos keys")
PY
fi

# 7. delete the setup file so the credentials don't linger. /flash is read-only vfat,
#    so remount it writable just long enough to remove the file.
case "$CONF" in
  /flash/*)
    mount -o remount,rw /flash 2>/dev/null || true
    rm -f "$CONF"; sync
    mount -o remount,ro /flash 2>/dev/null || true
    ;;
  *) rm -f "$CONF" ;;
esac
echo "removed $CONF"

touch "$DONE"
echo "first-boot setup complete"