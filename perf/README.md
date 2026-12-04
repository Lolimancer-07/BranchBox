# BranchBox performance harness

The benchmark scripts measure the stages defined in `plan2.md` §4.1 against a
running BranchBox control plane. They do not start the stack for you.

## Prerequisites

- A running control plane (`docker compose up -d`) reachable at
  `BENCH_BASE_URL` (default `http://localhost:8000`).
- An access token in `AUTH_ACCESS_TOKEN` or `BENCH_TOKEN`.
- `curl`, `jq`, and `python3`.
- A fixture repository with at least two branches for the branch-add scenario.
- Optional: `websockets` in the Python environment used by `bench_ws.py`.
- Optional: Playwright under `apps/web/node_modules` for browser timings.

## Quick start

```bash
export BENCH_BASE_URL=http://localhost:8000
export BENCH_TOKEN="$AUTH_ACCESS_TOKEN"
export BENCH_REPO_URL=https://github.com/<owner>/<fixture>
export BENCH_BRANCH=main
export BENCH_ADD_BRANCHES=feature-a,feature-b
export BENCH_CACHE_STATE=cold
export BENCH_SAMPLES=3

scripts/bench-startup.sh
scripts/bench-branch-add.sh
scripts/bench-restart.sh
scripts/bench-api.sh
scripts/bench-frontend.sh
scripts/bench-matrix.sh
```

Each script writes a JSON result under `perf/results/` and prints its path.
`bench-matrix.sh` combines the individual files into one matrix JSON.

## Record a baseline

Run the matrix on the documented host shape in each cache state:

```bash
BENCH_CACHE_STATE=cold BENCH_WRITE_BASELINE=1 scripts/bench-matrix.sh
BENCH_CACHE_STATE=base-warm BENCH_WRITE_BASELINE=1 scripts/bench-matrix.sh
BENCH_CACHE_STATE=image-cached BENCH_WRITE_BASELINE=1 scripts/bench-matrix.sh
```

Commit the resulting files under `perf/baseline/` and update
`perf/baseline/README.md` with the host shape, date, and BranchBox commit.

## Check a result against budgets

```bash
python3 scripts/check-perf-budget.py perf/results/<run>-matrix.json --enforce
```

Budgets live in `perf/budgets.json`. They are provisional until a stable
baseline exists; tightening them requires a documented run.
