"""Scoped task reads over the single task-state reducer; no aliases or writes.

The caller supplies a read-only connection and an already resolved fleet/bot
UID. It also resolves the fleet's current manager when presenting results;
historical assigners never become task owners here. Cursors continue immutable
admission order across fresh read snapshots, not a frozen lifecycle snapshot.
They are filter-bound continuation data, not authorization credentials.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal, NamedTuple, NoReturn
from uuid import UUID

from .plane.queries import (ASSIGNMENT_DELIVERIES_SQL, ATTEMPTS_AT_DELIVERIES_SQL, DELIVERIES_OF_ASSIGNMENTS_SQL,
                            DELIVERY_ATTEMPTS_SQL, DELIVERY_MESSAGE_SQL, DELIVERY_STATUS_SQL, ESCALATION_IGNORED,
                            EVENT_OCCURRED_AT_SQL, PEOPLE_SQL)
from . import task_match
from .plane.time import instant_key
from .reference_hints import PREFIX_MIN_HEX, ReferenceCandidate, ReferenceHint, id_shape
from .task_state import TASK_EMITTER, Assignment, Task, TaskIssue, TaskSnapshot, legacy_display_id, read_tasks

ListState = Literal["open", "queued", "assigned", "active", "blocked", "completed", "failed", "cancelled", "all"]
_STATES = {"open", "queued", "assigned", "active", "blocked", "completed", "failed", "cancelled", "all"}
_HINT_LIMIT = 20


class TaskQueryError(ValueError):
    code = "invalid_argument"
    retryable = False
    # The public result shows this error's own text; others get a fixed one.
    public_message = False

    def __init__(self, message: str, *, hint: ReferenceHint | None = None):
        self.hint = hint
        super().__init__(message)


class TaskNotFoundError(TaskQueryError):
    code = "not_found"


class WrongTaskReferenceError(TaskQueryError):
    code = "wrong_reference"


class AmbiguousTaskReferenceError(TaskQueryError):
    code = "ambiguous_reference"


class TaskPrefixNotFoundError(TaskNotFoundError):
    """A search by prefix found nothing in the fleet (#2380)."""
    public_message = True


class ShortTaskPrefixError(TaskQueryError):
    """An ID prefix too short to search (#2380); never reported as not found."""
    public_message = True


class InvalidTaskCursorError(TaskQueryError):
    pass


class PastMomentError(TaskQueryError):
    public_message = True


@dataclass(frozen=True)
class TaskPage:
    schema_version: int
    fleet_uid: str
    items: tuple[Task, ...]
    next_cursor: str | None
    # Includes unresolved/orphan history even when it cannot match a state
    # filter. A default-open result must not silently certify a healthy fleet.
    issues: tuple[TaskIssue, ...]
    # With ``match``: where each item holds the words (by task ID); how many tasks the filters leave, over all pages;
    # and how many of the tasks that this page searched, listed or not, have a text that the record does not keep.
    found: dict = field(default_factory=dict)
    searched: int | None = None
    unkept: int = 0


@dataclass(frozen=True)
class AssignmentView:
    assignment: Assignment
    task: Task


@dataclass(frozen=True)
class DeliveryAttempt:
    attempt_no: int | None  # the request's attempt number, as `assignment deliver` prints it
    state: str              # the recorded transmission: pane_submitted, failed, unknown, ...
    occurred_at: str


@dataclass(frozen=True)
class AssignmentDelivery:
    """What delivered an assignment, read from the rows its delivery left (#2379).

    Nothing is recorded for this read. `assignment deliver` commits a
    communication linked to the task and the assignment before it sends, each
    send records a transmission of that message, and the receiver's prompt
    hook records a `received` row. `message_id` is the board's delivery message
    (queries._DELIVERY_MSG): the legacy dispatch message where the assignment
    row carries one, else the newest delivery. `message_ids` lists every
    delivery message, oldest first, so a re-delivery shows beside the delivery
    it followed. `attempts` counts the sender's recorded attempts at
    `message_id`; `last_attempt` is the newest. The receipt is the receiver's
    newest committed `received` row, judged by DELIVERY_STATUS_SQL as
    `message receipt` judges it. A receipt still queued for ingest reads
    `not_recorded`: this read does not open the queues, `message receipt` does.
    """
    message_id: str
    message_ids: tuple[str, ...]
    request_id: str | None   # the `assignment deliver` request, for `request show`
    recorded_at: str | None  # when the delivery's communication was recorded
    attempts: int
    last_attempt: DeliveryAttempt | None
    receipt_observation: Literal["received", "not_recorded"]
    integrity_verdict: Literal["delivered", "truncated", "altered", "unconfirmed", "unknown"]
    received_at: str | None


@dataclass(frozen=True)
class TaskEscalation:
    task_id: str
    # Recorded link on the raise, which stays None for an intake raise even
    # when the work is later assigned.
    assignment_id: str | None
    event_id: str
    actor_uid: str | None
    occurred_at: str
    by: str | None
    question: str | None


@dataclass(frozen=True)
class TaskEscalations:
    schema_version: int
    fleet_uid: str
    items: tuple[TaskEscalation, ...]
    issues: tuple[TaskIssue, ...]


def _scope(fleet_uid: str, bot_uid: str | None = None) -> None:
    if not isinstance(fleet_uid, str) or not fleet_uid:
        raise TaskQueryError("fleet_uid is required")
    if bot_uid is not None and (not isinstance(bot_uid, str) or not bot_uid):
        raise TaskQueryError("bot_uid must be a resolved nonempty UID")


def _key(task: Task) -> tuple[int, str]:
    return task.ingest_seq, task.task_id


def _cursor(scope: dict, after: tuple[int, str]) -> str:
    raw = json.dumps({"v": 1, **scope, "after": after}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def cursor_since(cursor: str | None) -> str | None:
    """The ``since`` that a page's cursor was made with, so that the next page reads the same window when ``--since``
    was a time back from now. None where the cursor holds none: ``_after`` then says what is wrong with it."""
    if not isinstance(cursor, str) or not 1 <= len(cursor) <= 4096:
        return None
    try:
        payload = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    held = payload.get("scope", payload)  # `fleet reports list` keeps its filters in a scope of their own
    since = held.get("since") if isinstance(held, dict) else None
    return since if instant_key(since) is not None else None


def _after(cursor: str | None, scope: dict) -> tuple[int, str] | None:
    if cursor is None:
        return None
    try:
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= 4096:
            raise ValueError
        payload = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4),
                                             altchars=b"-_", validate=True))
        if not isinstance(payload, dict) or set(payload) != {"v", "after", *scope}:
            raise ValueError
        if type(payload["v"]) is not int or payload["v"] != 1:
            raise ValueError
        if any(type(payload[key]) is not type(value) or payload[key] != value
               for key, value in scope.items()):
            raise ValueError
        key = payload["after"]
        if (not isinstance(key, list) or len(key) != 2 or type(key[0]) is not int
                or not 1 <= key[0] <= 2 ** 63 - 1 or not isinstance(key[1], str) or not key[1]):
            raise ValueError
        return key[0], key[1]
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise InvalidTaskCursorError("invalid cursor or cursor does not match task list scope/filters") from exc


