"""What a bot that takes over a task reads under its lead's words: the first request and the reports of earlier holders.

It holds only what `task show` and `fleet reports list` show. A pane gets line breaks as spaces, so each line says what
it is and each text stands in quotes; a quote sign inside a text is written as '.
"""

from __future__ import annotations

import re
import sqlite3
from typing import NamedTuple

from . import delivery_notes
from .finished_tasks import _result, shortened, words_of
from .plain_words import visible
from .plane.contracts import cap_body
from .plane.queries import ASSIGNMENT_DELIVERIES_SQL, ATTEMPTS_AT_DELIVERIES_SQL
from .plane.registries import cap_for

HEADING = "## From the task's record, not your lead's words. All below is quoted."
#: The most characters the history adds to a delivery, and the most of each text in it. A longer text ends in "…".
LIMIT = 2_000
TITLE, ASKED, REASON, WORDS = 120, 700, 200, 400
#: How a report's event reads.
_KINDS = {"progress": "progress", "blocked_waiting": "blocked", "returned_blocked": "returned",
          "completed": "completed", "failed": "failed"}
#: Written as an apostrophe inside a recorded text.
_QUOTE_SIGNS = dict.fromkeys(map(ord, '"“”„‟＂〝〞〟'), "'")
#: Written out, as `visible` writes a control character. The two joiners that emoji and some scripts need stay.
_SHOWN_NOWHERE = re.compile("[\u200b\u2060\ufeff\U000e0000-\U000e007f]")
#: The marks of a delivery and of pasted text, also with blanks inside. Written with a round bracket at the start.
_MARKS = re.compile("|".join(" *".join(map(re.escape, mark)) for mark in ("⟦plane:", "[Claudlobby", "[Pastedtext#")))


class History(NamedTuple):
    text: str     # goes right after the lead's words
    facts: dict | None   # what the command answers about it; None: only the vault notes are under the words


def _may_have_been_typed(conn: sqlite3.Connection, assignment, still_wait) -> bool:
    """Did an earlier delivery of this assignment type its text, or can nobody tell? Only a try recorded as failed, or a
    message that still waits, typed nothing."""
    if assignment.dispatch_message_id is not None:
        return True
    messages = [row[0] for row in conn.execute(ASSIGNMENT_DELIVERIES_SQL, (assignment.assignment_id,))]
    tries: dict[str, dict] = {message_id: {} for message_id in messages}
    if messages:
        for message_id, _host, _fleet, number, event in conn.execute(
                ATTEMPTS_AT_DELIVERIES_SQL.format(ph=",".join("?" * len(messages))), messages):
            tries[message_id][number] = event  # each attempt's newest fact
    return any(set(events.values()) != {"failed"} if events else message_id not in still_wait
               for message_id, events in tries.items())


def under(conn: sqlite3.Connection, task, assignment, *, bots: dict, words: str, still_wait=None,
          noted: bool = False) -> History | None:
    """The history that goes under ``words``, or None for a task's first assignment. With ``still_wait``, the messages
    that still wait, also None when an earlier delivery of the assignment may have been typed. ``noted``: ``words`` end
    with vault notes (delivery_notes).

    It never raises and never makes the message too long: without room, or when the record can't be read, one line names
    the command that shows it. Only what was on record before the assignment counts, so it stays the same."""
    if not any(one.ingest_seq < assignment.ingest_seq for one in task.assignments):
        return None
    room = cap_for("communication", "body") - len(words.encode("utf-8")) - 2
    more = f"More: claudlobby --json task show {task.task_id}"
    try:
        if still_wait is not None and _may_have_been_typed(conn, assignment, still_wait):
            return None
        composed = _compose(conn, task, assignment, bots, more, room)
    except Exception as exc:  # a delivery never fails for its history
        line = f"## An earlier bot held this task; its history could not be read. {more}"
        facts = {"state": "unread", "reason": type(exc).__name__}
        why = "the task's history could not be read"
    else:
        if composed is not None:
            return composed
        line = f"## An earlier bot held this task; its history has no room here. {more}"
        facts = {"state": "no_room"}
        why = f"your words{' and the notes' if noted else ''} leave no room for the task's history"
    fits = len(line.encode("utf-8")) <= room
    facts["note"] = why + (", so one line names the command that shows it" if fits else "")
    return History(f"\n\n{line}" if fits else "", facts)


def on_record(conn: sqlite3.Connection, message_id: str, *, words: str) -> History | None:
    """What stands under ``words`` in a message on record, so that a repeated request never carries a newer history."""
    row = conn.execute("SELECT body FROM communications WHERE msg_id = ? AND privacy = 'full' AND NOT truncated",
                       (message_id,)).fetchone()
    first = cap_body(words).body  # the record keeps the words without what colours a terminal
    if row is None or not row[0] or not row[0].startswith(f"{first}\n\n## "):
        return None
    under_them = row[0][len(first):]
    rest = delivery_notes.after(under_them)
    if not rest:
        return History(under_them, None)
    told = ", with the task's history" if rest.startswith(f"\n\n{HEADING}\n") else ""
    return History(under_them, {"state": "as_first_recorded", "note": f"the message is the one first recorded{told}"})


