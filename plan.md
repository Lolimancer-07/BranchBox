# BranchBox Remediation Plan

**Repository:** `/home/rishi/BranchBox`  
**Baseline commit:** `9d83accf`  
**Plan date:** 2026-12-04  
**Status:** Proposed — implementation not started

---

## 1. Objective

Turn BranchBox from a strong prototype into a deployment that is safe to expose beyond localhost by closing the control-plane, build-time, and trust-boundary gaps identified in the review, then address correctness, reliability, testing, and documentation drift.

This plan is ordered by risk:

1. Prevent unauthorized control of sessions and the host.
2. Establish a real isolation boundary for builds and the tap.
3. Fix correctness and data-protection defects.
4. Improve reliability, observability, and scale behavior.
5. Add tests, CI, maintainability work, and accurate documentation.

---

## 2. Success Criteria

The plan is complete when all of the following are true:

- [ ] Every REST, WebSocket, and terminal route requires authentication and enforces session ownership.
- [ ] No unauthenticated caller can list, read, modify, delete, snapshot, replay against, or open a shell in a session.
- [ ] The network-facing orchestrator no longer has unrestricted read-write host Docker socket access.
- [ ] Untrusted repository build steps cannot reach the host kernel, control-plane network, Redis, or arbitrary internet destinations.
- [ ] Redis requires authentication and the tap has only the narrow permissions it needs.
- [ ] Branch previews are sandboxed and isolated from the parent application's registrable domain.
- [ ] Rate limiting and active-capacity limits cannot be bypassed with headers, races, or comparison-branch creation.
- [ ] A failed restart, build, or runtime process is reflected accurately in session state rather than remaining `running`/`starting`.
- [ ] Captured runtime data is not exposed through permanent public snapshots by default.
- [ ] A critical-path test suite and CI pipeline run on every change.
- [ ] README claims match the implementation; the license and API reference are correct.

---

## 3. Scope and Non-Goals

### In scope

- Authentication and authorization for REST, WebSocket, terminal, snapshot, and replay paths.
- Network and container trust boundaries for orchestrator, Redis, tap, and build workloads.
- Input validation, rate limiting, capacity accounting, and error handling.
- Session/instance lifecycle correctness and liveness.
- Snapshot access control, redaction, retention, and SQLite robustness.
- Frontend preview sandboxing and WebSocket configuration.
- Test infrastructure, CI, linting, typing, and documentation accuracy.

### Explicit non-goals for this plan

- Implementing the advertised PostgreSQL/Redis/MongoDB backing-service sidecars. The immediate task is to stop documenting them as implemented; implementation can be a separate epic.
- Redesigning the product UI or adding new user-facing features.
- Multi-tenant billing, quotas, or organization management.
- Supporting multiple BranchBox deployments on one Docker host.

---

## 4. Priority Definitions

| Priority | Meaning | Deployment gate |
| :--- | :--- | :--- |
| **P0** | Host/control-plane compromise or unauthenticated data/shell access | Must be fixed before exposure to LAN or internet |
| **P1** | High-impact correctness, isolation, or data-protection defect | Must be fixed before public beta |
| **P2** | Reliability, performance, testing, and operational hardening | Should be fixed before production traffic |
| **P3** | Maintainability, UX, and documentation polish | Continuous improvement |

---

## 5. Workstream Overview

| Workstream | Priority | Outcome | Depends on |
| :--- | :--- | :--- | :--- |
| A. Access control and edge hardening | P0 | Only authorized users can operate sessions | — |
| B. Host and build isolation | P0 | Compromise of a branch/build does not become host root | A (partially) |
| C. Redis, tap, and snapshot trust boundaries | P0 | Control-plane data and captured payloads are protected | A, B |
| D. Correctness and lifecycle | P1 | Restarts, rate limits, paths, and config behave predictably | A |
| E. Reliability and observability | P2 | Failures are visible and recoverable | D |
| F. Tests, CI, and maintainability | P2 | Regressions are caught automatically | A–E |
| G. Documentation and release hygiene | P3 | Docs match reality; legal/API metadata is correct | — |

---

## 6. Detailed Tasks

### Phase 0 — Baseline and Guardrails

These tasks should start immediately and run in parallel with Phase 1.

#### P0-00: Establish a working baseline

