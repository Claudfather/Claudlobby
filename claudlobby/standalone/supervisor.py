"""Typed operations on the host service manager, using the adapter's bounded runner."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import sys
from typing import Literal, Protocol

from .supervision_inventory import InventoryError


class SupervisorRefused(InventoryError):
    """The manager could not establish the requested observation."""


@dataclass(frozen=True)
class UnitObservation:
    name: str
    state: Literal["failed", "running", "unknown"]
    detail: str


@dataclass(frozen=True)
class FailedUnits:
    manager: Literal["Linux", "Darwin"]
    units: tuple[UnitObservation, ...]


class Supervisor(Protocol):
    def failed_units(self) -> FailedUnits: ...


Read = Callable[[list[str]], str]


def select(read: Read) -> Supervisor:
    if sys.platform == "linux":
        from .supervisor_systemd import Systemd
        return Systemd(read)
    if sys.platform == "darwin":
        from .supervisor_launchd import Launchd
        return Launchd(read)
    raise SupervisorRefused("unsupported native service manager")
