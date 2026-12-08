from sqlalchemy.orm import Session

from app.audit import record_audit
from app.models import Client, Document, DocumentStatus
from app.schemas import DocumentCreate


def create_document(session: Session, client: Client, data: DocumentCreate) -> Document:
    """Store the document as 'pending'; chunking and embedding happen in ingestion."""
    document = Document(
        client_id=client.id,
        advisor_id=client.advisor_id,
        title=data.title,
        content=data.content,
        status=DocumentStatus.PENDING,
    )
    session.add(document)
    session.flush()
    record_audit(
        session,
        "document.created",
        "document",
        document.id,
        advisor_id=client.advisor_id,
        client_id=str(client.id),
    )
    session.commit()
    session.refresh(document)
    return document
