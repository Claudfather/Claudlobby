"""Short-lived native runtime fixtures. Only opaque IDs select a teardown.

All absolute paths, native labels and the one roster are derived here. No
caller-supplied directory or recorded teardown command is ever executed.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

from .canary_agent import MANAGER_CONTROLS, WORKER_EXIT, WORKER_IDLE
from .canary_fixture import BOTS, FLEET, prepare
from .standalone.installation import Installation, native_start_fence
from .standalone.resources import get_resources
from .supervision_inventory import Adapter, InventoryError, _catalog
from .standalone.supervision_runtime import assert_native_absent, assert_quiescent


class CanaryError(RuntimeError):
    pass


class _Refusal(CanaryError):
    def __init__(self, operation, response):
        error = response.get("error")
        if (response.get("ok") is not False or not isinstance(error, dict)
                or not isinstance(response.get("data"), dict)):
            raise CanaryError(f"{operation} refused without a complete error response")
        self.code = error.get("code")
        self.data = response["data"]
        self.command = response.get("command")
        self.message = error.get("message", "unspecified error")
        super().__init__(f"{operation} refused: {self.message}")

    def transient_bot_inventory(self, bot, filename):
        # If the transition precedes launchctl print, the same unit can
        # disagree with the first list both at print and at the final list.
        changed = f"{filename}: declared launchd activity changed during inventory"
        printed = f"{filename}: cannot observe effective definition: launchd list/print activity changed"
        prefix = "incomplete enrollment inventory: "
        cause = self.data.get("cause")
        return (self.command == "bot.stop" and self.code == "unavailable"
                and cause in (prefix + changed, f"{prefix}{printed}; {changed}")
                and self.data == dict(fleet=FLEET, bot=bot, requested="stop", native_outcome="unattempted",
                                      runtime_state="unknown", cause=cause))

    def transient_recorder_inventory(self):
        # Only the pre-effect operator check emits this exact cause. An
        # uncertain stop instead reports member outcomes. Never replay it.
        cause = self.data.get("cause")
        return (self.command == "host.supervision.stop" and self.code == "unavailable"
                and isinstance(cause, str) and bool(cause)
                and self.data.keys() == {"cause", "loaded_ownership_unobservable"}
                and self.data["loaded_ownership_unobservable"] is True
                and self.message == f"operator ancestry could not be verified: {cause}")


def _prefix():
    return f"clc-{os.getuid()}-"


@dataclass(frozen=True)
class Canary:
    id: str

    def __post_init__(self):
        if not re.fullmatch("[0-9a-f]{20}", self.id):
            raise CanaryError("supply the exact ID from canary up")

    @property
    def base(self):
        # A fixed, short system path keeps both native socket paths portable.
        return Path("/tmp").resolve() / (_prefix() + self.id)

    @property
    def install(self):
        return Installation(self.base / "install", self.base / "data")

    @property
    def prefix(self):
        return "clc" + self.id

    @property
    def marker(self):
        return self.base / ".canary"

    @property
    def removal(self):
        """Holds the command that removes this canary, for a person: nothing here runs it."""
        return self.base / ".remove-with"

    def binding(self):
        info = self.base.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise CanaryError("not a private canary directory")
        return {"schema": 1, "id": self.id, "device": info.st_dev, "inode": info.st_ino}

    def check(self):
        binding = self.binding()
        info = self.marker.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_size > 512):
            raise CanaryError("invalid canary marker")
        record = json.loads(self.marker.read_bytes())
        if (not isinstance(record, dict) or record.get("binding") != binding
                or "publication" not in record or (record["publication"] is not None
                and not re.fullmatch("[0-9a-f]{64}", str(record["publication"])))):
            raise CanaryError("canary marker does not identify this directory")
        for name in ("install", "data", "home", "tmp"):
            if (self.base / name).resolve() != self.base / name:
                raise CanaryError("redirected canary path")

        return record["publication"]

    def mark(self, publication=None):
        fd, name = tempfile.mkstemp(dir=self.base, prefix=".marker-")
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"binding": self.binding(), "publication": publication}, f)
                f.flush()
                os.fsync(f.fileno())
            temporary.replace(self.marker)
            directory = os.open(self.base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

    def environment(self):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.base / "home"),
               "TMPDIR": str(self.base / "tmp"),
               "LANG": "en_US.UTF-8" if os.uname().sysname == "Darwin" else "C.UTF-8",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        if os.uname().sysname == "Linux":
            env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
        return env

    def describe(self):
        return {"id": self.id, "root": str(self.install.data_root), "cli": str(self.install.cli),
                "fleet": FLEET, "prefix": self.prefix, "home": str(self.base / "home"),
                "tmpdir": str(self.base / "tmp"),
                "socket": str(self.install.data_root / "state/plane/ingest.sock")}

    @contextmanager
    def locked(self):
        fd = os.open(self.base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.check()
            if not os.path.samestat(os.fstat(fd), self.base.lstat()):
                raise CanaryError("canary changed while locking")
            yield fd
        finally:
            os.close(fd)

    def command(self, *args):
        if self.install.cli.resolve() != self.install.cli:
            raise CanaryError("redirected canary launcher")
        result = subprocess.run([self.install.cli, "--root", self.install.data_root, "--json", *args],
                                cwd=self.base, env=self.environment(), text=True, capture_output=True)
        operation = " ".join(args[2:4] if args[0] == "--fleet" else args[:2])
        try:
            response = json.loads(result.stdout)
        except ValueError as exc:
            raise CanaryError(f"{operation} did not return a result") from exc
        if not isinstance(response, dict):
            raise CanaryError(f"{operation} did not return a result")
        if result.returncode or response.get("ok") is not True:
            raise _Refusal(operation, response)
        return response["data"]


@contextmanager
def _isolated(canary):
    # Scoped to this single CLI invocation. Never import an operator's env
    # tiers, Plane routing, plugin homes or selected fleet into the fixture.
    original = dict(os.environ)
    env = canary.environment()  # Adapter and compositor also read the process environment.
    try:
        os.environ.clear()
        os.environ.update(env)
        yield
    finally:
        os.environ.clear()
        os.environ.update(original)


@dataclass(frozen=True)
class Native:
    manager: str
    domain: str
    directory: Path
    search: tuple[Path, ...]

    @classmethod
    def observe(cls, adapter):
        manager, domain, directories, _, _ = _catalog(adapter.catalog())
        if manager == "Darwin":
            directory = Path.home() / "Library/LaunchAgents"
        else:
            directory = Path(f"/run/user/{os.getuid()}/systemd/user")
        if directory not in directories or directory.resolve() != directory:
            raise CanaryError("isolated user-unit placement is unavailable")
        return cls(manager, domain, directory, tuple(directories))

    def placement(self):
        return {"manager": self.manager, "domain": self.domain, "directory": str(self.directory)}

    def files(self, canary):
        for bot in (*BOTS, None):
            label = canary.prefix + ("." + bot if bot else "-plane-daemon")
            filename = label + (".plist" if self.manager == "Darwin" else ".service")
            target = self.domain + "/" + label if self.manager == "Darwin" else filename
            endpoint = (Path(f"/tmp/tmux-{os.getuid()}") / label if bot
                        else canary.install.data_root / "state/plane/ingest.sock")
            yield bot, self.directory / filename, target, endpoint

    def absent(self, canary, adapter, *, before=False):
        for _, path, target, endpoint in self.files(canary):
            assert_native_absent(adapter, manager=self.manager, domain=self.domain, target=target,
                                 installed_file=path, search_directories=self.search,
                                 socket_path=endpoint if before else None)
            if not before:
                # A prior stop may have removed the file before cgroup drain.
                proof = assert_quiescent(adapter, installed_file=path, target=target,
                                         socket_path=endpoint, settle_s=10)
                if proof.details["socket_state"] == "refused":
                    endpoint.unlink()


def _start(canary, adapter, native, *, bots=BOTS):
    from .plane.daemon import probe_daemon_info

    files = tuple(native.files(canary))
    _, file, target, endpoint = files[-1]
    source = canary.install.data_root / "runtime/_host/timers" / file.name
    enrolled = adapter.bot_enroll(source, file, target)
    if not enrolled.attempted or enrolled.returncode:
        raise CanaryError("canary recorder enrollment was not confirmed")
    deadline = time.monotonic() + 30
    while True:
        info = probe_daemon_info(endpoint)
        if info and info["cli"] == str(canary.install.cli) and info["root"] == str(canary.install.data_root):
            break
        if time.monotonic() >= deadline:
            raise CanaryError("canary recorder did not confirm its installation")
        time.sleep(0.2)
    # Sequential starts keep the two cold-start observations independent.
    starts = {}
    for bot in bots:
        started = time.monotonic()
        outcome = canary.command("--fleet", FLEET, "bot", "start", bot)
        if outcome["state"] != "running":
            raise CanaryError(f"{bot} did not reach running")
        starts[bot] = round(time.monotonic() - started, 3)
    _register_linux_bots(native.manager, files)
    return starts


def _stop_recorder(canary, adapter, native, file, target, endpoint):
    """Finish a partial install only when the exact recorder is provably idle."""
    from .job_operations import _check_node, _owner_lock_node, _pin_node
    from .plane.daemon import lock_path
    from .supervision_inventory import _properties

    source = canary.install.data_root / "runtime/_host/timers" / file.name
    with ExitStack() as pins:
        saved = _pin_node(file, pins)
        original = _pin_node(source, pins)
        if original[1].content != saved[1].content:
            raise CanaryError("recorder definition differs from publication")
        try:
            state = adapter.unit_state(file, target)
        except InventoryError:
            # Linux can have the committed file but still report not-found
            # after a crash between copy and daemon-reload. Refresh once.
            if native.manager != "Linux":
                raise
            props = _properties(adapter.properties(target).require())
            if (props["Id"] != target or props["LoadState"] != "not-found"
                    or props["ActiveState"] != "inactive" or props["NeedDaemonReload"] not in ("yes", "no")
                    or any(props[k] for k in ("UnitFileState", "FragmentPath", "WorkingDirectory",
                                              "Environment", "ExecStart", "DropInPaths", "Triggers", "TriggeredBy"))):
                raise
            _check_node(file, saved)
            _check_node(source, original)
            if not adapter.reload_manager().confirmed:
                raise
            _check_node(file, saved)
            _check_node(source, original)
            state = adapter.unit_state(file, target)
        if state.load == "loaded" and state.active == "active":
            for delay in (1, 2, None):
                _check_node(file, saved)
                _check_node(source, original)
                try:
                    canary.command("host", "supervision", "stop", "--host-job", "plane-daemon")
                    return
                except _Refusal as exc:
                    if native.manager != "Darwin" or delay is None or not exc.transient_recorder_inventory():
                        raise
                    time.sleep(delay)
        unloaded = native.manager == "Darwin" and state == ("unchanged", "unloaded", "inactive")
        if not unloaded and (state.load != "loaded" or state.active not in ("inactive", "failed")):
            raise CanaryError("recorder native state is unknown")
        # Hold the same lock as the daemon through native stop and removal.
        lock = lock_path(endpoint)
        if lock.parent.resolve() != lock.parent:
            raise CanaryError("recorder lease directory is redirected")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        pins.callback(os.close, fd)
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        _owner_lock_node(lock, fd, identity)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert_quiescent(adapter, installed_file=file, target=target, socket_path=endpoint)
        _check_node(file, saved)
        _check_node(source, original)
        if unloaded:
            if adapter.unit_state(file, target) != state:
                raise CanaryError("recorder changed during rollback")
        elif adapter.read("svc_job_stop_exact", source, file, target, "0") != "effect-attempted\nstopped\n":
            raise CanaryError("recorder stop is unconfirmed")
        assert_quiescent(adapter, installed_file=file, target=target, socket_path=endpoint)
        _owner_lock_node(lock, fd, identity)
        _check_node(file, saved)
        file.unlink()
        if native.manager == "Linux" and not adapter.reload_manager().confirmed:
            raise CanaryError("recorder reload is unconfirmed")


def _published(canary, adapter, publication):
    from .active_config import read_current_config

    native = Native.observe(adapter)
    current = read_current_config(canary.install.data_root, installation=canary.install)
    if (publication != current["fingerprint"]
            or current.get("supervision") != native.placement()):
        raise CanaryError("fixture publication or native placement changed")
    files = list(native.files(canary))
    expected = {path.name for _, path, _, _ in files}
    units = [row for row in current["units"] if row["platform"] == native.manager]
    suffix = ".plist" if native.manager == "Darwin" else ".service"
    watchdog = [row for row in units if Path(row["source"]).name == canary.prefix + ".keepalive" + suffix]
    if watchdog:
        if len(watchdog) != 1 or watchdog[0].get("scope") != "fleet":
            raise CanaryError("unexpected canary watchdog")
        units = [row for row in units if row is not watchdog[0]]
    hashes = {Path(row["source"]).name: row["sha256"] for row in units}
    if hashes.keys() != expected or len(units) != len(expected):
        raise CanaryError("unexpected canary unit roster")
    for _, file, _, _ in files:
        if file.is_symlink() or (file.exists() and (
                not file.is_file() or file.stat().st_uid != os.getuid()
                or hashlib.sha256(file.read_bytes()).hexdigest() != hashes[file.name])):
            raise CanaryError("canary definition changed, refusing teardown")
    return native, files, watchdog[0] if watchdog else None


def _stop_bot(canary, adapter, publication, native, bot, file):
    # launchd can finish the initial job while inventory is reading it.
    # Only an exact pre-effect refusal permits a second stop.
    for delay in (1, None):
        try:
            canary.command("--fleet", FLEET, "bot", "stop", bot, "--now")
            return
        except _Refusal as exc:
            if native.manager != "Darwin" or delay is None or not exc.transient_bot_inventory(bot, file.name):
                raise
            time.sleep(delay)
            if canary.check() != publication:
                raise
            _published(canary, adapter, publication)
            # Other units may already be gone during teardown. This
            # particular definition must still be present after the read.
            if not file.is_file() or file.is_symlink():
                raise


def _removal_command(identifier):
    """`canary down` with the CLI that is running now, as a person types it. An environment can name another one."""
    program = Path(sys.argv[0]).absolute()
    cli = [sys.executable, "-m", "claudlobby"] if program.name == "__main__.py" else [str(program)]
    return shlex.join([*cli, "canary", "down", identifier])


def _teardown(canary, adapter):
    from .active_config import _snapshot_path

    publication = canary.check()
    snapshot = _snapshot_path(canary.install.data_root)
    if publication is None and snapshot.exists():
        raise CanaryError("published fixture has no matching canary fingerprint")
    if publication is not None and not snapshot.exists():
        # Interrupted after recording intent but before the atomic publication.
        # Without a snapshot, never stop or unlink anything in the native domain.
        Native.observe(adapter).absent(canary, adapter, before=True)
    elif publication is not None:
        native, files, _ = _published(canary, adapter, publication)
        for bot, file, target, endpoint in files:
            if not file.exists() and not file.is_symlink():
                continue
            if bot:
                try:
                    _stop_bot(canary, adapter, publication, native, bot, file)
                except _Refusal as exc:
                    # A late inventory failure can follow de-enrollment. Never
                    # reissue a stop with unknown effects. Demand fresh proof
                    # on this exact target before touching another consumer.
                    if (exc.command != "bot.stop" or exc.code != "unavailable"
                            or exc.data.get("native_outcome") != "unknown"
                            or exc.data.get("target") != target):
                        raise
                    assert_native_absent(adapter, manager=native.manager, domain=native.domain,
                                         target=target, installed_file=file, search_directories=native.search)
                    assert_quiescent(adapter, installed_file=file, target=target,
                                     socket_path=endpoint, settle_s=10)
            else:
                _stop_recorder(canary, adapter, native, file, target, endpoint)
        # A direct private-CLI start takes a shared runtime lock. Exclude
        # starts across the final observations and removal, including retries.
        with native_start_fence(canary.install):
            native.absent(canary, adapter)
            canary.check()
            shutil.rmtree(canary.base)
        return
    canary.check()
    shutil.rmtree(canary.base)


def up(*, with_undeclared_dir=False, worker_activity=None, manager_dialog=False,
       with_legacy_pulse=False, with_projects=False, with_env_tiers=False, slow_manager=False,
       tokenless_bridge=False):
    from .active_config import publish_current_config

    other_options = any((with_undeclared_dir, worker_activity, manager_dialog, with_projects, with_env_tiers))
    if tokenless_bridge and (other_options or slow_manager or with_legacy_pulse):
        raise CanaryError("tokenless bridge needs a separate canary")
    # Original pulse keeps episode and pane clocks per bot name, even
    # across fleets in one installation. Only the prompt delay can be
    # combined with the otherwise standalone legacy check.
    if with_legacy_pulse and other_options:
        raise CanaryError("legacy pulse needs a separate canary, optionally with --slow-manager")
    resources = get_resources()
    canary = Canary(secrets.token_hex(10))
    removal = _removal_command(canary.id)
    canary.base.mkdir(mode=0o700)
    try:
        canary.mark()
    except BaseException:
        # Only the directory we just created, and only while still empty.
        if not canary.marker.exists():
            canary.base.rmdir()
        raise
    with canary.locked(), _isolated(canary):
        adapter = Adapter(resources)
        try:
            (canary.base / "tmp").mkdir()
            canary.removal.write_bytes(os.fsencode(removal))
            config = Path.home() / ".config/claudlobby"
            config.mkdir(parents=True)
            (config / "system.yaml").write_text(f"host:\n  unit_prefix: {canary.prefix}\n")
            native = Native.observe(adapter)
            native.directory.mkdir(parents=True, exist_ok=True)
            if native.directory.stat().st_uid != os.getuid():
                raise CanaryError("unit directory belongs to another user")
            snapshot = prepare(canary.base, canary.prefix, resources, native.placement(),
                               with_undeclared_dir=with_undeclared_dir, worker_activity=worker_activity,
                               manager_dialog=manager_dialog, slow_manager=slow_manager,
                               with_legacy_pulse=with_legacy_pulse, with_projects=with_projects,
                               with_env_tiers=with_env_tiers, tokenless_bridge=tokenless_bridge)
            native.absent(canary, adapter, before=True)
            publish_current_config(snapshot, installation=canary.install, expected_previous=None,
                                   before_replace=lambda: canary.mark(snapshot["fingerprint"]))
            # The missing-token scenario must observe the failed worker start itself.
            starts = _start(canary, adapter, native, bots=("manager",) if tokenless_bridge else BOTS)
            return {**canary.describe(), "manager": native.manager, "start_seconds": starts,
                    "remove": removal}
        except BaseException as exc:
            try:
                _teardown(canary, adapter)
            except Exception as cleanup:
                raise CanaryError(f"canary {canary.id} retained after {type(exc).__name__}, "
                                  f"teardown unproved: {cleanup}. Remove with: {removal}") from exc
            raise


def down(identifier):
    canary = Canary(identifier)
    resources = get_resources()
    with canary.locked(), _isolated(canary):
        if Path(__file__).resolve().is_relative_to(canary.base):
            # The canary's own CLI holds its runtime lock for as long as this command runs, and the removal needs
            # that lock for itself. It would stop both bots and the recorder first and refuse then.
            raise CanaryError("a canary's own CLI cannot remove it. Nothing was stopped. "
                              f"Run: {os.fsdecode(canary.removal.read_bytes())}")
        _teardown(canary, Adapter(resources))
    return {"id": identifier, "removed": True}


def listing():
    for directory in sorted(Path("/tmp").resolve().glob(_prefix() + "*")):
        try:
            canary = Canary(directory.name.removeprefix(_prefix()))
            canary.check()
            yield canary.describe()
        except (ValueError, CanaryError, OSError):
            continue


def _request_control(canary, control, *, repeat=False, missing=None):
    pipe = canary.base / control.name
    try:
        fd = os.open(pipe, os.O_NONBLOCK | os.O_WRONLY | os.O_NOFOLLOW)
    except FileNotFoundError as exc:
        if missing is None:
            raise
        raise CanaryError(missing) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISFIFO(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise CanaryError("invalid offline agent control")
        fault = canary.base / "repeat-exit"
        if repeat:
            fault.touch(mode=0o600, exist_ok=False)
        try:
            os.write(fd, control.token)
        except BaseException:
            if repeat:
                fault.unlink(missing_ok=True)
            raise
    finally:
        os.close(fd)


# Leave time in the two-minute recovery scenario for observing readiness.
SWEEP_TIMEOUT = 90


def _sweep(canary, row, lock):
    """Run exactly the composed one-shot through its own stable CLI admission.

    The real supervisor owns the bot services. Never install a recurring job
    whose child lifetime prevents scoped stop. Keep the fixture lock open in
    the sweep and its background emitters even if the caller is interrupted.
    """
    from .job_operations import _await_group_quiet, _capture_group

    admission = row["admission"]
    if (row["fleet"] != FLEET or row["phase"] != "producers" or not row["enroll"]
            or admission["mode"] != "oneshot" or admission["unit"] != canary.prefix + ".keepalive"
            or admission["argv"][0] != str(canary.install.cli)
            or canary.install.cli.resolve() != canary.install.cli):
        raise CanaryError("unbound watchdog unit")
    cwd = Path(row["working_directory"])
    if cwd != canary.install.data_root or cwd.resolve() != cwd:
        raise CanaryError("unbound watchdog working directory")
    # Supply the private login defaults only where the native unit does not.
    env = {**canary.environment(), **row["environment"]}
    if env["HOME"] != str(canary.base / "home") or env["TMPDIR"] != str(canary.base / "tmp"):
        raise CanaryError("unbound watchdog environment")
    # A directory fd can be low enough to collide with a shell redirection.
    # Background emitters can hold a pipe open after the launcher has exited.
    with tempfile.TemporaryFile(dir=canary.base) as output:
        lease = fcntl.fcntl(lock, fcntl.F_DUPFD, 32)
        try:
            process = subprocess.Popen(admission["argv"], env=env, cwd=cwd,
                                       pass_fds=(lease,), start_new_session=True,
                                       stdin=subprocess.DEVNULL, stdout=output,
                                       stderr=subprocess.STDOUT)
        finally:
            os.close(lease)
        witness = None
        try:
            witness = _capture_group(process.pid)
            process.wait(timeout=SWEEP_TIMEOUT)
        except BaseException as exc:
            # Signal only our unreaped session leader's group. The supervisor
            # owns the bot services independently of this one-shot.
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            _await_group_quiet(witness)
            if isinstance(exc, subprocess.TimeoutExpired):
                raise CanaryError("watchdog sweep timed out") from exc
            raise
        _await_group_quiet(witness)
        output.seek(max(0, output.tell() - 2048))
        tail = output.read().decode(errors="replace")
    if process.returncode or f"claudlobby: skipped {admission['unit']}:" in tail:
        raise CanaryError(f"watchdog sweep did not complete (exit {process.returncode}): {tail[-300:]}")


def _register_linux_bots(manager, files):
    if manager != "Linux":
        return
    # Both pulse and the watchdog test registration in the user's config dir.
    # Its private HOME sees only links to the two exact runtime units.
    directory = Path.home() / ".config/systemd/user"
    if directory.resolve() != directory:
        raise CanaryError("redirected registration directory")
    directory.mkdir(parents=True, exist_ok=True)
    for bot, path, _, _ in files:
        if bot:
            link = directory / path.name
            if not link.is_symlink() and not link.exists():
                link.symlink_to(path)
            if not link.is_symlink() or link.readlink() != path:
                raise CanaryError("unexpected bot registration")
    if set(directory.iterdir()) != {directory / path.name for bot, path, _, _ in files if bot}:
        raise CanaryError("foreign bot registration")


def _worker_endpoint(files):
    """Report the pre-sweep socket separately from systemd's retained active state."""
    from .standalone.supervision_runtime import RuntimeEvidenceError, assert_private_endpoint_quiet

    _, _, target, socket = next(row for row in files if row[0] == "worker")
    try:
        return assert_private_endpoint_quiet(socket, target=target)
    except RuntimeEvidenceError:
        # A live socket is normal on an idle sweep. Never count an
        # inconclusive observation as evidence of session loss.
        return "unconfirmed"