def _written(text: str) -> str:
    """A recorded text as the history types it: on one line, with the signs above written their other way."""
    line = _SHOWN_NOWHERE.sub(lambda found: f"\\u{ord(found[0]):04x}" if found[0] < "\U00010000" else
                              f"\\U{ord(found[0]):08x}", visible(" ".join(text.split())))
    return _MARKS.sub(lambda found: f"({found[0][1:]}", line.translate(_QUOTE_SIGNS))


def _compose(conn, task, assignment, bots, more, room) -> History | None:
    """Newest report first, until the next one does not fit. None when not even the request does."""
    from .commands.task_read import _names, _recorded_clock, _reported, _who

    cut = 0

    def quoted(text: str, most: int) -> str:
        nonlocal cut
        whole = _written(text)
        cut += len(whole) > most
        return f'"{shortened(whole, most)}"'

    def who(uid) -> str:
        return _written(names(uid))

    def said(event, most: int) -> str:
        text, state = words_of(event)
        return f"({state})" if text is None else quoted(text, most)

    moved = next((one.terminal_event for one in task.assignments if one.terminal_event is not None
                  and one.terminal_event.successor_id == assignment.assignment_id), None)
    reports = sorted((event for event in task.history if _reported(event) and event.event in _KINDS
                      and event.ingest_seq < assignment.ingest_seq), key=lambda event: event.ingest_seq, reverse=True)
    spoken = (*reports, *filter(None, [moved]))
    names = _who(_names(conn, {event.actor_uid for event in spoken if event.actor_uid}, bots))
    clock, total = _recorded_clock(), len(reports)
    lines = [HEADING, f"Task: {quoted(task.title, TITLE)}"]
    asked = bool(task.body and task.body.strip())
    # A task's row does not say whether its text was kept private or never given: the oldest words beside it tell.
    private = not asked and bool(spoken) and words_of(min(spoken, key=lambda event: event.ingest_seq))[1] == "withheld"
    if asked or private:
        lines.append(f"First asked: {quoted(task.body, ASKED) if asked else 'not on record'}")
    if moved is not None:
        lines.append(f"Handed over {clock(moved.occurred_at)} by {who(moved.actor_uid)}: {said(moved, REASON)}")

    def ending(older: int, links: int) -> str:
        left = [f"{count} {word}{'' if count == 1 else 's'}"
                for count, word in ((older, "older report"), (links, "link")) if count]
        return (f"Left out: {', '.join(left)}. " if left else "") + more

    def fits(*added: str) -> bool:
        text = "\n".join((*lines, *added))
        return len(text) <= LIMIT and len(text.encode("utf-8")) <= room

    if not fits(ending(total, 0)):
        return None
    shown = links_left = 0
    for event in reports:
        number, before = total - shown, cut
        report = (f"Report {number} of {total}, {clock(event.occurred_at)}, {who(event.actor_uid)}, "
                  f"{_KINDS[event.event]}: {said(event, WORDS)}")
        found = _result(conn, event)["links"]
        recorded = [url for url in dict.fromkeys(
            (found["pr_url"], *(found["artifacts"] or ()), *(found["issues"] or ()))) if url]
        # Only web addresses go along, each as recorded. Only the newest report goes in without one that has no room.
        links = [url for url in recorded if url.lower().startswith(("http://", "https://")) and _written(url) == url]
        most = next((count for count in range(len(links), -1, -1 if not shown else -len(links) - 1)
                     if fits(" ".join((report, *links[:count])),
                             ending(number - 1, links_left + len(recorded) - count))), None)
        if most is None:
            cut = before
            break
        lines.append(" ".join((report, *links[:most])))
        shown, links_left = shown + 1, links_left + len(recorded) - most
    lines.append(ending(total - shown, links_left))
    facts = {"state": "included", "reports": shown, "reports_left_out": total - shown, "links_left_out": links_left,
             "texts_cut": cut}
    least = "its request" if asked else "its title (the request is withheld)" if private else "its title"
    note = _note(total, least, **facts)
    return History("\n\n" + "\n".join(lines), {**facts, "note": note})


def _note(total: int, least: str, *, state, reports, reports_left_out, links_left_out, texts_cut) -> str:
    if not total:
        told = f"{least}, no reports"
    elif not reports:
        told = f"{least}, without the {'earlier report' if total == 1 else f'{total} earlier reports'}"
    elif not reports_left_out:
        told = f"{total} earlier report{'' if total == 1 else 's'}"
    else:
        told = f"the newest {f'{reports} ' if reports != 1 else ''}of {total} earlier reports"
    if links_left_out:
        told += f", without {links_left_out} link{'' if links_left_out == 1 else 's'}"
    return f"the task's history went along: {told}" + (", long texts cut" if texts_cut else "")
