"""Native manager adapter and readers shared by inventory and the independent updater."""

from __future__ import annotations

from functools import partial
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from typing import Literal
from xml.parsers.expat import ExpatError

from .pane_process import SessionPane, observe_session, sole_pane
from .resources import PackageResources, get_resources
from .unit_owner import Ownership, owner_status, read_owner


class InventoryError(ValueError):
    """Coverage or binding could not be proved; activation must not continue."""


class CatalogChanged(InventoryError):
    """The inventory refused, and the installed/loaded catalog changed while it read.

    The service manager's catalog read before the units differs from the one read after
    them: something was installed, loaded or unloaded meanwhile (for example the services
    and timers a Launch just started). Any other issue in the same read may only be the
    same movement seen unit by unit. The refusal stands; nothing read is trusted. Only a
    new, complete read, once the catalog holds still, can pass. A caller may read again
    (``read_settled``).
    """


def runtime_unit_directory() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "systemd/user"


def runtime_mask(path: str | Path, name: str) -> bool:
    """This user's exact `mask --runtime` link for NAME, to /dev/null.

    systemd reports such a mask's own link as FragmentPath. The same rule as
    the native reader: exact runtime path, link and directory owned by the
    caller, link target /dev/null. Never an arbitrary foreign link.
    """
    runtime = runtime_unit_directory()
    node = Path(path)
    try:
        owners = {node.lstat().st_uid, node.parent.lstat().st_uid}
        target = os.readlink(node)
    except OSError:
        return False
    return runtime.is_absolute() and node == runtime / name and owners == {os.getuid()} and target == "/dev/null"


def private_socket_path(tmpdir: str, label: str) -> Path:
    return Path(tmpdir) / f"tmux-{os.getuid()}" / label


