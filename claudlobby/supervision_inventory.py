"""Read-only enrollment evidence for the Git updater, never enrollment.

Declarations must come from the reviewed current generated-config manifest,
not candidate renders substituted for the running configuration. Exact byte equality
binds argv and environment to that manifest; the native ownership reader remains
the sole parser of unit WorkingDirectory. A matching name is never ownership.
Generated and installed snapshots may differ during an update: the frozen
installed bytes define the original launch binding, while both snapshots and
the declared owner remain checked.

Unknown observations are blockers, not empty inventories. Darwin print and
print-disabled grammar is based on read-only macOS 26.1 observations, not a
stable Apple API. Exact identity fields are validated and unfamiliar managed
definition fields refuse completeness; native pause acceptance is separate.
No service mutations or filesystem writes occur here.
"""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, replace
import hashlib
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
from xml.parsers.expat import ExpatError

from .resources import PackageResources, get_resources


def _target(manager, domain, source):
    name = Path(source).name
    return domain + "/" + name.removesuffix(".plist") if manager == "Darwin" else name


def _wanted_by(content, source, paired_services):
    """Only the compositor's shipped Install grammar has publication authority."""
    if source.suffix == ".plist":
        return None
    wanted, section, seen = [], "", False
    for raw in content.decode("utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            if section == "Install":
                if seen:
                    raise InventoryError("duplicate Install section is unsupported")
                seen = True
        elif section == "Install":
            key, separator, value = line.partition("=")
            if separator != "=" or key.strip() != "WantedBy":
                raise InventoryError("unsupported unit Install semantics")
            wanted.append(value.strip())
    expected = ([] if source.name in paired_services or is_unit_template(source.name) else
                ["timers.target" if source.suffix == ".timer" else "default.target"])
    if wanted != expected or not expected and seen:
        raise InventoryError("unit Install target differs from its persistent service/timer role")
    return expected[0] if expected else None


def _enablement(entry, wanted_by, prior):
    from .config_plan import path_state
    if wanted_by is None:
        return None
    installed = Path(entry["installed"])
    link = installed.parent / (wanted_by + ".wants") / installed.name
    if link.parent.resolve() != link.parent:
        raise InventoryError("enablement directory is redirected")
    before = path_state(link)
    node = before["node"]
    if node["kind"] != "absent":
        if (not entry["original"] or node["kind"] != "symlink"
                or before["resolved"] != str(installed)):
            raise InventoryError("unowned or misdirected native enablement link")
    elif entry["original"] and dict(prior["properties"]).get("UnitFileState") == "enabled":
        raise InventoryError("original persistent enablement link is missing")
    return {"path": str(link), "target": str(installed), "before": before,
            "create": not entry["original"], "wanted_by": wanted_by}

class InventoryError(ValueError):
    """Coverage or binding could not be proved; activation must not continue."""


class UnobservableLoadedJobs(InventoryError):
    """Every issue was a loaded Darwin job whose ownership could not be observed."""


class _UnobservableJob(str):
    """One such issue, distinct from arbitrary text in a native refusal."""


class SessionExiting(InventoryError):
    """The inventory refused only because stopped bots' sessions are still exiting (#2981).

    `bot stop` recorded each stop and removed the unit's file, and the unit reads
    inactive, but processes its session started (tmux, claude, MCP servers) are
    still in its cgroup: a bot unit runs KillMode=process, so systemd reads it
    stopped while that session exits. The refusal is temporary: the same read
    passes once they have gone. ``processes`` maps each unit to its count.
    """

    def __init__(self, message: str, processes: dict[str, int]):
        self.processes = dict(processes)
        super().__init__(message)


class _StillExiting(InventoryError):
    """One unit's refusal: its recorded stop's session is still exiting (#2981)."""

    def __init__(self, processes: int):
        self.processes = processes
        super().__init__(f"its bot's stop is recorded and its session is still exiting "
                         f"({processes} {'process' if processes == 1 else 'processes'} left in "
                         "its cgroup); this is temporary: retry once the session has exited")


class _ExitingIssue(str):
    """An issue that is only a recorded stop's session still exiting (#2981).

    It is a str, so an inventory's issues, payload and digest keep their shape;
    `require_complete` reads its type to raise `SessionExiting`.
    """

    def __new__(cls, text: str, *, unit: str = "", processes: int = 0):
        issue = super().__new__(cls, text)
        issue.unit, issue.processes = unit, processes
        return issue


class CatalogChanged(InventoryError):
    """The inventory refused, and the installed/loaded catalog changed while it read.

    The service manager's catalog read before the units differs from the one read after
    them: something was installed, loaded or unloaded meanwhile (for example the services
    and timers a Launch just started). Any other issue in the same read may only be the
    same movement seen unit by unit. The refusal stands; nothing read is trusted. Only a
    new, complete read, once the catalog holds still, can pass. A caller may read again
    (``read_settled``).
    """


class _ChangedIssue(str):
    """The catalog changing during the read, as an issue; read by `require_complete`."""


#: The longest ``read_settled`` reads again, and its waits between reads: 1, 2, 4, 8, then 15 s each.
SETTLE_S = 120
_SETTLE_FIRST_S, _SETTLE_MOST_S = 1.0, 15.0
#: The one clock and sleep that time every re-read: ``read_settled`` and ``read_observed`` look them up here
#: at each call, so a test's fake clock (``tests/settle_clock.py``) patches this pair and moves both.
clock, sleep = time.monotonic, time.sleep


def read_settled(read, *, settle_s: float = SETTLE_S, pace_from_start: bool = False):
    """``read()``, read again while it refuses only because the unit catalog moved under it.

    A refusal (``CommandFailure`` or ``InventoryError``) that is ``CatalogChanged``, or was raised
    from one at any depth (the operator gate wraps it once), proves nothing either way, so ``read``
    runs again, whole, after a growing wait, until ``settle_s`` seconds after the first read began
    (the reads count); the last refusal then stands. Only a later complete read passes. Every other
    refusal, and any error that is not a refusal, is final at once, and nothing is skipped or
    trusted from an earlier read.

    A deadline-bound forecast paces starts instead of adding a whole sleep
    after an expensive inventory. Other callers retain the full backoff.
    """
    # Here, not at the top: the retained update job loads this module with its own few modules only.
    from .command_result import CommandFailure

    started = clock()
    deadline = started + settle_s
    wait = _SETTLE_FIRST_S
    while True:
        try:
            return read()
        except (CommandFailure, InventoryError) as failure:
            now = clock()
            left = deadline - now
            if not _moved(failure) or left <= 0:
                raise
            if pace_from_start:
                delay = started + wait - now
                if delay >= left:
                    raise
                if delay > 0:
                    sleep(delay)
                started = clock()
                if started >= deadline:
                    raise
            else:
                sleep(min(wait, left))
        wait = min(wait * 2, _SETTLE_MOST_S)


#: Re-reads, after the first, of a read refused only because loaded jobs could not be observed.
UNOBSERVABLE_REREADS = 3
#: Seconds, counted from the first such refusal, within which each of those re-reads
#: starts; the waits before them add up to no more.
UNOBSERVABLE_REREAD_S = 5.0
#: The first wait before such a re-read; each wait after it is twice the one before,
#: and every wait is cut to the time left.
_UNOBSERVABLE_FIRST_WAIT_S = 1.0


def read_observed(read, *, settle_s: float = SETTLE_S):
    """``read_settled(read)``, also read again while it refuses only because loaded jobs could not be observed.

    A Mac raises that (``UnobservableLoadedJobs``) while Spotlight indexes: its short-lived helpers are listed,
    and gone or not to be asked a moment later. Each re-read is a whole new ``read_settled``: at most
    ``UNOBSERVABLE_REREADS`` of them, after waits of 1 s that double, each cut to what is left of
    ``UNOBSERVABLE_REREAD_S`` seconds counted from the first such refusal. Both kinds of re-read share
    ``settle_s`` seconds from the start: none starts once it is spent, so the answer comes within ``settle_s``
    plus one whole read. The last refusal then stands. Only a later complete read passes: no job is taken for
    ours or for harmless by its name.
    """
    from .command_result import CommandFailure

    deadline = clock() + settle_s
    window = None
    wait = _UNOBSERVABLE_FIRST_WAIT_S
    rereads = 0
    while True:
        try:
            return read_settled(read, settle_s=max(0.0, deadline - clock()))
        except (CommandFailure, InventoryError) as failure:
            if unobservable_jobs(failure) is None:
                raise
            now = clock()
            if window is None:
                window = now + UNOBSERVABLE_REREAD_S
            left = min(window, deadline) - now
            if rereads >= UNOBSERVABLE_REREADS or left <= 0:
                raise
        sleep(min(wait, left))
        wait *= 2
        rereads += 1


def unobservable_jobs(failure):
    """The ``UnobservableLoadedJobs`` that ``failure`` is, or was raised from; None for any other refusal."""
    return next((each for each in (failure, failure.__cause__) if isinstance(each, UnobservableLoadedJobs)), None)


def _moved(failure):
    """Whether ``failure`` is ``CatalogChanged`` or was raised from one, however deep."""
    seen = set()
    while failure is not None and id(failure) not in seen:
        if isinstance(failure, CatalogChanged):
            return True
        seen.add(id(failure))
        failure = failure.__cause__
    return False


def remaining_processes(adapter, installed_file: Path, target: str) -> int | None:
    """How many processes are still in a stopped unit's cgroup, or None (#2981).

    A bot unit runs KillMode=process, so systemd reads it inactive once its
    ExecStop returns, while the session it started is still exiting. None when
    the unit is not inactive or its state or cgroup cannot be read, and on
    Darwin, which has no cgroup.
    """
    try:
        result = adapter.call("svc_activation_cgroup_members", installed_file, target)
    except (OSError, subprocess.SubprocessError, InventoryError):
        return None
    count = (result.stdout or "").strip()
    if result.returncode or not re.fullmatch(r"0|[1-9][0-9]{0,6}", count):
        return None
    return int(count)


def private_socket_path(tmpdir: str, label: str) -> Path:
    return Path(tmpdir) / f"tmux-{os.getuid()}" / label


class Adapter:
    """One selected-native invocation owner, also usable by activation controls.

    ``call`` returns CompletedProcess so callers retain the adapter's 0/1/3
    ownership and caller-membership meanings. Inventory never sources lib-common
    or bot.conf; cold bot readiness calls source their existing helper owner.
    Every call explicitly overrides an inherited native adapter directory.
    """

    _FUNCTIONS = frozenset({
        "svc_inventory_catalog", "svc_inventory_properties", "svc_inventory_disabled", "svc_inventory_state", "svc_bot_unit_owned_by",
        "svc_inventory_failed", "svc_inventory_launchd_batch",
        "svc_activation_snapshot", "svc_activation_assert_external", "svc_activation_assert_external_each",
        "svc_activation_pause", "svc_activation_resume", "svc_activation_reload",
        "svc_activation_look_each", "svc_activation_pause_each", "svc_activation_resume_each",
        "svc_activation_clear_runtime_mask", "svc_activation_retire",
        "svc_activation_start", "svc_activation_quiet", "svc_activation_cgroup_members",
        "svc_activation_bot_fence",
        "svc_activation_bot_ready", "svc_activation_handoff", "svc_bot_native_session",
        "svc_activation_stop_private_server",
        "svc_bot_enroll_exact", "svc_bot_disenroll_exact", "svc_bot_session_observe", "svc_bot_first_use",
        "svc_bot_control_exact", "svc_stop_look",
        "svc_host_job_run_exact", "svc_job_witness", "svc_job_stop_exact", "svc_job_reload",
        "svc_update_job_enroll_exact", "svc_update_job_run_exact", "svc_update_job_exec",
        "svc_restart_notice_enable_exact", "svc_restart_notice_remove_exact",
        "svc_bot_start_loop", "svc_bot_fresh_handoff",
    })

    def __init__(self, package: PackageResources | None = None, *, runner=None,
                 _selected_gui_uid: int | None = None, batch_launchd: bool = False, remaining=None):
        self.package = package if package is not None else get_resources()
        self._runner = runner if runner is not None else self._run
        if _selected_gui_uid is not None and _selected_gui_uid != os.getuid():
            raise InventoryError("selected GUI domain belongs to another user")
        self._selected_gui_uid = _selected_gui_uid
        self.batch_launchd = batch_launchd
        self.remaining = remaining

    def in_selected_gui(self, target: str):
        """Run the same native owner in this UID's reviewed GUI bootstrap."""
        if (not isinstance(target, str)
                or not re.fullmatch(rf"gui/{os.getuid()}/[A-Za-z0-9_.-]+", target)):
            raise InventoryError("selected GUI target is not owned by this user")
        return Adapter(self.package, runner=self._runner, _selected_gui_uid=os.getuid(), remaining=self.remaining)

    def runner(self, command, *, timeout, **kwargs):
        """Keep the inspection bound even for callers using the runner directly."""
        if self.remaining is not None:
            timeout = min(timeout, self.remaining())
        return self._runner(command, timeout=timeout, **kwargs)

    @staticmethod
    def _run(command, *, timeout, env, capture_output, text):
        # A timed-out Bash must not leave its readiness poll/native child behind.
        # This never signals supervisor-owned services that the manager started.
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=text, env=env, start_new_session=True) as process:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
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

    def plain_session(self, bot_dir: Path, label: str, tmpdir: str) -> str | None:
        """Observe an exact unbridged session. Missing sockets need the full observer."""
        process = self.session_process(bot_dir, label, tmpdir)
        # Stale sockets and failed or ambiguous reads need independent quiet proof.
        return None if process is None else "ready" if process else "unknown"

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
        tmux = os.environ.get("TMUX_BIN")
        if not tmux and self._selected_gui_uid is not None:
            # launchctl masks child lookup failures. Match lib-common.sh's
            # fallback order before wrapping a minimal SSH environment.
            tmux = shutil.which("tmux") or shutil.which(
                "tmux", path="/usr/bin:/usr/local/bin:/opt/homebrew/bin")
            if not tmux:
                return None
        # The colon makes the session selector exact across all its windows.
        argv = [tmux or "tmux", "-L", label,
                "list-panes", "-s", "-t", f"={bot_dir.name}:", "-F", "#{pane_dead}:#{pane_pid}"]
        try:
            result = self._invoke(argv, 30, tmux_tmpdir=tmpdir)
        except FileNotFoundError:
            return None
        found = re.fullmatch(r"0:([1-9][0-9]*)\n?", result.stdout)
        return int(found[1]) if found and not result.returncode else 0

    def _invoke(self, argv, timeout, *, tmux_tmpdir=None):
        # Inherited shell functions must not replace uname or the manager.
        env = {key: value for key, value in os.environ.items()
               if key not in ("BASH_ENV", "ENV") and not key.startswith("BASH_FUNC_")}
        env["LC_ALL"] = "C"
        # The installed CLI's sys.executable is its release-owned interpreter.
        # Native stdlib readers must not select an unrelated python3 from PATH.
        # Preserve the exact venv spelling; an invalid binding must fail closed.
        env["CLAUDLOBBY_NATIVE_PYTHON"] = sys.executable
        if tmux_tmpdir is not None:
            env["TMUX_TMPDIR"] = tmux_tmpdir
        if self._selected_gui_uid is not None:
            argv = ["/bin/launchctl", "asuser", str(self._selected_gui_uid), *argv]
        return self.runner(argv,
                           capture_output=True, text=True, timeout=timeout, env=env)

    def read(self, function, *args) -> str:
        result = self.call(function, *args)
        if result.returncode:
            raise InventoryError(f"{function} failed ({result.returncode}): {result.stderr.strip()}")
        return result.stdout

    def one_pass(self, catalog: str) -> OnePassAdapter:
        """This adapter for one whole read that has just read ``catalog`` (the operator gate's)."""
        return OnePassAdapter(self, catalog)


