#!/usr/bin/env bash
set -euo pipefail

KEEP_BUILDER_STORAGE="${DISK_BUILDER_KEEP_STORAGE:-20GB}"

log() {
  echo "[prune-cache $(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"
}

log "Pruning stopped sandbox containers older than 1h..."
docker container prune -f \
  --filter "label=branchbox.managed=true" \
  --filter "until=1h" >/dev/null || true

log "Pruning ephemeral images older than 24h while preserving branchbox.prewarmed=true..."
docker image prune -af \
  --filter "until=24h" \
  --filter "label!=branchbox.prewarmed=true"

log "Pruning stale BuildKit cache keeping ${KEEP_BUILDER_STORAGE}..."
docker builder prune -f --keep-storage "${KEEP_BUILDER_STORAGE}" >/dev/null || true

log "Remaining pre-warmed images:"
docker images --filter "label=branchbox.prewarmed=true" --format "  {{.Repository}}:{{.Tag}} ({{.Size}})"
log "Cache prune completed."
