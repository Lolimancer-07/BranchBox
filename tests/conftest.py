from __future__ import annotations

import asyncio
import fnmatch
import os
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from docker.errors import ImageNotFound, NotFound
from fastapi.testclient import TestClient

# Ensure orchestrator package is importable and Settings don't require external daemons
REPO_ROOT = Path(__file__).resolve().parents[1]
ORCHESTRATOR_DIR = REPO_ROOT / "apps" / "orchestrator"
if str(ORCHESTRATOR_DIR) not in sys.path:
    sys.path.insert(0, str(ORCHESTRATOR_DIR))

os.environ.setdefault("PUBLIC_SCHEME", "http")
os.environ.setdefault("BRANCHBOX_DOMAIN", "localtest.me")
os.environ.setdefault("AUTH_SECRET", "test-auth-secret-please-do-not-use-in-prod-32bytes")
os.environ.setdefault("BRANCHBOX_ENCRYPTION_KEY", "")
os.environ.setdefault("GITHUB_APP_ID", "")
os.environ.setdefault("GITHUB_CLIENT_ID", "")
os.environ.setdefault("GITHUB_CLIENT_SECRET", "")
os.environ.setdefault("GITHUB_APP_PRIVATE_KEY_B64", "")
os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("AUTH_ACCESS_TOKEN", "user-passcode-123")
os.environ.setdefault("ADMIN_BYPASS_TOKEN", "admin-bypass-456")
os.environ.setdefault("METRICS_TOKEN", "metrics-token-789")
os.environ.setdefault("ALLOW_INSECURE_LOCAL", "false")
os.environ.setdefault("REQUIRE_GVISOR", "false")
os.environ.setdefault("SANDBOX_RUNTIME", "runc")
os.environ.setdefault("EXPOSE_OPENAPI_DOCS", "false")


class FakePubSub:
    def __init__(self, redis: FakeRedis) -> None:
        self.redis = redis
        self.channels: list[str] = []
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.channels.append(channel)
        self.redis._subscribers.setdefault(channel, []).append(self.queue)

    async def get_message(self, ignore_subscribe_messages: bool = True, timeout: float = 0.5) -> dict[str, Any] | None:
        del ignore_subscribe_messages
        try:
            return await asyncio.wait_for(self.queue.get(), timeout=min(timeout, 0.05))
        except TimeoutError:
            return None

    async def unsubscribe(self, channel: str) -> None:
        queues = self.redis._subscribers.get(channel, [])
        if self.queue in queues:
            queues.remove(self.queue)

    async def aclose(self) -> None:
        for ch in list(self.channels):
            await self.unsubscribe(ch)
        self.closed = True


class FakePipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self.redis = redis
        self.ops: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def __aenter__(self) -> FakePipeline:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def expire(self, key: str, seconds: int) -> FakePipeline:
        self.ops.append(("expire", (key, seconds), {}))
        return self

    def set(self, key: str, value: Any, ex: int | None = None) -> FakePipeline:
        self.ops.append(("set", (key, value), {"ex": ex}))
        return self

    def rpush(self, key: str, *values: str) -> FakePipeline:
        self.ops.append(("rpush", (key, *values), {}))
        return self

    def ltrim(self, key: str, start: int, end: int) -> FakePipeline:
        self.ops.append(("ltrim", (key, start, end), {}))
        return self

    def publish(self, channel: str, message: str) -> FakePipeline:
        self.ops.append(("publish", (channel, message), {}))
        return self

    def zadd(self, key: str, mapping: dict[str, float]) -> FakePipeline:
        self.ops.append(("zadd", (key, mapping), {}))
        return self

    def sadd(self, key: str, *members: str) -> FakePipeline:
        self.ops.append(("sadd", (key, *members), {}))
        return self

    def srem(self, key: str, *members: str) -> FakePipeline:
        self.ops.append(("srem", (key, *members), {}))
        return self

    async def execute(self) -> list[Any]:
        results = []
        for method_name, args, kwargs in self.ops:
            fn = getattr(self.redis, method_name)
            results.append(await fn(*args, **kwargs))
        self.ops.clear()
        return results


