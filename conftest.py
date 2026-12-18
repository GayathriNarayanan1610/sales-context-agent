"""Root conftest: fixtures shared by tests/ and evals/ are defined in tests/support.py."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Mapping
from typing import Any

from tests.support import oracle_service, settings

__all__ = ["oracle_service", "settings"]

if sys.platform == "win32" or "--selector-loop" in sys.argv:

    def pytest_asyncio_loop_factories(
        config: Any, item: Any
    ) -> Mapping[str, Callable[[], asyncio.AbstractEventLoop]]:
        """psycopg's async mode cannot run on Windows' default Proactor loop."""
        return {"selector": asyncio.SelectorEventLoop}


def pytest_addoption(parser: Any) -> None:
    parser.addoption(
        "--selector-loop",
        action="store_true",
        help="force the selector event loop (what Windows uses)",
    )
