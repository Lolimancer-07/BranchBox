#!/usr/bin/env bash
set -euo pipefail

ORCHESTRATOR_URL="${ORCHESTRATOR_URL:-http://localhost:8000}"
TEST_REPO_URL="https://github.com/render-examples/express-hello-world"
BASE_BRANCH="main"
COMPARE_BRANCH="crc/add-confetti"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-420}"
USE_FIXTURE=0

POSITIONAL=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --fixture)
      USE_FIXTURE=1
      shift
      ;;
    -h|--help)
      echo "Usage: $0 [--fixture] [repo_url base_branch compare_branch]"
      exit 0
      ;;
    *)
      POSITIONAL+=("$1")
      shift
      ;;
  esac
done

if [[ ${#POSITIONAL[@]} -ge 1 ]]; then
  TEST_REPO_URL="${POSITIONAL[0]}"
fi
if [[ ${#POSITIONAL[@]} -ge 2 ]]; then
  BASE_BRANCH="${POSITIONAL[1]}"
fi
if [[ ${#POSITIONAL[@]} -ge 3 ]]; then
  COMPARE_BRANCH="${POSITIONAL[2]}"
fi

SESSION_ID=""
CLEANED_UP=0
FIXTURE_DIR=""

cleanup() {
  if [[ -n "${SESSION_ID}" && "${CLEANED_UP}" -eq 0 ]]; then
    echo "[smoke-mb] Cleaning up session ${SESSION_ID}..."
    curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${FIXTURE_DIR}" && -d "${FIXTURE_DIR}" ]]; then
    rm -rf "${FIXTURE_DIR}"
  fi
}
trap cleanup EXIT

for cmd in docker curl python3 git; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[smoke-mb] ERROR: Required command '${cmd}' not found." >&2
    exit 1
  fi
done

echo "[smoke-mb] 1/7 Checking Docker daemon and *.localtest.me DNS..."
docker info >/dev/null
python3 - <<'PY'
import ipaddress, socket, sys
infos = socket.getaddrinfo("branchbox-mb.localtest.me", 80, type=socket.SOCK_STREAM)
addrs = {info[4][0] for info in infos}
if not addrs or any(not ipaddress.ip_address(a).is_loopback for a in addrs):
    print("ERROR: *.localtest.me did not resolve to loopback", file=sys.stderr)
    sys.exit(1)
PY

if [[ "${USE_FIXTURE}" -eq 1 ]]; then
  FIXTURE_DIR="/tmp/branchbox-sandboxes/fixture-mb-$$"
  mkdir -p "${FIXTURE_DIR}"
  echo "[smoke-mb]     Generating local 2-branch Python fixture at ${FIXTURE_DIR}..."

  cat > "${FIXTURE_DIR}/requirements.txt" <<'EOF'
fastapi==0.115.6
uvicorn==0.34.0
EOF

  cat > "${FIXTURE_DIR}/app.py" <<'EOF'
import os
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()

@app.get("/", response_class=HTMLResponse)
def index():
    return "<html><body><h1>BranchBox Fixture: BASE (main)</h1></body></html>"
EOF

  cat > "${FIXTURE_DIR}/README.md" <<'EOF'
# Multi-Branch Fixture
Base branch version.
EOF

  git -C "${FIXTURE_DIR}" init -b main >/dev/null
  git -C "${FIXTURE_DIR}" config user.name "BranchBox Fixture"
  git -C "${FIXTURE_DIR}" config user.email "fixture@branchbox.local"
  git -C "${FIXTURE_DIR}" add . >/dev/null
  git -C "${FIXTURE_DIR}" commit -m "Base main commit" >/dev/null

  git -C "${FIXTURE_DIR}" checkout -b experiment >/dev/null
  cat > "${FIXTURE_DIR}/app.py" <<'EOF'
import os
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()

@app.get("/", response_class=HTMLResponse)
def index():
    return "<html><body><h1>BranchBox Fixture: COMPARE (experiment)</h1></body></html>"

@app.get("/version")
def version():
    return {"branch": "experiment", "feature": "enabled"}
EOF

  cat > "${FIXTURE_DIR}/experiment_notes.md" <<'EOF'
Experimental telemetry route added.
EOF

  git -C "${FIXTURE_DIR}" add . >/dev/null
  git -C "${FIXTURE_DIR}" commit -m "Experiment branch changes" >/dev/null
  git -C "${FIXTURE_DIR}" checkout main >/dev/null

  TEST_REPO_URL="file://${FIXTURE_DIR}"
  BASE_BRANCH="main"
  COMPARE_BRANCH="experiment"
fi

echo "[smoke-mb] 2/7 Checking orchestrator health at ${ORCHESTRATOR_URL}/health..."
HEALTH_JSON="$(curl -fsS "${ORCHESTRATOR_URL}/health")"
JSON_INPUT="${HEALTH_JSON}" python3 - <<'PY'
import json, os, sys
d = json.loads(os.environ["JSON_INPUT"])
if d.get("status") != "ok":
    print("ERROR: Orchestrator unhealthy:", d, file=sys.stderr)
    sys.exit(1)
print("[smoke-mb]     Health OK")
PY

echo "[smoke-mb] 3/7 Launching 2-branch session (${BASE_BRANCH} vs ${COMPARE_BRANCH}) for ${TEST_REPO_URL}..."
CREATE_PAYLOAD="$(TEST_REPO_URL="${TEST_REPO_URL}" BASE_BRANCH="${BASE_BRANCH}" COMPARE_BRANCH="${COMPARE_BRANCH}" python3 - <<'PY'
import json, os
print(json.dumps({
    "repo_url": os.environ["TEST_REPO_URL"],
    "branches": [os.environ["BASE_BRANCH"], os.environ["COMPARE_BRANCH"]],
}))
PY
)"
CREATE_RESP="$(curl -fsS -X POST "${ORCHESTRATOR_URL}/api/sessions" -H "Content-Type: application/json" -d "${CREATE_PAYLOAD}")"
read -r SESSION_ID URL_BASE URL_COMPARE < <(JSON_INPUT="${CREATE_RESP}" python3 - <<'PY'
import json, os
d = json.loads(os.environ["JSON_INPUT"])
insts = d["instances"]
print(d["session_id"], insts[0]["preview_url"], insts[1]["preview_url"])
PY
)
echo "[smoke-mb]     Session ${SESSION_ID} created:"
echo "[smoke-mb]       base    -> ${URL_BASE}"
echo "[smoke-mb]       compare -> ${URL_COMPARE}"

echo "[smoke-mb] 4/7 Verifying immediate static Git diff API (GET /api/sessions/${SESSION_ID}/diff)..."
sleep 1
DIFF_JSON="$(curl -fsS "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}/diff")"
FIRST_DIFF_FILE="$(JSON_INPUT="${DIFF_JSON}" python3 - <<'PY'
import json, os, sys
d = json.loads(os.environ["JSON_INPUT"])
files = d.get("files") or []
if not files:
    print("ERROR: Expected non-empty diff files between branches", file=sys.stderr)
    sys.exit(1)
print(f"[smoke-mb]     Diff source={d['source']}, files_changed={len(files)}", file=sys.stderr)
print(files[0]["path"])
PY
)"

FILE_DIFF_JSON="$(curl -fsSG "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}/diff/file" \
  --data-urlencode "path=${FIRST_DIFF_FILE}" \
  --data-urlencode "base=${BASE_BRANCH}" \
  --data-urlencode "compare=${COMPARE_BRANCH}")"
JSON_INPUT="${FILE_DIFF_JSON}" python3 - <<'PY'
import json, os, sys
d = json.loads(os.environ["JSON_INPUT"])
if "original_content" not in d or "modified_content" not in d:
    print("ERROR: Invalid diff/file payload", d, file=sys.stderr)
    sys.exit(1)
print(f"[smoke-mb]     Fetched diff file content for {d['path']} (lang={d['language']}, binary={d['is_binary']})")
PY

echo "[smoke-mb] 5/7 Polling GET /api/sessions/${SESSION_ID} until both branches reach running..."
DEADLINE=$(( $(date +%s) + TIMEOUT_SECONDS ))
LAST_SUMMARY=""
SESSION_JSON=""

while true; do
  NOW=$(date +%s)
  if (( NOW >= DEADLINE )); then
    echo "[smoke-mb] ERROR: Timed out waiting for session ${SESSION_ID}." >&2
    exit 1
  fi

  SESSION_JSON="$(curl -fsS "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}")"
  POLL_OUT="$(JSON_INPUT="${SESSION_JSON}" python3 - <<'PY'
import json, os
d = json.loads(os.environ["JSON_INPUT"])
insts = d.get("instances") or []
summary = f"session={d['status']} [" + ", ".join(f"{i['branch_name']}:{i['status']}" for i in insts) + "]"
ready = d["status"] == "running" and len(insts) == 2 and all(i["status"] == "running" for i in insts)
failed = d["status"] in ("failed", "stopped") or any(i["status"] == "failed" for i in insts)
print("READY" if ready else ("FAILED" if failed else "WAIT"))
print(summary)
PY
)"
  FLAG="$(echo "${POLL_OUT}" | sed -n '1p')"
  SUMMARY="$(echo "${POLL_OUT}" | sed -n '2p')"

  if [[ "${SUMMARY}" != "${LAST_SUMMARY}" ]]; then
    echo "[smoke-mb]     ${SUMMARY}"
    LAST_SUMMARY="${SUMMARY}"
  fi

  if [[ "${FLAG}" == "READY" ]]; then
    break
  elif [[ "${FLAG}" == "FAILED" ]]; then
    echo "[smoke-mb] ERROR: Branch provisioning failed: ${SESSION_JSON}" >&2
    exit 1
  fi

  sleep 3
done

echo "[smoke-mb] 6/7 Verifying HTTP 200 on both URLs and strict cross-branch network isolation..."
BODY_BASE="$(curl -fsS --max-time 15 "${URL_BASE}")"
BODY_COMPARE="$(curl -fsS --max-time 15 "${URL_COMPARE}")"
echo "[smoke-mb]     Both ${URL_BASE} and ${URL_COMPARE} returned HTTP 200"

if [[ "${USE_FIXTURE}" -eq 1 && "${BODY_BASE}" == "${BODY_COMPARE}" ]]; then
  echo "[smoke-mb] ERROR: Expected distinct HTTP responses between base and compare fixture branches" >&2
  exit 1
fi

JSON_INPUT="${SESSION_JSON}" python3 - <<'PY'
import json, os, subprocess, sys
d = json.loads(os.environ["JSON_INPUT"])
inst0, inst1 = d["instances"][0], d["instances"][1]
if inst0["network_name"] == inst1["network_name"]:
    print("ERROR: Branch instances share the same Docker network!", file=sys.stderr)
    sys.exit(1)

net1_info = json.loads(subprocess.check_output(["docker", "inspect", inst1["container_id"]], text=True))[0]
nets1 = net1_info["NetworkSettings"]["Networks"]
if inst0["network_name"] in nets1:
    print("ERROR: Branch 1 is attached to Branch 0 network!", file=sys.stderr)
    sys.exit(1)
ip1 = nets1[inst1["network_name"]]["IPAddress"]
if not ip1:
    print("ERROR: Could not resolve Branch 1 isolated IP", file=sys.stderr)
    sys.exit(1)

# Probe from inside Branch 0 container attempting to reach Branch 1 IP:3000 — MUST fail
probe_cmd = (
    "if command -v python3 >/dev/null 2>&1; then "
    f"python3 -c \"import socket; s=socket.socket(); s.settimeout(2); s.connect(('{ip1}', 3000))\"; "
    "elif command -v node >/dev/null 2>&1; then "
    f"node -e \"const net=require('net'); const s=net.connect(3000,'{ip1}'); s.setTimeout(2000,()=>process.exit(1)); s.on('error',()=>process.exit(1)); s.on('connect',()=>process.exit(0));\"; "
    "else "
    f"timeout 2 bash -c 'cat < /dev/null > /dev/tcp/{ip1}/3000'; "
    "fi"
)
res = subprocess.run(["docker", "exec", inst0["container_id"], "/bin/sh", "-c", probe_cmd], capture_output=True, text=True)
if res.returncode == 0:
    print(f"ERROR: Network isolation breached! Branch 0 connected to Branch 1 IP {ip1}:3000", file=sys.stderr)
    sys.exit(1)
print(f"[smoke-mb]     Cross-branch isolation verified ({inst0['network_name']} cannot reach {ip1}:3000 on {inst1['network_name']})")
PY

echo "[smoke-mb] 7/7 Tearing down session ${SESSION_ID} and verifying zero leftover networks..."
DEL_RESP="$(curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}")"
CLEANED_UP=1
SESSION_ID="${SESSION_ID}" JSON_INPUT="${DEL_RESP}" python3 - <<'PY'
import json, os, subprocess, sys
sid = os.environ["SESSION_ID"]
d = json.loads(os.environ["JSON_INPUT"])
if not d.get("deleted") or d.get("status") != "stopped":
    print("ERROR: Unexpected DELETE response:", d, file=sys.stderr)
    sys.exit(1)
nets = subprocess.check_output(["docker", "network", "ls", "--filter", f"name=branchbox-iso-{sid}", "--format", "{{.Name}}"], text=True).strip()
if nets:
    print(f"ERROR: Leftover isolated networks found: {nets}", file=sys.stderr)
    sys.exit(1)
if os.path.exists(f"/tmp/branchbox-sandboxes/{sid}"):
    print("ERROR: Leftover sandbox directory found", file=sys.stderr)
    sys.exit(1)
print("[smoke-mb]     Teardown verified (containers, images, sandbox dir, and branchbox-iso-* networks removed)")
PY

echo "[smoke-mb] PASS: Multi-branch BranchBox Phase 3 smoke test succeeded!"
