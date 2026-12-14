from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import signal
import socket
from urllib.parse import urlparse

logging.basicConfig(level=logging.INFO, format="%(asctime)s [egress-proxy] %(levelname)s: %(message)s")
logger = logging.getLogger("branchbox.build_egress_proxy")

PROXY_HOST = os.environ.get("EGRESS_PROXY_HOST", "0.0.0.0")
PROXY_PORT = int(os.environ.get("EGRESS_PROXY_PORT", "3128"))
EGRESS_PROXY_MODE = os.environ.get("EGRESS_PROXY_MODE", "build").strip().lower()

WORKSPACE_DEFAULT_ALLOWLIST = ",".join(
    [
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "gitlab.com",
        "bitbucket.org",
        "registry.npmjs.org",
        "binaries.prisma.sh",
        "pypi.org",
        "files.pythonhosted.org",
    ]
)

DEFAULT_ALLOWLIST = ",".join(
    [
        # Node / JavaScript
        "registry.npmjs.org",
        "binaries.prisma.sh",
        "registry.yarnpkg.com",
        "repo.yarnpkg.com",
        "dl.yarnpkg.com",
        "nodejs.org",
        "deb.nodesource.com",
        # Python / PyPI / uv / Poetry / PyTorch
        "pypi.org",
        "files.pythonhosted.org",
        "bootstrap.pypa.io",
        "astral.sh",
        "install.python-poetry.org",
        "download.pytorch.org",
        # Debian / Ubuntu / Alpine APT & APK mirrors
        "deb.debian.org",
        "security.debian.org",
        "snapshot.debian.org",
        "cdn-fastly.deb.debian.org",
        "archive.ubuntu.com",
        "security.ubuntu.com",
        "ports.ubuntu.com",
        "ppa.launchpadcontent.net",
        "dl-cdn.alpinelinux.org",
        # Go / Rust
        "proxy.golang.org",
        "sum.golang.org",
        "go.dev",
        "dl.google.com",
        "storage.googleapis.com",
        "crates.io",
        "static.crates.io",
        "index.crates.io",
        "static.rust-lang.org",
        "sh.rustup.rs",
        # Railpack / Mise
        "mise.jdx.dev",
        "mise-versions.jdx.dev",
        # Nixpacks / Nixpkgs
        "nixpacks.com",
        "nixos.org",
        "cache.nixos.org",
        "channels.nixos.org",
        "releases.nixos.org",
        "tarballs.nixos.org",
        # Ruby / JVM / PHP
        "rubygems.org",
        "index.rubygems.org",
        "repo1.maven.org",
        "repo.maven.apache.org",
        "maven-central.storage-download.googleapis.com",
        "services.gradle.org",
        "plugins.gradle.org",
        "repo.packagist.org",
        "packagist.org",
        "getcomposer.org",
        # .NET / NuGet
        "nuget.org",
        "api.nuget.org",
        "globalcdn.nuget.org",
        "dotnetcli.azureedge.net",
        "dotnetbuilds.azureedge.net",
        "packages.microsoft.com",
        # Elixir / Hex
        "hex.pm",
        "repo.hex.pm",
        "builds.hex.pm",
        # Dart / pub.dev
        "pub.dev",
        "pub.dartlang.org",
        # Deno / Bun / Scala
        "deno.land",
        "jsr.io",
        "bun.sh",
        "scala-lang.org",
        "github.com",
        "objects.githubusercontent.com",
        "codeload.github.com",
        "raw.githubusercontent.com",
        "gist.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
        "ghcr.io",
        "pkg-containers.githubusercontent.com",
        "docker.io",
        "registry-1.docker.io",
        "auth.docker.io",
        "production.cloudflare.docker.com",
        "production.cloudfront.docker.com",
        "cdn-cgi.docker.com",
        "r2.cloudflarestorage.com",
    ]
)


def parse_allowlist(raw: str | None = None, *, mode: str | None = None) -> tuple[str, ...]:
    eff_mode = (mode if mode is not None else os.environ.get("EGRESS_PROXY_MODE", EGRESS_PROXY_MODE)).strip().lower()
    if raw is not None:
        src = raw
    elif eff_mode == "workspace":
        src = os.environ.get("WORKSPACE_EGRESS_ALLOWLIST", WORKSPACE_DEFAULT_ALLOWLIST)
    else:
        src = os.environ.get("BUILD_EGRESS_ALLOWLIST", DEFAULT_ALLOWLIST)
    return tuple(item.strip().lower().lstrip(".") for item in src.split(",") if item.strip())


def is_host_allowlisted(hostname: str, allowlist: tuple[str, ...]) -> bool:
    clean = (hostname or "").strip().lower().rstrip(".")
    if not clean:
        return False
    return any(clean == dom or clean.endswith(f".{dom}") for dom in allowlist)


_LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
_ULA_V6 = ipaddress.ip_network("fc00::/7")


