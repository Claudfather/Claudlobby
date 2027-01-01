"""Fixed installation-owned native jobs of the independent updater: its own, and the notice of a restart.

Outer callers validate operator authority and prepare the current UpdateStore
operation first. Dispatch must run after releasing its process/runtime locks.
Each job executes only the installed independent updater, with its one private
word; it neither imports mutable source nor joins the fleet consumer roster.
``RUN`` goes on with an update and starts only on request. ``RESTART_NOTICE``
starts with the computer, tells people that an update was cut off, and ends.
"""
from __future__ import annotations

from dataclasses import dataclass
import base64
import hashlib
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile

from . import UpdateError
from .installation import _sync_directory, read_installation, unit_systemd_command
from .supervisor import Caller, ExecStart, SupervisorRefused, UnitState
from .supervision_inventory import (
    _catalog, _properties, _darwin_print, _darwin_binding,
)


RUN, RESTART_NOTICE = "_run", "_restart-notice"
#: The name of each job, up to the digest of its installation. supervisor.sh knows the same two.
_LABELS = {RUN: "com.claudlobby.update.", RESTART_NOTICE: "com.claudlobby.update.restart."}
#: The name of the second one among the computer's jobs, where a person switches it off.
RESTART_NOTICE_JOB = "update-restart-notice"


@dataclass(frozen=True)
class UpdateJob:
    manager: str
    target: str
    source: Path | None  # the copy beside the updater's program: the updater's own job has one, the notice has none
    installed: Path
    content: bytes
    word: str = RUN


