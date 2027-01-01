"""What stays of a bot that was taken off its team: its folder, whole, in a place of its own.

``state/left/<number of the change>/`` holds ``bot``, the folder as it was; ``keys``, its own keys that are files; and
``left.json``, whose it was, when, and its part of the team's file. Everything gets there by one rename on the same disk: nothing
is copied, opened or followed, so owner, permissions, times and links stay as they are.

Every bot's settings carry two rules about the whole place (``left_rules``), whoever has left and whether or not anybody has.
Like the rules about the folders of a team's other bots they are for Claude's own file tools: they keep a bot from reading there
by accident, and are no lock, because every bot runs under the same account.

``refuse_unmovable`` looks before anything of the change is done, and refuses. ``set_aside`` runs once every bot that restarts for
it is down: from there on the change has to come to an end, so it takes what it finds, and a second call goes on from wherever the
first one was cut off.

The bot's open tasks stay with it until somebody else gets them. A lead that begins a new conversation reads so in its brief, but
most starts go on with the one before. So ``note_lead`` leaves a note, and the every-minute job tells the lead (``tell_lead``).
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import stat
import sys

from . import answers_to_send
from .dotenv import KEY_FILES
from .standalone.installation import _sync_directory
from .stop_record import replace_json

FOLDER = "state/left"
NOTE = "left.json"
_TELL = "left_"  #: before the number of a change, the name of the note that its lead is still to be told


class Unmovable(ValueError):
    """What a bot leaves can't be moved to its place as it is."""


def left_rules(root) -> tuple[str, str]:
    """The two rules that keep a bot's file tools out of everything that was left here (composer.compose_settings_local).
    With two slashes, as the rules beside them: with one, the first would do nothing."""
    return tuple(f"{tool}(/{Path(root) / FOLDER}/**)" for tool in ("Read", "Edit"))


def keys_of(root, fleet, bot) -> Path:
    """Where a bot's own keys that are files lie, if it has any (``dotenv.set_key_file``)."""
    return Path(root) / KEY_FILES / fleet / bot


def _own_folder(path, said):
    """The state of a folder that this account owns and may change, and that is no link, nor lies behind one."""
    if os.path.realpath(path) != str(path):
        raise Unmovable(f"{said} is behind a link: {path}")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise Unmovable(f"{said} is not a folder of this account: {path}")
    if not os.access(path, os.W_OK | os.X_OK):  # a folder that nobody may write in can't change its place either
        raise Unmovable(f"{said} can't be changed by its own account: {path}")
    return info


def refuse_unmovable(root, home, keys) -> None:
    """Refuse where ``home``, the bot's folder, or its ``keys`` can't be moved to ``FOLDER`` as they are: behind a link,
    not this account's, not to be changed, or on another disk. Writes nothing."""
    left, home, keys = Path(root) / FOLDER, Path(home), Path(keys)
    folders = [(left.parent, "the computer's record"), (home.parent, "the folder of the team's bots"), (home, "the bot's folder")]
    if os.path.lexists(keys):
        folders += [(keys.parent, "the folder of the team's keys"), (keys, "the folder of the bot's keys")]
    disks = {_own_folder(path, said).st_dev for path, said in folders}
    if os.path.lexists(left):
        place = _own_folder(left, "the place for what a bot leaves")
        if place.st_mode & 0o077:
            raise Unmovable(f"the place for what a bot leaves is open to others: {left}")
        disks.add(place.st_dev)
    if len(disks) > 1:
        raise Unmovable("the bot's folder is on another disk than the place where it would stay")


def _private(folder) -> bool:
    """Whether this folder can be used: made now, or there already, this account's own and closed to others."""
    try:
        folder.mkdir(mode=0o700)
        _sync_directory(folder.parent)
        return True
    except FileExistsError:
        info = folder.lstat()
        return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077


def _numbered(path):
    """``path``, then the same with a number, one after the other."""
    yield path
    number = 2
    while True:
        yield path.with_name(f"{path.name}-{number}")
        number += 1


def _place(root, request_id) -> Path:
    """The folder of this change: the first one of its name that is free or was made by this same change."""
    left = Path(root) / FOLDER
    if not _private(left):
        raise Unmovable(f"the place for what a bot leaves can't be used: {left}")
    return next(place for place in _numbered(left / request_id) if _private(place))


