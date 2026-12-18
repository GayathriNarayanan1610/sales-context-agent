from pathlib import Path

import pytest
from pydantic import BaseModel

from sca.shared.llm import CassetteLLMClient, CassetteMissingError, ScriptedLLMClient


class Answer(BaseModel):
    text: str


def test_record_then_replay_roundtrip(tmp_path: Path) -> None:
    inner = ScriptedLLMClient({"t": Answer(text="hello")})
    rec = CassetteLLMClient(tmp_path, "record", inner)
    assert rec.structured(task="t", system="s", user="u", schema=Answer).text == "hello"

    replay = CassetteLLMClient(tmp_path, "replay")
    assert replay.structured(task="t", system="s", user="u", schema=Answer).text == "hello"


def test_prompt_change_invalidates_recording(tmp_path: Path) -> None:
    CassetteLLMClient(tmp_path, "record", ScriptedLLMClient({"t": Answer(text="x")})).structured(
        task="t", system="s", user="u", schema=Answer
    )
    with pytest.raises(CassetteMissingError):
        CassetteLLMClient(tmp_path, "replay").structured(
            task="t", system="s v2", user="u", schema=Answer
        )


def test_record_mode_requires_inner_client(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="inner"):
        CassetteLLMClient(tmp_path, "record")


def test_record_mode_only_calls_the_model_for_missing_recordings(tmp_path: Path) -> None:
    inner = ScriptedLLMClient({"t": Answer(text="first")})
    CassetteLLMClient(tmp_path, "record", inner).structured(
        task="t", system="s", user="u", schema=Answer
    )
    inner2 = ScriptedLLMClient({"t": Answer(text="second")})
    again = CassetteLLMClient(tmp_path, "record", inner2).structured(
        task="t", system="s", user="u", schema=Answer
    )
    assert again.text == "first" and inner2.calls == []