- [ ] Create a short-lived integration branch for remediation work.
- [ ] Record current Docker, Compose, Python, Node, and gVisor versions.
- [ ] Add a `Makefile` or task runner with `test`, `lint`, `typecheck`, `build`, and `smoke` targets.
- [ ] Add a “known limitations” section to the README before behavior changes begin.

**Acceptance:** a new contributor can run the same verification commands locally and in CI.

---

### Phase 1 — Access Control and Edge Hardening (P0)

#### P0-01: Add authentication and session ownership

**Files:** `apps/orchestrator/app/main.py`, `apps/orchestrator/app/schemas.py`, new auth module, web API/WS clients.

- [ ] Choose an auth model:
  - Recommended for public beta: OIDC/session cookie for the web app, plus signed per-session capability tokens for API/WS/terminal access.
  - Minimum viable: signed HttpOnly session cookie and session ownership records.
- [ ] Add an auth dependency/middleware applied to all `/api/*` routes except `/health` and `/api/system/health` (or protect health as appropriate).
- [ ] Add an ownership check helper used by every session/snapshot route.
- [ ] Return `401` for missing/invalid credentials and `403`/`404` for resources the caller does not own.
- [ ] Protect terminal WebSockets with the same ownership model and a separate `terminal` permission.
- [ ] Protect FastAPI `/docs` and `/openapi.json` or disable them in production.
- [ ] Add logout/session-expiry behavior and secure cookie attributes (`HttpOnly`, `Secure`, `SameSite=Lax/Strict`).

**Acceptance tests:**

- [ ] Unauthenticated requests to every route return `401`.
- [ ] User A cannot read, mutate, delete, snapshot, replay against, or open a terminal in User B’s session.
- [ ] WebSocket handshake without credentials is rejected before `accept()`.
- [ ] Session IDs are 128-bit and do not appear in logs.
- [ ] Cross-site requests cannot read authenticated responses.

#### P0-02: Replace short IDs and remove public enumeration

**Files:** `apps/orchestrator/app/services/session_orchestrator.py`, `apps/orchestrator/app/services/snapshot_service.py`, `apps/orchestrator/app/main.py`.

- [ ] Change session IDs from `secrets.token_hex(4)` to at least `secrets.token_urlsafe(16)` or UUID4.
- [ ] Change snapshot IDs from `secrets.token_hex(5)` to at least `secrets.token_urlsafe(16)`.
- [ ] Make `GET /api/sessions` return only the caller’s sessions, or remove it from public API and expose an admin-only listing.
- [ ] Avoid exposing internal container IDs, network names, or host paths in public responses unless required.

**Acceptance:** no public endpoint can enumerate another user’s sessions or snapshots by guessing IDs.

#### P0-03: Lock down CORS, Host, and WebSocket origins

**Files:** `apps/orchestrator/app/main.py`, new middleware settings, `apps/web/src/lib/ws-client.ts`.

- [ ] Replace `allow_origins=["*"]` with an explicit allowlist derived from `PUBLIC_ORIGIN`/`BRANCHBOX_DOMAIN`.
- [ ] Add `TrustedHostMiddleware` with the production and local hostnames.
- [ ] Validate `Origin` before accepting every WebSocket; reject mismatches with a close code.
- [ ] Add CSRF protection if cookie-based auth is used.
- [ ] Verify the Next.js proxy forwards only required headers and never trusts browser-supplied `X-Real-IP`/`X-Forwarded-For`.

**Acceptance tests:**

- [ ] `Origin: https://evil.example` cannot open the stream or terminal WebSocket.
- [ ] `Host: evil.example` is rejected by the API.
- [ ] Allowed production and localhost origins still work.
- [ ] The web proxy does not forward spoofable client-IP headers.

#### P0-04: Remove host-root Docker access from the network-facing process

**Files:** `docker-compose.yml`, `docker-compose.prod.yml`, `apps/orchestrator/Dockerfile`, deployment scripts.

- [ ] Decide on the target architecture:
  - Preferred: orchestrator in a dedicated VM/host, with a restricted Docker API proxy or rootless engine.
  - Alternative: Unix-socket proxy exposing only the endpoints the orchestrator needs.
- [ ] Remove the raw `/var/run/docker.sock` mount from the internet-facing orchestrator.
- [ ] Run the orchestrator as a non-root user where possible.
- [ ] Split build and runtime responsibilities if they need different Docker permissions.
- [ ] Document the security boundary and deployment assumptions.

