"""Direct operations on the systemd user manager."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple
import re
import time

from .supervision_inventory import InventoryError, _SYSTEMD_NAME, _key_values, _show_blocks, runtime_mask, runtime_unit_directory
from .supervisor_lifecycle import Lifecycle, PrivateServer, definition
from .supervisor import (
    ActivationResult, Caller, Catalog, ExecStart, FailedUnits, JobEffect, JobStopResult, JobWitness, ManagerReload, PropertyRead,
    Quiet, ServiceStatus, StartCause, StartVerdict, SupervisorRefused, UnitObservation, UnitQuery, UnitRef, UnitState, caller_results,
)


_UNIT = ("Id", "LoadState", "ActiveState", "SubState", "UnitFileState", "FragmentPath")
_SERVICE = ("ControlGroup", "MainPID", "ControlPID")


_CGROUP_ROOT = Path("/sys/fs/cgroup")
SYSTEMCTL = "/usr/bin/systemctl"


def page_picture_command(unit: str, rules: dict[str, str], argv: list[str]) -> list[str]:
    """The approval card keeps the pipes to its transient browser service."""
    return ["/usr/bin/systemd-run", "--user", "--quiet", "--collect", "--pipe", f"--unit={unit}",
            *(f"--property={name}={value}" for name, value in rules.items()), "--", *argv]


def stop_page_picture(unit: str) -> None:
    """End the card's own service when closing its pipes did not suffice."""
    subprocess.run([SYSTEMCTL, "--user", "stop", unit], stdin=subprocess.DEVNULL, capture_output=True, timeout=10)


class RelayManager:
    """System relay only. The address owner supplies the authorized runner."""

    def __init__(self, uid: int):
        stem = f"claudlobby-owner-relay-{uid}"
        self.units = (stem + ".socket", stem + ".service")

    @staticmethod
    def reload(root):
        root(SYSTEMCTL, "daemon-reload")

    @staticmethod
    def show(look, name, properties):
        return look(SYSTEMCTL, "show", name, "--property=" + properties)

    def enable(self, root):
        root(SYSTEMCTL, "--quiet", "enable", "--now", self.units[0])

    def disable(self, root, *, removing=False):
        if removing:
            # Removal may resume after either file disappeared. The owner
            # checks the final state of both units after reloading.
            root(SYSTEMCTL, "--quiet", "disable", "--now", self.units[0], may_fail=True)
            root(SYSTEMCTL, "stop", *self.units, may_fail=True)
        else:
            root(SYSTEMCTL, "--quiet", "disable", "--now", self.units[0])


def _member_count(group: str) -> int:
    return len(_members(group))


def _members(group: str) -> list[str]:
    """Read processes in this cgroup v2 subtree. A collected group is empty."""
    if not group.startswith("/") or not group.strip("/") or ".." in group or "\n" in group:
        raise SupervisorRefused("invalid cgroup path")
    if not os.access(_CGROUP_ROOT / "cgroup.controllers", os.R_OK):
        raise SupervisorRefused("cgroup v2 unavailable")
    tree = _CGROUP_ROOT / group.lstrip("/")

    def failed(error):
        if not isinstance(error, FileNotFoundError):
            raise error

    members = []
    try:
        for root, _, files in os.walk(tree, onerror=failed):
            procs = Path(root) / "cgroup.procs"
            if "cgroup.procs" not in files or procs.is_symlink():
                if Path(root).exists():
                    raise SupervisorRefused("unreadable cgroup membership")
                continue
            try:
                with procs.open("rb") as stream:
                    for line in stream:
                        pid = line.strip()
                        if pid:
                            if not pid.isdigit():
                                raise SupervisorRefused("unreadable cgroup PID")
                            members.append(pid.decode("ascii"))
            except FileNotFoundError:
                if Path(root).exists():
                    raise
    except OSError as exc:
        raise SupervisorRefused("cannot verify cgroup membership") from exc
    return members


