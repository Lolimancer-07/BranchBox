#!/usr/bin/env bash
set -euo pipefail

ORCHESTRATOR_URL="${ORCHESTRATOR_URL:-http://127.0.0.1:8000}"
CORPUS_FILE="${CORPUS_FILE:-compat/corpus.yml}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-420}"
RUN_LABEL="${RUN_LABEL:-manual}"
REPORT_DIR="${COMPAT_RESULTS_DIR:-perf/results}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CORPUS_PY="${REPO_ROOT}/apps/orchestrator/.venv/bin/python"

for cmd in docker curl python3 git; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "[compat-corpus] ERROR: Required command '${cmd}' not found." >&2
    exit 1
  fi
done

mkdir -p "${REPORT_DIR}"
RESULTS_FILE="$(mktemp)"
trap 'rm -f "${RESULTS_FILE}"' EXIT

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
    expected_port = "" if expected_port is None else str(expected_port)
    timeout_seconds = int(entry.get("timeout_seconds") or 420)
    print(f"{repo}\t{branch}\t{tier}\t{stack}\t{expected_port}\t{timeout_seconds}")
PY
)"

process_entry() {
  local repo="$1" branch="$2" tier="$3" stack="$4" expected_port="$5" timeout_seconds="$6"
  local label="${repo}:${branch}"
  local create_payload create_resp sid preview_url status last_status error_code outcome error_msg
  local instance_json="" host_header http_code

  create_resp="$(curl -fsS -X POST "${ORCHESTRATOR_URL}/api/sessions" \
    -H "Content-Type: application/json" \
    -d "{\"repo_url\": \"https://github.com/${repo}\", \"branches\": [\"${branch}\"]}")" || return 0

  read -r sid preview_url status < <(JSON_INPUT="${create_resp}" python3 - <<'PY'
import json, os

data = json.loads(os.environ["JSON_INPUT"])
print(data["session_id"], data["preview_url"], data["status"])
PY
)

  local deadline=$(( $(date +%s) + timeout_seconds ))
  last_status="queued"
  error_code="timeout"
  outcome="fail"
  while true; do
    if (( $(date +%s) >= deadline )); then
      error_code="timeout"
      break
    fi
    if ! session_json="$(curl -fsS "${ORCHESTRATOR_URL}/api/sessions/${sid}" 2>/dev/null)"; then
      error_code="unreachable"
      break
    fi
    last_status="$(JSON_IN="${session_json}" python3 -c 'import json, os; print(json.loads(os.environ["JSON_IN"])["status"])')"
    if [[ "${last_status}" == "running" ]]; then
      break
    fi
    if [[ "${last_status}" == "failed" || "${last_status}" == "stopped" ]]; then
      error_code="provision_failed"
      break
    fi
    sleep 5
  done

  if [[ "${last_status}" == "running" ]]; then
    instance_json="$(curl -fsS "${ORCHESTRATOR_URL}/api/sessions/${sid}")"
    host_header="$(JSON_IN="${instance_json}" python3 - <<'PY'
import json, os

data = json.loads(os.environ["JSON_IN"])
instances = data.get("instances") or []
inst = instances[0] if instances else {}
url = str(inst.get("preview_url") or "")
host = url
if host.startswith("http://"):
    host = host[len("http://"):]
host = host.split("/", 1)[0]
print(host)
PY
)"
    http_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 \
      -H "Host: ${host_header}" "${ORCHESTRATOR_URL%/}")"
    if [[ "${http_code}" == "200" ]]; then
      outcome="pass"
    fi
  fi

  if [[ "${outcome}" == "pass" ]]; then
    printf '%s\n' "{\"repo\": \"${repo}\", \"branch\": \"${branch}\", \"tier\": \"${tier}\", \"stack\": \"${stack}\", \"outcome\": \"pass\", \"status\": \"${last_status}\", \"error\": null, \"error_code\": null, \"expected_port\": ${expected_port}, \"preview_url\": \"${preview_url}\"}" >> "${RESULTS_FILE}"
  else
    error_msg="$(JSON_IN="${instance_json:-${create_resp}}" python3 - <<'PY'
import json, os

raw = os.environ.get("JSON_INPUT") or "{}"
data = json.loads(raw)
instances = data.get("instances") or []
inst = instances[0] if instances else {}
print(inst.get("error") or data.get("error") or "unknown")
PY
)"
    printf '%s\n' "{\"repo\": \"${repo}\", \"branch\": \"${branch}\", \"tier\": \"${tier}\", \"stack\": \"${stack}\", \"outcome\": \"fail\", \"status\": \"${last_status}\", \"error\": \"${error_msg}\", \"error_code\": \"${error_code}\", \"expected_port\": ${expected_port}, \"preview_url\": \"${preview_url}\"}" >> "${RESULTS_FILE}"
  fi

  curl -fsS -X DELETE "${ORCHESTRATOR_URL}/api/sessions/${sid}" >/dev/null 2>&1 || true
}

while IFS=$'\t' read -r repo branch tier stack exp_port exp_timeout; do
  [[ -z "${repo}" ]] && continue
  process_entry "${repo}" "${branch}" "${tier}" "${stack}" "${exp_port}" "${exp_timeout}"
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
PY
