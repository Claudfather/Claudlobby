"""Stdlib current-update record and mechanical Git cutover.

The application owner supplies configuration consent and freshly observed native
quiet receipts. This module never saves/stops/starts bots, migrates SQL, or runs
commands supplied by a record. Its installed status entry survives src/env loss.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager, nullcontext, suppress
from copy import deepcopy
import fcntl
import hashlib
import importlib.util
import importlib
import types
import json
import os
from pathlib import Path
import pwd
import re
import runpy
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid


PHASES = ("prepare", "quiesce", "git", "environment", "publish", "migrate", "commit", "restore", "done")
_SHA = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_FIRST_UPGRADE_PREDECESSOR = "5da37808d4341e4f85f1c6231ce50f4e42a045cf"
_WEBSITE_PREDECESSOR = "2502c6a6aef47bd8d83ff297c7b0065f3024f33f"
_WEBSITE_RECOVERY = (
    "2502c6a6 needs a reviewed first upgrade from the original publication. "
    "Do not run host update continue or apply. Ignore any retry advice below. Keep pending edits and "
    "verify the complete pre-update snapshot in isolation. After approved recovery, use only the "
    "first-upgrade installer. Going through 08be6e86 can publish pending edits."
)


def _first_upgrade_source(revision):
    return revision in (_FIRST_UPGRADE_PREDECESSOR, _WEBSITE_PREDECESSOR)


def _website_translation(basis):
    """Older software requests retained a package-dependent proof without inherited timings."""
    return (isinstance(basis, dict) and basis.get("revision") == _WEBSITE_PREDECESSOR
            and basis.get("resources") == {} and "event_retention_change" not in basis
            and isinstance(basis.get("host_defaults"), dict) and "disk-monitor" in basis["host_defaults"])

#: How a refusal begins because of the computer's own files (`local_files`). The installer's script tells the page which of
#: the two it was by these very words.
ACCOUNT_CHANGED = "The selected Claude account or its settings.json changed."
FILES_CHANGED = "local files changed since publication."
#: How the reason begins when nobody can compare a team's settings file with its one list (`connector_conversion`).
LISTS_UNTOLD = "nobody can tell whether one list, `connectors:`"


if __package__:
    from .standalone import UpdateError
else:
    class UpdateError(ValueError):
        """The installed single-file updater has no application imports."""


# Older mission records describe only the engineer. Keep their on-disk shape.
ENGINEER = "bot:engineer"
_MISSION_TARGET = re.compile(r"team|bot:[A-Za-z0-9_-]+")


def valid_mission_target(target):
    return isinstance(target, str) and _MISSION_TARGET.fullmatch(target) is not None


def mission_target(record):
    """Only an omitted selector means the original engineer operation."""
    return record.get("target", ENGINEER)


def mission_target_fields(target):
    """Keep the original preview and receipt shape for engineer clients."""
    return {} if target == ENGINEER else {"target": target}


class MissionConflict(UpdateError):
    """The frozen mission cannot be prepared against current authored inputs."""


# The record's `mission_edit` slot holds a reviewed one-team declaration edit: a mission
# (no `kind`, the original shape), a team's git projects (`kind: projects`), what a team or a
# bot is called, its mission, voice and model (`kind: settings`, only the changed ones in `set`, and in
# `restarts` the bots that its approval named; a record without them restarts every bot),
# one more bot (`kind: bot`: its `name`, and in `shown` the one that people see; the team's whole `file` with it;
# whether the team `grows` into one that shares the work, and the first `project` it gets with that, or none; in
# `rights` the digest of what everybody may do and is told; and only where the new bot runs the team from then on, the one
# that `was` alone until then, with its registered number), or another lead (`kind: lead`: the bot that leads from then
# on and the one that `was` it, each with its registered number; the team's whole `file` with that; and `rights`), or a
# bot that leaves (`kind: off`: the `bot` with its registered number, and in `shown` its name for people; the team's whole
# `file` without it; `rights`; `restarts` as above; and in `taken_back` the approvals that go with it, or None).
_MISSION_EDIT = {"fleet", "snapshot", "mission", "source", "proposed", "instructions", "authority", "review"}
_PROJECTS_EDIT = {"kind", "fleet", "snapshot", "source", "proposed", "change", "authority", "review"}
_SETTINGS_EDIT = {"kind", "target", "fleet", "snapshot", "source", "proposed", "set", "authority", "review"}
_BOT_EDIT = {"kind", "fleet", "name", "shown", "file", "grows", "project", "rights", "snapshot", "source", "proposed",
             "authority", "review"}
_LED_EDIT = _BOT_EDIT | {"was", "was_uid"}
_LEAD_EDIT = {"kind", "fleet", "lead", "lead_uid", "was", "was_uid", "file", "rights", "snapshot", "source", "proposed",
              "authority", "review"}
_OFF_EDIT = {"kind", "fleet", "bot", "bot_uid", "shown", "file", "rights", "restarts", "taken_back", "snapshot", "source",
             "proposed", "authority", "review"}
# config.PROJECT_NAME_RE and _PROJECT_PATH_RE, written out: a stage may run another version.
_PROJECT_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")
_PROJECT_PATH = re.compile(r"/[A-Za-z0-9._/@+-]+")


def valid_projects_change(change):
    """`{"op": "add" | "remove", "name", "origin": {"local": PATH}}`, exactly.

    Only a project on this computer is ever added or removed: a GitHub project is shown, never changed.
    """
    if type(change) is not dict or set(change) != {"op", "name", "origin"} or change["op"] not in {"add", "remove"}:
        return False
    origin = change["origin"]
    return (isinstance(change["name"], str) and _PROJECT_NAME.fullmatch(change["name"]) is not None
            and type(origin) is dict and set(origin) == {"local"} and isinstance(origin["local"], str)
            and _PROJECT_PATH.fullmatch(origin["local"]) is not None)


def _valid_settings(target, values):
    """`{"mission", "name", "voice", "model"}`, at least one of them, each a text (a voice may be None: no set voice).

    A team has no voice and no model. What the texts may be is checked when the change is reviewed."""
    return (valid_mission_target(target) and type(values) is dict and values != {}
            and set(values) <= ({"mission", "name"} if target == "team" else {"mission", "name", "voice", "model"})
            and all(isinstance(value, str) or key == "voice" and value is None for key, value in values.items()))


def _valid_restarts(names):
    """Bots as "team/bot", each once and in order."""
    return (type(names) is list and all(isinstance(name, str) and re.fullmatch(r"[^/\s]+/[^/\s]+", name) for name in names)
            and names == sorted(set(names)))


def _valid_taken_back(taken):
    """None, or `{"alias", "reason", "permissions": [{"id", "scope"}]}`: the approvals that the owner takes back with a
    change, each with the digest of what it covers, in whose name, and why, as `decide_permission` records it."""
    return taken is None or (
        type(taken) is dict and set(taken) == {"alias", "reason", "permissions"} and type(taken["permissions"]) is list
        and all(isinstance(taken[key], str) and taken[key] for key in ("alias", "reason")) and taken["permissions"] != []
        and all(type(one) is dict and set(one) == {"id", "scope"} and isinstance(one["id"], str) and one["id"]
                and isinstance(one["scope"], str) and _SHA.fullmatch(one["scope"]) for one in taken["permissions"])
        and len({one["id"] for one in taken["permissions"]}) == len(taken["permissions"]))


def _valid_edit(edit):
    if type(edit) is not dict:
        return False
    if edit.get("kind") == "bot":
        led = "was" in edit
        shape = set(edit) == (_LED_EDIT if led else _BOT_EDIT) and type(edit["grows"]) is bool and (
            edit["project"] is None or isinstance(edit["project"], str) and _PROJECT_NAME.fullmatch(edit["project"]) is not None
        ) and (not led or edit["grows"] and edit["was"] != edit["name"])
        digests, texts = ("source", "proposed", "rights", "snapshot", "review"), ("fleet", "name", "shown", "file", "authority")
        texts += ("was", "was_uid") if led else ()
    elif edit.get("kind") == "lead":
        shape = set(edit) == _LEAD_EDIT and edit["lead"] != edit["was"]
        digests = ("source", "proposed", "rights", "snapshot", "review")
        texts = ("fleet", "lead", "lead_uid", "was", "was_uid", "file", "authority")
    elif edit.get("kind") == "off":
        shape = set(edit) == _OFF_EDIT and _valid_restarts(edit["restarts"]) and _valid_taken_back(edit["taken_back"])
        digests = ("source", "proposed", "rights", "snapshot", "review")
        texts = ("fleet", "bot", "bot_uid", "shown", "file", "authority")
    elif edit.get("kind") in {"projects", "settings"}:
        shape = (set(edit) == _PROJECTS_EDIT and valid_projects_change(edit["change"]) if edit["kind"] == "projects"
                 else set(edit) - {"restarts"} == _SETTINGS_EDIT and _valid_settings(edit["target"], edit["set"])
                 and _valid_restarts(edit.get("restarts", [])))
        digests = ("source", "proposed", "snapshot", "review")
        texts = ("fleet", "authority")
    else:
        shape = valid_mission_target(mission_target(edit)) and set(edit) - {"target"} == _MISSION_EDIT
        digests = ("source", "proposed", "instructions", "snapshot", "review")
        texts = ("fleet", "authority")
        shape = shape and isinstance(edit["mission"], str)  # empty: no mission
    return (shape and all(isinstance(edit[key], str) and _SHA.fullmatch(edit[key]) for key in digests)
            and all(isinstance(edit[key], str) and edit[key] for key in texts))


class NotContinuable(UpdateError):
    """`continue --expected-request` refuses a team preparation that nothing dispatched.

    A Preview, a prepared first team or a prepared addition is dispatched only by
    its Launch, after the person approved it there.
    """


class EditsPending(UpdateError):
    """`apply` counted edits in team files that are not in use yet. No new update was begun and no bot stopped."""


class AdditionLapsed(UpdateError):
    """A team start no longer matches the plan its card showed; nothing was started (any addition is cleared)."""


#: The exit status of `host update continue --expected-request` for NotContinuable.
NOT_CONTINUABLE_EXIT = 7
#: The exit status of `host update apply` for EditsPending. 8 and 9 end a stage process.
EDITS_PENDING_EXIT = 10
#: How a job run ended, as `job_outcome` records it: it returned, it raised after
#: entering the update, or it was refused before entering it.
JOB_RESULTS = ("finished", "unfinished", "refused")


def _epoch():
    """Whole seconds on this computer's clock, for `job_clock` and `job_outcome`."""
    return int(time.time())


class UpdateBusyError(UpdateError):
    """Another coordinator owns the process lock; read-only attachment may succeed."""


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path: Path, content: bytes, temporary: Path | None = None, *, replace: bool = True) -> None:
    """Atomically: a temporary file beside `path`, synced, then renamed over it, or with `replace=False`
    linked into an empty place (FileExistsError when one is there). A caller that must find one left by
    a hard stop names it (`temporary`), and it is created only if it does not exist."""
    if temporary is None:
        fd, name = tempfile.mkstemp(prefix=".update-", dir=path.parent)
        temporary = Path(name)
    else:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        (os.replace if replace else os.link)(temporary, path)
        _sync(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _plain(path: Path) -> Path:
    if not path.is_absolute() or path.resolve() != path:
        raise UpdateError("update paths must be absolute and unredirected")
    return path


def _installation_policy():
    # The copied updater must also work without mutable src/env or a package.
    if __package__:
        return importlib.import_module(__package__ + ".standalone.installation")
    return types.SimpleNamespace(**runpy.run_path(
        str(Path(__file__).absolute().parent / "claudlobby"), run_name="_stable_installation_policy"))


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("inspection expired")
    return left


def _end(process, until=None):
    """End `process` by SIGTERM and wait for it, reading what it still writes. SIGKILL ends it once `until` has passed."""
    process.terminate()
    while process.poll() is None:
        if until is not None and time.monotonic() >= until:
            process.kill()
        with suppress(subprocess.TimeoutExpired):
            process.communicate(timeout=1)


def _run_local(command, *, env, text=False, whole=False, cwd=None):
    """Run one local command to its end, with no time limit (#3529).

    It wakes every second. Linux can hand a SIGTERM to another thread of this process, such as the one that looks for
    long commands. Python then runs the handler in this thread, but only once it wakes.
    When the run is ended, its command is ended first, by SIGTERM, which lets Git remove its lock files. A `whole`
    command is only waited for: no later run can repair it half done.
    """
    with subprocess.Popen(command, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=text) as process:
        try:
            while True:
                with suppress(subprocess.TimeoutExpired):
                    output, errors = process.communicate(timeout=1)
                    break
        except BaseException:
            if whole:
                process.communicate()
            else:
                _end(process)
            raise
    return subprocess.CompletedProcess(command, process.returncode, output, errors)


@contextmanager
def undivided():
    """Keep a SIGTERM until this block is done (#3529).

    A service's row saved as `pending` is only looked at again, never asked for again, so a stop or a start of a service that is
    cut off leaves the service down for good. The updater waits for this too: on Linux, systemd ends every process of
    the job as soon as the updater has gone.
    It hands the block a list that is empty until the signal comes, for one that can end early.
    """
    asked = []
    if threading.current_thread() is not threading.main_thread():
        yield asked
        return
    previous = signal.signal(signal.SIGTERM, lambda *_: asked.append(True))
    try:
        yield asked
    finally:
        signal.signal(signal.SIGTERM, previous)
        if asked:
            signal.raise_signal(signal.SIGTERM)


#: How the name of a refresh's copy of the index starts. A refresh first removes any that a run cut off has left.
_INDEX_COPY = "index.claudlobby-"
#: The Git commands that change a checkout's files, by the word that names each. An ended run waits for them.
_GIT_WHOLE = {"merge", "worktree"}


def _git_command(installation):
    """How Git is started for this installation's checkout: the command's first words, and its environment."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    policy = _installation_policy()
    try:
        profile = policy.managed_browser_runtime(installation)
        if profile is not None:
            env = policy._managed_environment(profile)
    except policy.InstallationError as exc:
        raise UpdateError(str(exc)) from None
    # Before cutover the standalone worker can still be using the previous launcher's Git flags.
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    command = ["git", *policy._GIT_FLAGS] if profile is None else [str(profile.git), *policy._managed_git_flags()]
    return [*command, "-C", str(installation.source)], env


def _git_tool(installation, *, deadline=None, index=None):
    policy = _installation_policy()
    command, env = _git_command(installation)
    if index is not None:
        env = {**env, "GIT_INDEX_FILE": str(index)}

    def run(*args, check=True):
        words = [str(arg) for arg in args]
        try:
            if deadline is not None:
                result = policy._inspect_git([*command, *args], env, deadline)
            else:
                # No time limit: a slow computer is not a broken checkout, and stopping a merge midway
                # leaves the checkout half changed. `host update status` says what runs (#3529).
                result = _run_local([*command, *words], env=env, whole=not _GIT_WHOLE.isdisjoint(words))
        except (OSError, subprocess.SubprocessError) as exc:
            raise UpdateError("Git observation or cutover did not complete; inspect actual HEAD") from exc
        if check and result.returncode:
            raise UpdateError("Git observation or cutover refused; local files were not discarded") from (
                subprocess.CalledProcessError(result.returncode, [*command, *args], stderr=result.stderr))
        return result

    return run


def _git(installation, *args, check=True, index=None):
    return _git_tool(installation, index=index)(*args, check=check)


def _head(installation):
    _, env = _git_command(installation)

    def read_git(command):
        # No time limit: these read local files, and a slow computer is not a broken checkout (#3529).
        result = _run_local(command, env=env, text=True)
        result.check_returncode()  # its error keeps what Git wrote
        return result

    try:
        return installation.preflight(_run_git=read_git)
    except ValueError as exc:
        raise UpdateError(str(exc)) from exc


def _index(installation, checkout):
    """Git's index of a checkout, and the lock that Git holds beside it while it writes one."""
    index = checkout / _git(installation, "-C", checkout, "rev-parse", "--git-path", "index").stdout.decode().strip()
    return index, index.with_name(index.name + ".lock")


def _refuse_a_locked_index(installation):
    """While Git's index is locked, the update's merge cannot succeed. So say it before any bot is stopped (#3529).
    The file is never removed here: the Git that made it may be at work."""
    _, lock = _index(installation, installation.source)
    if os.path.lexists(lock):
        raise UpdateError(f"Git's index is locked by {lock}, so the update cannot change the checkout. A Git that was "
                          "cut off leaves that file. If `pgrep -x git` prints nothing, no Git is at work: remove the "
                          "file, then run claudlobby host update continue")


def _fresh_index(installation, checkout):
    """Let Git save what it knows of a checkout's files, so that later looks need not read them again (#3529).

    Every look reads again each file written in the same second as the index, or changed since it was written,
    and the looks here save nothing (`--no-optional-locks`). So this waits until the index's second is over and
    refreshes it once, which reads what one look reads.

    It refreshes a copy and moves it into place, so a run that is cut off never leaves Git's lock behind. The copy
    keeps the index's time: with a later one, Git would trust a file that was changed in the index's own second. A
    refresh that fails, or meets another Git's change, leaves the looks slow and no more.
    """
    copy = None
    try:
        index, lock = _index(installation, checkout)
        for left in index.parent.glob(_INDEX_COPY + "*"):
            left.unlink(missing_ok=True)
        time.sleep(min(1, max(0, int(index.stat().st_mtime) + 1 - time.time())))
        before = index.stat()
        fd, name = tempfile.mkstemp(prefix=_INDEX_COPY, dir=index.parent)
        os.close(fd)
        copy = Path(name)
        shutil.copy2(index, copy)
        _git(installation, "-C", checkout, "update-index", "--refresh", "--force-write-index", index=copy)
        # The lock first: a Git that ends between the two looks has then changed the index. Only the moment up to the
        # replace is left open.
        locked, now = os.path.lexists(lock), index.stat()
        if locked or any(getattr(now, key) != getattr(before, key) for key in ("st_ino", "st_size", "st_mtime_ns")):
            raise UpdateError(f"another Git changes it, or was cut off: {lock}")
        os.replace(copy, index)
    except (OSError, UpdateError) as exc:
        _say(f"claudlobby update: Git's index was not refreshed, so its checks stay slow: {_reason({}, exc)}")
    finally:
        if copy is not None:
            with suppress(OSError):
                copy.unlink()


def _require_fast_forward(installation, before, target):
    if _git(installation, "rev-parse", "--verify", f"{target}^{{commit}}").stdout.decode().strip() != target:
        raise UpdateError("target Git commit differs")
    if _git(installation, "merge-base", "--is-ancestor", before, target, check=False).returncode:
        raise UpdateError("target is not a fast-forward of the managed checkout")


# Claudlobby's own repository, and none that only ends like it. notify-behind.sh has the same rule.
_OWN_SOURCE = re.compile(r"(?:https?://(?:[^/@\s]*@)?(?:www\.)?github\.com(?::(?:80|443))?/"
                         r"|ssh://(?:[^/@\s]*@)?(?:github\.com(?::22)?|ssh\.github\.com:443)/"
                         r"|(?:[^/@:\s]+@)?github\.com:/?)Claudfather/Claudlobby(?:\.git)?/?", re.IGNORECASE | re.ASCII)
_FETCH = ("-c", "http.lowSpeedLimit=1", "-c", "http.lowSpeedTime=60",
          "fetch", "--no-tags", "--no-recurse-submodules", "--")


def _named_tested(installation, remote):
    """The version that Claudlobby's release runs last named as passed (the file `version` on its branch
    `tested`), "" when it names none, or None when it could not be read. `_newest_tested` checks what it names."""
    if _git(installation, *_FETCH, remote, "refs/heads/tested", check=False).returncode:
        return None
    size = _git(installation, "cat-file", "-s", "FETCH_HEAD:version", check=False)
    if size.returncode or size.stdout.strip() not in {b"40", b"41"}:
        return ""
    named = _git(installation, "cat-file", "blob", "FETCH_HEAD:version", check=False)
    text = named.stdout.decode("ascii", "replace").removesuffix("\n")
    return text if not named.returncode and _COMMIT.fullmatch(text) else ""


def _own_commits(installation, span):
    """A line's own commits, newest first: its first parents. A commit that a merge brought in was never tested."""
    return _git(installation, "rev-list", "--first-parent", span).stdout.decode().split()


def _newest_tested(installation, before, ref, tip, named):
    """The version an update without a commit takes, said on the terminal: the named one when it is newer than
    ``before`` and one of the followed ref's own commits. Otherwise ``before``: the update then takes in the edited
    settings only."""
    def contains(older, newer):
        return not _git(installation, "merge-base", "--is-ancestor", older, newer, check=False).returncode

    newer = _own_commits(installation, f"{before}..{tip}")
    if named in newer and contains(before, named):
        date = _git(installation, "log", "-1", "--format=%cs", named).stdout.decode().strip()
        waiting = newer.index(named)
        _say(f"Taking {named} of {date}, the newest version that passed every test."
             + (f" {waiting} newer {'one has' if waiting == 1 else 'ones have'} not passed yet." if waiting else ""))
        return named
    if named == before:
        why = "You already have the newest version that passed every test."
    elif named is None:
        why = "Which version passed every test could not be read from the source."
    elif not named:
        why = "No newer version is known to have passed every test."
    elif contains(named, before):
        why = "Your version is newer than the last one that passed every test."
    else:
        why = f"The version named as tested, {named}, is not on the main line of {ref}, which this installation follows."
    _say(f"{why} Your version stays {before}.")
    return before


class SourceChanged(UpdateError):
    """A different receipt was observed, as distinct from a receipt we could not read."""


def _source_receipt(installation, *, expected=None):
    """A selection must stay on the source and lock this installation reviewed."""
    receipt = prepared_source(installation)
    digest = _receipt_digest(receipt, expected=expected)
    _verify_origin(installation, receipt, _head(installation))
    return digest


def _receipt_digest(receipt, *, expected=None):
    digest = _digest(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode())
    if expected is not None and digest != expected:
        raise SourceChanged("installation source changed since review")
    return digest


def _verify_origin(installation, receipt, before):
    if (_git(installation, "merge-base", "--is-ancestor", receipt["revision"], before, check=False).returncode
            or _digest(_lock_bytes(installation, receipt["revision"], "requirements-runtime.lock")) != receipt["lock_sha256"]):
        raise UpdateError("prepared source history or original dependency lock differs")


def _fetch_prepared_target(installation, target, *, tested_only=False, expected_source=None):
    """Resolve only the preparation's trusted source, before freezing a new update.

    Without ``target``, Claudlobby's own repository gives the newest version that passed every test, never one that
    did not. Another source has no such result, so its newest version is taken and the terminal says so."""
    before = _head(installation)
    receipt = prepared_source(installation)
    remote, ref = receipt["remote"], receipt["ref"]
    # Bootstrap provenance stays the initial revision after later updates.
    if expected_source is not None:
        _receipt_digest(receipt, expected=expected_source)
    _verify_origin(installation, receipt, before)
    # No limit in all: Git itself ends an HTTP transfer in which nothing has moved for a minute.
    # The named version first, so that the ref fetched after it has it.
    own = target is None and _OWN_SOURCE.fullmatch(remote) is not None
    if tested_only and not own:
        raise UpdateError("custom source requires host update apply with a reviewed full commit")
    named = _named_tested(installation, remote) if own else None
    # A full commit says where an installation of Claudlobby's own repository began, not where it ends: it follows
    # main, where that commit is one of main's own. Never reinterpret another commit, a tag, a branch or another source.
    fixed = own and ref == receipt["revision"]
    line = "refs/heads/main" if fixed else ref
    _git(installation, *_FETCH, remote, target or line)
    resolved = _git(installation, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.decode().strip()
    if not _COMMIT.fullmatch(resolved) or (target is not None and resolved != target):
        raise UpdateError("trusted remote did not resolve the exact full update commit")
    if _head(installation) != before:
        raise UpdateError("managed checkout changed while fetching; no update was prepared")
    if fixed and ref not in _own_commits(installation, resolved):
        resolved = line = ref
    if tested_only:
        # Never turn an unreadable marker or a merged side branch into a successful no-op.
        if not named:
            raise UpdateError("tested version unavailable")
        history = _own_commits(installation, resolved)
        if named not in history or before not in history:
            raise UpdateError("tested version or installation outside the prepared main line")
        return named if history.index(named) < history.index(before) else before
    if own:
        return _newest_tested(installation, before, line, resolved, named)
    if target is None:
        _say(f"Taking {resolved}, the newest version of this source. The source has no test results, so this version "
             "was not checked.")
    return resolved


def prepared_source(installation):
    """Read the completed bootstrap receipt without fetching or assuming an origin."""
    path = _plain(installation.directory / "preparation.json")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError()
            content = stream.read(65537)
        receipt = json.loads(content, object_pairs_hook=_unique_update_fields) if len(content) <= 65536 else None
        if (not isinstance(receipt, dict) or set(receipt) != {
                "schema", "purpose", "installation", "data_root", "remote", "ref",
                "interpreter", "interpreter_sha256", "revision", "lock_sha256",
                "environment_owned", "complete"}
                or type(receipt["schema"]) is not int or receipt["schema"] != 1
                or receipt["purpose"] != "installation-preparation-only"
                or receipt["installation"] != str(installation.directory)
                or receipt["data_root"] != str(installation.data_root)
                or receipt["complete"] is not True or receipt["environment_owned"] is not True
                or any(not isinstance(receipt[key], str) for key in (
                    "remote", "ref", "interpreter", "interpreter_sha256", "revision", "lock_sha256"))
                or not _COMMIT.fullmatch(receipt["revision"])
                or not all(_SHA.fullmatch(receipt[key]) for key in ("interpreter_sha256", "lock_sha256"))):
            raise ValueError()
        interpreter = _plain(Path(receipt["interpreter"]))
        if interpreter.is_relative_to(installation.directory) or interpreter.is_relative_to(installation.data_root):
            raise ValueError()
        remote, ref = receipt["remote"], receipt["ref"]
        profile = _installation_policy().managed_browser_runtime(installation)
        if profile is not None and (interpreter != profile.python
                or receipt["interpreter_sha256"] != _digest(profile.python.read_bytes())
                or remote != "https://github.com/Claudfather/Claudlobby.git"
                or re.fullmatch(r"[0-9a-f]{40}", ref) is None):
            raise ValueError()
        if (not remote or not remote.isprintable() or remote != remote.strip() or remote.startswith("-")
                or not ref or not ref.isprintable() or ref.startswith("-")
                or any(char.isspace() for char in ref) or any(char in ref for char in ":*")):
            raise ValueError()
        if Path(remote).is_absolute():
            _plain(Path(remote))
        elif not (re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s]+", remote)
                  or re.fullmatch(r"(?:[^@/:\s]+@)?[^/:\s]+:[^\s]+", remote)):
            raise UpdateError("prepared remote must be an explicit URL or absolute path, not a remote alias; inspect host setup inputs")
        git_dir = installation.source / ".git"
        if git_dir.is_symlink() or not git_dir.is_dir():
            raise ValueError()
    except (OSError, ValueError, TypeError) as exc:
        if isinstance(exc, UpdateError):
            raise
        raise UpdateError("completed preparation receipt is unavailable, redirected or differs from this installation") from exc
    return receipt


def _lock_bytes(installation, revision, path, *, inspect_git=None):
    source = f"{revision}:{path}"
    if inspect_git is None:
        content = _git(installation, "show", source).stdout
    else:
        # A local commit can name a tree or a very large lock. Check the
        # immutable object before reading it. Never pretty-print a tree.
        kind = inspect_git("cat-file", "-t", source).stdout.strip()
        size = inspect_git("cat-file", "-s", source).stdout.strip()
        if kind != b"blob" or not size.isdigit() or int(size) > 4 * 1024 * 1024:
            raise UpdateError("dependency lock unavailable for inspection")
        content = inspect_git("cat-file", "blob", source).stdout
    validate_dependency_lock(content)
    return content


def validate_dependency_lock(content: bytes) -> None:
    """The pinned dependency grammar shared by setup and updates."""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UpdateError("dependency lock must be UTF-8") from exc
    count = 0
    for raw in re.sub(r"\\\r?\n", " ", text).splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        requirement = re.sub(r"\s+--hash=sha256:[a-fA-F0-9]{64}(?=\s|$)", "", line)
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[A-Za-z0-9_,.-]+\])?"
                             r"==[A-Za-z0-9][A-Za-z0-9.!+_-]*(?:\s*;\s*[^\r\n]+)?", requirement)
        if (not match or requirement == line or any(token in requirement for token in ("--", "/", "\\", "@", "\0"))
                or re.sub(r"[-_.]+", "-", match[1]).lower() == "claudlobby"):
            raise UpdateError("dependency lock requires exact names and hashes, without URLs or pip options")
        count += 1
    if not count:
        raise UpdateError("dependency lock is empty")


def run_dependency_command(arguments, *, _managed_environment=None) -> bytes:
    """Execute the fixed dependency tools without ambient pip/Python selectors."""
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("PIP_", "PYTHON"))}
    if _managed_environment is not None:
        environment = dict(_managed_environment)
    environment["PIP_CONFIG_FILE"] = os.devnull
    try:
        # No time limit: pip ends its own silent downloads, and the rest is work on local files (#3529).
        result = _run_local([str(arg) for arg in arguments], env=environment)
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError("dependency preparation or rebuild did not complete") from exc
    if result.returncode:
        raise UpdateError("dependency preparation or rebuild refused; current progress retained") from (
            subprocess.CalledProcessError(result.returncode, result.args, stderr=result.stderr))
    return result.stdout


def install_locked_dependencies(python: Path, lock: Path, wheels: Path, *, runner=None) -> None:
    """One offline dependency installation policy; never install Claudlobby itself."""
    run = run_dependency_command if runner is None else runner
    run([python, "-I", "-m", "pip", "--isolated", "install",
         "--disable-pip-version-check", "--no-index", "--find-links", wheels,
         "--only-binary=:all:", "--require-hashes", "--no-deps", "-r", lock])
    run([python, "-I", "-m", "pip", "--isolated", "check"])


def verify_locked_dependencies(python: Path, lock: Path, wheels: Path | None = None, *, runner=None) -> None:
    """Verify the final environment offline without resolving markers ourselves or installing."""
    run = run_dependency_command if runner is None else runner
    command = [python, "-I", "-B", "-m", "pip", "--isolated", "install", "--dry-run",
               "--disable-pip-version-check", "--no-index", "--require-hashes", "--no-deps",
               "--only-binary=:all:", "--no-cache-dir", "--quiet", "--report", "-", "-r", lock]
    if wheels is not None:
        command.extend(["--find-links", wheels])
    try:
        raw = run(command)
    except UpdateError as exc:
        raise UpdateError("offline dependency verification refused; pip dry-run/report support and installed locked dependencies are required") from exc
    try:
        report = json.loads(raw)
        if (not isinstance(report, dict) or report.get("version") != "1"
                or not isinstance(report.get("install"), list)):
            raise ValueError()
    except (ValueError, TypeError) as exc:
        raise UpdateError("offline dependency verification requires a supported pip installation report") from exc
    if report["install"]:
        raise UpdateError("installed dependencies differ from the frozen lock; explicit repair is required")
    run([python, "-I", "-B", "-m", "pip", "--isolated", "check"])


def _exact_absolute(path):
    """An absolute path written exactly as it is meant: no `..`, nothing normalized away, no control characters."""
    return (Path(path).is_absolute() and ".." not in Path(path).parts and str(Path(path)) == path
            and not any(ord(char) < 32 for char in path))


def _initialization_scope(value):
    """One explicit first-install scope, readable without the mutable application."""
    if (type(value) is not dict or set(value) != {"directory", "manifests"}
            or not isinstance(value["directory"], str) or type(value["manifests"]) is not list
            or any(not isinstance(path, str) for path in value["manifests"])):
        raise UpdateError("initialization requires one native directory and exact authored manifests")
    if not all(map(_exact_absolute, [value["directory"], *value["manifests"]])):
        raise UpdateError("initialization paths must be exact absolute paths")
    if (len(set(value["manifests"])) != len(value["manifests"])
            or any(Path(path).name != "fleet.yaml" for path in value["manifests"])):
        raise UpdateError("initialization manifest paths are duplicated or not fleet.yaml")
    return {"directory": value["directory"], "manifests": sorted(value["manifests"])}


def _addition_scope(value):
    """One explicit addition: each new team file by exact absolute path, with the sha256 of the bytes approved.
    Or one new bot: its settings as YAML text, whose order the record keeps, and its team's file by exact
    absolute path, with its sha256 as it is and with that bot."""
    if type(value) is dict and set(value) == {"bot"}:
        bot = value["bot"]
        if (type(bot) is not dict or set(bot) != {"manifest", "source", "proposed", "fleet", "name", "entry"}
                or any(not isinstance(text, str) or not text for text in bot.values())
                or not all(_SHA.fullmatch(bot[key]) for key in ("source", "proposed"))
                or not _exact_absolute(bot["manifest"]) or Path(bot["manifest"]).name != "fleet.yaml"):
            raise UpdateError("adding a bot requires its entry and its team's file as approved")
        return {"bot": dict(bot)}
    manifests = value.get("manifests") if type(value) is dict and set(value) == {"manifests"} else None
    if (type(manifests) is not dict or not manifests
            or any(not isinstance(path, str) or not isinstance(digest, str) or not _SHA.fullmatch(digest)
                   for path, digest in manifests.items())):
        raise UpdateError("an addition requires each new team file with the sha256 of its approved bytes")
    if not all(_exact_absolute(path) and Path(path).name == "fleet.yaml" for path in manifests):
        raise UpdateError("addition manifest paths must be exact absolute fleet.yaml paths")
    return {"manifests": dict(sorted(manifests.items()))}


def _check_initialization_intent(record, proposed):
    if proposed is not None and record.get("initialization_scope") != proposed:
        raise UpdateError("initialization differs from the original frozen operation")


def _conversion_scope(value):
    """Frozen historical evidence for one explicit local conversion, never admission."""
    if (not isinstance(value, dict) or set(value) != {'selection', 'selector_sha256', 'evidence'}
            or not isinstance(value['selection'], dict)
            or set(value['selection']) != {'schema', 'activation_id', 'release_id', 'plan_id'}
            or type(value['selection']['schema']) is not int or value['selection']['schema'] != 1
            or not isinstance(value['selection']['activation_id'], str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}', value['selection']['activation_id'])
            or not isinstance(value['selection']['release_id'], str)
            or not re.fullmatch(r'r-[0-9a-f]{64}', value['selection']['release_id'])
            or not isinstance(value['selection']['plan_id'], str)
            or not re.fullmatch(r'p-[0-9a-f]{64}', value['selection']['plan_id'])
            or not isinstance(value['selector_sha256'], str) or not _SHA.fullmatch(value['selector_sha256']) or not isinstance(value['evidence'], dict)
            or not value['evidence'] or any(not isinstance(key, str) or not key
                or not Path(key).is_absolute() or str(Path(key)) != key or '..' in Path(key).parts
                or not isinstance(digest, str) or not _SHA.fullmatch(digest)
                for key, digest in value['evidence'].items())):
        raise UpdateError('sealed conversion scope is invalid')
    return deepcopy(value)


def _conversion_archive(store):
    record = store.load()
    scope = _conversion_scope(record['conversion_scope'])
    path = store.work / ('sealed-selector-' + record['request_id'] + '.json')
    return {'path': str(path), 'sha256': scope['selector_sha256']}


def assert_conversion_retired(store):
    """Old authority stays durably closed even when the coordinator has died."""
    record = store.load()
    descriptor = _conversion_archive(store)
    if record.get('conversion_selector') != {**descriptor, 'retired': True}:
        raise UpdateError('sealed selector retirement has not completed')
    path = _plain(Path(descriptor['path']))
    selected = store.state / 'selected-release.json'
    if (selected.exists() or selected.is_symlink() or not path.is_file() or path.is_symlink()
            or _digest(path.read_bytes()) != descriptor['sha256']
            or json.loads(path.read_bytes()) != record['conversion_scope']['selection']):
        raise UpdateError('sealed selector retirement evidence changed')
    return descriptor


def _retire_conversion_selector(store):
    record = store.load()
    descriptor = _conversion_archive(store)
    if record.get('conversion_selector') is None:
        record['conversion_selector'] = {**descriptor, 'retired': False}
        store.save(record)  # Intent survives death before the rename.
    elif record['conversion_selector'] not in ({**descriptor, 'retired': False}, {**descriptor, 'retired': True}):
        raise UpdateError('sealed selector retirement intent changed')
    selected = _plain(store.state / 'selected-release.json')
    archived = _plain(Path(descriptor['path']))
    if selected.exists():
        if (selected.is_symlink() or not selected.is_file() or archived.exists() or archived.is_symlink()
                or _digest(selected.read_bytes()) != descriptor['sha256']
                or json.loads(selected.read_bytes()) != record['conversion_scope']['selection']):
            raise UpdateError('selected sealed baseline changed before retirement')
        os.rename(selected, archived)
        _sync(store.state)
        _sync(store.work)
    if (not archived.is_file() or archived.is_symlink()
            or _digest(archived.read_bytes()) != descriptor['sha256']):
        raise UpdateError('archived sealed selector is unavailable')
    record['conversion_selector'] = {**descriptor, 'retired': True}
    store.save(record)
    assert_conversion_retired(store)


@contextmanager
def _conversion_fence(store):
    """Drain the old admission protocol, then retire it before any stop/effect."""
    record = store.load()
    if record is None or record.get('conversion_scope') is None:
        yield
        return
    held = []
    try:
        for name in ('activation-pending.lock', 'activation.lock'):
            path = _plain(store.state / name)
            flags = os.O_RDWR | os.O_NOFOLLOW
            if name == 'activation-pending.lock':
                flags |= os.O_CREAT
            fd = os.open(path, flags, 0o600)
            held.append(fd)
            linked, opened = path.lstat(), os.fstat(fd)
            if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid()
                    or (linked.st_dev, linked.st_ino) != (opened.st_dev, opened.st_ino)):
                raise UpdateError('historical admission lock changed')
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise UpdateError('old activation or admitted work is still running; continue the same conversion') from exc
        if os.path.lexists(store.state / "selected-release.json"):
            # The old coordinator may have changed recovery/native evidence
            # since preview. Validate under its drained exclusion, before
            # retiring the selector that its original recovery still needs.
            _application_stage(store, "conversion-check")
        _retire_conversion_selector(store)
        yield
    finally:
        for fd in reversed(held):
            os.close(fd)


def _promotion_directory(installation):
    """Operator-owned, outside the checkout and the fleet's authored inputs."""
    path = installation.data_root / "state" / "canary-promotion"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UpdateError("cannot inspect canary approval directory") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise UpdateError("canary approval requires a private operator directory")
    return path


def _promotion_required(installation, record):
    if (record is not None and "promotion" in record) or _promotion_directory(installation) is not None:
        return True
    try:
        (installation.data_root / "state/canary-promotion-required").lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise UpdateError("cannot inspect retained canary enrollment") from exc
    return True


def _review_effects(record, fingerprint, scope):
    """Bind the ordered native plan (including parking) to this exact render."""
    effects = [record["update_intent"], record["source_receipt"], record["publication_basis"], fingerprint,
               [[target, scope[target]] for target in record["service_order"]]]
    if "settings_review" in record:
        effects.append(record["settings_review"])
    return _digest(json.dumps(effects, sort_keys=True, separators=(",", ":")).encode())


def _matches_render(approval, record, fingerprint):
    """The reviewer binds the portable evidence to one exact host-local render."""
    return (isinstance(approval, dict)
            and all(isinstance(approval.get(key), str) and _SHA.fullmatch(approval[key])
                    for key in ("canary_inputs_sha256", "canary_evidence_sha256"))
            and approval == {
                "purpose": "approve-git-render-v1", "request_id": record["request_id"],
                "before": record["before"], "target": record["target"],
                "lock_sha256": record["dependencies"]["target"], "render": fingerprint,
                **({"effects": record["review_effects"]} if record.get("update_intent") else {}),
                "canary_inputs_sha256": approval["canary_inputs_sha256"],
                "canary_evidence_sha256": approval["canary_evidence_sha256"],
            })


def _review_decision(installation):
    directory = _promotion_directory(installation)
    if directory is None:
        raise UpdateError("the original canary approval directory is unavailable")
    try:
        fd = os.open(directory / "decision.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size > 4096):
                raise ValueError()
            approval = json.loads(stream.read(4097), object_pairs_hook=_unique_update_fields)
    except (OSError, ValueError, RecursionError) as exc:
        raise UpdateError("private operator canary approval required before publication") from exc
    return approval


def _finish_refusal(store, record):
    """Keep the original receipt without holding the update lane."""
    if record.get("declined_render") and _first_upgrade_candidate_stage(record, "retire-render"):
        # Keep the old worker and publication together for a later first upgrade.
        _note_closing(store, record, "The first upgrade was declined.", refused=True)
        close_untouched_update(store)
        return
    record = _retire_candidate_render(store, record)
    if record.get("mission_edit"):
        record["mission_refused"] = True
    if record.get("declined_render"):
        record["stage_error"] = {"stage": "prepare", "detail": "operator declined the candidate render"}
    record.update(phase="done", config_committed=False, health_errors={})
    store.save(record)


def _decline_if_requested(store, record):
    """A decision can change while preflight runs. Only the exact held proposal may be declined."""
    if not record.get("awaiting_review") or "promotion" not in record:
        return
    try:
        decision = _review_decision(store.installation)
    except UpdateError:
        return  # The mandatory check at consent will refuse a missing or invalid approval.
    if _declines(decision, record):
        _decline_promotion(store, record)


def _declines(decision, record):
    return decision == {"purpose": "decline-git-render-v1", "request_id": record["request_id"],
                        "target": record["target"], "render": record["candidate_render"]}


def _held_decision(store, record):
    decision = _review_decision(store.installation)
    if record.get("update_intent") and _declines(decision, record):
        # Preserve the observed withdrawal before the file can change again.
        record["declined_render"] = record.pop("awaiting_review")
        store.save(record)
        raise UpdateError("operator declined the candidate render; no update dispatched")
    return decision


def _check_dispatch_decision(store, record):
    """A final approval survives a missing decision file, never an observed decline."""
    if record.get("promotion"):
        try:
            decision = _review_decision(store.installation)
        except UpdateError:
            return
        if not _declines(decision, record):
            return
        reason = "The reviewed update was declined."
    elif _promotion_required(store.installation, record):
        with suppress(FileExistsError):
            _write(store.state / "canary-promotion-required", b"required\n", replace=False)
        reason = "Canary approval is now required."
    else:
        return
    _note_closing(store, record, reason, refused=True)
    raise UpdateError(reason)


class SettingsDeclined(UpdateError):
    """The operator ended an unconsented proposal and cleanup succeeded."""


def _decline_promotion(store, record):
    """End this unconsented operation. An interruption resumes the same refusal."""
    if "declined_render" not in record:
        record["declined_render"] = record.pop("awaiting_review")
        store.save(record)
    _finish_refusal(store, record)
    cleanup_candidate(store)
    raise SettingsDeclined("operator declined the candidate render; no update dispatched")


def left_running(record):
    """The bots ("team/bot") that this update doesn't restart, because its approval says so (``stays_up``); most updates
    have none."""
    return ["{fleet}/{bot}".format(**item["intent"]["declaration"]) for item in (record.get("stays") or {}).values()]


def _validate(installation, record):
    try:
        if type(record) is not dict:
            raise ValueError()
        refused = record.get("mission_refused", False)
        declined = record.get("declined_render")
        if declined is not None and (("promotion" not in record and record.get("update_intent") != "settings")
                or not _SHA.fullmatch(declined)
                or record.get("candidate_render") not in (None, declined)
                or not unconsented_candidate({**record, "phase": "prepare"})
                or record["phase"] not in {"prepare", "done"}):
            raise ValueError()
        if (type(refused) is not bool or type(record["schema"]) is not int or record["schema"] != 1
                or record["installation"] != str(installation.directory)
                or record["data_root"] != str(installation.data_root)
                or record["phase"] not in PHASES or type(record["maintenance"]) is not bool
                or not all(_COMMIT.fullmatch(record[key]) for key in ("before", "target"))
                or (record.get("finalized", True) and not _SHA.fullmatch(record["config_fingerprint"]))
                or (not record.get("finalized", True) and ((record["phase"] != "prepare" and not refused and declined is None)
                    or record["config_fingerprint"] is not None or record["scope"] != {}))
                or type(record["scope"]) is not dict or type(record["quiet"]) is not dict
                or type(record["git_complete"]) is not bool):
            raise ValueError()
        if ((record["maintenance"] and record["phase"] in {"prepare", "quiesce", "restore", "done"})
                or (not record["maintenance"] and record["phase"] in {"git", "environment", "publish", "migrate"})):
            raise ValueError()
        if "completion_verified" in record:
            verified = record["completion_verified"]
            if (not healthy_done(record) or not _completion_attempt(record)
                    or type(verified) is not dict or set(verified) != {"attempt", "at"}
                    or type(verified["attempt"]) is not int or verified["attempt"] != record["job_dispatch"]["attempt"]
                    or type(verified["at"]) is not int or verified["at"] < record["job_clock"]["entered_at"]):
                raise ValueError()
        if "require_clean" in record and (record["require_clean"] is not True or record.get("update_intent") == "settings"):
            raise ValueError()
        if "notice_recovery" in record and record["notice_recovery"] is not True:
            raise ValueError()
        if type(record.get("finalized", True)) is not bool:
            raise ValueError()
        uuid.UUID(record["request_id"])
        if "update_intent" in record:
            kind = record["update_intent"]
            basis = record["publication_basis"]
            if (kind not in ("software", "settings") or not _SHA.fullmatch(record["source_receipt"])
                    or kind == "settings" and record["before"] != record["target"]
                    or basis["revision"] != record["before"] or not _SHA.fullmatch(basis["publication"])
                    or not _SHA.fullmatch(basis["render"]) or not _canonical_request_id(basis["request_id"])
                    or type(basis["restart_notice"]) is not bool or not basis["settings"]
                    or not all(_SHA.fullmatch(value) for value in basis["settings"].values())
                    or any(record.get(k) for k in ("initialization_scope", "conversion_scope", "mission_edit", "addition_scope"))):
                raise ValueError()
            if "settings_confirmation" in record and (kind != "settings"
                    or record["settings_confirmation"] != record["review_effects"]):
                raise ValueError()
            if record.get("finalized"):
                if kind == "settings" and "settings_confirmation" not in record:
                    raise ValueError()
                order = record["service_order"]
                if (not isinstance(order, list) or len(order) != len(record["scope"]) or set(order) != set(record["scope"])
                        or record["review_effects"] != _review_effects(record, record["config_fingerprint"], record["scope"])):
                    raise ValueError()
        if "awaiting_review" in record and (("promotion" not in record and record.get("update_intent") != "settings")
                or not unconsented_candidate(record)
                or not _SHA.fullmatch(record["awaiting_review"])
                or record["awaiting_review"] != record.get("candidate_render")):
            raise ValueError()
        if "promotion" in record:
            if record.get("finalized", True):
                fingerprint = record["config_fingerprint"]
                if (record.get("candidate_render") != fingerprint
                        or not _matches_render(record["promotion"], record, fingerprint)):
                    raise ValueError()
            elif record["promotion"] is not None:
                raise ValueError()
        mission = record.get("mission_edit")
        if mission is not None and (
                not _valid_edit(mission)
                or record["before"] != record["target"] or record.get("conversion_scope") or record.get("initialization_scope")
                or record.get("addition_scope") is not None):
            raise ValueError()
        if "settled_before" in record and (type(record["settled_before"]) is not bool or mission is None):
            raise ValueError()
        if "stays" in record and not (
                isinstance((mission or {}).get("restarts"), list) and type(record["stays"]) is dict and record["stays"]
                and all(key == item["intent"]["target"] and key not in record["scope"] and item["intent"]["bot_binding"]
                        for key, item in record["stays"].items())
                and not set(left_running(record)).intersection(mission["restarts"])):
            raise ValueError()
        off = (mission or {}).get("kind") == "off"
        if "leaves" in record and not (off and type(record["leaves"]) is dict
                                       and record["leaves"].get("target") not in record["scope"]):
            raise ValueError()
        if off and "consumers" in record and "leaves" not in record:  # the two are written together
            raise ValueError()
        if refused and mission is None:
            raise ValueError()
        ended_without_consent = refused or (declined is not None and record["phase"] == "done")
        if ended_without_consent and (
                record["phase"] != "done" or record.get("config_committed")
                or any(record.get(key) is not None for key in ("candidate_render", "render_retirement", "publication"))
                or not unconsented_candidate({**record, "phase": "prepare"})):
            raise ValueError()
        conversion = record.get("conversion_scope")
        if conversion is not None and (_conversion_scope(conversion) != conversion or record.get("initialization_scope") is not None):
            raise ValueError()
        initialization = record.get("initialization_scope")
        if initialization is not None and _initialization_scope(initialization) != initialization:
            raise ValueError()
        addition = record.get("addition_scope")
        if addition is not None and (_addition_scope(addition) != addition
                                     or initialization is not None or conversion is not None):
            raise ValueError()
        if ("initialize" in record and (type(record["initialize"]) is not bool
                or record["initialize"] != (initialization is not None))):
            raise ValueError()
        dispatch = record.get("job_dispatch")
        if dispatch is not None and (type(dispatch) is not dict or set(dispatch) != {"state", "attempt"}
                or dispatch["state"] not in {"pending", "entered", "finished"}
                or type(dispatch["attempt"]) is not int or dispatch["attempt"] < 1):
            raise ValueError()
        clock = record.get("job_clock")
        if clock is not None and (type(clock) is not dict or not set(clock) <= {"pending_at", "entered_at"}
                or any(type(value) is not int or value < 0 for value in clock.values())):
            raise ValueError()
        outcome = record.get("job_outcome")
        if outcome is not None and (type(outcome) is not dict or set(outcome) != {"attempt", "at", "result"}
                or outcome["result"] not in JOB_RESULTS or type(outcome["at"]) is not int or outcome["at"] < 0
                or type(outcome["attempt"]) is not int or outcome["attempt"] < 1):
            raise ValueError()
        for name, identity in record["scope"].items():
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,255}", name) or not _SHA.fullmatch(identity):
                raise ValueError()
        dependencies = record["dependencies"]
        if (dependencies["path"] != "requirements-runtime.lock"
                or not all(_SHA.fullmatch(dependencies[key]) for key in ("before", "target"))
                or type(dependencies["prepared"]) is not bool):
            raise ValueError()
        receipt = dependencies.get("receipt_sha256")
        if receipt is not None and not _SHA.fullmatch(receipt):
            raise ValueError()
        if dependencies["prepared"] and dependencies["before"] != dependencies["target"] and receipt is None:
            raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise UpdateError("current update record is invalid or unsupported") from exc
    return record


def _quiet_receipt_matches(receipt, identity):
    return (type(receipt) is dict and receipt.get("identity") == identity
            and isinstance(receipt.get("evidence_sha256"), str)
            and _SHA.fullmatch(receipt["evidence_sha256"]) is not None)


def _require_quiet(record):
    if set(record["quiet"]) != set(record["scope"]):
        raise UpdateError("exact frozen consumer scope lacks quiet receipts")
    for name, identity in record["scope"].items():
        if not _quiet_receipt_matches(record["quiet"][name], identity):
            raise UpdateError("quiet receipt differs from its frozen consumer identity")


def _unique_update_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate update record field")
    return fields


def read_update(installation, *, reader=None, written=None):
    """Source/environment-independent metadata read; creates no files or locks. `written` is what
    `UpdateStore.save` keeps of its own last write: the same bytes are not parsed and checked again."""
    state = _plain(installation.data_root / "state")
    path = state / "update.json"
    try:
        _plain(path)
        if reader is None:
            with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("not a plain file")
                raw = stream.read()
        else:
            raw = reader(path)
        if written is not None and raw == written[0]:
            return written[1]
        return _validate(installation, json.loads(raw, object_pairs_hook=_unique_update_fields))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as exc:
        if isinstance(exc, UpdateError):
            raise
        raise UpdateError("current update record cannot be read") from exc


def mission_outcome(record):
    """Retained progress plus the digests used to recognize a retry."""
    edit = record["mission_edit"]
    kind = edit.get("kind")
    outcome = {"request_id": record["request_id"], "fleet": edit["fleet"],
               **({"kind": kind, "change": edit["change"]} if kind == "projects"
                  else {"kind": kind, "name": edit["name"]} if kind == "bot"
                  else {"kind": kind, "name": edit["lead"]} if kind == "lead"
                  else {"kind": kind, "name": edit["bot"]} if kind == "off"
                  else {"kind": kind, "target": edit["target"], "fields": sorted(edit["set"])} if kind == "settings"
                  else mission_target_fields(mission_target(edit))),
               "review": edit["review"], "phase": "refused" if record.get("mission_refused") else record["phase"]}
    if kind is None:
        # A mission receipt keeps its original key order, so its archive is unchanged.
        outcome["mission_digest"] = _digest(edit["mission"].encode())
    return {**outcome, "config_committed": record.get("config_committed", False),
            "dispatch": (record.get("job_dispatch") or {}).get("state"),
            "failed_stage": (record.get("stage_error") or {}).get("stage"),
            "health_errors": len(record.get("health_errors", {}))}


def mission_receipt(installation, fleet, request_id):
    """Look up one current or archived operation independently of the application."""
    if not _canonical_request_id(request_id):
        raise UpdateError("select the original mission request")
    current = read_update(installation)
    if current and current["request_id"] == request_id and (current.get("mission_edit") or {}).get("fleet") == fleet:
        return mission_outcome(current)
    archive = _plain(installation.data_root / "state" / "mission-operations" / (request_id + ".json"))
    if archive.is_file():
        kept = json.loads(archive.read_bytes())
        if isinstance(kept, dict) and kept.get("fleet") == fleet and kept.get("request_id") == request_id:
            return kept
    return None


def public_mission_outcome(kept):
    return {key: kept[key] for key in ("request_id", "fleet", "target", "kind", "change", "fields", "name", "phase", "config_committed",
                                      "dispatch", "failed_stage", "health_errors") if key in kept}


def _notice_incomplete(record):
    """Only a request with an ``update_intent`` owns this last, separately acknowledged effect.

    For every other update the notice is a remark on the record, and the next update tries again.
    A record that an earlier version marked without an intent is read the same way.
    """
    if not (record and record.get("update_intent") and record.get("notice_recovery") and record["phase"] == "done"
            and "restart_notice" in record and record.get("config_committed") and record.get("health_errors") == {}):
        return False
    notice = record.get("restart_notice") or {}
    return notice.get("job") != ("in place" if notice.get("on") else "off")


def healthy_done(record):
    """A finished update that ended cleanly: done, out of maintenance, its configuration
    committed, no health error and no stage error. Reads only the record it is given."""
    return (isinstance(record, dict) and record.get("phase") == "done"
            and type(record.get("health_errors")) is dict and not record["health_errors"]
            and record.get("maintenance") is False and record.get("config_committed") is True
            and record.get("stage_error") is None and not _notice_incomplete(record))


def lead_unit(record, team, manager):
    """The unit of the bot `manager` of team `team`, once this update has started it and seen it ready itself; else None.

    That is what its row says when its restore is done with no error, it holds the readiness mark that this update
    set right before its start, and nothing on the row says otherwise: no outcome of another kind (somebody else
    started it since, it was left out, it stays paused or stopped) and no stop that was asked for. None too when the
    record has not exactly one such bot. Reads only the record it is given."""
    rows = record.get("consumers") if isinstance(record, dict) else None
    if not isinstance(rows, dict) or not isinstance(manager, str) or not manager:
        return None
    found = []
    for key, item in rows.items():
        intent = item.get("intent") if isinstance(item, dict) else None
        declaration = intent.get("declaration") if isinstance(intent, dict) else None
        if (isinstance(declaration, dict) and intent.get("bot_binding")
                and (declaration.get("fleet"), declaration.get("bot")) == (team, manager)):
            found.append((key, item))
    if len(found) != 1:
        return None
    key, item = found[0]
    fence = item.get("readiness")
    proven = (item.get("restore") == "done" and "restore_error" not in item and not item.get("outcome")
              and not item.get("stop_asked") and item["intent"].get("disposition") == "running"
              and isinstance(fence, dict) and bool(fence.get("token")))
    return key if proven else None


def lead_proven(record, team, manager):
    """Whether this update has brought the lead of a team up, by the record's own rows, while other units may still be
    on their way: the configuration is committed and out of maintenance, the update restores or is done, no stage
    failed, no unit failed to come back, and the lead's own row says that this update started it and saw it ready
    (`lead_unit`). Weaker than `healthy_done`, and only the early pass of a team start's finish goes by it
    (`host_owner_setup._team_finished`). The record's `lead_ready` is a cue for whoever waits, never this proof."""
    rows = record.get("consumers") if isinstance(record, dict) else None
    return (isinstance(rows, dict) and record.get("phase") in ("restore", "done")
            and record.get("maintenance") is False and record.get("config_committed") is True
            and record.get("stage_error") is None and not record.get("health_errors")
            and all(isinstance(item, dict) and "restore_error" not in item for item in rows.values())
            and lead_unit(record, team, manager) is not None)


def _legacy_notice_failed(record):
    """An ordinary completed job can retry just its recorded final effect by request ID."""
    return (healthy_done(record) and not record.get("update_intent") and bool(record.get("job_dispatch"))
            and str((record.get("restart_notice") or {}).get("job", "")).startswith("failed: "))


def settled_update(record):
    """Whether the computer is as its last clean update left it: ``record`` is ``healthy_done``, or a
    mission or project change that was refused before it changed anything, prepared over a record that
    was itself settled at the installed revision (``settled_before``). A refused change without that
    mark is not settled: it says nothing about the record it replaced. The stage that refused it,
    ``render`` or ``prepare``, or ``quiesce`` before its first stop, keeps its reason as the record's
    stage error; any other is not settled."""
    if healthy_done(record):
        return True
    if not isinstance(record, dict):
        return False
    error = record.get("stage_error")
    return (record.get("mission_refused") is True and record.get("settled_before") is True
            and record.get("phase") == "done" and record.get("maintenance") is False
            and record.get("health_errors") == {}
            and (error is None or isinstance(error, dict) and error.get("stage") in {"render", "prepare", "quiesce"}))


def ended_update(record):
    """What stays of an update once the next one begins: its versions, when it began to stop the bots, when its run ended
    (epoch seconds, None when not on record), and how. Read from the record alone, also for the update still on record."""
    coverage, outcome, dispatch = (value if isinstance(value, dict) else {} for value in map(
        record.get, ("coverage", "job_outcome", "job_dispatch")))
    fenced = coverage.get("fenced") if coverage.get("request_id") == record["request_id"] else None
    started = fenced.get("at") if isinstance(fenced, dict) else None
    done = record["phase"] == "done"
    ended = outcome.get("at") if done and outcome.get("attempt") == dispatch.get("attempt") else None
    return {"request_id": record["request_id"], "from": record["before"], "to": record["target"],
            "started": started if type(started) is int else None, "ended": ended if type(ended) is int else None,
            "result": ("refused" if record.get("mission_refused") else "unfinished" if not done
                       else "finished" if healthy_done(record) else "finished with errors")}


#: The parts of the record that can be large. No check of `UpdateStore.save` compares one with the record on disk.
_LARGE = {"candidate_config", "consumers", "publication", "stays"}


class UpdateStore:
    """One process lock and current operation; native proof belongs to its caller."""
    def __init__(self, installation, *, wait=False):
        self.wait = wait
        self.installation = installation
        self.root = installation.data_root
        self.state = _plain(installation.data_root / "state")
        self.work = _plain(self.state / "update-work")
        self._fd = None
        self._runner_entry = None
        self._written = None

    def __enter__(self):
        self.state.mkdir(parents=True, exist_ok=True)
        try:
            self._fd = os.open(self.state / "update.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            self._take()
        except OSError as exc:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            if isinstance(exc, BlockingIOError):
                raise UpdateBusyError("another update is running and owns the process lock") from exc
            raise UpdateError("update process lock is unavailable") from exc
        return self

    def _take(self):
        """Somebody who only looks whether an update runs holds the lock for an instant (``installation._swap_under_way``),
        so one try more tells that from another update."""
        for left in reversed(range(1 if self.wait else 5)):
            try:
                return fcntl.flock(self._fd, fcntl.LOCK_EX | (0 if self.wait else fcntl.LOCK_NB))
            except BlockingIOError:
                if not left:
                    raise
                time.sleep(0.02)

    def __exit__(self, *_):
        self._written = None
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def load(self):
        return read_update(self.installation)

    def _assert_locked(self):
        if self._fd is None:
            raise UpdateError("current update process lock is required")

    def save(self, record):
        """Persist application-owned progress; frozen consent cannot be replaced."""
        self._assert_locked()
        _validate(self.installation, record)
        # A run saves hundreds of times. When the file holds what this lock wrote last, `current` lacks only `_LARGE`.
        current = read_update(self.installation, written=self._written)
        if (current is not None and current["phase"] == "done" and record["phase"] == "prepare"
                and (current.get("health_errors") or _notice_incomplete(current))):
            raise UpdateError("prior consumer health/unknown-effect evidence must be reconciled")
        if current is not None and not (current["phase"] == "done" and record["phase"] == "prepare"):
            if ("promotion" in current and "promotion" not in record
                    or current.get("finalized", True) and current.get("promotion") != record.get("promotion")):
                raise UpdateError("frozen promotion policy or approval changed")
            if (current.get("update_intent") and current.get("awaiting_review")
                    and not record.get("awaiting_review") and not record.get("finalized")):
                # A withdrawn grant or changed input burns this request's approval,
                # even when the old file later reappears byte for byte.
                record["declined_render"] = current["awaiting_review"]
            if current.get("declined_render") and current["declined_render"] != record.get("declined_render"):
                raise UpdateError("frozen promotion refusal changed")
            if any(current.get(key) != record.get(key) for key in ("mission_edit", "settled_before")):
                raise UpdateError("frozen mission edit changed")
            if (current.get("conversion_scope") != record.get("conversion_scope")
                    or current.get("initialization_scope") != record.get("initialization_scope")
                    or current.get("addition_scope") != record.get("addition_scope")
                    or "initialize" in current and current["initialize"] != record.get("initialize")):
                raise UpdateError("frozen initialization intent changed")
            for key in ("request_id", "before", "target", "update_intent", "publication_basis", "source_receipt", "require_clean"):
                if current.get(key) != record.get(key):
                    raise UpdateError("frozen update intent changed")
            if current.get("finalized", True):
                if (current.get("notice_recovery") != record.get("notice_recovery")
                        or not record.get("finalized", True) or any(current[key] != record[key]
                        for key in ("config_fingerprint", "scope"))):
                    raise UpdateError("frozen update consent changed")
            elif record.get("finalized", True) and (current["phase"] != "prepare" or record["phase"] != "prepare"):
                raise UpdateError("update consent can only finalize during preparation")
            for key in ("path", "before", "target"):
                if current["dependencies"][key] != record["dependencies"][key]:
                    raise UpdateError("frozen dependency intent changed")
            _save_progress(current, record, self._runner_entry)
        if current and current.get("mission_edit") and current["request_id"] != record["request_id"]:
            history = _plain(self.state / "mission-operations")
            history.mkdir(mode=0o700, exist_ok=True)
            _write(_plain(history / (current["request_id"] + ".json")), json.dumps(mission_outcome(current)).encode())
        if current and current["request_id"] != record["request_id"] and not current.get("mission_refused"):
            # The record goes now, and with it when this update was at work (#2811).
            ended = _plain(self.state / "ended-updates")
            ended.mkdir(mode=0o700, exist_ok=True)
            _write(_plain(ended / (current["request_id"] + ".json")), json.dumps(ended_update(current)).encode())
        # Compact separators: lib-common.sh's bot_planned_restart matches "request_id":"…" and "phase":"done".
        content = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        kept = self._kept(content, record)
        _write(self.state / "update.json", content)
        self._written = kept

    def _kept(self, content, record):
        """What the next save needs of these bytes: the rest of the record as a read of the file would give it, or
        None when that read would refuse it."""
        rest = json.dumps({key: value for key, value in record.items() if key not in _LARGE}, sort_keys=True)
        try:
            return content, _validate(self.installation, json.loads(rest, object_pairs_hook=_unique_update_fields))
        except (ValueError, UpdateError):
            return None

    def prepare(self, target_commit, *, config_fingerprint, scope, request_id,
                lock_path="requirements-runtime.lock"):
        """Freeze target then finalize exact render/scope; compatible existing API."""
        self.prepare_target(target_commit, request_id=request_id, lock_path=lock_path)
        return self.finalize_prepare(config_fingerprint=config_fingerprint, scope=scope)

    def prepare_target(self, target_commit, *, request_id, lock_path="requirements-runtime.lock",
                       initialization_scope=None, conversion_scope=None, addition_scope=None, mission_edit=None,
                       settled_before=True, update_intent=None, source_receipt=None, require_clean=False):
        """Freeze Git/dependency inputs before candidate environment and rendering.

        ``settled_before=False``: the caller read the record this one replaces as not settled, before it
        cleaned up after it. It can only take the mission edit's ``settled_before`` mark away."""
        self._assert_locked()
        current = self.load()
        if sum(scope is not None for scope in (initialization_scope, conversion_scope, addition_scope, mission_edit)) > 1:
            raise UpdateError("first install, sealed conversion, team addition and mission edit are distinct scopes")
        conversion_scope = _conversion_scope(conversion_scope) if conversion_scope is not None else None
        addition_scope = _addition_scope(addition_scope) if addition_scope is not None else None
        initialization_scope = (_initialization_scope(initialization_scope)
                                if initialization_scope is not None else None)
        if current is not None and initialization_scope is not None:
            _check_initialization_intent(current, initialization_scope)
        if current is not None and current["phase"] == "done" and (current.get("health_errors") or _notice_incomplete(current)):
            raise UpdateError("previous committed update retains consumer health/unknown-effect evidence; reconcile it before another target")
        if current is not None and current["phase"] != "done":
            if (current["target"], current["request_id"]) != (target_commit, request_id):
                raise UpdateError("current operation differs; continue it before preparing another")
            return current
        if current is not None:
            cleanup_candidate(self)
        if not isinstance(target_commit, str) or not _COMMIT.fullmatch(target_commit):
            raise UpdateError("target must be a frozen full Git commit")
        before = _head(self.installation)
        _require_fast_forward(self.installation, before, target_commit)
        if lock_path != "requirements-runtime.lock":
            raise UpdateError("use the tracked requirements-runtime.lock")
        old_lock = _lock_bytes(self.installation, before, lock_path)
        new_lock = _lock_bytes(self.installation, target_commit, lock_path)
        record = {"schema": 1, "installation": str(self.installation.directory),
                  "data_root": str(self.installation.data_root), "request_id": request_id,
                  "before": before, "target": target_commit, "config_fingerprint": None,
                  "finalized": False, "scope": {}, "quiet": {}, "phase": "prepare", "maintenance": False,
                  "git_complete": False,
                  "dependencies": {"path": lock_path, "before": _digest(old_lock), "target": _digest(new_lock),
                                   "prepared": old_lock == new_lock, "receipt_sha256": None}}
        if current:
            basis = (current.get("retired_basis") if current.get("config_committed") else current.get("publication_basis"))
            if basis is not None:
                record["publication_basis"] = basis
        if update_intent is not None:
            if not record.get("publication_basis"):
                raise UpdateError("published settings unknown: missing committed render proof")
            record["update_intent"] = update_intent
            record["source_receipt"] = source_receipt
        if require_clean:
            record["require_clean"] = True
        if _promotion_required(self.installation, current):
            if initialization_scope is not None:
                raise UpdateError("finish initial installation before enrolling in canary approval")
            record["promotion"] = None
        if mission_edit is not None:
            record["mission_edit"] = mission_edit
            # This record replaces ``current``: keep whether it was settled here (``settled_update``).
            record["settled_before"] = (settled_before is True and settled_update(current)
                                        and current["target"] == before)
        if conversion_scope is not None:
            record["conversion_scope"] = conversion_scope
        if initialization_scope is not None:
            record["initialization_scope"] = initialization_scope
        if addition_scope is not None:
            record["addition_scope"] = addition_scope
        _validate(self.installation, record)
        self.work.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write(self.work / "dependencies-before.lock", old_lock)
        _write(self.work / "dependencies-target.lock", new_lock)
        self.save(record)
        return record

    def finalize_prepare(self, *, config_fingerprint, scope, check_review_inputs=None, settings_review=None,
                         review_activity=None):
        """Bind reviewed render/scope once; dependencies alone never authorize stop."""
        self._assert_locked()
        record = self.load()
        if record is None:
            raise UpdateError("update target has not been prepared")
        if record.get("finalized", True):
            if (record["config_fingerprint"], record["scope"]) != (config_fingerprint, scope):
                raise UpdateError("current frozen update consent differs")
            return record
        if record["phase"] != "prepare" or not _SHA.fullmatch(config_fingerprint) or not isinstance(scope, dict):
            raise UpdateError("exact render/scope must finalize during preparation")
        intent = record.get("update_intent")
        if intent:
            if record.get("candidate_render") != config_fingerprint or check_review_inputs is None:
                raise UpdateError("the selected update needs a fresh check of the retained render")
            try:
                _source_receipt(self.installation, expected=record["source_receipt"])
            except SourceChanged:
                if record.get("awaiting_review"):
                    _decline_promotion(self, record)
                raise
            record["service_order"] = list(scope)
            if intent == "settings" and settings_review is not None:
                record["settings_review"] = settings_review
            if review_activity is not None:
                record["review_activity"] = review_activity
            effects = _review_effects(record, config_fingerprint, scope)
            if record.get("awaiting_review") and record.get("review_effects") != effects:
                _decline_promotion(self, self.load())
            record["review_effects"] = effects
            if intent == "settings" and record.get("settings_confirmation") != effects:
                if _promotion_required(self.installation, record):
                    record["promotion"] = None
                if settings_review is not None and not _settings_changed(settings_review):
                    check_review_inputs(final=True)
                record["awaiting_review"] = config_fingerprint
                self.save(record)
                raise UpdateError("explicit settings review required for the retained render")
        if _promotion_required(self.installation, record):
            if record.get("initialization_scope") is not None:
                raise UpdateError("finish initial installation before enrolling in canary approval")
            newly_enrolled = "promotion" not in record
            record["promotion"] = None
            if record.get("candidate_render") != config_fingerprint:
                raise UpdateError("canary approval requires the exact retained render")
            # Only a render that passed application preflight may wait for review.
            # Bind the approval and the frozen consent in the same atomic write.
            if newly_enrolled or record.get("awaiting_review") != config_fingerprint:
                record["awaiting_review"] = config_fingerprint
                self.save(record)
                raise UpdateError("canary approval required for the retained render")
            decision = _held_decision(self, record)
            if not _matches_render(decision, record, config_fingerprint):
                raise UpdateError("canary approval differs from the pending request or render")
            if check_review_inputs is None:
                raise UpdateError("canary approval requires a fresh check of the held inputs")
            # The hold may have outlived the prepared wheel cache. Leave a
            # failed recheck unconsented so the operator can still decline.
            self.verify_dependencies()
            check_review_inputs(final=True)
            if _held_decision(self, record) != decision:
                raise UpdateError("canary approval changed during preparation; review the held render again")
            record["promotion"] = decision
            del record["awaiting_review"]
        elif intent:
            self.verify_dependencies()
            check_review_inputs(final=True)
            if _promotion_required(self.installation, record):
                record.update(promotion=None, awaiting_review=config_fingerprint)
                self.save(record)
                raise UpdateError("canary approval now required")
            record.pop("awaiting_review", None)
        if intent and "restart_notice" in record:
            record["notice_recovery"] = True
        record.update(config_fingerprint=config_fingerprint, scope=deepcopy(scope), finalized=True)
        self.save(record)
        return record

    @classmethod
    def from_parent(cls, installation, *, fd, parent_pid, request_id):
        """Use only the calling parent's inherited locked open description."""
        if os.getppid() != parent_pid or type(fd) is not int or fd < 3:
            raise UpdateError("application stage does not belong to the updater parent")
        store = cls(installation)
        _verify_inherited_lock(store.state / "update.lock", fd)
        store._fd = fd
        record = store.load()
        if record is None or record["request_id"] != request_id:
            raise UpdateError("application stage request differs from its parent operation")
        store._runner_entry = _entry_identity(record)
        return store

    def _dependency_inputs(self, record):
        for name in ("before", "target"):
            path = _plain(self.work / f"dependencies-{name}.lock")
            if _digest(path.read_bytes()) != record["dependencies"][name]:
                raise UpdateError("frozen dependency input changed")

    def _dependency_run(self, arguments):
        policy = _installation_policy()
        environment = policy.managed_browser_environment(self.installation)
        if environment is None:
            return run_dependency_command(arguments)
        arguments = [str(value) for value in arguments]
        if "pip" in arguments:
            position = arguments.index("pip") + 1
            arguments[position:position] = ["--cert", environment["SSL_CERT_FILE"]]
        return run_dependency_command(arguments, _managed_environment=environment)

    def _dependency_inventory(self, directory):
        directory = _plain(directory)
        inventory = {}
        for path in sorted(directory.iterdir()):
            if path.is_symlink() or not path.is_file() or path.suffix != ".whl":
                raise UpdateError("dependency cache must contain only plain binary wheels")
            inventory[path.name] = _digest(path.read_bytes())
        if not inventory:
            raise UpdateError("dependency wheel cache is empty")
        return inventory

    def _dependency_binding(self, record, interpreter):
        interpreter = _plain(Path(interpreter))
        profile = _installation_policy().managed_browser_runtime(self.installation)
        if profile is not None and interpreter != profile.python:
            raise UpdateError("dependency rebuild requires the exact managed Darwin Python")
        if (not interpreter.is_file() or not os.access(interpreter, os.X_OK)
                or interpreter.is_relative_to(self.installation.source)
                or interpreter.is_relative_to(self.installation.environment)):
            raise UpdateError("dependency rebuild requires an independent host Python")
        runtime = self._dependency_run([interpreter, "-I", "-c",
            "import json,sys,sysconfig; print(json.dumps([sys.version,sysconfig.get_platform(),sys.implementation.cache_tag]))"])
        return {"request_id": record["request_id"], "installation": record["installation"],
                "data_root": record["data_root"], "target": record["target"],
                "interpreter": str(interpreter), "python_sha256": _digest(interpreter.read_bytes()),
                "runtime_sha256": _digest(runtime)}

    def verify_dependencies(self):
        """Recheck request/runtime-bound immutable inputs before quieting consumers."""
        self._assert_locked()
        record = self.load()
        if record is None:
            raise UpdateError("current dependency operation is unavailable")
        self._dependency_inputs(record)
        dependencies = record["dependencies"]
        if dependencies["before"] == dependencies["target"]:
            return record
        proof = dependencies.get("proof")
        if not dependencies["prepared"] or type(proof) is not dict:
            raise UpdateError("changed dependencies lack installability proof")
        try:
            binding = self._dependency_binding(record, proof["binding"]["interpreter"])
            inventories = {name: self._dependency_inventory(self.work / f"wheels-{name}")
                           for name in ("before", "target")}
            expected = {"binding": binding, "wheels": inventories}
            if (proof != expected or dependencies["receipt_sha256"] !=
                    _digest(json.dumps(expected, sort_keys=True).encode())):
                raise UpdateError("dependency proof or cached immutable inputs changed")
        except (KeyError, TypeError, OSError) as exc:
            raise UpdateError("dependency proof or cache is unavailable") from exc
        return record

    def prepare_dependencies(self, *, interpreter):
        """Download hashed wheels and prove dependency installability before downtime.

        This proves dependencies only, never candidate application validation.
        Both frozen sets remain available for explicit compatible recovery.
        """
        self._assert_locked()
        record = self.load()
        if record is None or record["phase"] != "prepare" or record["maintenance"]:
            raise UpdateError("dependencies must be prepared before quiescence")
        self._dependency_inputs(record)
        dependencies = record["dependencies"]
        if dependencies["before"] == dependencies["target"]:
            return record  # No interpreter observation, download, or installation.
        if dependencies["prepared"]:
            return self.verify_dependencies()
        binding = self._dependency_binding(record, interpreter)
        python = Path(binding["interpreter"])
        inventories = {}
        for name in ("before", "target"):
            check = _plain(self.work / "dependency-check")
            self._dependency_run([python, "-I", "-m", "venv", "--clear", check])
            cache = _plain(self.work / f"wheels-{name}")
            cache.mkdir(mode=0o700, exist_ok=True)
            self._dependency_run([check / "bin/python", "-I", "-m", "pip", "--isolated", "download",
                "--disable-pip-version-check", "--only-binary=:all:", "--require-hashes",
                "--no-deps", "--dest", cache, "-r", self.work / f"dependencies-{name}.lock"])
            inventories[name] = self._dependency_inventory(cache)
            self._install_dependencies(check / "bin/python", name)
        dependencies["proof"] = {"binding": binding, "wheels": inventories}
        dependencies["receipt_sha256"] = _digest(json.dumps(dependencies["proof"], sort_keys=True).encode())
        dependencies["prepared"] = True
        self.save(record)
        return self.verify_dependencies()

    def _install_dependencies(self, python, name):
        install_locked_dependencies(python, self.work / f"dependencies-{name}.lock",
                                    self.work / f"wheels-{name}", runner=self._dependency_run)

    def cutover_environment(self):
        """Offline, repeatable rebuild at the final path; imports no application code."""
        self._assert_locked()
        record = self.load()
        if (record is None or record["phase"] != "environment" or not record["maintenance"]
                or not record["git_complete"]):
            raise UpdateError("environment rebuild requires completed Git cutover under maintenance")
        _require_quiet(record)
        record = self.verify_dependencies()
        if _head(self.installation) != record["target"]:
            raise UpdateError("environment rebuild requires the frozen target checkout")
        dependencies = record["dependencies"]
        if dependencies["before"] != dependencies["target"]:
            environment = _plain(self.installation.environment)
            python = dependencies["proof"]["binding"]["interpreter"]
            self._dependency_run([python, "-I", "-m", "venv", "--clear", environment])
            self._install_dependencies(environment / "bin/python", "target")
        dependencies["environment_complete"] = True
        self.save(record)

    def begin_cutover(self):
        """Called immediately after the native owner re-observes every frozen consumer quiet."""
        self._assert_locked()
        record = self.load()
        if record is None or record["phase"] not in {"quiesce", "git"}:
            raise UpdateError("cutover requires the current quiesce phase")
        if not record.get("finalized", True):
            raise UpdateError("update consent is not finalized")
        _require_quiet(record)
        if not record["dependencies"]["prepared"]:
            raise UpdateError("changed dependencies have not been prepared and validated")
        self.verify_dependencies()
        record.update(phase="git", maintenance=True)
        self.save(record)

    def cutover_git(self):
        """Resume by actual HEAD; never reset, stash, clean, or replay an unknown native request."""
        self._assert_locked()
        record = self.load()
        if record is None or record["phase"] != "git" or not record["maintenance"]:
            raise UpdateError("Git cutover lacks the current maintenance phase")
        _require_quiet(record)
        if not record["dependencies"]["prepared"]:
            raise UpdateError("changed dependencies have not been prepared and validated")
        self.verify_dependencies()
        actual = _head(self.installation)
        if actual == record["before"] and actual != record["target"]:
            _refuse_a_locked_index(self.installation)
            _git(self.installation, "-c", "merge.autoStash=false", "-c", "submodule.recurse=false",
                 "merge", "--ff-only", "--no-edit", "--no-stat", record["target"])
            actual = _head(self.installation)
        if actual != record["target"]:
            raise UpdateError("actual Git HEAD differs from both frozen before and target; inspect without resetting")
        record["git_complete"] = True
        self.save(record)


def _verify_inherited_lock(path, fd):
    path = _plain(path)
    linked, opened = path.lstat(), os.fstat(fd)
    if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid()
            or (linked.st_dev, linked.st_ino) != (opened.st_dev, opened.st_ino)):
        raise UpdateError("inherited update/runtime lock differs from its recorded file")
    # A separate open description must not be able to take EX. Closing this
    # probe never unlocks the inherited parent's open description.
    probe = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise UpdateError("inherited lock is not held by its coordinator")
    finally:
        os.close(probe)
    os.set_inheritable(fd, False)


#: Seconds a stage process may run without getting through a unit, or, in a stage with
#: no units, at all. The longest honest step is a bot's 900 s capture wait (#2734).
_STAGE_TIMEOUT = 1200
#: What the look for something to do may take, which searches for the bots' sessions for up to a minute. After it the
#: update goes on.
_LOOK_TIMEOUT = 300
#: Seconds between looks at the record while a stage runs.
_STAGE_POLL = 5
#: The stages that work through units, and the progress field a finished one sets.
_STAGE_UNITS = {"quiesce": "stop", "restore": "restore"}
_STAGES = {"authorize", "retire-render", "render", "connectors", "prepare", "conversion-check", "check-inputs",
           "quiesce", "quiet", "publish", "restore"}
_MISSION_CONFLICT_EXIT = 8
_LEVEL_UNOPENED_EXIT = 9  # config_plan.LevelUnopened: a `.env` file that no bot could start with


def _interruption(exc, stage):
    """Why a stage process ended without a result: the retained record's detail (#2702).

    A refusal keeps the stage's own last words. An interruption has none of its
    own, so its cause comes last, after whatever the process wrote before it
    stopped, in the same 2000 characters.
    """
    if isinstance(exc, subprocess.TimeoutExpired):
        waited = "no unit finished" if stage in _STAGE_UNITS else "no result"
        cause = f"interrupted: {waited} within {exc.timeout:g} s; the stage process was stopped"
        output = exc.stderr or b""
    else:
        cause = f"interrupted: the stage process could not run: {exc}"
        output = b""
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    output = output.strip()
    return output[-(2000 - len(cause) - 1):] + "\n" + cause if output else cause


def _needs_package_reader(record):
    """The request's frozen support determines which updater can resume it."""
    quiet = record.get("quiet_support") or {}
    return "__init__.py" in (record.get("job_support") or quiet.get("standalone", {}))


# A stage's refusal prints its first line only, cut to 1,000 characters, and
# exits 6 (#2945). An inventory refusal can end with a native tool's whole
# stderr; printed whole, as a traceback, its last line is what the record's
# reader and the job's notice took for the cause. Any other exception keeps its
# traceback. The cut is written out here, not imported, because the stage may
# run a source of another version.
def _stage_import(*, retain=False):
    return f"""import pathlib,sys
source=pathlib.Path(sys.argv[1]); sys.path.insert(0,str(source))
import claudlobby
if pathlib.Path(claudlobby.__file__).resolve()!=source/'claudlobby/__init__.py':
    raise SystemExit('application stage package differs from explicit source')
from claudlobby import update_entry
if pathlib.Path(update_entry.__file__).resolve()!=source/'claudlobby/update_entry.py':
    raise SystemExit('application stage entry differs from explicit source')
try:
    # Only a rollback with package support needs the existing updater.
    # A later flat request installs its own reader before recording completion.
    if {retain} and (source/'claudlobby/installation.py').is_file():
        from claudlobby import update_operation
        update_operation.install_updater=lambda installation, *, interpreter: None
    code=update_entry.main(sys.argv[2:])
except (OSError,ValueError,RuntimeError) as exc:
    line=(str(exc).strip().splitlines() or [''])[0]
    print((line[:997]+'...' if len(line)>1000 else line) or type(exc).__name__,file=sys.stderr)
    code=8 if isinstance(exc,getattr(update_entry,'MissionConflict',())) else 6
    code=9 if isinstance(exc,getattr(sys.modules.get('claudlobby.config_plan'),'LevelUnopened',())) else code
raise SystemExit(code)
"""


_STAGE_IMPORT = _stage_import()


def _finished_units(store, stage):
    """How many units the record says this stage is through with; 0 while it cannot be read as units (#2734).

    A record that cannot be read is no news, and never stops a stage by itself.
    """
    try:
        record = store.load()
    except UpdateError:
        return 0
    if stage == "connectors":
        return sum(said not in ("waiting", "installing") for said in (record["connectors"] or {}).values())
    return _units_through(record, stage)


def _waits_for_every_bot(store):
    """Whether the update is at its wait for every bot, before the first stop, and within that wait's own limit."""
    try:
        record = store.load()
        wait = record["runner_progress"]["wait"]
        return (wait["reason"] == "native_idle" and not stops_begun(record)
                and time.monotonic() < wait["started"]["monotonic"] + wait["limit_s"])
    except (UpdateError, KeyError, TypeError):
        return False


def _say(line):
    """Tell whoever ran the update. A reader that is gone, such as a closed terminal, ends nothing."""
    with suppress(OSError, ValueError):
        print(line, file=sys.stderr, flush=True)


def _tell_copies(store):
    """Say on the terminal what the connectors stage is at, once it knows; returns whether it was said."""
    try:
        rows = store.load()["connectors"] or {}
    except UpdateError:
        return False
    left = sum(said in ("waiting", "installing") for said in rows.values())
    if left:
        _say(f"update: connector copies still to install: {left}; every bot keeps running")
    return left > 0


#: Without a credential a bot does not work, so its warnings are said first.
_CREDENTIAL_WARNINGS = {"env-unset": 0, "env-empty": 1, "env-not-text": 2}
_WARNING_LINES, _WARNING_BOTS = 10, 4


def _warnings(rows):
    """A record's warnings of the configuration check (`ValidationReport.without_text`), or None for
    anything else: a list kept by another version, or a damaged one."""
    def text(said):
        return isinstance(said, str) and said != "" and said.isprintable()
    if isinstance(rows, list) and all(
            isinstance(row, dict) and all(text(row.get(name)) for name in ("category", "meaning", "team"))
            and "key" in row and (row["key"] is None or text(row["key"]))
            and isinstance(row.get("bots"), list) and all(map(text, row["bots"])) for row in rows):
        return rows


def _read_warnings(rows):
    """The command that shows these warnings with their texts."""
    teams = sorted({row["team"] for row in rows})
    if len(teams) == 1:
        return f"claudlobby --fleet {teams[0]} config validate"
    return f"claudlobby --fleet TEAM config validate, with TEAM as {', '.join(teams[:-1])} or {teams[-1]}"


def _warning_line(cause, bots):
    """One cause on one line: whom it reaches, the variable it is about, and what it means."""
    team, category, key, meaning, _ = cause
    named = list(dict.fromkeys(filter(None, bots)))
    more = []
    if len(named) > 1:
        rest = len(named) - _WARNING_BOTS
        more.append(", ".join(named[:_WARNING_BOTS]) + (f" and {rest} more" if rest > 0 else ""))
    if len(bots) > max(len(named), 1):
        more.append(f"{len(bots)} times")
    return "".join((f"  [{category}] ", f"{team}/{named[0]}" if len(named) == 1 else team, ": ",
                    f"{key}: " if key else "", meaning, f" ({'; '.join(more)})" if more else ""))


def warning_lines(rows, before):
    """What a prepared update says of its warnings `rows` (#2153): one line for each cause that the update
    `before` it did not have, and the number of all. Without a list from before, every cause gets its line."""
    rows, before = _warnings(rows), _warnings(before)
    if not rows:
        return []
    known, causes, new = {}, {}, 0
    for row in before or ():
        for bot in row["bots"] or [None]:
            one = row["team"], row["category"], row["key"], bot
            known[one] = known.get(one, 0) + 1
    for row in rows:
        fresh = []
        for bot in row["bots"] or [None]:
            one = row["team"], row["category"], row["key"], bot
            if known.get(one):
                known[one] -= 1
            else:
                fresh.append(bot)
        if fresh:
            new += 1
            cause = row["team"], row["category"], row["key"], row["meaning"], row["bots"] != []
            causes.setdefault(cause, []).extend(fresh)
    single = len(rows) == 1
    said = f"update: the check of the configuration has {len(rows)} warning{'' if single else 's'}"
    them, read = "it" if single else "them", _read_warnings(rows)
    if not new:
        return [f"{said}, {'and it is not' if single else 'none of them'} new since the last update. "
                f"To read {them}: {read}"]
    if before is not None:
        said += f", {'and it is' if single else f'{new} of them'} new since the last update"
        them = "it" if single else "them all"
    shown = sorted(causes, key=lambda cause: _CREDENTIAL_WARNINGS.get(cause[1], len(_CREDENTIAL_WARNINGS)))
    left = len(shown) - _WARNING_LINES
    return [f"{said}. {'It does not stop' if single else 'None of them stops'} this update.",
            *(_warning_line(cause, causes[cause]) for cause in shown[:_WARNING_LINES]),
            *([f"  and {left} more"] if left > 0 else []), f"To read {them} in full: {read}"]


def _tell_warnings(store):
    """Say on the terminal what the check of the configuration warned about, while every bot still runs.
    No warning stops an update, and neither does a list that cannot be read. A list counts as the one from
    before only once it was said: the update that installed these lines kept one that nobody saw."""
    record = store.load()
    if _warnings(record.get("render_warnings")) is None:
        return
    try:
        before = json.loads(replaced_record(store, record["request_id"]).read_bytes())
    except (OSError, ValueError):
        before = None
    said = isinstance(before, dict) and before.get("warnings_said") is True
    for line in warning_lines(record["render_warnings"], before.get("render_warnings") if said else None):
        _say(line)
    record["warnings_said"] = True
    store.save(record)


def _unit_done(row, field):
    return isinstance(row, dict) and row.get(field) == "done" and "restore_error" not in row


def _unit_progress(record, stage):
    consumers = record.get("consumers") if record is not None else None
    field = _STAGE_UNITS.get(stage)
    if not field or not isinstance(consumers, dict) or not consumers:
        return None
    done = sum(_unit_done(row, field) for row in consumers.values())
    return {"done": done, "total": len(consumers)}


def _entry_identity(record):
    facts = record.get("runner_progress")
    if facts is not None:
        return facts["request_id"], facts["attempt"], facts["entry_seq"]


def this_run(record):
    """What the restore marks each unit with that it has tried, back or not: the run at work (#2737).

    The record of an older coordinator can name no run. All its passes then share one mark, so that no schedule waits
    for ever.
    """
    return list(_entry_identity(record) or ())


def _units_through(record, stage):
    """How many units `stage` is through with. The stage's watch and the record's clock go by this. No count that a
    person sees does: there a unit that failed is not done.

    A restore is through with each unit that this run has tried: that unit's own wait has ended, and the next one is at
    work. Otherwise four bots that never report ready would end it before any timed job started, on every `continue`
    again (#2737). It is one mark a unit, so one that fails again and again counts once, and so does a restore that
    hangs in it.
    """
    consumers = record.get("consumers") if record is not None else None
    field = _STAGE_UNITS.get(stage)
    if not field or not isinstance(consumers, dict):
        return 0
    run = this_run(record)
    return sum(_unit_done(row, field) or stage == "restore" and isinstance(row, dict) and row.get("tried") == run
               for row in consumers.values())


def _point():
    return {"at": _epoch(), "monotonic": time.monotonic()}


def _active_schedule(key, intent):
    if intent.get("switch") == "off":
        return False  # the restore ends it, so no schedule waits for its return
    saved = intent.get("restore_native") or ""
    if key.endswith(".timer") or intent["manager"] == "Darwin" and intent["scheduled"]:
        return saved.endswith(" active") if intent["manager"] == "Linux" else " loaded " in saved
    return False


def _coverage_group(key, intent):
    if _active_schedule(key, intent):
        return "schedules"
    if intent.get("phase") == "ingest" and (intent.get("restore_native") or "").endswith(" active"):
        return "recorders"


def record_coverage(record, event, key=None):
    """First observations only, bounded by the frozen roster. Never used as native authority."""
    if event == "fenced":
        # The record save itself fences native admission, before dispatch.
        record["coverage"] = {"request_id": record["request_id"], "fenced": _point(), "units": {}}
        return
    coverage = record.get("coverage")
    facts = record.get("runner_progress")
    if (not isinstance(coverage, dict) or not isinstance(facts, dict) or "entered" not in facts
            or coverage.get("request_id") != record.get("request_id") or not isinstance(coverage.get("units"), dict)):
        return  # Older preparation or runner. Never synthesize the missing history.
    request, attempt, entry = _entry_identity(record)
    if request != record["request_id"] or attempt != record.get("job_dispatch", {}).get("attempt"):
        return
    events = coverage
    if key is not None:
        if not _coverage_group(key, record["consumers"][key]["intent"]):
            return
        events = coverage["units"].setdefault(key, {})
    if isinstance(events, dict) and event not in events:
        events[event] = dict(_point(), attempt=attempt, entry_seq=entry)
        return True


def _progress_stage(record):
    # A health reconciliation runs restore again without rewinding done.
    return "restore" if record["phase"] == "done" else record["phase"]


def _completed(record):
    return _units_through(record, _progress_stage(record))


def _runner_birth(pid, timeout):
    """Same-user process start, without reading argv or environment. Never gate the update on telemetry."""
    if type(pid) is not int or not 1 < pid < 2**31 or timeout <= 0:
        return None
    try:
        result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "pid=,uid=,lstart="],
                                capture_output=True, check=True, timeout=timeout, env={"LC_ALL": "C", "TZ": "UTC"})
        seen, uid, started = result.stdout.strip().split(None, 2)
        if (int(seen) == pid and int(uid) == os.getuid()
                and re.fullmatch(rb"[A-Za-z]{3} [A-Za-z]{3} +[0-9]{1,2} [0-9:]{8} [0-9]{4}", started)):
            return _digest(started)
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    return None


#: Which Git command, native call or stage a child of the updater's job is. No other part of its arguments is told.
_CHILD = {"git": re.compile(r"(?<!\S)(status|update-index|rev-parse|merge-base|merge|show|worktree|cat-file|fetch)(?!\S)"),
          "bash": re.compile(r"(?<!\S)(svc_\w+)(?!\S)"),
          "python": re.compile(r"(?<!\S)(?:-m (pip)|(" + "|".join(sorted(_STAGES)) + r"))(?!\S)")}


def _process_rows():
    """Every process here as pid: (parent, seconds since it started, program, whether it waits for the disk),
    or None when `ps` cannot say."""
    try:
        listed = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,etime=,stat=,comm="], capture_output=True, check=True,
                                timeout=10, env={"LC_ALL": "C"}).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None
    rows = {}
    for pid, parent, days, clock, state, program in re.findall(
            r"^ *(\d+) +(\d+) +(?:(-?\d+)-)?(-?\d+(?::-?\d+)*) +(\S+) +(.*)$", listed, re.MULTILINE):
        seconds = 0
        for part in clock.split(":"):
            seconds = seconds * 60 + int(part)
        # A wait that no signal ends: U on macOS, D on Linux.
        rows[int(pid)] = (int(parent), int(days or 0) * 86400 + seconds, Path(program.strip()).name,
                          state[0] in "UD")
    # A list without this process leaves others out too.
    return rows if os.getpid() in rows else None


def _child_name(pid, program):
    kind, found = "python" if program.lower().startswith("python") else program, None
    if kind in _CHILD:
        try:
            found = _CHILD[kind].search(subprocess.run(
                ["/bin/ps", "-ww", "-p", str(pid), "-o", "args="], capture_output=True, check=True,
                timeout=10).stdout.decode("utf-8", "replace"))
        except (OSError, subprocess.SubprocessError):
            pass
    word = next(filter(None, found.groups())) if found else None
    if kind == "python" and word:
        return word if word == "pip" else f"the {word} stage"
    return f"{program} {word}" if word else program


def _job_command(rows, job):
    """The command that process `job` waits for: (pid, seconds, name, whether it waits for the disk, whether to end
    it leaves nothing half done), or None. A stage that waits for Git is named with that Git, which is safe to end:
    a stage runs Git only to look. Any other wait of a stage can be the stop or the start of a service.
    """
    def oldest(parent):
        return max(((row[1], pid) for pid, row in rows.items() if row[0] == parent), default=(0, None))[1]

    pid = oldest(job)
    if pid is None:
        return None
    name = _child_name(pid, rows[pid][2])
    safe = name.removeprefix("git ") not in _GIT_WHOLE
    if name.startswith("the "):
        inner = oldest(pid)
        safe = inner is not None and rows[inner][2] == "git"
        if safe:
            pid, name = inner, f"{_child_name(inner, 'git')} in {name}"
    return pid, rows[pid][1], name, rows[pid][3], safe


def job_now(installation, record):
    """What only this moment can tell of the run `record` says has entered (#3529): {"running": ...} with what it
    runs, since when and whether it is safe to end, {"stopped": ...} when its process ended without a word, or {}.
    Saves nothing.
    """
    dispatch, facts = record.get("job_dispatch") or {}, record.get("runner_progress") or {}
    pid, entered = facts.get("pid"), facts.get("entered")
    if (dispatch.get("state") != "entered" or record.get("job_outcome")
            or record.get("stage_error") or type(pid) is not int or not isinstance(entered, dict)):
        return {}
    rows, now = _process_rows(), _point()
    if rows is None:
        return {}
    ran = now["monotonic"] - entered["monotonic"]
    gone = ran < 0 or pid not in rows  # a reboot restarts the monotonic clock
    if not gone and (facts.get("birth") is None or _runner_birth(pid, 10) != facts["birth"]):
        # Not proved to be the runner. Younger than the entry, it only reuses the number. Its age alone proves
        # nothing: on a Mac a clock that was set back makes the runner itself look younger.
        gone = rows[pid][1] + 2 < ran
        if not gone:
            return {}
    if gone:
        # A run saves its outcome before it ends, so a record still without one never gets it.
        return {"stopped": _ended_silently(record)} if _pending(record) and read_update(installation) == record else {}
    command, safe = _job_command(rows, pid), True
    message = (f"The updater's job is running, in {record['phase']}" if _pending(record)
               else "The update is done and the updater's job is cleaning up")
    if command:
        _, seconds, name, waits, safe = command
        message += f": {name}, since {_utc(now['at'] - seconds)}"
        if waits:  # what a person sees who has ended the run, and whose command has not gone yet
            message += (". That command is waiting for the disk. If you have ended this run, it stops as soon as "
                        "the disk answers")
    return {"running": {"message": message + ".", "can_end": safe}}


def _run_points(record):
    """Every moment the record holds of its last run."""
    facts = record["runner_progress"]
    points = [facts[name] for name in ("entered", "stage_started", "advanced", "unit") if name in facts]
    return points + [facts["wait"]["started"]] if facts.get("wait") else points


def _ended_silently(record):
    """`stopped` for a run whose process ended without saving an outcome: it was killed, or the computer went down."""
    ended = (f"at or after {_utc(max(point['at'] for point in _run_points(record)))}, without giving a reason: "
             "its process ended before it could save one"
             + (", and the computer has restarted since." if _restarted(record) else "."))
    return {"message": unhealthy_words(record, also=f"The last run stopped too, {ended}")
                       or f"The update stopped during {record['phase']}, {ended}" + _bring_back(record),
            "next": _continue_command(record)}


def _status_now(installation, record):
    """`job_now` for a status, which says the rest when this cannot be read."""
    try:
        return job_now(installation, record) if record is not None else {}
    except _READ_ERRORS:
        return {}


def _boot():
    """The ID of this start of the computer, or None where it can't be read."""
    try:
        said = (subprocess.run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], capture_output=True, text=True,
                               timeout=5, check=True, env={"LC_ALL": "C"}).stdout if sys.platform == "darwin" else
                Path("/proc/sys/kernel/random/boot_id").read_text())
        return str(uuid.UUID(said.strip()))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _restarted(record):
    """Whether the computer started anew since the last run of this update. False where either start can't be told."""
    before, now = (record.get("runner_progress") or {}).get("boot"), _boot()
    return before is not None and now is not None and before != now


def _cut_by_restart(record):
    """Whether the computer restarted while a run of this update was at work. A run that stops by itself saves how it
    ended. One that lost its power saved nothing, and one that a shutdown ended saved that SIGTERM did it, as it does
    when a person ends it that way."""
    return _restarted(record) and (not record.get("job_outcome") or record["runner_progress"].get("ended") == "SIGTERM")


def _turns_bots_away(record):
    """Whether the launcher refuses every start of a bot, whoever asks for it (`installation._check_maintenance`)."""
    return record.get("maintenance") is True or record["phase"] not in {"prepare", "commit", "restore", "done"}


def _begin_progress(record, *, entering):
    """Replace the current facts in the dispatch/entry save, retaining one error in history.

    The request, attempt, entry and phase on the enclosing object qualify every
    clock, wait and error in it. A new dispatch has no entered clock yet.
    """
    previous = record.get("runner_progress", {})
    prior = previous.get("prior_error")
    error = record.pop("stage_error", None)
    # An entry without an outcome was killed before it could save one.
    silent = "entered" in previous and not record.get("job_outcome")
    if error or silent or (record.get("job_outcome") or {}).get("result") in {"unfinished", "refused"}:
        prior = {key: previous.get(key) for key in ("request_id", "attempt", "entry_seq", "phase")}
        prior["stage"] = error.get("stage") if isinstance(error, dict) else None
    record.pop("runtime_wait", None)
    record.pop("job_outcome", None)
    for noted in ("changed_input", "waited_out", "looked"):  # the run looks again
        record.pop(noted, None)
    # A vanished session can skip the checkpoint altogether on re-entry.
    # Its old wait is over even then. Preserve the operation and any proof.
    for item in record.get("consumers", {}).values():
        if item.get("checkpoint_state") == "waiting_for_native_idle":
            item.pop("checkpoint_state")
    phase = record["phase"]
    facts = record["runner_progress"] = {
        "request_id": record["request_id"], "attempt": record["job_dispatch"]["attempt"],
        "entry_seq": previous.get("entry_seq", 0) + int(entering),
        "phase": phase, "prior_error": prior, "boot": _boot(),
    }
    if entering:
        facts["pid"] = os.getpid()
        facts["birth"] = _runner_birth(facts["pid"], timeout=1)
        facts["entered"] = facts["stage_started"] = _point()
        facts["best"] = _completed(record)


def _save_progress(current, record, runner_entry):
    """Never use a generic record write as progress or let a late stage amend another entry."""
    old, new = _entry_identity(current), _entry_identity(record)
    if ((runner_entry is not None and new != runner_entry)
            or old is not None and (new is None or new[1] < old[1] or new[2] < old[2])):
        raise UpdateError("update runner entry changed")
    if new is None or old != new:
        return
    facts = record["runner_progress"]
    if current["runner_progress"]["phase"] != facts["phase"]:
        raise UpdateError("update runner phase changed")
    if current["phase"] != facts["phase"]:
        # A predecessor can still save a later phase without publishing
        # entry evidence. Do not invent its clocks or impede its recovery.
        return
    if "entered" in facts:
        phase = record["phase"]
        done = _completed(record)
        if phase != facts["phase"]:
            facts.update(phase=phase, best=done, advanced=_point())
            facts["stage_started"] = facts["advanced"]
            facts.pop("reader_gate", None)
            facts.pop("unit", None)
            facts.pop("wait", None)
        elif done > facts["best"]:
            facts.update(best=done, unit=_point())
            facts["advanced"] = facts["unit"]
            facts.pop("reader_gate", None)
    if record.get("stage_error") != current.get("stage_error"):
        facts.pop("wait", None)
        facts["error"] = (record.get("stage_error") or {}).get("stage")
    if record.get("job_outcome") is not None:
        facts.pop("wait", None)
        facts["outcome"] = record["job_outcome"]


def record_progress_wait(record, reason=None, *, unit=None, limit=None, started=None, settled=False):
    """Only the current runner can report a wait. Older coordinators have no entry proof. The one for every bot has a
    limit of its own, so once it has ``settled``, the stage's own time starts (``_waits_for_every_bot``)."""
    facts = record.get("runner_progress")
    if not facts or "entered" not in facts:
        return
    if reason is None:
        facts.pop("wait", None)
        if settled:
            facts["stage_started"] = facts["advanced"] = _point()
    else:
        facts["wait"] = {"reason": reason, "unit": unit, "started": started or _point(), "limit_s": limit}


def _run_stage(store, stage, command, **options):
    """Run one stage process to its end, stopping it if it gets through no unit for `_STAGE_TIMEOUT` s, not counting
    the wait for every bot before the first stop (`_waits_for_every_bot`).

    When the run is ended, the stage is ended by SIGTERM and waited for, up to the same limit: it first finishes the
    unit it is at (`undivided`). What else it had started is left to the service manager once the updater has gone.
    Linux ends all of the job. macOS ends the job's process group, which a stage's native calls are not in: each
    leads a session of its own. This watches the units and not every save (`_units_through`): each has a limit of its
    own, so a restore goes on past the ones that fail, and one that hangs in a unit is stopped. The pipes are read
    all the while, and
    what the process wrote goes up with the timeout, as subprocess.run's does.
    The connectors stage leads a process group of its own, which is stopped
    whole however the stage ends: npm and the install scripts it runs outlive a
    stage killed alone.
    """
    grouped = stage == "connectors"
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          start_new_session=grouped, **options) as process:
        deadline = time.monotonic() + _STAGE_TIMEOUT
        try:
            counted = grouped or stage in _STAGE_UNITS
            told = not grouped
            best = _finished_units(store, stage) if counted else 0
            while True:
                try:
                    output, errors = process.communicate(timeout=_STAGE_POLL)
                except subprocess.TimeoutExpired as exc:
                    told = told or _tell_copies(store)
                    finished = _finished_units(store, stage) if counted else 0
                    if finished > best or stage == "quiesce" and _waits_for_every_bot(store):
                        best, deadline = finished, time.monotonic() + _STAGE_TIMEOUT
                    elif time.monotonic() >= deadline:
                        process.kill()
                        raise subprocess.TimeoutExpired(command, _STAGE_TIMEOUT, output=exc.output,
                                                        stderr=exc.stderr) from None
                else:
                    return subprocess.CompletedProcess(command, process.returncode, output, errors)
        except BaseException:
            _end(process, deadline)
            raise
        finally:
            if grouped:
                with suppress(ProcessLookupError, PermissionError):  # already gone; macOS says EPERM of a zombie
                    os.killpg(process.pid, signal.SIGKILL)


def _pending(record):
    """An update that is not over: unfinished, or done with health errors. An entry continues it
    rather than starting another."""
    return record is not None and (record["phase"] != "done" or bool(record.get("health_errors")) or _notice_incomplete(record))


def _stage_owns(record, stage):
    """Whether ``stage``'s failure is kept on ``record``, the operation the stage works on.

    Authorization comes before any new operation. Over no record, or a finished one, it decides
    only whether a new update may start: its failure goes to its caller alone, and a finished
    record stays as it ended, never read as a failed or unknown update. It continues a pending one,
    whose record keeps it. The connectors stage keeps its reason beside the copy.
    A proposed change retires a finished worker's render before it owns a request.
    Keep the retirement intent for retry without changing that worker's outcome.
    """
    # An invalidated review can restore its predecessor before prepare reports the refusal.
    if stage in {"prepare", "retire-render"} and healthy_done(record) and record.get("job_dispatch"):
        return False
    return record is not None and stage != "connectors" and (stage != "authorize" or _pending(record))


def _restore_finished(record, stage, why):
    """Whether the restore stage saved a finished update before its reply was lost: nothing is left to go on with.

    Kept as an error, it would stay for good: `continue` finds nothing pending, and only a run clears one (#3529).
    """
    if stage != "restore" or record is None or _pending(record):
        return False
    _say(f"claudlobby update: the restore stage finished the update, then {why}")
    return True


def _keep_stage_error(store, record, stage, detail):
    """Save a stage's own reason. The stage's failure still stands when that fails, and stderr has the reason."""
    record["stage_error"] = {"stage": stage, "detail": detail}
    try:
        store.save(record)
    except Exception as exc:
        _say(f"claudlobby update: why stage {stage} stopped was not recorded: {type(exc).__name__}; "
             f"it stopped for: {_stage_reason(record, detail)}")


def _application_environment(installation, python):
    if not python.is_file() or not os.access(python, os.X_OK):
        raise UpdateError("application stage interpreter is unavailable")
    profile = _installation_policy().managed_browser_runtime(installation)
    if profile is not None and python.resolve() != profile.python:
        raise UpdateError("application stage requires the exact managed Darwin Python")
    clean = {key: value for key, value in os.environ.items()
             if not key.startswith(("PYTHON", "GIT_", "BASH_FUNC_")) and key not in {"BASH_ENV", "ENV"}}
    managed = _installation_policy().managed_browser_environment(installation)
    if managed is not None:
        clean = {key: value for key, value in clean.items()
                 if not key.startswith(("DYLD_", "LD_")) and key not in {
                     "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY",
                     "https_proxy", "http_proxy", "all_proxy"}}
        clean.update(managed)
    clean.update(CLAUDLOBBY_INSTALLATION=str(installation.directory),
                 CLAUDLOBBY_ROOT=str(installation.data_root), PYTHONDONTWRITEBYTECODE="1")
    return clean


def _first_upgrade_candidate_stage(record, stage):
    """Run these stages in the candidate because the exact predecessor cannot read its render."""
    return (record is not None and _first_upgrade_source(record.get("before"))
            and record.get("update_intent") == "software"
            and (stage in {"prepare", "check-inputs", "quiesce", "quiet"}
                 or stage == "retire-render" and record["phase"] in {"prepare", "quiesce"}))


def _application_stage(store, stage, *, source=None, python=None, runtime_fd=None, initialization=None, convert_sealed=False,
                       mission_owner=False, settings=False, require_basis=None):
    """One fixed private stage in a fresh verified application process."""
    store._assert_locked()
    if stage not in _STAGES:
        raise UpdateError("unknown application update stage")
    record = store.load()
    if _first_upgrade_candidate_stage(record, stage):
        source = _plain(store.work / ("candidate-" + record["request_id"]))
        if record.get("candidate_source") != str(source) or _head(store.installation) != record["before"]:
            raise UpdateError("upgrade needs the original installation and candidate")
        _candidate_revision(store, source)
        python = _candidate_python(store, record)
    source = _plain(source if source is not None else store.installation.source)
    python = python if python is not None else store.installation.environment / "bin/python"
    clean = _application_environment(store.installation, python)
    inherited = [store._fd]
    args = [str(store.installation.directory), stage, str(store._fd), str(os.getpid()), record["request_id"] if record is not None else "-"]
    if require_basis:
        if stage != "retire-render":
            raise UpdateError("publication proof is captured only at retirement")
        if _first_upgrade_source(record["target"]):
            basis = record.get("retired_basis") or {}
            if (require_basis != "software" or basis.get("revision") != record["target"]
                    or basis.get("request_id") != record["request_id"]
                    or basis.get("render") != record["config_fingerprint"]
                    or basis.get("publication") != record["candidate_config"]["fingerprint"]):
                raise UpdateError("first upgrade requires verified prior settings")
            if record["target"] == _WEBSITE_PREDECESSOR:
                if not record.get("render_retirement"):
                    raise UpdateError("first upgrade requires the original verified retirement")
                args.append("--require-basis")  # The installed reader accepts the boolean form.
        else:
            args.append(f"--require-basis={require_basis}")
    if runtime_fd is not None:
        _verify_inherited_lock(store.state / "runtime-use.lock", runtime_fd)
        inherited.append(runtime_fd)
        args.append(str(runtime_fd))
    if initialization is not None:
        if stage != "authorize":
            raise UpdateError("initialization consent is accepted only at operator authorization")
        args.extend(["--initialization-scope", json.dumps(_initialization_scope(initialization), sort_keys=True)])
    if mission_owner:
        if stage != "authorize" or initialization is not None or convert_sealed:
            raise UpdateError("mission owner admission is limited to a new reviewed edit")
        args.append("--mission-owner")
    if settings:
        if stage != "authorize" or initialization is not None or convert_sealed or mission_owner:
            raise UpdateError("a settings review is named only at its operator authorization")
        args.append("--settings")
    if convert_sealed:
        if stage != 'authorize' or initialization is not None:
            raise UpdateError('sealed conversion is accepted only at local authorization')
        args.append('--convert-sealed')
    try:
        program = _STAGE_IMPORT
        if stage == "publish" and _needs_package_reader(record):
            program = _stage_import(retain=True)
        command = [str(python), "-I", "-B", "-c", program, str(source), *args]
        result = _run_stage(store, stage, command, cwd=store.root, env=clean, pass_fds=tuple(inherited))
    except (OSError, subprocess.SubprocessError) as exc:
        record = store.load()
        # A failed proof belongs to the proposed request, not its healthy predecessor.
        if require_basis or not _stage_owns(record, stage):
            raise UpdateError(f"application stage {stage} interrupted before an update operation was recorded") from exc
        if _restore_finished(record, stage, f"was interrupted: {_interruption(exc, stage)}"):
            return record
        # Keep why, as a refusal does: status shows it, and the job's notice names it (#2702).
        _keep_stage_error(store, record, stage, _interruption(exc, stage))
        raise UpdateError(f"application stage {stage} interrupted; continue the same operation") from exc
    if result.returncode:
        record = store.load()
        if _restore_finished(record, stage, f"exited {result.returncode}"):
            return record
        if not require_basis and _stage_owns(record, stage):
            _keep_stage_error(store, record, stage, result.stderr[-2000:])
            if result.returncode == _MISSION_CONFLICT_EXIT and record.get("mission_edit") and stage in {"render", "prepare"}:
                raise MissionConflict("The host configuration changed. Review the local edits before previewing again.")
            if stage == "prepare" and record.get("awaiting_review"):
                if record.get("update_intent") == "settings" and not record.get("settings_confirmation"):
                    raise UpdateError("review the held changes with claudlobby config apply")
                raise UpdateError(f"application stage prepare refused while render {record['awaiting_review']} "
                                  "is held for canary review. Inspect host update status --full for the cause.")
            raise UpdateError(f"application stage {stage} refused; continue the retained operation") from (
                subprocess.CalledProcessError(result.returncode, [str(python)], stderr=result.stderr[-2000:]))
        lines = result.stderr.strip().splitlines()
        detail = " ".join(lines[-1].split()) if lines else "no application error detail"
        detail = _redacted("".join(character for character in detail if character.isprintable()))[:500]
        raise UpdateError(f"application stage {stage} refused (exit {result.returncode}): {detail}"
                          + ("; no update operation was recorded" if stage == "authorize" else ""))
    if stage == "authorize":
        try:
            authorized = json.loads(result.stdout)
            authorized["interpreter"] = str(Path(sys.executable).resolve())
        except (ValueError, TypeError) as exc:
            raise UpdateError("operator authorization returned no bound installation context") from exc
    record = store.load()
    error = record.get("stage_error") if record is not None else None
    if isinstance(error, dict) and error.get("stage") == stage:
        record.pop("stage_error")
        store.save(record)
    return authorized if stage == "authorize" else record


def _candidate_revision(store, source):
    record = store.load()
    result = _git(store.installation, "-C", source, "rev-parse", "--verify", "HEAD^{commit}")
    if result.stdout.decode().strip() != record["target"]:
        raise UpdateError("candidate checkout differs from frozen target")
    extra = ["--ignored"] if _first_upgrade_source(record.get("before")) else []
    dirty = _git(store.installation, "-C", source, "status", "--porcelain=v1", "--untracked-files=all", *extra)
    if dirty.stdout:
        raise UpdateError("candidate checkout has changed; leave its files intact")
    top = _git(store.installation, "-C", source, "rev-parse", "--show-toplevel").stdout.decode().strip()
    if top != str(source):
        raise UpdateError("candidate source is not the exact owned checkout")


def _candidate_python(store, record):
    if record["dependencies"]["before"] != record["dependencies"]["target"]:
        return store.work / "dependency-check/bin/python"
    return store.installation.environment / "bin/python"


def prepare_candidate_render(store, *, interpreter):
    """Prepare a detached target and dependency environment before rendering."""
    store._assert_locked()
    record = store.load()
    if record is None or record["phase"] != "prepare" or record.get("finalized", True):
        raise UpdateError("candidate render requires the unfinalized frozen target")
    if record.get("render_retirement") is not None:
        raise UpdateError("an earlier candidate render's retirement is unfinished; continue the retained operation")
    _fresh_index(store.installation, store.installation.source)  # while every bot still runs
    if _head(store.installation) != record["before"]:
        raise UpdateError("candidate preparation requires the unchanged current checkout")
    store.prepare_dependencies(interpreter=interpreter)
    record = store.load()
    source = _plain(store.work / ("candidate-" + record["request_id"]))
    if record.get("candidate_source") is None:
        if source.exists():
            raise UpdateError("candidate source path already exists without ownership")
        record["candidate_source"] = str(source)
        store.save(record)
    elif record["candidate_source"] != str(source):
        raise UpdateError("candidate source ownership changed")
    if not source.exists():
        _git(store.installation, "worktree", "add", "--detach", str(source), record["target"])
        _fresh_index(store.installation, source)
    _candidate_revision(store, source)
    python = _candidate_python(store, record)
    record = store.load()
    record["candidate_python"] = str(python)
    store.save(record)
    record = _application_stage(store, "render", source=source, python=python)
    if record.get("update_intent"):
        if _held_switch_moved(store, record):
            raise UpdateError("settings changed during preparation")
        if record["update_intent"] == "software":
            _tell_warnings(store)
        return store.load()
    if record.get("mission_edit") is not None:
        return record  # It changes no server and no switch, and a person is waiting for it.
    # A download can outlast an input of the render, such as a bot's access.json, which the
    # prepare stage would then refuse as changed: it gets a render made after the downloads.
    again, moved = _install_connectors(store, source=source, python=python), []
    # So does a switch changed since the render: nobody has approved what it was.
    while again or (moved := _switch_moved(store, moved, source=source, python=python)):
        _retire_candidate_render(store, store.load())
        _application_stage(store, "render", source=source, python=python)
        again = False
    _tell_warnings(store)
    return store.load()


def _changed_switches(installation, fingerprint, *, source, python, timeout=None):
    """Each `.env` switch that says something else now than the render `fingerprint` was made with, in
    words. The checkout that rendered it answers from its own table, and writes nothing. A run waits for it
    without a `timeout`, and can be told to end meanwhile."""
    command = [str(python), "-I", "-B", "-c", _STAGE_IMPORT, str(source), str(installation.directory), "switches", fingerprint]
    options = {"cwd": installation.data_root, "env": _application_environment(installation, python), "text": True}
    answer = (_run_local(command, **options) if timeout is None
              else subprocess.run(command, capture_output=True, timeout=timeout, **options))
    answer.check_returncode()
    said = {"0": "is now 0 in {}", "1": "is now 1 in {}"}
    return [f"{row['switch']} for {'this computer' if row['team'] is None else 'team ' + row['team']} was "
            f"{row['was'] or 'not set'} and "
            + (said.get(row["now"], "is no longer 0 or 1 in {}").format(row["file"]) if row["file"]
               else "no .env file sets it now") for row in json.loads(answer.stdout)]


def _something_to_do(store):
    """What an update to the installed version would take in, in words, or None when it would change nothing
    (``nothing_to_do.something_to_do``). The installed application looks, and only reads. Whatever it cannot tell
    counts as something to do, so a look that fails holds no update back."""
    installation = store.installation
    python = installation.environment / "bin/python"
    try:
        said = json.loads(subprocess.run(
            [str(python), "-I", "-B", "-c", _STAGE_IMPORT, str(installation.source), str(installation.directory),
             "something-to-do"], cwd=installation.data_root, env=_application_environment(installation, python),
            capture_output=True, text=True, timeout=_LOOK_TIMEOUT, check=True).stdout)
        if said is not None and not isinstance(said, str):
            raise ValueError("no sentence came back")
        return said
    except _READ_ERRORS as exc:
        return f"Whether there is anything to do could not be found out: {_unread(exc).rstrip('.')}."


def _unread(exc):
    """Why the switches could not be compared, in one line: a level's file, never what is in it."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"no answer within {exc.timeout:g} s"
    said = (exc.stderr if isinstance(exc, subprocess.CalledProcessError) else str(exc)) or ""
    return _redacted(said.strip().rpartition("\n")[2])[:_ERROR_LIMIT] or type(exc).__name__


def _unopened(exc):
    """Whether the comparison found a `.env` file that cannot be opened, so that no bot could start with it."""
    return isinstance(exc, subprocess.CalledProcessError) and exc.returncode == _LEVEL_UNOPENED_EXIT


def _switch_moved(store, before, *, source, python):
    """What to render again for, in words, or nothing: each switch changed since the candidate was rendered, or
    a `.env` file that cannot be opened, which the render then refuses with every bot still up. Any other failure
    to compare stops nothing.

    Only a line that the look `before` this one did not say brings a render. One that a new render left as it was
    comes from two processes that read the files differently, and would come back after every render.
    """
    left = "and a new render still has the old value"
    try:
        moved = _changed_switches(store.installation, store.load()["candidate_render"], source=source, python=python)
    except _READ_ERRORS as exc:
        if not _unopened(exc):
            _say(f"update: the switches in the .env files could not be compared with this render, so the update goes "
                 f"on with it as it is: {_unread(exc)}")
            return []
        # Which one, the new render says when it refuses.
        moved, left = ["a .env file cannot be opened"], "but a new render opened each of them"
    new = [line for line in moved if line not in before]
    for line in new or moved:
        _say(f"update: {line}: rendering again" if new else
             f"update: {line}, {left}, so the update goes on with it as it is")
    return moved if new else []


def _held_switch_moved(store, record):
    """A review hold can outlast an .env switch. Compare with the same checkout that rendered it."""
    source = _plain(store.work / ("candidate-" + record["request_id"]))
    if record.get("candidate_source") != str(source):
        raise UpdateError("candidate source ownership changed")
    _candidate_revision(store, source)
    try:
        return _changed_switches(store.installation, record["candidate_render"],
                                 source=source, python=_candidate_python(store, record))
    except _READ_ERRORS as exc:
        if _unopened(exc):
            if record.get("update_intent") == "software" and not record.get("awaiting_review"):
                raise UpdateError(_unread(exc)) from None  # no second render on the preservation path
            return True  # The new render will name the unreadable file.
        raise UpdateError("could not verify the held render's switches; continue to retry") from exc


def _install_connectors(store, *, source, python):
    """Install the connector copies the candidate render needs, while every bot still runs; returns
    whether any was not there yet.

    The candidate's own code installs them, one at a time, and keeps `record["connectors"]`: a row for
    each copy, "waiting", "installing", then "present", "installed", or why its servers go on through
    npx or uvx. Nothing here stops or fails the update, and no failure is read from the stage's reply:
    the rows say what it did, so a stage that settled every copy did its work, however it ended. The copy
    a stopped stage was at gets why as its reason, and the stage runs again, checks that copy once more
    and goes on with the ones after it. A stage stopped between copies ends the work: the ones still
    waiting get why. So does one that kept no row at all, such as an older candidate's, which has no such
    stage: that is "step". `host cache warm` and the daily connector-copies job use the same installer,
    so a copy missed here is tried again every day.
    """
    record = store.load()
    record["connectors"] = None
    store.save(record)
    stuck = True
    while stuck:
        why = ""
        try:
            _application_stage(store, "connectors", source=source, python=python)
        except UpdateError as exc:
            why = _redacted(_interruption(exc.__cause__, "connectors") if exc.__cause__ else str(exc))[-500:]
        record = store.load()
        rows = record["connectors"]
        if rows is None:
            rows = record["connectors"] = {"step": why}
        stuck = [label for label, said in rows.items() if said == "installing"]
        rows.update(dict.fromkeys(stuck or [label for label, said in rows.items() if said == "waiting"], why))
        store.save(record)
    for label, said in rows.items():
        if said not in ("present", "installed"):
            _say(f"update: connector copy {label}: {said}")
    return any(said != "present" for said in rows.values())


def prepare_application_operation(store, *, install_directory, interpreter):
    """Finalize the reviewed candidate render through the current application."""
    record = store.load()
    if record is None or record["phase"] != "prepare" or not record.get("candidate_render"):
        raise UpdateError("candidate render is not prepared")
    if _head(store.installation) != record["before"]:
        raise UpdateError("application preparation requires the unchanged current checkout")
    if (record.get("initialization_scope") is not None
            and record["initialization_scope"]["directory"] != str(install_directory)):
        raise UpdateError("native directory differs from original initialization scope")
    profile = _installation_policy().managed_browser_runtime(store.installation)
    if profile is not None and Path(interpreter) != profile.python:
        raise UpdateError("application preparation requires the exact managed Darwin Python")
    record["native_install_directory"] = str(_plain(Path(install_directory)))
    record["host_interpreter"] = str(_plain(Path(interpreter)))
    store.save(record)
    record = _application_stage(store, "prepare")
    if said := switched_words(record):  # before anything stops
        _say(f"update: {said}")
    return record


def _retain_file(source, destination):
    if source.is_symlink() or not source.is_file():
        raise UpdateError("canonical independent updater support is unavailable")
    content = source.read_bytes()
    destination = _plain(destination)
    if destination.exists() and destination.read_bytes() != content:
        raise UpdateError("retained updater support changed")
    _write(destination, content)
    return _digest(content)


_FLAT_SUPPORT = {"update_job.py", "supervision_inventory.py", "resources.py", "installation.py",
                 "supervisor-caller.py"}


def _support_paths(store, record):
    root = _plain(store.work / ("quiet-" + record["request_id"]))
    # The commit stage replaces the installed updater before restoration.
    # A request already in progress can therefore own the old flat snapshot.
    if "supervision_runtime.py" in record.get("quiet_support", {}):
        return root, root
    return _plain(root / "_runtime_scripts"), _plain(root / "standalone")


def _prepare_quiet_support(store):
    record = store.load()
    if record.get("quiet_support") is not None:
        return
    if record["phase"] != "quiesce" or _head(store.installation) != record["before"]:
        raise UpdateError("resume lacks retained native quiet support; no cutover attempted")
    source = _plain(store.installation.source / "claudlobby")
    # After a revert the installed coordinator still reads the previous request.
    # Freeze the next request from the checkout it actually starts on.
    if (source / "installation.py").is_file():
        native = _plain(store.work / ("quiet-" + record["request_id"]))
        native.mkdir(mode=0o700, exist_ok=True)
        runtime = "supervision_runtime.py"
        support = {runtime: _retain_file(source / runtime, native / runtime)}
    else:
        native, package = _support_paths(store, record)
        native.parent.mkdir(mode=0o700, exist_ok=True)
        native.mkdir(mode=0o700, exist_ok=True)
        package.mkdir(mode=0o700, exist_ok=True)
        hashes = {}
        for path in sorted(_plain(source / "standalone").iterdir()):
            if path.name == "__pycache__":
                continue
            if path.suffix != ".py":
                raise UpdateError("unexpected file in independent updater support")
            hashes[path.name] = _retain_file(path, package / path.name)
        support = {"standalone": hashes}
    support["supervisor.sh"] = _retain_file(store.installation.native / "supervisor.sh", native / "supervisor.sh")
    notice = _retain_notice_support(store, native)
    if _head(store.installation) != record["before"]:
        raise UpdateError("source changed while retaining native quiet support")
    record["quiet_support"] = support
    if notice is not None:
        record["notice_support"] = notice
    store.save(record)


def _verify_quiet(store, record):
    native, package = _support_paths(store, record)
    support = record.get("quiet_support", {})
    shell = _plain(native / "supervisor.sh")
    if not shell.is_file() or _digest(shell.read_bytes()) != support.get("supervisor.sh"):
        raise UpdateError("retained native quiet implementation changed")
    runtime = "supervision_runtime.py" if native == package else "standalone/supervision_runtime.py"
    if set(support) == {"supervisor.sh", runtime}:
        # Prior requests retained a single self-contained quiet reader.
        path = _plain(package / "supervision_runtime.py")
        if not path.is_file() or _digest(path.read_bytes()) != support[runtime]:
            raise UpdateError("retained native quiet implementation changed")
    elif native == package or set(support) not in ({"supervisor.sh", "standalone"}, {"supervisor.sh"}):
        raise UpdateError("retained native quiet implementation is unavailable")
    return native, package


def _retain_notice_support(store, directory):
    """Retain the alert door's scripts beside the quiet support: their digests, or None.

    The job's notice runs these copies, the previous release's, which carried this
    host's alerts until the update began, not the ones a failed update has just
    installed (#2715). Best effort: a script that is missing or cannot be copied
    never stops the update, and its notice then runs the live checkout's.
    """
    hashes = {}
    try:
        for name in _NOTICE_SUPPORT:
            source = store.installation.native / name
            if source.is_symlink() or not source.is_file():
                return None
            content = source.read_bytes()
            destination = _plain(directory / name)
            if destination.exists() and destination.read_bytes() != content:
                return None
            _write(destination, content)
            hashes[name] = _digest(content)
    except (OSError, UpdateError):
        return None
    return hashes


def _frozen_consumers(record):
    consumers = record.get("consumers")
    if not isinstance(consumers, dict) or set(consumers) != set(record["scope"]):
        raise UpdateError("retained consumer set differs from original consent")
    for key, progress in consumers.items():
        row = progress.get("intent") if isinstance(progress, dict) else None
        if (not isinstance(row, dict) or row.get("target") != key
                or _digest(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()) != record["scope"][key]):
            raise UpdateError("retained consumer intent differs from original consent")
    return consumers


def _previous_quiet(directory, package):
    """Resume only snapshots already frozen with the original shell reader."""
    specification = importlib.util.spec_from_file_location("_update_quiet_runtime", package / "supervision_runtime.py")
    module = importlib.util.module_from_spec(specification)
    sys.modules[specification.name] = module
    # Execute the checked source without reading or writing a bytecode cache.
    exec(compile(Path(specification.origin).read_bytes(), specification.origin, "exec"), module.__dict__)

    class PreviousQuietAdapter:
        def call(self, function, *args, timeout=None):
            if function not in {"svc_activation_quiet", "svc_inventory_catalog", "svc_inventory_state"}:
                raise UpdateError("retained native adapter only observes quiet or absence")
            environment = {key: value for key, value in os.environ.items()
                           if key not in {"BASH_ENV", "ENV"} and not key.startswith("BASH_FUNC_")}
            environment["LC_ALL"] = "C"
            return _run_local(["/bin/bash", "-c",
                '_SUPERVISOR_LIB_DIR="$1"; shift; _OS=$(uname -s) || exit 3; . "$_SUPERVISOR_LIB_DIR/supervisor.sh" || exit 3; "$@"',
                "update-quiet", str(directory), function, *(str(arg) for arg in args)],
                env=environment, text=True)  # reads only: `timeout` is left out (#3529)

        def unit_state(self, file, target):
            result = self.call("svc_inventory_state", file, target)
            fields = result.stdout.split()
            if result.returncode or len(fields) != 3:
                raise UpdateError("preserved runtime mask is no longer effective and quiet")
            return tuple(fields)

    return module, PreviousQuietAdapter()


class _NewUnitsLook:
    """The retained adapter for the new units of one quiet check: it reads the catalog once, and all their states at once.

    Each unit is still proven absent by the retained ``assert_native_absent``, which asks this look in place of the
    adapter. The states come from the retained adapter's own read of many units (``observe_units``: one answer for each
    unit asked for, None where the unit needs a read of its own). A unit without such an answer is asked for by itself,
    as before: when that read fails, answers for another number of units, or has None for the unit. Written out here,
    not imported: the application has the same look (``update_services.quiet_look``), and this check runs without the
    application.
    """

    def __init__(self, adapter, asks, refused):
        self._adapter, self._list, self.seen = adapter, None, {}
        try:
            answers = adapter.observe_units(asks)
        except (OSError, refused, subprocess.SubprocessError):
            return
        if len(answers) == len(asks):
            self.seen = {ask: answer for ask, answer in zip(asks, answers) if answer is not None}

    def __getattr__(self, name):
        return getattr(self._adapter, name)

    def catalog(self, *names):
        if names:
            return self._adapter.catalog(*names)
        if self._list is None:
            self._list = self._adapter.catalog()
        return self._list

    def unit_state(self, file, target):
        state = self.seen.pop(("state", str(file), target), None)
        return state if state is not None else self._adapter.unit_state(file, target)


def _new_units_look(adapter, consumers, refused):
    """``adapter`` for the new units among ``consumers``: one look (``_NewUnitsLook``) when the retained adapter can read
    many units at once and two or more of them have a state to read. That is on Linux, for every new unit but a
    template. A Mac has no such read, and an older retained adapter has none either: there each unit is asked for by
    itself, as before."""
    asks = [("state", str(Path(progress["intent"]["destination"])), key) for key, progress in consumers.items()
            if progress["intent"].get("kind") == "added" and progress["intent"].get("manager") == "Linux"
            and "@." not in key]
    if len(asks) < 2 or not hasattr(adapter, "observe_units"):
        return adapter
    return _NewUnitsLook(adapter, asks, refused)


def _new_first(consumers):
    """``consumers`` with the new units first, each kind in its own order. The look at the new units is taken before
    the loop, so they are proven right after it, before the slower checks of the units that are there already."""
    return sorted(consumers.items(), key=lambda item: item[1]["intent"].get("kind") != "added")


def _independent_quiet(store):
    """Reobserve quiet even with no usable mutable source/environment."""
    record = store.load()
    consumers = _frozen_consumers(record)
    directory, package = _verify_quiet(store, record)
    support = record["quiet_support"]
    previous = "supervision_runtime.py" in support or "standalone/supervision_runtime.py" in support
    if previous:
        module, adapter = _previous_quiet(directory, package)
        look = adapter
    else:
        _, inventory, _, module = _load_support(
            record, directory, package, support.get("standalone", record.get("job_support", {})))

        def read_native(command, *, env, text, **kwargs):
            # #3529: the consumers are down. Wait for each read to finish.
            return _run_local(command, env=env, text=text)

        adapter = inventory.Adapter(types.SimpleNamespace(native=directory), runner=read_native, read_timeout=None)
        look = _new_units_look(adapter, consumers, inventory.InventoryError)
    for key, progress in _new_first(consumers):
        row = progress["intent"]
        binding = row["bot_binding"]
        socket = Path(binding[2]) / f"tmux-{os.getuid()}" / binding[1] if binding else None
        if row.get("kind") == "added":
            evidence = module.assert_native_absent(look, manager=row["manager"],
                domain=row["domain"], target=key, installed_file=Path(row["destination"]),
                search_directories=row["search_directories"], socket_path=socket).details
        elif row.get("preserved_mask"):
            retained = row["preserved_mask"]
            saved = retained["snapshot"]
            mask = Path(saved["path"])
            try:
                node = mask.lstat()
                matches = (not os.path.lexists(retained["installed_path"])
                    and mask.parent.resolve() == mask.parent and stat.S_ISLNK(node.st_mode)
                    and node.st_uid == os.getuid() and stat.S_IMODE(node.st_mode) == saved["mode"]
                    and os.readlink(mask) == saved["link"] == "/dev/null"
                    and str(mask.resolve(strict=True)) == saved["resolved"] == "/dev/null"
                    and saved["content"] == {"base64": ""} and saved["sha256"] == _digest(b""))
            except OSError as exc:
                raise UpdateError("preserved runtime mask is unavailable") from exc
            if not matches:
                raise UpdateError("preserved runtime mask or native path changed")
            try:
                native = adapter.unit_state(retained["installed_path"], key)
            except ValueError as exc:
                raise UpdateError("preserved runtime mask is no longer effective and quiet") from exc
            if native[:2] != ("masked-runtime", "masked") or native[2] not in {"inactive", "failed"}:
                raise UpdateError("preserved runtime mask is no longer effective and quiet")
            evidence = module.assert_quiescent(adapter, installed_file=Path(retained["installed_path"]),
                                               target=key, socket_path=socket).details
        elif not row["installed"] or "@." in key:
            evidence = {"uninstalled_or_template": True}
        else:
            evidence = module.assert_quiescent(adapter, installed_file=Path(row["installed"][0]["path"]),
                                               target=key, socket_path=socket).details
        record["quiet"][key] = {"identity": record["scope"][key],
                                "evidence_sha256": _digest(json.dumps(evidence, sort_keys=True).encode())}
    store.save(record)


def run_prepared_update(store):
    """Run the same operation under both old and current fences during conversion."""
    store._assert_locked()
    with _conversion_fence(store):
        return _run_prepared_update(store)


_READER_PHASES = {"drain": {"quiesce"}, "cutover": {"quiesce", "git", "environment", "publish", "commit"}}


def _run_prepared_update(store):
    store._assert_locked()
    record = store.load()
    if record is None or not record.get("finalized", True) or record["phase"] == "prepare":
        raise UpdateError("finalized application preparation is required")
    if record["phase"] == "done":
        if not record.get("health_errors"):
            return _finish(store)
        if _head(store.installation) != record["target"]:
            raise UpdateError("health reconciliation requires exact target checkout")
        _application_stage(store, "restore")
        return _finish(store)
    _fresh_index(store.installation, store.installation.source)
    actual = _head(store.installation)
    if record["phase"] in _READER_PHASES["drain"]:
        if actual != record["before"]:
            raise UpdateError("quiescence requires the exact previous checkout")
        _refuse_a_locked_index(store.installation)
        # Phase=quiesce fences new native starts. Drain those admitted before
        # that transition before trusting the frozen bot disposition. Release
        # the lock again so existing bots can record their handoff via the CLI.
        with _exclusive_runtime(store, "drain"):
            pass
        _prepare_quiet_support(store)
        _application_stage(store, "quiesce")
    record = store.load()
    if record["phase"] in _READER_PHASES["cutover"]:
        with _exclusive_runtime(store, "cutover") as fd:
            record = store.load()
            actual = _head(store.installation)
            if record["phase"] == "quiesce":
                if actual != record["before"]:
                    raise UpdateError("final quiet requires the exact previous checkout")
                _application_stage(store, "quiet", runtime_fd=fd)
                store.begin_cutover()
            # Every continuation re-observes quiet under this EX, including an
            # interrupted target checkout or partially rebuilt environment.
            _independent_quiet(store)
            if store.load()["phase"] == "git":
                if actual not in {record["before"], record["target"]}:
                    raise UpdateError("Git cutover differs from frozen before/target")
                store.cutover_git()
                record = store.load()
                record["phase"] = "environment"
                store.save(record)
                _fresh_index(store.installation, store.installation.source)
            if store.load()["phase"] == "environment":
                if _head(store.installation) != store.load()["target"]:
                    raise UpdateError("environment cutover requires exact target checkout")
                store.cutover_environment()
            if _head(store.installation) != store.load()["target"]:
                raise UpdateError("publication requires exact target checkout")
            _application_stage(store, "publish", runtime_fd=fd)
    record = store.load()
    if record["phase"] == "restore":
        if _head(store.installation) != record["target"]:
            raise UpdateError("restoration requires exact target checkout")
        _application_stage(store, "restore")
    return _finish(store)


#: Seconds between tries for the runtime lock. flock keeps no queue, so a writer
#: that keeps trying takes the first free moment between its readers (#2734).
_RUNTIME_POLL = 0.05
#: Seconds between readings of who holds it, for this wait's row in the record.
_RUNTIME_SCAN = 30
#: Seconds between looks at the command the job runs, to tell a person of a long one.
_COMMAND_LOOK = 30
#: Seconds the updater waits before it names the holders to the alert chat, and goes
#: on waiting: the longest a bounded reader can ask for (brief --startup-wait).
_RUNTIME_TELL = 300
#: Seconds it waits in all before it refuses, with their names. A run that stops leaves
#: the fence up, and at the second lock the fleet down, so this covers a night.
_RUNTIME_STOP = 6 * 60 * 60
#: Holders one line of text names. The record keeps them all.
_HOLDERS_NAMED = 3
#: Bots that one line of text names. The record keeps them all.
_BOTS_NAMED = 3
#: Where Linux reads what each process has open, and macOS's way to ask.
_PROC = Path("/proc")
_LSOF = "/usr/sbin/lsof"


def _holder(unit, comm, pid, running_s):
    return {"unit": unit, "comm": "".join(letter for letter in comm if letter.isprintable()),
            "pid": pid, "running_s": running_s}


def _has_open(fds, lock):
    """Whether a process's fd directory links to `lock`.

    It reads each link and opens nothing: a stat would reach through every fd
    this user holds, a dead mount's too, and could hang the wait.
    """
    for fd in os.listdir(fds):
        try:
            if os.readlink(fds / fd) == str(lock):
                return True
        except OSError:  # closed while this reads
            continue
    return False


def _proc_holders(lock):
    """Linux: what has `lock` open, one row per unit, naming its oldest process.

    A child that inherited the fd holds the lock as its taker did, after the taker
    has exited too, which is why this reads fds and not /proc/locks: that names the
    dead pid. A process this user cannot read is passed over: the file is 0600.
    """
    uptime = float((_PROC / "uptime").read_text().split()[0])
    ticks = os.sysconf("SC_CLK_TCK")
    rows = {}
    for name in os.listdir(_PROC):
        if not name.isdigit() or int(name) == os.getpid():
            continue
        process = _PROC / name
        try:
            if not _has_open(process / "fd", lock):
                continue
            comm = (process / "comm").read_text(errors="replace").strip()
            unit = (process / "cgroup").read_text(errors="replace").strip().rsplit("/", 1)[-1]
            started = int((process / "stat").read_text(errors="replace").rpartition(")")[2].split()[19]) / ticks
        except (OSError, ValueError, IndexError):  # gone, or not this user's
            continue
        row = _holder(unit or None, comm, int(name), max(0, round(uptime - started)))
        key = row["unit"] or row["comm"]
        if key not in rows or row["running_s"] > rows[key]["running_s"]:
            rows[key] = row
    return list(rows.values())


def _lsof_holders(lock):
    """macOS: what has `lock` open, as lsof gives it: a pid and a command, with no unit or age."""
    listing = subprocess.run([_LSOF, "-F", "pc", "--", str(lock)], capture_output=True, text=True,
                             errors="replace", timeout=10).stdout
    rows, pid = [], None
    for line in listing.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("c") and pid != os.getpid():
            rows.append(_holder(None, line[1:], pid, None))
    return rows


def _lock_holders(lock):
    """What holds the runtime lock, apart from this process; [] when that cannot be read (#2734).

    A row is a unit, the kernel's short command name, a pid and an age, and never an
    argument or the environment: these rows reach a chat, and a reader's arguments
    can carry a secret.
    """
    try:
        return _proc_holders(lock) if sys.platform == "linux" else _lsof_holders(lock)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return []


def _holder_text(rows):
    """Holders for one line of text: the longest running first, and how many more the record has."""
    if not rows:
        return "a holder that could not be named"
    def name(row):
        who = f"{row['comm']} pid {row['pid']}"
        if row["running_s"] is not None:
            who += f", running {row['running_s']} s"
        return f"{row['unit']} ({who})" if row["unit"] else who
    shown = sorted(rows, key=lambda row: row["running_s"] or 0, reverse=True)[:_HOLDERS_NAMED]
    more = len(rows) - len(shown)
    return ", ".join(name(row) for row in shown) + (f", and {more} more" if more else "")


def _waiting_text(root, record, gate, waited, holders):
    """The notice for a wait past `_RUNTIME_TELL`, each holder redacted as a cause is (#2715)."""
    text = (f"FLEET ALERT: host update {record['request_id']} is waiting for the runtime lock "
            f"(root {root}, phase {record['phase']}): held after {waited:.0f} s by "
            f"{_redacted(_holder_text(holders))}. It goes on by itself when they finish; nothing needs running.")
    return text + " Whatever it stopped stays down until then." if gate == "cutover" else text


def _record_wait(store, row):
    record = store.load()
    record_progress_wait(record)
    if "entered" in record.get("runner_progress", {}):
        # A reader can legitimately keep the gate for hours. Its clock is
        # separate from the upcoming application stage's inactivity budget.
        facts = record["runner_progress"]
        facts["stage_started"] = _point()
        facts["reader_gate"] = row["outcome"]
        facts.pop("unit", None)
    record.pop("runtime_wait", None)
    record.setdefault("runtime_waits", []).append(row)
    store.save(record)


def _wait_for_readers(store, fd, lock, gate):
    """Take the runtime lock at the first free moment between readers, and record the wait (#2734).

    Telling someone does not end the wait: a run that left would leave the fence
    up, with no timer able to continue it, and past the second lock the fleet down.
    """
    started, told, scanned, seen = time.monotonic(), False, None, {}
    row = {"gate": gate, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if scanned is None:
                record = store.load()
                if record.get("runner_progress"):
                    record_progress_wait(record, gate, limit=_RUNTIME_STOP)
                    store.save(record)
        else:
            break
        now = time.monotonic()
        waited = now - started
        stopping, telling = waited >= _RUNTIME_STOP, not told and waited >= _RUNTIME_TELL
        if stopping or telling or scanned is None or now - scanned >= _RUNTIME_SCAN:
            scanned, holders = now, _lock_holders(lock)
            for holder in holders:
                key = holder["unit"] or holder["comm"]
                if key not in seen or (holder["running_s"] or 0) >= (seen[key]["running_s"] or 0):
                    seen[key] = holder
        if stopping:
            _record_wait(store, {**row, "outcome": "refused", "seconds": round(waited, 1),
                                 "told": told, "holders": list(seen.values())})
            raise UpdateError(f"runtime is still in use after {waited:.0f} s by {_holder_text(holders)}; "
                              "continue after admitted readers finish")
        if telling:
            told = True
            record = store.load()
            record["runtime_wait"] = {**row, "seconds": round(waited, 1), "holders": holders}
            store.save(record)
            _notify(store, "this update is waiting for the runtime lock",
                    lambda latest: _waiting_text(store.root, latest, gate, waited, holders))
        time.sleep(_RUNTIME_POLL)
    _record_wait(store, {**row, "outcome": "taken", "seconds": round(time.monotonic() - started, 1),
                         "told": told, "holders": list(seen.values())})


_ENDS_LATE = "A command that waits for the disk ends only when the disk answers."


_LET_IT_END = "Let it finish: it is changing something that must not stop halfway."


def _end_command(record):
    """What ends the job's run, for a person who will go on with the update later.

    It signals the updater alone, which ends the rest in order. `systemctl stop` would signal every process of the
    job, and 30 s later kill the updater before it has said why. Later systemd calls the option `--kill-whom`, and
    takes this name for it too.
    """
    job = record["updater_job"]
    return (f"systemctl --user kill --kill-who=main -s SIGTERM {job['target']}" if job["manager"] == "Linux"
            else f"launchctl kill SIGTERM {job['target']}")


def _long_command_text(root, record, name, seconds, safe):
    """The notice for a command of the job that has run past `_RUNTIME_TELL` (#3529)."""
    request, down, unseen = record["request_id"], _bots_down(record), _bots_told_to_start(record)
    pin = f" --expected-request {request}" if _canonical_request_id(request) else ""
    return (f"FLEET ALERT: host update {request} is waiting for {name}, running since {_utc(_epoch() - seconds)} "
            f"(root {root}, phase {record['phase']}). It goes on by itself when that ends. "
            f"{down + ' until then. ' if down else ''}{unseen + '. ' if unseen else ''}"
            + (f"To end it instead, run {_end_command(record)}, then claudlobby host update continue{pin}, "
               f"from a shell outside any bot session. {_ENDS_LATE}" if safe else _LET_IT_END))


@contextmanager
def _telling_long_commands(store):
    """Tell a person, once each, of a command this job runs past `_RUNTIME_TELL` s (#3529).

    It only looks and tells: the command goes on, and so does the update. Of a stage it tells only the Git that
    the stage waits for, because a stage has a limit of its own. So has a wait for the runtime lock its own notice.
    """
    over, told = threading.Event(), set()

    def look():
        while not over.wait(_COMMAND_LOOK):
            try:
                child, seconds, name, _, safe = _job_command(_process_rows() or {}, os.getpid()) or (0, 0, "", 0, 0)
                if seconds >= _RUNTIME_TELL and child not in told and not name.startswith("the "):
                    told.add(child)
                    _notify(store, f"this update is waiting for {name}",
                            lambda record: _long_command_text(store.root, record, name, seconds, safe))
            except Exception:  # a look must never touch the update
                continue

    try:
        threading.Thread(target=look, daemon=True).start()
    except RuntimeError as exc:
        _say(f"claudlobby update: a long wait will not be told: {exc}")
    try:
        yield
    finally:
        over.set()


class _Ended(SystemExit):
    """SIGTERM ended this run. It stops as at any error, so its lock is freed and its reason stays."""

    def __str__(self):
        return "the run was ended from outside (SIGTERM), by a person or because the computer shut down"


@contextmanager
def _ending_with_a_reason():
    """A SIGTERM ends the run as an error does. From then on, or from the call of what this gives, a later one changes
    nothing: the run is saving and telling why it ended."""
    def hold():
        # Not SIG_IGN: the alert doors would inherit it, and could not clean up when they are stopped.
        signal.signal(signal.SIGTERM, lambda *_: None)

    def end(number, _frame):
        hold()
        raise _Ended(128 + number)

    if threading.current_thread() is not threading.main_thread():
        yield lambda: None
        return
    previous = signal.signal(signal.SIGTERM, end)
    try:
        yield hold
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def _exclusive_runtime(store, gate):
    lock = _plain(store.state / "runtime-use.lock")
    fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        linked, opened = lock.lstat(), os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid()
                or (linked.st_dev, linked.st_ino) != (opened.st_dev, opened.st_ino)):
            raise UpdateError("runtime exclusion file changed")
        _wait_for_readers(store, fd, lock, gate)
        yield fd
    finally:
        os.close(fd)


def cleanup_candidate(store):
    """Remove only this completed operation's clean registered Git checkout."""
    store._assert_locked()
    record = store.load()
    if record is None or record["phase"] != "done" or record.get("health_errors"):
        return record
    if record.get("candidate_source") is None or record.get("candidate_cleaned"):
        return record
    _remove_candidate_checkout(store, record)
    record["candidate_cleaned"] = True
    record.pop("candidate_kept", None)
    store.save(record)
    return record


def _finish(store):
    """The clean-up at the end of a run. A temporary checkout that stays never makes a finished update unfinished:
    status says that it is still there, why, and what removes it (#3529)."""
    record = store.load()
    if left := unhealthy_words(record):
        _say(f"claudlobby update: {left}")
    for words in (_settings_files, _not_recorded, _restart_notice_failed):
        if said := words(store.load()):
            _say(f"claudlobby update: {said}")
    if said := away_words(store.load()):
        _say(f"claudlobby update: {said}")
    try:
        _drop_replaced(store)
        return cleanup_candidate(store)
    except (Exception, _Ended) as exc:
        record = store.load()
        if not isinstance(exc, _Ended):  # an ended clean-up is only late
            record["candidate_kept"] = _reason(record, exc)
            store.save(record)
        _say(f"claudlobby update: {_candidate_kept(record) or _reason(record, exc)}")
        return record


def _candidate_kept(record):
    """What status says of a finished update whose temporary checkout is still there, or None."""
    source = record.get("candidate_source")
    if not healthy_done(record) or source is None or record.get("candidate_cleaned") or not os.path.lexists(source):
        return None
    reason = record.get("candidate_kept")
    return ("The update is done and has started the team again. Its temporary folder, "
            f"{_short_paths(record, source)}, is still there"
            + (f": {reason}. The next update refuses for the same reason until the folder is gone. To remove it with all "
               f"that is in it: git -C {shlex.quote(record['installation'] + '/src')} worktree remove --force "
               f"{shlex.quote(source)}" if reason else ". The next update removes it first."))


def _settings_files(record):
    """What status says of an update that has put one list, ``connectors:``, into a settings file (#2156), or had to leave
    one as it is, or None. It is so whether or not every bot came back."""
    if record.get("phase") != "done" or not record.get("config_committed"):
        return None
    said, agreed = [], record.get("settings_yes")
    before = "what you said yes to" if agreed else "what the file said before"
    for row in (record.get("publication") or {}).get("rows", ()):
        if not row.get("rewritten"):
            continue
        name = _short_paths(record, row["target"])
        if row["status"] == "left":
            said.append(f"{name} couldn't be replaced ({row['left']}), so it keeps its two lists, `mcp:` and `integrations:`. "
                        + ("The bots run with what you said yes to." if agreed else "Nothing is different for a bot.")
                        + " claudlobby config apply puts it in use as it is, and the next update after that tries again."
                        if row["left"] else f"{name} was saved while the update was at work, and it stays as it was saved. That "
                        f"isn't in effect yet: the bots run with {before}. claudlobby config apply shows it and asks.")
            continue
        said.append(f"{name} has one list now, `connectors:`, in place of `mcp:` and `integrations:`. "
                    + ("You said yes to what that changed." if agreed else "Nothing changed for a bot."))
        if row.get("kept") and os.path.lexists(row["kept"]):
            said.append(f"The file from before is beside it: {Path(row['kept']).name}.")
    said += [f"{_short_paths(record, path)} keeps its two lists, `mcp:` and `integrations:`"
             + (f": {_short_paths(record, why)}" if why else "") + ". Both forms are read."
             for path, why in sorted((record.get("lists_kept") or {}).items())]
    return " ".join(said) or None


def _restart_notice_failed(record):
    """What status says of a finished update that could not put the notice of a restart in or take it away, or None."""
    job = record.get("restart_notice") or {}
    if _notice_incomplete(record):
        return ("The restart notice is incomplete. Check host update status --progress, then "
                f"host update continue --expected-request {record['request_id']}.")
    said = str(job.get("job") or "")
    if not said.startswith("failed: ") or not healthy_done(record):
        return None
    retry = (f"Run host update continue --expected-request {record['request_id']} to retry only the notice."
             if _legacy_notice_failed(record) else "The next update tries again.")
    return ("The update is done and its bots are back, but the job update-restart-notice, which tells the alert chat "
            "when the computer restarts in the middle of an update, could not be "
            f"{'put in' if job['on'] else 'taken away'}: {said.removeprefix('failed: ').rstrip('.')}. "
            f"{retry}")


def _not_recorded(record):
    """What status says of a finished update when a team's change could not go into the plane registry, or None."""
    failed = {fleet: said for fleet, said in sorted((record.get("registry_scans") or {}).items())
              if said not in ("recorded", "switched off")}
    if not failed or not healthy_done(record):
        return None
    return ("The update is done and its bots are back, but `claudlobby plane registry` was not brought up to date for "
            f"{', '.join(failed)}: {'; '.join(dict.fromkeys(failed.values()))}. What it shows there is from before the "
            "update; the bots run as updated. The next update tries again.")


def _minutes(seconds):
    count = max(1, round(seconds / 60))
    return f"{count} minute{'s' if count != 1 else ''}"


def away_words(record):
    """How long a finished update kept its bots away, and which one it waited for longest, if any. A bot that it stopped
    and whose return it did not see is counted too: that absence may have been the longest. None before its end, and
    when no bot has both times: update_operation notes them, and a version before that noted none."""
    if record is None or record["phase"] != "done":
        return None
    away, unknown, waits = [], 0, []
    for item in (record.get("consumers") or {}).values():
        times = item.get("times", {})
        if waited := times.get("waited_s"):
            bot = item["intent"]["declaration"]
            waits.append((waited, f"{bot['fleet']}/{bot['bot']}"))
        begun, back = times.get("stopping"), times.get("ready")
        if begun is None:
            continue
        if back is not None and back >= begun:  # a clock that was set back says nothing
            away.append(back - begun)
        else:
            unknown += 1
    if not away:
        return None
    least, most = min(away), max(away)
    if most < 60:
        said = "less than a minute"
    elif least < 60:
        said = f"up to {_minutes(most)}"
    elif _minutes(least) == _minutes(most):
        said = f"about {_minutes(most)}"
    else:
        said = f"{_minutes(least).split()[0]} to {_minutes(most)}"
    more = f", and {unknown} more {'have' if unknown != 1 else 'has'} no time" if unknown else ""
    said = f"{len(away)} bot{'s were' if len(away) != 1 else ' was'} away {said}{more}."
    if not waits:  # or one that was cut off with the process, so this claims nothing
        return said
    longest, bot = max(waits)
    return (f"{said} The longest wait was {_minutes(longest) if longest >= 60 else 'less than a minute'}, "
            f"for {bot} to finish its turn.")


def links_into(resolved: Path, directory: Path) -> bool:
    """Compare a resolved declaration target, including aliases on case-insensitive volumes."""
    if resolved.is_relative_to(directory):
        return True
    if len(resolved.parts) < len(directory.parts):
        return False
    try:
        return Path(*resolved.parts[:len(directory.parts)]).samefile(directory)
    except (FileNotFoundError, NotADirectoryError):
        return False


def protect_declaration_links(publication, directory):
    """An authored link into owned scratch can appear even after a decision or interrupted cleanup."""
    for item in publication["fleets"].values():
        manifest = Path(item["manifest"])
        for path in (manifest, manifest.with_name("projects.yaml")):
            if path.is_symlink() and links_into(path.resolve(), directory):
                raise UpdateError("linked declaration depends on files being retired")


def _remove_candidate_checkout(store, record):
    """Remove this operation's own clean registered checkout of its target, if it is still there."""
    source = _plain(store.work / ("candidate-" + record["request_id"]))
    if record["candidate_source"] != str(source):
        raise UpdateError("candidate cleanup ownership differs; files retained")
    if source.exists():
        _candidate_revision(store, source)
        publication = record.get("candidate_config")
        if _first_upgrade_candidate_stage(record, "retire-render"):
            # A refusal may resume here with no candidate render left to inspect.
            publication = _check_predecessor(store, record).get("candidate_config")
            if publication is None:
                raise UpdateError("cannot verify the original declaration paths")
        if publication is not None:
            protect_declaration_links(publication, source)
        _git(store.installation, "worktree", "remove", str(source))
    # Absence covers an interrupted successful removal; never prune unrelated
    # worktrees or force removal of a dirty/unrecognized checkout.


def _prepare_job_support(store):
    """Retain the whole stdlib package from the previous checkout before native effects."""
    _prepare_quiet_support(store)
    record = store.load()
    if record.get("job_support") is not None:
        return _retained_job(store)
    if _head(store.installation) != record["before"]:
        raise UpdateError("independent job support requires the unchanged previous checkout")
    # A job is not dispatchable just because the foreground quiet reader was
    # prepared. Promote its verified manifest only when binding a job.
    if "supervision_runtime.py" in record["quiet_support"]:
        native, _ = _support_paths(store, record)
        source = store.installation.source / "claudlobby"
        hashes = {name: _retain_file((store.installation.native if name == "supervisor-caller.py" else source) / name,
                                     native / name) for name in _FLAT_SUPPORT}
        if _head(store.installation) != record["before"]:
            raise UpdateError("source changed while retaining independent job support")
    else:
        hashes = record["quiet_support"].pop("standalone", None)
    if not hashes:
        raise UpdateError("independent updater support is incomplete")
    record["job_support"] = hashes
    store.save(record)
    return _retained_job(store)


def _load_support(record, native, directory, hashes):
    """Import only after checking the complete retained package."""
    legacy = native == directory
    if legacy:
        expected = _FLAT_SUPPORT
    else:
        expected = {path.name for path in directory.iterdir()}
        if "__init__.py" not in expected or any(not name.endswith(".py") for name in expected):
            raise UpdateError("independent updater support is incomplete")
    if set(hashes) != expected:
        raise UpdateError("independent updater support is incomplete")
    for name, digest in hashes.items():
        path = _plain(directory / name)
        if not path.is_file() or _digest(path.read_bytes()) != digest:
            raise UpdateError("retained independent updater support changed")
    # Import the unchanged canonical modules under a private package so their
    # relative imports remain intact. No activation or application policy copy.
    name = "_claudlobby_update_" + record["request_id"].replace("-", "")
    for key in tuple(sys.modules):
        if key == name or key.startswith(name + "."):
            del sys.modules[key]
    package = types.ModuleType(name)
    package.__path__ = [str(directory)]
    # Share exception identity with the running updater, including its single-file entry.
    package.UpdateError = UpdateError
    sys.modules[name] = package
    if legacy:
        sys.modules[name + ".git_update"] = sys.modules[__name__]
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        jobs = importlib.import_module(name + ".update_job")
        inventory = importlib.import_module(name + ".supervision_inventory")
        locations = importlib.import_module(name + ".installation")
        runtime = importlib.import_module(name + ".supervision_runtime")
        if "supervisor_systemd.py" in hashes:
            # Resolve lazy platform imports while the retained directory is read-only.
            importlib.import_module(name + ".supervisor_systemd")
            importlib.import_module(name + ".supervisor_launchd")
    finally:
        sys.dont_write_bytecode = previous
    return jobs, inventory, locations, runtime


def _retained_job(store, *, deadline=None):
    """Load a fixed verified stdlib support package, never the mutable application."""
    record = store.load()
    native, directory = _verify_quiet(store, record)
    jobs, inventory, locations, _ = _load_support(record, native, directory, record.get("job_support", {}))
    installation = locations.read_installation(store.installation.directory)
    adapter = inventory.Adapter(types.SimpleNamespace(native=native))
    if deadline is not None:
        # Includes the domain check below. The canonical adapter reaps its own
        # read subprocess on timeout, without touching the supervised job.
        run = adapter.runner
        def bounded(command, *, timeout, **kwargs):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UpdateError("updater observation timed out")
            return run(command, timeout=min(timeout, remaining), **kwargs)
        adapter.runner = bounded
    binding = record.get("updater_job")
    if binding is not None and binding.get("manager") == "Darwin":
        target = binding.get("target")
        label = jobs.update_job_label(installation)
        domains = {f"gui/{os.getuid()}", f"user/{os.getuid()}"}
        if not isinstance(target, str) or target not in {f"{domain}/{label}" for domain in domains}:
            raise UpdateError("retained updater target differs from its installation or current user")
        selected = target.rsplit("/", 1)[0]

        def placement(reader):
            # The previous updater may have frozen a module that predates catalog().
            text = reader.catalog() if hasattr(reader, "catalog") else reader.read("svc_inventory_catalog")
            return inventory._catalog(text)

        try:
            manager, domain, _, _, _ = placement(adapter)
            if manager == "Darwin" and selected == f"gui/{os.getuid()}" and domain == f"user/{os.getuid()}":
                # Only the original bound GUI target licenses the existing same-UID
                # pivot. A new installation still selects its observed domain.
                adapter = adapter.in_selected_gui(target)
                manager, domain, _, _, _ = placement(adapter)
        except inventory.InventoryError as exc:
            raise UpdateError("retained updater native domain cannot be verified") from exc
        if manager != "Darwin" or domain != selected:
            raise UpdateError("native adapter domain differs from the retained updater job")
    return jobs, installation, adapter



def _retained_caller(adapter, path, target, pid):
    """An interrupted request keeps its verified adapter, including pre-package snapshots."""
    if hasattr(adapter, "caller_status"):
        return adapter.caller_status(path, target, str(pid))
    return adapter.call("svc_activation_assert_external", path, target, str(pid)).returncode


def _authorize_retained_operator(store, adapter, *, batch=False):
    """Continue from retained native bindings when src/env are unavailable."""
    if any(key in os.environ for key in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE")):
        raise UpdateError("host update requires an operator outside generated bot context")
    record = store.load()
    units = []
    for key, progress in {**record["consumers"], **record.get("stays", {})}.items():
        row = progress["intent"]
        if not row["installed"] or "@." in key:
            continue
        units.append((row["installed"][0]["path"], key))
    binding = record.get("updater_job")
    if binding is not None:
        units.append((binding["installed"], binding["target"]))
    if not units:
        raise UpdateError("current host has no retained native ancestry evidence")
    if batch:
        # The installed observer can ask the retained supervisor about all
        # installed units in one call. Only a complete external answer passes.
        if hasattr(adapter, "caller_statuses"):
            external = adapter.caller_statuses(str(os.getpid()), units) == (0,) * len(units)
        else:
            # Older retained adapters expose only the shell record.
            verdict = adapter.call("svc_activation_assert_external_each", str(os.getpid()),
                                   *(part for pair in units for part in pair))
            external = verdict.returncode == 0 and verdict.stdout == "0\n" * len(units)
        if not external:
            raise UpdateError("operator ancestry is managed or cannot be verified")
        return
    for path, target in units:
        if _retained_caller(adapter, path, target, os.getpid()) != 0:
            if binding and target == binding["target"]:
                raise UpdateError("operator ancestry belongs to the updater or cannot be verified")
            raise UpdateError("operator ancestry is managed or cannot be verified")


def _check_bound_job(store, jobs, installation, adapter):
    """Keep the original native target/domain; a caller context never relocates it."""
    record = store.load()
    binding = record.get("updater_job")
    if binding is None:
        raise UpdateError("independent native job has no retained binding")
    actual = jobs._definition(installation, adapter, Path(record["native_install_directory"]),
                              native_target=binding["target"])
    if (binding["manager"] != actual.manager or binding["target"] != actual.target
            or binding["source"] != str(actual.source) or binding["installed"] != str(actual.installed)
            or binding["sha256"] != _digest(actual.content)):
        raise UpdateError("native updater differs from retained operation binding/domain")
    return actual


def _dispatch_update_job(store):
    """Freeze each coordinator dispatch; native observation decides attach/resume."""
    jobs, installation, adapter = _retained_job(store)
    record = store.load()
    directory = Path(record["native_install_directory"])
    _check_bound_job(store, jobs, installation, adapter)
    observed = jobs.observe_update_job(installation, adapter, directory,
                                       native_target=record["updater_job"]["target"])
    prior = record.get("job_dispatch")
    if observed["state"] in {"running", "starting"}:
        return {"request_id": record["request_id"], **observed, "dispatch": "attached"}, None
    if observed["state"] not in {"inactive", "failed"}:
        raise UpdateError("independent updater job is not enrolled and inactive")
    if prior and record.get("update_intent") and untouched_update(record):
        # A pending handoff can outlive the original approval and source.
        _application_stage(store, "check-inputs")
        record = store.load()
        _check_dispatch_decision(store, record)
    # A run that was killed could tell no one. The dispatch after it records its event (#3529).
    killed = (deepcopy(record) if (prior or {}).get("state") == "entered" and not record.get("job_outcome")
              and _pending(record) and "entered" in record.get("runner_progress", {}) else None)
    record["job_dispatch"] = {"state": "pending", "attempt": 1 if prior is None else prior["attempt"] + 1}
    # A new dispatch starts its own clock, and no earlier run's outcome speaks for it.
    record["job_clock"] = {"pending_at": _epoch()}
    _begin_progress(record, entering=False)
    store.save(record)
    if killed is not None:
        _record_event("host_update_stopped", store, killed,
                      (stopped_view(killed) or _ended_silently(killed))["message"])
    attempt = record["job_dispatch"]["attempt"] if record.get("update_intent") else None
    return None, (jobs, installation, adapter, directory, record["updater_job"]["target"], attempt)


def _canonical_request_id(value):
    try:
        return str(uuid.UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def _require_expected_request(record, expected_request_id, state=None):
    """An attachment or continuation cannot adopt a replacement operation. With ``state``, the folder of the
    records, an update that was closed answers with what happened to it."""
    if expected_request_id is None:
        return
    if not _canonical_request_id(expected_request_id):
        raise UpdateError("expected request must be one canonical UUID")
    if record is None or record["request_id"] != expected_request_id:
        raise UpdateError(_no_longer_current(state, expected_request_id))


def _no_longer_current(state, request_id):
    closed = None if state is None else _read_closed(state, request_id)
    return (f"original update request {request_id} is no longer current" if closed is None
            else f"Update {request_id} was closed at {_utc(closed['at'])}: {_closed_words(closed)}")


def team_preparation(record):
    """A first install that names team files, or an addition: the records a Launch dispatches."""
    scope = record.get("initialization_scope")
    return bool(isinstance(scope, dict) and scope.get("manifests")) or record.get("addition_scope") is not None


def unconsented_candidate(record):
    """An unfinalized preparation that nothing has consented to or acted on.

    Its prepare (or render) stage stopped before finalizing: the record keeps its
    frozen intent (request, before, target, dependencies and scopes) and no
    consumer, job, dispatch, maintenance or Git cutover. Such a candidate render
    is retired and made again from current inputs when the operation continues,
    except for a preflighted proposal held for canary review. A refusal whose
    cause was fixed (a host policy not selected, say) therefore does not
    replay the same stale render for good. Once finalized, bound or dispatched,
    the render is the operation's consent and is always retained.
    """
    return (isinstance(record, dict) and record.get("phase") == "prepare"
            and record.get("finalized", True) is False
            and record.get("maintenance") is False and record.get("git_complete") is False
            and "consumers" not in record
            and all(record.get(key) is None for key in ("job_dispatch", "updater_job", "job_support")))


def _require_continuable(record, expected_request_id, state=None):
    """`continue --expected-request`: the named record, and never a team preparation nothing dispatched."""
    _require_expected_request(record, expected_request_id, state)
    if team_preparation(record) and record.get("job_dispatch") is None:
        raise NotContinuable(f"update request {expected_request_id} is a team preparation that was never "
                             "dispatched; only its Launch dispatches it")


#: What `host update continue` and `host update status` say of a first team that is ready to start.
TEAM_PREPARED = "The team is prepared, not started."
BOT_PREPARED = "The bot is prepared, not started."


def _undispatched_first_team(record):
    """A first installation's team that nothing has dispatched."""
    return (record is not None and team_preparation(record) and record.get("addition_scope") is None
            and record.get("job_dispatch") is None)


def unprepared_first_team(record):
    """A first team that nobody was told is prepared: its preparation was refused or interrupted.

    `prepared_untold` stands from before its preparation until a command answers "prepared", so a stage that
    outlived the command that ran it counts as well."""
    return _undispatched_first_team(record) and (record["phase"] == "prepare" or record.get("prepared_untold", False))


def added_bot(record):
    """The one bot, by ``fleet`` and ``name``, that this record brings to a team already here: an addition's, or the one of
    a reviewed change. None for any other record."""
    edit = record.get("mission_edit") or {}
    return edit if edit.get("kind") == "bot" else (record.get("addition_scope") or {}).get("bot")


def _unfinished_preparation(record):
    """A preparation that was refused or interrupted, or is still at work.

    The prepare stage freezes the render and scope, then still checks the publication and the
    dependencies; only its end moves the record on to ``quiesce``. Until then nothing is dispatched
    or stopped."""
    return (record is not None and record.get("phase") == "prepare"
            and record.get("maintenance") is False and record.get("git_complete") is False
            and all(record.get(key) is None for key in ("job_dispatch", "updater_job", "job_support")))


def unfinalized_addition(record):
    """An addition whose preparation did not finish: the person was told the team did not start."""
    return _unfinished_preparation(record) and record.get("addition_scope") is not None


def unfinalized_update(record):
    """An ordinary update, or a mission or project change, whose preparation did not finish. A first install and a
    sealed conversion are never read as one: each has its own way back."""
    return _unfinished_preparation(record) and all(record.get(key) is None for key in (
        "addition_scope", "initialization_scope", "conversion_scope"))


def _addition_temporary(path, request_id):
    """Where a team start writes a team file before linking it into place: hidden, so no render reads it."""
    return path.with_name(f".{path.name}.{request_id}")


def set_aside_path(path, request_id):
    """Where clearing keeps a team file whose bytes are not the ones its addition approved."""
    return path.with_name(f"{path.name}.set-aside-{request_id}")


def _retire_candidate_render(store, record):
    """Retire the candidate render of a record nothing consented to, when it has one; returns the record."""
    if (record.get("candidate_render") or record.get("render_retirement") is not None
            or os.path.lexists(store.work / "render")):
        _application_stage(store, "retire-render")
        return store.load()
    return record


def _clear_team_file(path, digest, request_id):
    """Remove a stopped addition's team file when its bytes are the approved ones. Other bytes (an
    edit by hand after the stop) are never deleted: the file is renamed beside itself, so renders go
    on, and where it was kept is returned."""
    _addition_temporary(path, request_id).unlink(missing_ok=True)
    aside = None
    if not path.is_symlink() and path.is_file() and _digest(path.read_bytes()) == digest:
        path.unlink()
    elif os.path.lexists(path):
        aside = set_aside_path(path, request_id)
        os.rename(path, aside)
    if path.parent.is_dir():
        _sync(path.parent)
    try:
        path.parent.rmdir()  # only when nothing else is in it
        _sync(path.parent.parent)
    except OSError:
        pass
    return aside


def _discard_candidate_checkout(store, record):
    """The own checkout of an addition or an update that is being closed, if it has one: removed by force, since
    a hard stop may have left it part made. A stop during ``git worktree add`` leaves it locked
    ("initializing"), which only a doubled ``--force`` removes. One Git cannot remove stays under this
    request id, which nothing reuses."""
    if record.get("candidate_source") is None:
        return
    if _first_upgrade_candidate_stage(record, "retire-render"):
        # Git can stop mid-add, before we verified the checkout or ran its renderer.
        # Nothing reuses this request's path. Leave its contents alone and finish closing.
        if record["phase"] == "prepare" and not record.get("candidate_python"):
            _say(f"Kept the unfinished checkout for {record['request_id']}. "
                 "Once this request closes, run the first-upgrade check again.")
            return
        return _remove_candidate_checkout(store, record)
    source = _plain(store.work / ("candidate-" + record["request_id"]))
    if record["candidate_source"] != str(source):
        raise UpdateError("candidate cleanup ownership differs; files retained")
    if source.exists():
        _git(store.installation, "worktree", "remove", "--force", "--force", str(source), check=False)


def replaced_record(store, request_id):
    """Where the finished update that an addition or an ordinary update replaces waits until that one ends."""
    return store.state / f"update-before-{request_id}.json"


def can_end(store, record):
    """Whether a closing finds the record that is to stand after it: a mission or project change stays on record
    itself, as refused, and any other update needs the one it replaced."""
    return record.get("mission_edit") is not None or replaced_record(store, record["request_id"]).is_file()


def _drop_replaced(store):
    for path in store.state.glob("update-before-*.json"):
        path.unlink(missing_ok=True)


def _keep_replaced(store, record, request_id, *, require_basis=None):
    """Retire the render of ``record``, the finished update that ``request_id`` is about to replace, and keep
    the record beside it: ``null`` when there is none.

    Retiring its render notes in the record which files go. The copy keeps that note, because the render is
    gone, but the file's time stays the one the update was saved at: status reads it from there."""
    if not require_basis:
        _drop_replaced(store)
    kept = replaced_record(store, request_id)
    if record is None:
        _write(kept, b"null")
        return
    finished = store.state / "update.json"
    written = finished.stat()
    saved = written.st_atime_ns, written.st_mtime_ns
    try:
        if not record.get("declined_render"):
            _application_stage(store, "retire-render", **({"require_basis": require_basis} if require_basis else {}))
    finally:
        os.utime(finished, ns=saved)
    _write(kept, finished.read_bytes())
    os.utime(kept, ns=saved)


def _check_predecessor(store, record):
    """Return the saved predecessor only if it proves the same publication."""
    kept = _plain(replaced_record(store, record["request_id"]))
    previous = read_update(store.installation, reader=lambda _: kept.read_bytes())
    if (not previous or _pending(previous) or previous["request_id"] == record["request_id"]
            or previous.get("retired_basis", previous.get("publication_basis")) != record["publication_basis"]):
        raise UpdateError("cannot verify the previous publication; keep this request for inspection")
    return previous


def _put_back_replaced(store, request_id):
    """The one step that ends a clearing: the kept record stands again. Returns it, or None for none."""
    kept, standing = replaced_record(store, request_id), store.state / "update.json"
    current = store.load()
    if current.get("update_intent"):
        previous = _check_predecessor(store, current)
        if (_first_upgrade_candidate_stage(current, "retire-render") and untouched_update(current)
                and current["job_dispatch"]["state"] in {"entered", "finished"}):
            # The unit is shared. Restore the predecessor and the identity of the
            # last worker together, even if the process dies during this close.
            previous["first_worker_refusal"] = {"request_id": request_id, "attempt": current["job_dispatch"]["attempt"]}
            previous.pop("completion_verified", None)
            _write(kept, json.dumps(previous, sort_keys=True).encode())
    if kept.is_file() and kept.read_bytes() != b"null":
        os.replace(kept, standing)
    else:
        standing.unlink()
        kept.unlink(missing_ok=True)
    _sync(store.state)
    return store.load()


def _stand_refused(store, record, reason):
    """The one step that ends the closing of a mission or project change: its own record stands on, as refused. The
    next change or update may take its place, and only then is its receipt archived, as every change's is
    (``UpdateStore.save``)."""
    kept = ("schema", "installation", "data_root", "request_id", "before", "target", "dependencies", "mission_edit",
            "settled_before", "publication_basis")
    refused = {**{key: record[key] for key in kept if key in record}, "config_fingerprint": None, "finalized": False,
               "scope": {}, "quiet": {}, "phase": "done", "maintenance": False, "git_complete": False,
               "mission_refused": True, "config_committed": False, "health_errors": {},
               "stage_error": {"stage": record["phase"], "detail": reason}}
    if record["phase"] == "prepare" and isinstance(record.get("stage_error"), dict):
        refused["stage_error"] = record["stage_error"]
    _write(store.state / "update.json", json.dumps(_validate(store.installation, refused), sort_keys=True,
                                                   separators=(",", ":")).encode())
    _sync(store.state)
    return store.load()


def _clear_team_files(record):
    """The team files a stopped addition wrote; returns where a changed one was kept."""
    aside = (_clear_team_file(Path(name), digest, record["request_id"])
             for name, digest in (record.get("addition_scope") or {}).get("manifests", {}).items())
    return [str(path) for path in aside if path is not None]


def _say_kept(kept):
    if kept:
        _say("update: a changed team file was kept at " + ", ".join(kept))


def untouched_update(record, *, dispatched=True):
    """A prepared addition, mission or project change, or ordinary update that was dispatched and has touched
    nothing: no bot, timer or other service stopped, parked or asked for its checkpoint, and nothing committed.
    With ``dispatched`` False, one that was never dispatched.

    A bot that a person stopped meanwhile is not on the record, so it does not count. A first install and a
    sealed conversion are never read as untouched: each has its own way back."""
    return (isinstance(record, dict) and record.get("phase") == "quiesce" and record.get("finalized", True) is True
            and record.get("maintenance") is False and record.get("git_complete") is False
            and not record.get("config_committed") and (record.get("job_dispatch") is not None) is dispatched
            and all(record.get(key) is None for key in ("initialization_scope", "conversion_scope"))
            and isinstance(record.get("consumers"), dict)
            and not any(item.get(key) for item in record["consumers"].values()
                        for key in ("stop", "park", "checkpoint_operation", "checkpoint", "checkpoint_state",
                                    "session_gone", "restore")))


def stops_begun(record):
    """Whether this update has stopped anything, or has begun to."""
    return any(item.get("stop") for item in record["consumers"].values())


def changed_words(record):
    """What a person reads when a file changed after an untouched update was prepared, with both ways out;
    None for any other record. The stage that looks (``note_changed_input``) keeps the file on the record."""
    changed = record.get("changed_input") if untouched_update(record) else None
    if not isinstance(changed, dict):
        return None
    adds, edits = record.get("addition_scope") is not None, record.get("mission_edit") is not None
    said = _changed_since(record, changed["path"]) + " No bot was stopped. "
    if record.get("update_intent") == "settings":
        return said + f"Check the change before continuing the original request with {_continue_command(record)}."
    if (down := changed["down"]) and not changed["can_close"]:
        return said + (f"{', '.join(down)} went down since, and only this update starts {'it' if len(down) == 1 else 'them'} "
                       "again. Undo the change, then run host update continue.")
    if not changed["can_close"]:  # prepared by an updater that did not keep the record this one replaced
        return said + "To go on, undo the change, then run host update continue."
    if edits:
        return f"{said}Nothing was changed.{_went_down(down)}{_start_again(down, *_CHANGE_AGAIN)}"
    return said + ("To take the change in, run host update continue to clear this start, then plan it again. "
                   "To go on without the change, undo it, then run host update continue." if adds else
                   "To take the change in, run host update apply again. To go on without it, undo the change, "
                   "then run host update continue.")


def _changed_since(record, path):
    return (f"{_redacted(_short_paths(record, path))} changed after "
            + ("you started this." if record.get("addition_scope") is not None
               or record.get("mission_edit") is not None else "this update started."))


_STARTUP_BLOCKED = "Claude startup blocked before stopping anything."


def waited_words(record):
    """What a person reads when an update gave up before its first stop, because a bot was at work to the end of the
    wait or could not be looked at, or a command never paused (``update_operation`` notes it), with the way on; None for
    any other record."""
    out = (record or {}).get("waited_out")
    if out is None:
        return None
    if out["can_close"]:
        edits = record.get("mission_edit") is not None
        if out.get("startup") and (intent := record.get("update_intent")):
            step = "Retry the software update" if intent == "software" else "Review the settings change again"
            return f"{_held_up(record)} Nothing was stopped." + _start_again(out["down"], step, "after resolving the cause")
        return (f"{_held_up(record)} Nothing was stopped{' or changed' if edits else ''}.{_how_to_help(out)}"
                + _start_again(out["down"], *(_CHANGE_AGAIN if edits else ())))
    said, down = f"{_held_up(record)} Nothing was stopped.", out["down"]
    if pane := _pane(out):
        said += f" Look at {pane}."
    if down:
        said += (f" {_named(down)} went down since, and only this update starts "
                 f"{'it' if len(down) == 1 else 'them'} again.")
    return f"{said} Run {_continue_command(record)} to go on with it."


def _ran_out(record):
    """An update that gave up before its first stop, and that nobody has to go on with: it closes by itself. A mission
    or project change does so whatever ended its run: open, it would hold back every approval, stop and other change,
    and who asked for it can ask again. It stays only for a bot that this update alone can start again, so whoever
    closes one looks at the bots first (``update_operation.look_again`` keeps the answer as ``looked``)."""
    if not untouched_update(record):
        return False
    if record.get("mission_edit") is None:
        return bool((record.get("waited_out") or {}).get("can_close"))
    return record.get("job_outcome") is not None and (record.get("looked") or {}).get("can_close", True)


def _who(out):
    return [] if out.get("command") or out.get("startup") else out.get("busy") or [out["unread"]]


def _held_up(record):
    """What kept the update from its first stop."""
    out = record["waited_out"]
    if out.get("startup"):
        return out["startup"]
    if out.get("command"):
        return f"This change needs a moment without any claudlobby command, and none came in {_minutes(out['limit_s'])}."
    if out.get("unread"):
        why = _redacted(_short_paths(record, out["why"]))[:200].rstrip(".")
        return f"{out['unread']} could not be looked at: {why}."
    busy = out["busy"]
    if out.get("up"):
        return f"{_named(busy)} {'were' if len(busy) > 1 else 'was'} not stopped."
    return f"{_named(busy)} {'were' if len(busy) > 1 else 'was'} still at work after {_minutes(out['limit_s'])}."


def _pane(out):
    """Whose pane says what kept the update; None when no bot did, or all of these went down since."""
    if any(name.rpartition("/")[2] not in out["down"] for name in _who(out)):
        return "its pane" if len(_who(out)) == 1 else "their panes"


def _how_to_help(out):
    """What a person can do for the next update, which does not wait for a stopped bot and leaves it stopped."""
    pane, down = _pane(out), out["down"]
    return ((f" Look at {pane}, or stop {'it' if pane == 'its pane' else 'them'} with claudlobby bot stop NAME."
             if pane else "") + _went_down(down))


def _went_down(down):
    return f" {_named(down)} went down since and can start again." if down else ""


#: The way on after a mission or project change that was refused: its approval was for that one request.
_CHANGE_AGAIN = "Preview the change again", "to make it"


def _start_again(down, step="Run claudlobby host update apply", why="to start again"):
    if not down:
        return f" {step} {why}."
    up, one = ("it is", "it") if len(down) == 1 else ("they are", "one")
    return (f" {step} once {up} up. If {one} does not come up, look at it first: the next update takes a bot "
            "that is down as stopped.")


def _named(bots):
    """The first of these names in one line, and how many more there are."""
    named = bots if len(bots) <= _BOTS_NAMED else [*bots[:_BOTS_NAMED], f"{len(bots) - _BOTS_NAMED} more"]
    return f"{', '.join(named[:-1])} and {named[-1]}" if len(named) > 1 else named[0]


def _look_for_a_change(store, record):
    """``changed_words`` from the files as they are now, for an untouched update whose job has ended and said
    how; None when nothing changed, or for any other record, which goes on as it always has."""
    if not untouched_update(record) or not record.get("job_outcome"):
        return None
    jobs, installation, adapter = _retained_job(store)
    _authorize_retained_operator(store, adapter)
    _check_bound_job(store, jobs, installation, adapter)
    observed = jobs.observe_update_job(installation, adapter, Path(record["native_install_directory"]),
                                       native_target=record["updater_job"]["target"])
    if observed["state"] not in {"inactive", "failed"}:
        return None
    return changed_words(_application_stage(store, "check-inputs"))


def _why_it_stopped(record):
    """The reason that the record keeps of its last run, as one sentence."""
    return ((_no_way_on(_stage_reason(record, (record.get("stage_error") or {}).get("detail")))
             or "It stopped before it began").rstrip(".") + ".")


def _no_way_on(reason):
    """The reason without the way on that some of them end with: a change that is refused has another one."""
    return reason.replace(", then run claudlobby host update continue", "")


def _closed_path(state, request_id):
    return state / "closed-updates" / f"{request_id}.json"


def _read_closed(state, request_id):
    """What is kept of an update that was closed, by its request id; None for any other."""
    if not _canonical_request_id(request_id):
        return None
    try:
        kept = json.loads(_closed_path(Path(state), request_id).read_bytes())
        return kept if kept["request_id"] == request_id and type(kept["at"]) is int else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _closed_words(closed):
    if closed.get("refused") and not closed.get("down") and "run claudlobby host update apply" in closed["reason"]:
        return closed["reason"]  # it ends with its own way on
    if intent := closed.get("update_intent"):
        step = "Retry the software update" if intent == "software" else "Review the settings change again"
        return closed["reason"] + _start_again(closed.get("down"), step, "after resolving the cause")
    return closed["reason"] + ("" if closed.get("needs_yes") else " Plan it again." if closed["addition"] else
                               _start_again(closed.get("down"), *_CHANGE_AGAIN) if closed.get("edit") else
                               " Once that is put right, run host update apply." if closed.get("refused") else
                               _start_again(closed.get("down"), "Run host update apply"))


def closing_update(store, record):
    """What is kept of the standing record's closing, when that stopped part way; None otherwise. A mission or project
    change that stands as refused is closed to the end."""
    return None if record is None or record.get("mission_refused") else _read_closed(store.state, record["request_id"])


def never_dispatched_start(store, record):
    """A new team's start that was prepared to the end and never dispatched, whose replaced record is kept."""
    return (untouched_update(record, dispatched=False) and bool((record.get("addition_scope") or {}).get("manifests"))
            and replaced_record(store, record["request_id"]).is_file())


def _note_closing(store, record, reason, *, file=None, by_itself=False, down=(), refused=False):
    """Keep why ``record`` is closed: from here on every entry finishes the closing before its own work."""
    path, edits = _closed_path(store.state, record["request_id"]), record.get("mission_edit") is not None
    stands = None if edits else json.loads(replaced_record(store, record["request_id"]).read_bytes())
    # An interrupted first close can leave this shared unit failed after the predecessor stands again.
    first_worker = (_first_upgrade_candidate_stage(record, "retire-render") and untouched_update(record)
                    and record["job_dispatch"]["state"] in {"entered", "finished"} and (refused or by_itself))
    path.parent.mkdir(mode=0o700, exist_ok=True)
    _sync(store.state)
    _write(path, json.dumps({
        "request_id": record["request_id"], "target": record["target"],
        "addition": record.get("addition_scope") is not None, "at": _epoch(), "file": file, "reason": reason,
        "by_itself": by_itself, "down": list(down), "refused": refused,
        **({"needs_yes": True} if refused and record.get("needs_yes") else {}),
        **({"first_worker": record["updater_job"], "first_attempt": record["job_dispatch"]["attempt"]}
           if first_worker else {}),
        **({"update_intent": record["update_intent"]} if record.get("update_intent") else {}),
        **({"edit": True, "busy": (record.get("waited_out") or {}).get("busy", [])} if edits else
           {"stands": stands and stands["request_id"]})}, sort_keys=True).encode())


def close_untouched_update(store):
    """Under the held lock, close an update that touched nothing because a file changed after it was prepared or
    because its wait for the bots ran out, or a team's start that was never dispatched, or go on with a closing that
    was begun; returns the record that stands again: the one it had replaced. A mission or project change stays on
    record itself, as refused: whoever asked for it reads there what became of it.

    The first step is the point of no return: from then on every entry finishes the closing before its own work
    (``clear_unfinalized_addition``), whatever the files say, because the render may be gone. Each step is safe
    to run again and the record goes last. The caller was admitted.
    """
    store._assert_locked()
    record = store.load()
    if record.get("update_intent"):
        _check_predecessor(store, record)
    if closing_update(store, record) is None:
        changed, adds = record.get("changed_input"), record.get("addition_scope") is not None
        edits, by_itself, down = record.get("mission_edit") is not None, _ran_out(record), []
        ended = "Nothing was stopped or changed." if edits else "Nothing was stopped, and the update was closed."
        if never_dispatched_start(store, record):
            file, reason = None, "This start stopped before anything of it ran, and the start was cleared."
        elif by_itself and (record.get("waited_out") or {}).get("can_close"):
            file, down = None, record["waited_out"]["down"]
            if startup := record["waited_out"].get("startup"):
                reason = f"{_STARTUP_BLOCKED} {startup} The update was closed."
            else:
                reason = f"{_held_up(record)} {ended}{_how_to_help(record['waited_out'])}"
        elif edits and by_itself:
            down = (record.get("looked") or {}).get("down", [])
            file = _redacted(_short_paths(record, changed["path"])) if changed else None
            why = _changed_since(record, changed["path"]) if changed else _why_it_stopped(record)
            reason = f"{why} {ended}{_went_down(down)}"
        elif edits or changed_words(record) is None or not changed["can_close"]:
            raise UpdateError("only an update that touched nothing can be closed")
        else:
            file = _redacted(_short_paths(record, changed["path"]))
            reason = _changed_since(record, changed["path"]) + " No bot was stopped, and " + (
                "the start was cleared." if adds else "the update was closed.")
        _note_closing(store, record, reason, file=file, by_itself=by_itself, down=down)
    # A first upgrade retires through its own checkout. Before creation or
    # after removal, only a provably empty retirement can finish without it.
    retired = False
    if _first_upgrade_candidate_stage(record, "retire-render") and not os.path.lexists(store.work / "render"):
        if record["phase"] == "prepare" and not record.get("promotion"):
            retired = not record.get("candidate_render") and not record.get("render_retirement")
        else:
            # Approval keeps the frozen fingerprint and retirement intent even in prepare.
            retired = (record.get("render_retirement") or {}).get("fingerprint") == record["config_fingerprint"]
    if not retired:
        _application_stage(store, "retire-render")  # the marks on the bots, then the render
    _discard_candidate_checkout(store, record)
    if "promotion" in record:
        # The refusal or restored record can lack enrollment. Keep it
        # intact and retain the requirement independently of the decision.
        with suppress(FileExistsError):
            _write(store.state / "canary-promotion-required", b"required\n", replace=False)
    if record.get("mission_edit") is not None:
        return _stand_refused(store, record, closing_update(store, record)["reason"])
    kept = _clear_team_files(record)
    standing = _put_back_replaced(store, record["request_id"])
    _say_kept(kept)
    return standing


def _cut_off(exc):
    """Whether something from outside ended the work that ``exc`` tells of, such as a time limit, a signal or a
    program that could not be started. Nothing was refused then, and going on can succeed."""
    while exc is not None:
        if isinstance(exc, (OSError, subprocess.SubprocessError)):
            return not isinstance(exc, subprocess.CalledProcessError) or exc.returncode < 0
        exc = exc.__cause__
    return False


def _why_refused(store, record, exc):
    """Why a preparation refused, in a line a person may read anywhere, short enough that what follows it is read."""
    detail = _refusal_detail(store, exc)
    if not detail:
        while exc.__cause__ is not None:
            exc = exc.__cause__
        detail = _redacted(_short_paths(record, _said(exc)))
    detail = detail.removeprefix("Nothing was stopped or changed. ")  # what follows the reason says so
    return detail[:750] + "..." if len(detail) > 750 else detail.rstrip(".") + "."


def _closes_unprepared(store, record, *, replacing=False):
    """A review hold or a decline in progress must keep the original request."""
    if not unfinalized_update(record) or record.get("awaiting_review") or record.get("declined_render"):
        return False
    # An enrolled update can retry preparation or give way to an explicit repair before consent.
    if record.get("update_intent"):
        return can_end(store, record)
    if "promotion" in record and record.get("mission_edit") is None:
        if record.get("finalized", True):
            return not replacing and can_end(store, record)  # A hard refusal before dispatch, never a cut.
        return replacing and unconsented_candidate(record) and can_end(store, record)
    return can_end(store, record)


def close_refused_update(store, exc):
    """Close an ordinary update, or a mission or project change, that its own preparation refused with ``exc``, and
    return what a person reads.

    Nothing was stopped for it. Standing on, it would give the same refusal again and hold back every other
    update, the one with the repair included (#2733). None for an update that was cut off, which `continue` goes on
    with, and for any record that is not closed here: it stays as it is. A change that was cut off is closed too:
    whoever approved it is told that nothing was changed.
    """
    record = store.load()
    edits = record.get("mission_edit") is not None
    if not _closes_unprepared(store, record) or _cut_off(exc) and not edits:
        return None
    try:
        why = _why_refused(store, record, exc)
        _note_closing(store, record, f"{_no_way_on(why)} Nothing was stopped or changed." if edits else
                      ("The settings change" if record.get("update_intent") == "settings" else f"The update to {record['target']}")
                      + (" needs your yes: " if record.get("needs_yes") else " was refused while it was being prepared: ") +
                      f"{why} Nothing was stopped, and the update was closed.",
                      by_itself=True, refused=True)
        close_untouched_update(store)
    except Exception as failed:
        _say(f"claudlobby update: this update is not closed to the end: {_reason(record, failed)}")
        closed = closing_update(store, record)
        return closed and _closing_view(closed)["message"]
    return _closed_words(closing_update(store, record))


def _admit_another(store, target, from_prepared_remote):
    """Ask the operator, the fetch and the order of versions before the update on record is closed for another one:
    a refusal here leaves that one as it is. The other commit's own dependency lock is read only after the closing
    (``prepare_target``). Returns the commit it goes to."""
    _authorize_operator(store)
    if from_prepared_remote:
        target = _fetch_prepared_target(store.installation, target)
    _require_fast_forward(store.installation, _head(store.installation), target)
    return target


def _close_for_another(store, record):
    """Close an ordinary update, or a change, that was cut off while it was being prepared, because another update is
    asked for; returns the record that stands then."""
    if record.get("mission_edit") is not None:
        why = "The change was still being prepared when an update was asked for. Nothing was stopped or changed."
    else:
        why = (f"The update to {record['target']} was still being prepared when another one was asked for. Nothing was "
               "stopped, and the update was closed.")
    _note_closing(store, record, why)
    return close_untouched_update(store)


def clear_unfinalized_addition(store, *, admitted=False, own_starts=(), goes_on=False):
    """Under the held lock, clear an addition whose preparation did not finish; returns the
    record that stands: the finished update it had replaced, or None when that was not kept.

    A team file that no committed configuration lists fails every render, so each entry that prepares
    an update runs this first. There is something to clear only after the current application's
    operator gate admits the caller (``admitted``: it already has), so a refused caller clears nothing.
    Each step is safe to run again and the record goes last, so an interrupted clearing finishes at
    the next entry. A team start whose request id no longer names the record was cleared; its own row
    is its caller's. An addition whose preparation finished is cleared only when it is a team's start that was
    never dispatched and its request id is one of ``own_starts``, the caller's own: the person plans it again.
    An update whose closing stopped part way (``close_untouched_update``) is closed to the end first, and so is one
    that gave up before its first stop and whose job was cut off before it closed it: the lock says that no job is at
    work. When that one leaves bots down, as after a restart of the computer, the caller ends here, unless it only
    ``goes_on`` with what stands: what it would prepare takes a bot that is down as stopped.
    """
    store._assert_locked()
    record = store.load()
    if closing_update(store, record) is None and _ran_out(record):
        if not admitted:
            _authorize_operator(store)
        admitted = True
        record = _application_stage(store, "check-inputs")  # the kept answer is old: the bots may be down since
    if (closing_update(store, record) is not None or _ran_out(record)
            or record is not None and record["request_id"] in own_starts and never_dispatched_start(store, record)):
        if not admitted:
            _authorize_operator(store)
        stands, closed = close_untouched_update(store), closing_update(store, record) or {}
        if closed.get("down") and not goes_on:
            raise UpdateError(_closed_words(closed))
        return stands
    if not unfinalized_addition(record):
        return record
    if not admitted:
        _authorize_operator(store)
    record = _retire_candidate_render(store, record)
    _discard_candidate_checkout(store, record)
    kept = _clear_team_files(record)
    standing = _put_back_replaced(store, record["request_id"])
    _say_kept(kept)
    return standing


def _clear_quietly(store):
    """Clearing after a refused or interrupted start the gate admitted; anything it cannot finish, the
    next entry finishes."""
    try:
        clear_unfinalized_addition(store, admitted=True)
    except Exception:
        pass


def _authorize_operator(store, **options):
    """The current application's operator gate and committed placement, with the runtime lock held."""
    stable = runpy.run_path(str(store.installation.cli), run_name="_update_operator_admission")
    runtime = stable["_runtime_lock"](store.installation)
    try:
        stable["_check_maintenance"](store.installation)
        return _application_stage(store, "authorize", **options)
    finally:
        os.close(runtime)


def _settings_changed(review):
    return bool(review["categories"] or review["changes"])


#: The settings of a Claude account say what may run without asking. No script and no bot says yes to a change of them.
_ACCOUNT_YES = ("The settings of a Claude account changed, and only you can say yes to that. Run claudlobby config apply in your "
                "own terminal")


def _changed_accounts(review):
    return (review.get("local_files") or {}).get("accounts")


def _close_empty_review(store, record):
    _note_closing(store, record, "Rechecking the interrupted empty review.", by_itself=True)
    close_untouched_update(store)


def review_settings(installation, request_id, effects, *, approve, typed=False):
    """Record a local decision for an already reviewed settings hold, never canary consent. ``typed``: a person gave it at
    the terminal that showed the review."""
    with UpdateStore(installation) as store:
        record = store.load()
        if (not record or record.get("update_intent") != "settings" or record["request_id"] != request_id
                or type(approve) is not bool or not record.get("awaiting_review")
                or not isinstance(effects, str) or not _SHA.fullmatch(effects) or record["review_effects"] != effects):
            raise NotContinuable("settings decision differs from the original request or planned effects")
        _authorize_operator(store)
        if closing_update(store, record):
            raise NotContinuable("finish closing the exact request first")
        if not approve:
            _decline_promotion(store, record)
        review = record.get("settings_review")
        if review and not _settings_changed(review):
            _close_empty_review(store, record)
            raise SettingsDeclined("an interrupted empty review cannot be approved")
        if not review or review.get("hold") or len(json.dumps(review)) > _PROGRESS_BYTES - 1024:
            raise UpdateError("cannot verify the complete settings review")
        if _changed_accounts(review) and not typed:
            raise UpdateError(_ACCOUNT_YES)
        record["settings_confirmation"] = effects
        store.save(record)
        return record


def _original_worker(store, record):
    jobs, installation, adapter = _retained_job(store)
    job = _check_bound_job(store, jobs, installation, adapter)
    directory = Path(record["native_install_directory"])
    observed = jobs.observe_update_job(installation, adapter, directory, native_target=job.target)
    if observed["target"] != job.target or store.load() != record:
        raise UpdateError("the original update worker changed during inspection")
    return jobs, installation, adapter, directory, observed


def _installed_notice(store, record):
    """A worker retained before restart notices has neither their reader nor their adapter.
    Ask the committed application to observe only, under the same request and update lock."""
    store._assert_locked()
    installation = store.installation
    python = installation.environment / "bin/python"
    try:
        result = subprocess.run(
            [str(python), "-I", "-B", "-c", _STAGE_IMPORT, str(installation.source),
             str(installation.directory), "observe-notice", str(store._fd), str(os.getpid()), record["request_id"]],
            cwd=store.root, env=_application_environment(installation, python), pass_fds=(store._fd,),
            capture_output=True, text=True, timeout=_LOOK_TIMEOUT, check=True)
        on = json.loads(result.stdout)
    except _READ_ERRORS as exc:
        raise UpdateError("restart notice enrollment unverified") from exc
    if store.load() != record:
        raise UpdateError("the original update changed during restart notice verification")
    return on


def _verify_notice_enrollment(store, record, jobs, installation, adapter, directory):
    notice = record.get("restart_notice") or {}
    on = (jobs.observe_restart_notice(installation, adapter, directory)
          if hasattr(jobs, "observe_restart_notice") else _installed_notice(store, record))
    if (type(on) is not bool or notice.get("on") is not on
            or notice.get("job") != ("in place" if on else "off")):
        raise UpdateError("restart notice enrollment unverified")


def _unverified_refusal_after_notice(record):
    """The predecessor's notice check cannot vouch for a later user of the same unit."""
    refusal = record.get("first_worker_refusal")
    if not record.get("notice_reconciled") or refusal is None:
        return False
    return not isinstance(refusal, dict) or type(refusal.get("verified_at")) is not int


def _require_previous_worker(store, record, *, verify_notice=False):
    """Check the original job under the update lock before replacing its record."""
    jobs, previous, adapter, directory, observed = _original_worker(store, record)
    state = observed["state"]
    verified = (record.get("notice_reconciled") or record.get("completion_verified"))
    if state != "inactive" and not (state == "failed" and verified and not _unverified_refusal_after_notice(record)):
        raise UpdateError("inspect the original update worker before another operation")
    now = _point()
    observation = {"key": _observation_key(record), "state": state, "deadline": now["monotonic"]}
    if progress_view(record, observation, now)["state"] != "healthy":
        raise UpdateError("previous update outcome unverified")
    if verify_notice:
        _verify_notice_enrollment(store, record, jobs, previous, adapter, directory)


def _completion_attempt(record):
    """An entered attempt with no final write, or the matching finished attempt.

    The worker can die after saving its result. Its exit signal need not be known.
    """
    dispatch = record.get("job_dispatch") or {}
    outcome = record.get("job_outcome")
    if not outcome:
        return dispatch.get("state") == "entered"
    return (dispatch.get("state") == "finished" and outcome.get("result") == "finished"
            and outcome.get("attempt") == dispatch["attempt"])


def _can_verify_completion(record):
    return (healthy_done(record) and not record.get("notice_reconciled")
            and not record.get("completion_verified") and _completion_attempt(record))


def _verify_completion(store, record):
    """Verify the completed restoration without replaying it or changing the worker's result."""
    authorized = _authorize_operator(store)
    observed = _observe_progress(store, record)
    frame = progress_view(record, observed, _point())
    if frame["state"] == "healthy":
        return {"update": record, "dispatch": "nothing_pending"}
    if frame["next"] != "continue":
        raise UpdateError("cannot verify the original worker and completed restoration")
    _installed_software(store, record, authorized)
    jobs, installation, adapter, directory, latest = _original_worker(store, record)
    if latest["state"] != observed["state"] or latest["state"] not in _INACTIVE:
        raise UpdateError("the original worker changed during verification")
    _verify_notice_enrollment(store, record, jobs, installation, adapter, directory)
    return _record_verified_completion(store, record)


def _record_verified_completion(store, record):
    # Keep the original evidence. This records the operator's independent check.
    record["completion_verified"] = {"attempt": record["job_dispatch"]["attempt"], "at": _epoch()}
    store.save(record)
    return {"update": record, "dispatch": "completion_verified",
            "message": "Verified the installed revision and completed restoration. No work was restarted."}


def _continue_notice(store, record):
    """Acknowledge the original final effect without dispatching another update."""
    _authorize_operator(store)
    jobs, installation, adapter, directory, observed = _original_worker(store, record)
    if observed["state"] in {"running", "starting"}:
        return {"update": record, "job": {**observed, "dispatch": "attached"}}
    if observed["state"] not in {"inactive", "failed"} or not record.get("git_complete"):
        raise UpdateError("inspect the original updater before continuing its restart notice")
    notice = record["restart_notice"]
    if hasattr(jobs, "observe_restart_notice"):
        result = jobs.set_restart_notice(installation, adapter, directory, on=notice["on"],
                                         preserve=record.get("update_intent") == "software")
    else:
        # An older worker can acknowledge a completed effect, never gain a new native write.
        on = _installed_notice(store, record)
        if type(on) is not bool or on is not notice["on"]:
            raise UpdateError("restart notice enrollment unverified")
        result = "in place" if on else "off"
    record["notice_reconciled"] = {"prior": notice.get("job"), "at": _epoch()}
    if record.get("stage_error"):
        record["notice_reconciled"]["error"] = record.pop("stage_error")
    notice["job"] = result
    store.save(record)
    return {"update": record, "dispatch": "notice_completed",
            "message": "Restart notice verified. No update was dispatched."}


def _pending_files(snapshot):
    """Count declaration files, never infer how many settings changed within them."""
    if not snapshot:
        return None
    count = 0
    for fleet in snapshot["fleets"].values():
        folder = Path(fleet["manifest"]).parent
        for key in ("fleet", "projects"):
            path = folder / (key + ".yaml")
            try:
                if path.exists() and not path.is_file():
                    return None
                content = path.read_bytes()
            except FileNotFoundError:
                content = None
            except OSError:
                return None
            expected = fleet[key]
            count += content != (expected.encode() if expected is not None else None)
    return count


def _installed_software(store, record, authorized, *, first_updater=None):
    """Require one complete installed revision even when no update will run."""
    installation = store.installation
    revision = _head(installation)
    if not record or not (settled_update(record) or record.get("declined_render")):
        raise UpdateError("verify the previous update before updating software")
    published = record["candidate_config"] if record.get("config_committed") else record.get("publication_basis")
    if not published:
        raise UpdateError("published settings unknown: no verified previous render")
    if not record.get("config_committed"):
        # A declined proposal or settled refusal keeps the preceding publication.
        enrolled = authorized.get("restart_notice")
        if type(enrolled) is not bool or enrolled is not published.get("restart_notice"):
            raise UpdateError("restart notice enrollment unverified")
    fingerprint = published.get("fingerprint", published.get("publication"))
    lock = record["dependencies"]["target" if record.get("config_committed") else "before"]
    if (authorized.get("revision") != revision or published["revision"] != revision
            or not fingerprint or authorized.get("publication") != fingerprint
            or _digest(_lock_bytes(installation, revision, "requirements-runtime.lock")) != lock):
        raise UpdateError("installed publication differs from the managed revision")
    # A restored checkout may predate the standalone package. Match setup's
    # choice from the installed revision, never from an untracked file.
    launchers = ("claudlobby/standalone/installation.py", "claudlobby/installation.py")
    tracked = _git(installation, "ls-tree", "--name-only", revision, "--", *launchers).stdout.decode().splitlines()
    if len(tracked) != 1 or tracked[0] not in launchers:
        raise UpdateError("managed revision must contain exactly one recognized launcher")
    # A declined proposal leaves both installed files untouched. Follow its
    # saved predecessors back to the request that actually published them.
    if tracked[0] == "claudlobby/installation.py" and record.get("declined_render"):
        seen = set()
        while record.get("declined_render"):
            if record["request_id"] in seen:
                raise UpdateError("repeated request in the previous publication")
            seen.add(record["request_id"])
            record = _check_predecessor(store, record)
        if record["request_id"] != published.get("request_id") or not healthy_done(record) or record["target"] != revision:
            raise UpdateError("cannot verify the request that published the installed revision")
    # A rollback to the flat layout keeps the original coordinator for this
    # request's package snapshot, including status and completion verification.
    # Only its exact Git bytes are valid, even after an interrupted restore.
    retained = (tracked[0] == "claudlobby/installation.py" and healthy_done(record)
                and record["target"] == revision and _needs_package_reader(record))
    updater = "claudlobby/git_update.py"
    header = f"#!{authorized['interpreter']}\n".encode()
    for target, name in ((installation.cli, tracked[0]), (installation.bin / "claudlobby-update", updater)):
        if not _plain(target).is_file() or not os.access(target, os.X_OK):
            raise UpdateError("installed launcher or updater differs from the managed revision")
        if name == updater and retained:
            content = _git(installation, "cat-file", "blob", f"{record['before']}:{name}").stdout
        else:
            content = _plain(installation.source / name).read_bytes()
        installed = target.read_bytes()
        if installed == header + content:
            continue
        # Only the pinned installer can recognize its own entry after a pre-cutover close.
        if not (_first_upgrade_source(revision) and name == updater and not retained
                and first_updater is not None and installed == header + _plain(first_updater).read_bytes()):
            raise UpdateError("installed launcher or updater differs from the managed revision")
    return revision


def _check_selection(record, intent, target, expected, *, continuing):
    """A new selection can never consent to, close or revive an earlier operation."""
    if _can_verify_completion(record) and not record.get("job_outcome"):
        raise UpdateError("previous update outcome unverified")
    if not _pending(record):
        return
    if _notice_incomplete(record):
        raise NotContinuable("finish the restart notice on the original request first")
    if intent or record.get("update_intent"):
        if (intent or not continuing or not expected or record["request_id"] != expected
                or target is not None):
            raise NotContinuable("update pending: inspect or continue its original request")


def _prepare_update_locked(store, *, target=None, initialization=None, prepare_only=False, expected_request_id=None,
                           from_prepared_remote=False, convert_sealed=False, reserve_mission=None, mission_owner=False,
                           update_intent=None, bind_request=None, expected_source=None):
    """Use the held update lock for canonical preparation; never dispatch native work."""
    store._assert_locked()
    installation = store.installation
    proposed = _initialization_scope(initialization) if initialization is not None else None
    original = store.load()
    if (original or {}).get("update_intent"):
        # A replacement must not hide the previous request's closing receipt.
        _require_expected_request(original, expected_request_id, store.state)
    fetched = False  # A replacement still needs all public apply checks after resolving its target.
    _check_selection(original, update_intent, target, expected_request_id,
                     continuing=not (from_prepared_remote or proposed or convert_sealed or reserve_mission))
    # A one-field approval cannot clear another operation or its authored files.
    record = original
    if (original or {}).get("update_intent") and closing_update(store, original):
        _authorize_operator(store)
        return close_untouched_update(store)
    if not (update_intent or reserve_mission is not None or mission_owner or (original or {}).get("update_intent")):
        record = clear_unfinalized_addition(store, goes_on=target is None and not from_prepared_remote)
    _require_expected_request(record, expected_request_id, store.state)
    if (_pending(record) and not record.get("update_intent") and reserve_mission is None and not mission_owner and proposed is None
            and not convert_sealed and not prepare_only and (changed := _look_for_a_change(store, record))):
        adds = record.get("addition_scope") is not None
        applies = (from_prepared_remote or target is not None) and expected_request_id is None
        if applies == adds or not store.load()["changed_input"]["can_close"]:
            raise UpdateError(changed)
        if applies:
            target, fetched = _admit_another(store, target, from_prepared_remote), True
        stopped, record = record["target"], close_untouched_update(store)
        if applies and target != stopped:
            _say(f"The stopped update to {stopped} is closed.")
        _require_expected_request(record, expected_request_id, store.state)
    pending = _pending(record)
    if record is not None and proposed is not None:
        _check_initialization_intent(record, proposed)
    if mission_owner and (pending or reserve_mission is None or proposed is not None or convert_sealed or from_prepared_remote):
        raise UpdateError("mission owner admission requires a new reviewed configuration edit")
    if reserve_mission is not None and pending:
        # A reviewed edit is its own new operation, whoever approved it.
        raise UpdateError("a reviewed configuration edit requires a new operation; continue the pending one first")
    if not pending and proposed is not None and (record is not None or target is None):
        raise UpdateError("initialization requires a fresh operation and one frozen target")
    initial_scope = record.get('initialization_scope') if pending else proposed
    conversion = convert_sealed or bool(pending and record.get('conversion_scope'))
    if conversion and initial_scope is not None:
        raise UpdateError('sealed conversion cannot use initialization scope')
    if convert_sealed and pending and record.get('conversion_scope') is None:
        raise UpdateError('continue the original operation before requesting conversion')
    if convert_sealed and not prepare_only:
        raise UpdateError('sealed conversion requires --prepare-only; review then continue its original request')
    if prepare_only and (initial_scope is None and not conversion or (record is not None and (
            record["phase"] not in {"prepare", "quiesce"}
            or record.get("job_support") is not None
            or record.get("updater_job") is not None
            or record.get("job_dispatch") is not None))):
        raise UpdateError("prepare-only requires an undispatched first-install operation")
    if (pending and target not in (None, record["target"]) and expected_request_id is None
            and _closes_unprepared(store, record, replacing=True)):
        target, fetched = _admit_another(store, target, from_prepared_remote), True
        stopped = "change" if record.get("mission_edit") is not None else f"update to {record['target']}"
        record = _close_for_another(store, record)
        _say(f"The stopped {stopped} is closed.")
        pending = _pending(record)
    if pending and target is not None and target != record["target"]:
        raise UpdateError(waited_words(record) or "continue the existing frozen target before requesting another")
    if pending and from_prepared_remote and team_preparation(record) and record.get("job_dispatch") is None:
        # `host update apply`, under the lock: a Preview or a prepared first team
        # or addition for this same target is never dispatched by apply. Only its
        # Launch dispatches it, and a Launch never resolves a prepared remote.
        raise NotContinuable(f"update request {record['request_id']} is a team preparation that was never "
                             "dispatched; only its Launch dispatches it")
    # A plain `continue` goes on with a prepared, undispatched first team or addition and dispatches it. One whose
    # preparation did not finish is only prepared (`_apply_or_continue`), because the person was told it did not start.
    # Only an approved team start finalizes an addition, after its render matched its plan, so this
    # dispatches only what the person approved.
    if pending and record["phase"] != "prepare" and record.get("job_support") is not None:
        jobs, independent, adapter = _retained_job(store)
        _authorize_retained_operator(store, adapter)
    else:
        # The current application owns operator authorization and committed
        # placement. No candidate/dependency/native effect precedes this.
        options = {}
        if initial_scope is not None:
            options["initialization"] = initial_scope
        elif conversion:
            options["convert_sealed"] = True
        elif mission_owner:
            options["mission_owner"] = True
        elif update_intent == "settings":
            options["settings"] = True
        authorized = _authorize_operator(store, **options)
        if not pending:
            software = update_intent == "software" and from_prepared_remote
            if software:
                _installed_software(store, record, authorized)
            # Every new selection over a published fleet must preserve the last
            # worker's verdict, even a settings proposal that is later declined.
            fleet_apply = (from_prepared_remote and not software and not conversion
                           and authorized.get("has_fleets") is not False
                           and (record is not None or authorized.get("has_fleets")))
            replacing = target is not None and record and record.get("job_dispatch")
            if (update_intent or fleet_apply or replacing) and record and record.get("config_committed"):
                _require_previous_worker(store, record, verify_notice=software or fleet_apply)
            receipt = _source_receipt(installation, expected=expected_source) if update_intent else None
            if update_intent == "settings":
                target = _head(installation)
            if from_prepared_remote:
                named = target is not None
                if not fetched:
                    target = (_fetch_prepared_target(installation, target, tested_only=True) if software
                              else _fetch_prepared_target(installation, target))
                if software:
                    _source_receipt(installation, expected=receipt)
                elif fleet_apply and (edited := authorized.get("pending_files")) != 0:
                    # None: a file could not be read, so nobody can tell whether there are edits.
                    raise (EditsPending if edited else UpdateError)(
                        "pending or unknown settings: use claudlobby update for software or "
                        "claudlobby config apply for edits")
                if (not update_intent and not named and not conversion and settled_update(record)
                        and record["target"] == target == _head(installation)):
                    # An update stops every bot, so one that would change nothing is not begun.
                    _say("Checking whether there is anything to do. This can take a few minutes, and no bot is stopped "
                         "for it.")
                    if (why := _something_to_do(store)) is None:
                        return record
                    _say(f"{why} So the update goes on.")
            if update_intent and (not record or not (settled_update(record) or record.get("declined_render"))):
                raise UpdateError("the installed publication cannot be verified")
            if update_intent == "software":
                if not isinstance(target, str) or not _COMMIT.fullmatch(target):
                    raise UpdateError("select an exact software release")
                before = _head(installation)
                if target == before:
                    return record
                _require_fast_forward(installation, before, target)
            if target is None:
                return record
            if from_prepared_remote and authorized.get("notes_it_ends"):
                _say(authorized["notes_it_ends"])
            intent = {'initialization_scope': initial_scope} if initial_scope is not None else {}
            if update_intent:
                intent.update(update_intent=update_intent, source_receipt=receipt)
            elif fleet_apply:
                intent["require_clean"] = True  # the files were counted before the fetch
            if conversion:
                intent['conversion_scope'] = _conversion_scope(authorized['conversion_scope'])
            reservation = reserve_mission() if reserve_mission else nullcontext({"request_id": str(uuid.uuid4())})
            with reservation as request:
                intent["settled_before"] = settled_update(record)  # as found, before its render is retired
                if reserve_mission is None and initial_scope is None and not conversion:
                    _keep_replaced(store, record, request["request_id"], require_basis=update_intent)
                elif record is not None and not record.get("declined_render"):
                    _application_stage(store, "retire-render")
                store.prepare_target(target, **request, **intent)
                if bind_request:
                    bind_request(request["request_id"])
        record = store.load()
        if record["phase"] == "prepare":
            if _undispatched_first_team(record) and not record.get("prepared_untold"):
                record["prepared_untold"] = True
                store.save(record)
            if unconsented_candidate(record):
                # Retry the exact proposal through preflight while it awaits review.
                # Changed authored inputs clear this hold in prepare_operation.
                if record.get("declined_render"):
                    _decline_promotion(store, record)
                if record.get("awaiting_review") and record.get("render_retirement") is None:
                    _decline_if_requested(store, record)
                    if record.get("mission_edit") is None and _held_switch_moved(store, record):
                        if record.get("update_intent"):
                            _decline_promotion(store, record)
                        record = _retire_candidate_render(store, record)
                else:
                    record = _retire_candidate_render(store, record)
            try:
                if not record.get("candidate_render"):
                    prepare_candidate_render(store, interpreter=Path(authorized["interpreter"]))
                prepare_application_operation(store, install_directory=Path(authorized["directory"]),
                                              interpreter=Path(authorized["interpreter"]))
            except UpdateError as exc:
                latest = store.load()
                if latest.get("update_intent") and latest.get("declined_render") and latest["phase"] == "prepare":
                    _finish_refusal(store, latest)
                    cleanup_candidate(store)
                    raise
                _decline_if_requested(store, latest)
                edits = record.get("mission_edit") is not None
                if (closed := close_refused_update(store, exc)) is None or isinstance(exc, MissionConflict):
                    raise
                raise (MissionConflict if edits else UpdateError)(closed) from exc
    record = store.load()
    if prepare_only and (record["phase"] != "quiesce" or not record.get("finalized", True)):
        raise UpdateError("first-install preparation has not finalized its configuration")
    if prepare_only and record.pop("prepared_untold", False):
        store.save(record)
    return record


def _apply_or_continue(installation, *, target=None, initialization=None, prepare_only=False, expected_request_id=None,
                       from_prepared_remote=False, convert_sealed=False, update_intent=None, bind_request=None):
    """The single operator route; always continue the original frozen operation."""
    dispatch = None
    with UpdateStore(installation) as store:
        stood = store.load()
        if (stood and expected_request_id == stood["request_id"] and not
                (update_intent or target or from_prepared_remote or initialization or convert_sealed or prepare_only)):
            if _legacy_notice_failed(stood):
                return _continue_notice(store, stood)
            if _can_verify_completion(stood):
                return _verify_completion(store, stood)
        if _notice_incomplete(stood):
            if (update_intent or target or from_prepared_remote or initialization or convert_sealed
                    or expected_request_id != stood["request_id"]):
                raise NotContinuable("finish the restart notice on the original request first")
            return _continue_notice(store, stood)
        # A plain `continue`: a Launch names its request.
        unprepared = expected_request_id is None and not prepare_only and unprepared_first_team(stood)
        try:
            record = _prepare_update_locked(store, target=target, initialization=initialization,
                                             prepare_only=prepare_only, expected_request_id=expected_request_id,
                                             from_prepared_remote=from_prepared_remote, convert_sealed=convert_sealed,
                                             update_intent=update_intent, bind_request=bind_request)
        except UpdateError as exc:
            detail = _refusal_detail(store, exc)
            if not detail:
                raise
            if unprepared:
                raise UpdateError(f"The team could not be prepared, and nothing has started: {detail}") from exc
            stage = store.load()["stage_error"]["stage"]
            # A stage that was cut off leaves nothing to put right.
            way_on = ("Run host update continue to go on." if f"stage {stage} interrupted;" in str(exc)
                      else "Once that is put right, run host update continue.")
            raise UpdateError(f"The update stopped during {stage}: {detail}" + (
                "" if "host update continue" in detail else (" " if detail.endswith(".") else ". ") + way_on)) from exc
        if unprepared:
            record.pop("prepared_untold", None)
            record.pop("stage_error", None)  # of a stage that ended badly after it had prepared the team
            store.save(record)
            return {"update": record, "dispatch": "prepared", "message": f"{TEAM_PREPARED} Review it with claudlobby "
                    "host update status. To start it, run claudlobby host update continue again."}
        if update_intent == "software" and record and not _pending(record) and record["request_id"] == stood["request_id"]:
            return {"update": record, "dispatch": "nothing_to_do", "message": "Software is current. Settings were left alone."}
        if from_prepared_remote and target is None and not _pending(record):
            return {"update": record, "dispatch": "nothing_to_do", "message": "Nothing to do: every running bot already "
                    "has this version and the newest settings and keys, so none was stopped. To restart them all anyway, "
                    f"for example for a new sign-in or plugin: claudlobby host update apply {record['target']}"}
        closed = None if stood is None or record is not None and record["request_id"] == stood["request_id"] \
            else _read_closed(store.state, stood["request_id"])
        if closed is not None and not _pending(record):
            return {"update": record, "dispatch": "closed", "message": _closed_words(closed)}
        if record is None or (target is None and record["phase"] == "done" and not record.get("health_errors")):
            said = _closed_since(store, record)  # a person who put it right may try `continue` first
            return {"update": record, "dispatch": "nothing_pending", **({"message": said} if said else {})}
        if prepare_only:
            return {"update": record, "dispatch": "prepared"}
        if record.get("update_intent") and record["phase"] == "quiesce" and not record.get("job_dispatch"):
            try:
                _application_stage(store, "check-inputs")
                _check_dispatch_decision(store, record)
            except ValueError:
                if closing_update(store, record) and untouched_update(record, dispatched=False):
                    close_untouched_update(store)
                raise
        observed, dispatch = _dispatch_locked(store, record)
        dispatched_request_id = record["request_id"]
        if dispatch is None:
            return {"update": store.load(), "job": observed}
    return _run_dispatched(installation, dispatch, dispatched_request_id)


def _refusal_detail(store, exc):
    """Why the operation's own stage refused, as `_stage_reason` tells it; empty when `exc` is not that stage's,
    because the record can still keep an earlier one's reason."""
    try:
        record = store.load() or {}
    except (UpdateError, OSError):
        return ""
    error = record.get("stage_error") or {}
    if type(exc) is not UpdateError or not str(exc).startswith(f"application stage {error.get('stage')} "):
        return ""
    return _stage_reason(record, error.get("detail"))


def _check_addition(store, settings, inputs):
    """The unfinalized render against the plan: the installed revision, exactly the approved team
    files beside the committed teams (for a new bot, its own team's file with that bot), everything
    those teams are made from as it was when it was last seen live (``inputs``,
    ``published_state.require_live``), and the host settings file every render reads
    (``host_override_path``), whose sha256 the plan read (None for absent). An edit to a committed
    team is named (ChangesNotLive); any other difference raises AdditionLapsed."""
    from .active_config import read_current_config
    from .config import host_override_path
    from .config_plan import read_rendered
    from .published_state import require_same_inputs
    record = store.load()
    rendered = read_rendered(store.root, record["candidate_render"])
    sources = rendered.effects.get("fleet_sources", {})
    committed = read_current_config(store.root, installation=store.installation)["fleets"]
    require_same_inputs(inputs, rendered, {name: item["manifest"] for name, item in committed.items()})
    frozen = {item["fleet"]["path"]: item["fleet"]["sha256"] for item in sources.values()}
    approved = {item["manifest"]: _digest(item["fleet"].encode()) for item in committed.values()}
    bot = added_bot(record)
    approved.update({bot["manifest"]: bot["proposed"]} if bot else record["addition_scope"]["manifests"])
    if rendered.revision != record["target"] or frozen != approved:
        raise AdditionLapsed("the render differs from its plan; nothing was started")
    node = rendered.inputs.get(str(host_override_path()), {}).get("state", {}).get("node", {})
    while node.get("kind") == "symlink":
        node = node.get("content", {})
    if {"file": node.get("sha256"), "absent": "absent"}.get(node.get("kind")) != (settings or "absent"):
        raise AdditionLapsed("a setting the plan read has changed; nothing was started")


def start_addition(installation, *, files, previous_config, settings, package=None, recorded=None, checked=None,
                   bot=None):
    """Add new teams to this computer, beside any it has: record first, checked against the plan.

    ``bot`` (``_addition_scope``) adds one bot to a team already here instead, with no ``files``: its
    team's file keeps its bytes until publication.

    ``files`` maps each new team's exact absolute ``fleet.yaml`` path to the exact bytes the person
    approved; ``previous_config`` is the committed configuration's fingerprint the plan was made on;
    ``settings`` is the sha256 of the host settings file the plan read, None for absent, which the
    render's own read must match. The plan binds these inputs, not a render: a render needs the team
    file in place, and two renders of the same inputs differ by the time each composes. With teams
    already here, everything of theirs must be live first (``published_state.require_live``, which
    renders them with the caller's installed ``package``), so no other edit goes out with the new team.

    The operator gate admits the caller before anything, clearing included. The record exists before
    any team file, and ``recorded(record)`` lets the caller keep its own record of the start keyed on
    its request id. A team file is only ever linked into an empty place. ``checked()`` runs once the
    render matches the plan, before the prepare stage finalizes (a team start makes its project folder
    there); what it raises clears the addition as a difference does. A difference from the plan, or
    any stop before the prepare stage ends, leaves an unfinished addition, which is cleared at once
    or by the next entry that prepares an update. A finished one is dispatched by its request
    id (``apply_or_continue(expected_request_id=...)``, as a Launch dispatches a prepared first team).
    Returns ``{"update", "job"}``.
    """
    from .active_config import read_current_config
    files = {str(_plain(Path(path))): content for path, content in files.items()}
    if any(type(content) is not bytes or not content for content in files.values()):
        raise UpdateError("an addition requires the exact bytes of each team file")
    if bot is not None and files:
        raise UpdateError("an addition brings new teams or one bot, never both")
    scope = _addition_scope({"manifests": {path: _digest(content) for path, content in files.items()}}
                            if bot is None else {"bot": bot})
    with UpdateStore(installation) as store:
        authorized = _authorize_operator(store)
        _check_selection(store.load(), None, None, None, continuing=False)
        record = clear_unfinalized_addition(store, admitted=True)
        if _pending(record):
            raise UpdateError("an addition requires no pending update operation; continue that one first")
        if record and record.get("config_committed") and record.get("job_dispatch"):
            _require_previous_worker(store, record)
        if _promotion_required(installation, record):
            raise UpdateError("first-team addition cannot retain a proposal for canary approval")
        current = read_current_config(store.root, installation=installation)
        if current["fingerprint"] != previous_config:
            # The committed configuration changes only under this lock: nothing is written.
            raise AdditionLapsed("this computer's configuration changed since the plan; nothing was started")
        if any(os.path.lexists(path) for path in files):
            raise UpdateError("a team file the addition would write already exists; nothing was changed")
        inputs = {}
        if current["fleets"]:
            from .published_state import require_live
            if package is None or package.installation != installation:
                raise UpdateError("an addition beside other teams requires this installation's package")
            inputs = require_live(package, current)
        request_id = str(uuid.uuid4())
        _keep_replaced(store, record, request_id)
        store.prepare_target(_head(installation), request_id=request_id, addition_scope=scope)
        try:
            record = store.load()
            if recorded is not None:
                recorded(record)
            for path, content in files.items():
                _write_team_file(Path(path), content, record["request_id"])
            prepare_candidate_render(store, interpreter=Path(authorized["interpreter"]))
            _check_addition(store, settings, inputs)
            if checked is not None:
                checked()
            prepare_application_operation(store, install_directory=Path(authorized["directory"]),
                                          interpreter=Path(authorized["interpreter"]))
            record = store.load()
            if record["phase"] != "quiesce" or not record.get("finalized", True):
                raise UpdateError("the addition did not finalize; nothing was started")
        except BaseException as exc:
            detail = _refusal_detail(store, exc)  # clearing drops the record that holds it
            _clear_quietly(store)  # only an addition whose preparation did not finish is ever cleared
            if detail:
                raise UpdateError(f"the new {'team' if bot is None else 'bot'} could not be prepared: {detail}") from exc
            raise
        observed, dispatch = _dispatch_locked(store, record)
        if dispatch is None:
            return {"update": store.load(), "job": observed}
    return _run_dispatched(installation, dispatch, record["request_id"])


def _write_team_file(path, content, request_id):
    """One team file, through a hidden temporary file that clearing can find after a stop, linked into
    an empty place: never over a file already there. One that appeared since the check stops the
    start, and clearing keeps it aside unless its bytes are the approved ones."""
    for directory in (path.parent.parent, path.parent):
        if directory.is_symlink() or os.path.lexists(directory) and not directory.is_dir():
            raise UpdateError("a team file's directory is redirected; nothing was started")
        directory.mkdir(exist_ok=True)
    try:
        _write(path, content, _addition_temporary(path, request_id), replace=False)
    except FileExistsError:
        raise UpdateError("a team file appeared where the addition writes; nothing was started") from None


def _dispatch_locked(store, record):
    """Bind the independent job when it is not yet bound, then freeze one dispatch.

    The caller holds the update lock and runs the returned dispatch only after
    releasing it.
    """
    store._assert_locked()
    if record.get("updater_job") is None:
        jobs, independent, adapter = _prepare_job_support(store)
        directory = Path(record["native_install_directory"])
        jobs.prepare_update_job(independent, adapter, directory)
        jobs.bind_update_job(store, adapter, directory)
    return _dispatch_update_job(store)


def _run_dispatched(installation, dispatch, dispatched_request_id):
    """Never let a delayed caller start a different request or repeat a consumed attempt."""
    jobs, independent, adapter, directory, native_target, attempt = dispatch
    # Typed starts serialize the check and the nonblocking manager request.
    # The worker waits for this lock. We never wait for worker entry here.
    with UpdateStore(installation) if attempt is not None else nullcontext() as store:
        if store is not None:
            record = store.load()
            _require_expected_request(record, dispatched_request_id, store.state)
            if closing_update(store, record) or record.get("job_dispatch") != {"state": "pending", "attempt": attempt}:
                raise UpdateError("update dispatch is no longer pending")
            if untouched_update(record):
                _application_stage(store, "check-inputs")
                _check_dispatch_decision(store, record)
        else:
            record = read_update(installation)
            _require_expected_request(record, dispatched_request_id)
        # A pre-port job reads its own journal. The standalone package uses the checked record.
        options = {} if "supervision_runtime.py" in record.get("quiet_support", {}) else {"record": record}
        outcome = jobs.run_update_job(independent, adapter, directory, native_target=native_target, **options)
    latest = read_update(installation)
    _require_expected_request(latest, dispatched_request_id)
    return {"update": latest, "job": outcome}


_WATCH = "claudlobby host update status --watch"
#: Another command holds the update's lock, and no job is at work that this one could join.
_BUSY_ELSEWHERE = ("Another terminal or program is at work on an update. Nothing was changed. Run this again in a few "
                   "minutes.")


def apply_or_continue(installation, *, target=None, initialization=None, prepare_only=False, expected_request_id=None,
                      from_prepared_remote=False, convert_sealed=False, plain=False, update_intent=None):
    """Prepare/dispatch once, or attach read-only to the active original job.

    `plain`: a person waits at a terminal and reads why this command can't join. A script gets the older words."""
    if update_intent is not None and (
            update_intent not in ("software", "settings") or initialization is not None or prepare_only
            or expected_request_id is not None or convert_sealed
            or update_intent == "settings" and (target is not None or from_prepared_remote)):
        raise UpdateError("choose software or settings as a separate local operation")
    if type(prepare_only) is not bool:
        raise UpdateError("prepare-only must be an explicit boolean")
    if type(from_prepared_remote) is not bool:
        raise UpdateError("prepared-remote resolution must be an explicit boolean")
    if type(convert_sealed) is not bool:
        raise UpdateError("conversion must be an explicit boolean")
    if convert_sealed and (initialization is not None or not prepare_only):
        raise UpdateError("sealed conversion requires --prepare-only and no initialization scope")
    if from_prepared_remote and (initialization is not None or prepare_only and not convert_sealed
            or target is not None and (not isinstance(target, str) or not _COMMIT.fullmatch(target))):
        raise UpdateError("remote update apply takes only an optional full Git commit")
    try:
        return _apply_or_continue(installation, target=target, initialization=initialization,
                                  prepare_only=prepare_only, expected_request_id=expected_request_id,
                                  from_prepared_remote=from_prepared_remote, convert_sealed=convert_sealed,
                                  update_intent=update_intent)
    except UpdateBusyError:
        if prepare_only:
            raise UpdateBusyError("another update is active; inspect its original operation") from None
        store = UpdateStore(installation)
        record = store.load()
        if not (_notice_incomplete(record) and expected_request_id == record["request_id"]
                and target is None and not (from_prepared_remote or initialization or convert_sealed or update_intent)):
            _check_selection(record, update_intent, target, expected_request_id, continuing=not from_prepared_remote)
        _require_expected_request(record, expected_request_id)
        if record is None or record.get("updater_job") is None:
            raise UpdateBusyError(_BUSY_ELSEWHERE if plain
                                  else "another update is preparing; inspect its current operation") from None
        if initialization is not None:
            _check_initialization_intent(record, _initialization_scope(initialization))
        other = target is not None and target != record["target"]
        if other and not plain:
            raise UpdateError("another frozen target is running; continue its original operation") from None
        return _attach_live(store, record, plain=plain, other=other)


def _attach_live(store, record, *, plain=False, other=False):
    """Only observe a matching live worker. Never resume or start it."""
    jobs, independent, adapter = _retained_job(store)
    _authorize_retained_operator(store, adapter)
    _check_bound_job(store, jobs, independent, adapter)
    observed = jobs.observe_update_job(independent, adapter, Path(record["native_install_directory"]),
                                       native_target=record["updater_job"]["target"])
    latest = store.load()
    _require_expected_request(latest, record["request_id"])
    if (observed["state"] not in {"running", "starting"}
            or latest["request_id"] != record["request_id"]):
        raise UpdateBusyError(_BUSY_ELSEWHERE if plain
                              else "update lock is occupied; native attachment is not established") from None
    if other:
        raise UpdateError(f"{_run_name(latest)} is running, so no other update was started. To watch it: {_WATCH}. "
                          "When it is done, run this again.") from None
    return {"update": latest, "job": {"request_id": record["request_id"], **observed, "dispatch": "attached"}}


#: The notice's PATH: the alert door needs curl and jq, wherever the host keeps them.
_NOTICE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"
#: Seconds the notice may take. tg-post.sh gives Telegram 6 of them.
_NOTICE_TIMEOUT = 30
#: Seconds the alert door has to end after its limit's SIGTERM, before SIGKILL (#2715).
_NOTICE_GRACE = 3
#: The alert door's scripts, retained beside the quiet support, which already holds
#: the supervisor.sh that lib-common.sh sources (#2715).
_NOTICE_SUPPORT = ("lib-common.sh", "cli-context.sh", "tg-post.sh")
# The installation's own alert door, the one every host job's FLEET ALERT uses:
# lib-common's resolve_alert_target picks the chat and its sender as one pair,
# and tg-post.sh posts to Telegram. When that pair refuses, the notice walks on
# to every other bot with an alert chat, in the resolver's own scan order, until
# one accepts (#2715). bash runs tg-post.sh, since a retained copy is not
# executable. The output is the one protocol line below, so what tg-post.sh
# prints is thrown away.
_NOTICE = r'''
set -u
door=$1 bots=$2
. "$door/lib-common.sh" >/dev/null 2>&1 || { printf 'unavailable\tlib-common.sh did not load\n'; exit 0; }
set +e
message=''; IFS= read -r -d '' message
shift 2
unconfigured() {
    printf 'unconfigured\t%s\n' "${_alert_refusal:-no alert chat was found}"
    exit 0
}
if [ -n "${CLAUDLOBBY_SWEEP_GENERATION:-}" ]; then
    # No current code may ask an old retained helper to discover a sender.
    if [ -z "${_published_alert_members+x}" ] || ! . "$door/cli-context.sh" ||
            ! declare -F _claudlobby_sweep_current >/dev/null; then
        printf 'unavailable\talert door cannot verify the published roster\n'
        exit 0
    fi
    unset _sweep_publication
    _claudlobby_sweep_current
    # Each pair is a published bots directory and its exact, nonempty roster.
    first() {
        while [ "$#" -ge 2 ]; do
            _published_alert_members=$2
            resolve_alert_target "$1" fleet >/dev/null 2>&1
            [ -z "$_alert_chat_id" ] || return 0
            # An explicit host route must resolve. An implicit chat can lack
            # a sender in this fleet while the next fleet has a usable pair.
            [ -z "${FLEET_PULSE_ESCALATION_CHAT_ID:-}${TELEGRAM_GROUP_CHAT_ID:-}" ] || unconfigured
            shift 2
        done
    }
    first "$@"
else
    resolve_alert_target "$bots" any >/dev/null 2>&1
    [ -n "${_alert_chat_id:-}" ] || unconfigured
fi
tab=$(printf '\t') tried='' refused=0 last=0
post() {  # <chat> <sender state dir> <token> <label>: one try per pair; exits once one accepts
    case "$tried" in *"<$1$tab$2>"*) return 0 ;; esac
    [ -z "${CLAUDLOBBY_SWEEP_GENERATION:-}" ] || _claudlobby_sweep_current
    tried="$tried<$1$tab$2>"
    TELEGRAM_GROUP_CHAT_ID="$1" TELEGRAM_STATE_DIR="$2" TELEGRAM_BOT_TOKEN="$3" \
        /bin/bash "$door/tg-post.sh" "$message" >/dev/null 2>&1
    last=$?
    if [ "$last" -eq 0 ]; then
        [ -z "${CLAUDLOBBY_SWEEP_GENERATION:-}" ] || _claudlobby_sweep_current
        if [ "$refused" -gt 0 ]; then
            printf 'carrier_accepted\t%s, after %s refused\n' "$4" "$refused"
        else
            printf 'carrier_accepted\t%s\n' "$4"
        fi
        exit 0
    fi
    refused=$((refused + 1))
}
scan() {  # each bot of one bots dir with an alert chat, as first_bot_with_conf reads them
    local bot chat name
    [ -n "$1" ] && [ -d "$1" ] || return 0
    for bot in "$1"/*/; do
        [ -d "$bot" ] || continue
        name="${bot%/}"
        [ -z "${2:-}" ] || bot_in_fleet "${name##*/}" "$2" || continue
        chat=$(bot_conf_get "$bot" TELEGRAM_GROUP_CHAT_ID "")
        [ -n "$chat" ] || continue
        if [ -n "${2:-}" ]; then
            [ -z "$(_alert_sender_unfit "$bot" "$chat" "$2")" ] || continue
        fi
        post "$chat" "$(bot_conf_get_path "$bot" TELEGRAM_STATE_DIR "")" "" "scan:bot:$(basename "$bot")"
    done
}
if [ -n "${_alert_chat_id:-}" ]; then
    post "$_alert_chat_id" "${_alert_state_dir:-}" "${_alert_token:-}" "${_alert_target_src:-}"
fi
if [ -n "${CLAUDLOBBY_SWEEP_GENERATION:-}" ]; then
    while [ "$#" -ge 2 ]; do
        scan "$1" "$2"
        shift 2
    done
else
    # The independent recovery job can predate any committed publication.
    scan "$bots"
    while IFS= read -r dir; do
        [ "$dir" = "$bots" ] || scan "$dir"
    done <<EOF
$(host_fleet_bots_dirs 2>/dev/null)
EOF
fi
if [ "$refused" -eq 0 ]; then
    unconfigured
elif [ "$refused" -gt 1 ]; then
    printf 'failed\ttg-post.sh exit %s, the last of %s recipients\n' "$last" "$refused"
else
    printf 'failed\ttg-post.sh exit %s\n' "$last"
fi
'''
#: Shapes of a credential, which the notice never quotes (#2715): a chat is a wider
#: audience than `host update status`, which keeps the whole line.
_SECRET_SET = re.compile(r"(?i)([a-z0-9_.-]{0,40}(?:token|secret|passw(?:or)?d|api[_-]?key|private[_-]?key"
                         r"|credential|_auth\b)[a-z0-9_.-]{0,40}[\"']?\s*[=:]\s*[\"']?)[^\s\"',;]+")
_CREDENTIALS = re.compile(
    r"(?i:\b(?:bearer|basic)\s+[a-z0-9._~+/=-]{8,})"  # an HTTP authorization value
    r"|(?<=://)[^\s/]+(?=@)"  # a URL's user and password
    r"|(?<=//)[^\s/:@]+:[^\s/]+(?=@)"  # the same in //user:password@host
    # And in user:password@host:port. Its parts have a longest length, so that no long line is read over and over.
    r"|(?<![^\s\"'=(`\[<,])[\w.%+-]{1,100}:[^\s/]{1,1000}(?=@[\w.-]{1,255}:[0-9]{1,5}(?!\w))"
    r"|(?<![0-9])[0-9]{5,}:[A-Za-z0-9_-]{20,}"  # a Telegram bot token, in an API URL too
    r"|(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{16,}"  # GitHub
    r"|xox[abposr]-[A-Za-z0-9-]{10,}"  # Slack
    r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"  # OpenAI-style, and not the end of a word such as "disk-"
    r"|AKIA[0-9A-Z]{16}")  # AWS
_OPAQUE = re.compile(r"[A-Za-z0-9_+=-]{24,}")


def _redacted(text):
    """`text` with each run shaped like a credential replaced by [redacted] (#2715).

    A value set for a key named like a secret, an authorization value, a URL's
    password, a Telegram token, the prefixed keys of GitHub, Slack, OpenAI-style
    services and AWS, and any other run of 24 or more characters that mixes upper
    and lower case and digits, as opaque keys do. A hex digest, a commit, a
    request id and a path do not mix them, and stay.
    """
    text = _SECRET_SET.sub(r"\1[redacted]", text)
    text = _CREDENTIALS.sub("[redacted]", text)
    return _OPAQUE.sub(lambda match: "[redacted]" if all(re.search(kind, match.group(0))
                       for kind in ("[a-z]", "[A-Z]", "[0-9]")) else match.group(0), text)


def _short_paths(record, text):
    """`text` with this installation's own folders, and the account's home, given by name (#3529)."""
    names = {str(Path.home()): "<home>", pwd.getpwuid(os.getuid()).pw_dir: "<home>",
             record.get("installation"): "<installation>", record.get("data_root"): "<data root>"}
    for path in sorted(filter(None, names), key=len, reverse=True):
        if path != "/":
            text = re.sub(re.escape(path) + r"(?![\w-])", lambda _: names[path], text)
    return text


def _said(exc):
    """One error in a line. A command that failed or ran out of time says so, with its own error line or its last."""
    if not isinstance(exc, (subprocess.TimeoutExpired, subprocess.CalledProcessError)):
        line = " ".join(str(exc).split()) or type(exc).__name__
        named = type(exc).__name__
        return line if isinstance(exc, (UpdateError, _Ended)) or line == named else f"{named}: {line}"
    command = [str(part) for part in exc.cmd] if isinstance(exc.cmd, (list, tuple)) else str(exc.cmd).split()
    # Only Git's arguments are ours to quote, from its subcommand on. Another command's can hold a whole script.
    name = Path(command[0]).name
    if name == "git":
        name = " ".join(["git", *command[command.index("-C") + 2 if "-C" in command else 1:]])
    elif "-m" in command[:-1]:
        name = command[command.index("-m") + 1]  # python -m pip
    line = (f"{name} did not end within {exc.timeout:g} s" if isinstance(exc, subprocess.TimeoutExpired)
            else f"{name} exited {exc.returncode}")
    output = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else exc.stderr or ""
    lines = output.strip().splitlines()
    return f"{line}: {next((row for row in lines if row.lower().startswith(('error:', 'fatal:'))), lines[-1])}" if lines else line


def _reason(record, exc):
    """Why a run stopped, for its record: the error, what caused it, and where the updater was (#3529).

    Redacted as the notice is, with no home, installation or data folder in it. An
    error that cannot be read gives its class, so the outcome saved with it is never lost.
    """
    try:
        library = str(Path(os.__file__).parent)
        where = [f"{frame.name}:{frame.lineno}" for frame in traceback.extract_tb(exc.__traceback__)
                 if not frame.filename.startswith(library) and frame.name != "_run_native_update"]
        causes, seen, error = [], set(), exc
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            line = _said(error)
            if not any(line.endswith(said) for said in causes):
                causes.append(line)
            error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
        text = "; caused by ".join(causes) + (f" (at {', '.join(where[-4:])})" if where else "")
        return _redacted(_short_paths(record, " ".join(text.split())))[:_ERROR_LIMIT]
    except Exception:
        return type(exc).__name__


def _stage_reason(record, detail):
    """The last line a stage error keeps, as a person may read it anywhere: redacted, short paths, clipped."""
    lines = detail.strip().splitlines() if isinstance(detail, str) else []
    return _redacted(_short_paths(record, " ".join(lines[-1].split())))[:_ERROR_LIMIT] if lines else ""


def _own_bots(record):
    """The bots that ran before this update. It leaves any other as it was."""
    rows = record.get("consumers")
    return [row for row in (rows.values() if isinstance(rows, dict) else ())
            if isinstance(row.get("intent"), dict) and row["intent"].get("bot_binding")
            and row["intent"].get("disposition") == "running" and row["intent"].get("kind") != "added"]


def _called(rows):
    """The bots of these rows by name, for an update that leaves others running (``left_running``)."""
    return ["{fleet}/{bot}".format(**row["intent"]["declaration"]) for row in rows]


def _not_looked_at(row):
    """Was this bot's start asked for, and has nobody looked at it since? It may be up, on its way or down."""
    return row.get("restore") == "pending" and "restore_error" not in row


def _bots_down(record):
    """Which bots an unfinished update stopped and has not brought back, in words, or "" for none (#3529)."""
    bots = _own_bots(record)
    down = [row for row in bots
            if row.get("stop") == "done" and not _unit_done(row, "restore") and not _not_looked_at(row)]
    if not down:
        return ""
    if record.get("stays"):
        return f"{_named(_called(down))} {'is' if len(down) == 1 else 'are'} stopped"
    return "The team is stopped" if len(down) == len(bots) else f"{len(down)} of {len(bots)} bots are stopped"


def _bots_told_to_start(record):
    """Of which bots nobody can say yet whether they run, in words, or "" for none."""
    bots = _own_bots(record)
    told = list(filter(_not_looked_at, bots))
    if told and record.get("stays"):
        one = len(told) == 1
        return (f"{_named(_called(told))} {'was' if one else 'were'} told to start, and nobody has looked yet whether "
                f"{'it runs' if one else 'they run'}")
    return (f"{len(told)} of {len(bots)} bots were told to start, and nobody has looked yet whether they run"
            if told else "")


_CONTINUE = "claudlobby host update continue"
#: The services and timed jobs whose own name doesn't say what they are to a person.
_PLAIN_NAMES = {"plane-daemon": "the recorder", "plane-view": "the page that shows the teams' work",
                "plane-owner": "the service behind the workspace chat", "keepalive": "the watchdog",
                "fleet-pulse": "the health check"}
#: Why a unit is not back, for one and for several. They say how far the record shows the restore got. The error's
#: own text is never quoted: it can hold a path or a setting's value, and more people read an alert than the record.
_WHY_DOWN = {
    "files": ("its {0} could not be put back", "their {0}s could not be put back"),
    "load": ("its {0} was not loaded again", "their {0}s were not loaded again"),
    "run": ("its {0} does not run", "their {0}s do not run"),
    "answer": ("it does not answer and may keep stopping", "they do not answer and may keep stopping"),
    "ready": ("it did not report ready after its start", "they did not report ready after their start"),
    "token": ("no Telegram bot token is set",) * 2,
    # In first_use.py's words, which this file cannot import: it runs on its own too.
    **{screen: tuple(f"{waits} at Claude's first-use screen ({name}). Open {{0}} once in a terminal on this computer, "
                     "keep the text style and press Enter past the security notes"
                     for waits in ("its window waits", "their windows wait"))
       for screen, name in {"text-style": "the text style", "security-notes": "the security notes"}.items()},
    "trust-folder": tuple(f"{waits} at Claude's first-use screen (the question whether to trust the folder). host update "
                          "continue tries again; if that ends there too, {0} says what to do"
                          for waits in ("its window waits", "their windows wait")),
    "outside-files": tuple(f"{waits} at Claude's first-use screen (the question about files outside the bot's folder). "
                           "{0} says how to answer it" for waits in ("its window waits", "their windows wait")),
    "paused": ("the update found it paused, and nobody has started or stopped it since",
               "the update found them paused, and nobody has started or stopped them since"),
    "session": ("it is not confirmed that it went on with its earlier session",
                "it is not confirmed that they went on with their earlier sessions"),
    "again": ("turning it off failed (its file {0}, or the link that turns it on, is not the one that the "
              "update knows)",) * 2,
    "held": ("turning it off failed (its files are gone, but the system still holds {0})",) * 2,
    "unknown": ("the reason is in claudlobby host update status --full",) * 2,
}


def _is_timer(key, intent):
    return key.endswith(".timer") or intent.get("manager") == "Darwin" and bool(intent.get("scheduled"))


def _job_name(key, intent):
    """What a person calls the service or timed job of this unit."""
    declaration = intent.get("declaration") or {}
    # A team's unit is named PREFIX.JOB and the computer's own PREFIX-JOB, where the prefix can hold hyphens too.
    name = Path(str(declaration.get("source") or key)).stem.rpartition(".")[2]
    plain = next((job for job in _PLAIN_NAMES
                  if name == job or not declaration.get("fleet") and name.endswith("-" + job)), None)
    timed = _is_timer(key, intent) or bool(intent.get("scheduled"))
    return (f"{_PLAIN_NAMES[plain]} ({plain})" if plain else
            f"the {'timed job' if timed else 'service'} {name.removeprefix('claudlobby-')}")


def own_setting(source):
    """The setting in a team's file that makes this job, `sweep` or `briefing`; None for a job under `defaults.jobs`,
    which has `enroll`. Without its setting such a job is not generated at all, where the others stay, turned off.
    It goes by the name alone, so a team's own job under `defaults.jobs` with such a name counts as well."""
    job = Path(source).stem.rpartition(".")[2]
    return "sweep" if job == "code-audit-sweep" else "briefing" if job.startswith("briefing-") else None


_TURN_ON = {None: "set enroll: true for it in the team's file", "sweep": "turn on sweep in the team's file",
            "briefing": "add its slot to the bot's briefing in the team's file"}


def switched_words(record):
    """Which of the teams' jobs this update turns off or on because the team's file says so, and which it leaves
    off, in sentences; "" for none. A job that could not be turned on or off is in `failed_words` instead."""
    jobs = {}
    for key, item in ((record or {}).get("consumers") or {}).items():
        intent = item.get("intent") or {}
        if intent.get("switch"):
            job = f"{_job_name(key, intent)} of team {intent['declaration']['fleet']}"
            jobs.setdefault((intent["switch"], job), []).append((key, item))
    said, over = [], (record or {}).get("phase") == "done"
    for (switch, job), units in sorted(jobs.items()):
        done = all(_unit_done(item, "restore") for _, item in units)
        held = [key for key, item in units if switch == "held" or item["intent"].get("enabled") is False]
        if switch == "paused":
            said.append(f"The team's file now turns on {job}, but it is paused on this computer and stays paused. To have "
                        "it run, turn it off in the team's file, update, then turn it on and update again.")
        elif held:
            way = (f": systemctl --user enable --now {held[0]}." if held[0].endswith(".timer") else
                   f" from the next login: launchctl enable {held[0]}.")
            said.append(f"The team's file now turns on {job}, but it is switched off on this computer, and the update "
                        f"leaves it that way. Once the update is done, to have it run{way}")
        elif over and not done:
            continue
        else:
            way = _TURN_ON[own_setting(units[0][1]["intent"]["declaration"]["source"])]
            said.append(f"This update {'turned' if done else 'turns'} {switch} {job}"
                        + (f": it is off in the team's settings. To have it on, {way} and update again."
                           if switch == "off" else "."))
    return " ".join(said)


def _down_unit(key, item):
    """One unit the restore could not bring back: (kind, team, what it does not do, the unit's word, why), its name."""
    intent = item.get("intent") or {}
    declaration, state = intent.get("declaration") or {}, item.get("restore")
    timer, team, bot = _is_timer(key, intent), declaration.get("fleet"), intent.get("bot_binding")
    timed, unit = timer or bool(intent.get("scheduled")), "timer" if timer else "service"
    if intent.get("switch") == "off":  # `_turn_off` ends with "pending"
        how = "held" if state == "pending" else "again"
        return ("job" if timed else "service", team, how, key.rpartition("/")[2], how), _job_name(key, intent)
    back = item.get("service_back")  # None: not known
    if seen := item.get("first_use"):
        status = f"claudlobby --fleet {team} bot status BOT"
        unit = status if seen["screen"] in ("trust-folder", "outside-files") else "claude" if not seen["own_account"] else (
            f"claude on the account the bot uses ({status} shows the command)")
    why = ("unknown" if not intent else "answer" if state == "done" and not bot and not timed
           else "unknown" if state == "done" and not bot
           else "paused" if intent.get("preserved_mask") else "session" if state == "done"
           else "token" if item.get("no_token") else seen["screen"] if seen else "files" if state != "pending"
           else "unknown" if back is None else "load" if not back else "ready" if bot else "run")
    if bot:
        does = ("paused" if why == "paused" else "back" if why == "session" else
                "start" if intent.get("disposition") == "running" and not item.get("stop_asked") else "stopped")
        return ("bot", team, does, unit, why), declaration.get("bot") or Path(bot[0]).name
    does = "silent" if why == "answer" else "off" if timed else "start"
    return ("job" if timed else "service", team, does, unit, why), _job_name(key, intent)


def failed_words(record, *, team=None):
    """What an update could not bring back, in sentences that name each one (#2737): bots first, then services, then
    timed jobs. With `team`, that team's bots alone."""
    consumers, groups, named = record.get("consumers") or {}, {}, set()

    def files_gone(key):
        item = consumers.get(key) or {}
        return (item.get("intent") or {}).get("switch") == "off" and item.get("restore") == "pending"
    # Of a job's two units, the one whose files are still there says what is wrong with the job.
    for key in sorted(record.get("health_errors") or {}, key=lambda key: (files_gone(key), key)):
        group, name = _down_unit(key, consumers.get(key) or {})
        # On Linux a timed job is a service and its timer: both can fail, and it is one job.
        if (group[:2], name) not in named and (team is None or group[:2] == ("bot", team)):
            named.add((group[:2], name))
            groups.setdefault(group, []).append(name)
    said = []
    for (kind, fleet, does, unit, why), names in sorted(
            groups.items(), key=lambda group: ("bot", "service", "job").index(group[0][0])):
        many = len(names) > 1
        who = " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))
        if kind == "bot":
            who += f" (team {fleet})" if fleet else ""
        else:
            who = who[0].upper() + who[1:] + (f" of team {fleet}" if fleet else " of this computer")
        verb = {"start": "could not start:", "silent": f"{'were' if many else 'was'} started, but",
                "off": f"{'are' if many else 'is'} off:",
                "again": "may start again:", "held": "may still run until this computer restarts:",
                "back": f"{'are' if many else 'is'} back, but",
                "paused": f"{'are' if many else 'is'} still paused:",
                "stopped": f"{'stay' if many else 'stays'} stopped, but"}[does]
        said.append(f"{who} {verb} {_WHY_DOWN[why][many].format(unit)}.")
    return said


def _stopped_too(record):
    """What a report adds when the last run of a finished update was cut off as well: during which stage and when.
    The reason is not quoted, as in `_WHY_DOWN`."""
    error, outcome = record.get("stage_error"), record.get("job_outcome") or {}
    ended, kept = outcome.get("result") in {"unfinished", "refused"}, isinstance(error, dict)
    if not ended and not kept:
        return ""
    during = error.get("stage") if kept else _progress_stage(record)
    # An operator check runs before a new run: the outcome beside its refusal is an earlier run's.
    at = f" at {_utc(outcome['at'])}" if ended and during != "authorize" else ""
    return (f"The last run stopped too, during {during}{at}"
            + (": the reason is in claudlobby host update status --full." if kept else ". It kept no reason."))


def _continue_command(record):
    """A selected operation accepts only continuation pinned to the original request."""
    if record.get("update_intent"):
        return f"{_CONTINUE} --expected-request {record['request_id']}"
    return _CONTINUE


def unhealthy_words(record, *, also=None, command=None):
    """What every report of a finished update that left something down opens with, and "" when nothing is down.
    `also`: what is known of a last run that saved nothing of its end."""
    if record is None or record["phase"] != "done" or not record.get("health_errors"):
        return ""
    consumers = record.get("consumers") or {}
    job = any(_down_unit(key, consumers.get(key) or {})[0][0] == "job" for key in record["health_errors"])
    rest = f"Everything else is back, with {'the other' if job else 'its'} checks and alerts."
    also = _stopped_too(record) if also is None else also
    command = command or _continue_command(record)
    return " ".join(filter(None, (*failed_words(record), rest, also, f"Put that right, then run: {command}")))


def _continues(record):
    """Whether a plain `host update continue` goes on with this unfinished update."""
    return (not team_preparation(record) or record.get("job_dispatch") is not None
            or _undispatched_first_team(record))


def stopped_view(record):
    """What `host update status` says of an update whose last run ended early: why, and the command that
    goes on with it. None when no run did, or nothing is left to go on with (#3529)."""
    if not _pending(record):
        return None
    if _notice_incomplete(record):
        return {"message": _restart_notice_failed(record), "next": f"{_CONTINUE} --expected-request {record['request_id']}"}
    if record.get("update_intent") == "software" and not record.get("job_dispatch"):
        if record.get("awaiting_review"):
            return {"message": "Independent canary approval required.", "next": "claudlobby host update status --full"}
        if not record.get("stage_error"):
            return {"message": "Preparation has not dispatched a worker. If the original command ended, resume it.",
                    "next": _continue_command(record)}
    if record.get("update_intent") == "settings" and not record.get("job_dispatch"):
        if record.get("declined_render"):
            return {"message": "Proposal declined. Finish closing it.", "next": _continue_command(record)}
        if record.get("awaiting_review") and not record.get("settings_confirmation"):
            return {"message": "Settings need review. Nothing has stopped.", "next": "claudlobby config apply"}
        if record.get("settings_confirmation") or record.get("finalized"):
            advice = " Check independent canary approval." if record.get("awaiting_review") and "promotion" in record else ""
            return {"message": "Settings confirmed. No worker started." + advice, "next": _continue_command(record)}
        if not record.get("stage_error"):
            return {"message": "Preparation has not dispatched a worker. If the original command ended, resume it.",
                    "next": _continue_command(record)}
    error, outcome = record.get("stage_error"), record.get("job_outcome") or {}
    ended = outcome.get("result") in {"unfinished", "refused"}
    if words := changed_words(record):
        if record.get("update_intent") == "settings":
            return {"message": words, "next": _continue_command(record)}
        way = "apply" if (record.get("addition_scope") is None and record.get("mission_edit") is None
                          and record["changed_input"]["can_close"]) else "continue"
        return {"message": words, "next": f"claudlobby host update {way}"}
    # Not while a run is at work.
    if (outcome or isinstance(error, dict)) and (left := unhealthy_words(record)):
        return {"message": left, "next": _continue_command(record)}
    if not isinstance(error, dict) and not ended:
        return None
    during, reason = record["phase"], ""
    if isinstance(error, dict):
        during, reason = error.get("stage"), _stage_reason(record, error.get("detail"))
    # An operator check runs before a new run: the outcome beside its refusal is an earlier run's.
    at = f" at {_utc(outcome['at'])}" if ended and during != "authorize" else ""
    view = {"message": f"The update stopped during {during}{at}"
            + (f": {reason}" if reason else ". That run kept no reason.") + _bring_back(record, reason)}
    if _continues(record):
        restart = _ran_out(record) and not record.get("mission_edit") and not record.get("update_intent")
        view["next"] = "claudlobby host update apply" if restart else _continue_command(record)
    return view


def _bring_back(record, reason=""):
    """The end of a `stopped` message when bots are down or may be: that they are, and what starts them again. A restart
    of the computer ended those that the update had not stopped yet, too."""
    bots = ("No bot can start until the update ends" if _restarted(record) and _turns_bots_away(record) else
            ". ".join(filter(None, (_bots_down(record), _bots_told_to_start(record)))))
    return ((" " if not reason or reason.endswith(".") else ". ")
            + f"{bots}: {_continue_command(record)} finishes the update and starts what it stopped.") if bots else ""


def _unfinished_text(root, record, failure):
    """The notice for a job run that left the update unfinished, or None when it finished.

    Each cause it quotes is redacted, then clipped (#2715). With no `failure`, as
    when a page reads the record later, it quotes the reason the record keeps. Of
    a finished update that left something down it quotes nothing.
    """
    if record is None or record["phase"] == "done" and not record.get("health_errors"):
        return None
    def clip(value, limit=300):
        value = " ".join(str(value).split())
        return _redacted(value if record.get("mission_edit") is None else _no_way_on(value))[:limit]
    if words := changed_words(record) or waited_words(record):  # with its own ways on, and no bot is down for it
        return f"FLEET ALERT: host update {record['request_id']} did not finish (root {root}, phase {record['phase']}): {words}"
    request = record["request_id"]
    pin = f" --expected-request {request}" if _canonical_request_id(request) else ""
    # On a full disk the record holds nothing of this run's end, and only the run itself knows that it stopped.
    unsaved = failure is not None and not _stopped_too(record)
    also = "The last run stopped too, and its reason could not be saved." if unsaved else None
    if left := unhealthy_words(record, also=also, command=_CONTINUE + pin):
        return (f"FLEET ALERT: {left} from a shell outside any bot session. "
                f"Every detail: claudlobby host update status --full (root {root}).")
    if failure is not None:
        cause = clip(failure) or type(failure).__name__
        error = record.get("stage_error")
        if (isinstance(error, dict) and isinstance(error.get("detail"), str) and error["detail"].strip()
                and f"application stage {error.get('stage')} " in str(failure)):
            cause += f" ({clip(error['detail'].strip().splitlines()[-1])})"
    else:
        error = record.get("stage_error")
        cause = clip(_stage_reason(record, error.get("detail"))) if isinstance(error, dict) else ""
    cause = cause or "it stopped before it finished"
    bots = "".join(f"{words}. " for words in (_bots_down(record), _bots_told_to_start(record)) if words)
    if record.get("mission_edit") is not None and _ran_out(record):  # the bots are looked at after this
        return (f"FLEET ALERT: host update {request} did not finish (root {root}, phase {record['phase']}): "
                f"{cause.rstrip('.')}. Nothing was stopped or changed. To go on, read claudlobby host update status.")
    return (f"FLEET ALERT: host update {request} did not finish "
            f"(root {root}, phase {record['phase']}): {cause}. {bots}Whatever it stopped and has not "
            "restored stays down: read claudlobby host update status, then run claudlobby host "
            f"update continue{pin} from a shell outside any bot session.")


def _notice_door(store, record):
    """The scripts directory the notice runs, and a note when it is not the retained one.

    The copies retained beside the quiet support run while each still matches its
    digest (#2715). An update prepared before they were retained runs the live
    checkout's, as before; one whose retained copies changed runs them too, and
    says so.
    """
    retained = record.get("notice_support")
    if retained is None:
        return store.installation.native, None
    try:
        directory, _ = _support_paths(store, record)
        expected = {**retained, "supervisor.sh": record["quiet_support"]["supervisor.sh"]}
        if set(retained) == set(_NOTICE_SUPPORT) and all(
                _digest((directory / name).read_bytes()) == digest for name, digest in expected.items()):
            return directory, None
    except (OSError, KeyError, TypeError, UpdateError):
        pass
    return store.installation.native, "its retained alert scripts changed, so the live checkout's ran"


def _stop_door(process):
    """Stop an alert door past its limit: SIGTERM first, then SIGKILL for what is left (#2715).

    On SIGTERM each bash in the door runs its EXIT trap, where lib-common removes
    its scratch directory (tg-post.sh makes none, so its token is in no file); a
    SIGKILL skips that. TMPDIR cannot keep that directory private: macOS's mktemp
    puts it in the per-user temp directory whatever TMPDIR says. macOS also sends
    nothing to a group that holds an unreaped zombie, failing with EPERM, so a
    refused signal is sent again, and the door's own bash is reaped while the
    group is watched. A child that ignores SIGTERM can hold the bash waiting on
    it past the grace (macOS's bash 3.2 ran the trap only once it ended), and the
    SIGKILL then ends both without the cleanup.
    """
    for number, grace in ((signal.SIGTERM, _NOTICE_GRACE), (signal.SIGKILL, 5)):
        deadline = time.monotonic() + grace
        sent = False
        while time.monotonic() < deadline:
            process.poll()
            try:
                os.killpg(process.pid, 0 if sent else number)
                sent = True
            except ProcessLookupError:
                deadline = None
                break
            except PermissionError:
                pass
            time.sleep(0.05)
        if deadline is None:
            break
    try:
        process.communicate(timeout=1)
    except (OSError, subprocess.SubprocessError):
        pass


#: One event through the installation's own Plane door, the one every script's FLEET ALERT is recorded through.
_EVENT = r'''
. "$1/lib-common.sh" >/dev/null 2>&1 || exit 3
set +e
emit_fleet_event "$2" claudlobby-update "$3" "" fleet
exit "${FLEET_EVENT_RC:-0}"
'''


def _record_event(event, store, record, reason):
    """Record on the Plane that one job run stopped, and why (#3529). Never raises, and changes no update.

    The door keeps the event in its queue while the Plane is down, as an update leaves it, and the Plane
    takes it when it is back. An event that could not be kept is told on stderr.

    A first installation has no Plane before `restore`, and its next run refuses any queue folder it finds in that
    place (`_fresh_root`). So until then it records none: the record, status and the alert have the reason.
    """
    if record.get("initialization_scope") is not None and record["phase"] not in {"restore", "done"}:
        return
    try:
        data = json.dumps({"reason": reason, "request_id": record["request_id"], "phase": record["phase"],
                           "attempt": (record.get("job_dispatch") or {}).get("attempt")})
        process = subprocess.Popen(
            ["/bin/bash", "--noprofile", "--norc", "-c", _EVENT, "update-event", str(store.installation.native),
             event, data],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=store.root,
            env={"PATH": f"{Path(sys.executable).parent}:{_NOTICE_PATH}", "LC_ALL": "C", "HOME": str(Path.home()),
                 "CLAUDLOBBY_ROOT": str(store.root), "FLEET_EVENT_EMIT_TIMEOUT_S": str(_NOTICE_TIMEOUT - 5),
                 **{key: os.environ[key] for key in ("PLANE_EMIT_DISABLED",) if key in os.environ}},
            start_new_session=True)
        try:
            status = process.wait(timeout=_NOTICE_TIMEOUT)
        except subprocess.TimeoutExpired:
            _stop_door(process)
            status = None
        if status in (0, 6):  # recorded, or kept in the queue
            return
        detail = f"no answer within {_NOTICE_TIMEOUT} s" if status is None else f"the Plane door exited {status}"
    except Exception as exc:
        detail = type(exc).__name__
    _say(f"claudlobby update: the Plane has no event for this stopped run: {detail}")


def _record_stopped_run(store, failure):
    """The Plane event of a run that ended unfinished or refused, or finished and left a unit unhealthy.
    A finished, healthy update has none, whatever ended its run."""
    try:
        record = store.load()
        if record is None:
            return
        if view := stopped_view(record):
            reason = view["message"]
        elif left := unhealthy_words(record):  # a run whose outcome was not saved
            reason = left
        elif failure is not None and _pending(record):
            reason = f"The run did not end cleanly, in {record['phase']}: {_reason(record, failure)}"
        else:
            return
    except Exception as exc:
        _say(f"claudlobby update: the Plane has no event for this run: {type(exc).__name__}")
        return
    _record_event("host_update_stopped", store, record, reason)


def _send_notice(store, door, text, roster=None):
    """Post one line through the alert door in `door`: (status, detail)."""
    command = ["/bin/bash", "--noprofile", "--norc", "-c", _NOTICE, "update-notice",
               str(door), str(store.root / "runtime/bots")]
    environment = {"PATH": _NOTICE_PATH, "LC_ALL": "C", "HOME": str(Path.home()),
                   "CLAUDLOBBY_ROOT": str(store.root), "PLANE_EMIT_DISABLED": "1"}
    if roster is not None:
        environment["CLAUDLOBBY_SWEEP_GENERATION"] = roster.generation
        environment["CLAUDLOBBY_NATIVE_PYTHON"] = sys.executable
        # Keep host order (root, flat, nested). A fleet's own channel environment
        # never selects a host recipient. No runtime directories outside the map.
        for root, names in sorted(roster.teams.values(), key=lambda item: (len(item[0].parts), item[0])):
            if names:
                command.extend([str(root / "runtime/bots"), "\n".join(names)])
        if not roster.generation or not any(names for _, names in roster.teams.values()):
            return "unavailable", "no published host alert recipient"
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, cwd=store.root, env=environment,
                                   start_new_session=True)
    except OSError as exc:
        return "failed", f"bash did not start: {exc}"
    try:
        output, _ = process.communicate(text.encode() + b"\0", timeout=_NOTICE_TIMEOUT)
    except subprocess.TimeoutExpired:
        _stop_door(process)
        return "failed", f"no answer within {_NOTICE_TIMEOUT} s"
    status, _, detail = output.decode("utf-8", "replace").strip().partition("\t")
    if status not in {"carrier_accepted", "failed", "unconfigured", "unavailable"}:
        return "failed", "the alert door gave no answer"
    return status, detail


def _notify(store, subject, compose, *, roster=None):
    """Post through the alert door. Return True only for carrier acceptance. Never raise (#2702)."""
    note = None
    try:
        record = store.load()
        text = compose(record)
        if text is None:
            return
        door, note = _notice_door(store, record)
        if roster is None:
            status, detail = _send_notice(store, door, text)
        else:
            status, detail = _send_notice(store, door, text, roster)
    except Exception as exc:  # a notice must never replace the update's own result
        status, detail = "failed", type(exc).__name__
    note = f"; {note}" if note else ""
    if status == "carrier_accepted":
        print(f"claudlobby update: posted that {subject} ({detail}{note})", file=sys.stderr)
        return True
    print(f"claudlobby update: nobody was told that {subject}: {status}"
          + (f": {detail}" if detail else "") + note, file=sys.stderr)


def _schedule_pause_notice(store, record):
    """One observed group for the host alert route, independent of who carries the notice."""
    prior = record.get("schedule_pause_notice")
    if not record.get("coverage") or prior and prior.get("carrier_accepted") is True:
        return
    facts = record["runner_progress"]
    if (not store._runner_entry or store._runner_entry != _entry_identity(record)
            or facts["request_id"] != record["request_id"] or facts["phase"] != record["phase"]
            or facts["attempt"] != record["job_dispatch"]["attempt"]
            or record["job_dispatch"]["state"] != "finished" or facts["outcome"] != record["job_outcome"]):
        return
    # A refused send can be retried with the original entry's evidence. A
    # later entry cannot supply a missing pause or quiet observation for it.
    owner = prior or facts
    if not (0 < owner["attempt"] <= facts["attempt"] and 0 < owner["entry_seq"] <= facts["entry_seq"]):
        return
    rows = {key: item for key, item in _frozen_consumers(record).items()
            if item["intent"]["installed"] and _active_schedule(key, item["intent"])
            and _quiet_receipt_matches(record["quiet"].get(key), record["scope"][key])}
    view = _coverage_view({**record, "consumers": rows}, owner, _point(), entered=owner["entered"])
    if not view or not view["fenced_at"] or not view["schedules"]["quieted"]:
        return
    notice = dict(request_id=record["request_id"], reason="scheduled_pause", audience="host",
                  count=view["schedules"]["quieted"], attempt=owner["attempt"],
                  entry_seq=owner["entry_seq"], entered=owner["entered"])
    if prior is None or prior == notice:
        return notice


def _notify_unfinished(store, failure):
    """Tell a human, once per job run, that this run left the update unfinished (#2702).

    This job is the one process still running when an update cannot finish: the
    bots, the plane daemon and every timer that would page someone (fleet-pulse,
    keepalive) are among what it stopped. So it posts the notice itself, to
    Telegram, which nothing the update stops carries. The notice never changes
    the run's own outcome.
    """
    pending = None

    def compose(record):
        nonlocal pending
        text = _unfinished_text(store.root, record, failure)
        if text:
            try:
                notice = _schedule_pause_notice(store, record)
            except Exception:
                return text  # Optional context must never silence the incident.
            if notice:
                pending = record, notice
                count = notice["count"]
                text += (f" The updater confirmed a planned pause for {count} schedule{'s' if count != 1 else ''}."
                         " Check the next scheduled runs after recovery.")
        return text

    accepted = _notify(store, "this update did not finish", compose)
    if pending:
        record, notice = pending
        if accepted:
            notice["carrier_accepted"] = True
        if notice == record.get("schedule_pause_notice"):
            return
        try:
            if store.load() != record:
                raise UpdateError("update changed during notice")
            store.save({**record, "schedule_pause_notice": notice})
        except Exception as exc:
            print(f"claudlobby update: schedule pause notice was not recorded: {type(exc).__name__}", file=sys.stderr)


_REMIND_EVERY = 24 * 3600  # how often a person hears of it, and nothing else: no job starts or stops by it


def _last_run_ended(installation, record):
    """When the last run of this update ended, by its own outcome or, of a killed one, its last sign. None while a run
    is at work, or when no run was ever sent off: nothing was told then, so there is nothing to remind of."""
    if record.get("job_dispatch") is None:
        return None
    if outcome := record.get("job_outcome"):
        return outcome["at"]
    if "stopped" not in job_now(installation, record):
        return None
    return max(point["at"] for point in _run_points(record))


def remind_unfinished(installation, *, roster):
    """Tell the people whom the update's own alert went to, once a day, that it is still unfinished (#2737).

    Every team's pulse calls this, and they share one mark for the update. Its lock is held while the reminder is
    sent, so that two pulses in one minute send one. The mark gets the new time only once the carrier has taken it.
    It is written before that too, with the time it holds: where it cannot be written, on a full disk say, a reminder
    would go out at every pulse, so none does. True when a reminder went out.
    """
    store = UpdateStore(installation)
    record = store.load()
    if not _pending(record) or not _continues(record) or (ended := _last_run_ended(installation, record)) is None:
        return False
    descriptor = os.open(store.state / "update-reminder.json", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "rb+", buffering=0) as mark:
        try:
            fcntl.flock(mark, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False  # another team's pulse is sending it
        run = [record["request_id"], ended]
        try:
            kept = json.load(mark)
            told = kept["at"] if kept["run"] == run else ended  # a later run sent an alert of its own
        except (KeyError, TypeError, ValueError):
            told = ended
        told = told if type(told) is int else ended
        if 0 <= _epoch() - told < _REMIND_EVERY:
            return False

        def write(at):  # in place: the lock is on this very file
            said = json.dumps({"run": run, "at": at}).encode()
            os.pwrite(descriptor, said, 0)
            os.ftruncate(descriptor, len(said))
            os.fsync(descriptor)

        def compose(record):
            text = _unfinished_text(store.root, record, None)
            return text and text.replace("FLEET ALERT: ", "FLEET ALERT: Daily reminder of an unfinished update. ", 1)
        try:
            write(told)
        except OSError as exc:
            _say(f"claudlobby update: no reminder was sent, because its mark cannot be written: {type(exc).__name__}")
            return False
        if roster is None:
            _say("claudlobby update: no reminder was sent without a published roster")
            return False
        if not _notify(store, "this update is still unfinished", compose, roster=roster):
            return False
        write(_epoch())
    return True


def _record_outcome(store, *, returned, entered, proven, failure):
    """Save how this job run ended, with its dispatch finished when it entered, and why: one write.

    The outcome is decided here, by the job itself, and read from the record
    alone: `finished` when the run returned or left nothing to go on with,
    `unfinished` when it entered the update and did not return (an interruption
    included), `refused` when it was refused before entering it. A record with
    no dispatch gets none: the run spoke for no dispatch. Nor does one from a run
    not `proven` to be the job.

    Why it ended early goes where a failed stage's reason does, as `stage_error`,
    with the phase it was in: every reader, an older updater's included, shows
    that, and the next run clears it on entry (#3529). A stage that failed in
    this run has already kept its own reason, which stays. A finished update is
    left as it is: nothing would clear a reason there.
    """
    record = store.load()
    if record is None:
        return
    dispatch = record.get("job_dispatch") if proven else None
    keeps = failure is not None and _pending(record) and not (entered and record.get("stage_error"))
    if dispatch is None and not keeps:
        return
    if keeps:
        record["stage_error"] = {"stage": _progress_stage(record), "detail": _reason(record, failure)}
    if dispatch is not None:
        if entered:
            record["job_dispatch"] = dispatch = {**dispatch, "state": "finished"}
        record["job_outcome"] = {"attempt": dispatch["attempt"], "at": _epoch(),
                                 "result": "refused" if not entered else
                                 "finished" if returned or not _pending(record) else "unfinished"}
        if isinstance(failure, _Ended) and record.get("runner_progress"):
            record["runner_progress"]["ended"] = "SIGTERM"  # `_cut_by_restart` asks for it; the next run drops it
    store.save(record)


def _close_waited_out(store):
    """The job's last act for an ordinary update whose wait for the bots ran out, and for a mission or project change
    that stopped nobody. It touched nothing, so it closes by itself: standing on, it would hold every timed job back and
    wait for somebody to finish it. Its notice and its Plane event are out by now. Whatever goes wrong here, the next
    entry closes it (``clear_unfinalized_addition``)."""
    try:
        record = store.load()
        if _ran_out(record) and record.get("mission_edit") is not None:
            record = _application_stage(store, "check-inputs")  # a run that was ended has not looked at the bots
        if _ran_out(record):
            return close_untouched_update(store)
    except Exception as exc:
        _say(f"claudlobby update: this update was not closed: {type(exc).__name__}: {_reason({}, exc)}")


def _closed_since(store, record):
    """What became of an update that closed itself and left the one on record standing: nobody was there to read it,
    and that older one reads as done. None when there is none, and from the next update on."""
    if _pending(record):
        return None
    stands = None if record is None else record["request_id"]
    kept = [_read_closed(store.state, path.stem) for path in (store.state / "closed-updates").glob("*.json")]
    # A refused change is the record that stands.
    last = max((closed for closed in kept if closed is not None
                and (closed["request_id"] if closed.get("edit") else closed.get("stands", "")) == stands),
               key=lambda closed: closed["at"], default=None)
    if last is not None and last.get("edit"):
        return f"The last change was refused at {_utc(last['at'])}: {_closed_words(last)}"
    if last is None or not last["by_itself"]:
        return None
    return f"A later update was closed at {_utc(last['at'])}: {_closed_words(last)}"


def _run_native_update(installation):
    """Fixed job entry: kernel membership, then the one resumable coordinator.

    A run that leaves the update unfinished posts one notice and records one Plane
    event before it exits, a refused run included (#2715), unless the refusal says this process may not
    be the update's job. It records its outcome and why it stopped first, and a
    record that cannot be saved never stops the notice or replaces the run's own
    error: the reason then goes to stderr.
    """
    with UpdateStore(installation, wait=True) as store, _ending_with_a_reason() as hold:
        failure, speaks, entered = None, True, False
        first_refusal = False
        # Only a process that has shown it is the job writes an outcome for the
        # job's dispatch; one refused before that may be a hand-run `_run`.
        proven, returned = False, False
        try:
            if closing_update(store, store.load()) is not None:
                speaks = False  # the person was told: nothing is left to run, and no second alert
                return store.load()
            jobs, independent, adapter = _retained_job(store)
            record = store.load()
            # A process that has not shown it is the job may be a hand-run `_run`
            # that took this lock while the job waits for it: it speaks for no
            # update, and the job reports its own run.
            speaks = False
            binding = record.get("updater_job")
            if binding is None:
                raise UpdateError("independent native job has no retained binding")
            jobs.verify_update_job_runner(independent, adapter, Path(record["native_install_directory"]),
                                          native_target=binding["target"])
            dispatch = record.get("job_dispatch")
            if record.get("update_intent") and dispatch and dispatch["state"] != "pending":
                return record  # a duplicate manager start cannot consume the same attempt twice
            speaks = proven = True
            _check_bound_job(store, jobs, independent, adapter)
            if dispatch is None or dispatch["state"] not in {"pending", "entered", "finished"}:
                raise UpdateError("native updater lacks its original dispatch intent")
            record["job_dispatch"] = {**dispatch, "state": "entered"}
            _begin_progress(record, entering=True)
            store._runner_entry = _entry_identity(record)
            record["job_clock"] = {**record.get("job_clock", {}),
                                   "entered_at": record["runner_progress"]["entered"]["at"]}
            store.save(record)
            entered = True
            with _telling_long_commands(store):
                result = run_prepared_update(store)
            returned = True
            return result
        except BaseException as exc:  # whatever stops a run, its record says what
            failure = exc
            if not (entered and isinstance(exc, UpdateError) and _first_upgrade_candidate_stage(record, "retire-render")):
                raise
            current = store.load()
            first_refusal = untouched_update(current) and (closing_update(store, current) or {}).get("refused")
            if not first_refusal and not _ran_out(current):
                raise
        finally:
            hold()
            try:
                if speaks:
                    _record_outcome(store, returned=returned, entered=entered, proven=proven, failure=failure)
            except Exception as exc:
                _say(f"claudlobby update: this run's outcome was not recorded: {type(exc).__name__}"
                     + (f"; it stopped for: {_reason({}, failure)}" if failure is not None else ""))
                if returned:
                    raise
            finally:
                if speaks:  # the notice first: the computer may be shutting down
                    _notify_unfinished(store, failure)
                    _record_stopped_run(store, failure)
                    # Restore the previous record last, after recording the refusal against this request.
                    restored = close_untouched_update(store) if first_refusal else _close_waited_out(store)
        # The request remains refused. A completed no-effect close must leave
        # the shared native unit idle for the verified predecessor's next try.
        if not restored or not healthy_done(restored) or restored["target"] != record["before"]:
            raise failure
        _say(f"First upgrade {record['request_id']} closed without changing the installation: {error_line(failure)}")
        return restored


#: The record's collections that grow with the units and files an update touches. On one host with
#: 136 units they made 1.56 MB of a 1.57 MB status (#2783), so `host update status` leaves them out
#: unless it is given `--full`, and counts them instead. Compact `health_errors` also includes as
#: much of the error map as can represent every failure within its budget.
_BULKY = ("candidate_config", "consumers", "health_errors", "publication", "quiet", "render_warnings", "scope", "stays")
#: The member collections a compact status counts in the two of them that are not keyed by unit.
_COUNTED = {"candidate_config": ("fleets", "owned_outputs", "units"), "publication": ("blobs", "rows")}


def _left_out(key, value):
    """What a compact status says about one collection it leaves out: its size and its counts."""
    row = {"bytes": len(json.dumps(value, sort_keys=True).encode())}
    if not isinstance(value, dict):
        return row
    if key in _COUNTED:
        row.update((name, len(value[name])) for name in _COUNTED[key] if isinstance(value.get(name), (dict, list)))
        if key == "publication" and isinstance(value.get("status"), str):
            row["status"] = value["status"]
        return row
    row["units"] = len(value)
    if key == "consumers":
        progress = [entry for entry in value.values() if isinstance(entry, dict)]
        for field in ("park", "stop", "restore", "checkpoint_state"):
            states = {}
            for entry in progress:
                if isinstance(entry.get(field), str):
                    states[entry[field]] = states.get(entry[field], 0) + 1
            row[field] = dict(sorted(states.items()))
        for mark in ("publication_complete", "session_gone"):
            row[mark] = sum(entry.get(mark) is True for entry in progress)
        row["restore_error"] = sum("restore_error" in entry for entry in progress)
    return row


# The browser's final answer is capped at 8192 bytes. Its local child reply uses
# a name-keyed map (including JSON null per name), so allow room for that encoding.
_BROWSER_STATUS_BYTES = 32 * 1024
_BROWSER_ANSWER_BYTES = 8192
_COMPACT_HEALTH_BYTES = 1024
#: A team's or a bot's own short name, as the installer passes it on to a page.
_BROWSER_BOT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def _boot_wait(key, intent):
    """How many seconds this bot's unit waits before it starts. A restore takes the bots in that order, a team's leads
    first, and those that wait the same time by the name of their unit (`update_operation._place`, which this stdlib
    entry cannot import: a test holds the two to one answer). 0 for a unit that names no wait, as every Mac's, and for
    one that cannot be read."""
    unit = intent.get("candidate") or intent.get("generated")
    if not unit or Path(key).suffix != ".service":
        return 0
    try:
        lines = [line.strip() for line in base64.b64decode(unit["content"]["base64"]).decode("utf-8").splitlines()
                 if line.strip().startswith("ExecStartPre=")]
    except (KeyError, TypeError, ValueError):
        return 0
    wait = re.fullmatch(r"ExecStartPre=/bin/sleep (0|[1-9][0-9]{0,3})", lines[0]) if len(lines) == 1 else None
    return int(wait.group(1)) if wait and int(wait.group(1)) <= 3600 else 0


def browser_bots(record):
    """The bots that this start or update is to have running, in the order its restore takes them, each with what the
    record says of it: "up" once its restore is done without an error (`_unit_done`, the rule of every count here),
    "failed" with a restore error, "not_yet" otherwise. A bot that was stopped before and stays so is not among them,
    nor is one that somebody asked to stop meanwhile, nor a new one whose service a person had switched off before it
    was ever started: the restore is done with each of them without starting it.

    None is "cannot tell" and never "none is up": before the restore, and for a record that does not say which of its
    units are bots or what they are called. Nothing here looks at a bot: "up" is what the restore proved when it saved
    the row. The names are the record's own short ones.
    """
    consumers = record.get("consumers")
    if record["phase"] not in ("restore", "done") or not isinstance(consumers, dict) or not consumers:
        return None
    found = []
    for key, item in consumers.items():
        intent = item.get("intent") if isinstance(item, dict) else None
        if not isinstance(intent, dict):
            return None
        if not intent.get("bot_binding") or intent.get("disposition") != "running" or item.get("stop_asked"):
            continue
        if intent.get("kind") == "added" and intent.get("enabled") is False:
            continue
        declaration = intent.get("declaration")
        names = [declaration.get(name) for name in ("fleet", "bot")] if isinstance(declaration, dict) else [None]
        if not all(isinstance(name, str) and _BROWSER_BOT_NAME.fullmatch(name) for name in names):
            return None
        state = "up" if _unit_done(item, "restore") else "failed" if "restore_error" in item else "not_yet"
        found.append((_boot_wait(key, intent), key, {"fleet": names[0], "bot": names[1], "state": state}))
    return [bot for _wait, _key, bot in sorted(found, key=lambda row: row[:2])]


def browser_status(record):
    """Only the fields used by the installer, including its aggregate unit progress and, once the record can tell,
    which bots are up (`browser_bots`)."""
    update = units = bots = None
    if record is not None:
        update = {key: record[key] for key in ("phase", "target", "request_id", "maintenance",
                  "job_dispatch", "job_clock", "job_outcome") if key in record}
        if record.get("addition_scope") is not None:
            update["addition_scope"] = {}
        elif isinstance(record.get("initialization_scope"), dict):
            update["initialization_scope"] = {"manifests": bool(record["initialization_scope"].get("manifests"))}
        error = record.get("stage_error")
        if error:
            stage = error.get("stage") if isinstance(error, dict) else None
            update["stage_error"] = {"stage": stage if isinstance(stage, str) and stage in _STAGES else "other"}
        errors = record.get("health_errors", {} if record["phase"] != "done" else None)
        if not isinstance(errors, dict):
            raise UpdateError("unit health results unavailable; inspect host update status --full")
        update["health_errors"] = dict.fromkeys(errors)
        if isinstance(record.get("runtime_wait"), dict):
            update["runtime_wait"] = {}
        waits = record.get("runtime_waits")
        latest = waits[-1] if isinstance(waits, list) and waits else None
        if isinstance(latest, dict) and latest.get("outcome") == "refused":
            update["runtime_waits"] = [{"outcome": "refused"}]
        units = _unit_progress(record, record["phase"])
        bots = browser_bots(record)
    payload = {"read_only": True, "update": update, "units": units}
    line = _browser_line(payload)
    if bots is None:
        return line
    # `bots` is there only when the record can tell. An installer from before it reads `update` and `units` and
    # passes over any other key. The list never costs the read: one that is longer than the browser's whole answer may
    # be, or that would take this line past its own limit, is left out, and the installer answers "cannot tell".
    listed = json.dumps({**payload, "bots": bots}, separators=(",", ":"))
    fits = (len(json.dumps(bots, separators=(",", ":"))) <= _BROWSER_ANSWER_BYTES
            and len(listed) + 1 <= _BROWSER_STATUS_BYTES)
    return listed if fits else line


def _browser_line(payload):
    line = json.dumps(payload, separators=(",", ":"))
    if len(line) + 1 > _BROWSER_STATUS_BYTES:  # ASCII JSON plus the newline printed by the CLI
        raise UpdateError("browser status exceeds its output limit; inspect host update status --full")
    return line


# Only --full exposes runner evidence. New private fields must never fall through
# into status/recovery or the nested record returned by an apply or continue.
_LEGACY_FIELDS = frozenset("""
    schema installation data_root request_id before target config_fingerprint finalized scope quiet phase maintenance
    git_complete dependencies mission_edit mission_refused conversion_scope conversion_selector initialization_scope
    addition_scope initialization initialize candidate_source candidate_python candidate_render candidate_config
    candidate_cleaned previous_config sql_schema consumers publication render_retirement host_interpreter
    native_install_directory updater_job quiet_support notice_support job_support job_dispatch job_clock job_outcome
    stage_error runtime_wait runtime_waits config_committed health_errors restarted_notified connectors registry_scans
    render_warnings stays leaves
""".split())


def _legacy_record(record):
    if record is not None:
        fields = _LEGACY_FIELDS - {"candidate_config"} if record.get("settings_review") else _LEGACY_FIELDS
        return {key: value for key, value in record.items() if key in fields}


def _closing_view(closed):
    """`stopped` for an update whose closing stopped part way: any entry finishes it first."""
    if closed.get("update_intent"):
        command = _continue_command(closed)
        return {"message": closed["reason"] + f" Run {command} to finish closing it.", "next": command}
    return {"message": closed["reason"] + " Run host update continue to finish closing it.",
            "next": "claudlobby host update continue"}


def status_view(record, *, action="status", written_at=None, closing=None):
    """`host update status` without `--full` (#2783): the record less its bulky collections.

    `update` keeps every other key at its path, led by `phase` and `target`, so a reader that sees
    only the start of the output sees both, after `stopped` when a finished update left something down.
    `omitted` sizes and counts what was left out.
    `record_written_at` is when the record was last saved, not when it reached its phase.
    """
    if record is None:
        return {"read_only": True, "update": None}
    finished = (" ".join(filter(None, (_candidate_kept(record), _settings_files(record), _not_recorded(record),
                                       _restart_notice_failed(record))))
                if record.get("job_outcome") else "")
    stopped = _closing_view(closing) if closing is not None else stopped_view(record)
    record = _legacy_record(record)
    update = {"phase": record["phase"], "target": record["target"]}
    update.update((key, record[key]) for key in sorted(record) if key not in update and key not in _BULKY)
    # A finished update that left something down says so before its phase, which alone reads as fine (#2737).
    view = {"stopped": stopped} if stopped and record["phase"] == "done" else {}
    view.update(update=update, record_written_at=written_at)
    omitted = {key: _left_out(key, record[key]) for key in _BULKY if key in record}
    # Published installers consume only the inner update and treat absent errors
    # as healthy. Keep small maps intact. A count cannot be mistaken for a
    # complete map by those readers: they refuse it. Full diagnostics stay available.
    errors = record.get("health_errors")
    if isinstance(errors, dict):
        compact_errors = errors
        if omitted["health_errors"]["bytes"] > _COMPACT_HEALTH_BYTES:
            compact_errors = dict.fromkeys(errors)
            if len(json.dumps(compact_errors)) > _COMPACT_HEALTH_BYTES:
                compact_errors = len(errors)
        update["health_errors"] = compact_errors
    elif record["phase"] == "done" or "health_errors" in record:
        update["health_errors"] = "unknown"
    if omitted:
        view["omitted"] = omitted
        view["full_record"] = f"claudlobby host update {action} --full"
    if stopped:
        view["stopped"] = stopped
    elif team_preparation(record) and record["phase"] == "quiesce" and record.get("job_dispatch") is None:
        view["prepared"] = {"message": BOT_PREPARED if added_bot(record) else TEAM_PREPARED,
                            "next": "claudlobby host update continue"}
    if finished:
        view["finished"] = {"message": finished}
    if away := away_words(record):
        view["bots_away"] = {"message": away}
    if warned := _warnings(record.get("render_warnings")):
        count, them = ("1 warning", "it") if len(warned) == 1 else (f"{len(warned)} warnings", "them")
        view["warnings"] = {"message": f"The check of the configuration had {count} when this update was prepared. "
                                       f"To read {them}: {_read_warnings(warned)}"}
    view["read_only"] = True
    return view


def _record_stamp(path):
    try:
        observed = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return observed.st_ino, observed.st_size, observed.st_mtime_ns


def update_record_stamp(installation):
    """Detect turnover while reading the current request without taking a lock."""
    return _record_stamp(installation.data_root / "state/update.json")


# Progress is a bounded projection of the record, never another coordinator.
# The observer uses the surviving job support even midway through a Git cutover.
_PROGRESS_DEADLINE = 5
_PROGRESS_BYTES = 32 * 1024
_LIVE = {"running", "starting"}
_INACTIVE = {"inactive", "failed"}
_READ_ERRORS = (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError,
                ImportError, IndexError, OverflowError, subprocess.SubprocessError)


def _utc(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def _observation_key(record):
    facts = record.get("runner_progress", {})
    return (record["request_id"], record["phase"], record["job_dispatch"]["state"],
            record["job_dispatch"]["attempt"], _entry_identity(record), record["updater_job"]["target"],
            facts.get("pid"), facts.get("birth"))


def _observe_progress(store, record):
    """Read the exact job after validating the frozen roster. Never attach."""
    deadline = time.monotonic() + _PROGRESS_DEADLINE
    key = _observation_key(record)
    # Each helper sees the same input. Only this read path gets the snapshot.
    # The real store is read again after the native probe to detect turnover.
    snapshot = types.SimpleNamespace(work=store.work, installation=store.installation, load=lambda: record)
    jobs, installation, adapter = _retained_job(snapshot, deadline=deadline)
    job = _check_bound_job(snapshot, jobs, installation, adapter)
    _authorize_retained_operator(snapshot, adapter, batch=True)

    def observe():
        result = jobs.observe_update_job(installation, adapter, Path(record["native_install_directory"]),
                                         native_target=job.target)
        if result["target"] != job.target or result["state"] not in _LIVE | _INACTIVE:
            raise UpdateError("updater job observation is unavailable")
        return result["state"]

    state = observe()
    if state in _LIVE and record["job_dispatch"]["state"] != "pending":
        # A replacement can already own the same native target while waiting
        # to enter. Only the recorded process can speak for that entry.
        facts = record["runner_progress"]
        pid, birth = facts.get("pid"), facts.get("birth")
        if (not birth or type(pid) is not int or not 1 < pid < 2**31
                or _retained_caller(adapter, job.installed, job.target, pid) != 1
                or _runner_birth(pid, deadline - time.monotonic()) != birth):
            raise UpdateError("updater job no longer proves the recorded runner")
    # A pending launch may still enter. Settings continuation serializes
    # submission and rechecks the exact reserved attempt under lock.
    repeated = False
    recheck = record["job_dispatch"]["state"] == "entered" or record.get("update_intent")
    if (state in _INACTIVE and recheck and not record.get("job_outcome")
            or state == "failed" and (_can_verify_completion(record) or _unverified_refusal_after_notice(record))):
        time.sleep(0.2)
        repeated = observe() == state
        if not repeated:
            raise UpdateError("updater job is changing state")
    # An updater at work writes its record after each unit. That is still the look at it, as long as the update, the
    # attempt, the entry, the phase and the process are the same. One that ended writes nothing any more.
    current = store.load()
    same = current == record or state in _LIVE and current is not None and _observation_key(current) == key
    if not same or time.monotonic() > deadline:
        raise UpdateError("update changed or observation expired")
    return {"key": key, "state": state, "repeated": repeated, "deadline": deadline}


def _unit_summary(record):
    rows = _frozen_consumers(record)
    field = _STAGE_UNITS.get(_progress_stage(record))
    bots = bots_done = running = running_done = other_done = held = restored = 0
    for key, item in rows.items():
        intent = item["intent"]
        bot = bool(intent["bot_binding"])
        done = field and _unit_done(item, field)
        bots += bot
        bots_done += bool(bot and done)
        # A bot that was down has units to put back too, so `total` keeps it: `healthy` needs every unit. A new one
        # has nothing to stop, and starts like the others.
        ran = bot and intent.get("disposition") == "running" and (field != "stop" or intent.get("kind") != "added")
        running += ran
        running_done += bool(ran and done)
        other_done += bool(not bot and done)
        if _active_schedule(key, intent) and item.get("stop") == "done":
            if _unit_done(item, "restore"):
                restored += 1
            elif "restore" not in item or item["restore"] == "files":
                # A service failure can block this schedule before restore
                # begins. Once attempted, an error cannot prove it stayed quiet.
                held += 1
    units = {"done": bots_done + other_done if field else None, "total": len(rows),
             "bots_done": bots_done if field else None, "bots_total": bots,
             "running_done": running_done if field else None, "running_total": running,
             # Prepared files are checked in full twice more before the first stop (`_quiesce`). Any other update only
             # compares its input files there.
             "checking": record["phase"] == "quiesce" and "update_intent" in record and not stops_begun(record),
             "other_done": other_done if field else None, "other_total": len(rows) - bots}
    return units, {"held": held, "restored": restored, "success_after_restore": None}


def _elapsed(point, now, *predecessors):
    for clock in (point, now, *predecessors):
        if clock is not None and (type(clock["at"]) is not int or clock["at"] < 0
                or type(clock["monotonic"]) not in (int, float) or not 0 <= clock["monotonic"] < float("inf")):
            raise UpdateError("update clock is invalid")
    # Check both unrounded clocks: a later event can fall in the same UTC second.
    for earlier in predecessors:
        if earlier is not None and (point["at"] < earlier["at"] or point["monotonic"] < earlier["monotonic"]):
            raise UpdateError("update clocks are out of order")
    seconds = now["at"] - point["at"]
    elapsed = now["monotonic"] - point["monotonic"]
    if seconds < 0 or elapsed < 0 or abs(elapsed - seconds) > 2:
        raise UpdateError("update clock is inconsistent")
    return int(elapsed)


def closed_update_pauses(record, now):
    """Historical UTC intervals only. No native observation, worker or recovery verdict.

    Require one completed entry for the entire observation chain. A retry
    resolving an older hold does not supply the missing pause or commit.
    """
    if not (healthy_done(record) and record.get("git_complete") is True and record.get("finalized") is True
            and _canonical_request_id(record["request_id"])):
        return {}
    facts, dispatch = record["runner_progress"], record["job_dispatch"]
    clock, outcome = record["job_clock"], record["job_outcome"]
    entered, done = facts["entered"], facts["stage_started"]
    if (facts["request_id"] != record["request_id"] or facts["phase"] != "done"
            or type(facts["attempt"]) is not int or type(facts["entry_seq"]) is not int
            or facts["entry_seq"] < 1 or facts["attempt"] != dispatch["attempt"]
            or dispatch["state"] != "finished" or outcome["result"] != "finished"
            or outcome["attempt"] != dispatch["attempt"] or facts["outcome"] != outcome
            or facts.get("wait") or facts.get("error") or facts["advanced"] != done
            or entered["at"] != clock["entered_at"]
            or not record["coverage"]["fenced"]["at"] <= clock["pending_at"] <= entered["at"]
            or not entered["at"] <= done["at"] <= outcome["at"] <= now["at"]):
        return {}
    _elapsed(entered, now)
    _elapsed(done, now, entered)
    _frozen_consumers(record)
    _require_quiet(record)
    closed = {}
    _coverage_view(record, facts, now, entered=entered, closed=closed)
    return closed


def _coverage_view(record, frame, now, *, entered, closed=None):
    """Report only observed boundaries. An open interval never ends at the read clock."""
    coverage = record.get("coverage")
    if not coverage or coverage["request_id"] != record["request_id"]:
        return None
    view = {"fenced_at": None, "committed_at": None, "schedules": None, "recorders": None}
    # A reboot can separate the pre-dispatch fence from a new runner's
    # observations. Keep the old clock unknown without hiding a new hold.
    fence = coverage["fenced"]
    try:
        _elapsed(fence, now)
        if entered:
            _elapsed(entered, now, fence)
        view["fenced_at"] = _utc(fence["at"])
    except UpdateError:
        if not entered or frame["entry_seq"] < 2 or fence["at"] > entered["at"]:
            return None
    if not entered:
        return view

    def point(events, name, after, owner=frame, end=now):
        value = events.get(name)
        if (not value or type(value["attempt"]) is not int or type(value["entry_seq"]) is not int
                or value["attempt"] != owner["attempt"] or value["entry_seq"] != owner["entry_seq"]):
            return None
        _elapsed(value, end, after)
        return value

    hold_steps = ("installing_hold", "hold_loaded", "resuming", "hold_marked", "releasing", "released")

    def hold(events, after, owner=frame, end=now):
        resume = None
        for name in hold_steps:
            after = point(events, name, after, owner, end)
            if not after:
                break
            if name == "resuming":
                resume = after
        return resume, after

    def earlier_release(events):
        # The previous entry can resolve its own hold, never a new one.
        prior = events.get("released")
        try:
            if not (prior and 0 < prior["entry_seq"] < frame["entry_seq"]
                    and 0 < prior["attempt"] <= frame["attempt"]):
                return False
            if view["fenced_at"]:
                _elapsed(prior, entered)
                return hold(events, fence, prior, prior)[1]
            # UTC alone cannot order events within the same second after a reboot.
            return (fence["at"] < events["installing_hold"]["at"] and prior["at"] < entered["at"]
                    and hold(events, None, prior, prior)[1])
        except _READ_ERRORS:
            return False

    committing = point(coverage, "committing", entered)
    committed = committing and point(coverage, "committed", committing)
    if committed and record.get("config_committed") is True and record["phase"] in ("restore", "done"):
        view["committed_at"] = _utc(committed["at"])

    for group in ("schedules", "recorders"):
        view[group] = {"quieted": 0, "restored": 0, "uncertain": 0, "longest_quiet_s": None}
    view["schedules"]["release_unconfirmed"] = 0
    for key, item in record["consumers"].items():
        intent = item["intent"]
        group = _coverage_group(key, intent)
        if not group:
            continue
        counts = view[group]
        events = coverage["units"].get(key, {})
        # A runner can enter after the commit, install a hold, then lose
        # its reply. A missing pause duration must not conceal that hold.
        boundary = committed or entered
        if group == "schedules" and intent["manager"] == "Linux":
            resume, verified = hold(events, boundary)
            # Later hold observations still matter if the first one is missing.
            started = item.get("restore") in ("pending", "done") or any(step in events for step in hold_steps)
            if started and not verified and not earlier_release(events):
                counts["release_unconfirmed"] += 1
        else:
            resume = verified = point(events, "resuming", boundary)

        pausing = point(events, "pausing", entered)
        quiet = pausing and point(events, "quiet", pausing)
        if not quiet or item.get("stop") != "done":
            counts["uncertain"] += 1
            continue
        counts["quieted"] += 1
        if not item.get("restore"):
            continue
        if not view["committed_at"]:
            counts["uncertain"] += 1
            continue
        _elapsed(committing, now, quiet)
        if resume:
            elapsed = _elapsed(quiet, resume)
            counts["longest_quiet_s"] = max(counts["longest_quiet_s"] or 0, elapsed)
        restored = verified and point(events, "restored", verified)
        if restored and _unit_done(item, "restore"):
            counts["restored"] += 1
            if closed is not None and view["fenced_at"] and resume:
                _elapsed(restored, frame["stage_started"])
                # Epochs are truncated. Exclude the second of the quiet
                # observation and stop before any attempt to resume.
                start = quiet["at"] + 1
                if 0 < resume["at"] - start <= elapsed:
                    closed[key] = (start, resume["at"])
        else:
            counts["uncertain"] += 1
    return view


def _wait_view(record, wait, now):
    reason = wait["reason"]
    facts = record["runner_progress"]
    elapsed = _elapsed(wait["started"], now, facts["stage_started"], facts.get("unit"), facts.get("advanced"))
    result = {"reason": reason, "seconds": elapsed, "limit_s": wait["limit_s"]}
    if reason == "native_idle":
        item = record["consumers"][wait["unit"]]
        # The wait at a bot's own stop has asked for its checkpoint. The one for every bot comes before any stop.
        asked = (item.get("checkpoint_state") == "waiting_for_native_idle"
                 and item.get("checkpoint_operation") == record["request_id"] and item.get("stop") is None)
        if record["phase"] != "quiesce" or not (asked or not stops_begun(record)) or not item["intent"]["bot_binding"]:
            raise UpdateError("checkpoint observation changed")
        for name in ("fleet", "bot"):
            value = item["intent"]["declaration"][name]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
                raise UpdateError("checkpoint identity is unavailable")
            result[name] = value
    elif record["phase"] not in _READER_PHASES.get(reason, ()) or wait["unit"] is not None:
        raise UpdateError("unknown runtime wait")
    if type(wait["limit_s"]) is not int or not 0 < wait["limit_s"] <= _RUNTIME_STOP:
        raise UpdateError("unknown wait limit")
    return result


def _progress_state(frame, record, observation, now):
    """Return state and safe next action. Missing evidence never licenses a continuation."""
    dispatch = record.get("job_dispatch")
    phase = record["phase"]
    if not dispatch:
        if record.get("mission_refused"):
            return "refused", "review"
        if record.get("update_intent"):
            if phase == "done" and record.get("declined_render"):
                frame["stopped"] = "Proposal closed without publication. Review again with claudlobby config apply."
                return "refused", "review"
            if view := stopped_view(record):
                if view.get("next") == _continue_command(record):
                    return "interrupted", "continue"
                frame["stopped"] = view["message"]
                return "awaiting_review", "review"
        if team_preparation(record) or record.get("initialization_scope") is not None:
            return "setup", "return_to_setup"
        if phase == "quiesce" and record.get("finalized") and record.get("conversion_scope"):
            return "awaiting_review", "review"
        if phase == "prepare":
            return "preparing", "inspect"
        return "unknown", "inspect"

    frame["attempt"] = dispatch["attempt"]
    facts = record["runner_progress"]
    if (facts["request_id"] != record["request_id"] or facts["phase"] != phase
            or facts["attempt"] != dispatch["attempt"] or type(facts["entry_seq"]) is not int
            or not 0 <= facts["entry_seq"] < 2**63 or not record.get("finalized")
            or phase == "prepare"):
        raise UpdateError("updater dispatch is inconsistent")
    frame["entry_seq"] = facts["entry_seq"]
    frame["prior_error"] = bool(facts.get("prior_error"))
    if frame["units"] is None:
        frame["units"], frame["schedules"] = _unit_summary(record)
    frame["omitted"]["consumers"] = frame["units"]["total"]
    errors = record.get("health_errors")
    if phase in {"restore", "done"}:
        # A restore saves each result before it first makes the aggregate, and a repair saves both at once.
        failures = {key: row["restore_error"] for key, row in record["consumers"].items()
                    if "restore_error" in row}
        if errors == failures:
            frame["omitted"]["health_errors"] = len(failures)
        else:
            frame["omitted"]["restore_errors"] = len(failures)
    if (not observation or observation["key"] != _observation_key(record)
            or not now["monotonic"] <= observation["deadline"] <= now["monotonic"] + _PROGRESS_DEADLINE):
        return "unknown", "inspect"

    worker = observation["state"]
    outcome = record.get("job_outcome")
    if (worker not in _LIVE | _INACTIVE or facts.get("outcome") != outcome
            or outcome and outcome["attempt"] != dispatch["attempt"]
            or dispatch["state"] == "finished" and not outcome
            or outcome and outcome["result"] != "refused" and dispatch["state"] != "finished"):
        raise UpdateError("updater outcome is inconsistent")
    frame["worker"] = worker
    if dispatch["state"] == "pending":
        if ("entered" in facts or record["job_clock"]["pending_at"] > now["at"]
                or outcome and not record["job_clock"]["pending_at"] <= outcome["at"] <= now["at"]):
            raise UpdateError("updater dispatch clock is inconsistent")
        if not outcome:
            if worker in _LIVE:
                return "starting", "wait"
            if record.get("update_intent") and observation.get("repeated"):
                return "interrupted", "continue"
            return "unknown", "inspect"
    else:
        clock = record["job_clock"]
        if (facts["entry_seq"] < 1 or facts["entered"]["at"] != clock["entered_at"]
                or clock.get("pending_at", 0) > clock["entered_at"]
                or outcome and not clock["entered_at"] <= outcome["at"] <= now["at"]):
            raise UpdateError("updater entry clock is inconsistent")
        end = now
        try:
            elapsed = _elapsed(facts["entered"], now)
        except UpdateError:
            if worker not in _INACTIVE:
                raise
            if phase != "done" and not _restarted(record):
                raise
            # No live duration across boots. The last unit or reader gate
            # ends the saved interval. The inactive worker still needs its
            # matching outcome or repeated observation below.
            end = facts.get("unit", facts["stage_started"])
            if end["at"] > now["at"]:
                raise
            elapsed = _elapsed(facts["entered"], end)
        before_gate = facts.get("advanced") if "reader_gate" in facts else None
        inactive = _elapsed(facts["stage_started"], end, facts["entered"], before_gate)
        if "unit" in facts:
            if "reader_gate" in facts or facts["unit"] != facts.get("advanced"):
                raise UpdateError("updater unit and progress clocks disagree")
            inactive = _elapsed(facts["unit"], end, facts["stage_started"])
        elif "reader_gate" in facts:
            # _record_wait restarts inactivity after a reader gate, without
            # advancing a unit or resetting the last real progress time.
            waits = record.get("runtime_waits")
            if (not isinstance(waits, list) or not waits or not isinstance(waits[-1], dict)
                    or facts["reader_gate"] not in ("taken", "refused")
                    or facts["reader_gate"] != waits[-1].get("outcome")
                    or phase not in _READER_PHASES.get(waits[-1].get("gate"), ())):
                raise UpdateError("updater stage and progress clocks disagree")
        elif facts["stage_started"] != facts.get("advanced", facts["entered"]):
            raise UpdateError("updater stage and progress clocks disagree")
        if outcome and any(facts[name]["at"] > outcome["at"]
                           for name in ("stage_started", "unit", "advanced") if name in facts):
            raise UpdateError("updater progress clock is inconsistent")
        if end is now:
            frame["entry_elapsed_s"] = elapsed
            frame["stage_inactive_s"] = inactive
        if "advanced" in facts:
            _elapsed(facts["advanced"], end, facts["entered"])
            frame["last_progress_at"] = _utc(facts["advanced"]["at"])
        if end is now and "unit" in facts:
            frame["since_unit_s"] = inactive

    if worker in _LIVE:
        if outcome or record.get("stage_error") or facts.get("reader_gate") == "refused":
            return "resolving", "wait"
        if worker == "starting":
            return "starting", "wait"
        wait = facts.get("wait")
        if wait:
            active = _wait_view(record, wait, now)
            frame["wait"] = active
            near = active["seconds"] >= min(_RUNTIME_TELL, active["limit_s"] * 0.8)
            expired = active["seconds"] >= active["limit_s"]
            if active["reason"] == "native_idle" and stops_begun(record):  # the wait for every bot has its own limit
                near = near or inactive >= _STAGE_TIMEOUT * 0.8
                expired = expired or inactive >= _STAGE_TIMEOUT
        else:
            near = inactive >= _STAGE_TIMEOUT * 0.8
            expired = inactive >= _STAGE_TIMEOUT
        frame["sustained"] = near
        frame["automatic"] = not expired
        return ("waiting" if wait else "running"), ("investigate" if near else "wait")

    if not (outcome or observation.get("repeated") or record.get("completion_verified") or record.get("notice_reconciled")):
        return "unknown", "inspect"
    if phase == "done":
        if (record.get("git_complete") is not True or record.get("config_committed") is not True
                or record["maintenance"] or errors != failures
                or any(not isinstance(detail, str) for detail in failures.values())):
            return "unknown", "inspect"
        if _notice_incomplete(record) or _legacy_notice_failed(record):
            return "health_issues", "continue"
        if record.get("notice_reconciled") and worker in {"inactive", "failed"} and healthy_done(record):
            if worker == "failed" and _unverified_refusal_after_notice(record):
                return "interrupted", "continue"
            return "healthy", "verify_schedules"
        if errors:
            _require_continuable(record, frame["request_id"])
            return "health_issues", "repair"
        # DONE advances on entry to this phase or on a repaired unit. A fresh
        # runner entering an already complete operation may have neither.
        if (healthy_done(record) and "wait" not in facts and facts.get("error") is None
                and frame["units"]["done"] == frame["units"]["total"]):
            if worker == "inactive" and outcome and outcome["result"] == "finished":
                return "healthy", "verify_schedules"
            if worker in _INACTIVE and _completion_attempt(record):
                if verified := record.get("completion_verified"):
                    if verified["attempt"] == dispatch["attempt"] and facts["entered"]["at"] <= verified["at"] <= now["at"]:
                        return "healthy", "verify_schedules"
                elif observation.get("repeated"):
                    return "interrupted", "continue"
        return "unknown", "inspect"
    _require_continuable(record, frame["request_id"])
    return ("refused" if outcome and outcome["result"] == "refused" else "interrupted"), "continue"


def progress_view(record, observation, now, *, summary=None):
    """One public frame. Raw record values, command output and errors stay local."""
    frame = {"progress_version": 1, "observed_at": _utc(now["at"]), "record_written_at": None,
             "request_id": None, "attempt": None, "entry_seq": None, "phase": None,
             "worker": "unknown", "state": "unknown", "automatic": False, "next": "inspect",
             "wait": None, "units": None, "schedules": None, "entry_elapsed_s": None,
             "since_unit_s": None, "stage_inactive_s": None, "last_progress_at": None,
             "maintenance": None, "coverage": None, "prior_error": None, "sustained": False, "omitted": {},
             "running": None, "stopped": None, "end": None}
    if record and _canonical_request_id(record.get("request_id")) and record.get("phase") in PHASES:
        frame.update(request_id=record["request_id"], phase=record["phase"], maintenance=record["maintenance"])
        try:
            if summary is not None:
                frame["units"], frame["schedules"] = summary
            frame["state"], frame["next"] = _progress_state(frame, record, observation, now)
            if frame["next"] in ("continue", "repair"):
                frame["stopped"] = (stopped_view(record) or {}).get("message")
        except _READ_ERRORS:
            frame["worker"] = "unknown"
        try:
            entered = None
            if frame["entry_elapsed_s"] is not None and frame["worker"] != "unknown":
                entered = record["runner_progress"]["entered"]
            frame["coverage"] = _coverage_view(record, frame, now, entered=entered)
        except _READ_ERRORS:
            pass  # Incomplete optional observations cannot change the worker verdict.
    return frame


def _browser_status_v2(record, frame):
    """Keep the installer's private binding separate from the display allowlist."""
    result = {"browser_status_version": 2, "read_only": True, "binding": None, "progress": None}
    if record is None:
        return result
    if (frame["request_id"] != record["request_id"]
            or frame["attempt"] is not None and not 0 < frame["attempt"] < 2**63):
        raise UpdateError("update binding unavailable")
    result["binding"] = {"request_id": frame["request_id"], "target": record["target"]}
    scope = record.get("initialization_scope")
    display = {key: frame[key] for key in (
        "observed_at", "record_written_at", "attempt", "entry_seq", "phase", "maintenance",
        "state", "worker", "automatic", "next", "sustained", "prior_error", "entry_elapsed_s",
        "since_unit_s", "stage_inactive_s", "last_progress_at")}
    if record.get("addition_scope") is not None:
        display["kind"] = "addition"
    elif scope is not None:
        display["kind"] = "first_team" if scope.get("manifests") else "start"
    else:
        display["kind"] = "update"
    # A restore saves individual results before it makes the aggregate.
    # A missing or stale count must never overrule the shared verdict.
    display["unhealthy_units"] = None
    if frame["state"] in {"healthy", "health_issues"}:
        display["unhealthy_units"] = frame["omitted"].get("health_errors")
    for section, keys in (
            ("wait", ("reason", "seconds", "limit_s")),
            ("units", ("done", "total", "bots_done", "bots_total", "other_done", "other_total")),
            ("schedules", ("held", "restored", "success_after_restore"))):
        values = frame[section]
        display[section] = None if values is None else {key: values[key] for key in keys}
    result["progress"] = display
    return result


def _job_result(path, record, row, expected, now, job):
    """Read one invocation. A zero exit, an old summary or a prefix is not a result."""
    with os.fdopen(os.open(_plain(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or info.st_size > _PROGRESS_BYTES):
            return None
        lines = stream.read(_PROGRESS_BYTES + 1)
        if len(lines) != info.st_size or not os.path.samestat(path.stat(), info):
            return None
    if job == "fleet-pulse":
        if not lines.endswith(b"exit-ok\n"):
            return None
        lines = lines.removesuffix(b"exit-ok\n")
    header, *members, end, newline = lines.decode().split("\n")
    request, attempt, entry, fingerprint, source, at, monotonic = json.loads(header)
    facts = record["runner_progress"]
    # A run between two entries counts: it was written only once its own schedule was back (#2737).
    run, last = (attempt, entry), (facts["attempt"], facts["entry_seq"])
    if (end != "done" or newline or not members or request != record["request_id"]
            or type(attempt) is not int or type(entry) is not int or run > last
            or fingerprint != record["candidate_config"]["fingerprint"] or source != row["source"]):
        return None
    _elapsed(dict(at=at, monotonic=monotonic), now, *([facts["stage_started"]] if run == last else []))
    if not at <= int(info.st_mtime) <= now["at"]:
        return None
    if len(members) != len(expected) or {name.removeprefix("+") for name in members} != expected:
        return None
    return "output" if any(name.startswith("+") for name in members) else "checked"


def _preserved_stop(record, key):
    """Only an unchanged deliberate stop with no returned unit explains an absent enrollment."""
    intent = record["consumers"][key]["intent"]
    witness = record["coverage"].get("stops", {}).get(key)
    if intent["installed"] or not witness:
        return False
    try:
        bot = _plain(Path(intent["bot_binding"][0]))
        stopped = _plain(bot / "data/.stopped").lstat()
        directory = record["candidate_config"]["supervision"]["directory"]
        unit = Path(directory) / Path(intent["declaration"]["source"]).name
        return [stopped.st_ino, stopped.st_ctime_ns] == witness and _record_stamp(unit) is None
    except (OSError, RuntimeError, UpdateError):
        return False


def _job_summary(installation, record, now):
    """Counts of complete, post-restore invocations. No native calls or schedule inference."""
    # The caller verified a healthy final entry. A continuation can finish
    # restore without proving the duration of the preceding pause.
    _require_quiet(record)
    restored = set()
    for key, item in record["consumers"].items():
        intent = item["intent"]
        # Added schedules have activation proof, but no prior native state.
        added = (intent.get("kind") == "added" and intent["scheduled"] and intent["enroll"] is True
                 and intent["enabled"] is True and (intent["manager"] == "Darwin" or key.endswith(".timer")))
        if (added or _active_schedule(key, intent)) and _unit_done(item, "stop") and _unit_done(item, "restore"):
            restored.add(key)
    if not restored or record["coverage"]["request_id"] != record["request_id"]:
        return None
    policy = _installation_policy()
    snapshot = policy._committed_snapshot(installation)
    if snapshot != record["candidate_config"] or snapshot["revision"] != record["target"]:
        return None
    placement = snapshot["supervision"]
    units = {row["source"]: row for row in snapshot["units"] if row["platform"] == placement["manager"]}
    consumers = record["consumers"]
    keys, bindings = {}, {}
    for key, item in consumers.items():
        intent = item["intent"]
        declaration = intent["declaration"]
        keys[declaration["source"]] = key
        if intent["bot_binding"]:
            bindings[declaration["fleet"], declaration["bot"]] = intent["bot_binding"]
    for item in record.get("stays", {}).values():  # the jobs look after these bots as well
        declaration = item["intent"]["declaration"]
        bindings[declaration["fleet"], declaration["bot"]] = item["intent"]["bot_binding"]
    summary = {}
    for source, row in units.items():
        job = policy.recovery_job(installation, row)
        if not job or not row["enroll"]:
            continue
        counts = summary.setdefault(job, {"expected": 0, "verified": 0, "empty": 0})
        counts["expected"] += 1
        try:
            schedule = source
            if placement["manager"] == "Linux":
                schedule = str(Path(source).with_suffix(".timer"))
                if units[schedule]["service"] != Path(source).name:
                    continue
            if keys[schedule] not in restored or not _unit_done(consumers[keys[source]], "restore"):
                continue
            fleet = row["fleet"]
            expected = set(snapshot["identities"]["fleets"][fleet]["bots"])
            if job in ("keepalive", "fleet-pulse"):
                excluded = {intent["declaration"]["bot"] for key in record["coverage"].get("stops", {})
                            if (intent := consumers[key]["intent"])["declaration"]["fleet"] == fleet
                            and _preserved_stop(record, key)}
                if job == "keepalive":
                    expected -= excluded
                else:
                    members = set()
                    for bot in expected:
                        _, label, tmpdir = bindings[fleet, bot]
                        members.add(f"{bot}:{label}:{'stopped' if bot in excluded else tmpdir}")
                    expected = members
            result = _job_result(policy.recovery_file(installation.data_root, row), record, row, expected, now, job)
            if result == "checked" and job == "session-export":
                counts["empty"] += 1
            elif result == ("output" if job == "session-export" else "checked"):
                counts["verified"] += 1
        except _READ_ERRORS:
            continue
    return summary or None


def _preparation_may_be_active(installation, record, stamp):
    """Before dispatch the foreground caller owns the update lock, not a native worker."""
    if not record or not record.get("update_intent") or record.get("job_dispatch"):
        return False
    try:
        with _inspection_lock(installation.data_root / "state/update.lock"):
            return not stamp or stamp != update_record_stamp(installation)
    except _READ_ERRORS:
        return True


def _read_progress(installation, expected, bind=None, *, browser=False, settings=False):
    store = UpdateStore(installation)  # Never entered: no directories, locks, dispatch or attachment.

    def read():
        nonlocal expected
        current = store.load()
        if expected and (current is None or current["request_id"] != expected):
            raise NotContinuable("the requested update is no longer current")
        if not expected and current and _canonical_request_id(current["request_id"]):
            # Bind before the deadline can interrupt the native read, including
            # when the first tick never manages to return a complete frame.
            expected = current["request_id"]
            if bind is not None:
                bind(expected)
        return current

    stamp = update_record_stamp(installation)
    record = read()
    observation = summary = None
    if record and record.get("job_dispatch") and record.get("runner_progress"):
        try:
            summary = _unit_summary(record)  # Verify intent hashes before using native paths.
            observation = _observe_progress(store, record)
        except _READ_ERRORS:
            pass
    frame = progress_view(record, observation, _point(), summary=summary)
    if not browser and frame["state"] == "healthy":
        # Reserve the end of the CLI budget for the request stamp below.
        remaining = signal.getitimer(signal.ITIMER_REAL)[0] if bind else 0
        reserve = min(0.25, _PROGRESS_DEADLINE / 4)
        if not bind or remaining > reserve:
            end = time.monotonic() + remaining
            if bind:
                signal.setitimer(signal.ITIMER_REAL, remaining - reserve)
            try:
                jobs = _job_summary(installation, record, _point())
                if jobs:
                    frame["schedules"]["jobs"] = jobs
            except (*_READ_ERRORS, _ObservationExpired):
                pass  # Work evidence can disappear independently of the update.
            finally:
                if bind:
                    left = end - time.monotonic()
                    if left <= 0:
                        raise _ObservationExpired()
                    signal.setitimer(signal.ITIMER_REAL, left)
    if stamp != update_record_stamp(installation):
        record, stamp = read(), None
        # It was seen at work and went on. `progress_view` holds that look to the record as it is now.
        at_work = observation if observation and observation["state"] in _LIVE else None
        frame = progress_view(record, at_work, _point())
    # A closing receipt outlives the review hold. Until its predecessor is
    # restored, only continuing the same request can finish cleanup.
    dispatch = (record or {}).get("job_dispatch")
    can_close = record and record.get("update_intent") and (
        not dispatch or dispatch["state"] == "pending" and frame["worker"] in _INACTIVE)
    if (can_close or frame["stopped"]) and (closing := closing_update(store, record)) is not None:
        frame["stopped"] = _closing_view(closing)["message"]
        if can_close:
            frame.update(state="interrupted", next="continue")
    if frame["next"] == "continue" and _preparation_may_be_active(installation, record, stamp):
        frame.update(state="unknown", next="inspect", stopped=None)
    if frame["state"] == "interrupted" and frame["worker"] == "failed" and _unverified_refusal_after_notice(record):
        # The current record names the restored predecessor. Only the installer
        # can check the later worker against the refused request.
        frame.update(next="inspect", stopped=None)
        refusal = record["first_worker_refusal"]
        if isinstance(refusal, dict) and _canonical_request_id(refusal.get("request_id")):
            frame["stopped"] = ("Verify the failed worker with the same first-upgrade installer and release "
                                f"using --apply --resume {refusal['request_id']}.")
    if stamp:
        frame["record_written_at"] = _utc(stamp[2] // 1_000_000_000)
    if settings and frame["state"] == "health_issues":
        # Only verified committed results reach this state. Never include error text.
        frame["outstanding"] = sorted(record["health_errors"]) or ["update-restart-notice"]
    elif settings and frame["phase"] == "restore" and frame["next"] == "continue" and record.get("config_committed"):
        # The first restore check can stop before any per-unit errors are recorded.
        frame["outstanding"] = sorted(key for key, row in record["consumers"].items()
                                      if not _unit_done(row, "restore"))
    if "outstanding" in frame:
        frame["committed_revision"] = record["target"]
    return _browser_status_v2(record, frame) if browser else frame


_PROGRESS_ACTIONS = {
    "wait": "Wait for the current worker.",
    "investigate": "Check the sustained wait. Keep watching this worker.",
    "inspect": "Check status --full privately and verify the original job before intervening.",
    "return_to_setup": "Return to setup to review and launch this team.",
    "review": "Review the original preparation before proceeding.",
    "verify_schedules": "Verify the next scheduled run.",
    "reconnect": "Reconnect to the original request.",
}


def _progress_text(frame, away=None):
    def show(value):
        return "?" if value is None else str(value)
    left = frame["stopped"] if frame["state"] in ("health_issues", "request_changed", "refused") else None
    parts = [*filter(None, [left]), frame["observed_at"], frame["request_id"] or "No verified request",
             f'Attempt {show(frame["attempt"])} · entry {show(frame["entry_seq"])}',
             f'{frame["phase"] or "unknown phase"} · {frame["state"]} · worker {frame["worker"]}']
    units = frame["units"]
    if units and units["done"] is not None:
        parts.append(f'{units["done"]}/{units["total"]} · bots {units["bots_done"]}/{units["bots_total"]}'
                     f' · other units {units["other_done"]}/{units["other_total"]}')
    wait = frame["wait"]
    if wait:
        reason = (f'{wait["fleet"]}/{wait["bot"]} to finish its turn' if wait["reason"] == "native_idle"
                  else f'runtime readers at {wait["reason"]}')
        parts.append(f'Waiting {wait["seconds"]}s for {reason}.')
    if frame["since_unit_s"] is not None:
        parts.append(f'Last unit done or given up {frame["since_unit_s"]}s ago.')
    elif frame["stage_inactive_s"] is not None:
        parts.append(f'No stage progress for {frame["stage_inactive_s"]}s.')
    if frame["schedules"]:
        schedules = frame["schedules"]
        parts.append(f'{schedules["held"]} schedules held, {schedules["restored"]} restored.')
        if jobs := schedules.get("jobs"):
            parts.append("Latest recorded checks after restore (verified fleets): " + ", ".join(
                f'{name} {row["verified"]}/{row["expected"]}' +
                (f' (empty polls: {row["empty"]})' if row["empty"] else "")
                for name, row in sorted(jobs.items())) + ".")
        else:
            parts.append("Next run unverified.")
    coverage = frame["coverage"]
    if coverage and coverage["schedules"]:
        schedules = coverage["schedules"]
        if schedules["release_unconfirmed"]:
            parts.append(f'{schedules["release_unconfirmed"]} timer hold releases unconfirmed.')
        if schedules["longest_quiet_s"] is not None:
            parts.append(f'Longest observed pause before a schedule resume was requested was {schedules["longest_quiet_s"]}s.')
    parts.extend(filter(None, [away]))
    if frame["omitted"].get("health_errors"):
        parts.append(f'{frame["omitted"]["health_errors"]} health errors. Inspect status --full privately.')
    elif errors := frame["omitted"].get("restore_errors"):
        parts.append(f'{errors} restore error{"s" if errors != 1 else ""}. Inspect status --full privately.')
    if frame["prior_error"]:
        parts.append("An earlier run reported an error.")
    if frame["automatic"]:
        parts.append("Will continue automatically.")
    parts.extend(filter(None, (frame["running"], None if left else frame["stopped"])))
    if not left or (frame["state"] == "refused" and frame["next"] == "continue"):
        parts.append("Resolve the cause first, then run claudlobby host update continue --expected-request "
                     + frame["request_id"] if frame["next"] in ("continue", "repair")
                     else _PROGRESS_ACTIONS[frame["next"]])
    if frame["end"]:
        parts.append(f'To end this run: {frame["end"]}. Then claudlobby host update continue goes on with it. {_ENDS_LATE}')
    return "  ".join(parts)


def _live_words(frame):
    """What the update does now, in one line for a person who waits for its end. `_progress_text` has the numbers."""
    wait, units = frame["wait"], frame["units"]
    # A repair of a finished update starts the units that did not come up, and its phase stays "done".
    doing = {"quiesce": "Stopping", "restore": "Starting", "done": "Starting"}.get(frame["phase"])
    if frame["state"] == "unknown":
        return "The update could not be looked at just now. Looking again."
    if wait:
        whom = (f"{wait['fleet']}/{wait['bot']} to finish its turn" if wait["reason"] == "native_idle"
                else "running commands to end")
        lasted = _minutes(wait["seconds"]) if wait["seconds"] >= 60 else "less than a minute"
        said = f"Waiting for {whom}, {lasted} so far."
    elif frame["state"] == "starting":
        said = "The update's own job is starting."
    elif frame["state"] == "resolving" or frame["phase"] == "done" and not (units and units["done"] < units["total"]):
        said = "The update is ending."
    elif units and units["checking"]:
        said = "Checking everything once more before anything stops."
    elif doing and units and units["done"] is not None:
        bots = f"{units['running_done']} of {units['running_total']} bots, " if units["running_total"] else ""
        said = f"{doing}: {bots}{units['other_done']} of {units['other_total']} jobs and services."
    else:
        said = "Switching to the new files."
    more = " This takes longer than usual: claudlobby host update status says more." if frame["sustained"] else ""
    return said + more


def _other_run(record):
    """What this run is, as the beginning of a sentence; None for an ordinary update."""
    if record.get("addition_scope") is not None:
        return "The start of a new bot" if added_bot(record) else "The start of a new team"
    return next((said for scope, said in (("mission_edit", "The change to a team"),
                                          ("initialization_scope", "The first setup of this computer"),
                                          ("conversion_scope", "The conversion of this installation"))
                 if record.get(scope) is not None), None)


def _run_name(record):
    return _other_run(record) or f"The update to {record['target']}"


def _why_it_ended(installation, record):
    """Why an update that no run is at work on is not done, and the command that goes on with it. Both are out of the
    one view that `host update status` shows as `stopped`, so they agree."""
    closing = closing_update(UpdateStore(installation), record)
    return (_status_now(installation, record).get("stopped")
            or (_closing_view(closing) if closing is not None else stopped_view(record))
            or {"message": unhealthy_words(record)
                or "The update's job has ended before the update was done, and left no reason.",
                "next": _continue_command(record)})


def _last_words(installation, frame, away):
    """How the update that a person waited for ended, with the command that goes on, and the exit status."""
    if frame["state"] == "interrupted" and frame["phase"] == "done" and frame["next"] == "continue":
        return ("Restoration was recorded. Verify the original request with\n"
                f"{_CONTINUE} --expected-request {frame['request_id']}"), 6
    if frame["state"] == "request_changed":
        if frame["stopped"]:  # it closed itself, so no other one took its place
            return frame["stopped"], 6
        return "Another update has taken the place of this one. To see it: claudlobby host update status", 7
    record = ended = None  # then the frame alone says how it ended
    try:
        found = read_update(installation)
        if found is not None and found["request_id"] == frame["request_id"]:
            ended = _why_it_ended(installation, found) if frame["next"] in ("continue", "repair") else None
            record = found
    except _READ_ERRORS:
        pass
    if _notice_incomplete(record):
        return _restart_notice_failed(record), 6
    if record is not None and record.get("mission_refused"):
        return _closed_since(UpdateStore(installation), record) or "The change was refused. Nothing was changed.", 6
    if frame["state"] == "healthy":
        said = f"{_run_name(record) if record else 'The update'} is done, and all that it had to start is running."
        left = (_candidate_kept(record), _settings_files(record), _not_recorded(record),
                _restart_notice_failed(record)) if record else ()
        return " ".join(filter(None, (said, away, *left))), 0
    if ended is not None:
        said, command = " ".join(filter(None, (ended["message"], _settings_files(record)))), ended.get("next", _CONTINUE)
        # Some of these texts name the way on themselves, without the program's name.
        return said + ("" if command.removeprefix("claudlobby ") in said else f"\nTo go on: {command}"), 6
    if frame["next"] in ("continue", "repair"):  # only the record tells which command goes on
        said = frame["stopped"] or "The update's job has ended."
        if frame["next"] == "continue" and record and record.get("update_intent") == "software":
            return f"{said}\n{_continue_command(record)}", 6
        return f"{said}\nTo see how to go on: claudlobby host update status", 6
    return ("This terminal has lost sight of the update: how it stands could not be read. That alone does not stop it: "
            "an update that is at work goes on by itself. To look again: claudlobby host update status"), 6


def _progress_change(frame):
    """Elapsed clocks are rendered on a heartbeat, never a reason to flood a pipe."""
    wait = frame["wait"]
    return (frame["attempt"], frame["entry_seq"], frame["phase"], frame["state"], frame["worker"],
            frame["units"], frame["schedules"], frame["coverage"], frame["omitted"], frame["next"], frame["automatic"], frame["maintenance"],
            {k: v for k, v in wait.items() if k != "seconds"} if wait else None)


class _ObservationExpired(Exception):
    """Outermost read budget, including stalled files and support loading."""


@contextmanager
def _progress_deadline():
    # Only the standalone foreground CLI owns the process alarm. Nested
    # readers cannot mistake expiry for a recoverable native read failure.
    def expire(*_):
        raise _ObservationExpired()

    if signal.getitimer(signal.ITIMER_REAL)[0]:
        raise _ObservationExpired()
    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, _PROGRESS_DEADLINE)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _add_now(installation, frame):
    """Add what the job runs now, or that its process is gone; after a long wait, also the command that ends it.

    Returns `away_words`. That is no field of the frame: an installer accepts only the fields that it knows."""
    try:
        record = read_update(installation)
    except _READ_ERRORS:
        return
    if record is None or record["request_id"] != frame["request_id"]:
        return
    now = _status_now(installation, record)
    if record.get("mission_refused"):
        frame["stopped"] = _closed_since(UpdateStore(installation), record)
    elif "stopped" in now and frame["next"] in ("continue", "repair"):
        frame["stopped"] = now["stopped"]["message"]
    elif "running" in now:
        frame["running"] = now["running"]["message"]
        if frame["next"] == "investigate" and now["running"]["can_end"]:
            frame["end"] = _end_command(record)
        elif frame["next"] == "investigate":
            frame["running"] += f" It goes on by itself. {_LET_IT_END}"
    return away_words(record)


#: How often a person's `apply` looks in a row without an answer before it gives up, about five minutes in all.
_STAY_LOOKS = 20


def _follow_progress(installation, args, *, stay=False, final_only=False):
    """Print what the update does until it ends. `stay`: for a person whose `apply` or `continue` waits for its end, in
    plain words, and with more patience when a busy computer does not answer."""
    expected = args.expected_request
    def bind(request_id):
        nonlocal expected
        expected = request_id

    tty = args.watch and not args.json and sys.stdout.isatty()
    lines = 0
    failures, previous, printed = 0, None, 0
    try:
        while True:
            try:
                with _progress_deadline():
                    frame = _read_progress(installation, expected, bind, settings=True) if final_only else (
                        _read_progress(installation, expected, bind))
            except NotContinuable:
                frame = progress_view(None, None, _point())
                frame.update(request_id=expected, state="request_changed", next="reconnect")
                if _read_closed(UpdateStore(installation).state, expected) is not None:
                    frame["stopped"] = _no_longer_current(UpdateStore(installation).state, expected)
            except (*_READ_ERRORS, _ObservationExpired):
                frame = progress_view(None, None, _point())
                frame["request_id"] = expected
            state = frame["state"]
            failures = failures + 1 if state == "unknown" else 0
            active = state in ("starting", "waiting", "running", "resolving")
            away = _add_now(installation, frame)
            again = args.watch and (active or 0 < failures < (_STAY_LOOKS if stay else 3))
            change = _progress_change(frame)
            if final_only and not again:
                args.final_frame = frame
                said, code = _last_words(installation, frame, away)
                if code and not args.json and (state == "health_issues" or frame["next"] == "continue"):
                    if state != "health_issues" and "outstanding" in frame:
                        saved = "Software installed" if getattr(args, "intent", None) == "software" else "Settings saved"
                        print(saved + ". Restoration pending for " + (", ".join(frame["outstanding"]) or "final checks") + ".")
                    print(said, flush=True)
                if state == "request_changed" and frame["stopped"] and getattr(args, "intent", None) != "software":
                    raise SettingsDeclined(said)  # Exact closure receipt, not the restored predecessor.
                return code
            if args.json:
                if not final_only:
                    line = json.dumps(frame, separators=(",", ":"), allow_nan=False)
                    if len(line) + 1 > _PROGRESS_BYTES:
                        raise UpdateError("progress exceeds its output limit")
                    print(line, flush=True)
            elif stay and not again:
                said, code = _last_words(installation, frame, away)
                # Not wrapped, so that a person can copy the command.
                print((f"\033[{lines}A\r\033[J" if lines else "") + said, flush=True)
                return code
            elif tty:
                import shutil
                import textwrap
                # Refresh the entire wrapped frame, including when a wait
                # disappears and the new observation occupies fewer lines.
                width = max(1, shutil.get_terminal_size().columns - 1)
                rows = textwrap.wrap(_live_words(frame) if stay else _progress_text(frame, away), width=width,
                                     break_on_hyphens=False)
                clear = f"\033[{lines}A\r\033[J" if lines else ""
                print(clear + "\n".join(rows), flush=True)
                lines = len(rows)
            elif not again or change != previous or time.monotonic() - printed >= 30:
                print(_progress_text(frame, away), flush=True)
                printed = time.monotonic()
            if not again:
                if state == "request_changed":
                    return 7
                return 0 if active or state == "healthy" else 6
            previous = change
            time.sleep(min(15, 2 * 2**failures))
    except KeyboardInterrupt:
        if stay and not final_only:
            print(f"\nOnly the watching has ended. The update goes on by itself. To watch it again: {_WATCH}",
                  file=sys.stderr)
        elif not args.json:
            print("\nObservation stopped. The updater runs independently.", file=sys.stderr)
        return 130
    except BrokenPipeError:
        # Do not retry the failed flush at interpreter exit.
        if sys.stdout is sys.__stdout__:
            with open(os.devnull, "w") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
        return 6


def _stay(installation, args, result):
    """The rest of `apply` and `continue` for a person at a terminal: what became of the command, then the update until
    it ends. Everybody else gets the record at once."""
    record, job = result["update"], result.get("job")
    if job is None:  # nothing was dispatched, and nothing runs
        print(result.get("message") or "No update is open, so there is nothing to go on with.")
        return 6 if result["dispatch"] == "closed" else 0
    name, applies = _run_name(record), args.action == "apply"
    # Neither an update that runs already nor one that stopped before takes in a later edit.
    files = (" It works with the files as they were when it was prepared: after a later edit, run this again when it "
             "is done.") if applies else ""
    if job.get("dispatch") != "attached":
        again = (record.get("job_dispatch") or {}).get("attempt", 1) > 1  # a change can be refused by now
        said = (f"{name} goes on, as a job of its own.{files}" if again
                else f"{name} has been started, as a job of its own.")
    elif applies and _other_run(record):
        raise UpdateError(f"{name} is running, so no update was started. To watch it: {_WATCH}. When it is done, run "
                          "this again.")
    else:
        said = f"{name} is running already.{files}"
    print(f"{said} Closing this terminal or Ctrl-C only ends the watching.", flush=True)
    args.expected_request, args.watch = record["request_id"], True
    return _follow_progress(installation, args, stay=True)


def _status(installation, action):
    """The compact status, timed only when the record did not change while it was read."""
    before = update_record_stamp(installation)
    record = read_update(installation)
    written_at = None
    if record is not None and before is not None and update_record_stamp(installation) == before:
        written_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(before[2] // 1_000_000_000))
    closing = closing_update(UpdateStore(installation), record)
    view = {**status_view(record, action=action, written_at=written_at, closing=closing), **_status_now(installation, record)}
    if "stopped" in view and _preparation_may_be_active(installation, record, before):
        del view["stopped"]
    # A closed update publishes nothing any more, and its render may be gone in part.
    if closing is not None:
        return view
    if said := _closed_since(UpdateStore(installation), record):
        view["closed"] = {"message": said}
    jobs = {"jobs": {"message": said}} if (said := switched_words(record)) else {}
    return {**view, **jobs, **_switches_now(installation, record, view)}


def _switches_now(installation, record, view):
    """{"switches": ...} for an approved configuration whose switches the `.env` levels have changed since: which,
    and that the next update uses them. {} when none did, before the approval, and while a run is at work or
    about to be, whose end is the time to ask: each team's levels cost a shell.

    Only the plain status asks. `--full` answers programs, in a loop, with an exact set of fields, and
    `--progress` and `--watch` follow the run.
    """
    if (record is None or not record.get("finalized", True) or not record.get("config_fingerprint")
            or not os.path.lexists(installation.data_root / "state/update-work/render") or "running" in view
            or record["phase"] != "done" and record.get("job_dispatch") and "stopped" not in view):
        return {}
    source, python = installation.source, installation.environment / "bin/python"
    # Until the update moves the checkout, the candidate's is the one that rendered this.
    if record.get("git_complete") is not True and (candidate := Path(record.get("candidate_source") or source)).is_dir():
        source, python = candidate, Path(record.get("candidate_python") or python)
    try:
        moved = _changed_switches(installation, record["config_fingerprint"], source=source, python=python, timeout=30)
    except _READ_ERRORS as exc:
        why = _unread(exc)
        said = f"The switches in the .env files could not be compared with this configuration: {why}"
        if _unopened(exc):  # it ends with what to mend
            said = why + (f", then: {_continue_command(record)}" if _pending(record) and _continues(record) else ".")
    else:
        said = "; ".join(moved) + (". This configuration keeps what it was approved with. The next update uses the "
                                   "change.") if moved else None
    return {"switches": {"message": said}} if said else {}


def _mission_status_cli(installation, argv):
    """The normal mission status command remains available under the maintenance fence."""
    parser = argparse.ArgumentParser(prog="claudlobby config mission status")
    parser.add_argument("--root", required=True)
    parser.add_argument("--fleet", required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--seed", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("config", choices=["config"])
    parser.add_argument("mission", choices=["mission"])
    parser.add_argument("status", choices=["status"])
    args = parser.parse_args(argv)
    error, data = None, {}
    if not args.fleet or args.seed or Path(args.root) != installation.data_root:
        error = ("invalid_argument", "select a launched --fleet in its managed installation", 2)
    elif not _canonical_request_id(args.request_id):
        error = ("conflict", "Select the original operation.", 4)
    else:
        try:
            kept = mission_receipt(installation, args.fleet, args.request_id)
            if kept is None or kept.get("kind") is not None:
                error = ("conflict", "The host has no mission operation with that identifier for this team.", 4)
            else:
                data = public_mission_outcome(kept)
        except (OSError, ValueError, RuntimeError):
            error = ("unavailable", "the host could not read this mission operation", 6)
    if args.json:
        # Compatibility with CommandResult without importing the mutable source or venv.
        failure = {"code": error[0], "message": error[1], "retryable": False, "hint": None} if error else None
        print(json.dumps({"ok": error is None, "command": "config.mission.status", "request_id": args.request_id,
                          "release_id": None, "data": data, "error": failure, "schema_version": 1},
                         sort_keys=True, separators=(",", ":")))
    elif error:
        print(error[1], file=sys.stderr)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return error[2] if error else 0


_PLAN_SECONDS = 8.0


@contextmanager
def _inspection_lock(path):
    """Share only a pre-existing, private regular lock with the inspection."""
    fd = os.open(_plain(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o022):
            raise UpdateError("unsafe inspection lock")
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        _verify_inherited_lock(path, fd)
        yield fd
        _verify_inherited_lock(path, fd)
    finally:
        os.close(fd)


@contextmanager
def _plan_deadline():
    """Bound policy, filesystem and child reads in the standalone forecast."""
    def expired(*_):
        raise TimeoutError("forecast expired")

    if signal.getitimer(signal.ITIMER_REAL)[0]:
        raise TimeoutError("forecast timer unavailable")
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, _PLAN_SECONDS)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _generated_caller():
    """Match caller_markers.BOT_OR_TIMER even when the application cannot be loaded."""
    return any(key in os.environ for key in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE",
                                            "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT"))


def _inspect_update(installation, target, inputs):
    # Reserve the last 250 ms for reaping a timed-out reader and closing
    # its inherited locks before the outer deadline can interrupt cleanup.
    deadline = time.monotonic() + _PLAN_SECONDS - 0.25
    state = installation.data_root / "state"
    if _generated_caller():
        return {"plan_version": 1, "read_only": True, "blockers": ["operator_required"]}
    with (_inspection_lock(state / "update.lock") as lock,
          _inspection_lock(state / "runtime-use.lock") as runtime):
        if not _plain(installation.source / ".git").is_dir():
            raise UpdateError("plan requires a complete checkout")
        head = installation.preflight(_inspection_deadline=deadline)
        python = installation.environment / "bin/python"
        env = _application_environment(installation, python)
        # Native probes have their own process groups. Let the application
        # reap them before the parent stops an unresponsive application.
        command = [str(python), "-I", "-B", "-c", _STAGE_IMPORT, str(installation.source),
                   str(installation.directory), "inspect", str(lock), str(os.getpid()),
                   str(runtime), head, target, inputs or "default", str(deadline - 0.35)]
        with subprocess.Popen(command, env=env, cwd=installation.data_root, pass_fds=(lock, runtime),
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            try:
                output, _ = child.communicate(timeout=_remaining(deadline))
            finally:
                if child.poll() is None:
                    child.kill()
        if child.returncode:
            raise UpdateError("installed inspection unavailable")
        installation.preflight(expected_revision=head, _inspection_deadline=deadline)
        report = json.loads(output, object_pairs_hook=_unique_update_fields)
        if (not isinstance(report, dict) or report.get("plan_version") != 1
                or report.get("read_only") is not True or not report.get("blockers")):
            raise UpdateError("no complete inspection")
    _remaining(deadline)
    return report


def _plan_text(report):
    lines = ["Read-only forecast · current installation only"]
    if "request_id" in report:
        return f"Open request {report['request_id']}. Inspect it with claudlobby host update status."
    if "target" in report:
        lines.append(f"{report['current']} → {report['target']} ({report['availability']}). "
                     f"Inputs: {report['inputs'] or 'unspecified'}. Dependency lock {report['dependency_lock']}.")
        for fleet in report["fleets"]:
            lines.append(f"{fleet['name']} · fleet {fleet['fleet']}, projects {fleet['projects']}, "
                         "overlays and effective settings unknown")
        if report["additional_declarations"]:
            lines.append(f"{report['additional_declarations']} additional local declarations outside published scope")
        affected = report["services"]
        lines.append(f"{affected['total']} units · {affected['resume_candidates']} bot resume candidates, "
                     f"{affected['verified_stops']} recorded stops, {affected['unknown_bots']} unknown bots, "
                     f"{affected['paused']} paused, {affected['disabled']} disabled, "
                     f"{affected['timer_holds']} potential timer holds")
    lines.append("Blocked · " + ", ".join(reason.replace("_", " ") for reason in report["blockers"]))
    lines.append("Inspect claudlobby host update status. Retry the forecast when evidence is stable.")
    return "\n".join(lines)


def _plan_cli(installation, argv):
    """Only a local, installation-wide forecast, with no mutation options."""
    parser = argparse.ArgumentParser(prog="claudlobby host update plan", allow_abbrev=False,
                                     description="Forecast current effects without fetching or preparing an update.")
    parser.add_argument("target", metavar="FULL_COMMIT")
    parser.add_argument("--inputs", choices=("published", "authored"), action="append")
    parser.add_argument("--json", action="count", default=0)
    if argv[:5] != ["--root", str(installation.data_root), "host", "update", "plan"]:
        parser.error("plan requires the local installation and no fleet or global options")
    args = parser.parse_args(argv[5:])
    if not _COMMIT.fullmatch(args.target) or args.target != argv[5]:
        parser.error("place the full Git commit immediately after plan")
    if len(args.inputs or ()) > 1 or args.json > 1:
        parser.error("plan options may appear only once")
    inputs = args.inputs[0] if args.inputs else None
    try:
        with _plan_deadline():
            report = _inspect_update(installation, args.target, inputs)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        # Even the installed interpreter can be unavailable. Never relay child
        # diagnostics, paths, raw input values or a partial response.
        report = {"plan_version": 1, "read_only": True, "blockers": ["inspection_unavailable"]}
    print(json.dumps(report, sort_keys=True) if args.json else _plan_text(report))
    return 6  # A forecast cannot yet prove the effective settings or exact effects.


#: Seconds that the notice of a restart waits for the network at most, and between two looks.
_RESTART_WAIT, _RESTART_LOOK = 3600, 15


def _restart_text(root, record):
    """The message about a restart that cut a run of an update, or None when there is nothing to tell. A preparation has
    stopped nothing: its bots start with the computer."""
    if (record is None or record["phase"] in {"prepare", "done"} or not _continues(record)
            or not _cut_by_restart(record)):
        return None
    if not _turns_bots_away(record):
        bots = _own_bots(record)
        left = sum(row.get("stop") == "done" and not _unit_done(row, "restore") for row in bots)
        stands = f"The update has not started {left} of {len(bots)} bots again yet. " if left else ""
    else:
        stands = "No bot can start until the update ends. "
    request = record["request_id"]
    pin = f" --expected-request {request}" if _canonical_request_id(request) else ""
    return ("FLEET ALERT: The computer restarted in the middle of a host update "
            f"(root {root}, phase {record['phase']}). {stands}To go on with it and bring the bots back, run "
            f"`claudlobby host update continue{pin}` from a shell outside any bot session.")


def _carrier_answers():
    """Whether the alert chat's service can be reached, without sending it anything."""
    import socket
    try:
        socket.create_connection(("api.telegram.org", 443), 5).close()
    except OSError:
        return False
    return True


def tell_restart(installation):
    """Tell the alert chat, once for each run that was cut, that the computer restarted in the middle of an update.

    The service manager runs this when the computer starts. It only tells: it takes no lock of the update and never
    goes on with it. A send that failed may still have arrived, so there is one try, and its mark is written before
    it: a run that is cut off, or a second one, sends nothing more. The network can come up after this job, so it
    waits for that first. True when the message went out.
    """
    store, subject = UpdateStore(installation), "the computer restarted in the middle of this update"
    record = store.load()
    if _restart_text(store.root, record) is None:
        return False
    # The run that was cut, by the start of the computer in which it ran. A later restart finds the same one.
    run = [record["request_id"], record["runner_progress"]["boot"]]
    descriptor = os.open(store.state / "update-restart.json", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "rb+", buffering=0) as mark:
        try:
            fcntl.flock(mark, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False  # another run of this job is at it
        try:
            if json.load(mark) == run:
                return False
        except ValueError:
            pass
        until = time.monotonic() + _RESTART_WAIT
        while not _carrier_answers():
            if time.monotonic() >= until:
                _say(f"claudlobby update: nobody was told that {subject}: the alert chat could not be reached")
                return False
            time.sleep(_RESTART_LOOK)
        if _restart_text(store.root, store.load()) is None:
            return False  # somebody went on with it meanwhile
        said = json.dumps(run).encode()
        try:  # in place: the lock is on this very file
            os.pwrite(descriptor, said, 0)
            os.ftruncate(descriptor, len(said))
            os.fsync(descriptor)
        except OSError as exc:
            _say(f"claudlobby update: nobody was told that {subject}: its mark cannot be written: {type(exc).__name__}")
            return False
        return bool(_notify(store, subject, lambda record: _restart_text(store.root, record)))


def _settings_hold(installation, args):
    """Bind the reply to the request under lock, before any interruption or closure can restore its predecessor."""
    with UpdateStore(installation) as store:
        original = store.load()
        if original and original.get("update_intent") == "settings" and original.get("awaiting_review"):
            _authorize_operator(store)
            args.expected_request, args.revision = original["request_id"], original["target"]
            review = original.get("settings_review")
            if not review or closing_update(store, original):
                raise UpdateError("no verified settings review")
            if _settings_changed(review):
                return original, review
            # An interrupted empty hold cannot certify that today's inputs are unchanged.
            _close_empty_review(store, original)
            original = store.load()
            args.expected_request = args.revision = None
        try:
            _prepare_update_locked(store, update_intent="settings")
        except (UpdateError, KeyboardInterrupt) as error:
            held = store.load()
            if (not held or held.get("update_intent") != "settings"
                    or original and held["request_id"] == original["request_id"]):
                raise
            args.expected_request, args.revision = held["request_id"], held["target"]
            if isinstance(error, KeyboardInterrupt) or not held.get("awaiting_review"):
                raise
        else:
            raise UpdateError("settings were not held for review")
        review = held.get("settings_review")
        if not review or closing_update(store, held):
            raise UpdateError("no verified settings review")
        if not _settings_changed(review):
            _note_closing(store, held, "Settings are unchanged. Nothing was stopped.", by_itself=True)
            close_untouched_update(store)
            return held, None
        return held, review


def _command_result(args, outcome, code, message, *, next_step=None, **details):
    if args.json:
        data = dict(result_version=1, intent=getattr(args, "intent", "settings"), outcome=outcome, request_id=args.expected_request,
                    revision=args.revision, next=next_step, **details)
        print(json.dumps(data, separators=(",", ":")))
    elif message:
        print(message)
        if next_step == "inspect" and args.expected_request:
            print(f"claudlobby host update status --progress --expected-request {args.expected_request}")
        elif code and args.expected_request:
            print(f"Request {args.expected_request}")
    return code


#: What the review says of a setting that it cannot compare, beside where to read it.
_GAP_SAYS = {
    "can_change_start": "It can change how the bot starts, its permissions included",
    "own_program": "It starts a program that the team's own file names",
    "copy_missing": "Its copy isn't on this computer yet, so the bot fetches it when it starts, and can be without this "
                    "connector the first time. To have it there first, answer no, run claudlobby --fleet {fleet} host "
                    "cache warm, then claudlobby config apply again",
}


#: What a yes does to a generated file that is not as it was published.
_OUTPUT_SAYS = {
    "missing": "Missing, goes back as it was published",
    "missing_changed": "Missing, goes back with the changes above",
    "replaced": "Changed by hand, this yes replaces it",
    "removed": "Changed by hand, this yes removes it",
}


def _show_settings(held, review):
    print(f"Software stays at {held['target']}. Request {held['request_id']}.")
    for change in review["changes"]:
        who = change["fleet"] + ("/" + change["bot"] if "bot" in change else "")
        field = change["setting"]
        if "before" in change:
            count = "" if field in ("model", "effort", "permission_mode") else " count"
            print(f"{who}  {field}{count}  {change['before'] if change['before'] is not None else 'default'}"
                  f" -> {change['after'] if change['after'] is not None else 'default'}")
        else:
            print(f"{who}  {field} changed")
    print("Changed groups: " + ", ".join(review["categories"]))
    own = review.get("local_files") or {}
    for heading, lines in (("The settings of a Claude account changed. They say what its bots may do without asking, and which "
                            "programs start with them. Read the file before you say yes:", own.get("accounts")),
                           ("Changed files of yours:", own.get("files"))):
        if lines:
            print("\n  ".join([heading, *lines]))
    if own.get("more"):
        print(f"  and {own['more']} more")
    for output in review.get("outputs", ()):
        path = output["path"]  # a file that nobody published can have any name
        print(f"{_OUTPUT_SAYS[output['state']]}: {path if path.isprintable() else ascii(path)}")
    print("A yes stops what runs on this computer and starts it again. What is stopped stays stopped. In stop order:")
    for row in review["services"]:
        effect = f", switch {row['switch']}" if row["switch"] else ""
        print(f"  {row['unit']}  {row['state']}{effect}")
    print("Restore groups (inactive units stay inactive unless enabled):")
    for group in sorted({row["restore"] for row in review["services"]}):
        print("  " + ", ".join(r["unit"] for r in review["services"] if r["restore"] == group))
    if notice := review.get("restart_notice"):
        before, after = ("enrolled" if notice[key] else "off" for key in ("before", "after"))
        print(f"  update-restart-notice  {before} -> {after} ({notice['after_restore']} after restore)")
    print(f"Review the protected files under state/update-work/render against state/config.json. "
          f"Inspect paths with claudlobby config diff {held['awaiting_review']}.")
    if "promotion" in held:
        print("This installation also requires independent canary approval.")
    if gaps := review.get("gaps"):
        print("Can't be compared, so look at these before you say yes:")
    for gap in gaps or ():
        said = ["new or changed" if gap["state"] == "new" else "in use already, not changed",
                *(words.format(fleet=gap["fleet"]) for key, words in _GAP_SAYS.items() if gap.get(key)),
                f"Read it in {gap['file']}."]
        print(f"  {gap['fleet']}/{gap['bot']}  {gap['setting']}  {'. '.join(said)}")


def _closed_settings_result(args, closed, *, declined=False):
    """The original receipt survives restoration of the previous request."""
    if not declined and closed and closed.get("update_intent") == "settings" and _STARTUP_BLOCKED in closed["reason"]:
        return _command_result(args, "refused", 6, _closed_words(closed),
                               next_step="review", reason="claude_startup")
    return _command_result(args, "declined" if declined else "stale", 6,
                           "Proposal closed. Settings remain pending. Review again with claudlobby config apply.",
                           next_step="review")


def _settings_cli(installation, argv, *, deciding):
    parser = argparse.ArgumentParser(prog="claudlobby", allow_abbrev=False,
        description="Review local settings on the installed version. A pipe or --json leaves changes pending.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--json", action="store_true")
    for word in (("host", "update", "continue") if deciding else ("config", "apply")):
        parser.add_argument(word, choices=[word])
    if deciding:
        parser.add_argument("--expected-request", required=True, metavar="UUID")
        choice = parser.add_mutually_exclusive_group(required=True)
        choice.add_argument("--approve", metavar="REVIEW")
        choice.add_argument("--decline", metavar="REVIEW")
    args = parser.parse_args(argv)
    if Path(args.root) != installation.data_root or any(
            sum(a.partition("=")[0] == key for a in argv) > 1
            for key in ("--root", "--expected-request", "--approve", "--decline")):
        parser.error("use one local installation and one exact decision")
    args.revision = approve = None
    if deciding:
        effects, approve = args.approve or args.decline, args.approve is not None
        if not _canonical_request_id(args.expected_request) or not effects or not _SHA.fullmatch(effects):
            parser.error("a settings decision needs a request UUID and its review digest")
    else:
        args.expected_request = None
    try:
        if _generated_caller():
            raise UpdateError("settings require an operator")
        if not deciding:
            held, review = _settings_hold(installation, args)
            if review is None:
                return _command_result(args, "unchanged", 0, "Settings are unchanged. Nothing was stopped.")
            effects = held["review_effects"]
            if reason := review.get("hold"):
                return _command_result(args, reason, 6,
                    "The account binding or its policy differs from the published one. Nothing stopped. Verify the "
                    "original settings before reviewing again. To decline, run "
                    f"claudlobby host update continue --expected-request {args.expected_request} --decline {effects}",
                    next_step="decline", review=effects)
            if len(json.dumps(review)) > _PROGRESS_BYTES - 1024:
                return _command_result(args, "refused", 6, "Review exceeds the display limit. Use the original request "
                                        "to decline it and review fewer changes.", next_step="decline", review=effects)
            answer = None
            if not args.json:
                _show_settings(held, review)
                if sys.stdin and sys.stdin.isatty() and sys.stdout.isatty():
                    try:
                        answer = input("Reviewed the protected changes and ready to apply them? [y/N] ").strip().lower()
                    except EOFError:
                        pass
            if answer not in ("y", "yes", "n", "no", ""):
                decline = f"claudlobby host update continue --expected-request {args.expected_request}"
                return _command_result(args, "review_needed", 6,
                    f"Nothing stopped. {_ACCOUNT_YES}, or decline with {decline} --decline {effects}"
                    if _changed_accounts(review) else
                    f"Nothing stopped. After review, run {decline} --approve {effects} or use --decline instead.",
                    next_step="review", review=effects, render=held["awaiting_review"],
                    canary_required="promotion" in held, **review)
            approve = answer in ("y", "yes")
        confirmed = review_settings(installation, args.expected_request, effects, approve=approve, typed=not deciding)
        args.revision = confirmed["target"]
        result = apply_or_continue(installation, expected_request_id=args.expected_request)
        if not result.get("job"):
            raise UpdateError("inspect the original request")
        args.watch = True
        args.final_frame = {}
        code = _follow_progress(installation, args, stay=True, final_only=True)
        if code == 0:
            return _command_result(args, "applied", 0, "Settings applied. Software stayed at " + args.revision + ".")
        final = args.final_frame
        if code == 6 and "outstanding" in final:
            outcome = "health_issues" if final["state"] == "health_issues" else "incomplete"
            return _command_result(args, outcome, 6, "", next_step=final["next"],
                                    committed=True, outstanding=final["outstanding"])
        if code == 6 and final.get("next") == "continue":
            return _command_result(args, "incomplete", 6, "", next_step="continue")
        outcome = {7: "conflict", 130: "interrupted"}.get(code, "incomplete")
        return _command_result(args, outcome, code, "Check the original request before continuing.",
                                next_step="inspect")
    except SettingsDeclined:
        closed = _read_closed(installation.data_root / "state", args.expected_request)
        return _closed_settings_result(args, closed, declined=approve is False)
    except NotContinuable:
        return _command_result(args, "conflict", 7, "Request or decision conflict. Check the original request.",
                                next_step="inspect")
    except KeyboardInterrupt:
        return _command_result(args, "interrupted", 130, "Interrupted. Check the original request.",
                                next_step="inspect")
    except (UpdateError, OSError, ValueError) as error:
        if args.revision and args.expected_request:
            with suppress(*_READ_ERRORS):
                record = read_update(installation)
                closed = _read_closed(installation.data_root / "state", args.expected_request)
                current = record and record["request_id"] == args.expected_request
                if closed and closed.get("update_intent") == "settings" and current:
                    return _command_result(args, "incomplete", 6, _closing_view(closed)["message"],
                                            next_step="continue")
                if (closed and closed.get("update_intent") == "settings" or
                        current and record.get("declined_render") and record["phase"] == "done"):
                    return _closed_settings_result(args, closed)
                if approve and current and record.get("awaiting_review") and "promotion" in record:
                    return _command_result(args, "canary_required", 6,
                        "Verify the independent canary decision before continuing the original request.",
                        next_step="review_canary")
        folders = {"installation": str(installation.directory), "data_root": str(installation.data_root)}
        why = _redacted(_short_paths(folders, _said(error)))
        return _command_result(args, "refused", 6, why, next_step="inspect", why=why)


def _software_cli(installation, argv):
    parser = argparse.ArgumentParser(prog="claudlobby", allow_abbrev=False,
        description="Install the newest tested software here. Leave pending fleet edits on disk.")
    parser.add_argument("--root", required=True, help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("update", choices=["update"])
    args = parser.parse_args(argv)
    if argv[:2] != ["--root", str(installation.data_root)] or argv[2:] not in (
            ["update"], ["update", "--json"], ["--json", "update"]):
        parser.error("use update [--json] on this installation")
    args.intent = "software"
    args.revision = args.expected_request = None
    args.watch, args.final_frame = True, {}

    def result(outcome, code, message, next_step=None, **details):
        return _command_result(args, outcome, code, message, next_step=next_step, **details)

    try:
        if _generated_caller():
            return result("refused", 6, "Run update from an operator shell.", "inspect", reason="operator_required")
        record = read_update(installation)
        current = False
        if not _pending(record):
            def bind(request_id):
                args.expected_request = request_id

            try:
                started = _apply_or_continue(installation, update_intent="software", from_prepared_remote=True,
                                             bind_request=bind)
                current = started.get("dispatch") == "nothing_to_do"
                record = started["update"]
            except UpdateError:
                # Only the request this caller saved can survive a lost reply.
                if not args.expected_request:
                    raise
                found = read_update(installation)
                if not found or found["request_id"] != args.expected_request:
                    if _read_closed(installation.data_root / "state", args.expected_request):
                        raise
                    raise NotContinuable("request changed") from None
                if not _pending(found):
                    raise
                record = found
        if not current:
            args.expected_request = record["request_id"]
            if record.get("update_intent") != "software":
                if _notice_incomplete(record):
                    return result("incomplete", 6, "Finish the previous restart notice first.", "inspect",
                                  reason="notice_unverified")
                return result("conflict", 7, "Another operation needs attention.", "inspect", reason="another_request")
            if not record.get("job_dispatch") and record.get("awaiting_review"):
                return result("review_needed", 6, "Independent canary approval is required. Check host update status.",
                              "review", reason="canary_required", review=record["awaiting_review"])
            if not record.get("job_dispatch"):
                frame = _read_progress(installation, args.expected_request)
                if frame["next"] == "continue":
                    return result("incomplete", 6, "Resume preparation with " + _continue_command(record),
                                  "continue", reason="interrupted")
                return result("incomplete", 6, "Check the original preparation.", "inspect", reason="preparing")
            if not args.json:
                print(f"Following software update {args.expected_request} to {record['target'][:12]}. "
                      "Pending edits stay on disk.", flush=True)
            code = _follow_progress(installation, args, stay=True, final_only=True)
            frame = args.final_frame
            if code:
                if frame.get("state") == "request_changed" and frame.get("stopped"):
                    reason = "claude_startup" if _STARTUP_BLOCKED in frame["stopped"] else "closed"
                    return result("refused", 6, frame["stopped"], "retry_after_resolution", reason=reason)
                if code == 6 and "committed_revision" in frame:
                    args.revision = frame["committed_revision"]
                    outcome = "health_issues" if frame["state"] == "health_issues" else "incomplete"
                    return result(outcome, 6, "", frame["next"], committed=True, outstanding=frame["outstanding"])
                outcome = {130: "interrupted", 7: "conflict"}.get(code, "incomplete")
                return result(outcome, code, "Check the original request.", frame.get("next", "inspect"),
                              reason=frame.get("state", outcome), outstanding=frame.get("outstanding"))
        with UpdateStore(installation) as store:
            done = store.load()
            _require_expected_request(done, record["request_id"])
            if not current and not healthy_done(done):
                raise UpdateError("cannot verify completion")
            authorized = _authorize_operator(store)
            args.revision = _installed_software(store, done, authorized)
            count = authorized.get("pending_files")
        message = ("Already up to date at " if current else "Updated to ") + args.revision[:12] + "."
        details = dict(settings="preserved", pending_files=count)
        if count is None:
            message += " Pending edits left untouched. File count unknown."
        elif count:
            message += f" Pending edits in {count} declaration file{'s' if count != 1 else ''} left untouched."
        if not current:
            rows = {key: row for key, row in done["consumers"].items() if row["intent"]["bot_binding"]}
            resumed = sum(row["intent"]["disposition"] == "running" and not row.get("stop_asked")
                          and bool(row.get("times", {}).get("ready")) and _unit_done(row, "restore") for row in rows.values())
            # Native inactivity alone cannot establish that the operator stopped a bot.
            stopped = sum(_unit_done(row, "restore") and _preserved_stop(done, key) for key, row in rows.items())
            unknown = len(rows) - resumed - stopped
            details["sessions"] = dict(resumed=resumed, stopped=stopped, unknown=unknown)
            message += f" {resumed} sessions back, {stopped} left stopped, {unknown} unverified."
            schedules = details["schedules"] = frame["schedules"]
            message += f" {schedules['restored']} schedules restored."
            if jobs := schedules.get("jobs"):
                message += " Verified after restore on " + ", ".join(
                    f'{row["verified"]}/{row["expected"]} fleets for {name}' for name, row in sorted(jobs.items())) + "."
            elif schedules["restored"]:
                message += " Job results unverified. Check claudlobby host update status --progress."
            message = " ".join(filter(None, (message, _settings_files(done))))
        return result("current" if current else "updated", 0, message, **details)
    except KeyboardInterrupt:
        return result("interrupted", 130, "Interrupted. Check the original request.", "inspect", reason="interrupted")
    except NotContinuable:
        return result("conflict", 7, "The selected request changed.", "inspect", reason="request_changed")
    except _READ_ERRORS as error:
        reason = "verification_failed"
        message = "Cannot verify the installation or release. Check host update status."
        if "previous update outcome" in str(error):
            args.expected_request = (record or {}).get("request_id")
            return result("incomplete", 6, "Check the previous worker outcome.",
                          "inspect", reason="outcome_unverified")
        closed = args.expected_request and _read_closed(installation.data_root / "state", args.expected_request)
        if closed and _STARTUP_BLOCKED in closed["reason"]:
            return result("refused", 6, _closed_words(closed), "retry_after_resolution", reason="claude_startup")
        if closed and (closed.get("needs_yes") or LISTS_UNTOLD in closed["reason"]):
            return result("refused", 6, _closed_words(closed), "retry_after_resolution",
                          reason="needs_yes" if closed.get("needs_yes") else "settings_unknown")
        if closed and any(words in closed["reason"] for words in (ACCOUNT_CHANGED, FILES_CHANGED)):
            return result("refused", 6, _closed_words(closed), "retry_after_resolution", reason="local_files_changed")
        if "tested version" in str(error):
            reason, message = "tested_version_unavailable", "Check the tested version and the prepared source."
        elif "custom source" in str(error):
            reason, message = "custom_source", "Use host update apply with a reviewed full commit for this source."
        elif "restart notice" in str(error):
            reason, message = "notice_unverified", "Check restart notice enrollment and the last update."
        elif "published settings" in str(error):
            reason, message = "settings_unknown", (
                "Some settings would change with this version, or can't be compared with it. To take it as it is, run "
                "claudlobby host update apply. Edits that are not published yet go in before it, with claudlobby config "
                "apply.")
        return result("refused", 6, message, "inspect", reason=reason)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    directory = Path(__file__).absolute().parent.parent
    namespace = runpy.run_path(str(directory / "bin/claudlobby"), run_name="_stable_installation")
    installation = namespace["read_installation"](directory)
    if argv == ["_run"]:
        # The job inherits its service manager's umask: 002 for an Ubuntu account in a
        # group of its own. Its Git cutover and environment rebuild then left every file
        # they wrote group-writable, and the owner guide refuses that source. Write as
        # the installer does. The job's definition stays fixed: an installed one must
        # match it exactly.
        os.umask(0o077)
        _run_native_update(installation)
        return 0
    if argv == ["_restart-notice"]:  # the second fixed job, which the service manager runs when the computer starts
        os.umask(0o077)
        tell_restart(installation)
        return 0
    route = namespace["_update_route"](argv)
    if route == "software":
        return _software_cli(installation, argv)
    if route == "settings" or (route == "host" and any(
            arg.partition("=")[0] in ("--approve", "--decline") for arg in argv)):
        return _settings_cli(installation, argv, deciding=route == "host")
    if route == "mission":
        return _mission_status_cli(installation, argv)
    if any(argv[i:i + 3] == ["host", "update", "plan"] for i in range(len(argv))):
        return _plan_cli(installation, argv)
    parser = argparse.ArgumentParser(description="Current Git installation update")
    parser.add_argument("--root", required=True)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--fleet")
    parser.add_argument("--seed", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("host", choices=["host"])
    parser.add_argument("update", choices=["update"])
    parser.add_argument("action", nargs="?", choices=["status", "recovery", "apply", "continue"], default="status")
    parser.add_argument("target", nargs="?")
    parser.add_argument("--convert-sealed", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--expected-request", metavar="UUID",
                        help="pin progress or continuation to this update request")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--progress", action="store_true", help="with status, check the current worker once")
    modes.add_argument("--watch", action="store_true", help="with status, follow the original update")
    parser.add_argument("--full", action="store_true",
                        help="with status or recovery, print the whole record, each unit's progress included")
    parser.add_argument("--browser-status", action="store_true", help=argparse.SUPPRESS)
    modes.add_argument("--browser-status-v2", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if Path(args.root) != installation.data_root:
        raise UpdateError("updater data root differs from the recorded installation")
    if (args.convert_sealed or args.prepare_only) and (args.action != "apply" or not (args.convert_sealed and args.prepare_only)):
        raise UpdateError("conversion preview requires apply --convert-sealed --prepare-only")
    if args.progress or args.watch or args.browser_status_v2:
        if (args.action != "status" or args.full or args.browser_status or args.target is not None
                or args.fleet is not None or args.seed):
            parser.error("progress and watch require host update status on this installation alone")
        if args.expected_request is not None and not _canonical_request_id(args.expected_request):
            parser.error("expected request must be one canonical UUID")
        if _generated_caller():
            raise UpdateError("host update progress requires an operator outside generated bot context")
        if args.browser_status_v2:
            try:
                with _progress_deadline():
                    line = _browser_line(_read_progress(installation, args.expected_request, browser=True))
            except NotContinuable:
                return 7
            except (*_READ_ERRORS, _ObservationExpired):
                raise UpdateError("browser progress unavailable; inspect host update status --full") from None
            print(line)
            return 0  # The read succeeded. Recovery advice belongs to the verdict.
        return _follow_progress(installation, args)
    if args.expected_request is not None and args.action != "continue":
        raise UpdateError("an expected request is accepted only by continue")
    if args.browser_status and (args.action != "status" or args.full):
        raise UpdateError("--browser-status applies only to status without --full")
    if args.full and args.action not in {"status", "recovery"}:
        raise UpdateError("--full applies only to read-only update inspection")
    if args.action in {"status", "recovery"}:
        if args.target is not None:
            raise UpdateError("read-only update inspection takes no target")
        if args.browser_status:
            print(browser_status(read_update(installation)))
            return 0
        if not args.full:
            # Unsorted, so `phase` and `target` lead what a reader sees first (#2783).
            print(json.dumps(_status(installation, args.action)))
            return 0
        result = {"update": read_update(installation), "read_only": True}
    else:
        if args.fleet or args.seed:
            raise UpdateError("host update cannot select a fleet")
        if args.action == "apply" and args.target is not None and not _COMMIT.fullmatch(args.target):
            raise UpdateError("apply accepts only an optional full Git commit")
        if args.action == "continue" and args.target is not None:
            raise UpdateError("continue uses the existing frozen target")
        # Ask the output itself: the website's setup script reads the record from a pipe, and gives no --json. There is
        # none when the command was started with its standard output closed.
        stays = sys.stdout is not None and sys.stdout.isatty() and not args.json and not args.prepare_only
        held = {"plain": True} if stays else {}
        if args.expected_request is not None:
            # Before any dispatch; apply_or_continue holds the same id under its lock.
            original = read_update(installation)
            _require_continuable(original, args.expected_request, installation.data_root / "state")
            held["expected_request_id"] = args.expected_request
        try:
            result = apply_or_continue(installation, target=args.target,
                                       from_prepared_remote=args.action == "apply",
                                       convert_sealed=args.convert_sealed, prepare_only=args.prepare_only, **held)
        except SettingsDeclined:
            if not args.expected_request or original.get("update_intent") != "settings":
                raise
            args.json, args.revision = not stays, original["target"]
            return _command_result(args, "declined", 6, "Proposal closed. Settings remain pending.", next_step="review")
        if stays:
            return _stay(installation, args, result)
        if args.expected_request and result.get("dispatch") == "closed":
            # Closure restores the predecessor. Only the receipt describes the requested operation.
            closed = _read_closed(installation.data_root / "state", args.expected_request)
            if closed and closed.get("update_intent") == "settings":
                args.json, args.revision = True, closed["target"]
                return _closed_settings_result(args, closed)
        if "update" in result:
            record = result["update"]
            if (args.expected_request and record and record["request_id"] == args.expected_request
                    and record.get("settings_review")):
                # A pinned recovery of the new operation must not expose the candidate declarations.
                result = {"request_id": record["request_id"], "phase": record["phase"],
                          "revision": record["target"], "intent": "settings", "result_version": 1,
                          "dispatch": (result.get("job") or {}).get("dispatch", result.get("dispatch"))}
            else:
                result = {**result, "update": _legacy_record(record)}
    print(json.dumps(result, sort_keys=True))
    return 0


_ERROR_LIMIT = 1000


def error_line(exc: BaseException) -> str:
    """A refusal's first line, cut to 1,000 characters, as the updater's entry prints it (#2945).

    An inventory refusal can end with a native tool's whole stderr, which this
    entry used to print whole. It names the exception's class when it has no message.
    """
    text = next(iter(str(exc).strip().splitlines()), "")
    if len(text) > _ERROR_LIMIT:
        text = text[:_ERROR_LIMIT - 3] + "..."
    return text or type(exc).__name__


def _entry(argv=None) -> int:
    """The updater's entry: main, and a refusal printed as its first line: exit 7 when
    `continue --expected-request` finds nothing to continue, exit 10 when `apply` counted edits
    that are not in use yet, exit 130 for Ctrl-C, exit 6 for any other (#2945)."""
    try:
        return main(argv)
    except NotContinuable as exc:
        print(f"claudlobby update: {error_line(exc)}", file=sys.stderr)
        return NOT_CONTINUABLE_EXIT
    except EditsPending as exc:
        print(f"claudlobby update: {error_line(exc)}", file=sys.stderr)
        return EDITS_PENDING_EXIT
    except (UpdateError, OSError, ValueError) as exc:
        print(f"claudlobby update: {error_line(exc)}", file=sys.stderr)
        return 6
    except KeyboardInterrupt:
        print("claudlobby update: interrupted. To see where it is: claudlobby host update status --progress", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(_entry())
