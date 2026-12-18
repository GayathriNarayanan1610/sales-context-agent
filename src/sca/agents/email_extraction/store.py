"""Email sources. Phase 1 serves the labelled synthetic threads; Gmail arrives in Phase 3."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

from sca.shared.schemas import EmailThread


class EmailSource(Protocol):
    def get_threads(self, account_key: str, domain: str | None = None) -> list[EmailThread]: ...


class SyntheticEmailStore:
    """Reads `evals/golden/<KEY>.json` -> the "threads" block."""

    def __init__(self, golden_dir: Path) -> None:
        self._dir = golden_dir

    def get_threads(self, account_key: str, domain: str | None = None) -> list[EmailThread]:
        path = self._dir / f"{account_key}.json"
        if not path.exists():
            return []
        raw = json.loads(path.read_text())["threads"]
        return [EmailThread.model_validate(t) for t in raw]