class Adapter:
    """One selected-native invocation owner, also usable by activation controls.

    ``call`` returns CompletedProcess so callers retain the adapter's 0/1/3
    effect and refusal meanings. Inventory never sources lib-common
    or bot.conf; cold bot readiness calls source their existing helper owner.
    Every call explicitly overrides an inherited native adapter directory.
    """

    _FUNCTIONS = frozenset({
        "svc_activation_bot_fence",
        "svc_activation_bot_ready",
        "svc_bot_bridge_ready",
        "svc_bot_fresh_handoff",
    })

    def __init__(self, package: PackageResources | None = None, *, runner=None,
                 _selected_gui_uid: int | None = None, batch_launchd: bool = False, remaining=None,
                 read_timeout: float | None = 30):
        self.package = package if package is not None else get_resources()
        self._runner = runner if runner is not None else self._run
        if _selected_gui_uid is not None and _selected_gui_uid != os.getuid():
            raise InventoryError("selected GUI domain belongs to another user")
        self._selected_gui_uid = _selected_gui_uid
        self.batch_launchd = batch_launchd
        self.remaining = remaining
        self.read_timeout = read_timeout

    def in_selected_gui(self, target: str):
        """Run the same native owner in this UID's reviewed GUI bootstrap."""
        if (not isinstance(target, str)
                or not re.fullmatch(rf"gui/{os.getuid()}/[A-Za-z0-9_.-]+", target)):
            raise InventoryError("selected GUI target is not owned by this user")
        return Adapter(self.package, runner=self._runner, _selected_gui_uid=os.getuid(),
                       remaining=self.remaining, read_timeout=self.read_timeout)

    def runner(self, command, *, timeout, **kwargs):
        """Keep the inspection bound even for callers using the runner directly."""
        if self.remaining is not None:
            timeout = self.remaining() if timeout is None else min(timeout, self.remaining())
        return self._runner(command, timeout=timeout, **kwargs)

    @staticmethod
    def _run(command, *, timeout, env, capture_output, text, input=None):
        # A timed-out Bash must not leave its readiness poll/native child behind.
        # This never signals supervisor-owned services that the manager started.
        with subprocess.Popen(command, stdin=subprocess.PIPE if input is not None else None,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=text, env=env, start_new_session=True) as process:
            try:
                stdout, stderr = process.communicate(input, timeout=timeout)
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
                raise
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    def call(self, function: str, *args: str | Path, timeout: float = 30):
        if function not in self._FUNCTIONS:
            raise InventoryError(f"unsupported private adapter function: {function}")
        native = self.package.native
        if not native.is_absolute() or not (native / "supervisor.sh").is_file():
            raise InventoryError("selected release has no native supervision adapter")
        command = ['_SUPERVISOR_LIB_DIR="$1"; shift; _OS=$(uname -s) || exit 3;',
                   '. "$_SUPERVISOR_LIB_DIR/supervisor.sh" || exit 3; "$@"']
        argv = ["/bin/bash", "-c", " ".join(command), "supervision-inventory",
                str(native), function, *(str(arg) for arg in args)]
        return self._invoke(argv, timeout)

    def session_state(self, bot_dir: Path | str, label: str, tmpdir: str, installed=None,
                      target=None) -> Literal["ready", "absent", "unknown"]:
        """A missing socket alone never licenses a restart. A live bridge must belong to this pane."""
        from .supervisor_socket import plain_session_config, private_server

        bot_dir = Path(bot_dir)
        if (not bot_dir.is_absolute() or not Path(tmpdir).is_absolute() or bool(installed) != bool(target)
                or not re.fullmatch(r"[a-zA-Z0-9_.-]+", label)):
            raise InventoryError("invalid private session binding")
        config = (bot_dir / "bot.conf").read_bytes()
        configured, directory = private_server(bot_dir, config=config)
        if configured != label or directory and directory != tmpdir:
            raise InventoryError("private session binding differs from bot configuration")
        deadline = time.monotonic() + 30
        try:
            private_socket_path(tmpdir, label).lstat()
        except FileNotFoundError:
            try:
                if installed:
                    inactive = self.unit_state(installed, target).active == "inactive"
                elif sys.platform.startswith("linux"):
                    # An active/running start can still be creating the socket.
                    state = self.service_status(label)
                    inactive = state.active and state.substate == "exited"
                else:
                    inactive = False
            except (InventoryError, OSError, subprocess.SubprocessError):
                return "unknown"
            return "absent" if inactive else "unknown"
        pid = self.session_process(bot_dir, label, tmpdir)
        if not pid:
            return "unknown"
        if plain_session_config(config, label, tmpdir):
            return "ready"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "unknown"
        return self._session_bridge(bot_dir, label, tmpdir, pid, remaining)

    def _session_bridge(self, bot_dir, label, tmpdir, pid, timeout) -> Literal["ready", "unknown"]:
        bridge = self.call("svc_bot_bridge_ready", bot_dir, label, tmpdir, str(pid), timeout=timeout)
        if bridge.returncode not in (0, 1):
            raise InventoryError("private session bridge check did not finish")
        return "ready" if not bridge.returncode else "unknown"

    def plain_session(self, bot_dir: Path, label: str, tmpdir: str) -> str | None:
        """Observe an exact unbridged session. Missing sockets need the full observer."""
        process = self.session_process(bot_dir, label, tmpdir)
        # Stale sockets and failed or ambiguous reads need independent quiet proof.
        return None if process is None else "ready" if process else "unknown"

    def _tmux(self):
        tmux = os.environ.get("TMUX_BIN")
        if not tmux and self._selected_gui_uid is not None:
            # launchctl masks child lookup failures. Match lib-common.sh's
            # fallback order before wrapping a minimal SSH environment.
            tmux = shutil.which("tmux") or shutil.which(
                "tmux", path="/usr/bin:/usr/local/bin:/opt/homebrew/bin")
            if not tmux:
                return None
        return tmux or "tmux"

    def native_session(self, bot_dir: Path, label: str, tmpdir: str | Path, *,
                       caller: int | None = None, process_start: bool = False) -> SessionPane | None:
        read = self._reader("native session", timeout=30, utc=True)
        return observe_session(read.run, self._tmux(), Path(bot_dir), label, str(tmpdir),
                               caller=caller, process_start=process_start)

    def session_screen(self, bot_dir: Path, label: str, tmpdir: str) -> str | None:
        """Capture the exact private bot window in the launch's own tmux namespace."""
        if not (bot_dir.is_absolute() and Path(tmpdir).is_absolute()
                and re.fullmatch(r"[a-zA-Z0-9_.-]+", label) and re.fullmatch(r"[a-zA-Z0-9_-]+", bot_dir.name)):
            return None
        tmux = self._tmux()
        if not tmux:
            return None
        result = self._invoke([tmux, "-L", label, "capture-pane", "-t", f"={bot_dir.name}:", "-p"],
                              30, tmux_tmpdir=tmpdir)
        return None if result.returncode else result.stdout

    def session_process(self, bot_dir: Path, label: str, tmpdir: str) -> int | None:
        """The process in the only pane of the bot's exact session: 0 when tmux names no one live pane, and
        None when there is no socket of this user's, or no tmux, to ask."""
        if not bot_dir.is_absolute() or not Path(tmpdir).is_absolute() or not re.fullmatch(r"[a-zA-Z0-9_.-]+", label):
            raise InventoryError("invalid private session binding")
        socket = private_socket_path(tmpdir, label)
        try:
            # Match the shell observer's -S and -O even through a link. Falling
            # back there would inspect only the current window of this session.
            info = socket.stat()
        except FileNotFoundError:
            return None
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            return None
        tmux = self._tmux()
        if not tmux:
            return None
        try:
            pane = sole_pane(partial(self._invoke, timeout=30), tmux, label, bot_dir.name, tmpdir)
        except FileNotFoundError:
            return None
        return pane[0] if pane else 0

    def _invoke(self, argv, timeout, *, tmux_tmpdir=None, text=True, utc=False, input=None):
        # Inherited shell functions must not replace uname or the manager.
        env = {key: value for key, value in os.environ.items()
               if key not in ("BASH_ENV", "ENV") and not key.startswith("BASH_FUNC_")}
        env["LC_ALL"] = "C"
        if utc:
            env["TZ"] = "UTC"
        # The installed CLI's sys.executable is its release-owned interpreter.
        # Native stdlib readers must not select an unrelated python3 from PATH.
        # Preserve the exact venv spelling; an invalid binding must fail closed.
        env["CLAUDLOBBY_NATIVE_PYTHON"] = sys.executable
        if tmux_tmpdir is not None:
            env["TMUX_TMPDIR"] = tmux_tmpdir
        if self._selected_gui_uid is not None:
            from .supervisor_launchd import as_user
            argv = as_user(self._selected_gui_uid, argv)
        return self.runner(argv,
                           capture_output=True, text=text, timeout=timeout, env=env,
                           **({"input": input} if input is not None else {}))

    def read(self, function, *args) -> str:
        result = self.call(function, *args)
        if result.returncode:
            raise InventoryError(f"{function} failed ({result.returncode}): {result.stderr.strip()}")
        return result.stdout

    def _reader(self, operation, *, raw=False, timeout=None, utc=False):
        """Share one read deadline, selected GUI, environment and process-group cleanup."""
        from .supervisor import Read, SupervisorRefused
        budget = self.read_timeout if timeout is None else timeout
        deadline = None if budget is None else time.monotonic() + budget

        def run(argv, *, limit=None, tmux_tmpdir=None):
            remaining = None if deadline is None else deadline - time.monotonic()
            if limit is not None:
                remaining = limit if remaining is None else min(limit, remaining)
            try:
                if remaining is not None and remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, budget)
                return self._invoke(argv, remaining, text=not raw, tmux_tmpdir=tmux_tmpdir, utc=utc)
            except (OSError, subprocess.TimeoutExpired) as exc:
                if raw or timeout is not None:
                    raise
                raise SupervisorRefused(f"{operation} unavailable: {exc}") from exc

        return Read(run, operation)

    def _supervisor(self, operation, **options):
        from .supervisor import select
        return select(self._reader(operation, **options))

    def job_witness(self, file: str | Path, target: str):
        from .supervisor import UnitRef
        return self._supervisor("job witness").job_witness(UnitRef(str(file), target))

    def stop_job(self, source, file, target, expected_pid: int, *, timeout=30):
        from .supervisor import SupervisorRefused, UnitRef
        if type(expected_pid) is not int or expected_pid < 0:
            raise SupervisorRefused("invalid expected job PID")
        return self._supervisor("job stop", timeout=timeout).stop_job(
            Path(source), UnitRef(str(file), target), expected_pid)

    def reload_manager(self):
        return self._supervisor("manager reload", timeout=30).reload_manager()

    def service_status(self, label: str):
        return self._supervisor("service status", timeout=5).service_status(label)

    def start_verdict(self, label: str):
        return self._supervisor("service start", timeout=10).start_verdict(label)

    def service_enrolled(self, label: str) -> bool:
        return self._supervisor("service enrollment", timeout=5).service_enrolled(label)

    def unit_owner(self, file: str | Path, directory: str | Path, *, data: bytes | None = None) -> Ownership:
        """Read the installed unit or use the inventory's already bounded bytes."""
        if data is not None:
            return owner_status(Path(file), data, str(directory))
        if not sys.executable or not os.access(sys.executable, os.X_OK):
            return Ownership.UNKNOWN
        return read_owner(str(file), str(directory))

    def caller_status(self, file, target, caller):
        from .supervisor import UnitRef
        return self._supervisor("caller ancestry", timeout=30).callers(caller, (UnitRef(str(file), target),))[0]

    def caller_statuses(self, caller, pairs, *, timeout=30):
        from .supervisor import UnitRef
        if not pairs:
            raise InventoryError("missing caller targets")
        units = tuple(UnitRef(str(file), target) for file, target in pairs)
        return self._supervisor("caller ancestry", timeout=timeout).callers(caller, units)

    def job_run_properties(self, *names: str):
        """Query the whole schedule once, with timestamps in UTC regardless of local time."""
        return self._supervisor("job run history", utc=True).job_run_properties(names)

    def properties(self, *names: str, timeout=30):
        return self._supervisor("properties", timeout=timeout).properties(names)

    def launchd_batch(self, domain: str, *labels: str):
        return self._supervisor("launchd property batch", timeout=30).launchd_batch(domain, labels)

    def catalog(self, *names: str) -> str:
        # A universal-newline conversion could turn a carriage return into a second job.
        from .supervisor import SupervisorRefused
        try:
            return self._supervisor("catalog", raw=True).catalog(names).record()
        except SupervisorRefused as exc:
            raise SupervisorRefused(f"svc_inventory_catalog failed (3): {exc}") from exc

    def disabled(self, domain: str) -> dict[str, str]:
        return self._supervisor("launchd disabled overrides").disabled(domain)

    def failed_units(self):
        return self._supervisor("failed-unit observation").failed_units()

    def observe_quiet(self, file: str | Path, target: str, known_group: str, settle_s: int):
        from .supervisor import UnitRef
        timeout = None if self.read_timeout is None else self.read_timeout + settle_s
        return self._supervisor("quiet observation", timeout=timeout).quiet(
            UnitRef(str(file), target), known_group, settle_s)

    def stopped_members(self, file: str | Path, target: str) -> int:
        from .supervisor import UnitRef
        return self._supervisor("stopped unit processes").stopped_members(UnitRef(str(file), target))

    def run_host_job(self, file: str | Path, target: str):
        from .supervisor import SupervisorRefused, UnitRef
        if not Path(file).is_file():
            raise SupervisorRefused("missing installed host job")
        return self._supervisor("host job", timeout=60).run_host_job(UnitRef(str(file), target))

    def run_update_job(self, file: str | Path, target: str):
        from .supervisor import UnitRef
        return self._supervisor("updater launch", timeout=30).run_update_job(UnitRef(str(file), target))

    def enroll_update_job(self, file: str | Path, target: str):
        from .supervisor import UnitRef
        return self._supervisor("updater enrollment", timeout=30).enroll_update_job(UnitRef(str(file), target))

    def set_restart_notice(self, file: str | Path, target: str, *, on: bool):
        from .supervisor import UnitRef
        return self._supervisor("restart notice", timeout=30).set_restart_notice(UnitRef(str(file), target), on=on)

    def update_job_exec(self, file: str | Path, target: str):
        from .supervisor import UnitRef
        return self._supervisor("updater ExecStart").update_job_exec(UnitRef(str(file), target))

    def bot_enroll(self, source, file, target, bot_dir="", cause="", ask: bool = False, *, timeout=30):
        from .supervisor import StartCause, UnitRef
        return self._supervisor("bot enrollment", timeout=timeout).bot_enroll(
            Path(source), UnitRef(str(file), target), StartCause(str(bot_dir), cause, ask))

    def bot_disenroll(self, source, file, target, bot_dir, label, tmpdir, *, timeout=30):
        from .supervisor import UnitRef
        from .supervisor_lifecycle import PrivateServer
        return self._supervisor("bot removal", timeout=timeout).bot_disenroll(
            Path(source), UnitRef(str(file), target), PrivateServer(Path(bot_dir), label, str(tmpdir)))

    def stop_private_server(self, bot_dir, label, tmpdir, *, timeout=30):
        from .supervisor_lifecycle import PrivateServer
        return self._supervisor("private server stop", timeout=timeout).stop_private_server(
            PrivateServer(Path(bot_dir), label, str(tmpdir)))

    @staticmethod
    def _saved(saved):
        from .supervisor import SupervisorRefused, UnitState
        parts = saved.split()
        if len(parts) != 3 or parts[2] not in ("active", "inactive"):
            raise SupervisorRefused("invalid saved state")
        return UnitState(*parts)

    def activation_pause(self, file, target, saved, caller, owner="", *binding, timeout=30):
        from .supervisor import SupervisorRefused, UnitRef
        from .supervisor_lifecycle import PrivateServer
        server = None
        if owner == "bot-owned" and len(binding) == 3:
            directory, label, tmpdir = binding
            server = PrivateServer(Path(directory), label, str(tmpdir))
        elif owner not in ("", "timer-owned") or binding:
            raise SupervisorRefused("invalid pause capability")
        return self._supervisor("activation pause", timeout=timeout).activation_pause(
            UnitRef(str(file), target), self._saved(saved), caller, owner, server)

    def activation_retire(self, file: str | Path, target: str, *, timeout=30):
        """End an update pause after the definition and its enablement have been removed."""
        from .supervisor import SupervisorRefused, UnitRef
        if os.path.lexists(file):
            raise SupervisorRefused("job still has a definition")
        return self._supervisor("job retirement", timeout=timeout).activation_retire(UnitRef(str(file), target))

    def activation_start(self, file: str | Path, target: str, bot_dir="", cause="", ask: bool = False, *, timeout=30):
        from .supervisor import StartCause, SupervisorRefused, UnitRef
        if not Path(file).is_file():
            raise SupervisorRefused("missing candidate unit")
        return self._supervisor("activation start", timeout=timeout).activation_start(
            UnitRef(str(file), target), StartCause(bot_dir, cause, ask))

    def activation_resume(self, file: str | Path, target: str, saved: str, bot_dir="", cause="", ask: bool = False, *, timeout=30):
        from .supervisor import StartCause, SupervisorRefused, UnitRef
        if not Path(file).is_file():
            raise SupervisorRefused("missing installed unit")
        return self._supervisor("activation resume", timeout=timeout).activation_resume(
            UnitRef(str(file), target), self._saved(saved), StartCause(bot_dir, cause, ask))

    def activation_snapshot(self, file: str | Path, target: str):
        """Only an installed definition with a restorable file state can be journaled."""
        from .supervisor import SupervisorRefused
        if not Path(file).is_file():
            raise SupervisorRefused("missing installed unit file")
        return self.unit_state(file, target).restorable()

    def observe_units(self, asks):
        """One state, snapshot or quiet result per unit, None where a separate read is needed."""
        from .supervisor import UnitRef
        return self._supervisor("unit observations").observe_units(
            tuple((kind, UnitRef(str(file), target)) for kind, file, target in asks))

    def activation_pause_each(self, caller: str, pairs, *, timeout=120) -> tuple[bool, ...]:
        from .supervisor import SupervisorRefused, UnitRef
        try:
            units = tuple(UnitRef(str(file), target) for file, target in pairs)
        except ValueError as exc:
            raise SupervisorRefused("incomplete pause target") from exc
        return self._supervisor("pause timed jobs", timeout=timeout).activation_pause_each(caller, units)

    def activation_resume_each(self, triples, *, timeout=60) -> tuple[bool, ...]:
        from .supervisor import UnitRef
        plans = tuple((UnitRef(str(file), target), self._saved(saved)) for file, target, saved in triples)
        return self._supervisor("restore timed jobs", timeout=timeout).activation_resume_each(plans)

    def unit_state(self, file: str | Path, target: str):
        from .supervisor import UnitRef
        return self._supervisor("unit state").state(UnitRef(str(file), target))

    def one_pass(self, catalog: str) -> OnePassAdapter:
        """This adapter for one whole read that has just read ``catalog`` (the operator gate's)."""
        return OnePassAdapter(self, catalog)