class FakeRedis:
    """In-memory async Redis stand-in supporting strings, lists, sets, sorted sets, pubsub, and rate-limit Lua."""

    def __init__(self) -> None:
        self._kv: dict[str, Any] = {}
        self._expires: dict[str, float] = {}
        self._lists: dict[str, list[str]] = {}
        self._sets: dict[str, set[str]] = {}
        self._zsets: dict[str, dict[str, float]] = {}
        self._subscribers: dict[str, list[asyncio.Queue[dict[str, Any]]]] = {}

    def _evict_if_expired(self, key: str) -> None:
        exp = self._expires.get(key)
        if exp is not None and time.time() > exp:
            self._kv.pop(key, None)
            self._lists.pop(key, None)
            self._sets.pop(key, None)
            self._zsets.pop(key, None)
            self._expires.pop(key, None)

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None

    async def exists(self, *keys: str) -> int:
        count = 0
        for key in keys:
            self._evict_if_expired(key)
            if key in self._kv or key in self._lists or key in self._sets or key in self._zsets:
                count += 1
        return count

    async def ttl(self, key: str) -> int:
        self._evict_if_expired(key)
        if key not in self._kv and key not in self._lists and key not in self._sets and key not in self._zsets:
            return -2
        exp = self._expires.get(key)
        if exp is None:
            return -1
        return max(0, int(exp - time.time()))

    async def get(self, key: str) -> str | None:
        self._evict_if_expired(key)
        val = self._kv.get(key)
        return None if val is None else str(val)

    async def set(self, key: str, value: Any, ex: int | None = None, nx: bool = False) -> bool:
        self._evict_if_expired(key)
        if nx and key in self._kv:
            return False
        self._kv[key] = str(value)
        if ex is not None:
            self._expires[key] = time.time() + ex
        else:
            self._expires.pop(key, None)
        return True

    async def mget(self, keys: list[str]) -> list[str | None]:
        return [await self.get(key) for key in keys]

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            hit = False
            for store in (self._kv, self._lists, self._sets, self._zsets, self._expires):
                if key in store:
                    store.pop(key, None)
                    hit = True
            if hit:
                removed += 1
        return removed

    async def rename(self, src: str, dst: str) -> bool:
        for store in (self._kv, self._lists, self._sets, self._zsets, self._expires):
            if src in store:
                store[dst] = store.pop(src)
            elif dst in store:
                store.pop(dst, None)
        return True

    async def incr(self, key: str) -> int:
        self._evict_if_expired(key)
        val = int(self._kv.get(key, 0)) + 1
        self._kv[key] = str(val)
        return val

    async def expire(self, key: str, seconds: int) -> bool:
        self._expires[key] = time.time() + seconds
        return True

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        self._evict_if_expired(key)
        items = self._lists.get(key, [])
        if end == -1:
            return list(items[start:])
        return list(items[start : end + 1])

    async def rpush(self, key: str, *values: str) -> int:
        self._evict_if_expired(key)
        lst = self._lists.setdefault(key, [])
        lst.extend(str(v) for v in values)
        return len(lst)

    async def ltrim(self, key: str, start: int, end: int) -> bool:
        lst = self._lists.get(key, [])
        n = len(lst)
        s = n + start if start < 0 else start
        e = n + end if end < 0 else end
        s = max(0, s)
        self._lists[key] = lst[s : e + 1] if e >= s else []
        return True

    async def sadd(self, key: str, *members: str) -> int:
        s = self._sets.setdefault(key, set())
        before = len(s)
        s.update(str(m) for m in members)
        return len(s) - before

    async def srem(self, key: str, *members: str) -> int:
        s = self._sets.get(key, set())
        before = len(s)
        for m in members:
            s.discard(str(m))
        return before - len(s)

    async def scard(self, key: str) -> int:
        return len(self._sets.get(key, set()))

    async def smembers(self, key: str) -> set[str]:
        return set(self._sets.get(key, set()))

    async def zremrangebyscore(self, key: str, min_score: Any, max_score: Any) -> int:
        z = self._zsets.get(key, {})
        hi = float(max_score)
        to_del = [m for m, sc in z.items() if sc <= hi]
        for m in to_del:
            del z[m]
        return len(to_del)

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        z = self._zsets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            if member not in z:
                added += 1
            z[str(member)] = float(score)
        return added

    async def zrem(self, key: str, *members: str) -> int:
        z = self._zsets.get(key, {})
        removed = 0
        for member in members:
            if member in z:
                del z[member]
                removed += 1
        return removed

    async def zrevrange(self, key: str, start: int, end: int, withscores: bool = False) -> list[Any]:
        z = sorted(self._zsets.get(key, {}).items(), key=lambda item: item[1], reverse=True)
        sl = z[start:] if end == -1 else z[start : end + 1]
        return sl if withscores else [m for m, _ in sl]

    async def zcard(self, key: str) -> int:
        return len(self._zsets.get(key, {}))

    async def zrange(self, key: str, start: int, end: int, withscores: bool = False) -> list[Any]:
        z = sorted(self._zsets.get(key, {}).items(), key=lambda item: item[1])
        sl = z[start:] if end == -1 else z[start : end + 1]
        return sl if withscores else [m for m, _ in sl]

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> list[Any] | int:
        if numkeys == 1 and len(keys_and_args) == 2:
            key = str(keys_and_args[0])
            token = str(keys_and_args[1])
            if self._kv.get(key) == token:
                del self._kv[key]
                return 1
            return 0
        if numkeys == 2 and len(keys_and_args) == 3:
            k1 = str(keys_and_args[0])
            k2 = str(keys_and_args[1])
            token = str(keys_and_args[2])
            removed = 0
            for k in (k1, k2):
                z = self._zsets.get(k, {})
                if token in z:
                    del z[token]
                    removed += 1
            return removed
        if numkeys == 2 and len(keys_and_args) == 8:
            global_key = str(keys_and_args[0])
            sess_key = str(keys_and_args[1])
            expired_before = float(keys_and_args[2])
            now_ts = float(keys_and_args[3])
            max_conc = int(keys_and_args[4])
            per_sess = int(keys_and_args[5])
            ttl = int(keys_and_args[6])
            token = str(keys_and_args[7])

            gz = self._zsets.setdefault(global_key, {})
            sz = self._zsets.setdefault(sess_key, {})
            for z in (gz, sz):
                for m in [k for k, sc in z.items() if sc <= expired_before]:
                    del z[m]
            if len(gz) >= max_conc or len(sz) >= per_sess:
                return 0
            gz[token] = now_ts
            sz[token] = now_ts
            exp = time.time() + ttl
            self._expires[global_key] = exp
            self._expires[sess_key] = exp
            return 1
        del script
        key = str(keys_and_args[0])
        window_start = float(keys_and_args[1])
        now_ts = float(keys_and_args[2])
        limit = int(keys_and_args[3])
        cost = int(keys_and_args[4])
        ttl = int(keys_and_args[5])
        prefix = str(keys_and_args[6])

        z = self._zsets.setdefault(key, {})
        for member in [m for m, sc in z.items() if sc <= window_start]:
            del z[member]
        current = len(z)
        oldest = min(z.values()) if z else now_ts
        if current + cost > limit:
            return [0, current, str(oldest)]
        for idx in range(cost):
            z[f"{prefix}:{idx}"] = now_ts
        self._expires[key] = time.time() + ttl
        oldest = min(z.values()) if z else now_ts
        return [1, current + cost, str(oldest)]

    async def publish(self, channel: str, message: str) -> int:
        queues = self._subscribers.get(channel, [])
        for q in queues:
            await q.put({"type": "message", "channel": channel, "data": message})
        return len(queues)

    def pubsub(self) -> FakePubSub:
        return FakePubSub(self)

    def pipeline(self, transaction: bool = False) -> FakePipeline:
        del transaction
        return FakePipeline(self)

    async def scan_iter(self, match: str = "*") -> AsyncIterator[str]:
        all_keys = sorted(set(self._kv) | set(self._lists) | set(self._sets) | set(self._zsets))
        for k in all_keys:
            self._evict_if_expired(k)
            if k in self._kv or k in self._lists or k in self._sets or k in self._zsets:
                if fnmatch.fnmatch(k, match):
                    yield k


