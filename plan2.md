# BranchBox Plan 2 — Speed, Compatibility, and Scale

**Repository:** `/home/rishi/BranchBox`  
**Baseline:** `9d83accf` plus the uncommitted remediation work currently in the working tree  
**Plan date:** 2026-12-04  
**Status:** Proposed — implementation not started  
**Companion:** `plan.md` (security, isolation, correctness, and documentation remediation)

---

## 1. Executive Summary

`plan.md` answered the question: **“Is BranchBox safe to expose?”**  
This plan answers the next two questions:

1. **“Is BranchBox fast enough to feel good?”**
2. **“Which repositories can it actually run, and how do we increase that number?”**

The current working tree already contains most of the security and isolation work from `plan.md`: authentication and ownership, build-worker and Docker-socket isolation, Redis credentials, snapshot redaction and quotas, runner hardening, and a first set of P0 tests. That work must be verified, completed, and committed before performance or compatibility work begins.

The remaining product gap is not one bug. It is that BranchBox currently has a **narrow, heuristic compatibility surface** and **no measured performance budget**:

- Backing services (PostgreSQL, Redis, MongoDB) are still advertised but not implemented.
- Node monorepos and same-language multi-service repositories are only partially supported.
- Ruby, PHP, Java/Kotlin, .NET, Elixir, Deno/Bun, and other stacks depend on a Nixpacks fallback that is not provisioned for their package ecosystems.
- There is no per-session override path when detection guesses wrong.
- No way exists to supply real API keys or external service URLs per session.
- Cold-start, build, branch-add, restart, diff, and UI performance are not measured, so regressions are invisible.
- The current prewarmed-image and build-worker architecture has performance hazards that need validation, including whether prewarmed base images are actually visible to the isolated BuildKit store.

This plan adds three workstreams:

| Workstream | Purpose |
| :--- | :--- |
| **S — Speed** | Measure and reduce time to first preview, branch-add time, restart time, diff latency, API latency, and UI cost. |
| **C — Compatibility** | Increase the set of repositories that build, start, and preview successfully, with explicit support tiers and overrides. |
| **X — Cross-cutting** | Tests, CI, observability, security guardrails, documentation, and operations that keep S and C from regressing. |

The plan is deliberately ordered so that **measurement comes before optimization**, and **overrides and backing services come before adding more detectors**. Detectors without a way to correct them produce diminishing returns.

---

## 2. Current Baseline

### 2.1 Working-tree state

The repository is no longer at a clean `9d83accf`. Many `plan.md` changes are present but uncommitted, including:

- `apps/orchestrator/app/services/auth_service.py`
- `apps/orchestrator/app/services/terminal_service.py`
- `apps/orchestrator/app/services/stream_service.py`
- `apps/orchestrator/app/services/logging_utils.py`
- `apps/orchestrator/app/services/detectors/`
- `apps/build-worker/`
- `apps/docker-proxy/`
- `apps/build-egress-proxy/`
- `tests/` with P0 auth, CORS, rate-limit, snapshot, and isolation tests
- `Makefile`, `pyproject.toml`, `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`
- modified Compose, Dockerfiles, builder, detector, sandbox manager, and web files

This is a **caution**, not a blocker: the plan assumes the work is real, but it has not yet been verified as a coherent, committed baseline.

### 2.2 Baseline verification table

| Area | Current state to verify | Required action before S/C work |
| :--- | :--- | :--- |
| Auth and ownership | Auth service, routes, WS tokens, ownership tests present | Run tests; confirm every REST/WS/terminal route is protected; commit |
| Docker isolation | Docker proxy, build worker, egress proxy present | Run `security-audit.sh`; confirm no raw host socket in orchestrator; commit |
| Redis/tap | Redis credentials and tap hardening present in prod Compose | Verify tap ACL, `runsc`, non-root, and network separation |
| Snapshots | Redaction, expiry, quota code present | Run tests; confirm public snapshot behavior matches docs |
| Preview iframes | `sandbox="allow-scripts allow-same-origin allow-forms"` in preview panes | Revisit before public exposure; consider separate registrable domain and removing `allow-same-origin` |
| Tests | P0 tests exist under `tests/` | Add CI; add integration/perf/compat suites |
| Docs | README still advertises backing services and env vars that do not exist | Fold into C10 and X4 |
| Performance | No benchmark scripts or budgets | Start with S0 |
| Compatibility | Heuristic detectors, Nixpacks fallback, no overrides | Start with C0/C1 |

### 2.3 Hard constraints

- **Security is non-negotiable.** No speed optimization may bypass the build worker, Docker proxy, auth checks, ownership checks, or network isolation.
- **“All repositories” is not a literal target.** Define supported tiers and measure coverage. Many repositories require external credentials, GPUs, private services, proprietary binaries, or host-level capabilities that BranchBox should not provide.
- **Do not build on unverified changes.** Phase 0 exists to make the current tree a reliable baseline.
- **No benchmark without a workload.** Every speed claim must name the repo, branch, host shape, cache state, and measurement point.

---

## 3. Goals, Non-Goals, and Support Tiers

### 3.1 Goals

- Establish reproducible cold-start, warm-start, branch-add, restart, diff, API, and UI benchmarks.
- Reduce time to first preview and branch-add time without weakening isolation.
- Add a compatibility preflight report and per-session overrides.
- Implement per-branch backing services and migrations/seeds.
- Expand first-class language, framework, version, and monorepo support.
- Support common Compose-style multi-service repositories without running an unsafe Docker-in-Docker Compose stack.
- Add private-repository, submodule, and Git LFS support behind explicit controls.
- Build a repository corpus and nightly compatibility matrix.
- Make failures actionable instead of opaque.
- Keep documentation aligned with the implementation.

### 3.2 Non-goals

- Running literally every GitHub repository.
- GPU passthrough, CUDA, or hardware-specific workloads.
- Arbitrary external SaaS dependencies that require secrets the user has not supplied.
- Windows containers.
- Multi-tenant billing, organization management, or per-user compute quotas beyond the existing capacity controls.
- Running `docker compose up` with a host Docker socket inside a branch sandbox.
- Supporting privileged containers, host mounts, host networking, or custom kernel modules.
- Replacing the product UI or redesigning the visual system.

### 3.3 Support tiers

| Tier | Meaning | Examples | Contract |
| :--- | :--- | :--- | :--- |
| **Tier A** | First-class, tested, supported | Native Dockerfile, static HTML, `.branchbox.yml`, Node/Next/Vite, Python/FastAPI/Flask/Django/Streamlit/Gradio, Go, Rust, C/MQTT, single-language polyglot, Compose app + supported backing service | Must build, start, preview, and pass corpus tests |
| **Tier B** | Best-effort through Nixpacks or generic recipes | Ruby/Rails, PHP/Laravel, Java/Spring, Kotlin, .NET, Elixir/Phoenix, Deno/Bun, Scala, Dart/Flutter web | Must build and start when its package ecosystem is allowlisted; failures must produce an actionable message and override suggestion |
| **Tier C** | Unsupported by design, or requires explicit overrides | GPU workloads, Windows containers, privileged services, host services, proprietary binaries, external APIs with no user-supplied credentials, unusual kernels | Rejected early with a clear reason and, where possible, an override path |

“Run all repos” becomes: **100% of the Tier A corpus, ≥ 70% of the Tier B corpus, and 100% of Tier C repositories rejected with a useful explanation rather than a silent failure.**

---

## 4. Performance Model and Budgets

### 4.1 Stage timeline

Every benchmark must record timestamps for the following stages. The names are suggestions for metrics and structured logs.

| ID | Stage | What it measures |
| :--- | :--- | :--- |
| `t0` | Request received | `POST /api/sessions` accepted |
| `t1` | Preflight complete | GitHub metadata, branch validation, size/visibility checks |
| `t2` | Clone complete | Repository shallow clone or cache restore |
| `t3` | Detection complete | Stack, services, ports, env, writable needs |
| `t4` | Build slot acquired | Time waiting behind `MAX_CONCURRENT_BUILDS` |
| `t5` | Build start | First build log line |
| `t6` | Build complete | Image available to the runtime |
| `t7` | Container started | App container running |
| `t8` | Tap/route ready | Tap container and Traefik router ready |
| `t9` | First preview HTTP response | First `< 500` response through Traefik/tap |
| `t10` | WebSocket connected | Session stream accepted |
| `t11` | Diff ready | First diff response available |
| `t12` | Session running | All instances report healthy |

Derived metrics:

- `time_to_first_preview` = `t9 - t0`
- `time_to_running` = `t12 - t0`
- `build_queue_wait` = `t4 - t3`
- `build_duration` = `t6 - t5`
- `startup_duration` = `t9 - t6`
- `branch_add_duration` = `t12 - t_add`
- `restart_duration` = `t9_after_restart - t_restart`
- `diff_cached_latency`, `diff_uncached_latency`
- `ws_reconnect_first_event`
- `session_list_latency`, `system_health_latency`

### 4.2 Benchmark harness

Add:

- `scripts/bench-startup.sh` — creates a session for a named fixture repo, polls status, reads stage timings, repeats N times, prints p50/p95.
- `scripts/bench-branch-add.sh` — starts one branch, adds a second and third, measures per-branch timings.
- `scripts/bench-restart.sh` — restarts a running branch and measures time to preview.
- `scripts/bench-api.sh` — measures session list, health, logs, diff (cached and uncached), and WS reconnect.
- `scripts/bench-frontend.sh` — optionally uses Playwright/Lighthouse for LCP, route JS size, preview iframe load, and diff panel open time.
- `scripts/bench-matrix.sh` — runs the benchmark across cold, warm, and cached states and writes JSON results.

The harness must record:

- Host shape (CPU, RAM, disk, gVisor/runc, Docker/BuildKit versions).
- Cache state: cold, base-image warm, dependency warm, image cached.
- Repo URL, commit SHA, branch, and fixture manifest.
- Whether the build worker, local registry, and tap were warm.
- p50, p95, min, max, and sample count.

### 4.3 Provisional performance budgets

These are **initial guardrails**, calibrated during S0. They should be tightened only after the baseline is stable.

| Scenario | Metric | Provisional target |
| :--- | :--- | :--- |
| Node/Express demo, cold | `time_to_first_preview` p50 / p95 | ≤ 60 s / ≤ 120 s |
| Node/Express demo, warm base + cached deps | `time_to_first_preview` p50 / p95 | ≤ 20 s / ≤ 40 s |
| Second and third branch, same session | `time_to_first_preview` p50 / p95 | ≤ 45 s / ≤ 90 s |
| Add compare branch to running session | `branch_add_duration` p50 / p95 | ≤ 45 s / ≤ 90 s |
| Restart running branch | `restart_duration` p50 / p95 | ≤ 12 s / ≤ 25 s |
| Cached diff | `diff_cached_latency` p95 | ≤ 200 ms |
| Uncached diff | `diff_uncached_latency` p95 | ≤ 4 s |
| Session list, 100 sessions | `session_list_latency` p95 | ≤ 150 ms |
| System health | `system_health_latency` p95 | ≤ 100 ms |
| WS reconnect | `ws_reconnect_first_event` p95 | ≤ 500 ms |
| Initial workspace JS | gzip size, excluding lazy Monaco/xterm | ≤ 300 KB |
| Monaco/xterm | Lazy chunks | Not in initial route bundle |
| Tap overhead | Added p95 latency at 100 req/s | ≤ 15 ms |
| Build dedupe | Same repo + commit + config | Exactly 1 build |
| Repeat build cache hit | Same repo + commit + lockfiles | ≥ 80% build-time reduction |

### 4.4 Performance anti-goals

- Do not remove gVisor, auth, build isolation, secret scrubbing, or network isolation to gain speed.
- Do not cache user images across users in a way that can leak code, secrets, or generated env values.
- Do not prebuild demo images from unpinned branches; pin commits and verify content.
- Do not make build concurrency unbounded; memory pressure and BuildKit contention can make the system slower and less reliable.

---

## 5. Speed Workstream

### S0 — Instrumentation and Benchmark Harness (P0)

**Why:** Without per-stage measurements, “speed improvements” become guesswork and regressions are invisible.

**Files:** `apps/orchestrator/app/services/session_orchestrator.py`, `apps/orchestrator/app/services/builder.py`, `apps/orchestrator/app/services/sandbox_manager.py`, `apps/orchestrator/app/main.py`, new `apps/orchestrator/app/services/timing.py`, `scripts/bench-*.sh`, `apps/web/src/app/session/[id]/page.tsx`.

**Tasks:**

- [ ] Add a small timing context manager that records monotonic timestamps and emits structured fields: `session_id`, `instance_id`, `branch`, `stage`, `duration_ms`, `cache_state`, `mode`.
- [ ] Instrument `create_session`, `_provision_branch`, `_build_with_fallbacks`, `build_with_nixpacks`, `_build_via_worker`, `start_branch_container`, `wait_until_ready`, `restart_branch`, and `get_diff`.
- [ ] Persist a compact `timings` object on `BranchInstance` or `SandboxSession` so the UI can show stage progress without scraping logs.
- [ ] Add stage-timing events to the existing session WebSocket stream.
- [ ] Add `/api/system/metrics` fields for build queue depth, build duration histogram, active builds, cache hits, and dedupe hits.
- [ ] Add `scripts/bench-startup.sh`, `bench-branch-add.sh`, `bench-restart.sh`, `bench-api.sh`, and `bench-matrix.sh`.
- [ ] Record a baseline on a documented host shape and commit the JSON results under `perf/baseline/`.
- [ ] Add frontend `performance.mark`/`measure` for preview iframe load, first WS event, diff panel open, and log render.

**Acceptance:**

- [ ] A single command produces p50/p95 for every stage in §4.1.
- [ ] The benchmark identifies whether time is spent in queueing, cloning, building, image delivery, startup, or readiness.
- [ ] Baseline results are reproducible within ±15% across three runs on the same host.
- [ ] No security or isolation setting is changed by instrumentation.

---

### S1 — Build Scheduling, Deduplication, and Image Reuse (P0)

**Why:** Multi-branch sessions often build the same repository twice, and the default build concurrency is conservative. Both produce avoidable waiting.

**Files:** `apps/orchestrator/app/services/session_orchestrator.py`, `apps/orchestrator/app/services/builder.py`, `apps/orchestrator/app/config.py`, `docker-compose*.yml`.

**Tasks:**

- [ ] Introduce a build key: `sha256(repo_url, commit_sha, stack_hash, build_mode, build_args_without_secrets, prewarmed_base, dockerfile_path)`.
- [ ] Add an in-process single-flight map: callers with the same build key await one build future instead of starting a second build.
- [ ] For multiple orchestrator replicas, add a Redis lock and a short-lived “build in progress / image ready” record; do not rely on in-memory state alone.
- [ ] Reuse the completed image for every branch/instance with the same build key.
- [ ] Do not include runtime-only hydrated secrets in the build key or build args; confirm they are injected only at container start.
- [ ] Raise `MAX_CONCURRENT_BUILDS` from the dev default of `1` to an adaptive value, for example `max(1, min(4, cpu_count // 2))`, with an explicit override.
- [ ] Add a build queue with priorities: interactive session > added compare branch > restart > snapshot relaunch > background refresh.
- [ ] Prevent one session from consuming every build slot; add a per-session concurrency cap.
- [ ] Add metrics and logs for `build_queue_wait`, `build_dedupe_hit`, `build_cache_hit`, and `build_failed`.
- [ ] Ensure the reaper does not delete an image that is still referenced by a running instance or an in-flight waiter.

**Acceptance:**

- [ ] Launching three branches of the same commit performs exactly one build and three container starts.
- [ ] A second branch with the same build key waits for the first build and then starts without rebuilding.
- [ ] Concurrent `POST /api/sessions` requests cannot exceed the configured build concurrency.
- [ ] Build deduplication does not share hydrated env values, secrets, or per-session public URLs.
- [ ] Build queue wait is visible in the UI and metrics.
- [ ] The reaper’s image cleanup respects reference counts.

---

### S2 — Make Prewarming and Build Caches Actually Effective (P0)

**Why:** The runtime Docker daemon and the isolated BuildKit store are separate. `select_prewarmed_base_image()` checks the runtime Docker daemon, but the build worker’s BuildKit may not contain `branchbox-base-*:latest`. If BuildKit cannot resolve that tag, the build either fails or cold-pulls, so the advertised prewarming does not help. Verify this before tuning anything else.

**Files:** `apps/orchestrator/app/services/builder.py`, `apps/build-worker/worker.py`, `scripts/prewarm-cache.sh`, `scripts/verify-prod.sh`, `docker-compose*.yml`, `infra/templates/*`, `apps/orchestrator/app/templates/Dockerfile.*.j2`.

**Tasks:**

- [ ] Verify whether the build worker’s BuildKit can resolve `branchbox-base-node20`, `branchbox-base-python-ml`, and `branchbox-base-polyglot`.
- [ ] Add a local registry (for example `registry:2`) or a documented BuildKit image-import step so prewarmed images are available to BuildKit, not only to the runtime Docker daemon.
- [ ] If a prewarmed tag cannot be resolved, fail open to a cold base image and log a clear warning; never fail a user build solely because an optional prewarm is missing.
- [ ] Update `prewarm-cache.sh` to build/push images for both the runtime and the build path.
- [ ] Add `verify-prod.sh` assertions that build a trivial `FROM branchbox-base-*` image through the build worker.
- [ ] Add BuildKit cache import/export (`--import-cache` / `--export-cache`) or a persistent `buildkitd` cache volume with a documented retention policy.
- [ ] Add or verify dependency cache mounts for npm, pnpm, yarn, pip, uv, Poetry, Go modules, and Cargo.
- [ ] Ensure lockfile-first copy layers exist in the Node and Python templates so dependency layers are reused when source changes.
- [ ] Prebuild official demo images from pinned commits, label them `branchbox.prewarmed=true`, and invalidate them when the pinned commit changes.
- [ ] Pre-pull the tap image and runtime base images on the orchestrator host.
- [ ] Measure cold, base-warm, dependency-warm, and image-cached builds separately.

**Acceptance:**