def _matches_bot(task: Task, bot_uid: str) -> bool:
    # Returned work belongs to fleet intake, not its previous worker. Closed
    # work remains discoverable by historical assignee without picking a
    # newest assignment; unresolved current links remain visible under all.
    if task.state == "queued":
        return False
    return any(assignment.fleet_uid == task.fleet_uid and assignment.assignee_uid == bot_uid
               and (assignment.current or task.terminal_event is not None)
               for assignment in task.assignments)


def past_moment(conn: sqlite3.Connection, asked: str) -> tuple[str, str]:
    """*asked* as an ``instant_key``, and when this computer's record starts.

    The record answers only for the time it was being written: before its first ledger row it knows
    nothing, and the future has not happened. The nightly clean-up leaves the ledger alone."""
    moment = instant_key(asked)
    if moment is None:
        raise PastMomentError("--as-of needs a time with its zone, such as 2026-12-23T00:00:00+01:00")
    row = conn.execute("SELECT ingested_at FROM ingest_ledger ORDER BY ingest_seq LIMIT 1").fetchone()
    starts = instant_key(row[0]) if row else None
    if starts is None:
        raise PastMomentError("this computer's record does not say when it starts, so --as-of cannot be answered")
    if moment < starts:
        raise PastMomentError(f"this computer's record starts at {starts}: --as-of needs a time from then on")
    if moment > instant_key(datetime.now(timezone.utc).isoformat()):
        raise PastMomentError("--as-of needs a time that has passed")
    return moment, starts


