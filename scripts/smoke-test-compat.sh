#!/usr/bin/env bash
set -euo pipefail

ORCHESTRATOR_URL="${ORCHESTRATOR_URL:-http://127.0.0.1:8000}"
TRAEFIK_URL="${TRAEFIK_URL:-http://127.0.0.1:80}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-420}"
EXTRA_REPO_URL="${1:-}"

for cmd in docker curl python3 git; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[compat-smoke] ERROR: Required command '${cmd}' not found." >&2
    exit 1
  fi
done

PASS_COUNT=0
FAIL_COUNT=0
CREATED_SESSIONS=()
CREATED_DIRS=()

pass() {
  echo "[PASS] $*"
  PASS_COUNT=$((PASS_COUNT + 1))
}

fail() {
  echo "[FAIL] $*" >&2
  FAIL_COUNT=$((FAIL_COUNT + 1))
}

cleanup() {
  for sid in "${CREATED_SESSIONS[@]:-}"; do
    [[ -n "${sid}" ]] && curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${sid}" >/dev/null 2>&1 || true
  done
  for d in "${CREATED_DIRS[@]:-}"; do
    [[ -n "${d}" && -e "${d}" ]] && rm -rf "${d}" >/dev/null 2>&1 || true
  done
}
trap cleanup EXIT

create_git_repo() {
  local dir="$1"
  git -C "${dir}" init -b main >/dev/null
  git -C "${dir}" config user.name "BranchBox Compat"
  git -C "${dir}" config user.email "compat@branchbox.local"
  git -C "${dir}" add . >/dev/null
  git -C "${dir}" commit -m "Compatibility smoke fixture" >/dev/null
}

wait_session_running() {
  local sid="$1"
  local label="$2"
  local out_file="$3"
  local deadline=$(( $(date +%s) + TIMEOUT_SECONDS ))
  while true; do
    if (( $(date +%s) >= deadline )); then
      fail "${label}: timed out waiting for session ${sid}"
      return 1
    fi
    local sess_json status err
    sess_json="$(curl -fsS "${ORCHESTRATOR_URL}/api/sessions/${sid}" 2>/dev/null || true)"
    if [[ -z "${sess_json}" ]]; then
      sleep 2
      continue
    fi
    status="$(JSON_IN="${sess_json}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["status"])')"
    err="$(JSON_IN="${sess_json}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0].get("error") or "")')"
    if [[ "${status}" == "running" ]]; then
      printf '%s' "${sess_json}" > "${out_file}"
      return 0
    fi
    if [[ "${status}" == "failed" || "${status}" == "stopped" ]]; then
      fail "${label}: session ${sid} failed (${status}): ${err}"
      return 1
    fi
    sleep 2
  done
}

verify_phase5_hardening() {
  local label="$1"
  local cid="$2"
  local net="$3"
  local ro_rootfs cap_drop net_internal
  ro_rootfs="$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}}' "${cid}")"
  cap_drop="$(docker inspect -f '{{json .HostConfig.CapDrop}}' "${cid}")"
  net_internal="$(docker network inspect -f '{{.Internal}}' "${net}")"
  if [[ "${ro_rootfs}" == "true" && "${cap_drop}" == '["ALL"]' && "${net_internal}" == "true" ]]; then
    pass "${label}: Phase 5 hardening enforced (ro_rootfs=true, cap_drop=ALL, internal=true)"
  else
    fail "${label}: hardening mismatch (ro=${ro_rootfs}, cap_drop=${cap_drop}, internal=${net_internal})"
  fi
}

echo "=== BranchBox Universal Compatibility Pack 1 Smoke Tests ==="
curl -fsS "${ORCHESTRATOR_URL}/api/system/health" >/dev/null || {
  echo "[compat-smoke] ERROR: Orchestrator unreachable at ${ORCHESTRATOR_URL}" >&2
  exit 1
}

# ------------------------------------------------------------------
# Test 1: Pure Static HTML (nginx:alpine fast path + SPA fallback)
# Also probes whether ALLOW_LOCAL_FIXTURES=true without consuming extra rate-limit credits
# ------------------------------------------------------------------
D1="/tmp/branchbox-sandboxes/fixture-compat-static-$$"
CREATED_DIRS+=("${D1}")
mkdir -p "${D1}"
cat > "${D1}/index.html" <<'EOF'
<!doctype html>
<html><body><h1>Static HTML Compat OK</h1></body></html>
EOF
create_git_repo "${D1}"

