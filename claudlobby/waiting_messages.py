"""The copies of messages that wait until their recipient is free (#3578), or until its input box takes them (#2842).

One file per message, ``state/waiting-messages/<team>/<bot>/<time>-<request>-<sender>@<its team>-<message>.json``, in the
folder of the bot it goes to and readable by this user only. The names alone say what waits, from whom, for whom and in which
order, so a look costs a directory listing and opens nothing. A message waits as long as its copy is there: the copy goes when
the message is in or has ended, and the text goes with it. A sender that is still to be told of an end has a ``.notice`` under
the same name, which holds that notice and nothing of the message.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import NamedTuple

from .plane.ids import ID_PATTERNS
from .stop_record import replace_json

FOLDER = "state/waiting-messages"
#: The answer of a send whose message waits.
CODE = "held_until_idle"
#: What a copy waits for, its ``held_for``, in words: a free bot, or an input box that takes the message it refused before.
UNTIL = {"idle": "{} is free", "box": "{}'s input box takes it"}
_NAME = re.compile(r"(\d{20})-([0-9a-f-]{36})-([^@]+)@(.+)-(msg_[0-9a-f]{32})")


class Named(NamedTuple):
    """What a copy's name says."""

    at: float
    sender_bot: str
    sender_fleet: str
    message_id: str

    @property
    def sender(self) -> tuple[str, str]:
        return self.sender_bot, self.sender_fleet


def named(path: Path) -> Named | None:
    """None for a file that ``keep`` did not name."""
    found = _NAME.fullmatch(path.stem)
    return found and Named(int(found[1]) / 10**9, found[3], found[4], found[5])


def _private(path: Path, *, create: bool) -> Path:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise OSError(f"{path} is not a private folder that this user owns")
    return path


def keep(root: Path, record: dict, *, team: str, bot: str, minutes: int, now: float | None = None) -> Path:
    """Write one message's copy behind those that wait already. ``record`` is planned_restart.message_copy's.

    The caller holds the selected fleet's request lock and found no receipt. Only a copy of that same request
    can be left from an interrupted preparation. Other fleets may use the same UUID for this recipient."""
    now = time.time() if now is None else now
    if not re.fullmatch(ID_PATTERNS["msg"], record["message_id"]):
        raise ValueError("a waiting message needs its message ID")
    folder = Path(root) / FOLDER
    for step in (folder, folder / team, folder / team / bot):
        _private(step, create=True)
    for left in step.glob(f"*-{record['request_id']}-*.json"):
        match = _NAME.fullmatch(left.stem)
        if not match or match[2] != record["request_id"]:
            continue
        try:
            if not stat.S_ISREG(left.lstat().st_mode):
                continue
            old = read(left)
        except (OSError, ValueError):
            continue
        if (old is not None and old.get("sender_bot") == match[3] and old.get("sender_fleet") == match[4]
                and all(old.get(key) == record[key] for key in
                        ("fleet_uid", "request_id", "selected_fleet", "sender_fleet", "sender_bot", "recipient"))):
            left.unlink(missing_ok=True)
    name = (f"{int(now * 10**9):020d}-{record['request_id']}-{record['sender_bot']}@{record['sender_fleet']}"
            f"-{record['message_id']}.json")
    replace_json(step, name, {**record, "until": int(now) + minutes * 60})
    return step / name


def waiting(root: Path, team: str) -> dict[str, list[Path]]:
    """The copies of the messages to this team's bots, by bot, the oldest first. A file that ``keep`` did not name is none."""
    found: dict[str, list[Path]] = {}
    for path in sorted((Path(root) / FOLDER / team).glob("*/*.json")):
        if named(path):
            found.setdefault(path.parent.name, []).append(path)
    return found


def end(path: Path, notice: dict) -> None:
    """This copy's message has ended: ``notice``, what its sender is still to be told, takes the place of its text."""
    replace_json(path.parent, path.with_suffix(".notice").name, notice)
    path.unlink(missing_ok=True)


def notices(root: Path, team: str) -> list[Path]:
    """What senders of ended messages to this team's bots are still to be told."""
    return sorted((Path(root) / FOLDER / team).glob("*/*.notice"))


def halves(root: Path, team: str) -> list[Path]:
    """Files that a process is writing, or was writing when it was killed."""
    return list((Path(root) / FOLDER / team).glob("*/.*.tmp"))


def read(path: Path) -> dict | None:
    """A copy or a notice, None when it is gone. Raises ``OSError`` or ``ValueError`` for one that cannot be read."""
    try:
        _private(path.parent, create=False)
        item = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (not isinstance(item, dict) or type(item.get("until")) is not int
            or path.suffix == ".json" and item.get("message_id") != named(path).message_id):
        raise ValueError("a waiting message's copy is not whole")
    return item


def message_ids(root: Path) -> frozenset[str]:
    """Every message on this computer that waits until its recipient is free."""
    return frozenset(path.stem[-36:] for path in (Path(root) / FOLDER).glob("*/*/*.json"))


def find(root: Path, message_id: str) -> Path | None:
    return next((Path(root) / FOLDER).glob(f"*/*/*-{message_id}.json"), None)


def for_the_box(path: Path) -> bool:
    """Does this copy wait for an input box? Those go in before the ones that wait for a free bot."""
    try:
        return (read(path) or {}).get("held_for") == "box"
    except (OSError, ValueError):
        return False


def _turn(path: Path) -> tuple[bool, str]:
    """Where this copy stands in its bot's line."""
    return not for_the_box(path), path.name


def standing(root: Path, message_id: str) -> dict | None:
    """What a reader says of a message that waits: for what, until when, and how many go in before it at the same bot."""
    path = find(root, message_id)
    try:
        item = None if path is None else read(path)
    except (OSError, ValueError):
        return None
    if item is None:
        return None
    before = sum(named(other) is not None and _turn(other) < _turn(path) for other in path.parent.glob("*.json"))
    until = datetime.fromtimestamp(item["until"], timezone.utc).isoformat(timespec="seconds")
    return {"held_for": item.get("held_for", "idle"), "held_until": until, "waiting_before": before}
