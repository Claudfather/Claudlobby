"""How long each step of one request took, for one plain log line.

A collector holds phase names and whole milliseconds only, never an identifier,
a message text or a secret. ``phase`` is free where nothing collects, so the
owning code can name its steps without knowing who, if anyone, is listening.
The collector follows the request into worker threads through its context.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import time

_PHASES: ContextVar[list | None] = ContextVar("phase_timing", default=None)


@contextmanager
def collecting():
    """Collect the phases timed inside this block; yields the list they land in."""
    phases: list[tuple[str, int]] = []
    token = _PHASES.set(phases)
    try:
        yield phases
    finally:
        _PHASES.reset(token)


@contextmanager
def phase(name: str):
    phases = _PHASES.get()
    if phases is None:
        yield
        return
    start = time.monotonic()
    try:
        yield
    finally:
        phases.append((name, round((time.monotonic() - start) * 1000)))


def describe(phases) -> str:
    return ", ".join(f"{name} {ms} ms" for name, ms in phases)