_LAUNCHD_WORKERS = 8


class OnePassAdapter:
    """The same native answers as ``adapter``, in a few processes, for one whole read.

    The operator gate reads every unit fresh on each call; this only changes how many
    processes one such read starts, never what it asks or concludes:

    - ``catalog``, which the reader has just read, answers the next catalog read once:
      the inventory opens on it, and its closing catalog read is still fresh.
    - ``prefetch_properties`` asks one ``properties`` about many units.
      Each block whose ``Id`` is its unit answers that unit's next property read, once;
      any other unit, or a batch that fails or does not answer one block per unit, is
      read alone, as before.
    - With ``batch_launchd`` (on a Mac: the operator gate, an update's own read and its forecast),
      ``prefetch_launchd`` supplies each macOS print status and both streams once, under the
      same deadline as individual reads, and ``caller_statuses`` asks the ancestry questions
      over one fresh job list. Movement of any job then refuses the read (``CatalogChanged``).

    Nothing is kept beyond the read: a new read makes a new adapter.
    """

    def __init__(self, adapter: Adapter, catalog: str):
        self._adapter = adapter
        self.package = adapter.package
        self._catalog = catalog
        self._properties: dict[str, str] = {}
        self._launchd = {}
        self._launchd_domain = None
        self._opening_jobs = {}

    def __getattr__(self, name):
        return getattr(self._adapter, name)

    def catalog(self, *names: str) -> str:
        if not names and self._catalog is not None:
            catalog, self._catalog = self._catalog, None
            if self._adapter.batch_launchd:
                manager, domain, _, _, _ = _catalog(catalog, launchd_jobs=self._opening_jobs)
                if manager == "Darwin":
                    self._launchd_domain = domain
            return catalog
        return self._adapter.catalog(*names)

    def properties(self, *names, timeout=30):
        from .supervisor import PropertyRead
        if len(names) == 1:
            if names[0] in self._properties:
                return PropertyRead(0, self._properties.pop(names[0]), "")
            if names[0] in self._launchd:
                return self._launchd.pop(names[0])
        return self._adapter.properties(*names, timeout=timeout)

    def caller_statuses(self, caller, pairs, *, timeout=30):
        """One fresh native list for all predicates, independent of the property scan."""
        if not self._launchd_domain:
            return self._adapter.caller_statuses(caller, pairs, timeout=timeout)
        from .supervisor import caller_results
        catalog = self._adapter.catalog()
        jobs = {}
        manager, domain, _, _, _ = _catalog(catalog, launchd_jobs=jobs)
        if manager != "Darwin" or domain != self._launchd_domain or not pairs:
            raise InventoryError("changed launchd caller domain or missing targets")
        live = []
        for pid, _ in jobs.values():
            if pid != "-":
                if int(pid) <= 1:
                    raise InventoryError("invalid launchd owner PID")
                live.append(pid)
        if jobs.keys() != self._opening_jobs.keys():
            raise CatalogChanged("loaded launchd jobs changed before caller check: "
                                 + _launchd_change(self._opening_jobs, jobs))
        # As in _svc_activation_external_check, a missing label still needs
        # positive proof that another loaded job owns the caller chain.
        pids = " ".join(live)
        checks = []
        for file, target in pairs:
            selected, _, label = target.rpartition("/")
            if (selected != domain or not re.fullmatch(r"[A-Za-z0-9_.-]+", label)
                    or not str(file).startswith("/") or str(file).rsplit("/", 1)[1] != label + ".plist"):
                raise InventoryError("unproved launchd caller binding")
            if jobs.get(label) != self._opening_jobs.get(label):
                raise CatalogChanged(f"declared launchd caller PID or status changed: {label}")
            pid = jobs[label][0] if label in jobs else "-"
            checks.append(("launchd", pid + ": " + pids))
        return caller_results(self._adapter._reader("caller ancestry", timeout=timeout), caller, checks)

    def prefetch_launchd(self, domain, loaded, expected):
        """Read every listed job once, including same-user jobs visible from Aqua."""
        if not self._adapter.batch_launchd or not loaded:
            return
        from concurrent.futures import ThreadPoolExecutor

        def query(selected, group):
            results = self._adapter.launchd_batch(selected, *group)
            if results.keys() != {selected + "/" + name for name in group}:
                raise InventoryError("incomplete launchd property batch")
            return results

        def read(group):
            # Only a proved GUI miss for a foreign job can enter the user domain.
            # Do not wait for unrelated GUI batches before resolving those misses.
            results = query(domain, group)
            missing = [name for name in group if _user_job(
                domain, name + ".plist", expected, results[domain + "/" + name])]
            if missing:
                results.update(query(domain.replace("gui/", "user/", 1), missing))
            return results

        labels = [name.removesuffix(".plist") for name in loaded]
        # Stripe the sorted window so related labels do not all fall to one worker.
        count = min(_LAUNCHD_WORKERS, len(labels))
        with ThreadPoolExecutor(max_workers=count) as pool:
            batches = list(pool.map(read, (labels[i::count] for i in range(count))))
        for batch in batches:
            self._launchd.update(batch)

    def prefetch_properties(self, names) -> None:
        """Read the properties of every unit in ``names`` with one native call (Linux)."""
        names = tuple(names)
        if len(names) < 2:
            return
        try:
            result = self._adapter.properties(*names)
        except (OSError, subprocess.SubprocessError, InventoryError):
            return
        if result.returncode:
            return
        text = result.stdout or ""
        # One block per unit, as the single read prints it, a blank line between two.
        blocks = (text[:-1] if text.endswith("\n") else text).split("\n\n")
        if len(blocks) != len(names):
            return
        for name, block in zip(names, blocks):
            # Only a block shaped like one unit's whole read answers for it: every property
            # the read shows, nothing else, each once, and its own Id. Anything else (a value
            # holding a blank line, say) leaves that unit to be read alone.
            try:
                values = _key_values(block.splitlines())
            except InventoryError:
                continue
            if (values.get("Id") == name and name not in self._properties
                    and _SHOWN_PROPERTIES <= values.keys()
                    and values.keys() <= _SHOWN_PROPERTIES | _SHOWN_SERVICE_PROPERTIES):
                self._properties[name] = block + "\n"


