"""The keys of this computer's teams, those that don't work first, and the installation's own failed jobs.

Two reads for the front end, ``keys`` and ``jobs``. Both look at what is there when they are asked. ``key_problems``
has what the last key check recorded, and ``failed_units`` has what the service manager says now. Nothing here asks a
provider, opens a file with a key in it, looks at a running bot, or records anything.

Their data has names, kinds and times. It never has a value or a part of one, the text of a check, a line of a log or
a path. ``help`` says what puts the row right: a code, the command where there is one, and what a pass for the key window
(``owner_key_window``) is asked for. A record that isn't in the expected shape is named as unread and nothing of it is
passed on.
"""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import time

from ..config import TELEGRAM_PLUGIN_TOKEN_VAR, _load_system_defaults
from ..env_tiers import IN_FLEET_YAML
from ..key_checks import ALERT_CHAT, FAILING, SIGN_IN, TOOL_FILE, KeyResult
from ..key_problems import _LAST_RUN_SQL, _WORST, Group, _answers, _fleet_uid, _parse, group_results, open_problems
from ..known_values import SHELL_IDENT_RE
from .identity import aliases_of_kind

#: Rows ``keys`` answers in each of its two lists; ``more`` and ``more_others`` say there are more.
KEYS_LIMIT = 100
#: What the newest answer about a key without an open problem says, by its ``Group.state``. The first of them is the
#: row's when teams that read the same key got different ones, as ``group_results`` has it for one team's bots.
_SAYS = {"failing": "fails", "unverified": "no_answer", "works": "works", "unchecked": "not_tested"}
#: The job of a team that checks its keys.
KEY_CHECK = "creds-check"
#: The levels every team of the installation reads.
_SHARED = ("host", "root")
#: Those whose problem is one bot's alone, and ends in its name (``KeyResult.problem``).
_ONE_BOTS = ("bot", *IN_FLEET_YAML)
_LEVELS = (*_SHARED, "fleet", *_ONE_BOTS, "channel", "computer", "")
_NAME = re.compile(r"[A-Za-z0-9_-]+")
_SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/-]*")
#: How long ``jobs`` waits for the service manager, inside a read's 15 seconds.
_JOBS_SECONDS = 10
SHOW_FAILED = "claudlobby host supervision failed"


def _teams(root, package) -> dict[str, bool] | None:
    """The teams of the applied configuration, each with whether its key check runs by itself. None: can't be told."""
    from ..active_config import read_current_config
    from ..activation_state import ActivationError

    if getattr(package, "installation", None) is None:
        return None
    try:
        applied = read_current_config(root, installation=package.installation)
        on = {unit["fleet"] for unit in applied["units"] if unit["scope"] == "fleet" and unit["enroll"]
              and Path(unit["source"]).stem.endswith("." + KEY_CHECK)}
        return {fleet: fleet in on for fleet in applied["fleets"]}
    except (ActivationError, OSError, ValueError, KeyError, TypeError):
        return None


def own_teams(root, package, fleet: str | None = None) -> dict[str, bool] | None:
    """The same, for a read that is asked about ``fleet``: it refuses one that is no team of this installation, where that
    can be told. ``keys`` and ``connectors`` both ask here, so a session reads of its own computer's teams only."""
    teams = _teams(root, package)
    if teams is not None and fleet is not None and fleet not in teams:
        from .view import UnknownFleet
        raise UnknownFleet(f"no fleet '{fleet}' on this computer now; it has: " + ", ".join(sorted(teams)))
    return teams


def _last_answers(conn, fleet: str) -> tuple[str | None, list[tuple[Group, str]]]:
    """When the newest whole key check of ``fleet`` was recorded, and what is known of each key since, with the time of
    that answer: ``last_run`` on the connection of this read. Raises for answers that can't be read."""
    uid = _fleet_uid(conn, fleet)
    rows = conn.execute(_LAST_RUN_SQL, (uid, uid)).fetchall() if uid else []
    answers = _answers(fleet, rows)
    if rows and not answers:
        raise ValueError("none of the newest key answers can be read")
    whole, times = rows[0][3] if rows else None, {}
    for at, answer in answers.values():
        times.setdefault((answer.problem, answer.result, answer.at_fault), []).append(_parse(at))
    return whole and _parse(whole).isoformat(), [
        (group, max(times[group.problem, group.result, group.at_fault]).isoformat())
        for group in group_results([answer for _at, answer in answers.values()])]


def _id(key: str, level: str, at_fault: str | None, bot: str | None, fleet: str) -> str:
    """What names a row: the key and where it is set (``KeyResult.problem``), and the team unless it is one problem for all
    of them. ``bot`` is the one whose own that place is. The ``connectors`` read names a key by this too, so a row there
    and a row here with one ``id`` are the same key."""
    problem = KeyResult(bot, key, "", level, "", "").problem
    # Another value at fault may be a team's own, so only the key itself is one problem for all of them.
    return problem if (level in _SHARED or key == SIGN_IN) and not at_fault else f"{problem}/{fleet}"


