"""Turning an uploaded document into searchable chunks: chunk -> embed -> summarise -> store.

Runs in the worker process (queue mode) or inside the API request (inline mode).
"""

import contextlib
import logging
import time
import uuid
from typing import TYPE_CHECKING, Protocol

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.audit import record_audit
from app.config import Settings
from app.models import Document, DocumentChunk, DocumentStatus
from app.observability import INGESTION_DURATION, INGESTION_JOBS, request_id_var
from app.services.embeddings import Embedder
from app.services.summarizer import Summarizer
from app.services.text import chunk_text

if TYPE_CHECKING:
    from redis import Redis

logger = logging.getLogger(__name__)

_MIN_CHUNK_TOKENS = 32
# Short timeouts: an unreachable Redis must fail fast instead of blocking API threads.
_REDIS_TIMEOUTS = {"socket_connect_timeout": 2, "socket_timeout": 5}


class QueueUnavailableError(Exception):
    pass


class IngestionQueue(Protocol):
    def enqueue(self, document_id: uuid.UUID) -> None: ...

    def is_healthy(self) -> bool: ...


def chunk_budget(title: str, embedder: Embedder, settings: Settings) -> int:
    """Tokens available for chunk text once the title prefix is accounted for."""
    available = embedder.max_tokens - embedder.count_tokens(f"{title}\n")
    return max(min(settings.chunk_max_tokens, available), _MIN_CHUNK_TOKENS)


def ingest_document(
    session_factory: sessionmaker[Session],
    document_id: uuid.UUID,
    embedder: Embedder,
    summarizer: Summarizer,
    settings: Settings,
    *,
    final_attempt: bool = True,
) -> str:
    """Process one document. Safe to run twice: only a 'pending' document is claimed.

    Returns "ready" or "skipped". Raises on failure, after recording the failure; on the
    final attempt the document becomes 'failed', otherwise it goes back to 'pending'.
    """
    with session_factory() as session:
        claimed = session.execute(
            update(Document)
            .where(Document.id == document_id, Document.status == DocumentStatus.PENDING)
            .values(status=DocumentStatus.PROCESSING, updated_at=func.now())
            .returning(Document.title, Document.content, Document.advisor_id)
        ).first()
        session.commit()
    if claimed is None:
        logger.info("Document is not pending, skipping", extra={"document_id": str(document_id)})
        return "skipped"

    title, content, advisor_id = claimed
    started = time.perf_counter()
    try:
        chunks = chunk_text(
            content,
            embedder.count_tokens,
            chunk_budget(title, embedder, settings),
            settings.chunk_overlap_tokens,
        )
        # Prefixing the title gives every chunk the document's context ("Utility bill: ...").
        # The title alone is embedded too: concept search matches on what a document is.
        title_vector, *vectors = embedder.embed_documents(
            [title, *(f"{title}\n{chunk}" for chunk in chunks)]
        )
        summary = summarizer.summarize(title, content)

        with session_factory() as session:
            # Locks the row: a concurrent DELETE waits, and a document deleted or reclaimed
            # in the meantime is left alone.
            still_ours = session.execute(
                select(Document.id)
                .where(Document.id == document_id, Document.status == DocumentStatus.PROCESSING)
                .with_for_update()
            ).first()
            if still_ours is None:
                return "skipped"
            session.execute(delete(DocumentChunk).where(DocumentChunk.document_id == document_id))
            session.add_all(
                DocumentChunk(document_id=document_id, chunk_index=i, text=chunk, embedding=vector)
                for i, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True))
            )
            session.execute(
                update(Document)
                .where(Document.id == document_id)
                .values(
                    status=DocumentStatus.READY,
                    summary=summary,
                    title_embedding=title_vector,
                    ingestion_error=None,
                    processed_at=func.now(),
                    updated_at=func.now(),
                )
            )
            record_audit(
                session,
                "document.ingested",
                "document",
                document_id,
                advisor_id=advisor_id,
                chunks=len(chunks),
            )
            session.commit()
    except Exception as exc:
        _record_failure(session_factory, document_id, advisor_id, exc, final_attempt)
        INGESTION_JOBS.labels("failed" if final_attempt else "retry").inc()
        logger.exception(
            "Document ingestion failed",
            extra={"document_id": str(document_id), "final_attempt": final_attempt},
        )
        raise

    duration = time.perf_counter() - started
    INGESTION_JOBS.labels("ready").inc()
    INGESTION_DURATION.observe(duration)
    logger.info(
        "Document ingested",
        extra={
            "document_id": str(document_id),
            "chunks": len(chunks),
            "duration_ms": round(duration * 1000, 1),
        },
    )
    return "ready"


