"""Plan and start one more team on a computer, from the team file a person chose.

``plan_team`` only reads: it refuses what the start would refuse, and answers with what the person is
asked to approve and a ``review`` that binds it. ``start_team`` plans again, compares the review and hands
the same bytes to ``git_update.start_addition``, which owns the record, the file and the updater's job.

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
import time

import yaml

from .active_config import read_current_config
from .claude_signin import signed_out
from .config import host_override_path, load_fleet_snapshot
from .config_plan import PlanError
from .git_update import (AdditionLapsed, UpdateError, UpdateStore, _digest, changed_words, closing_update, read_update,
                         start_addition, unfinalized_addition)
from .paths import Paths
from .published_state import ChangesNotLive, _read, require_live
from .stop_record import read_stop
from .stop_request import StopRequest, on_record

#: A team's name is also its folder, its units' names and the updater's record.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
#: As lib-common.sh's _HELD_FRESH_S: an older limit marker means the limit is no longer on the screen.
LIMIT_FRESH_S = 300


class TeamAddRefused(ValueError):
    """A refusal the caller can name: ``code`` is one fixed word, ``names`` the teams or bots it is
    about, ``files`` the ones that aren't live yet."""

    def __init__(self, code, message, names=(), files=()):
        super().__init__(message)
        self.code, self.names, self.files = code, tuple(names), tuple(files)


def _parsed(path, content):
    """The team as its own bytes declare it. A parser's message can quote the file, so none is repeated."""
    try:
        team, _ = load_fleet_snapshot(path, content, None)
    except (ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError) as exc:
        raise TeamAddRefused("team_file", "The team file is not a valid team.") from exc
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


def _destination(root, name, committed):
    """The new team's file, in a place nothing uses."""
    folder = root / "local" / name
    if name in committed:
        raise TeamAddRefused("name_taken", f"This computer already has a team named {name}.", [name])
    if (root / "local").is_symlink():
        raise TeamAddRefused("folder_taken", f"{root / 'local'} is a link; a team can't be added through it.", [name])
    if os.path.lexists(folder):
        raise TeamAddRefused("folder_taken", f"{folder} already exists.", [name])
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


def _review(package, content, *, live=True):
    """The plan and what its ``review`` binds. A start leaves ``live`` to ``start_addition``, which
    checks it under the update lock."""
    from . import claudron_compat
    from .validator import validate

    root = package.installation.data_root
    current = _at_rest(package)
    name = _declared_name(content)
    path = _destination(root, name, current["fleets"])
    team = _parsed(path, content)
    for other, item in current["fleets"].items():
        if _parsed(Path(item["manifest"]), item["fleet"].encode()).service_prefix == team.service_prefix:
            raise TeamAddRefused("prefix_taken", f"The team {other} already uses this team's service prefix.", [other])
    paths = Paths(root, package=package, fleet_dir=path.parent)
    try:
        report = validate(team, paths, migration_reader=claudron_compat.vault_migration_reader())
    except (ValueError, OSError) as exc:
        raise TeamAddRefused("team_file", "The team file could not be checked.") from exc
    if report.has_errors:
        raise TeamAddRefused("team_file", "The team file is not valid: " + "; ".join(map(str, report.errors)))
    _recording_on(paths, team, "team")
    settings = _ready(package, current, live=live)
    plan = {"team": name, "lead": team.manager, "mission": team.mission, "path": str(path),
            "bots": [{"name": bot, "expertise": list(item.expertise), "voice": item.voice, "model": item.model}
                     for bot, item in sorted(team.bots.items())],
            **_restarts(current)}
    # Who restarts is bound: once a bot is asked to stop after the plan, or started again, it isn't what was read.
    # A stop that was already asked for and comes through in between changes nothing in that.
    bound = {"file": _digest(content), "path": str(path), "config": current["fingerprint"],
             "revision": package.source_revision, "settings": settings, "restart": plan["restart"]}
    return {**plan, "review": _digest(json.dumps(bound, sort_keys=True).encode())}, bound


def _plan_changed():
    return TeamAddRefused("plan_changed", "This computer or the team file changed since the plan. Plan it again.")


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
    try:
        dispatched = start_addition(package.installation, files={bound["path"]: content},
                                    previous_config=bound["config"], settings=bound["settings"],
                                    package=package)
    except ChangesNotLive as exc:
        raise _not_live(exc) from exc
    except AdditionLapsed as exc:
        raise _plan_changed() from exc
    except Exception as exc:
        if _saved(package, {"manifests": {bound["path"]: bound["file"]}}):
            raise TeamAddRefused("start_unconfirmed", "The team is saved, but its start could not be confirmed. "
                                 "Run host update continue to go on.", [plan["team"]]) from exc
        raise
    return {**plan, "request_id": dispatched["update"]["request_id"], "job": dispatched["job"]}
