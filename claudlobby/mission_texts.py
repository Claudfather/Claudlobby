"""The missions this computer has replaced, kept so a person can go back to one.

One private file per change, ``state/mission-texts/<request id>.json``: the team, whose mission it was, the
text before and after, who changed it, when, and a running number that gives the order whatever the clock
says. It is written under the updater's lock before the change is recorded; a change whose text cannot be
kept is not made. A file counts only when its change's own receipt says it was committed, so a refused
change is never listed. The texts stay on this computer: no log or receipt carries them. The workspace, which
the person's own browser reads from here, tells the current one and that of the last change (``plane/mission_read.py``).

A team is its name, as in the change's receipt.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json

from .git_update import _canonical_request_id, _plain, _write, mission_receipt

#: Added to a change's request id: the text that change replaced, when no kept change had written it
#: (the mission the team started with, or one written in the team file by hand).
BEFORE = "/before"


class DamagedText(ValueError):
    """A kept file this computer cannot read. It is named, never skipped: the list would be missing one."""


def _read(path):
    try:
        change = json.loads(_plain(path).read_bytes())
    except ValueError:
        change = None
    if (type(change) is not dict or type(change.get("number")) is not int
            or not all(isinstance(change.get(key), str) for key in ("fleet", "target", "before", "after", "by", "at"))
            or change.get("request_id") != path.stem):
        raise DamagedText(f"A kept mission cannot be read: {path}. Move that file somewhere else and try again. "
                          "The earlier mission in it won't be listed.")
    return change


def _folder(installation):
    return _plain(installation.data_root / "state" / "mission-texts")


def _changes(installation):
    """Every kept change, oldest first."""
    folder = _folder(installation)
    files = [path for path in folder.glob("*.json") if _canonical_request_id(path.stem)] if folder.is_dir() else []
    return sorted((_read(path) for path in files), key=lambda change: change["number"])


def keep(installation, request_id, *, fleet, target, before, after, by):
    """Keep one change's texts. The caller holds the updater's lock. A retry replaces its own file."""
    number = 1 + max((change["number"] for change in _changes(installation) if change["request_id"] != request_id), default=0)
    folder = _folder(installation)
    folder.mkdir(mode=0o700, exist_ok=True)
    _write(_plain(folder / f"{request_id}.json"), json.dumps(
        {"number": number, "request_id": request_id, "fleet": fleet, "target": target, "before": before, "after": after,
         "by": by, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}).encode())


def texts(installation, fleet, target):
    """The missions ``target`` has had, newest first: ``{id, mission, by, at}``, with ``by`` and ``at`` null
    for one no kept change wrote."""
    out, last = [], None
    for change in _changes(installation):
        if (change["fleet"], change["target"]) != (fleet, target):
            continue
        receipt = mission_receipt(installation, fleet, change["request_id"])
        if receipt is None or not receipt.get("config_committed"):
            continue
        if change["before"] != last:
            out.append({"id": change["request_id"] + BEFORE, "mission": change["before"], "by": None, "at": None})
        out.append({"id": change["request_id"], "mission": change["after"], "by": change["by"], "at": change["at"]})
        last = change["after"]
    return out[::-1]
