"""What the overview read tells of each team's mission, and where a change of the team stands: of what it or a bot of it
is called, is there for, or how a bot talks and thinks, or of its projects. Also the names that a card shows.

Reads only the published configuration, the computer's update record and what is kept of a refused one.
"""
from functools import lru_cache

#: The most of a mission that is shown, in code points: what one can be from the workspace. One written in the team
#: file can be longer.
SHOWN = 2000
#: What the overview read says of a team whose configuration can't be read.
NOT_TOLD = {"mission": None, "mission_more": False, "settings_change": None, "projects_change": None}


@lru_cache(maxsize=64)
def _written(content):
    """``(mission, name, {bot: name})`` in a team's committed file: "" for no mission, None for no given name."""
    import yaml
    team = (yaml.safe_load(content) or {}).get("fleet") or {}
    named = {bot: (item or {}).get("display_name") for bot, item in (team.get("bots") or {}).items()}
    return str(team.get("mission") or ""), team.get("display_name"), named


def with_names(card, root, installation, bots):
    """The card, with the names that a person gave the teams and the ``(team, bot)`` it shows, where there are any:
    ``names: {"teams": {team: name}, "bots": {"team/bot": name}}``. Everything else on a card goes by the short names,
    which commands take. A configuration that can't be read gives none."""
    from ..active_config import read_current_config
    from ..config_plan import PlanError
    shown = sorted({(card["fleet"], None), *((team, bot) for team, bot in bots), *((team, None) for team, _ in bots)},
                   key=lambda one: (one[0], one[1] or ""))
    try:
        fleets = read_current_config(root, installation=installation)["fleets"]
        written = {team: _written(fleets[team]["fleet"]) for team in {team for team, _ in shown} if team in fleets}
    except (PlanError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return card
    teams = {team: written[team][1] for team, bot in shown if bot is None and team in written and written[team][1]}
    named = {f"{team}/{bot}": written[team][2][bot] for team, bot in shown
             if bot is not None and team in written and written[team][2].get(bot)}
    return {**card, "names": {"teams": teams, "bots": named}} if teams or named else card


def missions(root, installation):
    """``{team: {"mission", "mission_more", "settings_change", "projects_change"}}`` for the overview read. Reads only.

    ``mission`` is the committed one, ``""`` for none, cut to ``SHOWN`` (``mission_more``: there is more of it).
    ``settings_change`` is the change of the team, or of one of its bots, that the computer's update record
    holds, and ``projects_change`` the one of the team's projects, each None without one (``_change``). When the
    configuration or that record can't be read, no team is told of: a page then says that it can't tell."""
    from ..active_config import read_current_config
    from ..config_plan import PlanError
    from ..git_update import UpdateError, read_update
    if installation is None:
        return {}
    try:
        fleets = read_current_config(root, installation=installation)["fleets"]
        told = {name: _written(item["fleet"])[0] for name, item in fleets.items()}
        try:
            record = read_update(installation)
        except FileNotFoundError:
            record = None
        change = _change(installation, record)
    except (PlanError, UpdateError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
    return {name: {"mission": text[:SHOWN], "mission_more": len(text) > SHOWN,
                   **{key: change[2] if change and change[:2] == (name, key) else None
                      for key in ("settings_change", "projects_change")}}
            for name, text in told.items()}


def ends_by_itself(installation, record):
    """Whether this pending record stopped nobody and only waits to be closed, by its own job or by the next change."""
    from ..git_update import UpdateStore, _ran_out, closing_update
    return closing_update(UpdateStore(installation), record) is not None or _ran_out(record)


def standing(installation, record):
    """``(state, busy)`` of the change of a team that this record holds.

    ``changing`` until it is through, ``done``, ``refused`` (nothing was stopped or changed) or ``failed`` (its run ended
    early, also without a word, or a bot isn't well after it, and the computer takes no other change before
    `host update continue`). ``busy`` names the bots, as ``team/bot``, that were at work for the whole wait of a refused
    one. Whether a run that has begun still runs is a look at this computer's processes."""
    from ..git_update import UpdateStore, _read_closed, _status_now, stopped_view
    # A bot went down during the wait: whether it can be closed is only known once the bots were looked at again.
    unsettled = "looked" not in record and (record.get("waited_out") or {}).get("can_close") is False
    if record.get("mission_refused") or record["phase"] != "done" and not unsettled and ends_by_itself(installation, record):
        kept = _read_closed(UpdateStore(installation).state, record["request_id"])
        return "refused", list((kept or record.get("waited_out") or {}).get("busy") or [])
    if record["phase"] == "done":
        return "failed" if record.get("health_errors") else "done", []
    return "failed" if stopped_view(record) or "stopped" in _status_now(installation, record) else "changing", []


def _change(installation, record):
    """``(team, "settings_change", {"request_id", "target", "set", "state", "busy"})`` or ``(team, "projects_change",
    {"request_id", "does", "name", "state", "busy"})`` for the record of such a change, else None. ``set`` has the new
    value of each field that changes, as it was asked for; a mission changed by a command is there too. ``does`` is
    ``add`` (a new project too) or ``remove``."""
    from ..git_update import mission_target
    edit = (record or {}).get("mission_edit")
    if not isinstance(edit, dict) or edit.get("kind") not in (None, "settings", "projects"):
        return None
    state, busy = standing(installation, record)
    if edit.get("kind") == "projects":
        key, what = "projects_change", {"does": edit["change"]["op"], "name": edit["change"]["name"]}
    else:
        wanted = edit["set"] if edit.get("kind") == "settings" else {"mission": edit["mission"]}
        key, what = "settings_change", {"target": mission_target(edit), "set": {
            field: value[:SHOWN] if value else value for field, value in wanted.items()}}
    return edit["fleet"], key, {"request_id": record["request_id"], **what, "state": state, "busy": busy}
