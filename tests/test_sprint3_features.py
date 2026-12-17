from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.models import OAuthToken, Project, User
from app.schemas import DetectedStack, ProjectServiceInput, ServiceSpec
from app.services import deploy_service as deploy_service_mod
from app.services.github_import_service import GitHubImportService
from app.services.project_service import ProjectService
from app.services.tenant_infra_service import (
    TenantInfraService,
    build_postgres_deprovision_sql,
    build_postgres_provision_sql,
    build_redis_acl_command,
    build_redis_deluser_command,
    short_tenant_ident,
)
from fastapi.testclient import TestClient
from sqlalchemy import select

REPO_ROOT = Path(__file__).resolve().parents[1]


def _b64_content(text: str) -> dict[str, Any]:
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return {
        "type": "file",
        "encoding": "base64",
        "size": len(text.encode("utf-8")),
        "content": encoded,
    }


def _load_docker_proxy() -> Any:
    mod_name = "branchbox_docker_proxy_sprint3_test"
    path = REPO_ROOT / "apps" / "docker-proxy" / "proxy.py"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


async def _seed_user_and_project(
    app: Any,
    tc: TestClient,
    *,
    user_id: str,
    github_id: int,
    username: str,
    project_id: str,
    project_slug: str,
    services: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    now = datetime.now(UTC)
    async with app.state.db.session() as s:
        async with s.begin():
            if await s.get(User, user_id) is None:
                s.add(
                    User(
                        id=user_id,
                        github_id=github_id,
                        username=username,
                        email=f"{username}@example.com",
                        created_at=now,
                        updated_at=now,
                    )
                )
            if await s.get(Project, project_id) is None:
                s.add(
                    Project(
                        id=project_id,
                        user_id=user_id,
                        name=project_slug,
                        slug=project_slug,
                        source_type="git",
                        repo_url=f"https://github.com/{username}/{project_slug}",
                        default_branch="main",
                        workspace_volume_name=f"branchbox-ws-{project_id}",
                        workspace_status="stopped",
                        last_active_at=now,
                        deploy_mode="manual",
                        runtime="node20",
                        start_command="npm start",
                        app_port=3000,
                        created_at=now,
                    )
                )
            existing_tok = await s.get(OAuthToken, (user_id, "github"))
            enc_acc = app.state.crypto_service.encrypt("ghu_valid_tok")
            enc_ref = app.state.crypto_service.encrypt("ghr_valid_ref")
            if existing_tok is None:
                s.add(
                    OAuthToken(
                        user_id=user_id,
                        provider="github",
                        access_token_enc=enc_acc,
                        refresh_token_enc=enc_ref,
                        expires_at=now + timedelta(hours=6),
                        updated_at=now,
                    )
                )
    if services:
        await app.state.project_service.sync_project_services(
            project_id,
            [ProjectServiceInput.model_validate(item) for item in services],
        )
    tok, csrf, _ = app.state.auth_service.issue_session_cookie_token(
        user_id=user_id,
        role="user",
        scopes=("sessions", "terminal"),
    )
    tc.cookies.set("branchbox_auth", tok)
    return {
        "X-CSRF-Token": csrf,
        "Origin": app.state.settings.public_origin,
        "Host": app.state.settings.base_domain,
    }


class _FakePgConn:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.existing_dbs: set[str] = set()
        self.closed = False

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        return "OK"

    async def fetchval(self, sql: str, *args: Any) -> int | None:
        self.executed.append((sql, args))
        if "pg_database" in sql and args and str(args[0]) in self.existing_dbs:
            return 1
        return None

    async def close(self) -> None:
        self.closed = True


class _FakeRedisAdmin:
    def __init__(self) -> None:
        self.commands: list[tuple[Any, ...]] = []
        self.closed = False

    async def execute_command(self, *args: Any) -> str:
        self.commands.append(args)
        return "OK"

    async def aclose(self) -> None:
        self.closed = True


def test_tenant_infra_provisioning_sql_acl_and_project_delete_cleanup(
    isolated_app: Any,
) -> None:
    ident = short_tenant_ident("proj_abc12345")
    assert ident == "proj_abc12345"
    plan = build_postgres_provision_sql(ident, "SecretPass_12345", connection_limit=15)
    assert "CONNECTION LIMIT 15" in plan.role_sql
    assert f'REVOKE ALL ON DATABASE "{ident}" FROM PUBLIC;' in plan.hardening_sqls
    assert f'GRANT ALL ON DATABASE "{ident}" TO "{ident}";' in plan.hardening_sqls

    term_sql, drop_sqls = build_postgres_deprovision_sql(ident)
    assert "$1" in term_sql
    assert f'DROP DATABASE IF EXISTS "{ident}";' in drop_sqls
    assert f'DROP ROLE IF EXISTS "{ident}";' in drop_sqls

    acl_cmd = build_redis_acl_command(ident, "RedisPass_12345")
    assert acl_cmd[:4] == ("ACL", "SETUSER", ident, "on")
    assert f"~{ident}:*" in acl_cmd
    assert "+@all" in acl_cmd
    assert "-@dangerous" in acl_cmd
    assert build_redis_deluser_command(ident) == ("ACL", "DELUSER", ident)

    with pytest.raises(ValueError):
        build_postgres_provision_sql("bad;drop", "ValidPass_12345")
    with pytest.raises(ValueError):
        build_redis_acl_command(ident, "bad pass with spaces")

    app = isolated_app[0]
    asyncio.run(app.state.db.ensure_initialized())
    tc = TestClient(app)
    headers = asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_tenant_1",
            github_id=9101,
            username="tenantdev",
            project_id="proj_tenant01",
            project_slug="tenant-app",
        )
    )
    assert tc.get("/api/projects/proj_tenant01/deployments", headers=headers).status_code == 200

    pg_conn = _FakePgConn()
    redis_admin = _FakeRedisAdmin()

    async def fake_pg_connect(**_kwargs: Any) -> _FakePgConn:
        return pg_conn

    tenant_svc = TenantInfraService(
        settings=app.state.settings,
        db=app.state.db,
        crypto=app.state.crypto_service,
        pg_connect_fn=fake_pg_connect,
        redis_factory=lambda: redis_admin,
    )
    app.state.settings.tenant_pg_admin_password = "admin-pg-secret-test"
    app.state.settings.tenant_redis_admin_password = "admin-redis-secret-test"
    app.state.project_service.tenant_infra = tenant_svc
    app.state.deploy_service.tenant_infra = tenant_svc

    pg_url = asyncio.run(tenant_svc.ensure_project_postgres("proj_tenant01"))
    redis_url = asyncio.run(tenant_svc.ensure_project_redis("proj_tenant01"))
    assert "@tenant-pgbouncer:6432/proj_tenant01" in pg_url
    assert pg_url.startswith("postgresql://proj_tenant01:")
    assert "@tenant-redis:6379/0" in redis_url

    decrypted = asyncio.run(app.state.project_service._decrypt_project_secrets("proj_tenant01"))
    assert decrypted["DATABASE_URL"] == pg_url
    assert decrypted["REDIS_URL"] == redis_url

    async def _get_flags() -> tuple[bool, bool]:
        async with app.state.db.session() as s:
            row = await s.get(Project, "proj_tenant01")
            assert row is not None
            return bool(row.managed_pg_enabled), bool(row.managed_redis_enabled)

    pg_on, rd_on = asyncio.run(_get_flags())
    assert pg_on is True
    assert rd_on is True

    # Delete project -> deprovisions Postgres role/DB and Redis ACL automatically
    del_res = tc.delete("/api/projects/proj_tenant01", headers=headers)
    assert del_res.status_code == 200, del_res.text
    all_pg_sql = "\n".join(sql for sql, _args in pg_conn.executed)
    assert 'DROP DATABASE IF EXISTS "proj_tenant01"' in all_pg_sql
    assert 'DROP ROLE IF EXISTS "proj_tenant01"' in all_pg_sql
    assert ("ACL", "DELUSER", "proj_tenant01") in redis_admin.commands
    assert ("ACL", "SAVE") in redis_admin.commands


