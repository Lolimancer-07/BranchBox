# branchbox

![Status](https://img.shields.io/badge/status-hardened_beta-0891B2?style=flat-square)
![Runtime](https://img.shields.io/badge/sandbox-gVisor_runsc-52525B?style=flat-square)
![Proxy](https://img.shields.io/badge/edge-Traefik_v3-52525B?style=flat-square)
![Stack](https://img.shields.io/badge/stack-FastAPI_|_Next.js_15_|_Redis_7-52525B?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-0891B2?style=flat-square)

**Paste any public GitHub repository URL. Boot multiple branches live in parallel. Diff code, UIs, and runtime behavior side by side.**

BranchBox is an ephemeral multi-branch GitHub live runner and runtime diffing platform. It automatically detects single-service and polyglot stacks, builds container images in an isolated BuildKit sandbox, runs each branch inside a gVisor (`runsc`) container with blocked egress, streams side-by-side browser previews, and computes real-time structural JSON, WebSocket, and latency diffs across branches.

---

## Core Capabilities

* **Parallel Multi-Branch Live Previews:** Select 1–3 branches of a public GitHub repository and boot each inside its own isolated internal container network behind live subdomains (`<branch>--<repo>-<id>.<PREVIEW_DOMAIN>`), rendered side by side in sandboxed preview iframes (`sandbox="allow-scripts allow-same-origin allow-forms"`).
* **Live Runtime Diffing Engine:** Transparent `branchbox-tap` sidecars intercept HTTP API responses and WebSocket frames—scrubbing sensitive headers/tokens before persistence, pruning volatile keys (`timestamp`, `uuid`, `uptime`), and highlighting structural field diffs, numeric deltas, and latency changes alongside **Monaco Editor** static Git diffs and synchronized **API Replay**.
* **Polyglot & Multi-Process Orchestration:** Compiles and supervises mixed-runtime repos inside `supervisord` containers with priority-ordered startup (`10` broker → `20` C binaries → `30` Python workers → `40` web UI) and tagged logs.
* **Runtime Auto-Detection & Env Hydration:** Supports native `Dockerfile`s, static HTML/SPA repos, Python (`pyproject.toml`, Poetry, `uv`, FastAPI, Flask, Django, Streamlit, Gradio), Node.js/Next.js/Vite, Go, and Rust, while parsing `.env.example` / `.env.sample` into runtime container env vars (without baking `.env` files into image layers).
* **Defense-in-Depth Control Plane & Sandbox Isolation:**
  * Authenticated control plane with HMAC-SHA256 signed `HttpOnly` session cookies (`__Host-branchbox_auth` on HTTPS), CSRF double-submit tokens (`X-CSRF-Token`), Bearer API tokens, and session-scoped short-lived WebSocket capability tokens.
  * Policy-enforcing `docker-proxy` (only runtime service mounting `/var/run/docker.sock`) rejects privileged containers, extra Linux capabilities, host namespaces, and unmanaged mutations.
  * Isolated BuildKit worker (`build-worker` + rootless `moby/buildkit`) running on an `internal: true` network routed exclusively through `build-egress-proxy` (allowlisted registries; private/RFC1918/metadata IPs blocked).
  * Runtime gVisor (`runsc`) branch containers with `cap_drop=ALL`, `no-new-privileges:true`, read-only OS rootfs, strict cgroup CPU/RAM/swap/PID limits, and `internal=true` networking.
* **Private-by-Default Snapshots:** Save Git diffs, redacted runtime deltas, and service metadata into SQLite with expiring retention and opt-in public share links (`?token=...`).

---

## System Architecture

```mermaid
flowchart TB
    Browser["Browser Workspace<br/>Next.js 15 + AuthGate + Monaco + Runtime Diff"]

    subgraph Control["Control Plane (branchbox-net / branchbox-build-ctrl)"]
        Traefik["Traefik v3 Edge Proxy<br/>Wildcard TLS + CSP Frame Policy"]
        Web["Next.js 15 UI"]
        API["FastAPI Orchestrator (appuser)<br/>No Docker Socket"]
        DockerProxy["Docker Policy Proxy<br/>Only Runtime Socket Holder"]
        Redis["Redis 7 (ACL Enforced)<br/>orchestrator vs narrow tap user"]
        SQLite[("SQLite<br/>Snapshots (Redacted)")]
    end

    subgraph BuildIso["Isolated Build Sandbox (internal=True)"]
        BuildWorker["Build Worker (Non-Root)"]
        BuildKit["Rootless BuildKitd"]
        EgressProxy["Allowlisted Build Egress Proxy"]
    end

    subgraph RuntimeIso["Per-Branch Runtime Isolation"]
        Tap["branchbox-tap (64 MB)<br/>branchbox-tap-edge + branchbox-tap-redis"]
        App["Branch Container (gVisor runsc)<br/>branchbox-iso-* (internal=True, No Egress)"]
    end

    Browser -->|HTTPS / WSS| Traefik
    Traefik -->|Web| Web
    Traefik -->|API / WS| API
    Traefik -->|Preview Host| Tap
    API -->|Policy-Checked HTTP| DockerProxy
    API -->|Build Context| BuildWorker
    BuildWorker --> BuildKit
    BuildKit -->|Registry Allowlist Only| EgressProxy
    Tap -->|Dynamic Upstream Port| App
    Tap -.->|ACL Scoped XADD / GET / SET| Redis
    API <--> Redis
    API <--> SQLite
```

---

## Supported Matrix & Non-Goals

| Feature | Status | Details |
| :--- | :--- | :--- |
| Static HTML / SPAs | Supported | Served via `nginx:alpine` on port `3000`. |
| Native `Dockerfile` | Supported | Built in isolated BuildKit worker; runtime still enforces `runsc`, RO rootfs, `cap_drop=ALL`, and internal net. |
| Python (Poetry / `uv` / pip) | Supported | FastAPI, Flask, Django, Streamlit, Gradio recipes + Nixpacks fallback. |
| Node.js / Next.js / Vite / Go / Rust | Supported | Native recipes + Nixpacks detection. |
| Polyglot `supervisord` Stacks | Supported | Multi-process orchestration via `.branchbox.yml` or heuristic directory detection. |
| Local SQLite State | Supported | Bound `tmpfs` mounts (`/app/data`, `/app/instance`, configurable `writable_paths`). |
| External Managed Postgres / Redis / Mongo / MySQL Sidecars | Supported (ephemeral) | Per-branch isolated sidecars on the branch network (Postgres, Redis, MongoDB, MySQL) with per-branch and host-wide capacity limits, container-name isolation, and status reporting. Apps may also declare backing services via `.branchbox.yml`. |
| Schema Migrations (`migrate_cmd` / `seed_cmd`) | Supported | Bounded `migrate`/`seed` command execution from validated `.branchbox.yml`/overrides or native Dockerfiles via `branchbox-entry.sh` / `docker exec`. |
| Safe-Subset Compose Translation | Supported | Security-safe Compose subset (build context, command, env, ports, working_dir) translated to supervisor services; host binds, privileged mode, `network_mode: host`, and app-to-app `depends_on` mark services unsupported. |
| Build Timing Metrics & Diagnostics | Supported | Stage timings (`clone`, `detect`, `queue`, `build`, `start`, `health_probe`, `running`) with JSON stage logging, error taxonomy, secret scrubbing, and `/api/system/metrics`. |

### `.branchbox.yml` Configuration Schema

`.branchbox.yml` is strictly validated (`extra="forbid"` — unsupported keys fail provisioning immediately with `invalid_config`):

```yaml
version: 2
resource_profile: polyglot_ml # standard | polyglot_ml
services:
  - name: api
    cmd: "uvicorn app.main:app --host 0.0.0.0 --port 8000"
    cwd: "."
    port: 8000
    priority: 30
  - name: web
    cmd: "npm run start"
    cwd: "frontend"
    port: 3000
    priority: 40
    is_primary_web: true
backing_services:
  - kind: postgres
    version: "16"
    database: branchbox
build:
  dockerfile: Dockerfile
  start_cmd: "sh -c 'sleep infinity'"
migrate_cmd: "python manage.py migrate"
seed_cmd: "python manage.py loaddata seed.json"
```

Migration commands are bounded (default 120s timeout, 2 retries, 5 attempts max) and run before the app process starts.

---

## Security Boundary & Snapshot Privacy

| Threat Vector | Mitigation |
| :--- | :--- |
| **Control-Plane Unauthorized Access / CSRF** | All `/api/*` and `/ws/*` operational routes require authentication (`HttpOnly` HMAC cookie + `X-CSRF-Token`, Bearer token, or `X-BranchBox-Admin-Key`). Origin checks enforce allowed origins on cookies and WebSocket handshakes before `accept()`. |
| **Container Breakout & Docker Socket Abuse** | Untrusted branch containers run under `runsc`, `cap_drop=ALL`, `no-new-privileges`, and RO rootfs. `orchestrator` never mounts `/var/run/docker.sock`; every Docker API call passes through `docker-proxy` policy validation. |
| **Build-Time Exfiltration / SSRF** | Builds execute inside `buildkitd` on an `internal: true` network reachable outbound only via `build-egress-proxy` (denying loopback/RFC1918/link-local targets). `.env*` files are never written to or kept in build contexts. |
| **Preview Origin Cookie / XSS Theft** | Production previews serve under a distinct `PREVIEW_DOMAIN` (default `preview.<BASE_DOMAIN>`) inside `sandbox="allow-scripts allow-same-origin allow-forms"` iframes without `allow-top-navigation` or `allow-popups`. |
| **Snapshot Data Exposure** | Snapshots default to `is_public: false` (owner-only), automatically redact auth headers/cookies/secrets/query tokens, expire after `SNAPSHOT_MAX_TTL_DAYS`, and require an explicit token URL + acknowledgment to share publicly. |

---

## Local Setup

### 1. Prerequisites
* Docker Engine + Docker Compose v2 plugin (`docker compose`)
* Git
* Optional: gVisor (`runsc`) via `sudo ./scripts/setup-gvisor.sh` (or use `./run.sh up --fallback` on workstations without gVisor)

### 2. Configure & Start
```bash
cp .env.example .env
# By default, BIND_ADDR=127.0.0.1 and ALLOW_INSECURE_LOCAL=true let loopback HTTP browsers
# sign in with "Continue in Local Dev Mode" or an AUTH_ACCESS_TOKEN.

# Optional: build pre-warmed base images + tap sidecar (does NOT pull external DB images)
./scripts/prewarm-cache.sh

# Build & launch the hardened stack (traefik, redis, docker-proxy, build-egress-proxy, buildkitd, build-worker, orchestrator, web)
./run.sh up
# Or without gVisor on local Linux hosts:
./run.sh up --fallback
```

* **Web UI (via Traefik):** `http://branchbox.localtest.me`
* **Direct Next.js UI:** `http://127.0.0.1:3002`
* **Liveness Probe:** `http://127.0.0.1:8000/health`

### 3. Developer Verification (`Makefile`)
```bash
make lint       # ruff check + eslint .
make typecheck  # mypy + tsc --noEmit
make test       # pytest + vitest run
```

---

## Production Deployment

1. Copy `.env.prod.example` to `.env.prod` and replace **every `CHANGE_ME_*` secret** (`AUTH_SECRET`, `AUTH_ACCESS_TOKEN`, `ADMIN_BYPASS_TOKEN`, `METRICS_TOKEN`, `BUILD_WORKER_TOKEN`, `REDIS_ORCHESTRATOR_PASSWORD`, `REDIS_TAP_PASSWORD`) with random secrets (`openssl rand -hex 32`). Ensure `ALLOW_INSECURE_LOCAL=false` and `EXPOSE_OPENAPI_DOCS=false`.
2. Provision the host and configure wildcard DNS (`@`, `*`, and `*.preview.<BASE_DOMAIN>` if split):
   ```bash
   sudo ./scripts/provision-vps.sh
   ./scripts/prewarm-cache.sh
   docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --build
   ```
3. Verify TLS, CSP headers, gVisor, auth gating, and snapshots:
   ```bash
   ADMIN_BYPASS_TOKEN="<your-admin-key>" ./scripts/verify-prod.sh your-domain.dev
   ```

---

## API & WebSocket Reference

### Authentication
| Method & Endpoint | Auth | Description |
| :--- | :--- | :--- |
| `GET /api/auth/config` | Public | Returns login modes (`passcode_enabled`, `allow_insecure_local`, `preview_domain`). |
| `POST /api/auth/login` | Public (rate-limited) | Sets signed `HttpOnly` auth cookie and returns `csrf_token`. |
| `POST /api/auth/logout` | Cookie / Bearer | Revokes token `jti` in Redis and clears cookie. |
| `GET /api/auth/me` | Required | Returns current principal identity and CSRF token. |
| `POST /api/auth/token` | Required | Issues a short-lived Bearer API token for CLI/scripts. |
| `POST /api/sessions/{id}/ws-token` | Owner / Admin | Issues a session-bound WebSocket capability token (`stream`, `terminal`). |

### Sessions, Diffs, Replay & Snapshots (Authenticated + Owner-Scoped)
| Method & Endpoint | Description |
| :--- | :--- |
| `GET /health` | Minimal public liveness probe (`status`, `redis`, `docker`, basic booleans). |
| `GET /api/system/health` | Detailed system health, active session/container counts, and disk telemetry (auth required). |
| `GET /api/system/metrics` | Counters & capacity metrics (`X-Metrics-Token` or admin). |
| `POST /api/repos/branches` | Validates a public GitHub URL and returns branches with ETag caching. |
| `POST /api/sessions` | Launches 1–3 branches (`{ repo_url, branches }`), enforcing hourly quota & active instance limits. |
| `GET /api/sessions` | Lists caller-owned sessions (all sessions for admin). |
| `GET /api/sessions/{id}` | Returns session status, sanitized instances (`terminal_available`), and service metadata. |
| `POST /api/sessions/{id}/compare` | Adds a comparison branch to an active session (enforces quota & capacity). |
| `POST /api/sessions/{id}/branches/{slug}/restart` | Mutex-guarded single-branch container/supervisor restart. |
| `POST /api/sessions/{id}/extend` | Extends idle TTL (capped at `SANDBOX_MAX_LIFETIME_MINUTES`). |
| `DELETE /api/sessions/{id}` | Tears down containers, tap sidecars, networks, and temporary clones. |
| `GET /api/sessions/{id}/logs` | Paginated log retrieval (`?after_seq=N&limit=M`). |
| `GET /api/sessions/{id}/diff` | Changed-file summary between `base_branch` and `compare_branch`. |
| `GET /api/sessions/{id}/diff/file` | Fetches original/modified file contents (symlink traversal protected). |
| `POST /api/sessions/{id}/replay` | Synchronized replay routed via Traefik + `Host` header across branches. |
| `GET /api/sessions/{id}/deltas` | Captured live HTTP/WS runtime deltas (`?diverged_only=true`). |
| `PUT /api/sessions/{id}/deltas/ignore-keys` | Updates volatile JSON keys excluded from diffing. |
| `POST /api/sessions/{id}/snapshot` | Saves private-by-default snapshot (`{ is_public, acknowledge_redaction }`) with secret redaction. |
| `GET /api/snapshots` | Paginated list of caller's saved snapshots. |
| `GET /api/snapshots/{snapshot_id}` | Loads snapshot (owner/admin auth OR public `?token=...` share token). |
| `DELETE /api/snapshots/{snapshot_id}` | Deletes a snapshot owned by caller. |
| `POST /api/snapshots/{snapshot_id}/relaunch` | Launches fresh sandboxes owned by caller from snapshot. |
| `WS /ws/sessions/{id}/stream` | Authenticated multiplexed stream supporting `?after_seq=` resume and `?token=` auth. |
| `WS /ws/sessions/{id}/terminal` | Authenticated interactive PTY terminal requiring `terminal` scope. |

---

## License

MIT License — see [LICENSE](./LICENSE).