_NAME = re.compile(r"[A-Za-z0-9_.@:-]+")
_SYSTEMD_NAME = re.compile(r"(?:[A-Za-z0-9_.@:-]|\\x[0-9a-fA-F]{2})+")
_SUFFIXES = (".service", ".timer", ".socket", ".path", ".plist")
#: The catalog rows that name units.
_LISTED = ("installed", "loaded")


def _linux_consumer(name):
    """A systemd unit of a kind that can be a consumer of this root: service, timer, socket or path.
    A user manager also lists device, mount, slice, scope and target units; they come and go with
    logins, terminal panes, mounts and devices, and the inventory never reads them."""
    return name.endswith(_SUFFIXES[:4])

def _launchd_header(line: str) -> bool:
    return line.split("\t") == ["PID", "Status", "Label"] or line.split() == ["PID", "Status", "Label"]


def _launchd_row(line: str) -> list[str]:
    """One launchctl list row: [PID or "-", last exit status, label]."""
    row = line.split()
    if len(row) != 3 or not re.fullmatch(r"-|[0-9]+", row[0]) or not re.fullmatch(r"-?[0-9]+", row[1]):
        raise InventoryError("unknown launchctl list row")
    return row


def _catalog(text, *, launchd_jobs=None, declared=None):
    """Optionally retain PID and exit status alongside the public activity view."""
    manager, domain, directories, names, loaded = "", "", [], set(), {}
    launchd_rows = False
    for line, ended in zip(text.splitlines(), text.splitlines(keepends=True)):
        fields = line.split("\t")
        if not launchd_rows and _launchd_header(line):
            launchd_rows = True
            continue
        if launchd_rows:
            # As in supervisor.sh, only a newline ends a row and only a space or tab ends a field.
            if re.search(r"[^\S \t\n]", ended):
                raise InventoryError("unknown launchctl list row")
            row = _launchd_row(line)
            key, value = "loaded", row[2] + ".plist"
            if launchd_jobs is not None and (declared is None or value in declared):
                launchd_jobs[row[2]] = (row[0], row[1])
        elif len(fields) == 2:
            key, value = fields
        else:
            raise InventoryError("malformed adapter catalog")
        if key == "manager" and not manager:
            manager = value
        elif key == "domain" and not domain:
            domain = value
        elif key == "directory" and Path(value).is_absolute():
            directories.append(Path(value))
        elif key in _LISTED:
            if manager == "Linux" and not _linux_consumer(value):
                continue
            pattern = _SYSTEMD_NAME if manager == "Linux" else _NAME
            if not pattern.fullmatch(value):
                raise InventoryError(f"unknown adapter catalog row: {line}")
            names.add(value)
            if key == "loaded":
                if value in loaded:
                    raise InventoryError("duplicate loaded identity")
                loaded[value] = ("active" if row[0] != "-" else "inactive") if launchd_rows else "unknown"
        else:
            raise InventoryError(f"unknown adapter catalog row: {line}")
    if not directories or manager not in ("Linux", "Darwin"):
        raise InventoryError("missing manager/search-path coverage")
    if manager == "Darwin" and (not launchd_rows or not re.fullmatch(r"(?:gui|user)/[0-9]+", domain)):
        raise InventoryError("unproved launchd domain")
    return manager, domain, directories, names, loaded


