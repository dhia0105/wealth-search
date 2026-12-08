"""Periodic housekeeping: re-queue stuck uploads and delete documents past retention.

Run with:  python -m app.maintenance          (loop forever)
           python -m app.maintenance --once   (single pass, e.g. from a cron job)
"""

import argparse
import logging
import time
from datetime import timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.audit import record_audit
from app.config import get_settings
from app.db import create_db_engine, create_session_factory
from app.models import Document, DocumentStatus
from app.observability import configure_logging
from app.services.ingestion import IngestionQueue, QueueUnavailableError, RQIngestionQueue

logger = logging.getLogger(__name__)

_RETENTION_BATCH_SIZE = 500


def requeue_stuck_documents(
    session_factory: sessionmaker[Session], queue: IngestionQueue, stale_after: timedelta
) -> int:
    """Re-queue documents that stayed pending/processing too long (lost job, crashed worker).

    One document at a time: if the queue fails, the remaining documents are untouched and
    picked up by the next run. A document whose job is still waiting or running (e.g. a long
    backlog) is not queued twice: the queue keeps one job per document. After a worker crash
    RQ may report the job as running until it cleans up abandoned jobs; the document is then
    re-queued by a later run.
    """
    stale = (
        Document.status.in_([DocumentStatus.PENDING, DocumentStatus.PROCESSING]),
        Document.updated_at < func.now() - stale_after,
    )
    with session_factory() as session:
        candidates = session.scalars(select(Document.id).where(*stale)).all()

    requeued = 0
    for document_id in candidates:
        with session_factory() as session:
            reset = session.execute(
                update(Document)
                .where(Document.id == document_id, *stale)
                .values(status=DocumentStatus.PENDING, updated_at=func.now())
                .returning(Document.id)
            ).first()
            session.commit()
        if reset is not None:
            queue.enqueue(document_id)
            requeued += 1
    return requeued


def apply_retention(session_factory: sessionmaker[Session], retention_days: int) -> int:
    """Delete documents older than the retention period, in batches."""
    total = 0
    cutoff = func.now() - timedelta(days=retention_days)
    while True:
        with session_factory() as session:
            batch = (
                select(Document.id)
                .where(Document.created_at < cutoff)
                .limit(_RETENTION_BATCH_SIZE)
                .scalar_subquery()
            )
            deleted = session.execute(
                delete(Document)
                .where(Document.id.in_(batch))
                .returning(Document.id, Document.advisor_id)
            ).all()
            for document_id, advisor_id in deleted:
                record_audit(
                    session,
                    "document.expired",
                    "document",
                    document_id,
                    advisor_id=advisor_id,
                    retention_days=retention_days,
                )
            session.commit()
        total += len(deleted)
        if len(deleted) < _RETENTION_BATCH_SIZE:
            return total


def run_once(session_factory: sessionmaker[Session], queue: IngestionQueue) -> None:
    settings = get_settings()
    try:
        requeued = requeue_stuck_documents(
            session_factory, queue, timedelta(minutes=settings.ingestion_stale_after_minutes)
        )
        if requeued:
            logger.warning("Re-queued stuck documents", extra={"count": requeued})
    except QueueUnavailableError:
        logger.exception("Queue unavailable, will retry on the next run")

    if settings.document_retention_days is not None:
        expired = apply_retention(session_factory, settings.document_retention_days)
        if expired:
            logger.info("Deleted expired documents", extra={"count": expired})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run a single pass and exit")
    args = parser.parse_args()

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    session_factory = create_session_factory(create_db_engine(settings))
    queue = RQIngestionQueue.from_url(settings)

    while True:
        try:
            run_once(session_factory, queue)
        except Exception:
            logger.exception("Maintenance run failed")
            if args.once:
                raise
        if args.once:
            return
        time.sleep(settings.maintenance_interval_seconds)


if __name__ == "__main__":
    main()