def _record_failure(
    session_factory: sessionmaker[Session],
    document_id: uuid.UUID,
    advisor_id: uuid.UUID,
    exc: Exception,
    final_attempt: bool,
) -> None:
    status = DocumentStatus.FAILED if final_attempt else DocumentStatus.PENDING
    with session_factory() as session:
        session.execute(
            update(Document)
            .where(Document.id == document_id, Document.status == DocumentStatus.PROCESSING)
            .values(
                status=status,
                # Class name only: messages can contain document text. Details are in the logs.
                ingestion_error=type(exc).__name__,
                updated_at=func.now(),
            )
        )
        if final_attempt:
            record_audit(
                session,
                "document.ingestion_failed",
                "document",
                document_id,
                advisor_id=advisor_id,
            )
        session.commit()


class InlineIngestionQueue:
    """Processes the document immediately, in the caller's thread. No Redis needed."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        embedder: Embedder,
        summarizer: Summarizer,
        settings: Settings,
    ) -> None:
        self._session_factory = session_factory
        self._embedder = embedder
        self._summarizer = summarizer
        self._settings = settings

    def enqueue(self, document_id: uuid.UUID) -> None:
        # A failure is already recorded on the document as 'failed' and logged.
        with contextlib.suppress(Exception):
            ingest_document(
                self._session_factory,
                document_id,
                self._embedder,
                self._summarizer,
                self._settings,
            )

    def is_healthy(self) -> bool:
        return True


def job_id_for(document_id: uuid.UUID) -> str:
    return f"ingest-{document_id}"


class RQIngestionQueue:
    """Hands documents to the worker process through a Redis-backed RQ queue."""

    JOB_FUNCTION = "app.worker.ingest_document_job"

    def __init__(self, redis: "Redis", settings: Settings) -> None:
        from rq import Queue, Retry

        self._redis = redis
        self._queue = Queue(
            settings.ingestion_queue_name,
            connection=redis,
            default_timeout=settings.ingestion_job_timeout_seconds,
        )
        retries = settings.ingestion_max_retries
        # One interval per retry: 10 s, 30 s, 90 s, ... (capped at 10 minutes).
        intervals = [min(10 * 3**i, 600) for i in range(retries)]
        self._retry = Retry(max=retries, interval=intervals) if retries > 0 else None

    @classmethod
    def from_url(cls, settings: Settings) -> "RQIngestionQueue":
        from redis import Redis

        return cls(Redis.from_url(settings.redis_url, **_REDIS_TIMEOUTS), settings)

    def enqueue(self, document_id: uuid.UUID) -> None:
        """Queue the document unless a job for it is already waiting or running.

        One job ID per document means the maintenance service's re-queuing of a long backlog
        does not pile up duplicate jobs. A finished or failed job is simply replaced.
        """
        from redis.exceptions import RedisError

        job_id = job_id_for(document_id)
        try:
            if self._has_active_job(job_id):
                return
            self._queue.enqueue(
                self.JOB_FUNCTION,
                str(document_id),
                job_id=job_id,
                retry=self._retry,
                meta={"request_id": request_id_var.get()},
                description=f"ingest document {document_id}",
            )
        except RedisError as exc:
            raise QueueUnavailableError(str(exc)) from exc

    def _has_active_job(self, job_id: str) -> bool:
        from rq.exceptions import NoSuchJobError
        from rq.job import Job, JobStatus

        try:
            status = Job.fetch(job_id, connection=self._redis).get_status()
        except NoSuchJobError:
            return False
        return status in (
            JobStatus.QUEUED,
            JobStatus.SCHEDULED,
            JobStatus.STARTED,
            JobStatus.DEFERRED,
        )

    def is_healthy(self) -> bool:
        from redis.exceptions import RedisError

        try:
            return bool(self._redis.ping())
        except RedisError:
            return False
