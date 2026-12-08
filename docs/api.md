# API reference

Interactive docs are also generated at `/docs` (Swagger) and `/redoc`.

## Examples

Responses below are real output from the sample data (`scripts/seed.py`), shortened. IDs differ
per run.

### Find documents by meaning and domain knowledge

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
    "document": {"id": "…", "client_id": "…", "title": "Residential lease agreement", "summary": "…", "status": "ready", "created_at": "…"}
  },
  {
    "type": "document",
    "score": 0.488,
    "matched_by": ["concept"],
    "similarity": null,
    "concepts": ["Proof of address"],
    "snippet": "City Power & Light electricity bill for the billing period 1-31 March 2026. Account holder: John Doe, 42 Elm Street, Springfield, IL 62704. …",
    "document": {"title": "Utility bill - March 2026", "status": "ready", "…": "…"}
  },
  {
    "type": "document",
    "score": 0.488,
    "matched_by": ["concept"],
    "similarity": null,
    "concepts": ["Proof of address"],
    "snippet": "UBS current account statement for September 2026, account holder Zoë Müller, Bahnhofstrasse 10, 8001 Zürich. …",
    "document": {"title": "Bank statement - September 2026", "status": "ready", "…": "…"}
  }
]
```

`matched_by` explains each hit: `keyword` (full-text), `semantic` (embedding similarity, see
`similarity`) and `concept` (the query means a KYC concept, listed in `concepts`, and the
document's **title** names a document type that satisfies it). `score` runs from 0 to 1. See
[How the search works](search.md).

### Find a client by email domain

```bash
curl -H "X-API-Key: $KEY" "http://localhost:8000/search?q=WealthManagement&type=client"
```

```json
[
  {
    "type": "client",
    "score": 1.0,
    "matched_fields": ["email"],
    "client": {
      "id": "…",
      "first_name": "John",
      "last_name": "Doe",
      "email": "john.doe@wealthmanagement.com",
      "description": "Retired surgeon focused on capital preservation and estate planning.",
      "social_links": ["https://www.linkedin.com/in/johndoe"],
      "created_at": "…"
    }
  }
]
```

### More queries

| Query | Result |
|---|---|
| `/search?q=Jhon%20Doe&type=client` | John Doe (fuzzy trigram match) |
| `/search?q=müller` | Zoë Müller (case-insensitive, Unicode) |
| `/search?q=identity%20document` | Passport copy (semantic + concept) |
| `/search?q=rebalanced` | Investment Policy Statement (`keyword`, stemming) |
| `/search?q=pension%20planning&type=document` | Retirement meeting notes first |
| `/search?q=xqzvkw` | `[]` (nothing relevant, nothing returned) |

### Uploading a document

```bash
curl -i -X POST http://localhost:8000/clients/<client-id>/documents \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"title":"Payslip October 2026","content":"Monthly gross salary EUR 7,500 ..."}'
```

Returns `201 Created` with `"status": "pending"` and `Location: /documents/{id}`. The worker
processes it within seconds; follow it with:

```bash
curl -H "X-API-Key: $KEY" http://localhost:8000/documents/<document-id>
```

`status` becomes `ready` (with a `summary`), or `failed` if processing failed after retries, in
which case upload the document again. Keyword search finds the document immediately; search by
meaning and by concept follow once it is `ready`.

---

## Endpoints

| Method | Path | Description | Success | Errors |
|---|---|---|---|---|
| `POST` | `/clients` | Create a client owned by you | `201` + `Location` | `401`, `409` you already have this email, `422` |
| `GET` | `/clients/{id}` | One of your clients | `200` | `401`, `404` not your client |
| `POST` | `/clients/{id}/documents` | Upload a document for one of your clients (queued for processing) | `201` + `Location` | `401`, `404` not your client, `422` |
| `GET` | `/documents/{id}` | One of your documents, with its processing `status` | `200` | `401`, `404` not your document |
| `GET` | `/search` | Search your clients and documents | `200` | `401`, `422` |
| `GET` | `/health/live` | Liveness probe | `200` | |
| `GET` | `/health/ready` | Readiness: `503` only if the database is down; queue state is reported | `200` | `503` |
| `GET` | `/metrics` | Prometheus metrics | `200` | |

The five API endpoints require an **`X-API-Key`** header (`401` with
`WWW-Authenticate: ApiKey` if it is missing, wrong or disabled); see
[Authentication and advisors](security.md#authentication-and-advisors). Health and metrics need no key.
All API endpoints are **rate limited** per advisor, and per client IP also without a valid key
(`429` with a `Retry-After` header). Every response, including unexpected `500` errors, has an
`X-Request-ID` header (yours is reused if you send a valid one: letters, digits, `.`, `_`, `-`,
max 64 characters). Errors have the body `{"detail": ...}`. If the database is too slow or
unavailable, any endpoint answers `503` with `Retry-After: 5` (see
[Database protections](operations.md#database-protections)). Request bodies over 2 MB
(`MAX_REQUEST_BODY_BYTES`) are rejected with `413` before they are read. Text containing NUL
characters is rejected with `422` (Postgres cannot store it).

### `GET /search`

| Parameter | Required | Description |
|---|---|---|
| `q` | yes | Search text, 1-500 characters, not blank |
| `type` | no | `client` or `document`; omit to search both |
| `limit` | no | Page size, 1-100, default 20 |
| `offset` | no | Results to skip, default 0, max 1000 |

When more results may exist, the response has a header
`Link: <…/search?q=…&limit=20&offset=20>; rel="next"`. The body stays a plain JSON array, as in
the provided spec. Every page is computed from the same top 100 candidates per method
(`SEARCH_CANDIDATE_DEPTH`), so pages within the first 100 results never overlap or skip items;
deeper pages are best effort.

Result items have a `type` field:

* `client`: `score`, `matched_fields` (`name`, `email`, `description`), `client`.
* `document`: `score`, `matched_by` (`keyword` / `semantic` / `concept`), `similarity`
  (best chunk, or `null`), `concepts`, `snippet`, `document` (`id`, `client_id`, `title`,
  `summary`, `status`, `created_at`; the full `content` is not repeated in search results).

### Document `status`

| Status | Meaning |
|---|---|
| `pending` | Stored and queued. Keyword search already works. |
| `processing` | A worker is chunking, embedding and summarising it. |
| `ready` | Fully searchable, `summary` filled, `processed_at` set. |
| `failed` | Processing failed after 3 retries (10 s, 30 s, 90 s apart). |

### Changes compared to the provided spec

* `request_body` in the spec is written `requestBody` in real OpenAPI 3.1; the generated spec
  uses the correct name.
* Responses add `created_at` to `Client`, and `summary`, `status`, `processed_at` to `Document`.
* `/search` returns typed results and supports `type`, `limit`, `offset`.
* Added `GET /clients/{id}` and `GET /documents/{id}`. Creating a client or uploading a
  document returns a `Location` header pointing to them (REST convention). The document
  endpoint is also how clients see whether background processing succeeded (`ready`) or
  `failed`. Health checks and metrics are there for operations.
* All endpoints require an API key (`X-API-Key`); data is scoped to the advisor it belongs to.
* A client email is unique per advisor (case-insensitive); the domain may be stored
  lower-cased.
* An unknown, malformed or **another advisor's** client id in `POST /clients/{id}/documents`
  returns `404` (not `403`, so the response does not reveal that the client exists). Request
  bodies reject unknown fields (`422`).