FIXTURE_PROBE_FILE="$(mktemp)"
CREATED_DIRS+=("${FIXTURE_PROBE_FILE}")
T1_CODE="$(curl -s -o "${FIXTURE_PROBE_FILE}" -w '%{http_code}' -X POST "${ORCHESTRATOR_URL}/api/sessions" \
  -H 'Content-Type: application/json' -d "{\"repo_url\":\"file://${D1}\",\"branches\":[\"main\"]}")"
T1_BODY="$(cat "${FIXTURE_PROBE_FILE}")"

if [[ "${T1_CODE}" == "422" && "${T1_BODY}" == *"blocked by security policy"* ]]; then
  echo "[compat-smoke] NOTE: Orchestrator has ALLOW_LOCAL_FIXTURES=false."
  echo "[compat-smoke] To run local synthetic fixtures, restart orchestrator with ALLOW_LOCAL_FIXTURES=true."
  FIXTURES_ENABLED=0
elif [[ "${T1_CODE}" != "200" && "${T1_CODE}" != "201" ]]; then
  echo "[compat-smoke] ERROR: Test1 session creation returned HTTP ${T1_CODE}: ${T1_BODY}" >&2
  exit 1
else
  FIXTURES_ENABLED=1
fi

if [[ "${FIXTURES_ENABLED}" -eq 1 ]]; then
  RESP1="${T1_BODY}"
  SID1="$(JSON_IN="${RESP1}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["session_id"])')"
  CREATED_SESSIONS+=("${SID1}")
  echo "[compat-smoke] Static HTML session: ${SID1}"

  OUT1="$(mktemp)"
  CREATED_DIRS+=("${OUT1}")
  if wait_session_running "${SID1}" "Test1 Static HTML" "${OUT1}"; then
    SESS1="$(cat "${OUT1}")"
    MODE1="$(JSON_IN="${SESS1}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["mode"])')"
    URL1="$(JSON_IN="${SESS1}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["preview_url"])')"
    CID1="$(JSON_IN="${SESS1}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["container_id"])')"
    NET1="$(JSON_IN="${SESS1}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["network_name"])')"
    HOST1="${URL1#http://}"; HOST1="${HOST1%%/*}"
    BODY1="$(curl -fsS -H "Host: ${HOST1}" "${TRAEFIK_URL}/")"
    SPA1="$(curl -fsS -H "Host: ${HOST1}" "${TRAEFIK_URL}/nested/client/route")"
    if [[ "${MODE1}" == "static_html" && "${BODY1}" == *"Static HTML Compat OK"* && "${SPA1}" == *"Static HTML Compat OK"* ]]; then
      pass "1. Static HTML fast path + SPA fallback + Traefik routing verified"
    else
      fail "1. Static HTML failed (mode=${MODE1})"
    fi
    verify_phase5_hardening "1. Static HTML" "${CID1}" "${NET1}"
    curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SID1}" >/dev/null 2>&1 || true
  fi

  # ------------------------------------------------------------------
  # Test 2: pyproject.toml ignoring $PORT (hardcodes 8000) + .env.example + SQLite under read_only=True
  # ------------------------------------------------------------------
  D2="/tmp/branchbox-sandboxes/fixture-compat-pyproject-$$"
  CREATED_DIRS+=("${D2}")
  mkdir -p "${D2}"
  cat > "${D2}/pyproject.toml" <<'EOF'
[project]
name = "compat-fastapi-sqlite"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
  "fastapi==0.115.6",
  "uvicorn==0.34.0",
]
EOF
  cat > "${D2}/.env.example" <<'EOF'
APP_TITLE=CompatPyProjectSQLite
APP_SECRET=CHANGE_ME
JWT_TOKEN=your_token_here
EOF
  cat > "${D2}/app.py" <<'EOF'
import os
import sqlite3
from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import JSONResponse
import uvicorn

def load_dotenv_simple(path: str = ".env") -> dict[str, str]:
    parsed: dict[str, str] = {}
    p = Path(path)
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            parsed[k.strip()] = v.strip().strip('"').strip("'")
            os.environ.setdefault(k.strip(), parsed[k.strip()])
    return parsed

DOTENV = load_dotenv_simple()
DB_PATH = Path("compat_app.sqlite")

def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)")
    conn.commit()
    conn.close()

init_db()
app = FastAPI()

@app.get("/")
def root():
    secret = os.environ.get("APP_SECRET", "")
    token = os.environ.get("JWT_TOKEN", "")
    return JSONResponse({
        "title": os.environ.get("APP_TITLE", ""),
        "secret_hydrated": len(secret) == 64 and secret != "CHANGE_ME",
        "token_hydrated": len(token) == 64 and token != "your_token_here",
        "dotenv_present": bool(DOTENV),
    })

