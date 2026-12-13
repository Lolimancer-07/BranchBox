#!/usr/bin/env bash
set -euo pipefail

GVISOR_BASE_URL="${GVISOR_BASE_URL:-https://storage.googleapis.com/gvisor/releases/release/latest}"
DAEMON_JSON="/etc/docker/daemon.json"
INSTALL_DIR="/usr/local/bin"

log() {
  echo "[setup-gvisor] $*"
}

err() {
  echo "[setup-gvisor] ERROR: $*" >&2
  exit 1
}

if [[ "${EUID}" -ne 0 ]]; then
  err "This script must be run as root (e.g., sudo $0)."
fi

RAW_ARCH="$(uname -m)"
case "${RAW_ARCH}" in
  x86_64|amd64)
    GVISOR_ARCH="x86_64"
    ;;
  aarch64|arm64)
    GVISOR_ARCH="aarch64"
    ;;
  *)
    err "Unsupported CPU architecture '${RAW_ARCH}'. gVisor supports x86_64 and aarch64."
    ;;
esac

DISTRO_ID="unknown"
DISTRO_LIKE=""
if [[ -f /etc/os-release ]]; then
  # shellcheck disable=SC1091
  source /etc/os-release
  DISTRO_ID="${ID:-unknown}"
  DISTRO_LIKE="${ID_LIKE:-}"
fi

ensure_host_deps() {
  local missing=()
  for cmd in curl jq sha512sum docker systemctl; do
    if ! command -v "${cmd}" >/dev/null 2>&1; then
      missing+=("${cmd}")
    fi
  done

  if [[ ${#missing[@]} -eq 0 ]]; then
    return 0
  fi

  log "Installing missing prerequisites (${missing[*]}) on distro=${DISTRO_ID}..."
  if [[ "${DISTRO_ID}" == "arch" || "${DISTRO_LIKE}" == *"arch"* ]]; then
    pacman -Sy --noconfirm --needed curl jq coreutils
  elif [[ "${DISTRO_ID}" == "debian" || "${DISTRO_ID}" == "ubuntu" || "${DISTRO_LIKE}" == *"debian"* || "${DISTRO_LIKE}" == *"ubuntu"* ]]; then
    apt-get update -y
    apt-get install -y --no-install-recommends curl jq ca-certificates coreutils
  else
    err "Missing required tools (${missing[*]}) and unsupported package manager for '${DISTRO_ID}'."
  fi
}

install_gvisor_debian_apt_fallback() {
  log "Attempting Debian/Ubuntu apt fallback for runsc if apt repo is desired..."
  apt-get update -y
  apt-get install -y --no-install-recommends apt-transport-https ca-certificates curl gnupg
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://gvisor.dev/archive.key | gpg --dearmor -o /etc/apt/keyrings/gvisor-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" \
    > /etc/apt/sources.list.d/gvisor.list
  apt-get update -y
  apt-get install -y runsc
}

install_gvisor_verified_binaries() {
  local tmpdir
  tmpdir="$(mktemp -d /tmp/gvisor-install-XXXXXX)"
  trap 'rm -rf "${tmpdir}"' RETURN

  local release_url="${GVISOR_BASE_URL}/${GVISOR_ARCH}"
  log "Downloading runsc and containerd-shim-runsc-v1 (${GVISOR_ARCH}) from ${release_url}..."

  for bin in runsc containerd-shim-runsc-v1; do
    curl -fsSL "${release_url}/${bin}" -o "${tmpdir}/${bin}"
    curl -fsSL "${release_url}/${bin}.sha512" -o "${tmpdir}/${bin}.sha512"

    log "Verifying SHA-512 checksum for ${bin}..."
    (
      cd "${tmpdir}"
      # gVisor .sha512 files contain "<hash>  <filename>"
      sha512sum -c "${bin}.sha512"
    )
    install -m 0755 -o root -g root "${tmpdir}/${bin}" "${INSTALL_DIR}/${bin}"
  done
}

configure_docker_daemon() {
  local runsc_path
  runsc_path="$(command -v runsc || echo "${INSTALL_DIR}/runsc")"

  mkdir -p "$(dirname "${DAEMON_JSON}")"
  if [[ -f "${DAEMON_JSON}" ]]; then
    local backup="${DAEMON_JSON}.bak.$(date +%Y%m%d%H%M%S)"
    cp "${DAEMON_JSON}" "${backup}"
    log "Backed up existing ${DAEMON_JSON} to ${backup}"
    if ! jq empty "${DAEMON_JSON}" >/dev/null 2>&1; then
      err "Existing ${DAEMON_JSON} is not valid JSON. Aborting to avoid corrupting Docker config."
    fi
  else
    echo '{}' > "${DAEMON_JSON}"
  fi

  local updated_tmp
  updated_tmp="$(mktemp /tmp/daemon-json-XXXXXX)"
  jq --arg runsc_path "${runsc_path}" '
    .runtimes = (.runtimes // {}) |
    .runtimes.runsc = {
      "path": $runsc_path,
      "runtimeArgs": [
        "--platform=systrap",
        "--overlay2=root:self,size=1g"
      ]
    }
  ' "${DAEMON_JSON}" > "${updated_tmp}"

  install -m 0644 -o root -g root "${updated_tmp}" "${DAEMON_JSON}"
  rm -f "${updated_tmp}"
  log "Updated ${DAEMON_JSON} with runsc (systrap platform)."
}

verify_installation() {
  log "Restarting Docker daemon..."
  systemctl restart docker

  # Wait briefly for docker socket readiness
  for _ in $(seq 1 15); do
    if docker info >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done

  local runtimes_json
  runtimes_json="$(docker info --format '{{json .Runtimes}}')"
  log "Docker registered runtimes: ${runtimes_json}"
  if ! echo "${runtimes_json}" | jq -e '.runsc' >/dev/null 2>&1; then
    err "runsc runtime did not appear in 'docker info'."
  fi

  log "Running gVisor container smoke test (docker run --rm --runtime=runsc alpine uname -a)..."
  local uname_out
  uname_out="$(docker run --rm --runtime=runsc alpine uname -a)"
  log "Smoke test output: ${uname_out}"
  log "gVisor (runsc) installation and Docker integration complete."
}

ensure_host_deps
if [[ "${USE_DEBIAN_APT:-0}" == "1" && ( "${DISTRO_ID}" == "debian" || "${DISTRO_ID}" == "ubuntu" ) ]]; then
  install_gvisor_debian_apt_fallback
else
  install_gvisor_verified_binaries
fi
configure_docker_daemon
verify_installation