def list_tasks(conn: sqlite3.Connection, *, fleet_uid: str, state: ListState = "open",
               bot_uid: str | None = None, limit: int = 100,
               cursor: str | None = None, snapshot: TaskSnapshot | None = None,
               as_of: str | None = None, match: tuple[str, ...] | None = None) -> TaskPage:
    """Oldest admitted work first, then canonical ID; default is open intake.

    Unknown states appear with ``state='all'`` and through canonical show;
    scoped issues are always returned. Pagination never writes a read position.
    Lifecycle/filter changes between pages can change membership; already
    passed admission keys cannot reappear. Newer admissions may appear later.
    *snapshot* is the fleet's ``read_tasks`` that a caller already holds in the
    same transaction; None reads it here. *as_of*, from ``past_moment``, reads
    the tasks as they stood then, and a cursor belongs to that moment.
    With *match*, words from ``task_match.words_in``, only the tasks whose texts hold every one, newest admitted
    work first. A cursor belongs to its words and holds a digest of them, not the words.
    """
    _scope(fleet_uid, bot_uid)
    if not isinstance(state, str) or state not in _STATES:
        raise TaskQueryError("unknown task list state")
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise TaskQueryError("limit must be between 1 and 1000")
    scope = {"fleet_uid": fleet_uid, "state": state, "bot_uid": bot_uid, "limit": limit}
    if as_of is not None:
        scope["as_of"] = as_of
    if match is not None:
        scope["match"] = hashlib.sha256("\0".join(match).encode("utf-8", "surrogatepass")).hexdigest()
    after = _after(cursor, scope)
    if snapshot is None:
        snapshot = read_tasks(conn, fleet_uid=fleet_uid, as_of=as_of)
    eligible = [task for task in snapshot.tasks
                if (state == "all" or (task.open if state == "open" else task.state == state))
                and (bot_uid is None or _matches_bot(task, bot_uid))]
    found, unkept = {}, 0
    if match is None:
        matches = sorted((task for task in eligible if after is None or _key(task) > after), key=_key)
    else:
        matches = []
        for task in sorted(eligible, key=_key, reverse=True):
            if after is not None and _key(task) >= after:  # an earlier page searched it
                continue
            unkept += task_match.has_unkept(task)
            if places := task_match.places(task, match):
                matches.append(task)
                found[task.task_id] = places
                if len(matches) > limit:  # one more than the page says that the list goes on
                    break
    items = tuple(matches[:limit])
    token = _cursor(scope, _key(items[-1])) if len(matches) > limit else None
    if match is None:
        return TaskPage(snapshot.schema_version, fleet_uid, items, token, snapshot.issues)
    return TaskPage(snapshot.schema_version, fleet_uid, items, token, snapshot.issues,
                    {task.task_id: found[task.task_id] for task in items}, len(eligible), unkept)


