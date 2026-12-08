"""Domain query expansion: "address proof" -> also look for utility bills, bank statements, ...

Embedding models recognise paraphrases ("address proof" ~ "proof of residence") but do not
know compliance rules (a utility bill IS a proof of address). The taxonomy in
app/data/concepts.json holds that knowledge.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from app.services.embeddings import Embedder

DEFAULT_CONCEPTS_FILE = Path(__file__).resolve().parent.parent / "data" / "concepts.json"


@dataclass(frozen=True)
class Concept:
    name: str
    label: str
    aliases: tuple[str, ...]
    document_types: tuple[str, ...]


@dataclass
class ConceptMatch:
    concepts: list[Concept]
    document_types: list[str] = field(default_factory=list)


def load_concepts(path: str | Path | None = None) -> list[Concept]:
    raw = json.loads(Path(path or DEFAULT_CONCEPTS_FILE).read_text(encoding="utf-8"))["concepts"]
    return [
        Concept(c["name"], c["label"], tuple(c["aliases"]), tuple(c["document_types"])) for c in raw
    ]


class ConceptExpander:
    def __init__(self, concepts: list[Concept], embedder: Embedder, min_similarity: float) -> None:
        self._concepts = concepts
        self._min_similarity = min_similarity
        # Aliases are compared query-to-query, so they are embedded as queries.
        self._alias_vectors = [
            np.asarray([embedder.embed_query(alias) for alias in concept.aliases])
            for concept in concepts
        ]
        self.document_type_vectors: dict[str, list[float]] = {
            doc_type: embedder.embed_query(doc_type)
            for concept in concepts
            for doc_type in concept.document_types
        }

    def match(self, query_vector: list[float]) -> ConceptMatch:
        vector = np.asarray(query_vector)
        matched = [
            concept
            for concept, aliases in zip(self._concepts, self._alias_vectors, strict=True)
            if float((aliases @ vector).max()) >= self._min_similarity
        ]
        document_types = list(dict.fromkeys(t for c in matched for t in c.document_types))
        return ConceptMatch(matched, document_types)
