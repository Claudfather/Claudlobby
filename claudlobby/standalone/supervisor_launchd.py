"""Direct operations on the selected launchd domain."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import time

from .supervision_inventory import Adapter, InventoryError, _darwin_disabled, _darwin_print, _launchd_header, _launchd_row
from .supervisor_lifecycle import Lifecycle, PrivateServer, definition
from .supervisor import (
    ActivationResult, Caller, Catalog, FailedUnits, JobEffect, JobStopResult, JobWitness, ManagerReload, PropertyRead,
    Quiet, ServiceStatus, StartCause, SupervisorRefused, UnitObservation, UnitQuery, UnitRef, UnitState, caller_results,
)


_SHARED_DIRECTORIES = ("/Library/LaunchAgents", "/System/Library/LaunchAgents")


def run_forecast_probe(command, *, env, **options):
    """Use posix_spawn for the installed forecast's two full passes over launchd."""
    # The inspection child inherits only the two locks. _verify_inherited_lock
    # has marked both non-inheritable before either pass. Only the system print
    # command is a leaf. Wrappers still need process-group cleanup on timeout.
    if (command[:2] == ["launchctl", "print"]
            and shutil.which("launchctl", path=env.get("PATH", os.defpath)) == "/bin/launchctl"):
        return subprocess.run(["/bin/launchctl", *command[1:]], env=env, close_fds=False, **options)
    return Adapter._run(command, env=env, **options)


def darwin_native_children_owned(text: str, target: str) -> bool:
    """Accept only positively observed native properties, never plist inference.

    False GUI captures and a true system-domain capture establish the token
    grammar. Unknown flags/structure remain unsupported; this is not a generic
    detached-process detector or proof of native teardown.
    """
    observed = _darwin_print(text, target)
    if observed["UnknownFields"] != "[]" or observed["Type"] != "LaunchAgent":
        return False
    lines = [line[len("\tproperties = "):] for line in text.splitlines()
             if line.startswith("\tproperties = ")]
    if len(lines) != 1:
        return False
    tokens = lines[0].split(" | ")
    if (not tokens or len(tokens) != len(set(tokens))
            or "abandon process group" in tokens):
        return False
    # The hosted Mac reported both extra properties on all seven private
    # recorders. Accept that complete capture only for a user recorder.
    # Neither flag is generally allowed on other jobs or in other combinations.
    if lines[0] == "keepalive | runatload | inferred program | system service | tle system":
        return re.fullmatch(r"(gui|user)/[0-9]+/[a-zA-Z0-9_.-]+-plane-daemon", target) is not None
    # KeepAlive restarts a resident; it does not abandon its native children.
    return bool(set(tokens) <= {"keepalive", "runatload", "inferred program"}
                and "inferred program" in tokens)


def as_user(uid: int, argv: list[str]) -> list[str]:
    """Use the adapter's already verified same-user GUI bootstrap."""
    return ["/bin/launchctl", "asuser", str(uid), *argv]


