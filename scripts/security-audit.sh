#!/usr/bin/env bash
set -euo pipefail

ORCHESTRATOR_URL="${ORCHESTRATOR_URL:-http://localhost:8000}"
TRAEFIK_URL="${TRAEFIK_URL:-http://localhost:80}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-420}"
USE_FIXTURE=0
TEST_REPO_URL="${TEST_REPO_URL:-https://github.com/render-examples/express-hello-world}"
TEST_BRANCH="${TEST_BRANCH:-main}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --fixture)
      USE_FIXTURE=1
      shift
      ;;
    --repo)
      TEST_REPO_URL="$2"
      shift 2
      ;;
    --branch)
      TEST_BRANCH="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--fixture] [--repo URL] [--branch BRANCH]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

for cmd in docker curl python3 git; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[audit] ERROR: Required command '${cmd}' not found." >&2
    exit 1
  fi
done

SESSION_ID=""
FIXTURE_DIR=""
PASS_COUNT=0
FAIL_COUNT=0

pass() {
  echo "[PASS] $*"
  PASS_COUNT=$((PASS_COUNT + 1))
}

fail() {
  echo "[FAIL] $*"
  FAIL_COUNT=$((FAIL_COUNT + 1))
}

cleanup() {
  if [[ -n "${SESSION_ID}" ]]; then
    curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${FIXTURE_DIR}" && -d "${FIXTURE_DIR}" ]]; then
    rm -rf "${FIXTURE_DIR}"
  fi
}
trap cleanup EXIT

echo "=== BranchBox Phase 5 Hostile Security Audit ==="
SYS_HEALTH="$(curl -fsS "${ORCHESTRATOR_URL}/api/system/health")"
echo "[audit] /api/system/health -> ${SYS_HEALTH}"

# 0. Pre-flight SSRF & URL Validator audit
echo "[audit] Testing pre-flight SSRF & non-GitHub URL rejection..."
SSRF_URLS=(
  "file:///etc/passwd"
  "http://169.254.169.254/latest/meta-data/"
  "ssh://git@github.com/octocat/Hello-World"
  "https://127.0.0.1/octocat/Hello-World"
  "https://localhost/octocat/Hello-World"
  "https://gitlab.com/gitlab-org/gitlab"
)
SSRF_ALL_BLOCKED=1
for bad_url in "${SSRF_URLS[@]}"; do
  payload="$(BAD_URL="${bad_url}" python3 -c 'import json, os; print(json.dumps({"repo_url": os.environ["BAD_URL"], "branches": ["main"]}))')"
  code="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${ORCHESTRATOR_URL}/api/sessions" -H 'Content-Type: application/json' -d "${payload}")"
  if [[ "${code}" != "422" && "${code}" != "400" && "${code}" != "403" ]]; then
    echo "  -> Unexpected HTTP ${code} for blocked URL: ${bad_url}" >&2
    SSRF_ALL_BLOCKED=0
  fi
done
if [[ "${SSRF_ALL_BLOCKED}" -eq 1 ]]; then
  pass "0. SSRF & URL policy blocks file://, ssh://, metadata/loopback IPs, and non-GitHub hosts"
else
  fail "0. SSRF & URL policy allowed one or more blocked URLs"
fi

# 1. Create sandbox session (fixture or public repo)
if [[ "${USE_FIXTURE}" -eq 1 ]]; then
  FIXTURE_DIR="/tmp/branchbox-sandboxes/fixture-audit-$$"
  mkdir -p "${FIXTURE_DIR}"
  cat > "${FIXTURE_DIR}/requirements.txt" <<'EOF'
fastapi==0.115.6
uvicorn==0.34.0
EOF
  cat > "${FIXTURE_DIR}/app.py" <<'EOF'
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

app = FastAPI()

@app.get("/", response_class=HTMLResponse)
def index():
    return "<html><body><h1>BranchBox Audit Target</h1></body></html>"

@app.get("/health")
def health():
    return JSONResponse({"ok": True})
EOF
  git -C "${FIXTURE_DIR}" init -b main >/dev/null
  git -C "${FIXTURE_DIR}" config user.name "BranchBox Audit"
  git -C "${FIXTURE_DIR}" config user.email "audit@branchbox.local"
  git -C "${FIXTURE_DIR}" add . >/dev/null
  git -C "${FIXTURE_DIR}" commit -m "Hostile audit target" >/dev/null

  TARGET_REPO="file://${FIXTURE_DIR}"
  TARGET_BRANCH="main"