def task_board_candidates(conn: sqlite3.Connection, *, fleet_uid: str | None,
                          cursor: str | None = None) -> tuple[tuple[tuple[str, str | None], ...], str | None]:
    """One bounded recent-to-older board page; lifecycle remains the reducer's.

    Continuation follows immutable admission keys, scoped to this host and fleet.
    It does not freeze lifecycle or authorize reads. The caller owns its snapshot
    and reduces only these IDs, preserving unresolved rows rather than filtering
    them with a second lifecycle implementation.
    """
    hosts = ",".join(row[0] for row in conn.execute(
        "SELECT uid FROM identity_registry WHERE kind='host' ORDER BY uid"))
    scope = {"query": "task-board-v1", "hosts": hosts, "fleet_uid": fleet_uid}
    after = _after(cursor, scope)
    clauses, params = [], []
    if fleet_uid is not None:
        clauses.append("fleet_uid=?")
        params.append(fleet_uid)
    if after is not None:
        clauses.append("(ingest_seq < ? OR (ingest_seq = ? AND work_item_id < ?))")
        params.extend((after[0], after[0], after[1]))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    rows = conn.execute("SELECT work_item_id, fleet_uid, ingest_seq FROM work_items" + where
                        + " ORDER BY ingest_seq DESC, work_item_id DESC LIMIT 201", params).fetchall()
    page = rows[:200]
    token = _cursor(scope, (page[-1][2], page[-1][0])) if len(rows) > 200 else None
    return tuple((row[0], row[1]) for row in page), token


def task_board_candidate_pages(conn: sqlite3.Connection, *, fleet_uids) -> dict:
    """First board pages for one admitted host overview, in its read snapshot.

    Traverse admission order once, retaining at most 201 IDs per selected team.
    This is request-local selection only: callers still use the canonical task
    reducer, including the whole-fleet orphan audit for an empty first page.
    Public board cursors and individual board reads remain unchanged.
    """
    uids = tuple(dict.fromkeys(fleet_uids))
    for uid in uids:
        _scope(uid)
    if len(uids) <= 1:
        return {uid: task_board_candidates(conn, fleet_uid=uid) for uid in uids}
    hosts = ",".join(row[0] for row in conn.execute(
        "SELECT uid FROM identity_registry WHERE kind='host' ORDER BY uid"))
    buckets = {uid: [] for uid in uids}
    remaining = len(buckets)
    cursor = conn.execute("SELECT work_item_id, fleet_uid, ingest_seq FROM work_items"
                          " ORDER BY ingest_seq DESC, work_item_id DESC")
    try:
        for row in cursor:
            bucket = buckets.get(row[1])
            if bucket is not None and len(bucket) < 201:
                bucket.append(row)
                if len(bucket) == 201:
                    remaining -= 1
                    if not remaining:
                        break
    finally:
        cursor.close()
    pages = {}
    for uid, rows in buckets.items():
        page = rows[:200]
        scope = {"query": "task-board-v1", "hosts": hosts, "fleet_uid": uid}
        token = _cursor(scope, (page[-1][2], page[-1][0])) if len(rows) > 200 else None
        pages[uid] = (tuple((row[0], row[1]) for row in page), token)
    return pages


def list_task_escalations(conn: sqlite3.Connection, *, fleet_uid: str) -> TaskEscalations:
    """Current fleet-owned raises, oldest event first, with unresolved issues.

    A raise that ``stays`` is current until its task ends, so one task can have
    several. Whether it was answered is not read here: ``task_questions`` proves that.

    An older one is current only while it is the newest word. Assignment
    creation alone does not answer a work-level raise. A later event on that
    assignment remains an answer after it closes, but its own raise and any
    post-closure stale event cannot hold current attention.
    """
    _scope(fleet_uid)
    return task_escalations_from_snapshot(read_tasks(conn, fleet_uid=fleet_uid))


