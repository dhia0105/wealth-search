"""Background worker: processes uploaded documents from the Redis queue.

Run with:  python -m app.worker
"""

import logging
import uuid
from dataclasses import dataclass

from prometheus_client import start_http_server
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db import create_db_engine, create_session_factory
from app.observability import configure_logging, request_id_var, setup_tracing, tracing_enabled
from app.services.embeddings import (
    Embedder,
    SentenceTransformerEmbedder,
    configure_torch_threads,
)
from app.services.ingestion import ingest_document
from app.services.summarizer import Summarizer, build_summarizer

logger = logging.getLogger(__name__)


@dataclass
class WorkerContext:
    session_factory: sessionmaker[Session]
    embedder: Embedder
    summarizer: Summarizer
    settings: Settings


# Loaded once per worker process; the embedding model takes seconds to load.
_context: WorkerContext | None = None


def set_context(context: WorkerContext) -> None:
    global _context
    _context = context


def build_context(settings: Settings) -> WorkerContext:
    engine = create_db_engine(settings)
    if tracing_enabled():
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

        SQLAlchemyInstrumentor().instrument(engine=engine)
    # One job at a time per worker process, so the model may use all available CPUs.
    configure_torch_threads(settings.torch_num_threads, concurrent_inferences=1)
    embedder = SentenceTransformerEmbedder(
        settings.embedding_model,
        query_prefix=settings.embedding_query_prefix,
        document_prefix=settings.embedding_document_prefix,
    )
    return WorkerContext(
        session_factory=create_session_factory(engine),
        embedder=embedder,
        summarizer=build_summarizer(settings, embedder),
        settings=settings,
    )


def ingest_document_job(document_id: str) -> str:
    """RQ job entry point (referenced by name in RQIngestionQueue)."""
    from opentelemetry import trace
    from rq import get_current_job

    if _context is None:
        raise RuntimeError("Worker context not initialised")
    job = get_current_job()
    # Logs in the worker carry the request ID of the upload that created the job.
    request_id = job.meta.get("request_id") if job else None
    token = request_id_var.set(request_id)
    final_attempt = job is None or not job.retries_left
    try:
        with trace.get_tracer(__name__).start_as_current_span(
            "ingest_document",
            attributes={"document.id": document_id, "request.id": request_id or ""},
        ):
            return ingest_document(
                _context.session_factory,
                uuid.UUID(document_id),
                _context.embedder,
                _context.summarizer,
                _context.settings,
                final_attempt=final_attempt,
            )
    finally:
        request_id_var.reset(token)


def main() -> None:
    from redis import Redis
    from rq.worker import SimpleWorker

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if tracing_enabled():
        setup_tracing("wealth-search-worker")
    set_context(build_context(settings))
    # Always on: it is also what the container healthcheck probes.
    start_http_server(settings.worker_metrics_port)

    # SimpleWorker runs jobs in this process instead of forking one per job, so the model
    # loaded above is reused (forking after PyTorch has started threads is also unsafe).
    worker = SimpleWorker(
        [settings.ingestion_queue_name], connection=Redis.from_url(settings.redis_url)
    )
    logger.info("Worker started", extra={"queue": settings.ingestion_queue_name})
    worker.work(with_scheduler=True)


if __name__ == "__main__":
    # `python -m app.worker` runs this file as `__main__`, but RQ imports the job as
    # `app.worker.ingest_document_job`: a second copy of the module. Run main() in that copy so
    # the job sees the context it sets.
    from app import worker

    worker.main()
