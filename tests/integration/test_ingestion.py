"""Background ingestion: the RQ worker path, failures, retries and stuck-job recovery."""

import uuid
from datetime import timedelta

import fakeredis
import pytest
from rq import Queue
from rq.job import Job, JobStatus
from rq.worker import SimpleWorker
from sqlalchemy import text

from app import worker as worker_module
from app.maintenance import requeue_stuck_documents
from app.models import Client
from app.schemas import DocumentCreate
from app.services.documents import create_document
from app.services.ingestion import (
    QueueUnavailableError,
    RQIngestionQueue,
    ingest_document,
    job_id_for,
)
from app.services.summarizer import ExtractiveSummarizer
from tests.integration.helpers import create_client


class FailingSummarizer:
    def summarize(self, title: str, content: str) -> str:
        raise RuntimeError("summariser exploded")


class RecordingQueue:
    def __init__(self) -> None:
        self.enqueued: list[uuid.UUID] = []

    def enqueue(self, document_id: uuid.UUID) -> None:
        self.enqueued.append(document_id)

    def is_healthy(self) -> bool:
        return True


@pytest.fixture
def pending_document(api):
    client = create_client(api)
    with api.app.state.session_factory() as session:
        document = create_document(
            session,
            session.get(Client, uuid.UUID(client["id"])),
            DocumentCreate(title="Utility bill", content="Electricity bill. Amount due $120."),
        )
    assert document.status == "pending"
    return document


def _status(db_engine, document_id) -> dict:
    with db_engine.connect() as conn:
        row = (
            conn.execute(
                text("SELECT status, summary FROM documents WHERE id = :id"), {"id": document_id}
            )
            .mappings()
            .one()
        )
    return dict(row)


def test_rq_worker_processes_queued_document(api, pending_document, db_engine):
    state = api.app.state
    settings = state.settings.model_copy(update={"ingestion_max_retries": 0})
    redis = fakeredis.FakeRedis()
    RQIngestionQueue(redis, settings).enqueue(pending_document.id)
    worker_module.set_context(
        worker_module.WorkerContext(
            state.session_factory, state.embedder, ExtractiveSummarizer(state.embedder), settings
        )
    )

    SimpleWorker([settings.ingestion_queue_name], connection=redis).work(burst=True)

    document = _status(db_engine, pending_document.id)
    assert document["status"] == "ready"
    assert document["summary"]
    hits = api.get("/search", params={"q": "electricity", "type": "document"}).json()
    assert [h["document"]["id"] for h in hits] == [str(pending_document.id)]


def test_final_failure_marks_document_failed(api, pending_document, db_engine):
    state = api.app.state
    with pytest.raises(RuntimeError):
        ingest_document(
            state.session_factory,
            pending_document.id,
            state.embedder,
            FailingSummarizer(),
            state.settings,
            final_attempt=True,
        )
    document = _status(db_engine, pending_document.id)
    assert document["status"] == "failed"
    # The advisor sees the failure through the API.
    assert api.get(f"/documents/{pending_document.id}").json()["status"] == "failed"
    with db_engine.connect() as conn:
        error = conn.scalar(
            text("SELECT ingestion_error FROM documents WHERE id = :id"),
            {"id": pending_document.id},
        )
        actions = conn.scalars(
            text("SELECT action FROM audit_events WHERE resource_id = :id"),
            {"id": pending_document.id},
        ).all()
    # Only the exception class is stored: messages can contain document text.
    assert error == "RuntimeError"
    assert "document.ingestion_failed" in actions


def test_failure_with_retries_left_returns_document_to_pending(api, pending_document, db_engine):
    state = api.app.state
    with pytest.raises(RuntimeError):
        ingest_document(
            state.session_factory,
            pending_document.id,
            state.embedder,
            FailingSummarizer(),
            state.settings,
            final_attempt=False,
        )
    assert _status(db_engine, pending_document.id)["status"] == "pending"


def test_processing_twice_is_a_no_op(api, pending_document):
    state = api.app.state
    summarizer = ExtractiveSummarizer(state.embedder)
    args = (state.session_factory, pending_document.id, state.embedder, summarizer, state.settings)
    assert ingest_document(*args) == "ready"
    assert ingest_document(*args) == "skipped"


def test_upload_succeeds_when_queue_is_down(api):
    class DownQueue(RecordingQueue):
        def enqueue(self, document_id):
            raise QueueUnavailableError("redis down")

    original = api.app.state.ingestion_queue
    api.app.state.ingestion_queue = DownQueue()
    try:
        client = create_client(api)
        response = api.post(
            f"/clients/{client['id']}/documents", json={"title": "t", "content": "c"}
        )
    finally:
        api.app.state.ingestion_queue = original
    assert response.status_code == 201
    assert response.json()["status"] == "pending"


def test_stuck_documents_are_requeued(api, pending_document, db_engine):
    queue = RecordingQueue()
    session_factory = api.app.state.session_factory
    assert requeue_stuck_documents(session_factory, queue, timedelta(minutes=15)) == 0

    with db_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET status = 'processing', updated_at = now() - :age "
                "WHERE id = :id"
            ),
            {"age": timedelta(hours=1), "id": pending_document.id},
        )
    assert requeue_stuck_documents(session_factory, queue, timedelta(minutes=15)) == 1
    assert queue.enqueued == [pending_document.id]
    assert _status(db_engine, pending_document.id)["status"] == "pending"


def test_queue_keeps_one_job_per_document(api, pending_document):
    settings = api.app.state.settings
    redis = fakeredis.FakeRedis()
    queue = RQIngestionQueue(redis, settings)

    for _ in range(3):  # e.g. maintenance re-queuing while the job is still waiting
        queue.enqueue(pending_document.id)
    rq_queue = Queue(settings.ingestion_queue_name, connection=redis)
    assert rq_queue.job_ids == [job_id_for(pending_document.id)]

    # Once the job is no longer active (here: finished), the document can be queued again.
    Job.fetch(job_id_for(pending_document.id), connection=redis).set_status(JobStatus.FINISHED)
    rq_queue.remove(job_id_for(pending_document.id))
    queue.enqueue(pending_document.id)
    assert rq_queue.job_ids == [job_id_for(pending_document.id)]
