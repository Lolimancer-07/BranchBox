#!/usr/bin/env python3
"""Measure WebSocket reconnect time to the first session stream event."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from typing import Any

import httpx

try:
    import websockets
except ImportError:  # pragma: no cover - optional benchmark dependency
    print("bench_ws: python package 'websockets' is not installed", file=sys.stderr)
    raise SystemExit(2) from None


async def measure(
    *,
    base_url: str,
    session_id: str,
    token: str,
    samples: int,
    timeout: float,
    origin: str = "http://localhost:3002",
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            f"{base_url.rstrip('/')}/api/sessions/{session_id}/ws-token",
            json={"scopes": ["stream"]},
            headers=headers,
        )
        resp.raise_for_status()
        ws_token = str(resp.json()["token"])

    ws_base = base_url.rstrip("/")
    if ws_base.startswith("https://"):
        ws_base = "wss://" + ws_base[len("https://") :]
    elif ws_base.startswith("http://"):
        ws_base = "ws://" + ws_base[len("http://") :]
    url = f"{ws_base}/ws/sessions/{session_id}/stream?token={ws_token}"

    results: list[dict[str, Any]] = []
    for idx in range(samples):
        started = time.perf_counter()
        try:
            async with websockets.connect(
                url,
                origin=origin,
                open_timeout=timeout,
                close_timeout=1.0,
            ) as socket:
                message = await asyncio.wait_for(socket.recv(), timeout=timeout)
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            results.append(
                {
                    "sample": idx,
                    "first_event_ms": elapsed_ms,
                    "message_preview": str(message)[:160],
                }
            )
        except Exception as exc:  # pragma: no cover - network dependent
            results.append({"sample": idx, "error": str(exc)})
    return {"samples": results}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--token", default="")
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--origin", default="http://localhost:3002")
    args = parser.parse_args()

    payload = asyncio.run(
        measure(
            base_url=args.base_url,
            session_id=args.session_id,
            token=args.token,
            samples=max(1, args.samples),
            timeout=args.timeout,
            origin=args.origin,
        )
    )
    print(json.dumps(payload))
    return 0 if any("first_event_ms" in item for item in payload["samples"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
