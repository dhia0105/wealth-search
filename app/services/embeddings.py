import os
import threading
from typing import Protocol


class Embedder(Protocol):
    dim: int
    max_tokens: int
    """Tokens of document text the model reads per input; anything beyond is ignored."""

    def count_tokens(self, text: str) -> int: ...

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class SentenceTransformerEmbedder:
    """Runs a sentence-transformers model in-process on CPU.

    Vectors are L2-normalised, so cosine similarity equals the dot product.
    """

    def __init__(self, model_name: str, query_prefix: str = "", document_prefix: str = "") -> None:
        from sentence_transformers import SentenceTransformer

        self._model = SentenceTransformer(model_name, device="cpu")
        self._query_prefix = query_prefix
        self._document_prefix = document_prefix
        self.dim = self._model.get_embedding_dimension()
        # The model also spends tokens on [CLS]/[SEP] and on the document prefix.
        special_tokens = self._model.tokenizer.num_special_tokens_to_add(pair=False)
        self.max_tokens = (
            self._model.max_seq_length - special_tokens - self.count_tokens(document_prefix)
        )

    def count_tokens(self, text: str) -> int:
        return len(self._model.tokenizer.tokenize(text))

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors = self._model.encode(
            [self._document_prefix + t for t in texts],
            batch_size=32,
            normalize_embeddings=True,
            convert_to_numpy=True,
        )
        return vectors.tolist()

    def embed_query(self, text: str) -> list[float]:
        vector = self._model.encode(
            self._query_prefix + text, normalize_embeddings=True, convert_to_numpy=True
        )
        return vector.tolist()


class ConcurrencyLimitedEmbedder:
    """Lets at most `max_concurrency` embeddings run at once; further callers wait.

    Model inference is CPU-bound: 40 parallel searches would each get a sliver of the CPU and
    all become slow. Queuing them keeps every single search fast.
    """

    def __init__(self, inner: Embedder, max_concurrency: int) -> None:
        self._inner = inner
        self._slots = threading.BoundedSemaphore(max_concurrency)
        self.dim = inner.dim
        self.max_tokens = inner.max_tokens

    def count_tokens(self, text: str) -> int:
        return self._inner.count_tokens(text)  # tokenizer only: cheap, not limited

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        with self._slots:
            return self._inner.embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        with self._slots:
            return self._inner.embed_query(text)


def configure_torch_threads(num_threads: int | None, concurrent_inferences: int) -> int:
    """Split the CPUs between concurrent inferences instead of each grabbing all of them."""
    import torch

    if num_threads is None:
        # Respects CPU pinning (cpuset); set TORCH_NUM_THREADS explicitly under a CPU quota.
        available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else 1
        num_threads = max(1, available // max(1, concurrent_inferences))
    torch.set_num_threads(num_threads)
    return num_threads
