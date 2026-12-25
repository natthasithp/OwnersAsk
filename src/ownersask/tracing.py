"""Logfire, loaded only when tracing is on.

With ``Settings(tracing=False)`` nothing here imports logfire, so a host that
has its own logging pays neither the memory nor the import time.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator


class NoTrace:
    """Stands in for the few logfire calls OwnersAsk makes."""

    @contextmanager
    def span(self, _message: str, **_attrs: Any) -> Iterator["NoTrace"]:
        yield self

    def set_attributes(self, _attrs: dict[str, Any]) -> None:
        return None

    def info(self, _message: str, **_attrs: Any) -> None:
        return None


def tracer(enabled: bool) -> Any:
    """The logfire module, or a stand-in that does nothing."""
    if not enabled:
        return NoTrace()
    import logfire

    return logfire