def task_escalations_from_snapshot(snapshot: TaskSnapshot) -> TaskEscalations:
    """Project current raises from a caller's already selected task snapshot."""
    rows = []
    for task in snapshot.tasks:
        if not task.open or task.blockers:
            continue
        for event in task.history:
            if event.event == "escalated" and (detail := _raise_detail(event)).get("stays") is True:
                rows.append((event.ingest_seq, _escalation(task, event, detail)))
        assignment_id = task.current_assignment.assignment_id if task.current_assignment else None
        relevant = (event for event in task.history
                    if event.assignment_id in (None, assignment_id)
                    and event.event not in ESCALATION_IGNORED)
        newest = max(relevant, key=lambda event: event.ingest_seq, default=None)
        if newest is None or newest.event != "escalated":
            continue
        detail = _raise_detail(newest)
        if detail.get("stays") is True:
            continue
        if newest.assignment_id is None and any(
            event.assignment_id == assignment.assignment_id
            and newest.ingest_seq < event.ingest_seq <= assignment.terminal_event.ingest_seq
            and event.event not in (*ESCALATION_IGNORED, "escalated")
            for assignment in task.assignments if assignment.terminal_event
            for event in assignment.history
        ):
            continue
        rows.append((newest.ingest_seq, _escalation(task, newest, detail)))
    items = tuple(row for _, row in sorted(rows, key=lambda pair: (pair[0], pair[1].task_id)))
    return TaskEscalations(snapshot.schema_version, snapshot.fleet_uid, items, snapshot.issues)


def _raise_detail(event) -> dict:
    try:
        detail = json.loads(event.detail) if event.detail else None
    except (ValueError, TypeError):
        detail = None
    return detail if isinstance(detail, dict) else {}


def _escalation(task: Task, event, detail: dict) -> TaskEscalation:
    by, question = detail.get("by"), detail.get("question")
    return TaskEscalation(task.task_id, event.assignment_id, event.event_id, event.actor_uid, event.occurred_at,
                          by if isinstance(by, str) else None, question if isinstance(question, str) else None)


def _prefix_tag(reference: str) -> str | None:
    """`wi_` or `asg_` when `reference` is a searchable prefix of such an ID (#2380)."""
    return next((tag for tag in ("wi_", "asg_") if id_shape(reference, tag) == "prefix"), None)


def _hit(reference: str, value: str | None, prefix: bool) -> bool:
    return value == reference or (prefix and value is not None and value.startswith(reference))


def _reference_candidates(snapshot: TaskSnapshot, reference: str, kind: str, prefix: bool = False):
    """Historical mapping within this snapshot, never a global scan.

    Keep closed assignments and task-plus-assignment display metadata. A
    returned task has its own unassigned intake candidate as well as history;
    ambiguity is never resolved by preferring a current or latest assignment.
    Foreign/unscoped assignment identities are not recovery destinations. With
    `prefix`, a searchable prefix matches task and assignment IDs, never
    display IDs.
    """
    prefix = prefix and _prefix_tag(reference) is not None
    candidates = []
    for task in snapshot.tasks:
        task_hit = _hit(reference, task.task_id, prefix) or reference == legacy_display_id(task.source_ref)
        scoped_assignments = tuple(a for a in task.assignments if a.fleet_uid == snapshot.fleet_uid)
        for assignment in scoped_assignments:
            if (task_hit or _hit(reference, assignment.assignment_id, prefix)
                    or reference == legacy_display_id(assignment.source_ref)):
                command = (("task", "show", task.task_id) if kind == "task"
                           else ("assignment", "show", assignment.assignment_id))
                candidates.append(ReferenceCandidate(task.task_id, assignment.assignment_id, command))
        if (not scoped_assignments or task.state == "queued") and task_hit:
            candidates.append(ReferenceCandidate(task.task_id, None, ("task", "show", task.task_id)))
    return sorted(set(candidates), key=lambda row: (row.task_id, row.assignment_id or ""))


