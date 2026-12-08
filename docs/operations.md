# Operations

## Containers

| Service | Role |
|---|---|
| `migrate` | One-shot: applies database migrations as the owner, creates the restricted app user, exits. |
| `api` | FastAPI app (connects as the restricted user `wealth_app`). Starts after `migrate` succeeded. |
| `worker` | Processes uploaded documents from the Redis queue (chunk → embed → summarise). |
| `maintenance` | Every 5 min: re-queues stuck uploads, deletes documents past retention. |
| `db` | PostgreSQL 16 with pgvector. |
| `redis` | Job queue and shared rate-limit counters (append-only persistence). |

## Background processing

`POST /clients/{id}/documents` stores the document as `pending` and puts a job on the Redis queue
(RQ). The `worker`:

1. **claims** the document (`pending` → `processing`, atomic, so a duplicate job does nothing),
2. chunks, embeds and summarises it,
3. stores the chunks and marks it `ready`, in one transaction.

Failures are retried `INGESTION_MAX_RETRIES` times (3; waits of 10 s, 30 s, 90 s), then the
document is marked `failed` and the error type is stored in `ingestion_error` (only the type:
error messages can contain document text; the full error is in the worker log). If Redis is
down during an upload, the upload still succeeds (`pending`). The `maintenance` service
re-queues documents stuck in `pending`/`processing` for more than
`INGESTION_STALE_AFTER_MINUTES` (15), which also covers crashed workers; a duplicate job is
harmless because only one job can claim a document. Scale with
`docker compose up --scale worker=3`. On shutdown a worker finishes its current job (60 s
grace period).

`INGESTION_MODE=inline` processes uploads inside the API request instead (no Redis needed);
the tests use it.

## Logs

JSON, one line per event, with the request ID, so one upload can be followed from the API to
the worker:

```json
{"timestamp": "2026-12-04T23:03:11.359+00:00", "level": "INFO", "logger": "app.access", "message": "request completed", "request_id": "f461121721b84d8babe7eea01475145a", "method": "GET", "path": "/search", "status": 200, "duration_ms": 31.0}
{"timestamp": "2026-12-04T23:02:37.173+00:00", "level": "INFO", "logger": "app.services.ingestion", "message": "Document ingested", "request_id": "7ed68f6965494b9a8d6065acb97350c8", "document_id": "4a1fe7ce-…", "chunks": 1, "duration_ms": 83.5}
```

Access logs contain the path but **never the query string** (search text can be personal data).
`LOG_FORMAT=text` gives human-readable lines for local development.

## Metrics

Prometheus metrics at `api:8000/metrics` and `worker:9100/metrics`:

| Metric | Meaning |
|---|---|
| `http_requests_total{method,route,status}` | Requests by route template (no IDs, so low cardinality) |
| `http_request_duration_seconds{method,route}` | Latency histogram |
| `search_results_returned` | Results per search (many zeros = relevance problem) |
| `ingestion_jobs_total{outcome}` | `ready` / `retry` / `failed` |
| `ingestion_duration_seconds` | Time to process one document |

With `WEB_CONCURRENCY` > 1, set `PROMETHEUS_MULTIPROC_DIR` to an empty directory so the worker
processes' metrics are combined.

## Tracing

