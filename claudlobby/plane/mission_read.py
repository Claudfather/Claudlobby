"""What the overview read tells of each team's mission, whether it takes one more bot or another lead, and where a change
of the team stands: of what it or a bot of it is called, is there for, or how a bot talks and thinks, of its projects, of
its bots, or of who runs it. Also the names that a card shows.

Reads only the published configuration, the computer's update record and what is kept of a refused one.
"""
from functools import lru_cache

#: The most of a mission that is shown, in code points: what one can be from the workspace. One written in the team
#: file can be longer.
SHOWN = 2000
#: What the overview read says of a team whose configuration can't be read.
NOT_TOLD = {"mission": None, "mission_more": False, "takes_bot": None, "takes_lead": None, "takes_off": None,
            "settings_change": None, "projects_change": None, "bot_change": None, "lead_change": None, "off_change": None,
            "checkers": None}


def _takes(team):
    """``{"takes_bot", "takes_lead", "takes_off"}`` as ``team_choices`` has them, each None for a file that is written in
    another way."""
    from .. import team_choices
    took = {}
    for key in ("takes_bot", "takes_lead", "takes_off"):
        try:
            took[key] = getattr(team_choices, key)(team)
        except (KeyError, TypeError, AttributeError):
            took[key] = None
    return took


@lru_cache(maxsize=64)
def _written(content):
    """``(mission, [short name, given name], {bot: [short names, given name]}, what it takes)`` in a team's
    committed file: "" for no mission and for no given name. A given name comes without the spaces at its ends, as
    everything else reads it."""
    import yaml
    team = (yaml.safe_load(content) or {}).get("fleet") or {}

    def called(item, *short):
        return [*(str(name) for name in short if name), str(item.get("display_name") or "").strip()]
    bots = {bot: called(item or {}, bot, (item or {}).get("name")) for bot, item in (team.get("bots") or {}).items()}
    return str(team.get("mission") or ""), called(team, team.get("name")), bots, _takes(team)


def _own(called):
    """``{key: given name}`` of those that have one which no other of them goes by, in the file's words or a person's."""
    from ..team_choices import spoken
    words = {key: {spoken(name) for name in names if name} for key, names in called.items()}
    return {key: names[-1] for key, names in called.items()
            if names[-1] and not any(spoken(names[-1]) in others for other, others in words.items() if other != key)}