@app.post("/items")
def add_item(name: str = "demo"):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("INSERT INTO items (name) VALUES (?)", (name,))
    conn.commit()
    conn.close()
    return {"added": name}

@app.get("/items")
def list_items():
    conn = sqlite3.connect(DB_PATH)
    rows = [r[0] for r in conn.execute("SELECT name FROM items ORDER BY id").fetchall()]
    conn.close()
    return {"items": rows}

if __name__ == "__main__":
    # Intentionally ignore PORT=3000 to verify BranchBox dynamic port auto-discovery!
    uvicorn.run(app, host="0.0.0.0", port=8000)
EOF
  create_git_repo "${D2}"

  RESP2="$(curl -fsS -X POST "${ORCHESTRATOR_URL}/api/sessions" -H 'Content-Type: application/json' \
    -d "{\"repo_url\":\"file://${D2}\",\"branches\":[\"main\"]}")"
  SID2="$(JSON_IN="${RESP2}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["session_id"])')"
  CREATED_SESSIONS+=("${SID2}")
  echo "[compat-smoke] pyproject + SQLite + port 8000 session: ${SID2}"

  OUT2="$(mktemp)"
  CREATED_DIRS+=("${OUT2}")
  if wait_session_running "${SID2}" "Test2 pyproject SQLite" "${OUT2}"; then
    SESS2="$(cat "${OUT2}")"
    MODE2="$(JSON_IN="${SESS2}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["mode"])')"
    UPORT2="$(JSON_IN="${SESS2}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0].get("detected_upstream_port"))')"
    IID2="$(JSON_IN="${SESS2}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["instance_id"])')"
    URL2="$(JSON_IN="${SESS2}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["preview_url"])')"
    CID2="$(JSON_IN="${SESS2}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["container_id"])')"
    NET2="$(JSON_IN="${SESS2}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["network_name"])')"
    HOST2="${URL2#http://}"; HOST2="${HOST2%%/*}"
    REDIS_PORT2="$(docker exec branchbox-redis redis-cli GET "branchbox:upstream_port:${IID2}" | tr -d '\r')"

    ROOT2="$(curl -fsS -H "Host: ${HOST2}" "${TRAEFIK_URL}/")"
    curl -fsS -X POST -H "Host: ${HOST2}" "${TRAEFIK_URL}/items?name=widget-alpha" >/dev/null
    ITEMS2="$(curl -fsS -H "Host: ${HOST2}" "${TRAEFIK_URL}/items")"
    LOGS2="$(curl -fsS "${ORCHESTRATOR_URL}/api/sessions/${SID2}/logs")"

    if [[ "${MODE2}" == "recipe" && "${UPORT2}" == "8000" && "${REDIS_PORT2}" == "8000" \
          && "${ROOT2}" == *'"secret_hydrated":true'* && "${ROOT2}" == *'"token_hydrated":true'* \
          && "${ITEMS2}" == *'widget-alpha'* && "${LOGS2}" == *'APP_SECRET=***'* ]]; then
      pass "2. pyproject.toml + dynamic port 8000 discovery + .env hydration (masked) + SQLite writes verified"
    else
      fail "2. pyproject/SQLite/port8000 mismatch (mode=${MODE2}, port=${UPORT2}, redis=${REDIS_PORT2}, root=${ROOT2}, items=${ITEMS2})"
    fi
    verify_phase5_hardening "2. pyproject+SQLite" "${CID2}" "${NET2}"
    curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SID2}" >/dev/null 2>&1 || true
  fi

  # ------------------------------------------------------------------
  # Test 3: Native Dockerfile (EXPOSE 8080, not 3000) under internal=True
  # ------------------------------------------------------------------
  D3="/tmp/branchbox-sandboxes/fixture-compat-dockerfile-$$"
  CREATED_DIRS+=("${D3}")
  mkdir -p "${D3}"
  cat > "${D3}/index.html" <<'EOF'
<!doctype html>
<html><body><h1>Native Dockerfile EXPOSE 8080 OK</h1></body></html>
EOF
  cat > "${D3}/Dockerfile" <<'EOF'