# svc_inventory_launchd_batch accepts at most 96 labels per invocation.
_LAUNCHD_BATCH_SIZE = 96
_LAUNCHD_WORKERS = 8


class OnePassAdapter:
    """The same native answers as ``adapter``, in a few processes, for one whole read.

    The operator gate reads every unit fresh on each call; this only changes how many
    processes one such read starts, never what it asks or concludes:

    - ``catalog``, which the reader has just read, answers the next catalog read once:
      the inventory opens on it, and its closing catalog read is still fresh.
    - ``prefetch_properties`` asks one ``svc_inventory_properties`` about many units.
      Each block whose ``Id`` is its unit answers that unit's next property read, once;
      any other unit, or a batch that fails or does not answer one block per unit, is
      read alone, as before.
    - With ``batch_launchd`` (on a Mac: the operator gate, an update's own read and its forecast),
      ``prefetch_launchd`` supplies each macOS print status and both streams once, under the
      same deadline as individual reads, and ``_launchd_callers`` asks the ancestry questions
      over one fresh job list. Movement of any job then refuses the read (``CatalogChanged``).
    - ``svc_bot_unit_owned_by`` runs the selected release's own ``bot-unit-owner.py`` in
      this process: the same reader the shell function runs in a child, on the same
      paths, with the same 0/1/2/3 statuses.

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
        self._owner = None

    def __getattr__(self, name):
        return getattr(self._adapter, name)

    def read(self, function, *args) -> str:
        if function == "svc_inventory_catalog" and not args and self._catalog is not None:
            catalog, self._catalog = self._catalog, None
            if self._adapter.batch_launchd:
                manager, domain, _, _, _ = _catalog(catalog, launchd_jobs=self._opening_jobs)
                if manager == "Darwin":
                    self._launchd_domain = domain
            return catalog
        if function == "svc_inventory_properties" and len(args) == 1 and args[0] in self._properties:
            return self._properties.pop(args[0])
        return self._adapter.read(function, *args)

    def call(self, function, *args, **kwargs):
        if function == "svc_activation_assert_external_each" and self._launchd_domain:
            return self._launchd_callers(*args, **kwargs)
        if function == "svc_inventory_properties" and len(args) == 1 and args[0] in self._launchd:
            return self._launchd.pop(args[0])
        if function == "svc_bot_unit_owned_by" and not kwargs and len(args) == 2 and all(str(arg) for arg in args):
            main = self._owner_reader()
            if main is not None:
                unit, directory = (str(arg) for arg in args)
                status = main(unit, directory)
                if status in (0, 1, 2):
                    return subprocess.CompletedProcess((function, unit, directory), status, "", "")
                return subprocess.CompletedProcess(
                    (function, unit, directory), 3, "",
                    f"unit ownership unknown; preserving {unit} (reader unavailable or unsupported unit)\n")
        return self._adapter.call(function, *args, **kwargs)

    def _owner_reader(self):
        """The selected release's ``bot-unit-owner.py`` ``main``, or None to ask the shell function."""
        if self._owner is None:
            self._owner = False
            native = self.package.native
            reader = native / "bot-unit-owner.py"
            if native.is_absolute() and (native / "supervisor.sh").is_file():
                try:
                    # Compiled from its bytes, as `python3 bot-unit-owner.py` runs it: no
                    # import, so no bytecode is written beside the release's script.
                    namespace = {"__name__": "_claudlobby_bot_unit_owner", "__file__": str(reader)}
                    exec(compile(reader.read_bytes(), str(reader), "exec"), namespace)
                    self._owner = namespace["main"]
                except Exception:
                    self._owner = False
        return self._owner or None

    def _launchd_callers(self, caller, *pairs, timeout=30):
        """One fresh native list for all predicates, independent of the property scan."""
        catalog = self._adapter.read("svc_inventory_catalog")
        jobs = {}
        manager, domain, _, _, _ = _catalog(catalog, launchd_jobs=jobs)
        if manager != "Darwin" or domain != self._launchd_domain or not pairs or len(pairs) % 2:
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
        args = [sys.executable, str(self.package.native / "supervisor-caller.py"), "each", caller]
        for file, target in zip(pairs[::2], pairs[1::2]):
            selected, _, label = target.rpartition("/")
            if (selected != domain or not re.fullmatch(r"[A-Za-z0-9_.-]+", label)
                    or not str(file).startswith("/") or str(file).rsplit("/", 1)[1] != label + ".plist"):
                raise InventoryError("unproved launchd caller binding")
            if jobs.get(label) != self._opening_jobs.get(label):
                raise CatalogChanged(f"declared launchd caller PID or status changed: {label}")
            pid = jobs[label][0] if label in jobs else "-"
            args.extend(("launchd", pid + ": " + pids))
        result = self._adapter._invoke(args, timeout)
        # Match svc_activation_assert_external_each. Never retry an incomplete
        # kernel answer against a different set of native jobs.
        count = len(pairs) // 2
        if result.returncode == 1:
            return subprocess.CompletedProcess(args, 0, "1\n" * count, "")
        if result.returncode or not re.fullmatch(r"[013]\n" * count, result.stdout or ""):
            raise InventoryError("incomplete launchd caller evidence")
        return result

    def prefetch_launchd(self, domain, loaded, expected):
        """Read every listed job once, including same-user jobs visible from Aqua."""
        if not self._adapter.batch_launchd or not loaded:
            return
        from concurrent.futures import ThreadPoolExecutor

        def query(selected, group):
            response = self._adapter.call("svc_inventory_launchd_batch", selected, *group)
            fields, errors = response.stdout.split("\0"), response.stderr.split("\0")
            if (response.returncode or len(fields) != 2 * len(group) + 1 or fields[-1]
                    or len(errors) != len(group) + 1 or errors[-1]
                    or any(not re.fullmatch(r"[0-9]{1,3}", code) for code in fields[1::2])):
                raise InventoryError("incomplete launchd property batch")
            return {selected + "/" + name: subprocess.CompletedProcess(name, int(code), output, error)
                    for name, output, code, error in zip(group, fields[::2], fields[1::2], errors)}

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
            result = self._adapter.call("svc_inventory_properties", *names)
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