def _help(key: str, level: str, at_fault: str | None, bot: str | None, fleet: str) -> dict:
    """What puts it right: the step that ``key_problems._fix`` writes out, as a code, its command and, where the key window
    takes the value too, the row that it opens for."""
    fix = at_fault or key
    if key == SIGN_IN:
        return {"code": "sign_in_github", "command": "gh auth login", "window": None}
    if key == ALERT_CHAT:
        return {"code": "alert_chat", "command": None, "window": None}
    if level in _SHARED:
        return {"code": "change_shared_file", "command": None, "window": None}
    if level in IN_FLEET_YAML or level == "fleet" and fix == TELEGRAM_PLUGIN_TOKEN_VAR:
        return {"code": "change_team_file", "command": None, "window": None}
    if fix == TELEGRAM_PLUGIN_TOKEN_VAR or level == "bot" and at_fault:
        return {"code": "change_bot_file", "command": None, "window": None}
    its_bot = bot if level == "bot" else None
    return {"code": "set_key", "command": f"claudlobby --fleet {fleet} connector keys set {fix}"
            + (f" --bot {its_bot}" if its_bot else ""), "window": {"fleet": fleet, "bot": its_bot, "key": fix}}


def _row(fleet: str, data: dict) -> dict:
    """What a row of either list says: which key, where it is set, who has it from there, and what replaces it. Each
    part is checked before it goes into the answer or a command: this raises for a record that doesn't have the shape
    that the key check writes."""
    problem, key, level, service = data["problem"], data["key"], data["level"], data["service"]
    at_fault, bots = data.get("at_fault"), data["bots"]
    bot = problem.rpartition(":")[2] if level in _ONE_BOTS else bots[0] if level == "channel" and len(bots) == 1 else None
    if not (isinstance(bots, list) and all(_NAME.fullmatch(name) for name in (*bots, bot or "none"))
            and (key in (SIGN_IN, ALERT_CHAT) or SHELL_IDENT_RE.fullmatch(key))
            and (at_fault is None or SHELL_IDENT_RE.fullmatch(at_fault))
            and level in _LEVELS and _SERVICE.fullmatch(service)
            and problem == KeyResult(bot, key, service, level, "", "").problem):
        raise ValueError("a key's record is not one")
    shared = level in _SHARED or key == SIGN_IN
    return {
        "id": _id(key, level, at_fault, bot, fleet), "service": service, "key": key,
        "place": "computer" if shared else "bot" if level in (*_ONE_BOTS, "channel") else "team", "place_bot": bot,
        "teams": [{"fleet": fleet, "bots": [f"{fleet}/{name}" for name in bots]}],
        "help": _help(key, level, at_fault, bot, fleet)}


def _problem(fleet: str, data: dict) -> dict:
    """One open problem of a team as a row. Raises as ``_row`` does."""
    row, result, at_fault = _row(fleet, data), data["result"], data.get("at_fault")
    if not (at_fault or result in FAILING):
        raise ValueError("a key problem's record is not one")
    return {**row, "why": "other_value" if at_fault else result, "fix_key": at_fault or data["key"],
            "since": _parse(data["since"]).isoformat()}


def _other(fleet: str, group: Group, at: str) -> dict:
    """A key of a team without an open problem as a row. Raises as ``_row`` does."""
    return {**_row(fleet, {"problem": group.problem, "key": group.key, "level": group.level, "service": group.service,
                           "at_fault": group.at_fault, "bots": list(group.bots)}), "state": _SAYS[group.state], "checked_at": at}


def _now(data: dict, answers: list[tuple[Group, str]]) -> dict:
    """An open problem's record with what the newest answers say is wrong. The record itself is only as new as the
    last message about it. It stays as it is when no newer answer says that the key fails."""
    for group, _at in answers:
        if group.problem == data["problem"] and group.state == "failing":
            return {**data, "result": group.result, "at_fault": group.at_fault, "service": group.service,
                    "bots": list(group.affected)}
    return data


def _worse(why: str) -> int:
    return -1 if why == "other_value" else _WORST.index(why)


def _first_said(row: dict) -> tuple:
    """Which of two teams' answers about one key its row has: by ``_SAYS``, then the newest."""
    return list(_SAYS.values()).index(row["state"]), -_parse(row["checked_at"]).timestamp()