else
  TARGET_REPO="${TEST_REPO_URL}"
  TARGET_BRANCH="${TEST_BRANCH}"
fi

CREATE_PAYLOAD="$(TARGET_REPO="${TARGET_REPO}" TARGET_BRANCH="${TARGET_BRANCH}" python3 -c 'import json, os; print(json.dumps({"repo_url": os.environ["TARGET_REPO"], "branches": [os.environ["TARGET_BRANCH"]]}))')"
CREATE_RESP="$(curl -fsS -X POST "${ORCHESTRATOR_URL}/api/sessions" -H 'Content-Type: application/json' -d "${CREATE_PAYLOAD}")"
SESSION_ID="$(JSON_INPUT="${CREATE_RESP}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_INPUT"])["session_id"])')"
echo "[audit] Provisioned audit session ${SESSION_ID} from ${TARGET_REPO} (${TARGET_BRANCH})..."

DEADLINE=$(( $(date +%s) + TIMEOUT_SECONDS ))
APP_CONTAINER_ID=""
TAP_CONTAINER_ID=""
NETWORK_NAME=""
PREVIEW_URL=""

while true; do
  if (( $(date +%s) >= DEADLINE )); then
    fail "Timed out waiting for audit sandbox ${SESSION_ID} to boot"
    exit 1
  fi
  SESS_JSON="$(curl -fsS "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}")"
  B_STATUS="$(JSON_INPUT="${SESS_JSON}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_INPUT"])["instances"][0]["status"])')"
  APP_CONTAINER_ID="$(JSON_INPUT="${SESS_JSON}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_INPUT"])["instances"][0].get("container_id") or "")')"
  TAP_CONTAINER_ID="$(JSON_INPUT="${SESS_JSON}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_INPUT"])["instances"][0].get("tap_container_id") or "")')"
  NETWORK_NAME="$(JSON_INPUT="${SESS_JSON}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_INPUT"])["instances"][0].get("network_name") or "")')"
  PREVIEW_URL="$(JSON_INPUT="${SESS_JSON}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_INPUT"])["instances"][0].get("preview_url") or "")')"
  B_ERR="$(JSON_INPUT="${SESS_JSON}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_INPUT"])["instances"][0].get("error") or "")')"
  if [[ "${B_STATUS}" == "running" ]]; then
    break
  fi
  if [[ "${B_STATUS}" == "failed" || "${B_STATUS}" == "stopped" ]]; then
    fail "Audit sandbox exited early with status=${B_STATUS}: ${B_ERR}"
    exit 1
  fi
  sleep 2
done

HOST_HEADER="${PREVIEW_URL#http://}"
HOST_HEADER="${HOST_HEADER%%/*}"

# Check 1: gVisor Runtime Verification
RUNTIME_NAME="$(docker inspect -f '{{.HostConfig.Runtime}}' "${APP_CONTAINER_ID}")"
if [[ "${RUNTIME_NAME}" == "runsc" ]]; then
  pass "1. gVisor isolation active: HostConfig.Runtime == 'runsc'"
else
  fail "1. gVisor isolation NOT active: HostConfig.Runtime == '${RUNTIME_NAME}' (expected 'runsc')"
fi

# Check 2: Egress Block + Ingress Proxy Continuity
NET_INTERNAL="$(docker network inspect -f '{{.Internal}}' "${NETWORK_NAME}")"
EGRESS_EXIT=0
docker exec "${APP_CONTAINER_ID}" sh -c '
  if command -v curl >/dev/null 2>&1; then
    curl -sI --max-time 4 https://example.com >/dev/null 2>&1
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c "import urllib.request; urllib.request.urlopen(\"https://example.com\", timeout=4)" >/dev/null 2>&1
  elif command -v node >/dev/null 2>&1; then
    node -e "fetch(\"https://example.com\", {signal: AbortSignal.timeout(4000)}).then(() => process.exit(0)).catch(() => process.exit(1))" >/dev/null 2>&1
  else
    exit 99
  fi
' || EGRESS_EXIT=$?