def test_docker_proxy_sprint3_isolation_migrate_and_tenant_connectable_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy_mod = _load_docker_proxy()

    # 1. bb-proj-* networks must set Internal=True and branchbox.managed=true
    ok, msg = proxy_mod.validate_network_create_payload(
        {"Name": "bb-proj-abc123", "Internal": False, "Labels": {"branchbox.managed": "true"}}
    )
    assert ok is False and "Internal=true" in msg
    ok, _ = proxy_mod.validate_network_create_payload(
        {"Name": "bb-proj-abc123", "Internal": True, "Labels": {"branchbox.managed": "true"}}
    )
    assert ok is True

    # 2. role=migrate requires runsc, ReadonlyRootfs=True, CapDrop=['ALL'], no-new-privileges
    valid_migrate = {
        "Image": "branchbox-registry:5000/deploy-proj:v1",
        "Labels": {"branchbox.managed": "true", "branchbox.role": "migrate"},
        "HostConfig": {
            "Runtime": "runsc",
            "ReadonlyRootfs": True,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "Memory": 512 * 1024 * 1024,
            "NanoCpus": 1_000_000_000,
            "PidsLimit": 256,
            "NetworkMode": "bb-proj-abc123",
        },
    }
    ok, reason = proxy_mod.validate_container_create_payload(valid_migrate)
    assert ok is True, reason

    insecure_migrate = json.loads(json.dumps(valid_migrate))
    insecure_migrate["HostConfig"]["ReadonlyRootfs"] = False
    ok, _ = proxy_mod.validate_container_create_payload(insecure_migrate)
    assert ok is False

    # 3. Tenant-connectable sidecars ONLY allowed onto branchbox-deploy-* / bb-proj-*
    nets = {
        "bb-proj-abc123": {"Name": "bb-proj-abc123", "Labels": {"branchbox.managed": "true"}},
        "branchbox-deploy-rel1": {"Name": "branchbox-deploy-rel1", "Labels": {"branchbox.managed": "true"}},
        "branchbox-net": {"Name": "branchbox-net", "Labels": {"branchbox.managed": "true"}},
    }
    containers = {
        "branchbox-tenant-pgbouncer": {
            "Name": "/branchbox-tenant-pgbouncer",
            "Config": {"Labels": {"branchbox.tenant_connectable": "true"}},
        },
        "branchbox-tenant-redis": {
            "Name": "/branchbox-tenant-redis",
            "Config": {"Labels": {"branchbox.tenant_connectable": "true"}},
        },
        "branchbox-tenant-postgres": {
            "Name": "/branchbox-tenant-postgres",
            "Config": {"Labels": {}},
        },
        "branchbox-postgres": {
            "Name": "/branchbox-postgres",
            "Config": {"Labels": {"branchbox.role": "control-plane"}},
        },
    }

    async def fake_get_net(ref: str) -> tuple[int, dict[str, Any] | None]:
        return (200, nets[ref]) if ref in nets else (404, None)

    async def fake_get_ctr(ref: str) -> tuple[int, dict[str, Any] | None]:
        return (200, containers[ref]) if ref in containers else (404, None)

    monkeypatch.setattr(proxy_mod, "_get_network_info", fake_get_net)
    monkeypatch.setattr(proxy_mod, "_get_container_info", fake_get_ctr)

    async def _check(net: str, ctr: str) -> tuple[bool, str]:
        return await proxy_mod.authorize_request(
            "POST",
            f"/networks/{net}/connect",
            json.dumps({"Container": ctr}).encode("utf-8"),
        )

    assert asyncio.run(_check("bb-proj-abc123", "branchbox-tenant-pgbouncer"))[0] is True
    assert asyncio.run(_check("branchbox-deploy-rel1", "branchbox-tenant-redis"))[0] is True
    assert asyncio.run(_check("branchbox-net", "branchbox-tenant-pgbouncer"))[0] is False
    assert asyncio.run(_check("bb-proj-abc123", "branchbox-tenant-postgres"))[0] is False
    assert asyncio.run(_check("bb-proj-abc123", "branchbox-postgres"))[0] is False