**Acceptance tests:**

- [ ] A shell inside the orchestrator cannot create a privileged container or mount the host root.
- [ ] Orchestrator can still create/start/stop/inspect the containers it owns.
- [ ] Compose smoke tests pass with the new socket arrangement.

#### P0-05: Isolate build execution from the host and control-plane network

**Files:** `apps/orchestrator/app/services/builder.py`, `docker-compose*.yml`, new build worker config, docs.

- [ ] Move native Dockerfile and Nixpacks builds to a dedicated build worker/VM.
- [ ] Run the build daemon rootless and, where possible, inside gVisor or a disposable VM.
- [ ] Disable general build egress; allow only required package registries through an allowlisted proxy.
- [ ] Ensure the build worker cannot reach Redis, the orchestrator API, the tap, or branch networks.
- [ ] Use BuildKit secrets for any build-time credentials; never pass secrets as build args.
- [ ] Add a malicious-Dockerfile integration test that attempts host/network access and assert containment.

**Acceptance tests:**

- [ ] A Dockerfile that runs `curl` to an unapproved host fails or is blocked.
- [ ] A Dockerfile cannot read `.env` secrets from the build context.
- [ ] A build cannot connect to `redis:6379` or `orchestrator:8000`.
- [ ] Build success/failure behavior and logs remain available to the UI.

#### P0-06: Harden Redis and the tap trust boundary

**Files:** `docker-compose.yml`, `docker-compose.prod.yml`, `apps/orchestrator/app/services/sandbox_manager.py`, `apps/tap-sidecar/*`, config.

- [ ] Enable Redis authentication (`requirepass`/ACL) in both Compose files.
- [ ] Create separate Redis users/ACLs for orchestrator and tap; grant the tap only required keys/commands.
- [ ] Remove `REDIS_URL` from the tap if a proxied API or Unix socket can replace it.
- [ ] Run the tap under `runsc`, as a non-root user, with the existing read-only rootfs/cap drop limits.
- [ ] Re-evaluate dual-homing: use a narrow broker/channel instead of attaching the tap to `branchbox-net` if practical.
- [ ] Add network policies so branch containers cannot reach control-plane services.

**Acceptance tests:**

- [ ] Unauthenticated `redis-cli` fails.
- [ ] Tap cannot read or write arbitrary session/rate-limit keys.
- [ ] Tap reports `runtime=runsc`, `gvisor_enforced=true`, and non-root in its security posture.
- [ ] A compromised tap cannot reach the orchestrator API or Docker socket.

#### P0-07: Protect snapshots and captured runtime data

**Files:** `apps/orchestrator/app/main.py`, `apps/orchestrator/app/services/snapshot_service.py`, `apps/web/src/components/ShareSnapshotButton.tsx`, `apps/web/src/app/s/[snapshotId]/page.tsx`.

- [ ] Require authentication and session ownership to create a snapshot.
- [ ] Make snapshot creation opt-in with a clear warning that captured HTTP bodies may contain secrets/PII.
- [ ] Redact `Authorization`, cookies, tokens, passwords, and configured volatile/sensitive keys before storage.
- [ ] Add snapshot expiry and an owner-only delete endpoint.
- [ ] Add a storage quota and retention policy.
- [ ] Treat `/s/<id>` as an unlisted capability URL only if that is an explicit product decision; otherwise require auth.
- [ ] Add a test that a snapshot cannot be created or read by another user.

**Acceptance:** no unauthenticated snapshot creation/read; sensitive values are absent from stored/displayed payloads.

#### P0-08: Sandbox preview iframes and isolate their origin

**Files:** `apps/web/src/components/BranchPreviewPane.tsx`, `apps/web/src/components/PreviewPane.tsx`, `apps/orchestrator/app/services/sandbox_manager.py`, `apps/tap-sidecar/tap_proxy.py`, Traefik config.

- [ ] Add a restrictive `sandbox` attribute to every preview iframe.
- [ ] Remove unnecessary `allow-top-navigation`, popup, and download permissions.
- [ ] Use a separate registrable domain for previews (or a dedicated preview origin) so branch pages cannot set parent-domain cookies.
- [ ] Keep `frame-ancestors` limited to the main app origin and dev origins.
- [ ] Add `Permissions-Policy` restrictions and a clickjacking regression test.
- [ ] Ensure auth cookies are `__Host-`-prefixed and not shared with preview subdomains.