Set `OTEL_EXPORTER_OTLP_ENDPOINT` (e.g. an OpenTelemetry Collector) to export traces: request
spans (FastAPI's built-in instrumentation) and SQL spans in the API; one `ingest_document`
span per job, with SQL spans, in the worker. Log lines then include `trace_id`, and the worker
span carries the upload's request ID. Without the variable nothing is exported
(`OTEL_SDK_DISABLED=true` also turns it off).

## Database protections

**Migrations run once, separately.** The one-shot `migrate` service (`python -m app.migrate`)
applies the migrations before anything else starts; `api`, `worker` and `maintenance` wait for
it to finish successfully. A Postgres advisory lock in `migrations/env.py` additionally makes
sure two migration runs can never overlap (e.g. two deployments at once).

**The app has only the rights it needs.** Only `migrate` knows the database owner password.
It creates the role `wealth_app` (`APP_DB_USER` / `APP_DB_PASSWORD`), which the app uses:

| Table | `wealth_app` may |
|---|---|
| `clients`, `documents`, `document_chunks` | read, insert, update, delete |
| `advisors` | read, insert, update (no delete: audit entries refer to them) |
| `audit_events` | read, insert only: **the audit log cannot be altered** by the app |
| any | no `CREATE` / `ALTER` / `DROP`: a bug or SQL injection cannot change the schema |

A migration that adds a table must also add it to `GRANTS` in `app/migrate.py`.

**Nothing can hang the API:**

* **Statement timeout**: Postgres cancels any statement running longer than
  `DB_STATEMENT_TIMEOUT_MS` (5 s for the API; 60 s for the worker and maintenance jobs).
* **Connections and threads match**: each API process has `DB_POOL_SIZE` + `DB_MAX_OVERFLOW`
  (10 + 5) database connections and exactly as many request threads, so requests queue in
  front of the app instead of piling up waiting for a connection. A request that still cannot
  get one within `DB_POOL_TIMEOUT_SECONDS` (10 s) gets `503`. With several uvicorn workers or
  API containers, keep the total below Postgres' `max_connections` (100 by default).
* **CPU-bound embeddings are queued**: at most `EMBEDDING_MAX_CONCURRENCY` (2) searches compute
  an embedding at the same time per process, and PyTorch's threads are split between them
  (`TORCH_NUM_THREADS`, default: available CPUs ÷ 2). A burst of searches then waits briefly
  instead of making every search slow. Under a CPU quota (e.g. Kubernetes limits), set
  `TORCH_NUM_THREADS` explicitly.
* **No connection held while waiting for the CPU**: authentication ends its database
  transaction straight away, and a search computes its embedding before touching the
  database, so requests queued for an embedding slot do not keep pooled connections busy.
* Timeouts, an exhausted pool and an unreachable database all answer **`503` with
  `Retry-After`** (logged with the request ID), not a hanging request or a misleading error.

**Precise errors**: only the "duplicate client email" constraint produces `409`; any other
constraint violation is a bug, logged and answered with `500`, instead of being reported as a
duplicate.

## Audit log size and retention

`audit_events` only grows: the app's database user cannot delete from it (append-only), and
`DOCUMENT_RETENTION_DAYS` does not apply to it. Every search adds one row holding the IDs it
returned: about 1 KB with the default 20 results, up to about 4 KB with `limit=100`. Reads and
uploads add smaller rows. For example, 50 advisors doing 300 searches a day each is about
15,000 rows and 15 MB a day, or roughly 5 GB a year before indexes.

Nothing needs to be done at that size, but the plan is:

1. **Decide how long to keep it with compliance.** Audit evidence is usually kept for years
   (anti-money-laundering record keeping is typically 5 years or more), so the period is a
   business decision, not a technical one.
2. **Partition by month** once the table gets large: a migration turns `audit_events` into a
   table partitioned by range on `occurred_at` (the primary key becomes `(id, occurred_at)`),
   with next month's partition created ahead of time.
3. **Expire whole partitions**: a scheduled job running as the database owner (not the app
   user) exports partitions older than the retention period to cold storage if they must be
   archived, then drops them. Dropping a partition is instant and leaves no bloat, unlike
   `DELETE` on millions of rows.

Watch the size with `SELECT pg_size_pretty(pg_total_relation_size('audit_events'));`.

## Rate limiting

Two moving-window limits, with counters in Redis so they are shared by all API processes:

* **Per advisor**, `ADVISOR_RATE_LIMIT` (default `120/minute`), checked once the API key is
  verified. Each advisor has their own quota, even when several work behind one office IP.
* **Per client IP**, `RATE_LIMIT` (default `600/minute`), checked before authentication, so it
  also throttles API-key guessing. It is higher than the per-advisor limit because a firm's
  advisors may share one IP (NAT, VPN).

If Redis is unreachable, requests are allowed (fail open, 1-second timeouts) and a warning is
logged at most once a minute. Behind a reverse proxy, set
uvicorn's `FORWARDED_ALLOW_IPS` to **the proxy's IP** so the real client IP from
`X-Forwarded-For` is used; never `*`, which lets any client fake its IP and dodge the limit.

## Configuration

Environment variables (or `.env`, see [`.env.example`](../.env.example)).

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | set by compose | SQLAlchemy URL (`postgresql+psycopg://...`) |
| `REDIS_URL` | set by compose | Queue and rate-limit storage |
| `API_PORT` | `8000` | Host port of the API |
| `WORKER_METRICS_PORT` | `9100` | Worker metrics port (inside the network) |
| `POSTGRES_PASSWORD` | **required** | Database owner password (only the `migrate` service uses it) |
| `LOG_LEVEL` / `LOG_FORMAT` | `INFO` / `json` | `json` or `text` |
| `WEB_CONCURRENCY` | `1` | Uvicorn worker processes (each loads the model, ~300 MB) |
| `APP_DB_USER` / `APP_DB_PASSWORD` | `wealth_app` / **required** | Restricted database user the app connects as (created by `migrate`) |
| `REDIS_PASSWORD` | **required** | Redis password (Redis runs with `requirepass`) |
| `AUDIT_IP_KEY` | empty | Key to pseudonymise client IPs in the audit log; empty = no IPs stored |
| `MAX_REQUEST_BODY_BYTES` | `2000000` | Larger request bodies are rejected with `413` before being read |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `10` / `5` | Database connections per process (= request threads of the API) |
| `DB_POOL_TIMEOUT_SECONDS` | `10` | Wait for a free connection before answering `503` |
| `DB_STATEMENT_TIMEOUT_MS` | `5000` | Postgres cancels longer statements (API) |
| `WORKER_DB_STATEMENT_TIMEOUT_MS` | `60000` | Same, for the worker and maintenance containers |
| `EMBEDDING_MAX_CONCURRENCY` | `2` | Embeddings computed at once per API process |
| `TORCH_NUM_THREADS` | CPUs ÷ concurrency | PyTorch CPU threads per process |
| `INGESTION_MODE` | `queue` | `queue` (worker) or `inline` |
| `INGESTION_MAX_RETRIES` | `3` | Retries before a document is `failed` |
| `INGESTION_JOB_TIMEOUT_SECONDS` | `600` | Max time per document |
| `INGESTION_STALE_AFTER_MINUTES` | `15` | When maintenance re-queues stuck documents |
| `MAINTENANCE_INTERVAL_SECONDS` | `300` | Maintenance run interval |
| `DOCUMENT_RETENTION_DAYS` | empty (keep) | Delete documents older than this |
| `SEMANTIC_MIN_SIMILARITY` | `0.25` | Minimum cosine similarity for a semantic match |
| `CONCEPT_MIN_SIMILARITY` | `0.70` | Query ↔ concept alias similarity to trigger a concept |
| `CONCEPT_DOCUMENT_MIN_SIMILARITY` | `0.60` | Document-type phrase ↔ document **title** similarity |
| `CONCEPTS_FILE` | built-in | Path to a custom taxonomy JSON |
| `CLIENT_MIN_WORD_SIMILARITY` | `0.4` | Fuzzy client match threshold |
| `CHUNK_MAX_TOKENS` / `CHUNK_OVERLAP_TOKENS` | `200` / `40` | Chunking |
| `RRF_K` | `60` | RRF constant |
| `SEARCH_MAX_OFFSET` | `1000` | Deepest page allowed |
| `SEARCH_CANDIDATE_DEPTH` | `100` | Candidates per method before merging |
| `RATE_LIMIT_ENABLED` / `RATE_LIMIT` | `true` / `600/minute` | Per-IP limit (before authentication) |
| `ADVISOR_RATE_LIMIT` | `120/minute` | Per-advisor limit |
| `RATE_LIMIT_STORAGE_URI` | Redis (queue mode) | Override limit storage, e.g. `memory://` |
| `METRICS_ENABLED` | `true` | Expose the API's `/metrics` (the worker's is always on: it is also its health check) |
| `SUMMARY_MAX_SENTENCES` | `3` | Extractive summary length |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` / `LLM_TIMEOUT_SECONDS` | empty / empty / `gpt-4o-mini` / `15` | Optional LLM summaries |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | empty | Enables trace export |

**Passwords: URL-safe characters only** (letters, digits, `-`, `_`). Compose puts
`POSTGRES_PASSWORD`, `APP_DB_PASSWORD` and `REDIS_PASSWORD` inside `DATABASE_URL` /
`REDIS_URL`, where `@`, `/`, `:` or `%` would break the URL. For other characters, set the URLs
yourself with the password percent-encoded.

The embedding model is downloaded **at build time** and baked into the image
(`--build-arg EMBEDDING_MODEL=...` to change it). A model with a different vector size also needs
a migration (`vector(384)`) and re-embedding all documents.

---

## Dependencies

`requirements.in` lists the direct dependencies with version ranges; **`requirements.txt` is the
lock file** with every package pinned to an exact version, so every build is identical
(`requirements-dev.in` → `requirements-dev.txt` likewise). To update:

```bash
uv pip compile requirements.in -o requirements.txt --python-version 3.12 \
  --python-platform x86_64-manylinux_2_28 \
  --extra-index-url https://download.pytorch.org/whl/cpu --index-strategy unsafe-best-match
