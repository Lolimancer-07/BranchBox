from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from app.config import Settings
from app.models import Project, User
from app.services.reaper import SandboxReaper
from fastapi.testclient import TestClient
from sqlalchemy import inspect


async def _seed_user_and_project(
    app: Any,
    tc: TestClient,
    *,
    user_id: str,
    github_id: int,
    username: str,
    project_id: str,
    project_name: str = "My Production App",
    project_slug: str | None = None,
) -> dict[str, str]:
    now = datetime.now(UTC)
    slug = project_slug or f"prod-app-{project_id[-4:]}"
    async with app.state.db.session() as s:
        async with s.begin():
            existing_user = await s.get(User, user_id)
            if existing_user is None:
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
            s.add(
                Project(
                    id=project_id,
                    user_id=user_id,
                    name=project_name,
                    slug=slug,
                    source_type="git",
                    repo_url="https://github.com/octocat/Hello-World",
                    default_branch="main",
                    workspace_volume_name=f"branchbox-ws-{project_id}",
                    workspace_status="sleeping",
                    last_active_at=now,
                    settings_json=json.dumps({"overrides": {"preview_mode": "production"}}),
                    deploy_mode="manual",
                    runtime="node20",
                    start_command="npm start",
                    app_port=3000,
                    created_at=now,
                )
            )
    tok, csrf, _ = app.state.auth_service.issue_session_cookie_token(
        user_id=user_id,
        role="user",
        scopes=("sessions", "terminal"),
    )
    tc.cookies.set("branchbox_auth", tok)
    return {"X-CSRF-Token": csrf, "Origin": "http://localhost:3002"}


class _FakeDeployDockerState:
    def __init__(self, fake_docker: Any) -> None:
        self.fake_docker = fake_docker
        self.created_containers: list[dict[str, Any]] = []
        self.created_networks: list[dict[str, Any]] = []
        self.removed_containers: list[str] = []
        self.removed_networks: list[str] = []
        self.stopped_containers: list[str] = []
        self.restarted_containers: list[str] = []
        self._live: dict[str, dict[str, Any]] = {}

        fake_docker.images.add("branchbox-tap:latest")

        state = self

        class _FakeContainer:
            def __init__(self, cid: str, name: str, kwargs: dict[str, Any]) -> None:
                self.id = cid
                self.name = name
                self.labels = dict(kwargs.get("labels") or {})
                self.status = "running"
                self.kwargs = kwargs
                self.attrs = {
                    "Created": datetime.now(UTC).isoformat(),
                    "State": {"Status": "running", "Health": {"Status": "healthy"}},
                    "Config": {"Labels": self.labels},
                }

            def start(self) -> None:
                self.status = "running"
                self.attrs["State"]["Status"] = "running"

            def stop(self, timeout: int = 5) -> None:
                del timeout
                self.status = "exited"
                self.attrs["State"]["Status"] = "exited"
                state.stopped_containers.append(self.name)

            def restart(self, timeout: int = 5) -> None:
                del timeout
                self.status = "running"
                self.attrs["State"]["Status"] = "running"
                state.restarted_containers.append(self.name)

            def reload(self) -> None:
                return None

            def logs(self, tail: int = 20) -> bytes:
                del tail
                return b"Server listening on :3000\n"

            def remove(self, force: bool = False) -> None:
                del force
                state.removed_containers.append(self.name)
                state._live.pop(self.name, None)
                state._live.pop(self.id, None)

        class _FakeNet:
            def __init__(self, name: str, labels: dict[str, Any]) -> None:
                self.name = name
                self.attrs = {"Labels": labels, "Containers": {}, "Created": datetime.now(UTC).isoformat()}

            def connect(self, container: Any) -> None:
                self.attrs["Containers"][container.id] = {}

            def disconnect(self, ref: Any, force: bool = False) -> None:
                del force
                key = getattr(ref, "id", ref)
                self.attrs["Containers"].pop(key, None)

            def reload(self) -> None:
                return None

            def remove(self) -> None:
                state.removed_networks.append(self.name)
                nets.pop(self.name, None)

        nets: dict[str, _FakeNet] = {}

        class _DeployContainers:
            def create(self, **kwargs: Any) -> _FakeContainer:
                name = kwargs["name"]
                cid = f"cid-{name}"
                c = _FakeContainer(cid, name, kwargs)
                state.created_containers.append(kwargs)
                state._live[name] = c  # type: ignore[assignment]
                state._live[cid] = c  # type: ignore[assignment]
                return c

            def get(self, ref: str) -> Any:
                if ref not in state._live:
                    from docker.errors import NotFound

                    raise NotFound(ref)
                return state._live[ref]

            def list(self, **kwargs: Any) -> list[Any]:
                seen: set[str] = set()
                out = []
                for c in state._live.values():
                    if c.id in seen:
                        continue
                    seen.add(c.id)
                    out.append(c)
                del kwargs
                return out

        class _DeployNetworks:
            def create(self, name: str, **kwargs: Any) -> _FakeNet:
                net = _FakeNet(name, dict(kwargs.get("labels") or {}))
                nets[name] = net
                state.created_networks.append({"name": name, **kwargs})
                return net

            def get(self, name: str) -> _FakeNet:
                if name not in nets:
                    from docker.errors import NotFound

                    raise NotFound(name)
                return nets[name]

            def list(self, **kwargs: Any) -> list[_FakeNet]:
                del kwargs
                return list(nets.values())

        fake_docker.containers = _DeployContainers()
        fake_docker.networks = _DeployNetworks()
        fake_docker.api.create_endpoint_config = lambda **kw: kw


