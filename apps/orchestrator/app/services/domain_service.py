from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import secrets
import struct
from collections.abc import Awaitable, Callable

from fastapi import HTTPException, status

from app.config import Settings

logger = logging.getLogger("branchbox.domains")

_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_RESERVED_EXACT_DOMAINS = frozenset(
    {
        "localhost",
        "localdomain",
        "localtest.me",
        "traefik",
        "orchestrator",
        "sablier",
        "postgres",
        "redis",
        "docker-proxy",
    }
)
_RESERVED_SUFFIXES = (
    ".localhost",
    ".localdomain",
    ".localtest.me",
    ".internal",
    ".local",
    ".lan",
    ".arpa",
    ".intranet",
)

DnsLookupFn = Callable[[str, str, float], Awaitable[list[str]]]


def _is_same_or_subdomain(candidate: str, parent: str) -> bool:
    p = (parent or "").strip().lower().rstrip(".")
    if not p:
        return False
    return candidate == p or candidate.endswith(f".{p}")


def validate_custom_domain(raw_domain: str, settings: Settings) -> str:
    """Normalize and strictly validate a user-supplied custom domain."""
    cand = (raw_domain or "").strip().lower().rstrip(".")
    if not cand:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Custom domain cannot be empty.",
        )
    if len(cand) > 253:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Custom domain exceeds 253 characters.",
        )
    if any(ch in cand for ch in ("/", ":", "?", "#", "@", " ", "\t", "\n", "\r")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Custom domain must be a bare hostname without scheme, port, or path.",
        )
    if "*" in cand:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Wildcard custom domains are not supported.",
        )

    # Reject IPv4 / IPv6 literals
    try:
        ipaddress.ip_address(cand)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="IP literals cannot be used as custom domains.",
        )
    except ValueError:
        pass

    if cand in _RESERVED_EXACT_DOMAINS or any(cand.endswith(sfx) for sfx in _RESERVED_SUFFIXES):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Reserved or internal hostname '{cand}' cannot be used as a custom domain.",
        )

    for own_domain in (
        settings.base_domain,
        settings.preview_domain,
        settings.deploy_base_domain,
    ):
        if _is_same_or_subdomain(cand, own_domain):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot register BranchBox-managed domain '{cand}' as a custom domain.",
            )

    labels = cand.split(".")
    if len(labels) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Custom domain must include a valid top-level domain (e.g. app.example.com).",
        )
    for label in labels:
        if not _DOMAIN_LABEL_RE.match(label):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid domain label '{label}' in '{cand}'.",
            )
    if labels[-1].isdigit():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Custom domain TLD cannot be numeric.",
        )
    return cand


def _encode_dns_name(hostname: str) -> bytes:
    parts = [p.encode("ascii") for p in hostname.rstrip(".").split(".") if p]
    return b"".join(bytes([len(p)]) + p for p in parts) + b"\x00"


def _decode_dns_name(packet: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    jumped = False
    orig_next = offset
    seen_offsets: set[int] = set()

    while offset < len(packet):
        if offset in seen_offsets:
            break
        seen_offsets.add(offset)
        length = packet[offset]
        if length == 0:
            if not jumped:
                orig_next = offset + 1
            break
        if (length & 0xC0) == 0xC0:
            if offset + 1 >= len(packet):
                break
            pointer = ((length & 0x3F) << 8) | packet[offset + 1]
            if not jumped:
                orig_next = offset + 2
            jumped = True
            offset = pointer
            continue
        offset += 1
        labels.append(packet[offset : offset + length].decode("ascii", errors="ignore"))
        offset += length
        if not jumped:
            orig_next = offset

    return ".".join(labels).lower(), orig_next


def _build_dns_query(hostname: str, qtype: int) -> tuple[int, bytes]:
    txid = secrets.randbelow(65535)
    header = struct.pack("!HHHHHH", txid, 0x0100, 1, 0, 0, 0)
    question = _encode_dns_name(hostname) + struct.pack("!HH", qtype, 1)
    return txid, header + question


def _parse_dns_response(packet: bytes, expected_txid: int, expected_qtype: int) -> list[str]:
    if len(packet) < 12:
        return []
    txid, _flags, qdcount, ancount, _nscount, _arcount = struct.unpack("!HHHHHH", packet[:12])
    if txid != expected_txid:
        return []
    offset = 12
    for _ in range(qdcount):
        _, offset = _decode_dns_name(packet, offset)
        offset += 4

    results: list[str] = []
    for _ in range(ancount):
        if offset >= len(packet):
            break
        _, offset = _decode_dns_name(packet, offset)
        if offset + 10 > len(packet):
            break
        rtype, _rclass, _ttl, rdlength = struct.unpack("!HHIH", packet[offset : offset + 10])
        offset += 10
        rdata_end = min(len(packet), offset + rdlength)
        if rtype == expected_qtype:
            if rtype == 5:  # CNAME
                cname, _ = _decode_dns_name(packet, offset)
                if cname:
                    results.append(cname.rstrip("."))
            elif rtype == 16:  # TXT
                txt_parts: list[str] = []
                pos = offset
                while pos < rdata_end:
                    slen = packet[pos]
                    pos += 1
                    txt_parts.append(
                        packet[pos : min(rdata_end, pos + slen)].decode("utf-8", errors="ignore")
                    )
                    pos += slen
                val = "".join(txt_parts).strip()
                if val:
                    results.append(val)
        offset = rdata_end
    return results


class _UdpDnsProtocol(asyncio.DatagramProtocol):
    def __init__(self, future: asyncio.Future[bytes]) -> None:
        self._future = future

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not self._future.done():
            self._future.set_result(data)

    def error_received(self, exc: Exception) -> None:
        if not self._future.done():
            self._future.set_exception(exc)


async def _query_udp_dns(
    resolver_ip: str,
    hostname: str,
    qtype: int,
    timeout_seconds: float,
) -> list[str]:
    loop = asyncio.get_running_loop()
    txid, payload = _build_dns_query(hostname, qtype)
    fut: asyncio.Future[bytes] = loop.create_future()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _UdpDnsProtocol(fut),
        remote_addr=(resolver_ip, 53),
    )
    try:
        transport.sendto(payload)
        resp = await asyncio.wait_for(fut, timeout=timeout_seconds)
        return _parse_dns_response(resp, txid, qtype)
    finally:
        transport.close()


async def lookup_dns_records(
    hostname: str,
    record_type: str,
    timeout_seconds: float = 5.0,
) -> list[str]:
    """Resolve CNAME or TXT records asynchronously via public DNS resolvers."""
    qtype_map = {"CNAME": 5, "TXT": 16}
    qtype = qtype_map.get(record_type.upper())
    if qtype is None:
        raise ValueError(f"Unsupported DNS record type: {record_type}")

    for resolver_ip in ("1.1.1.1", "8.8.8.8"):
        try:
            records = await _query_udp_dns(resolver_ip, hostname, qtype, timeout_seconds)
            if records:
                return records
        except Exception as exc:
            logger.debug("UDP DNS query failed via %s for %s (%s): %s", resolver_ip, hostname, record_type, exc)
    return []
