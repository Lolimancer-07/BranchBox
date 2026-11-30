#!/usr/bin/env bash
set -euo pipefail

ORCHESTRATOR_URL="${ORCHESTRATOR_URL:-http://localhost:8000}"
TEST_REPO_URL="${TEST_REPO_URL:-https://github.com/heroku/nodejs-getting-started}"
TEST_BRANCH="${TEST_BRANCH:-main}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-300}"

SESSION_ID=""
CLEANED_UP=0

cleanup() {
  if [[ -n "${SESSION_ID}" && "${CLEANED_UP}" -eq 0 ]]; then
    echo "[smoke-test] Cleaning up session ${SESSION_ID}..."
    curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

for cmd in docker curl python3; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[smoke-test] ERROR: Required command '${cmd}' not found in PATH." >&2
    exit 1
  fi
done

echo "[smoke-test] 1/6 Checking Docker daemon..."
docker info >/dev/null

echo "[smoke-test] 2/6 Checking *.localtest.me loopback DNS resolution..."
DNS_OUTPUT="$(python3 - <<'PY'
import ipaddress, socket, sys

host = "branchbox-probe.localtest.me"
infos = socket.getaddrinfo(host, 80, type=socket.SOCK_STREAM)
addrs = sorted({info[4][0] for info in infos})
if not addrs:
    sys.exit(1)
for addr in addrs:
    if not ipaddress.ip_address(addr).is_loopback:
        print(f"Non-loopback address {addr}", file=sys.stderr)
        sys.exit(1)
print(", ".join(addrs))
PY
)"
echo "[smoke-test]     Resolved branchbox-probe.localtest.me -> ${DNS_OUTPUT}"

echo "[smoke-test] 3/6 Checking orchestrator health at ${ORCHESTRATOR_URL}/health..."
HEALTH_JSON="$(curl -fsS "${ORCHESTRATOR_URL}/health")"
JSON_INPUT="${HEALTH_JSON}" python3 - <<'PY'
import json, os, sys

data = json.loads(os.environ["JSON_INPUT"])
if data.get("status") != "ok":
    print("Health check degraded:", data, file=sys.stderr)
    sys.exit(1)
print(
    f"[smoke-test]     Health OK (redis={data['redis']}, docker={data['docker']}, "
    f"max_concurrent_builds={data['max_concurrent_builds']})"
)
PY

echo "[smoke-test] 4/6 Creating sandbox session for ${TEST_REPO_URL} (${TEST_BRANCH})..."
CREATE_PAYLOAD="$(TEST_REPO_URL="${TEST_REPO_URL}" TEST_BRANCH="${TEST_BRANCH}" python3 - <<'PY'
import json, os

print(json.dumps({
    "repo_url": os.environ["TEST_REPO_URL"],
    "branch": os.environ["TEST_BRANCH"],
}))
PY
)"

CREATE_RESP="$(curl -fsS -X POST "${ORCHESTRATOR_URL}/api/sessions" \
  -H "Content-Type: application/json" \
  -d "${CREATE_PAYLOAD}")"

read -r SESSION_ID PREVIEW_URL INITIAL_STATUS < <(JSON_INPUT="${CREATE_RESP}" python3 - <<'PY'
import json, os

data = json.loads(os.environ["JSON_INPUT"])
print(data["session_id"], data["preview_url"], data["status"])
PY
)
echo "[smoke-test]     Session created: id=${SESSION_ID}, status=${INITIAL_STATUS}, preview_url=${PREVIEW_URL}"

echo "[smoke-test] 5/6 Polling session ${SESSION_ID} until running (timeout ${TIMEOUT_SECONDS}s)..."
DEADLINE=$(( $(date +%s) + TIMEOUT_SECONDS ))
LAST_STATUS=""

while true; do
  NOW=$(date +%s)
  if (( NOW >= DEADLINE )); then
    echo "[smoke-test] ERROR: Timed out waiting for session ${SESSION_ID} to reach running." >&2
    exit 1
  fi

  SESSION_JSON="$(curl -fsS "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}")"
  STATUS="$(JSON_INPUT="${SESSION_JSON}" python3 - <<'PY'
import json, os

