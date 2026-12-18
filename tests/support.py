from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sca.config import REPO_ROOT, Settings

GOLDEN = REPO_ROOT / "evals" / "golden"
ANCHOR = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)  # "today" in the synthetic world
PG_URL = os.environ.get("SCA_TEST_DATABASE_URL")


def load_golden(key: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((GOLDEN / f"{key}.json").read_text())
    return data


def make_settings(tmp_path: Path | None = None, **kw: Any) -> Settings:
    base: dict[str, Any] = {
        "crm_mode": "mock",
        "llm_mode": "replay",
        "golden_dir": GOLDEN,
        "langfuse_public_key": None,
        "email_agent_url": None,
        "risk_agent_url": None,
    }
    if tmp_path is not None:
        base["cassette_dir"] = tmp_path / "cassettes"
    return Settings(_env_file=None, **(base | kw))  # type: ignore[call-arg]


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
async def oracle_service(settings: Settings) -> AsyncIterator[Any]:
    from sca.runs.service import open_service
    from sca.shared.tracing import Tracer
    from tests.fakes import OracleLLM

    async with open_service(settings, Tracer(settings), in_memory=True, llm=OracleLLM()) as svc:
        yield svc


def requires_pg() -> Any:
    return pytest.mark.skipif(PG_URL is None, reason="set SCA_TEST_DATABASE_URL to run")
