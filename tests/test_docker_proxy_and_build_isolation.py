from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from app.config import Settings
from app.services.builder import _ensure_fast_dockerignore, _scrub_env_files
from app.services.env_hydrator import hydrate_env_file

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_docker_proxy_rejects_dangerous_container_configs() -> None:
    docker_proxy = _load_module("branchbox_docker_proxy", REPO_ROOT / "apps" / "docker-proxy" / "proxy.py")

    valid_payload = {
        "Labels": {"branchbox.managed": "true", "branchbox.role": "app"},
        "HostConfig": {
            "Runtime": "runsc",
            "CapDrop": ["ALL"],
            "ReadonlyRootfs": True,
            "SecurityOpt": ["no-new-privileges:true"],
            "NetworkMode": "branchbox-iso-abc-0",
        },
    }
    ok, _ = docker_proxy.validate_container_create_payload(valid_payload, require_gvisor=True)
    assert ok is True

    tap_runc_payload = {
        "Labels": {"branchbox.managed": "true", "branchbox.role": "tap"},
        "HostConfig": {
            **valid_payload["HostConfig"],
            "Runtime": "runc",
        },
    }
    ok_tap, tap_msg = docker_proxy.validate_container_create_payload(tap_runc_payload, require_gvisor=True)
    assert ok_tap is True, tap_msg

    bad_cases = [
        {"Labels": valid_payload["Labels"], "HostConfig": {**valid_payload["HostConfig"], "Privileged": True}},
        {"Labels": valid_payload["Labels"], "HostConfig": {**valid_payload["HostConfig"], "CapAdd": ["SYS_ADMIN"]}},
        {"Labels": valid_payload["Labels"], "HostConfig": {**valid_payload["HostConfig"], "NetworkMode": "host"}},
        {"Labels": valid_payload["Labels"], "HostConfig": {**valid_payload["HostConfig"], "Binds": ["/:/host:rw"]}},
        {"Labels": valid_payload["Labels"], "HostConfig": {**valid_payload["HostConfig"], "PidMode": "host"}},
        {"Labels": valid_payload["Labels"], "HostConfig": {**valid_payload["HostConfig"], "Runtime": "runc"}},
        {"Labels": valid_payload["Labels"], "HostConfig": {**valid_payload["HostConfig"], "CapDrop": ["NET_RAW"]}},
        {"Labels": valid_payload["Labels"], "HostConfig": {**valid_payload["HostConfig"], "ReadonlyRootfs": False}},
        {"Labels": valid_payload["Labels"], "HostConfig": {**valid_payload["HostConfig"], "SecurityOpt": []}},
        {"Labels": {}, "HostConfig": valid_payload["HostConfig"]},
        {"Labels": tap_runc_payload["Labels"], "HostConfig": {**tap_runc_payload["HostConfig"], "ReadonlyRootfs": False}},
    ]
    for bad in bad_cases:
        ok, _ = docker_proxy.validate_container_create_payload(bad, require_gvisor=True)
        assert not ok, f"Expected policy rejection for {bad}"

    # Verify socket paths via authorize_request: build is blocked, unmanaged mutations blocked
    import asyncio
    import json

    async def fake_unix_get(path_only: str):
        if path_only == "/containers/branchbox-app-abc-0/json":
            return 200, {"Config": {"Labels": {"branchbox.managed": "true", "branchbox.role": "app"}}}
        if path_only == "/containers/branchbox-tap-abc-0/json":
            return 200, {"Config": {"Labels": {"branchbox.managed": "true", "branchbox.role": "tap"}}}
        if path_only == "/networks/branchbox-ws-egress":
            return 200, {"Name": "branchbox-ws-egress", "Labels": {}}
        if path_only == "/networks/branchbox-iso-abc-0":
            return 200, {"Name": "branchbox-iso-abc-0", "Labels": {"branchbox.managed": "true"}}
        if "sha256:bbimg" in path_only or "sha256%3Abbimg" in path_only:
            return 200, {"RepoTags": ["branchbox-cache-123:latest"]}
        if "sha256:hostimg" in path_only or "sha256%3Ahostimg" in path_only:
            return 200, {"RepoTags": ["ubuntu:24.04"]}
        return 200, {"Config": {"Labels": {}}}

    original_get = docker_proxy._unix_json_get
    docker_proxy._unix_json_get = fake_unix_get
    try:
        assert not asyncio.run(docker_proxy.authorize_request("POST", "/v1.45/build", b""))[0]
        assert not asyncio.run(docker_proxy.authorize_request("DELETE", "/containers/branchbox-redis", b""))[0]
        assert not asyncio.run(docker_proxy.authorize_request("POST", "/containers/traefik/stop", b""))[0]
        assert asyncio.run(docker_proxy.authorize_request("POST", "/containers/branchbox-app-abc-0/start", b""))[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/networks/branchbox-tap-abc-0",
                b"",
            )
        )[0] is False
        # role=app cannot attach to shared workspace egress network, whereas role=tap can
        assert not asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/networks/branchbox-ws-egress/connect",
                json.dumps({"Container": "branchbox-app-abc-0"}).encode(),
            )
        )[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/networks/branchbox-iso-abc-0/connect",
                json.dumps({"Container": "branchbox-app-abc-0"}).encode(),
            )
        )[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/networks/branchbox-ws-egress/connect",
                json.dumps({"Container": "branchbox-tap-abc-0"}).encode(),
            )
        )[0]
        assert not docker_proxy.validate_container_create_payload(
            {
                **valid_payload,
                "HostConfig": {**valid_payload["HostConfig"], "NetworkMode": "branchbox-ws-egress"},
            },
            require_gvisor=True,
        )[0]
        assert asyncio.run(docker_proxy.authorize_request("POST", "/containers/create", json.dumps(valid_payload).encode()))[0]
        assert asyncio.run(docker_proxy.authorize_request("POST", "/images/load", b""))[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/v1.47/images/branchbox-sandbox-abc-0:latest/tag?repo=branchbox-cache-key1&tag=latest",
                b"",
            )
        )[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/v1.47/images/sha256%3Abbimg/tag?repo=branchbox-sandbox-xyz&tag=latest",
                b"",
            )
        )[0]
        assert not asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/v1.47/images/sha256:hostimg/tag?repo=branchbox-sandbox-xyz&tag=latest",
                b"",
            )
        )[0]
        assert not asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/v1.47/images/branchbox-sandbox-abc-0:latest/tag?repo=malicious-image&tag=latest",
                b"",
            )
        )[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/images/create?fromImage=127.0.0.1:5000/branchbox/builds&tag=branchbox-abc-0",
                b"",
            )
        )[0]
        assert not asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/images/create?fromImage=ubuntu&tag=24.04",
                b"",
            )
        )[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/v1.47/images/127.0.0.1:5000/branchbox/builds:branchbox-abc-0/tag?repo=branchbox-abc-0&tag=latest",
                b"",
            )
        )[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "DELETE",
                "/v1.47/images/127.0.0.1:5000/branchbox/builds:branchbox-abc-0",
                b"",
            )
        )[0]
        assert asyncio.run(docker_proxy.authorize_request("DELETE", "/images/branchbox-sandbox-abc-0", b""))[0]
    finally:
        docker_proxy._unix_json_get = original_get