def is_public_ip(ip_str: str) -> bool:
    clean = ip_str.strip().strip("[]").split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        m = ip.ipv4_mapped
        if (
            m in _LINK_LOCAL_V4
            or m.is_private
            or m.is_loopback
            or m.is_link_local
            or m.is_multicast
            or m.is_reserved
            or m.is_unspecified
        ):
            return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in _LINK_LOCAL_V4:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip in _ULA_V6:
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def resolve_safe_public_ips(
    hostname: str,
    port: int,
    *,
    allowlist: tuple[str, ...] | None = None,
) -> list[str]:
    clean_host = (hostname or "").strip().strip("[]")
    try:
        ipaddress.ip_address(clean_host.split("%", 1)[0])
        if not is_public_ip(clean_host):
            raise PermissionError(f"Literal non-public IP '{hostname}' is forbidden by egress policy.")
    except ValueError:
        pass

    eff_allowlist = allowlist if allowlist is not None else parse_allowlist()
    if not is_host_allowlisted(clean_host, eff_allowlist):
        raise PermissionError(f"Host '{hostname}' is not in egress allowlist.")
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip_str = str(sockaddr[0])
        if not is_public_ip(ip_str):
            raise PermissionError(f"Host '{hostname}' resolved to non-public IP '{ip_str}'.")
        if ip_str not in ips:
            ips.append(ip_str)
    if not ips:
        raise PermissionError(f"Host '{hostname}' resolved to no addresses.")
    return ips


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await src.read(262144)
            if not chunk:
                break
            dst.write(chunk)
            if dst.transport.get_write_buffer_size() >= 262144:
                await dst.drain()
        await dst.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
        pass
    finally:
        try:
            if dst.can_write_eof():
                dst.write_eof()
        except Exception as exc:
            logger.debug("Could not write EOF during egress proxy pipe teardown: %s", exc)


async def _send_http_error(writer: asyncio.StreamWriter, code: int, reason: str, detail: str) -> None:
    body = (detail + "\n").encode("utf-8")
    writer.write(
        f"HTTP/1.1 {code} {reason}\r\n"
        "Content-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n".encode("ascii")
        + body
    )
    await writer.drain()


async def handle_client(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
    upstream_writer: asyncio.StreamWriter | None = None
    try:
        raw_head = bytearray()
        while b"\r\n\r\n" not in raw_head:
            chunk = await client_reader.read(4096)
            if not chunk:
                return
            raw_head.extend(chunk)
            if len(raw_head) > 65536:
                await _send_http_error(client_writer, 400, "Bad Request", "Headers too large")
                return

        idx = raw_head.find(b"\r\n\r\n")
        head_bytes = bytes(raw_head[: idx + 4])
        remainder = bytes(raw_head[idx + 4 :])
        lines = head_bytes[:-4].decode("latin1", errors="replace").split("\r\n")
        parts = lines[0].split(" ", 2)
        if len(parts) != 3:
            await _send_http_error(client_writer, 400, "Bad Request", "Malformed proxy request")
            return
        method, target, proto = parts

        if method.upper() == "CONNECT":
            host_port = target.strip()
            if host_port.startswith("[") and "]" in host_port:
                bracket_end = host_port.find("]")
                host = host_port[1:bracket_end]
                rest = host_port[bracket_end + 1 :]
                port = int(rest[1:]) if rest.startswith(":") and rest[1:] else 443
            elif ":" in host_port:
                host, port_s = host_port.rsplit(":", 1)
                port = int(port_s)
            else:
                host, port = host_port, 443
            if port not in {80, 443}:
                await _send_http_error(client_writer, 403, "Forbidden", f"Port {port} not permitted")
                return
            ips = await resolve_safe_public_ips(host, port)
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(ips[0], port), timeout=15.0
            )
            client_writer.write(f"{proto} 200 Connection Established\r\n\r\n".encode("ascii"))
            await client_writer.drain()
            if remainder:
                upstream_writer.write(remainder)
                await upstream_writer.drain()
            await asyncio.gather(
                _pipe(client_reader, upstream_writer),
                _pipe(upstream_reader, client_writer),
                return_exceptions=True,
            )
            return

        parsed = urlparse(target)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host or port not in {80, 443}:
            await _send_http_error(client_writer, 403, "Forbidden", "Only allowlisted HTTP/HTTPS targets allowed")
            return
        ips = await resolve_safe_public_ips(host, port)
        upstream_reader, upstream_writer = await asyncio.wait_for(
            asyncio.open_connection(ips[0], port), timeout=15.0
        )
        rel_path = parsed.path or "/"
        if parsed.query:
            rel_path += f"?{parsed.query}"
        rebuilt_lines = [f"{method} {rel_path} {proto}"]
        for ln in lines[1:]:
            if ln.lower().startswith("proxy-connection:"):
                continue
            rebuilt_lines.append(ln)
        upstream_writer.write(("\r\n".join(rebuilt_lines) + "\r\n\r\n").encode("latin1"))
        if remainder:
            upstream_writer.write(remainder)
        await upstream_writer.drain()
        await asyncio.gather(
            _pipe(client_reader, upstream_writer),
            _pipe(upstream_reader, client_writer),
            return_exceptions=True,
        )
    except PermissionError as exc:
        logger.warning("Denied proxy request: %s", exc)
        try:
            await _send_http_error(client_writer, 403, "Forbidden", str(exc))
        except Exception as send_exc:
            logger.debug("Could not send 403 proxy error response: %s", send_exc)
    except Exception as exc:
        try:
            await _send_http_error(client_writer, 502, "Bad Gateway", str(exc))
        except Exception as send_exc:
            logger.debug("Could not send 502 proxy error response: %s", send_exc)
    finally:
        if upstream_writer is not None:
            upstream_writer.close()
        client_writer.close()


async def main() -> None:
    server = await asyncio.start_server(handle_client, PROXY_HOST, PROXY_PORT)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass
    async with server:
        await stop_event.wait()


if __name__ == "__main__":
    asyncio.run(main())
