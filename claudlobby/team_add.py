"""Plan and start one more team on a computer, from the team file a person chose.

``plan_team`` only reads: it refuses what the start would refuse, and answers with what the person is
asked to approve and a ``review`` that binds it. ``start_team`` plans again, compares the review and hands
the same bytes to ``git_update.start_addition``, which owns the record, the file and the updater's job, and
does all of it under the computer's update lock (``state/update.lock``): of two starts at once, one is refused
before it writes anything.

Refusals carry one fixed ``code`` (``TeamAddRefused``): ``team_file``, ``name_taken``, ``prefix_taken``,
``folder_taken``, ``unpublished_changes``, ``recording_off``, ``busy``, ``bot_waiting``, ``bot_signed_out``
and ``plan_changed``: nothing was changed. ``start_unconfirmed`` is the one that is not a refusal: the team
is saved, and ``host update continue`` goes on with it.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import time

import yaml

from .active_config import read_current_config
from .claude_signin import signed_out
from .config import host_override_path, load_fleet_snapshot
from .config_plan import FINDER, PlanError
from .git_update import (AdditionLapsed, UpdateError, UpdateStore, _digest, changed_words, closing_update, read_update,
                         start_addition, unfinalized_addition)
from .paths import Paths, waiting_team_file
from .published_state import ChangesNotLive, _read, require_live
from .stop_record import read_stop
from .stop_request import StopRequest, on_record

#: A team's name is also its folder, its units' names and the updater's record.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
#: What a new team's folder may already hold, and as what. The team uses it from its first start.
OWN = {".env": stat.S_ISREG, "library": stat.S_ISDIR, "projects.yaml": stat.S_ISREG}
#: Plain files that may be there too, and that set nothing: the copy `bot create` leaves, the lock that
#: ``dotenv.edit`` leaves, and the Finder's, which comes and changes when somebody looks into the folder.
PASSED_OVER = ("fleet.yaml.bak", ".env.lock", FINDER)
#: As lib-common.sh's _HELD_FRESH_S: an older limit marker means the limit is no longer on the screen.
LIMIT_FRESH_S = 300


class TeamAddRefused(ValueError):
    """A refusal the caller can name: ``code`` is one fixed word, ``names`` the teams or bots it is
    about, ``files`` the ones that aren't live yet."""

    def __init__(self, code, message, names=(), files=()):
        super().__init__(message)
        self.code, self.names, self.files = code, tuple(names), tuple(files)


def _parsed(path, content, projects=None):
    """The team as its own bytes declare it. A parser's message can quote the file, so none is repeated."""
    try:
        team, _ = load_fleet_snapshot(path, content, projects)
    except (ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError) as exc:
        raise TeamAddRefused("team_file", "The team file is not a valid team." if projects is None else
                             "The team file and its projects.yaml are not a valid team.") from exc
    if not NAME.fullmatch(team.name) or not team.bots or team.manager not in team.bots:
        raise TeamAddRefused("team_file", "The team file needs a plain name, its bots and a lead who is one of them.")
    return team


def _declared_name(content):
    try:
        name = yaml.safe_load(content)["fleet"]["name"]
    except (yaml.YAMLError, UnicodeError, KeyError, TypeError) as exc:
        raise TeamAddRefused("team_file", "The team file does not name a team.") from exc
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise TeamAddRefused("team_file", "A team's name is letters, digits, hyphens and underscores.")
    return name


def _bot_units(snapshot):
    """{team/bot: its folder} for every bot the updater stops and starts."""
    return {f"{unit['fleet']}/{unit['bot']}": Path(unit["working_directory"])
            for unit in snapshot["units"] if unit["scope"] == "bot" and unit["enroll"]}


def waiting_bots(snapshot, *, now=None):
    """The bots at a usage limit now. Such a bot may not go quiet, and the updater would wait for it with
    other bots already stopped."""
    now = time.time() if now is None else now
    held = []
    for name, folder in _bot_units(snapshot).items():
        try:
            if now - (folder / "data/.limit").stat().st_mtime <= LIMIT_FRESH_S:
                held.append(name)
        except FileNotFoundError:
            continue
    return sorted(held)


def signed_out_bots(snapshot):
    """The bots Claude refuses the sign-in of, as far as their last turn shows. A restart brings such a bot
    back as unable to work as before, and the new ones beside it often use the same sign-in. A bot
    somebody stopped keeps its last record for as long as it is down, so it doesn't count."""
    return sorted(name for name, folder in _bot_units(snapshot).items()
                  if signed_out(folder) is not None and read_stop(folder) is None)


def _restarts(snapshot):
    """What the updater does to each bot here. ``restart``: the bots it stops and starts. ``stopping``: the bots
    asked to stop after their step, a lead that waits for its team included; it leaves each of them down
    (update_operation._asked_to_stop). ``stopped``: the bots somebody stopped, which stay so."""
    root, kinds = Path(snapshot["data_root"]), {"restart": [], "stopping": [], "stopped": []}
    for name, folder in sorted(_bot_units(snapshot).items()):
        kinds["stopped" if read_stop(folder) is not None
              else "stopping" if isinstance(on_record(root, folder), StopRequest) else "restart"].append(name)
    return kinds


