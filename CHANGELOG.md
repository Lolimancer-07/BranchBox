# Changelog

All notable changes to BranchBox will be documented in this file.

## [Unreleased]

### Security
- Added HMAC-signed cookie/Bearer authentication, CSRF protection, and per-session ownership across all REST, snapshot, stream, and terminal WebSocket endpoints.
- Upgraded session and snapshot IDs to 128-bit cryptographic identifiers and removed public session enumeration and raw internal Docker identifiers from API responses.
- Replaced `*` CORS and missing Host/WS origin validation with explicit origin allowlists and `TrustedHostMiddleware`.
- Removed `/var/run/docker.sock` from the network-facing `orchestrator`; introduced `docker-proxy` policy proxy and non-root container execution.
- Isolated repository builds into `build-worker` + rootless `buildkitd` on an `internal=true` network with an allowlisted `build-egress-proxy`, BuildKit secret support, and `.env` exclusion from build contexts.
- Added Redis ACL authentication (`orchestrator` vs narrow `tap` permissions), network segmentation (`branchbox-tap-edge` + `branchbox-tap-redis`), and `runsc` non-root execution for `tap-sidecar`.
- Enforced private-by-default snapshots with payload/header redaction, retention/quota limits, and SQLite locking/busy timeout.
- Isolated branch preview iframes with restrictive `sandbox` attributes, `PREVIEW_DOMAIN` support, and unified CSP `frame-ancestors`.

### Changed
- Atomic Lua rate limiting, trusted-proxy CIDR IP validation, O(1) active instance tracking, and capacity accounting on compare/restart/relaunch.
- Strict `.branchbox.yml` schema (`extra="forbid"`), atomic branch restarts with structured errors, symlink-safe diff reading, and post-start liveness detection across all stacks.
- Modularized orchestrator (`stream_service`, `terminal_service`), detector (`detectors/`), and frontend session workspace.
- Added automated test suites (`pytest` + `vitest`), `ruff` + `mypy` + `eslint` checks, `Makefile`, and GitHub Actions CI.

### Added (Plan 2 — speed, compatibility, hardening)
- Build speed workstream (S0–S7): stage timers + `MetricsRegistry` JSON stage events, priority build scheduler with single-flight dedupe and image-refcounted cache keys, bare mirror clone cache, registry-backed build cache plumbing, retry priority routing, and frontend bundle budget enforcement.
- Performance harness: `scripts/bench-*.sh`, `scripts/bench_*.py`, `scripts/bench_frontend_browser.mjs`, `scripts/check-perf-budget.py`, `perf/budgets.json`, `perf/baseline/`, and frontend perf marks (`apps/web/src/lib/perf.ts`).
- Compatibility workstream (C0–C8): expanded backing-service detection (Postgres/MySQL/Redis/Mongo/MySQL), ephemeral isolated sidecars with capacity limits and statuses, bounded migrations, safe-subset Compose translation, expanded language/version capability detection, backend diagnostics/retry taxonomy, and build-egress ecosystem allowlisting.
- Ops surfaces: `/api/system/metrics`, `/api/repos/inspect`, `POST /api/sessions/{id}/retry`, session overrides, feature flags (build dedupe, registry cache, warm pool, private repos, perf enforcement), and adaptive build concurrency.

### Planned
- S8–relevant follow-ups: end-to-end prewarm verification against runtime + BuildKit image stores.
- S9: warm-pool demo policy and admission reservation rollout.
- S10: nightly perf regression runs and load-test gates beyond the initial bundle budget.
- C9: nightly compatibility corpus expansion beyond the initial manifest.

