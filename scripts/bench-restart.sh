#!/usr/bin/env bash
# Benchmark restarting a running branch and waiting for preview readiness.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=bench-lib.sh
source "${SCRIPT_DIR}/bench-lib.sh"

samples_file="$(mktemp)"
trap 'rm -f "$samples_file"' EXIT
: >"$samples_file"

branches_json="$(jq -n --arg b "$BENCH_BRANCH" '[$b]')"
created="$(bench_create_session "$branches_json")"
session_id="$(jq -r '.session_id // empty' <<<"$created")"
if [[ -z "$session_id" ]]; then
  echo "bench-restart: session creation failed: ${created}" >&2
  exit 1
fi
ready="$(bench_wait_session "$session_id")"
branch_slug="$(jq -r '.instances[0].branch_slug // empty' <<<"$ready")"
if [[ -z "$branch_slug" ]]; then
  echo "bench-restart: session has no branch slug" >&2
  exit 1
fi
echo "bench-restart: session ${session_id} ready; restarting ${branch_slug}" >&2

for ((i = 1; i <= BENCH_SAMPLES; i++)); do
  echo "bench-restart: sample ${i}/${BENCH_SAMPLES}" >&2
  t0="$(bench_now_ms)"
  response="$(bench_api POST "/api/sessions/${session_id}/branches/${branch_slug}/restart" '{}')"
  t1="$(bench_now_ms)"
  wall_ms=$((t1 - t0))
  status="$(jq -r '.status // "unknown"' <<<"$response")"
  jq -n \
    --argjson wall_ms "$wall_ms" \
    --arg status "$status" \
    '{wall_ms: $wall_ms, status: $status}' >>"$samples_file"
done

summary="$(jq -s "$BENCH_STATS_JQ"' {restart_ms: (map(.wall_ms) | stats)}' "$samples_file")"
payload="$(bench_emit "restart" "$samples_file" "$summary" "$(jq -n --arg slug "$branch_slug" '{branch_slug: $slug}')")"
bench_delete_session "$session_id"
bench_write "restart" "$payload"
