#!/usr/bin/env bash
set -euo pipefail

# One-command Track 3 pre-flight check (env defaults, Compose topology, Traefik config, DNS)

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${1:-}"
if [[ -z "${ENV_FILE}" ]]; then
  if [[ -f "${ROOT_DIR}/.env.prod" ]]; then
    ENV_FILE="${ROOT_DIR}/.env.prod"
  elif [[ -f "${ROOT_DIR}/.env" ]]; then
    ENV_FILE="${ROOT_DIR}/.env"
  else
    ENV_FILE="${ROOT_DIR}/.env.example"
  fi
fi

echo "[check-track3] Using env file: ${ENV_FILE}"
set -a
# shellcheck disable=SC1090
source "${ENV_FILE}"
set +a

BASE_DOMAIN_VAL="${BASE_DOMAIN:-branchbox.localtest.me}"
if [[ "${BASE_DOMAIN_VAL}" == "localtest.me" ]]; then
  BASE_DOMAIN_VAL="branchbox.localtest.me"
fi
DEPLOY_BASE_DOMAIN_VAL="${DEPLOY_BASE_DOMAIN:-apps.${BASE_DOMAIN_VAL}}"

echo "[check-track3] BASE_DOMAIN=${BASE_DOMAIN_VAL}"
echo "[check-track3] DEPLOY_BASE_DOMAIN=${DEPLOY_BASE_DOMAIN_VAL}"
echo "[check-track3] DEFAULT_DEPLOY_MEMORY_MB=${DEFAULT_DEPLOY_MEMORY_MB:-512}, DEFAULT_DEPLOY_CPU=${DEFAULT_DEPLOY_CPU:-1.0}, DEFAULT_IDLE_TIMEOUT_SECONDS=${DEFAULT_IDLE_TIMEOUT_SECONDS:-900}"

# 1. Validate docker-compose dev & prod syntax (before sourcing dev env overrides)
env -i PATH="$PATH" HOME="$HOME" docker compose -f "${ROOT_DIR}/docker-compose.yml" config -q
echo "[check-track3] docker-compose.yml OK"
env -i PATH="$PATH" HOME="$HOME" docker compose --env-file "${ROOT_DIR}/.env.prod.example" -f "${ROOT_DIR}/docker-compose.prod.yml" config -q
echo "[check-track3] docker-compose.prod.yml OK"

# 2. Verify Traefik v3.6+ and Sablier plugin + letsencrypt_http config
grep -q "traefik:v3.6" "${ROOT_DIR}/docker-compose.yml"
grep -q "traefik:v3.6" "${ROOT_DIR}/docker-compose.prod.yml"
grep -q "sablierapp/sablier" "${ROOT_DIR}/docker-compose.yml"
grep -q "letsencrypt_http" "${ROOT_DIR}/traefik/traefik.prod.yml"
grep -q "github.com/sablierapp/sablier" "${ROOT_DIR}/traefik/traefik.yml"
grep -q "github.com/sablierapp/sablier" "${ROOT_DIR}/traefik/traefik.prod.yml"
echo "[check-track3] Traefik v3.6 + letsencrypt_http + Sablier plugin configs OK"

# 3. Best-effort wildcard DNS check for *.apps.<BASE_DOMAIN>
TEST_HOST="healthcheck.${DEPLOY_BASE_DOMAIN_VAL}"
if command -v getent >/dev/null 2>&1; then
  if RESOLVED="$(getent hosts "${TEST_HOST}" 2>/dev/null | awk '{print $1}' | head -n 1)" && [[ -n "${RESOLVED}" ]]; then
    echo "[check-track3] DNS ${TEST_HOST} -> ${RESOLVED} OK"
  else
    echo "[check-track3] Warning: DNS did not resolve '${TEST_HOST}'. Ensure wildcard A record '*.${DEPLOY_BASE_DOMAIN_VAL}' points to your host (or use localtest.me in dev)." >&2
  fi
fi

echo "[check-track3] All pre-flight checks passed."
