.PHONY: help up down migrate tenant test test-unit test-integration lint loadtest logs psql clean

VENV ?= .venv
PY   ?= $(VENV)/bin/python
URL  ?= http://127.0.0.1:8080

help:
	@grep -E '^[a-z-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "%-18s %s\n", $$1, $$2}'

up:  ## Start Postgres and the API
	docker compose up -d --build

down:  ## Stop the stack (volumes survive)
	docker compose down

migrate:  ## Apply pending migrations
	$(PY) -m rag_tenant.cli migrate

tenant:  ## Create a tenant and mint a key: make tenant SLUG=acme
	$(PY) -m rag_tenant.cli create-tenant $(SLUG)
	$(PY) -m rag_tenant.cli create-key $(SLUG)

test:  ## Everything (needs the compose stack for the integration suite)
	$(PY) -m pytest

test-unit:  ## Unit tests only; no database, no model download
	$(PY) -m pytest -m "not integration"

test-integration:  ## The isolation suite
	$(PY) -m pytest -m integration -v

lint:
	$(PY) -m ruff check .

loadtest:  ## Seed a tenant and run locust at 20 concurrent users
	@KEY=$$(PYTHONPATH=. $(PY) loadtest/seed.py --url $(URL)) && \
	$(VENV)/bin/locust -f loadtest/locustfile.py --headless \
		--users 20 --spawn-rate 5 --run-time 60s \
		--host $(URL) --api-key "$$KEY" --only-summary

logs:
	docker compose logs -f api

psql:
	docker compose exec postgres psql -U postgres -d rag_tenant

clean:  ## Stop the stack and drop its volumes
	docker compose down -v