#: How many unit names a catalog change names, for each kind each way; the rest are counted.
_CHANGE_NAMES = 5


def _some_names(names, pattern):
    """``names`` for a refusal: sorted, at most ``_CHANGE_NAMES`` of them, and the rest counted."""
    shown = [name for name in sorted(names) if pattern.fullmatch(name)][:_CHANGE_NAMES]
    more = len(names) - len(shown)
    return ", ".join(shown + ([f"{more} more"] if more else []))


def _launchd_change(old, new):
    """Which jobs differ between two launchctl lists, each a dict by label: those that appeared and
    went, or else those whose process or exit status changed."""
    moved = [(word, names) for word, names in (("appeared", new.keys() - old.keys()),
                                               ("went", old.keys() - new.keys())) if names]
    if not moved:
        moved = [("changed", {name for name in new if new[name] != old[name]})]
    return "; ".join(f"{word} " + _some_names({name.removesuffix(".plist") for name in names}, _NAME)
                     for word, names in moved)


def _key_values(lines) -> dict[str, str]:
    """One unit's `systemctl show` lines as a dict; a repeated or bare key refuses."""
    result = {}
    for line in lines:
        key, separator, value = line.partition("=")
        if not separator or key in result:
            raise InventoryError("ambiguous native unit properties")
        result[key] = value
    return result


