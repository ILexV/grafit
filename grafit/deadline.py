"""One monotonic budget across nested graph queries and embedding requests."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import time

_end: ContextVar[float | None] = ContextVar('grafit_deadline', default=None)


@contextmanager
def limit(budget_ms: int):
    if not 1 <= budget_ms <= 300_000:
        raise ValueError('budget_ms: 1…300000')
    end = time.monotonic() + budget_ms / 1000
    outer = _end.get()
    token = _end.set(min(outer, end) if outer is not None else end)
    try:
        yield
    finally:
        _end.reset(token)


def remaining() -> float | None:
    end = _end.get()
    if end is None:
        return None
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError('Исчерпан бюджет запроса Grafit')
    return left