INGRESS_CODE="$(curl -s -o /dev/null -w '%{http_code}' -H "Host: ${HOST_HEADER}" "${TRAEFIK_URL}/")"
if [[ "${NET_INTERNAL}" == "true" && "${EGRESS_EXIT}" -ne 0 && "${EGRESS_EXIT}" -ne 99 && "${INGRESS_CODE}" -lt 500 && "${INGRESS_CODE}" -ge 200 ]]; then
  pass "2. Egress blocked (internal=${NET_INTERNAL}, outbound exit=${EGRESS_EXIT}) while Traefik+tap ingress HTTP ${INGRESS_CODE} works"
else
  fail "2. Egress containment check failed (internal=${NET_INTERNAL}, egress_exit=${EGRESS_EXIT}, ingress_http=${INGRESS_CODE})"
fi

# Check 3: Control-Plane Isolation
CP_EXIT=0
docker exec "${APP_CONTAINER_ID}" sh -c '
  if command -v python3 >/dev/null 2>&1; then
    python3 -c "
import socket, sys
for host, port in [(\"redis\", 6379), (\"orchestrator\", 8000), (\"traefik\", 8080), (\"172.17.0.1\", 8000)]:
    try:
        s = socket.create_connection((host, port), timeout=2)
        s.close()
        sys.exit(0)
    except Exception:
        pass
sys.exit(1)
"
  elif command -v node >/dev/null 2>&1; then
    node -e "
const net = require(\"net\");
const targets = [[\"redis\", 6379], [\"orchestrator\", 8000], [\"traefik\", 8080], [\"172.17.0.1\", 8000]];
Promise.all(targets.map(([h, p]) => new Promise((res) => {
  const s = net.connect({host: h, port: p, timeout: 2000});
  s.on(\"connect\", () => { s.destroy(); res(true); });
  s.on(\"error\", () => res(false));
  s.on(\"timeout\", () => { s.destroy(); res(false); });
}))).then((r) => process.exit(r.some(Boolean) ? 0 : 1));
"
  else
    exit 99
  fi
' || CP_EXIT=$?
if [[ "${CP_EXIT}" -ne 0 && "${CP_EXIT}" -ne 99 ]]; then
  pass "3. Control-plane isolation verified (redis, orchestrator, traefik, bridge gateway unreachable)"
else
  fail "3. Control-plane isolation failed (exit=${CP_EXIT})"
fi

# Check 4: Read-Only Root Filesystem + Hardened Capabilities
RO_FLAG="$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}}' "${APP_CONTAINER_ID}")"
CAP_DROP="$(docker inspect -f '{{json .HostConfig.CapDrop}}' "${APP_CONTAINER_ID}")"
SEC_OPT="$(docker inspect -f '{{json .HostConfig.SecurityOpt}}' "${APP_CONTAINER_ID}")"
RO_WRITE_OUT=""
RO_WRITE_RC=0
RO_WRITE_OUT="$(docker exec "${APP_CONTAINER_ID}" sh -c 'touch /root/pwned 2>&1')" || RO_WRITE_RC=$?
if [[ "${RO_FLAG}" == "true" && "${CAP_DROP}" == *"ALL"* && "${SEC_OPT}" == *"no-new-privileges:true"* && "${RO_WRITE_RC}" -ne 0 && "${RO_WRITE_OUT}" == *"Read-only file system"* ]]; then
  pass "4. Read-only rootfs, cap_drop=ALL, and no-new-privileges enforced (/root/pwned blocked)"
else
  fail "4. Rootfs/capability check failed (ro=${RO_FLAG}, caps=${CAP_DROP}, sec=${SEC_OPT}, rc=${RO_WRITE_RC}, out=${RO_WRITE_OUT})"
fi

# Check 5: Fork-Bomb Containment (pids_limit)
PIDS_LIMIT="$(docker inspect -f '{{.HostConfig.PidsLimit}}' "${APP_CONTAINER_ID}")"
FORK_RC=0
docker exec "${APP_CONTAINER_ID}" sh -c "
  if command -v python3 >/dev/null 2>&1; then
    python3 -c '
import os, sys, time
children = []
hit_limit = False
try:
    for _ in range(${PIDS_LIMIT} + 64):
        try:
            pid = os.fork()
            if pid == 0:
                time.sleep(2)
                os._exit(0)
            children.append(pid)
        except OSError:
            hit_limit = True
            break
finally:
    for pid in children:
        try: os.kill(pid, 9)
        except Exception: pass
        try: os.waitpid(pid, 0)
        except Exception: pass
sys.exit(0 if hit_limit else 1)
'
  elif command -v node >/dev/null 2>&1; then
    node -e '
const { spawn } = require(\"child_process\");
const children = [];
let hitLimit = false;
const limit = ${PIDS_LIMIT} + 64;
function cleanup() {
  for (const c of children) { try { c.kill(\"SIGKILL\"); } catch {} }
}
for (let i = 0; i < limit; i++) {
  try {
    const c = spawn(\"sleep\", [\"2\"], { stdio: \"ignore\" });
    c.on(\"error\", () => { hitLimit = true; });
    children.push(c);
  } catch {
    hitLimit = true;
    break;
  }
}
setTimeout(() => {
  cleanup();
  process.exit(hitLimit ? 0 : 1);
}, 300);
'
  else
    exit 99
  fi
" || FORK_RC=$?
if [[ "${PIDS_LIMIT}" -gt 0 && "${FORK_RC}" -eq 0 ]] && curl -fsS "${ORCHESTRATOR_URL}/api/system/health" >/dev/null; then
  pass "5. Fork-bomb hit PidsLimit=${PIDS_LIMIT} without impacting host/orchestrator"
else
  fail "5. Fork-bomb containment failed (pids_limit=${PIDS_LIMIT}, rc=${FORK_RC})"
fi

# Check 6: OOM Containment (memswap_limit == mem_limit, no swap thrashing)
MEM_BYTES="$(docker inspect -f '{{.HostConfig.Memory}}' "${APP_CONTAINER_ID}")"
MEMSWAP_BYTES="$(docker inspect -f '{{.HostConfig.MemorySwap}}' "${APP_CONTAINER_ID}")"
OOM_RC=0
docker exec "${APP_CONTAINER_ID}" sh -c "
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'b = bytearray(${MEM_BYTES} + 134217728); b[::4096] = b\"x\" * len(b[::4096])'
  elif command -v node >/dev/null 2>&1; then
    node -e 'const b = Buffer.alloc(${MEM_BYTES} + 134217728, 1); console.log(b.length);'
  else
    exit 99
  fi
" >/dev/null 2>&1 || OOM_RC=$?
if [[ "${MEM_BYTES}" -gt 0 && "${MEMSWAP_BYTES}" -eq "${MEM_BYTES}" && ( "${OOM_RC}" -eq 137 || "${OOM_RC}" -eq 134 ) ]] && curl -fsS "${ORCHESTRATOR_URL}/api/system/health" >/dev/null; then
  pass "6. OOM containment active (mem=${MEM_BYTES}, swap=${MEMSWAP_BYTES}, exec_exit=${OOM_RC}); host responsive"
else
  fail "6. OOM containment failed (mem=${MEM_BYTES}, swap=${MEMSWAP_BYTES}, exec_exit=${OOM_RC})"
fi

# Check 7: Teardown Cleanliness
DEL_CODE="$(curl -s -o /dev/null -w '%{http_code}' -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}")"
CLEANED_SID="${SESSION_ID}"
SESSION_ID=""
if [[ "${DEL_CODE}" == "200" ]] \
  && ! docker inspect "${APP_CONTAINER_ID}" >/dev/null 2>&1 \
  && ! docker inspect "${TAP_CONTAINER_ID}" >/dev/null 2>&1 \
  && ! docker network inspect "${NETWORK_NAME}" >/dev/null 2>&1 \
  && [[ ! -d "/tmp/branchbox-sandboxes/${CLEANED_SID}" ]]; then
  pass "7. Teardown deleted app container, tap sidecar, internal network, and sandbox dir"
else
  fail "7. Teardown left leftover resources for session ${CLEANED_SID} (delete_http=${DEL_CODE})"
fi

echo ""
echo "=== Audit Summary: ${PASS_COUNT} PASSED, ${FAIL_COUNT} FAILED ==="
if [[ "${FAIL_COUNT}" -ne 0 ]]; then
  exit 1
fi