- [ ] A build worker can build `FROM branchbox-base-node20:latest` with network access restricted to the egress allowlist.
- [ ] `verify-prod.sh` fails if prewarmed images are missing from the build path.
- [ ] A repeat build of the same repo and commit is at least 40% faster than the first cold build.
- [ ] The log clearly states whether the build used a prewarmed base or a cold fallback.
- [ ] Missing prewarming degrades speed, not correctness.

---

### S3 — Clone, Fetch, and Repository Metadata Optimization (P1)

**Why:** Each branch currently gets its own shallow clone. The same repository metadata and objects are fetched repeatedly, and branch-list/preflight calls can add latency before the clone starts.

**Files:** `apps/orchestrator/app/services/session_orchestrator.py`, `apps/orchestrator/app/services/github_service.py`, new `apps/orchestrator/app/services/repo_cache.py`.

**Tasks:**

- [ ] Benchmark the current `shallow_clone_repo` path for small, medium, and large repos.
- [ ] Add a per-repository bare mirror cache under a bounded directory.
- [ ] Create per-branch worktrees or `git clone --reference`/`--shared` checkouts from the mirror, then fetch the requested commit.
- [ ] Cache repo preflight metadata and branch lists with stale-while-revalidate and single-flight behavior.
- [ ] Avoid duplicate GitHub API and `git ls-remote` calls during session creation when the branch list is already cached.
- [ ] Validate cache freshness against the requested commit; force-pushes and deleted branches must invalidate the entry.
- [ ] Add a size/age GC for mirrors and worktrees, coordinated with the reaper.
- [ ] Benchmark GitHub tarball download versus shallow git clone for public repos and use the faster path only if commit integrity can be verified.
- [ ] Keep submodule and LFS fetching disabled by default for speed; expose them through C7.
- [ ] Ensure clone cache paths are per-repo and cannot be traversed across owners or sessions.

**Acceptance:**

- [ ] Three branches of the same repository clone and detect in less than the current single-branch baseline plus 50%.
- [ ] Branch metadata is served from cache on repeat requests and refreshed in the background.
- [ ] A force-push or deleted branch never returns a stale checkout.
- [ ] Cache cleanup does not delete a worktree used by a running instance.
- [ ] Cross-repo cache poisoning is covered by a test.

---

### S4 — Build Context and Image Delivery Optimization (P1)

**Why:** The build worker receives a tar.gz context and returns a full Docker image tar that is POSTed to the Docker proxy. For large repositories and images, compression, upload, and `docker load` can dominate build time.

**Files:** `apps/build-worker/worker.py`, `apps/orchestrator/app/services/builder.py`, `apps/docker-proxy/proxy.py`, `apps/build-egress-proxy/proxy.py`, `docker-compose*.yml`.

**Tasks:**

- [ ] Instrument context creation, compression, upload, BuildKit build, image export, image upload, and `docker load` separately.
- [ ] Exclude `.git`, `node_modules`, `.venv`, `dist`, `build`, caches, and generated `.env` files from the context before tar creation.
- [ ] Use a streaming tar writer and a faster compression level (or zstd if supported) and benchmark the trade-off.
- [ ] Replace the full image tar upload through the Python Docker proxy with a local registry push/pull path where possible.
- [ ] If a registry is not available, stream the image tar to `/images/load` without buffering it entirely in memory.
- [ ] Add checksums and size limits for context and image artifacts.
- [ ] Add BuildKit cache export/import so repeated builds reuse layers across worker restarts.
- [ ] Ensure the egress proxy does not decompress or inspect large bodies synchronously.
- [ ] Add a timeout and clear error for image delivery; do not let a slow `docker load` look like a build failure.

**Acceptance:**

- [ ] Build context creation and image delivery are reported as separate stages.
- [ ] A 500 MB image is delivered without loading the entire tar into orchestrator memory.
- [ ] Warm image delivery is at least 30% faster than the current path, or the plan documents why not.
- [ ] Build logs still stream in real time.
- [ ] Failed image delivery leaves no half-loaded image and no orphaned container.

---

### S5 — Container, Network, Tap, and Readiness Startup (P1)

**Why:** After a build, startup still creates networks, app containers, tap containers, routes, and readiness probes. Some of this can be prepared earlier or done in parallel.

**Files:** `apps/orchestrator/app/services/sandbox_manager.py`, `apps/orchestrator/app/services/health_prober.py`, `apps/orchestrator/app/services/session_orchestrator.py`.

**Tasks:**

- [ ] Pre-create the per-session isolated network while the build is still running, when the security model allows it.
- [ ] Pre-pull the tap image and verify it before the first session starts.
- [ ] Create the tap container and app container with minimal sequential dependencies; start the app and tap as soon as their networks and labels are ready.
- [ ] Replace repetitive `docker inspect` polling with Docker event subscriptions where practical, with polling as a fallback.
- [ ] Read `/proc/net/tcp` once per short interval, stop as soon as a reachable listener is found, and cache the result.
- [ ] Probe candidate ports in parallel rather than serially.
- [ ] Reduce the initial readiness polling interval (for example 100–250 ms) and back off gradually.
- [ ] Start streaming logs before readiness completes so the user sees progress immediately.
- [ ] Ensure the tap is healthy before declaring the branch running, not merely created.
- [ ] Add timing for network creation, tap creation, app creation, route registration, and first HTTP response.

**Acceptance:**

- [ ] Static or prebuilt app: `container_start → first preview HTTP` p50 ≤ 3 s, p95 ≤ 8 s.
- [ ] Node/Python app: startup stage is measured separately from build and does not exceed the §4.3 budget.
- [ ] Logs appear before the branch is marked running.
- [ ] No readiness probe or event watcher leaks after session deletion.
- [ ] Isolation and tap network tests still pass.

---

### S6 — Frontend Responsiveness and Perceived Speed (P1)

**Why:** The session workspace is a large client component with heavy editors. Users perceive speed from the first render, preview iframe, log stream, and diff panel, not only from backend timings.

**Files:** `apps/web/src/app/session/[id]/page.tsx`, `apps/web/src/components/CodeDiffViewer.tsx`, `TerminalPane.tsx`, `BuildLogViewer.tsx`, `MultiBranchLogDrawer.tsx`, `RuntimeDiffPanel.tsx`, `BranchPreviewPane.tsx`, `next.config.ts`, `package.json`.

**Tasks:**

- [ ] Dynamically import `CodeDiffViewer` and Monaco only when the diff tab is opened or hovered.
- [ ] Keep xterm dynamically imported; verify it is not in the initial route chunk.
- [ ] Split the session page into data hooks and presentational panels.
- [ ] Add a bundle analyzer and record initial route JS, first-load JS, and lazy chunk sizes.
- [ ] Use `next/dynamic` for heavy panels and `optimizePackageImports` for `lucide-react` if not already effective.
- [ ] Virtualize build logs, runtime deltas, and multi-branch logs; cap DOM nodes and auto-scroll work.
- [ ] Batch WebSocket messages with `requestAnimationFrame` and avoid a full-page state update for every frame.
- [ ] Pause or throttle hidden preview panes, log drawers, and streams when the tab is not visible.
- [ ] Add skeleton/progress states for clone, build, start, and readiness, driven by S0 timing events.
- [ ] Cache API responses (SWR/React Query or a small custom cache) and dedupe simultaneous requests.
- [ ] Prefetch session data on hover/focus and use optimistic status updates for restart/extend.
- [ ] Add `content-visibility` or equivalent for off-screen panels where appropriate.
- [ ] Measure LCP, INP, preview iframe load, diff open time, and log streaming frame rate.

**Acceptance:**

- [ ] Initial workspace JS ≤ 300 KB gzip, excluding lazy Monaco/xterm chunks.
- [ ] Monaco is not downloaded until the diff UI is opened or prefetched on intent.
- [ ] A 5,000-line log stream updates without long tasks > 50 ms in a normal browser.
- [ ] Preview iframe load and first WS event are visible in the UI and recorded in performance marks.
- [ ] Hiding a preview pane stops or throttles its network/stream work.
- [ ] The workspace remains usable while a branch is still building.

---

### S7 — API, Redis, SQLite, and Diff Hot Paths (P1)

**Why:** Several request paths scan all sessions or do per-key work. At small scale this is fine; at public-beta scale it becomes latency and CPU.

**Files:** `apps/orchestrator/app/main.py`, `apps/orchestrator/app/services/session_orchestrator.py`, `apps/orchestrator/app/services/snapshot_service.py`, `apps/orchestrator/app/services/github_service.py`, `apps/orchestrator/app/services/diff_service.py`, `apps/orchestrator/app/services/reaper.py`.

**Tasks:**

- [ ] Replace `/api/system/health` session-key scanning with an O(1) active-session counter or cached aggregate.
- [ ] Cache health responses for 2–5 seconds; keep `/health` cheap and dependency-focused.
- [ ] Add a session index (sorted set or list) and use pipelining/MGET instead of one `GET` per key.
- [ ] Return paginated session summaries rather than full session JSON where possible.
- [ ] Prefetch and cache the initial diff during provisioning; serve cached diff immediately and refresh in the background.
- [ ] Add stale-while-revalidate and single-flight behavior for GitHub branch/preflight calls.
- [ ] Pipeline stream-history and delta reads; cap replay size and paginate logs.
- [ ] Add SQLite `busy_timeout`, indexes, pagination, and a single-writer queue; verify concurrent snapshot creation.
- [ ] Move reaper scans off the request path and add jitter/backoff.
- [ ] Add metrics for Redis command latency, scan counts, SQLite lock waits, and diff cache hit rate.