def _prefix_miss(reference: str, kind: str, candidates: list[ReferenceCandidate]) -> NoReturn:
    """Several records of the door's own kind start with `reference`, or none does."""
    candidates = sorted(candidates, key=lambda row: (row.task_id, row.assignment_id or ""))
    if candidates:
        raise AmbiguousTaskReferenceError(
            f"ambiguous prefix: {len(candidates)} {kind}s start with {reference}; select a canonical {kind} ID",
            hint=ReferenceHint(tuple(candidates[:_HINT_LIMIT]), len(candidates), None))
    raise TaskPrefixNotFoundError(f"no {kind} in this fleet starts with {reference}",
                                  hint=ReferenceHint((), 0, ("task", "list", "--state", "all")))


def _not_canonical(snapshot: TaskSnapshot, reference: str, kind: str, prefix: bool = False) -> NoReturn:
    candidates = _reference_candidates(snapshot, reference, kind, prefix)
    if not candidates and prefix:
        if any(id_shape(reference, tag) == "short" for tag in ("wi_", "asg_")):
            raise ShortTaskPrefixError(
                f"an ID prefix needs at least {PREFIX_MIN_HEX} hex digits after its tag: {reference}")
        if _prefix_tag(reference):
            raise TaskPrefixNotFoundError(f"no task or assignment in this fleet starts with {reference}",
                                          hint=ReferenceHint((), 0, ("task", "list", "--state", "all")))
    if not candidates:
        raise TaskNotFoundError(f"{kind} not found: {reference}", hint=ReferenceHint(
            (), 0, ("task", "list", "--state", "all")))
    hint = ReferenceHint(tuple(candidates[:_HINT_LIMIT]), len(candidates),
                         candidates[0].command if len(candidates) == 1 else None)
    if len(candidates) > 1:
        raise AmbiguousTaskReferenceError(f"ambiguous reference: {reference}; select a canonical {kind} ID",
                                          hint=hint)
    raise WrongTaskReferenceError(f"wrong reference: {reference}; inspect the scoped canonical object", hint=hint)


def _check_reference(fleet_uid: str, reference: str) -> None:
    _scope(fleet_uid)
    if not isinstance(reference, str) or not reference:
        raise TaskQueryError("a canonical ID is required")


#: An event names another task's assignment, or one that is gone: rows of other
#: tasks decide whether that still blocks.
_DECIDED_ELSEWHERE = {"mismatched_task_event", "dangling_task_event"}


def _task_alone(conn: sqlite3.Connection, fleet_uid: str, task_id: str) -> Task | None:
    """One task from its own rows, which cost the same however many tasks the fleet has.

    None where only the fleet's read can answer: the ID is no task of this fleet,
    or other tasks' rows decide one of its issues.
    """
    task = read_tasks(conn, fleet_uid=fleet_uid, task_ids=(task_id,)).get(task_id)
    if task and any(issue.code in _DECIDED_ELSEWHERE for issue in task.issues):
        return None
    return task


def show_task(conn: sqlite3.Connection, task_id: str, *, fleet_uid: str, prefix: bool = False) -> Task:
    """Canonical task IDs only; unresolved history remains explicitly visible.

    With `prefix` (the public read door, #2380), a prefix that only one of the
    fleet's tasks starts with also resolves. Mutations never pass it.
    """
    _check_reference(fleet_uid, task_id)
    task = _task_alone(conn, fleet_uid, task_id)
    if task is not None:
        return task
    snapshot = read_tasks(conn, fleet_uid=fleet_uid)
    task = snapshot.get(task_id)
    if task is None and prefix and _prefix_tag(task_id) == "wi_":
        matches = [task for task in snapshot.tasks if task.task_id.startswith(task_id)]
        if len(matches) != 1:
            _prefix_miss(task_id, "task", [ReferenceCandidate(
                task.task_id, None, ("task", "show", task.task_id)) for task in matches])
        task = matches[0]
    if task is None:
        _not_canonical(snapshot, task_id, "task", prefix)
    return task