FROM python:3.12-slim
WORKDIR /app
COPY index.html /app/index.html
EXPOSE 8080
CMD ["python3", "-m", "http.server", "8080", "--bind", "0.0.0.0"]
EOF
  create_git_repo "${D3}"

  RESP3="$(curl -fsS -X POST "${ORCHESTRATOR_URL}/api/sessions" -H 'Content-Type: application/json' \
    -d "{\"repo_url\":\"file://${D3}\",\"branches\":[\"main\"]}")"
  SID3="$(JSON_IN="${RESP3}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["session_id"])')"
  CREATED_SESSIONS+=("${SID3}")
  echo "[compat-smoke] Native Dockerfile EXPOSE 8080 session: ${SID3}"

  OUT3="$(mktemp)"
  CREATED_DIRS+=("${OUT3}")
  if wait_session_running "${SID3}" "Test3 Native Dockerfile" "${OUT3}"; then
    SESS3="$(cat "${OUT3}")"
    MODE3="$(JSON_IN="${SESS3}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["mode"])')"
    URL3="$(JSON_IN="${SESS3}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["preview_url"])')"
    CID3="$(JSON_IN="${SESS3}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["container_id"])')"
    NET3="$(JSON_IN="${SESS3}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["network_name"])')"
    HOST3="${URL3#http://}"; HOST3="${HOST3%%/*}"
    BODY3="$(curl -fsS -H "Host: ${HOST3}" "${TRAEFIK_URL}/")"
    EGRESS_EXIT=0
    docker exec "${CID3}" python3 -c "import urllib.request; urllib.request.urlopen('https://1.1.1.1', timeout=3)" >/dev/null 2>&1 || EGRESS_EXIT=$?
    if [[ "${MODE3}" == "native_dockerfile" && "${BODY3}" == *"Native Dockerfile EXPOSE 8080 OK"* && "${EGRESS_EXIT}" -ne 0 ]]; then
      pass "3. Native Dockerfile (EXPOSE 8080) + internal=True egress blocking verified"
    else
      fail "3. Native Dockerfile failed (mode=${MODE3}, egress_exit=${EGRESS_EXIT})"
    fi
    verify_phase5_hardening "3. Native Dockerfile" "${CID3}" "${NET3}"
    curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${SID3}" >/dev/null 2>&1 || true
  fi
fi

# ------------------------------------------------------------------
# Optional Test 4: Public GitHub URL passed as $1 (e.g. travel_easy)
# ------------------------------------------------------------------
if [[ -n "${EXTRA_REPO_URL}" ]]; then
  echo "[compat-smoke] Testing public repository: ${EXTRA_REPO_URL}"
  BR_RESP="$(curl -fsS -X POST "${ORCHESTRATOR_URL}/api/repos/branches" -H 'Content-Type: application/json' \
    -d "{\"repo_url\":\"${EXTRA_REPO_URL}\"}")"
  DEF_BR="$(JSON_IN="${BR_RESP}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["default_branch"])')"
  RESP4="$(curl -fsS -X POST "${ORCHESTRATOR_URL}/api/sessions" -H 'Content-Type: application/json' \
    -d "{\"repo_url\":\"${EXTRA_REPO_URL}\",\"branches\":[\"${DEF_BR}\"]}")"
  SID4="$(JSON_IN="${RESP4}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["session_id"])')"
  CREATED_SESSIONS+=("${SID4}")
  echo "[compat-smoke] Public repo (${DEF_BR}) session: ${SID4}"

  OUT4="$(mktemp)"
  CREATED_DIRS+=("${OUT4}")
  if wait_session_running "${SID4}" "Test4 Public Repo" "${OUT4}"; then
    SESS4="$(cat "${OUT4}")"
    MODE4="$(JSON_IN="${SESS4}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["mode"])')"
    UPORT4="$(JSON_IN="${SESS4}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0].get("detected_upstream_port"))')"
    URL4="$(JSON_IN="${SESS4}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["preview_url"])')"
    CID4="$(JSON_IN="${SESS4}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["container_id"])')"
    NET4="$(JSON_IN="${SESS4}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["instances"][0]["network_name"])')"
    HOST4="${URL4#http://}"; HOST4="${HOST4%%/*}"
    CODE4="$(curl -s -o /dev/null -w '%{http_code}' -H "Host: ${HOST4}" "${TRAEFIK_URL}/")"
    if [[ "${CODE4}" -ge 200 && "${CODE4}" -lt 400 ]]; then
      pass "4. Public repo ${EXTRA_REPO_URL} (${MODE4}, port=${UPORT4}) returned HTTP ${CODE4}"
    else
      fail "4. Public repo ${EXTRA_REPO_URL} returned HTTP ${CODE4}"
    fi
    verify_phase5_hardening "4. Public Repo" "${CID4}" "${NET4}"
  fi
fi

echo ""
echo "=== Summary: PASS=${PASS_COUNT} FAIL=${FAIL_COUNT} ==="
if [[ "${FAIL_COUNT}" -gt 0 ]]; then
  exit 1
fi
