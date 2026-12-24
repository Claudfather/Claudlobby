"""``task permission approve`` and ``decline`` as a person types them: which request, all of it, and the yes.

The command (``task_permissions``) keeps every check: who may decide, and that the decision holds for exactly
what was shown. This module only writes to the terminal that ``host_owner._terminal`` opened, and reads from it.
What a team wrote is on lines that are marked as the team's. What it asks to do stands last, right above the
question, so that no length of the rest can take it off the screen.
"""

from datetime import datetime
import os
import re
import shlex
import textwrap
import unicodedata

from ..command_result import CommandFailure
from ..plain_words import visible
from .owner_terminal_consent import approve, drop_typed_ahead

#: The reason that is recorded when the person gives none. It says where, and never sounds like their words.
REASON = "Decided at the terminal on this computer."
#: Letters and marks that draw nothing, or a blank, beside the ones their Unicode category names.
_UNSEEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u2d7f\u3164\ufe00-\ufe0f\uffa0\ufffc\U00013441"
                     "\U00013442\U00016fe4\U0001bc9d\U0001d159\U000e0100-\U000e01ef]")
_UNSEEN_KINDS = ("Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp", "Zs")
#: Common in ordinary sentences, so they alone are no reason to show an explanation twice.
_COMMON = dict.fromkeys(map(ord, "–—‘’“”…"))
#: A text of more lines than this is shown with its line breaks written out, so it stays short enough to read.
MOST_LINES = 20
#: How much of a task's title, and in the list of a target, is shown. A title has no limit of its own.
SHORT = 300


def _seen(text):
    """``text`` on one line, with each character that draws nothing, a blank or something of its own written out."""
    return "".join(ascii(char)[1:-1] if char != " " and (unicodedata.category(char) in _UNSEEN_KINDS or _UNSEEN.match(char))
                   else char for char in visible(text))


def _spelled(text):
    """``text`` in plain letters only: a letter that looks like another one can't hide in it."""
    return visible(text.replace("\\", "\\\\")).encode("ascii", "backslashreplace").decode()


def _size(terminal):
    try:
        size = os.get_terminal_size(terminal.fileno())
    except (OSError, ValueError):  # a synthetic terminal, or one that does not say
        return 80, 24
    return size.columns or 80, size.lines or 24