def show_assignment(conn: sqlite3.Connection, assignment_id: str, *, fleet_uid: str,
                    prefix: bool = False) -> AssignmentView:
    """Read a canonical assignment and its parent, including closed history.

    With `prefix` (the public read door, #2380), the one assignment of the
    fleet that a prefix names also resolves. Mutations never pass it.
    """
    _check_reference(fleet_uid, assignment_id)
    row = conn.execute("SELECT work_item_id FROM assignments WHERE assignment_id = ?", (assignment_id,)).fetchone()
    task = _task_alone(conn, fleet_uid, row[0]) if row else None
    for assignment in task.assignments if task else ():
        if assignment.assignment_id == assignment_id and assignment.fleet_uid == fleet_uid:
            return AssignmentView(assignment, task)
    snapshot = read_tasks(conn, fleet_uid=fleet_uid)
    own = prefix and _prefix_tag(assignment_id) == "asg_"
    matches = []
    for task in snapshot.tasks:
        for assignment in task.assignments:
            if assignment.fleet_uid != fleet_uid:
                continue
            if assignment.assignment_id == assignment_id:
                return AssignmentView(assignment, task)
            if own and assignment.assignment_id.startswith(assignment_id):
                matches.append(AssignmentView(assignment, task))
    if own:
        if len(matches) == 1:
            return matches[0]
        _prefix_miss(assignment_id, "assignment", [ReferenceCandidate(
            view.task.task_id, view.assignment.assignment_id,
            ("assignment", "show", view.assignment.assignment_id)) for view in matches])
    _not_canonical(snapshot, assignment_id, "assignment", prefix)


#: Every statement assignment_delivery runs, for the read-cost pin.
ASSIGNMENT_DELIVERY_STATEMENTS = {
    "deliveries": ASSIGNMENT_DELIVERIES_SQL, "message": DELIVERY_MESSAGE_SQL,
    "attempts": DELIVERY_ATTEMPTS_SQL, "receipt": DELIVERY_STATUS_SQL.format(ph="?"),
    "received_at": EVENT_OCCURRED_AT_SQL,
}


def _request_id(source_ref: str | None) -> str | None:
    """The canonical request UUID a `request:<uuid>` source_ref names, else None."""
    if isinstance(source_ref, str) and source_ref.startswith("request:"):
        value = source_ref[len("request:"):]
        try:
            if str(UUID(value)) == value:
                return value
        except ValueError:
            pass
    return None


def assignment_delivery(conn: sqlite3.Connection, assignment: Assignment) -> AssignmentDelivery | None:
    """The assignment's delivery, or None when no delivery is recorded.

    Each statement seeks one assignment's, message's or event's rows by index
    (ASSIGNMENT_DELIVERY_STATEMENTS), so the read does not grow with the
    fleet's history. The caller's read snapshot keeps them consistent.
    """
    rows = conn.execute(ASSIGNMENT_DELIVERIES_SQL, (assignment.assignment_id,)).fetchall()
    recorded = {row[0]: (row[1], row[2]) for row in rows}
    message_ids = [row[0] for row in rows]
    legacy = assignment.dispatch_message_id  # the row's dispatch_msg_id, as the reducer read it
    if legacy is not None and legacy not in recorded:
        message_ids.insert(0, legacy)
    if not message_ids:
        return None
    message_id = legacy or message_ids[-1]
    row = recorded.get(message_id) or conn.execute(
        DELIVERY_MESSAGE_SQL, (message_id, assignment.host_uid)).fetchone()
    recorded_at, source_ref = row if row else (None, None)
    attempts = conn.execute(DELIVERY_ATTEMPTS_SQL, (
        message_id, assignment.host_uid, assignment.fleet_uid)).fetchall()
    proof = conn.execute(DELIVERY_STATUS_SQL.format(ph="?"), (message_id,)).fetchone()
    received = proof[4] if proof else None  # the receiver's newest `received` row
    return AssignmentDelivery(
        message_id, tuple(message_ids), _request_id(source_ref), recorded_at,
        len({attempt[0] for attempt in attempts}),
        DeliveryAttempt(*attempts[-1]) if attempts else None,
        "received" if received is not None else "not_recorded",
        # The verdict as message_queries.receipt reads the same row.
        (proof[3] if proof else None) or ("unconfirmed" if received is not None else "unknown"),
        conn.execute(EVENT_OCCURRED_AT_SQL, (received,)).fetchone()[0] if received is not None else None)


