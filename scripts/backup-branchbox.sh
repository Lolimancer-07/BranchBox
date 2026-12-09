#!/usr/bin/env bash
set -euo pipefail

# Idempotent BranchBox backup script:
# - PostgreSQL custom-format dump (`pg_dump --format=custom`)
# - Read-only tar.gz archives of `branchbox-ws-*` and `branchbox-data-*` Docker volumes
# - Optional symmetric encryption via BACKUP_ENCRYPTION_KEY (openssl AES-256-CBC + PBKDF2)
# - Optional S3 / Cloudflare R2 / Backblaze B2 upload via BACKUP_S3_BUCKET
# - Retention pruning for older local backup snapshots

BACKUP_ROOT="${BACKUP_ROOT:-/var/backups/branchbox}"
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-7}"
POSTGRES_CONTAINER="${POSTGRES_CONTAINER:-branchbox-postgres}"
POSTGRES_USER="${POSTGRES_USER:-branchbox}"
POSTGRES_DB="${POSTGRES_DB:-branchbox}"
DRY_RUN="${DRY_RUN:-false}"

for arg in "$@"; do
  case "$arg" in
    --dry-run)
      DRY_RUN=true
      ;;
    --help|-h)
      echo "Usage: $0 [--dry-run]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DEST_DIR="${BACKUP_ROOT%/}/${TIMESTAMP}"

echo "[backup] Starting BranchBox backup -> ${DEST_DIR} (dry_run=${DRY_RUN})"

if [[ "$DRY_RUN" != "true" ]]; then
  mkdir -p "${DEST_DIR}/volumes"
fi

# 1. PostgreSQL custom-format dump
PG_DUMP_FILE="${DEST_DIR}/postgres.dump"
if [[ "$DRY_RUN" == "true" ]]; then
  echo "[backup][dry-run] Would run pg_dump --format=custom on container '${POSTGRES_CONTAINER}' -> ${PG_DUMP_FILE}"
else
  if docker inspect "${POSTGRES_CONTAINER}" >/dev/null 2>&1; then
    docker exec "${POSTGRES_CONTAINER}" pg_dump -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" --format=custom > "${PG_DUMP_FILE}"
    echo "[backup] PostgreSQL dump saved (${PG_DUMP_FILE})"
  else
    echo "[backup] Warning: PostgreSQL container '${POSTGRES_CONTAINER}' not running; skipping pg_dump." >&2
  fi
fi

# 2. Persistent workspace & deploy data Docker volumes (read-only mount into ephemeral alpine)
VOLUMES=$(docker volume ls -q | grep -E '^branchbox-(ws|data)-' || true)
for vol in ${VOLUMES}; do
  ARCHIVE_PATH="${DEST_DIR}/volumes/${vol}.tar.gz"
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "[backup][dry-run] Would archive Docker volume '${vol}' (ro) -> ${ARCHIVE_PATH}"
  else
    docker run --rm \
      -v "${vol}:/source:ro" \
      -v "${DEST_DIR}/volumes:/backup" \
      alpine:3.20 \
      tar -czf "/backup/${vol}.tar.gz" -C /source .
    echo "[backup] Volume archive saved (${vol}.tar.gz)"
  fi
done

# 3. Bundle & optionally encrypt
FINAL_ARTIFACT="${BACKUP_ROOT%/}/branchbox-backup-${TIMESTAMP}.tar.gz"
if [[ "$DRY_RUN" == "true" ]]; then
  echo "[backup][dry-run] Would create bundle ${FINAL_ARTIFACT}"
else
  tar -czf "${FINAL_ARTIFACT}" -C "${BACKUP_ROOT%/}" "${TIMESTAMP}"
  rm -rf "${DEST_DIR}"
  if [[ -n "${BACKUP_ENCRYPTION_KEY:-}" ]]; then
    ENC_PATH="${FINAL_ARTIFACT}.enc"
    openssl enc -aes-256-cbc -salt -pbkdf2 -pass env:BACKUP_ENCRYPTION_KEY -in "${FINAL_ARTIFACT}" -out "${ENC_PATH}"
    rm -f "${FINAL_ARTIFACT}"
    FINAL_ARTIFACT="${ENC_PATH}"
    echo "[backup] Encrypted backup written (${FINAL_ARTIFACT})"
  else
    echo "[backup] Unencrypted backup written (${FINAL_ARTIFACT}); set BACKUP_ENCRYPTION_KEY to encrypt at rest."
  fi
fi

# 4. Optional S3 / R2 / B2 upload
if [[ -n "${BACKUP_S3_BUCKET:-}" ]]; then
  S3_PREFIX="${BACKUP_S3_PREFIX:-branchbox-backups}"
  S3_ARGS=()
  if [[ -n "${BACKUP_S3_ENDPOINT:-}" ]]; then
    S3_ARGS+=(--endpoint-url "${BACKUP_S3_ENDPOINT}")
  fi
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "[backup][dry-run] Would upload ${FINAL_ARTIFACT} -> s3://${BACKUP_S3_BUCKET}/${S3_PREFIX}/"
  else
    aws "${S3_ARGS[@]}" s3 cp "${FINAL_ARTIFACT}" "s3://${BACKUP_S3_BUCKET}/${S3_PREFIX}/$(basename "${FINAL_ARTIFACT}")"
    echo "[backup] Uploaded to s3://${BACKUP_S3_BUCKET}/${S3_PREFIX}/"
  fi
fi

# 5. Retention pruning
if [[ "$DRY_RUN" == "true" ]]; then
  echo "[backup][dry-run] Would prune local backups older than ${BACKUP_RETENTION_DAYS} days in ${BACKUP_ROOT}"
elif [[ -d "${BACKUP_ROOT}" ]]; then
  find "${BACKUP_ROOT}" -maxdepth 1 -type f -name 'branchbox-backup-*.tar.gz*' -mtime "+${BACKUP_RETENTION_DAYS}" -delete
fi

echo "[backup] Completed."
