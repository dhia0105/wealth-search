"""Hybrid search across clients and documents.

Independent rankings are produced and merged with Reciprocal Rank Fusion (RRF):

1. clients   - lexical: substring (ILIKE) + fuzzy trigram match on name/email/description
2. documents - semantic: cosine similarity between query and chunk embeddings (pgvector)
3. documents - keyword: Postgres full-text search (tsvector, English stemming)
4. documents - concept: when the query means a KYC concept ("address proof"), documents whose
   TITLE names a document type that satisfies it ("Utility bill - March 2026"), by meaning
   and by keyword (two more rankings). Titles only: a note that merely mentions "bank
   statement" in its text is not a bank statement. See app/services/concepts.py.

RRF only looks at positions, not raw scores, so scores on different scales
(trigram similarity, cosine similarity, ts_rank) can be combined safely.
"""

import uuid
from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import func, literal_column, select, text
from sqlalchemy.orm import InstrumentedAttribute, Session

from app.config import Settings
from app.models import Client, Document, DocumentChunk
from app.schemas import (
    ClientHit,
    ClientOut,
    DocumentBrief,
    DocumentHit,
    MatchSource,
    SearchType,
)
from app.services.concepts import ConceptExpander, ConceptMatch
from app.services.embeddings import Embedder
from app.services.text import escape_like, make_snippet, whole_word_regex

_SemanticHits = dict[uuid.UUID, tuple[float, str]]


@dataclass(frozen=True)
class _ClientMatch:
    fields: list[str]
    quality: float  # 1.0 for a whole-word match, else trigram word similarity (0..1)


_iterative_scan_supported: bool | None = None  # pgvector >= 0.8, detected on first search

_CLIENT_SEARCH_SQL = text(
    """
    SELECT id,
           array_remove(ARRAY[
               CASE WHEN (first_name || ' ' || last_name) ILIKE :pattern
                         OR :q <% (first_name || ' ' || last_name) THEN 'name' END,
               CASE WHEN email ILIKE :pattern OR :q <% email THEN 'email' END,
               CASE WHEN description ILIKE :pattern OR :q <% description THEN 'description' END
           ], NULL) AS matched_fields,
           -- Only a whole-word match is perfect: "bill" inside "Billy" is a partial one.
           CASE WHEN search_text ~* :word_regex THEN 1.0
                ELSE word_similarity(:q, search_text) END AS score
    FROM clients
    WHERE advisor_id = :advisor_id AND (search_text ILIKE :pattern OR :q <% search_text)
    ORDER BY score DESC, created_at DESC
    LIMIT :limit
    """
)