def _move(source, place, name) -> bool:
    """Put whatever is at ``source`` into ``place`` under a free ``name``. Whether there was something."""
    if not os.path.lexists(source):
        return False
    target = next(target for target in _numbered(place / name) if not os.path.lexists(target))
    os.rename(source, target)  # a link goes as the link that it is
    _sync_directory(place)
    _sync_directory(source.parent)
    return True


def set_aside(root, request_id, home, keys, note) -> bool:
    """Move the bot's folder ``home`` and its ``keys`` to the place of the change ``request_id``, with ``note`` beside them.
    Returns whether its folder is there now; it isn't when it was gone before.

    Called again it goes on: what was moved stays, and something that turned up in the old place since goes beside it."""
    home, keys = Path(home), Path(keys)
    for parent in (home.parent, keys.parent):
        if parent.exists() and os.path.realpath(parent) != str(parent):
            raise Unmovable(f"a folder of this computer became a link: {parent}")
    place = _place(root, request_id)
    if not (place / NOTE).exists():
        replace_json(place, NOTE, note)
    _move(home, place, "bot")
    _move(keys, place, "keys")
    return os.path.lexists(place / "bot")


def note_lead(root, fleet, request_id, lead) -> None:
    """Leave the note that ``lead`` is still to be told of the change ``request_id``. It is read once a bot of the team runs
    again, so not before the change is through."""
    if lead:
        answers_to_send.note(root, fleet, _TELL + request_id, lead)


def _began_anew(conn, lead_uid, since) -> bool:
    """Whether the lead began a new conversation since then. That one's brief lists the tasks."""
    return conn.execute(
        "SELECT 1 FROM events WHERE kind='system' AND subject_uid=? AND event='bot_session_started' "
        "AND json_extract(detail, '$.data.conversation')='fresh' AND julianday(occurred_at)>=julianday(?, 'unixepoch') LIMIT 1",
        (lead_uid, since)).fetchone() is not None


def _open_tasks(root, bindings, request_id):
    """``(bot, count)`` where the lead is to be told of this change, else None: the bot is back, nothing of it is open any
    more, or the lead's brief said it. Counted now, from the records."""
    from .lead_edit import open_work
    from .plane.db import connect_ro, db_file
    from .plane.schema_state import require_current_schema

    paths = sorted((Path(root) / FOLDER).glob(f"{request_id}*/{NOTE}"))
    left = json.loads(paths[0].read_text(encoding="utf-8")) if paths else None
    if left is None or left["bot_uid"] in bindings["bots"].values():
        return None
    with closing(connect_ro(db_file(root))) as conn:
        conn.execute("BEGIN")
        require_current_schema(conn)
        count = open_work(conn, bindings["fleet_uid"], bindings["manager_uid"], left["bot_uid"])["was"]
        return (left["bot"], count) if count and not _began_anew(conn, bindings["manager_uid"], left["at"]) else None


def tell_lead(selected, bindings) -> list[str]:
    """The every-minute job's step: tell the lead once how many open tasks each bot had that left its team, as soon as its
    input box is empty. Returns a line for the log for each one told. The caller holds runtime admission.

    The note goes before the message is typed, and comes back when nothing was typed. So neither a run that is cut off in
    between nor two at once say it twice."""
    from .application_questions import _waits_for
    from .brief import HAND_ON
    from .system_notice import attempt

    root, fleet, lead, said = selected.paths.root, selected.fleet.name, bindings["manager"], []
    for name, _noted in answers_to_send.waiting(root, fleet, rf"{_TELL}[0-9a-f-]{{36}}"):
        try:
            if lead and _waits_for(selected, lead) is not None:
                break
            told = _open_tasks(root, bindings, name.removeprefix(_TELL)) if lead else None
            if not answers_to_send.forget(root, fleet, name) or told is None:
                continue
            bot, count = told
            tasks = "1 open task" if count == 1 else f"{count} open tasks"
            tried = attempt(selected, lead, f"{bot} left the team and still has {tasks}: {HAND_ON}. claudlobby brief lists them.",
                            source="bot-left", repeatable=True)
            if tried.status == "failed":
                answers_to_send.note(root, fleet, name, lead)
            said.append(f"left: {bot} with {tasks}: {tried.said}")
        except Exception as exc:  # one never stops the others, and this one is tried again
            print(f"left: {name}: not told ({type(exc).__name__})", file=sys.stderr)
    return said
