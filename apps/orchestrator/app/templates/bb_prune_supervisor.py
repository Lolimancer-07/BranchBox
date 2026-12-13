"""Prune failed or missing /app/bin/* C service entries from supervisord config at image build time."""
from __future__ import annotations

import argparse
import pathlib
import re
import sys

FAIL_FAST_MESSAGE = "C/C++ library or CLI repo detected\u2014no runnable web server found"
_APP_BIN_RE = re.compile(r"(/app/bin/[A-Za-z0-9_.-]+)")


def prune_supervisor_conf(
    conf_path: pathlib.Path,
    *,
    failed_services: set[str],
    c_service_names: set[str],
    non_c_runnable_count: int,
    root_fs: pathlib.Path = pathlib.Path("/"),
) -> tuple[list[str], list[str]]:
    """Remove failed or missing-binary C programs from supervisord.conf.

    Raises RuntimeError when no runnable server remains or all detected C services failed
    in a repository with no non-C runnable services.
    """
    raw = conf_path.read_text(encoding="utf-8")
    sections = re.split(r"(?=^\[)", raw, flags=re.M)
    kept: list[str] = []
    removed: list[str] = []
    kept_programs: list[str] = []

    for section in sections:
        header = re.match(r"^\[program:([^\]]+)\]", section)
        if not header:
            kept.append(section)
            continue

        name = header.group(1).strip()
        bin_match = _APP_BIN_RE.search(section)
        missing_bin = False
        if bin_match is not None and (name in c_service_names or name in failed_services):
            rel_bin = bin_match.group(1).lstrip("/")
            bin_path = root_fs / rel_bin
            missing_bin = not bin_path.is_file()

        if name in failed_services or missing_bin:
            removed.append(name)
            continue

        kept_programs.append(name)
        kept.append(section)

    conf_path.write_text("".join(kept), encoding="utf-8")

    all_c_failed = bool(c_service_names) and c_service_names.issubset(set(removed))
    if (all_c_failed and non_c_runnable_count <= 0) or not kept_programs:
        raise RuntimeError(FAIL_FAST_MESSAGE)

    return kept_programs, removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prune failed C binary programs from supervisord.conf")
    parser.add_argument("--conf", required=True, type=pathlib.Path)
    parser.add_argument("--failed", required=True, type=pathlib.Path)
    parser.add_argument("--non-c-runnable", type=int, default=0)
    parser.add_argument("--c-service", action="append", default=[])
    args = parser.parse_args(argv)

    failed_services: set[str] = set()
    if args.failed.is_file():
        failed_services = {
            line.strip()
            for line in args.failed.read_text(encoding="utf-8", errors="ignore").splitlines()
            if line.strip()
        }

    try:
        kept_programs, removed = prune_supervisor_conf(
            args.conf,
            failed_services=failed_services,
            c_service_names={str(item).strip() for item in args.c_service if str(item).strip()},
            non_c_runnable_count=int(args.non_c_runnable),
        )
    except RuntimeError as exc:
        sys.stderr.write(f"[branchbox] ERROR: {exc}\n")
        return 1
    finally:
        args.failed.unlink(missing_ok=True)

    if removed:
        sys.stdout.write(
            f"[branchbox] Pruned {len(removed)} uncompiled C service(s) from supervisord: "
            f"{', '.join(removed)} (remaining: {len(kept_programs)})\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
