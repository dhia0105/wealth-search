import logging

from fastapi import APIRouter, HTTPException, Response, status
from sqlalchemy.exc import IntegrityError

from app.audit import record_audit
from app.auth import CurrentAdvisor
from app.db import violated_constraint
from app.deps import IngestionQueueDep, SessionDep, get_client_or_404, get_document_or_404
from app.models import Document
from app.schemas import DocumentCreate, DocumentOut, ErrorResponse
from app.services.documents import create_document
from app.services.ingestion import QueueUnavailableError

logger = logging.getLogger(__name__)
router = APIRouter(tags=["documents"])

# Foreign keys from documents to clients (see migrations).
CLIENT_FOREIGN_KEYS = {"documents_client_id_fkey", "fk_documents_client_advisor"}


@router.post(
    "/clients/{client_id}/documents",
    status_code=status.HTTP_201_CREATED,
    response_model=DocumentOut,
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
        404: {"model": ErrorResponse, "description": "No such client among yours"},
    },
    description=(
        "Stores the document for one of your clients and queues it for processing. The "
        'response has `status: "pending"` and a `Location` header: follow the processing '
        "with `GET /documents/{id}`. Keyword search finds it immediately; search by meaning "
        "and by concept, and the summary, follow once it is `ready`."
    ),
)
def add_document(
    client_id: str,
    payload: DocumentCreate,
    session: SessionDep,
    queue: IngestionQueueDep,
    advisor: CurrentAdvisor,
    response: Response,
) -> Document:
    client = get_client_or_404(session, client_id, advisor.id)
    try:
        document = create_document(session, client, payload)
    except IntegrityError as error:
        session.rollback()
        if violated_constraint(error) not in CLIENT_FOREIGN_KEYS:
            raise  # any other violation is a bug: logged and returned as 500
        # The client was deleted between the check and the insert.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client not found") from None

    try:
        queue.enqueue(document.id)
    except QueueUnavailableError:
        # The document is saved as 'pending'; the maintenance job re-queues it later.
        logger.exception("Could not queue document", extra={"document_id": str(document.id)})

    session.refresh(document)  # inline mode has already processed it
    response.headers["Location"] = f"/documents/{document.id}"
    return document


@router.get(
    "/documents/{document_id}",
    response_model=DocumentOut,
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
        404: {"model": ErrorResponse, "description": "No such document among yours"},
    },
    summary="Get a document and its processing status",
    description=(
        "`status` shows where the upload is: `pending` (queued), `processing`, `ready` "
        "(fully searchable, `summary` filled) or `failed` (processing failed after retries; "
        "upload the document again)."
    ),
)
def get_document(document_id: str, session: SessionDep, advisor: CurrentAdvisor) -> Document:
    document = get_document_or_404(session, document_id, advisor.id)
    record_audit(session, "document.read", "document", document.id, advisor_id=advisor.id)
    session.commit()
    return document
