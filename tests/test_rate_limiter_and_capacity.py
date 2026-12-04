from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from app.config import Settings
from app.services.github_service import fetch_branches
from app.services.rate_limiter import ACTIVE_INSTANCES_SET_KEY, RateLimiter, extract_client_ip
from fastapi import HTTPException


def _fake_request(client_host: str, headers: dict[str, str] | None = None):
    return SimpleNamespace(
        client=SimpleNamespace(host=client_host),
        headers={k.lower(): v for k, v in (headers or {}).items()},
    )


def test_extract_client_ip_only_trusts_configured_proxies() -> None:
    settings = Settings(
        AUTH_SECRET="secret-test",
        REQUIRE_GVISOR=False,
        SANDBOX_RUNTIME="runc",
        TRUSTED_PROXY_CIDRS="172.16.0.0/12",
    )

    # Untrusted peer spoofing X-Forwarded-For -> ignored!
    untrusted = _fake_request("203.0.113.5", {"X-Forwarded-For": "1.2.3.4", "X-Real-IP": "9.9.9.9"})
    assert extract_client_ip(untrusted, settings) == "203.0.113.5"

    # Trusted proxy forwards client IP -> extracted rightmost non-trusted hop
    trusted = _fake_request("172.18.0.5", {"X-Forwarded-For": "1.2.3.4, 198.51.100.7"})
    assert extract_client_ip(trusted, settings) == "198.51.100.7"


def test_rate_limiter_capacity_and_multi_branch_cost(fake_redis) -> None:
    settings = Settings(
        AUTH_SECRET="secret-test",
        REQUIRE_GVISOR=False,
        SANDBOX_RUNTIME="runc",
        MAX_ACTIVE_SESSIONS=3,
        RATE_LIMIT_SESSIONS_PER_HOUR=4,
    )
    limiter = RateLimiter(settings=settings, redis_client=fake_redis)
    req = _fake_request("198.51.100.10")

    # Launching 3 branches consumes 3 quota units cleanly
    st = asyncio.run(limiter.check_and_consume(req, requested_instances=3, check_capacity=True))
    assert st.remaining == 1

    asyncio.run(fake_redis.sadd(ACTIVE_INSTANCES_SET_KEY, "s1-0", "s1-1", "s1-2"))
    # Capacity exhausted -> 503
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(limiter.check_and_consume(req, requested_instances=1, check_capacity=True))
    assert exc_info.value.status_code == 503

    # Clear active instances -> quota limit allows 1 more, then 429 on next
    asyncio.run(fake_redis.delete(ACTIVE_INSTANCES_SET_KEY))
    st2 = asyncio.run(limiter.check_and_consume(req, requested_instances=1, check_capacity=True))
    assert st2.remaining == 0

    with pytest.raises(HTTPException) as exc_429:
        asyncio.run(limiter.check_and_consume(req, requested_instances=1, check_capacity=True))
    assert exc_429.value.status_code == 429


def test_github_branch_cache_and_circuit_breaker(monkeypatch, fake_redis) -> None:
    import app.services.github_service as gh

    gh._LOCAL_CIRCUIT_STATE["fails"] = 0.0
    gh._LOCAL_CIRCUIT_STATE["open_until"] = 0.0
    calls = {"count": 0}

    class FakeResp:
        def __init__(self, status_code: int, payload: object = None, headers: dict[str, str] | None = None):
            self.status_code = status_code
            self._payload = payload
            self.headers = headers or {}

        def json(self):
            return self._payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            del args, kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str, headers: dict[str, str] | None = None):
            del headers
            calls["count"] += 1
            if "error-repo" in url:
                return FakeResp(503, {})
            if url.endswith("/repos/octocat/Hello-World"):
                return FakeResp(200, {"size": 500, "private": False, "default_branch": "main"})
            return FakeResp(
                200,
                [{"name": "main", "commit": {"sha": "abcdef1234567"}, "protected": False}],
                headers={"ETag": '"etag-1"'},
            )

    monkeypatch.setattr(gh.httpx, "AsyncClient", FakeAsyncClient)

    # First call hits fake GitHub and caches in Redis
    res1 = asyncio.run(fetch_branches("https://github.com/octocat/Hello-World", redis_client=fake_redis))
    assert res1.default_branch == "main"
    assert calls["count"] == 2

    # Second call uses TTL Redis cache -> 0 new HTTP requests!
    res2 = asyncio.run(fetch_branches("https://github.com/octocat/Hello-World", redis_client=fake_redis))
    assert res2.branches[0].name == "main"
    assert calls["count"] == 2

    # 3 repeated GitHub 503s trip circuit breaker -> 4th call fails fast without hitting network!
    for _ in range(3):
        with pytest.raises(gh.GitHubAPIError):
            asyncio.run(fetch_branches("https://github.com/octocat/error-repo", redis_client=fake_redis))
    before = calls["count"]
    with pytest.raises(gh.GitHubAPIError, match="circuit breaker"):
        asyncio.run(fetch_branches("https://github.com/octocat/error-repo", redis_client=fake_redis))
    assert calls["count"] == before
