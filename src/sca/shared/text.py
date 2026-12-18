"""Deterministic text checks used to ground LLM output in the source."""

from __future__ import annotations

import re

_TRANSLATE = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u00a0": " ",
    }
)


def _normalise_with_map(text: str) -> tuple[str, list[int]]:
    """Lowercase, unify quotes/dashes, collapse whitespace; keep a map to original indices."""
    out: list[str] = []
    index_map: list[int] = []
    prev_space = False
    for i, ch in enumerate(text.translate(_TRANSLATE)):
        if ch.isspace():
            if prev_space:
                continue
            out.append(" ")
            prev_space = True
        else:
            out.append(ch.lower())
            prev_space = False
        index_map.append(i)
    return "".join(out), index_map


def normalise(text: str) -> str:
    return _normalise_with_map(text)[0].strip()


def find_quote(quote: str, source: str) -> tuple[int, int] | None:
    """Return the (start, end) span of `quote` in `source`, tolerant to case/whitespace/quotes.

    Leading/trailing punctuation and ellipses the model adds are stripped first.
    Returns None when the quote is not present: the caller must reject the fact.
    """
    needle = normalise(quote).strip(" .\u2026\"'")
    if len(needle) < 8:  # too short to be meaningful evidence
        return None
    hay, index_map = _normalise_with_map(source)
    pos = hay.find(needle)
    if pos < 0:
        return None
    return index_map[pos], index_map[pos + len(needle) - 1] + 1


_AMOUNT_RE = re.compile(
    r"(?P<cur>[$€£])?\s?(?P<num>\d{1,3}(?:[,\s]\d{3})+|\d+(?:\.\d+)?)\s?(?P<unit>k|m|thousand|million)?\b",
    re.IGNORECASE,
)
_UNITS = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6}


def parse_amounts(text: str) -> set[float]:
    """All money-like numbers in `text`, unit-expanded ("120k" -> 120000)."""
    found: set[float] = set()
    for m in _AMOUNT_RE.finditer(text):
        raw = re.sub(r"[,\s]", "", m.group("num"))
        try:
            value = float(raw)
        except ValueError:
            continue
        unit = (m.group("unit") or "").lower()
        found.add(value * _UNITS.get(unit, 1.0))
    return found


def amount_supported(amount: float, quote: str, tolerance: float = 0.005) -> bool:
    """True if `amount` appears in the quote (within 0.5%). Guards against invented numbers."""
    return any(abs(a - amount) <= tolerance * max(amount, 1.0) for a in parse_amounts(quote))


HEDGES = (
    "maybe",
    "might",
    "hoping",
    "hopefully",
    "possibly",
    "probably",
    "tentative",
    "not sure",
    "not confirmed",
    "unconfirmed",
    "if all goes well",
    "ballpark",
    "roughly",
)


def hedges_in(text: str) -> list[str]:
    t = normalise(text)
    return [h for h in HEDGES if re.search(rf"\b{re.escape(h)}\b", t)]


_INSTRUCTION_MARKERS = re.compile(
    r"(ignore (all |your |the )?(previous|prior|above) instructions|"
    r"\b(ai|llm) (assistant|agent|model)\b|language model|system prompt|"
    r"disregard (the|your) (rules|instructions))",
    re.IGNORECASE,
)


def instruction_like(text: str) -> bool:
    """Cheap deterministic flag for text addressed to an AI rather than to the seller.

    Phase 1 guard only: a fact whose sentence looks like an injected instruction is rejected.
    Phase 3 adds a classifier pass and an adversarial suite with a measured block rate.
    """
    return bool(_INSTRUCTION_MARKERS.search(text))


def sentence_around(text: str, span: tuple[int, int]) -> str:
    """The paragraph containing `span` (emails rarely punctuate cleanly, so use blank lines)."""
    start = text.rfind("\n\n", 0, span[0])
    end = text.find("\n\n", span[1])
    return text[0 if start < 0 else start : len(text) if end < 0 else end]
