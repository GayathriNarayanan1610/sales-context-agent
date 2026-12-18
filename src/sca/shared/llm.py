"""LLM access behind one small interface.

- `LiteLLMClient`: Azure OpenAI primary, Anthropic fallback, via a LiteLLM Router.
- `CassetteLLMClient`: record/replay wrapper so evals and CI run without API keys.
- `ScriptedLLMClient`: canned responses for unit tests.

Agents depend only on the `LLMClient` protocol, never on LiteLLM directly.
"""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar

from pydantic import BaseModel, SecretStr

from sca.config import Settings
from sca.shared.tracing import Tracer

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


class LLMClient(Protocol):
    def structured(self, *, task: str, system: str, user: str, schema: type[T]) -> T:
        """Return the model's answer parsed and validated as `schema`."""
        ...


class CassetteMissingError(RuntimeError):
    """Replay mode asked for a response that was never recorded."""


class LiteLLMClient:
    """One LiteLLM Router over every configured provider, tried in order with fallbacks.

    Order: Azure OpenAI, then Anthropic, then any `SCA_ALT_MODEL` (Gemini, Groq, Ollama...).
    Each call is recorded as a Langfuse generation with model, token usage and cost.
    """

    def __init__(self, settings: Settings, tracer: Tracer | None = None) -> None:
        from litellm.router import Router  # imported lazily: heavy import, not needed in replay

        self._tracer = tracer
        chain: list[dict[str, Any]] = []

        azure_key = _secret(settings.azure_api_key)
        azure_base = (settings.azure_api_base or "").strip()
        if azure_key and azure_base and "<" not in azure_base:  # skip blanks and placeholders
            chain.append(
                {
                    "model": f"azure/{settings.azure_deployment}",
                    "api_base": azure_base,
                    "api_key": azure_key,
                    "api_version": settings.azure_api_version,
                    "timeout": settings.llm_timeout_s,
                    "temperature": 0,
                }
            )
        anthropic_key = _secret(settings.anthropic_api_key)
        if anthropic_key:
            # Newer Claude models accept only the default temperature, so none is set here.
            chain.append(
                {
                    "model": f"anthropic/{settings.anthropic_model}",
                    "api_key": anthropic_key,
                    "timeout": settings.llm_timeout_s,
                }
            )
        if settings.alt_model:
            alt: dict[str, Any] = {"model": settings.alt_model, "timeout": settings.llm_timeout_s}
            if _secret(settings.alt_api_key):
                alt["api_key"] = _secret(settings.alt_api_key)
            if settings.alt_api_base:
                alt["api_base"] = settings.alt_api_base
            chain.append(alt)

        if not chain:
            raise ValueError(
                "live mode needs Azure (SCA_AZURE_API_BASE + SCA_AZURE_API_KEY), "
                "SCA_ANTHROPIC_API_KEY or SCA_ALT_MODEL"
            )
        self._models = [d["model"] for d in chain]
        model_list = [{"model_name": f"m{i}", "litellm_params": d} for i, d in enumerate(chain)]
        fallbacks = [{"m0": [f"m{i}" for i in range(1, len(chain))]}] if len(chain) > 1 else []
        self._router = Router(
            model_list=model_list,
            fallbacks=fallbacks,
            num_retries=settings.llm_max_retries,
        )

    def structured(self, *, task: str, system: str, user: str, schema: type[T]) -> T:
        import litellm

        tracer = self._tracer
        span_cm = (
            tracer.span(
                f"llm.{task}",
                as_type="generation",
                model=self._models[0],
                input=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            )
            if tracer is not None
            else nullcontext(None)
        )
        with span_cm as gen:
            response = self._router.completion(
                model="m0",
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                response_format=schema,
                metadata={"task": task},
            )
            content = response.choices[0].message.content
            result = schema.model_validate_json(content)
            if gen is not None:
                usage = getattr(response, "usage", None)
                try:
                    cost = float(litellm.completion_cost(completion_response=response))
                except Exception:  # unknown model pricing must never fail the call
                    cost = None
                gen.update(
                    output=result.model_dump(mode="json"),
                    model=getattr(response, "model", None) or self._models[0],
                    usage_details={
                        "input": int(getattr(usage, "prompt_tokens", 0) or 0),
                        "output": int(getattr(usage, "completion_tokens", 0) or 0),
                    },
                    cost_details={"total": cost} if cost is not None else None,
                )
            return result


def _secret(value: SecretStr | None) -> str:
    return value.get_secret_value().strip() if value is not None else ""


def _cassette_key(task: str, system: str, user: str, schema: type[BaseModel]) -> str:
    payload = json.dumps(
        {
            "task": task,
            "system": system,
            "user": user,
            "schema": schema.model_json_schema(),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:24]


class CassetteLLMClient:
    """Records live responses to JSON files, or replays them offline.

    The key covers the prompt *and* the output schema, so any prompt or schema change
    invalidates old recordings instead of silently replaying stale answers.
    """

    def __init__(
        self,
        cassette_dir: Path,
        mode: Literal["record", "replay"],
        inner: LLMClient | None = None,
    ) -> None:
        if mode == "record" and inner is None:
            raise ValueError("record mode needs a live inner client")
        self._dir = cassette_dir
        self._mode = mode
        self._inner = inner
        self._dir.mkdir(parents=True, exist_ok=True)

    def structured(self, *, task: str, system: str, user: str, schema: type[T]) -> T:
        key = _cassette_key(task, system, user, schema)
        path = self._dir / f"{task}-{key}.json"

        if path.exists():  # replay, and record mode only fills in what is missing
            return schema.model_validate_json(json.loads(path.read_text())["response"])
        if self._mode == "replay":
            raise CassetteMissingError(
                f"No recording for task={task} key={key}. Run `make record` with live keys."
            )

        assert self._inner is not None
        result = self._inner.structured(task=task, system=system, user=user, schema=schema)
        path.write_text(
            json.dumps(
                {
                    "task": task,
                    "key": key,
                    "schema": schema.__name__,
                    "response": result.model_dump_json(),
                },
                indent=2,
            )
        )
        log.info("recorded cassette %s", path.name)
        return result


class ScriptedLLMClient:
    """Test double: returns pre-built responses keyed by task name, and records calls."""

    def __init__(self, responses: dict[str, BaseModel]) -> None:
        self._responses = responses
        self.calls: list[dict[str, str]] = []

    def structured(self, *, task: str, system: str, user: str, schema: type[T]) -> T:
        self.calls.append({"task": task, "system": system, "user": user})
        response = self._responses[task]
        return schema.model_validate(response.model_dump())


def build_llm_client(settings: Settings, tracer: Tracer | None = None) -> LLMClient:
    if settings.llm_mode == "live":
        return LiteLLMClient(settings, tracer)
    if settings.llm_mode == "record":
        return CassetteLLMClient(settings.cassette_dir, "record", LiteLLMClient(settings, tracer))
    return CassetteLLMClient(settings.cassette_dir, "replay")
