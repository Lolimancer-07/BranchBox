#!/usr/bin/env bash
set -euo pipefail

ORCHESTRATOR_URL="${ORCHESTRATOR_URL:-http://localhost:8000}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-420}"

SESSION_ID=""
CLEANED_UP=0
FIXTURE_DIR=""

cleanup() {
  if [[ -n "${SESSION_ID}" && "${CLEANED_UP}" -eq 0 ]]; then
    echo "[smoke-rt] Cleaning up session ${SESSION_ID}..."
    curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${FIXTURE_DIR}" && -d "${FIXTURE_DIR}" ]]; then
    rm -rf "${FIXTURE_DIR}"
  fi
}
trap cleanup EXIT

for cmd in docker curl python3 git; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[smoke-rt] ERROR: Required command '${cmd}' not found." >&2
    exit 1
  fi
done

echo "[smoke-rt] 1/8 Checking Docker daemon, tap image, and *.localtest.me DNS..."
docker info >/dev/null
docker image inspect branchbox-tap:latest >/dev/null
python3 - <<'PY'
import ipaddress, socket, sys
infos = socket.getaddrinfo("branchbox-rt.localtest.me", 80, type=socket.SOCK_STREAM)
addrs = {info[4][0] for info in infos}
if not addrs or any(not ipaddress.ip_address(a).is_loopback for a in addrs):
    print("ERROR: *.localtest.me did not resolve to loopback", file=sys.stderr)
    sys.exit(1)
PY

FIXTURE_DIR="/tmp/branchbox-sandboxes/fixture-rt-$$"
mkdir -p "${FIXTURE_DIR}"
echo "[smoke-rt]     Generating 2-branch FastAPI + WebSocket runtime diff fixture at ${FIXTURE_DIR}..."

cat > "${FIXTURE_DIR}/requirements.txt" <<'EOF'
fastapi==0.115.6
uvicorn[standard]==0.34.0
EOF

cat > "${FIXTURE_DIR}/app.py" <<'EOF'
from datetime import datetime, timezone
from fastapi import FastAPI, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse

app = FastAPI()

@app.get("/", response_class=HTMLResponse)
def index():
    resp = HTMLResponse("<html><body><h1>BranchBox Runtime Diff: BASE (main)</h1></body></html>")
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
    return resp

@app.get("/api/status")
def status():
    return JSONResponse({
        "branch": "main",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "prediction": {
            "failure_prob": 0.14,
            "egt_temp_c": 612.5,
        },
        "healthy": True,
    })

@app.websocket("/ws/telemetry")
async def ws_telemetry(ws: WebSocket):
    await ws.accept()
    await ws.send_json({
        "topic": "uav/telemetry",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "egt_temp_c": 612.5,
        "rpm": 4800,
    })
    await ws.close()
EOF

git -C "${FIXTURE_DIR}" init -b main >/dev/null
git -C "${FIXTURE_DIR}" config user.name "BranchBox Fixture"
git -C "${FIXTURE_DIR}" config user.email "fixture@branchbox.local"
git -C "${FIXTURE_DIR}" add . >/dev/null
git -C "${FIXTURE_DIR}" commit -m "Base branch runtime fixture" >/dev/null

git -C "${FIXTURE_DIR}" checkout -b experiment >/dev/null
cat > "${FIXTURE_DIR}/app.py" <<'EOF'
from datetime import datetime, timezone
from fastapi import FastAPI, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse

app = FastAPI()

@app.get("/", response_class=HTMLResponse)
def index():
    resp = HTMLResponse("<html><body><h1>BranchBox Runtime Diff: COMPARE (experiment)</h1></body></html>")
    resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
    return resp

@app.get("/api/status")
def status():
    return JSONResponse({
        "branch": "experiment",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "prediction": {
            "failure_prob": 0.41,
            "egt_temp_c": 655.0,
        },
        "healthy": True,
    })

@app.websocket("/ws/telemetry")
async def ws_telemetry(ws: WebSocket):
    await ws.accept()
    await ws.send_json({
        "topic": "uav/telemetry",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "egt_temp_c": 655.0,
        "rpm": 5100,
    })
    await ws.close()
EOF

git -C "${FIXTURE_DIR}" add . >/dev/null
git -C "${FIXTURE_DIR}" commit -m "Compare branch diverged telemetry" >/dev/null
git -C "${FIXTURE_DIR}" checkout main >/dev/null

echo "[smoke-rt] 2/8 Checking orchestrator health at ${ORCHESTRATOR_URL}/health..."
HEALTH_JSON="$(curl -fsS "${ORCHESTRATOR_URL}/health")"
JSON_INPUT="${HEALTH_JSON}" python3 - <<'PY'
import json, os, sys
d = json.loads(os.environ["JSON_INPUT"])
if d.get("status") != "ok":
    print("ERROR: Orchestrator unhealthy:", d, file=sys.stderr)
    sys.exit(1)
print("[smoke-rt]     Health OK")
PY

