"""Run coroutines on an event loop psycopg can use.

On Windows, asyncio defaults to the Proactor loop, which psycopg's async mode does not
support. Everything that starts an event loop (CLI, tests) goes through `run`, or uses
`loop_factory()`, so the same code works on Windows, macOS and Linux.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Coroutine
from typing import Any


def loop_factory() -> Callable[[], asyncio.AbstractEventLoop] | None:
    return asyncio.SelectorEventLoop if sys.platform == "win32" else None


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro, loop_factory=loop_factory())