**Acceptance:**

- [ ] No `scan_iter` over sessions remains in a user-facing request path.
- [ ] Session list p95 ≤ 150 ms at 100 sessions on the documented host.
- [ ] Health p95 ≤ 100 ms with 100 sessions.
- [ ] Cached diff p95 ≤ 200 ms; uncached diff p95 ≤ 4 s.
- [ ] Concurrent snapshot writes do not produce `database is locked`.
- [ ] Repeated branch-list requests produce at most one upstream GitHub call per cache window.

---

### S8 — Tap, Proxy, and Stream Overhead (P2)

**Why:** Every preview request and WebSocket frame passes through the tap. The tap must add observability without becoming the bottleneck.

**Files:** `apps/tap-sidecar/tap_proxy.py`, `apps/orchestrator/app/services/stream_service.py`, `apps/orchestrator/app/services/health_prober.py`, `traefik/*`.

**Tasks:**

- [ ] Batch Redis stream writes and use pipelining for capture events.
- [ ] Add a bounded queue and a drop policy for high-rate streams; never grow memory without limit.
- [ ] Sample or coalesce high-frequency WebSocket frames when capture volume exceeds a threshold.
- [ ] Avoid repeated JSON parse/serialize of large payloads; cap captured body size.
- [ ] Use HTTP keep-alive to upstreams and the edge where supported.
- [ ] Enable compression at the edge for text responses where safe; do not compress already-compressed bodies.
- [ ] Measure tap-added latency and CPU at 10, 100, and 500 requests/second.
- [ ] Add backpressure to the session WebSocket and close slow clients rather than buffering indefinitely.
- [ ] Ensure capture logging never includes auth headers, cookies, or secrets.

**Acceptance:**

- [ ] Tap-added p95 latency ≤ 15 ms at 100 req/s on the documented host.
- [ ] Tap memory stays bounded under a 10,000-frame burst.
- [ ] Slow WebSocket clients are disconnected or throttled without affecting other sessions.
- [ ] Capture redaction tests pass.
- [ ] Preview behavior is unchanged for ordinary apps.

---

### S9 — Admission Control, Queueing, and Warm Pools (P2)

**Why:** Speed under load is about queueing and fairness, not only single-session latency.

**Files:** `apps/orchestrator/app/main.py`, `apps/orchestrator/app/services/rate_limiter.py`, `apps/orchestrator/app/services/session_orchestrator.py`, `apps/orchestrator/app/config.py`, `docker-compose*.yml`.

**Tasks:**

- [ ] Add a build queue with priority classes and fair scheduling across users/sessions.
- [ ] Add per-user and per-session concurrent-build limits.
- [ ] Reserve capacity before cloning/building so a request cannot start work it will not be able to finish.
- [ ] Return a clear `429`/`503` with retry guidance when capacity is exhausted.
- [ ] Add an optional warm pool for the official demo repositories, built from pinned commits and refreshed on a schedule.
- [ ] Ensure warm-pool images never contain secrets and are clearly labeled trusted.
- [ ] Add a “prewarm this repo” admin action for demos and tests.
- [ ] Consider autoscaling build workers only after single-worker scheduling is efficient.

**Acceptance:**

- [ ] Ten simultaneous session creates do not starve a single user or exceed capacity.
- [ ] Queue wait p95 ≤ 30 s at the configured capacity; p95 ≤ 2 s when slots are free.
- [ ] Warm demo start p50 ≤ 10 s.
- [ ] Capacity is reserved atomically; no over-admission under concurrency.
- [ ] Warm-pool images are never used for a different commit without a rebuild.

---

### S10 — Performance CI, Load Tests, and Regression Gates (P1)

**Why:** A one-time optimization regresses without enforcement.

**Files:** `.github/workflows/`, `scripts/bench-*.sh`, `tests/`, `Makefile`, new `perf/`.

**Tasks:**

- [ ] Add a CI job that runs unit tests, type checks, lint, and a small benchmark subset on every pull request.
- [ ] Add a nightly benchmark on a stable self-hosted runner or documented host.
- [ ] Store benchmark JSON artifacts and compare against the committed baseline.
- [ ] Fail a PR when a critical metric regresses by more than 20% without an explicit waiver.
- [ ] Add load tests for session listing, health, diff, stream, and preview concurrency.
- [ ] Add a dashboard (Grafana, or a simple generated HTML report) for p50/p95 trends.
- [ ] Document how to reproduce a benchmark and how to update the baseline.
- [ ] Keep performance tests separate from security tests so failures are diagnosable.

**Acceptance:**

- [ ] CI reports the benchmark delta on each PR.
- [ ] A known regression (for example, reverting build dedupe) is caught by the gate.
- [ ] Nightly results are retained for at least 30 days.
- [ ] The benchmark host is documented and stable enough for comparisons.

---

## 6. Compatibility Workstream

### C0 — Compatibility Contract and Preflight Report (P0)

**Why:** Users should know whether a repository can run before waiting through a clone and build. “It failed after 4 minutes” is the wrong UX.

**Files:** `apps/orchestrator/app/main.py`, `apps/orchestrator/app/schemas.py`, `apps/orchestrator/app/services/detector.py`, `apps/web/src/components/RepoForm.tsx`, new compatibility service and UI panel.

**Tasks:**

- [ ] Add `POST /api/repos/inspect` (or extend preflight) returning a `CompatibilityReport`:
  - Provider, owner, repo, default branch, size, visibility.
  - Detected stack, build mode, languages, services, ports, and confidence.
  - Required env keys and whether they are hydrated or missing.
  - Detected backing services and whether they are supported.
  - Detected monorepo/app directories and ambiguity.
  - Unsupported features and the reason.
  - Suggested overrides.
  - Estimated build time band (cold/warm), if available.
- [ ] Show the report before launch, with a clear “Launch anyway” action.
- [ ] Add stable error codes and a machine-readable `unsupported_reasons` list.
- [ ] Add a `compatibility` field to the session so the UI can display what was detected.
- [ ] Add unit tests with fixtures for each support tier.
- [ ] Make the report fast: cache by repo + commit + detector version; do not clone the full repo if metadata can answer the question.

**Acceptance:**

- [ ] A supported repo shows a green report with detected services and ports.
- [ ] A DB-backed repo shows “requires PostgreSQL; supported” after C2, or “not yet supported” before C2.
- [ ] An unsupported repo shows a specific reason and suggested override.
- [ ] The report is available before a build starts.
- [ ] The report never leaks private repository contents to unauthorized users.

---

### C1 — Per-Session Overrides and `.branchbox.yml` v2 (P0)

**Why:** Detection will always guess wrong for some repositories. An override path unlocks many repos without writing new detectors.

**Files:** `apps/orchestrator/app/schemas.py`, `apps/orchestrator/app/main.py`, `apps/orchestrator/app/services/detector.py`, `apps/orchestrator/app/services/detectors/branchbox_yml.py`, `apps/orchestrator/app/services/builder.py`, `apps/orchestrator/app/services/sandbox_manager.py`, `apps/web/src/components/RepoForm.tsx`.

**Tasks:**

- [ ] Extend `CreateSessionRequest` with optional overrides:
  - `app_subdir`
  - `dockerfile_path`
  - `install_cmd`
  - `build_cmd`
  - `start_cmd`
  - `port` and `secondary_ports`
  - `health_path`
  - `resource_profile`
  - `env` (non-secret values; secret references handled separately)
  - `services` (name, command, cwd, port, priority, kind)
  - `backing_services`
- [ ] Validate all paths against the clone root; reject absolute paths, `..`, and symlink escapes.
- [ ] Validate command length, env key names, port ranges, and service counts.
- [ ] Persist overrides on the session and use them consistently in detection, build, startup, and health probing.
- [ ] Add `.branchbox.yml` v2 with the same fields plus `build`, `start`, `env`, `ports`, `healthcheck`, `backing_services`, `migrate_cmd`, and `seed_cmd`.
- [ ] Keep the strict schema: unknown keys return `422` with the exact unsupported key.
- [ ] Add an “Advanced” UI form with sensible placeholders and a “reset to detected values” action.
- [ ] Log the effective configuration and its source (`detected`, `repo config`, `session override`).

**Acceptance:**

- [ ] A repo in a subdirectory with a custom start command and port can be launched without modifying the repository.
- [ ] Invalid paths/commands return `422` before any clone or build.
- [ ] `.branchbox.yml` with an unknown key returns a clear error.
- [ ] Overrides are scoped to the session and cannot affect another session.
- [ ] The UI shows which values were overridden.

---

### C2 — Backing Services and Migrations (P0)

**Why:** The README advertises per-branch PostgreSQL, Redis, and MongoDB sidecars with migrations. The implementation does not exist. This is the single largest compatibility gap for real applications.

