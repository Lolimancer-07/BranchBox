#!/usr/bin/env python3
"""Compare a bench-matrix.json result against perf/budgets.json."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def metric_value(summary: dict[str, Any], metric: str, key: str) -> float | None:
    value = summary.get(metric)
    if isinstance(value, dict):
        candidate = value.get(key)
    else:
        candidate = value if key == "value" else None
    if isinstance(candidate, (int, float)):
        return float(candidate)
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("matrix", type=Path)
    parser.add_argument("--budgets", type=Path, default=Path("perf/budgets.json"))
    parser.add_argument("--enforce", action="store_true")
    args = parser.parse_args()

    matrix = load(args.matrix)
    budgets = load(args.budgets)["budgets"]
    scenarios = matrix.get("scenarios") or {}

    failures: list[str] = []
    checked = 0
    for scenario, rules in budgets.items():
        result = scenarios.get(scenario)
        if not result:
            print(f"SKIP {scenario}: not present in matrix")
            continue
        summary = result.get("summary") or {}
        for metric, limits in rules.items():
            for limit_key, limit_value in limits.items():
                if limit_key == "value_max":
                    value = metric_value(summary, metric, "value")
                    actual_key = "value"
                else:
                    actual_key = limit_key.removesuffix("_ms")
                    value = metric_value(summary, metric, actual_key)
                if value is None:
                    print(f"SKIP {scenario}.{metric}.{limit_key}: no value")
                    continue
                checked += 1
                ok = value <= float(limit_value)
                status = "PASS" if ok else "FAIL"
                print(
                    f"{status} {scenario}.{metric}.{limit_key}: "
                    f"{value:.1f} <= {float(limit_value):.1f}"
                )
                if not ok:
                    failures.append(f"{scenario}.{metric}.{limit_key}")

    if checked == 0:
        print("No comparable metrics found.", file=sys.stderr)
        return 2
    if failures and args.enforce:
        print(f"Budget failures: {', '.join(failures)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
