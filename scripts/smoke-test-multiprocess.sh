#!/usr/bin/env bash
set -euo pipefail

ORCHESTRATOR_URL="${ORCHESTRATOR_URL:-http://localhost:8000}"
TEST_REPO_URL="https://github.com/Lolimancer-07/UAV_Digital_Twin"
TEST_BRANCH="${TEST_BRANCH:-main}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-480}"
USE_FIXTURE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --fixture)
      USE_FIXTURE=1
      shift
      ;;
    -h|--help)
      echo "Usage: $0 [--fixture] [repo_url] [branch]"
      exit 0
      ;;
    *)
      if [[ "${TEST_REPO_URL}" == "https://github.com/Lolimancer-07/UAV_Digital_Twin" && "$1" != "main" ]]; then
        TEST_REPO_URL="$1"
      else
        TEST_BRANCH="$1"
      fi
      shift
      ;;
  esac
done

SESSION_ID=""
CLEANED_UP=0
FIXTURE_DIR=""

cleanup() {
  if [[ -n "${SESSION_ID}" && "${CLEANED_UP}" -eq 0 ]]; then
    echo "[smoke-mp] Cleaning up session ${SESSION_ID}..."
    curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${FIXTURE_DIR}" && -d "${FIXTURE_DIR}" ]]; then
    rm -rf "${FIXTURE_DIR}"
  fi
}
trap cleanup EXIT

for cmd in docker curl python3 git; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[smoke-mp] ERROR: Required command '${cmd}' not found." >&2
    exit 1
  fi
done

echo "[smoke-mp] 1/6 Checking Docker daemon and *.localtest.me DNS..."
docker info >/dev/null
python3 - <<'PY'
import ipaddress, socket, sys
infos = socket.getaddrinfo("branchbox-mp.localtest.me", 80, type=socket.SOCK_STREAM)
addrs = {info[4][0] for info in infos}
if not addrs or any(not ipaddress.ip_address(a).is_loopback for a in addrs):
    print("ERROR: *.localtest.me did not resolve to loopback", file=sys.stderr)
    sys.exit(1)
PY

if [[ "${USE_FIXTURE}" -eq 1 ]]; then
  FIXTURE_DIR="/tmp/branchbox-sandboxes/fixture-polyglot-$$"
  mkdir -p "${FIXTURE_DIR}/web"
  echo "[smoke-mp]     Generating local C + Mosquitto + Python + Node fixture at ${FIXTURE_DIR}..."

  cat > "${FIXTURE_DIR}/ecu_sim.c" <<'EOF'
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <math.h>
#include "MQTTClient.h"

int main(void) {
    MQTTClient client;
    MQTTClient_connectOptions opts = MQTTClient_connectOptions_initializer;
    MQTTClient_create(&client, "tcp://127.0.0.1:1883", "fixture_ecu", MQTTCLIENT_PERSISTENCE_NONE, NULL);
    opts.keepAliveInterval = 20;
    opts.cleansession = 1;

    for (int attempt = 0; attempt < 20; attempt++) {
        if (MQTTClient_connect(client, &opts) == MQTTCLIENT_SUCCESS) {
            break;
        }
        usleep(250000);
    }

    int cycle = 0;
    while (1) {
        char payload[128];
        double rpm = 4800.0 + sin((double)cycle * 0.1) * 150.0;
        snprintf(payload, sizeof(payload), "{\"cycle\":%d,\"rpm\":%.1f}", cycle, rpm);
        MQTTClient_message msg = MQTTClient_message_initializer;
        msg.payload = payload;
        msg.payloadlen = (int)strlen(payload);
        msg.qos = 0;
        MQTTClient_publishMessage(client, "uav/telemetry", &msg, NULL);
        printf("Tx cycle=%d rpm=%.1f\n", cycle, rpm);
        fflush(stdout);
        cycle++;
        sleep(1);
    }
    return 0;
}
EOF

  cat > "${FIXTURE_DIR}/requirements.txt" <<'EOF'
paho-mqtt==2.1.0
EOF

  cat > "${FIXTURE_DIR}/physics_engine.py" <<'EOF'
import time
import paho.mqtt.client as mqtt

def on_connect(client, userdata, flags, reason_code, properties=None):
    print(f"Physics worker connected rc={reason_code}", flush=True)
    client.subscribe("uav/telemetry")

def on_message(client, userdata, msg):
    print(f"Physics residual check: {msg.payload.decode('utf-8', errors='replace')}", flush=True)