class Launchd(Lifecycle):

    def observe_units(self, asks: tuple[UnitQuery, ...]) -> tuple[UnitState | Quiet | None, ...]:
        raise SupervisorRefused("joint timer observation is Linux-only")

    def activation_pause_each(self, caller: str, units: tuple[UnitRef, ...]) -> tuple[bool, ...]:
        raise SupervisorRefused("joint timer pause is Linux-only")

    def activation_resume_each(self, plans: tuple[tuple[UnitRef, UnitState], ...]) -> tuple[bool, ...]:
        raise SupervisorRefused("joint timer resume is Linux-only")

    def reload_manager(self) -> ManagerReload:
        raise SupervisorRefused("reload is Linux-only")

    def _boot_id(self) -> str:
        binary = os.environ.get("SYSCTL_BIN") or shutil.which("sysctl") or "/usr/sbin/sysctl"
        return self.read([binary, "-n", "kern.bootsessionuuid"]).rstrip("\n")

    def _bootstrap(self, unit: UnitRef, note: StartCause) -> ActivationResult:
        command = ["launchctl", "bootstrap", unit.target.rsplit("/", 1)[0], unit.file]
        return ActivationResult(True, self.read.noted_start(command, note, self._boot_id))

    def activation_start(self, unit: UnitRef, note: StartCause) -> ActivationResult:
        state = self.state(unit)
        if state.active != "inactive":
            raise SupervisorRefused("candidate job is not inactive")
        if state.load == "unloaded":
            return self._bootstrap(unit, note)
        command = ["launchctl", "kickstart", unit.target]
        return ActivationResult(True, self.read.noted_start(command, note, self._boot_id))

    @staticmethod
    def _validate_saved(saved: UnitState) -> None:
        if (saved.file_state != "unchanged" or saved.load not in ("loaded", "unloaded")
                or saved.load == "unloaded" and saved.active != "inactive"):
            raise SupervisorRefused("invalid saved launchd state")

    def activation_resume(self, unit: UnitRef, saved: UnitState, note: StartCause) -> ActivationResult:
        self._validate_saved(saved)
        state = self.state(unit)
        bootstrap = saved.load == "loaded" and state.load == "unloaded"
        if bootstrap:
            result = self._bootstrap(unit, note)
            if result.returncode:
                return result
        # RunAtLoad can start a restored job. Readiness belongs to the update owner.
        try:
            if self.state(unit).load != saved.load:
                raise SupervisorRefused("restored launchd registration differs")
        except SupervisorRefused:
            if not bootstrap:
                raise
            return ActivationResult(True, 3)
        return ActivationResult(bootstrap, 0)

    def activation_retire(self, unit: UnitRef) -> ActivationResult:
        # A job loaded again since the pause must go back through the owner.
        if self.state(unit)[1:] != ("unloaded", "inactive"):
            raise SupervisorRefused("job is still registered")
        return ActivationResult(False, 0)

    def bot_enroll(self, source: Path, unit: UnitRef, note: StartCause) -> ActivationResult:
        label = self._label(unit)
        installed = definition(source, unit, install=True)
        try:
            state, _, _ = self._listed_job(label)
        except SupervisorRefused:
            if not installed:
                raise
            return ActivationResult(True, 3)
        if state.load == "unloaded":
            return self._bootstrap(unit, note)
        command = ["launchctl", "kickstart", "-k", unit.target]
        return ActivationResult(True, self.read.noted_start(command, note, self._boot_id))

    def job_witness(self, unit: UnitRef) -> JobWitness:
        state, selected, _ = self._observe(unit)
        if state.load != "loaded":
            raise SupervisorRefused("job is not loaded")
        if not darwin_native_children_owned(self.read(["launchctl", "print", unit.target]), unit.target):
            raise SupervisorRefused("unsupported launchd job child policy")
        return JobWitness(0 if selected == "-" else int(selected), "")

    def stop_job(self, source: Path, unit: UnitRef, expected_pid: int) -> JobStopResult:
        definition(source, unit)
        if self.job_witness(unit).pid != expected_pid:
            raise SupervisorRefused("job PID changed before stop")
        if expected_pid and self.callers(str(os.getpid()), (unit,)) != (Caller.EXTERNAL,):
            raise SupervisorRefused("job stop requires an external caller")
        return self._bootout(unit)

    def _bootout(self, unit) -> JobStopResult:
        printed = self.read.run(["launchctl", "print", unit.target])
        timeout = re.search(r"(?m)^[ \t]*exit timeout = ([1-9][0-9]{0,2})$", printed.stdout)
        remaining = (int(timeout[1]) + 1) * 10 if not printed.returncode and timeout else 20
        result = self.read.run(["launchctl", "bootout", unit.target])
        if not result.returncode:
            try:
                while self.state(unit)[1:] != ("unloaded", "inactive"):
                    if not remaining:
                        raise SupervisorRefused("job did not unload after bootout")
                    remaining -= 1
                    time.sleep(0.1)
            except InventoryError as exc:
                return JobStopResult(True, 3, result.stdout, str(exc))
        return JobStopResult(True, result.returncode, result.stdout, result.stderr)

    def _external(self, unit, caller, *, removing=False):
        state, selected, pids = self._observe(unit)
        # Bot-stop admission already excludes the caller's own bot. Only
        # disenrollment of a job without a process can skip kernel ancestry.
        if removing and state.active == "inactive":
            return state, Caller.EXTERNAL
        check = ("launchd", selected + ": " + " ".join(pids))
        verdict, = caller_results(self.read, caller, [check])
        if verdict == Caller.UNKNOWN:
            raise SupervisorRefused("unknown caller ancestry")
        return state, verdict

    def bot_disenroll(self, source: Path, unit: UnitRef, server: PrivateServer) -> ActivationResult:
        definition(source, unit)
        state, caller = self._external(unit, str(os.getpid()), removing=True)
        if caller != Caller.EXTERNAL:
            raise SupervisorRefused("cannot stop caller's own job")
        if state.load == "loaded":
            try:
                if rc := self._bootout(unit).returncode:
                    return ActivationResult(True, rc)
                definition(source, unit)
            except SupervisorRefused:
                return ActivationResult(True, 3)
        Path(unit.file).unlink()
        return server.finish(self.read)

    def activation_pause(self, unit: UnitRef, saved: UnitState, caller: str, owner: str,
                         server: PrivateServer | None) -> ActivationResult:
        self._validate_saved(saved)
        if owner == "timer-owned" or server and unit.target.rpartition("/")[2] != server.label:
            raise SupervisorRefused("pause capability does not match job")
        state, verdict = self._external(unit, caller)
        if verdict == Caller.MEMBER:
            return ActivationResult(False, 1)
        attempted = state.load == "loaded"
        try:
            if attempted and (rc := self._bootout(unit).returncode):
                return ActivationResult(True, rc)
            if server:
                result = server.stop(self.read, retired=True)
                if result.returncode:
                    return result
                attempted |= result.attempted
            if self.state(unit)[1:] != ("unloaded", "inactive"):
                raise SupervisorRefused("job did not remain unloaded")
        except SupervisorRefused:
            if not attempted:
                raise
            return ActivationResult(True, 3)
        return ActivationResult(attempted, 0)

    def _updater_state(self, unit: UnitRef, *, notice: bool = False) -> UnitState:
        domain, _, label = unit.target.rpartition("/")
        if (not os.path.isabs(unit.file) or os.path.basename(unit.file) != label + ".plist"
                or not re.fullmatch(r"com\.claudlobby\.update\." + (r"restart\." if notice else "") + r"[0-9a-f]{16}", label)
                or os.path.islink(unit.file) or not os.path.isfile(unit.file)
                or domain != self._domain()):
            raise SupervisorRefused("invalid updater job, installed path or domain")
        return self.state(unit)

    def set_restart_notice(self, unit: UnitRef, *, on: bool) -> JobEffect:
        loaded = self._updater_state(unit, notice=True).load == "loaded"
        if on and not loaded:
            if self.read.run(["launchctl", "bootstrap", unit.target.rpartition("/")[0], unit.file]).returncode:
                return JobEffect(True, None)
        elif not on:
            if loaded and self.read.run(["launchctl", "bootout", unit.target]).returncode:
                return JobEffect(True, None)
            Path(unit.file).unlink(missing_ok=True)
        return JobEffect(not (on and loaded), "enabled" if on else "removed")

    def run_host_job(self, unit: UnitRef) -> JobEffect:
        return self._kickstart(unit, self.state(unit))

    def run_update_job(self, unit: UnitRef) -> JobEffect:
        state = self._updater_state(unit)
        if state.load == "loaded" and state.active == "active":
            return JobEffect(False, "already-running")
        return self._kickstart(unit, state)

    def _kickstart(self, unit: UnitRef, state: UnitState) -> JobEffect:
        if state.load != "loaded" or state.active != "inactive":
            raise SupervisorRefused("job is not loaded and inactive")
        return JobEffect.started(self.read.run(["launchctl", "kickstart", unit.target]))

    def enroll_update_job(self, unit: UnitRef) -> JobEffect:
        state = self._updater_state(unit)
        if state.load == "loaded":
            return JobEffect(False, "already-running" if state.active == "active" else "already-enrolled")
        if state.load != "unloaded" or state.active != "inactive":
            raise SupervisorRefused("unknown updater state")
        result = self.read.run(["launchctl", "bootstrap", unit.target.rsplit("/", 1)[0], unit.file])
        if result.returncode or result.stdout:
            return JobEffect(True, None)
        try:
            state = self.state(unit)
        except SupervisorRefused:
            return JobEffect(True, None)
        confirmed = state.load == "loaded" and state.active == "inactive"
        return JobEffect(True, "enrolled" if confirmed else None)

    def start_verdict(self, label: str) -> None:
        # launchd has no systemd restart streak or per-phase start timestamps.
        return None

    def service_status(self, label: str) -> ServiceStatus:
        # The legacy dashboard asks whether the GUI job is loaded, even if its launcher exited.
        result = self.read.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"])
        return ServiceStatus(False, "not-found") if result.returncode else ServiceStatus(True, "running")

    def service_enrolled(self, label: str) -> bool:
        return (Path.home() / "Library" / "LaunchAgents" / f"{label}.plist").is_file()

    def _domain(self) -> str:
        uid = self.read(["launchctl", "manageruid"]).rstrip("\n")
        if not re.fullmatch("[0-9]+", uid):
            raise SupervisorRefused("unknown launchd manager UID")
        manager = self.read(["launchctl", "managername"]).rstrip("\n")
        if manager == "Aqua":
            return f"gui/{uid}"
        if manager == "Background":
            return f"user/{uid}"
        raise SupervisorRefused("unknown launchd manager")

    def _require_read_domain(self, domain: str) -> None:
        # Only inventory can inspect the same user's Background jobs from Aqua.
        try:
            if domain == self._domain():
                return
        except SupervisorRefused:
            pass
        manager, uid = self._domain().split("/")
        if manager != "gui" or domain != f"user/{uid}":
            raise SupervisorRefused("launchd domain differs from target")

    def job_run_properties(self, names: tuple[str, ...]) -> PropertyRead:
        raise SupervisorRefused("launchd does not record the last run of a timed job")

    def properties(self, names: tuple[str, ...]) -> PropertyRead:
        if len(names) != 1:
            raise SupervisorRefused("expected one launchd job")
        domain, _, label = names[0].rpartition("/")
        return self.launchd_batch(domain, (label,))[names[0]]

    def launchd_batch(self, domain: str, labels: tuple[str, ...]) -> dict[str, PropertyRead]:
        if not 1 <= len(labels) <= 96:
            raise SupervisorRefused("invalid launchd batch size")
        self._require_read_domain(domain)
        jobs = {}
        for label in labels:
            if not re.fullmatch(r"[a-zA-Z0-9_.@:-]+", label):
                raise SupervisorRefused("invalid launchd label")
            target = f"{domain}/{label}"
            jobs[target] = PropertyRead.from_process(self.read.run(["launchctl", "print", target]))
        return jobs

    def disabled(self, domain: str) -> dict[str, str]:
        self._require_read_domain(domain)
        text = self.read(["launchctl", "print-disabled", domain])
        try:
            return _darwin_disabled(text)
        except InventoryError as exc:
            raise SupervisorRefused(str(exc)) from exc

    def catalog(self, names: tuple[str, ...]) -> Catalog:
        # The service filters are for systemd. launchctl lists the whole selected domain.
        domain = self._domain()
        directories = (os.environ["HOME"] + "/Library/LaunchAgents", *_SHARED_DIRECTORIES)
        jobs = self.read(["launchctl", "list"]).rstrip("\n")
        if "\r" in jobs:
            raise SupervisorRefused("ambiguous launchd list rows")
        return Catalog("Darwin", directories, domain=domain, jobs=jobs)

    def quiet(self, unit: UnitRef, known_group: str, settle_s: int) -> Quiet:
        if self.state(unit).active != "inactive":
            raise SupervisorRefused("launchd job remains active")
        return Quiet.NO_GROUP

    def update_job_exec(self, unit: UnitRef):
        raise SupervisorRefused("ExecStart requires a systemd user service")

    def stopped_members(self, unit: UnitRef) -> int:
        raise SupervisorRefused("launchd has no cgroup witness")

    def state(self, unit: UnitRef) -> UnitState:
        return self._observe(unit)[0]

    def callers(self, caller: str, units: tuple[UnitRef, ...]) -> tuple[Caller, ...]:
        checks = []
        for unit in units:
            try:
                _, selected, pids = self._observe(unit)
                checks.append(("launchd", selected + ": " + " ".join(pids)))
            except SupervisorRefused:
                checks.append(Caller.UNKNOWN)
        return caller_results(self.read, caller, checks)

    def _label(self, unit: UnitRef) -> str:
        domain, _, label = unit.target.rpartition("/")
        if (not os.path.isabs(unit.file) or os.path.basename(unit.file) != label + ".plist"
                or not re.fullmatch(r"[a-zA-Z0-9_.-]+", label)):
            raise SupervisorRefused("invalid launchd job or installed path")
        if domain != self._domain():
            raise SupervisorRefused("launchd domain differs from target")
        return label

    def _observe(self, unit: UnitRef) -> tuple[UnitState, str, list[str]]:
        return self._listed_job(self._label(unit))

    def _listed_job(self, label: str) -> tuple[UnitState, str, list[str]]:
        lines = self.read(["launchctl", "list"]).rstrip("\n").split("\n")
        if not _launchd_header(lines[0]):
            raise SupervisorRefused("invalid launchctl list header")
        selected, pids = "-", []
        state = UnitState("unchanged", "unloaded", "inactive")
        for line in lines[1:]:
            try:
                pid, _, name = _launchd_row(line)
            except InventoryError as exc:
                raise SupervisorRefused(str(exc)) from exc
            if pid != "-" and int(pid) <= 1:
                raise SupervisorRefused("invalid launchd job PID")
            if pid != "-":
                pids.append(pid)
            if name == label:
                if state.load == "loaded":
                    raise SupervisorRefused("duplicate launchd job")
                selected = pid
                state = UnitState("unchanged", "loaded", "inactive" if pid == "-" else "active")
        return state, selected, pids

    def failed_units(self) -> FailedUnits:
        return parse_failed_units(self.read(["launchctl", "list"]))


def parse_failed_units(text: str) -> FailedUnits:
    if text and not text.endswith("\n"):
        raise SupervisorRefused("incomplete failed-unit output")
    lines = text.splitlines()
    # A later header could hide earlier failed jobs and close their incidents.
    if not lines or not _launchd_header(lines[0]):
        raise SupervisorRefused("launchctl list printed no header at the start")
    units = []
    for line in lines[1:]:
        pid, status, label = _launchd_row(line)
        if status != "0":
            units.append(UnitObservation(label, "failed" if pid == "-" else "running",
                f"last exit status {status}" + ("" if pid == "-" else f", running as pid {pid}")))
    return FailedUnits("Darwin", tuple(units))
