SHELL := /usr/bin/env bash
PY := apps/orchestrator/.venv/bin/python
PYTEST := apps/orchestrator/.venv/bin/pytest
RUFF := apps/orchestrator/.venv/bin/ruff
MYPY := apps/orchestrator/.venv/bin/mypy

.PHONY: test lint typecheck build smoke

test:
	$(PYTEST) tests/
	npm --prefix apps/web test

lint:
	$(RUFF) check apps/orchestrator/app apps/docker-proxy apps/build-worker apps/build-egress-proxy apps/tap-sidecar tests
	npm --prefix apps/web run lint

typecheck:
	$(MYPY) apps/orchestrator/app
	npm --prefix apps/web run typecheck

build:
	docker compose build
	docker compose -f docker-compose.prod.yml --env-file .env.prod.example config >/dev/null

smoke:
	./scripts/smoke-test.sh
	./scripts/security-audit.sh --fixture
