"""``task permission approve`` and ``decline`` as a person types them: which request, all of it, and the yes.

The command (``task_permissions``) keeps every check: who may decide, and that the decision holds for exactly
what was shown. This module only writes to the terminal that ``host_owner._terminal`` opened, and reads from it.
Everything a team wrote is shown whole, on lines that are marked as the team's.
"""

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
_ENDED = "It belongs to work that has ended or moved on, so nobody can approve it."
#: Letters and marks that draw nothing, or a blank, beside the ones their Unicode category names.
_UNSEEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]")
_UNSEEN_KINDS = ("Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp", "Zs")


def _seen(text):
    """``text`` on one line, with each character that draws nothing, a blank or something of its own written out."""
    return "".join(ascii(char)[1:-1] if char != " " and (unicodedata.category(char) in _UNSEEN_KINDS or _UNSEEN.match(char))
                   else char for char in visible(text))


def _columns(terminal):
    try:
        return os.get_terminal_size(terminal.fileno()).columns or 80
    except (OSError, ValueError):  # a synthetic terminal, or one that does not say
        return 80


def _quoted(terminal, text, indent="    "):
    """The team's words, whole. Every line on the screen has the mark, also where a long one is broken here
    and not by the terminal, so no line of theirs can pass for one of ours."""
    mark, columns = indent + "> ", _columns(terminal)
    for line in map(_seen, text.split("\n")):
        room = max(20, columns - len(mark) - 1)
        pieces = textwrap.wrap(line, room if line.isascii() else room // 2,  # some letters take two columns
                               drop_whitespace=False, replace_whitespace=False, break_on_hyphens=False)
        for piece in pieces or [""]:
            terminal.write(f"{mark}{piece}\n")


def _part(terminal, name, text):
    terminal.write(f"  {name}\n")
    _quoted(terminal, text)


def _bot(alias):
    return visible(alias.rpartition("/")[2])


def choose(terminal, verb, fleet, rows, more, unread):
    """The request a person means: the only one there is, or the one whose number they type."""
    missing = ("Some requests could not be read, so more may be waiting." if unread else
               "More requests are waiting than are listed." if more else None)
    open_rows = [row for row in rows if row["open"]]
    can = open_rows if verb == "approve" else rows
    if not can:
        said = [f"No request is waiting in the team {fleet}."] if not rows else [
            f"No request in the team {fleet} can be approved.",
            f"{len(rows)} can only be declined: the work has ended or moved on."]
        raise CommandFailure("not_found", " ".join([*said, *([missing] if missing else [])]))
    if missing:
        terminal.write(missing + "\n")
    if len(can) == 1:
        return can[0]["permission_id"]
    terminal.write(f"{len(can)} requests are waiting in the team {fleet}. Lines marked > are the team's own words.\n\n")
    for number, row in enumerate(can, 1):
        ended = "" if row["open"] else " (the work has ended or moved on)"
        terminal.write(f"  {number}. {row['asked_by']} asks: may I {row['kind']}?{ended}\n")
        _quoted(terminal, row["target"], "     ")
        terminal.write("     for the task\n")
        _quoted(terminal, row["task_title"], "     ")
    try:
        drop_typed_ahead(terminal)
        terminal.write(f"\nWhich one do you want to {verb}? Type its number: ")
        terminal.flush()
        answer = terminal.readline(-1).strip()
    except (OSError, UnicodeDecodeError, KeyboardInterrupt):
        answer = ""
    if not re.fullmatch("[1-9][0-9]{0,3}", answer) or int(answer) > len(can):
        raise CommandFailure("conflict", "That is not one of the numbers, so nothing was decided.")
    return can[int(answer) - 1]["permission_id"]


def confirm(terminal, verb, fleet, permission, title, still_open):
    """Show the whole request and ask for the typed word. Returns only when it was typed. ``title`` is None and
    ``still_open`` false when its task could not be read; then it can only be declined."""
    if permission.state != "pending":
        raise CommandFailure("conflict", f"This request does not wait any more. It was {permission.state} by "
                                         f"{visible(permission.decided_by.alias)}.")
    if verb == "approve" and not still_open:
        raise CommandFailure("conflict", f"{_ENDED} It can only be declined.")
    scope, bot = permission.scope, _bot(permission.requester.alias)
    terminal.write(f"\n{bot}, a bot of the team {fleet}, asks: may I {scope.action}?\n"
                   "Lines marked > are the team's own words, in full.\n\n")
    _part(terminal, f"What it wants to {scope.action}", scope.target)
    if not scope.target.isascii():
        _part(terminal, "The same with every unusual letter written out", ascii(scope.target)[1:-1])
    _part(terminal, "Limits", scope.constraints)
    _part(terminal, "Why", permission.reason)
    if title is None:
        terminal.write("  Its task could not be read.\n")
    else:
        _part(terminal, "For the task", title)
    terminal.write(f"  Request {permission.permission_id}, task {permission.task_id}\n\n")
    if verb == "approve":
        terminal.write("A yes is for exactly this. It does nothing by itself: the bot goes on with it.\n")
    try:
        approve(terminal, verb.upper())
    except (CommandFailure, UnicodeDecodeError, KeyboardInterrupt) as exc:
        raise CommandFailure("conflict", f"You did not type {verb.upper()}, so nothing was decided.") from exc


def say_how_to_repeat(terminal, verb, fleet, permission, *, reason, request_id):
    """Before anything is recorded: the call that gives the same answer again, never a second one."""
    again = shlex.join(["claudlobby", "--fleet", fleet, "task", "permission", verb, permission.permission_id,
                        "--scope-sha256", permission.scope.digest, "--reason", reason, "--request-id", request_id])
    terminal.write(f"\nRecording your answer. If no result shows, run this. It never decides twice:\n  {again}\n\n")


def outcome(permission, notification):
    """What a person reads once the decision is recorded."""
    bot, done = _bot(permission.requester.alias), permission.state.capitalize()
    return {"received": f"{done}. {bot} has your answer.",
            "failed": f"{done}, and recorded. The message about it did not reach {bot} whole. "
                      "Write to the team if it does not go on."}.get(notification, f"{done}, and recorded. Nothing confirms yet that {bot} got the message about it. "
                                "Write to the team if it does not go on.")
