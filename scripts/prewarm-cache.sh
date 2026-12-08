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
  local use_buildx=0
  if docker buildx version >/dev/null 2>&1; then
    local drv
    drv="$(docker buildx inspect 2>/dev/null | awk -F': *' '/^Driver:/{print $2; exit}' || true)"
    if [[ -z "${drv}" || "${drv}" == "docker" ]]; then
      use_buildx=1
    fi
  fi
  if [[ "${use_buildx}" == "1" ]]; then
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

log "Ensuring backing sidecar images (postgres:16-alpine, redis:7-alpine, mysql:8-alpine, mongo:7) are cached..."
docker pull postgres:16-alpine >/dev/null 2>&1 || log "  [WARN] Could not pull postgres:16-alpine (continuing)"
docker pull redis:7-alpine >/dev/null 2>&1 || log "  [WARN] Could not pull redis:7-alpine (continuing)"
docker pull mysql:8-alpine >/dev/null 2>&1 || log "  [WARN] Could not pull mysql:8-alpine (continuing)"
docker pull mongo:7 >/dev/null 2>&1 || log "  [WARN] Could not pull mongo:7 (continuing)"

# Optional registry push if local registry container or PUSH_REGISTRY is active
if [[ "${PUSH_REGISTRY:-1}" == "1" ]] && docker inspect -f '{{.State.Running}}' branchbox-registry 2>/dev/null | grep -q true; then
  REG_NET="$(docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' branchbox-registry 2>/dev/null | awk '{print $1}')"
  if [[ -n "${REG_NET}" ]]; then
    log "Syncing pre-warmed base images into internal registry (${REG_NET} -> registry:5000)..."
    tmp_tar_dir="$(mktemp -d)"
    trap 'rm -rf "${tmp_tar_dir}"' RETURN
    for base in branchbox-base-node20 branchbox-base-python-ml branchbox-base-polyglot; do
      src="${base}:latest"
      dst="registry:5000/branchbox/${base}:latest"
      if command -v crane >/dev/null 2>&1 && \
         docker save "${src}" -o "${tmp_tar_dir}/${base}.tar" && \
         crane push "${tmp_tar_dir}/${base}.tar" "127.0.0.1:5000/branchbox/${base}:latest" --insecure >/dev/null 2>&1; then
        log "  [OK] Pushed ${dst} (via host crane)"
      elif docker save "${src}" -o "${tmp_tar_dir}/${base}.tar" && \
         docker run --rm --network "${REG_NET}" -v "${tmp_tar_dir}:/tars:ro" \
           gcr.io/go-containerregistry/crane:debug push "/tars/${base}.tar" "${dst}" --insecure >/dev/null 2>&1; then
        log "  [OK] Pushed ${dst}"
      elif docker tag "${src}" "127.0.0.1:5000/branchbox/${base}:latest" && \
           docker push "127.0.0.1:5000/branchbox/${base}:latest" >/dev/null 2>&1; then
        log "  [OK] Pushed ${dst} (via 127.0.0.1:5000)"
      else
        log "  [WARN] Registry push skipped for ${dst}"
      fi
      rm -f "${tmp_tar_dir}/${base}.tar"
    done
  fi
fi

log "All pre-warmed base images built and cached cleanly."