def _server_digest(*fields):
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def _server(canary, adapter, row, *, require_current=False):
    """Bind a private socket to its live offline provider, without exposing host IDs."""
    from . import native_session

    bot, file, target, endpoint = row
    state = adapter.unit_state(file, target) if file.is_file() else None
    if state is None or state.load != "loaded" or state.active not in ("active", "inactive"):
        raise CanaryError("canary bot is not enrolled")
    parent = endpoint.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise CanaryError("untrusted canary socket directory")
    node = endpoint.lstat()
    if not stat.S_ISSOCK(node.st_mode) or node.st_uid != os.getuid() or node.st_nlink != 1:
        raise CanaryError("invalid canary server socket")
    account = canary.base / "home" / bot
    directory = canary.install.data_root / "local" / FLEET / "runtime/bots" / bot
    binding = directory, endpoint.name, endpoint.parent.parent
    receipt = native_session._binding(native_session.read(directory), *binding, account)
    live = native_session.observe(adapter, *binding, process_start=True)
    provider = native_session._provider_session(directory, account, live)
    # A watchdog launch can still be pending. It may be observed from the
    # exact provider record, but never targeted until its receipt confirms.
    if require_current and (receipt["pending"] or receipt["process"] != live["process"]
                            or receipt.get("provider_start") != live["process_start"]):
        raise CanaryError("worker has no confirmed current process")
    if (provider["sessionId"] != receipt["session_id"] or receipt != native_session.read(directory)
            or not os.path.samestat(node, endpoint.lstat())):
        raise CanaryError("canary server identity changed")

    identity = {"socket": _server_digest(node.st_dev, node.st_ino),
                "pane": _server_digest(live["process"], live["process_start"])}
    return identity, binding