def test_build_egress_proxy_allowlist_and_private_ip_block() -> None:
    egress = _load_module("branchbox_build_egress_proxy", REPO_ROOT / "apps" / "build-egress-proxy" / "proxy.py")

    allowlist = egress.parse_allowlist()
    assert egress.is_host_allowlisted("pypi.org", allowlist)
    assert egress.is_host_allowlisted("cdn.ghcr.io", allowlist)
    assert not egress.is_host_allowlisted("evil-exfil.example", allowlist)
    assert not egress.is_host_allowlisted("169.254.169.254", allowlist)

    for forbidden_ip in ("127.0.0.1", "10.0.0.5", "172.17.0.1", "192.168.1.10", "169.254.169.254", "::1"):
        assert not egress.is_public_ip(forbidden_ip)
    assert egress.is_public_ip("151.101.1.63")


def test_build_worker_enforces_dockerignore_and_no_env_in_context(tmp_path: Path) -> None:
    worker = _load_module("branchbox_build_worker", REPO_ROOT / "apps" / "build-worker" / "worker.py")

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / ".env.example").write_text("JWT_SECRET=placeholder\nPORT=3000\n", encoding="utf-8")
    (repo_dir / ".env").write_text("SECRET_SHOULD_NOT_EXIST=1\n", encoding="utf-8")
    (repo_dir / ".env.local").write_text("LOCAL_SECRET=2\n", encoding="utf-8")

    result = hydrate_env_file(repo_dir, write_file=False)
    assert "JWT_SECRET" in result.hydrated_vars
    assert not (repo_dir / ".env").exists()

    _ensure_fast_dockerignore(repo_dir, exclude_vcs=True)
    _scrub_env_files(repo_dir)
    worker.enforce_context_dockerignore(repo_dir)

    ignore_text = (repo_dir / ".dockerignore").read_text(encoding="utf-8")
    assert ".env" in ignore_text
    assert ".env.*" in ignore_text
    assert not (repo_dir / ".env.local").exists()
    assert (repo_dir / ".env.example").exists()


