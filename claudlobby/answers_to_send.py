"""Recorded answers that a bot does not have yet: one small file each, for the every-minute job.

``state/answers-to-send/FLEET/QUESTION_ID`` holds the name of the bot the answer goes to, or ``STUCK``, so
keepalive-all.sh can see without starting Python that nothing is to do, or that the bot is not running. The file is a
hint and proves nothing: whoever acts on one reads the question and its answer from the record. It never holds an
answer's words.

A note beside them that isn't named by a question, ``left_`` and the number of a change, says that this lead is still to be told
of a bot that left its team (``bot_left.tell_lead``).
"""

from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
import re
import stat

from .plane.ids import ID_PATTERNS


STUCK = "-"  #: no bot's name: the answer can't be sent any more, and the inbox says so until its task ends


def _folder(root, fleet) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", fleet):
        raise ValueError("a team's folder needs its literal name")
    return Path(root) / "state/answers-to-send" / fleet


def note(root, fleet, question_id, bot, *, new=False) -> bool:
    """Name the bot this answer goes to; with ``new``, only when nothing is noted yet. Whether it is noted:
    without the file the answer is still recorded, and the same command sends it again."""
    folder = _folder(root, fleet)
    whole = folder / f".{question_id}.{os.getpid()}"
    try:
        for each in (folder.parent, folder):
            each.mkdir(mode=0o700, exist_ok=True)
            if each.is_symlink():
                return False
        whole.unlink(missing_ok=True)
        with open(whole, "x") as file:
            file.write(bot + "\n")
        if new:
            os.link(whole, folder / question_id)
        else:
            os.replace(whole, folder / question_id)  # so that no reader finds half a file
    except FileExistsError:
        return new
    except OSError:
        return False
    finally:
        with suppress(OSError):
            whole.unlink(missing_ok=True)
    return True


def forget(root, fleet, question_id) -> bool:
    """Take the note away. Whether this call did."""
    try:
        (_folder(root, fleet) / question_id).unlink()
    except OSError:
        return False
    return True


def waiting(root, fleet, names=ID_PATTERNS["event"]) -> tuple[tuple[str, str], ...]:
    """(question ID, the name in its file) for every note, oldest first. ``names`` is the pattern of the notes looked for."""
    found = []
    try:
        paths = [path for path in _folder(root, fleet).iterdir() if re.fullmatch(names, path.name)]
    except OSError:
        return ()
    for path in paths:
        try:
            with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding="utf-8") as file:
                facts = os.fstat(file.fileno())
                if stat.S_ISREG(facts.st_mode):
                    found.append((facts.st_mtime_ns, path.name, file.read(200).strip()))
        except (OSError, ValueError):
            pass  # sent meanwhile, or no note
    return tuple((question_id, bot) for _, question_id, bot in sorted(found))
