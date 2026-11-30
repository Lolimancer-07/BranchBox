#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SWAP_SIZE_GB="${SWAP_SIZE_GB:-4}"
CRON_FILE="/etc/cron.d/branchbox-maintenance"

log() {
  echo "[provision-vps] $*"
}

err() {
  echo "[provision-vps] ERROR: $*" >&2
  exit 1
}

if [[ "${EUID}" -ne 0 ]]; then
  err "Run as root: sudo $0"
fi

if [[ -f /etc/os-release ]]; then
  # shellcheck disable=SC1091
  source /etc/os-release
else
  err "Cannot detect OS via /etc/os-release."
fi

if [[ "${ID:-}" != "ubuntu" && "${ID:-}" != "debian" ]]; then
  err "Expected Ubuntu 24.04 or Debian 12 VPS (detected ID=${ID:-unknown})."
fi

log "1/7 Updating apt packages & installing prerequisites..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
  ca-certificates \
  cron \
  curl \
  git \
  gnupg \
  jq \
  lsb-release \
  openssl \
  ufw

log "2/7 Installing Docker Engine + Buildx + Compose v2 if absent..."
if ! command -v docker >/dev/null 2>&1; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL "https://download.docker.com/linux/${ID}/gpg" -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo \
    "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/${ID} $(. /etc/os-release && echo "${VERSION_CODENAME}") stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -y
  apt-get install -y --no-install-recommends \
    docker-ce \
    docker-ce-cli \
    containerd.io \
    docker-buildx-plugin \
    docker-compose-plugin
fi

systemctl enable --now docker
docker compose version

log "3/7 Configuring Docker JSON log limits before gVisor integration..."
mkdir -p /etc/docker
if [[ ! -f /etc/docker/daemon.json ]]; then
  echo '{}' > /etc/docker/daemon.json
fi
TMP_DAEMON="$(mktemp /tmp/docker-daemon-XXXXXX)"
jq '. + {
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "20m",
    "max-file": "3"
  }
}' /etc/docker/daemon.json > "${TMP_DAEMON}"
install -m 0644 -o root -g root "${TMP_DAEMON}" /etc/docker/daemon.json
rm -f "${TMP_DAEMON}"

log "4/7 Installing & registering gVisor (runsc --platform=systrap)..."
bash "${SCRIPT_DIR}/setup-gvisor.sh"

log "5/7 Configuring UFW firewall (ports 22, 80, 443 ONLY)..."
ufw --force reset
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp comment "SSH"
ufw allow 80/tcp comment "HTTP ACME/Redirect"
ufw allow 443/tcp comment "HTTPS/WSS Edge"
ufw --force enable
ufw status verbose

log "6/7 Ensuring ${SWAP_SIZE_GB}G swap safety net..."
if ! swapon --show | grep -qE '^(/swapfile|/dev/zram)'; then
  if [[ ! -f /swapfile ]]; then
    fallocate -l "${SWAP_SIZE_GB}G" /swapfile || dd if=/dev/zero of=/swapfile bs=1M count="$((SWAP_SIZE_GB * 1024))" status=progress
    chmod 600 /swapfile
    mkswap /swapfile
  fi
  swapon /swapfile
  if ! grep -q '^/swapfile ' /etc/fstab; then
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
  fi
  sysctl -w vm.swappiness=10 >/dev/null
  echo 'vm.swappiness=10' > /etc/sysctl.d/99-branchbox-swap.conf
else
  log "  Swap/zram already active."
fi

log "7/7 Preparing sandbox scratch dir, ACME storage, and maintenance cron jobs..."
mkdir -p /tmp/branchbox-sandboxes
chmod 1777 /tmp/branchbox-sandboxes

mkdir -p /letsencrypt
touch /letsencrypt/acme.json
chmod 600 /letsencrypt/acme.json

# Pre-create Docker named volume and seed 0600 acme.json for Traefik v3
docker volume create branchbox-letsencrypt >/dev/null
docker run --rm -v branchbox-letsencrypt:/letsencrypt alpine:3.20 sh -c \
  'touch /letsencrypt/acme.json && chmod 600 /letsencrypt/acme.json'

chmod +x "${SCRIPT_DIR}"/*.sh

cat > "${CRON_FILE}" <<EOF
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin

# Prune ephemeral BranchBox build/session caches every 6 hours while protecting prewarmed bases
0 */6 * * * root ${SCRIPT_DIR}/prune-cache.sh >> /var/log/branchbox-prune.log 2>&1

# Weekly refresh of pre-warmed Node20 / Python-ML / Polyglot base images (Sunday 03:00 UTC)
0 3 * * 0 root ${SCRIPT_DIR}/prewarm-cache.sh >> /var/log/branchbox-prewarm.log 2>&1
EOF
chmod 0644 "${CRON_FILE}"
systemctl enable --now cron >/dev/null 2>&1 || true

log "Provisioning complete! Next steps:"
log "  1. cp ${REPO_ROOT}/.env.prod.example ${REPO_ROOT}/.env.prod && edit BASE_DOMAIN, ACME_EMAIL, CF_DNS_API_TOKEN"
log "  2. ${SCRIPT_DIR}/prewarm-cache.sh"
log "  3. docker compose --env-file ${REPO_ROOT}/.env.prod -f ${REPO_ROOT}/docker-compose.prod.yml up -d --build"
log "  4. ${SCRIPT_DIR}/verify-prod.sh <BASE_DOMAIN>"
