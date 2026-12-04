SHELL := /usr/bin/env bash
PY := apps/orchestrator/.venv/bin/python
PYTEST := apps/orchestrator/.venv/bin/pytest
RUFF := apps/orchestrator/.venv/bin/ruff
MYPY := apps/orchestrator/.venv/bin/mypy

.PHONY: test lint typecheck build smoke bench bench-check compat compat-check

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

bench:
	./scripts/bench-matrix.sh

bench-check:
	python3 scripts/check-perf-budget.py perf/baseline/*-matrix.json --enforce

compat:
	./scripts/run-compat-corpus.sh

compat-check:
	bash -n scripts/run-compat-corpus.sh
	$(PY) -c "import sys, yaml; data = yaml.safe_load(open('compat/corpus.yml')); assert data.get('version') == 1; assert data.get('entries'); print('compat/corpus.yml OK')"
