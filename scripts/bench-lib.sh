#!/usr/bin/env bash
# Shared helpers for BranchBox performance benchmarks.
#
# All bench scripts require a running BranchBox control plane and an access
# token with the "sessions" scope. Configure with environment variables:
#
#   BENCH_BASE_URL      Control plane base URL (default: http://localhost:8000)
#   BENCH_TOKEN         Bearer token (default: AUTH_ACCESS_TOKEN)
#   BENCH_REPO_URL      Fixture repository (default: octocat/Hello-World)
#   BENCH_BRANCH        Primary branch (default: master)
#   BENCH_ADD_BRANCHES  Comma-separated branches to add (bench-branch-add)
#   BENCH_SAMPLES       Sessions/samples per scenario (default: 3)
#   BENCH_API_SAMPLES   Requests per API metric (default: 20)
#   BENCH_CACHE_STATE   cold | base-warm | deps-warm | image-cached
#   BENCH_OUT_DIR       Output directory (default: perf/results)
#   BENCH_KEEP_SESSIONS Keep sessions after a run (default: 0)
#
# The scripts write JSON under $BENCH_OUT_DIR and print the path on stdout.

set -euo pipefail

BENCH_BASE_URL="${BENCH_BASE_URL:-http://localhost:8000}"
BENCH_TOKEN="${BENCH_TOKEN:-${AUTH_ACCESS_TOKEN:-}}"
BENCH_REPO_URL="${BENCH_REPO_URL:-https://github.com/octocat/Hello-World}"
BENCH_BRANCH="${BENCH_BRANCH:-master}"
BENCH_ADD_BRANCHES="${BENCH_ADD_BRANCHES:-}"
BENCH_SAMPLES="${BENCH_SAMPLES:-3}"
BENCH_API_SAMPLES="${BENCH_API_SAMPLES:-20}"
BENCH_CACHE_STATE="${BENCH_CACHE_STATE:-unknown}"
BENCH_OUT_DIR="${BENCH_OUT_DIR:-perf/results}"
BENCH_RUN_ID="${BENCH_RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)}"
BENCH_POLL_INTERVAL="${BENCH_POLL_INTERVAL:-2}"
BENCH_TIMEOUT="${BENCH_TIMEOUT:-900}"
BENCH_KEEP_SESSIONS="${BENCH_KEEP_SESSIONS:-0}"

BENCH_AUTH=()
if [[ -n "$BENCH_TOKEN" ]]; then
  BENCH_AUTH=(-H "Authorization: Bearer ${BENCH_TOKEN}")
fi

BENCH_STATS_JQ='def stats: if length == 0 then {count: 0, min: null, max: null, p50: null, p95: null} else sort as $v | {count: length, min: $v[0], max: $v[-1], p50: $v[((length - 1) * 0.5 | floor)], p95: $v[((length - 1) * 0.95 | floor)]} end;'

bench_require() {
  local missing=0
  for tool in "$@"; do
    if ! command -v "$tool" >/dev/null 2>&1; then
      echo "bench: required tool '$tool' is not installed" >&2
      missing=1
    fi
  done
  [[ "$missing" -eq 0 ]] || exit 1
}

bench_require curl jq python3

bench_now_ms() {
  python3 -c 'import time; print(int(time.time() * 1000))'
}