**Acceptance tests:**

- [ ] A preview page cannot navigate or pop up the parent workspace.
- [ ] A preview page cannot set/read a main-app auth cookie.
- [ ] The workspace preview still works for normal apps.
- [ ] CSP headers include the apex and wildcard production origins exactly once.

---

### Phase 2 — Correctness and Data Protection (P1)

#### P1-01: Make rate limiting and capacity accounting correct

**Files:** `apps/orchestrator/app/services/rate_limiter.py`, `apps/orchestrator/app/main.py`, `apps/orchestrator/app/services/session_orchestrator.py`.

- [ ] Trust only the peer socket or proxy headers from configured trusted CIDRs.
- [ ] Stop forwarding browser-supplied `X-Real-IP`/`X-Forwarded-For` from the web proxy.
- [ ] Replace `zcard` + `zadd` with one atomic Lua script.
- [ ] Maintain an active-instance set/counter instead of scanning all session keys on every request.
- [ ] Count branch containers, not sessions, against `MAX_ACTIVE_SESSIONS`.
- [ ] Apply rate/capacity checks to comparison branches, restarts, and snapshot relaunches.
- [ ] Add a concurrency test proving N+1 simultaneous requests cannot exceed the limit.
- [ ] Add a test proving a spoofed `X-Real-IP` does not create a new bucket.

**Acceptance:** capacity cannot be exceeded by concurrency, spoofing, or adding comparison branches; active-session lookups are O(1).

#### P1-02: Make `.branchbox.yml` honest and strict

**Files:** `apps/orchestrator/app/services/detector.py`, `README.md`, `.env.prod.example`, scripts.

- [ ] Set `extra="forbid"` on the YAML models.
- [ ] Return a clear `422` listing unsupported keys.
- [ ] Decide whether to implement or remove `backing_services`, `migrate_cmd`, `seed_cmd`, and `strict_migrations`.
- [ ] Remove or clearly mark as “planned” the missing backing-service files and smoke test.
- [ ] Correct the README claim about localhost DB URL rewriting.
- [ ] Remove `ENABLE_EPHEMERAL_SERVICES` and `MAX_SIDECARS_PER_BRANCH` from docs unless implemented.
- [ ] Correct the prewarm-cache claim about pulling database images.

**Acceptance:** a `.branchbox.yml` with unsupported keys fails with an actionable error; README only describes implemented behavior.

#### P1-03: Prevent `.env` secrets from entering image layers/cache

**Files:** `apps/orchestrator/app/services/builder.py`, `apps/orchestrator/app/services/env_hydrator.py`, `apps/orchestrator/app/services/session_orchestrator.py`.

- [ ] Add `.env`, `.env.*`, and related local secret files to the generated `.dockerignore`.
- [ ] Ensure build contexts exclude generated secrets by default.
- [ ] Pass runtime values only through container environment.
- [ ] Use BuildKit `--secret` for build-time needs.
- [ ] Scrub generated `.env` after the build if it is no longer needed.
- [ ] Add a test that `docker history`/image filesystem does not contain a generated secret.

**Acceptance:** a synthesized secret appears in the running container’s environment but not in image layers or build cache.

#### P1-04: Make branch restart atomic and errors safe

**Files:** `apps/orchestrator/app/services/session_orchestrator.py`, `apps/orchestrator/app/main.py`.

- [ ] Acquire the per-session lock for the entire restart flow.
- [ ] Use `try/except/finally` to set `failed` plus an error message on failure.
- [ ] Make restart idempotent and avoid duplicate concurrent restarts.
- [ ] Return structured error codes (`build_failed`, `startup_failed`, `not_found`, `conflict`).
- [ ] Stop returning raw exception text to clients; log it with a request ID instead.
- [ ] Add a test that a failed restart leaves the instance in `failed`, not `starting`.

**Acceptance:** no restart path can leave a session permanently stuck in a transient state.

#### P1-05: Make diff file reads symlink-safe

**Files:** `apps/orchestrator/app/services/diff_service.py`, `apps/orchestrator/app/main.py`.

- [ ] Reject absolute paths, `..`, and symlinked components.
- [ ] Resolve the candidate and verify it is inside the clone directory.
- [ ] Prefer `git show`/`git cat-file` over direct filesystem reads.
- [ ] Remove the local-clone fallback or make it explicit and isolated.
- [ ] Add a regression test with a committed symlink to `/etc/passwd`.