def test_zero_config_deploy_domain_derivation_and_schema_migration(isolated_app: Any) -> None:
    dev = Settings(PUBLIC_SCHEME="http", BRANCHBOX_DOMAIN="localtest.me")
    assert dev.deploy_base_domain == "apps.branchbox.localtest.me"

    prod = Settings(
        PUBLIC_SCHEME="https",
        BASE_DOMAIN="branchbox.rocks",
        AUTH_SECRET="prod-secret-key-at-least-32-chars!!",
        ALLOW_INSECURE_LOCAL=False,
    )
    assert prod.deploy_base_domain == "apps.branchbox.rocks"

    explicit = Settings(
        PUBLIC_SCHEME="https",
        BASE_DOMAIN="branchbox.rocks",
        DEPLOY_BASE_DOMAIN="edge.example.com",
        AUTH_SECRET="prod-secret-key-at-least-32-chars!!",
        ALLOW_INSECURE_LOCAL=False,
    )
    assert explicit.deploy_base_domain == "edge.example.com"

    app, _, _, _, _ = isolated_app
    asyncio.run(app.state.db.ensure_initialized())

    async def _inspect_tables() -> tuple[set[str], set[str], set[str]]:
        async with app.state.db.engine.connect() as conn:
            def _sync(sync_conn):
                insp = inspect(sync_conn)
                return (
                    set(insp.get_table_names()),
                    {c["name"] for c in insp.get_columns("deployments")},
                    {c["name"] for c in insp.get_columns("deployment_releases")},
                )
            return await conn.run_sync(_sync)

    tables, dep_cols, rel_cols = asyncio.run(_inspect_tables())
    assert {"deployments", "deployment_releases"}.issubset(tables)
    assert {
        "subdomain",
        "active_release_id",
        "scale_to_zero",
        "idle_timeout_seconds",
        "memory_limit_mb",
        "cpu_limit",
    }.issubset(dep_cols)
    assert {"version", "commit_sha", "image_ref", "build_duration_ms", "status"}.issubset(rel_cols)