class _Observation(NamedTuple):
    state: UnitState
    substate: str
    group: str
    main_pid: str
    control_pid: str

    def quiet(self, group: str) -> Quiet | None:
        if self.state.active == "failed":
            if (self.main_pid, self.control_pid, self.group) != ("0", "0", ""):
                raise SupervisorRefused("failed unit still has process witnesses")
        elif self.state.active != "inactive":
            raise SupervisorRefused("unit remains active")
        if not group:
            return Quiet.NO_GROUP
        return Quiet.EMPTY if not _member_count(group) else None

    def stopped_members(self, known: str) -> list[str]:
        if known and self.group and known != self.group:
            raise SupervisorRefused("stopped unit changed cgroup")
        group = known or self.group
        return _members(group) if group else []

    def caller_check(self, target: str):
        active = self.state.active
        if self.group:
            return "cgroup", self.group
        if not target.endswith(".service"):
            return Caller.EXTERNAL
        if ((active == "failed" or (active == "activating" and self.substate == "auto-restart"))
                and self.main_pid == self.control_pid == "0"):
            return "unit", target
        if active in ("active", "activating", "deactivating"):
            return Caller.UNKNOWN
        return Caller.EXTERNAL


class Systemd(Lifecycle):

    def reload_manager(self) -> ManagerReload:
        try:
            result = self.read.run(["systemctl", "--user", "daemon-reload"])
        except (FileNotFoundError, PermissionError) as exc:
            raise SupervisorRefused("systemctl unavailable for reload") from exc
        return ManagerReload(attempted=True, returncode=result.returncode, silent=not result.stdout)

    @staticmethod
    def _boot_id() -> str:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()

    def _start(self, unit: UnitRef, note: StartCause) -> ActivationResult:
        status = self.read.noted_start(["systemctl", "--user", "start", *(["--no-block"] if note.ask else []), unit.target], note, self._boot_id)
        return ActivationResult(True, status)

    def activation_start(self, unit: UnitRef, note: StartCause) -> ActivationResult:
        self._validate(unit)
        if not unit.target.endswith((".service", ".timer")):
            raise SupervisorRefused("invalid candidate unit kind")
        reload = self.reload_manager()
        if reload.returncode:
            return ActivationResult(True, reload.returncode)
        try:
            state = self.state(unit)
            if state.active != "inactive":
                return ActivationResult(True, 3)
            if state.load == "masked":
                if state.file_state != "masked-runtime":
                    return ActivationResult(True, 3)
                unmask = self.read.run(["systemctl", "--user", "unmask", "--runtime", unit.target])
                if unmask.returncode:
                    return ActivationResult(True, unmask.returncode)
                reload = self.reload_manager()
                if reload.returncode:
                    return ActivationResult(True, reload.returncode)
            # An installed file can hide a surviving runtime mask from show.
            if os.path.lexists(runtime_unit_directory() / unit.target):
                return ActivationResult(True, 3)
            state = self.state(unit)
        except SupervisorRefused:
            return ActivationResult(True, 3)
        if state.load != "loaded" or state.active != "inactive":
            return ActivationResult(True, 3)
        return self._start(unit, note)

    @staticmethod
    def _validate_saved(saved: UnitState) -> None:
        masked = saved.file_state in ("masked", "masked-runtime")
        if masked:
            if saved.load != "masked" or saved.active != "inactive":
                raise SupervisorRefused("invalid saved mask")
        elif saved.load != "loaded" or saved.file_state not in ("enabled", "enabled-runtime", "disabled", "static"):
            raise SupervisorRefused("invalid saved systemd state")

    def activation_resume(self, unit: UnitRef, saved: UnitState, note: StartCause) -> ActivationResult:
        self._validate_saved(saved)
        masked = saved.load == "masked"
        self.state(unit)
        if not masked:
            unmask = self.read.run(["systemctl", "--user", "unmask", "--runtime", unit.target])
            if unmask.returncode:
                return ActivationResult(True, unmask.returncode)
        try:
            if self.state(unit)[:2] != saved[:2]:
                raise SupervisorRefused("restored systemd file state differs")
            if saved.active == "active":
                start = self._start(unit, note)
                if start.returncode:
                    return start
            final = self.state(unit)
            if final.load != saved.load or (not note.ask and final.active != saved.active):
                raise SupervisorRefused("restored systemd service state differs")
        except SupervisorRefused:
            if masked:
                raise
            return ActivationResult(True, 3)
        return ActivationResult(not masked, 0)

    def _manage(self, *args) -> int:
        return self.read.run(["systemctl", "--user", *args]).returncode

    def _job_targets(self, units: tuple[UnitRef, ...]) -> tuple[str, ...]:
        if not units:
            raise SupervisorRefused("missing timed jobs")
        for unit in units:
            self._validate(unit)
            if not unit.target.endswith((".timer", ".service")):
                raise SupervisorRefused("invalid timed job")
        return tuple(unit.target for unit in units)

    def activation_pause_each(self, caller: str, units: tuple[UnitRef, ...]) -> tuple[bool, ...]:
        targets = self._job_targets(units)
        if self.callers(caller, units) != (Caller.EXTERNAL,) * len(units):
            raise SupervisorRefused("cannot prove caller external to every unit")
        if self._manage("mask", "--runtime", *targets) or any(
                not state or state.load != "masked" for state in self._states(units)):
            return (False,) * len(units)
        # A nonzero group exit doesn't identify which jobs need another turn.
        self._manage("stop", *targets)
        states = self._states(units)
        # Masking can fail a waiting timer. Failed services need individual ownership proof.
        failed = [name for name, state in zip(targets, states)
                  if name.endswith(".timer") and state and state[1:] == ("masked", "failed")]
        if failed:
            self._manage("reset-failed", *failed)
            states = self._states(units)
        return tuple(state is not None and state[1:] == ("masked", "inactive") for state in states)

    def activation_resume_each(self, plans: tuple[tuple[UnitRef, UnitState], ...]) -> tuple[bool, ...]:
        units = tuple(unit for unit, _ in plans)
        targets = self._job_targets(units)
        for unit, saved in plans:
            self._validate_saved(saved)
            if saved.load != "loaded" or not Path(unit.file).is_file():
                raise SupervisorRefused("timed job must have a loaded, installed definition")
        if self._manage("unmask", "--runtime", *targets) or any(
                not state or state[:2] != saved[:2] for state, (_, saved) in zip(self._states(units), plans)):
            return (False,) * len(units)
        starts = [unit.target for unit, saved in plans if saved.active == "active"]
        if starts:
            self._manage("start", *starts)
        return tuple(state == saved for state, (_, saved) in zip(self._states(units), plans))

    def activation_retire(self, unit: UnitRef) -> ActivationResult:
        self._validate(unit)
        link = runtime_unit_directory() / unit.target
        if os.path.lexists(link):
            if not runtime_mask(link, unit.target):
                raise SupervisorRefused("runtime node is not this user's mask")
            if rc := self._manage("unmask", "--runtime", unit.target):
                return ActivationResult(True, rc)
        if rc := self._manage("daemon-reload"):
            return ActivationResult(True, rc)
        try:
            current = self._observe(unit)
            # systemd can retain a failed job after its file disappears.
            # No reset while the job still has a process or a cgroup.
            if (current.state[1:] == ("not-found", "failed") and not current.group
                    and (current.main_pid or "0") == (current.control_pid or "0") == "0"):
                if rc := self._manage("reset-failed", unit.target):
                    return ActivationResult(True, rc)
            gone = self.state(unit)[1:] == ("not-found", "inactive")
        except SupervisorRefused:
            return ActivationResult(True, 3)
        return ActivationResult(True, 0 if gone else 3)

    def bot_enroll(self, source: Path, unit: UnitRef, note: StartCause) -> ActivationResult:
        self._validate(unit)
        target = unit.target
        if not target.endswith(".service"):
            raise SupervisorRefused("bot definition must be a service")
        definition(source, unit, install=True)
        if rc := self._manage("daemon-reload"):
            return ActivationResult(True, rc)
        try:
            state = self.state(unit)
        except SupervisorRefused:
            return ActivationResult(True, 3)
        if state.load != "loaded" or state.active not in ("active", "inactive", "failed"):
            return ActivationResult(True, 3)
        if state.active == "active":
            if rc := self._manage("enable", target):
                return ActivationResult(True, rc)
            action = ["restart"]
        else:
            if state.active == "failed" and (rc := self._manage("reset-failed", target)):
                return ActivationResult(True, rc)
            action = ["enable", "--now"]
        command = ["systemctl", "--user", *action, *(["--no-block"] if note.ask else []), target]
        return ActivationResult(True, self.read.noted_start(command, note, self._boot_id))

    def job_witness(self, unit: UnitRef) -> JobWitness:
        observed = self._observe(unit)
        if observed.state.load != "loaded" or not unit.target.endswith((".service", ".timer")):
            raise SupervisorRefused("expected a loaded service or timer")
        if unit.target.endswith(".service"):
            policy = {"KillMode": "control-group", "KillSignal": "15", "SendSIGKILL": "yes"}
            output = self.read(["systemctl", "--user", "show", "--property=" + ",".join(policy), unit.target])
            if _key_values(output.rstrip("\n").split("\n")) != policy:
                raise SupervisorRefused("unsupported systemd job child policy")
        return JobWitness(int(observed.main_pid or "0"), observed.group)

    def stop_job(self, source: Path, unit: UnitRef, expected_pid: int) -> JobStopResult:
        definition(source, unit)
        if self.job_witness(unit).pid != expected_pid:
            raise SupervisorRefused("job PID changed before stop")
        if self.callers(str(os.getpid()), (unit,)) != (Caller.EXTERNAL,):
            raise SupervisorRefused("job stop requires an external caller")
        result = self.read.run(["systemctl", "--user", "disable", "--now", unit.target])
        return JobStopResult(True, result.returncode, result.stdout, result.stderr)

    def _external(self, unit, caller):
        observed = self._observe(unit)
        verdict, = caller_results(self.read, caller, [observed.caller_check(unit.target)])
        if verdict == Caller.UNKNOWN:
            raise SupervisorRefused("unknown caller ancestry")
        return observed, verdict

    @staticmethod
    def _wants(unit):
        link = Path(unit.file).parent / "default.target.wants" / unit.target
        if (link.is_symlink() or link.exists()) and (
                not link.is_symlink() or os.readlink(link) not in (unit.file, "../" + unit.target)):
            raise SupervisorRefused("foreign service enablement link")
        return link

    def bot_disenroll(self, source: Path, unit: UnitRef, server: PrivateServer) -> ActivationResult:
        definition(source, unit)
        observed, caller = self._external(unit, str(os.getpid()))
        if caller != Caller.EXTERNAL or observed.state.load != "loaded" or not unit.target.endswith(".service"):
            raise SupervisorRefused("cannot stop this service")
        self._wants(unit)
        if rc := self._manage("disable", "--now", unit.target):
            return ActivationResult(True, rc)
        result = self._settle_stopped(unit, observed.group, server)
        if result.returncode:
            return result
        try:
            definition(source, unit)
            link = self._wants(unit)
        except SupervisorRefused:
            return ActivationResult(True, 3)
        Path(unit.file).unlink()
        link.unlink(missing_ok=True)
        if rc := self._manage("daemon-reload"):
            return ActivationResult(True, rc)
        return server.finish(self.read)

    def _settle_stopped(self, unit, group, server):
        # A failed service may never have run ExecStop. End its exact private
        # session before checking the original cgroup and clearing the failure.
        deadline = time.monotonic() + 10
        ended = False
        while True:
            why = "its state cannot be read"
            try:
                current = self._observe(unit)
                if current.state.active == "inactive":
                    return ActivationResult(True, 0)
                why = f"it reads {current.state.active}"
                if current.state.active == "failed":
                    why = "its tmux server cannot be ended"
                    if not ended:
                        ended = not server.stop(self.read, retired=True, if_present=True).returncode
                    if ended:
                        why = "its processes cannot be read"
                        pids = [current.main_pid, current.control_pid, *current.stopped_members(group)]
                        remaining = " ".join(dict.fromkeys(pid for pid in pids if pid != "0"))
                        if not remaining:
                            return ActivationResult(True, self._manage("reset-failed", unit.target))
                        why = f"it still has processes: {remaining}"
            except SupervisorRefused:
                pass
            if time.monotonic() >= deadline:
                return ActivationResult(True, 3, f"{unit.target} was stopped, but 10 s later {why}; its unit file is kept")
            time.sleep(0.25)

    def activation_pause(self, unit: UnitRef, saved: UnitState, caller: str, owner: str,
                         server: PrivateServer | None) -> ActivationResult:
        self._validate_saved(saved)
        target = unit.target
        if (owner == "timer-owned" and not target.endswith(".service")
                or server and target != server.label + ".service"):
            raise SupervisorRefused("pause capability does not match unit")
        before, verdict = self._external(unit, caller)
        if verdict == Caller.MEMBER:
            return ActivationResult(False, 1)
        attempted = saved.load != "masked"
        if attempted and (rc := self._manage("mask", "--runtime", target)):
            return ActivationResult(True, rc)
        try:
            if self.state(unit).load != "masked":
                raise SupervisorRefused("runtime mask did not take precedence")
            if server and server.stop(self.read, retired=True).returncode:
                return ActivationResult(True, 3)
            attempted = True
            if rc := self._manage("stop", target):
                return ActivationResult(True, rc)
            if rc := self._settle_paused(unit, owner, before.group):
                return ActivationResult(True, rc)
            if self.state(unit)[1:] != ("masked", "inactive"):
                raise SupervisorRefused("unit did not remain parked")
        except SupervisorRefused:
            if not attempted:
                raise
            return ActivationResult(True, 3)
        return ActivationResult(True, 0)

    def _settle_paused(self, unit, owner, group):
        remaining, reset = 20, False
        while True:
            observed = self._observe(unit)
            if observed.state[1:] == ("masked", "inactive"):
                return 0
            # Parking the trigger service can fail its timer. A failed service
            # needs frozen ownership and no remaining process witnesses.
            if not reset and observed.state[1:] == ("masked", "failed") and (
                    unit.target.endswith(".timer") or
                    (owner and observed.main_pid == observed.control_pid == "0")):
                if owner:
                    print(f"activation parking: {unit.target} raw state masked failed MainPID=0 ControlPID=0",
                          file=sys.stderr)
                    if owner == "bot-owned" and observed.stopped_members(group):
                        raise SupervisorRefused("failed unit has remaining cgroup members")
                if rc := self._manage("reset-failed", unit.target):
                    return rc
                reset = True
                continue
            if not remaining:
                raise SupervisorRefused("unit did not settle after stop")
            remaining -= 1
            time.sleep(0.1)

    def run_host_job(self, unit: UnitRef) -> JobEffect:
        if not unit.target.endswith(".service"):
            raise SupervisorRefused("host job target must be a service")
        return self._start_job(unit, updater=False)

    def run_update_job(self, unit: UnitRef) -> JobEffect:
        self._require_updater(unit)
        return self._start_job(unit, updater=True)

    def _start_job(self, unit: UnitRef, *, updater: bool) -> JobEffect:
        state = self.state(unit)
        if state.load != "loaded":
            raise SupervisorRefused("job is not loaded")
        if updater and state.active in ("active", "activating"):
            return JobEffect(False, "already-running")
        silent = True
        if state.active == "failed":
            reset = self.read.run(["systemctl", "--user", "reset-failed", unit.target])
            if reset.returncode:
                return JobEffect(True, None)
            silent = not reset.stdout
        elif state.active != "inactive":
            raise SupervisorRefused("job is not inactive")
        command = ["systemctl", "--user", "start"]
        if updater:
            command.append("--no-block")
        return JobEffect.started(self.read.run([*command, unit.target]), silent=silent)

    def enroll_update_job(self, unit: UnitRef) -> JobEffect:
        self._require_updater(unit)
        if not self.reload_manager().confirmed:
            return JobEffect(True, None)
        try:
            state = self.state(unit)
        except SupervisorRefused:
            return JobEffect(True, None)
        if state.load == "loaded":
            if state.active in ("active", "activating"):
                return JobEffect(True, "already-running")
            if state.active in ("inactive", "failed"):
                return JobEffect(True, "enrolled")
        return JobEffect(True, None)

    def service_status(self, label: str) -> ServiceStatus:
        result = self.read.run(["systemctl", "--user", "show", label + ".service",
                                "--property=ActiveState,SubState", "--no-pager"])
        if result.returncode:
            return ServiceStatus(False, "not-found")
        values = {}
        for line in result.stdout.splitlines():
            key, separator, value = line.partition("=")
            if separator:
                values[key.strip()] = value.strip()
        return ServiceStatus(values.get("ActiveState") == "active", values.get("SubState", "unknown"))

    def start_verdict(self, label: str) -> StartVerdict | None:
        """Read one start attempt. Stagger and spawner have separate clocks (#1002, #1769)."""
        fields = "ActiveState,SubState,NRestarts,InactiveExitTimestampMonotonic,ExecMainStartTimestampMonotonic"
        result = self._properties((label + ".service",), fields)
        if result.returncode:
            return None
        facts = _key_values(result.stdout.splitlines())
        active, sub = facts.get("ActiveState"), facts.get("SubState")
        if active == "activating":
            stamp = facts.get("InactiveExitTimestampMonotonic", "")
        elif (active, sub) == ("active", "running"):
            stamp = facts.get("ExecMainStartTimestampMonotonic", "")
        elif active in ("inactive", "failed") or (active, sub) == ("active", "exited"):
            return "over"
        else:
            return "none"
        restarts = facts.get("NRestarts", "")
        if not re.fullmatch("[0-9]+", restarts):
            return "none"
        if int(restarts) >= 2:
            return "looping"
        # A missing clock cannot prove a start is overdue.
        if not re.fullmatch("[0-9]+", stamp):
            return "starting"
        try:
            uptime = int(Path("/proc/uptime").read_text().split()[0].partition(".")[0])
        except (OSError, IndexError, ValueError):
            return "starting"
        grace = os.getenv("KEEPALIVE_BOOT_GRACE_S", "")
        limit = int(grace) if re.fullmatch("[0-9]+", grace) else 300
        return "overdue" if uptime - int(stamp) // 1_000_000 >= limit else "starting"

    def service_enrolled(self, label: str) -> bool:
        return self.read.run(["systemctl", "--user", "is-enabled", label]).returncode == 0

    def job_run_properties(self, names: tuple[str, ...]) -> PropertyRead:
        fields = "Id,ActiveState,Result,ExecMainStartTimestamp,InactiveEnterTimestamp,ActiveEnterTimestamp"
        return self._properties(names, fields)

    def properties(self, names: tuple[str, ...]) -> PropertyRead:
        fields = ("Id,LoadState,ActiveState,UnitFileState,FragmentPath,WorkingDirectory,Environment,"
                  "ExecStart,DropInPaths,NeedDaemonReload,Triggers,TriggeredBy")
        return self._properties(names, fields)

    def _properties(self, names: tuple[str, ...], fields: str) -> PropertyRead:
        if not names or any(name.startswith("-") or not _SYSTEMD_NAME.fullmatch(name) for name in names):
            raise SupervisorRefused("invalid systemd property target")
        argv = ["systemctl", "--user", "show", "--property=" + fields, *names]
        return PropertyRead.from_process(self.read.run(argv))

    def launchd_batch(self, domain: str, labels: tuple[str, ...]) -> dict[str, PropertyRead]:
        raise SupervisorRefused("launchd properties require a launchd domain")

    def disabled(self, domain: str) -> dict[str, str]:
        raise SupervisorRefused("disabled overrides require a launchd domain")

    def catalog(self, names: tuple[str, ...]) -> Catalog:
        # UnitPath belongs to the running manager, not to the caller's XDG environment.
        paths = self.read(["systemctl", "--user", "show", "--property=UnitPath", "--value"]).rstrip("\n")
        directories = tuple(path for path in paths.split(" ") if path)
        if (not directories or re.search(r"[\r\n\t\\]", paths)
                or not all(os.path.isabs(path) for path in directories)):
            raise SupervisorRefused("unknown systemd search path")
        if not all(re.fullmatch(r"[a-zA-Z0-9_.][a-zA-Z0-9_.@:-]*\.service", name) for name in names):
            raise SupervisorRefused("invalid systemd service filter")

        def listing(*args):
            output = self.read(["systemctl", "--user", *args, "--no-legend", "--no-pager", "--plain", *names])
            return tuple(line.split()[0] for line in output.split("\n") if line.strip())

        return Catalog("Linux", directories, listing("list-unit-files"), listing("list-units", "--all"))

    @staticmethod
    def _require_updater(unit: UnitRef, *, notice: bool = False) -> None:
        file, target = unit
        if (not os.path.isabs(file) or os.path.basename(file) != target
                or not re.fullmatch(r"com\.claudlobby\.update\." + (r"restart\." if notice else "") + r"[0-9a-f]{16}\.service", target)):
            raise SupervisorRefused("invalid updater service or installed path")
        try:
            mode = os.lstat(file).st_mode
        except OSError as exc:
            raise SupervisorRefused("updater service file is unavailable") from exc
        if not stat.S_ISREG(mode):
            raise SupervisorRefused("expected a regular updater service file")

    def set_restart_notice(self, unit: UnitRef, *, on: bool) -> JobEffect:
        self._require_updater(unit, notice=True)
        if on:
            if not self.reload_manager().confirmed or self._manage("enable", unit.target):
                return JobEffect(True, None)
            return JobEffect(True, "enabled")
        if self._manage("disable", "--now", unit.target):
            return JobEffect(True, None)
        Path(unit.file).unlink(missing_ok=True)
        return JobEffect(True, "removed" if self.reload_manager().confirmed else None)

    def update_job_exec(self, unit: UnitRef) -> ExecStart:
        self._require_updater(unit, notice=unit.target.startswith("com.claudlobby.update.restart."))
        path = "/org/freedesktop/systemd1/unit/" + unit.target.replace(".", "_2e")
        return parse_update_exec(self.read([
            "busctl", "--user", "--json=short", "--auto-start=no",
            "--allow-interactive-authorization=no", "--timeout=20", "get-property",
            "org.freedesktop.systemd1", path, "org.freedesktop.systemd1.Service", "ExecStart",
        ]))

    def quiet(self, unit: UnitRef, known_group: str, settle_s: int) -> Quiet:
        deadline = time.monotonic() + settle_s
        group = known_group
        while True:
            observed = self._observe(unit)
            # systemd may collect the original group before its last child exits.
            group = group or observed.group
            if proof := observed.quiet(group):
                return proof
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SupervisorRefused("remaining cgroup members")
            time.sleep(min(0.25, remaining))

    def stopped_members(self, unit: UnitRef) -> int:
        observed = self._observe(unit)
        if observed.state.active != "inactive":
            raise SupervisorRefused("unit is not inactive")
        return _member_count(observed.group) if observed.group else 0

    def state(self, unit: UnitRef) -> UnitState:
        return self._observe(unit).state

    @staticmethod
    def _validate(unit: UnitRef) -> None:
        file, target = unit
        if (not os.path.isabs(file) or os.path.basename(file) != target
                or target.startswith("-") or not re.fullmatch(r"[a-zA-Z0-9_.@-]*\.(service|timer|socket|path)", target)):
            raise SupervisorRefused("invalid systemd unit or installed path")

    def _show(self, *targets: str) -> str:
        return self.read(["systemctl", "--user", "show", "--property=" + ",".join(_UNIT + _SERVICE), *targets])

    def _observe(self, unit: UnitRef, output: str | None = None) -> _Observation:
        self._validate(unit)
        file, target = unit
        if output is None:
            output = self._show(target)
        try:
            props = _key_values(output.rstrip("\n").split("\n"))
        except InventoryError as exc:
            raise SupervisorRefused(str(exc)) from exc
        if not props.keys() >= set(_UNIT) or props.keys() - set(_UNIT + _SERVICE) or props["Id"] != target:
            raise SupervisorRefused("incomplete or mismatched systemd unit state")
        if target.endswith(".service") and ("ControlGroup" not in props or any(
                not re.fullmatch("[0-9]+", props.get(key, "")) for key in ("MainPID", "ControlPID"))):
            raise SupervisorRefused("missing or invalid systemd process identity")
        load, fragment = props["LoadState"], props["FragmentPath"]
        active, file_state = props["ActiveState"], props["UnitFileState"]
        if load == "loaded":
            if fragment != file:
                raise SupervisorRefused("systemd fragment differs from installed path")
        elif load == "masked":
            if fragment != "/dev/null" and not runtime_mask(fragment, target):
                raise SupervisorRefused("unverified systemd runtime mask")
        elif load == "not-found" and not os.path.exists(file):
            file_state = "not-found"
        else:
            raise SupervisorRefused("unverified systemd load state")
        if (not re.fullmatch(r"[a-zA-Z0-9_-]+", props["SubState"])
                or active not in ("active", "inactive", "failed", "activating", "deactivating")):
            raise SupervisorRefused(f"unknown systemd state for {target}")
        return _Observation(UnitState(file_state, load, active), props["SubState"], props.get("ControlGroup", ""),
                            props.get("MainPID", ""), props.get("ControlPID", ""))

    def _blocks(self, units):
        if not units:
            raise SupervisorRefused("missing unit targets")
        for unit in units:
            self._validate(unit)
        blocks = self._show(*(unit.target for unit in units)).rstrip("\n").split("\n\n")
        if len(blocks) != len(units) or not all(re.search(r"(?m)^Id=", block) for block in blocks):
            raise SupervisorRefused("incomplete systemd batch")
        return blocks

    def observe_units(self, asks: tuple[UnitQuery, ...]) -> tuple[UnitState | Quiet | None, ...]:
        if any(kind not in ("state", "snapshot", "quiet") for kind, _ in asks):
            raise SupervisorRefused("unknown unit observation")
        blocks = self._blocks(tuple(unit for _, unit in asks))
        results = []
        for (kind, unit), block in zip(asks, blocks):
            try:
                observed = self._observe(unit, block)
                if kind == "quiet":
                    results.append(observed.quiet(observed.group))
                elif kind == "snapshot":
                    results.append(observed.state.restorable() if Path(unit.file).is_file() else None)
                else:
                    results.append(observed.state)
            except SupervisorRefused:
                results.append(None)
        return tuple(results)

    def _states(self, units):
        return self.observe_units(tuple(("state", unit) for unit in units))

    def callers(self, caller: str, units: tuple[UnitRef, ...]) -> tuple[Caller, ...]:
        checks = []
        try:
            blocks = self._blocks(units) if len(units) > 1 else [None]
        except SupervisorRefused:
            # An incomplete multi-unit show cannot stand in for the individual reads.
            blocks = [None] * len(units)
        for unit, block in zip(units, blocks):
            try:
                observed = self._observe(unit, block)
            except SupervisorRefused:
                checks.append(Caller.UNKNOWN)
                continue
            checks.append(observed.caller_check(unit.target))
        return caller_results(self.read, caller, checks)

    def failed_units(self) -> FailedUnits:
        listing = self.read(["systemctl", "--user", "list-units", "--all", "--no-legend", "--no-pager",
                             "--plain", "--full", "--state=failed,activating,deactivating,reloading"])
        names = [line.split()[0] for line in listing.splitlines() if line.strip()]
        if not names:
            return FailedUnits("Linux", ())
        return parse_failed_units(self.read(["systemctl", "--user", "show",
            "--property=Id,ActiveState,SubState,Result,ExecMainStatus", "--", *names]))


