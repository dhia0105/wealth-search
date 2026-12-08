# How the search works

Up to five ranked lists are produced and merged.

## 1. Clients: text matching

All client fields are combined in a `search_text` column (a Postgres *generated column*).

* **Substring**: `search_text ILIKE '%WealthManagement%'`. User input is escaped, so `%` and
  `_` are matched literally.
* **Fuzzy**: `pg_trgm` splits text into 3-letter pieces (`john` → `"  j"`, `" jo"`, `joh`,
  `ohn`, `hn `) and compares overlap, so `Jhon` still matches `John`
  (`CLIENT_MIN_WORD_SIMILARITY`, 0.4).
* **Match quality** (0 to 1): only a **whole-word** match is perfect (1.0). `doe` and
  `WealthManagement` fully match `john.doe@wealthmanagement.com`, because `.` and `@` separate
  words. Anything else gets its trigram similarity instead, including the query inside a longer
  word (`bill` in `Billy`).

## 2. Documents: meaning (vector search)

1. **Chunking** (worker, on upload). The model reads at most 256 tokens per input, so long
   documents are split:
   * Sentences are found with [pysbd](https://github.com/nipunsadvilkar/pySBD) (knows `Dr.`,
     `e.g.`, `$128.40`); line breaks are boundaries too (lists, tables).
   * Whole sentences are packed into chunks of up to `CHUNK_MAX_TOKENS` (200), counted with the
     model's own tokenizer.
   * Each chunk repeats about `CHUNK_OVERLAP_TOKENS` (40) from the end of the previous one:
     whole sentences where possible, the last words of a long sentence otherwise.
   * A short document is one chunk. Each chunk is prefixed with the title before embedding.
2. **Embedding**: each chunk becomes 384 numbers (`all-MiniLM-L6-v2`), stored in a
   `vector(384)` column with an **HNSW index**.
3. **At query time** the query is embedded and the closest chunks are found by **cosine
   similarity**. Matches below `SEMANTIC_MIN_SIMILARITY` (0.25) are dropped; the best chunk per
   document is kept.

## 3. Documents: keywords (full-text search)

Postgres full-text search (English stemming: `rebalanced` matches `rebalancing`), titles weighted
higher. Catches exact terms, names and IDs that embeddings handle poorly.

## 4. Documents: domain concepts (KYC taxonomy)

Measuring showed that **no small embedding model links "address proof" to a utility bill**
(similarity < 0.10 for `all-MiniLM-L6-v2`; `multi-qa-MiniLM`, `bge-small` and `e5-small` were
no better). Models recognise paraphrases, but not compliance rules. That knowledge lives in
[`app/data/concepts.json`](../app/data/concepts.json):

```json
{"name": "proof_of_address",
 "aliases": ["proof of address", "address proof", "proof of residence", "..."],
 "document_types": ["utility bill", "bank statement", "tenancy agreement", "..."]}
```

If the query embedding is close to an alias (`CONCEPT_MIN_SIMILARITY`, 0.70; e.g. "evidence of
residency" scores 0.72), the search also looks for documents whose **title** names one of the
concept's document types, by meaning (`CONCEPT_DOCUMENT_MIN_SIMILARITY`, 0.60) and by exact
phrase. These hits are marked `matched_by: "concept"` with the concept in `concepts`.

**Titles only, on purpose:** a document *is* a bank statement if its title says so; meeting
notes saying "the client will send a bank statement" only *mention* one and must not be
returned as proof of address (they can still match by meaning, without the concept label).
Each title is embedded once during processing. Measured title similarities: correct matches
score 0.63–0.89 ("Utility bill - March 2026" 0.81, "Tenancy contract" 0.68, "ID card scan"
0.65), the closest wrong ones 0.57–0.59 ("Investment Policy Statement" vs "pension statement",
"Mortgage statement" vs "bank statement"), hence 0.60. A vague title (e.g. "EDF gas invoice",
0.49) is not recognised; the next step would be classifying the document type from its
content during processing.

Concepts included: proof of address, proof of identity, proof of income, source of funds.
Adding one is a JSON edit.

## Merging: Reciprocal Rank Fusion (RRF)

Scores from different methods are not comparable, so only positions are used:

```
rrf(item) = Σ over lists  1 / (60 + rank in that list)
```

An item found by several methods gets several contributions and moves up.

Clients come from **one** list, documents from **two to four** (meaning, keywords, and the two
concept lists when a concept matched). Raw RRF would therefore let a document that mentions
"John Doe" in two lists beat John himself. So each type's score is divided by the best score
that type could reach (rank 1 in every list that ran for it):

```
score(item) = rrf(item) / (number of lists for its type / 61)      → between 0 and 1
```

1.0 means "ranked first by every method for its type", for clients and documents alike. For
`q=John Doe`: John (client) 1.0, then the documents that mention him (≈0.5).

A client's score is then multiplied by its match quality, so a partial client match ranks below
a document containing the exact word: for `q=bill`, the utility bills come before the client
Billy Turner.

## Summaries

* **Default**: extractive. The 3 sentences closest to the document's average meaning, in order.
* **Optional LLM**: set `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` (any OpenAI-compatible API).
  Failures fall back to the extractive summary.

---

## Search quality evaluation

[`eval/relevance.json`](../eval/relevance.json) has 24 labelled queries over the sample data:
7 search clients and documents together (checking that e.g. "John Doe" puts the client
first, then the documents that mention him), and 3 "nothing relevant" queries must return
nothing.

```bash
docker compose exec -e API_KEY=$KEY api python -m scripts.evaluate api   # after scripts.seed
```

Current result (top 5):

| Metric | Value |
|---|---|
| hit@1 (first result relevant) | 1.00 |
| recall@5 (share of relevant results found) | 0.97 |
| MRR (mean reciprocal rank) | 1.00 |

Treat this as a **regression check, not proof of quality**: the labels were written by the same
person who built the search, on a small dataset. Real tuning needs labels from advisors on real
documents.

`python -m scripts.evaluate threshold` embeds the sample documents (no database needed) and
prints the precision/recall of semantic matching for each `SEMANTIC_MIN_SIMILARITY`, plus which
concept each query triggers. The current 0.25 had the best F1 (0.73). Run it again after
changing the model, chunking or data.
