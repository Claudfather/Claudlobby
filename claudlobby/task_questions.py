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
from .plane.emit_api import capture_mode, load_capture_config
from .plane.ids import ID_PATTERNS
from .request_receipts import locked_request, semantic_digest
from .task_operations import (TaskActor, TaskConflictError, TaskOperationContext, TaskOperationUnavailableError,
                              _commit, _existing, _identities, _locked_task, _own_fleet, _prepare, _raw,
                              _read_snapshot, _reader, _replayed)
from .task_permissions import proven_intent
from .task_queries import (TaskEscalation, TaskNotFoundError, TaskQueryError, show_assignment,
                           task_escalations_from_snapshot)
from .task_state import TaskSnapshot, _rows, read_tasks


EMITTER = "claudlobby.task-questions.v1"
ANSWER_BYTES = 4000
#: How long a write waits for a task that something else is changing.
_BUSY_WAIT_S = 2.0
_REF = "question:"
#: What ends a question: the state it leaves, and the operation whose receipt proves it.
_ENDS = {"question_answered": ("answered", "task.question.answer"),
         "question_withdrawn": ("withdrawn", "task.question.withdraw")}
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


@dataclass(frozen=True)
class QuestionResult:
    question: Question
    replayed: bool


class QuestionClosedError(TaskConflictError):
    """The question waits for nobody any more; ``question`` says what became of it."""

    def __init__(self, question: Question):
        self.question = question
        super().__init__(f"This question was answered already, by {question.end.by.alias}."
                         if question.state == "answered" else _CLOSED[question.state])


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
                       row["occurred_at"], data.get("text"), bool(data.get("withheld")))


def question_ends(conn: sqlite3.Connection, question_ids, *, root, fleet_uid) -> tuple[dict, set]:
    """How each of these questions ended, by its ID, and the IDs of those where that cannot be read.

    Looked up by the order of recording and not by time, since a computer's clock can step back."""
    ids = list(question_ids)
    if not ids:
        return {}, set()
    ends, unread = {}, set()
    for row in _rows(conn, "SELECT * FROM events WHERE kind='system' AND emitter=? AND fleet_uid=?"
                           " AND source_ref IN (SELECT ? || value FROM json_each(?))"
                           " AND ingest_seq > (SELECT MIN(ingest_seq) FROM events"
                           "  WHERE event_id IN (SELECT value FROM json_each(?))) ORDER BY ingest_seq",
                     (EMITTER, fleet_uid, _REF, json.dumps(ids), json.dumps(ids))):
        question_id = row["source_ref"].removeprefix(_REF)
        if question_id in ends:
            continue
        try:
            end = _end(conn, root, row, question_id)
        except TaskQueryError:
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
    ids, found = list(question_ids), {}
    for row in _rows(conn, "SELECT * FROM events WHERE event_id IN (SELECT value FROM json_each(?))",
                     (json.dumps(ids),)):
        try:
            found[row["event_id"]] = _asker(conn, root, row)
        except TaskQueryError:
            pass
    return {item: {"question_id": item, "asker_uid": (who := found.get(item)) and who.uid,
                   "asker_alias": who and who.alias,
                   "cannot_answer": "not_proven" if who is None or item in unread else None} for item in ids}


def read_question(conn, question_id, *, root, host_uid, fleet_uid) -> Question:
    if not isinstance(question_id, str) or not re.fullmatch(ID_PATTERNS["event"], question_id):
        raise TaskQueryError("a question is named by its event ID, as fleet inbox lists it")
    row = next(iter(_rows(conn, "SELECT * FROM events WHERE event_id=? AND kind='task' AND event='escalated'"
                                " AND host_uid=? AND fleet_uid=?", (question_id, host_uid, fleet_uid))), None)
    if row is None:
        raise TaskNotFoundError("this team has no such question")
    task_id = row["work_item_id"] or show_assignment(conn, row["assignment_id"], fleet_uid=fleet_uid).task.task_id
    snapshot = read_tasks(conn, fleet_uid=fleet_uid, task_ids=(task_id,))
    task = snapshot.get(task_id)
    if task is None:
        raise TaskNotFoundError("this team has no such question")
    task.require_resolved()
    ends, unread = question_ends(conn, [question_id], root=root, fleet_uid=fleet_uid)
    if unread:
        raise TaskConflictError("What became of this question cannot be read.")
    end = ends.get(question_id)
    state = (end.state if end else "task_ended" if not task.open else "waiting" if any(
        item.event_id == question_id for item in task_escalations_from_snapshot(snapshot).items) else "passed")
    try:
        words = json.loads(row["detail"] or "{}").get("question")
    except (ValueError, AttributeError):
        words = None
    return Question(question_id, task_id, row["occurred_at"], _asker(conn, root, row),
                    words if isinstance(words, str) else None, state, end, task.open)


def answer_words(text) -> str:
    """``text`` as an answer, or a refusal that says what to change. Never cut."""
    if not isinstance(text, str) or not text.strip():
        raise TaskQueryError("The answer is empty.")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError as exc:
        raise TaskQueryError("The answer is not readable text.") from exc
    if size > ANSWER_BYTES:
        raise TaskQueryError(f"The answer is too long: {size:,} bytes, and {ANSWER_BYTES:,} is the most.")
    if any(found[0] not in "\n\t" for found in ACTS_ON_SCREEN.finditer(text)):
        raise TaskQueryError("The answer holds a control character or one that turns the text's direction. "
                             "Take it out, or type the answer again.")
    return text


def keeps_words(ctx: TaskOperationContext) -> bool:
    """Whether this team's records keep what is said. Raises when its setting cannot be read."""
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
            _commit(store, ctx, conn, receipt, (raw,), check, admit_read=admit_read)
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
                raise TaskOperationUnavailableError(
                    "The task is being changed right now, so nothing was recorded. Try again in a moment.") from exc
        time.sleep(0.05)


def answer_question(ctx: TaskOperationContext, request_id: str, question_id: str, *, text: str,
                    keep_words: bool, admit_read=None) -> QuestionResult:
    """Record an authenticated person's answer. The caller proves the person; a bot's context never can.

    With ``keep_words`` false the record and its receipt say that there is an answer and nothing of what it is.
    The setting can change between two tries, so a request is the same one in either form."""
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
                             dict(text=text if keep_words else None, withheld=not keep_words), allow, admit_read)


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
