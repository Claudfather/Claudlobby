"""Direct operations on the systemd user manager."""

import json
import os
import stat
from pathlib import Path
from typing import NamedTuple
import re
import time

from .supervision_inventory import InventoryError, _SYSTEMD_NAME, _key_values, _show_blocks, runtime_mask, runtime_unit_directory
from .supervisor import (
    ActivationResult, Caller, Catalog, ExecStart, FailedUnits, JobEffect, ManagerReload, PropertyRead,
    Quiet, Read, ServiceStatus, StartCause, SupervisorRefused, UnitObservation, UnitRef, UnitState, caller_results,
)


_UNIT = ("Id", "LoadState", "ActiveState", "SubState", "UnitFileState", "FragmentPath")
_SERVICE = ("ControlGroup", "MainPID", "ControlPID")


_CGROUP_ROOT = Path("/sys/fs/cgroup")


def _member_count(group: str) -> int:
    """Count processes in this cgroup v2 subtree. A collected group is empty."""
    if not group.startswith("/") or not group.strip("/") or ".." in group or "\n" in group:
        raise SupervisorRefused("invalid cgroup path")
    if not os.access(_CGROUP_ROOT / "cgroup.controllers", os.R_OK):
        raise SupervisorRefused("cgroup v2 unavailable")
    tree = _CGROUP_ROOT / group.lstrip("/")

    def failed(error):
        if not isinstance(error, FileNotFoundError):
            raise error

    count = 0
    try:
        for root, _, files in os.walk(tree, onerror=failed):
            procs = Path(root) / "cgroup.procs"
            if "cgroup.procs" not in files or procs.is_symlink():
                if Path(root).exists():
                    raise SupervisorRefused("unreadable cgroup membership")
                continue
            try:
                with procs.open("rb") as stream:
                    count += sum(bool(line.rstrip(b"\n")) for line in stream)
            except FileNotFoundError:
                if Path(root).exists():
                    raise
    except OSError as exc:
        raise SupervisorRefused("cannot verify cgroup membership") from exc
    return count


class _Observation(NamedTuple):
    state: UnitState
    substate: str
    group: str
    main_pid: str
    control_pid: str


class Systemd:
    def __init__(self, read: Read):
        self.read = read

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
        status = self.read.noted_start(["systemctl", "--user", "start", unit.target], note, self._boot_id)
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

    def activation_resume(self, unit: UnitRef, saved: UnitState, note: StartCause) -> ActivationResult:
        masked = saved.file_state in ("masked", "masked-runtime")
        if masked:
            if saved.load != "masked" or saved.active != "inactive":
                raise SupervisorRefused("invalid saved mask")
        elif saved.load != "loaded" or saved.file_state not in ("enabled", "enabled-runtime", "disabled", "static"):
            raise SupervisorRefused("invalid saved systemd state")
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
            if final.load != saved.load or final.active != saved.active:
                raise SupervisorRefused("restored systemd service state differs")
        except SupervisorRefused:
            if masked:
                raise
            return ActivationResult(True, 3)
        return ActivationResult(not masked, 0)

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

    def service_enrolled(self, label: str) -> bool:
        return self.read.run(["systemctl", "--user", "is-enabled", label]).returncode == 0

    def properties(self, names: tuple[str, ...]) -> PropertyRead:
        if not names or any(name.startswith("-") or not _SYSTEMD_NAME.fullmatch(name) for name in names):
            raise SupervisorRefused("invalid systemd property target")
        fields = ("Id,LoadState,ActiveState,UnitFileState,FragmentPath,WorkingDirectory,Environment,"
                  "ExecStart,DropInPaths,NeedDaemonReload,Triggers,TriggeredBy")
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
    def _require_updater(unit: UnitRef) -> None:
        file, target = unit
        if (not os.path.isabs(file) or os.path.basename(file) != target
                or not re.fullmatch(r"com\.claudlobby\.update\.[0-9a-f]{16}\.service", target)):
            raise SupervisorRefused("invalid updater service or installed path")
        try:
            mode = os.lstat(file).st_mode
        except OSError as exc:
            raise SupervisorRefused("updater service file is unavailable") from exc
        if not stat.S_ISREG(mode):
            raise SupervisorRefused("expected a regular updater service file")

    def update_job_exec(self, unit: UnitRef) -> ExecStart:
        self._require_updater(unit)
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
            if observed.state.active == "failed":
                if (observed.main_pid, observed.control_pid, observed.group) != ("0", "0", ""):
                    raise SupervisorRefused("failed unit still has process witnesses")
            elif observed.state.active != "inactive":
                raise SupervisorRefused("unit remains active")
            # systemd may collect the original group before its last child exits.
            group = group or observed.group
            if not group:
                return Quiet.NO_GROUP
            if not _member_count(group):
                return Quiet.EMPTY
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

    def _caller_blocks(self, units):
        # An incomplete multi-unit show cannot stand in for the individual reads.
        if len(units) > 1:
            try:
                for unit in units:
                    self._validate(unit)
                blocks = self._show(*(unit.target for unit in units)).rstrip("\n").split("\n\n")
                if len(blocks) == len(units) and all(re.search(r"(?m)^Id=", block) for block in blocks):
                    return blocks
            except SupervisorRefused:
                pass
        return [None] * len(units)

    def callers(self, caller: str, units: tuple[UnitRef, ...]) -> tuple[Caller, ...]:
        checks = []
        for unit, block in zip(units, self._caller_blocks(units)):
            try:
                observed = self._observe(unit, block)
            except SupervisorRefused:
                checks.append(Caller.UNKNOWN)
                continue
            active = observed.state.active
            if observed.group:
                checks.append(("cgroup", observed.group))
            elif not unit.target.endswith(".service"):
                checks.append(Caller.EXTERNAL)
            elif ((active == "failed" or (active == "activating" and observed.substate == "auto-restart"))
                  and observed.main_pid == observed.control_pid == "0"):
                checks.append(("unit", unit.target))
            elif active in ("active", "activating", "deactivating"):
                checks.append(Caller.UNKNOWN)
            else:
                checks.append(Caller.EXTERNAL)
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
