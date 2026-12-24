"""Typed operations on the host service manager, using the adapter's bounded runner."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, IntEnum
import subprocess
import sys
from typing import Literal, NamedTuple, Protocol

from . import supervisor_caller
from .supervision_inventory import InventoryError


class SupervisorRefused(InventoryError):
    """The requested observation failed or an effect was refused before invocation."""


@dataclass(frozen=True)
class ManagerReload:
    attempted: bool
    returncode: int
    silent: bool

    @property
    def confirmed(self) -> bool:
        """Job removal requires a successful reload without extra output."""
        return self.attempted and self.returncode == 0 and self.silent


@dataclass(frozen=True)
class JobEffect:
    """A reset can have been attempted without invoking the job."""
    attempted: bool
    outcome: Literal["enrolled", "already-enrolled", "already-running", "run-requested"] | None
    invoked: bool = False

    @classmethod
    def started(cls, result: subprocess.CompletedProcess, *, silent: bool = True) -> JobEffect:
        confirmed = silent and not result.returncode and not result.stdout
        return cls(attempted=True, outcome="run-requested" if confirmed else None, invoked=True)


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


class ServiceStatus(NamedTuple):
    """Display-only legacy probe. A loaded job does not establish ownership."""
    active: bool
    substate: str


class UnitState(NamedTuple):
    file_state: str
    load: str
    active: str

    def __str__(self) -> str:
        """The existing update journal and activation receipt format."""
        return " ".join(self)


class PropertyRead(NamedTuple):
    """A launchd miss needs both status 113 and its specific diagnostic."""
    returncode: int
    stdout: str
    stderr: str

    @classmethod
    def from_process(cls, result):
        return cls(result.returncode, result.stdout, result.stderr)

    def require(self) -> str:
        if self.returncode:
            raise SupervisorRefused(f"svc_inventory_properties failed ({self.returncode}): {self.stderr.strip()}")
        return self.stdout


class Quiet(Enum):
    """Keep existing journal evidence stable across interrupted updates."""
    EMPTY = "inactive\tcgroup-empty"
    NO_GROUP = "inactive\tno-cgroup-witness"

    def __str__(self):
        return self.value


class ExecStart(NamedTuple):
    """One systemd command with its original argument boundaries."""
    executable: str
    argv: tuple[str, ...]
    ignore_failure: bool


class Caller(IntEnum):
    EXTERNAL = 0
    MEMBER = 1
    UNKNOWN = 3


def caller_results(read: Read, caller: str, checks: list[Caller | tuple[str, str]]) -> tuple[Caller, ...]:
    """Combine manager-only answers with one stable kernel observation, in request order."""
    pending = [part for check in checks if isinstance(check, tuple) for part in check]
    answers = supervisor_caller.each(caller, pending, run=read.run) if pending else []
    if len(answers) * 2 != len(pending) or any(type(rc) is not int or rc not in (0, 1, 3) for rc in answers):
        raise SupervisorRefused("incomplete caller evidence")
    results = iter(answers)
    return tuple(Caller(next(results)) if isinstance(check, tuple) else check for check in checks)


class Supervisor(Protocol):
    def reload_manager(self) -> ManagerReload: ...
    def run_host_job(self, unit: UnitRef) -> JobEffect: ...
    def run_update_job(self, unit: UnitRef) -> JobEffect: ...
    def enroll_update_job(self, unit: UnitRef) -> JobEffect: ...
    def service_status(self, label: str) -> ServiceStatus: ...
    def service_enrolled(self, label: str) -> bool: ...
    def callers(self, caller: str, units: tuple[UnitRef, ...]) -> tuple[Caller, ...]: ...
    def update_job_exec(self, unit: UnitRef) -> ExecStart: ...
    def quiet(self, unit: UnitRef, known_group: str, settle_s: int) -> Quiet: ...
    def properties(self, names: tuple[str, ...]) -> PropertyRead: ...
    def launchd_batch(self, domain: str, labels: tuple[str, ...]) -> dict[str, PropertyRead]: ...
    def disabled(self, domain: str) -> dict[str, str]: ...
    def catalog(self, names: tuple[str, ...]) -> Catalog: ...
    def stopped_members(self, unit: UnitRef) -> int: ...
    def state(self, unit: UnitRef) -> UnitState: ...
    def failed_units(self) -> FailedUnits: ...


class Read:
    """Keep native status and both streams for a property read."""

    def __init__(self, run: Callable[[list[str]], subprocess.CompletedProcess], operation: str):
        self.run = run
        self.operation = operation

    def __call__(self, argv: list[str]) -> str:
        result = self.run(argv)
        if result.returncode:
            raise SupervisorRefused(f"{self.operation} failed: {result.stderr.strip()}")
        if isinstance(result.stdout, bytes):
            try:
                return result.stdout.decode()
            except UnicodeDecodeError as exc:
                raise SupervisorRefused(f"{self.operation} returned invalid text") from exc
        return result.stdout


def select(read: Read) -> Supervisor:
    if sys.platform == "linux":
        from .supervisor_systemd import Systemd
        return Systemd(read)
    if sys.platform == "darwin":
        from .supervisor_launchd import Launchd
        return Launchd(read)
    raise SupervisorRefused("unsupported native service manager")