class FakeContainersCollection:
    def __init__(self, items: list[Any] | None = None) -> None:
        self._items = items or []

    def list(self, **kwargs: Any) -> list[Any]:
        del kwargs
        return list(self._items)

    def get(self, ref: str) -> Any:
        for item in self._items:
            if item.id == ref or item.name == ref:
                return item
        raise KeyError(ref)


class FakeVolume:
    def __init__(self, name: str, labels: dict[str, str] | None = None) -> None:
        self.name = name
        self.id = name
        self.labels = dict(labels or {})
        self.attrs = {"Name": name, "Labels": self.labels}
        self._collection: FakeVolumesCollection | None = None

    def remove(self, force: bool = False) -> None:
        del force
        if self._collection is not None:
            self._collection._volumes.pop(self.name, None)


class FakeVolumesCollection:
    def __init__(self) -> None:
        self._volumes: dict[str, FakeVolume] = {}

    def get(self, name: str) -> FakeVolume:
        vol = self._volumes.get(name)
        if vol is None:
            raise KeyError(name)
        return vol

    def create(self, name: str, **kwargs: Any) -> FakeVolume:
        vol = FakeVolume(name=name, labels=kwargs.get("labels"))
        vol._collection = self
        self._volumes[name] = vol
        return vol

    def list(self, **kwargs: Any) -> list[FakeVolume]:
        del kwargs
        return list(self._volumes.values())