**Acceptance:** a malicious repository cannot read files outside its own clone through the diff API.

#### P1-06: Unify CSP/frame-ancestors handling

**Files:** `apps/tap-sidecar/tap_proxy.py`, `apps/orchestrator/app/services/sandbox_manager.py`, `traefik/*`, `scripts/verify-prod.sh`.

- [ ] Choose one source of truth for preview CSP: Traefik middleware or tap.
- [ ] Derive allowed ancestors from `PUBLIC_ORIGIN`/`BRANCHBOX_DOMAIN`, including apex, wildcard, and dev origins.
- [ ] Stop hard-coding localhost-only origins in the tap.
- [ ] Add a production header assertion to `verify-prod.sh`.
- [ ] Add a test that direct tap responses and Traefik-routed responses agree.

**Acceptance:** preview framing works in dev and production with one policy; no duplicate/intersecting CSP headers.

#### P1-07: Fail fast on invalid runtime/resource configuration

**Files:** `apps/orchestrator/app/config.py`, `apps/orchestrator/app/services/security_policy.py`, `apps/orchestrator/app/services/sandbox_manager.py`.

- [ ] Raise a startup error for invalid memory limits instead of silently using 512 MB.
- [ ] Log and expose the effective runtime and `gvisor_enforced` posture at startup and per session.
- [ ] Support validated nested writable paths (for example `data/uploads`) instead of only `isalnum()` names.
- [ ] Remove or wire `SANDBOX_TTL_MINUTES`.
- [ ] Add a config validation test matrix.

**Acceptance:** a typo in a security/resource setting either fails fast or is clearly surfaced; writable-path support covers common app layouts.

#### P1-08: Bound replay and stream payloads; add resume support

**Files:** `apps/orchestrator/app/schemas.py`, `apps/orchestrator/app/main.py`, `apps/orchestrator/app/services/session_orchestrator.py`.

- [ ] Cap replay body size, header count, and path length.
- [ ] Add an `after_seq` handshake/query parameter to the multiplexed WS stream.
- [ ] Replay only events newer than the cursor on reconnect.
- [ ] Add a maximum history replay budget per connection.
- [ ] Add backpressure/drop behavior for slow clients.
- [ ] Paginate the logs endpoint and document limits.

**Acceptance:** reconnect does not re-send the full stream; oversized replay requests are rejected with `413/422`.

#### P1-09: Cache and rate-limit branch listing

**Files:** `apps/orchestrator/app/main.py`, `apps/orchestrator/app/services/github_service.py`.

- [ ] Read the preflight/branch cache instead of only writing it.
- [ ] Add a short TTL and ETag/conditional request support.
- [ ] Apply the API rate limiter to `/api/repos/branches`.
- [ ] Add a circuit breaker for GitHub outages/rate limits.
- [ ] Test that repeated requests for the same repo produce one upstream call.

**Acceptance:** an unauthenticated caller cannot exhaust the shared GitHub quota with branch lookups.

#### P1-10: Harden snapshot SQLite and retention

**Files:** `apps/orchestrator/app/services/snapshot_service.py`.

- [ ] Set `PRAGMA busy_timeout`.
- [ ] Serialize/queue writes or use a single writer task.
- [ ] Add pagination to snapshot reads.
- [ ] Add owner-only delete and retention/cleanup.
- [ ] Add a storage quota.
- [ ] Use 128-bit snapshot IDs.
- [ ] Add a concurrent-write test.

**Acceptance:** concurrent snapshot creates do not produce `database is locked`; old snapshots can be removed safely.

#### P1-11: Replace broad exception swallowing with actionable errors

**Files:** `apps/orchestrator/app/services/session_orchestrator.py`, `apps/orchestrator/app/main.py`, all services with `except Exception`.

- [ ] Audit every `except Exception` and classify expected vs unexpected.
- [ ] Publish user-facing error events for diff, build, health, and log failures.
- [ ] Let unexpected exceptions propagate to a task-level reporter.
- [ ] Add request IDs and include them in API errors/logs.
- [ ] Add structured logs and basic metrics for provisioning/build failures.

**Acceptance:** a failed diff or crashed branch produces a visible error, not an empty panel or silent log loss.

#### P1-12: Add post-start liveness detection

