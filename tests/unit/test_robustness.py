import threading
import time
from types import SimpleNamespace

from sqlalchemy.exc import IntegrityError

from app.db import violated_constraint
from app.services.embeddings import ConcurrencyLimitedEmbedder
from tests.fakes import HashingEmbedder


def _integrity_error(constraint: str | None) -> IntegrityError:
    orig = SimpleNamespace(diag=SimpleNamespace(constraint_name=constraint))
    return IntegrityError("INSERT ...", {}, orig)


def test_violated_constraint_reads_postgres_diagnostics():
    assert violated_constraint(_integrity_error("uq_clients_advisor_email_lower")) == (
        "uq_clients_advisor_email_lower"
    )
    assert violated_constraint(_integrity_error(None)) is None
    assert violated_constraint(IntegrityError("x", {}, Exception("no diag"))) is None


class SlowEmbedder(HashingEmbedder):
    def __init__(self) -> None:
        self.running = 0
        self.peak = 0
        self._lock = threading.Lock()

    def embed_query(self, text: str) -> list[float]:
        with self._lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(0.05)
        with self._lock:
            self.running -= 1
        return super().embed_query(text)


def test_concurrency_limited_embedder_caps_parallel_inference():
    inner = SlowEmbedder()
    limited = ConcurrencyLimitedEmbedder(inner, max_concurrency=2)
    threads = [threading.Thread(target=limited.embed_query, args=("q",)) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert inner.peak == 2
    assert (limited.dim, limited.max_tokens) == (inner.dim, inner.max_tokens)
