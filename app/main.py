import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio.to_thread
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.bodylimit import BodySizeLimitMiddleware
from app.config import Settings, get_settings
from app.db import create_db_engine, create_session_factory
from app.models import EMBEDDING_DIM
from app.observability import (
    RequestContextMiddleware,
    configure_logging,
    is_probe_request,
    setup_tracing,
    tracing_enabled,
)
from app.ratelimit import RateLimiter, enforce_rate_limit
from app.routers import clients, documents, health, search
from app.services.concepts import ConceptExpander, load_concepts
from app.services.embeddings import (
    ConcurrencyLimitedEmbedder,
    SentenceTransformerEmbedder,
    configure_torch_threads,
)
from app.services.ingestion import IngestionQueue, InlineIngestionQueue, RQIngestionQueue
from app.services.summarizer import build_summarizer

logger = logging.getLogger(__name__)

API_DESCRIPTION = """
Search API across advisor clients and their documents.

* **Clients** are matched on name, email and description (substring and fuzzy match).
* **Documents** are matched by meaning (vector embeddings) and by keywords (full-text search),
  so `address proof` also finds a *utility bill*.
* Uploaded documents are processed in the background (chunking, embeddings, summary);
  follow progress with the document `status`.
"""


def _rate_limiters(settings: Settings) -> tuple[RateLimiter | None, RateLimiter | None]:
    """(per client IP, per advisor)"""
    if not settings.rate_limit_enabled:
        return None, None
    storage_uri = settings.rate_limit_storage_uri or (
        settings.redis_url if settings.ingestion_mode == "queue" else "memory://"
    )
    return (
        RateLimiter(settings.rate_limit, storage_uri, scope="ip"),
        RateLimiter(settings.advisor_rate_limit, storage_uri, scope="advisor"),
    )


async def _database_unavailable(request: Request, exc: Exception) -> JSONResponse:
    # Statement timeout, no free pooled connection, or the database is unreachable.
    logger.warning("Database unavailable or too slow", exc_info=exc)
    return JSONResponse(
        {"detail": "The database is busy or unavailable, try again shortly"},
        status_code=503,
        headers={"Retry-After": "5"},
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level, settings.log_format)
        engine = create_db_engine(settings)
        # Sync endpoints run in this thread pool; one thread per pooled DB connection, so a
        # burst of requests queues here instead of piling up waiting for connections.
        threads = settings.db_pool_size + settings.db_max_overflow
        anyio.to_thread.current_default_thread_limiter().total_tokens = threads
        if tracing_enabled():
            from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

            SQLAlchemyInstrumentor().instrument(engine=engine)

        torch_threads = configure_torch_threads(
            settings.torch_num_threads, settings.embedding_max_concurrency
        )
        embedder = ConcurrencyLimitedEmbedder(
            SentenceTransformerEmbedder(
                settings.embedding_model,
                query_prefix=settings.embedding_query_prefix,
                document_prefix=settings.embedding_document_prefix,
            ),
            settings.embedding_max_concurrency,
        )
        if embedder.dim != EMBEDDING_DIM:
            raise RuntimeError(
                f"Embedding model '{settings.embedding_model}' produces {embedder.dim}-dim "
                f"vectors but the database expects {EMBEDDING_DIM}"
            )
        session_factory = create_session_factory(engine)
        concepts = ConceptExpander(
            load_concepts(settings.concepts_file), embedder, settings.concept_min_similarity
        )

        queue: IngestionQueue
        if settings.ingestion_mode == "queue":
            queue = RQIngestionQueue.from_url(settings)
        else:
            queue = InlineIngestionQueue(
                session_factory, embedder, build_summarizer(settings, embedder), settings
            )

        app.state.settings = settings
        app.state.session_factory = session_factory
        app.state.embedder = embedder
        app.state.concepts = concepts
        app.state.ingestion_queue = queue
        app.state.rate_limiter, app.state.advisor_rate_limiter = _rate_limiters(settings)
        logger.info(
            "API started",
            extra={
                "embedding_model": settings.embedding_model,
                "ingestion_mode": settings.ingestion_mode,
                "request_threads": threads,
                "torch_threads": torch_threads,
            },
        )
        yield
        engine.dispose()

    if tracing_enabled():
        setup_tracing("wealth-search-api")
    app = FastAPI(
        title="Wealth Search API",
        version="1.1.0",
        description=API_DESCRIPTION,
        lifespan=lifespan,
        # FastAPI's built-in OpenTelemetry spans; metrics are exposed via Prometheus instead.
        telemetry={"metrics": False, "logs": False, "exclude": is_probe_request},
    )
    # Added first = runs inside RequestContextMiddleware, so a 413 still gets a request ID.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_body_bytes)
    app.add_middleware(RequestContextMiddleware, audit_ip_key=settings.audit_ip_key)
    app.add_exception_handler(OperationalError, _database_unavailable)
    app.add_exception_handler(PoolTimeoutError, _database_unavailable)

    rate_limited = [Depends(enforce_rate_limit)]
    app.include_router(clients.router, dependencies=rate_limited)
    app.include_router(documents.router, dependencies=rate_limited)
    app.include_router(search.router, dependencies=rate_limited)
    app.include_router(health.router)
    return app


app = create_app()
