# Wealth Search API

A search API for wealth advisors: register clients and their documents, then search across
both with one query.

* **Clients** are found by name, email or description: `WealthManagement` finds
  `john.doe@WealthManagement.com`, and typos like `Jhon Doe` still match.
* **Documents** are found by **meaning** and by **domain knowledge**: `address proof` finds the
  utility bill, the bank statement and the lease agreement, none of which contain those words.
* Uploads are processed **in the background** (chunking, embeddings, summary), so they return
  immediately; `GET /documents/{id}` shows when a document is ready, or if processing failed.
* Every request is made **as an advisor** (API key). Ownership is stored in the database;
  every query is filtered by advisor, so an advisor only sees their own clients and documents
  (covered by isolation tests).

Stack: Python 3.12, FastAPI, PostgreSQL 16 + pgvector + pg_trgm, SQLAlchemy 2, Alembic,
Redis + RQ, sentence-transformers (`all-MiniLM-L6-v2`, local CPU), Docker Compose,
GitHub Actions.

## Quick start

Requirements: Docker Compose 2.24+. No external API keys. Works on x86-64 and ARM.

```bash
cp .env.example .env                              # local-dev passwords (required)
docker compose up --build -d --wait               # first build takes a few minutes
docker compose exec api python -m scripts.seed    # sample data; prints an API key
export KEY=ws_…                                   # the key printed by the seed script
```

Swagger UI: <http://localhost:8000/docs> (click **Authorize** and paste the key).
Tests: `docker compose --profile test run --rm tests`.

## Example

```bash
curl -H "X-API-Key: $KEY" "http://localhost:8000/search?q=address%20proof&type=document"
```

```json
[
  {
    "type": "document",
    "score": 0.75,
    "matched_by": ["semantic", "concept"],
    "similarity": 0.2935,
    "concepts": ["Proof of address"],
    "snippet": "Tenancy agreement between Ahmed Khan (landlord) and Sarah Lee (tenant) for the flat at 7 Baker Street, London NW1. …",
    "document": {"title": "Residential lease agreement", "status": "ready", "…": "…"}
  },
  {
    "type": "document",
    "score": 0.488,
    "matched_by": ["concept"],
    "similarity": null,
    "concepts": ["Proof of address"],
    "snippet": "City Power & Light electricity bill for the billing period 1-31 March 2026. …",
    "document": {"title": "Utility bill - March 2026", "status": "ready", "…": "…"}
  }
]
```

`matched_by` says why each result was found; `score` runs from 0 to 1. More examples:
[docs/api.md](docs/api.md).

## API

| Endpoint | Description |
|---|---|
| `POST /clients` | Create a client (`201`; `409` if you already have this email) |
| `GET /clients/{id}` | One of your clients |
| `POST /clients/{id}/documents` | Upload a document for one of your clients (`201`, processed in the background) |
| `GET /documents/{id}` | The document and its processing status: `pending`, `processing`, `ready` or `failed` |
| `GET /search?q=…&type=…&limit=…&offset=…` | Search your clients and documents, one ranked list |

All five need an `X-API-Key` header. Health checks (`/health/live`, `/health/ready`) and
metrics (`/metrics`) are open. Advisors and keys are managed with
`python -m app.admin create-advisor | rotate-key | disable | enable`.

## Documentation

| Document | Contents |
|---|---|
| [docs/api.md](docs/api.md) | Endpoints, parameters, result format, status codes, examples, changes vs. the spec |
| [docs/search.md](docs/search.md) | Chunking, embeddings, keywords, KYC concepts, ranking, summaries, relevance evaluation |
| [docs/security.md](docs/security.md) | Advisors and API keys, data isolation, audit log, retention, encryption |
| [docs/operations.md](docs/operations.md) | Containers, background processing, logs, metrics, tracing, database protections, audit log size, rate limiting, configuration, dependencies, CI |
