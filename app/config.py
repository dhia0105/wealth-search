from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # env_ignore_empty: "DOCUMENT_RETENTION_DAYS=" in .env means "use the default".
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    database_url: str = "postgresql+psycopg://wealth:wealth@localhost:5432/wealth"
    redis_url: str = "redis://localhost:6379/0"

    # Connections per process. The API runs at most pool_size + max_overflow requests at once
    # (its thread pool is sized to match), so requests never wait for a connection forever.
    db_pool_size: int = 10
    db_max_overflow: int = 5
    db_pool_timeout_seconds: float = 10.0
    # Postgres cancels statements that run longer (the API answers 503).
    db_statement_timeout_ms: int = 5000

    # Restricted database user created by `python -m app.migrate` (migrate service only).
    app_db_user: str = "wealth_app"
    app_db_password: str | None = None

    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"
    metrics_enabled: bool = True
    worker_metrics_port: int = 9100

    embedding_model: str = "sentence-transformers/all-MiniLM-L6-v2"
    embedding_query_prefix: str = ""
    embedding_document_prefix: str = ""
    # Embeddings computed at the same time per API process; more requests wait their turn.
    embedding_max_concurrency: int = 2
    # PyTorch CPU threads per process. Default: available CPUs / embedding_max_concurrency.
    torch_num_threads: int | None = None

    chunk_max_tokens: int = 200
    chunk_overlap_tokens: int = 40

    # Calibrated on eval/relevance.json with `python -m scripts.evaluate threshold`.
    semantic_min_similarity: float = 0.25
    concept_min_similarity: float = 0.70
    # Similarity between a document TITLE and a document-type phrase ("utility bill").
    concept_document_min_similarity: float = 0.60
    concepts_file: str | None = None
    client_min_word_similarity: float = 0.4
    rrf_k: int = 60
    search_max_offset: int = 1000
    # Candidates per ranking before fusion; pages within this depth are mutually consistent.
    search_candidate_depth: int = 100

    summary_max_sentences: int = 3
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 15.0

    # "queue": a separate worker processes uploads (production).
    # "inline": uploads are processed inside the API request (tests, local dev without Redis).
    ingestion_mode: Literal["queue", "inline"] = "queue"
    ingestion_queue_name: str = "ingestion"
    ingestion_job_timeout_seconds: int = 600
    ingestion_max_retries: int = 3
    # Must be longer than the job timeout, or a slow job could be started twice.
    ingestion_stale_after_minutes: int = 15

    # Secret for pseudonymising client IPs in the audit log (HMAC-SHA256). Without it, no IP
    # is stored. Generate one with: python -c "import secrets; print(secrets.token_hex(32))"
    audit_ip_key: str | None = None
    # Requests with a larger body are rejected with 413 before they are read.
    max_request_body_bytes: int = 2_000_000

    document_retention_days: int | None = None
    maintenance_interval_seconds: int = 300

    rate_limit_enabled: bool = True
    # Per client IP, checked before authentication. Higher than the per-advisor limit because
    # several advisors may share one office IP (NAT, VPN).
    rate_limit: str = "600/minute"
    advisor_rate_limit: str = "120/minute"
    # Defaults to redis_url in queue mode (shared across API workers), else in-memory.
    rate_limit_storage_uri: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