def read_keys(conn, root, package, fleet: str | None = None) -> dict:
    """The keys of one team or of all of them, one row for each key and place: ``problems`` has those with an open one,
    oldest first, and ``others`` the rest, by service, with what the newest answer says and when it came.

    ``checks`` says for each team whether its key check is switched on (null: can't be told), when the last whole one
    was, and how many keys are ``unsure``: no row, and no answer that they work. ``unread`` names the teams with a record
    that can't be read. So no row means "every key works" only with ``unread`` empty, ``more`` false, and for each team
    a recent check with nothing unsure.
    """
    teams = own_teams(root, package, fleet)
    names = sorted(teams) if teams is not None else [
        name for name in aliases_of_kind(conn, "fleet") if not name.startswith("_") and _NAME.fullmatch(name)]
    rows, others, checks, unread = {}, {}, [], []
    for name in names:
        if fleet is not None and name != fleet:
            continue
        checked = {"fleet": name, "hourly": None if teams is None else teams[name], "checked_at": None, "unsure": 0}
        checks.append(checked)
        try:
            found = open_problems(conn, name)
            checked["checked_at"], answers = _last_answers(conn, name)
        except (RuntimeError, ValueError):
            unread.append(name)
            continue
        is_open = {data["problem"] for data in found}
        rest = [(group, at) for group, at in answers if group.problem not in is_open]
        checked["unsure"] = sum(group.state != "works" for group, _at in rest)
        for data in found:
            try:
                row = _problem(name, _now(data, answers))
            except (KeyError, TypeError, ValueError):
                unread += [name] if name not in unread else []
                continue
            before = rows.setdefault(row["id"], row)
            if before is not row:
                before["teams"] += row["teams"]
                before["why"] = min(before["why"], row["why"], key=_worse)
                before["since"] = min(before["since"], row["since"], key=_parse)
        for group, at in rest:
            if group.level == TOOL_FILE:  # a tool whose keys can't be told is no key
                continue
            try:
                row = _other(name, group, at)
            except (KeyError, TypeError, ValueError):
                unread += [name] if name not in unread else []
                continue
            before = others.setdefault(row["id"], row)
            if before is not row:
                before["teams"] += row["teams"]
                said = min(before, row, key=_first_said)
                before.update(state=said["state"], checked_at=said["checked_at"])
    listed = sorted(rows.values(), key=lambda row: (_parse(row["since"]), row["id"]))
    fine = sorted((row for row in others.values() if row["id"] not in rows),
                  key=lambda row: (row["service"], row["key"], row["id"]))
    return {"problems": listed[:KEYS_LIMIT], "more": len(listed) > KEYS_LIMIT, "others": fine[:KEYS_LIMIT],
            "more_others": len(fine) > KEYS_LIMIT, "checks": checks, "unread": unread}


def _job(unit: dict) -> str:
    """The job's own name. A host unit has the installation's prefix before it, a team's unit the team's."""
    stem = Path(unit["unit"]).stem if unit["surface"] == "systemd" else unit["unit"]
    if unit["scope"] == "fleet":
        return stem.rpartition(".")[2]
    shipped = (_load_system_defaults().get("host") or {}).get("jobs") or {}
    return max((name for name in shipped if stem.endswith("-" + name)), key=len, default=stem)


def _state(unit: dict) -> str | None:
    """``failed``, or ``restarting`` for a service between a failure and its next start. None: neither."""
    if unit["state"] == "failed":
        return "failed"
    ended = "SubState=auto-restart" in unit["detail"] and "Result=success" not in unit["detail"]
    return "restarting" if ended else None


def read_jobs(root, package) -> dict | None:
    """The jobs of this installation and its teams that are failed now. None when that can't be told.

    A job leaves the list by itself once it ran well. A bot's own service is ``presence``'s, and a failure alert that
    didn't go out is no job: it would stay failed after the job that it was for is well again. launchd doesn't tell a
    service that it starts again and again from one that runs, so ``restarting`` is systemd's alone.
    """
    from ..activation_state import ActivationError
    from ..failed_units import read_failed_units
    from ..supervision_inventory import Adapter

    ends = time.monotonic() + _JOBS_SECONDS
    try:
        units = read_failed_units(root, adapter=Adapter(package, remaining=lambda: max(ends - time.monotonic(), 0.01)))
    except (ActivationError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
    jobs = {}
    for unit in units["units"]:
        state = _state(unit) if unit["scope"] in ("host", "fleet") and unit["template"] is None else None
        if state is not None:  # a job's timer and its service are one job
            job = unit["fleet"] or "", _job(unit)
            jobs[job] = "failed" if "failed" in (state, jobs.get(job)) else state
    return {"jobs": [{"id": f"{job}/{fleet}" if fleet else job, "job": job, "fleet": fleet or None, "state": state,
                      "help": {"code": "show_failed", "command": SHOW_FAILED}}
                     for (fleet, job), state in sorted(jobs.items())]}
