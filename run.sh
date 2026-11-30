#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${ROOT_DIR}"

ACTION="up"
DO_BUILD=1
ATTACH_LOGS=0
FALLBACK_MODE=0

usage() {
  cat <<'EOF'
BranchBox Unified Runner

Usage:
  ./run.sh [command] [options]

Commands:
  up        Build tap-sidecar/backend/frontend images and start all services (default)
  down      Stop and remove all BranchBox core containers
  restart   Restart backend (orchestrator) and frontend (web)
  build     Build tap-sidecar, orchestrator, and web images without starting
  logs      Follow logs from traefik, redis, orchestrator, and web
  status    Show container status and /api/system/health output
  audit     Run security audit (./scripts/security-audit.sh --fixture)

Options:
  --no-build   Skip Docker image builds on 'up' (builds tap-sidecar only if missing)
  --attach     Tail service logs after startup
  --fallback   Force SANDBOX_RUNTIME=runc and REQUIRE_GVISOR=false for non-gVisor hosts
  -h, --help   Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    up|down|restart|build|logs|status|audit)
      ACTION="$1"
      shift
      ;;
    --no-build)
      DO_BUILD=0
      shift
      ;;
    --attach|-f)
      ATTACH_LOGS=1
      shift
      ;;
    --fallback)
      FALLBACK_MODE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[branchbox] Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

log() {
  echo "[branchbox] $*"
}

err() {
  echo "[branchbox] ERROR: $*" >&2
  exit 1
}

require_prereqs() {
  command -v docker >/dev/null 2>&1 || err "Docker CLI not found in PATH."
  docker compose version >/dev/null 2>&1 || err "Docker Compose v2 plugin ('docker compose') not available."
  docker info >/dev/null 2>&1 || err "Docker daemon is not reachable. Start Docker first (e.g. sudo systemctl start docker)."
}

ensure_env_and_dirs() {
  if [[ ! -f "${ROOT_DIR}/.env" ]]; then
    if [[ -f "${ROOT_DIR}/.env.example" ]]; then
      cp "${ROOT_DIR}/.env.example" "${ROOT_DIR}/.env"
      log "Created ${ROOT_DIR}/.env from .env.example"
    else
      err "Missing both .env and .env.example in ${ROOT_DIR}."
    fi
  fi

  # Load .env cleanly for port/runtime reporting while preserving explicit CLI overrides
  set -a
  # shellcheck disable=SC1091
  source "${ROOT_DIR}/.env"
  set +a

  local sandbox_dir="${SANDBOX_BASE_DIR:-/tmp/branchbox-sandboxes}"
  mkdir -p "${sandbox_dir}"
  chmod 1777 "${sandbox_dir}" >/dev/null 2>&1 || true

  if [[ "${FALLBACK_MODE}" -eq 1 ]]; then
    export SANDBOX_RUNTIME="runc"
    export REQUIRE_GVISOR="false"
    log "Fallback runtime override active (SANDBOX_RUNTIME=runc, REQUIRE_GVISOR=false)"
  fi

  local req_gvisor="${REQUIRE_GVISOR:-true}"
  local runtimes_json
  runtimes_json="$(docker info --format '{{json .Runtimes}}' 2>/dev/null || echo '{}')"
  if [[ "${req_gvisor,,}" == "true" ]] && [[ "${runtimes_json}" != *'"runsc"'* ]]; then
    echo "[branchbox] ERROR: REQUIRE_GVISOR=true in .env, but 'runsc' is not registered in Docker." >&2
    echo "[branchbox] Fix with ONE of:" >&2
    echo "  1) Install gVisor cleanly: sudo ./scripts/setup-gvisor.sh" >&2
    echo "  2) Or run in non-gVisor fallback mode: ./run.sh --fallback" >&2
    exit 1
  fi
}

build_images() {
  log "Building Phase 4 tap sidecar image (branchbox-tap:latest)..."
  docker compose --profile build build tap-sidecar
  log "Building backend (orchestrator) and frontend (web) images..."
  docker compose build orchestrator web
}

print_endpoints() {
  local web_port="${WEB_PORT:-3002}"
  local api_port="${ORCHESTRATOR_PORT:-8000}"

  echo ""
  echo "=== BranchBox Running Services ==="
  docker compose ps
  echo ""
  echo "  Frontend (via Traefik) : http://branchbox.localtest.me"
  echo "  Frontend (Direct Next) : http://localhost:${web_port}"
  echo "  Backend API (FastAPI)  : http://localhost:${api_port}  (health: /api/system/health)"
  echo "  Traefik Dashboard      : http://localhost:8080"
  echo ""
  echo "  Follow logs : ./run.sh logs"
  echo "  Stop stack  : ./run.sh down"
}

require_prereqs

case "${ACTION}" in
  build)
    ensure_env_and_dirs
    build_images
    log "All images built cleanly."
    ;;
  up)
    ensure_env_and_dirs
    if [[ "${DO_BUILD}" -eq 1 ]]; then
      build_images
    elif ! docker image inspect "${TAP_IMAGE:-branchbox-tap:latest}" >/dev/null 2>&1; then
      log "Tap sidecar image '${TAP_IMAGE:-branchbox-tap:latest}' not found; building it..."
      docker compose --profile build build tap-sidecar
    fi

    log "Starting BranchBox backend (traefik, redis, orchestrator) and frontend (web)..."
    docker compose up -d --wait traefik redis orchestrator web
    print_endpoints

    if command -v curl >/dev/null 2>&1; then
      local_api_port="${ORCHESTRATOR_PORT:-8000}"
      log "System health:"
      curl -fsS "http://127.0.0.1:${local_api_port}/api/system/health" || true
      echo ""
    fi

    if [[ "${ATTACH_LOGS}" -eq 1 ]]; then
      exec docker compose logs -f traefik redis orchestrator web
    fi
    ;;
  down)
    log "Stopping BranchBox core services..."
    docker compose down
    ;;
  restart)
    ensure_env_and_dirs
    log "Restarting orchestrator and web..."
    docker compose up -d --wait --force-recreate orchestrator web
    print_endpoints
    ;;
  logs)
    exec docker compose logs -f traefik redis orchestrator web
    ;;
  status)
    ensure_env_and_dirs
    docker compose ps
    if command -v curl >/dev/null 2>&1; then
      echo ""
      curl -fsS "http://127.0.0.1:${ORCHESTRATOR_PORT:-8000}/api/system/health" || echo "Orchestrator unreachable"
      echo ""
    fi
    ;;
  audit)
    ensure_env_and_dirs
    exec "${ROOT_DIR}/scripts/security-audit.sh" --fixture
    ;;
esac
