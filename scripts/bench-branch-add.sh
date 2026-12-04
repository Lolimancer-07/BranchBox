#!/usr/bin/env bash
# Benchmark adding branches to an existing session (compare branch flow).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=bench-lib.sh
source "${SCRIPT_DIR}/bench-lib.sh"

if [[ -z "${BENCH_ADD_BRANCHES}" ]]; then
  echo "bench-branch-add: set BENCH_ADD_BRANCHES to a comma-separated list of existing branches." >&2
  exit 2
fi

IFS=',' read -r -a add_branches <<<"$BENCH_ADD_BRANCHES"

samples_file="$(mktemp)"
trap 'rm -f "$samples_file"' EXIT
: >"$samples_file"

primary_json="$(jq -n --arg b "$BENCH_BRANCH" '[$b]')"
created="$(bench_create_session "$primary_json")"
session_id="$(jq -r '.session_id // empty' <<<"$created")"
if [[ -z "$session_id" ]]; then
  echo "bench-branch-add: session creation failed: ${created}" >&2
  exit 1
fi
bench_wait_session "$session_id" >/dev/null
echo "bench-branch-add: session ${session_id} ready; adding ${#add_branches[@]} branch(es)" >&2

for branch in "${add_branches[@]}"; do
  branch="$(printf '%s' "$branch" | xargs)"
  [[ -z "$branch" ]] && continue
  echo "bench-branch-add: adding ${branch}" >&2
  t0="$(bench_now_ms)"
  body="$(jq -n --arg b "$branch" '{branch: $b}')"
  bench_api POST "/api/sessions/${session_id}/compare" "$body" >/dev/null
  final="$(bench_wait_instance "$session_id" "$branch")"
  t1="$(bench_now_ms)"
  wall_ms=$((t1 - t0))
  timings="$(bench_instance_timings "$final" "$branch")"
  status="$(jq -r --arg b "$branch" '.instances[] | select(.branch_name == $b) | .status' <<<"$final" | head -1)"
  jq -n \
    --argjson wall_ms "$wall_ms" \
    --arg branch "$branch" \
    --arg status "$status" \
    --argjson timings "${timings:-{}}" \
    '{wall_ms: $wall_ms, branch: $branch, status: $status, timings: $timings}' >>"$samples_file"
done

summary="$(jq -s "$BENCH_STATS_JQ"'
  {
    branch_add_ms: (map(.wall_ms) | stats),
    time_to_running_ms: (map(.timings.time_to_running_ms // empty) | stats),
    clone_ms: (map(.timings.clone_ms // empty) | stats),
    detect_ms: (map(.timings.detect_ms // empty) | stats),
    build_queue_ms: (map(.timings.build_queue_ms // empty) | stats),
    build_ms: (map(.timings.build_ms // empty) | stats),
    container_start_ms: (map(.timings.container_start_ms // empty) | stats),
    health_probe_ms: (map(.timings.health_probe_ms // empty) | stats)
  }' "$samples_file")"
payload="$(bench_emit "branch_add" "$samples_file" "$summary" "$(jq -n --arg branches "$BENCH_ADD_BRANCHES" '{added_branches: ($branches | split(","))}')")"
bench_delete_session "$session_id"
bench_write "branch_add" "$payload"
