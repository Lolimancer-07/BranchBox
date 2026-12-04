# Contributing to BranchBox

## Local Development Setup

1. Install prerequisites: Docker Engine, Docker Compose v2, Python 3.12+, Node.js 22+.
2. Install gVisor (`runsc`) if testing full sandbox isolation (`sudo ./scripts/setup-gvisor.sh`), or use `./run.sh --fallback` on non-gVisor hosts.
3. Configure `.env` from `.env.example` (never commit `.env` or `.env.prod`).
4. Install Python dev tools in `apps/orchestrator/.venv`:
   ```bash
   apps/orchestrator/.venv/bin/pip install -r apps/orchestrator/requirements-dev.txt
   ```
5. Install frontend dependencies:
   ```bash
   npm --prefix apps/web ci
   ```

## Verification Commands

Run the same checks used in CI before opening a pull request:

```bash
make lint
make typecheck
make test
make build
```

## Pull Request Expectations

- Include unit or integration tests for new security, lifecycle, or API behavior.
- Update `README.md` if supported stacks, endpoints, or configuration flags change.
- Ensure CI passes cleanly (`ruff`, `mypy`, `pytest`, `eslint`, `tsc`, `vitest`, Docker build validation).