uv pip compile requirements-dev.in -o requirements-dev.txt --python-version 3.12 \
  --python-platform x86_64-manylinux_2_28
```

PyTorch is pinned to its CPU-only build (`+cpu`), which is much smaller than the default GPU
build.

## CI

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) runs on every push to `main` and every
pull request. All actions are pinned to commit SHAs.

1. **lint**: `ruff check` and `ruff format --check`.
2. **dependency-audit**: `pip-audit` checks every locked dependency (including PyTorch) against
   the PyPI/OSV vulnerability databases.
3. **test**: builds the test image, runs `mypy` (type checking) and all tests against
   Postgres + pgvector with coverage; fails below 85 % (currently 90 %).
   Includes a schema drift check: the table models in `app/models.py` are compared with the
   migrated database (columns, types, nullability, indexes, constraints).
4. **smoke**: starts the full stack (migrate, API, worker, Redis, maintenance), loads the sample
   data, waits for the worker, runs the relevance evaluation, checks that the Redis-backed rate
   limit returns `429`, and scans the built image with **Trivy** (fails on fixable HIGH or
   CRITICAL vulnerabilities in OS packages or Python libraries).

[`.github/dependabot.yml`](../.github/dependabot.yml) opens weekly pull requests for outdated
Python dependencies, base-image digests and GitHub Actions.
