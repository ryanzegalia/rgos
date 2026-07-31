#!/bin/sh
# deploy.sh -- push the RGOS repo to a device and run provision-rgds.sh on it.
#
# Run from the repo root on your workstation. Reads the device host from local.config.
# This is the dev loop: edit storage/* here, run ./deploy.sh, the device is updated.
set -eu

SRC="$(cd "$(dirname "$0")" && pwd)"
[ -f "$SRC/local.config" ] && . "$SRC/local.config"
HOST="${RGDS_HOST:?set RGDS_HOST in local.config}"
USER="${RGDS_SSH_USER:-root}"
DEST=/storage/rgos-src

echo "[deploy] syncing repo -> $USER@$HOST:$DEST"
# send only what provision needs; skip git, pycache, and the local config is sent
# separately so the device can read RGDS_LAN_IP etc.
tar cf - -C "$SRC" --exclude=.git --exclude='*.pyc' --exclude=__pycache__ \
    image storage tools provision-rgds.sh \
  | ssh "$USER@$HOST" "mkdir -p $DEST && tar xf - -C $DEST"
[ -f "$SRC/local.config" ] && scp -q "$SRC/local.config" "$USER@$HOST:$DEST/local.config" || true

echo "[deploy] running provision on device"
ssh "$USER@$HOST" "sh $DEST/provision-rgds.sh"
echo "[deploy] done"