import httpx

from app.services.summarizer import ExtractiveSummarizer, LLMSummarizer
from tests.fakes import HashingEmbedder


def test_short_document_is_returned_as_is():
    summarizer = ExtractiveSummarizer(HashingEmbedder(), max_sentences=3)
    assert summarizer.summarize("t", "One. Two.") == "One. Two."


def test_extractive_summary_keeps_original_order_and_limit():
    content = (
        "The portfolio holds bonds and equities. "
        "Lunch was served at noon. "
        "The portfolio is rebalanced yearly across bonds and equities. "
        "Equities and bonds form the portfolio core. "
        "The weather was sunny."
    )
    summary = ExtractiveSummarizer(HashingEmbedder(), max_sentences=2).summarize("t", content)
    sentences = [s for s in summary.split(". ") if s]
    assert len(sentences) == 2
    assert "weather" not in summary
    assert "Lunch" not in summary


def test_long_summary_is_truncated():
    content = " ".join(f"Sentence {i} " + "word " * 80 + "." for i in range(10))
    summary = ExtractiveSummarizer(HashingEmbedder(), max_sentences=3).summarize("t", content)
    assert len(summary) <= 600


class _Fallback:
    def summarize(self, title: str, content: str) -> str:
        return "fallback"


def _llm(handler) -> LLMSummarizer:
    summarizer = LLMSummarizer("https://llm.example.com/v1", "key", "m", 5, fallback=_Fallback())
    summarizer._client = httpx.Client(
        base_url="https://llm.example.com/v1", transport=httpx.MockTransport(handler)
    )
    return summarizer


def test_llm_summary_used_when_api_succeeds():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, json={"choices": [{"message": {"content": " A bill. "}}]})

    assert _llm(handler).summarize("t", "c") == "A bill."


def test_llm_falls_back_on_http_error():
    assert _llm(lambda r: httpx.Response(500)).summarize("t", "c") == "fallback"


def test_llm_falls_back_on_malformed_response():
    assert _llm(lambda r: httpx.Response(200, json={"oops": 1})).summarize("t", "c") == "fallback"