**Files:** new `apps/orchestrator/app/services/backing_services.py`, `apps/orchestrator/app/services/migrations.py`, `apps/orchestrator/app/services/detector.py`, `apps/orchestrator/app/services/sandbox_manager.py`, `apps/orchestrator/app/services/env_hydrator.py`, `apps/orchestrator/app/config.py`, Compose files, templates, tests.

**Tasks:**

- [ ] Define a backing-service model: `kind` (`postgres`, `mysql`, `redis`, `mongo`, optional `rabbitmq`, `minio`), image, version, port, health command, environment, resource profile, and volume policy.
- [ ] Detect required services from manifests, config files, and user overrides:
  - Node: `pg`, `postgres`, `mongoose`, `mongodb`, `redis`, `ioredis`, `mysql2`, `prisma` provider.
  - Python: `psycopg`, `asyncpg`, `sqlalchemy` URL, `pymongo`, `redis`, `mysqlclient`.
  - Compose service images.
- [ ] Create one sidecar per branch, attached only to that branch’s isolated network.
- [ ] Assign no host ports; expose only to the app container.
- [ ] Apply CPU, memory, PID, and disk limits.
- [ ] Run sidecars under the same runtime policy as the app (`runsc` when required) and as non-root where the image supports it.
- [ ] Use tmpfs or bounded volumes; never mount host paths.
- [ ] Wait for service health before starting migrations or the app.
- [ ] Inject connection variables: `DATABASE_URL`, `POSTGRES_*`, `MYSQL_*`, `REDIS_URL`, `MONGO_URL`, plus user-defined aliases.
- [ ] Rewrite `localhost`/`127.0.0.1` database URLs from `.env` files to the sidecar hostnames.
- [ ] Support `migrate_cmd` and `seed_cmd` with timeout, retries, logs, and a failed state.
- [ ] Add lifecycle cleanup on branch delete, session delete, idle expiry, and failed provisioning.
- [ ] Add capacity accounting for sidecars (max per branch/session/host).
- [ ] Add a branch-isolation test proving branch A cannot reach branch B’s database.
- [ ] Add a disk quota and retention policy for database data.
- [ ] Surface sidecar status in the service status bar and session API.
- [ ] Remove or clearly mark the README claims until this is implemented.

**Acceptance:**

- [ ] A Django/Flask app and a Node/Prisma app run against a per-branch PostgreSQL sidecar.
- [ ] Redis and MongoDB samples work.
- [ ] Migrations run once, before app start, and failures are visible.
- [ ] Branch A cannot resolve or connect to branch B’s database.
- [ ] Deleting a session removes its sidecars and data.
- [ ] Sidecar startup adds ≤ 10 s p50 to a DB-backed session with pre-pulled images.
- [ ] Capacity limits prevent sidecar runaway.
- [ ] No host port, host mount, or privileged mode is used.

---

### C3 — Language, Framework, and Runtime Version Coverage (P1)

**Why:** The current first-class detectors are concentrated on Node and Python. Other ecosystems fall back to Nixpacks, but the build environment and runtime model are not prepared for them.

**Files:** `apps/orchestrator/app/services/detector.py`, `apps/orchestrator/app/services/detectors/`, `apps/orchestrator/app/templates/`, `infra/templates/`, `apps/build-egress-proxy/proxy.py`, `apps/build-worker/worker.py`.

**Tasks:**

- [ ] Add detectors for:
  - Ruby: `Gemfile`, `Gemfile.lock`, `config/application.rb`, Rails.
  - PHP: `composer.json`, `artisan`, Laravel/Symfony.
  - Java/Kotlin: `pom.xml`, `build.gradle`, `build.gradle.kts`, Spring Boot.
  - .NET: `*.csproj`, `*.sln`, ASP.NET.
  - Elixir: `mix.exs`, Phoenix.
  - Deno/Bun: `deno.json`, `bun.lockb`, `bunfig.toml`.
  - Scala: `build.sbt`.
  - Dart/Flutter web: `pubspec.yaml`.
- [ ] Honor version files:
  - Node: `.nvmrc`, `.node-version`, `package.json#engines`.
  - Python: `.python-version`, `runtime.txt`, `pyproject.toml#requires-python`.
  - Go: `go.mod`.
  - Rust: `rust-toolchain.toml`.
  - Ruby: `.ruby-version`.
  - Java: `.sdkmanrc`, Maven compiler settings.
  - .NET: `global.json`.
  - Generic: `.tool-versions`, `mise.toml`.
- [ ] Map versions to base images; prewarm common majors or fetch on demand.
- [ ] Add system-package support through explicit config (`apt_pkgs`, `setup_cmd`) with an allowlist and cache.
- [ ] Ensure Nixpacks receives the right build/start commands and port; do not force `PORT=3000` when the framework uses another port.
- [ ] Add framework-specific start defaults where reliable (Rails `bin/rails server -b 0.0.0.0 -p $PORT`, Laravel `php artisan serve`, Spring Boot `java -jar`, .NET `dotnet run`/published DLL).
- [ ] Add a clear Tier B message when the ecosystem is recognized but not yet fully supported.
- [ ] Add one sample repo per new stack to the corpus.

**Acceptance:**

- [ ] One Rails, one Laravel, one Spring Boot, one .NET, and one Phoenix sample build and start.
- [ ] A repo pinning Node 20 uses Node 20, not the default 22.
- [ ] A repo pinning Python 3.11 uses Python 3.11.
- [ ] An unsupported version fails with a clear message, not a cryptic build error.
- [ ] System packages can be added without rebuilding a custom base image for every repo.

---

### C4 — Monorepos, Same-Language Multi-Service, and Compose Translation (P1)

**Why:** Many real repositories are not one app in the repository root. The current detector picks one Node package and one primary web port. Compose files are inspected but not executed.

**Files:** `apps/orchestrator/app/services/detector.py`, `apps/orchestrator/app/services/detectors/capabilities.py`, `apps/orchestrator/app/services/builder.py`, `apps/orchestrator/app/templates/Dockerfile.polyglot.j2`, `supervisord.conf.j2`, new `compose_translator.py`, web UI.

**Tasks:**

- [ ] Detect all application directories, not only the first `package.json`.
- [ ] Select a primary web app and additional workers/services; show them in the compatibility report.
- [ ] Support Node monorepos:
  - npm/pnpm/yarn workspaces.
  - Nx, Turborepo, and Lerna-style build/start commands.
  - Backend + frontend both running in one sandbox.
  - Per-app install/build directories and cache mounts.
- [ ] Support multiple Go/Rust binaries where they are separate services.
- [ ] Add a UI app selector when multiple apps are detected, with a sensible default.
- [ ] Translate a safe subset of Compose:
  - `image`, `build`, `command`, `entrypoint`, `environment`, `ports`, `depends_on`, `healthcheck`, `volumes` (bounded/tmpfs only).
  - Reject `privileged`, `network_mode: host`, host bind mounts, devices, cap_add, and unsupported drivers.
- [ ] Do not run Docker Compose inside the sandbox. Translate services into the existing supervisor/container model.
- [ ] Start backing services first, then migrations, then app services.
- [ ] Add tests for a Node backend + Node frontend and a Compose app + Postgres.

**Acceptance:**

- [ ] A Node/Node monorepo runs both services and exposes the primary preview.
- [ ] A Compose app + Postgres sample runs without Docker-in-Docker.
- [ ] Unsupported Compose features return a clear error and do not start a partially unsafe stack.
- [ ] The compatibility report lists every detected app/service and which one is primary.
- [ ] The user can choose a different app directory without committing config.

---

### C5 — Build Ecosystem, Egress Allowlist, and System Dependencies (P1)

**Why:** Tier B builds fail even when Nixpacks can detect the language because the egress proxy does not allow their package registries.

**Files:** `apps/build-egress-proxy/proxy.py`, `apps/build-worker/worker.py`, `apps/orchestrator/app/services/detector.py`, `apps/orchestrator/app/templates/`, docs.

**Tasks:**

- [ ] Add allowlist entries for:
  - Maven Central and plugin repositories.
  - NuGet.
  - RubyGems.
  - Packagist.
  - Hex.
  - pub.dev.
  - Ubuntu/Debian archives used by common base images.
  - GitHub release assets and container registries already used.
- [ ] Make the allowlist ecosystem-aware: only add registries required by the detected stack, not a global “all package managers” list.
- [ ] Add DNS/IP re-validation on redirects and keep blocking private/link-local ranges.
- [ ] Add a caching package proxy where feasible to avoid repeated downloads and to make builds deterministic.
- [ ] Add checksum verification for downloaded toolchains.
- [ ] Add `apt_pkgs`/`setup_cmd` support with a bounded package list and cached layers.
- [ ] Add a test that an unapproved host is still blocked after the allowlist expansion.
- [ ] Document which ecosystems are allowed and why.

**Acceptance:**

- [ ] Java/Maven, .NET/NuGet, Ruby/RubyGems, PHP/Composer, and Elixir/Hex sample builds succeed through the proxy.
- [ ] `curl https://example.com` from a build still fails.
- [ ] A build cannot reach Redis, the orchestrator, the tap, or branch networks.
- [ ] Allowlist changes are covered by tests and review.

---

### C6 — Runtime Compatibility (P1)