class FakeNetworksCollection:
    def get(self, name: str) -> Any:
        raise NotFound(name)

    def list(self, **kwargs: Any) -> list[Any]:
        del kwargs
        return []


class FakeImagesCollection:
    def __init__(self) -> None:
        self._refs: set[str] = set()

    def add(self, ref: str) -> None:
        self._refs.add(ref)

    def get(self, ref: str) -> Any:
        if ref in self._refs:
            return type("FakeImg", (), {"id": ref, "tags": [ref]})()
        raise ImageNotFound(ref)

    def list(self, **kwargs: Any) -> list[Any]:
        del kwargs
        return [type("FakeImg", (), {"id": r, "tags": [r]})() for r in sorted(self._refs)]

    def remove(self, image: str, force: bool = False) -> None:
        del force
        self._refs.discard(image)

    def prune(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"SpaceReclaimed": 0}


class FakeDockerAPI:
    def inspect_container(self, ref: str) -> dict[str, Any]:
        return {"Id": ref, "State": {"Status": "running", "OOMKilled": False}}

    def tag(self, image: str, repository: str, tag: str = "latest") -> bool:
        del image, repository, tag
        return True

    def prune_builds(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"SpaceReclaimed": 0}


class FakeDockerClient:
    def __init__(self) -> None:
        self.containers = FakeContainersCollection()
        self.networks = FakeNetworksCollection()
        self.images = FakeImagesCollection()
        self.volumes = FakeVolumesCollection()
        self.api = FakeDockerAPI()

    def ping(self) -> bool:
        return True

    def info(self) -> dict[str, Any]:
        return {"Runtimes": {"runc": {}}}

    def close(self) -> None:
        return None


class FakeReaper:
    def get_disk_metrics(self) -> dict[str, Any]:
        return {
            "disk_path": "/",
            "disk_total_gb": 100.0,
            "disk_used_gb": 25.0,
            "disk_free_gb": 75.0,
            "disk_used_percent": 25.0,
            "disk_gc_threshold_percent": 75,
            "last_gc_at": None,
            "last_gc_summary": None,
        }


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def fake_docker() -> FakeDockerClient:
    return FakeDockerClient()


