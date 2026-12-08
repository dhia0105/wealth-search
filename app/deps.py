import uuid
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_session
from app.models import Client, Document
from app.services.embeddings import Embedder
from app.services.ingestion import IngestionQueue


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _embedder(request: Request) -> Embedder:
    return request.app.state.embedder


def _ingestion_queue(request: Request) -> IngestionQueue:
    return request.app.state.ingestion_queue


SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(_settings)]
EmbedderDep = Annotated[Embedder, Depends(_embedder)]
IngestionQueueDep = Annotated[IngestionQueue, Depends(_ingestion_queue)]


def _parse_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def get_client_or_404(session: Session, client_id: str, advisor_id: uuid.UUID) -> Client:
    """The advisor's own client, or 404 (also for another advisor's client: not 403, so the
    response does not reveal that the client exists)."""
    parsed = _parse_uuid(client_id)
    client = session.get(Client, parsed) if parsed else None
    if client is None or client.advisor_id != advisor_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Client not found")
    return client


def get_document_or_404(session: Session, document_id: str, advisor_id: uuid.UUID) -> Document:
    """The advisor's own document, or 404 (also for another advisor's document)."""
    parsed = _parse_uuid(document_id)
    document = session.get(Document, parsed) if parsed else None
    if document is None or document.advisor_id != advisor_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    return document