def with_names(card, root, installation, bots):
    """The card, with the names that a person gave the teams and the ``(team, bot)`` it shows, where there are any:
    ``names: {"teams": {team: name}, "bots": {"team/bot": name}}``. Everything else on a card goes by the short names,
    which commands take. A name that another team there, or another bot of the team, goes by too is left out, so nobody
    takes one for the other. A configuration that can't be read gives none."""
    from ..active_config import read_current_config
    from ..config_plan import PlanError
    shown = sorted(set(bots))
    try:
        fleets = read_current_config(root, installation=installation)["fleets"]
        written = {team: _written(item["fleet"]) for team, item in fleets.items()}
        given = _own({team: called for team, (_, called, *_) in written.items()})
        of_bots = {team: _own(written[team][2]) for team in {team for team, _ in shown} if team in written}
    except (PlanError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return card
    teams = {team: given[team] for team in sorted({card["fleet"], *(team for team, _ in shown)}) if team in given}
    named = {f"{team}/{bot}": of_bots[team][bot] for team, bot in shown if bot in of_bots.get(team, {})}
    return {**card, "names": {"teams": teams, "bots": named}} if teams or named else card


@lru_cache(maxsize=64)
def _checkers(content):
    """``review_queries.checkers`` with the roles as the loaded configuration has them: the lead without one leads."""
    import yaml
    from ..config import _bot_role
    from ..review_queries import checkers
    team = (yaml.safe_load(content) or {}).get("fleet") or {}
    return checkers({bot: _bot_role((item or {}).get("role"), bot=bot) or ("manager" if bot == team.get("manager") else None)
                     for bot, item in (team.get("bots") or {}).items()})


@lru_cache(maxsize=64)
def _beside_lead(content):
    """The bots that check a team's work, by id, without the one that leads it."""
    import yaml
    return sorted(_checkers(content) - {((yaml.safe_load(content) or {}).get("fleet") or {}).get("manager")})


def team_checkers(root, installation):
    """``{team: the bots that check its work}`` by the committed configuration; none when it can't be read."""
    from ..active_config import read_current_config
    from ..config_plan import PlanError
    from yaml import YAMLError
    if installation is None:
        return {}
    try:
        fleets = read_current_config(root, installation=installation)["fleets"]
        return {team: _checkers(item["fleet"]) for team, item in fleets.items()}
    except (PlanError, YAMLError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def missions(root, installation):
    """``{team: ...}`` with the keys of ``NOT_TOLD``, for the overview read. Reads only.

    ``mission`` is the committed one, ``""`` for none, cut to ``SHOWN`` (``mission_more``: there is more of it).
    ``takes_bot`` is ``yes`` when one more bot can join from the workspace, ``takes_lead`` when another of its bots can
    run it, and ``takes_off`` when one can be taken off it, or why not (``team_choices``).
    ``settings_change`` is the change of the team, or of one of its bots, that the computer's update record
    holds, ``projects_change`` the one of the team's projects, ``bot_change`` the bot that joins it, ``lead_change`` the
    one that runs it from then on and ``off_change`` the one that leaves it, each None without one (``_change``).
    ``checkers`` are the bots beside its lead that check its work. When the
    configuration or that record can't be read, no team is told of: a page then says that it can't tell."""
    from ..active_config import read_current_config
    from ..config_plan import PlanError
    from ..git_update import UpdateError, read_update
    from yaml import YAMLError
    if installation is None:
        return {}
    try:
        fleets = read_current_config(root, installation=installation)["fleets"]
        told = {name: _written(item["fleet"]) for name, item in fleets.items()}
        checks = {name: _beside_lead(item["fleet"]) for name, item in fleets.items()}
        try:
            record = read_update(installation)
        except FileNotFoundError:
            record = None
        change = _change(installation, record)
    except (PlanError, UpdateError, YAMLError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
    return {name: {"mission": text[:SHOWN], "mission_more": len(text) > SHOWN, **takes, "checkers": checks[name],
                   **{key: change[2] if change and change[:2] == (name, key) else None
                      for key in ("settings_change", "projects_change", "bot_change", "lead_change", "off_change")}}
            for name, (text, _, _, takes) in told.items()}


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
    """``(team, "settings_change", {"request_id", "target", "set", "state", "busy"})``, ``(team, "projects_change",
    {"request_id", "does", "name", "state", "busy"})``, ``(team, "bot_change", {"request_id", "bot", "name", "project",
    "state", "busy"})``, ``(team, "lead_change", {"request_id", "lead", "was", "state", "busy"})`` or ``(team, "off_change",
    {"request_id", "bot", "name", "folder", "state", "busy"})`` for the record of such a change, else None. ``set`` has the new value of each field that changes, as it
    was asked for; a mission changed by a command is there too. ``does`` is ``add`` (a new project too) or ``remove``.
    ``bot`` is what the computer calls the new bot, ``name`` what the person does, and ``project`` the team's first one if it
    comes with the bot. ``lead`` is the bot that runs the team once the change is through, and ``was`` the one before it. ``folder``
    is whether the folder of the bot that left is in its place, None before that is known."""
    from ..git_update import mission_target
    edit = (record or {}).get("mission_edit")
    if not isinstance(edit, dict) or edit.get("kind") not in (None, "settings", "projects", "bot", "lead", "off"):
        return None
    state, busy = standing(installation, record)
    if edit.get("kind") == "projects":
        key, what = "projects_change", {"does": edit["change"]["op"], "name": edit["change"]["name"]}
    elif edit.get("kind") == "bot":
        key, what = "bot_change", {"bot": edit["name"], "name": edit["shown"], "project": edit["project"]}
    elif edit.get("kind") == "lead":
        key, what = "lead_change", {"lead": edit["lead"], "was": edit["was"]}
    elif edit.get("kind") == "off":
        key, what = "off_change", {"bot": edit["bot"], "name": edit["shown"],
                                   "folder": (record.get("leaves") or {}).get("folder")}
    else:
        wanted = edit["set"] if edit.get("kind") == "settings" else {"mission": edit["mission"]}
        key, what = "settings_change", {"target": mission_target(edit), "set": {
            field: value[:SHOWN] if value else value for field, value in wanted.items()}}
    return edit["fleet"], key, {"request_id": record["request_id"], **what, "state": state, "busy": busy}
