#!/usr/bin/env python3
"""Measure the gzip size of the JS chunks for a Next.js app route."""

from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--next-dir", default="apps/web/.next")
    parser.add_argument("--route", default="/session/[id]/page")
    args = parser.parse_args()

    next_dir = Path(args.next_dir)
    manifest_path = next_dir / "app-build-manifest.json"
    if not manifest_path.is_file():
        print(json.dumps({"error": f"missing {manifest_path}"}))
        return 2

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest.get("pages", {}).get(args.route)
    if not files:
        print(json.dumps({"error": f"route {args.route} not found"}))
        return 2

    total = 0
    measured: list[dict[str, object]] = []
    for rel in sorted(set(files)):
        if not rel.endswith(".js"):
            continue
        path = next_dir / rel
        if not path.is_file():
            continue
        raw = path.read_bytes()
        gz = len(gzip.compress(raw, compresslevel=9))
        total += gz
        measured.append({"file": rel, "raw_bytes": len(raw), "gzip_bytes": gz})

    print(
        json.dumps(
            {
                "route": args.route,
                "gzip_bytes": total,
                "gzip_kb": round(total / 1024.0, 1),
                "files": measured,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
