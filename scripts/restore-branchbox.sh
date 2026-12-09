#!/usr/bin/env bash
set -euo pipefail

# BranchBox restore helper with --dry-run safety check.

DRY_RUN=false
BACKUP_FILE=""
POSTGRES_CONTAINER="${POSTGRES_CONTAINER:-branchbox-postgres}"
POSTGRES_USER="${POSTGRES_USER:-branchbox}"
POSTGRES_DB="${POSTGRES_DB:-branchbox}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    --file)
      BACKUP_FILE="$2"
      shift 2
      ;;
    --help|-h)
      echo "Usage: $0 --file <branchbox-backup-*.tar.gz[.enc]> [--dry-run]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

if [[ -z "${BACKUP_FILE}" ]]; then
  echo "Error: --file <path> is required." >&2
  exit 1
fi
if [[ ! -f "${BACKUP_FILE}" ]]; then
  echo "Error: Backup file not found: ${BACKUP_FILE}" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

TAR_PATH="${BACKUP_FILE}"
if [[ "${BACKUP_FILE}" == *.enc ]]; then
  if [[ -z "${BACKUP_ENCRYPTION_KEY:-}" ]]; then
    echo "Error: BACKUP_ENCRYPTION_KEY is required to decrypt ${BACKUP_FILE}." >&2
    exit 1
  fi
  TAR_PATH="${TMP_DIR}/decrypted.tar.gz"
  if [[ "${DRY_RUN}" == "true" ]]; then
    echo "[restore][dry-run] Would decrypt ${BACKUP_FILE}"
  else
    openssl enc -d -aes-256-cbc -pbkdf2 -pass env:BACKUP_ENCRYPTION_KEY -in "${BACKUP_FILE}" -out "${TAR_PATH}"
  fi
fi

if [[ "${DRY_RUN}" == "true" ]]; then
  if [[ "${BACKUP_FILE}" != *.enc ]]; then
    echo "[restore][dry-run] Archive contents:"
    tar -tzf "${TAR_PATH}" | head -n 40
  fi
  echo "[restore][dry-run] Would restore PostgreSQL into '${POSTGRES_CONTAINER}' and extract volume archives into branchbox-* volumes."
  exit 0
fi

tar -xzf "${TAR_PATH}" -C "${TMP_DIR}"
SNAPSHOT_DIR="$(find "${TMP_DIR}" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
if [[ -z "${SNAPSHOT_DIR}" ]]; then
  echo "Error: Invalid backup archive layout." >&2
  exit 1
fi

if [[ -f "${SNAPSHOT_DIR}/postgres.dump" ]]; then
  echo "[restore] Restoring PostgreSQL dump into '${POSTGRES_CONTAINER}'..."
  docker exec -i "${POSTGRES_CONTAINER}" pg_restore -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" --clean --if-exists < "${SNAPSHOT_DIR}/postgres.dump"
fi

if [[ -d "${SNAPSHOT_DIR}/volumes" ]]; then
  for archive in "${SNAPSHOT_DIR}"/volumes/*.tar.gz; do
    [[ -e "${archive}" ]] || continue
    vol_name="$(basename "${archive}" .tar.gz)"
    if [[ ! "${vol_name}" =~ ^branchbox-(ws|data)-[a-z0-9-]+$ ]]; then
      echo "[restore] Skipping unsafe volume name '${vol_name}'" >&2
      continue
    fi
    echo "[restore] Restoring Docker volume '${vol_name}'..."
    docker volume create "${vol_name}" >/dev/null
    docker run --rm \
      -v "${vol_name}:/target" \
      -v "${SNAPSHOT_DIR}/volumes:/backup:ro" \
      alpine:3.20 \
      sh -c "rm -rf /target/* /target/.[!.]* /target/..?* 2>/dev/null || true; tar -xzf '/backup/${vol_name}.tar.gz' -C /target"
  done
fi

echo "[restore] Completed."
