from fastapi import APIRouter, HTTPException, Response, status
from sqlalchemy.exc import IntegrityError

from app.audit import record_audit
from app.auth import CurrentAdvisor
from app.db import violated_constraint
from app.deps import SessionDep, get_client_or_404
from app.models import Client
from app.schemas import ClientCreate, ClientOut, ErrorResponse

router = APIRouter(prefix="/clients", tags=["clients"])

EMAIL_UNIQUE_INDEX = "uq_clients_advisor_email_lower"  # see migrations


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=ClientOut,
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
        409: {"model": ErrorResponse, "description": "You already have a client with this email"},
    },
    description="Creates a client owned by the advisor whose API key is used.",
)
def create_client(
    payload: ClientCreate, session: SessionDep, advisor: CurrentAdvisor, response: Response
) -> Client:
    client = Client(**payload.model_dump(), advisor_id=advisor.id)
    session.add(client)
    try:
        session.flush()
    except IntegrityError as error:
        session.rollback()
        if violated_constraint(error) != EMAIL_UNIQUE_INDEX:
            raise  # any other violation is a bug, not a conflict: logged and returned as 500
        raise HTTPException(
            status.HTTP_409_CONFLICT, "You already have a client with this email"
        ) from None
    record_audit(session, "client.created", "client", client.id, advisor_id=advisor.id)
    session.commit()
    session.refresh(client)
    response.headers["Location"] = f"/clients/{client.id}"
    return client


@router.get(
    "/{client_id}",
    response_model=ClientOut,
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid API key"},
        404: {"model": ErrorResponse, "description": "No such client among yours"},
    },
    summary="Get one of your clients",
)
def get_client(client_id: str, session: SessionDep, advisor: CurrentAdvisor) -> Client:
    client = get_client_or_404(session, client_id, advisor.id)
    record_audit(session, "client.read", "client", client.id, advisor_id=advisor.id)
    session.commit()
    return client