#: The properties ``properties`` shows of every unit, and those it shows of a service.
_SHOWN_PROPERTIES = frozenset({"Id", "LoadState", "ActiveState", "UnitFileState", "FragmentPath",
                               "DropInPaths", "NeedDaemonReload", "Triggers", "TriggeredBy"})
_SHOWN_SERVICE_PROPERTIES = frozenset({"WorkingDirectory", "Environment", "ExecStart"})


def _show_blocks(text):
    for block in text.split("\n\n"):
        if block.strip():
            yield block, _key_values(block.splitlines())


def _properties(text, *, foreign=False, parked=False):
    result = _key_values(text.splitlines())
    required = set(_SHOWN_PROPERTIES)
    service_fields = set(_SHOWN_SERVICE_PROPERTIES)
    allowed = required | service_fields
    remedy = ""
    if result.get("Id", "").endswith(".service"):
        # systemctl show omits an empty ExecStart list. An absent unit (not-found,
        # inactive, no fragment) has no definition and runs nothing, whether a
        # foreign dependency reference or a declared bot de-enrolled by bot stop.
        # Only a foreign loaded special unit (systemd-exit.service) gets the same
        # reading when loaded; a loaded or active declared unit must show its
        # exact command. A declared absent unit must also carry no binding data.
        absent = (result.get("LoadState") == "not-found" and result.get("ActiveState") == "inactive"
                  and result.get("FragmentPath") == ""
                  and (foreign or all(result.get(key) == "" for key in (
                      "WorkingDirectory", "Environment", "DropInPaths", "UnitFileState"))))
        # Parsing is not acceptance. Exact parked ownership or an owned quiet
        # runtime mask is proved below before a declared missing definition is used.
        parked_shape = (parked and result.get("LoadState") == "not-found"
                        and result.get("FragmentPath") == "" and result.get("DropInPaths") == "")
        masked_shape = (result.get("LoadState") == "masked" and result.get("ActiveState") in {"inactive", "failed"}
                        and result.get("UnitFileState") == "masked-runtime" and result.get("DropInPaths") == "")
        if (service_fields - result.keys() == {"ExecStart"}
                and (absent or parked_shape or masked_shape
                     or foreign and result.get("LoadState") in {"loaded", "not-found", "masked"})):
            result["ExecStart"] = ""
        elif not (foreign or parked) and result.get("LoadState") == "not-found" and result.get("ActiveState") == "failed":
            # systemd keeps a failed unit after its file is gone until this command
            # clears it. The inventory only names it.
            remedy = ("; it failed and its unit file is gone: "
                      f"run systemctl --user reset-failed {result['Id']}")
        required |= service_fields
    if not required <= result.keys() or not result.keys() <= allowed:
        raise InventoryError(f"missing/unknown native unit properties{remedy}")
    return result