**Why:** A repo can build successfully and still fail because of binding, health, timeout, writable-path, resource, or HTTPS assumptions.

**Files:** `apps/orchestrator/app/services/sandbox_manager.py`, `apps/orchestrator/app/services/health_prober.py`, `apps/orchestrator/app/services/env_hydrator.py`, `apps/orchestrator/app/config.py`, `apps/orchestrator/app/templates/branchbox-entry.sh.j2`, `apps/tap-sidecar/tap_proxy.py`.

**Tasks:**

- [ ] Detect loopback-only binds and report them clearly; provide an override or a safe `socat` forwarding mechanism where feasible.
- [ ] Add configurable health checks:
  - Path, method, expected status codes, timeout, interval, retries.
  - TCP-only health checks.
  - “Any HTTP < 500” default.
  - Per-service health checks.
- [ ] Per-session/per-repo startup timeout override, with a safe maximum.
- [ ] Add resource profiles: `small`, `standard`, `large`, `ml`, with auto-selection based on stack and explicit override.
- [ ] Support nested and custom writable paths; detect common writes to `$HOME`, `/var/cache`, `/tmp`, and configured paths.
- [ ] Add optional persistent volumes only where the product explicitly supports them; otherwise keep ephemeral behavior clear.
- [ ] Set and forward `X-Forwarded-Proto`, `X-Forwarded-Host`, and `X-Forwarded-For` correctly so HTTPS-requesting apps and secure cookies work behind the proxy.
- [ ] Support apps that redirect HTTP to HTTPS by documenting the required proxy behavior; do not silently break previews.
- [ ] Add per-service port and secondary-route support for multi-port apps.
- [ ] Add tests for 401/403 health responses, long boot, loopback bind, custom writable path, and 2 GB profile.

**Acceptance:**

- [ ] A health endpoint returning 401 is accepted as “up.”
- [ ] A repo with a 180 s boot can be configured to succeed.
- [ ] A loopback-only app gets an actionable error and, where enabled, a working forwarder.
- [ ] An app writing to a configured nested path does not hit `EROFS`.
- [ ] A large/ML app can use the `large`/`ml` profile without changing global defaults.
- [ ] HTTPS-aware apps see the correct forwarded scheme.

---

### C7 — Private Repositories, Submodules, LFS, and Provider Abstraction (P2)

**Why:** Today the product is public-GitHub-only and shallow-clones without submodules or LFS. That excludes many real repositories.

**Files:** `apps/orchestrator/app/services/github_service.py`, `apps/orchestrator/app/services/security_policy.py`, `apps/orchestrator/app/services/session_orchestrator.py`, new provider modules, auth/session models.

**Tasks:**

- [ ] Add a provider interface: `validate_url`, `preflight`, `list_branches`, `clone_url`, `fetch_commit`, `auth`.
- [ ] Implement GitHub App or OAuth installation tokens for private repositories.
- [ ] Store tokens encrypted/short-lived; never write them to the clone, logs, build context, or session JSON.
- [ ] Add authorization checks: a user can only use a token/installation they own or are permitted to use.
- [ ] Add submodule support:
  - Validate submodule URLs against the same SSRF policy.
  - Fetch submodules only when explicitly enabled.
  - Bound depth, count, and total size.
  - Redact credentials in logs.
- [ ] Add Git LFS support:
  - Opt-in per session/repo.
  - Size and file-count limits.
  - Skip LFS by default for speed.
- [ ] Add GitLab/Bitbucket/self-hosted provider stubs only if the product needs them; otherwise document the limitation.
- [ ] Add sparse checkout for very large repos.
- [ ] Increase or make configurable the 5-level/3,000-file detector scan for monorepos.
- [ ] Add tests for a private repo, a submodule, and an LFS file.
- [ ] Ensure private repo content never enters a shared compatibility cache.

**Acceptance:**

- [ ] A user can launch a private repository they are authorized to access.
- [ ] Tokens never appear in build logs, clone directories, image layers, or API responses.
- [ ] Submodule URLs cannot reach private/internal hosts.
- [ ] LFS files are fetched only when requested and within limits.
- [ ] Unauthorized users cannot enumerate private repo metadata.

---

### C8 — Failure Diagnostics and Recovery UX (P1)

**Why:** Compatibility work will still produce failures. The difference between a good product and a frustrating one is whether the failure is actionable.

**Files:** `apps/orchestrator/app/main.py`, `apps/orchestrator/app/schemas.py`, `apps/orchestrator/app/services/session_orchestrator.py`, web components, `scripts/`.

**Tasks:**

- [ ] Define an error taxonomy with stable codes:
  - `repo_not_found`, `repo_private`, `repo_too_large`, `unsupported_provider`.
  - `unsupported_stack`, `unsupported_version`, `ambiguous_app`.
  - `missing_env`, `missing_backing_service`, `unsupported_compose_feature`.
  - `build_failed`, `dependency_failed`, `egress_blocked`.
  - `startup_failed`, `port_not_found`, `health_timeout`, `loopback_bind`.
  - `quota_exceeded`, `capacity_exceeded`, `build_timeout`.
- [ ] Include the failing stage, a short reason, the relevant log tail, and a suggested next action.
- [ ] Add “Retry with overrides” and “Copy diagnostics” actions.
- [ ] Show a stage timeline (clone → detect → queue → build → start → ready) with elapsed time.
- [ ] Distinguish user-fixable failures from platform failures.
- [ ] Add tests for each error code and UI state.
- [ ] Never expose raw exception text, host paths, secrets, or internal URLs.

**Acceptance:**

- [ ] Every failure in the corpus maps to a known error code.
- [ ] The UI explains what to change, not just that something failed.
- [ ] Logs are available without a terminal.
- [ ] Retry with overrides works without recreating the session from scratch.
- [ ] No sensitive data appears in diagnostics.

---

### C9 — Repository Corpus and Compatibility Matrix (P0/P1)

**Why:** “Can it run all repos?” is only answerable with a measured corpus.

**Files:** new `compat/corpus.yml`, `scripts/run-compat-corpus.sh`, CI workflow, `COMPATIBILITY.md`.

**Tasks:**

- [ ] Build a corpus of 30–50 repositories across:
  - Node/Express, Next.js, Vite, Astro.
  - Python/FastAPI, Flask, Django, Streamlit, Gradio.
  - Go, Rust, C/MQTT, static HTML, native Dockerfile.
  - Monorepo frontend + backend.
  - Compose app + PostgreSQL/Redis.
  - Ruby/Rails, PHP/Laravel, Java/Spring, .NET, Elixir/Phoenix.
  - WebSocket app, long-boot app, loopback-only app (expected override/known limitation).
  - Private repo, submodule, LFS (when C7 lands).
- [ ] Store expected metadata per repo: tier, stack, services, port, health path, timeout, branch, known limitations.
- [ ] Run nightly and on demand; record build/start/preview success and stage timings.
- [ ] Publish a compatibility matrix with:
  - Status, last run, commit, failure code.
  - Tier, stack, services, notes.
- [ ] Add regression alerts when a previously passing repo fails.
- [ ] Keep the corpus diverse but bounded; do not let it become a multi-hour CI job.
- [ ] Use pinned commits where possible for determinism; refresh intentionally.

**Acceptance:**

- [ ] The corpus runs unattended and produces a machine-readable report.
- [ ] Tier A pass rate is 100%; Tier B is ≥ 70%; every failure has an error code.
- [ ] A regression in a supported repo is visible within one nightly run.
- [ ] The public matrix is generated from the same data, not handwritten.
- [ ] Corpus runtime is documented and bounded.

---

### C10 — Documentation Truth-Up and Support Matrix (P1)

**Why:** The README currently promises backing services, migrations, environment variables, and files that do not exist. That erodes trust and causes support burden.

