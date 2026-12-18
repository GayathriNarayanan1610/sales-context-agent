"""Grounding checks for free text the LLM writes (narratives, outreach drafts).

Free text is harder to verify than structured facts, so the rule is narrow and strict:
every number the model writes must be a number we gave it. A narrative that invents a
figure ("a 30% discount", "$250k") is replaced by a deterministic template.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_NUM = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?(?:\s?[km]\b)?", re.IGNORECASE)


def numbers_in(text: str) -> set[float]:
    out: set[float] = set()
    for m in _NUM.finditer(text):
        raw = m.group(0).lower().replace(",", "").replace(" ", "")
        mult = 1.0
        if raw.endswith("k"):
            raw, mult = raw[:-1], 1e3
        elif raw.endswith("m"):
            raw, mult = raw[:-1], 1e6
        try:
            out.add(float(raw) * mult)
        except ValueError:
            continue
    return out


def ungrounded_numbers(text: str, allowed: Iterable[float]) -> set[float]:
    """Numbers in `text` that are not in `allowed` (0.5% tolerance for rounding)."""
    allowed_list = list(allowed)

    def ok(x: float) -> bool:
        return any(abs(x - a) <= 0.005 * max(abs(a), 1.0) for a in allowed_list)

    return {x for x in numbers_in(text) if not ok(x)}
