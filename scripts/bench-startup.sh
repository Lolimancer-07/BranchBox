#!/usr/bin/env bash
# Benchmark cold/warm session startup for a fixture repository.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=bench-lib.sh
source "${SCRIPT_DIR}/bench-lib.sh"

samples_file="$(mktemp)"
trap 'rm -f "$samples_file"' EXIT
: >"$samples_file"

branches_json="$(jq -n --arg b "$BENCH_BRANCH" '[$b]')"

for ((i = 1; i <= BENCH_SAMPLES; i++)); do
  echo "bench-startup: sample ${i}/${BENCH_SAMPLES}" >&2
  t0="$(bench_now_ms)"
  created="$(bench_create_session "$branches_json")"
  session_id="$(jq -r '.session_id // empty' <<<"$created")"
  if [[ -z "$session_id" ]]; then
    echo "bench-startup: session creation failed: ${created}" >&2
    exit 1
  fi
  final="$(bench_wait_session "$session_id")"
  t1="$(bench_now_ms)"
  wall_ms=$((t1 - t0))
  timings="$(jq -c '.instances[0].timings // {}' <<<"$final")"
  status="$(jq -r '.status' <<<"$final")"
  jq -n \
    --argjson wall_ms "$wall_ms" \
    --arg session_id "$session_id" \
    --arg status "$status" \
    --argjson timings "$timings" \
    '{wall_ms: $wall_ms, session_id: $session_id, status: $status, timings: $timings}' >>"$samples_file"
  bench_delete_session "$session_id"
done

summary="$(bench_session_timings_summary "$samples_file")"
payload="$(bench_emit "startup" "$samples_file" "$summary")"
bench_write "startup" "$payload"
