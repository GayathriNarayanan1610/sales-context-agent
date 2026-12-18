"""PII redaction before any LLM call, with placeholders mapped back afterwards.

Redacted: email addresses, phone numbers, IBANs and payment-card numbers (Luhn-checked).
Deliberately NOT redacted: person names and company names. They are the business data this
agent exists to extract (decision-makers, contacts) and reconcile against the CRM; masking
them would make the core task impossible. Postal addresses are not reliably detectable by
pattern and are left to a later NER pass.

The same value always gets the same placeholder within one account, so the model can still
tell that two messages came from the same sender.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# +44 20 7946 0958, (020) 7946-0958, 98400 12345, +91-98400-12345. Commas are not separators,
# so money ("9,900,000") never matches; ISO dates have a 2-digit middle group and never match.
_PHONE = re.compile(
    r"(?<![\w$€£])(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,5}\)[\s.-]?)?\d{2,5}[\s.-]\d{3,5}(?:[\s.-]\d{3,5})?(?![\w%])"
)
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,4})?\b")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


@dataclass
class Redactor:
    """Stateful per account: placeholders stay stable across all of an account's messages."""

    forward: dict[str, str] = field(default_factory=dict)  # original -> placeholder
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def reverse(self) -> dict[str, str]:
        return {v: k for k, v in self.forward.items()}

    def _token(self, kind: str, value: str) -> str:
        if value not in self.forward:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            self.forward[value] = f"<{kind}_{self.counts[kind]}>"
        return self.forward[value]

    def redact(self, text: str) -> str:
        text = _EMAIL.sub(lambda m: self._token("EMAIL", m.group(0)), text)
        text = _IBAN.sub(lambda m: self._token("IBAN", m.group(0)), text)

        def card(m: re.Match[str]) -> str:
            digits = re.sub(r"\D", "", m.group(0))
            return self._token("CARD", m.group(0)) if _luhn_ok(digits) else m.group(0)

        text = _CARD.sub(card, text)

        def phone(m: re.Match[str]) -> str:
            digits = re.sub(r"\D", "", m.group(0))
            return self._token("PHONE", m.group(0)) if 9 <= len(digits) <= 15 else m.group(0)

        return _PHONE.sub(phone, text)

    def restore(self, text: str) -> str:
        for placeholder, original in sorted(self.reverse.items(), key=lambda kv: -len(kv[0])):
            text = text.replace(placeholder, original)
        return text
