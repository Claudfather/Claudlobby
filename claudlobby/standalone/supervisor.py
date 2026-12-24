"""Typed operations on the host service manager, using the adapter's bounded runner."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import sys
from typing import Literal, NamedTuple, Protocol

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


@dataclass(frozen=True)
class Catalog:
    """Ordered native observations. Keep every search path and both Linux listings."""
    manager: Literal["Linux", "Darwin"]
    directories: tuple[str, ...]
    installed: tuple[str, ...] = ()
    loaded: tuple[str, ...] = ()
    domain: str = ""
    jobs: str = ""

    def record(self) -> str:
        """Preserve the exact catalog included in enrollment receipts and their digests."""
        rows = ["manager\t" + self.manager]
        if self.domain:
            rows.append("domain\t" + self.domain)
        rows.extend("directory\t" + path for path in self.directories)
        if self.manager == "Darwin":
            rows.append(self.jobs)
        else:
            rows.extend("installed\t" + name for name in self.installed)
            rows.extend("loaded\t" + name for name in self.loaded)
        return "\n".join(rows) + "\n"


class UnitRef(NamedTuple):
    file: str
    target: str


class UnitState(NamedTuple):
    file_state: str
    load: str
    active: str

    def __str__(self) -> str:
        """The existing update journal and activation receipt format."""
        return " ".join(self)


class Supervisor(Protocol):
    def disabled(self, domain: str) -> dict[str, str]: ...
    def catalog(self, names: tuple[str, ...]) -> Catalog: ...
    def state(self, unit: UnitRef) -> UnitState: ...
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
