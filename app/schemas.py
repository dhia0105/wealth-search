from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlparse
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, field_validator


def reject_nul(value: str) -> str:
    # Postgres text columns cannot store NUL characters.
    if "\x00" in value:
        raise ValueError("must not contain NUL characters")
    return value


Text = Annotated[str, AfterValidator(reject_nul)]
NonBlank = Annotated[Text, Field(min_length=1)]
Url = Annotated[Text, Field(max_length=2048)]


class ErrorResponse(BaseModel):
    detail: str


class ClientCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    first_name: Annotated[NonBlank, Field(max_length=100)]
    last_name: Annotated[NonBlank, Field(max_length=100)]
    email: EmailStr
    description: Annotated[Text | None, Field(max_length=5000)] = None
    social_links: Annotated[list[Url], Field(max_length=20)] = []

    @field_validator("social_links")
    @classmethod
    def _links_are_http_urls(cls, links: list[str]) -> list[str]:
        for link in links:
            parsed = urlparse(link)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError(f"'{link}' is not a valid http(s) URL")
        return links


class ClientOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    first_name: str
    last_name: str
    email: str
    description: str | None
    social_links: list[str]
    created_at: datetime


class DocumentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: Annotated[NonBlank, Field(max_length=300)]
    content: Annotated[NonBlank, Field(max_length=200_000)]


DocumentStatusValue = Literal["pending", "processing", "ready", "failed"]


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    client_id: UUID
    title: str
    content: str
    summary: str | None = Field(description="Available once status is 'ready'.")
    status: DocumentStatusValue = Field(
        description="pending/processing: queued for chunking and embedding; ready: fully "
        "searchable; failed: processing failed after retries."
    )
    created_at: datetime
    processed_at: datetime | None


class DocumentBrief(BaseModel):
    """Document without its full content, used in search results."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    client_id: UUID
    title: str
    summary: str | None
    status: DocumentStatusValue
    created_at: datetime


SearchType = Literal["client", "document"]
MatchSource = Literal["keyword", "semantic", "concept"]
_SCORE_DESCRIPTION = (
    "Relevance from 0 to 1 (Reciprocal Rank Fusion, normalised per result type): 1 means "
    "ranked first by every search method for its type. Compare only within one response."
)


class ClientHit(BaseModel):
    type: Literal["client"] = "client"
    score: float = Field(description=_SCORE_DESCRIPTION)
    matched_fields: list[Literal["name", "email", "description"]]
    client: ClientOut


class DocumentHit(BaseModel):
    type: Literal["document"] = "document"
    score: float = Field(description=_SCORE_DESCRIPTION)
    matched_by: list[MatchSource]
    similarity: float | None = Field(
        description="Cosine similarity of the best-matching chunk, if matched semantically."
    )
    concepts: list[str] = Field(
        description="KYC concepts the query matched that this document satisfies, "
        "e.g. ['Proof of address'] for a utility bill found via 'address proof'."
    )
    snippet: str
    document: DocumentBrief


SearchHit = Annotated[ClientHit | DocumentHit, Field(discriminator="type")]
