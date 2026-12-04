#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if docker buildx version >/dev/null 2>&1; then
  export DOCKER_BUILDKIT=1
else
  export DOCKER_BUILDKIT=0
fi
export BUILDKIT_PROGRESS="${BUILDKIT_PROGRESS:-plain}"

log() {
  echo "[prewarm-cache] $*"
}

build_image() {
  local dockerfile="$1"
  local tag="$2"
  local context="$3"
  if docker buildx version >/dev/null 2>&1; then
    docker buildx build \
      --load \
      --label "branchbox.prewarmed=true" \
      -f "${dockerfile}" \
      -t "${tag}" \
      "${context}"
  else
    docker build \
      --label "branchbox.prewarmed=true" \
      -f "${dockerfile}" \
      -t "${tag}" \
      "${context}"
  fi
}

log "Pre-warming BranchBox base images in dependency order..."

log "1/4 Building branchbox-base-node20:latest..."
build_image "${REPO_ROOT}/infra/templates/Dockerfile.base-node20" branchbox-base-node20:latest "${REPO_ROOT}/infra/templates"

log "2/4 Building branchbox-base-python-ml:latest..."
build_image "${REPO_ROOT}/infra/templates/Dockerfile.base-python-ml" branchbox-base-python-ml:latest "${REPO_ROOT}/infra/templates"

log "3/4 Building branchbox-base-polyglot:latest (extends branchbox-base-python-ml)..."
build_image "${REPO_ROOT}/infra/templates/Dockerfile.base-polyglot" branchbox-base-polyglot:latest "${REPO_ROOT}/infra/templates"

log "4/4 Building branchbox-tap:latest..."
build_image "${REPO_ROOT}/apps/tap-sidecar/Dockerfile" branchbox-tap:latest "${REPO_ROOT}/apps/tap-sidecar"

log "Verifying pre-warmed image labels..."
for img in \
  branchbox-base-node20:latest \
  branchbox-base-python-ml:latest \
  branchbox-base-polyglot:latest \
  branchbox-tap:latest
do
  label_val="$(docker image inspect -f '{{ index .Config.Labels "branchbox.prewarmed" }}' "${img}" 2>/dev/null || true)"
  if [[ "${label_val}" != "true" ]]; then
    echo "[prewarm-cache] ERROR: ${img} missing branchbox.prewarmed=true label." >&2
    exit 1
  fi
  log "  [OK] ${img} (branchbox.prewarmed=true)"
done

log "Ensuring backing sidecar images (postgres:16-alpine, redis:7-alpine) are cached..."
docker pull postgres:16-alpine >/dev/null 2>&1 || log "  [WARN] Could not pull postgres:16-alpine (continuing)"
docker pull redis:7-alpine >/dev/null 2>&1 || log "  [WARN] Could not pull redis:7-alpine (continuing)"

log "All pre-warmed base images built and cached cleanly."