**Files:** `apps/orchestrator/app/services/session_orchestrator.py`, `apps/orchestrator/app/services/sandbox_manager.py`, `apps/orchestrator/app/services/resource_monitor.py`.

- [ ] Watch Docker events or poll container state for all stacks, not only `polyglot_supervisor`.
- [ ] Mark instances `failed` with a reason when the app/tap exits unexpectedly.
- [ ] Add a restart policy or controlled recreation for the tap.
- [ ] Ensure the UI receives a status event and stops showing a stale `running` state.
- [ ] Test killing a container after startup.

**Acceptance:** a crashed app/tap is reflected in UI/API state within one health interval.

---

### Phase 3 — Reliability, Testing, and Maintainability (P2)

#### P2-01: Harden container supply chain and runtime users

**Files:** `apps/orchestrator/Dockerfile`, `apps/tap-sidecar/Dockerfile`, `apps/web/Dockerfile`, CI.

- [ ] Pin base images by digest or immutable version.
- [ ] Replace `curl | bash` with a pinned, checksum-verified installer.
- [ ] Run orchestrator and tap as non-root users.
- [ ] Use `npm ci` in the dev web image.
- [ ] Add image scanning to CI.
- [ ] Document the trust level of each container image.

**Acceptance:** `docker inspect` shows non-root users; image builds are reproducible and scan cleanly.

#### P2-02: Close development exposure

**Files:** `docker-compose.yml`, `traefik/traefik.yml`, `run.sh`.

- [ ] Bind `8000` and `8080` to `127.0.0.1` only.
- [ ] Disable the Traefik dashboard by default in dev, or require an explicit flag.
- [ ] Print a clear warning when the API is reachable beyond localhost.
- [ ] Add a startup assertion that the dev API is not bound to `0.0.0.0` unless explicitly allowed.

**Acceptance:** a LAN client cannot reach the dev API or dashboard by default.

#### P2-03: Add tests, linting, typing, and CI

**Files:** new `tests/`, `pyproject.toml` or `pytest.ini`, `requirements-dev.txt`, `.github/workflows/`, `apps/web` test setup.

- [ ] Add pytest and fake Redis/Docker clients.
- [ ] Cover auth/ownership, rate limiting, lifecycle, reaper, snapshots, diff path validation, and terminal authorization.
- [ ] Add Playwright or Vitest coverage for the workspace, preview, diff, and snapshot flows.
- [ ] Add ruff, mypy, and TypeScript checks.
- [ ] Add a CI workflow: lint, typecheck, unit tests, build, Compose smoke test.
- [ ] Publish a minimum coverage target for security-critical modules.

**Acceptance:** CI fails on a regression in any critical path; the suite runs in a reasonable time.

#### P2-04: Decompose monolithic modules

**Files:** `apps/orchestrator/app/services/session_orchestrator.py`, `apps/orchestrator/app/services/detector.py`, `apps/web/src/app/session/[id]/page.tsx`.

- [ ] Split orchestrator into build, lifecycle, stream, terminal, and diff services.
- [ ] Split detector into language/stack detectors with a shared capability model.
- [ ] Split the session page into hooks and presentational components.
- [ ] Generate a typed API client from OpenAPI.
- [ ] Avoid new circular dependencies; document module boundaries.

**Acceptance:** each module has a single clear responsibility and can be tested independently.

#### P2-05: Improve observability and operations

**Files:** orchestrator logging/metrics, Compose healthchecks, alerts/docs.

- [ ] Add structured JSON logging with request/session/instance IDs.
- [ ] Add metrics for active sessions/instances, build duration/failures, rate-limit rejects, snapshot size, and reaper actions.
- [ ] Add alert thresholds for disk usage, failed builds, and Redis errors.
- [ ] Add healthchecks for all core services and a simple readiness endpoint.
- [ ] Add graceful shutdown tests for in-flight sessions.

**Acceptance:** an operator can diagnose a failed session from logs/metrics without shell access to the host.

#### P2-06: Fix frontend WebSocket and error UX

**Files:** `apps/web/src/lib/ws-client.ts`, `apps/web/src/app/session/[id]/page.tsx`, components.

- [ ] Always use same-origin `/ws/...` behind the web proxy/Traefik.
- [ ] Remove the hard-coded port `8000` heuristic.
- [ ] Add retry/backoff and a visible connection state.
- [ ] Add error boundaries and actionable empty/error states for preview, diff, replay, and snapshot failures.
- [ ] Add accessibility checks for terminal/preview controls.

