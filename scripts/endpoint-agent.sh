#!/usr/bin/env bash
# Endpoint Backup Agent for Linux
# Systemd service: /etc/systemd/system/ethos-endpoint-backup.service
set -euo pipefail

CONFIG_FILE="${HOME}/.ethos-agent/config.json"
NAS_HOST="${NAS_HOST:-nas.myserver.pl}"
NAS_PATH="${NAS_PATH:-/mnt/backups}"
DEVICE_NAME="${DEVICE_NAME:-$(hostname)}"
SOURCE_PATH="${SOURCE_PATH:-/home/}"

log() { echo "[$(date -Iseconds)] $*"; }

if [[ ! -f "$CONFIG_FILE" ]]; then
  log "Config missing: $CONFIG_FILE"
  exit 1
fi

DEVICE_ID=$(jq -r '.device_id' "$CONFIG_FILE")
if [[ -z "$DEVICE_ID" ]]; then
  log "device_id not set"
  exit 1
fi

TIMESTAMP=$(date +%Y%m%d_%H%M%S)
REMOTE_DIR="sftp://${NAS_USER}:${NAS_PASS}@${NAS_HOST}/endpoint/${DEVICE_ID}/${TIMESTAMP}"

log "Starting backup for $DEVICE_NAME ($DEVICE_ID) source=$SOURCE_PATH -> $REMOTE_DIR"

mkdir -p "${HOME}/.ethos-agent/logs"
LOGFILE="${HOME}/.ethos-agent/logs/backup_${TIMESTAMP}.log"

rsync -a --numeric-ids --info=progress2 "${SOURCE_PATH}/" "${REMOTE_DIR}/" >>"$LOGFILE" 2>&1
RET=$?
if [[ $RET -eq 0 ]]; then
  log "Backup completed successfully"
  curl -s -X POST "http://${NAS_HOST}/api/endpoint-backup/devices/${DEVICE_ID}/heartbeat" -d "status=success&ts=${TIMESTAMP}" >/dev/null || true
else
  log "Backup failed with code $RET"
  curl -s -X POST "http://${NAS_HOST}/api/endpoint-backup/devices/${DEVICE_ID}/heartbeat" -d "status=fail&ts=${TIMESTAMP}" >/dev/null || true
  exit $RET
fi