def test_settings_production_validation_guards() -> None:
    with pytest.raises(ValueError, match="ALLOW_INSECURE_LOCAL"):
        Settings(
            PUBLIC_SCHEME="https",
            BASE_DOMAIN="branchbox.dev",
            ALLOW_INSECURE_LOCAL=True,
            AUTH_SECRET="valid-secret-12345",
            REQUIRE_GVISOR=False,
            SANDBOX_RUNTIME="runc",
        )

    with pytest.raises(ValueError, match="AUTH_SECRET"):
        Settings(
            PUBLIC_SCHEME="https",
            BASE_DOMAIN="branchbox.dev",
            ALLOW_INSECURE_LOCAL=False,
            AUTH_SECRET="",
            REQUIRE_GVISOR=False,
            SANDBOX_RUNTIME="runc",
        )

    prod = Settings(
        PUBLIC_SCHEME="https",
        BASE_DOMAIN="branchbox.dev",
        ALLOW_INSECURE_LOCAL=False,
        AUTH_SECRET="strong-prod-secret-value-123456",
    )
    assert prod.preview_domain == "preview.branchbox.dev"
    assert prod.traefik_proxy_url == "https://traefik:443"


def test_docker_proxy_rewrites_keepalive_to_connection_close() -> None:
    docker_proxy = _load_module("branchbox_docker_proxy", REPO_ROOT / "apps" / "docker-proxy" / "proxy.py")
    raw_head = (
        b"GET /v1.47/info HTTP/1.1\r\n"
        b"Host: docker-proxy:2375\r\n"
        b"Connection: keep-alive\r\n"
        b"Proxy-Connection: keep-alive\r\n"
        b"\r\n"
    )
    rewritten = docker_proxy._rewrite_connection_close(raw_head)
    text = rewritten.decode("latin1")
    assert "Connection: keep-alive" not in text
    assert "Proxy-Connection" not in text
    assert "Connection: close\r\n\r\n" in text


def test_build_worker_registry_output_spec_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = _load_module("branchbox_build_worker_default", REPO_ROOT / "apps" / "build-worker" / "worker.py")
    assert worker.BUILDKIT_EXPORT_COMPRESSION == "uncompressed"
    spec = worker._build_registry_output_spec("registry:5000/branchbox/builds:app-1")
    assert spec == "type=image,name=registry:5000/branchbox/builds:app-1,push=true,registry.insecure=true,compression=uncompressed"
    assert "force-compression" not in spec

    monkeypatch.setenv("BUILDKIT_EXPORT_COMPRESSION", "zstd")
    worker_zstd = _load_module("branchbox_build_worker_zstd", REPO_ROOT / "apps" / "build-worker" / "worker.py")
    assert worker_zstd.BUILDKIT_EXPORT_COMPRESSION == "zstd"
    assert worker_zstd._build_registry_output_spec("registry:5000/branchbox/builds:app-1") == (
        "type=image,name=registry:5000/branchbox/builds:app-1,push=true,registry.insecure=true,compression=zstd,compression-level=1"
    )

    monkeypatch.setenv("BUILDKIT_EXPORT_COMPRESSION", "invalid,mode")
    worker_bad = _load_module("branchbox_build_worker_bad", REPO_ROOT / "apps" / "build-worker" / "worker.py")
    assert worker_bad.BUILDKIT_EXPORT_COMPRESSION == "uncompressed"