**Files:** `README.md`, `COMPATIBILITY.md`, `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, API docs, `.env.example`, `.env.prod.example`.

**Tasks:**

- [ ] Replace “Universal Compatibility Engine” with a support-tier matrix that links to the corpus.
- [ ] Remove or mark as planned:
  - Backing services and migrations until C2 lands.
  - `ENABLE_EPHEMERAL_SERVICES`, `MAX_SIDECARS_PER_BRANCH` until implemented.
  - Localhost DB URL rewriting until C2 lands.
  - Database image pulls in `prewarm-cache.sh` until implemented.
- [ ] Document per-session overrides and `.branchbox.yml` v2.
- [ ] Document performance budgets and how to benchmark.
- [ ] Document known limitations: loopback binds, GPU, Windows, privileged Compose, external credentials, monorepo ambiguity.
- [ ] Generate the API reference from OpenAPI.
- [ ] Add a “what changed in Plan 2” changelog entry.
- [ ] Ensure every feature claim links to code or a test.

**Acceptance:**

- [ ] No README claim is unsupported by implementation or an explicit “planned” label.
- [ ] The compatibility matrix is the source of truth for supported stacks.
- [ ] A new contributor can run the benchmark and corpus from the docs.
- [ ] The license and security policy are present and correct.

---

## 7. Cross-Cutting Workstream (X)

### X1 — Security Regression Gates

- [ ] Add tests that every new route requires auth and ownership.
- [ ] Add tests that build dedupe cannot cross users/sessions with secrets.
- [ ] Add tests that compatibility overrides cannot escape the clone root or execute arbitrary host commands.
- [ ] Add tests that backing services have no host ports/mounts.
- [ ] Add tests that private-repo tokens never enter logs or images.
- [ ] Make `security-audit.sh` part of CI.
- [ ] Review the preview iframe sandbox (`allow-scripts allow-same-origin`) and move to a separate registrable domain or remove `allow-same-origin` where possible.

### X2 — Test Strategy

- [ ] Unit tests for detectors, overrides, backing-service detection, version parsing, and error mapping.
- [ ] Integration tests for session lifecycle, build dedupe, image cache, backing services, migrations, and cleanup.
- [ ] Performance tests from S10.
- [ ] Compatibility corpus from C9.
- [ ] Frontend component tests and Playwright smoke tests.
- [ ] Load tests for API, WebSocket, and tap.
- [ ] Flaky-test policy: quarantine and fix within one sprint.

### X3 — Observability and Operations

- [ ] Structured JSON logs with request/session/instance/stage IDs.
- [ ] Metrics: build queue, build duration, dedupe/cache hits, startup stages, diff latency, WS drops, tap CPU/latency, DB sidecar health, disk usage, reaper actions.
- [ ] Dashboards for performance and compatibility.
- [ ] Alerts for failed builds, disk pressure, Redis errors, sidecar failures, and corpus regressions.
- [ ] Readiness/liveness endpoints for orchestrator, build worker, tap, and backing services.
- [ ] Graceful shutdown for in-flight builds and sessions.

### X4 — Documentation and Release Hygiene

- [ ] README/COMPATIBILITY updates from C10.
- [ ] Per-release performance and compatibility report.
- [ ] Rollback instructions for new caches, sidecars, and warm pools.
- [ ] Changelog entries for every user-visible change.

---

## 8. Milestones and Sequencing

### Milestone 0 — “Trust the baseline” (3–5 days)

- [ ] Review and commit the uncommitted remediation work.
- [ ] Run `make test`, `make lint`, `make typecheck`, `make smoke`, and the security audit.
- [ ] Add CI for the existing tests.
- [ ] Add S0 instrumentation and a baseline report.
- [ ] Confirm the build worker, Docker proxy, Redis ACL, tap, and snapshot paths work end to end.
- [ ] Resolve any regressions before starting optimization.

**Exit criteria:** a clean, committed baseline with reproducible tests and a performance baseline.

### Milestone 1 — “Fast feedback and correctable detection” (1–2 weeks)

- [ ] S1 build dedupe and adaptive concurrency.
- [ ] S2 prewarm verification and fix.
- [ ] C0 compatibility preflight.
- [ ] C1 overrides and `.branchbox.yml` v2.
- [ ] C5 egress allowlist and system dependencies (first pass).
- [ ] S6 frontend lazy-loading and bundle budget.
- [ ] Quick-win docs corrections.

**Exit criteria:** a user can launch a repo in a subdirectory with a custom start command and port; repeat builds are deduped; the UI shows a preflight report.

### Milestone 2 — “Compatibility core” (2–3 weeks)

- [ ] C2 backing services and migrations.
- [ ] C3 language/version coverage (Rails, Laravel, Spring, .NET, Phoenix).
- [ ] C4 monorepo and Compose translation.
- [ ] S3 clone cache.
- [ ] S5 startup parallelism.
- [ ] C8 error taxonomy and diagnostics.
- [ ] C9 corpus v1 (15–20 repos).

**Exit criteria:** DB-backed apps, Node/Node monorepos, and the first Tier B stacks run; the corpus reports pass/fail by tier.

### Milestone 3 — “Speed hardening” (2 weeks)

- [ ] S4 build context/image delivery.
- [ ] S7 API/Redis/SQLite hot paths.
- [ ] S8 tap/stream overhead.
- [ ] S9 admission control and warm pool.
- [ ] S10 performance CI.
- [ ] C6 runtime compatibility.
- [ ] C9 corpus expansion to 30–50 repos.

**Exit criteria:** performance budgets are met or explicitly waived; regressions are caught in CI; the corpus is stable.

### Milestone 4 — “Broad compatibility and launch readiness” (2 weeks)

- [ ] C7 private repos, submodules, LFS.
- [ ] C10 docs and compatibility matrix.
- [ ] X1–X4 complete.
- [ ] Nightly benchmarks and corpus running for two consecutive weeks.
- [ ] Rollback rehearsed.

**Exit criteria:** Tier A 100%, Tier B ≥ 70%, performance budgets stable, docs accurate, security audit green.

---

## 9. Dependency Graph

```text
M0 baseline + S0 instrumentation
   |
   +--> S1 build dedupe/queue
   |       |
   |       +--> S2 prewarm/cache
   |       |       |
   |       |       +--> S4 context/image delivery
   |       |
   |       +--> S9 admission/warm pool
   |
   +--> C0 preflight
   |       |
   |       +--> C1 overrides
   |       |       |
   |       |       +--> C2 backing services
   |       |       +--> C3 language/version
   |       |       +--> C4 monorepo/compose
   |       |       +--> C6 runtime compatibility
   |       |
   |       +--> C9 corpus
   |
   +--> S3 clone cache
   +--> S5 startup parallelism
   +--> S6 frontend responsiveness
   +--> S7 API/Redis/SQLite
   +--> S8 tap/stream
   +--> C5 build egress
   +--> C7 private/submodules/LFS
   +--> C8 diagnostics
   +--> C10 docs
   |
   +--> S10 performance CI
   +--> X1 security gates
   +--> X2 tests
   +--> X3 observability
