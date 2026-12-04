# BranchBox Compatibility & Support Matrix

This document is the source of truth for which repository shapes BranchBox can
run, what the tiers mean, and how to reproduce the compatibility and performance
evidence. It implements the plan2 (plan2.md) support-tier goals.

## Support Tiers

| Tier | Meaning | Corpus expectation |
| :--- | :--- | :--- |
| **A** | First-class, tested, supported. | Must build, start, and serve a preview in the sandbox; corpus entry must pass. |
| **B** | Broad compatibility target. | Expected to pass; plan2 requires Tier B pass rate >= 70% of the corpus. |
| **C** | Explicit rejection / override. | Should be rejected with a useful explanation, or run only via explicit user override (`.branchbox.yml` / session overrides). |

## Current Tier Assignments

Tier assignments live in [`compat/corpus.yml`](./compat/corpus.yml) and are
reviewed like code (owner, pinned branch policy, reason).

- **Tier A**: Express (Node), Next.js, FastAPI, Flask, Django, Streamlit, Gradio,
  Echo (Go), Meilisearch (Rust), Docusaurus (static HTML).
- **Tier B**: n8n (Compose + Postgres/Redis), Sinatra (Ruby), WordPress (PHP),
  Spring Boot (Java), ASP.NET Core (.NET), Phoenix (Elixir), Bun, Deno.
- **Tier C**: Electron (desktop GUI) — expected rejection/override.

## How Tiering Works

1. **Detection** (`apps/orchestrator/app/services/detector.py`) classifies the
   stack into a `DetectedStack` (`nixpacks`, `polyglot_supervisor`,
   `native_dockerfile`, `static_html`, `recipe`).
2. **Compatibility inspection** (`apps/orchestrator/app/services/compat_inspector.py`)
   produces a `CompatibilityReport` with tier (`A`/`B`/`C`), confidence, monorepo
   candidates, env/compose checks, and override suggestions.
3. **Feature flags** (`ENABLE_EPHEMERAL_SERVICES`, `MAX_SIDECARS_PER_BRANCH`,
   `MAX_SIDECARS_TOTAL`, `BACKING_DATA_SIZE`, `MIGRATION_TIMEOUT_SECONDS`,
   `MIGRATION_RETRIES`) gate risky behavior behind explicit configuration.
4. **Overrides** — session-scoped overrides (`overrides.services`,
   `overrides.dockerfile_path`, `overrides.backing_services`, …) and
   `.branchbox.yml` v2 keep control-plane decisions explicit.

## Known Limitations

- Loopback-only binds (`127.0.0.1`) inside user containers are handled
  automatically by the in-container loopback relay when
  `loopback_forwarder` is enabled (disable per session via overrides or
  `.branchbox.yml` if undesired).
- GPU / hardware passthrough is not supported.
- Windows hosts are not supported (Linux + gVisor required).
- Host-path volume binds, `network_mode: host`, privileged mode, and
  app-to-app `depends_on` mark Compose services unsupported (safe-subset
  translation only).
- External credentials (`.env*` placeholders) are never written into build
  contexts; only validated session overrides may inject runtime env.

## Running the Compatibility Corpus

```bash
# Requires a running control plane + Docker daemon.
scripts/run-compat-corpus.sh

# Bound a single run / label the report.
RUN_LABEL=2026-12-04T120000Z scripts/run-compat-corpus.sh
COMPAT_RESULTS_DIR=/tmp/opencode/compat-results scripts/run-compat-corpus.sh

# Machine-readable report written to $COMPAT_RESULTS_DIR/compat-<label>.json
```

The runner reads `compat/corpus.yml`, provisions a sandbox session per entry,
waits for `running`, probes the preview through Traefik, and records
`outcome` (`pass`/`fail`), `status`, error details, and tier.

## Running the Performance Benchmarks

```bash
export BENCH_BASE_URL=http://localhost:8000
export BENCH_TOKEN="$AUTH_ACCESS_TOKEN"
scripts/bench-matrix.sh          # cold / base-warm / image-cached states
python3 scripts/check-perf-budget.py perf/baseline/*-matrix.json --enforce
```

Budgets live in `perf/budgets.json`; baselines in `perf/baseline/`.

## Updating the Matrix

The public compatibility matrix is generated from corpus + benchmark data; it
is not handwritten. CI (`.github/workflows/ci.yml`) runs lint, typecheck, tests,
security audit, and the frontend bundle budget. Nightly corpus runs record
regressions via the generated report under `perf/results/`.
