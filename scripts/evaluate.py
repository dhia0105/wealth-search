"""Measure search quality against labelled queries (eval/relevance.json).

Two modes:

  python -m scripts.evaluate threshold
      Offline, no database: embeds the sample documents from scripts/seed.py exactly like
      ingestion does, then reports precision/recall of semantic document matching for a
      range of SEMANTIC_MIN_SIMILARITY values and suggests one.

  API_KEY=<demo advisor key> python -m scripts.evaluate api [--k 5]
      Runs every labelled query against a running API (API_URL, default
      http://localhost:8000) after `python -m scripts.seed`, as the advisor who owns the
      sample data, and reports hit@1, recall@k and MRR per query plus averages.
"""

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from collections.abc import Sequence
from pathlib import Path

LABELS_FILE = Path(__file__).resolve().parent.parent / "eval" / "relevance.json"
API_URL = os.environ.get("API_URL", "http://localhost:8000").rstrip("/")


def reciprocal_rank(ranked: Sequence[str], expected: set[str]) -> float:
    for position, label in enumerate(ranked, start=1):
        if label in expected:
            return 1.0 / position
    return 0.0


def recall_at_k(ranked: Sequence[str], expected: set[str], k: int) -> float:
    if not expected:
        return 1.0 if not ranked else 0.0
    return len(set(ranked[:k]) & expected) / len(expected)


def precision_recall_f1(
    true_pos: int, false_pos: int, false_neg: int
) -> tuple[float, float, float]:
    precision = true_pos / (true_pos + false_pos) if true_pos + false_pos else 1.0
    recall = true_pos / (true_pos + false_neg) if true_pos + false_neg else 1.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1


def load_queries() -> list[dict]:
    return json.loads(LABELS_FILE.read_text(encoding="utf-8"))["queries"]


def _label(hit: dict) -> str:
    if hit["type"] == "client":
        return f"client:{hit['client']['email'].lower()}"
    return f"document:{hit['document']['title']}"


def run_api(k: int) -> int:
    api_key = os.environ.get("API_KEY")
    if not api_key:
        print("error: set API_KEY to the key printed by scripts.seed", file=sys.stderr)
        return 2
    rows = []
    for item in load_queries():
        params = {"q": item["q"], "limit": k}
        if item["type"]:
            params["type"] = item["type"]
        request = urllib.request.Request(
            f"{API_URL}/search?{urllib.parse.urlencode(params)}", headers={"X-API-Key": api_key}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            ranked = [_label(hit) for hit in json.loads(response.read())]
        expected = set(item["expected"])
        hit_at_1 = float(bool(ranked) and ranked[0] in expected) if expected else float(not ranked)
        rows.append(
            (
                item["q"],
                hit_at_1,
                recall_at_k(ranked, expected, k),
                reciprocal_rank(ranked, expected) if expected else float(not ranked),
                len(ranked),
            )
        )

    print(f"{'query':<28} {'hit@1':>6} {f'recall@{k}':>9} {'RR':>6} {'results':>8}")
    for query, hit, recall, rr, count in rows:
        print(f"{query:<28} {hit:>6.2f} {recall:>9.2f} {rr:>6.2f} {count:>8}")
    n = len(rows)
    print(
        f"\nmean hit@1 {sum(r[1] for r in rows) / n:.2f}   "
        f"mean recall@{k} {sum(r[2] for r in rows) / n:.2f}   "
        f"MRR {sum(r[3] for r in rows) / n:.2f}   ({n} queries)"
    )
    return 0


def run_threshold() -> int:
    from app.config import get_settings
    from app.services.concepts import ConceptExpander, load_concepts
    from app.services.embeddings import SentenceTransformerEmbedder
    from app.services.ingestion import chunk_budget
    from app.services.text import chunk_text
    from scripts.seed import SAMPLE_DATA

    settings = get_settings()
    embedder = SentenceTransformerEmbedder(
        settings.embedding_model,
        query_prefix=settings.embedding_query_prefix,
        document_prefix=settings.embedding_document_prefix,
    )

    # Same chunking and title prefix as app.services.ingestion.
    chunk_owner: list[str] = []
    chunk_inputs: list[str] = []
    for entry in SAMPLE_DATA:
        for doc in entry["documents"]:
            budget = chunk_budget(doc["title"], embedder, settings)
            for chunk in chunk_text(
                doc["content"], embedder.count_tokens, budget, settings.chunk_overlap_tokens
            ):
                chunk_owner.append(f"document:{doc['title']}")
                chunk_inputs.append(f"{doc['title']}\n{chunk}")
    chunk_vectors = embedder.embed_documents(chunk_inputs)

    queries = [q for q in load_queries() if q["type"] in ("document", None)]
    best: list[tuple[str, set[str], dict[str, float]]] = []
    for item in queries:
        query_vector = embedder.embed_query(item["q"])
        per_doc: dict[str, float] = {}
        for owner, vector in zip(chunk_owner, chunk_vectors, strict=True):
            similarity = sum(a * b for a, b in zip(query_vector, vector, strict=True))
            per_doc[owner] = max(per_doc.get(owner, -1.0), similarity)
        expected = {e for e in item["expected"] if e.startswith("document:")}
        best.append((item["q"], expected, per_doc))

    print("Best-chunk cosine similarity per query (* = labelled relevant):\n")
    for query, expected, per_doc in best:
        ranked = sorted(per_doc.items(), key=lambda kv: kv[1], reverse=True)[:4]
        shown = ", ".join(
            f"{'*' if doc in expected else ''}{doc.removeprefix('document:')} {sim:.2f}"
            for doc, sim in ranked
        )
        print(f"  {query:<24} {shown}")

    # Concept expansion (CONCEPT_MIN_SIMILARITY) is a separate step after semantic matching.
    expander = ConceptExpander(load_concepts(), embedder, settings.concept_min_similarity)
    print(f"\nConcepts matched (CONCEPT_MIN_SIMILARITY={settings.concept_min_similarity}):\n")
    for item in queries:
        concepts = expander.match(embedder.embed_query(item["q"])).concepts
        print(f"  {item['q']:<24} {', '.join(c.label for c in concepts) or '-'}")

    print(f"\n{'threshold':>9} {'precision':>9} {'recall':>7} {'f1':>6}")
    results = []
    for step in range(5, 100, 5):
        threshold = step / 100
        tp = fp = fn = 0
        for _, expected, per_doc in best:
            matched = {doc for doc, sim in per_doc.items() if sim >= threshold}
            tp += len(matched & expected)
            fp += len(matched - expected)
            fn += len(expected - matched)
        precision, recall, f1 = precision_recall_f1(tp, fp, fn)
        results.append((f1, recall, threshold))
        print(f"{threshold:>9.2f} {precision:>9.2f} {recall:>7.2f} {f1:>6.2f}")

    f1, recall, threshold = max(results)
    print(
        f"\nBest F1 {f1:.2f} at SEMANTIC_MIN_SIMILARITY={threshold:.2f} "
        f"(current setting: {settings.semantic_min_similarity}). This covers direct semantic "
        "matches only; keyword and concept matches add recall on top."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("threshold", help="offline similarity-threshold analysis")
    api = sub.add_parser("api", help="evaluate a running API")
    api.add_argument("--k", type=int, default=5)
    args = parser.parse_args()
    return run_threshold() if args.mode == "threshold" else run_api(args.k)


if __name__ == "__main__":
    sys.exit(main())
