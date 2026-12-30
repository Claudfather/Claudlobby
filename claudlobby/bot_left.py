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
"""
from __future__ import annotations

import os
from pathlib import Path
import stat

from .dotenv import KEY_FILES
from .standalone.installation import _sync_directory
from .stop_record import replace_json

FOLDER = "state/left"
NOTE = "left.json"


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