echo "[smoke-rt] 3/8 Launching 2-branch session (main vs experiment)..."
CREATE_PAYLOAD="$(FIXTURE_DIR="${FIXTURE_DIR}" python3 - <<'PY'
import json, os
print(json.dumps({
    "repo_url": f"file://{os.environ['FIXTURE_DIR']}",
    "branches": ["main", "experiment"],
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
echo "[smoke-rt]     Session ${SESSION_ID} created:"
echo "[smoke-rt]       base    -> ${URL_BASE}"
echo "[smoke-rt]       compare -> ${URL_COMPARE}"

echo "[smoke-rt] 4/8 Waiting for both branches + tap sidecars to become running..."
DEADLINE=$(( $(date +%s) + TIMEOUT_SECONDS ))
LAST_SUMMARY=""
SESSION_JSON=""

while true; do
  NOW=$(date +%s)
  if (( NOW >= DEADLINE )); then
    echo "[smoke-rt] ERROR: Timed out waiting for session ${SESSION_ID}." >&2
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
    echo "[smoke-rt]     ${SUMMARY}"
    LAST_SUMMARY="${SUMMARY}"
  fi
  if [[ "${FLAG}" == "READY" ]]; then
    break
  elif [[ "${FLAG}" == "FAILED" ]]; then
    echo "[smoke-rt] ERROR: Session provisioning failed: ${SESSION_JSON}" >&2
    exit 1
  fi
  sleep 2
done

echo "[smoke-rt] 5/8 Verifying tap sidecar isolation, X-Frame-Options stripping & CSP rewrite..."
JSON_INPUT="${SESSION_JSON}" python3 - <<'PY'
import json, os, subprocess, sys, urllib.request

d = json.loads(os.environ["JSON_INPUT"])
for inst in d["instances"]:
    cid = inst["container_id"]
    tap_cname = f"branchbox-tap-{inst['instance_id']}"
    app_info = json.loads(subprocess.check_output(["docker", "inspect", cid], text=True))[0]
    app_nets = list(app_info["NetworkSettings"]["Networks"].keys())
    if app_nets != [inst["network_name"]]:
        print(f"ERROR: App container {cid} attached to unexpected networks {app_nets}", file=sys.stderr)
        sys.exit(1)

    tap_info = json.loads(subprocess.check_output(["docker", "inspect", tap_cname], text=True))[0]
    tap_nets = set(tap_info["NetworkSettings"]["Networks"].keys())
    if inst["network_name"] not in tap_nets or "branchbox-net" not in tap_nets:
        print(f"ERROR: Tap sidecar {tap_cname} missing required networks: {tap_nets}", file=sys.stderr)
        sys.exit(1)
    if tap_info["HostConfig"].get("Memory") != 64 * 1024 * 1024:
        print(f"ERROR: Unexpected tap Memory cap: {tap_info['HostConfig'].get('Memory')}", file=sys.stderr)
        sys.exit(1)

    with urllib.request.urlopen(inst["preview_url"], timeout=10) as resp:
        hdrs = {k.lower(): v for k, v in resp.headers.items()}
        if "x-frame-options" in hdrs:
            print(f"ERROR: X-Frame-Options leaked through {inst['preview_url']}: {hdrs['x-frame-options']}", file=sys.stderr)
            sys.exit(1)
        csp = hdrs.get("content-security-policy", "")
        if "frame-ancestors 'none'" in csp.lower():
            print(f"ERROR: Restrictive CSP frame-ancestors 'none' leaked: {csp}", file=sys.stderr)
            sys.exit(1)
print("[smoke-rt]     Verified app firewall, 64MB tap sidecars, and iframe header stripping on both branches")
PY

echo "[smoke-rt] 6/8 Calling POST /api/sessions/${SESSION_ID}/replay for /api/status..."
REPLAY_RESP="$(curl -fsS -X POST "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}/replay" \
  -H "Content-Type: application/json" \
  -d '{"method":"GET","path":"/api/status","headers":{},"body":null}')"
JSON_INPUT="${REPLAY_RESP}" python3 - <<'PY'
import json, os, sys

d = json.loads(os.environ["JSON_INPUT"])
if not d.get("has_divergence"):
    print("ERROR: Expected has_divergence=True in replay response:", d, file=sys.stderr)
    sys.exit(1)

diffs = {item["path"]: item for item in d.get("diffs") or []}
if "timestamp" in diffs:
    print("ERROR: Volatile key 'timestamp' was NOT filtered out!", diffs, file=sys.stderr)
    sys.exit(1)
if "timestamp" in (d.get("base_payload") or {}) or "timestamp" in (d.get("compare_payload") or {}):
    print("ERROR: Volatile key 'timestamp' remained in filtered payloads!", d, file=sys.stderr)
    sys.exit(1)

fp = diffs.get("prediction.failure_prob")
if not fp or abs(float(fp["numeric_delta"]) - 0.27) > 1e-4:
    print("ERROR: Missing or incorrect numeric_delta for prediction.failure_prob:", fp, file=sys.stderr)
    sys.exit(1)

egt = diffs.get("prediction.egt_temp_c")
if not egt or abs(float(egt["numeric_delta"]) - 42.5) > 1e-4:
    print("ERROR: Missing or incorrect numeric_delta for prediction.egt_temp_c:", egt, file=sys.stderr)
    sys.exit(1)

print(
    f"[smoke-rt]     Replay diff OK (prediction.failure_prob delta={fp['numeric_delta']} / {fp['pct_delta']}%, "
    f"egt_temp_c delta={egt['numeric_delta']}, volatile 'timestamp' excluded)"
)
PY

echo "[smoke-rt] 7/8 Testing WebSocket tap diff, deltas history API, and ignore-keys API..."
URL_BASE="${URL_BASE}" URL_COMPARE="${URL_COMPARE}" docker exec -i -e URL_BASE="${URL_BASE}" -e URL_COMPARE="${URL_COMPARE}" branchbox-orchestrator python3 - <<'PY'
import asyncio, os, socket, websockets

async def run():
    u0 = os.environ["URL_BASE"].replace("http://", "ws://") + "/ws/telemetry"
    u1 = os.environ["URL_COMPARE"].replace("http://", "ws://") + "/ws/telemetry"
    async def grab(u):
        sock = socket.create_connection(("traefik", 80), timeout=10)
        async with websockets.connect(u, sock=sock) as ws:
            return await ws.recv()
    m0, m1 = await asyncio.gather(grab(u0), grab(u1))
    assert "612.5" in m0 and "655.0" in m1, (m0, m1)
asyncio.run(run())
PY

sleep 1.5
DELTAS_JSON="$(curl -fsS "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}/deltas?diverged_only=true")"
JSON_INPUT="${DELTAS_JSON}" python3 - <<'PY'
import json, os, sys
items = json.loads(os.environ["JSON_INPUT"])
channels = {i["channel"] for i in items}
if "http" not in channels:
    print("ERROR: Expected HTTP delta in /deltas history:", items, file=sys.stderr)
    sys.exit(1)
if "ws_frame" not in channels:
    print("ERROR: Expected ws_frame delta in /deltas history:", items, file=sys.stderr)
    sys.exit(1)
print(f"[smoke-rt]     GET /deltas verified ({len(items)} diverged events across channels={sorted(channels)})")
PY

IGNORE_RESP="$(curl -fsS -X PUT "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}/deltas/ignore-keys" \
  -H "Content-Type: application/json" \
  -d '{"keys":["timestamp","ts","custom_volatile"]}')"
