"""A bot's question to a person as a stored record: what waits, the answer, and who took one back.

The question is its ``escalated`` task event, and that event's ID is the question's ID. An answer or a
withdrawal is a system event of this owner that names it, proven by its own request receipt as approvals are
(``task_permissions.proven_intent``). A state is worked out at each read and never stored. An answer approves
nothing: merge, deploy, spend and delete ask for a permission of their own.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
import time

from .plain_words import ACTS_ON_SCREEN
from .plane.ids import ID_PATTERNS
from .request_receipts import locked_request, semantic_digest
from .task_operations import (TaskActor, TaskConflictError, TaskOperationContext, TaskOperationUnavailableError,
                              _commit, _existing, _identities, _locked_task, _own_fleet, _prepare, _raw,
                              _read_snapshot, _reader, _replayed)
from .task_permissions import proven_intent
from .task_queries import (TaskEscalation, TaskNotFoundError, TaskQueryError, show_assignment,
                           task_escalations_from_snapshot)
from .task_state import TaskSnapshot, TaskStateError, _rows, read_tasks


EMITTER = "claudlobby.task-questions.v1"
ANSWER_BYTES = 4000
#: How long a write waits for a task that something else is changing.
_BUSY_WAIT_S = 2.0
_REF = "question:"
#: What ends a question: the state it leaves, and the operation whose receipt proves it.
_ENDS = {"question_answered": ("answered", "task.question.answer"),
         "question_withdrawn": ("withdrawn", "task.question.withdraw")}
#: Who can end a question: a person, or a bot of its team. An alias never goes to somebody else, so a bot that has
#: left is still among them. ';' comes after ':' and '0' after '/': each half is one stretch of the aliases' index.
_WHO_CAN_END = (
    "SELECT uid FROM identity_registry WHERE kind='actor' AND alias>='human:' AND alias<'human;'"
    " UNION ALL SELECT a.uid FROM identity_registry f JOIN identity_registry a ON a.kind='actor'"
    " AND a.alias>='bot:' || f.alias || '/' AND a.alias<'bot:' || f.alias || '0' WHERE f.uid=:fleet")
#: How many choices a question can offer, and how long a choice's name and its line may be, in characters.
FEWEST_CHOICES, MOST_CHOICES = 2, 4
CHOICE_NAME, CHOICE_LINE = 40, 120
_CLOSED = {"withdrawn": "This question was taken back, so it needs no answer.",
           "task_ended": "The task has ended, so this question needs no answer.",
           "passed": "The task moved on, so this question no longer waits."}


@dataclass(frozen=True)
class QuestionEnd:
    """The first proven answer to a question, or its withdrawal."""
    state: str
    request_id: str
    by: TaskActor
    at: str
    text: str | None = None
    withheld: bool = False
    grant: str | None = None  # the permission it was given under; None for one given at the computer itself


@dataclass(frozen=True)
class Choice:
    """One of the ways a question offers: what a button says, a line about it, and whether the asker would take it."""
    name: str
    line: str | None = None
    recommended: bool = False


@dataclass(frozen=True)
class Question:
    question_id: str
    task_id: str
    asked_at: str
    asker: TaskActor | None  # who asked, by the receipt; None when nothing here proves it
    question: str | None
    state: str  # waiting | answered | withdrawn | task_ended | passed
    end: QuestionEnd | None = None
    task_open: bool = True
    choices: tuple[Choice, ...] = ()  # what it offers to choose from; the person can always answer in their own words


@dataclass(frozen=True)
class QuestionResult:
    question: Question
    replayed: bool


class TaskBusyError(TaskOperationUnavailableError):
    """Something else is changing the task, and nothing was recorded."""


class QuestionClosedError(TaskConflictError):
    """The question waits for nobody any more; ``question`` says what became of it."""

    def __init__(self, question: Question):
        self.question = question
        super().__init__(f"This question was answered already, by {question.end.by.alias}."
                         if question.state == "answered" else _CLOSED[question.state])


def _one_line(text, most, what) -> str:
    """``text`` as one plain line of at most ``most`` characters, or a refusal that says what to change."""
    if not isinstance(text, str) or not text.strip():
        raise TaskQueryError(f"{what} is empty")
    text = text.strip()
    if len(text) > most:
        raise TaskQueryError(f"{what} is too long: {len(text)} characters, and {most} is the most")
    if ACTS_ON_SCREEN.search(text):
        raise TaskQueryError(f"{what} has to be one plain line: take out the new line, the tab or the control character")
    return text


def question_choices(given, recommended=None) -> tuple[Choice, ...]:
    """The choices of a question from what its asker gave: each a name, or a name and one line about it, and the
    number of the one the asker would take, counted from 1. Nothing given is no choices. Refuses with what to change."""
    given = list(given or ())
    if not given:
        if recommended is not None:
            raise TaskQueryError("--recommended names one of the choices, and this question has none")
        return ()
    if not FEWEST_CHOICES <= len(given) <= MOST_CHOICES:
        raise TaskQueryError(f"a question offers {FEWEST_CHOICES} to {MOST_CHOICES} choices, and this one has {len(given)}. "
                             "The person can always answer in their own words, so leave out what is no real choice")
    if recommended is not None and not (type(recommended) is int and 1 <= recommended <= len(given)):
        raise TaskQueryError(f"--recommended is the number of one of the {len(given)} choices, counted from 1")
    choices = []
    for number, parts in enumerate(given, 1):
        parts = [parts] if isinstance(parts, str) else list(parts)
        if not 1 <= len(parts) <= 2:
            raise TaskQueryError(f"choice {number} takes its name and, if there is one, a single line about it")
        choices.append(Choice(_one_line(parts[0], CHOICE_NAME, f"the name of choice {number}"),
                              _one_line(parts[1], CHOICE_LINE, f"the line of choice {number}") if len(parts) == 2 else None,
                              number == recommended))
    if len({choice.name.casefold() for choice in choices}) != len(choices):
        raise TaskQueryError("two choices have the same name")
    return tuple(choices)


def choices_text(choices) -> str | None:
    """The choices as the record keeps them, compact JSON text, or None for none. Only what reads back as the same
    choices is written."""
    if not choices:
        return None
    text = json.dumps([{"name": one.name, **({"line": one.line} if one.line is not None else {}),
                        **({"recommended": True} if one.recommended else {})} for one in choices],
                      ensure_ascii=False, separators=(",", ":"))
    if read_choices(text) != tuple(choices):
        raise TaskQueryError("a question's choices have to come from question_choices")
    return text


def read_choices(text) -> tuple[Choice, ...]:
    """The choices that a record holds. None for a question without any, and for what can't be read as choices: such
    a question is answered in the person's own words, as every question can be."""
    try:
        found = json.loads(text) if isinstance(text, str) else None
        if not isinstance(found, list):
            return ()
        json.dumps(found, ensure_ascii=False).encode("utf-8")  # half a sign (a lone surrogate) can't be shown
        return question_choices([[one["name"], *([one["line"]] if one.get("line") is not None else [])] for one in found],
                                next((number for number, one in enumerate(found, 1) if one.get("recommended") is True), None))
    except (TaskQueryError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return ()


def choices_data(choices) -> list | None:
    """The choices as every read gives them, or None for none."""
    return [{"name": one.name, "line": one.line, "recommended": one.recommended} for one in choices] or None


def choice_words(question: Question, number, added=None) -> str:
    """The words of an answer that takes choice ``number`` of ``question``, counted from 1: its name, and on a new
    line what the person ``added``. A press on a choice in the workspace sends the same words."""
    if not question.choices:
        raise TaskQueryError("This question has no choices. Answer it in your own words, with --text.")
    if not (type(number) is int and 1 <= number <= len(question.choices)):
        raise TaskQueryError(f"--choice is the number of one of this question's {len(question.choices)} choices, "
                             "counted from 1.")
    name = question.choices[number - 1].name
    return name if added is None else f"{name}\n{added}"


def chosen(question: Question) -> str | None:
    """The name of the choice that the answer took: the one its first line is. None for an answer in the person's own
    words, and where no words are kept."""
    words = question.end.text if question.end is not None and question.state == "answered" else None
    first = words.split("\n", 1)[0].strip() if isinstance(words, str) else None
    return next((one.name for one in question.choices if one.name == first), None)


def _offered(row) -> tuple[Choice, ...]:
    """The choices on a question's own event. A detail that can't be read has none."""
    try:
        detail = json.loads(row["detail"] or "{}")
    except (ValueError, RecursionError):  # the second: nested too deep to parse
        return ()
    return read_choices(detail.get("choices")) if isinstance(detail, dict) else ()


def offered_choices(conn, question_ids) -> dict:
    """What each of these questions offers to choose from, by its ID. Proves nothing about who asked."""
    return {row["event_id"]: _offered(row) for row in _rows(
        conn, "SELECT event_id, detail FROM events WHERE event_id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(question_ids)),))}


def _end(conn, root, row, question_id) -> QuestionEnd | None:
    """What ``row`` records about the question, or None when nothing proves it, so an invented event ends
    nothing. Raises when its proof is damaged or does not agree with it."""
    try:
        data = json.loads(row["detail"] or "{}")
    except ValueError as exc:
        if row["detail_truncated"]:  # nothing this owner writes is that long
            return None
        raise TaskConflictError("what was recorded about this question cannot be read") from exc
    state, operation = _ENDS.get(row["event"], (None, None))
    if state is None or not isinstance(data, dict):
        return None
    intent = proven_intent(root, conn, row, data.get("operation_request_id"), operation,
                           caller_uid=row["subject_uid"])
    if intent is False:
        return None
    if intent is None or data.get("question_id") != question_id:
        raise TaskConflictError("what was recorded about this question cannot be proven")
    return QuestionEnd(state, data["operation_request_id"], TaskActor(row["subject_uid"], row["subject_alias"]),
                       row["occurred_at"], data.get("text"), bool(data.get("withheld")), data.get("grant"))


def question_ends(conn: sqlite3.Connection, question_ids, *, root, fleet_uid) -> tuple[dict, set]:
    """How each of these questions ended, by its ID, and the IDs of those where that cannot be read.

    Looked up by the order of recording and not by time, since a computer's clock can step back. No index leads to a
    question's own answers, so this goes through what those who can end one did since it was asked, and through
    nobody else's events."""
    ids = list(question_ids)
    if not ids:
        return {}, set()
    ends, unread = {}, set()
    for row in _rows(conn, "SELECT * FROM events INDEXED BY idx_events_subject WHERE kind='system'"
                           f" AND subject_uid IN ({_WHO_CAN_END}) AND emitter=:emitter AND fleet_uid=:fleet"
                           " AND source_ref IN (SELECT :ref || value FROM json_each(:ids))"
                           " AND ingest_seq > (SELECT MIN(ingest_seq) FROM events"
                           "  WHERE event_id IN (SELECT value FROM json_each(:ids))) ORDER BY ingest_seq",
                     dict(emitter=EMITTER, fleet=fleet_uid, ref=_REF, ids=json.dumps(ids))):
        question_id = row["source_ref"].removeprefix(_REF)
        if question_id in ends:
            continue
        try:
            end = _end(conn, root, row, question_id)
        except (TaskQueryError, RecursionError):  # the second: nested too deep to parse
            unread.add(question_id)
            continue
        if end is not None:
            ends[question_id] = end
    return ends, unread - ends.keys()


def waiting_questions(conn, snapshot: TaskSnapshot, *, root) -> tuple[tuple[TaskEscalation, ...], set]:
    """The questions in ``snapshot`` that wait for a person, oldest first, and the IDs of those about which
    something is on record that cannot be read. Such a one still counts as waiting: to ask twice is better
    than to lose a question."""
    raised = task_escalations_from_snapshot(snapshot).items
    ends, unread = question_ends(conn, [item.event_id for item in raised], root=root, fleet_uid=snapshot.fleet_uid)
    return tuple(item for item in raised if item.event_id not in ends), unread


def _asker(conn, root, row) -> TaskActor | None:
    """Who asked, from the receipt of the ``task escalate`` request; the event itself holds only the name the
    asker gave. None when nothing here proves the question."""
    ref = row["source_ref"]
    if not isinstance(ref, str) or not ref.startswith("request:"):
        return None
    try:
        intent = proven_intent(root, conn, row, ref.removeprefix("request:"), "task.escalate")
    except TaskOperationUnavailableError:
        raise
    except TaskQueryError:
        return None
    if not intent:
        return None
    name = conn.execute("SELECT alias FROM identity_registry WHERE kind='actor' AND uid=?",
                        (intent.caller_uid,)).fetchone()
    return TaskActor(intent.caller_uid, name[0]) if name else None


def answer_fields(conn, question_ids, unread, *, root) -> dict:
    """What a list says about answering each of these waiting questions, by its ID: who asked it, proven, and why
    nobody can answer it. ``unread`` are those ``waiting_questions`` named."""
    ids, found, offered = list(question_ids), {}, {}
    for row in _rows(conn, "SELECT * FROM events WHERE event_id IN (SELECT value FROM json_each(?))",
                     (json.dumps(ids),)):
        offered[row["event_id"]] = _offered(row)
        try:
            found[row["event_id"]] = _asker(conn, root, row)
        except TaskQueryError:
            pass
    return {item: {"question_id": item, "asker_uid": (who := found.get(item)) and who.uid,
                   "asker_alias": who and who.alias, "choices": choices_data(offered.get(item, ())),
                   "cannot_answer": "not_proven" if who is None or item in unread else None} for item in ids}


def read_question(conn, question_id, *, root, host_uid, fleet_uid) -> Question:
    if not isinstance(question_id, str) or not re.fullmatch(ID_PATTERNS["event"], question_id):
        raise TaskQueryError("a question is named by its event ID, as fleet inbox lists it")
    found = read_questions(conn, [question_id], root=root, host_uid=host_uid, fleet_uid=fleet_uid)[question_id]
    if isinstance(found, TaskQueryError):
        raise found
    return found


def read_questions(conn, question_ids, *, root, host_uid, fleet_uid) -> dict[str, Question | TaskQueryError]:
    """Each of these questions by its ID, or why it can't be read, so one damaged task hides no other. The records
    are gone through once for all of them."""
    found, rows, tasks = dict.fromkeys(question_ids), {}, {}
    # It starts at the IDs (CROSS JOIN keeps that order) and seeks each event by the index of `event_id`, which SQLite
    # named itself. Left to choose, SQLite goes by what it knows of the record's size. That can be missing, or be the
    # size of its first few events, and then it went through every task event, or every event.
    for row in _rows(conn, "SELECT e.* FROM json_each(?) j"
                           " CROSS JOIN events e INDEXED BY sqlite_autoindex_events_2 ON e.event_id = j.value"
                           " WHERE e.kind='task' AND e.event='escalated' AND e.host_uid=? AND e.fleet_uid=?",
                     (json.dumps(list(found)), host_uid, fleet_uid)):
        rows[row["event_id"]] = row
        try:
            tasks[row["event_id"]] = row["work_item_id"] or show_assignment(
                conn, row["assignment_id"], fleet_uid=fleet_uid).task.task_id
        except (TaskQueryError, TaskStateError) as exc:
            found[row["event_id"]] = _unreadable(exc)
    snapshot = read_tasks(conn, fleet_uid=fleet_uid, task_ids=set(tasks.values()))
    waiting = {item.event_id for item in task_escalations_from_snapshot(snapshot).items}
    ends, unread = question_ends(conn, tasks, root=root, fleet_uid=fleet_uid)
    for question_id in found:
        task = snapshot.get(tasks.get(question_id))
        if found[question_id] is None and task is None:
            found[question_id] = TaskNotFoundError("this team has no such question")
        elif question_id in unread:
            found[question_id] = TaskConflictError("What became of this question cannot be read.")
        elif found[question_id] is None:
            try:
                found[question_id] = _question(conn, root, rows[question_id], task.require_resolved(),
                                               ends.get(question_id), question_id in waiting)
            except (TaskQueryError, TaskStateError, sqlite3.IntegrityError) as exc:
                found[question_id] = _unreadable(exc)
    return found


def _unreadable(exc) -> TaskQueryError:
    return exc if isinstance(exc, TaskQueryError) else TaskConflictError("This question's task cannot be read.")


def _question(conn, root, row, task, end, waits) -> Question:
    state = end.state if end else "task_ended" if not task.open else "waiting" if waits else "passed"
    try:
        words = json.loads(row["detail"] or "{}").get("question")
    except (ValueError, AttributeError):
        words = None
    return Question(row["event_id"], task.task_id, row["occurred_at"], _asker(conn, root, row),
                    words if isinstance(words, str) else None, state, end, task.open, _offered(row))


_NOT_AN_ANSWER = {
    "empty": "The answer is empty.",
    "unreadable": "The answer is not readable text.",
    "too_long": "The answer is too long: {size:,} bytes, and {most:,} is the most.",
    "not_allowed_characters": "The answer holds a control character or one that turns the text's direction. "
                              "Take it out, or type the answer again."}


def answer_problem(text) -> str | None:
    """Why ``text`` can't be an answer, as a key of ``_NOT_AN_ANSWER``, or None when it can."""
    if not isinstance(text, str) or not text.strip():
        return "empty"
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError:
        return "unreadable"
    if size > ANSWER_BYTES:
        return "too_long"
    return "not_allowed_characters" if any(found[0] not in "\n\t" for found in ACTS_ON_SCREEN.finditer(text)) else None


def answer_words(text) -> str:
    """``text`` as an answer, or a refusal that says what to change. Never cut."""
    if problem := answer_problem(text):
        raise TaskQueryError(_NOT_AN_ANSWER[problem].format(
            size=len(text.encode("utf-8")) if problem == "too_long" else 0, most=ANSWER_BYTES))
    return text


def keeps_words(ctx: TaskOperationContext) -> bool:
    """Whether this team's records keep what is said. Raises when its setting cannot be read."""
    # Imported here: the pulse loads this module with no installed packages (plane-readers.py).
    from .plane.emit_api import capture_mode, load_capture_config

    return capture_mode(load_capture_config(ctx.root), ctx.context.fleet.name) == "full"


def _record(ctx, request_id, question_id, event, semantics, data, allow, admit_read):
    operation = _ENDS[event][1]

    def read(conn):
        return read_question(conn, question_id, root=ctx.root, host_uid=ctx.host_uid, fleet_uid=ctx.fleet_uid)

    with locked_request(ctx.root, ctx.fleet_uid, request_id) as store, _reader(ctx) as conn:
        held = store.load()
        semantic = held.intent.semantic_sha256 if held and held.intent.semantic_sha256 in semantics else semantics[0]
        previous = _existing(store, ctx, operation, semantic)
        with _read_snapshot(conn, admit_read):
            task_id = read(conn).task_id
        with _locked_task(store, task_id) as check:
            with _read_snapshot(conn, admit_read):
                if _replayed(store, previous, conn):
                    return QuestionResult(read(conn), True)
                question = read(conn)
                if question.state != "waiting":
                    raise QuestionClosedError(question)
                allow(question)
                _identities(ctx, conn, (ctx.caller,))
                raw = _raw(ctx, request_id, "system", dict(
                    event=event, subject_kind="actor", subject=ctx.caller.alias,
                    data=dict(data, question_id=question_id, task_id=task_id, operation_request_id=request_id)), previous)
                raw.update(emitter=EMITTER, source_ref=_REF + question_id)
                receipt = _prepare(store, ctx, operation, semantic, (raw,), task_id)
            _commit(store, ctx, conn, receipt, (raw,), check, admit_read=admit_read, read_task=False)
            with _read_snapshot(conn, admit_read):
                return QuestionResult(read(conn), False)


def _record_when_free(*args):
    """``_record``, waiting a moment for a task that something else is changing. Nothing is recorded before
    it holds the task, so trying again is safe."""
    until = time.monotonic() + _BUSY_WAIT_S
    while True:
        try:
            return _record(*args)
        except TaskConflictError as exc:
            if not isinstance(exc.__cause__, BlockingIOError):
                raise
            if time.monotonic() >= until:
                raise TaskBusyError(
                    "The task is being changed right now, so nothing was recorded. Try again in a moment.") from exc
        time.sleep(0.05)


def answer_question(ctx: TaskOperationContext, request_id: str, question_id: str, *, text: str,
                    keep_words: bool, grant: str | None = None, admit_read=None) -> QuestionResult:
    """Record an authenticated person's answer. The caller proves the person; a bot's context never can.

    With ``keep_words`` false the record and its receipt say that there is an answer and nothing of what it is.
    The setting can change between two tries, so a request is the same one in either form. ``grant`` names the
    permission of a person who answers from the website."""
    if ctx.caller_fleet_uid is not None or not re.fullmatch(r"human:[^\s:/]+", ctx.caller.alias):
        raise TaskConflictError("only a person can answer a question")
    answer_words(text)

    def allow(question):
        if question.asker is None:
            raise TaskConflictError("This question can't be answered: nothing on this computer proves which bot "
                                    "asked it. Send the bot a message instead.")

    semantics = [semantic_digest(dict(question_id=question_id, text=text)),
                 semantic_digest(dict(question_id=question_id, withheld=True))]
    return _record_when_free(ctx, request_id, question_id, "question_answered",
                             semantics if keep_words else semantics[::-1],
                             dict(text=text if keep_words else None, withheld=not keep_words,
                                  **({"grant": grant} if grant else {})), allow, admit_read)


def withdraw_question(ctx: TaskOperationContext, request_id: str, question_id: str) -> QuestionResult:
    """Take a question back: the bot that asked it, by its receipt, or the team's current lead."""
    _own_fleet(ctx)
    if ctx.caller_fleet_uid != ctx.fleet_uid or ctx.caller not in ctx.bots.values():
        raise TaskConflictError("only a bot of this team can take a question back")

    def allow(question):
        if (question.asker is None or ctx.caller.uid != question.asker.uid) and ctx.caller != ctx.bots.get(ctx.context.fleet.manager):
            raise TaskConflictError("only the bot that asked, or the team's lead, can take a question back")

    return _record_when_free(ctx, request_id, question_id, "question_withdrawn",
                             [semantic_digest(dict(question_id=question_id))], {}, allow, None)