@dataclass(frozen=True)
class UnitDeclaration:
    """One reviewed generated unit, including inactive/uninstalled declarations.

    ``environment`` is the exact expected identity subset (native_environment),
    as immutable key/value pairs. A timer names its service in ``service`` and
    inherits that service's binding. Scope is host, fleet or bot; fleet/bot IDs
    are declared metadata, never inferred from a unit's spelling.
    """

    source: Path
    scope: str
    working_directory: Path
    release_id: str
    environment: tuple[tuple[str, str], ...]
    fleet: str | None = None
    bot: str | None = None
    service: str | None = None


@dataclass(frozen=True)
class FileSnapshot:
    path: str
    resolved: str
    mode: int
    link: str | None
    content: bytes
    sha256: str

    @classmethod
    def read(cls, path: Path, *, max_bytes: int | None = None):
        node = path.lstat()
        if not (stat.S_ISLNK(node.st_mode) or stat.S_ISREG(node.st_mode)):
            raise InventoryError(f"special installed/generated unit: {path}")
        resolved = path.resolve(strict=True)
        masked = (stat.S_ISLNK(node.st_mode) and resolved == Path("/dev/null")
                  and path.suffix in _SUFFIXES[:4])
        if not masked and not stat.S_ISREG(resolved.stat().st_mode):
            raise InventoryError(f"unit does not resolve to a regular file: {path}")
        if masked:
            content = b""
        elif max_bytes is None:
            content = path.read_bytes()
        else:
            linked = stat.S_ISLNK(node.st_mode)
            info, content = read_bounded_regular(resolved if linked else path, max_bytes)
            if not linked and not os.path.samestat(node, info):
                raise InventoryError(f"unit changed before the bounded read: {path}")
        return cls(str(path), str(resolved), stat.S_IMODE(node.st_mode),
                   os.readlink(path) if path.is_symlink() else None,
                   content, hashlib.sha256(content).hexdigest())


