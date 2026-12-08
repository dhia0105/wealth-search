import re
from collections.abc import Callable

import pysbd

_LINE_BREAK = re.compile(r"\s*\n\s*")
_WORD = re.compile(r"\w+", re.UNICODE)

TokenCounter = Callable[[str], int]
_Unit = tuple[str, int]


def split_units(text: str) -> list[str]:
    """Split text into sentences, treating every line break as a boundary too.

    Lines matter for lists and tables, which have no sentence punctuation. pysbd knows
    abbreviations ("Dr.", "e.g.", "U.S."), decimals and quotes.
    """
    # A Segmenter keeps per-call state on itself, so one instance per call (thread safety).
    segmenter = pysbd.Segmenter(language="en", clean=False)
    units: list[str] = []
    for line in _LINE_BREAK.split(text):
        if line.strip():
            units.extend(s.strip() for s in segmenter.segment(line) if s.strip())
    return units


def chunk_text(
    text: str, count_tokens: TokenCounter, max_tokens: int, overlap_tokens: int = 40
) -> list[str]:
    """Pack whole sentences into chunks of at most `max_tokens` tokens.

    * Short text becomes a single chunk.
    * A chunk never cuts a sentence, unless that one sentence alone is too long;
      then it is split by words.
    * Each chunk starts with up to `overlap_tokens` tokens from the end of the previous
      chunk: whole sentences where possible, the last words of a sentence when that
      sentence alone is longer than the overlap.
    """
    if max_tokens <= 0 or overlap_tokens < 0:
        raise ValueError("max_tokens must be > 0 and overlap_tokens >= 0")
    overlap_tokens = min(overlap_tokens, max_tokens // 2)

    units: list[_Unit] = []
    for unit in split_units(text):
        tokens = count_tokens(unit)
        if tokens <= max_tokens:
            units.append((unit, tokens))
        else:
            # Leave room for the overlap that will be put in front of each piece.
            units.extend(_split_by_words(unit, count_tokens, max_tokens - overlap_tokens))

    chunks: list[str] = []
    current: list[_Unit] = []
    current_tokens = 0
    for unit, tokens in units:
        if current and current_tokens + tokens > max_tokens:
            chunks.append(_join(current))
            budget = min(overlap_tokens, max_tokens - tokens)
            current = _overlap_tail(current, budget, count_tokens)
            current_tokens = sum(t for _, t in current)
        current.append((unit, tokens))
        current_tokens += tokens
    if current:
        chunks.append(_join(current))
    return chunks


def _overlap_tail(units: list[_Unit], budget: int, count_tokens: TokenCounter) -> list[_Unit]:
    """The end of a finished chunk to repeat at the start of the next one."""
    if budget <= 0:
        return []
    tail: list[_Unit] = []
    total = 0
    # units[0] is never taken, so a chunk is never repeated in full.
    for unit, tokens in reversed(units[1:]):
        if total + tokens > budget:
            break
        tail.insert(0, (unit, tokens))
        total += tokens
    if tail:
        return tail
    last_unit, last_tokens = units[-1]
    if last_tokens > budget:
        return _last_words(last_unit, count_tokens, budget)
    return []


def _last_words(text: str, count_tokens: TokenCounter, budget: int) -> list[_Unit]:
    words: list[str] = []
    total = 0
    for word in reversed(text.split()):
        word_tokens = count_tokens(word)
        if total + word_tokens > budget:
            break
        words.insert(0, word)
        total += word_tokens
    return [(" ".join(words), total)] if words else []


def _split_by_words(text: str, count_tokens: TokenCounter, max_tokens: int) -> list[_Unit]:
    pieces: list[_Unit] = []
    words: list[str] = []
    tokens = 0
    for word in text.split():
        word_tokens = count_tokens(word)
        if words and tokens + word_tokens > max_tokens:
            pieces.append((" ".join(words), tokens))
            words, tokens = [], 0
        words.append(word)
        tokens += word_tokens
    if words:
        pieces.append((" ".join(words), tokens))
    return pieces


def _join(units: list[_Unit]) -> str:
    return " ".join(unit for unit, _ in units)


def escape_like(value: str) -> str:
    """Escape LIKE/ILIKE wildcards so user input is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def whole_word_regex(value: str) -> str:
    """Postgres regular expression matching `value` literally and not inside a longer word.

    `\\m` / `\\M` are Postgres word boundaries; they are only added next to word characters
    (a query ending in "@" has no word end to anchor).
    """
    start = r"\m" if re.match(r"\w", value[:1]) else ""
    end = r"\M" if re.match(r"\w", value[-1:]) else ""
    return start + re.escape(value) + end


def make_snippet(text: str, query: str, width: int = 240) -> str:
    """Return a ~`width`-char window of text, centred near the first query term if present."""
    text = " ".join(text.split())
    if len(text) <= width:
        return text

    lowered = text.lower()
    positions = [lowered.find(term) for term in _WORD.findall(query.lower()) if len(term) > 1]
    positions = [p for p in positions if p >= 0]
    if not positions:
        return text[:width].rstrip() + "…"

    start = max(0, min(positions) - width // 4)
    end = min(len(text), start + width)
    start = max(0, end - width)
    snippet = text[start:end].strip()
    return ("…" if start > 0 else "") + snippet + ("…" if end < len(text) else "")
