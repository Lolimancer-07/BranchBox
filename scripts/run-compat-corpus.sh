#!/usr/bin/env bash
set -euo pipefail

ORCHESTRATOR_URL="${ORCHESTRATOR_URL:-http://127.0.0.1:8000}"
PREVIEW_PROXY_URL="${PREVIEW_PROXY_URL:-http://127.0.0.1}"
CORPUS_FILE="${CORPUS_FILE:-compat/smoke.yml}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-420}"
RUN_LABEL="${RUN_LABEL:-manual}"
REPORT_DIR="${COMPAT_RESULTS_DIR:-perf/results}"
ADMIN_KEY="${BRANCHBOX_ADMIN_KEY:-${ADMIN_BYPASS_TOKEN:-}}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CORPUS_PY="${CORPUS_PY:-${REPO_ROOT}/apps/orchestrator/.venv/bin/python}"
if [[ ! -x "${CORPUS_PY}" ]]; then
  CORPUS_PY=python3
fi

for cmd in curl python3; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[compat-corpus] ERROR: Required command '${cmd}' not found." >&2
    exit 1
  fi
done

mkdir -p "${REPORT_DIR}"
RESULTS_FILE="$(mktemp)"
COOKIE_JAR="$(mktemp)"
trap 'rm -f "${RESULTS_FILE}" "${COOKIE_JAR}"' EXIT

CURL_AUTH_ARGS=()
if [[ -n "${ADMIN_KEY}" ]]; then
  CURL_AUTH_ARGS+=(-H "X-BranchBox-Admin-Key: ${ADMIN_KEY}")
else
  # Attempt local dev cookie login when local mode is enabled
  curl -fsS -c "${COOKIE_JAR}" -X POST "${ORCHESTRATOR_URL%/}/api/auth/local-login" \
    -H "Content-Type: application/json" >/dev/null 2>&1 || true
  if [[ -s "${COOKIE_JAR}" ]]; then
    CSRF_TOKEN="$(awk '$6 == "bb_csrf" {print $7}' "${COOKIE_JAR}" | tail -n 1)"
    CURL_AUTH_ARGS+=(-b "${COOKIE_JAR}")
    if [[ -n "${CSRF_TOKEN}" ]]; then
      CURL_AUTH_ARGS+=(-H "X-CSRF-Token: ${CSRF_TOKEN}")
    fi
  fi
fi

CORPUS_ROWS="$("${CORPUS_PY}" - "${CORPUS_FILE}" <<'PY'
import sys

import yaml

with open(sys.argv[1], "r", encoding="utf-8") as fh:
    data = yaml.safe_load(fh) or {}
for entry in data.get("entries") or []:
    repo = str(entry.get("repo") or "")
    branch = str(entry.get("branch") or "main")
    tier = str(entry.get("tier") or "B")
    stack = str(entry.get("stack") or "")
    expected_port = entry.get("expected_port")
    expected_port = "-" if expected_port is None else str(expected_port)
    health_path = str(entry.get("expected_health_path") or "/")
    timeout_seconds = int(entry.get("timeout_seconds") or 420)
    print(f"{repo}\t{branch}\t{tier}\t{stack}\t{expected_port}\t{timeout_seconds}\t{health_path}")
PY
)"

