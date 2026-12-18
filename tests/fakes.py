"""Offline stand-ins for the LLM: per-account oracle extraction, canned narrative and draft."""

from __future__ import annotations

import re
from typing import TypeVar

from pydantic import BaseModel

from sca.agents.profile_action.action import ActionDraft
from sca.agents.risk_health.agent import HealthNarrative
from tests.oracle import oracle_extraction
from tests.support import load_golden

T = TypeVar("T", bound=BaseModel)


class OracleLLM:
    """Routes by task. `narrative` / `draft` let a test inject ungrounded text."""

    def __init__(
        self, narrative: HealthNarrative | None = None, draft: ActionDraft | None = None
    ) -> None:
        self.narrative = narrative or HealthNarrative(
            summary="The deal is progressing with clear requirements.", top_concern=None
        )
        self.draft = draft or ActionDraft(
            action="Send the proposal",
            rationale="Requirements and budget are clear.",
            draft_subject="Proposal",
            draft_body="Hi, please find the proposal attached.",
        )
        self.calls: list[str] = []

    def structured(self, *, task: str, system: str, user: str, schema: type[T]) -> T:
        self.calls.append(task)
        if task == "extract":
            key = re.search(r"Account: (ACC-\d+)", user)
            assert key, "extraction prompt must name the account"
            out: BaseModel = oracle_extraction(load_golden(key.group(1)))
        elif task == "health":
            out = self.narrative
        elif task == "action":
            out = self.draft
        else:
            raise KeyError(task)
        return schema.model_validate(out.model_dump())