def reciprocal_rank_fusion[K: Hashable](
    rankings: Sequence[Sequence[K]], k: int = 60
) -> dict[K, float]:
    """score(item) = sum over rankings of 1 / (k + rank). Insertion order breaks ties."""
    scores: dict[K, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return scores


def normalised_rrf[T, K: Hashable](
    rankings_by_type: Mapping[T, Sequence[Sequence[K]]], k: int = 60
) -> dict[K, float]:
    """RRF per result type, divided by the best score that type could reach (0..1).

    Clients come from one ranking and documents from up to four, so raw RRF would let a
    document found twice outrank a perfect client match. After dividing, rank 1 in every
    ranking of its type scores 1.0 for both. Count every ranking that ran, even an empty
    one, so being missed by a method still costs score.
    """
    scores: dict[K, float] = {}
    for rankings in rankings_by_type.values():
        if not rankings:
            continue
        best_possible = len(rankings) / (k + 1)
        for item, score in reciprocal_rank_fusion(rankings, k).items():
            scores[item] = score / best_possible
    return scores


class SearchService:
    def __init__(
        self,
        session: Session,
        embedder: Embedder,
        settings: Settings,
        advisor_id: uuid.UUID,
        concepts: ConceptExpander | None = None,
    ) -> None:
        self._session = session
        self._embedder = embedder
        self._settings = settings
        self._advisor_id = advisor_id  # every query is restricted to this advisor's data
        self._concepts = concepts

    def search(
        self, query: str, types: set[SearchType], limit: int, offset: int = 0
    ) -> list[ClientHit | DocumentHit]:
        # Every source returns the same number of candidates whichever page is requested, so
        # fused scores (and therefore page boundaries) are stable across pages.
        depth = max(offset + limit, self._settings.search_candidate_depth)
        rankings: dict[SearchType, list[list[tuple[SearchType, uuid.UUID]]]] = {
            "client": [],
            "document": [],
        }
        client_matches: dict[uuid.UUID, _ClientMatch] = {}
        semantic: _SemanticHits = {}
        keyword: list[uuid.UUID] = []
        concept_match = ConceptMatch([])
        concept_ids: set[uuid.UUID] = set()

        # Embed first: it may wait for a free embedding slot, and must not hold a database
        # connection (open transaction) while doing so.
        query_vector = self._embedder.embed_query(query) if "document" in types else None

        if "client" in types:
            client_matches = self._search_clients(query, depth)
            rankings["client"].append([("client", cid) for cid in client_matches])
        if query_vector is not None:
            self._enable_filtered_vector_scan()
            semantic = self._semantic(query_vector, depth)
            keyword = self._keyword(query, Document.search_vector, depth)
            rankings["document"].append([("document", did) for did in semantic])
            rankings["document"].append([("document", did) for did in keyword])

            if self._concepts is not None:
                concept_match = self._concepts.match(query_vector)
                types_wanted = concept_match.document_types
                if types_wanted:
                    vectors = [self._concepts.document_type_vectors[t] for t in types_wanted]
                    by_title_meaning = self._title_semantic(vectors, depth)
                    phrases = " OR ".join(f'"{t}"' for t in types_wanted)
                    by_title_words = self._keyword(phrases, Document.title_search_vector, depth)
                    rankings["document"].append([("document", d) for d in by_title_meaning])
                    rankings["document"].append([("document", d) for d in by_title_words])
                    concept_ids = set(by_title_meaning) | set(by_title_words)

        fused = normalised_rrf(rankings, k=self._settings.rrf_k)
        # Clients come from a single ranking, so the best client always normalises to 1.0,
        # even a weak fuzzy match. Weighting by match quality (1.0 for a substring match,
        # else trigram similarity) keeps "Jonas" -> client "Jonathan" below a document that
        # names "Jonas" exactly.
        for client_id, match in client_matches.items():
            fused[("client", client_id)] *= match.quality
        ranked = sorted(fused.items(), key=lambda item: item[1], reverse=True)
        top = ranked[offset : offset + limit]

        client_ids = [item_id for (kind, item_id), _ in top if kind == "client"]
        document_ids = [item_id for (kind, item_id), _ in top if kind == "document"]
        clients = self._load(Client, client_ids)
        documents = self._load(Document, document_ids)
        keyword_ids = set(keyword)
        concept_labels = [c.label for c in concept_match.concepts]
        snippet_terms = " ".join([query, *concept_match.document_types])

        hits: list[ClientHit | DocumentHit] = []
        for (kind, item_id), score in top:
            if item_id not in (clients if kind == "client" else documents):
                continue  # deleted while this search was running
            if kind == "client":
                hits.append(
                    ClientHit(
                        score=round(score, 4),
                        matched_fields=client_matches[item_id].fields,
                        client=ClientOut.model_validate(clients[item_id]),
                    )
                )
                continue

            document = documents[item_id]
            matched_by: list[MatchSource] = []
            if item_id in keyword_ids:
                matched_by.append("keyword")
            similarity, best_chunk = semantic.get(item_id, (None, None))
            if similarity is not None:
                matched_by.append("semantic")
            if item_id in concept_ids:
                matched_by.append("concept")
            hits.append(
                DocumentHit(
                    score=round(score, 4),
                    matched_by=matched_by,
                    similarity=round(similarity, 4) if similarity is not None else None,
                    concepts=concept_labels if item_id in concept_ids else [],
                    snippet=make_snippet(best_chunk or document.content, snippet_terms),
                    document=DocumentBrief.model_validate(document),
                )
            )
        return hits

    def _search_clients(self, query: str, limit: int) -> dict[uuid.UUID, "_ClientMatch"]:
        threshold = self._settings.client_min_word_similarity
        self._set_local("pg_trgm.word_similarity_threshold", threshold)
        rows = self._session.execute(
            _CLIENT_SEARCH_SQL,
            {
                "q": query,
                "pattern": f"%{escape_like(query)}%",
                "word_regex": whole_word_regex(query),
                "limit": limit,
                "advisor_id": self._advisor_id,
            },
        )
        return {row.id: _ClientMatch(list(row.matched_fields), float(row.score)) for row in rows}

    def _semantic(self, vector: list[float], limit: int) -> _SemanticHits:
        """{document_id: (best chunk similarity, best chunk text)}, best first."""
        # Fetch more chunks than needed: several chunks can belong to the same document.
        candidates = min(max(limit * 4, 40), 1000)
        self._set_local("hnsw.ef_search", candidates)
        max_distance = 1.0 - self._settings.semantic_min_similarity

        distance = DocumentChunk.embedding.cosine_distance(vector).label("distance")
        nearest = (
            select(DocumentChunk.document_id, DocumentChunk.text, distance)
            .join(Document, Document.id == DocumentChunk.document_id)
            .where(Document.advisor_id == self._advisor_id)
            .order_by(distance)
            .limit(candidates)
            .subquery()
        )
        rows = self._session.execute(
            select(nearest.c.document_id, nearest.c.text, nearest.c.distance)
            .where(nearest.c.distance <= max_distance)
            .order_by(nearest.c.distance)
        )
        best: _SemanticHits = {}
        for document_id, chunk_text, chunk_distance in rows:
            if document_id not in best:
                best[document_id] = (1.0 - chunk_distance, chunk_text)
                if len(best) >= limit:
                    break
        return best

    def _title_semantic(self, vectors: list[list[float]], limit: int) -> dict[uuid.UUID, float]:
        """{document_id: best title similarity to any of the vectors}, best first."""
        self._set_local("hnsw.ef_search", min(max(limit, 40), 1000))
        max_distance = 1.0 - self._settings.concept_document_min_similarity
        best: dict[uuid.UUID, float] = {}
        for vector in vectors:
            distance = Document.title_embedding.cosine_distance(vector).label("distance")
            nearest = (
                select(Document.id, distance)
                .where(
                    Document.advisor_id == self._advisor_id,
                    Document.title_embedding.is_not(None),
                )
                .order_by(distance)
                .limit(limit)
                .subquery()
            )
            rows = self._session.execute(
                select(nearest.c.id, nearest.c.distance).where(nearest.c.distance <= max_distance)
            )
            for document_id, title_distance in rows:
                best[document_id] = max(best.get(document_id, -1.0), 1.0 - title_distance)
        ranked = sorted(best.items(), key=lambda item: item[1], reverse=True)[:limit]
        return dict(ranked)

    def _keyword(self, query: str, column: InstrumentedAttribute, limit: int) -> list[uuid.UUID]:
        ts_query = func.websearch_to_tsquery(literal_column("'english'::regconfig"), query)
        rank = func.ts_rank_cd(column, ts_query)
        stmt = (
            select(Document.id)
            .where(Document.advisor_id == self._advisor_id, column.op("@@")(ts_query))
            .order_by(rank.desc(), Document.created_at.desc())
            .limit(limit)
        )
        return list(self._session.scalars(stmt))

    def _load[M: (Client, Document)](
        self, model: type[M], ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, M]:
        if not ids:
            return {}
        rows = self._session.scalars(
            select(model).where(model.id.in_(ids), model.advisor_id == self._advisor_id)
        )
        return {row.id: row for row in rows}

    def _enable_filtered_vector_scan(self) -> None:
        # With the advisor filter, an HNSW scan could stop before finding enough of this
        # advisor's rows. pgvector >= 0.8 can keep scanning until it has; older versions
        # (no such setting) keep the default behaviour.
        global _iterative_scan_supported
        if _iterative_scan_supported is None:
            # pgvector registers its settings when its library loads on first vector use.
            self._session.execute(text("SELECT '[0]'::vector"))
            _iterative_scan_supported = (
                self._session.scalar(text("SELECT current_setting('hnsw.iterative_scan', true)"))
                is not None
            )
        if _iterative_scan_supported:
            self._set_local("hnsw.iterative_scan", "relaxed_order")

    def _set_local(self, name: str, value: float | int | str) -> None:
        # set_config(..., true) scopes the setting to the current transaction only.
        self._session.execute(
            text("SELECT set_config(:name, :value, true)"), {"name": name, "value": str(value)}
        )
