#!/usr/bin/env bash
set -euo pipefail

DAEMON_JSON="/etc/docker/daemon.json"
OVERLAY_SIZE="1g"
DRY_RUN=0
NO_RESTART=0

usage() {
  cat <<'EOF'
BranchBox gVisor Ephemeral Writable Overlay Configurator

Configures Docker's `runsc` runtime in /etc/docker/daemon.json with:
  --platform=systrap
  --overlay2=root:self,size=<size>

So read-only hardened containers can write ephemeral temp/cache files without EROFS or extra RAM.

Options:
  --daemon-json <path>  Override target daemon.json (default: /etc/docker/daemon.json)
  --size <size>         Overlay size cap (default: 1g)
  --dry-run             Print resulting JSON without modifying daemon.json or restarting Docker
  --no-restart          Update daemon.json without restarting Docker or running smoke test
  -h, --help            Show help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --daemon-json)
      DAEMON_JSON="$2"
      shift 2
      ;;
    --size)
      OVERLAY_SIZE="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --no-restart)
      NO_RESTART=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[gvisor-overlay] ERROR: Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

log() {
  echo "[gvisor-overlay] $*"
}

err() {
  echo "[gvisor-overlay] ERROR: $*" >&2
  exit 1
}

if [[ "${DRY_RUN}" -eq 0 && "${EUID}" -ne 0 ]]; then
  err "Must be run as root (e.g., sudo $0), or pass --dry-run to preview."
fi

command -v jq >/dev/null 2>&1 || err "'jq' is required."

RUNSC_PATH="$(command -v runsc || echo "/usr/local/bin/runsc")"

BASE_JSON='{}'
if [[ -f "${DAEMON_JSON}" ]]; then
  jq empty "${DAEMON_JSON}" >/dev/null 2>&1 || err "Existing ${DAEMON_JSON} is not valid JSON."
  BASE_JSON="$(cat "${DAEMON_JSON}")"
fi

UPDATED_JSON="$(
  printf '%s' "${BASE_JSON}" | jq --arg runsc_path "${RUNSC_PATH}" --arg overlay "--overlay2=root:self,size=${OVERLAY_SIZE}" '
    .runtimes = (.runtimes // {}) |
    .runtimes.runsc = ((.runtimes.runsc // {}) + {
      "path": ((.runtimes.runsc.path // "") | if length > 0 then . else $runsc_path end),
      "runtimeArgs": (
        ((.runtimes.runsc.runtimeArgs // [])
          | map(select(
              (startswith("--overlay2") | not)
              and (startswith("--overlay") | not)
              and . != "--platform=systrap"
            ))
        ) + ["--platform=systrap", $overlay]
      )
    })
  '
)"

if [[ "${DRY_RUN}" -eq 1 ]]; then
  printf '%s\n' "${UPDATED_JSON}"
  exit 0
fi

mkdir -p "$(dirname "${DAEMON_JSON}")"
if [[ -f "${DAEMON_JSON}" ]]; then
  backup="${DAEMON_JSON}.bak.$(date +%Y%m%d%H%M%S)"
  cp "${DAEMON_JSON}" "${backup}"
  log "Backed up existing ${DAEMON_JSON} to ${backup}"
fi

tmp_file="$(mktemp /tmp/daemon-json-XXXXXX)"
trap 'rm -f "${tmp_file}"' EXIT
printf '%s\n' "${UPDATED_JSON}" > "${tmp_file}"
jq empty "${tmp_file}" >/dev/null 2>&1 || err "Generated invalid JSON; aborting."
install -m 0644 -o root -g root "${tmp_file}" "${DAEMON_JSON}"
log "Updated ${DAEMON_JSON} with runsc --overlay2=root:self,size=${OVERLAY_SIZE}."

if [[ "${NO_RESTART}" -eq 1 ]]; then
  log "--no-restart requested; restart Docker manually ('sudo systemctl restart docker') to apply."
  exit 0
fi

command -v docker >/dev/null 2>&1 || err "'docker' is required for daemon restart and verification."
if command -v systemctl >/dev/null 2>&1; then
  log "Restarting Docker daemon..."
  systemctl restart docker
fi

for _ in $(seq 1 15); do
  if docker info >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

docker info --format '{{json .Runtimes}}' | jq -e '.runsc' >/dev/null 2>&1 || err "runsc runtime missing after Docker restart."
log "Verifying writable --overlay2 inside read-only gVisor container..."
docker run --rm --runtime=runsc --read-only alpine sh -c 'touch /var/tmp/bb_overlay_ok && rm -f /var/tmp/bb_overlay_ok'
log "gVisor --overlay2=root:self,size=${OVERLAY_SIZE} verified cleanly."
