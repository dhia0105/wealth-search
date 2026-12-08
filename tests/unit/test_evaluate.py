import pytest

from scripts.evaluate import load_queries, precision_recall_f1, recall_at_k, reciprocal_rank


def test_reciprocal_rank():
    assert reciprocal_rank(["a", "b", "c"], {"b"}) == pytest.approx(0.5)
    assert reciprocal_rank(["a"], {"z"}) == 0.0


def test_recall_at_k():
    assert recall_at_k(["a", "b", "c"], {"a", "c", "d"}, k=2) == pytest.approx(1 / 3)
    assert recall_at_k([], set(), k=5) == 1.0
    assert recall_at_k(["a"], set(), k=5) == 0.0


def test_precision_recall_f1():
    precision, recall, f1 = precision_recall_f1(true_pos=3, false_pos=1, false_neg=1)
    assert (precision, recall) == (0.75, 0.75)
    assert f1 == pytest.approx(0.75)


def test_labels_file_is_well_formed():
    queries = load_queries()
    assert queries
    for item in queries:
        assert item["q"]
        assert item["type"] in (None, "client", "document")
        assert all(e.startswith(("client:", "document:")) for e in item["expected"])
