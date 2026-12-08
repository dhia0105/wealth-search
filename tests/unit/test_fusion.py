import pytest

from app.services.search import normalised_rrf, reciprocal_rank_fusion


def test_item_in_several_rankings_beats_item_in_one():
    scores = reciprocal_rank_fusion([["a", "b"], ["b", "c"]], k=60)
    assert scores["b"] > scores["a"] > scores["c"]


def test_score_formula():
    scores = reciprocal_rank_fusion([["a", "b"]], k=60)
    assert scores["a"] == pytest.approx(1 / 61)
    assert scores["b"] == pytest.approx(1 / 62)


def test_empty_rankings():
    assert reciprocal_rank_fusion([[], []]) == {}


class TestNormalisedRRF:
    def test_top_of_every_ranking_scores_one_for_each_type(self):
        scores = normalised_rrf(
            {"client": [["c1"]], "document": [["d1"], ["d1"], ["d1"], ["d1"]]}, k=60
        )
        assert scores["c1"] == pytest.approx(1.0)
        assert scores["d1"] == pytest.approx(1.0)

    def test_document_found_by_two_of_four_methods_does_not_beat_top_client(self):
        # Raw RRF would give the document 2/61 and the client 1/61.
        scores = normalised_rrf(
            {"client": [["john"]], "document": [["bill"], ["bill"], [], []]}, k=60
        )
        assert scores["john"] > scores["bill"]
        assert scores["bill"] == pytest.approx(0.5)

    def test_empty_ranking_that_ran_still_counts(self):
        scores = normalised_rrf({"document": [["d1"], []]}, k=60)
        assert scores["d1"] == pytest.approx(0.5)

    def test_order_within_a_type_is_unchanged(self):
        rankings = [["a", "b", "c"], ["b", "a"]]
        raw = reciprocal_rank_fusion(rankings, k=60)
        normalised = normalised_rrf({"document": rankings}, k=60)
        assert sorted(raw, key=raw.get) == sorted(normalised, key=normalised.get)

    def test_type_with_no_rankings_is_skipped(self):
        assert normalised_rrf({"client": [], "document": [["d1"]]}) == {"d1": pytest.approx(1.0)}
