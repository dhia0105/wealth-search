from app.services.concepts import Concept, ConceptExpander, load_concepts
from tests.fakes import HashingEmbedder

CONCEPTS = [
    Concept("proof_of_address", "Proof of address", ("proof of address",), ("utility bill",)),
    Concept("proof_of_identity", "Proof of identity", ("identity document",), ("passport",)),
]


def test_matching_query_returns_concept_and_document_types():
    embedder = HashingEmbedder()
    expander = ConceptExpander(CONCEPTS, embedder, min_similarity=0.9)
    match = expander.match(embedder.embed_query("proof of address"))
    assert [c.name for c in match.concepts] == ["proof_of_address"]
    assert match.document_types == ["utility bill"]


def test_unrelated_query_matches_nothing():
    embedder = HashingEmbedder()
    expander = ConceptExpander(CONCEPTS, embedder, min_similarity=0.9)
    match = expander.match(embedder.embed_query("chocolate cake"))
    assert match.concepts == [] and match.document_types == []


def test_document_type_vectors_are_precomputed():
    expander = ConceptExpander(CONCEPTS, HashingEmbedder(), min_similarity=0.9)
    assert set(expander.document_type_vectors) == {"utility bill", "passport"}


def test_shipped_taxonomy_loads():
    concepts = load_concepts()
    names = {c.name for c in concepts}
    assert {"proof_of_address", "proof_of_identity"} <= names
    assert all(c.aliases and c.document_types for c in concepts)