def _plain(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise UpdateError("updater job paths must be absolute and unredirected")
    return path


def update_job_label(installation, word=RUN):
    """One deterministic name codec; a label alone never proves ownership."""
    return _LABELS[word] + hashlib.sha256(str(installation.directory).encode()).hexdigest()[:16]


def update_job_definition(installation, *, manager, domain, install_directory, native_target=None, word=RUN):
    """Deterministic definition, independent of active_config and Git revision.

    The content of either job never changes between versions: an installed one must match it exactly, and
    the check that refuses another content runs in every update."""
    current = read_installation(installation.directory)
    if (current.directory, current.data_root) != (installation.directory, installation.data_root):
        raise UpdateError("updater job installation record differs")
    # Copied recovery support loads the canonical dataclass in a separate
    # module. Exact recorded paths bind it; nominal Python class identity does not.
    installation = current
    installed_directory = _plain(install_directory)
    if not installed_directory.is_dir() or installed_directory.stat().st_uid != os.getuid():
        raise UpdateError("updater native directory is not owned by the current user")
    executable = _plain(installation.bin / "claudlobby-update")
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise UpdateError("independent installed updater is unavailable")
    label, at_start = update_job_label(installation, word), word == RESTART_NOTICE
    if native_target is not None:
        allowed = ({label + ".service"} if manager == "Linux" else
                   {f"gui/{os.getuid()}/{label}", f"user/{os.getuid()}/{label}"} if manager == "Darwin" else set())
        if not isinstance(native_target, str) or native_target not in allowed:
            raise UpdateError("updater exact native target differs from its installation or current user")
        if manager == "Darwin":
            domain = native_target.rsplit("/", 1)[0]
    # The private route derives data_root from installation.json. No mutable
    # runtime arguments, environment, source paths or per-operation unit name.
    argv = [str(executable), word]
    if manager == "Linux":
        name, target = label + ".service", label + ".service"
        directory = str(installation.directory)
        if any(character in directory for character in "\n\r\0"):
            raise UpdateError("updater directory has invalid native characters")
        # WorkingDirectory is one literal path, not ExecStart's quoted argv.
        # Only specifiers expand. A trailing slash protects a final space or
        # backslash from the unit-file whitespace/continuation parser.
        working_directory = directory.replace("%", "%%")
        if directory[-1].isspace() or directory.endswith("\\"):
            working_directory += "/"
        said = "notice of a restart during an update" if at_start else "independent update"
        content = (f"[Unit]\nDescription=Claudlobby {said}\n[Service]\nType=exec\n"
                   + "WorkingDirectory=" + working_directory + "\n"
                   + "ExecStart=" + unit_systemd_command(argv) + "\n"
                   + "Restart=no\nKillMode=control-group\nTimeoutStopSec=30\n"
                   + ("[Install]\nWantedBy=default.target\n" if at_start else "")).encode()
    elif manager == "Darwin":
        if domain not in {f"gui/{os.getuid()}", f"user/{os.getuid()}"}:
            raise UpdateError("updater job launchd domain differs from current user")
        name, target = label + ".plist", domain + "/" + label
        content = plistlib.dumps({"Label": label, "ProgramArguments": argv,
            "WorkingDirectory": str(installation.directory), "RunAtLoad": at_start, "KeepAlive": False}, sort_keys=True)
    else:
        raise UpdateError("unsupported updater native manager")
    # Published installers know one job file beside the two programs, and refuse an installation with a second one.
    source = None if at_start else installation.bin / name
    return UpdateJob(manager, target, source, installed_directory / name, content, word)


def _definition(installation, adapter, install_directory, *, native_target=None, parse_catalog=_catalog, word=RUN):
    manager, domain, directories, names, loaded = parse_catalog(adapter.catalog())
    if Path(install_directory) not in directories:
        raise UpdateError("updater native directory is absent from the observed search path")
    job = update_job_definition(installation, manager=manager, domain=domain, install_directory=install_directory,
                                native_target=native_target, word=word)
    if not job.installed.exists():
        if job.installed.name in loaded:
            raise UpdateError("loaded updater name has no owned installed definition")
        if word == RESTART_NOTICE and job.installed.name in names:
            raise UpdateError("restart notice is listed without its installed definition")
    if manager == "Darwin":
        disabled = adapter.disabled(job.target.rsplit("/", 1)[0])
        if disabled.get(job.installed.stem) == "disabled":
            raise UpdateError("updater job has an explicit disabled native override")
    for directory in set(directories):
        other = directory / job.installed.name
        if other != job.installed and (other.exists() or other.is_symlink()):
            raise UpdateError("another native definition shadows the updater job")
    return job


def _check_file(path, content):
    if (path.is_symlink() or not path.is_file() or path.read_bytes() != content
            or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o777 != 0o644):
        raise UpdateError("updater native definition differs from the fixed installation job")


def _publish_missing(path, content):
    _plain(path.parent)
    if path.exists() or path.is_symlink():
        _check_file(path, content)
        return
    fd, name = tempfile.mkstemp(prefix=".update-job-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)  # create-only; never replace a foreign node
        except FileExistsError:
            _check_file(path, content)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _observe(job, installation, adapter, *, observed_properties=None, after_launch=False):
    if job.source is not None:
        _check_file(job.source, job.content)
    _check_file(job.installed, job.content)
    props = _properties(adapter.properties(job.target).require()) if job.manager == "Linux" else None
    if props is not None and props["LoadState"] == "not-found":
        if (props["Id"] != job.target or props["ActiveState"] != "inactive" or props["FragmentPath"]
                or props["DropInPaths"] or props["WorkingDirectory"] or props["Environment"] or props["ExecStart"]
                or job.word == RESTART_NOTICE and (props["UnitFileState"] or props["Triggers"] or props["TriggeredBy"])):
            raise UpdateError("absent updater native binding is unknown")
        return "unloaded"
    if observed_properties is None:
        state = adapter.unit_state(job.installed, job.target)
    else:
        # Inventory may positively observe a same-UID launchd job outside the
        # caller's control domain. This proves only its exact loaded binding;
        # control callers still require the native state/control-domain check.
        if job.manager != "Darwin":
            raise UpdateError("print observation requires launchd")
        state = UnitState("unchanged", "loaded", observed_properties["ActiveState"])
    if job.manager == "Linux":
        if (props["Id"] != job.target or props["LoadState"] != "loaded"
                or props["FragmentPath"] != str(job.installed) or props["DropInPaths"]
                or props["NeedDaemonReload"] != "no" or props["Triggers"] or props["TriggeredBy"]
                or props["WorkingDirectory"] != str(installation.directory) or props["Environment"]
                or state.load != "loaded"):
            raise UpdateError("updater effective native definition differs")
        # start --no-block can advance between the two systemd reads.
        moved = props["ActiveState"] != state.active
        if moved and not (after_launch and (props["ActiveState"], state.active) in {
            ("inactive", "activating"), ("inactive", "active"), ("activating", "active"),
        }):
            raise UpdateError("updater native state changed during observation")
        executable = str(installation.bin / "claudlobby-update")
        try:
            command = adapter.update_job_exec(job.installed, job.target)
        except SupervisorRefused as exc:
            raise UpdateError("updater effective executable or argv differs or is unverified") from exc
        if command != ExecStart(executable, (executable, job.word), False):
            raise UpdateError("updater effective executable or argv differs or is unverified")
        if moved:
            # Recheck the same binding once. Require agreement and no regression.
            settled = _observe(job, installation, adapter)
            if settled == "running" or (settled == "starting" and state.active == "activating"):
                return settled
            raise UpdateError("updater native state regressed after launch")
    else:
        disabled = adapter.disabled(job.target.rsplit("/", 1)[0])
        props = observed_properties if observed_properties is not None else (
            _darwin_print(adapter.properties(job.target).require(), job.target) if state.load == "loaded" else {})
        bound = _darwin_binding(job.installed.name, job.content, str(job.installed),
            str(installation.directory), {}, props, state.load == "loaded", disabled)
        if state.file_state != "unchanged" or bound["EnabledState"] != "enabled" or bound["ActiveState"] != state.active:
            raise UpdateError("updater launchd state or disabling differs")
    if state.load == "unloaded" and state.active == "inactive":
        return "unloaded"
    if state.load != "loaded" or state.active not in {"active", "activating", "inactive", "failed"}:
        raise UpdateError("updater native state is unknown")
    if job.word == RESTART_NOTICE and job.manager == "Linux":
        # A cut after publishing the unit may leave an exact, loaded job disabled at boot.
        if props["UnitFileState"] != state.file_state or state.file_state not in {"enabled", "disabled"}:
            raise UpdateError("restart notice enablement is unknown or changed during observation")
        if state.file_state == "disabled":
            return "disabled"
    return {"active": "running", "activating": "starting", "inactive": "inactive", "failed": "failed"}[state.active]


def observe_update_job(installation, adapter, install_directory, *, native_target=None):
    """Fresh exact state; an unreadable/refused observation never means inactive."""
    job = _definition(installation, adapter, install_directory, native_target=native_target)
    return {"target": job.target, "state": _observe(job, installation, adapter)}


def _native(operation, job, **options):
    try:
        result = operation(job.installed, job.target, **options)
    except SupervisorRefused as exc:
        raise UpdateError("updater native request refused or outcome unknown; reobserve the same job") from exc
    if result.outcome is None:
        raise UpdateError("updater native request refused or outcome unknown; reobserve the same job")
    return result.outcome


def prepare_update_job(installation, adapter, install_directory):
    """Create exact missing definitions and enroll without starting/bouncing."""
    job = _definition(installation, adapter, install_directory)
    if job.source.exists() and job.installed.exists():
        state = _observe(job, installation, adapter)
        if state in {"running", "starting", "inactive", "failed"}:
            return {"target": job.target, "state": state}
    _publish_missing(job.source, job.content)
    _publish_missing(job.installed, job.content)
    # No enable, disable, bootout, restart or kickstart belongs to enrollment.
    outcome = _native(adapter.enroll_update_job, job)
    if outcome not in {"enrolled", "already-enrolled", "already-running"}:
        raise UpdateError("updater enrollment was not acknowledged")
    return {"target": job.target, "state": _observe(job, installation, adapter)}


def restart_notice_on(jobs):
    """Whether the settings of this computer's jobs have the notice of a restart on."""
    job = jobs.get(RESTART_NOTICE_JOB)
    return job is not None and job.get("enroll", True) is not False


def _restart_notice(installation, adapter, install_directory):
    try:
        job = _definition(installation, adapter, install_directory, word=RESTART_NOTICE)
        if not job.installed.exists() and not job.installed.is_symlink():
            expected = (UnitState("not-found", "not-found", "inactive") if job.manager == "Linux"
                        else UnitState("unchanged", "unloaded", "inactive"))
            if adapter.unit_state(job.installed, job.target) != expected:
                raise UpdateError("restart notice absence is unverified")
            return job, False
        state = _observe(job, installation, adapter)
        return job, None if state in {"disabled", "unloaded"} else True
    except UpdateError:
        raise
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise UpdateError("restart notice enrollment could not be verified") from exc


def observe_restart_notice(installation, adapter, install_directory) -> bool | None:
    """True for enrolled, False for absent, None for an exact file still disabled or unloaded.

    Unknown ownership or native state raises UpdateError and never authorizes a change.
    """
    return _restart_notice(installation, adapter, install_directory)[1]


def set_restart_notice(installation, adapter, install_directory, *, on, preserve=False):
    """Put the notice of a restart in, or take it away, and say which. A second call changes nothing.

    Linux enables it at boot. A new launchd registration runs once at load.
    Only the exact file and native binding of this job may be removed."""
    if type(on) is not bool:
        raise UpdateError("restart notice choice is unknown")
    job, observed = _restart_notice(installation, adapter, install_directory)
    result = "in place" if on else "off"
    if observed is on:
        return result
    if preserve:
        raise UpdateError("restart notice enrollment changed during the software update")
    if on:
        _publish_missing(job.installed, job.content)
        if _native(adapter.set_restart_notice, job, on=True) != "enabled":
            raise UpdateError("the notice of a restart was not acknowledged")
    else:
        _check_file(job.installed, job.content)
        if _native(adapter.set_restart_notice, job, on=False) != "removed":
            raise UpdateError("the notice of a restart was not taken away")
    if _restart_notice(installation, adapter, install_directory) != (job, on):
        raise UpdateError("restart notice did not reach the requested state")
    return result


def run_update_job(installation, adapter, install_directory, *, record, native_target=None):
    """Start/resume only the current prepared operation; attach if already active."""
    if (record is None or record["phase"] == "prepare" or not record.get("finalized", True)
            or record["phase"] == "done" and not record.get("health_errors")):
        raise UpdateError("no prepared update requires the independent job")
    job = _definition(installation, adapter, install_directory, native_target=native_target)
    state = _observe(job, installation, adapter)
    if state in {"running", "starting"}:
        return {"request_id": record["request_id"], "target": job.target, "state": state}
    if state not in {"inactive", "failed"}:
        raise UpdateError("updater job is not enrolled and inactive")
    outcome = _native(adapter.run_update_job, job)
    if outcome not in {"run-requested", "already-running"}:
        raise UpdateError("updater native launch was not acknowledged")
    return {"request_id": record["request_id"], "target": job.target,
            "state": _observe(job, installation, adapter, after_launch=True),
            "native_acknowledgement": outcome}


def bind_update_job(store, adapter, install_directory):
    """Retain exact independent native placement in the same operation record."""
    store._assert_locked()
    record = store.load()
    if record is None or record["phase"] not in {"prepare", "quiesce"}:
        raise UpdateError("updater job binding requires the current prepared operation")
    job = _definition(store.installation, adapter, install_directory)
    _observe(job, store.installation, adapter)
    binding = {"manager": job.manager, "target": job.target, "source": str(job.source),
        "installed": str(job.installed), "sha256": hashlib.sha256(job.content).hexdigest(),
        "content_base64": base64.b64encode(job.content).decode("ascii")}
    if record.get("updater_job") not in (None, binding):
        raise UpdateError("independent updater native binding changed")
    record["updater_job"] = binding
    store.save(record)
    return binding


def verify_update_job_runner(installation, adapter, install_directory, *, native_target=None):
    """Require actual native job membership; argv/environment never authorize it.

    The copied stdlib runner uses the same retained definition and canonical
    supervisor ancestry operation when mutable source/environment are absent.
    Only positive membership in this exact job can authorize the runner.
    """
    job = _definition(installation, adapter, install_directory, native_target=native_target)
    if _observe(job, installation, adapter) not in {"running", "starting"}:
        raise UpdateError("independent updater is not running in its native job")
    if adapter.caller_status(job.installed, job.target, str(os.getpid())) is not Caller.MEMBER:
        raise UpdateError("updater caller is external to its exact native job or membership is unknown")
    return {"target": job.target, "native_member": True}
