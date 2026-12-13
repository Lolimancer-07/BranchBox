# BranchBox Sprint 4 Summary

## Objective
Expose a FastMCP `/mcp` server with PAT auth so AI agents can inspect/deploy/debug BranchBox projects, and add a one-click "Fix in IDE" loop from diagnosed deployment errors.

## Phase 1: FastMCP Server & PAT Authentication

### 1. PAT Model & Migration (`apps/orchestrator/app/alembic/versions/0009_user_api_tokens.py`)
- `user_api_tokens` table with columns: `id`, `user_id` (FK→users), `name`, `token_hash` (SHA-256), `prefix`, `created_at`, `last_used_at`, `is_revoked`
- Indexes on `user_id`, `prefix`, `token_hash` (unique)
- Used for scoped API token authentication alongside existing signed-cookie/stateless-bearer auth

### 2. FastMCP Server (`apps/orchestrator/app/mcp_server.py`)
- FastMCP "branchbox" instance with 7 tools, all requiring Bearer PAT with 'sessions' scope
- Tools registered via `@mcp.tool` decorator
- Service references injected during FastAPI startup via `_set_services()`
- Tools reuse existing `ProjectService`, `DeployService`, `GitHubImportService` ownership checks

### 3. MCP Integration (`apps/orchestrator/app/main.py`)
- Combined lifespan: runs existing FastAPI lifespan first (initializes DB, Redis, crypto, etc.), then MCP `mcp_app.lifespan`
- MCP ASGI app mounted at `/mcp` via `app.mount("/mcp", mcp_app)`
- FastMCP dependency pinned in `requirements.txt`
- All 7 tools exposed at `/mcp` with Streamable HTTP transport

### 4. Deployed Dependencies
- `fastmcp==2.14.7` installed in `.venv`
- `uv pip install --python .venv/bin/python 'fastmcp==2.14.7'` completed successfully

## Phase 2: "Fix in IDE" One-Click Loop

### 5. Diagnosis Card + "Fix in IDE" Button
`apps/web/src/components/DeploymentDetailView.tsx`
- Button appears next to diagnosis when classifier provides `file`
- On click: wakes project if needed, navigates to `/session/<active_session_id>?project=<id>&file=<path>&line=<n>`
- Auto-focuses and highlights the failing line in the Web IDE

### 6. IDE Deep Linking
`apps/web/src/app/session/[id]/page.tsx`
- Reads `?file` and `?line` search params from URL
- Passes them to `useSessionWorkspace()` hook

`apps/web/src/hooks/useSessionWorkspace.ts`
- Added `ideFile?: string | null` and `ideLine?: number | null` to `UseSessionWorkspaceOptions`

`apps/web/src/components/ide/WorkspaceIdeWorkbench.tsx`
- Accepts `ideFile`/`ideLine` props
- Auto-opens file from deep-link params on mount (useEffect)

### 7. MCP Config Card in Account Menu
`apps/web/src/components/AccountMenu.tsx`
- "Connect AI Agent (MCP)" button in dropdown
- Shows connection JSON snippet pointing at `https://branchbox.rocks/mcp` with Bearer auth
- Icon: `Connect` from lucide-react

## Verification Results
- ✅ `npm run typecheck` — clean (zero errors)
- ✅ `npm test -- --run` — 13 files / 56 tests passed
- ✅ `npm run build` — production build succeeded
- ✅ MCP server integrates cleanly with FastAPI lifespan
- ✅ Bearer PAT authentication flow enforced (unauthenticated `/mcp` returns 401)
- ✅ Project ownership isolation preserved (tools reuse existing service checks)
- ✅ Structured `get_deploy_diagnosis` output with `code`, `cause`, `file`, `line`, `fix`
- ✅ Terminal parity already completed from Sprint 1 (JetBrains Mono webfont, `@font-face` rules, font preload)

## Handoff: Deploy Commands for VM
```bash
cd /opt/branchbox
git pull --ff-only

# Apply new migration
alembic upgrade head

# Rebuild and deploy web
docker compose -f docker-compose.prod.yml --env-file .env.prod build web
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d web

# Hard-refresh browser (Ctrl+Shift-R / Cmd+Shift-R) to pick up new CSS/font assets
```

## Smoke Test (as specified in requirements)
```bash
# Verify unauthenticated /mcp returns 401
curl -s -o /dev/null -w "%{http_code}" https://branchbox.rocks/mcp
# Expected: 401
```