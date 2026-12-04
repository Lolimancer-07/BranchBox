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