if __name__ == "__main__":
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_message = on_message
    while True:
        try:
            client.connect("127.0.0.1", 1883, 60)
            client.loop_forever()
        except Exception as exc:
            print(f"Waiting for broker: {exc}", flush=True)
            time.sleep(1)
EOF

  cat > "${FIXTURE_DIR}/inference.py" <<'EOF'
import time
import paho.mqtt.client as mqtt

if __name__ == "__main__":
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    while True:
        try:
            client.connect("127.0.0.1", 1883, 60)
            print("Inference worker connected to MQTT broker", flush=True)
            client.loop_forever()
        except Exception as exc:
            print(f"Inference waiting for broker: {exc}", flush=True)
            time.sleep(1)
EOF

  cat > "${FIXTURE_DIR}/web/package.json" <<'EOF'
{
  "name": "fixture-gcs-web",
  "version": "1.0.0",
  "private": true,
  "scripts": {
    "start": "node server.js"
  }
}
EOF

  cat > "${FIXTURE_DIR}/web/server.js" <<'EOF'
const http = require("http");
const port = Number(process.env.PORT || 3000);
const host = process.env.HOST || "0.0.0.0";

const server = http.createServer((req, res) => {
  res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
  res.end("<!doctype html><html><body><h1>BranchBox Polyglot Fixture Running</h1></body></html>");
});

server.listen(port, host, () => {
  console.log(`Web GCS listening on http://${host}:${port}`);
});
EOF

  git -C "${FIXTURE_DIR}" init -b main >/dev/null
  git -C "${FIXTURE_DIR}" config user.name "BranchBox Fixture"
  git -C "${FIXTURE_DIR}" config user.email "fixture@branchbox.local"
  git -C "${FIXTURE_DIR}" add . >/dev/null
  git -C "${FIXTURE_DIR}" commit -m "Initial polyglot fixture" >/dev/null

  TEST_REPO_URL="file://${FIXTURE_DIR}"
  TEST_BRANCH="main"
fi

echo "[smoke-mp] 2/6 Checking orchestrator health at ${ORCHESTRATOR_URL}/health..."
HEALTH_JSON="$(curl -fsS "${ORCHESTRATOR_URL}/health")"
JSON_INPUT="${HEALTH_JSON}" python3 - <<'PY'
import json, os, sys
data = json.loads(os.environ["JSON_INPUT"])
if data.get("status") != "ok":
    print("ERROR: Orchestrator unhealthy:", data, file=sys.stderr)
    sys.exit(1)
print("[smoke-mp]     Health OK")
PY

echo "[smoke-mp] 3/6 Creating polyglot session for ${TEST_REPO_URL} (${TEST_BRANCH})..."
CREATE_PAYLOAD="$(TEST_REPO_URL="${TEST_REPO_URL}" TEST_BRANCH="${TEST_BRANCH}" python3 - <<'PY'
import json, os
print(json.dumps({"repo_url": os.environ["TEST_REPO_URL"], "branch": os.environ["TEST_BRANCH"]}))
PY
)"
CREATE_RESP="$(curl -fsS -X POST "${ORCHESTRATOR_URL}/api/sessions" -H "Content-Type: application/json" -d "${CREATE_PAYLOAD}")"
read -r SESSION_ID PREVIEW_URL < <(JSON_INPUT="${CREATE_RESP}" python3 - <<'PY'
import json, os
d = json.loads(os.environ["JSON_INPUT"])
print(d["session_id"], d["preview_url"])
PY
)
echo "[smoke-mp]     Session created: id=${SESSION_ID}, preview_url=${PREVIEW_URL}"

echo "[smoke-mp] 4/6 Polling GET /api/sessions/${SESSION_ID}/services until all services report RUNNING (timeout ${TIMEOUT_SECONDS}s)..."
DEADLINE=$(( $(date +%s) + TIMEOUT_SECONDS ))
LAST_SUMMARY=""
SERVICES_JSON=""

while true; do
  NOW=$(date +%s)
  if (( NOW >= DEADLINE )); then
    echo "[smoke-mp] ERROR: Timed out waiting for session ${SESSION_ID} services." >&2
    exit 1
  fi

  SERVICES_JSON="$(curl -fsS "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}/services")"
  POLL_RESULT="$(JSON_INPUT="${SERVICES_JSON}" python3 - <<'PY'