bench_api() {
  local method="$1"
  local path="$2"
  local data="${3:-}"
  local args=(-sS -X "$method" "${BENCH_BASE_URL%/}${path}" -H "Accept: application/json")
  if ((${#BENCH_AUTH[@]})); then
    args+=("${BENCH_AUTH[@]}")
  fi
  if [[ -n "$data" ]]; then
    args+=(-H "Content-Type: application/json" --data "$data")
  fi
  curl "${args[@]}"
}

bench_api_status() {
  local method="$1"
  local path="$2"
  local data="${3:-}"
  local args=(-sS -o /dev/null -w "%{http_code}" -X "$method" "${BENCH_BASE_URL%/}${path}")
  if ((${#BENCH_AUTH[@]})); then
    args+=("${BENCH_AUTH[@]}")
  fi
  if [[ -n "$data" ]]; then
    args+=(-H "Content-Type: application/json" --data "$data")
  fi
  curl "${args[@]}"
}

bench_host_json() {
  local cpu_model mem_bytes disk_bytes docker_version buildkit_version
  cpu_model="$(awk -F': ' '/model name/ {print $2; exit}' /proc/cpuinfo 2>/dev/null || uname -m)"
  mem_bytes="$(awk '/MemTotal/ {print $2 * 1024}' /proc/meminfo 2>/dev/null || echo 0)"
  disk_bytes="$(df -B1 --output=size / 2>/dev/null | tail -1 | tr -d ' ' || echo 0)"
  docker_version="$(docker version --format '{{.Server.Version}}' 2>/dev/null || echo unknown)"
  buildkit_version="$(docker buildx version 2>/dev/null | head -1 || echo unknown)"
  jq -n \
    --arg hostname "$(hostname)" \
    --arg kernel "$(uname -sr)" \
    --arg arch "$(uname -m)" \
    --arg cpu_model "$cpu_model" \
    --argjson cpu_count "$(nproc 2>/dev/null || echo 0)" \
    --argjson mem_bytes "${mem_bytes:-0}" \
    --argjson disk_bytes "${disk_bytes:-0}" \
    --arg docker "$docker_version" \
    --arg buildkit "$buildkit_version" \
    --arg sandbox_runtime "${SANDBOX_RUNTIME:-unknown}" \
    '{hostname: $hostname, kernel: $kernel, arch: $arch, cpu_model: $cpu_model, cpu_count: $cpu_count, mem_bytes: $mem_bytes, disk_bytes: $disk_bytes, docker: $docker, buildkit: $buildkit, sandbox_runtime: $sandbox_runtime}'
}

bench_env_json() {
  jq -n \
    --arg base_url "$BENCH_BASE_URL" \
    --arg build_worker "${BENCH_BUILD_WORKER_WARM:-unknown}" \
    --arg registry "${BENCH_REGISTRY_WARM:-unknown}" \
    --arg tap "${BENCH_TAP_WARM:-unknown}" \
    --arg overrides "${BENCH_OVERRIDES_ENABLED:-unknown}" \
    '{base_url: $base_url, build_worker_warm: $build_worker, registry_warm: $registry, tap_warm: $tap, overrides_enabled: $overrides}'
}

bench_emit() {
  local scenario="$1"
  local samples_file="$2"
  local summary_json="$3"
  local extra_json="${4:-{\}}"
  jq -n \
    --arg scenario "$scenario" \
    --arg run_id "$BENCH_RUN_ID" \
    --arg generated_at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    --arg cache_state "$BENCH_CACHE_STATE" \
    --arg repo_url "$BENCH_REPO_URL" \
    --arg branch "$BENCH_BRANCH" \
    --slurpfile samples "$samples_file" \
    --argjson summary "$summary_json" \
    --argjson host "$(bench_host_json)" \
    --argjson environment "$(bench_env_json)" \
    --argjson extra "$extra_json" \
    '{scenario: $scenario, run_id: $run_id, generated_at: $generated_at, host: $host, environment: $environment, cache_state: $cache_state, repo: {url: $repo_url, branch: $branch}, samples: $samples[0], summary: $summary, extra: $extra}'
}

bench_write() {
  local scenario="$1"
  local payload="$2"
  mkdir -p "$BENCH_OUT_DIR"
  local path="${BENCH_OUT_DIR}/${BENCH_RUN_ID}-${scenario}.json"
  printf '%s\n' "$payload" >"$path"
  printf '%s\n' "$path"
}

bench_create_session() {
  local branches_json="$1"
  local body
  body="$(jq -n --arg repo "$BENCH_REPO_URL" --argjson branches "$branches_json" '{repo_url: $repo, branches: $branches}')"
  bench_api POST "/api/sessions" "$body"
}

bench_delete_session() {
  local session_id="$1"
  [[ "$BENCH_KEEP_SESSIONS" == "1" ]] && return 0
  bench_api DELETE "/api/sessions/${session_id}" >/dev/null 2>&1 || true
}

bench_wait_session() {
  local session_id="$1"
  local deadline body status
  deadline=$(( $(date +%s) + BENCH_TIMEOUT ))
  while (( $(date +%s) < deadline )); do
    body="$(bench_api GET "/api/sessions/${session_id}")"
    status="$(jq -r '.status // "unknown"' <<<"$body")"
    case "$status" in
      running|partial|failed|stopped) printf '%s\n' "$body"; return 0 ;;
    esac
    sleep "$BENCH_POLL_INTERVAL"
  done
  echo "bench: timed out waiting for session ${session_id}" >&2
  return 1
}

bench_wait_instance() {
  local session_id="$1"
  local branch_name="$2"
  local deadline body status
  deadline=$(( $(date +%s) + BENCH_TIMEOUT ))
  while (( $(date +%s) < deadline )); do
    body="$(bench_api GET "/api/sessions/${session_id}")"
    status="$(jq -r --arg b "$branch_name" '.instances[] | select(.branch_name == $b) | .status' <<<"$body" | head -1)"
    case "$status" in
      running|failed) printf '%s\n' "$body"; return 0 ;;
    esac
    sleep "$BENCH_POLL_INTERVAL"
  done
  echo "bench: timed out waiting for branch ${branch_name}" >&2
  return 1
}

bench_instance_timings() {
  local session_json="$1"
  local branch_name="$2"
  jq -c --arg b "$branch_name" '.instances[] | select(.branch_name == $b) | (.timings // {})' <<<"$session_json" | head -1
}

bench_session_timings_summary() {
  local samples_file="$1"
  jq -s "$BENCH_STATS_JQ"'
    {
      wall_ms: (map(.wall_ms) | stats),
      time_to_running_ms: (map(.timings.time_to_running_ms // empty) | stats),
      clone_ms: (map(.timings.clone_ms // empty) | stats),
      detect_ms: (map(.timings.detect_ms // empty) | stats),
      build_queue_ms: (map(.timings.build_queue_ms // empty) | stats),
      build_ms: (map(.timings.build_ms // empty) | stats),
      image_load_ms: (map(.timings.image_load_ms // empty) | stats),
      container_start_ms: (map(.timings.container_start_ms // empty) | stats),
      health_probe_ms: (map(.timings.health_probe_ms // empty) | stats)
    }' "$samples_file"
}

bench_summarize_numbers() {
  local file="$1"
  jq -s "$BENCH_STATS_JQ"' map(select(. != null)) | stats' "$file"
}
