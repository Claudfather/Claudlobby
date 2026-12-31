"""Typed operations on the host service manager, using the adapter's bounded runner."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, IntEnum
from pathlib import Path
import re
import subprocess
import sys
from typing import TYPE_CHECKING, Literal, NamedTuple, Protocol

if TYPE_CHECKING:
    from .supervisor_lifecycle import PrivateServer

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


class JobWitness(NamedTuple):
    pid: int
    group: str


@dataclass(frozen=True)
class JobStopResult:
    """Manager response only. The job owner must still prove quiet and removal."""
    attempted: bool
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def confirmed(self) -> bool:
        return self.attempted and not self.returncode and not self.stdout


@dataclass(frozen=True)
class JobEffect:
    """A reset can have been attempted without invoking the job."""
    attempted: bool
    outcome: Literal["enrolled", "already-enrolled", "already-running", "run-requested", "enabled", "removed"] | None
    invoked: bool = False

    @classmethod
    def started(cls, result: subprocess.CompletedProcess, *, silent: bool = True) -> JobEffect:
        confirmed = silent and not result.returncode and not result.stdout
        return cls(attempted=True, outcome="run-requested" if confirmed else None, invoked=True)


@dataclass(frozen=True)
class ActivationResult:
    """A successful manager call does not establish application readiness."""
    attempted: bool
    returncode: int
    refusal: str | None = None


class StartCause(NamedTuple):
    directory: str
    cause: str
    ask: bool = False

    def record(self, boot_id: Callable[[], str]) -> Path | None:
        """Leave the single-use note consumed by start-bot.sh on this boot."""
        if not self.directory or not self.cause:
            return None
        path = Path(self.directory) / "data/.start-cause"
        if not re.fullmatch("[a-z]+", self.cause):
            print(f"start cause not recorded: {self.cause} is not one lowercase word", file=sys.stderr)
            return path
        try:
            boot = boot_id()
        except (OSError, UnicodeError, subprocess.SubprocessError, SupervisorRefused):
            boot = ""
        if not re.fullmatch("[a-fA-F0-9-]+", boot):
            print(f"start cause {self.cause} not recorded: no boot ID", file=sys.stderr)
            return path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{self.cause} {boot}\n")
        except OSError:
            print(f"start cause {self.cause} not recorded in {path}", file=sys.stderr)
        return path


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


UnitQuery = tuple[Literal["state", "snapshot", "quiet"], UnitRef]
StartVerdict = Literal["starting", "looping", "overdue", "over", "none"]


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

    def restorable(self) -> UnitState:
        if self.file_state not in {"enabled", "enabled-runtime", "disabled", "static",
                                    "masked", "masked-runtime", "unchanged"}:
            raise SupervisorRefused("unit file state cannot be restored")
        return self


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
    def bot_enroll(self, source: Path, unit: UnitRef, note: StartCause) -> ActivationResult: ...
    def bot_disenroll(self, source: Path, unit: UnitRef, server: PrivateServer) -> ActivationResult: ...
    def stop_private_server(self, server: PrivateServer) -> ActivationResult: ...
    def activation_pause(self, unit: UnitRef, saved: UnitState, caller: str, owner: str,
                         server: PrivateServer | None) -> ActivationResult: ...
    def activation_retire(self, unit: UnitRef) -> ActivationResult: ...
    def activation_start(self, unit: UnitRef, note: StartCause) -> ActivationResult: ...
    def activation_resume(self, unit: UnitRef, saved: UnitState, note: StartCause) -> ActivationResult: ...
    def observe_units(self, asks: tuple[UnitQuery, ...]) -> tuple[UnitState | Quiet | None, ...]: ...
    def activation_pause_each(self, caller: str, units: tuple[UnitRef, ...]) -> tuple[bool, ...]: ...
    def activation_resume_each(self, plans: tuple[tuple[UnitRef, UnitState], ...]) -> tuple[bool, ...]: ...
    def reload_manager(self) -> ManagerReload: ...
    def job_witness(self, unit: UnitRef) -> JobWitness: ...
    def stop_job(self, source: Path, unit: UnitRef, expected_pid: int) -> JobStopResult: ...
    def run_host_job(self, unit: UnitRef) -> JobEffect: ...
    def run_update_job(self, unit: UnitRef) -> JobEffect: ...
    def enroll_update_job(self, unit: UnitRef) -> JobEffect: ...
    def set_restart_notice(self, unit: UnitRef, *, on: bool) -> JobEffect: ...
    def service_status(self, label: str) -> ServiceStatus: ...
    def start_verdict(self, label: str) -> StartVerdict | None: ...
    def service_enrolled(self, label: str) -> bool: ...
    def callers(self, caller: str, units: tuple[UnitRef, ...]) -> tuple[Caller, ...]: ...
    def update_job_exec(self, unit: UnitRef) -> ExecStart: ...
    def quiet(self, unit: UnitRef, known_group: str, settle_s: int) -> Quiet: ...
    def job_run_properties(self, names: tuple[str, ...]) -> PropertyRead: ...
    def properties(self, names: tuple[str, ...]) -> PropertyRead: ...
    def launchd_batch(self, domain: str, labels: tuple[str, ...]) -> dict[str, PropertyRead]: ...
    def disabled(self, domain: str) -> dict[str, str]: ...
    def catalog(self, names: tuple[str, ...]) -> Catalog: ...
    def stopped_members(self, unit: UnitRef) -> int: ...
    def state(self, unit: UnitRef) -> UnitState: ...
    def failed_units(self) -> FailedUnits: ...


class Read:
    """Bound native commands and retain both streams for property reads."""

    def __init__(self, run: Callable[[list[str]], subprocess.CompletedProcess], operation: str):
        self.run = run
        self.operation = operation

    def noted_start(self, argv: list[str], note: StartCause, boot_id: Callable[[], str]) -> int:
        path = note.record(boot_id)
        status = None
        try:
            status = self.run(argv).returncode
        except OSError:
            # The command could not be started. A timeout leaves delivery uncertain.
            status = 1
            raise
        finally:
            if path and status:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    print(f"start cause note left in {path} after a failed start", file=sys.stderr)
        return status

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