```

Notes:

- C0 and C1 should land before C2/C3/C4 so every new compatibility feature has a place to report status and a way to override detection.
- S0 must land before any performance claims.
- S1 should precede S2 tuning: deduplication and queueing often produce larger wins than cache tuning.
- C2 (backing services) is the largest compatibility unlock and should not wait for every language detector.
- C7 (private repos) can land later; it does not block public-repo compatibility.
- C9 should start early with a small corpus and grow; waiting for a perfect corpus delays feedback.

---

## 10. Verification Matrix

| Area | Verification | Target |
| :--- | :--- | :--- |
| Cold start | Node demo, no cache | p50 ≤ 60 s, p95 ≤ 120 s |
| Warm start | Node demo, prewarmed base + deps | p50 ≤ 20 s, p95 ≤ 40 s |
| Branch add | Second/third branch | p50 ≤ 45 s, p95 ≤ 90 s |
| Restart | Running branch restart | p50 ≤ 12 s, p95 ≤ 25 s |
| Build dedupe | 3 branches, same commit | Exactly 1 build |
| Prewarm | Build worker resolves base image | `FROM branchbox-base-*` succeeds |
| Clone cache | 3 branches, same repo | Faster than 3 cold clones; no stale force-push |
| Image delivery | 500 MB image | No full in-memory buffer; ≥ 30% improvement or documented |
| API | Session list, 100 sessions | p95 ≤ 150 ms |
| Health | 100 sessions | p95 ≤ 100 ms |
| Diff | Cached / uncached | p95 ≤ 200 ms / ≤ 4 s |
| WS | Reconnect | First event ≤ 500 ms |
| Frontend | Initial route JS | ≤ 300 KB gzip; Monaco/xterm lazy |
| Tap | 100 req/s | Added p95 ≤ 15 ms; bounded memory |
| Preflight | Supported/unsupported repos | Correct report before build |
| Overrides | Subdir + start + port | Launch without repo changes |
| Backing services | Postgres/Redis/Mongo samples | Build, migrate, start, isolate, clean up |
| Languages | Rails/Laravel/Spring/.NET/Phoenix | Build and start; version honored |
| Monorepo | Node + Node | Both services run |
| Compose | App + DB | Translated safely; no Docker-in-Docker |
| Egress | Maven/NuGet/RubyGems/Packagist/Hex | Builds succeed; unapproved host blocked |
| Private repo | GitHub App/OAuth | Authorized launch; token never leaked |
| Submodules/LFS | Opt-in | Fetch within limits; no SSRF |
| Diagnostics | Each error code | Actionable message + next action |
| Corpus | Nightly | Tier A 100%, Tier B ≥ 70%, failures coded |
| Security | Regression suite | No auth/isolation regressions |
| Docs | Claims vs code | Every claim supported or marked planned |

---

## 11. Risks and Mitigations

| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| Build dedupe leaks secrets or cross-user code | Critical | Key only on code/config; never include hydrated secrets; scope images by repo/commit; test cross-user isolation |
| Prewarmed image missing in BuildKit causes failures | High | Verify and fail open to cold base; local registry/import; explicit log |
| Parallel builds exhaust RAM/CPU | High | Adaptive concurrency, resource-aware queue, per-session limits, OOM tests |
| Image registry/cache grows without bound | Medium | Quotas, TTL, reaper integration, metrics |
| Backing services add attack surface | High | Isolated network, no host ports/mounts, runsc, non-root, resource limits, tests |
| Compose translation misinterprets a service | High | Support a strict safe subset; reject unknown/unsafe keys; no Docker-in-Docker |
| Language detectors guess wrong | Medium | Preflight report, confidence, overrides, corpus |
| Private repo tokens leak | Critical | Short-lived tokens, encryption, redaction, no clone persistence, audit tests |
| Corpus is flaky and ignored | Medium | Pin commits, retries with classification, stable host, nightly trend |
| Performance work undermines isolation | Critical | Security regression gates; benchmark on the real hardened path |
| Documentation drifts again | Medium | Docs are part of each task’s definition of done; compatibility matrix generated |
| Warm pools serve stale code | Medium | Pin commits; invalidate on change; label trusted; never use for arbitrary repos |
| User-supplied overrides execute unsafe commands | High | Overrides are already trusted code execution inside the sandbox; still validate paths/lengths, never run on host, log effective config |
| Compatibility claims outrun reality | Medium | Tier matrix, corpus, explicit “planned” labels |

---

## 12. Rollback Strategy

Feature flags or environment switches for each risky optimization:

- `BUILD_DEDUPE_ENABLED` — disable to return to per-branch builds.
- `BUILD_CACHE_REGISTRY` — disable registry path and use the old image-load path.
- `PARALLEL_BUILDS` / `MAX_CONCURRENT_BUILDS` — reduce to 1 without code changes.
- `BACKING_SERVICES_ENABLED` — disable sidecars and return to app-only sessions.
- `COMPOSE_TRANSLATION_ENABLED` — disable translation and show “unsupported.”
- `SESSION_OVERRIDES_ENABLED` — disable advanced overrides if validation issues appear.
- `WARM_POOL_ENABLED` — disable prebuilt demo images.
- `PRIVATE_REPOS_ENABLED` — disable provider tokens.
- `PERF_BUDGET_ENFORCEMENT` — report-only mode while calibrating.

Rollback rules:

- Keep the old build path available until the new path passes the security audit and corpus.
- Keep prewarmed images optional; missing prewarms must never fail a build.
- Keep backing-service data ephemeral until persistence semantics are explicit.
- Revert a performance change if it weakens isolation, even if it is faster.
- Revert a compatibility detector if it misclassifies more repos than it fixes; overrides are safer than bad guesses.

---

## 13. Open Decisions

1. **Target corpus:** which 30–50 repositories define “supported”? Choose repos the team can run reliably, not only famous ones.
2. **Performance SLOs:** what host shape and cache state define the published budgets? Desktop, 4 vCPU/8 GB, or production VPS?
3. **Backing-service scope:** PostgreSQL only first, or PostgreSQL + Redis + MongoDB from day one? MySQL and RabbitMQ later?
4. **Compose depth:** translate only app + supported backing services, or attempt broader service graphs?
5. **Private repositories:** GitHub App, OAuth, or personal access tokens? Is this in the first release?
6. **Warm demos:** is a trusted prebuilt demo image acceptable, and how is it invalidated?
7. **Registry:** local registry, external registry, or BuildKit-only cache?
8. **Tier B commitment:** which non-Node/Python stacks get first-class support first?
9. **Persistence:** are backing-service volumes ever persistent, or always ephemeral?
10. **“Supported” definition:** is it build + start + preview, or also migrations, WebSockets, and a specific health check?

These decisions should be resolved before the corresponding milestone, not necessarily before Phase 0.

---

## 14. Definition of Done

A task is done only when:

- [ ] The implementation is merged with tests.
- [ ] The acceptance criteria above pass.
- [ ] Security and isolation tests still pass.
- [ ] Performance impact is measured against the baseline.
- [ ] Failure paths have a stable error code and a useful message.
- [ ] The compatibility report reflects the new behavior.
- [ ] Documentation is updated.
- [ ] CI is green.
- [ ] A rollback path exists.

Plan 2 is done when:

- [ ] Tier A compatibility is 100% on the corpus and Tier B is ≥ 70%.
- [ ] Cold and warm start budgets are met or explicitly waived with data.
- [ ] Branch add, restart, diff, API, WS, and frontend budgets are met.
- [ ] Backing services and migrations work with branch isolation.
- [ ] Overrides let users run repos that detection cannot classify.
- [ ] The corpus and compatibility matrix run nightly.
- [ ] Private repos, submodules, and LFS are either supported or explicitly out of scope.
- [ ] Documentation matches the implementation.
- [ ] The security audit and regression suite are green.

---

## Appendix A — Compatibility Corpus Manifest (Example)

```yaml
# compat/corpus.yml
- id: node-express
  repo: https://github.com/render-examples/express-hello-world
  branch: main
  tier: A
  stack: node
  expected_port: 3000
  health: /
  timeout_seconds: 120

- id: node-next
  repo: https://github.com/vercel/next.js
  branch: canary
  subdir: examples/hello-world
  tier: A
  stack: nextjs
  expected_port: 3000
  health: /
  timeout_seconds: 180

- id: python-fastapi
  repo: https://github.com/tiangolo/fastapi
  branch: master
  subdir: docs_src/first_steps
  tier: A
  stack: python
  expected_port: 8000
  health: /
  timeout_seconds: 180

- id: compose-postgres
  repo: https://github.com/example/compose-postgres-app
  branch: main
  tier: A
  stack: compose
  backing_services: [postgres]
  health: /healthz
  timeout_seconds: 240

- id: rails-blog
  repo: https://github.com/example/rails-blog
  branch: main
  tier: B
  stack: ruby
  backing_services: [postgres]
  health: /
  timeout_seconds: 300

- id: loopback-only
  repo: https://github.com/example/loopback-app
  branch: main
  tier: C
  stack: node
  expected_failure: loopback_bind
```

The manifest should be reviewed like code. Every entry needs an owner, a pinned commit or branch policy, and a reason for being in the corpus.

---

## Appendix B — Override Contract and `.branchbox.yml` v2 (Example)

### Session request overrides

```json
{
  "repo_url": "https://github.com/example/monorepo",
  "branches": ["main", "feature/x"],
  "app_subdir": "apps/web",
  "build_cmd": "pnpm install --frozen-lockfile && pnpm --filter web build",
  "start_cmd": "pnpm --filter web start",
  "port": 3000,
  "health_path": "/healthz",
  "resource_profile": "standard",
  "env": {
    "NODE_ENV": "production"
  },
  "backing_services": ["postgres"]
}
```

### `.branchbox.yml` v2

```yaml
version: 2
resource_profile: standard

build:
  install_cmd: pnpm install --frozen-lockfile
  build_cmd: pnpm --filter web build
  system_packages: []

services:
  - name: web
    cmd: pnpm --filter web start
    cwd: /app/apps/web
    port: 3000
    primary_web: true
    health_path: /healthz
    env:
      NODE_ENV: production

  - name: worker
    cmd: pnpm --filter worker start
    cwd: /app/apps/worker
    priority: 30

backing_services:
  - kind: postgres
    version: "16"
    migrate_cmd: pnpm --filter web db:migrate
    seed_cmd: pnpm --filter web db:seed

healthcheck:
  path: /healthz
  timeout_seconds: 180
```

Requirements:

- Unknown keys return `422` with the key name.
- Paths are relative to the repository root and cannot escape it.
- Commands run only inside the sandbox, never on the host.
- Secrets are not stored in `.branchbox.yml`; use session secret references.
- `backing_services` must match the supported service kinds and versions.

---

## Appendix C — Performance Budget Worksheet

Fill this in after S0. Keep the raw JSON alongside the plan.

| Metric | Baseline p50 | Baseline p95 | Target p50 | Target p95 | Current | Status |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| Preflight | | | | | | |
| Clone | | | | | | |
| Detect | | | | | | |
| Build queue | | | | | | |
| Build | | | | | | |
| Image delivery | | | | | | |
| Container start | | | | | | |
| Tap/route ready | | | | | | |
| First preview | | | | | | |
| WS connected | | | | | | |
| Diff cached | | | | | | |
| Diff uncached | | | | | | |
| Session list (100) | | | | | | |
| Health (100) | | | | | | |
| Restart | | | | | | |
| Branch add | | | | | | |
| Initial JS (gzip) | | | | | | |

Host shape: `________________`  
Cache state: `cold / base-warm / deps-warm / image-cached`  
Repo/commit: `________________`  
Run count: `________________`

---

## Appendix D — Quick-Win Checklist (First Two Weeks)

These are the highest-return, lowest-risk items if the team wants visible progress before the larger workstreams:

- [ ] Commit and verify the existing remediation work; add CI.
- [ ] Add S0 timing to the session lifecycle and a `bench-startup.sh`.
- [ ] Verify prewarmed images are visible to the build worker; fail open if not.
- [ ] Add build dedupe for identical repo + commit + config.
- [ ] Raise dev `MAX_CONCURRENT_BUILDS` from `1` to an adaptive value.
- [ ] Add C0 preflight and C1 overrides for subdir/start/port.
- [ ] Dynamically import Monaco; add a bundle budget.
- [ ] Replace health/session-list scans with counters/indexes.
- [ ] Add Maven, NuGet, RubyGems, Packagist, and Hex to the egress allowlist.
- [ ] Add a 10-repo compatibility smoke corpus.
- [ ] Fix README claims about backing services and unimplemented env vars.

These quick wins do not replace C2/C3/C4, but they make the system faster and more correct while the larger compatibility work is underway.

---

**End of Plan 2.**
