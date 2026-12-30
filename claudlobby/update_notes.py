"""The line that tells who starts an update which notes to leave a bot alone it ends.

``host update apply`` and ``claudlobby update`` restart every running bot, one with a note (``leave_alone.py``) too, and
that ends the note. The updater is one file that can't read a note, so its first stage reads them here and hands the
line back (``update_entry._publication_facts``). The line only tells. Whatever goes wrong on the way to it, there is
none, and the update goes on as it would without one.
"""
from __future__ import annotations

from .directory import published_directory
from .leave_alone import Note, standing
from .stop_record import read_stop

#: So many notes are named, by team and bot. After them only their number follows.
_NAMED = 5


def notes_it_ends(root) -> str | None:
    """The line, or None without such a note. A bot that is stopped on purpose is not started, so its note stays.

    So does the note of a bot whose session is gone. Nobody looks for that here, so the line says that it is about
    bots that run.
    """
    try:
        notes = []
        for context in published_directory(root).contexts:
            for bot in sorted(context.fleet.bots):
                folder = context.paths.bot_runtime(bot)
                if read_stop(folder) is None and (note := standing(folder)) is not None:
                    notes.append(_named(f"{context.fleet.name}/{bot}", note))
        return _line(notes) if notes else None
    except Exception:  # noqa: BLE001 - a line that can't be had holds no update back
        return None


def _named(bot: str, note: Note) -> str:
    if note.by is None:
        return f"{bot}, until {note.end} (its note can't be read)"
    return f"{bot}, until {note.end} (set by {note.by}): {note.reason.removesuffix('.')}"


def _line(notes: list[str]) -> str:
    who, restarts, their = (("1 bot has", "If it runs, this update restarts it too", "its note") if len(notes) == 1 else
                            (f"{len(notes)} bots have", "This update restarts those that run", "their notes"))
    said = f"{who} a note to be left alone. {restarts}, and that ends {their}: "
    said += "; ".join(notes[:_NAMED])
    if (more := len(notes) - _NAMED) > 0:
        said += f"; and {more} more. claudlobby --fleet TEAM fleet status shows every note of a team"
    return f"{said}. No bot is stopped yet; Ctrl-C ends the preparation."