def _contents(path):
    """A file, or a folder with all that is in it, by its bytes and modes. Nothing in it may be a link, which could
    lead to what nobody read."""
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode):
        return [stat.S_IMODE(mode), {item.name: _contents(item) for item in sorted(path.iterdir())
                                     if item.name != FINDER or not stat.S_ISREG(item.lstat().st_mode)}]
    if not stat.S_ISREG(mode):
        raise TeamAddRefused("folder_taken", f"{path} is a link or another special file. Put the file itself there.")
    return [stat.S_IMODE(mode), _digest(path.read_bytes())]


def _own(folder, beside=()):
    """What ``folder`` holds for the team to use: {its name: what the review binds of it}. That is the contents, but
    for the ``.env`` its file number, size and time of change, so that no digest of a key is ever made. Any other
    name (but one in ``beside``) is refused: an earlier team's ``runtime`` would hand over its bots' memory,
    handoffs and stops."""
    if not os.path.lexists(folder):
        return {}
    if folder.is_symlink() or not folder.is_dir():
        raise TeamAddRefused("folder_taken", f"{folder} already exists, and is not a plain folder.")
    taken = sorted({item.name for item in folder.iterdir()} - {*OWN, *PASSED_OVER, *beside})
    if "fleet.yaml" in taken:
        raise TeamAddRefused("folder_taken", f"{folder / 'fleet.yaml'} already exists. Move that file out of "
                             f"{folder.parent}, then plan the team from there.")
    if taken:
        raise TeamAddRefused("folder_taken", f"{folder} already has {', '.join(taken[:5])}"
                             + (f" and {len(taken) - 5} more" if len(taken) > 5 else "")
                             + ". Move that away, or choose another name.")
    found = {}
    for name in (*OWN, *PASSED_OVER):
        path = folder / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not OWN.get(name, stat.S_ISREG)(info.st_mode):
            raise TeamAddRefused("folder_taken", f"{path} is not a plain {'folder' if name == 'library' else 'file'}.")
        if name == ".env":
            path.open("rb").close()  # one that can't be read is named here
            found[name] = [info.st_ino, info.st_size, info.st_ctime_ns]
        elif name in OWN:
            found[name] = _contents(path)
    return found


def _destination(root, name, committed):
    """The new team's file, in a place nothing uses. Its folder may be there already (``_own``)."""
    folder = root / "local" / name
    for other, item in committed.items():
        theirs = Path(item["manifest"]).parent
        # On a disk that takes Web-App for web-app, another spelling is that team's own folder.
        if other == name or folder.is_dir() and theirs.is_dir() and folder.samefile(theirs):
            raise TeamAddRefused("name_taken", f"This computer already has a team named {other}.")
    if (root / "local").is_symlink():
        raise TeamAddRefused("folder_taken", f"{root / 'local'} is a link; a team can't be added through it.")
    return folder / "fleet.yaml"


def _not_live(exc):
    return TeamAddRefused("unpublished_changes", str(exc), exc.names, exc.targets)


def _at_rest(package):
    """The committed configuration of a computer that no update holds."""
    try:
        record = read_update(package.installation)
    except UpdateError as exc:
        raise TeamAddRefused("busy", "This computer's update can't be read.") from exc
    if unfinalized_addition(record) or closing_update(UpdateStore(package.installation), record):
        raise TeamAddRefused("busy", "An earlier start stopped part way. "
                             "Run host update continue to clear it, then plan again.")
    if words := changed_words(record):
        raise TeamAddRefused("busy", words)
    if record is not None and (record["phase"] != "done" or record.get("health_errors")):
        raise TeamAddRefused("busy", "This computer is busy with another update. Finish that one first.")
    try:
        return read_current_config(package.installation.data_root, installation=package.installation,
                                   revision=package.source_revision)
    except PlanError as exc:
        raise TeamAddRefused("busy", "What runs here doesn't match the installed version. If an update just "
                             "finished, try again. Otherwise run host update status.") from exc


def _ready(package, current, *, live):
    """Nothing here waits: no bot for its usage limit or a sign-in, and with ``live`` no edit for its own update.
    Returns the digest of the host settings file, None for absent."""
    if line := waiting_team_file(package.installation.data_root,
                                 [item["manifest"] for item in current["fleets"].values()]):
        raise TeamAddRefused("team_file_waiting", line)
    held = waiting_bots(current)
    if held:
        raise TeamAddRefused("bot_waiting", "At a Claude usage limit: " + ", ".join(held)
                             + ". Wait until the limit resets, then try again.", held)
    refused = signed_out_bots(current)
    if refused:
        raise TeamAddRefused("bot_signed_out", "Signed out of Claude: " + ", ".join(refused)
                             + ". Sign in again and restart " + ("it" if len(refused) == 1 else "them")
                             + ", then try again.", refused)
    if live:
        try:
            require_live(package, current)
        except ChangesNotLive as exc:
            raise _not_live(exc) from exc
    settings = _read(host_override_path())
    return None if settings is None else _digest(settings)


