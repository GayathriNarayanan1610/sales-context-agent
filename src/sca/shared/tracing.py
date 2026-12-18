"""Tracing through Langfuse, with a no-op fallback when no keys are configured.

One run = one trace. Every agent node is a span; every LLM call is a generation with model,
tokens and cost. When the supervisor calls a remote agent over A2A it sends the current
`trace_id` and `parent_span_id` in the message metadata, and the remote agent opens its spans
under that parent, so the whole multi-service run shows as one tree in Langfuse.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any, Protocol

from sca.config import Settings, get_settings

log = logging.getLogger(__name__)


class Span(Protocol):
    def update(self, **kwargs: Any) -> Any: ...


class _NoopSpan:
    def update(self, **kwargs: Any) -> None:
        return None


class Tracer:
    def __init__(self, settings: Settings, client: Any = None) -> None:
        self._lf: Any = client  # tests inject a Langfuse client with an in-memory exporter
        secret = settings.langfuse_secret_key
        if client is None and settings.langfuse_public_key and secret and secret.get_secret_value():
            from langfuse import Langfuse

            self._lf = Langfuse(
                public_key=settings.langfuse_public_key,
                secret_key=secret.get_secret_value(),
                base_url=settings.langfuse_base_url,
                environment=settings.environment,
            )
            log.info("Langfuse tracing enabled (%s)", settings.langfuse_base_url)

    @property
    def enabled(self) -> bool:
        return self._lf is not None

    @contextmanager
    def span(
        self,
        name: str,
        *,
        as_type: str = "span",
        input: Any = None,
        metadata: dict[str, Any] | None = None,
        trace_context: dict[str, str] | None = None,
        model: str | None = None,
    ) -> Iterator[Span]:
        if self._lf is None:
            yield _NoopSpan()
            return
        kwargs: dict[str, Any] = {
            "name": name,
            "as_type": as_type,
            "input": input,
            "metadata": metadata,
        }
        if trace_context:
            kwargs["trace_context"] = trace_context
        if model:
            kwargs["model"] = model
        with self._lf.start_as_current_observation(**kwargs) as obs:
            yield obs

    def current_context(self) -> dict[str, str]:
        """IDs to forward to a remote agent so its spans join this trace."""
        if self._lf is None:
            return {}
        trace_id = self._lf.get_current_trace_id()
        span_id = self._lf.get_current_observation_id()
        out: dict[str, str] = {}
        if trace_id:
            out["trace_id"] = trace_id
        if span_id:
            out["parent_span_id"] = span_id
        return out

    def trace_url(self) -> str | None:
        if self._lf is None:
            return None
        try:  # resolves the project id over HTTP; tracing must never fail a run
            url: str | None = self._lf.get_trace_url()
        except Exception:
            log.warning("could not resolve Langfuse trace URL", exc_info=True)
            return None
        return url

    def flush(self) -> None:
        if self._lf is not None:
            try:
                self._lf.flush()
            except Exception:
                log.warning("Langfuse flush failed", exc_info=True)


@lru_cache
def get_tracer() -> Tracer:
    return Tracer(get_settings())