def parse_update_exec(text: str) -> ExecStart:
    """Validate typed ExecStart, preserving actual argument boundaries.

    systemctl show joins argv with spaces, so that projection cannot establish
    exact argv. busctl get-property JSON preserves the D-Bus a(sasbttttuii)
    structure: systemd v252 src/busctl/busctl.c get_property and
    json_transform_variant. See official busctl(1), --json/get-property.
    This is a schema floor, not a claim of native acceptance on either host.
    """
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate native JSON field")
            result[key] = value
        return result
    try:
        payload = json.loads(text, object_pairs_hook=object_pairs)
        if (type(payload) is not dict or set(payload) != {"type", "data"}
                or payload["type"] != "a(sasbttttuii)" or type(payload["data"]) is not list
                or len(payload["data"]) != 1):
            raise ValueError()
        command = payload["data"][0]
        if (type(command) is not list or len(command) != 10
                or type(command[0]) is not str or type(command[1]) is not list
                or not all(type(arg) is str for arg in command[1]) or type(command[2]) is not bool
                or any(type(value) is not int or not 0 <= value < 2**64 for value in command[3:7])
                or type(command[7]) is not int or not 0 <= command[7] < 2**32
                or any(type(value) is not int or not -(2**31) <= value < 2**31 for value in command[8:])):
            raise ValueError()
        return ExecStart(command[0], tuple(command[1]), command[2])
    except (ValueError, TypeError, KeyError) as exc:
        raise SupervisorRefused("unverified systemd ExecStart structure") from exc


def parse_failed_units(text: str) -> FailedUnits:
    if text and not text.endswith("\n"):
        raise SupervisorRefused("incomplete failed-unit output")
    units = []
    for _, block in _show_blocks(text):
        name, active = block.get("Id"), block.get("ActiveState")
        if not name or not active:
            raise SupervisorRefused("a systemctl show block has no Id or ActiveState")
        if not _SYSTEMD_NAME.fullmatch(name):
            raise SupervisorRefused("invalid systemd unit name")
        if active in ("active", "inactive"):
            continue
        # Ownership is established by the committed manifest. Unknown states
        # refuse the sweep only when the unit belongs to this installation.
        state = "failed" if active == "failed" else (
            "running" if active in ("activating", "deactivating", "reloading") else "unknown")
        fields = ("ActiveState", "SubState", "Result", "ExecMainStatus")
        units.append(UnitObservation(name, state, " ".join(f"{k}={block[k]}" for k in fields if k in block)))
    return FailedUnits("Linux", tuple(units))