def _recording_on(paths, team, what):
    """The updater records an added ``what`` (team or bot) before it starts. A setting that stops that is
    named here, before anything begins."""
    from .plane.registry_emit import activation_scan_refusal
    refusal = activation_scan_refusal(paths, team, adding=what)
    if refusal is not None:
        raise TeamAddRefused("recording_off", f"{refusal}.")


def _own_prefix(current, team):
    for other, item in current["fleets"].items():
        if _parsed(Path(item["manifest"]), item["fleet"].encode()).service_prefix == team.service_prefix:
            raise TeamAddRefused("prefix_taken", f"The team {other} already uses this team's service prefix.", [other])


def ready_beside(package, current, path, content, *, live=True):
    """What would stop the start of the team in ``content``, beside those this computer has (``current``), looked at
    while they all still run: ``prefix_taken``, ``recording_off`` and all that ``_ready`` refuses. Reads only."""
    team = _parsed(path, content)
    _own_prefix(current, team)
    _recording_on(Paths(package.installation.data_root, package=package, fleet_dir=path.parent), team, "team")
    _ready(package, current, live=live)


def _review(package, content, *, live=True):
    """The plan and what its ``review`` binds. A start leaves ``live`` to ``start_addition``, which
    checks it under the update lock."""
    from . import claudron_compat
    from .validator import validate

    root = package.installation.data_root
    current = _at_rest(package)
    name = _declared_name(content)
    try:
        path = _destination(root, name, current["fleets"])
        own = _own(path.parent)
        projects = (path.parent / "projects.yaml").read_bytes() if "projects.yaml" in own else None
    except TeamAddRefused as exc:
        raise TeamAddRefused(exc.code, str(exc), [name]) from exc
    except OSError as exc:
        raise TeamAddRefused("folder_taken", f"{exc.filename} can't be read.", [name]) from exc
    team = _parsed(path, content, projects)
    _own_prefix(current, team)
    paths = Paths(root, package=package, fleet_dir=path.parent)
    try:
        report = validate(team, paths, migration_reader=claudron_compat.vault_migration_reader())
    except (ValueError, OSError) as exc:
        raise TeamAddRefused("team_file", "The team file could not be checked.") from exc
    if report.has_errors:
        raise TeamAddRefused("team_file", "The team file is not valid: " + "; ".join(map(str, report.errors)))
    _recording_on(paths, team, "team")
    settings = _ready(package, current, live=live)
    plan = {"team": name, "lead": team.manager, "mission": team.mission, "path": str(path), "uses": list(own),
            "bots": [{"name": bot, "expertise": list(item.expertise), "voice": item.voice, "model": item.model}
                     for bot, item in sorted(team.bots.items())],
            **_restarts(current)}
    # Who restarts is bound: once a bot is asked to stop after the plan, or started again, it isn't what was read.
    # A stop that was already asked for and comes through in between changes nothing in that.
    bound = {"file": _digest(content), "path": str(path), "uses": own, "config": current["fingerprint"],
             "revision": package.source_revision, "settings": settings, "restart": plan["restart"]}
    return {**plan, "review": _digest(json.dumps(bound, sort_keys=True).encode())}, bound


def _plan_changed():
    return TeamAddRefused("plan_changed", "This computer or one of the team's files changed since the plan. Plan it again.")


def _saved(package, scope):
    """Whether this very addition stands, past the point where a refusal clears it."""
    try:
        record = read_update(package.installation)
    except (UpdateError, OSError):
        return False
    return (record is not None and not unfinalized_addition(record)
            and record.get("addition_scope") == scope)


def plan_team(package, content):
    """What adding this team file does, with reads only: the team, its bots, every bot that restarts, and
    the ``review`` a start must give back."""
    return _review(package, content)[0]


def start_team(package, content, review):
    """Start the planned team: the same file, on the same computer state, or nothing (``plan_changed``)."""
    plan, bound = _review(package, content, live=False)
    if plan["review"] != review:
        raise _plan_changed()

    def changed():
        try:
            return _own(Path(bound["path"]).parent, beside=("fleet.yaml",)) != bound["uses"]
        except (TeamAddRefused, OSError):
            return True

    def still_what_was_read():
        # The render has read the folder by now, some time after the review did.
        if changed():
            raise AdditionLapsed("the team's folder changed since the plan; nothing was started")
    try:
        dispatched = start_addition(package.installation, files={bound["path"]: content},
                                    previous_config=bound["config"], settings=bound["settings"],
                                    package=package, checked=still_what_was_read)
    except ChangesNotLive as exc:
        raise _not_live(exc) from exc
    except AdditionLapsed as exc:
        raise _plan_changed() from exc
    except Exception as exc:
        if _saved(package, {"manifests": {bound["path"]: bound["file"]}}):
            raise TeamAddRefused("start_unconfirmed", "The team is saved, but its start could not be confirmed. "
                                 "Run host update continue to go on.", [plan["team"]]) from exc
        if changed():  # and the render refused what it met
            raise _plan_changed() from exc
        raise
    return {**plan, "request_id": dispatched["update"]["request_id"], "job": dispatched["job"]}
