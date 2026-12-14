# Compatibility checks

Run `make compat` against a running local BranchBox stack. Supply
`BRANCHBOX_ADMIN_KEY` (or `ADMIN_BYPASS_TOKEN`) through your shell environment;
do not commit credentials. Python needs PyYAML. The runner uses the orchestrator
virtualenv when available; `CORPUS_PY` can select another interpreter.

The default `smoke.yml` contains runnable Express, Flask, FastAPI, and Go Gin
applications. Each must build, start, and return a successful response at its
configured health path through Traefik. Sessions created by completed checks are
deleted. Reports are written to `perf/results/compat-<RUN_LABEL>.json`. Any failure
or an empty suite returns a nonzero exit code.

`CORPUS_FILE=compat/corpus.yml make compat` runs the older exploratory corpus.
It includes framework/library source repositories, large systems, and desktop
software; those entries are not evidence of supported deployable applications.
Expected rejections still appear as failures in the report.

## Verified locally on 2026-12-14

- Smoke suite: 4/4 applications built, ran, and served their health paths.
- Two existing material-selector projects: workspaces and production deployment
  routes returned HTTP 200.
- Fixed generated Dockerfile instruction boundaries in cached Node builds and
  Go dependency installation, with regression coverage.

These results establish a baseline, not universal repository compatibility.
The smoke runner tests preview sessions; it does not test production deployment
promotion. Expand release verification to production builds, static/SSR apps,
monorepos, databases/migrations, private repositories, and user-supplied secrets.
The local `localtest.me` URLs are not public hosting for customers. Public launch
also requires verification against the configured production host and domains.