def test_github_inspect_detects_multiservice_compose_and_monorepo(
    isolated_app: Any,
) -> None:
    app = isolated_app[0]
    asyncio.run(app.state.db.ensure_initialized())
    tc = TestClient(app)
    headers = asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_ms_inspect",
            github_id=9102,
            username="monodev",
            project_id="proj_ms_insp",
            project_slug="fullstack-repo",
        )
    )

    compose_yaml = """
services:
  postgres:
    image: postgres:17-alpine
  redis:
    image: redis:7-alpine
  web:
    build: ./apps/web
    ports:
      - "3000:3000"
  api:
    build: ./apps/api
    ports:
      - "8000:8000"
  worker:
    build: ./apps/worker
    command: python worker.py
"""
    files_map: dict[str, str] = {
        "docker-compose.yml": compose_yaml,
        "apps/web/package.json": json.dumps(
            {
                "name": "web",
                "dependencies": {"react": "^18.2.0", "vite": "^5.0.0"},
                "scripts": {"dev": "vite", "build": "vite build"},
            }
        ),
        "apps/api/requirements.txt": "fastapi>=0.115.0\nuvicorn>=0.30.0\npsycopg[binary]>=3.1\nredis>=5.0\nalembic>=1.13\n",
        "apps/api/alembic.ini": "[alembic]\nscript_location = alembic\n",
        "apps/api/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
        "apps/worker/requirements.txt": "celery>=5.4\nredis>=5.0\n",
        "apps/worker/worker.py": "print('worker running')\n",
    }

    tree_entries = [{"path": p, "type": "blob", "size": len(c)} for p, c in files_map.items()]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/monodev/fullstack-repo":
            return httpx.Response(
                200,
                json={
                    "id": 9901,
                    "name": "fullstack-repo",
                    "full_name": "monodev/fullstack-repo",
                    "private": False,
                    "default_branch": "main",
                    "html_url": "https://github.com/monodev/fullstack-repo",
                    "clone_url": "https://github.com/monodev/fullstack-repo.git",
                    "owner": {"login": "monodev"},
                },
            )
        if path.startswith("/repos/monodev/fullstack-repo/branches"):
            return httpx.Response(200, json=[{"name": "main", "protected": False}])
        if "/git/trees/" in path:
            return httpx.Response(200, json={"tree": tree_entries, "truncated": False})
        if "/contents/" in path:
            rel = path.split("/contents/", 1)[1].lstrip("/")
            if rel in files_map:
                return httpx.Response(200, json=_b64_content(files_map[rel]))
        return httpx.Response(404, json={"message": "Not Found"})

    transport = httpx.MockTransport(handler)
    app.state.github_import_service = GitHubImportService(
        settings=app.state.settings,
        db=app.state.db,
        github_auth=app.state.github_auth,
        redis_client=app.state.redis,
        http_client_factory=lambda: httpx.AsyncClient(
            base_url="https://api.github.com",
            transport=transport,
        ),
    )

    res = tc.post(
        "/api/github/inspect",
        json={"full_name": "monodev/fullstack-repo", "branch": "main"},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["needs_postgres"] is True
    assert body["needs_redis"] is True
    assert body["compose_detected"] is True
    assert body["detected_release_command"] == "alembic upgrade head"

    svcs = {s["name"]: s for s in body["services"]}
    assert set(svcs.keys()) == {"web", "api", "worker"}
    assert svcs["web"]["route_prefix"] == "/"
    assert svcs["api"]["route_prefix"] == "/api"
    assert svcs["api"]["service_type"] == "web"
    assert svcs["worker"]["service_type"] == "worker"
    assert svcs["worker"]["route_prefix"] is None


def test_pre_cutover_migration_gate_aborts_on_failure_and_cuts_over_on_success(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    app = isolated_app[0]
    asyncio.run(app.state.db.ensure_initialized())
    tc = TestClient(app)
    app.state.settings.traefik_dynamic_dir = tmp_path / "traefik-dynamic"
    app.state.settings.deploy_public_verify_timeout_seconds = 2

    headers = asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_mig_1",
            github_id=9103,
            username="migdev",
            project_id="proj_mig_1",
            project_slug="migapp",
        )
    )
    assert tc.get("/api/projects/proj_mig_1/deployments", headers=headers).status_code == 200

    svc = app.state.deploy_service

    async def fake_stage_source(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del project, log_lines
        (staging_dir / "package.json").write_text(
            json.dumps(
                {
                    "name": "migapp",
                    "dependencies": {"next": "15.0.0", "@prisma/client": "6.0.0"},
                    "scripts": {"build": "next build", "start": "next start"},
                }
            )
        )
        (staging_dir / "prisma").mkdir(exist_ok=True)
        (staging_dir / "prisma" / "schema.prisma").write_text(
            'datasource db { provider = "postgresql" url = env("DATABASE_URL") }\n'
        )
        return "sha1111"

    def fake_detect_stack(_path: Path, **_kwargs: Any) -> DetectedStack:
        return DetectedStack(
            languages=["node", "nextjs"],
            frameworks=["nextjs"],
            primary_web_port=3000,
            preview_mode="production",
            service_type="web",
        )

    async def fake_build_prod_image(**kwargs: Any) -> DetectedStack:
        app.state.docker.images.add(str(kwargs["img_name"]))
        return kwargs["stack"]

    async def fake_start_deploy_release(**kwargs: Any) -> tuple[str, str, str, str, str]:
        rid = kwargs["release_id"]
        pid = kwargs["project_id"]
        return (
            f"cid-app-{rid}",
            f"branchbox-deploy-{pid}-{rid}",
            f"cid-tap-{rid}",
            f"branchbox-deploy-tap-{pid}-{rid}",
            svc.sandbox_manager.deploy_network_name(pid, rid),
        )

    async def fake_wait_ready(**_kwargs: Any) -> int:
        return 3000

    async def fake_verify_http(**_kwargs: Any) -> tuple[bool, int | None, str]:
        return True, 200, "HTTP 200"

    async def fake_remove_resources(**_kwargs: Any) -> None:
        return None

    async def fake_attach_infra(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(svc, "_stage_project_source", fake_stage_source)
    monkeypatch.setattr(svc.orchestrator, "build_production_image", fake_build_prod_image)
    monkeypatch.setattr(svc.sandbox_manager, "start_deploy_release", fake_start_deploy_release)
    monkeypatch.setattr(svc.sandbox_manager, "attach_tenant_infra_to_network", fake_attach_infra)
    monkeypatch.setattr(svc.sandbox_manager, "remove_deploy_release_resources", fake_remove_resources)
    monkeypatch.setattr(deploy_service_mod, "wait_for_deploy_ready", fake_wait_ready)
    monkeypatch.setattr(deploy_service_mod, "verify_live_public_http", fake_verify_http)

    mig_calls: list[dict[str, Any]] = []
    mig_outcome = {"rc": 0}

    async def fake_ensure_deploy_network(rid: str, pid: str) -> str:
        return svc.sandbox_manager.deploy_network_name(pid, rid)

    async def fake_run_one_off_migration(**kwargs: Any) -> tuple[int, list[str]]:
        mig_calls.append(kwargs)
        if kwargs.get("log_cb"):
            await kwargs["log_cb"]("[migrate] Applying 001_init.sql")
        if mig_outcome["rc"] != 0:
            if kwargs.get("log_cb"):
                await kwargs["log_cb"]("[migrate] ERROR: P3009 failed migration")
            return mig_outcome["rc"], ["ERROR: P3009 failed migration"]
        return 0, ["Applied 001_init.sql"]

    monkeypatch.setattr(svc.sandbox_manager, "ensure_deploy_network", fake_ensure_deploy_network)
    monkeypatch.setattr(svc.sandbox_manager, "run_one_off_migration", fake_run_one_off_migration)

    # Deploy v1: explicit manual release_command `npx prisma migrate deploy` passes -> v1 goes live
    r1 = tc.post(
        "/api/projects/proj_mig_1/deploy",
        json={"subdomain": "migapp", "release_command": "npx prisma migrate deploy"},
        headers=headers,
    )
    assert r1.status_code == 201, r1.text
    v1_body = r1.json()
    assert v1_body["status"] == "live"
    v1_rel_id = v1_body["active_release_id"]
    assert len(mig_calls) == 1
    assert mig_calls[0]["command"] == "npx prisma migrate deploy"

    route_file = tmp_path / "traefik-dynamic" / "deploy-proj_mig_1.yml"
    v1_route_text = route_file.read_text()

    # Deploy v2: migration fails with exit code 1 -> aborts cutover & preserves v1 live route!
    mig_outcome["rc"] = 1
    r2 = tc.post(
        "/api/projects/proj_mig_1/deploy",
        json={"subdomain": "migapp", "release_command": "npx prisma migrate deploy --schema=prisma/schema.prisma"},
        headers=headers,
    )
    assert r2.status_code == 422, r2.text
    assert len(mig_calls) == 2

    state_res = tc.get("/api/projects/proj_mig_1/deployments", headers=headers).json()["deployment"]
    assert state_res["status"] == "live"
    assert state_res["active_release_id"] == v1_rel_id
    assert route_file.read_text() == v1_route_text
    assert state_res["releases"][0]["status"] == "failed"


def test_post_cutover_live_http_failure_triggers_auto_rollback(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    app = isolated_app[0]
    asyncio.run(app.state.db.ensure_initialized())
    tc = TestClient(app)
    app.state.settings.traefik_dynamic_dir = tmp_path / "traefik-dynamic"

    headers = asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_ver_1",
            github_id=9104,
            username="verdev",
            project_id="proj_ver_1",
            project_slug="verapp",
        )
    )
    assert tc.get("/api/projects/proj_ver_1/deployments", headers=headers).status_code == 200
    svc = app.state.deploy_service

    async def fake_stage_source(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del project, log_lines
        (staging_dir / "package.json").write_text('{"name":"app","scripts":{"start":"node s.js"}}')
        return "sha2222"

    def fake_detect_stack(_path: Path, **_kwargs: Any) -> DetectedStack:
        return DetectedStack(languages=["node"], primary_web_port=3000, preview_mode="production")

    async def fake_build_prod_image(**kwargs: Any) -> DetectedStack:
        app.state.docker.images.add(str(kwargs["img_name"]))
        return kwargs["stack"]

    async def fake_start_deploy_release(**kwargs: Any) -> tuple[str, str, str, str, str]:
        rid = kwargs["release_id"]
        pid = kwargs["project_id"]
        return f"cid-{rid}", f"app-{rid}", f"tid-{rid}", f"branchbox-tap-{rid}", f"branchbox-deploy-{rid}"

    async def fake_wait_ready(**_kwargs: Any) -> int:
        return 3000

    async def fake_remove_resources(**_kwargs: Any) -> None:
        return None

    verify_mode = {"ok": True}

    async def fake_verify_http(**_kwargs: Any) -> tuple[bool, int | None, str]:
        if verify_mode["ok"]:
            return True, 200, "HTTP 200"
        return False, 502, "HTTP 502 Bad Gateway"

    monkeypatch.setattr(svc, "_stage_project_source", fake_stage_source)
    monkeypatch.setattr(svc.orchestrator, "build_production_image", fake_build_prod_image)
    monkeypatch.setattr(svc.sandbox_manager, "start_deploy_release", fake_start_deploy_release)
    monkeypatch.setattr(svc.sandbox_manager, "remove_deploy_release_resources", fake_remove_resources)
    monkeypatch.setattr(deploy_service_mod, "wait_for_deploy_ready", fake_wait_ready)
    monkeypatch.setattr(deploy_service_mod, "verify_live_public_http", fake_verify_http)

    # Deploy v1 cleanly
    r1 = tc.post("/api/projects/proj_ver_1/deploy", json={"subdomain": "verapp"}, headers=headers)
    assert r1.status_code == 201, r1.text
    v1_rel_id = r1.json()["active_release_id"]
    route_file = tmp_path / "traefik-dynamic" / "deploy-proj_ver_1.yml"
    v1_route = route_file.read_text()

    # Deploy v2 where post-cutover live verification returns 502 -> auto-rollbacks Traefik & DB state to v1!
    verify_mode["ok"] = False
    r2 = tc.post("/api/projects/proj_ver_1/deploy", json={"subdomain": "verapp"}, headers=headers)
    assert r2.status_code == 422, r2.text
    assert "502" in r2.text

    cur = tc.get("/api/projects/proj_ver_1/deployments", headers=headers).json()["deployment"]
    assert cur["status"] == "live"
    assert cur["active_release_id"] == v1_rel_id
    assert route_file.read_text() == v1_route
    assert cur["releases"][0]["status"] == "failed"


def test_multiservice_deploy_internal_dns_routes_and_hash_skip_rebuilds(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    app = isolated_app[0]
    asyncio.run(app.state.db.ensure_initialized())
    tc = TestClient(app)
    app.state.settings.traefik_dynamic_dir = tmp_path / "traefik-dynamic"
    app.state.settings.static_host_dir = tmp_path / "static-host"
    app.state.settings.public_scheme = "https"
    app.state.settings.base_domain = "branchbox.localtest.me"
    app.state.settings.allowed_origins = "https://branchbox.localtest.me,http://localhost:3002"
    app.state.settings.traefik_proxy_url = "http://traefik:8089"

    svc_defs = [
        {
            "name": "web",
            "root_dir": "apps/web",
            "service_type": "web",
            "route_prefix": "/",
            "detected_port": 3000,
            "sort_order": 0,
        },
        {
            "name": "api",
            "root_dir": "apps/api",
            "service_type": "web",
            "route_prefix": "/api",
            "release_command": "alembic upgrade head",
            "detected_port": 8000,
            "sort_order": 1,
        },
        {
            "name": "worker",
            "root_dir": "apps/worker",
            "service_type": "worker",
            "route_prefix": None,
            "sort_order": 2,
        },
    ]
    headers = asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_ms_1",
            github_id=9105,
            username="stackdev",
            project_id="proj_ms_1",
            project_slug="fullstack",
            services=svc_defs,
        )
    )
    assert tc.get("/api/projects/proj_ms_1/deployments", headers=headers).status_code == 200

    svc = app.state.deploy_service
    api_version_marker = {"body": "print('v1')"}
    built_services_per_run: list[str] = []
    started_service_calls: list[dict[str, Any]] = []
    tap_calls: list[dict[str, Any]] = []
    mig_calls: list[dict[str, Any]] = []

    async def fake_stage_source(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del project, log_lines
        for sub, content in (
            ("apps/web/package.json", '{"name":"web","scripts":{"start":"next start"}}'),
            ("apps/api/main.py", api_version_marker["body"]),
            ("apps/worker/worker.py", "print('worker')"),
        ):
            fp = staging_dir / sub
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content)
        return "sha3333"

    def fake_detect_stack(_src_dir: Path, *, overrides: Any = None, **_kwargs: Any) -> DetectedStack:
        root_sub = getattr(overrides, "root_subdir", None) or "."
        stype = getattr(overrides, "service_type", None) or "web"
        if "api" in root_sub:
            return DetectedStack(languages=["python"], frameworks=["fastapi"], primary_web_port=8000, service_type="web", preview_mode="production", root_subdir=root_sub)
        if stype == "worker" or "worker" in root_sub:
            return DetectedStack(languages=["python"], service_type="worker", preview_mode="production", root_subdir=root_sub, services=[ServiceSpec(name="worker", cmd="python worker.py", port=None)])
        return DetectedStack(languages=["node"], frameworks=["nextjs"], primary_web_port=3000, service_type="web", preview_mode="production", root_subdir=root_sub)

    async def fake_build_prod_image(**kwargs: Any) -> DetectedStack:
        img = str(kwargs["img_name"])
        app.state.docker.images.add(img)
        built_services_per_run.append(img)
        return kwargs["stack"]

    async def fake_ensure_proj_net(pid: str) -> str:
        return f"bb-proj-{pid}"

    async def fake_attach_infra(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def fake_run_mig(**kwargs: Any) -> tuple[int, list[str]]:
        mig_calls.append(kwargs)
        return 0, ["Migration ok"]

    async def fake_start_svc(**kwargs: Any) -> tuple[str, str]:
        started_service_calls.append(kwargs)
        sname = kwargs["service_name"]
        rid = kwargs["release_id"]
        return f"cid-{sname}-{rid}", f"branchbox-deploy-proj_ms_1-{sname}-{rid}"

    async def fake_start_tap(**kwargs: Any) -> tuple[str, str]:
        tap_calls.append(kwargs)
        rid = kwargs["release_id"]
        return f"tid-{rid}", f"branchbox-deploy-tap-proj_ms_1-{rid}"

    async def fake_wait_ready(**kwargs: Any) -> int:
        return int(kwargs["preferred_ports"][0])

    async def fake_worker_stable(**_kwargs: Any) -> None:
        return None

    async def fake_verify_http(**_kwargs: Any) -> tuple[bool, int | None, str]:
        return True, 200, "HTTP 200"

    async def fake_remove_resources(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(svc, "_stage_project_source", fake_stage_source)
    monkeypatch.setattr(svc.orchestrator, "build_production_image", fake_build_prod_image)
    monkeypatch.setattr(svc.sandbox_manager, "ensure_project_network", fake_ensure_proj_net)
    monkeypatch.setattr(svc.sandbox_manager, "attach_tenant_infra_to_network", fake_attach_infra)
    monkeypatch.setattr(svc.sandbox_manager, "run_one_off_migration", fake_run_mig)
    monkeypatch.setattr(svc.sandbox_manager, "start_deploy_service_container", fake_start_svc)
    monkeypatch.setattr(svc.sandbox_manager, "start_deploy_tap_container", fake_start_tap)
    monkeypatch.setattr(svc.sandbox_manager, "remove_deploy_release_resources", fake_remove_resources)
    monkeypatch.setattr(deploy_service_mod, "wait_for_deploy_ready", fake_wait_ready)
    monkeypatch.setattr(deploy_service_mod, "wait_for_worker_stable", fake_worker_stable)
    monkeypatch.setattr(deploy_service_mod, "verify_live_public_http", fake_verify_http)

    # 1. First deploy: builds all 3 services, injects internal URLs, writes priority-ordered single-origin routes
    r1 = tc.post("/api/projects/proj_ms_1/deploy", json={"subdomain": "fullstack"}, headers=headers)
    assert r1.status_code == 201, r1.text
    d1 = r1.json()
    assert len(built_services_per_run) == 3
    assert len(mig_calls) == 1
    assert mig_calls[0]["network_name"] == "bb-proj-proj_ms_1"

    assert len(tap_calls) == 1
    assert tap_calls[0]["primary_upstream_port"] == 3000
    assert len(tap_calls[0]["extra_mappings"]) == 1
    assert tap_calls[0]["extra_mappings"][0][0] == 8082
    assert tap_calls[0]["extra_mappings"][0][2] == 8000

    web_start = next(c for c in started_service_calls if c["service_name"] == "web")
    assert web_start["network_name"] == "bb-proj-proj_ms_1"
    assert web_start["aliases"] == ["web"]
    assert web_start["env_vars"]["API_INTERNAL_URL"] == "http://api:8000"
    assert web_start["env_vars"]["WEB_INTERNAL_URL"] == "http://web:3000"

    route_yml = (tmp_path / "traefik-dynamic" / "deploy-proj_ms_1.yml").read_text()
    assert "PathPrefix(`/api`)" in route_yml
    assert "priority: 104" in route_yml
    assert "priority: 10" in route_yml
    assert ":8082" in route_yml
    assert ":8081" in route_yml

    rel1_services = {s["name"]: s for s in d1["releases"][0]["services"]}
    assert all(not s["reused_cached"] for s in rel1_services.values())

    # 2. Second deploy modifying ONLY apps/api/main.py -> skips rebuilding `web` and `worker`!
    built_services_per_run.clear()
    api_version_marker["body"] = "print('v2-changed-only-api')"
    r2 = tc.post("/api/projects/proj_ms_1/deploy", json={"subdomain": "fullstack"}, headers=headers)
    assert r2.status_code == 201, r2.text
    assert len(built_services_per_run) == 1
    assert "-api:" in built_services_per_run[0]

    rel2_services = {s["name"]: s for s in r2.json()["releases"][0]["services"]}
    assert rel2_services["web"]["reused_cached"] is True
    assert rel2_services["worker"]["reused_cached"] is True
    assert rel2_services["api"]["reused_cached"] is False


def test_session_sandbox_attaches_tenant_pg_and_redis_via_docker_proxy(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.backing_services import BackingRequirements, compute_backing_env

    # 1. docker-proxy must allow connecting tenant-pgbouncer & tenant-redis to branchbox-iso-*
    docker_proxy = _load_docker_proxy()

    async def _fake_net_info(net_ref: str) -> tuple[int, dict[str, Any]]:
        return 200, {"Name": net_ref, "Labels": {"branchbox.managed": "true"}}

    async def _fake_container_info(container_ref: str) -> tuple[int, dict[str, Any]]:
        return (
            200,
            {
                "Name": f"/{container_ref}",
                "Config": {"Labels": {"branchbox.tenant_connectable": "true"}},
            },
        )

    monkeypatch.setattr(docker_proxy, "_get_network_info", _fake_net_info)
    monkeypatch.setattr(docker_proxy, "_get_container_info", _fake_container_info)

    for cname in ("branchbox-tenant-pgbouncer", "branchbox-tenant-redis"):
        ok, msg = asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/v1.45/networks/branchbox-iso-sess1-0/connect",
                json.dumps({"Container": cname}).encode("utf-8"),
            )
        )
        assert ok, msg

    # 2. compute_backing_env must never overwrite managed tenant-pgbouncer / tenant-redis URLs
    tenant_pg = "postgresql://proj_abc:secret@tenant-pgbouncer:6432/proj_abc"
    tenant_redis = "redis://proj_abc:secret@tenant-redis:6379/0"
    backing_env = compute_backing_env(
        {"DATABASE_URL": tenant_pg, "REDIS_URL": tenant_redis},
        postgres_creds=("u", "p", "db"),
        redis_started=True,
    )
    assert "DATABASE_URL" not in backing_env
    assert "REDIS_URL" not in backing_env

    # 3. SandboxManager.start_branch_container attaches tenant infra onto branchbox-iso-*
    from docker.errors import NotFound

    app = isolated_app[0]
    sb = app.state.orchestrator.sandbox_manager
    attached: list[tuple[str, bool, bool]] = []
    seen_backing_reqs: list[BackingRequirements | None] = []
    created_containers: dict[str, Any] = {}

    class _FakeContainer:
        def __init__(self, cid: str, name: str, kwargs: dict[str, Any]) -> None:
            self.id = cid
            self.name = name
            self.kwargs = kwargs

        def start(self) -> None:
            return None

        def remove(self, force: bool = False) -> None:
            created_containers.pop(self.name, None)

    class _FakeContainers:
        def get(self, ref: str) -> Any:
            if ref in created_containers:
                return created_containers[ref]
            raise NotFound(ref)

        def create(self, **kwargs: Any) -> Any:
            name = str(kwargs["name"])
            c = _FakeContainer(f"id-{name}", name, kwargs)
            created_containers[name] = c
            return c

    class _FakeNetwork:
        def __init__(self, name: str) -> None:
            self.name = name

        def connect(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    class _FakeNetworks:
        def get(self, name: str) -> Any:
            return _FakeNetwork(name)

    async def fake_ensure_net(sid: str, iid: str) -> str:
        return f"branchbox-iso-{iid}"

    async def fake_attach_tenant(net_name: str, *, attach_pg: bool = False, attach_redis: bool = False) -> None:
        attached.append((net_name, attach_pg, attach_redis))

    def fake_start_backing(*_args: Any, **kwargs: Any) -> Any:
        seen_backing_reqs.append(kwargs.get("requirements"))
        from types import SimpleNamespace
        return SimpleNamespace(env_overrides={}, notes=[], statuses=[])

    monkeypatch.setattr(app.state.docker, "containers", _FakeContainers())
    monkeypatch.setattr(app.state.docker, "networks", _FakeNetworks())
    monkeypatch.setattr(app.state.docker, "info", lambda: {"Runtimes": {"runc": {}, "runsc": {}}})
    monkeypatch.setattr(app.state.docker.api, "create_endpoint_config", lambda **kw: kw, raising=False)
    monkeypatch.setattr(sb, "create_isolated_network", fake_ensure_net)
    monkeypatch.setattr(sb, "attach_tenant_infra_to_network", fake_attach_tenant)
    monkeypatch.setattr("app.services.sandbox_manager.start_backing_services", fake_start_backing)
    app.state.docker.images.add(app.state.settings.tap_image)
    app.state.docker.images.add("bb-app:latest")

    stack = DetectedStack(
        primary_language="python",
        mode="standard",
        primary_web_port=3000,
        services=[ServiceSpec(name="api", cmd="uvicorn app:app --host 0.0.0.0 --port ${PORT:-3000}", port=3000, is_primary_web=True)],
    )
    asyncio.run(
        sb.start_branch_container(
            session_id="sess1",
            instance_id="sess1-0",
            owner="dev",
            repo="app",
            branch_name="main",
            branch_slug="main",
            stack=stack,
            secondary_urls={},
            public_env={},
            hydrated_env={"DATABASE_URL": tenant_pg, "REDIS_URL": tenant_redis},
            backing_reqs=BackingRequirements(needs_postgres=True, needs_redis=True),
            image_override="bb-app:latest",
        )
    )
    assert attached == [("branchbox-iso-sess1-0", True, True)]
    assert seen_backing_reqs == []  # postgres and redis sidecars skipped when tenant infra is attached!
    app_container = created_containers[sb.container_name("sess1-0")]
    assert app_container.kwargs["environment"]["DATABASE_URL"] == tenant_pg
    assert app_container.kwargs["environment"]["REDIS_URL"] == tenant_redis