def _servers(canary, adapter, files, *, require_current=False):
    bots = {row[0]: row for row in files if row[0]}
    manager, _ = _server(canary, adapter, bots["manager"])
    if not require_current and _worker_endpoint(files) in {"absent", "refused"}:
        return {"manager": manager, "worker": None}, None
    worker, binding = _server(canary, adapter, bots["worker"], require_current=require_current)
    if any(worker[key] == manager[key] for key in ("socket", "pane")):
        raise CanaryError("canary servers are not independent")
    return {"manager": manager, "worker": worker}, binding


def _stop_worker_server(canary, adapter, files):
    from .bot_operations import _operation_lock

    # The fixture lock excludes sweeps and other canary operations. The
    # private CLI uses the bot lifecycle lock for starts, stops and restarts.
    # Hold both from the first live observation through the adapter effect.
    with _operation_lock(canary.install.data_root, "canary server stop"):
        _, binding = _servers(canary, adapter, files, require_current=True)
        stopped = adapter.stop_private_server(*binding)
        if not stopped.attempted or stopped.returncode:
            raise CanaryError("private server stop was not confirmed")


def exercise(identifier, action, *, repeat=False, server=False, activity=False, control=None):
    canary = Canary(identifier)
    resources = get_resources()
    with canary.locked() as lock, _isolated(canary):
        publication = canary.check()
        if not publication:
            raise CanaryError("canary has no publication")
        adapter = Adapter(resources)
        native, files, watchdog = _published(canary, adapter, publication)
        if action == "servers":
            servers, _ = _servers(canary, adapter, files)
            return {"id": identifier, "servers": servers}
        if action == "manager":
            if control not in MANAGER_CONTROLS:
                raise CanaryError("unknown offline manager control")
            _request_control(canary, MANAGER_CONTROLS[control],
                             missing="manager control requires --with-legacy-pulse")
            return {"id": identifier, "outcome": f"manager {control} requested"}
        if watchdog is None:
            raise CanaryError("create a new canary with watchdog support")
        fault = canary.base / "repeat-exit"
        if action == "clear":
            if activity:
                if os.path.lexists(fault):
                    raise CanaryError("clear the recurring fault before resetting activity")
                _request_control(canary, WORKER_IDLE,
                                 missing="activity reset requires a held or stalled worker")
                return {"id": identifier, "outcome": "worker idle requested"}
            from .canary_agent import locked_fault
            with locked_fault(fault) as (_, count):
                fault.unlink()
            return {"id": identifier, "outcome": "fault cleared", "recurring_exits": count}
        if action == "crash":
            if server:
                if repeat or os.path.lexists(fault):
                    raise CanaryError("clear the recurring fault before stopping a server")
                _stop_worker_server(canary, adapter, files)
                return {"id": identifier, "outcome": "worker server stop requested"}
            _request_control(canary, WORKER_EXIT, repeat=repeat)
            return {"id": identifier, "outcome": "worker exit requested"}
        if action != "tick":
            raise CanaryError("unknown exercise")
        # Refuse a changed registration before giving the watchdog control.
        _register_linux_bots(native.manager, files)
        endpoint = _worker_endpoint(files)
        _sweep(canary, watchdog, lock)
        return {"id": identifier, "outcome": "watchdog completed", "worker_socket_before": endpoint}
