#!/usr/bin/env bash
# Measure the initial workspace JS bundle and, when Playwright is available,
# browser timings (LCP, preview iframe load).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=bench-lib.sh
source "${SCRIPT_DIR}/bench-lib.sh"

work_dir="$(mktemp -d)"
trap 'rm -rf "$work_dir"' EXIT
samples_file="${work_dir}/samples.jsonl"
: >"$samples_file"

if [[ "${BENCH_FRONTEND_BUILD:-0}" == "1" ]]; then
  echo "bench-frontend: building web app" >&2
  npm --prefix apps/web run build >/dev/null
fi

bundle_json="$(python3 "${SCRIPT_DIR}/bench_bundle.py" --next-dir apps/web/.next --route "${BENCH_ROUTE:-/session/[id]/page}")"
if jq -e '.error' >/dev/null 2>&1 <<<"$bundle_json"; then
  echo "bench-frontend: ${bundle_json}" >&2
  exit 1
fi
bundle_kb="$(jq -r '.gzip_kb' <<<"$bundle_json")"
jq -n --argjson value "$bundle_kb" '{metric: "initial_js_gzip_kb", value: $value}' >>"$samples_file"

browser_json='{"status": "skipped", "reason": "playwright not installed"}'
if node -e "require.resolve('playwright', { paths: ['apps/web'] })" >/dev/null 2>&1; then
  if [[ -n "${BENCH_FRONTEND_URL:-}" ]]; then
    if node "${SCRIPT_DIR}/bench_frontend_browser.mjs" \
      --url "$BENCH_FRONTEND_URL" \
      --output "${work_dir}/browser.json"; then
      browser_json="$(cat "${work_dir}/browser.json")"
      jq -r '.lcp_ms // empty' <<<"$browser_json" | while read -r value; do
        jq -n --argjson value "$value" '{metric: "lcp_ms", value: $value}' >>"$samples_file"
      done
      jq -r '.iframe_load_ms // empty' <<<"$browser_json" | while read -r value; do
        jq -n --argjson value "$value" '{metric: "preview_iframe_load_ms", value: $value}' >>"$samples_file"
      done
    else
      browser_json='{"status": "failed"}'
    fi
  else
    browser_json='{"status": "skipped", "reason": "BENCH_FRONTEND_URL not set"}'
  fi
fi

budget_kb="${BENCH_INITIAL_JS_BUDGET_KB:-300}"
summary="$(jq -n \
  --argjson bundle "$bundle_json" \
  --argjson budget_kb "$budget_kb" \
  --argjson browser "$browser_json" \
  '{initial_js_gzip_kb: {value: $bundle.gzip_kb, budget_kb: $budget_kb, within_budget: ($bundle.gzip_kb <= $budget_kb)}, browser: $browser}')"
payload="$(bench_emit "frontend" "$samples_file" "$summary")"
path="$(bench_write "frontend" "$payload")"
printf '%s\n' "$path"

if [[ "${BENCH_ENFORCE_BUDGET:-0}" == "1" ]]; then
  if ! jq -e --argjson budget "$budget_kb" '.summary.initial_js_gzip_kb.value <= $budget' <<<"$payload" >/dev/null; then
    echo "bench-frontend: initial JS ${bundle_kb} KB exceeds budget ${budget_kb} KB" >&2
    exit 1
  fi
fi
