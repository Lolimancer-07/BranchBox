from __future__ import annotations

import asyncio
from typing import Any

import pytest
from app.schemas import DetectedStack, ServiceSpec, SessionOverrides
from app.services import repo_cache
from app.services.build_scheduler import (
    BUILD_ADMISSION_KEY_PREFIX,
    BUILD_SESSION_SLOT_KEY_PREFIX,
    PRIORITY_BACKGROUND,
    PRIORITY_INTERACTIVE,
    PriorityBuildScheduler,
    SingleFlightBuildCoordinator,
    build_cache_tag,
    compute_build_key,
    img_refs_key,
)
from app.services.builder import (
    PREWARMED_BASE_NODE20,
    PREWARMED_BASE_POLYGLOT,
    PREWARMED_BASE_PYTHON_ML,
    select_prewarmed_base_image,
)
from app.services.warm_pool import WarmPoolManager
from docker.errors import ImageNotFound
from pydantic import ValidationError


class FakeImage:
    def __init__(self, registry: FakeImages, image_id: str) -> None:
        self.registry = registry
        self.id = image_id
        self.tags: list[str] = []

    def tag(self, repository: str, tag: str | None = None) -> bool:
        ref = f"{repository}:{tag or 'latest'}"
        self.registry.images[ref] = self
        self.tags.append(ref)
        return True


class FakeImages:
    def __init__(self) -> None:
        self.images: dict[str, FakeImage] = {}

    def add(self, ref: str) -> FakeImage:
        image = FakeImage(self, f"sha256:{ref}")
        self.images[ref] = image
        return image

    def get(self, ref: str) -> FakeImage:
        try:
            return self.images[ref]
        except KeyError as exc:
            raise ImageNotFound(ref) from exc


class FakeDocker:
    def __init__(self) -> None:
        self.images = FakeImages()


@pytest.mark.asyncio
async def test_scheduler_enforces_global_limit() -> None:
    scheduler = PriorityBuildScheduler(max_concurrent=2, per_session_limit=2)
    release = asyncio.Event()

    async def worker(session_id: str) -> None:
        async with scheduler.slot(session_id):
            await release.wait()

    tasks = [
        asyncio.create_task(worker("s1")),
        asyncio.create_task(worker("s2")),
        asyncio.create_task(worker("s3")),
    ]
    await asyncio.sleep(0.05)
    assert scheduler.active_count == 2
    assert scheduler.waiting_count == 1

    release.set()
    await asyncio.gather(*tasks)
    assert scheduler.active_count == 0


@pytest.mark.asyncio
async def test_scheduler_enforces_per_session_limit() -> None:
    scheduler = PriorityBuildScheduler(max_concurrent=4, per_session_limit=1)
    release = asyncio.Event()

    async def worker() -> None:
        async with scheduler.slot("same-session"):
            await release.wait()

    tasks = [asyncio.create_task(worker()), asyncio.create_task(worker())]
    await asyncio.sleep(0.05)
    assert scheduler.active_count == 1
    assert scheduler.waiting_count == 1

    release.set()
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_scheduler_prioritizes_interactive_over_background() -> None:
    scheduler = PriorityBuildScheduler(max_concurrent=1, per_session_limit=1)
    order: list[str] = []
    release_first = asyncio.Event()

    async def worker(name: str, priority: int) -> None:
        async with scheduler.slot(name, priority=priority):
            order.append(name)
            if name == "holder":
                await release_first.wait()

    holder = asyncio.create_task(worker("holder", PRIORITY_INTERACTIVE))
    await asyncio.sleep(0.02)
    background = asyncio.create_task(worker("background", PRIORITY_BACKGROUND))
    interactive = asyncio.create_task(worker("interactive", PRIORITY_INTERACTIVE))
    await asyncio.sleep(0.05)

    release_first.set()
    await asyncio.gather(holder, background, interactive)
    assert order == ["holder", "interactive", "background"]


@pytest.mark.asyncio
async def test_scheduler_redis_admission_reserves_and_releases_slots(fake_redis: Any) -> None:
    scheduler = PriorityBuildScheduler(
        max_concurrent=1,
        per_session_limit=2,
        redis_client=fake_redis,
        lock_ttl_seconds=60,
    )

    first_release = asyncio.Event()

    async def hold(session_id: str) -> None:
        async with scheduler.slot(session_id):
            await first_release.wait()

    first = asyncio.create_task(hold("s1"))
    await asyncio.sleep(0.01)
    assert scheduler.active_count == 1

    second = asyncio.create_task(hold("s2"))
    await asyncio.sleep(0.05)
    assert scheduler.waiting_count == 1
    first_release.set()
    await asyncio.gather(first, second)
    assert scheduler.active_count == 0

    # Admission tokens are released on exit; a fresh session acquires immediately.
    async with scheduler.slot("s3"):
        assert scheduler.active_count == 1
    assert scheduler.active_count == 0
    assert await fake_redis.get("branchbox:buildsess:s3") is None


@pytest.mark.asyncio
async def test_scheduler_redis_admission_enforces_per_session_limit(fake_redis: Any) -> None:
    scheduler = PriorityBuildScheduler(
        max_concurrent=4,
        per_session_limit=1,
        redis_client=fake_redis,
        lock_ttl_seconds=60,
    )
    release = asyncio.Event()

    async def hold() -> None:
        async with scheduler.slot("same-session"):
            await release.wait()

    first = asyncio.create_task(hold())
    await asyncio.sleep(0.01)
    second = asyncio.create_task(hold())
    await asyncio.sleep(0.05)
    assert scheduler.waiting_count == 1

    release.set()
    await asyncio.gather(first, second)
    assert scheduler.active_count == 0
    assert await fake_redis.get("branchbox:buildsess:same-session") is None


