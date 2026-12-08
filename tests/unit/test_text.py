import pytest

from app.config import Settings
from app.services.ingestion import chunk_budget
from app.services.text import (
    chunk_text,
    escape_like,
    make_snippet,
    split_units,
    whole_word_regex,
)
from tests.fakes import HashingEmbedder


def count_words(text: str) -> int:
    return len(text.split())


# Ten sentences of exactly five "tokens" each (with the word-counting tokenizer).
SENTENCES = [f"Sentence number {i} says hello." for i in range(10)]
TEXT = " ".join(SENTENCES)


class TestSplitUnits:
    def test_abbreviations_and_decimals_do_not_split(self):
        text = "Dr. Smith signed the form. Amount due: $128.40. Pay by May!"
        assert split_units(text) == [
            "Dr. Smith signed the form.",
            "Amount due: $128.40.",
            "Pay by May!",
        ]

    def test_line_breaks_are_boundaries(self):
        assert split_units("Name: John\nBalance: 100\n\n  Currency: CHF  ") == [
            "Name: John",
            "Balance: 100",
            "Currency: CHF",
        ]

    def test_blank_text(self):
        assert split_units("  \n \n") == []


class TestChunkText:
    def test_empty_text_has_no_chunks(self):
        assert chunk_text("   \n ", count_words, max_tokens=10) == []

    def test_short_text_is_single_chunk(self):
        assert chunk_text("One two. Three four.", count_words, max_tokens=50) == [
            "One two. Three four."
        ]

    def test_packs_whole_sentences_without_overlap(self):
        chunks = chunk_text(TEXT, count_words, max_tokens=12, overlap_tokens=0)
        assert chunks == [" ".join(SENTENCES[i : i + 2]) for i in range(0, 10, 2)]

    def test_overlap_uses_whole_sentences_when_they_fit(self):
        chunks = chunk_text(TEXT, count_words, max_tokens=12, overlap_tokens=5)
        assert chunks == [" ".join(SENTENCES[i : i + 2]) for i in range(9)]

    def test_overlap_uses_last_words_when_sentence_is_longer_than_overlap(self):
        chunks = chunk_text(TEXT, count_words, max_tokens=12, overlap_tokens=3)
        assert chunks[0] == f"{SENTENCES[0]} {SENTENCES[1]}"
        assert chunks[1:] == [f"{i} says hello. {SENTENCES[i + 1]}" for i in range(1, 9)]

    def test_chunks_respect_budget_and_keep_sentences_whole(self):
        chunks = chunk_text(TEXT, count_words, max_tokens=17, overlap_tokens=10)
        for chunk in chunks:
            assert count_words(chunk) <= 17
            assert all(unit in SENTENCES for unit in split_units(chunk))
        covered = {unit for chunk in chunks for unit in split_units(chunk)}
        assert covered == set(SENTENCES)

    def test_sentence_filling_a_whole_chunk_is_not_duplicated(self):
        chunks = chunk_text(TEXT, count_words, max_tokens=5, overlap_tokens=2)
        assert chunks == SENTENCES

    def test_oversized_sentence_is_split_by_words_with_overlap(self):
        words = [f"w{i}" for i in range(50)]
        chunks = chunk_text(" ".join(words), count_words, max_tokens=20, overlap_tokens=5)
        assert all(count_words(c) <= 20 for c in chunks)
        for previous, following in zip(chunks, chunks[1:], strict=False):
            assert previous.split()[-5:] == following.split()[:5]
        rebuilt = chunks[0].split() + [w for c in chunks[1:] for w in c.split()[5:]]
        assert rebuilt == words

    def test_lines_without_punctuation_are_units(self):
        table = "Name: John\nBalance: 100\nCurrency: CHF"
        chunks = chunk_text(table, count_words, max_tokens=4, overlap_tokens=0)
        assert chunks == ["Name: John Balance: 100", "Currency: CHF"]

    @pytest.mark.parametrize(("max_tokens", "overlap"), [(0, 1), (10, -1)])
    def test_invalid_parameters(self, max_tokens, overlap):
        with pytest.raises(ValueError):
            chunk_text("a b c", count_words, max_tokens=max_tokens, overlap_tokens=overlap)


class TestChunkBudget:
    settings = Settings(chunk_max_tokens=200)

    def test_configured_limit_applies_for_short_titles(self):
        assert chunk_budget("Utility bill", HashingEmbedder(), self.settings) == 200

    def test_long_title_reduces_budget(self):
        title = " ".join(["word"] * 100)
        assert chunk_budget(title, HashingEmbedder(), self.settings) == 254 - 100

    def test_budget_never_drops_below_minimum(self):
        title = " ".join(["word"] * 300)
        assert chunk_budget(title, HashingEmbedder(), self.settings) == 32


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [("100%", "100\\%"), ("a_b", "a\\_b"), ("back\\slash", "back\\\\slash"), ("plain", "plain")],
)
def test_escape_like(raw, escaped):
    assert escape_like(raw) == escaped


@pytest.mark.parametrize(
    ("raw", "regex"),
    [
        ("bill", r"\mbill\M"),
        ("john doe", r"\mjohn\ doe\M"),
        ("zoe@", r"\mzoe@"),
        ("a.b+c(", r"\ma\.b\+c\("),
        ("%", "%"),
    ],
)
def test_whole_word_regex(raw, regex):
    assert whole_word_regex(raw) == regex


class TestMakeSnippet:
    def test_short_text_returned_whole(self):
        assert make_snippet("  short   text ", "query") == "short text"

    def test_window_centres_on_query_term(self):
        text = "filler " * 100 + "the utility bill is here " + "filler " * 100
        snippet = make_snippet(text, "Utility", width=80)
        assert "utility bill" in snippet
        assert snippet.startswith("…") and snippet.endswith("…")

    def test_no_match_returns_prefix(self):
        text = "word " * 100
        snippet = make_snippet(text, "absent", width=50)
        assert snippet.endswith("…")
        assert len(snippet) <= 51
