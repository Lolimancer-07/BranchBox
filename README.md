# branchbox

![Status](https://img.shields.io/badge/status-public_beta-0891B2?style=flat-square)
![Runtime](https://img.shields.io/badge/sandbox-gVisor_runsc-52525B?style=flat-square)
![Proxy](https://img.shields.io/badge/edge-Traefik_v3-52525B?style=flat-square)
![Stack](https://img.shields.io/badge/stack-FastAPI_|_Next.js_15_|_Redis_7-52525B?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-0891B2?style=flat-square)

**Paste any GitHub repository URL. Boot multiple branches live in parallel. Diff code, UIs, and runtime behavior side by side—with zero local installs.**

BranchBox is an ephemeral multi-branch GitHub live runner and runtime diffing platform. It automatically detects single-service and polyglot stacks, provisions isolated per-branch sandboxes with ephemeral databases and dynamic port routing, streams side-by-side interactive browser previews, and computes real-time structural JSON, WebSocket, and latency diffs across branches.

---

## Core Capabilities

* **Parallel Multi-Branch Live Previews:** Select 2–3 branches of any public GitHub repo and boot each inside its own isolated container network behind live subdomains (`<branch>--<repo>-<id>.<domain>`), rendered side by side in a resizable split-screen workspace.
* **Live Runtime Diffing Engine:** Transparent `branchbox-tap` sidecars intercept HTTP API responses and WebSocket/MQTT-over-WS frames without modifying target repo code—pruning volatile keys (`timestamp`, `uuid`, `uptime`) and highlighting structural field diffs, numeric deltas, and latency changes alongside **Monaco Editor** static Git diffs and synchronized **API Replay**.
* **Polyglot & Multi-Process Orchestration:** Automatically compiles and supervises mixed-runtime repos (for example, C telemetry simulators + Mosquitto MQTT brokers + Python/TensorFlow ML workers + Next.js dashboards like [`UAV_Digital_Twin` / PropulsionX](https://github.com/Lolimancer-07/UAV_Digital_Twin)) inside a single `supervisord`-managed sandbox.
* **Universal Compatibility Engine:** Supports native `Dockerfile`s, static HTML/SPA repos, modern Python (`pyproject.toml`, Poetry, `uv`, FastAPI, Flask, Django, Streamlit, Gradio), Node.js/Next.js/Vite, Go, Rust, automatic `.env.example` hydration, live listening-port auto-discovery, and per-branch ephemeral **PostgreSQL**, **Redis**, and **MongoDB** sidecars with automated schema migrations.
* **Defense-in-Depth Isolation:** Every untrusted branch container executes under **gVisor (`runsc`)** with `cap_drop=ALL`, read-only OS rootfs, strict CPU/RAM/swap/PID limits, and `internal=True` Docker networking that completely blocks outbound internet egress after build time.
* **Shareable Persistent Snapshots:** Freeze any session's Git diffs, captured runtime deltas, and service health into a permanent permalink (`/s/<snapshot_id>`) backed by SQLite, complete with one-click **Re-Launch Live Sandboxes**.

---

## System Architecture

```mermaid
flowchart TB
    Browser["Browser Workspace<br/>Next.js 15 + Monaco Diff + Runtime Diff"]

    subgraph Edge["Control Plane Network (branchbox-net)"]
        Traefik["Traefik v3 Edge Proxy<br/>Wildcard HTTPS/WSS + Iframe Unblock"]
        API["FastAPI Orchestrator<br/>Detector, Builder, Comparator, Reaper"]
        Redis["Redis 7<br/>Session State, Streams, Rate Limits"]
        SQLite[("SQLite<br/>Snapshots")]
    end

    subgraph IsoA["Isolated Network: branchbox-iso-A (internal=True, No Egress)"]
        TapA["branchbox-tap (64 MB)<br/>HTTP/WS Proxy + Dynamic Port"]
        AppA["Branch A Container (gVisor runsc)<br/>Read-Only Rootfs + supervisord"]
        DbA[("Ephemeral DBs (tmpfs)<br/>Postgres / Redis / Mongo")]
    end

    subgraph IsoB["Isolated Network: branchbox-iso-B (internal=True, No Egress)"]
        TapB["branchbox-tap (64 MB)<br/>HTTP/WS Proxy + Dynamic Port"]
        AppB["Branch B Container (gVisor runsc)<br/>Read-Only Rootfs + supervisord"]
        DbB[("Ephemeral DBs (tmpfs)<br/>Postgres / Redis / Mongo")]
    end

    Browser -->|HTTPS / WSS| Traefik
    Traefik -->|/ & /api & /ws| API
    Traefik -->|branch-a.*| TapA
    Traefik -->|branch-b.*| TapB

    TapA -->|Dynamic Port| AppA
    TapB -->|Dynamic Port| AppB
    AppA <-->|Private DNS| DbA
    AppB <-->|Private DNS| DbB

    TapA -.->|TapEvents & Heartbeat| Redis
    TapB -.->|TapEvents & Heartbeat| Redis
    API <--> Redis
    API <--> SQLite
```

### Tech Stack

| Layer | Technology | Responsibility |
| :--- | :--- | :--- |
| **Frontend Workspace** | Next.js 15 (App Router, TypeScript), Tailwind CSS, `@monaco-editor/react` | Split-screen live previews, Monaco Git diffs, Runtime Diff inspector, API Replay bar, and permanent snapshot viewer (flat `#FFFFFF` / `#F4F4F5` / `#0891B2` UI, zero gradients). |
| **Control Plane** | Python 3.12, FastAPI, Uvicorn, `docker-py`, `httpx`, `aiosqlite` | GitHub ingestion, stack/DB detection, BuildKit/Nixpacks builds, container & network lifecycle, live diff comparison, rate limiting, and TTL/disk GC. |
| **Edge Proxy** | Traefik v3 | Dynamic Docker-label routing, WebSocket/MQTT-WS passthrough, `X-Frame-Options` / `CSP` iframe-unblocking middleware, and Let's Encrypt ACME DNS-01 wildcard TLS. |
| **Tap Sidecar** | Python `aiohttp` (`branchbox-tap:latest`) | 64 MB transparent HTTP/WS proxy bridging `branchbox-net` and `branchbox-iso-*`, dynamic port retargeting, latency measurement, and Redis Stream tapping. |
| **Sandbox Runtime** | Docker Engine + BuildKit + Nixpacks + gVisor (`runsc` / `systrap`) | Zero-config image builds with pre-warmed base caches and user-space kernel isolation for untrusted code. |
| **State & Streaming** | Redis 7 + SQLite | Bounded Redis Streams (`MAXLEN ~ 500`) for logs and runtime events, sliding-window IP rate limits, and persistent snapshot storage. |

---

## Universal Compatibility Engine

### 1. Build-Mode Priority Chain
When a branch is cloned, `detector.py` selects the first matching build strategy:

1. **`.branchbox.yml` Override:** Explicit service, backing-DB, migration, and resource configuration in the repository root.
2. **Native `Dockerfile`:** Builds directly via BuildKit (parsing `EXPOSE` hints) while still enforcing all gVisor, egress, and cgroup guardrails at runtime.
3. **Static HTML Fast Path:** Serves pure `index.html` / `dist/` / `public/` repos via `nginx:alpine` on port `3000` with SPA fallback.
4. **Polyglot Supervisor (`supervisord`):** Automatically wires mixed repos (e.g., `frontend/` + `backend/`, or C + Mosquitto + Python ML + Next.js) inside one container with priority-ordered startup (`10` broker → `20` C binaries → `30` Python workers → `40` web UI) and tagged `[service]` logs.
5. **Expanded Single-Runtime Recipes / Nixpacks:** Native recipes for `pyproject.toml` (Poetry, `uv`, PEP 621), FastAPI, Flask, Django, Streamlit, Gradio, Node.js, Go (`go.mod`), and Rust (`Cargo.toml`).

### 2. Dynamic Port Auto-Discovery & `.env` Hydration
* **No Hardcoded `$PORT` Failures:** `health_prober.py` inspects `/proc/net/tcp` and `/proc/net/tcp6` inside the sandbox, excludes infrastructure ports (`1883`, `5432`, `6379`, `27017`), publishes the actual listening port to Redis (`branchbox:upstream_port:<instance_id>`), and `branchbox-tap` hot-retargets upstream traffic without restarting the container.
* **Automatic `.env` Hydration:** Copies `.env.example` / `.env.sample` → `.env`, fills placeholder secrets (`JWT_SECRET`, `SECRET_KEY`) with random hex strings, rewrites `localhost` DB URLs to private sidecar hostnames, and masks secrets in live logs.
* **gVisor-Safe Writable App State:** Preserves `read_only=True` on `/etc`, `/usr`, and `/bin` while mounting bounded `tmpfs` working directories so SQLite databases, Flask instance folders, and uploads work without privileged nested `overlayfs`.

### 3. Ephemeral Per-Branch Databases & Schema Migrations
When `backing_service_detector.py` detects Postgres, Redis, or MongoDB drivers/configs (while keeping SQLite-only repos on local `tmpfs`), `backing_service_manager.py` boots isolated, `tmpfs`-backed sidecars exclusively inside `branchbox-iso-<instance_id>`:

| Backing Service | Image | RAM Cap | `tmpfs` Storage | Private DNS Aliases | Injected Env Vars |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **PostgreSQL** | `postgres:16-alpine` | `192 MB` | `128 MB` | `postgres`, `postgresql`, `db`, `database` | `DATABASE_URL`, `POSTGRES_*`, `PG*` |
| **Redis** | `redis:7-alpine` | `64 MB` | In-memory (`48 MB`) | `redis`, `cache` | `REDIS_URL`, `REDIS_HOST`, `REDIS_PORT` |
| **MongoDB** | `mongo:7` | `256 MB` | `128 MB` | `mongo`, `mongodb` | `MONGODB_URI`, `MONGO_URI`, `MONGO_URL` |

Before the app starts, `migration_runner.py` executes detected schema migrations (**Prisma**, **Alembic**, **Django**, **Drizzle**, or raw `.sql` init files) in a one-shot `runsc` container (`60s` timeout) so each branch gets an isolated, migrated schema.

### Optional `.branchbox.yml` Override
Drop an optional `.branchbox.yml` in any repository root to declare exact startup, backing services, or seed commands:

```yaml
resource_profile: polyglot_ml # standard | polyglot_ml
backing_services:
  - postgres
  - redis
migrate_cmd: "alembic upgrade head"
seed_cmd: "python scripts/seed.py"
strict_migrations: false
services:
  - name: api
    cmd: "uvicorn app.main:app --host 0.0.0.0 --port 8000"
    port: 8000
    priority: 30
  - name: web
    cmd: "npm run start"
    cwd: "frontend"
    port: 3000
    priority: 40
    is_primary_web: true
```

---

## Security & Resource Governance Model

| Threat Vector | Enforcement Mechanism |
| :--- | :--- |
| **Host Kernel Escape** | Untrusted branch apps and migration containers run under **gVisor (`runsc --platform=systrap`)** user-space kernel with `cap_drop=["ALL"]` and `no-new-privileges:true`. |
| **Outbound Abuse / SSRF / LAN Scan** | Per-branch Docker networks (`branchbox-iso-*`) are created with `internal=True` (no default gateway, zero runtime internet egress, zero access to control-plane Redis or sibling branches). Pre-flight URL regex strictly allows `https://github.com/<owner>/<repo>` and rejects repos over `250 MB`. |
| **Filesystem Tampering** | `read_only=True` OS rootfs with bounded `tmpfs` mounts (`/tmp`, `/run`, `/workspace`, `/var/log/supervisor`). |
| **Fork Bombs & RAM Exhaustion** | Strict cgroup caps (`memswap_limit == mem_limit` prevents host swap thrashing): `standard` (`512 MB` / `0.5 vCPU` / `256 PIDs`) and `polyglot_ml` (`2 GB` / `2.0 vCPU` / `512 PIDs`), plus `60s` clone and `300s` build timeouts. |
| **Zombie Containers & Disk Bloat** | Activity-aware idle reaper (`15 min` idle TTL, `60 min` hard cap, extendable via `/extend`) + automated **75% disk garbage collector** pruning unused session images and BuildKit caches while protecting `branchbox.prewarmed=true` and official DB images. |
| **Public Beta Compute Abuse** | Redis sliding-window rate limiter (`5 sessions/hour/IP`), global `MAX_ACTIVE_SESSIONS` cap, and `X-BranchBox-Admin-Key` bypass for live demos. |

---

## Repository Structure

```text
branchbox/
├── docker-compose.yml                   # Local dev stack (Traefik *.localtest.me, Redis, API, Web)
├── docker-compose.prod.yml              # Production stack (ACME DNS-01 TLS, standalone Next.js, volumes)
├── .env.example / .env.prod.example     # Environment templates
├── traefik/
│   ├── traefik.yml                      # Local wildcard routing & WebSocket passthrough
│   └── traefik.prod.yml                 # Production HTTPS redirect, TLS 1.2+, Let's Encrypt DNS-01
├── infra/templates/                     # Pre-warmed base images (node20, python-ml, polyglot)
├── apps/
│   ├── tap-sidecar/                     # 64 MB aiohttp HTTP/WS transparent tap & dynamic port proxy
│   ├── orchestrator/                    # FastAPI control plane
│   │   └── app/
│   │       ├── main.py                  # REST & multiplexed WebSocket endpoints
│   │       ├── config.py / schemas.py   # Adaptive profiles, security caps, Pydantic models
│   │       ├── templates/               # supervisord.conf.j2, Dockerfile.polyglot.j2
│   │       └── services/
│   │           ├── github_service.py    # Validation, branch listing, shallow cloning
│   │           ├── security_policy.py   # SSRF guard, repo size limits
│   │           ├── detector.py          # Polyglot, static, Dockerfile & recipe detection
│   │           ├── env_hydrator.py      # .env.example hydration & localhost URL rewriting
│   │           ├── backing_service_detector.py
│   │           ├── backing_service_manager.py
│   │           ├── migration_runner.py  # Isolated runsc Prisma/Alembic/Django/SQL runner
│   │           ├── builder.py           # Nixpacks & BuildKit pre-warmed image builder
│   │           ├── sandbox_manager.py   # Per-branch networks, runsc containers, tap sidecars
│   │           ├── health_prober.py     # Dynamic /proc/net/tcp port discovery & supervisorctl probe
│   │           ├── diff_service.py      # GitHub Compare API & Monaco file fetcher
│   │           ├── diff_comparator.py   # Redis Streams structural JSON & numeric delta engine
│   │           ├── resource_monitor.py  # Live CPU / RAM / PID telemetry streamer
│   │           ├── snapshot_service.py  # Persistent SQLite snapshot archive & relaunch
│   │           ├── rate_limiter.py      # Per-IP sliding-window limiter & capacity guard
│   │           ├── session_orchestrator.py
│   │           └── reaper.py            # Idle/hard TTL reaper & 75% disk GC
│   └── web/                             # Next.js 15 App Router frontend + Dockerfile.prod
│       └── src/
│           ├── app/                     # /, /session/[id], /s/[snapshotId]
│           ├── lib/ws-client.ts         # Auto ws:// / wss:// multiplexed event client
│           └── components/              # RepoForm, SplitPreviewWorkspace, BranchPreviewPane,
│                                        # CodeDiffViewer, RuntimeDiffPanel, ApiReplayBar,
│                                        # ServiceStatusBar, SecurityGovernanceBar, DemoShowcaseCards
└── scripts/
    ├── setup-gvisor.sh                  # Installs runsc (systrap) into /etc/docker/daemon.json
    ├── prewarm-cache.sh                 # Builds pre-warmed bases + pulls Postgres/Redis/Mongo
    ├── prune-cache.sh                   # 6-hour safe cache GC protecting pre-warmed images
    ├── provision-vps.sh                 # Ubuntu/Debian VPS bootstrap (Docker, gVisor, UFW, cron)
    ├── security-audit.sh                # 7-point hostile-repo containment audit
    ├── verify-prod.sh                   # End-to-end production TLS, WSS & snapshot verifier
    └── smoke-test*.sh                   # Progressive validation suite (Phases 1–4 + Packs 1 & 2)
```

---

## Local Setup (Arch Linux)

BranchBox is engineered to run smoothly on a **16 GB RAM Arch Linux** workstation with a Btrfs root filesystem.

### 1. Prerequisites
```bash
# Install Docker, Compose v2, Buildx, and jq
sudo pacman -S --needed docker docker-compose docker-buildx jq git
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
newgrp docker

# Verify wildcard local DNS resolves natively to 127.0.0.1 (no /etc/hosts edits needed)
ping -c 1 test.localtest.me
```

> **Btrfs & Snapper Note:** Temporary shallow clones are stored in `/tmp/branchbox-sandboxes` (mounted on `tmpfs`), and ephemeral database data uses container `tmpfs` mounts—keeping high-churn build files completely out of Btrfs Snapper snapshots.

### 2. Install gVisor (`runsc`)
```bash
git clone [https://github.com/Lolimancer-07/branchbox.git](https://github.com/Lolimancer-07/branchbox.git)
cd branchbox
chmod +x scripts/*.sh
sudo ./scripts/setup-gvisor.sh
```
Confirm gVisor is active:
```bash
docker run --rm --runtime=runsc alpine uname -a
```

### 3. Configure Environment & Pre-Warm Caches
```bash
cp .env.example .env
```
Recommended local `.env` settings for a 16 GB RAM host:
```dotenv
PUBLIC_SCHEME=http
BASE_DOMAIN=localtest.me
MAX_CONCURRENT_BUILDS=1
MAX_ACTIVE_SESSIONS=3
SANDBOX_RUNTIME=runsc
REQUIRE_GVISOR=true
ENABLE_EPHEMERAL_SERVICES=true
MAX_SIDECARS_PER_BRANCH=2
DISK_GC_THRESHOLD_PERCENT=75
GITHUB_TOKEN=ghp_optional_readonly_token_for_5000_req_hr
```

Build the tap sidecar, pre-warm base images, and pre-pull official database images:
```bash
./scripts/prewarm-cache.sh
```

### 4. Start BranchBox Locally
```bash
docker compose up -d --build
```
* **Web Workspace:** `http://localhost:3000`
* **API Health & gVisor Status:** `http://localhost:8000/api/system/health`
* **Traefik Local Dashboard:** `http://localhost:8080`

### 5. Run Verification & Security Suites
```bash
./scripts/smoke-test.sh                  # Phase 1: Single-branch Nixpacks runner
./scripts/smoke-test-multiprocess.sh     # Phase 2: Polyglot supervisor (PropulsionX / fixture)
./scripts/smoke-test-multibranch.sh      # Phase 3: Parallel branches, isolation & Monaco diff API
./scripts/smoke-test-runtimediff.sh      # Phase 4: Live HTTP/WS tap, API replay & iframe headers
./scripts/security-audit.sh              # Phase 5: 7-point hostile-repo containment audit
./scripts/smoke-test-compat.sh           # Pack 1: Static HTML, Dockerfile, dynamic port, SQLite
./scripts/smoke-test-backing-services.sh # Pack 2: Per-branch Postgres/Redis & schema migrations
```

---

## Production Cloud VPS Deployment

**Recommended Host:** Ubuntu 24.04 LTS or Debian 12 VPS with **8 vCPU, 16–32 GB RAM, and 160+ GB NVMe SSD**.

### 1. DNS Configuration
Point two `A` records to your VPS public IPv4 address:

| Type | Host | Value | Proxy Mode |
| :--- | :--- | :--- | :--- |
| `A` | `@` (`branchbox.dev`) | `<VPS_PUBLIC_IP>` | DNS Only (Grey Cloud) |
| `A` | `*` (`*.branchbox.dev`) | `<VPS_PUBLIC_IP>` | DNS Only (Grey Cloud) |

> **Cloudflare Tip:** Keep the wildcard `*` record set to **DNS Only (Grey Cloud)** so Traefik terminates wildcard HTTPS and WebSocket/MQTT-WS connections directly while using a scoped Cloudflare API token (`Zone:DNS:Edit`) for automated Let's Encrypt DNS-01 certificate renewal.

### 2. Provision the VPS
```bash
git clone [https://github.com/Lolimancer-07/branchbox.git](https://github.com/Lolimancer-07/branchbox.git) /opt/branchbox
cd /opt/branchbox
chmod +x scripts/*.sh
sudo ./scripts/provision-vps.sh
```
This installs Docker Engine + Compose v2, configures gVisor (`runsc`), locks down UFW (`22`, `80`, `443` only), sets up a 4 GB swap safety net, prepares `/letsencrypt/acme.json` (`0600`), and schedules `prune-cache.sh` (every 6 hours) and `prewarm-cache.sh` (weekly) via cron.

### 3. Configure `.env.prod`, Pre-Warm & Launch
```bash
cp .env.prod.example .env.prod
# Edit .env.prod with BASE_DOMAIN, ACME_EMAIL, CF_DNS_API_TOKEN, GITHUB_TOKEN, ADMIN_BYPASS_TOKEN
```
```bash
./scripts/prewarm-cache.sh
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --build
```

### 4. Verify Production Deployment
```bash
./scripts/verify-prod.sh branchbox.dev
```
Checks HTTP → HTTPS `301` redirect, valid wildcard TLS SAN (`*.branchbox.dev`), active gVisor health, pre-warmed image presence, live wildcard subdomain routing, persistent snapshot archiving after container teardown, and rate-limit headers.

---

## API & WebSocket Reference

| Method & Endpoint | Description |
| :--- | :--- |
| `POST /api/repos/branches` | Validates a GitHub URL and returns branches + latest commit SHAs. |
| `POST /api/sessions` | Launches 1–3 branches in parallel (`{ repo_url, branches }`). |
| `GET /api/sessions/{id}` | Returns session status, branch URLs, security posture, and services. |
| `POST /api/sessions/{id}/branches/{slug}/restart` | Restarts a single branch container without affecting sibling branches. |
| `POST /api/sessions/{id}/extend` | Extends idle TTL by `+15 min` (up to `60 min` hard cap). |
| `DELETE /api/sessions/{id}` | Destroys containers, tap sidecars, DB sidecars, isolated networks, and temp clones. |
| `GET /api/sessions/{id}/diff` | Returns changed-file summary between `base_branch` and `compare_branch`. |
| `GET /api/sessions/{id}/diff/file` | Fetches original and modified file contents for Monaco `<DiffEditor />`. |
| `POST /api/sessions/{id}/replay` | Fires synchronized HTTP requests to both branches and returns a `RuntimeDeltaEvent`. |
| `GET /api/sessions/{id}/deltas` | Lists captured live HTTP/WS runtime divergences (`?diverged_only=true`). |
| `PUT /api/sessions/{id}/deltas/ignore-keys` | Updates ignored volatile JSON keys for live comparison. |
| `POST /api/sessions/{id}/snapshot` | Persists a read-only snapshot to SQLite and returns `/s/<snapshot_id>`. |
| `GET /api/snapshots/{snapshot_id}` | Loads archived snapshot diffs, deltas, and metadata. |
| `POST /api/snapshots/{snapshot_id}/relaunch` | Spins up fresh live sandboxes from an archived snapshot. |
| `GET /api/demos` | Returns configured one-click featured demo presets. |
| `GET /api/system/health` | Reports gVisor status, active sessions/containers, and disk GC utilization. |
| `WS /ws/sessions/{id}/stream` | Multiplexed stream emitting `log`, `status`, `service_health`, `runtime_delta`, and `resource_metrics` frames. |

---

## License

MIT License — see `LICENSE` for details.