def _darwin_disabled(text: str) -> dict[str, str]:
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines or lines[0] != "\tdisabled services = {" or lines[-1] != "\t}":
        raise InventoryError("unknown launchd disabled-override structure")
    result = {}
    for line in lines[1:-1]:
        match = re.fullmatch(r'\t\t"([A-Za-z0-9_.@:-]+)" => (enabled|disabled)', line)
        if not match or match[1] in result:
            raise InventoryError("unknown or duplicate launchd disabled override")
        result[match[1]] = match[2]
    return result


# Public field names observed on macOS 26.1 running and idle managed jobs. Only
# identity/launch fields below are interpreted; these diagnostic scalar names
# and coalition blocks are structurally checked, never treated as ownership.
_DARWIN_DIAGNOSTICS = {
    "active count", "stdout path", "stderr path", "asid", "minimum runtime",
    "exit timeout", "runs", "immediate reason", "forks", "execs", "initialized",
    "trampolined", "started suspended", "proxy started suspended", "checked allocations",
    "checked allocations reason", "checked allocations flags", "last exit code",
    "last terminating signal", "resource coalition", "jetsam coalition", "spawn type",
    "jetsam priority", "jetsam memory limit (active)", "jetsam memory limit (inactive)",
    "jetsamproperties category", "jetsam thread limit", "cpumon", "run interval", "properties",
    "event triggers", "event channels",
}


def _darwin_print(text: str, target: str, *, expected_pid=None) -> dict[str, str]:
    """Parse the observed tab-indented print projection without shell evaluation.

    Values/arguments containing controls or ambiguous surrounding whitespace are
    unsupported. Unknown diagnostic fields are retained by name: an unrelated
    job can be classified from its identity, but a managed match must refuse it.
    """
    lines = text.splitlines()
    if not lines or lines[0] != target + " = {" or lines[-1] != "}":
        raise InventoryError("launchd print target or outer structure differs")
    scalar, blocks = {}, {}
    index = 1
    while index < len(lines) - 1:
        line = lines[index]
        index += 1
        if not line:
            continue
        match = re.fullmatch(r"\t([^\t=]+) = (.*)", line)
        if not match or match[1] in scalar or match[1] in blocks:
            raise InventoryError("ambiguous launchd print field")
        key, value = match.groups()
        if value != "{":
            scalar[key] = value
            continue
        body, depth = [], 1
        while index < len(lines) - 1:
            inner = lines[index]
            index += 1
            if inner == "\t" * depth + "}":
                depth -= 1
                if depth == 0:
                    break
            elif inner.endswith((" = {", " => {")):
                depth += 1
            if inner and not inner.startswith("\t\t"):
                raise InventoryError("unknown launchd block indentation")
            body.append(inner)
        if depth:
            raise InventoryError("unterminated launchd print block")
        blocks[key] = body
    required = {"path", "type", "state", "program", "domain"}
    if not required <= scalar.keys() or not re.fullmatch(re.escape(target.rsplit("/", 1)[0]) + r" \[[0-9]+\]", scalar["domain"]):
        raise InventoryError("launchd print domain or execution identity is incomplete")
    if scalar["state"] == "running" and re.fullmatch(r"[0-9]+", scalar.get("pid", "")) and int(scalar["pid"]) > 1:
        active = "active"
    elif scalar["state"] == "not running" and "pid" not in scalar:
        active = "inactive"
    elif scalar["state"] == "spawn scheduled" and "pid" not in scalar:
        # launchd waits to relaunch a job that exited (its throttle, 10 s by default):
        # what systemd shows as activating (auto-restart). Never evidence of a running
        # process, and launchctl list shows the job with no PID (#2713).
        active = "activating"
    else:
        raise InventoryError("unknown or transitional launchd state")
    if expected_pid is not None and scalar.get("pid", "-") != expected_pid:
        raise CatalogChanged("declared launchd PID changed between list and print")
    for key in ("path", "program", "working directory"):
        if key in scalar and (not Path(scalar[key]).is_absolute() or scalar[key].strip() != scalar[key]
                              or any(ord(c) < 32 for c in scalar[key])):
            raise InventoryError("unsupported launchd execution path")
    argv = []
    for line in blocks.get("arguments", []):
        if not line.startswith("\t\t") or not line[2:] or line[2:].strip() != line[2:] or any(ord(c) < 32 for c in line[2:]):
            raise InventoryError("unsupported launchd argument representation")
        argv.append(line[2:])
    environments = {}
    for block in ("inherited environment", "default environment", "environment"):
        values = {}
        for line in blocks.get(block, []):
            match = re.fullmatch(r"\t\t([A-Za-z_][A-Za-z0-9_]*) => (.*)", line)
            if (not match or match[1] in values or match[2].strip() != match[2]
                    or any(ord(c) < 32 for c in match[2])):
                raise InventoryError("unsupported launchd environment representation")
            values[match[1]] = match[2]
        environments[block] = values
    effective = {**environments["inherited environment"], **environments["default environment"], **environments["environment"]}
    if "semaphores" in blocks and (len(blocks["semaphores"]) != 1 or not re.fullmatch(
            r"\t\tsuccessful exit => [0-9]+", blocks["semaphores"][0])):
        raise InventoryError("unknown launchd semaphore diagnostic")
    known = required | {"working directory", "pid", "arguments", *environments, "semaphores"} | _DARWIN_DIAGNOSTICS
    return {"Id": target.rsplit("/", 1)[1] + ".plist", "LoadState": "loaded", "ActiveState": active,
            "FragmentPath": scalar["path"], "WorkingDirectory": scalar.get("working directory", ""),
            "Program": scalar["program"], "Arguments": json.dumps(argv),
            "Environment": shlex.join(f"{key}={value}" for key, value in sorted(effective.items())),
            "ConfiguredEnvironment": json.dumps(environments["environment"], sort_keys=True),
            "Type": scalar["type"], "UnknownFields": json.dumps(sorted((scalar.keys() | blocks.keys()) - known))}