def _write(terminal, lines):
    """All of ``lines``; when the window can't hold them and the question, the last thing said is how many."""
    columns, height = _size(terminal)
    rows = sum(max(1, -(-len(line) // columns)) for line in lines)  # a long line of ours takes several
    if rows >= height:
        lines = [*lines, f"That was {rows} lines and your window shows {height}: scroll up and read them from the top first."]
    terminal.write("\n".join(lines) + "\n")


def _start(text):
    """What fits in a list of a text, with everything written out that ``_seen`` writes out."""
    shown = _seen(text)
    return shown if len(shown) <= SHORT else shown[:SHORT] + "..."


def _quoted(columns, text, indent="    ", one_line=False):
    """The team's words as lines for the screen. Every one has the mark, also where a long one is broken here
    and not by the terminal, so no line of theirs can pass for one of ours."""
    mark = indent + "> "
    for line in map(_seen, [text] if one_line else text.split("\n")):
        room = columns - len(mark) - 1
        pieces = textwrap.wrap(line, max(1, room if line.isascii() else room // 2),  # some letters take two columns
                               drop_whitespace=False, replace_whitespace=False, break_on_hyphens=False)
        yield from (mark + piece for piece in pieces or [""])


def _part(columns, name, text, *, one_line=False, common=None):
    """One part of a request. It is there a second time, in plain letters, when a letter in it may not be the
    one it looks like."""
    one_line = one_line or text.count("\n") >= MOST_LINES
    yield f"  {name}" + (" (each line break is written as \\n)" if one_line and "\n" in text else "")
    yield from _quoted(columns, text, one_line=one_line)
    plain = text.translate(common or {})
    if not plain.isascii() or "\\" in plain:
        yield "  The same with every unusual letter written out"
        yield from _quoted(columns, _spelled(text))


def _bot(alias):
    return _seen(alias.rpartition("/")[2])


def _when(asked_at):
    return datetime.fromisoformat(asked_at).astimezone().strftime("%Y-%m-%d %H:%M")


def choose(terminal, verb, fleet, rows, more, unread):
    """The request a person means: the only one there is, or the one whose number they type."""
    missing = ("Some requests could not be read, so more may be waiting." if unread else
               "More requests are waiting than are listed." if more else None)
    can = [row for row in rows if row["open"]] if verb == "approve" else rows
    ended = len(rows) - len(can)
    only_declined = f"{ended} {'more ' if can else ''}can only be declined: the work has ended or moved on."
    if not can:
        said = [f"No request in the team {fleet} can be approved.", only_declined] if rows else [
            f"No request is waiting in the team {fleet}."]
        raise CommandFailure("not_found", " ".join([*said, *([missing] if missing else [])]))
    for line in (missing, only_declined if ended else None):
        if line:
            terminal.write(line + "\n")
    if len(can) == 1:
        return can[0]
    columns, _ = _size(terminal)
    lines, known = [f"{len(can)} requests are waiting in the team {fleet}. Lines marked > are the team's own words.", ""], {}
    for number, row in enumerate(can, 1):
        moved_on = "" if row["open"] else " (the work has ended or moved on)"
        lines.append(f"  {number}. {_seen(row['asked_by'])} asks: may I {row['kind']}?{moved_on} Asked {_when(row['asked_at'])}")
        lines.extend(_quoted(columns, _start(row["target"]), "     "))
        lines.append("     for the task")
        lines.extend(_quoted(columns, _start(row["task_title"]), "     "))
        twin = known.setdefault((row["kind"], row["target"], row["task_title"]), number)
        if twin != number:
            lines.append(f"     This looks the same as {twin}. Their limits or reasons may differ.")
    _write(terminal, [*lines, ""])
    try:
        drop_typed_ahead(terminal)
        terminal.write(f"Which one do you want to {verb}? You see it in full first. Type its number: ")
        terminal.flush()
        answer = terminal.readline(-1).strip()
    except (OSError, UnicodeDecodeError, KeyboardInterrupt):
        answer = ""
    if not re.fullmatch("[1-9][0-9]{0,3}", answer) or int(answer) > len(can):
        raise CommandFailure("conflict", "That is not one of the numbers, so nothing was decided.")
    return can[int(answer) - 1]


def confirm(terminal, verb, fleet, permission, *, title, still_open, asked_at):
    """Show the whole request and ask for the typed word. Returns only when it was typed. ``title`` and
    ``still_open`` are None when its task could not be read; then it can only be declined."""
    if permission.state != "pending":
        by = getattr(permission.decided_by, "alias", None) or "somebody"
        raise CommandFailure("conflict", f"This request does not wait any more. It was {permission.state} by {_seen(by)}.")
    if verb == "approve" and not still_open:
        raise CommandFailure("conflict", ("Its task could not be read, so nobody can approve it."
                                          if still_open is None else
                                          "It belongs to work that has ended or moved on, so nobody can approve it.")
                             + " It can only be declined.")
    scope, bot = permission.scope, _bot(permission.requester.alias)
    columns, _ = _size(terminal)
    asked = "" if asked_at is None else f"Asked {_when(asked_at)}. "
    lines = [
        "", f"{bot}, a bot of the team {fleet}, needs your answer. Lines marked > are the team's own words.", "",
        *(["  Its task could not be read."] if title is None else
          _part(columns, "For the task" + (f", the first {SHORT} characters" if len(title) > SHORT else ""),
                title[:SHORT], common=_COMMON)),
        *_part(columns, "Why", permission.reason, common=_COMMON),
        *_part(columns, "Limits", scope.constraints),
        *_part(columns, f"What it wants to {scope.action}", scope.target, one_line=True),
        f"  {asked}Request {permission.permission_id}, task {permission.task_id}", "",
        f"{bot} asks: may I {scope.action} this?"]
    if verb == "approve":
        lines.append("A yes is for exactly this. It does nothing by itself: the bot goes on with it.")
    _write(terminal, lines)
    try:
        approve(terminal, verb.upper())
    except (CommandFailure, UnicodeDecodeError, KeyboardInterrupt) as exc:
        gone = isinstance(exc.__cause__, OSError)
        raise CommandFailure("conflict", "The terminal closed before an answer, so nothing was decided." if gone else
                             f"You did not type {verb.upper()}, so nothing was decided.") from exc


def say_how_to_repeat(terminal, verb, fleet, permission, *, reason, request_id):
    """Before anything is recorded: the call that gives the same answer again, never a second one."""
    again = shlex.join(["claudlobby", "--fleet", fleet, "task", "permission", verb, permission.permission_id,
                        "--scope-sha256", permission.scope.digest, "--reason", reason, "--request-id", request_id])
    terminal.write(f"\nRecording your answer. If no result shows, run this. It never decides twice:\n  {again}\n\n")


def outcome(permission, notification):
    """What a person reads once the decision is recorded."""
    bot, done = _bot(permission.requester.alias), permission.state.capitalize()
    if notification == "received":
        return f"{done}. {bot} has your answer."
    return (f"{done}, and recorded. " + (f"The message about it did not reach {bot} whole." if notification == "failed"
                                         else f"Nothing confirms yet that {bot} got the message about it.")
            + " Write to the team if it does not go on.")