**Acceptance:** the workspace works when served on any port/hostname without build-time API configuration.

---

### Phase 4 — Documentation and Release Hygiene (P3)

#### P3-01: Make README match the implementation

- [ ] Remove backing-service/migration claims or mark them as planned.
- [ ] Correct the env-hydration and prewarm-cache descriptions.
- [ ] Update the API table with all implemented routes.
- [ ] Add a “supported features” matrix and a “known limitations” section.
- [ ] Document the security boundary: builds vs. runtime, trusted vs. untrusted containers.
- [ ] Document the public-repo-only policy and token behavior.

**Acceptance:** every feature claim in the README has a corresponding implementation and test.

#### P3-02: Add the license and repository metadata

- [ ] Add a `LICENSE` file matching the README badge (currently MIT is claimed but missing).
- [ ] Add `SECURITY.md` with a vulnerability-reporting path.
- [ ] Add `CONTRIBUTING.md` with local setup and test commands.
- [ ] Add a changelog or release notes template.

**Acceptance:** the repository has the legal and contribution files it advertises.

#### P3-03: Remove remaining small hazards

- [ ] Stop sourcing `.env` as shell code in `run.sh`; parse known variables or use `docker compose --env-file`.
- [ ] Replace `verify=False` in the internal health prober with a trusted CA or HTTP health endpoint.
- [ ] Replace the 1 MB `docker logs` line reader with chunked reads or the Docker SDK.
- [ ] Namespace container/network names if multiple stacks per host are ever supported.
- [ ] Add a security headers policy for the main web app.

**Acceptance:** shell/config inputs cannot execute arbitrary code; log streaming survives large lines.

---

## 7. Milestones and Sequencing

### Milestone 1 — “Safe on localhost/LAN” (P0 access + edge)

Target: 2–4 focused days.

- P0-00 baseline
- P0-01 auth/ownership
- P0-02 IDs/enumeration
- P0-03 CORS/Host/WS origins
- P2-02 dev port exposure (can be done early as a quick win)
- Redis `requirepass` (P0-06 partial) as soon as possible

**Exit criteria:** no unauthenticated control-plane or terminal access; dev stack not reachable from the LAN.

### Milestone 2 — “Safe for public beta” (P0 isolation + P1)

Target: 1–2 weeks.

- P0-04 Docker socket isolation
- P0-05 build isolation
- P0-06 tap/Redis hardening
- P0-07 snapshot protection
- P0-08 iframe isolation
- P1-01 rate limiting
- P1-03 `.env` exclusion
- P1-04 restart atomicity
- P1-05 symlink safety

**Exit criteria:** a malicious branch/build cannot reach the host or control plane; public callers cannot bypass quota or read other users’ data.

### Milestone 3 — “Operable and regression-safe”

Target: 1–2 weeks.

- P1-06 through P1-12
- P2-01 supply chain
- P2-03 tests/CI
- P2-05 observability
- P2-06 frontend WS/error UX

**Exit criteria:** CI covers critical paths; failures are visible; previews and restarts behave correctly.

### Milestone 4 — “Maintainable and accurate”

Target: ongoing.

- P2-04 decomposition
- P3-01 documentation
- P3-02 license/security/contributing
- P3-03 small hazards

**Exit criteria:** docs match code; modules are testable; no known P0/P1 open items.

---

## 8. Dependency Graph

```text
P0-00 baseline
   |
   +--> P0-01 auth/ownership ---> P0-02 IDs ---> P0-07 snapshots
   |                                  |
   |                                  +--> P1-04 restart
   |                                  +--> P1-08 replay/WS
   |
   +--> P0-03 CORS/Origin
   |
   +--> P0-04 Docker socket ---> P0-05 build isolation
   |                                  |
   |                                  +--> P1-03 .env exclusion
   |
   +--> P0-06 Redis/tap ---> P0-08 iframe isolation
   |
   +--> P1-01 rate limiting
   |
   +--> P1-05 symlink safety
   |
   +--> P1-02 config/docs truth
```

Notes:

