#!/bin/bash
# start_es_shim.sh -- essway ExecStart replacement (2026-07-07).
# Runs lowerdeck's es_shim.py instead of headless EmulationStation.
# Sources es_settings first: the stock start_es.sh did this and it owns
# timezone sync, locale generation and SDL env -- keep that behavior.
# Revert to stock ES: delete /storage/.config/system.d/essway.service.d/override.conf,
# systemctl daemon-reload, systemctl restart essway.
. /usr/bin/es_settings
exec /usr/bin/python3 /storage/lowerdeck/es_shim.py