def test_build_worker_cache_specs_and_buildkit_gc_config(monkeypatch: pytest.MonkeyPatch) -> None:
    import tomllib

    worker = _load_module("branchbox_build_worker_cache_default", REPO_ROOT / "apps" / "build-worker" / "worker.py")
    assert worker.BUILDKIT_IMPORT_CACHE is True
    assert worker.BUILDKIT_EXPORT_CACHE is False
    assert worker.BUILDKIT_EXPORT_CACHE_MODE == "min"
    assert worker._build_registry_cache_import_spec("registry:5000/branchbox/cache:abc123") == (
        "type=registry,ref=registry:5000/branchbox/cache:abc123,registry.insecure=true"
    )
    assert worker._build_registry_cache_export_spec("registry:5000/branchbox/cache:abc123") == (
        "type=registry,ref=registry:5000/branchbox/cache:abc123,mode=min,registry.insecure=true,ignore-error=true"
    )

    monkeypatch.setenv("BUILDKIT_EXPORT_CACHE_MODE", "max")
    worker_max = _load_module("branchbox_build_worker_cache_max", REPO_ROOT / "apps" / "build-worker" / "worker.py")
    assert worker_max.BUILDKIT_EXPORT_CACHE_MODE == "max"
    assert "mode=max" in worker_max._build_registry_cache_export_spec("registry:5000/branchbox/cache:abc123")

    monkeypatch.setenv("BUILDKIT_EXPORT_CACHE_MODE", "invalid_mode")
    worker_inv = _load_module("branchbox_build_worker_cache_inv", REPO_ROOT / "apps" / "build-worker" / "worker.py")
    assert worker_inv.BUILDKIT_EXPORT_CACHE_MODE == "min"

    toml_data = tomllib.loads((REPO_ROOT / "infra" / "buildkitd.toml").read_text(encoding="utf-8"))
    oci = toml_data["worker"]["oci"]
    assert oci["gc"] is True
    assert 4096 <= oci["gcKeepStorage"] <= 6144
    assert len(oci["gcpolicy"]) >= 2
    assert oci["gcpolicy"][0]["keepBytes"] <= 4 * 1024**3
    assert oci["gcpolicy"][1]["keepBytes"] <= 6 * 1024**3
    assert "type==exec.cachemount" in oci["gcpolicy"][0]["filters"]
    assert toml_data["registry"]["registry:5000"]["insecure"] is True


