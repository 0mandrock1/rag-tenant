# Load test

Locust is kept out of `requirements-dev.txt` so that running the test suite
does not pull in gevent and flask.

```bash
pip install -r loadtest/requirements.txt
```

## Running it

The headline numbers in the root README use `docker-compose.yml` as it ships:
the API capped at 2.0 CPUs, Postgres uncapped. That matches how the service
would actually be deployed, since the database usually lives on its own host.

```bash
docker compose up -d --build

KEY=$(PYTHONPATH=. python loadtest/seed.py --url http://127.0.0.1:8080)

locust -f loadtest/locustfile.py --headless \
  --users 20 --spawn-rate 5 --run-time 60s \
  --host http://127.0.0.1:8080 --api-key "$KEY" --only-summary
```

The root README also reports a stricter variant, which divides a single 2.0 CPU
budget between the two containers so that nothing runs on cores a 2 vCPU box
does not have:

```bash
docker compose -f docker-compose.yml -f docker-compose.loadtest.yml up -d --build
```

`make loadtest` does the seeding and the run in one step.

`loadtest/seed.py` provisions a tenant, raises its quota well above what the
run can consume, and indexes a synthetic corpus. The quota is deliberately
taken out of the picture: the router's cost gate is worth measuring, but a
benchmark that spends half its run returning 429 measures the rate-limit
constant rather than the service.

## The profile

Task weights are 5 hybrid : 3 `lexical_only` : 2 `no_retrieval`, with a
`wait_time` of 0.1–0.5s so that concurrency means concurrent users rather than
how fast one client can spin.

Each request also asserts that the router returned the class the profile
expected. A run that silently reclassified everything into the cheap path fails
instead of reporting a flattering p95. `429` is treated as success, since a
quota rejection is correct behaviour rather than a fault — if any appear, raise
the tenant's quota before drawing conclusions.

`--tags hybrid` measures the expensive arm on its own.

## Warm the model first

The first request to each uvicorn worker pays for loading the ONNX model.
`seed.py` ingests documents, which warms one worker; send a few queries before
starting the run so the measurement is of steady state rather than of model
loading.
