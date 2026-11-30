#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

export DOCKER_BUILDKIT=1
export BUILDKIT_PROGRESS="${BUILDKIT_PROGRESS:-plain}"

log() {
  echo "[prewarm-cache] $*"
}

log "Pre-warming BranchBox base images in dependency order (DOCKER_BUILDKIT=1)..."

log "1/4 Building branchbox-base-node20:latest..."
docker buildx build \
  --load \
  --label "branchbox.prewarmed=true" \
  -f "${REPO_ROOT}/infra/templates/Dockerfile.base-node20" \
  -t branchbox-base-node20:latest \
  "${REPO_ROOT}/infra/templates"

log "2/4 Building branchbox-base-python-ml:latest..."
docker buildx build \
  --load \
  --label "branchbox.prewarmed=true" \
  -f "${REPO_ROOT}/infra/templates/Dockerfile.base-python-ml" \
  -t branchbox-base-python-ml:latest \
  "${REPO_ROOT}/infra/templates"

log "3/4 Building branchbox-base-polyglot:latest (extends branchbox-base-python-ml)..."
docker buildx build \
  --load \
  --label "branchbox.prewarmed=true" \
  -f "${REPO_ROOT}/infra/templates/Dockerfile.base-polyglot" \
  -t branchbox-base-polyglot:latest \
  "${REPO_ROOT}/infra/templates"

log "4/4 Building branchbox-tap:latest..."
docker buildx build \
  --load \
  --label "branchbox.prewarmed=true" \
  -f "${REPO_ROOT}/apps/tap-sidecar/Dockerfile" \
  -t branchbox-tap:latest \
  "${REPO_ROOT}/apps/tap-sidecar"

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

log "All pre-warmed base images built and cached cleanly."
