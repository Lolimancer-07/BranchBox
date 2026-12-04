#!/usr/bin/env bash
# Benchmark control-plane API latency and WebSocket reconnect time.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=bench-lib.sh
source "${SCRIPT_DIR}/bench-lib.sh"

work_dir="$(mktemp -d)"
trap 'rm -rf "$work_dir"' EXIT
samples_file="${work_dir}/samples.jsonl"
: >"$samples_file"
for metric in health sessions logs diff_cached diff_uncached ws; do
  : >"${work_dir}/${metric}.ms"
done

timed_request() {
  local path="$1"
  local args=(-sS -o /dev/null -w "%{http_code} %{time_total}" "${BENCH_BASE_URL%/}${path}")
  if ((${#BENCH_AUTH[@]})); then
    args+=("${BENCH_AUTH[@]}")
  fi
  curl "${args[@]}"
}

record_metric() {
  local metric="$1"
  local path="$2"
  local result code seconds ms
  result="$(timed_request "$path")"
  read -r code seconds <<<"$result"
  if [[ "$code" -ge 400 ]]; then
    echo "bench-api: ${path} returned HTTP ${code}" >&2
    return 1
  fi
  ms="$(awk -v s="$seconds" 'BEGIN {printf "%.3f", s * 1000}')"
  printf '%s\n' "$ms" >>"${work_dir}/${metric}.ms"
  jq -n --arg metric "$metric" --argjson value_ms "$ms" '{metric: $metric, value_ms: $value_ms}' >>"$samples_file"
}

session_id="${BENCH_SESSION_ID:-}"
created_session=0
if [[ -z "$session_id" ]]; then
  branches_json="$(jq -n --arg b "$BENCH_BRANCH" '[$b]')"
  created="$(bench_create_session "$branches_json")"
  session_id="$(jq -r '.session_id // empty' <<<"$created")"
  if [[ -z "$session_id" ]]; then
    echo "bench-api: session creation failed: ${created}" >&2
    exit 1
  fi
  created_session=1
  bench_wait_session "$session_id" >/dev/null
fi

echo "bench-api: sampling ${BENCH_API_SAMPLES} requests per API metric (session ${session_id})" >&2

for ((i = 0; i < BENCH_API_SAMPLES; i++)); do
  record_metric health "/api/system/health"
  record_metric sessions "/api/sessions"
  record_metric logs "/api/sessions/${session_id}/logs?limit=200"
done

# First diff call for a fresh session is uncached; subsequent calls hit the Redis cache.
record_metric diff_uncached "/api/sessions/${session_id}/diff"
for ((i = 0; i < BENCH_API_SAMPLES; i++)); do
  record_metric diff_cached "/api/sessions/${session_id}/diff"
done

if [[ "${BENCH_SKIP_WS:-0}" != "1" ]]; then
  ws_output="${work_dir}/ws.json"
    bench_py="python3"
    if [[ -x "${SCRIPT_DIR}/../apps/orchestrator/.venv/bin/python" ]]; then
      bench_py="${SCRIPT_DIR}/../apps/orchestrator/.venv/bin/python"
    fi
  if "$bench_py" "${SCRIPT_DIR}/bench_ws.py" \
    --base-url "$BENCH_BASE_URL" \
    --session-id "$session_id" \
    --token "$BENCH_TOKEN" \
    --samples "$BENCH_API_SAMPLES" >"$ws_output" 2>"${work_dir}/ws.err"; then
    jq -r '.samples[] | .first_event_ms' "$ws_output" | while read -r value; do
      printf '%s\n' "$value" >>"${work_dir}/ws.ms"
      jq -n --arg metric "ws" --argjson value_ms "$value" '{metric: $metric, value_ms: $value_ms}' >>"$samples_file"
    done
  else
    echo "bench-api: WebSocket benchmark skipped ($(head -1 "${work_dir}/ws.err" 2>/dev/null))" >&2
  fi
fi

summary="$(jq -n \
  --argjson health "$(bench_summarize_numbers "${work_dir}/health.ms")" \
  --argjson sessions "$(bench_summarize_numbers "${work_dir}/sessions.ms")" \
  --argjson logs "$(bench_summarize_numbers "${work_dir}/logs.ms")" \
  --argjson diff_cached "$(bench_summarize_numbers "${work_dir}/diff_cached.ms")" \
  --argjson diff_uncached "$(bench_summarize_numbers "${work_dir}/diff_uncached.ms")" \
  --argjson ws "$(bench_summarize_numbers "${work_dir}/ws.ms")" \
  '{system_health_ms: $health, session_list_ms: $sessions, logs_ms: $logs, diff_cached_ms: $diff_cached, diff_uncached_ms: $diff_uncached, ws_reconnect_first_event_ms: $ws}')"

payload="$(bench_emit "api" "$samples_file" "$summary" "$(jq -n --arg sid "$session_id" --argjson samples "$BENCH_API_SAMPLES" '{session_id: $sid, requests_per_metric: $samples}')")"
if [[ "$created_session" == "1" ]]; then
  bench_delete_session "$session_id"
fi
bench_write "api" "$payload"