def test_docker_proxy_enforces_deploy_container_network_volume_and_image_invariants() -> None:
    import asyncio
    import json

    docker_proxy = _load_module("branchbox_docker_proxy_deploy", REPO_ROOT / "apps" / "docker-proxy" / "proxy.py")

    valid_deploy = {
        "Labels": {
            "branchbox.managed": "true",
            "branchbox.role": "deploy",
            "branchbox.project_id": "proj-123",
        },
        "HostConfig": {
            "Runtime": "runsc",
            "CapDrop": ["ALL"],
            "ReadonlyRootfs": True,
            "SecurityOpt": ["no-new-privileges:true"],
            "NetworkMode": "branchbox-deploy-proj-123-v1",
            "Memory": 536870912,
            "NanoCpus": 1_000_000_000,
            "Binds": ["branchbox-data-proj-123:/data:rw"],
        },
    }
    ok, msg = docker_proxy.validate_container_create_payload(valid_deploy, require_gvisor=True)
    assert ok is True, msg

    bad_deploys = [
        # Must use runsc when gVisor is required
        {**valid_deploy, "HostConfig": {**valid_deploy["HostConfig"], "Runtime": "runc"}},
        # Must use branchbox-deploy-* network (not branchbox-iso-* or bridge)
        {**valid_deploy, "HostConfig": {**valid_deploy["HostConfig"], "NetworkMode": "branchbox-iso-abc"}},
        {**valid_deploy, "HostConfig": {**valid_deploy["HostConfig"], "NetworkMode": "bridge"}},
        # Must enforce CPU & RAM limits
        {**valid_deploy, "HostConfig": {**valid_deploy["HostConfig"], "Memory": 0}},
        {**valid_deploy, "HostConfig": {**valid_deploy["HostConfig"], "NanoCpus": 0}},
        # role=deploy cannot mount /workspace volume, only branchbox-data-* at /data
        {**valid_deploy, "HostConfig": {**valid_deploy["HostConfig"], "Binds": ["branchbox-ws-proj-123:/workspace:rw"]}},
        {**valid_deploy, "HostConfig": {**valid_deploy["HostConfig"], "Binds": ["branchbox-data-proj-123:/etc:rw"]}},
        {**valid_deploy, "HostConfig": {**valid_deploy["HostConfig"], "ReadonlyRootfs": False}},
    ]
    for bad in bad_deploys:
        assert not docker_proxy.validate_container_create_payload(bad, require_gvisor=True)[0], f"Expected rejection: {bad}"

    # Network create enforces Internal=True on branchbox-deploy-*
    assert docker_proxy.validate_network_create_payload(
        {"Name": "branchbox-deploy-proj-123-v1", "Internal": True, "Labels": {"branchbox.managed": "true"}}
    )[0]
    assert not docker_proxy.validate_network_create_payload(
        {"Name": "branchbox-deploy-proj-123-v1", "Internal": False, "Labels": {"branchbox.managed": "true"}}
    )[0]

    # Data volume create allowed strictly with matching project_id
    assert docker_proxy.validate_volume_create_payload(
        {
            "Name": "branchbox-data-proj-123",
            "Labels": {"branchbox.managed": "true", "branchbox.project_id": "proj-123"},
        }
    )[0]
    assert not docker_proxy.validate_volume_create_payload(
        {
            "Name": "branchbox-data-proj-123",
            "Labels": {"branchbox.managed": "true", "branchbox.project_id": "proj-other"},
        }
    )[0]

    async def fake_unix_get(path_only: str):
        if path_only == "/containers/branchbox-deploy-proj-123/json":
            return 200, {"Config": {"Labels": {"branchbox.managed": "true", "branchbox.role": "deploy"}}}
        if path_only == "/containers/branchbox-app-abc/json":
            return 200, {"Config": {"Labels": {"branchbox.managed": "true", "branchbox.role": "app"}}}
        if path_only == "/networks/branchbox-deploy-proj-123-v1":
            return 200, {"Name": "branchbox-deploy-proj-123-v1", "Labels": {"branchbox.managed": "true"}}
        if path_only == "/networks/branchbox-tap-edge":
            return 200, {"Name": "branchbox-tap-edge", "Labels": {"branchbox.managed": "true"}}
        return 404, None

    orig_get = docker_proxy._unix_json_get
    docker_proxy._unix_json_get = fake_unix_get
    try:
        assert asyncio.run(docker_proxy.authorize_request("GET", "/containers/branchbox-app-abc/archive?path=/workspace", b""))[0]
        assert not asyncio.run(docker_proxy.authorize_request("GET", "/containers/traefik/archive?path=/etc", b""))[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/images/create?fromImage=127.0.0.1:5000/deploy-proj-123&tag=v1",
                b"",
            )
        )[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/v1.47/images/127.0.0.1:5000/deploy-proj-123:v1/tag?repo=branchbox-registry:5000/deploy-proj-123&tag=v1",
                b"",
            )
        )[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "DELETE",
                "/v1.47/images/branchbox-registry:5000/deploy-proj-123:v1",
                b"",
            )
        )[0]
        assert not asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/networks/branchbox-tap-edge/connect",
                json.dumps({"Container": "branchbox-deploy-proj-123"}).encode(),
            )
        )[0]
        assert asyncio.run(
            docker_proxy.authorize_request(
                "POST",
                "/networks/branchbox-deploy-proj-123-v1/connect",
                json.dumps({"Container": "branchbox-deploy-proj-123"}).encode(),
            )
        )[0]
    finally:
        docker_proxy._unix_json_get = orig_get
