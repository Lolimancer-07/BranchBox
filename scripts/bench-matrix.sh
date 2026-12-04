#!/usr/bin/env bash
# Run the benchmark suite and combine results into one matrix JSON file.
#
# Examples:
#   BENCH_CACHE_STATE=cold scripts/bench-matrix.sh
#   BENCH_CACHE_STATE=image-cached BENCH_WRITE_BASELINE=1 scripts/bench-matrix.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=bench-lib.sh
source "${SCRIPT_DIR}/bench-lib.sh"

scenarios="${BENCH_SCENARIOS:-startup branch_add restart api frontend}"
result_files=()

for scenario in $scenarios; do
  case "$scenario" in
    startup) script="bench-startup.sh" ;;
    branch_add)
      if [[ -z "$BENCH_ADD_BRANCHES" ]]; then
        echo "bench-matrix: skipping branch_add (BENCH_ADD_BRANCHES is empty)" >&2
        continue
      fi
      script="bench-branch-add.sh"
      ;;
    restart) script="bench-restart.sh" ;;
    api) script="bench-api.sh" ;;
    frontend) script="bench-frontend.sh" ;;
    *)
      echo "bench-matrix: unknown scenario '${scenario}'" >&2
      exit 2
      ;;
  esac
  echo "bench-matrix: running ${scenario}" >&2
  path="$("${SCRIPT_DIR}/${script}")"
  result_files+=("$path")
done

if ((${#result_files[@]} == 0)); then
  echo "bench-matrix: no scenarios ran" >&2
  exit 1
fi

mkdir -p "$BENCH_OUT_DIR"
matrix_path="${BENCH_OUT_DIR}/${BENCH_RUN_ID}-matrix.json"
jq -s '
  {
    run_id: .[0].run_id,
    generated_at: .[0].generated_at,
    host: .[0].host,
    environment: .[0].environment,
    cache_state: .[0].cache_state,
    repo: .[0].repo,
    scenarios: (map({key: .scenario, value: .}) | from_entries)
  }
' "${result_files[@]}" >"$matrix_path"

if [[ "${BENCH_WRITE_BASELINE:-0}" == "1" ]]; then
  mkdir -p perf/baseline
  baseline_path="perf/baseline/${BENCH_RUN_ID}-matrix.json"
  cp "$matrix_path" "$baseline_path"
  echo "bench-matrix: baseline written to ${baseline_path}" >&2
fi

printf '%s\n' "$matrix_path"
