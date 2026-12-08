# Security and data protection

## Authentication and advisors

An **advisor** is a user of the API: a row in the `advisors` table (email, name, hashed API
key). Every client and every document belongs to exactly one advisor:

```
advisors (id, email, name, api_key_hash, disabled_at)
   │ 1
   │ n
clients (id, advisor_id, first_name, last_name, email, ...)        unique (advisor_id, lower(email))
   │ 1
   │ n
documents (id, client_id, advisor_id, title, content, status, ...)
           └─ foreign key (client_id, advisor_id) → clients (id, advisor_id)
```

* **Ownership is stored in the database and kept consistent by it.** Clients and documents
  reference the advisor by id (stable even if the advisor's email changes; the email lives
  in `advisors`). The composite foreign key on `documents` makes it impossible for a document
  to belong to a different advisor than its client.
* **Who can read what is enforced by the application, not by the database.** Every query
  filters on the calling advisor: `POST /clients` assigns the client to the caller; you can
  only read your own clients and documents and only add documents to your own clients
  (another advisor's client or document returns `404`, like one that does not exist); every
  part of `/search` (client match, vector search, keyword search, concept search, loading
  results) filters on the advisor. Isolation tests cover each endpoint and each search
  method. A new query that forgot the filter would leak data; Postgres Row-Level Security
  would make the database refuse such reads too (listed under next steps in the README). With pgvector 0.8+ the vector search uses iterative index scans, so the
  index keeps searching until it finds enough of the advisor's own chunks. This is still
  bounded (pgvector's `hnsw.max_scan_tuples`, 20,000 by default): an advisor who owns a tiny
  share of a very large database can get fewer meaning-based matches. Keyword and client
  matches are not affected.
* **API keys** look like `ws_…` (256 bits of randomness). Only their SHA-256 hash is stored, so
  a database leak does not reveal usable keys and a lost key cannot be recovered, only
  replaced. A plain hash is enough because random keys cannot be guessed like passwords.
* **Advisors are managed from the command line**, not over HTTP (the API is kept to the
  assignment's endpoints):

  ```bash
  docker compose exec api python -m app.admin create-advisor --email jane@firm.com --name "Jane"
  docker compose exec api python -m app.admin rotate-key --email jane@firm.com   # new key, old one stops working
  docker compose exec api python -m app.admin disable --email jane@firm.com     # all requests get 401
  docker compose exec api python -m app.admin enable --email jane@firm.com      # undo disable
  ```

  The key is printed once on stdout. A disabled advisor cannot get a new key until enabled
  again, so a routine key rotation never re-opens an off-boarded account. These actions are
  written to the audit log.
* **Failed authentication** is logged (with IP and request ID, never the key), so a leaked or
  revoked key being used shows up in the logs; repeated attempts are rate limited per IP
  (the limit checked before authentication).
* **Audit**: API actions record the advisor who made the request; background jobs (processing,
  retention) and admin commands record the advisor who owns the affected data. Who ran an
  admin command is not recorded (they run on the server, outside the API).
* **Moving a client to another advisor** (e.g. when an advisor leaves) is one statement:
  `UPDATE clients SET advisor_id = … WHERE id = …`; its documents follow automatically
  (`ON UPDATE CASCADE`).

## Data protection

Client documents (passports, bank statements) are personal data.

* **Right to erasure**: not exposed as an endpoint (the API is kept to the assignment's
  endpoints). The schema supports it: deleting a row from `clients` cascades to the client's
  documents, chunks and embeddings. A `DELETE /clients/{id}` endpoint (or an admin command) is
  listed under next steps.
* **Retention**: `DOCUMENT_RETENTION_DAYS` makes the maintenance service delete documents older
  than that, in batches. Off by default.
* **Audit log** (append-only: the app's database user cannot update or delete entries): the
  `audit_events` table records which advisor did what, when, with the request ID:
  `client.created`, `client.read`, `document.created`, `document.read`, `document.ingested`,
  `document.ingestion_failed`, `document.expired`, `advisor.created/key_rotated/disabled/enabled`
  and `search.performed`.
  * **Searches** are audited with the IDs of the clients and documents returned (plus type,
    limit, offset, result count), so "who saw client X" can be answered for searches too.
    The search text itself is **never stored**: it can contain personal data.
  * **Client IPs are pseudonymised**: stored as a keyed hash (HMAC-SHA256 with
    `AUDIT_IP_KEY`). The same IP always gives the same value, so activity from one address
    can be correlated, but the address cannot be read back without the key. Without a key,
    no IP is stored at all.
  * Entries hold **IDs only, never names, emails, document text or search queries**, so they
    can be kept after a client is erased.
  * **Growth**: the table only grows (one row per search, read and upload); see
    [Audit log size and retention](operations.md#audit-log-size-and-retention) for the
    partitioning and expiry plan.
* **No personal data in logs**: access logs omit query strings; application logs use IDs; SQL
  errors never include bound values (`hide_parameters`).
* **Encryption in transit**: add `?sslmode=require` (or `verify-full`) to `DATABASE_URL` and use
  `rediss://` in `REDIS_URL` when the database/Redis are not on the same private network.
* **No default passwords**: Docker Compose refuses to start unless `POSTGRES_PASSWORD`,
  `APP_DB_PASSWORD` and `REDIS_PASSWORD` are set (`.env.example` has local-development
  values). Redis requires its password (`requirepass`), so the job queue and rate-limit
  counters are not open to anything else on the network.
  **Use URL-safe characters only** (letters, digits, `-`, `_`), e.g.
  `python -c "import secrets; print(secrets.token_urlsafe(32))"`: Compose puts the passwords
  inside `DATABASE_URL` and `REDIS_URL`, where `@`, `/`, `:` or `%` would break the URL. Set
  `DATABASE_URL` / `REDIS_URL` yourself (with the password percent-encoded) to use other
  characters.
* **Encryption at rest**: done by the infrastructure, not the app: a managed Postgres with
  storage encryption (e.g. Azure Database for PostgreSQL, AWS RDS) or encrypted volumes, and
  encrypted backups. App-level encryption of document text was deliberately **not** used: it
  would break keyword search, and the embeddings are derived from the text anyway, so they
  would need the same protection.