process_entry() {
  local repo="$1" branch="$2" tier="$3" stack="$4" expected_port="$5" timeout_seconds="$6" health_path="$7"
  echo "[compat-corpus] Testing ${repo} (${stack})"
  local repo_url create_payload create_resp sid="" preview_url="" status="" last_status="failed" error_code="request_failed" outcome="fail"
  local session_json="" instance_json="" host_header="" http_code=""

  if [[ "${repo}" == https://* ]]; then
    repo_url="${repo}"
  else
    repo_url="https://github.com/${repo}"
  fi

  create_payload="$(REPO_URL="${repo_url}" BRANCH_NAME="${branch}" python3 - <<'PY'
import json, os

print(json.dumps({"repo_url": os.environ["REPO_URL"], "branches": [os.environ["BRANCH_NAME"]]}))
PY
)"

  if create_resp="$(curl -sS -w '\n%{http_code}' -X POST "${ORCHESTRATOR_URL%/}/api/sessions" \
    "${CURL_AUTH_ARGS[@]}" \
    -H "Content-Type: application/json" \
    -d "${create_payload}")"; then
    http_code="$(printf '%s' "${create_resp}" | tail -n 1)"
    create_resp="$(printf '%s' "${create_resp}" | sed '$d')"
    if [[ "${http_code}" =~ ^2[0-9][0-9]$ ]]; then
      read -r sid preview_url status < <(JSON_INPUT="${create_resp}" python3 - <<'PY'
import json, os

data = json.loads(os.environ["JSON_INPUT"])
print(data.get("session_id", ""), data.get("preview_url", ""), data.get("status", ""))
PY
)
    else
      error_code="http_${http_code}"
    fi
  fi

  if [[ -n "${sid}" ]]; then
    local deadline=$(( $(date +%s) + timeout_seconds ))
    last_status="queued"
    error_code="timeout"
    while true; do
      if (( $(date +%s) >= deadline )); then
        error_code="timeout"
        break
      fi
      if ! session_json="$(curl -fsS "${CURL_AUTH_ARGS[@]}" "${ORCHESTRATOR_URL%/}/api/sessions/${sid}" 2>/dev/null)"; then
        error_code="unreachable"
        break
      fi
      last_status="$(JSON_INPUT="${session_json}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_INPUT"]).get("status", "unknown"))')"
      if [[ "${last_status}" == "running" ]]; then
        break
      fi
      if [[ "${last_status}" == "failed" || "${last_status}" == "stopped" ]]; then
        error_code="provision_failed"
        break
      fi
      sleep 5
    done

    instance_json="$(curl -fsS "${CURL_AUTH_ARGS[@]}" "${ORCHESTRATOR_URL%/}/api/sessions/${sid}" 2>/dev/null || printf '%s' "${session_json}")"
    if [[ "${last_status}" == "running" ]]; then
      host_header="$(JSON_INPUT="${instance_json}" python3 - <<'PY'
import json, os
from urllib.parse import urlparse

data = json.loads(os.environ["JSON_INPUT"] or "{}")
instances = data.get("instances") or []
inst = instances[0] if instances else {}
url = str(inst.get("preview_url") or "")
parsed = urlparse(url)
print(parsed.netloc or "")
PY
)"
      if [[ -n "${host_header}" ]]; then
        http_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 \
          -H "Host: ${host_header}" "${PREVIEW_PROXY_URL%/}${health_path}" || printf '000')"
        if [[ "${http_code}" =~ ^(200|201|204|301|302|304|307|308)$ ]]; then
          outcome="pass"
          error_code=""
        else
          error_code="preview_http_${http_code}"
        fi
      else
        error_code="missing_preview_host"
      fi
    fi

    curl -fsS -X DELETE "${CURL_AUTH_ARGS[@]}" "${ORCHESTRATOR_URL%/}/api/sessions/${sid}" >/dev/null 2>&1 || true
  fi

  ENTRY_REPO="${repo}" \
  ENTRY_BRANCH="${branch}" \
  ENTRY_TIER="${tier}" \
  ENTRY_STACK="${stack}" \
  ENTRY_OUTCOME="${outcome}" \
  ENTRY_STATUS="${last_status}" \
  ENTRY_ERROR_CODE="${error_code}" \
  ENTRY_PORT="${expected_port}" \
  ENTRY_URL="${preview_url}" \
  JSON_INPUT="${instance_json:-${create_resp}}" \
  python3 - <<'PY' >> "${RESULTS_FILE}"
import json, os

raw = os.environ.get("JSON_INPUT") or "{}"
try:
    data = json.loads(raw)
except json.JSONDecodeError:
    data = {"detail": raw}
instances = data.get("instances") or []
inst = instances[0] if instances else {}
diag = inst.get("diagnostic") or {}
outcome = os.environ["ENTRY_OUTCOME"]
port_raw = os.environ.get("ENTRY_PORT", "").strip()
port_val = int(port_raw) if port_raw.isdigit() else None
error_msg = None if outcome == "pass" else (
    inst.get("error") or data.get("detail") or data.get("error") or "unknown"
)
error_code = None if outcome == "pass" else (
    diag.get("error_code") or inst.get("error_code") or os.environ.get("ENTRY_ERROR_CODE") or "unknown"
)
print(
    json.dumps(
        {
            "repo": os.environ["ENTRY_REPO"],
            "branch": os.environ["ENTRY_BRANCH"],
            "tier": os.environ["ENTRY_TIER"],
            "stack": os.environ["ENTRY_STACK"],
            "outcome": outcome,
            "status": os.environ["ENTRY_STATUS"],
            "error": error_msg,
            "error_code": error_code,
            "expected_port": port_val,
            "preview_url": os.environ.get("ENTRY_URL") or None,
        }
    )
)
PY
}

while IFS=$'\t' read -r repo branch tier stack exp_port exp_timeout health_path; do
  [[ -z "${repo}" ]] && continue
  process_entry "${repo}" "${branch}" "${tier}" "${stack}" "${exp_port}" "${exp_timeout}" "${health_path}"
done <<< "${CORPUS_ROWS}"

python3 - "${RESULTS_FILE}" "${REPORT_DIR}" "${RUN_LABEL}" <<'PY'
import json
import os
import sys
from datetime import datetime, timezone

results_path, report_dir, run_label = sys.argv[1], sys.argv[2], sys.argv[3]
results = []
with open(results_path, "r", encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if not line:
            continue
        try:
            results.append(json.loads(line))
        except json.JSONDecodeError:
            continue

report = {
    "run_label": run_label,
    "generated_at": datetime.now(timezone.utc).isoformat(),
    "total": len(results),
    "pass": sum(1 for r in results if r.get("outcome") == "pass"),
    "fail": sum(1 for r in results if r.get("outcome") != "pass"),
    "entries": results,
}
os.makedirs(report_dir, exist_ok=True)
out_path = os.path.join(report_dir, f"compat-{run_label}.json")
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(report, fh, indent=2)
    fh.write("\n")
print(out_path)
print(f"Compatibility: {report['pass']}/{report['total']} passed")
sys.exit(1 if report["fail"] or not results else 0)
PY