class _PlistKeys(dict):
    def __setitem__(self, key, value):
        if key in self:
            raise InventoryError("duplicate reviewed plist key")
        super().__setitem__(key, value)


def _darwin_source(content: bytes, *, strict: bool = True, remaining=None) -> dict:
    """Read launch identity/policy, not the shared WorkingDirectory predicate."""
    try:
        source = plistlib.loads(content, dict_type=_PlistKeys)
    except ExpatError as exc:
        # Some Apple system plists use XML that CoreFoundation accepts but
        # Expat rejects (for example, unquoted declaration/DOCTYPE values).
        # Normalize only that Darwin XML case through the native parser. The
        # original bytes remain in FileSnapshot; no converted bytes are sealed.
        if sys.platform != "darwin" or not content.lstrip().startswith(b"<?xml"):
            raise InventoryError("unreadable plist launch definition") from exc
        try:
            converted = subprocess.run(("/usr/bin/plutil", "-convert", "xml1", "-o", "-", "-"),
                                       input=content, capture_output=True,
                                       timeout=5 if remaining is None else min(5, remaining()))
            if converted.returncode or not converted.stdout:
                raise InventoryError("native plist normalization failed")
            # plutil silently keeps the last duplicate dictionary key. Refuse
            # any conversion that loses a key before _PlistKeys checks the
            # normalized XML's remaining duplicates and policy fields.
            key_tag = rb"<key(?=[\s>])"
            if len(re.findall(key_tag, content)) != len(re.findall(key_tag, converted.stdout)):
                raise InventoryError("native plist normalization lost keys")
            source = plistlib.loads(converted.stdout, dict_type=_PlistKeys)
        except InventoryError:
            raise
        except (OSError, subprocess.SubprocessError, ValueError, TypeError,
                plistlib.InvalidFileException, ExpatError) as native_exc:
            raise InventoryError("unreadable plist launch definition") from native_exc
    except (ValueError, TypeError, plistlib.InvalidFileException) as exc:
        raise InventoryError("unreadable plist launch definition") from exc
    if not isinstance(source, dict):
        raise InventoryError("plist launch definition is not an object")
    argv = source.get("ProgramArguments", [])
    env = source.get("EnvironmentVariables", {})
    program = source.get("Program", argv[0] if isinstance(argv, list) and argv else "")
    if strict and (not isinstance(argv, list) or not all(isinstance(arg, str) and arg and arg.strip() == arg
            and not any(ord(c) < 32 for c in arg) for arg in argv)
            or not isinstance(program, str) or not Path(program).is_absolute()
            or not isinstance(env, dict) or not all(isinstance(key, str) and isinstance(value, str) for key, value in env.items())
            or type(source.get("Disabled", False)) is not bool):
        raise InventoryError("unsupported plist program, arguments, environment or disabling")
    def strings(value):
        if isinstance(value, str):
            return (value,)
        if isinstance(value, dict):
            return tuple(text for key, item in value.items() for text in (*strings(key), *strings(item)))
        if isinstance(value, (list, tuple)):
            return tuple(text for item in value for text in strings(item))
        return ()
    return {"label": source.get("Label"), "program": program, "arguments": argv, "environment": env,
            "disabled": source.get("Disabled", False), "has_directory": "WorkingDirectory" in source,
            "directory": source.get("WorkingDirectory"), "strings": strings(source) if not strict else ()}


def _darwin_binding(name, content, installed_path, directory, environment, props, loaded, disabled, *, remaining=None):
    source = _darwin_source(content, remaining=remaining)
    if source["label"] != name.removesuffix(".plist") or any(source["environment"].get(key) != value for key, value in environment.items()):
        raise InventoryError("reviewed plist label or release identity differs")
    override = disabled.get(source["label"], "unset")
    if loaded:
        if not installed_path or not props:
            raise InventoryError("loaded consumer lacks installed source or effective binding")
        configured = json.loads(props["ConfiguredEnvironment"])
        automatic = {"OSLogRateLimit", "XPC_SERVICE_NAME"}
        if (props["FragmentPath"] != installed_path or props["Type"] != "LaunchAgent"
                or props["UnknownFields"] != "[]" or props["WorkingDirectory"] != directory
                or props["Program"] != source["program"] or json.loads(props["Arguments"]) != source["arguments"]
                or any(configured.get(key) != value for key, value in source["environment"].items())
                or set(configured) - source["environment"].keys() - automatic
                or configured.get("XPC_SERVICE_NAME", source["label"]) != source["label"]):
            raise InventoryError("loaded launchd definition differs from reviewed plist")
    else:
        props = {"LoadState": "unloaded", "ActiveState": "inactive"}
    # Override state is explicit, separate from the native adapter's restoration
    # token. validate_darwin_unit rechecks it around pause/restoration effects.
    props.update(UnitFileState="unchanged", DisabledOverride=override,
                 EnabledState=override if override != "unset" else "disabled" if source["disabled"] else "enabled")
    return props


def _launchd_missing(observed):
    return observed.returncode == 113 and "Could not find service" in observed.stderr


def _user_job(domain, name, expected, observed):
    return domain.startswith("gui/") and name not in expected and _launchd_missing(observed)