- P0-01 should land before any endpoint-specific authorization work.
- P0-04 and P0-05 can proceed in parallel with P0-01, but the build worker must not depend on the network-facing orchestrator’s Docker socket.
- P0-07 depends on auth/ownership and should not be partially shipped with hidden access.
- Tests for each task should be written in the same change, even before the full CI suite exists.

---

## 9. Verification Matrix

| Area | Verification |
| :--- | :--- |
| Auth | Route-by-route 401/403 tests; cross-user access tests; WS handshake tests |
| Session IDs | Entropy check; no enumeration via API; no IDs in logs |
| Docker socket | Attempt privileged container creation from orchestrator; assert failure |
| Build isolation | Malicious Dockerfile cannot reach host/Redis/orchestrator or unapproved egress |
| Redis | Unauthenticated `redis-cli` fails; tap ACL cannot access unrelated keys |
| Tap | Reports `runsc`, non-root; cannot reach control-plane services |
| Snapshots | Unauthorized create/read/delete denied; secrets redacted; retention works |
| Iframes | Top navigation/popups blocked; parent-domain cookies inaccessible |
| Rate limit | Concurrent request test; spoofed header test; comparison-branch capacity test |
| `.branchbox.yml` | Unknown key returns 422 with a clear message |
| `.env` | Generated secret absent from image layers and build cache |
| Restart | Forced failure leaves `failed`; no stuck `starting` |
| Symlinks | Committed symlink cannot escape clone directory |
| CSP | Preview header contains apex/wildcard origins once; framing works |
| Config | Invalid mem/runtime values fail fast or surface clearly |
| Replay/WS | Oversized body rejected; reconnect resumes from `after_seq` |
| Liveness | Killed container becomes `failed` within one health interval |
| Supply chain | Images run non-root; base images pinned; scan clean |
| Docs | README feature claims mapped to tests; license present |

---

## 10. Risks and Mitigations

| Risk | Mitigation |
| :--- | :--- |
| Auth breaks the existing single-user demo flow | Add a local-dev bypass token or “demo mode” guarded by an explicit env flag and localhost binding |
| Docker socket proxy breaks docker-py calls | Proxy the exact endpoints used by the orchestrator; add integration tests for create/start/stop/inspect/remove/network operations |
| Build isolation slows iteration | Provide a fast local build path that is clearly marked insecure and disabled in production |
| Separate preview domain requires DNS/TLS work | Add it to `BASE_DOMAIN`/ACME docs and `verify-prod.sh`; fall back to iframe sandboxing until DNS is ready |
| Snapshot redaction breaks debugging | Keep raw data in a short-lived, owner-only store; redact only the public/archived copy |
| Rate-limit counter drifts after crashes | Reconcile from Docker labels/session state at startup and on a timer |
| Documentation updates lag code | Make README/API changes part of each task’s definition of done |

---

## 11. Rollback Strategy

- Keep each P0 change behind a feature flag when possible.
- Preserve the current Compose stack as a fallback until the new socket/build isolation path passes smoke tests.
- For auth, allow an explicit `ALLOW_INSECURE_LOCAL=true` only when the API is bound to loopback.
- For iframe/preview domain changes, keep the old preview path available behind a flag for one release.
- For rate-limit changes, retain the old limiter code path until the atomic implementation passes concurrency tests.

---

## 12. Open Decisions

1. **Auth provider:** OIDC vs. signed session cookies vs. per-session bearer tokens.
2. **Docker isolation model:** socket proxy, rootless Docker, separate build host, or VM-per-build.
3. **Preview domain:** `*.preview.branchbox.dev`, a separate registrable domain, or sandbox-only iframe isolation.
4. **Backing services:** implement the advertised sidecars/migrations, or explicitly remove them from the product scope.
5. **Snapshot model:** private owner-only archive vs. explicit public capability links.
6. **Public beta exposure:** single shared demo vs. per-user sessions with quotas.

These decisions should be made before starting the corresponding P0/P1 work; the rest of the plan can proceed without them.

---

## 13. Definition of Done

A task is done only when:

- [ ] The implementation is merged with tests.
- [ ] The relevant acceptance criteria above pass.
- [ ] Security-sensitive behavior is documented.
- [ ] Error paths and logs are covered.
- [ ] The README/API docs are updated if behavior changed.
- [ ] CI is green.
- [ ] A rollback path is understood.

The overall remediation is done when all P0 and P1 items are closed, the critical-path test suite is running in CI, and the README/API documentation accurately reflects the deployed system.