def read_bounded_regular(path: Path, max_bytes: int) -> tuple[os.stat_result, bytes]:
    """Read a small configuration file without following its final link."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            raise InventoryError(f"observation requires a small regular file: {path}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            content = stream.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise InventoryError(f"observation file exceeded its read limit: {path}")
    finally:
        os.close(fd)
    return info, content


@dataclass(frozen=True)
class AbsentSource:
    """A published unit file that is gone from its place: the hash and mode that its publication
    recorded and, where a render writes it again, the bytes that it gets."""
    sha256: str
    mode: int
    content: bytes | None = None

    def stand_in(self, source: Path, installed) -> FileSnapshot | None:
        """What answers for the file while it is gone: the service manager's own copy, which has to be the
        published one. A unit without a copy there is answered for by the render. None when that has none."""
        if os.path.lexists(source):
            raise InventoryError("its published file was missing and is there again: run the command again")
        copies = [saved for saved in installed if saved.link != "/dev/null"]  # a mask is no copy
        content = next((saved.content for saved in copies if saved.sha256 == self.sha256), None) if copies else self.content
        if copies and content is None:
            raise InventoryError(f"its published file is missing, and the copy at {copies[0].path} is another version: "
                                 f"bring {source} back from a backup")
        if content is None:
            return None
        return FileSnapshot(str(source), str(source.resolve()), self.mode, None, content,
                            hashlib.sha256(content).hexdigest())


@dataclass(frozen=True)
class EnrolledUnit:
    declaration: UnitDeclaration
    target: str
    generated: FileSnapshot
    installed: tuple[FileSnapshot, ...]
    properties: tuple[tuple[str, str], ...]


def _json_value(value):
    if isinstance(value, bytes):
        return {"base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


@dataclass(frozen=True)
class EnrollmentInventory:
    data_root: Path
    manager: str
    catalog: str
    units: tuple[EnrolledUnit, ...]
    observed_files: tuple[FileSnapshot, ...]
    foreign: tuple[str, ...]
    issues: tuple[str, ...]
    bootstrap_empty: bool = False
    legacy_source: bool = False

    def payload(self) -> dict:
        return _json_value(asdict(self))

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.payload(), sort_keys=True,
                             separators=(",", ":")).encode()).hexdigest()

    def require_complete(self):
        if self.issues or (not self.units and not self.bootstrap_empty):
            message = "incomplete enrollment inventory: " + "; ".join(self.issues)
            if self.issues and all(isinstance(issue, _UnobservableJob) for issue in self.issues):
                raise UnobservableLoadedJobs(message)
            if self.issues and all(isinstance(issue, _ExitingIssue) for issue in self.issues):
                # Only stopped sessions still exiting: the same read passes once they have gone (#2981).
                raise SessionExiting(message, {issue.unit: issue.processes for issue in self.issues})
            if any(isinstance(issue, _ChangedIssue) for issue in self.issues):
                # The catalog moved under the read, so nothing it saw is settled: a new read
                # may pass once it holds still, and must then be complete.
                raise CatalogChanged(message)
            raise InventoryError(message)
        if self.bootstrap_empty:
            if self.units or self.bootstrap_empty is not True:
                raise InventoryError("bootstrap inventory must have no original declarations")
            manager, _, _, _, _ = _catalog(self.catalog)
            if manager != self.manager or set(self.foreign) != {row.path for row in self.observed_files}:
                raise InventoryError("bootstrap inventory lacks complete foreign-file coverage")
        return self

    def candidate_only(self, recovery: EnrollmentInventory) -> tuple[EnrolledUnit, ...]:
        """Return exact owned candidates only; never unlink anything here."""
        self.require_complete()
        recovery.require_complete()
        if (self.data_root, self.manager) != (recovery.data_root, recovery.manager):
            raise InventoryError("candidate/recovery enrollment scopes differ")
        targets = {unit.target for unit in recovery.units}
        return tuple(unit for unit in self.units if unit.target not in targets and unit.installed)

    def check_files(self, *, only_names: frozenset[str] | None = None,
                    max_unit_bytes: int | None = None, absent=()) -> None:
        """Recheck immediately before parking; file bytes alone are not liveness."""
        _, _, directories, _, _ = _catalog(self.catalog)
        present = {str(path) for directory in directories for path in _directory_files(directory)
                   if path.name.endswith(_SUFFIXES) and (only_names is None or path.name in only_names)}
        if present != {saved.path for saved in self.observed_files}:
            raise InventoryError("installed search-path contents changed")
        for saved in self.observed_files:
            if FileSnapshot.read(Path(saved.path), max_bytes=max_unit_bytes) != saved:
                raise InventoryError(f"enrollment file changed: {saved.path}")
        for unit in self.units:
            for saved in (unit.generated, *unit.installed):
                if saved.path in absent:
                    if os.path.lexists(saved.path):
                        raise InventoryError(f"enrollment file changed: {saved.path}")
                elif FileSnapshot.read(Path(saved.path), max_bytes=max_unit_bytes) != saved:
                    raise InventoryError(f"enrollment file changed: {saved.path}")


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

# systemd template (prefix@.suffix): installable, never itself a loaded unit.
_TEMPLATE = re.compile(r"(?:[A-Za-z0-9_.:-]|\\x[0-9a-fA-F]{2})+@\.(?:service|timer|socket|path)")
# One instance of such a template, such as ``prefix@instance.service``; the
# instance is empty only in the template itself.
_INSTANCE = re.compile(r"((?:[A-Za-z0-9_.:-]|\\x[0-9a-fA-F]{2})+)@(?:[A-Za-z0-9_.:-]|\\x[0-9a-fA-F]{2})+"
                       r"\.(service|timer|socket|path)")


def is_unit_template(name: str) -> bool:
    """A systemd template unit name (``prefix@.service``), which no manager runs.

    A declared template is published and parked like any generated unit, but it
    has no native state: it is never snapshotted, paused, enabled or started.
    systemd starts its instances, here only through OnFailure= (#2522).
    """
    return bool(_TEMPLATE.fullmatch(name))


def template_of_instance(name: str) -> str | None:
    """The template an instance name belongs to (``a@b.service`` -> ``a@.service``)."""
    match = _INSTANCE.fullmatch(name)
    return f"{match.group(1)}@.{match.group(2)}" if match else None


def _directory_files(directory):
    try:
        return tuple(directory.iterdir())
    except FileNotFoundError:
        return ()  # An absent native search directory is observable; unreadable is not.


def _require_no_selection(data_root):
    from .activation_state import ActivationError, read_selection
    try:
        if read_selection(data_root) is not None:
            raise InventoryError("bootstrap requires no prior release selection")
    except (ActivationError, OSError) as exc:
        raise InventoryError(f"bootstrap selection cannot be proved absent: {exc}") from exc


def _launchd_header(line: str) -> bool:
    return line.split("\t") == ["PID", "Status", "Label"] or line.split() == ["PID", "Status", "Label"]


def _launchd_row(line: str) -> list[str]:
    """One launchctl list row: [PID or "-", last exit status, label]."""
    row = line.split()
    if len(row) != 3 or not re.fullmatch(r"-|[0-9]+", row[0]) or not re.fullmatch(r"-?[0-9]+", row[1]):
        raise InventoryError("unknown launchctl list row")
    return row


def launchd_list_rows(text: str) -> list[list[str]]:
    """Every row of a launchctl list output after its header, in the catalog's grammar."""
    lines = text.splitlines()
    # A later header could hide earlier failed jobs and close their incidents.
    if not lines or not _launchd_header(lines[0]):
        raise InventoryError("launchctl list printed no header at the start")
    return [_launchd_row(row) for row in lines[1:]]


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


def _consumer_rows(text):
    """A Linux catalog's rows as ``_catalog`` reads them, as (key, value) pairs in order: without
    the units ``_linux_consumer`` leaves out."""
    rows = [tuple(line.split("\t", 1)) for line in text.splitlines()]
    return [row for row in rows if row[0] not in _LISTED or _linux_consumer(row[-1])]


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


def _catalog_change(old, new):
    """What differs between two reads of a Linux catalog (``_consumer_rows``), for a refusal: the
    unit names that appeared and went, by kind, at most ``_CHANGE_NAMES`` each and the rest counted,
    or that its search paths changed. Unit names only, never a path."""
    parts = []
    for word, rows in (("appeared", set(new) - set(old)), ("went", set(old) - set(new))):
        for kind in _LISTED:
            names = [row[-1] for row in rows if row[0] == kind]
            if names:
                parts.append(f"{word} {kind} " + _some_names(names, _SYSTEMD_NAME))
    if [row for row in old if row[0] not in _LISTED] != [row for row in new if row[0] not in _LISTED]:
        parts.append("search paths changed")
    return "; ".join(parts) or "the same units, listed in another order"


def _key_values(lines) -> dict[str, str]:
    """One unit's `systemctl show` lines as a dict; a repeated or bare key refuses."""
    result = {}
    for line in lines:
        key, separator, value = line.partition("=")
        if not separator or key in result:
            raise InventoryError("ambiguous native unit properties")
        result[key] = value
    return result


def _show_blocks(text):
    for block in text.split("\n\n"):
        if block.strip():
            yield block, _key_values(block.splitlines())


def exact_systemd_blocks(text: str, names: tuple[str, ...]) -> dict[str, str]:
    """Retain raw property blocks only for a complete, ordered set of exact units."""
    blocks = list(_show_blocks(text))
    if tuple(values.get("Id") for _, values in blocks) != names or len(set(names)) != len(names):
        raise InventoryError("incomplete native properties batch")
    return {values["Id"]: raw for raw, values in blocks}


def systemd_show_blocks(text: str) -> list[dict[str, str]]:
    """`systemctl show` of several units: one dict per blank-line-separated block."""
    return [values for _, values in _show_blocks(text)]


#: The properties ``svc_inventory_properties`` shows of every unit, and those it shows of a service.
_SHOWN_PROPERTIES = frozenset({"Id", "LoadState", "ActiveState", "UnitFileState", "FragmentPath",
                               "DropInPaths", "NeedDaemonReload", "Triggers", "TriggeredBy"})
_SHOWN_SERVICE_PROPERTIES = frozenset({"WorkingDirectory", "Environment", "ExecStart"})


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


def _environment(text):
    result = {}
    for item in shlex.split(text):
        key, separator, value = item.partition("=")
        if not separator or key in result:
            raise InventoryError("ambiguous native environment")
        result[key] = value
    return result


def _native_working_directory(value: str, *, systemd=False) -> Path | None:
    """Read native cwd metadata without resolving a relative name in this process.

    systemctl serializes its ignore-missing flag as `!` before an absolute
    directory. Keep raw properties intact; normalize only the path comparison.
    """
    if not value:
        return None
    if systemd and value.startswith("!/"):
        value = value[1:]
    path = Path(value)
    if not path.is_absolute():
        raise InventoryError("native working directory is relative or unsupported")
    return path.resolve()


def runtime_mask(path: str | Path, name: str) -> bool:
    """This user's exact `mask --runtime` link for NAME, to /dev/null.

    systemd reports such a mask's own link as FragmentPath. The same rule as
    the native reader: exact runtime path, link and directory owned by the
    caller, link target /dev/null. Never an arbitrary foreign link.
    """
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "systemd/user"
    node = Path(path)
    try:
        owners = {node.lstat().st_uid, node.parent.lstat().st_uid}
        target = os.readlink(node)
    except OSError:
        return False
    return runtime.is_absolute() and node == runtime / name and owners == {os.getuid()} and target == "/dev/null"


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


def _darwin_foreign_print(text: str, target: str, anchors: set[str], owners: set[Path],
                          kinds: dict[str, str] | None = None) -> dict[str, str]:
    """Accept only sufficient foreign identity when a desktop job has extra grammar.

    The strict managed parser remains authoritative for every declared unit.
    A foreign print must prove its exact domain and expose no root/release
    anchor anywhere in its native text; ambiguity about an anchor refuses.
    """
    lines = text.splitlines()
    if not lines or lines[0] != target + " = {" or lines[-1] != "}":
        raise InventoryError("foreign launchd print identity is incomplete")
    fields = {}
    for line in lines[1:-1]:
        match = re.fullmatch(r"\t([^\t=]+) = (.*)", line)
        if match and match[1] in {"domain", "path", "type", "state", "program", "working directory",
                                   "program identifier", "managed_by"}:
            if match[1] in fields:
                raise InventoryError("ambiguous foreign launchd identity")
            fields[match[1]] = match[2]
    native_domain = target.rsplit("/", 1)[0]
    execution = ({"program identifier", "managed_by"}
                 if fields.get("type") == "Submitted" and "program" not in fields else {"program"})
    if (not {"domain", "path", "type", "state", *execution} <= fields.keys()
            or any(not fields[key] or any(ord(char) < 32 for char in fields[key]) for key in execution)
            or not re.fullmatch(re.escape(native_domain) + r"(?: \[[0-9]+\])?", fields["domain"])):
        raise InventoryError("foreign launchd print domain or execution identity is incomplete")
    found = [anchor for anchor in anchors if anchor and anchor in text]
    if found:
        raise InventoryError(_foreign_anchor_refusal(lines, target, found, kinds or {}))
    directory = fields.get("working directory", "")
    if directory:
        path = Path(directory)
        if not path.is_absolute() or path.resolve() in owners or any(path.resolve().is_relative_to(owner) for owner in owners):
            raise InventoryError("foreign launchd working directory ownership is unknown")
    return {"Id": target.rsplit("/", 1)[1] + ".plist", "LoadState": "loaded",
            "ActiveState": "unknown", "ObservedDomain": target.rsplit("/", 1)[0]}


# The print fields a foreign-job refusal may name. Any other is "another field",
# so no text of the print itself reaches the refusal (#2945).
_PRINT_FIELDS = frozenset({"inherited environment", "default environment", "environment", "program",
                           "arguments", "working directory", "path", "stdout path", "stderr path"})
_ENVIRONMENT_FIELDS = frozenset({"inherited environment", "default environment", "environment"})


def _foreign_anchor_refusal(lines: list[str], target: str, found: list[str], kinds: dict[str, str]) -> str:
    """Why a foreign job whose print mentions an anchor refuses, and what to do (#2945).

    It names the job's label, the most specific anchor found, the fields it was
    found in (from a fixed list) and a next step. Nothing else of the print: its
    environment blocks hold values. A mention in an environment block alone means
    the job inherited a bot's environment, as an app opened from a bot's shell does.
    """
    # The longest anchor is the most specific. Among anchors of one length the
    # first by its text, so the anchor named never follows the order a set gave (#2954).
    anchor = min(found, key=lambda item: (-len(item), item))
    fields, other, block = set(), False, None
    for line in lines[1:-1]:
        if line == "\t}":
            block = None
            continue
        match = re.fullmatch(r"\t([^\t=]+) = (.*)", line)
        field = block or (match[1] if match else None)
        if match and block is None and match[2] == "{":
            block = match[1]
        if any(item in line for item in found):
            if field in _PRINT_FIELDS:
                fields.add(field)
            else:
                other = True
    # A field off the list is "another field", named after the listed ones, and the
    # sentence never reads "in its another field" (#2954).
    named = " and ".join(sorted(fields))
    where = (f"in its {named} and in another field" if named and other
             else f"in its {named}" if named else "in another field")
    if fields and not other and fields <= _ENVIRONMENT_FIELDS:
        step = ("it most likely inherited a bot's environment (an app opened from a bot's shell): "
                "quit it, then start it again from a shell that did not come from a bot pane")
    else:
        step = (f"if it is a leftover of this installation, unload it (launchctl bootout {target}); "
                "otherwise start it from outside this installation")
    return (f"foreign launchd print mentions a reviewed root or release: job {target.rsplit('/', 1)[1]} "
            f"names {kinds.get(anchor, 'a reviewed anchor')} {where}; {step}")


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


def validate_darwin_unit(adapter, target: str, *, source: bytes, installed_path: str,
                        working_directory: str, environment: dict, original: dict,
                        require_original_load: bool = False, restore_pending: bool = False) -> dict:
    """Recheck frozen binding/overrides during parking and exact restoration.

    The source may be parked, so read native state through the shared adapter;
    never infer that a failed print means unloaded. This performs no mutation.
    """
    state = adapter.read("svc_inventory_state", installed_path, target).split()
    if len(state) != 3 or state[0] != "unchanged" or state[1] not in ("loaded", "unloaded") or state[2] not in ("active", "inactive"):
        raise InventoryError("unknown launchd activation state")
    disabled = _darwin_disabled(adapter.read("svc_inventory_disabled", target.rsplit("/", 1)[0]))
    props = _darwin_print(adapter.read("svc_inventory_properties", target), target) if state[1] == "loaded" else {}
    props = _darwin_binding(target.rsplit("/", 1)[1] + ".plist", source, installed_path,
                            working_directory, environment, props, state[1] == "loaded", disabled)
    pending_binding = restore_pending and props["ActiveState"] == "activating" and state[2] == "inactive"
    if ((props["ActiveState"] != state[2] and not pending_binding)
            or any(props[key] != original.get(key) for key in ("DisabledOverride", "EnabledState"))
            or (require_original_load and props["LoadState"] != original.get("LoadState"))):
        raise InventoryError("launchd disabling, binding or load state changed")
    return props


def _launchd_missing(observed):
    return observed.returncode == 113 and "Could not find service" in observed.stderr


def _user_job(domain, name, expected, observed):
    return domain.startswith("gui/") and name not in expected and _launchd_missing(observed)


def _launchd_jobs(adapter, domain, loaded, expected):
    """Consume one window before asking for more potentially verbose native output."""
    names = sorted(loaded)
    prefetch = getattr(adapter, "prefetch_launchd", None)
    if prefetch is None:
        yield from names
        return
    window = _LAUNCHD_WORKERS * _LAUNCHD_BATCH_SIZE
    for start in range(0, len(names), window):
        group = names[start:start + window]
        prefetch(domain, group, expected)
        yield from group


def collect_enrollment(data_root: Path, declarations: tuple[UnitDeclaration, ...], *,
                       package: PackageResources | None = None, runner=None,
                       bootstrap_empty: bool = False, legacy_source: bool = False,
                       adapter=None, only_names: frozenset[str] | None = None,
                       historical_release=None, historical_parked=None,
                       stop_recorded=None, max_unit_bytes: int | None = None,
                       absent: dict[str, AbsentSource] | None = None) -> EnrollmentInventory:
    """Observe every installed/loaded candidate, preserving incomplete evidence.

    This accepts the current manifest, including intentionally uninstalled units;
    a missing generated source is torn evidence. Calling this twice around
    the native reads detects ordinary source/list drift, not an atomic OS snapshot.
    Activation still must recheck under its host lock and prove quiescence.

    ``absent`` names, by path, the generated sources that `config apply` found missing and puts
    back: each has to be gone still, and its stand-in answers for it. A unit with no copy left
    anywhere is not in the answer; when the service manager still has it, the read refuses.

    ``bootstrap_empty`` is a distinct no-prior-enrollment proof: declarations
    must be empty and the release selector absent. The same full catalog and
    installed-file checks must classify every observation before it is complete.
    Candidate declarations never stand in for a previous installed release.
    ``only_names`` is for exact selected bot/fleet reads, not activation: it
    still proves each named unit's source, installed shadows, effective native
    binding and stability without unrelated host timer activity vetoing it.
    Observational readers can set ``max_unit_bytes`` to refuse large files.

    ``stop_recorded`` answers, from a bot's working directory, whether its stop
    is recorded; the lifecycle doors pass it (#2981). With it, a listed bot unit
    with no file, whose quiet proof fails and whose cgroup still holds processes
    after a recorded stop, is a temporary issue, not a consumer without its
    bytes. Without it that unit keeps the old refusal: this module reads no stop
    record itself, because the updater imports a retained copy of it that holds
    only what ``git_update._JOB_SUPPORT`` names.
    """
    data_root = data_root.resolve(strict=True)
    historical_identity = None
    historical_parked = historical_parked or {}
    if not isinstance(historical_parked, dict) or historical_parked and historical_release is None:
        raise InventoryError("parked native evidence requires a verified sealed baseline")
    parked_by_name = {}
    for path, retained in historical_parked.items():
        name = Path(path).name
        if name in parked_by_name or retained["snapshot"]["path"] != path or retained["target"] != name:
            raise InventoryError("parked native evidence has ambiguous paths or targets")
        parked_by_name[name] = retained
    if historical_release is not None:
        from .releases import release_path
        if (bootstrap_empty or legacy_source
                or historical_release.directory != release_path(data_root, historical_release.release_id)):
            raise InventoryError("historical inventory requires this root's exact sealed evidence")
        historical_identity = {
            'CLAUDLOBBY_ROOT': str(data_root), 'CLAUDLOBBY_RELEASE_ID': historical_release.release_id,
            'CLAUDLOBBY_NATIVE_DIR': str(historical_release.native_path),
            'CLAUDLOBBY_CLI': str(historical_release.cli_path),
            'CLAUDLOBBY_ARTIFACT_ID': historical_release.inputs.artifact_id}
    if (type(bootstrap_empty) is not bool or type(legacy_source) is not bool
            or bootstrap_empty and (declarations or legacy_source)):
        raise InventoryError("bootstrap inventory must have no original declarations")
    if only_names is not None and (bootstrap_empty or not only_names
                                  or not all(isinstance(name, str) and _NAME.fullmatch(name)
                                             for name in only_names)):
        raise InventoryError("exact inventory requires named declarations")
    if not declarations and not bootstrap_empty:
        raise InventoryError("empty generated manifest is not deletion authority")
    if bootstrap_empty:
        _require_no_selection(data_root)
        if (data_root / "state/config.json").exists() or (data_root / "state/config.json").is_symlink():
            raise InventoryError("bootstrap requires no committed configuration")
    adapter = adapter if adapter is not None else Adapter(package, runner=runner)
    remaining = getattr(adapter, "remaining", None)
    installation = getattr(getattr(adapter, "package", package), "installation", None)
    if installation is not None and (installation.data_root != data_root or legacy_source):
        raise InventoryError("Git inventory requires its recorded data root and current declarations")
    expected = {}
    for declaration in declarations:
        name = declaration.source.name
        env = dict(declaration.environment)
        if historical_identity is not None:
            invalid_identity = (declaration.release_id != historical_release.release_id
                or any(env.get(key) != value for key, value in historical_identity.items())
                or not env.get('CLAUDLOBBY_LIBRARY_DIR')
                or not Path(env['CLAUDLOBBY_LIBRARY_DIR']).is_relative_to(historical_release.directory))
        elif installation is not None:
            identity = {
                "CLAUDLOBBY_ROOT": str(data_root),
                "CLAUDLOBBY_INSTALLATION": str(installation.directory),
                "CLAUDLOBBY_NATIVE_DIR": str(installation.native),
                "CLAUDLOBBY_LIBRARY_DIR": str(installation.source / "library"),
                "CLAUDLOBBY_CLI": str(installation.cli),
            }
            invalid_identity = (declaration.release_id != ""
                                or any(env.get(key) != value for key, value in identity.items())
                                or bool(env.get("CLAUDLOBBY_ARTIFACT_ID") or env.get("CLAUDLOBBY_RELEASE_ID")))
        elif legacy_source:
            invalid_identity = declaration.release_id != ""
        else:
            invalid_identity = not declaration.release_id or not all(env.get(key) for key in (
                "CLAUDLOBBY_NATIVE_DIR", "CLAUDLOBBY_LIBRARY_DIR", "CLAUDLOBBY_CLI", "CLAUDLOBBY_ARTIFACT_ID"))
        if (name in expected or not _NAME.fullmatch(name) or not name.endswith(_SUFFIXES)
                or not declaration.source.is_absolute() or not declaration.working_directory.is_absolute()
                or declaration.scope not in ("host", "fleet", "bot")
                or invalid_identity
                or (declaration.scope in ("fleet", "bot") and not declaration.fleet)
                or (declaration.scope == "bot" and not declaration.bot)
                or len(env) != len(declaration.environment)
                or env.get("CLAUDLOBBY_ROOT") != str(data_root)
                or not legacy_source and declaration.scope in ("fleet", "bot")
                and not env.get("FLEET_ROOT")):
            raise InventoryError(f"ambiguous or incomplete declaration: {name}")
        expected[name] = declaration
    for declaration in declarations:
        if declaration.source.suffix == ".timer":
            service = expected.get(declaration.service)
            if (service is None or service.source.suffix != ".service"
                    or (service.scope, service.fleet, service.bot, service.environment, service.release_id)
                    != (declaration.scope, declaration.fleet, declaration.bot, declaration.environment, declaration.release_id)):
                raise InventoryError("timer has no matching declared service binding")
    if only_names is not None:
        if not only_names <= expected.keys():
            raise InventoryError("exact inventory target is absent from generated manifest")
        expected = {name: declaration for name, declaration in expected.items()
                    if name in only_names}

    absent = absent or {}

    def owned(path, directory, saved=None):
        if saved is not None and (max_unit_bytes is not None or str(path) in absent):
            # Directory reads already have bounded bytes. Run the same native
            # parser on those bytes without reopening a path in a new process.
            from importlib import import_module

            try:
                reader = import_module("._runtime_scripts.bot-unit-owner", __package__)
            except ImportError as exc:
                raise InventoryError("native unit ownership reader unavailable") from exc
            return reader.owner_status(Path(saved.path), saved.content, str(directory)) == 0
        return adapter.call("svc_bot_unit_owned_by", path, directory).returncode == 0

    catalog = adapter.read("svc_inventory_catalog")
    forecast = only_names is None and getattr(adapter, "batch_launchd", False)
    opening_jobs = {} if forecast else None
    manager, domain, directories, names, loaded = _catalog(catalog, launchd_jobs=opening_jobs, declared=expected)
    if only_names is not None:
        names &= only_names
        loaded = {name: state for name, state in loaded.items() if name in only_names}
    issues, foreign, installed, units = [], [], {}, []
    for directory in dict.fromkeys(directories):
        try:
            paths = sorted(_directory_files(directory))
        except (OSError, RuntimeError, InventoryError) as exc:
            issues.append(f"installed search-path coverage failed: {exc}")
            continue
        for path in paths:
            if path.name.endswith(_SUFFIXES) and (only_names is None or path.name in only_names):
                try:
                    saved = FileSnapshot.read(path, max_bytes=max_unit_bytes)
                    installed.setdefault(path.name, []).append(saved)
                    names.add(path.name)
                except (OSError, RuntimeError, InventoryError) as exc:
                    issues.append(f"installed search-path coverage failed: {path}: {exc}")
    owners = {data_root, *(item.working_directory.resolve() for item in declarations)}
    anchors = {str(owner) for owner in owners}
    release_anchors = set()
    # What each anchor is, so a foreign job's refusal can say which one it found (#2945).
    named = {"CLAUDLOBBY_ROOT": "the data root", "CLAUDLOBBY_NATIVE_DIR": "the installation's native directory",
             "CLAUDLOBBY_CLI": "the installation's CLI"}
    kinds = {str(data_root): "the data root"}
    for declaration in declarations:
        kinds.setdefault(str(declaration.working_directory.resolve()),
                         f"the working directory of {declaration.source.name}")
    for declaration in declarations:
        for key, anchor in declaration.environment:
            if key in named:
                anchors.add(anchor)
                kinds.setdefault(anchor, named[key])
            if key in ("CLAUDLOBBY_NATIVE_DIR", "CLAUDLOBBY_CLI"):
                release_anchors.add(anchor)
    # These two deterministic names only route validation. Exemption requires the
    # independent job owner's exact files, placement and effective native argv,
    # each name with its own word.
    independent_words = {}
    # Linux only inspects these jobs among foreign names. An exact
    # selection can contain declared names only, so it needs neither.
    if installation is not None and (manager != "Linux" or only_names is None):
        from .update_job import RESTART_NOTICE, RUN, update_job_label
        suffix = ".service" if manager == "Linux" else ".plist"
        independent_words = {update_job_label(installation, word) + suffix: word for word in (RUN, RESTART_NOTICE)}
    independent_targets = {}

    def check_linux_catalog(updated):
        if updated == catalog:
            return
        # Compare only the rows used by the parser. Name the units that moved.
        old, new = _consumer_rows(catalog), _consumer_rows(updated)
        if old != new:
            raise CatalogChanged("installed/loaded catalog changed during inventory: "
                                 + _catalog_change(old, new))

    def forecast_catalog(updated):
        # The independent updater checks its own placement mid-inventory.
        # Movement on any of its reads counts even if the final list matches.
        if manager == "Linux":
            check_linux_catalog(updated)
            return _catalog(updated)
        jobs = {}
        observed = _catalog(updated, launchd_jobs=jobs, declared=expected)
        if observed[:3] != (manager, domain, directories):
            raise CatalogChanged("launchd domain or search paths changed during inventory")
        if observed[4].keys() != loaded.keys():
            raise CatalogChanged("loaded launchd jobs changed during inventory: "
                                 + _launchd_change(loaded, observed[4]))
        if jobs != opening_jobs:
            raise CatalogChanged("declared launchd PID or status changed during inventory: "
                                 + _launchd_change(opening_jobs, jobs))
        return observed

    def independent_updater(name, *, native_target=None, observed_properties=None):
        if name not in independent_words:
            return False
        # Import at use time: update_job consumes the inventory parsers, while
        # its own fixed independent job must never become a fleet consumer.
        from .update_job import _definition, _observe
        snapshots = installed.get(name, ())
        if len(snapshots) != 1:
            raise InventoryError("independent updater has no unique installed definition")
        native_target = native_target if native_target is not None else independent_targets.get(name)
        job = _definition(installation, adapter, Path(snapshots[0].path).parent, native_target=native_target,
                          parse_catalog=forecast_catalog if forecast else _catalog, word=independent_words[name])
        if (job.manager != manager or str(job.installed) != snapshots[0].path
                or native_target is not None and job.target != native_target):
            raise InventoryError("independent updater native placement differs")
        if manager == "Darwin" and observed_properties is None:
            observed_properties = _darwin_print(adapter.read("svc_inventory_properties", job.target), job.target)
        _observe(job, installation, adapter, observed_properties=observed_properties)
        independent_targets[name] = job.target
        return True

    properties = {}
    disabled = {}
    if manager == "Linux":
        # A template has no unit for systemctl show, declared or not. Its
        # installed bytes are still read, hashed and ownership-checked below;
        # each loaded instance is its own catalog name.
        shown = [name for name in sorted(names | set(expected)) if name.endswith(_SUFFIXES)
                 and not (name not in loaded and _TEMPLATE.fullmatch(name))]
        prefetch = getattr(adapter, "prefetch_properties", None)
        if prefetch is not None:
            prefetch(shown)  # one native call answers each unit's read below
        for name in shown:
            try:
                props = _properties(adapter.read("svc_inventory_properties", name),
                                    foreign=name not in expected, parked=name in parked_by_name)
                if (props["Id"] != name and
                        (name in expected or not _SYSTEMD_NAME.fullmatch(props["Id"]))):
                    raise InventoryError("native identity is an unproved alias")
                properties[name] = props
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                issues.append(f"{name}: cannot observe effective definition: {exc}")
    else:
        disabled = _darwin_disabled(adapter.read("svc_inventory_disabled", domain))
        missing_foreign = set()

        def observe_darwin(name):
            target = domain + "/" + name.removesuffix(".plist")
            observed = adapter.call("svc_inventory_properties", target)
            if _user_job(domain, name, expected, observed):
                # Aqua's list includes same-UID user jobs. A missing service
                # can also vanish between list and print; only a fresh list
                # may prove that, never the failed print by itself.
                target = target.replace("gui/", "user/", 1)
                observed = adapter.call("svc_inventory_properties", target)
            if _launchd_missing(observed) and name not in expected:
                return None
            if observed.returncode:
                raise InventoryError(f"svc_inventory_properties failed ({observed.returncode}): {observed.stderr.strip()}")
            if name in independent_words:
                props = _darwin_print(observed.stdout, target)
                independent_updater(name, native_target=target, observed_properties=props)
                return props
            if name in expected:
                pid = opening_jobs[name.removesuffix(".plist")][0] if forecast else None
                return _darwin_print(observed.stdout, target, expected_pid=pid)
            foreign = _darwin_foreign_print(observed.stdout, target, anchors, owners, kinds)
            try:
                return _darwin_print(observed.stdout, target)
            except InventoryError:
                return foreign

        for name in _launchd_jobs(adapter, domain, loaded, expected):
            try:
                observed_props = observe_darwin(name)
                if observed_props is None:
                    missing_foreign.add(name)
                    continue
                properties[name] = observed_props
                # A job launchd waits to relaunch has no PID in the list and reads
                # activating in its print; every other disagreement refuses.
                if name in expected and observed_props["ActiveState"] != loaded[name] and not (
                        observed_props["ActiveState"] == "activating" and loaded[name] == "inactive"):
                    raise CatalogChanged("launchd list/print activity changed")
            except CatalogChanged as exc:
                issues.append(_ChangedIssue(f"{name}: cannot observe effective definition: {exc}"))
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                issues.append(f"{name}: cannot observe effective definition: {exc}")

    def related_properties(props):
        env = _environment(props.get("Environment", ""))
        cwd = _native_working_directory(props.get("WorkingDirectory", ""), systemd=manager == "Linux")
        return (env.get("CLAUDLOBBY_ROOT") == str(data_root)
                or cwd is not None and (cwd in owners or cwd.is_relative_to(data_root)))

    for name in sorted(names - set(expected)):
        if name in independent_words:
            try:
                independent_updater(name)
            except CatalogChanged as exc:
                issues.append(_ChangedIssue(exc))
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                issues.append(f"{name}: independent updater binding is unproved: {exc}")
            else:
                foreign.extend(saved.path for saved in installed.get(name, ()))
            continue  # never add it to units, quiet scope or deletion authority
        props = properties.get(name, {})
        template = template_of_instance(name)
        if manager == "Linux" and template in expected:
            # OnFailure= loads one instance of a declared template for each unit
            # that names it (#2522), and an operator's unit can name it too.
            # Each must be that template's exact installed definition, or
            # nothing while the template file is absent; never a file or
            # drop-in of its own.
            definitions = {("loaded", saved.path) for saved in installed.get(template, ())}
            definitions.add(("not-found", ""))
            if (installed.get(name) or props.get("Id") != name or props.get("DropInPaths") != ""
                    or (props.get("LoadState"), props.get("FragmentPath")) not in definitions
                    or props.get("LoadState") == "loaded" and props.get("NeedDaemonReload") != "no"):
                issues.append(f"{name}: instance of a declared template has a foreign or stale definition")
            continue
        # A dependency can name a unit that exists nowhere: not-found, inactive,
        # no fragment and no installed file is an absent unit, not unknown.
        ghost = (props.get("LoadState") == "not-found" and props.get("ActiveState") == "inactive"
                 and props.get("FragmentPath") == "" and not installed.get(name))
        if (bootstrap_empty and manager == "Linux" and name in loaded
                and props.get("LoadState") not in ("loaded", "masked") and not ghost):
            issues.append(f"{name}: loaded ownership is unknown")
        related = related_properties(props)
        if bootstrap_empty:
            anchors.add(str(data_root))
            related |= str(data_root) in props.get("ExecStart", "")
        related |= any(anchor in arg for anchor in anchors for arg in
                       [props.get("Program", ""), *json.loads(props.get("Arguments", "[]"))])
        related |= any(unit in expected or related_properties(properties.get(unit, {}))
                       for unit in props.get("Triggers", "").split())
        for saved in installed.get(name, ()):
            # A shadowed source can become effective on reload. A frozen root
            # environment declaration is ownership evidence even if current
            # systemctl properties point at a different vendor source.
            related |= (f"Environment=CLAUDLOBBY_ROOT={data_root}\n".encode() in saved.content
                        or f"ExecStart={data_root}/".encode() in saved.content)
            if not name.endswith((".service", ".plist")):
                # An undeclared activation source cannot be classified by a
                # filename; its observed Triggers must prove its destination.
                continue
            if bootstrap_empty and manager == "Linux":
                # Aliases and lower-priority vendor definitions are not the
                # effective FragmentPath. Still inspect their source below for
                # any owned root; only the effective file needs native parity.
                if saved.link != "/dev/null" and props.get("FragmentPath") in (saved.path, saved.resolved) and (
                        props.get("LoadState") != "loaded" or props.get("NeedDaemonReload") != "no"):
                    issues.append(f"{name}: installed/effective ownership is unknown")
            if manager == "Darwin":
                try:
                    source = _darwin_source(saved.content, strict=False, remaining=remaining)
                    if source["has_directory"]:
                        # The shared ownership reader validates the raw plist
                        # directory once before local comparisons to every
                        # reviewed owner; unknown parsing remains a refusal.
                        if not isinstance(source["directory"], str) or not Path(source["directory"]).is_absolute():
                            raise InventoryError("installed ownership is unknown")
                        if adapter.call("svc_bot_unit_owned_by", saved.path, source["directory"]).returncode != 0:
                            raise InventoryError("installed ownership is unknown")
                        directory = Path(source["directory"]).resolve()
                        related |= directory in owners or directory.is_relative_to(data_root)
                    related |= any(anchor and anchor in value for anchor in anchors for value in source["strings"])
                except InventoryError as exc:
                    issues.append(f"{name}: {exc}")
            else:
                if saved.link == "/dev/null":
                    fragment = props.get("FragmentPath")
                    if props.get("LoadState") != "masked" or not (
                            fragment == "/dev/null"
                            or fragment == saved.path and runtime_mask(saved.path, name)):
                        issues.append(f"{name}: masked installed ownership is unknown")
                    continue
                results = [adapter.call("svc_bot_unit_owned_by", saved.path, owner).returncode for owner in owners]
                if 0 in results:
                    related = True
                elif any(code not in (1, 2) for code in results):
                    issues.append(f"{name}: installed ownership is unknown")
        if (bootstrap_empty and manager == "Linux" and installed.get(name)
                and props.get("LoadState") == "loaded" and
                not any(props.get("FragmentPath") in (saved.path, saved.resolved)
                        for saved in installed[name])):
            issues.append(f"{name}: effective installed definition is unobserved")
        if related:
            issues.append(f"{name}: owned consumer is absent from generated manifest")
        # related_properties already validated this environment. Only a
        # release ExecStart needs a second lookup of its root binding.
        elif (any(anchor in props.get("ExecStart", "") for anchor in release_anchors)
              and not _environment(props.get("Environment", "")).get("CLAUDLOBBY_ROOT")):
            issues.append(f"{name}: release consumer has no declared data-root binding")
        elif name in loaded and not installed.get(name) and manager == "Darwin" and not props and name not in missing_foreign:
            issues.append(f"{name}: loaded job has no observable installed binding")
        else:
            foreign.extend(saved.path for saved in installed.get(name, ()))
    for name, declaration in expected.items():
        generated = None
        sources = tuple(installed.get(name, ()))
        props = properties.get(name, {})
        try:
            gone = absent.get(str(declaration.source))
            generated = (FileSnapshot.read(declaration.source, max_bytes=max_unit_bytes) if gone is None
                         else gone.stand_in(declaration.source, sources))
            retained = parked_by_name.get(name)
            if retained is not None:
                before = retained["snapshot"]
                if (manager != "Linux" or os.path.lexists(before["path"])
                        or before["link"] is not None or before["sha256"] != generated.sha256
                        or base64.b64decode(before["content"]["base64"], validate=True) != generated.content):
                    raise InventoryError("parked definition differs from its exact generated owner")
            masked = (manager == "Linux" and props.get("LoadState") == "masked"
                      and props.get("UnitFileState") == "masked-runtime")
            if masked:
                if (len(sources) != 1 or sources[0].link != "/dev/null" or not runtime_mask(sources[0].path, name)
                        or props.get("FragmentPath") not in {sources[0].path, "/dev/null"}
                        or props.get("DropInPaths") or props.get("ActiveState") not in {"inactive", "failed"}):
                    raise InventoryError("declared runtime mask is not exact and quiet")
                from .supervision_runtime import assert_quiescent
                assert_quiescent(adapter, installed_file=declaration.source, target=name)
                sources = ()  # The mask is observed_files evidence, never an installed definition.
            if len(sources) > 1:
                raise InventoryError("multiple installed definitions shadow one another")
            if generated is None and sources:
                raise InventoryError("installed definition is no copy of its missing published file")
            binding = expected[declaration.service] if declaration.service else declaration
            proof = None if declaration.service else generated
            # A missing file without any copy has nothing to own, and a timer's missing service has its own turn here.
            if ((proof is not None or str(binding.source) not in absent)
                    and not owned(binding.source, binding.working_directory, proof)):
                raise InventoryError("generated ownership is foreign or unknown")
            for saved in sources:
                if saved.content != generated.content and (not legacy_source or manager == "Linux"):
                    raise InventoryError("installed bytes differ from reviewed generated source")
                if not declaration.service and not owned(saved.path, declaration.working_directory, saved):
                    raise InventoryError("installed ownership is foreign or unknown")
            if manager == "Linux" and is_unit_template(name):
                # Its exact bytes and owner were checked above; it has no native
                # state, and its loaded instances were checked as instances.
                pass
            elif manager == "Linux":
                if not props:
                    raise InventoryError("missing effective native properties")
                if masked:
                    pass  # Exact owned mask and native quiet were proved above.
                elif retained is not None:
                    before = retained["snapshot"]
                    if (sources or props.get("FragmentPath") not in {"", before["path"], before["resolved"]}
                            or props.get("LoadState") not in {"loaded", "not-found"}
                            or props.get("DropInPaths") or props.get("NeedDaemonReload") not in {"yes", "no"}
                            or props.get("ActiveState") not in {"active", "inactive", "failed", "activating"}):
                        raise InventoryError("parked effective native ownership differs")
                    # systemd can discard a parked definition's binding while
                    # its exited launcher/private session remains alive. Only
                    # the proved old journal permits that absence; present
                    # binding fields must still match, never ambient defaults.
                    if (props.get("WorkingDirectory") and _native_working_directory(props["WorkingDirectory"], systemd=True) != declaration.working_directory.resolve()
                            or props.get("Environment") and any(_environment(props["Environment"]).get(k) != v
                                                              for k, v in declaration.environment)):
                        raise InventoryError("parked native data/fleet/release identity differs")
                elif sources:
                    if (props["FragmentPath"] != sources[0].path or props["LoadState"] != "loaded"
                            or props["DropInPaths"] or props["NeedDaemonReload"] != "no"):
                        raise InventoryError("effective definition is missing, masked, overridden or stale")
                    if props["ActiveState"] not in ("active", "inactive", "failed", "activating", "deactivating") or props["UnitFileState"] not in ("enabled", "enabled-runtime", "disabled", "static"):
                        raise InventoryError("unknown or transitional supervisor state")
                    if declaration.service:
                        if props["Triggers"].split() != [declaration.service] or not installed.get(declaration.service):
                            raise InventoryError("timer activates a different service")
                    elif (_native_working_directory(props["WorkingDirectory"], systemd=True) != declaration.working_directory.resolve()
                          or any(_environment(props["Environment"]).get(key) != value for key, value in declaration.environment)
                          or "FLEET_ROOT" in _environment(props["Environment"]).keys() - dict(declaration.environment).keys()):
                        raise InventoryError("loaded data/fleet/release identity differs")
                elif props["LoadState"] != "not-found":
                    raise InventoryError("loaded consumer lacks installed source bytes")
                elif name in loaded:
                    # systemd lists a unit that has no file while anything still
                    # names it: a default.target.wants link left behind its
                    # deleted file is enough (#2700). In the absent shape it runs
                    # nothing and bot start installs it again, but a process left
                    # in its cgroup is a consumer, so it reads as absent only on
                    # the masked branch's proof of native quiet. Any search
                    # directory witnesses the absence: none holds this name.
                    from .supervision_runtime import RuntimeEvidenceError, assert_quiescent
                    if (props["ActiveState"] != "inactive" or props["FragmentPath"]
                            or any(props.get(key) for key in ("WorkingDirectory", "Environment", "ExecStart",
                                                              "DropInPaths", "UnitFileState"))):
                        raise InventoryError("loaded consumer lacks installed source bytes")
                    try:
                        assert_quiescent(adapter, installed_file=directories[0] / name, target=name)
                    except RuntimeEvidenceError as exc:
                        # #2981: `bot stop` recorded the stop and removed the file, and the
                        # session it stopped is still leaving the cgroup. That is temporary,
                        # not a consumer without its bytes.
                        processes = (remaining_processes(adapter, directories[0] / name, name)
                                     if declaration.scope == "bot" and stop_recorded is not None
                                     and stop_recorded(declaration.working_directory)
                                     else None)
                        if processes:
                            raise _StillExiting(processes) from exc
                        raise InventoryError("loaded consumer lacks installed source bytes") from exc
            elif generated is None:
                if name in loaded:
                    raise InventoryError("loaded consumer lacks installed source bytes")
            else:
                reviewed_content = sources[0].content if legacy_source and sources else generated.content
                props = _darwin_binding(name, reviewed_content, sources[0].path if sources else None,
                                        str(declaration.working_directory), dict(declaration.environment),
                                        props, name in loaded, disabled, remaining=remaining)
        except (OSError, RuntimeError, InventoryError) as exc:
            issues.append(_ExitingIssue(f"{name}: {exc}", unit=name, processes=exc.processes)
                          if isinstance(exc, _StillExiting) else f"{name}: {exc}")
        if generated is not None:
            target = domain + "/" + name.removesuffix(".plist") if domain else name
            units.append(EnrolledUnit(declaration, target, generated, sources, tuple(sorted(props.items()))))
    observed_files = tuple(saved for name in sorted(installed) for saved in installed[name])
    result = EnrollmentInventory(data_root, manager, catalog, tuple(units), observed_files,
                                 tuple(sorted(foreign)), tuple(issues), bootstrap_empty, legacy_source)
    try:
        result.check_files(only_names=only_names, max_unit_bytes=max_unit_bytes, absent=absent)
        updated = adapter.read("svc_inventory_catalog")
        if manager == "Darwin":
            next_manager, next_domain, next_directories, next_names, next_loaded = (
                forecast_catalog(updated) if forecast else _catalog(updated))
            if (next_manager, next_domain, next_directories) != (manager, domain, directories):
                raise CatalogChanged("installed/loaded catalog changed during inventory")
            if only_names is not None:
                next_loaded = {name: state for name, state in next_loaded.items() if name in only_names}
            for name in sorted(missing_foreign):
                if name in next_loaded:
                    issues.append(_UnobservableJob(f"{name}: loaded ownership remained unobservable"))
            for name in expected:
                if (name in next_loaded) != (name in loaded) or (name in loaded and next_loaded[name] != loaded[name]):
                    issues.append(_ChangedIssue(f"{name}: declared launchd activity changed during inventory"))
            for name in sorted(set(next_loaded) - set(loaded)):
                try:
                    if observe_darwin(name) is None:
                        fresh_loaded = _catalog(adapter.read("svc_inventory_catalog"))[4]
                        if name in fresh_loaded:
                            issues.append(_UnobservableJob(f"{name}: new loaded ownership is unobservable"))
                except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                    issues.append(f"{name}: new loaded ownership is unknown: {exc}")
        elif only_names is None:
            check_linux_catalog(updated)
        else:
            next_manager, next_domain, next_directories, next_names, next_loaded = _catalog(updated)
            if ((next_manager, next_domain, next_directories) != (manager, domain, directories)
                    or (next_names & only_names) != names
                    or {name: state for name, state in next_loaded.items() if name in only_names} != loaded):
                raise CatalogChanged("selected installed/loaded catalog changed during inventory")
        if manager == "Darwin":
            next_disabled = _darwin_disabled(adapter.read("svc_inventory_disabled", domain))
            if only_names is not None:
                labels = {name.removesuffix(".plist") for name in only_names}
                next_disabled = {name: state for name, state in next_disabled.items() if name in labels}
                disabled = {name: state for name, state in disabled.items() if name in labels}
            if next_disabled != disabled:
                raise InventoryError("launchd disabled overrides changed during inventory")
        if bootstrap_empty:
            _require_no_selection(data_root)
            if (data_root / "state/config.json").exists() or (data_root / "state/config.json").is_symlink():
                raise InventoryError("committed configuration appeared during bootstrap inventory")
    except (InventoryError, OSError, subprocess.SubprocessError) as exc:
        issues.append(_ChangedIssue(exc) if isinstance(exc, CatalogChanged) else str(exc))
    return EnrollmentInventory(data_root, manager, catalog, tuple(units), observed_files,
                               tuple(sorted(foreign)), tuple(issues), bootstrap_empty, legacy_source)
