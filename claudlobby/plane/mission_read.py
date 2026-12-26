"""What the overview read tells of each team's mission: its saved words, and where a change of them stands.

Reads only the published configuration, the computer's update record and what is kept of a refused one.
"""
from functools import lru_cache

#: The most of a mission that is shown, in code points: what one can be from the workspace. One written in the team
#: file can be longer.
SHOWN = 2000
#: What the overview read says of a team whose configuration can't be read.
NOT_TOLD = {"mission": None, "mission_more": False, "mission_change": None}


@lru_cache(maxsize=64)
def _written(content):
    """The team's mission in its committed file's text, "" for none."""
    import yaml
    return str(((yaml.safe_load(content) or {}).get("fleet") or {}).get("mission") or "")


def missions(root, installation):
    """``{team: {"mission", "mission_more", "mission_change"}}`` for the overview read. Reads only.

    ``mission`` is the committed one, ``""`` for none, cut to ``SHOWN`` (``mission_more``: there is more of it).
    ``mission_change`` is the change of the team's mission, or of one of its bots', that the computer's update record
    holds, None without one (``_change``). When the configuration or that record can't be read, no team is told of: a page
    then says that it can't tell."""
    from ..active_config import read_current_config
    from ..config_plan import PlanError
    from ..git_update import UpdateError, read_update
    if installation is None:
        return {}
    try:
        fleets = read_current_config(root, installation=installation)["fleets"]
        told = {name: _written(item["fleet"]) for name, item in fleets.items()}
        try:
            record = read_update(installation)
        except FileNotFoundError:
            record = None
        change = _change(installation, record)
    except (PlanError, UpdateError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
    return {name: {"mission": text[:SHOWN], "mission_more": len(text) > SHOWN,
                   "mission_change": change[1] if change and change[0] == name else None}
            for name, text in told.items()}


def ends_by_itself(installation, record):
    """Whether this pending record is one that stopped nobody and is closed by its own job or by the next change: its
    closing was begun, or nothing stands against it."""
    from ..git_update import UpdateStore, _ran_out, closing_update
    return closing_update(UpdateStore(installation), record) is not None or _ran_out(record)


def _change(installation, record):
    """``(team, {"request_id", "target", "text", "state", "busy"})`` for the record of a mission change, else None.

    ``changing`` until it is through, ``done``, ``refused`` (nothing was stopped or changed) or ``failed`` (its run ended
    early or a bot isn't well after it, and the computer takes no other change before `host update continue`).
    ``busy`` names the bots, as ``team/bot``, that were at work for the whole wait of a refused one."""
    from ..git_update import UpdateStore, _read_closed, mission_target, stopped_view
    edit = (record or {}).get("mission_edit")
    if not isinstance(edit, dict) or edit.get("kind") is not None:
        return None
    busy = []
    if record.get("mission_refused") or record["phase"] != "done" and ends_by_itself(installation, record):
        state, waited = "refused", record.get("waited_out") or {}
        busy = (_read_closed(UpdateStore(installation).state, record["request_id"]) or waited).get("busy") or []
    elif record["phase"] == "done":
        state = "failed" if record.get("health_errors") else "done"
    else:
        state = "failed" if stopped_view(record) else "changing"
    return edit["fleet"], {"request_id": record["request_id"], "target": mission_target(edit),
                           "text": edit["mission"][:SHOWN], "state": state, "busy": busy}
