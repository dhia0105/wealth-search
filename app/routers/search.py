from typing import Annotated, get_args

from fastapi import APIRouter, HTTPException, Query, Request, Response

from app.audit import record_audit
from app.auth import CurrentAdvisor
from app.deps import EmbedderDep, SessionDep, SettingsDep
from app.observability import SEARCH_RESULTS
from app.schemas import ClientHit, DocumentHit, SearchHit, SearchType
from app.services.search import SearchService

router = APIRouter(tags=["search"])


@router.get(
    "/search",
    response_model=list[SearchHit],
    summary="Search your clients and documents",
    description=(
        "Only the calling advisor's clients and documents are searched. "
        "Clients are matched on name, email and description (substring + fuzzy). "
        "Documents are matched by meaning (embeddings) and by keywords (full-text); queries "
        "that mean a KYC concept (e.g. 'address proof') also find the document types that "
        "satisfy it (utility bills, bank statements, ...). "
        "Results from all sources are merged into one ranked list. "
        "Use `offset` to page through results; when more may exist, the response has a "
        '`Link: <...>; rel="next"` header.'
    ),
)
def search(
    request: Request,
    response: Response,
    session: SessionDep,
    embedder: EmbedderDep,
    settings: SettingsDep,
    advisor: CurrentAdvisor,
    q: Annotated[str, Query(min_length=1, max_length=500, description="Search text")],
    type_: Annotated[
        SearchType | None, Query(alias="type", description="Restrict results to one type")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, description="Number of results to skip")] = 0,
) -> list:
    query = q.strip()
    if not query:
        raise HTTPException(422, "Query parameter 'q' must not be blank")
    if "\x00" in query:
        raise HTTPException(422, "Query parameter 'q' must not contain NUL characters")
    if offset > settings.search_max_offset:
        raise HTTPException(422, f"offset must be at most {settings.search_max_offset}")

    types = {type_} if type_ else set(get_args(SearchType))
    service = SearchService(
        session, embedder, settings, advisor.id, concepts=request.app.state.concepts
    )
    hits = service.search(query, types, limit, offset)
    SEARCH_RESULTS.observe(len(hits))
    # Who saw which clients and documents. The query text is never stored: it can contain
    # personal data (names, account numbers).
    record_audit(
        session,
        "search.performed",
        "search",
        None,
        advisor_id=advisor.id,
        type=type_,
        limit=limit,
        offset=offset,
        result_count=len(hits),
        client_ids=[str(h.client.id) for h in hits if isinstance(h, ClientHit)],
        document_ids=[str(h.document.id) for h in hits if isinstance(h, DocumentHit)],
    )
    session.commit()

    if len(hits) == limit and offset + limit <= settings.search_max_offset:
        next_url = request.url.include_query_params(offset=offset + limit)
        response.headers["Link"] = f'<{next_url}>; rel="next"'
    return hits