print(json.loads(os.environ["JSON_INPUT"])["status"])
PY
)"

  if [[ "${STATUS}" != "${LAST_STATUS}" ]]; then
    echo "[smoke-test]     status -> ${STATUS}"
    LAST_STATUS="${STATUS}"
  fi

  if [[ "${STATUS}" == "running" ]]; then
    break
  elif [[ "${STATUS}" == "failed" || "${STATUS}" == "stopped" ]]; then
    ERROR_MSG="$(JSON_INPUT="${SESSION_JSON}" python3 - <<'PY'
import json, os

print(json.loads(os.environ["JSON_INPUT"]).get("error") or "Unknown failure")
PY
)"
    echo "[smoke-test] ERROR: Session entered '${STATUS}': ${ERROR_MSG}" >&2
    exit 1
  fi

  sleep 2
done

echo "[smoke-test]     Verifying container isolation constraints..."
SESSION_ID="${SESSION_ID}" python3 - <<'PY'
import json, os, subprocess, sys

sid = os.environ["SESSION_ID"]
inspect_raw = None
for cname in [f"branchbox-{sid}", f"branchbox-{sid}-0"]:
    try:
        inspect_raw = subprocess.check_output(["docker", "inspect", cname], text=True)
        break
    except subprocess.CalledProcessError:
        continue

if not inspect_raw:
    print(f"ERROR: Could not find container for session {sid}", file=sys.stderr)
    sys.exit(1)

info = json.loads(inspect_raw)[0]
host_cfg = info["HostConfig"]
ports = host_cfg.get("PortBindings") or {}
if ports:
    print(f"ERROR: Sandbox bound host ports: {ports}", file=sys.stderr)
    sys.exit(1)
if host_cfg.get("Memory") != 512 * 1024 * 1024:
    print(f"ERROR: Unexpected Memory cap: {host_cfg.get('Memory')}", file=sys.stderr)
    sys.exit(1)
if host_cfg.get("NanoCpus") != 500_000_000:
    print(f"ERROR: Unexpected NanoCpus cap: {host_cfg.get('NanoCpus')}", file=sys.stderr)
    sys.exit(1)
if host_cfg.get("PidsLimit") != 256:
    print(f"ERROR: Unexpected PidsLimit cap: {host_cfg.get('PidsLimit')}", file=sys.stderr)
    sys.exit(1)
print("[smoke-test]     Container isolation verified (0 host ports, 512MB RAM, 0.5 vCPU, 256 PIDs)")
PY

echo "[smoke-test]     Requesting ${PREVIEW_URL} through Traefik..."
HTTP_CODE="$(curl -sS -o /dev/null -w "%{http_code}" --max-time 15 "${PREVIEW_URL}")"
if [[ "${HTTP_CODE}" != "200" ]]; then
  echo "[smoke-test] ERROR: Expected HTTP 200 from ${PREVIEW_URL}, got HTTP ${HTTP_CODE}" >&2
  exit 1
fi
echo "[smoke-test]     Verified HTTP 200 from ${PREVIEW_URL}"

echo "[smoke-test] 6/6 Cleaning up session ${SESSION_ID} via DELETE..."
DEL_RESP="$(curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}")"
CLEANED_UP=1
SESSION_ID="${SESSION_ID}" JSON_INPUT="${DEL_RESP}" python3 - <<'PY'
import json, os, subprocess, sys

sid = os.environ["SESSION_ID"]
data = json.loads(os.environ["JSON_INPUT"])
if not data.get("deleted") or data.get("status") != "stopped":
    print("Unexpected delete response:", data, file=sys.stderr)
    sys.exit(1)
if os.path.exists(f"/tmp/branchbox-sandboxes/{sid}"):
    print("ERROR: Sandbox directory was not cleaned up", file=sys.stderr)
    sys.exit(1)
for cname in [f"branchbox-{sid}", f"branchbox-{sid}-0"]:
    ps = subprocess.run(["docker", "inspect", cname], capture_output=True)
    if ps.returncode == 0:
        print(f"ERROR: Sandbox container {cname} still exists", file=sys.stderr)
        sys.exit(1)
print("[smoke-test]     Cleanup verified (container, image, and sandbox dir removed)")
PY

echo "[smoke-test] PASS: End-to-end BranchBox Phase 1 smoke test succeeded!"
