# Market Data Pipeline

A small demo ETL + API service that fetches market price data (yfinance), normalizes it to canonical OHLCV rows and stores them in a relational database. The FastAPI app exposes CRUD endpoints for the stored price rows, a manual ETL trigger, a background poller to simulate real-time ingestion, and Prometheus metrics.

## Table of contents

- [High-level architecture](#high-level-architecture)
- [Quick start (local)](#quick-start-local)
- [Running with Docker](#running-with-docker)
- [API endpoints & examples](#api-endpoints--examples)
- [Prometheus metrics / observability](#prometheus-metrics--observability)
- [Testing](#testing)
- [Project layout / files of interest](#project-layout--files-of-interest)
- [Design decisions & trade-offs](#design-decisions--trade-offs)
- [Next steps / improvements](#next-steps--improvements)

---

## High-level architecture

- ETL: `market_pipeline/etl.py` uses `yfinance` to download OHLCV price data, transforms each row into a canonical dict (ticker, timestamp, open, high, low, close, volume) and writes/upserts into the database.
- Storage: SQLAlchemy ORM with a single `prices` table (`market_pipeline/models.py`) and a unique constraint on `(ticker, timestamp)`. Local default is SQLite (`market_data.db`); docker-compose configures a Postgres service for the containerized run.
- API: FastAPI (`market_pipeline/api.py`) exposes CRUD endpoints for `prices`, a manual ETL trigger `POST /etl/run`, a Prometheus `/metrics` endpoint, and a background ETL poller started at app lifespan.

---

## Quick start (local)

Prereqs: Python 3.10+ and a POSIX shell (zsh/bash). Recommended: use the included virtualenv pattern.

1. Create and activate a venv

```bash
python3 -m venv .venv
source .venv/bin/activate
```

2. Install dependencies

```bash
pip install -r requirements.txt
```

3. Start the API (this also starts the background poller)

```bash
uvicorn market_pipeline.api:app --reload
```

Open interactive docs: http://localhost:8000/docs

Notes:
- The background poller runs by default (configured in `api.py`). For CI/tests you may want to disable it — see [Next steps](#next-steps--improvements).

---

## Running with Docker

Build and start services (web + Postgres) via docker-compose:

```bash
docker compose up --build
```

- FastAPI will be reachable at: `http://localhost:8000`
- Postgres (if running via compose) at: `localhost:5432`

Useful docker commands:

```bash
# list containers
docker compose ps

# watch web logs
docker compose logs --follow --tail=100 web

# tail db logs
docker compose logs --no-color --tail=200 db

# run tests inside the web service container
docker compose run -e PYTHONPATH=/app web pytest -q

# quick SQL check (inside db container)
docker compose exec db psql -U postgres -d market -c "SELECT now();"
```

---

## API endpoints & examples

Authentication: write endpoints require an API key header `X-API-KEY`. The default dev key is `dev-key` unless `API_KEY` env var is set.

Pydantic models are used for validation: `PriceIn` (input) and `PriceOut` (response).

Routes:

- POST /prices/  — create price row (idempotent on ticker+timestamp)
- GET /prices/{id} — get row by id
- GET /prices/?ticker=&start=&end= — list rows, filter by ticker and optional ISO date range
- PUT /prices/{id} — full update (ticker + timestamp treated as immutable; changing them returns 409)
- DELETE /prices/{id} — delete
- POST /etl/run — trigger ETL manually (body: JSON array of tickers)
- GET /metrics — Prometheus metrics

Examples (use `dev-key` for local/demo runs):

Create a price row

```bash
curl -s -X POST http://localhost:8000/prices/ \
  -H 'Content-Type: application/json' \
  -H 'X-API-KEY: dev-key' \
  -d '{"ticker":"TEST","timestamp":"2025-01-01T10:00:00","open":1.0,"high":1.2,"low":0.8,"close":1.1,"volume":1000}' \
| jq
```

List prices for a ticker

```bash
curl -s 'http://localhost:8000/prices/?ticker=TEST' | jq
```

Read by id

```bash
curl -s http://localhost:8000/prices/1 | jq
```

Update a non-key field (close):

```bash
curl -s -X PUT http://localhost:8000/prices/1 \
  -H 'Content-Type: application/json' -H 'X-API-KEY: dev-key' \
  -d '{"ticker":"TEST","timestamp":"2025-01-01T10:00:00","open":1.0,"high":1.2,"low":0.8,"close":2.0,"volume":1000}' \
| jq
```

Attempting to change the unique key (ticker or timestamp) returns HTTP 409 — clients should create a new row and delete the old one if they need to change the key.

Trigger ETL (manual fetch from yfinance)

```bash
curl -s -X POST http://localhost:8000/etl/run \
  -H 'Content-Type: application/json' -H 'X-API-KEY: dev-key' \
  -d '["AAPL","MSFT"]' \
| jq
```

Notes about data sources: minute-level bars can be restricted depending on timeframe and feed; if `inserted` is 0 try a longer `period` or coarser `interval` inside `etl.fetch_and_store` or test tickers like `AAPL`, `SPY`, `QQQ`, `TSLA`, `GOOG`.

---

## Prometheus metrics & observability

The app exposes Prometheus metrics at `/metrics`.

Key metrics included by the demo:

- `api_requests_total{path,method,status}` — request counts grouped by path/method/status.
- `*_created` gauge series — these show Unix epoch timestamps when each metric series was first created (not traffic values).

Example quick fetch:

```bash
curl -s http://localhost:8000/metrics | sed -n '1,120p'
```

Suggested improvements (easy additions): ETL run duration histogram, counters for inserted vs updated rows, and a gauge for last successful ETL timestamp.

---

## Testing

Run tests locally (from project root). Ensure your venv is active.

Temporary PYTHONPATH invocation:

```bash
PYTHONPATH="$(pwd)" pytest -q
```

Or export and run:

```bash
export PYTHONPATH="$(pwd)"
pytest -q
```

If you prefer running tests inside Docker (the container image uses `/app` as the workdir):

```bash
docker compose run -e PYTHONPATH=/app web pytest -q
```

Notes:
- `TestClient` triggers the FastAPI lifespan handler so the background poller will start during tests. Consider disabling the poller in CI by setting an env toggle (see [Next steps](#next-steps--improvements)).

---

## Project layout / files of interest

- `market_pipeline/api.py` — FastAPI app, endpoints, API key auth, metrics, background poller and lifespan.
- `market_pipeline/etl.py` — ETL implementation: `fetch_and_store`, `_safe_float`, and `bulk_upsert_prices` (Postgres ON CONFLICT upsert + SQLite fallback).
- `market_pipeline/models.py` — SQLAlchemy `Price` model with unique constraint on `(ticker, timestamp)`.
- `market_pipeline/db.py` — SQLAlchemy engine, `SessionLocal`, and `Base` (reads `DATABASE_URL`, defaults to SQLite `market_data.db`).
- `Dockerfile`, `docker-compose.yml` — containerization & Postgres service.
- `tests/test_api.py` — basic CRUD test using `TestClient`.

---

## Design decisions & trade-offs

- SQLite for local convenience, Postgres used in docker-compose for a closer-to-production experience.
- `yfinance` chosen for a quick public data source — easy for demos but not ideal for production-grade feeds.
- Upsert strategy: Postgres uses a single bulk `ON CONFLICT` statement for efficiency. SQLite path falls back to per-row commits and skips duplicates; this is simple but slower and behaviourally different.
- Schema: intentionally minimal (single `prices` table). In a larger project you would separate raw/raw_events/analytics stores and use migrations (Alembic) for schema evolution.

---

## Next steps / improvements (recommended)

- Add an environment toggle (e.g., `DISABLE_POLLER=1`) to disable the background poller during CI/tests. When DISABLE_POLLER=1 is set, the FastAPI lifespan will skip creating/starting the background ETL poller at startup.
This prevents external yfinance calls during CI/tests and makes runs deterministic and faster.

- Improve observability: add ETL duration histogram and counters for inserted vs updated rows. ETL duration histogram lets us measure latency (p50/p95), detect regressions and set alerts on slow runs. Inserted vs updated counters show data churn and dedup effectiveness (how much is new vs overwritten), useful for capacity planning and correctness monitoring.

- Improve API: add PATCH for partial updates, pagination for list endpoints, and optimistic locking (version column) if concurrent updates are expected. PATCH (partial updates) lets clients modify only the fields they need without sending the full resource; reduces payloads and risk of accidental overwrites. Optimistic locking (version column) detects concurrent write conflicts (prevents lost updates) and lets the API return 409 so clients can retry/merge safely.

---
