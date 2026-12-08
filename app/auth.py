"""API-key authentication. Each advisor has one key, sent as the `X-API-Key` header."""

import hashlib
import logging
import secrets
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy import select

from app.deps import SessionDep
from app.models import Advisor
from app.observability import client_ip_var
from app.ratelimit import enforce_advisor_rate_limit

logger = logging.getLogger(__name__)

API_KEY_PREFIX = "ws_"

_api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="Your advisor API key (created with `python -m app.admin create-advisor`).",
)


def generate_api_key() -> str:
    return API_KEY_PREFIX + secrets.token_urlsafe(32)


def hash_api_key(api_key: str) -> str:
    # A fast hash is enough: keys are 256-bit random values, so they cannot be guessed or
    # brute-forced the way passwords can, and a deterministic hash allows an indexed lookup.
    return hashlib.sha256(api_key.encode()).hexdigest()


def _unauthorized(detail: str) -> HTTPException:
    # Never log the key itself; the IP and request ID are enough to spot misuse of a leaked
    # or revoked key.
    logger.warning(
        "Authentication failed", extra={"reason": detail, "client_ip": client_ip_var.get()}
    )
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "ApiKey"}
    )


def get_current_advisor(
    request: Request,
    session: SessionDep,
    api_key: Annotated[str | None, Security(_api_key_header)],
) -> Advisor:
    if not api_key:
        raise _unauthorized("Missing API key (X-API-Key header)")
    advisor = session.scalar(
        select(Advisor).where(
            Advisor.api_key_hash == hash_api_key(api_key), Advisor.disabled_at.is_(None)
        )
    )
    if advisor is None:
        raise _unauthorized("Invalid API key")
    # End the lookup's transaction so the connection goes back to the pool: the endpoint may
    # wait for CPU-bound work (an embedding) before its next query.
    session.commit()
    enforce_advisor_rate_limit(request, str(advisor.id))
    return advisor


CurrentAdvisor = Annotated[Advisor, Depends(get_current_advisor)]