@pytest.fixture
def isolated_app(tmp_path: Path, fake_redis: FakeRedis, fake_docker: FakeDockerClient):
    import app.main as main_mod
    from app.config import Settings
    from app.db import DatabaseManager
    from app.services.auth_service import AuthService
    from app.services.crypto_service import CryptoService
    from app.services.git_credentials import WorkspaceCredentialService
    from app.services.github_auth import GitHubAuthService
    from app.services.project_service import ProjectService
    from app.services.rate_limiter import RateLimiter
    from app.services.sandbox_manager import SandboxManager
    from app.services.session_orchestrator import SessionOrchestrator
    from app.services.snapshot_service import SnapshotService
    from app.services.warm_pool import WarmPoolManager

    test_settings = Settings(
        PUBLIC_SCHEME="http",
        BRANCHBOX_DOMAIN="localtest.me",
        PREVIEW_DOMAIN="localtest.me",
        AUTH_SECRET="test-auth-secret-please-do-not-use-in-prod-32bytes",
        AUTH_ACCESS_TOKEN="user-passcode-123",
        ADMIN_BYPASS_TOKEN="admin-bypass-456",
        METRICS_TOKEN="metrics-token-789",
        ALLOW_INSECURE_LOCAL=False,
        EXPOSE_OPENAPI_DOCS=False,
        SANDBOX_BASE_DIR=tmp_path / "sandboxes",
        SNAPSHOT_DB_PATH=tmp_path / "snapshots.db",
        SANDBOX_RUNTIME="runc",
        REQUIRE_GVISOR=False,
        ALLOW_LOCAL_FIXTURES=True,
    )
    (tmp_path / "sandboxes").mkdir(parents=True, exist_ok=True)
    sandbox_manager = SandboxManager(settings=test_settings, docker_client=fake_docker)
    orchestrator = SessionOrchestrator(
        settings=test_settings,
        redis_client=fake_redis,
        docker_client=fake_docker,
        sandbox_manager=sandbox_manager,
    )
    snapshot_service = SnapshotService(
        db_path=test_settings.snapshot_db_path,
        fallback_dir=test_settings.sandbox_base_dir,
        max_ttl_days=30,
        max_total=500,
        max_per_user=50,
    )
    rate_limiter = RateLimiter(settings=test_settings, redis_client=fake_redis)
    auth_service = AuthService(settings=test_settings, redis_client=fake_redis)
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'accounts.db'}")
    crypto_service = CryptoService(
        encryption_key=test_settings.branchbox_encryption_key,
        fallback_secret=test_settings.effective_auth_secret,
        require_explicit_key=(test_settings.public_scheme == "https"),
    )
    github_auth = GitHubAuthService(
        settings=test_settings,
        db=db,
        crypto=crypto_service,
        redis_client=fake_redis,
    )
    cred_service = WorkspaceCredentialService(
        settings=test_settings,
        db=db,
        github_auth=github_auth,
        redis_client=fake_redis,
    )
    orchestrator.set_credential_service(cred_service)
    project_service = ProjectService(
        settings=test_settings,
        db=db,
        crypto=crypto_service,
        github_auth=github_auth,
        orchestrator=orchestrator,
        sandbox_manager=sandbox_manager,
        redis_client=fake_redis,
        cred_service=cred_service,
    )

    main_mod.app.state.settings = test_settings
    main_mod.app.state.redis = fake_redis
    main_mod.app.state.docker = fake_docker
    main_mod.app.state.db = db
    main_mod.app.state.crypto_service = crypto_service
    main_mod.app.state.github_auth = github_auth
    main_mod.app.state.cred_service = cred_service
    main_mod.app.state.project_service = project_service
    main_mod.app.state.github_import_service = None
    main_mod.app.state.workspace_files_service = None
    main_mod.app.state.deploy_service = None
    main_mod.app.state.sandbox_manager = sandbox_manager
    main_mod.app.state.orchestrator = orchestrator
    main_mod.app.state.reaper = FakeReaper()
    main_mod.app.state.snapshot_service = snapshot_service
    main_mod.app.state.rate_limiter = rate_limiter
    main_mod.app.state.auth_service = auth_service
    main_mod.app.state.warm_pool = WarmPoolManager(settings=test_settings, docker_client=fake_docker)
    return main_mod.app, test_settings, orchestrator, snapshot_service, fake_redis


@pytest.fixture
def client(isolated_app) -> TestClient:
    app, _, _, _, _ = isolated_app
    # Do not trigger real FastAPI lifespan (connects to real Redis/Docker)
    return TestClient(app)