JSON_INPUT="${IGNORE_RESP}" python3 - <<'PY'
import json, os, sys
d = json.loads(os.environ["JSON_INPUT"])
if "custom_volatile" not in (d.get("keys") or []):
    print("ERROR: Unexpected ignore-keys response:", d, file=sys.stderr)
    sys.exit(1)
print("[smoke-rt]     PUT /deltas/ignore-keys verified")
PY

echo "[smoke-rt] 8/8 Deleting session ${SESSION_ID} and verifying zero leftover tap containers/Redis keys..."
DEL_RESP="$(curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}")"
CLEANED_UP=1
SESSION_ID="${SESSION_ID}" JSON_INPUT="${DEL_RESP}" python3 - <<'PY'
import json, os, subprocess, sys
sid = os.environ["SESSION_ID"]
d = json.loads(os.environ["JSON_INPUT"])
if not d.get("deleted") or d.get("status") != "stopped":
    print("ERROR: Unexpected DELETE response:", d, file=sys.stderr)
    sys.exit(1)

tap_containers = subprocess.check_output(
    ["docker", "ps", "-a", "--filter", f"name=branchbox-tap-{sid}", "--format", "{{.Names}}"],
    text=True,
).strip()
if tap_containers:
    print(f"ERROR: Leftover tap containers found: {tap_containers}", file=sys.stderr)
    sys.exit(1)

nets = subprocess.check_output(
    ["docker", "network", "ls", "--filter", f"name=branchbox-iso-{sid}", "--format", "{{.Name}}"],
    text=True,
).strip()
if nets:
    print(f"ERROR: Leftover isolated networks found: {nets}", file=sys.stderr)
    sys.exit(1)

redis_keys = subprocess.check_output(
    ["docker", "exec", "branchbox-redis", "redis-cli", "KEYS", f"branchbox:tap:{sid}:*"],
    text=True,
).strip()
if redis_keys:
    print(f"ERROR: Leftover tap Redis keys found: {redis_keys}", file=sys.stderr)
    sys.exit(1)

deltas_key = subprocess.check_output(
    ["docker", "exec", "branchbox-redis", "redis-cli", "EXISTS", f"branchbox:deltas:{sid}"],
    text=True,
).strip()
if deltas_key != "0":
    print(f"ERROR: Leftover deltas Redis key found for {sid}", file=sys.stderr)
    sys.exit(1)

print("[smoke-rt]     Cleanup verified (0 tap containers, 0 isolated networks, 0 tap/deltas Redis keys)")
PY

echo "[smoke-rt] PASS: Live Runtime Diffing Engine Phase 4 smoke test succeeded!"
