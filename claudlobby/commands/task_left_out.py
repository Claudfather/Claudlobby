"""``task question answer`` and ``task feedback`` typed by a person with the ID and the words alone.

The commands keep every check: who may do it, and what is recorded. This module finds what was left out, only where
one value is possible, and words what the person reads. With ``--json``, or away from a terminal, every value is
needed (``_task_write_parsers``).
"""

from contextlib import closing
import re
import shlex

from ..command_result import CommandFailure
from ..plain_words import ACTS_ON_SCREEN, visible

#: How many people one refusal names. It says how many more there are.
NAMED = 5

#: What is written out between ``$'`` and ``'``. bash 3.2, the one on a Mac, takes ``!`` behind a ``\'`` there for its history.
_WRITTEN_OUT = re.compile(ACTS_ON_SCREEN.pattern + r"|[\\'!]")


def _quoted(word):
    """``word`` as bash and zsh read it back. What would act on the terminal is written out. The person's text comes as
    ``--text=…`` in one word, since a word of its own that begins with ``-`` is taken for an option."""
    option, word = ("--text=", word[7:]) if word.startswith("--text=") else ("", word)
    if visible(word) != word:
        return option + "$'" + _WRITTEN_OUT.sub(
            lambda found: "".join(f"\\x{byte:02x}" for byte in found[0].encode(errors="surrogateescape")), word) + "'"
    quoted = shlex.quote(word)
    # zsh can take what stands behind a "=" in a bare word for the name of a program.
    return option + (f"'{word}'" if quoted == word and "=" in word else quoted)


def command(args, fleet, *words):
    """The whole command that does the same again: every value stands in it, the request ID too."""
    root = () if args.root is None else ("--root", str(args.root))
    return " ".join(_quoted(word) for word in ("claudlobby", *root, "--fleet", fleet, *words,
                                               "--request-id", args.request_id))


def recording(what, again):
    """Said before anything is recorded, so it is there too when the window closes."""
    return f"Recording your {what} If no result shows, run this. It never sends twice:\n  {again}"


def once_more(again):
    """Said where the end is uncertain."""
    return f"Run this once more. It never sends twice:\n  {again}"


def only_person(args, root, fleet):
    """The one person on record here, for a comment without ``--actor``. Which of several it is, is never guessed, and
    the computer's account says nothing about it. ``task_write.dispatch`` calls it before anything is recorded."""
    from ..operation_context import _valid_human_alias
    from ..plane.db import connect_ro, db_file
    from ..plane.schema_state import require_current_schema

    with closing(connect_ro(db_file(root))) as conn:
        require_current_schema(conn)
        people = [alias for (alias,) in map(tuple, conn.execute(
            "SELECT alias FROM identity_registry WHERE kind='actor' AND alias>='human:' AND alias<'human;' ORDER BY alias"))
            if _valid_human_alias(alias)]
    if len(people) == 1:
        return people[0]
    if not people:
        raise CommandFailure("invalid_argument", "Nobody is on record here as a person yet. Send the team a message once, "
                             "with claudlobby message send: that puts you on record. Nothing was recorded.")
    more = f" and {len(people) - NAMED} more" if len(people) > NAMED else ""
    given = () if args.expected_assignment is None else ("--expected-assignment", args.expected_assignment)
    again = command(args, fleet, "task", "feedback", args.task_id, f"--text={args.text}", *given, "--actor", "human:NAME")
    raise CommandFailure("invalid_argument", f"{len(people)} people are on record here: "
                         + ", ".join(map(visible, people[:NAMED])) + f"{more}. Nothing was recorded.",
                         hint=f"Run this with your name in place of NAME:\n  {again}")


def holder(ctx, task_id):
    """The task's assignment as it stands, None while no bot has the task, and a sentence that says whose it is or was.
    The command looks again under the task's lock, and refuses when it changed in between."""
    from ..application_questions import _bot_name
    from ..plane.db import connect_ro, db_file
    from ..plane.schema_state import require_current_schema
    from ..task_queries import show_task

    with closing(connect_ro(db_file(ctx.root))) as conn:
        conn.execute("BEGIN")
        require_current_schema(conn)
        task = show_task(conn, task_id, fleet_uid=ctx.fleet_uid).require_resolved()
        now, last = task.current_assignment, task.assignments[-1] if task.assignments else None
        bot = _bot_name(conn, (now or last).assignee_uid) if last else None
    if now:
        return now.assignment_id, f"{bot} has the task now."
    if task.open:
        return None, "Nobody has the task now" + (f"; {bot} had it last." if bot else ".")
    return None, "The task has ended" + (f"; {bot} had it last." if bot else ", and nobody had it.")


def comment_outcome(data, lead):
    """What a person reads once a comment is recorded, or may be."""
    told = data["notification"]
    if told == "received":
        return f"Your comment is saved, and {lead} has it. It reopens nothing: {lead} decides what comes next."
    if data["recording"] != "committed":
        return (f"Nothing proves that your comment was saved, and nothing was sent to {lead}. If you read this twice, write "
                "the comment anew.")
    if data.get("integrity_verdict") in ("truncated", "altered"):
        return f"Your comment is saved. It did not reach {lead} whole, and it is not sent again: write to {lead}."
    if told in ("failed", "pending", "not_attempted"):
        return f"Your comment is saved. It was not sent to {lead}, and it is not sent later: write to {lead}."
    return f"Your comment is saved. Nothing confirms yet that {lead} got it. Write to {lead} if the team does not go on."