@pytest.mark.asyncio
async def test_scheduler_redis_admission_falls_back_to_queue_when_slot_busy(fake_redis: Any) -> None:
    scheduler = PriorityBuildScheduler(
        max_concurrent=1,
        per_session_limit=2,
        redis_client=fake_redis,
        lock_ttl_seconds=60,
    )

    first_release = asyncio.Event()

    async def hold(session_id: str) -> None:
        async with scheduler.slot(session_id):
            await first_release.wait()

    first = asyncio.create_task(hold("holder"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(hold("queued"))
    await asyncio.sleep(0.05)
    assert scheduler.waiting_count == 1
    first_release.set()
    await asyncio.gather(first, second)


@pytest.mark.asyncio
async def test_single_flight_coalesces_identical_builds_and_tracks_refs(fake_redis: Any) -> None:
    docker = FakeDocker()
    coordinator = SingleFlightBuildCoordinator(fake_redis, docker)  # type: ignore[arg-type]
    build_calls = 0

    async def build_fn() -> None:
        nonlocal build_calls
        build_calls += 1
        await asyncio.sleep(0.05)
        for idx in range(3):
            docker.images.add(f"instance-{idx}:latest")

    results = await asyncio.gather(
        *(
            coordinator.execute_or_reuse(
                build_key="abc123",
                instance_id=f"inst-{idx}",
                instance_img_name=f"instance-{idx}:latest",
                build_fn=build_fn,
                log_cb=lambda _line: asyncio.sleep(0),
            )
            for idx in range(3)
        )
    )

    assert build_calls == 1
    assert results[0] == (False, False)
    assert all(cache_hit and deduped for cache_hit, deduped in results[1:])
    cache_tag = build_cache_tag("abc123")
    for idx in range(3):
        assert await fake_redis.scard(img_refs_key(cache_tag)) == 3
        assert docker.images.get(f"instance-{idx}:latest") is docker.images.get(cache_tag)

    # A later build with the same key is served from the local image cache.
    later_calls = 0

    async def later_build() -> None:
        nonlocal later_calls
        later_calls += 1

    cache_hit, deduped = await coordinator.execute_or_reuse(
        build_key="abc123",
        instance_id="inst-later",
        instance_img_name="instance-later:latest",
        build_fn=later_build,
        log_cb=lambda _line: asyncio.sleep(0),
    )
    assert (cache_hit, deduped) == (True, False)
    assert later_calls == 0

    await coordinator.release_instance_refs("inst-0")
    assert await fake_redis.scard(img_refs_key(cache_tag)) == 3  # inst-1, inst-2, inst-later


def test_build_key_ignores_secret_values_and_scopes_private_repos() -> None:
    stack = DetectedStack(
        services=[
            ServiceSpec(
                name="app",
                cmd="run",
                env={"API_TOKEN": "secret-one", "PUBLIC_FLAG": "on"},
            )
        ]
    )
    same_stack = stack.model_copy(
        update={
            "services": [
                ServiceSpec(
                    name="app",
                    cmd="run",
                    env={"API_TOKEN": "secret-two", "PUBLIC_FLAG": "on"},
                )
            ]
        }
    )
    key = compute_build_key(
        canonical_repo_url="https://github.com/acme/app",
        commit_sha="deadbeef",
        stack=stack,
        public_env={},
        owner_id="user:alice",
        is_private=False,
    )
    same_key = compute_build_key(
        canonical_repo_url="https://github.com/acme/app",
        commit_sha="deadbeef",
        stack=same_stack,
        public_env={},
        owner_id="user:bob",
        is_private=False,
    )
    private_key = compute_build_key(
        canonical_repo_url="https://github.com/acme/app",
        commit_sha="deadbeef",
        stack=stack,
        public_env={},
        owner_id="user:bob",
        is_private=True,
    )
    assert key == same_key
    assert private_key != key


def test_mirror_keys_isolate_private_repos_per_owner() -> None:
    public_a = repo_cache.compute_mirror_key(
        "https://github.com/acme/app", owner_scope="alice", is_private=False
    )
    public_b = repo_cache.compute_mirror_key(
        "https://github.com/acme/app", owner_scope="bob", is_private=False
    )
    private_a = repo_cache.compute_mirror_key(
        "https://github.com/acme/app", owner_scope="alice", is_private=True
    )
    private_b = repo_cache.compute_mirror_key(
        "https://github.com/acme/app", owner_scope="bob", is_private=True
    )
    assert public_a == public_b
    assert private_a != private_b
    assert private_a != public_a


@pytest.mark.asyncio
async def test_mirror_clone_falls_back_to_direct_shallow_clone(monkeypatch: Any, tmp_path: Any) -> None:
    calls: list[str] = []

    async def failing_run(*_args: Any, **_kwargs: Any) -> int:
        return 1

    async def fake_shallow(
        clone_url: str,
        branch: str,
        dest_dir: Any,
        log_cb: Any,
        **_kwargs: Any,
    ) -> str:
        del clone_url, branch, log_cb
        calls.append("shallow")
        dest_dir.mkdir(parents=True, exist_ok=True)
        return "f" * 40

    monkeypatch.setattr(repo_cache, "_run_streaming_command", failing_run)
    monkeypatch.setattr(repo_cache, "shallow_clone_repo", fake_shallow)

    sha, cache_hit = await repo_cache.clone_with_mirror_cache(
        clone_url="https://github.com/acme/app",
        branch="main",
        dest_dir=tmp_path / "clone",
        cache_dir=tmp_path / "mirrors",
        owner_scope="alice",
        log_cb=lambda _line: asyncio.sleep(0),
    )
    assert calls == ["shallow"]
    assert sha == "f" * 40
    assert cache_hit is False


@pytest.mark.asyncio
async def test_mirror_clone_disabled_uses_direct_clone(monkeypatch: Any, tmp_path: Any) -> None:
    calls: list[str] = []

    async def fake_shallow(
        clone_url: str,
        branch: str,
        dest_dir: Any,
        log_cb: Any,
        **_kwargs: Any,
    ) -> str:
        del clone_url, branch, log_cb
        calls.append("shallow")
        dest_dir.mkdir(parents=True, exist_ok=True)
        return "a" * 40

    monkeypatch.setattr(repo_cache, "shallow_clone_repo", fake_shallow)
    sha, cache_hit = await repo_cache.clone_with_mirror_cache(
        clone_url="https://github.com/acme/app",
        branch="main",
        dest_dir=tmp_path / "clone",
        cache_dir=tmp_path / "mirrors",
        owner_scope="alice",
        log_cb=lambda _line: asyncio.sleep(0),
        enabled=False,
    )
    assert calls == ["shallow"]
    assert sha == "a" * 40
    assert cache_hit is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"root_subdir": "../../etc"},
        {"dockerfile_path": "/etc/passwd"},
        {"selected_apps": ["../outside"]},
    ],
)
def test_session_overrides_cannot_escape_clone_root(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SessionOverrides(**kwargs)


def test_select_prewarmed_base_image_prefers_matching_cached_variant() -> None:
    docker = FakeDocker()
    docker.images.add(PREWARMED_BASE_NODE20)
    docker.images.add(PREWARMED_BASE_PYTHON_ML)
    docker.images.add(PREWARMED_BASE_POLYGLOT)

    node_stack = DetectedStack(has_node=True)
    py_ml_stack = DetectedStack(has_python=True, has_ml=True)
    polyglot_stack = DetectedStack(has_node=True, has_python=True, has_c=True)

    assert select_prewarmed_base_image(node_stack, docker) == PREWARMED_BASE_NODE20  # type: ignore[arg-type]
    assert select_prewarmed_base_image(py_ml_stack, docker) == PREWARMED_BASE_PYTHON_ML  # type: ignore[arg-type]
    assert select_prewarmed_base_image(polyglot_stack, docker) == PREWARMED_BASE_POLYGLOT  # type: ignore[arg-type]
    assert select_prewarmed_base_image(node_stack, docker, force_cold=True) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_scheduler_redis_admission_blocks_until_external_lease_released(fake_redis: Any) -> None:
    import time

    scheduler = PriorityBuildScheduler(
        max_concurrent=1,
        per_session_limit=2,
        redis_client=fake_redis,
        lock_ttl_seconds=60,
    )
    global_key = f"{BUILD_ADMISSION_KEY_PREFIX}zset"
    other_sess_key = f"{BUILD_SESSION_SLOT_KEY_PREFIX}external"
    await fake_redis.zadd(global_key, {"external-token": time.time()})
    await fake_redis.zadd(other_sess_key, {"external-token": time.time()})

    entered = asyncio.Event()

    async def worker() -> None:
        async with scheduler.slot("s-wait"):
            entered.set()

    task = asyncio.create_task(worker())
    await asyncio.sleep(0.08)
    assert not entered.is_set()

    await fake_redis.zrem(global_key, "external-token")
    await fake_redis.zrem(other_sess_key, "external-token")
    await asyncio.wait_for(task, timeout=2.0)
    assert entered.is_set()


@pytest.mark.asyncio
async def test_warm_pool_manager_and_prewarm_endpoint(isolated_app: Any) -> None:
    from fastapi.testclient import TestClient

    app, settings, _orch, _snaps, _redis = isolated_app
    docker = app.state.docker
    docker.images.add(PREWARMED_BASE_NODE20)
    settings.warm_pool_enabled = True
    settings.warm_pool_target_count = 1
    manager = WarmPoolManager(settings=settings, docker_client=docker)
    res = await manager.run_prewarm()
    assert res.status == "ok"
    assert PREWARMED_BASE_NODE20 in res.prewarmed_images
    assert res.warm_pool_ready == 1

    tc = TestClient(app)
    unauth = tc.post("/api/system/prewarm")
    assert unauth.status_code == 401

    user_login = tc.post("/api/auth/login", json={"access_key": "user-passcode-123", "mode": "passcode"})
    assert user_login.status_code == 200
    tok = tc.post(
        "/api/auth/token",
        headers={"X-CSRF-Token": user_login.json()["csrf_token"], "Origin": "http://localhost:3002"},
    ).json()["token"]
    forbidden = tc.post("/api/system/prewarm", headers={"Authorization": f"Bearer {tok}"})
    assert forbidden.status_code == 403

    admin_res = tc.post("/api/system/prewarm", headers={"X-BranchBox-Admin-Key": "admin-bypass-456"})
    assert admin_res.status_code == 200
    body = admin_res.json()
    assert body["status"] == "ok"
    assert body["warm_pool_ready"] == 1


@pytest.mark.asyncio
async def test_fast_clone_with_mirror_cache_and_cooldown(tmp_path: Any) -> None:
    import subprocess

    upstream = tmp_path / "upstream.git"
    work = tmp_path / "upstream-work"
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, stdout=subprocess.DEVNULL)
    (work / "index.js").write_text("console.log('hi');\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "config", "user.email", "test@branchbox.dev"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["git", "clone", "--bare", str(work), str(upstream)], check=True, stderr=subprocess.DEVNULL)

    cache_dir = tmp_path / "mirrors"
    logs: list[str] = []

    async def log_cb(line: str) -> None:
        logs.append(line)

    sha1, hit1 = await repo_cache.fast_clone_with_mirror_cache(
        clone_url=f"file://{upstream}",
        branch="main",
        dest_dir=tmp_path / "dest1",
        cache_dir=cache_dir,
        owner_scope="alice",
        log_cb=log_cb,
        fetch_cooldown_seconds=60.0,
    )
    assert hit1 is False
    assert len(sha1) == 40
    assert (tmp_path / "dest1" / "index.js").is_file()

    sha2, hit2 = await repo_cache.fast_clone_with_mirror_cache(
        clone_url=f"file://{upstream}",
        branch="main",
        dest_dir=tmp_path / "dest2",
        cache_dir=cache_dir,
        owner_scope="alice",
        log_cb=log_cb,
        fetch_cooldown_seconds=60.0,
    )
    assert hit2 is True
    assert sha2 == sha1
    assert any("skipping fetch" in ln for ln in logs)


@pytest.mark.asyncio
async def test_reaper_keeps_fresh_build_cache_images_until_ttl(fake_redis: Any, tmp_path: Any) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from app.config import Settings
    from app.services.reaper import SandboxReaper

    class CacheDocker:
        def __init__(self) -> None:
            self.removed: list[str] = []
            self.containers = SimpleNamespace(list=lambda **_kw: [])
            now_iso = datetime.now(UTC).isoformat()
            old_iso = "2020-01-01T00:00:00Z"
            self._imgs = [
                SimpleNamespace(id="sha256:freshcache", tags=["branchbox-cache-fresh:latest"], labels={}, attrs={"Created": now_iso}),
                SimpleNamespace(id="sha256:oldcache", tags=["branchbox-cache-old:latest"], labels={}, attrs={"Created": old_iso}),
                SimpleNamespace(id="sha256:orphaninst", tags=["branchbox-inst-1:latest"], labels={}, attrs={"Created": now_iso}),
            ]
            self.images = SimpleNamespace(
                list=lambda: self._imgs,
                remove=lambda image, force=True: self.removed.append(image),
                prune=lambda **_kw: None,
            )

    docker = CacheDocker()
    settings = Settings(SANDBOX_BASE_DIR=tmp_path, CACHE_IMAGE_TTL_SECONDS=1800)
    orch = SimpleNamespace(redis=fake_redis)
    sm = SimpleNamespace()
    reaper = SandboxReaper(settings=settings, docker_client=docker, sandbox_manager=sm, session_orchestrator=orch)  # type: ignore[arg-type]

    removed_normal = await reaper._prune_unused_branchbox_images(force_cache_prune=False)
    assert removed_normal == 2
    assert "sha256:freshcache" not in docker.removed
    assert "sha256:oldcache" in docker.removed
    assert "sha256:orphaninst" in docker.removed


@pytest.mark.asyncio
async def test_worker_prewarmed_base_skips_light_node_and_uses_registry_polyglot() -> None:
    from app.services import builder

    builder._REGISTRY_BASE_CACHE.clear()

    light_node = DetectedStack(has_node=True, node_package_manager="npm")
    assert (
        await builder._resolve_worker_prewarmed_base(
            stack=light_node,
            mode="fast_standard",
            build_worker_url="http://build-worker:8090",
            cache_registry="registry:5000",
            force_cold=False,
            docker_client=None,
        )
        is None
    )

    poly = DetectedStack(has_node=True, has_python=True, has_c=True)
    resolved = await builder._resolve_worker_prewarmed_base(
        stack=poly,
        mode="polyglot",
        build_worker_url="http://build-worker:8090",
        cache_registry="registry:5000",
        force_cold=False,
        docker_client=None,
    )
    assert resolved == PREWARMED_BASE_POLYGLOT

    builder.mark_worker_prewarmed_unavailable("registry:5000", PREWARMED_BASE_POLYGLOT)
    assert (
        await builder._resolve_worker_prewarmed_base(
            stack=poly,
            mode="polyglot",
            build_worker_url="http://build-worker:8090",
            cache_registry="registry:5000",
            force_cold=False,
            docker_client=None,
        )
        is None
    )
    builder._REGISTRY_BASE_CACHE.clear()


def test_polyglot_placeholder_public_env_and_tap_replacement(tmp_path: Any) -> None:
    import importlib.util
    import json
    import sys

    from app.config import Settings
    from app.services.sandbox_manager import SandboxManager

    settings = Settings(SANDBOX_BASE_DIR=tmp_path)
    sm = SandboxManager(settings=settings, docker_client=FakeDocker())  # type: ignore[arg-type]
    stack = DetectedStack(
        mode="polyglot_supervisor",
        has_node=True,
        secondary_http_port=8000,
        secondary_ws_port=8765,
    )
    _, pub_a = sm.compute_secondary_routes("main--uav-aaaa1111", stack)
    _, pub_b = sm.compute_secondary_routes("main--uav-bbbb2222", stack)
    build_a, rep_a = sm.build_placeholder_public_env(pub_a, stack)
    build_b, _ = sm.build_placeholder_public_env(pub_b, stack)

    assert build_a == build_b
    assert (
        compute_build_key(
            canonical_repo_url="https://github.com/acme/uav",
            commit_sha="deadbeef",
            stack=stack,
            public_env=build_a,
            owner_id="user:alice",
            is_private=False,
        )
        == compute_build_key(
            canonical_repo_url="https://github.com/acme/uav",
            commit_sha="deadbeef",
            stack=stack,
            public_env=build_b,
            owner_id="user:bob",
            is_private=False,
        )
    )

    tap_path = tmp_path / ".." / "apps" / "tap-sidecar" / "tap_proxy.py"
    if not tap_path.exists():
        from pathlib import Path

        tap_path = Path(__file__).resolve().parents[1] / "apps" / "tap-sidecar" / "tap_proxy.py"
    old_env = __import__("os").environ.get("BRANCHBOX_URL_REPLACEMENTS")
    __import__("os").environ["BRANCHBOX_URL_REPLACEMENTS"] = json.dumps(rep_a)
    try:
        spec = importlib.util.spec_from_file_location("branchbox_tap_proxy_test", tap_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules["branchbox_tap_proxy_test"] = mod
        spec.loader.exec_module(mod)
        bundle = b'const api="http://bb-api.branchbox.invalid";const ws="ws://bb-ws.branchbox.invalid";'
        rewritten = mod.apply_url_replacements(bundle, "application/javascript")
        assert pub_a["NEXT_PUBLIC_API_URL"].encode() in rewritten
        assert pub_a["NEXT_PUBLIC_WS_URL"].encode() in rewritten
        assert b"branchbox.invalid" not in rewritten
    finally:
        if old_env is None:
            __import__("os").environ.pop("BRANCHBOX_URL_REPLACEMENTS", None)
        else:
            __import__("os").environ["BRANCHBOX_URL_REPLACEMENTS"] = old_env


@pytest.mark.asyncio
async def test_warm_pool_background_prebuild_invokes_orchestrator(tmp_path: Any) -> None:
    from app.config import Settings

    calls: list[tuple[str, str, str]] = []

    class FakeOrch:
        async def prebuild_repo_branch(self, *, repo_url: str, branch: str, preset_id: str = "preset") -> tuple[str, bool]:
            calls.append((preset_id, repo_url, branch))
            return "k123", False

    settings = Settings(
        SANDBOX_BASE_DIR=tmp_path,
        WARM_POOL_ENABLED=True,
        WARM_POOL_TARGET_COUNT=2,
    )
    docker = FakeDocker()
    manager = WarmPoolManager(settings=settings, docker_client=docker)  # type: ignore[arg-type]
    await manager.run_prewarm(orchestrator=FakeOrch())  # type: ignore[arg-type]
    assert manager._prewarm_task is not None
    await manager._prewarm_task
    assert len(calls) >= 2
    assert any("express-hello-world" in repo for _, repo, _ in calls)
    assert any(branch == "crc/add-confetti" for _, _, branch in calls)


def test_bb_pip_install_uses_batch_unpinned_uv_before_per_pkg_fallback(tmp_path: Any, monkeypatch: Any) -> None:
    import importlib.util
    from pathlib import Path

    mod_path = (
        Path(__file__).resolve().parents[1]
        / "apps"
        / "orchestrator"
        / "app"
        / "templates"
        / "bb_pip_install.py"
    )
    spec = importlib.util.spec_from_file_location("bb_pip_install_mod", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    req_file = tmp_path / "requirements.txt"
    req_file.write_text(
        "earthengine-api==0.1.415\ngeemap==0.34.5\nuvicorn[standard]==0.30.6\n",
        encoding="utf-8",
    )

    uv_calls: list[list[str]] = []
    pip_calls: list[list[str]] = []

    def fake_uv(args: list[str]) -> int:
        uv_calls.append(args)
        return 1 if args[:1] == ["-r"] else 0

    def fake_pip(args: list[str]) -> int:
        pip_calls.append(args)
        return 0

    monkeypatch.setattr(mod, "_run_uv_pip", fake_uv)
    monkeypatch.setattr(mod, "_run_pip", fake_pip)

    mod.install_requirements_file(req_file)

    assert len(uv_calls) == 2
    assert uv_calls[0] == ["-r", str(req_file)]
    assert uv_calls[1] == ["earthengine-api", "geemap", "uvicorn[standard]"]
    assert pip_calls == []


def test_format_supervisor_cmd_encodes_multiline_scripts() -> None:
    import base64

    from app.services.builder import _format_supervisor_cmd

    multiline = "python -c \"\nimport http.server\nprint('hi')\n\""
    formatted = _format_supervisor_cmd(multiline)
    assert "\n" not in formatted
    assert "\r" not in formatted
    assert "%" not in formatted
    assert base64.b64encode(multiline.encode()).decode("ascii") in formatted


def test_vite_secondary_routes_use_placeholder_replacements(tmp_path: Any) -> None:
    from app.config import Settings
    from app.services.sandbox_manager import SandboxManager

    settings = Settings(SANDBOX_BASE_DIR=tmp_path, BRANCHBOX_DOMAIN="localtest.me")
    mgr = SandboxManager(settings=settings, docker_client=FakeDocker())  # type: ignore[arg-type]
    stack = DetectedStack(
        mode="polyglot_supervisor",
        has_node=True,
        has_python=True,
        primary_web_port=3000,
        secondary_http_port=8000,
        secondary_ws_port=8765,
    )
    sec_urls, pub_env = mgr.compute_secondary_routes("main--repo-1", stack)
    assert sec_urls["api"].endswith(":8000") or "api--main--repo-1.localtest.me" in sec_urls["api"]
    assert pub_env["VITE_API_URL"] == sec_urls["api"]
    assert pub_env["VITE_WS_URL"] == sec_urls["ws"]

    build_env, replacements = mgr.build_placeholder_public_env(pub_env, stack)
    assert build_env["VITE_API_URL"] == "http://bb-api.branchbox.invalid"
    assert build_env["VITE_WS_URL"] == "ws://bb-ws.branchbox.invalid"
    assert replacements["http://bb-api.branchbox.invalid"] == sec_urls["api"]
    assert replacements["ws://bb-ws.branchbox.invalid"] == sec_urls["ws"]


def test_vite_uses_direct_binary_before_pnpm_exec(tmp_path: Any) -> None:
    from app.services.detector import detect_stack

    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text(
        '{"name":"ui","packageManager":"pnpm@10.0.0","dependencies":{"vite":"5.4.8","react":"18.3.1"},"scripts":{"dev":"vite","build":"vite build"}}',
        encoding="utf-8",
    )
    stack = detect_stack(tmp_path)
    web_svc = next(s for s in stack.services if s.is_primary_web)
    assert "VITE_CMD=$(command -v vite || true)" in web_svc.cmd
    assert '"$VITE_CMD" preview --host 0.0.0.0 --port 3000' in web_svc.cmd
    assert "pnpm exec vite preview" in web_svc.cmd


def test_build_worker_skips_sync_export_cache_by_default() -> None:
    import importlib.util
    from pathlib import Path

    worker_path = Path(__file__).resolve().parents[1] / "apps" / "build-worker" / "worker.py"
    spec = importlib.util.spec_from_file_location("bb_build_worker_mod", worker_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.BUILDKIT_EXPORT_CACHE is False


def test_repair_contained_symlinks_fixes_dangling_host_links_only_within_clone(tmp_path: Any) -> None:
    import tarfile
    from pathlib import Path

    from app.services.builder import _create_sanitized_context_tar, _repair_contained_symlinks

    target_dir = tmp_path / "data-ingestion"
    target_dir.mkdir()
    (target_dir / "__init__.py").write_text("", encoding="utf-8")

    dangling_in_repo = tmp_path / "data_ingestion"
    dangling_in_repo.symlink_to("/home/dev/other_machine/data-ingestion")

    dangling_external = tmp_path / "escape_link"
    dangling_external.symlink_to("/nonexistent_host_dir/etc/passwd")

    count = _repair_contained_symlinks(tmp_path)
    assert count == 1
    assert dangling_in_repo.exists()
    assert (dangling_in_repo / "__init__.py").is_file()
    assert dangling_in_repo.readlink() == Path("data-ingestion")
    assert not dangling_external.exists()

    ctx_tar = tmp_path.parent / f"{tmp_path.name}-ctx.tar.gz"
    _create_sanitized_context_tar(tmp_path, ctx_tar)
    with tarfile.open(ctx_tar, "r:*") as tf:
        names = tf.getnames()
    assert "data_ingestion" in names
    assert "escape_link" not in names


def test_diagnostics_does_not_misclassify_sha256_137_as_oom() -> None:
    from app.services.diagnostics import classify_failure
    from app.services.sandbox_manager import SandboxStartupError

    sha_detail = classify_failure(
        SandboxStartupError("Source contains parsing errors in supervisord"),
        failing_stage="health_probe",
        logs=["#32 writing layer sha256:f5bdaf4b82cc46acd8ee1137640212c3c5a682cc6f4da47dc done"],
    )
    assert sha_detail.error_code == "startup_failed"

    real_oom = classify_failure(
        SandboxStartupError("Container exited with exit code 137"),
        failing_stage="health_probe",
        logs=["Container died with status exited (137)"],
    )
    assert real_oom.error_code == "oom_killed"

    crash_loop = classify_failure(
        SandboxStartupError("Supervised service 'main' crashed repeatedly during startup. Last output: NameError: name 'Any' is not defined"),
        failing_stage="health_probe",
        logs=["[branchbox] Started safe loopback forwarder (eth0:45815 -> 127.0.0.1:45815)"],
    )
    assert crash_loop.error_code == "startup_failed"


@pytest.mark.asyncio
async def test_wait_for_polyglot_ready_runs_degraded_when_primary_web_healthy_or_fails_if_primary_crashes(monkeypatch: Any) -> None:
    from app.schemas import ServiceHealth, ServiceSpec
    from app.services import health_prober

    class FakeContainer:
        def logs(self, tail: int = 80) -> bytes:
            return b"[main] NameError: name 'Any' is not defined\n[web] NameError: primary failed\n"

    class FakeContainers:
        def get(self, _cid: str) -> FakeContainer:
            return FakeContainer()

    class FakeDockerClient:
        containers = FakeContainers()

    async def noop_update(_h: Any) -> None:
        pass

    async def noop_log(_m: str) -> None:
        pass

    # 1. Secondary 'main' crashes repeatedly while primary 'web' is healthy -> degrades cleanly and runs!
    pids_secondary = iter([101, 102, 103, 104])

    async def fake_inspect_secondary_crash(**_kwargs: Any) -> tuple[str, list[ServiceHealth], bool, int | None, list[int]]:
        pid = next(pids_secondary)
        return (
            "running",
            [
                ServiceHealth(name="main", state="RUNNING", pid=pid, port=8000, port_open=False),
                ServiceHealth(name="web", state="RUNNING", pid=200, port=3000, port_open=True, http_ok=True, is_primary_web=True),
            ],
            True,
            3000,
            [],
        )

    monkeypatch.setattr(health_prober, "inspect_polyglot_health", fake_inspect_secondary_crash)
    stack = DetectedStack(
        mode="polyglot_supervisor",
        primary_web_port=3000,
        services=[
            ServiceSpec(name="main", cmd="uvicorn main:app", cwd="/app/backend", port=8000, kind="python_web"),
            ServiceSpec(name="web", cmd="vite preview", cwd="/app/frontend", port=3000, is_primary_web=True, kind="node_web"),
        ],
    )
    health_res = await health_prober.wait_for_polyglot_ready(
        docker_client=FakeDockerClient(),  # type: ignore[arg-type]
        container_id="cid-1",
        router_name="r1",
        host_header="h1",
        traefik_api_url="http://traefik:8080",
        traefik_proxy_url="http://traefik:80",
        stack=stack,
        timeout_seconds=120,
        on_services_update=noop_update,
        log_cb=noop_log,
    )
    by_name = {s.name: s for s in health_res}
    assert by_name["web"].state == "RUNNING"
    assert by_name["main"].state == "FATAL"
    assert "NameError: name 'Any' is not defined" in (by_name["main"].detail or "")

    # 2. Primary 'web' crashes repeatedly -> fails fast with PolyglotStartupError!
    pids_primary = iter([201, 202, 203, 204])

    async def fake_inspect_primary_crash(**_kwargs: Any) -> tuple[str, list[ServiceHealth], bool, int | None, list[int]]:
        pid = next(pids_primary)
        return (
            "running",
            [
                ServiceHealth(name="web", state="RUNNING", pid=pid, port=3000, port_open=False, http_ok=False, is_primary_web=True),
            ],
            False,
            None,
            [],
        )

    monkeypatch.setattr(health_prober, "inspect_polyglot_health", fake_inspect_primary_crash)
    with pytest.raises(health_prober.PolyglotStartupError) as exc_info:
        await health_prober.wait_for_polyglot_ready(
            docker_client=FakeDockerClient(),  # type: ignore[arg-type]
            container_id="cid-2",
            router_name="r2",
            host_header="h2",
            traefik_api_url="http://traefik:8080",
            traefik_proxy_url="http://traefik:80",
            stack=stack,
            timeout_seconds=120,
            on_services_update=noop_update,
            log_cb=noop_log,
        )
    assert "crashed repeatedly during startup" in str(exc_info.value)


@pytest.mark.asyncio
async def test_tap_proxy_retries_localhost_host_for_vite_allowed_hosts() -> None:
    import importlib.util
    from pathlib import Path

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    tap_path = Path(__file__).resolve().parents[1] / "apps" / "tap-sidecar" / "tap_proxy.py"
    spec = importlib.util.spec_from_file_location("tap_proxy_vite_mod", tap_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    seen_hosts: list[str] = []

    async def upstream_handler(request: web.Request) -> web.Response:
        host = request.headers.get("Host", "")
        seen_hosts.append(host)
        if not host.startswith("localhost"):
            return web.Response(status=403, text='Blocked request. This host ("demo.localtest.me") is not allowed.')
        return web.Response(status=200, text="<html>ok</html>", content_type="text/html")

    upstream_app = web.Application()
    upstream_app.router.add_get("/", upstream_handler)
    upstream_server = TestServer(upstream_app)
    await upstream_server.start_server()
    try:
        old_host = mod.UPSTREAM_HOST
        mod.UPSTREAM_HOST = "127.0.0.1"
        state = mod.TapState()
        state.primary_upstream_port = upstream_server.port
        proxy_app = web.Application()
        proxy_app.router.add_route("*", "/{tail:.*}", mod.make_proxy_handler(state, upstream_server.port, is_primary=True))
        try:
            async with TestClient(TestServer(proxy_app)) as client:
                resp = await client.get("/", headers={"Host": "demo.localtest.me"})
                assert resp.status == 200
                assert "<html>ok</html>" in await resp.text()
                resp2 = await client.get("/", headers={"Host": "demo.localtest.me"})
                assert resp2.status == 200
                assert seen_hosts[0] == "demo.localtest.me"
                assert seen_hosts[1].startswith("localhost:")
                assert seen_hosts[2].startswith("localhost:")
        finally:
            await state.close()
            mod.UPSTREAM_HOST = old_host
    finally:
        await upstream_server.close()


def test_detector_ignores_agent_skills_mobile_wrappers_and_wasm_rust_crates(tmp_path: Any) -> None:
    from app.services.builder import can_use_fast_standard
    from app.services.detector import detect_stack

    (tmp_path / "package.json").write_text(
        '{"name":"magick-web","packageManager":"pnpm@10.0.0","dependencies":{"next":"15.0.0","react":"19.0.0"},"scripts":{"dev":"next dev","build":"next build","start":"next start"}}',
        encoding="utf-8",
    )
    (tmp_path / "pnpm-workspace.yaml").write_text("packages:\n  - apps/*\n", encoding="utf-8")

    # Agent skill metadata with requirements.txt should not mark repo as Python
    skill_dir = tmp_path / ".agents" / "skills" / "ui-styling" / "scripts"
    skill_dir.mkdir(parents=True)
    (skill_dir / "requirements.txt").write_text("pillow\n", encoding="utf-8")

    # Rust WASM/FFI library crate + target/ build artifacts should not trigger rust_web
    engine_dir = tmp_path / "engine" / "crates" / "studio-codecs"
    engine_dir.mkdir(parents=True)
    (tmp_path / "engine" / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/studio-codecs"]\n', encoding="utf-8")
    (engine_dir / "Cargo.toml").write_text('[package]\nname = "studio-codecs"\nversion = "0.1.0"\n', encoding="utf-8")
    (tmp_path / "engine" / "target" / "release").mkdir(parents=True)
    (tmp_path / "engine" / "target" / "release" / "libstudio.a").write_bytes(b"0" * 64)

    # Android Capacitor wrapper should not poison web app with Java
    android_dir = tmp_path / "android" / "app" / "src"
    android_dir.mkdir(parents=True)
    (tmp_path / "android" / "build.gradle.kts").write_text("plugins {}\n", encoding="utf-8")
    (android_dir / "MainActivity.java").write_text("class MainActivity {}\n", encoding="utf-8")

    stack = detect_stack(tmp_path)
    assert stack.has_python is False
    assert stack.python_requirements_files == []
    assert "Java" not in stack.languages
    assert all(svc.kind != "rust_web" for svc in stack.services)
    assert stack.mode == "nixpacks"
    assert can_use_fast_standard(tmp_path, stack) is True


def test_create_sanitized_context_tar_skips_cargo_target_gradle_and_agent_dirs(tmp_path: Any) -> None:
    import tarfile

    from app.services.builder import _create_sanitized_context_tar

    (tmp_path / "package.json").write_text('{"name":"app"}\n', encoding="utf-8")
    (tmp_path / "engine").mkdir()
    (tmp_path / "engine" / "Cargo.toml").write_text('[package]\nname="x"\n', encoding="utf-8")
    (tmp_path / "engine" / "target" / "release").mkdir(parents=True)
    (tmp_path / "engine" / "target" / "release" / "libx.a").write_bytes(b"1234")

    (tmp_path / "android" / "app" / "build" / "outputs").mkdir(parents=True)
    (tmp_path / "android" / "app" / "build" / "outputs" / "app.apk").write_bytes(b"apk")
    (tmp_path / "android" / ".gradle").mkdir(parents=True)
    (tmp_path / "android" / ".gradle" / "cache.bin").write_bytes(b"g")

    (tmp_path / ".agents" / "skills").mkdir(parents=True)
    (tmp_path / ".agents" / "skills" / "req.txt").write_text("foo\n", encoding="utf-8")

    # Non-Cargo 'target' directory in app source must still be preserved
    (tmp_path / "src" / "target").mkdir(parents=True)
    (tmp_path / "src" / "target" / "helper.py").write_text("x = 1\n", encoding="utf-8")

    out_tar = tmp_path.parent / "ctx.tar.gz"
    _create_sanitized_context_tar(tmp_path, out_tar)
    with tarfile.open(out_tar, "r:*") as tf:
        names = set(tf.getnames())

    assert "package.json" in names
    assert "src/target/helper.py" in names
    assert not any(n.startswith("engine/target") for n in names)
    assert not any(n.startswith("android/app/build") for n in names)
    assert not any(n.startswith("android/.gradle") for n in names)
    assert not any(n.startswith(".agents") for n in names)


def test_optimize_nixpacks_dockerfile_shares_cache_ids_and_caches_nix_tarballs(tmp_path: Any) -> None:
    import importlib.util
    from pathlib import Path

    worker_path = Path(__file__).resolve().parents[1] / "apps" / "build-worker" / "worker.py"
    spec = importlib.util.spec_from_file_location("bb_worker_opt_test", worker_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    df = tmp_path / "Dockerfile"
    df.write_text(
        "\n".join(
            [
                "FROM ghcr.io/railwayapp/nixpacks:ubuntu-1745885067",
                "RUN nix-env -if .nixpacks/nixpkgs-abc.nix && nix-collect-garbage -d",
                "RUN --mount=type=cache,id=BmTod10dMk-/root/npm,target=/root/.npm npm i",
                "RUN --mount=type=cache,id=BmTod10dMk-pnpm,target=/root/.local/share/pnpm/store pnpm i",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    mod._optimize_nixpacks_dockerfile(df)
    text = df.read_text(encoding="utf-8")
    assert "RUN --mount=type=cache,target=/root/.cache/nix nix-env -if .nixpacks/nixpkgs-abc.nix" in text
    assert "id=BmTod10dMk-" not in text
    assert "--mount=type=cache,target=/root/.npm npm i" in text
    assert "--mount=type=cache,target=/root/.local/share/pnpm/store pnpm i" in text


def test_detector_deduplicates_from_pkg_import_submodule_and_utils_streamlit_helpers(tmp_path: Any) -> None:
    from app.services.detector import detect_stack

    (tmp_path / "requirements.txt").write_text("streamlit\npandas\n", encoding="utf-8")
    (tmp_path / "app.py").write_text(
        "import streamlit as st\nfrom utils import styling\nst.title('hi')\n",
        encoding="utf-8",
    )
    (tmp_path / "utils").mkdir()
    (tmp_path / "utils" / "styling.py").write_text(
        "import streamlit as st\ndef apply():\n    st.markdown('<style></style>')\n",
        encoding="utf-8",
    )
    stack = detect_stack(tmp_path)
    assert [s.name for s in stack.services] == ["app"]


@pytest.mark.asyncio
async def test_polyglot_does_not_retry_cold_on_user_build_command_error(tmp_path: Any, monkeypatch: Any) -> None:
    from app.config import Settings
    from app.schemas import DetectedStack, ServiceSpec
    from app.services import session_orchestrator
    from app.services.builder import BuildError

    settings = Settings(SANDBOX_BASE_DIR=tmp_path, BUILD_CACHE_REGISTRY="registry:5000")
    orch = session_orchestrator.SessionOrchestrator(
        settings=settings,
        redis_client=object(),  # type: ignore[arg-type]
        docker_client=FakeDocker(),  # type: ignore[arg-type]
        sandbox_manager=object(),  # type: ignore[arg-type]
    )

    calls: list[bool] = []

    async def fake_build_polyglot(**kwargs: Any) -> None:
        calls.append(bool(kwargs.get("force_cold")))
        raise BuildError(
            'buildctl failed with exit code 1: error: failed to solve: process "/bin/sh -c cd /app && (cargo build --release)" did not complete successfully: exit code: 127'
        )

    monkeypatch.setattr(session_orchestrator, "build_polyglot_image", fake_build_polyglot)

    async def noop_log(_m: str) -> None:
        pass

    stack = DetectedStack(
        mode="polyglot_supervisor",
        has_node=True,
        has_python=True,
        services=[ServiceSpec(name="web", cmd="npm start", port=3000, is_primary_web=True, kind="node_web")],
    )
    with pytest.raises(BuildError):
        await orch._build_single_stack(
            clone_dir=tmp_path,
            img_name="branchbox-test:latest",
            stack=stack,
            public_env={},
            build_log=noop_log,
            sys_log=noop_log,
            cache_registry="registry:5000",
        )
    assert calls == [False]


def test_detector_streamlit_disables_cors_xsrf_and_skips_pages_and_nested_helpers(tmp_path: Any) -> None:
    from app.services.detector import detect_stack

    (tmp_path / "requirements.txt").write_text("streamlit\npandas\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("import streamlit as st\nst.title('Main')\n", encoding="utf-8")
    (tmp_path / "pages").mkdir()
    (tmp_path / "pages" / "1_Charts.py").write_text("import streamlit as st\nst.write('chart')\n", encoding="utf-8")
    (tmp_path / "src" / "utils").mkdir(parents=True)
    (tmp_path / "src" / "utils" / "theme.py").write_text(
        "import streamlit as st\ndef apply():\n    st.markdown('<style></style>')\n",
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path)
    assert [s.name for s in stack.services] == ["app"]
    svc = stack.services[0]
    assert svc.port == 3000
    assert "--server.enableCORS false" in svc.cmd
    assert "--server.enableXsrfProtection false" in svc.cmd
    assert "--browser.gatherUsageStats false" in svc.cmd
    assert svc.env.get("STREAMLIT_SERVER_ENABLE_CORS") == "false"
    assert svc.env.get("STREAMLIT_SERVER_ENABLE_XSRF_PROTECTION") == "false"


def test_detector_deduplicates_python_web_default_ports(tmp_path: Any) -> None:
    from app.services.detector import detect_stack

    (tmp_path / "requirements.txt").write_text("fastapi\nflask\nuvicorn\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    (tmp_path / "admin.py").write_text("from flask import Flask\napp = Flask(__name__)\n", encoding="utf-8")

    stack = detect_stack(tmp_path)
    ports = [s.port for s in stack.services if s.kind == "python_web"]
    assert len(ports) == 2
    assert len(set(ports)) == 2
    assert 3000 in ports
