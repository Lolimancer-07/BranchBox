#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 || -z "${1:-}" ]]; then
  echo "Usage: $0 <BASE_DOMAIN>" >&2
  exit 1
fi

BASE_DOMAIN="${1#https://}"
BASE_DOMAIN="${BASE_DOMAIN#http://}"
BASE_DOMAIN="${BASE_DOMAIN%%/*}"
BASE_ORIGIN="https://${BASE_DOMAIN}"

TEST_REPO_URL="${TEST_REPO_URL:-https://github.com/heroku/nodejs-getting-started}"
TEST_BRANCH="${TEST_BRANCH:-main}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-180}"

PASS_COUNT=0
FAIL_COUNT=0
SESSION_ID=""
CLEANED_UP=0

pass() {
  echo "[PASS] $*"
  PASS_COUNT=$((PASS_COUNT + 1))
}

fail() {
  echo "[FAIL] $*" >&2
  FAIL_COUNT=$((FAIL_COUNT + 1))
}

cleanup() {
  if [[ -n "${SESSION_ID}" && "${CLEANED_UP}" -eq 0 ]]; then
    curl -fsS -X DELETE "${BASE_ORIGIN}/api/sessions/${SESSION_ID}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

for cmd in curl docker openssl python3; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Required command '${cmd}' missing." >&2
    exit 1
  fi
done

echo "=== BranchBox Production Verification (${BASE_DOMAIN}) ==="

# 1. HTTP -> HTTPS 301 redirect check
HTTP_HEADERS="$(curl -sSI --max-time 10 "http://${BASE_DOMAIN}/" || true)"
HTTP_CODE="$(printf '%s\n' "${HTTP_HEADERS}" | awk 'NR==1 {print $2}')"
HTTP_LOC="$(printf '%s\n' "${HTTP_HEADERS}" | grep -i '^location:' | awk '{print $2}' | tr -d '\r' | head -n1 || true)"
if [[ ( "${HTTP_CODE}" == "301" || "${HTTP_CODE}" == "308" ) && "${HTTP_LOC}" == https://* ]]; then
  pass "HTTP->HTTPS permanent redirect (${HTTP_CODE} -> ${HTTP_LOC})"
else
  fail "Expected HTTP->HTTPS redirect on http://${BASE_DOMAIN}/, got code='${HTTP_CODE}' location='${HTTP_LOC}'"
fi

# 2. Wildcard TLS SAN verification
CERT_TEXT="$(
  echo | openssl s_client -connect "${BASE_DOMAIN}:443" -servername "${BASE_DOMAIN}" 2>/dev/null \
    | openssl x509 -noout -text 2>/dev/null || true
)"
if echo "${CERT_TEXT}" | grep -qF "*.${BASE_DOMAIN}"; then
  CERT_DATES="$(echo | openssl s_client -connect "${BASE_DOMAIN}:443" -servername "${BASE_DOMAIN}" 2>/dev/null | openssl x509 -noout -dates 2>/dev/null | tr '\n' ' ')"
  pass "Valid TLS certificate covers wildcard SAN *.${BASE_DOMAIN} (${CERT_DATES})"
else
  fail "TLS certificate at ${BASE_DOMAIN}:443 does not include wildcard SAN *.${BASE_DOMAIN}"
fi

# 3. /api/system/health reports gvisor_available: true
SYS_HEALTH_JSON="$(curl -fsS --max-time 10 "${BASE_ORIGIN}/api/system/health" || true)"
if JSON_INPUT="${SYS_HEALTH_JSON}" python3 - <<'PY' 2>/dev/null; then
import json, os, sys
d = json.loads(os.environ["JSON_INPUT"])
assert d.get("status") == "ok", d
assert d.get("gvisor_available") is True, d
assert d.get("redis") == "ok" and d.get("docker") == "ok", d
PY
  pass "GET ${BASE_ORIGIN}/api/system/health ok with gvisor_available=true"
else
  fail "System health check failed or gvisor_available!=true: ${SYS_HEALTH_JSON}"
fi

# 4. Pre-warmed base images present locally
PREWARM_MISSING=0
for img in branchbox-base-node20:latest branchbox-base-python-ml:latest branchbox-base-polyglot:latest; do
  if docker image inspect "${img}" >/dev/null 2>&1; then
    pass "Pre-warmed image cached locally: ${img}"
  else
    fail "Missing pre-warmed base image: ${img} (run ./scripts/prewarm-cache.sh)"
    PREWARM_MISSING=$((PREWARM_MISSING + 1))
  fi
done

# 5. Live launch, wildcard HTTPS preview, snapshot persistence & rate-limit headers
ADMIN_ARGS=()
if [[ -n "${ADMIN_BYPASS_TOKEN:-}" ]]; then
  ADMIN_ARGS=(-H "X-BranchBox-Admin-Key: ${ADMIN_BYPASS_TOKEN}")
fi

RESP_HDR_FILE="$(mktemp)"
RESP_BODY_FILE="$(mktemp)"
trap 'rm -f "${RESP_HDR_FILE}" "${RESP_BODY_FILE}"; cleanup' EXIT

CREATE_CODE="$(
  curl -sS -o "${RESP_BODY_FILE}" -D "${RESP_HDR_FILE}" -w "%{http_code}" \
    -X POST "${BASE_ORIGIN}/api/sessions" \
    -H "Content-Type: application/json" \
    "${ADMIN_ARGS[@]}" \
    -d "{\"repo_url\":\"${TEST_REPO_URL}\",\"branches\":[\"${TEST_BRANCH}\"]}" || echo "000"
)"

if grep -qi '^x-ratelimit-limit:' "${RESP_HDR_FILE}" && grep -qi '^x-ratelimit-remaining:' "${RESP_HDR_FILE}"; then
  RL_HEADER="$(grep -i '^x-ratelimit-' "${RESP_HDR_FILE}" | tr '\r\n' ' ')"
  pass "Rate-limit headers present (${RL_HEADER})"
else
  fail "Missing X-RateLimit-* headers on POST /api/sessions (status=${CREATE_CODE})"
fi

if [[ "${CREATE_CODE}" == "201" ]]; then
  SESSION_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["session_id"])' "${RESP_BODY_FILE}")"
  PREVIEW_URL="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_url"])' "${RESP_BODY_FILE}")"
  pass "Created live session ${SESSION_ID} (${PREVIEW_URL})"

  DEADLINE=$(( $(date +%s) + TIMEOUT_SECONDS ))
  FINAL_STATUS=""
  while [[ $(date +%s) -lt ${DEADLINE} ]]; do
    S_JSON="$(curl -fsS "${BASE_ORIGIN}/api/sessions/${SESSION_ID}" || true)"
    FINAL_STATUS="$(JSON_INPUT="${S_JSON}" python3 -c 'import json,os; print(json.loads(os.environ["JSON_INPUT"]).get("status",""))' 2>/dev/null || true)"
    if [[ "${FINAL_STATUS}" == "running" || "${FINAL_STATUS}" == "failed" || "${FINAL_STATUS}" == "stopped" ]]; then
      break
    fi
    sleep 2
  done

  if [[ "${FINAL_STATUS}" == "running" ]]; then
    pass "Session ${SESSION_ID} reached running state"

    SUB_CODE="$(curl -sS -o /dev/null -w "%{http_code}" --max-time 15 "${PREVIEW_URL}" || echo "000")"
    if [[ "${SUB_CODE}" == "200" && "${PREVIEW_URL}" == https://* ]]; then
      pass "Wildcard HTTPS subdomain returned HTTP 200: ${PREVIEW_URL}"
    else
      fail "Expected HTTPS 200 on ${PREVIEW_URL}, got ${SUB_CODE}"
    fi

    # Snapshot creation + persistence after DELETE
    SNAP_JSON="$(curl -fsS -X POST "${BASE_ORIGIN}/api/sessions/${SESSION_ID}/snapshot" || true)"
    SNAP_ID="$(JSON_INPUT="${SNAP_JSON}" python3 -c 'import json,os; print(json.loads(os.environ["JSON_INPUT"]).get("snapshot_id",""))' 2>/dev/null || true)"
    if [[ -n "${SNAP_ID}" ]]; then
      pass "Created persistent snapshot ${SNAP_ID}"
    else
      fail "Snapshot creation failed: ${SNAP_JSON}"
    fi

    curl -fsS -X DELETE "${BASE_ORIGIN}/api/sessions/${SESSION_ID}" >/dev/null
    CLEANED_UP=1
    pass "Deleted live session ${SESSION_ID}"

    if [[ -n "${SNAP_ID}" ]]; then
      SNAP_GET_CODE="$(curl -sS -o /dev/null -w "%{http_code}" "${BASE_ORIGIN}/api/snapshots/${SNAP_ID}" || echo "000")"
      SNAP_PAGE_CODE="$(curl -sS -o /dev/null -w "%{http_code}" "${BASE_ORIGIN}/s/${SNAP_ID}" || echo "000")"
      if [[ "${SNAP_GET_CODE}" == "200" && "${SNAP_PAGE_CODE}" == "200" ]]; then
        pass "Snapshot archive persisted after container removal (/api/snapshots/${SNAP_ID} & /s/${SNAP_ID} -> 200)"
      else
        fail "Snapshot check failed after deletion (api=${SNAP_GET_CODE}, page=${SNAP_PAGE_CODE})"
      fi
    fi
  else
    fail "Session ${SESSION_ID} did not reach running state (final_status=${FINAL_STATUS})"
  fi
else
  fail "POST /api/sessions failed with HTTP ${CREATE_CODE}: $(cat "${RESP_BODY_FILE}")"
fi

echo "=== Verification Summary: ${PASS_COUNT} passed, ${FAIL_COUNT} failed ==="
if [[ ${FAIL_COUNT} -gt 0 ]]; then
  exit 1
fi