def test_production_blue_green_deploy_failure_preservation_rollback_and_quotas(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, test_settings, orchestrator, _, _ = isolated_app
    test_settings.max_always_on_deployments_per_user = 1
    test_settings.deploy_retain_releases = 3

    fake_state = _FakeDeployDockerState(app.state.docker)

    alice_tc = TestClient(app)
    bob_tc = TestClient(app)
    asyncio.run(
        _seed_user_and_project(
            app,
            alice_tc,
            user_id="usr_alice",
            github_id=101,
            username="alice",
            project_id="proj-dep-a1",
            project_slug="my-next-app",
        )
    )
    alice_hdrs = asyncio.run(
        _seed_user_and_project(
            app,
            alice_tc,
            user_id="usr_alice",
            github_id=101,
            username="alice",
            project_id="proj-dep-a2",
            project_slug="second-app",
        )
    )
    bob_hdrs = asyncio.run(
        _seed_user_and_project(
            app,
            bob_tc,
            user_id="usr_bob",
            github_id=202,
            username="bob",
            project_id="proj-dep-b1",
            project_slug="bob-app",
        )
    )

    deploy_svc = app.state.deploy_service
    if deploy_svc is None:
        # Trigger lazy initialization cleanly through FastAPI dependency route first
        assert alice_tc.get("/api/projects/proj-dep-a1/deployments").status_code == 200
        deploy_svc = app.state.deploy_service
        assert deploy_svc is not None

    staged_calls: list[str] = []
    build_calls: list[dict[str, Any]] = []
    probe_plan: list[tuple[bool, int]] = [(True, 3000), (True, 3000)]

    async def fake_stage(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del log_lines
        staged_calls.append(project.id)
        (staging_dir / "package.json").write_text(
            json.dumps(
                {
                    "name": project.slug,
                    "scripts": {"build": "next build", "start": "next start"},
                    "dependencies": {"next": "15.1.0", "react": "19.0.0"},
                }
            ),
            encoding="utf-8",
        )
        return f"abc000{len(staged_calls)}"

    async def fake_build_prod(
        *,
        clone_dir: Path,
        img_name: str,
        stack: Any,
        public_env: dict[str, str],
        build_log: Any,
        sys_log: Any,
        **kwargs: Any,
    ) -> None:
        del clone_dir, public_env, build_log, sys_log, kwargs
        assert stack.preview_mode == "production"
        app.state.docker.images.add(img_name)
        build_calls.append({"image_ref": img_name, "preview_mode": stack.preview_mode})

    async def fake_wait_ready(**kwargs: Any) -> int:
        from app.services.health_prober import DeployStartupError

        ok, port = probe_plan.pop(0) if probe_plan else (True, 3000)
        # Assert temporary probe file was written before health check runs
        probe_file = test_settings.traefik_dynamic_dir / f"_probe-{kwargs['probe_router_name'].removeprefix('probe-')}.yml"
        assert probe_file.is_file()
        if not ok:
            raise DeployStartupError("Simulated failing HTTP 500 on candidate container")
        return port

    monkeypatch.setattr(deploy_svc, "_stage_project_source", fake_stage)
    monkeypatch.setattr(orchestrator, "build_production_image", fake_build_prod)
    monkeypatch.setattr("app.services.deploy_service.wait_for_deploy_ready", fake_wait_ready)

    # Save a secret to confirm injection into production container env
    sec_resp = alice_tc.put(
        "/api/projects/proj-dep-a1/secrets",
        headers=alice_hdrs,
        json={"secrets": {"DB_PASS": "s3cr3t-prod-value"}},
    )
    assert sec_resp.status_code == 200

    # 1. Deploy v1 (always-on + persistent /data volume)
    dep1 = alice_tc.post(
        "/api/projects/proj-dep-a1/deploy",
        headers=alice_hdrs,
        json={"scale_to_zero": False, "enable_data_volume": True},
    )
    assert dep1.status_code == 201, dep1.text
    d1 = dep1.json()
    assert d1["status"] == "live"
    assert d1["subdomain"] == "my-next-app"
    assert d1["domain"] == "my-next-app.apps.branchbox.localtest.me"
    assert d1["image_ref"] == "branchbox-registry:5000/deploy-proj-dep-a1:v1"
    assert d1["data_volume_name"] == "branchbox-data-proj-dep-a1"
    assert "branchbox-data-proj-dep-a1" in app.state.docker.volumes._volumes
    assert len(d1["releases"]) == 1
    assert d1["releases"][0]["version"] == 1
    assert d1["releases"][0]["status"] == "live"
    v1_rel_id = d1["active_release_id"]

    # Verify hardened container & isolated network & Traefik route
    deploy_c = next(c for c in fake_state.created_containers if c["labels"].get("branchbox.role") == "deploy")
    tap_c = next(c for c in fake_state.created_containers if c["labels"].get("branchbox.role") == "tap")
    assert deploy_c["read_only"] is True
    assert deploy_c["cap_drop"] == ["ALL"]
    assert deploy_c["security_opt"] == ["no-new-privileges:true"]
    assert deploy_c["network"].startswith("branchbox-deploy-")
    assert deploy_c["volumes"] == {"branchbox-data-proj-dep-a1": {"bind": "/data", "mode": "rw"}}
    assert deploy_c["environment"]["DB_PASS"] == "s3cr3t-prod-value"
    assert deploy_c["environment"]["NODE_ENV"] == "production"
    assert "healthcheck" in deploy_c
    assert tap_c["runtime"] == "runc"
    assert tap_c["environment"]["DISABLE_CAPTURE"] == "true"
    assert tap_c["labels"]["traefik.enable"] == "false"

    route_file = test_settings.traefik_dynamic_dir / "deploy-proj-dep-a1.yml"
    assert route_file.is_file()
    route_text = route_file.read_text(encoding="utf-8")
    assert "my-next-app.apps.branchbox.localtest.me" in route_text
    assert tap_c["name"] in route_text
    assert not any(p.name.startswith("_probe-") for p in test_settings.traefik_dynamic_dir.iterdir())

    # Ownership check: Bob cannot deploy or inspect Alice's project
    assert bob_tc.post("/api/projects/proj-dep-a1/deploy", headers=bob_hdrs, json={}).status_code == 403
    assert bob_tc.get("/api/projects/proj-dep-a1/deployments").status_code == 403

    # Always-on quota check (limit=1) rejects deploying a second always-on project for Alice
    quota_err = alice_tc.post(
        "/api/projects/proj-dep-a2/deploy",
        headers=alice_hdrs,
        json={"scale_to_zero": False},
    )
    assert quota_err.status_code == 429

    # 2. Deploy v2 (blue-green cutover updates route & removes v1 container while retaining v1 image)
    dep2 = alice_tc.post("/api/projects/proj-dep-a1/deploy", headers=alice_hdrs)
    assert dep2.status_code == 201
    d2 = dep2.json()
    assert d2["status"] == "live"
    assert d2["active_release_id"] != v1_rel_id
    assert d2["image_ref"] == "branchbox-registry:5000/deploy-proj-dep-a1:v2"
    v2_rel_id = d2["active_release_id"]
    rels_by_ver = {r["version"]: r for r in d2["releases"]}
    assert rels_by_ver[2]["status"] == "live"
    assert rels_by_ver[1]["status"] == "superseded"
    # Old v1 container was removed on cutover, while v1 image stays in registry/Docker for rollback
    assert any("rel-" in name for name in fake_state.removed_containers)
    assert "branchbox-registry:5000/deploy-proj-dep-a1:v1" in app.state.docker.images._refs

    # 3. Deploy v3 unhealthy -> cleans up candidate, records failed release, preserves live v2
    probe_plan.append((False, 3000))
    dep3_fail = alice_tc.post("/api/projects/proj-dep-a1/deploy", headers=alice_hdrs)
    assert dep3_fail.status_code == 422
    after_fail = alice_tc.get("/api/projects/proj-dep-a1/deployments").json()["deployment"]
    assert after_fail["status"] == "live"
    assert after_fail["active_release_id"] == v2_rel_id
    fail_rels = {r["version"]: r for r in after_fail["releases"]}
    assert fail_rels[3]["status"] == "failed"
    assert "Simulated failing HTTP 500" in (fail_rels[3]["error"] or "")
    assert fail_rels[2]["status"] == "live"
    assert not any(p.name.startswith("_probe-") for p in test_settings.traefik_dynamic_dir.iterdir())

    # 4. Deploy v4 and v5 -> verifies tag retention (only last 3 healthy tags kept: v5, v4, v2)
    probe_plan.extend([(True, 3000), (True, 3000), (True, 3000)])
    assert alice_tc.post("/api/projects/proj-dep-a1/deploy", headers=alice_hdrs).status_code == 201
    assert alice_tc.post("/api/projects/proj-dep-a1/deploy", headers=alice_hdrs).status_code == 201
    imgs = app.state.docker.images._refs
    assert "branchbox-registry:5000/deploy-proj-dep-a1:v5" in imgs
    assert "branchbox-registry:5000/deploy-proj-dep-a1:v4" in imgs
    assert "branchbox-registry:5000/deploy-proj-dep-a1:v2" in imgs
    assert "branchbox-registry:5000/deploy-proj-dep-a1:v1" not in imgs

    # 5. One-click rollback to v4 without rebuilding
    builds_before_rb = len(build_calls)
    rb = alice_tc.post(
        "/api/projects/proj-dep-a1/deployments/rollback",
        headers=alice_hdrs,
        json={"version": 4},
    )
    assert rb.status_code == 200
    assert len(build_calls) == builds_before_rb
    rb_data = rb.json()
    assert rb_data["status"] == "live"
    assert rb_data["image_ref"] == "branchbox-registry:5000/deploy-proj-dep-a1:v4"
    rb_rels = {r["version"]: r for r in rb_data["releases"]}
    assert rb_rels[4]["status"] == "live"
    assert rb_rels[5]["status"] == "superseded"

    # 6. Stop / Restart / Delete lifecycle
    stopped = alice_tc.post("/api/projects/proj-dep-a1/deployments/stop", headers=alice_hdrs)
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "stopped"
    assert not route_file.exists()
    assert fake_state.stopped_containers

    probe_plan.append((True, 3000))
    restarted = alice_tc.post("/api/projects/proj-dep-a1/deployments/restart", headers=alice_hdrs)
    assert restarted.status_code == 200
    assert restarted.json()["status"] == "live"
    assert route_file.is_file()

    deleted = alice_tc.delete("/api/projects/proj-dep-a1/deployments", headers=alice_hdrs)
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert not route_file.exists()
    assert "branchbox-data-proj-dep-a1" not in app.state.docker.volumes._volumes
    assert alice_tc.get("/api/projects/proj-dep-a1/deployments").json()["deployment"] is None


def test_reaper_exempts_deploy_containers_networks_volumes_and_images(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, test_settings, orchestrator, _, _ = isolated_app
    reaper = SandboxReaper(
        settings=test_settings,
        docker_client=app.state.docker,
        sandbox_manager=app.state.sandbox_manager,
        session_orchestrator=orchestrator,
        project_service=app.state.project_service,
    )

    deploy_c = type(
        "FakeDeployC",
        (),
        {
            "id": "cid-deploy",
            "name": "branchbox-deploy-proj1-rel1",
            "labels": {
                "branchbox.managed": "true",
                "branchbox.role": "deploy",
                "branchbox.deployment_id": "dep_123",
                "branchbox.created_at": "1",
            },
            "attrs": {"Created": "2020-01-01T00:00:00Z"},
            "image": type("Img", (), {"id": "branchbox-registry:5000/deploy-proj1:v1"})(),
        },
    )()
    deploy_tap = type(
        "FakeDeployTap",
        (),
        {
            "id": "cid-tap",
            "name": "branchbox-deploy-tap-proj1-rel1",
            "labels": {
                "branchbox.managed": "true",
                "branchbox.role": "tap",
                "branchbox.deployment_id": "dep_123",
                "branchbox.created_at": "1",
            },
            "attrs": {"Created": "2020-01-01T00:00:00Z"},
            "image": type("Img", (), {"id": "branchbox-tap:latest"})(),
        },
    )()
    deploy_net = type(
        "FakeDeployNet",
        (),
        {
            "name": "branchbox-deploy-proj1-rel1",
            "attrs": {"Labels": {"branchbox.managed": "true"}, "Created": "2020-01-01T00:00:00Z"},
        },
    )()
    monkeypatch.setattr(app.state.docker.containers, "list", lambda **kw: [deploy_c, deploy_tap])
    monkeypatch.setattr(app.state.docker.networks, "list", lambda **kw: [deploy_net])
    app.state.docker.images.add("branchbox-registry:5000/deploy-proj1:v1")
    app.state.docker.volumes.create("branchbox-data-proj1", labels={"branchbox.managed": "true"})

    removed_containers: list[str] = []
    removed_nets: list[str] = []

    async def fake_rm_container(ref: str) -> bool:
        removed_containers.append(ref)
        return True

    async def fake_teardown_net(name: str) -> bool:
        removed_nets.append(name)
        return True

    monkeypatch.setattr(app.state.sandbox_manager, "remove_container_if_exists", fake_rm_container)
    monkeypatch.setattr(app.state.sandbox_manager, "teardown_isolated_network", fake_teardown_net)

    reaped = asyncio.run(reaper.reap_expired_sandboxes())
    pruned = asyncio.run(reaper._prune_unused_branchbox_images(force_cache_prune=True))

    assert reaped == 0
    assert pruned == 0
    assert removed_containers == []
    assert removed_nets == []
    assert "branchbox-registry:5000/deploy-proj1:v1" in app.state.docker.images._refs
    assert "branchbox-data-proj1" in app.state.docker.volumes._volumes


def test_build_production_image_rejects_fast_preview_and_avoids_auto_heal(
    isolated_app: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.schemas import DetectedStack, ServiceSpec
    from app.services.builder import BuildError

    _, _, orchestrator, _, _ = isolated_app
    fast_stack = DetectedStack(
        mode="standard",
        languages=["Next.js"],
        preview_mode="fast",
        services=[ServiceSpec(name="web", cmd="npm run dev", port=3000, is_primary_web=True)],
    )

    with pytest.raises(BuildError, match="preview_mode='production'"):
        asyncio.run(
            orchestrator.build_production_image(
                clone_dir=tmp_path,
                img_name="branchbox-registry:5000/deploy-projx:v1",
                stack=fast_stack,
                public_env={},
                build_log=lambda _l: asyncio.sleep(0),
                sys_log=lambda _l: asyncio.sleep(0),
            )
        )

    captured_heal_opts: list[Any] = []

    async def fake_build_single(**kwargs: Any) -> None:
        captured_heal_opts.append(kwargs.get("heal_opts"))

    monkeypatch.setattr(orchestrator, "_build_single_stack", fake_build_single)
    prod_stack = fast_stack.model_copy(update={"preview_mode": "production"})
    asyncio.run(
        orchestrator.build_production_image(
            clone_dir=tmp_path,
            img_name="branchbox-registry:5000/deploy-projx:v1",
            stack=prod_stack,
            public_env={},
            build_log=lambda _l: asyncio.sleep(0),
            sys_log=lambda _l: asyncio.sleep(0),
        )
    )
    assert len(captured_heal_opts) == 1
    assert captured_heal_opts[0].ts_eslint_bypassed is False
    assert captured_heal_opts[0].relaxed_node_install is False
    assert captured_heal_opts[0].node_max_old_space_mb is None