import json, os
d = json.loads(os.environ["JSON_INPUT"])
status = d["status"]
svcs = d.get("services") or []
summary = f"status={status} mode={d['mode']} profile={d['resource_profile']} [" + ", ".join(f"{s['name']}:{s['state']}" for s in svcs) + "]"
ready = status == "running" and len(svcs) >= 2 and all(s["state"] == "RUNNING" for s in svcs)
failed = status in ("failed", "stopped")
print("READY" if ready else ("FAILED" if failed else "WAIT"))
print(summary)
PY
)"
  STATE_FLAG="$(echo "${POLL_RESULT}" | sed -n '1p')"
  SUMMARY="$(echo "${POLL_RESULT}" | sed -n '2p')"

  if [[ "${SUMMARY}" != "${LAST_SUMMARY}" ]]; then
    echo "[smoke-mp]     ${SUMMARY}"
    LAST_SUMMARY="${SUMMARY}"
  fi

  if [[ "${STATE_FLAG}" == "READY" ]]; then
    break
  elif [[ "${STATE_FLAG}" == "FAILED" ]]; then
    SESSION_ERR="$(curl -fsS "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("error") or "Unknown error")')"
    echo "[smoke-mp] ERROR: Session failed: ${SESSION_ERR}" >&2
    exit 1
  fi

  sleep 3
done

echo "[smoke-mp]     Detected Service Table:"
JSON_INPUT="${SERVICES_JSON}" python3 - <<'PY'
import json, os
d = json.loads(os.environ["JSON_INPUT"])
stack = d.get("detected_stack") or {}
print(f"    Mode: {d['mode']} | Profile: {d['resource_profile']} | Languages: {', '.join(stack.get('languages') or [])}")
if d.get("secondary_urls"):
    print(f"    Secondary URLs: {d['secondary_urls']}")
print("    --------------------------------------------------------------------")
print(f"    {'SERVICE':<18} {'STATE':<10} {'PID':<8} {'PORT':<8} {'OPEN':<6} {'HTTP'}")
print("    --------------------------------------------------------------------")
for s in d.get("services") or []:
    print(
        f"    {s['name']:<18} {s['state']:<10} {str(s.get('pid') or '-'):<8} "
        f"{str(s.get('port') or '-'):<8} {str(s.get('port_open') if s.get('port_open') is not None else '-'):<6} "
        f"{str(s.get('http_ok') if s.get('http_ok') is not None else '-')}"
    )
print("    --------------------------------------------------------------------")
PY

echo "[smoke-mp] 5/6 Verifying container limits & HTTP 200 on ${PREVIEW_URL}..."
SESSION_ID="${SESSION_ID}" JSON_INPUT="${SERVICES_JSON}" python3 - <<'PY'
import json, os, subprocess, sys
sid = os.environ["SESSION_ID"]
svc_data = json.loads(os.environ["JSON_INPUT"])
profile = svc_data["resource_profile"]
instances = svc_data.get("instances") or []
container_ref = (instances[0].get("container_id") if instances else None) or f"branchbox-{sid}"
info = json.loads(subprocess.check_output(["docker", "inspect", container_ref], text=True))[0]
host_cfg = info["HostConfig"]
if host_cfg.get("PortBindings"):
    print("ERROR: Sandbox exposed host ports:", host_cfg["PortBindings"], file=sys.stderr)
    sys.exit(1)
expected_mem = 2 * 1024 * 1024 * 1024 if profile == "polyglot_ml" else 512 * 1024 * 1024
if host_cfg.get("Memory") != expected_mem:
    print(f"ERROR: Memory mismatch for {profile}: {host_cfg.get('Memory')} != {expected_mem}", file=sys.stderr)
    sys.exit(1)
print(f"[smoke-mp]     Container isolation verified (profile={profile}, 0 host ports)")
PY

HTTP_CODE="$(curl -sS -o /dev/null -w "%{http_code}" --max-time 20 "${PREVIEW_URL}")"
if [[ "${HTTP_CODE}" != "200" ]]; then
  echo "[smoke-mp] ERROR: Expected HTTP 200 from ${PREVIEW_URL}, got ${HTTP_CODE}" >&2
  exit 1
fi
echo "[smoke-mp]     Verified HTTP 200 on ${PREVIEW_URL}"

echo "[smoke-mp] 6/6 Cleaning up session ${SESSION_ID} via DELETE..."
DEL_RESP="$(curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SESSION_ID}")"
CLEANED_UP=1
JSON_INPUT="${DEL_RESP}" python3 - <<'PY'
import json, os, sys
d = json.loads(os.environ["JSON_INPUT"])
if not d.get("deleted") or d.get("status") != "stopped":
    print("ERROR: Unexpected delete response:", d, file=sys.stderr)
    sys.exit(1)
print("[smoke-mp]     Session deleted and container/image/dir cleaned up")
PY

echo "[smoke-mp] PASS: Multi-process BranchBox Phase 2 smoke test succeeded!"