class Instructions(NamedTuple):
    """How far one assignment's instructions got, and the message that carried them (read_instructions)."""

    state: Literal["none", "waits", "typed", "received", "not_in"] | None
    message_id: str | None
    #: DELIVERY_STATUS_SQL's verdict on that message.
    integrity: str | None


def _instructions_state(assignment: Assignment, person: bool, message_id: str | None, attempts, proof, waits: bool):
    if message_id is None:
        # An older producer did not always link the message to its assignment, so there no link says nothing.
        return "none" if assignment.emitter == TASK_EMITTER and not person else None
    if proof is not None and proof[4] is not None:  # the receiver's own row
        return "not_in" if proof[3] in ("truncated", "altered") else "received"
    typed_nothing = attempts and set(attempts.values()) == {"failed"}
    if waits and (not attempts or typed_nothing):
        return "waits"
    if not attempts:
        return None
    return "not_in" if typed_nothing else "typed"


def read_instructions(conn: sqlite3.Connection, assignments, waiting=frozenset()) -> dict[str, Instructions]:
    """By assignment ID, how far the instructions of these assignments got: one answer for every read (#3578).

    The newest delivery counts, as in assignment_delivery.
    ``none``: no delivery is on record.
    ``waits``: nothing was typed yet, and they go in once their bot can take them. ``waiting`` holds the messages that wait
    (waiting_messages.message_ids), looked up before this read: one that goes in meanwhile then has its attempt on record.
    ``typed``: an attempt typed them, or may have, and nothing shows yet that they arrived.
    ``received``: they arrived.
    ``not_in``: every attempt failed, or they arrived cut or altered.
    None: the record can't tell (an older assignment that names no message, or a delivery without an attempt on
    record), or a person holds the assignment, and nothing is typed to a person.

    At most four statements for up to 400 assignments, each by index, so no read grows with the fleet's history.
    """
    assignments, found = list(assignments), {}
    for start in range(0, len(assignments), 400):  # SQLite limits the variables of one statement
        batch = assignments[start:start + 400]

        def rows(sql: str, values):
            values = sorted(set(values))
            return conn.execute(sql.format(ph=",".join("?" * len(values))), values).fetchall() if values else ()

        messages = {row[0]: row[1] for row in rows(DELIVERIES_OF_ASSIGNMENTS_SQL, (one.assignment_id for one in batch))}
        messages.update((one.assignment_id, one.dispatch_message_id) for one in batch if one.dispatch_message_id)
        attempts: dict[tuple, dict] = {}
        for message_id, host_uid, fleet_uid, number, event in rows(ATTEMPTS_AT_DELIVERIES_SQL, messages.values()):
            attempts.setdefault((message_id, host_uid, fleet_uid), {})[number] = event  # each attempt's newest fact
        proofs = {row[0]: row for row in rows(DELIVERY_STATUS_SQL, messages.values())}
        people = {row[0] for row in rows(PEOPLE_SQL, (one.assignee_uid for one in batch
                                                      if one.assignment_id not in messages))}
        for one in batch:
            message_id = messages.get(one.assignment_id)
            proof = proofs.get(message_id)
            found[one.assignment_id] = Instructions(
                _instructions_state(one, one.assignee_uid in people, message_id,
                                    attempts.get((message_id, one.host_uid, one.fleet_uid)), proof, message_id in waiting),
                message_id, proof[3] if proof else None)
    return found
