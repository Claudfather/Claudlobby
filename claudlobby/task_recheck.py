"""Fleet-owned, bounded manager attention over the canonical Task reducer."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sqlite3
import time

from .paths import load_lib_module, tmux_socket_for_bot
from .plane.ids import ID_PATTERNS, mint_msg_id
from .plane.queries import DELIVERY_STATUS_SQL, ESCALATION_IGNORED
from .request_facts import reconcile_facts
from .request_queries import RequestQueryError, read_request
from .request_receipts import MessageRouteBinding, ReceiptConflict, locked_request, semantic_digest
from .stop_record import deliberate_stop
from .task_defaults import DEFAULT_MAX_AGE_H, DEFAULT_REPEAT_H
from .task_operations import (TaskConflictError, TaskOperationContext, TaskOperationUnavailableError,
                              TaskRecordingError, _existing, _identities, _prepare, _provenance,
                              _provenance_alias, _raw, _reader, _replayed, _worker, _own_fleet)
from .task_questions import waiting_questions
from .task_state import TASK_EMITTER, Task, TaskIssue, read_tasks


MAX_ROWS = 8
#: A digest prints the IDs of this many reports and counts the others.
REPORTS_SHOWN = 5
#: The receipt of a report's notice may still be on its way for this long, so a younger report waits for a later round.
REPORT_SETTLES_S = 15 * 60
#: One round looks through the queues for receipts for this long at most. A report it did not get to is named.
_QUEUE_BUDGET_S = 5.0
REF_PREFIX = "task-recheck:"
# The openings of a recheck's recorded bodies. A screen knows a recheck by them and shows it as
# an event line, never as a message from a person, so changing one means changing the website too.
DIGEST_OPENING = "[Claudlobby task recheck] "
BOOKKEEPING_OPENING = "Bookkeeping ask in digest "


def digest_message_id(msg_id: str, body: str) -> str | None:
    """The one message of a recheck that is sent: the digest itself, or the one a bookkeeping ask names (`recheck`
    writes both bodies). None for any other body."""
    if body.startswith(DIGEST_OPENING):
        return msg_id
    if not body.startswith(BOOKKEEPING_OPENING):
        return None
    named = body.removeprefix(BOOKKEEPING_OPENING).partition(": ")[0]
    return named if re.fullmatch(ID_PATTERNS["msg"], named) else None


class RecheckUnresolved(TaskOperationUnavailableError):
    def __init__(self, issues: tuple[TaskIssue, ...]):
        self.issues = issues
        codes = ", ".join(sorted({issue.code for issue in issues if issue.blocking}))
        super().__init__(f"unresolved fleet Task history prevents recheck: {codes}")


@dataclass(frozen=True)
class RecheckSelection:
    rows: tuple[Task, ...]
    held: int
    uncertain: int
    waiting: int
    overflow: int
    issues: tuple[TaskIssue, ...]
    uncertain_request_ids: tuple[str, ...] = ()
    standing_task_ids: tuple[str, ...] = ()
    #: By task ID, the questions still open on a task that went on after the last of them was asked, oldest first.
    open_questions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: The reports to the manager whose notice has no receipt, oldest first, and how many of them only wait for the
    #: repeat window of a digest that named them and has no receipt either.
    reports: tuple[str, ...] = ()
    reports_held: int = 0
    #: The moment the reports were chosen at. The digest is recorded with it, and the next round starts from there.
    chosen_at: datetime | None = None


@dataclass(frozen=True)
class RecheckResult:
    request_id: str
    selection: RecheckSelection
    task_ids: tuple[str, ...]
    message_id: str | None
    recipient_uid: str | None
    body: str | None
    replayed: bool
    #: Since when and by whom the lead is stopped on purpose, where that is why nothing was asked.
    lead_stopped: dict | None = None

    @property
    def task_id(self) -> None:
        return None

    @property
    def assignment_id(self) -> None:
        return None


def _instant(value: str | None) -> datetime | None:
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
        return at if at and at.tzinfo else None
    except ValueError:
        return None


def _link(task: Task) -> str:
    return task.current_assignment.assignment_id if task.current_assignment else "queued"


def _ref(task: Task, request_id: str) -> str:
    return f"{REF_PREFIX}{task.task_id}:{_link(task)}:{request_id}"


def _latest_asks(conn: sqlite3.Connection, fleet_uid: str,
                 tasks: list[Task]) -> dict[tuple[str, str | None], tuple[str, str]]:
    """One bounded Plane lookup per task-ID chunk, never one query per task.

    It names the index of the tasks' own messages. Left to choose, SQLite went through
    all messages of the fleet: what it knows of the record's size can be missing, or be
    the size of its first few rows."""
    latest = {}
    ids = [task.task_id for task in tasks]
    for start in range(0, len(ids), 300):
        chunk = ids[start:start + 300]
        slots = ",".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT work_item_id, assignment_id, source_ref, occurred_at FROM ("
            "SELECT work_item_id, assignment_id, source_ref, occurred_at,"
            " ROW_NUMBER() OVER (PARTITION BY work_item_id, assignment_id"
            " ORDER BY ingest_seq DESC) AS rank FROM communications INDEXED BY idx_intents_work_item"
            " WHERE fleet_uid=? AND emitter=? AND source_ref LIKE 'task-recheck:%'"
            f" AND work_item_id IN ({slots})) WHERE rank=1",
            (fleet_uid, "claudlobby.tasks.v1", *chunk),
        ).fetchall()
        latest.update(((row[0], row[1]), (row[2], row[3])) for row in rows)
    return latest


def _due(task: Task, now: datetime, max_age_s: float, *, by_person: bool = False) -> bool:
    """A person's assignment is due only on its own deadline (#2011): with none
    it is a standing goal, never re-asked on age alone."""
    assignment = task.current_assignment
    deadline = _instant(assignment.expected_by) if assignment else None
    if deadline is not None and deadline <= now:
        return True
    if by_person:
        return False
    started = _instant(assignment.occurred_at if assignment else task.occurred_at)
    # A deadline the manager moved restarts the age clock, as a same-worker
    # reassign's new assignment did (#2469).
    moved = _instant(assignment.deadline_set_at) if assignment else None
    if started is not None and moved is not None:
        started = max(started, moved)
    return started is not None and (now - started).total_seconds() > max_age_s


def _person_assigners(conn: sqlite3.Connection, fleet_uid: str, tasks: list[Task],
                      bot_uids: frozenset[str]) -> set[str]:
    """Assigner UIDs that are not a bot of this fleet or another, read from the
    registry: `human:` actors and a `bot:<fleet>/` alias this fleet never bound
    (a person's historical `bot:<fleet>/operator`). An unregistered UID keeps the
    age rule; unknown is not a person."""
    uids = sorted({task.current_assignment.assigned_by_uid for task in tasks
                   if task.current_assignment} - bot_uids)
    if not uids:
        return set()
    row = conn.execute("SELECT alias FROM identity_registry WHERE kind='fleet' AND uid=?",
                       (fleet_uid,)).fetchone()
    own = f"bot:{row[0]}/" if row else None
    people = set()
    for start in range(0, len(uids), 300):
        chunk = uids[start:start + 300]
        slots = ",".join("?" for _ in chunk)
        for uid, alias in conn.execute(
                f"SELECT uid, alias FROM identity_registry WHERE kind='actor' AND uid IN ({slots})",
                chunk):
            if alias.startswith("human:") or (own is not None and alias.startswith(own)):
                people.add(uid)
    return people


def _digest_end(conn: sqlite3.Connection, root, fleet_uid: str, request_id: str) -> str:
    """How the send of this request's digest ended: submitted, failed or unknown."""
    try:
        prior = read_request(root, fleet_uid, request_id)
    except RequestQueryError:
        return "unknown"
    if (prior.operation != "task.recheck" or not prior.transmissions
            or not prior.stages or prior.stages[0].proof is None
            or prior.stages[0].proof.status != "committed"):
        return "unknown"
    observation = prior.transmissions[-1].transport
    status = observation.status if observation else "unknown"
    if status == "unknown" and prior.message_id is not None and _arrived(conn, prior.message_id):
        # Nobody saw this digest go in: its receipt tells, where there is one.
        return "submitted"
    return status


def _arrived(conn: sqlite3.Connection, message_id: str) -> bool:
    told = conn.execute(DELIVERY_STATUS_SQL.format(ph="?"), (message_id,)).fetchone()
    return told is not None and told[3] == "delivered"


def _went_on(task: Task, question_id: str) -> bool:
    """Whether anything was recorded on the task after this question, other than a question."""
    asked = next(event.ingest_seq for event in task.history if event.event_id == question_id)
    return any(event.ingest_seq > asked and event.event not in (*ESCALATION_IGNORED, "escalated")
               for event in task.history)


def select(conn: sqlite3.Connection, *, root, fleet_uid: str, now: datetime,
           max_age_h: float = DEFAULT_MAX_AGE_H,
           repeat_h: float = DEFAULT_REPEAT_H,
           bot_uids: frozenset[str] | None = None) -> RecheckSelection:
    """One reducer snapshot; committed asks debounce by task and current link.
    With the fleet's bound `bot_uids`, a person's deadline-less assignment is a
    disclosed standing goal rather than a due row (#2011). A task that waits for a
    person's answer is left alone, unless something was recorded on it since: the
    answer may have come another way, so the row names its open questions.
    A digest has room for `MAX_ROWS`, so the tasks take turns (#4143): first those not
    asked about yet for their current assignment, then the one whose last ask is the
    longest ago, and by admission where that says nothing."""
    if max_age_h < 0 or repeat_h < 0:
        raise ValueError("recheck windows must be nonnegative")
    snapshot = read_tasks(conn, fleet_uid=fleet_uid)
    if any(issue.blocking for issue in snapshot.issues):
        raise RecheckUnresolved(snapshot.issues)
    asked: dict[str, tuple[str, ...]] = {}
    for row in waiting_questions(conn, snapshot, root=root)[0]:
        asked[row.task_id] = (*asked.get(row.task_id, ()), row.event_id)
    went_on = {task_id: ids for task_id, ids in asked.items() if _went_on(snapshot.get(task_id), ids[-1])}
    escalated = asked.keys() - went_on.keys()
    ordered = [task for task in sorted(snapshot.tasks, key=lambda item: (item.ingest_seq, item.task_id))
               if task.open]
    people = (_person_assigners(conn, fleet_uid, ordered, bot_uids)
              if bot_uids is not None else set())

    def by_person(task: Task) -> bool:
        return task.current_assignment is not None and task.current_assignment.assigned_by_uid in people

    standing = tuple(task.task_id for task in ordered
                     if by_person(task) and task.task_id not in escalated
                     and _instant(task.current_assignment.expected_by) is None)
    due = [task for task in ordered
           if _due(task, now, max_age_h * 3600, by_person=by_person(task))]
    asks = _latest_asks(conn, fleet_uid, due)
    receipts = {}
    eligible, held, uncertain, waiting = [], 0, 0, 0
    uncertain_requests = set()
    for task in due:
        if task.task_id in escalated:
            waiting += 1
            continue
        prefix = f"{REF_PREFIX}{task.task_id}:{_link(task)}:"
        ask = asks.get((task.task_id, task.current_assignment.assignment_id
                        if task.current_assignment else None))
        request_id = ask[0][len(prefix):] if ask and ask[0].startswith(prefix) else None
        at = None
        if request_id is not None:
            if request_id not in receipts:
                receipts[request_id] = _digest_end(conn, root, fleet_uid, request_id)
            status = receipts[request_id]
            if status == "unknown":
                uncertain += 1
                uncertain_requests.add(request_id)
                continue
            # A failed ask may be repeated at once, but it counts for the turn: at the front again,
            # eight tasks whose send always fails would hold up all the others.
            at = _instant(ask[1])
            if status != "failed":
                if at is None:
                    uncertain += 1
                    uncertain_requests.add(request_id)
                    continue
                if (now - at).total_seconds() < repeat_h * 3600:
                    held += 1
                    continue
        eligible.append((at, task))
    eligible.sort(key=lambda row: (row[0] is not None, row[0]))
    return RecheckSelection(tuple(task for _, task in eligible[:MAX_ROWS]), held, uncertain, waiting,
                            max(0, len(eligible) - MAX_ROWS), snapshot.issues,
                            tuple(sorted(uncertain_requests)), standing, went_on)


def _reports(conn: sqlite3.Connection, readers, *, root, fleet_uid: str, fleet: str, manager: str,
             manager_uid: str, now: datetime, repeat_h: float) -> tuple[tuple[str, ...], bool]:
    """The reports to the manager that nothing shows it has seen (#2842), oldest first, and whether one of them is a
    reason to send a digest now. Which reports count is the check-in beat's own rule (`reports_without_receipt`).

    Each is named, or past the fifth only counted, until a digest that did so has arrived, by that digest's own
    receipt; after that it is neither, so nothing else has to be recorded. A digest takes the reports from before its
    settling line, its time less `REPORT_SETTLES_S`; the next one starts at that line, so a report that was too young
    for the one is in the other. A digest that was refused changes nothing. One that may have gone in, and has no
    receipt, holds its reports back for the repeat window; a digest that goes out anyway takes them too, or its own
    receipt would end their wait."""
    settles = timedelta(seconds=REPORT_SETTLES_S)
    arrived = maybe = None
    ends = {}
    # Newest first, and no further than the first that arrived. Each digest's asks are rows of their own here, and none
    # but the digest itself can have a receipt.
    for message_id, source_ref, occurred_at in conn.execute(
            "SELECT msg_id, source_ref, occurred_at FROM communications INDEXED BY idx_intents_fleet_seq"
            " WHERE fleet_uid=? AND emitter=? AND recipient_uid=? AND source_ref LIKE 'task-recheck:%'"
            " ORDER BY ingest_seq DESC", (fleet_uid, TASK_EMITTER, manager_uid)):
        at = _instant(occurred_at)
        if at is None:
            continue
        if _arrived(conn, message_id):
            arrived = at
            break
        if maybe is None and (now - at).total_seconds() < repeat_h * 3600:
            request_id = source_ref.rpartition(":")[2]
            if request_id not in ends:
                ends[request_id] = _digest_end(conn, root, fleet_uid, request_id)
            if ends[request_id] != "failed":
                maybe = at
    since = (arrived - settles).isoformat() if arrived else None
    found, _ = readers.reports_without_receipt(conn, fleet, manager, since=since, before=(now - settles).isoformat())
    if not found:
        return (), False
    from .message_queries import queued_transmission_proof

    deadline = time.monotonic() + _QUEUE_BUDGET_S
    found = [(message_id, _instant(at)) for message_id, at in found
             if queued_transmission_proof(root, message_id, deadline=deadline,
                                          states=frozenset({"received"})).state != "pending"]
    return (tuple(message_id for message_id, _ in found),
            any(maybe is None or at >= maybe - settles for _, at in found))


def sweep(conn: sqlite3.Connection, *, root, fleet_uid: str, fleet: str, manager: str, manager_uid: str, now: datetime,
          max_age_h: float, repeat_h: float, bot_uids: frozenset[str]) -> RecheckSelection:
    """What one round has to say to the manager: the tasks to ask about, and the reports it may not know of. The
    reports are a reason for a digest of their own, except those that only wait for the repeat window."""
    selection = select(conn, root=root, fleet_uid=fleet_uid, now=now, max_age_h=max_age_h, repeat_h=repeat_h,
                       bot_uids=bot_uids)
    # A look of its own, after the tasks: as the time of their asks it leaves each its whole repeat window.
    chosen_at = datetime.now(timezone.utc)
    # The reader beside this very code: it decodes reports with the package it sits in, and refuses any other.
    readers = load_lib_module(Path(__file__).resolve().with_name("_runtime_scripts"), "plane-readers.py")
    if readers is None:
        raise TaskOperationUnavailableError("the Plane report reader is unavailable")
    try:
        reports, due = _reports(conn, readers, root=root, fleet_uid=fleet_uid, fleet=fleet, manager=manager,
                                manager_uid=manager_uid, now=chosen_at, repeat_h=repeat_h)
    except readers.PlaneUnreachable as exc:
        # No digest goes out then: one that arrived without its reports would end their wait.
        raise TaskOperationUnavailableError("the Plane's reports cannot be read") from exc
    if selection.rows or due:
        return replace(selection, reports=reports, chosen_at=chosen_at)
    return replace(selection, reports_held=len(reports), chosen_at=chosen_at)


def _clip(value: str, length: int = 80) -> str:
    one = " ".join((value or "").split())
    return one if len(one) <= length else one[:length].rstrip() + "…"


def digest(selection: RecheckSelection, *, fleet: str, manager: str,
           max_age_h: float, by: str) -> str:
    lines = []
    for task in selection.rows:
        assignment = task.current_assignment
        detail = f"assignment {assignment.assignment_id}, worker {assignment.assignee_uid}" if assignment else "queued, unassigned"
        deadline = f", deadline {assignment.expected_by}" if assignment and assignment.expected_by else ""
        questions = selection.open_questions.get(task.task_id, ())
        still = (f"; question {questions[0]} and {len(questions) - 1} more are still open:"
                 " take back those you have the answer to" if len(questions) > 1 else
                 f"; question {questions[0]} is still open: take it back if you have the answer" if questions else "")
        lines.append(f"task {task.task_id} ({_clip(task.title)}; {detail}{deadline}{still})")
    note = f"; {selection.overflow} more due" if selection.overflow else ""
    waiting = f"; {selection.waiting} escalated and waiting on the human" if selection.waiting else ""
    if selection.reports and not lines:
        return (f"{DIGEST_OPENING}{fleet}: no task to ask about this time for current manager {manager};"
                f" requested by {by}{waiting}." + _reports_sentence(selection.reports))
    return (f"{DIGEST_OPENING}{fleet}: {len(lines)} open task(s) past deadline or "
            f"older than {max_age_h:g}h for current manager {manager}; requested by {by}. "
            + "; ".join(lines) + note + waiting + ". For each, use its canonical task ID "
            "with claudlobby task show TASK_ID, then record a decision or progress. "
            "An untouched task returns on a later sweep." + _reports_sentence(selection.reports))


def _reports_sentence(reports: tuple[str, ...]) -> str:
    """The end of a digest: how many reports, the oldest IDs, and the one command that lists them. Never their words."""
    if not reports:
        return ""
    from .brief import REPORTS_LIST_COMMAND

    more = f" and {len(reports) - REPORTS_SHOWN} more" if len(reports) > REPORTS_SHOWN else ""
    return (f" {len(reports)} report(s) to this manager have no proof that their notice arrived:"
            f" {', '.join(reports[:REPORTS_SHOWN])}{more}. List them with {REPORTS_LIST_COMMAND}.")


def _frozen_task_ids(conn: sqlite3.Connection, receipt) -> tuple[str, ...]:
    ids = [fact.event_id for fact in receipt.intent.stages[0].facts
           if fact.family == "communication"]
    if not ids:
        return ()
    slots = ",".join("?" for _ in ids)
    rows = conn.execute(f"SELECT work_item_id FROM communications WHERE fleet_uid=? "
                        f"AND emitter=? AND event_id IN ({slots}) ORDER BY ingest_seq",
                        (receipt.intent.fleet_uid, "claudlobby.tasks.v1", *ids)).fetchall()
    if len(rows) != len(ids):
        raise ReceiptConflict("frozen recheck rows differ from recorded asks")
    # A digest for reports alone is recorded without a task.
    return tuple(row[0] for row in rows if row[0] is not None)


def lead_stopped(context) -> dict | None:
    """``since`` and ``by`` of a lead that was stopped on purpose, its service gone with it; None for one that runs,
    is down in any other way, or whose record nobody can trust."""
    folder = context.paths.bot_runtime(context.fleet.manager)
    try:
        label = tmux_socket_for_bot(folder)  # the unit's label by construction
    except ValueError:
        return None
    stop = deliberate_stop(folder, label)
    return {"since": stop["since"], "by": stop["by"]} if stop and stop["state"] == "recorded" else None


def recheck(ctx: TaskOperationContext, request_id: str, *, route, max_age_h: float,
            repeat_h: float, by: str | None = None) -> RecheckResult:
    """Commit all row asks before one native digest; a replay never resends."""
    from .plane.emit_api import emit_batch
    from .report_operations import AckError, _viewer_lock

    if (not isinstance(max_age_h, (float, int)) or not isinstance(repeat_h, (float, int))
            or max_age_h < 0 or repeat_h < 0):
        raise ValueError("recheck windows must be nonnegative")
    _own_fleet(ctx)
    by_alias = _provenance_alias(ctx, by)
    manager = _worker(ctx, ctx.context.fleet.manager)
    if (not isinstance(route, MessageRouteBinding) or route.caller_alias != ctx.caller.alias
            or route.caller_fleet_uid != ctx.caller_fleet_uid
            or route.recipient_alias != manager.alias or route.manager_alias != manager.alias
            or route.manager_uid != manager.uid or route.peer_fleet_uid != ctx.fleet_uid):
        raise ReceiptConflict("recheck route differs from the current fleet manager")
    semantic = semantic_digest({"max_age_h": float(max_age_h), "repeat_h": float(repeat_h),
                                "by": by_alias})
    with locked_request(ctx.root, ctx.fleet_uid, request_id) as store:
        previous = store.load()
        if previous is not None:
            has_message = previous.intent.message_id is not None
            previous = _existing(store, ctx, "task.recheck", semantic,
                                 manager.uid if has_message else None,
                                 fact_count=len(previous.intent.stages[0].facts),
                                 notification=has_message,
                                 route=route if has_message else None)
        try:
            with _viewer_lock(ctx.root, ctx.fleet_uid, ctx.fleet_uid,
                              namespace="task-recheck-locks"):
                with _reader(ctx) as conn:
                    if previous is not None:
                        if not _replayed(store, previous, conn):
                            raise TaskRecordingError(request_id, "previous recheck is unrecorded")
                        selection = RecheckSelection((), 0, 0, 0, 0, ())
                        return RecheckResult(request_id, selection,
                                             _frozen_task_ids(conn, previous), previous.intent.message_id,
                                             previous.intent.recipient_uid, None, True)
                    conn.execute("BEGIN")
                    selection = sweep(conn, root=ctx.root, fleet_uid=ctx.fleet_uid,
                                      fleet=ctx.context.fleet.name, manager=ctx.context.fleet.manager,
                                      manager_uid=manager.uid, now=datetime.now(timezone.utc),
                                      max_age_h=max_age_h, repeat_h=repeat_h,
                                      bot_uids=frozenset(bot.uid for bot in ctx.bots.values()))
                    conn.rollback()  # Proof reads after emit must see the newly committed facts.
                    stopped = lead_stopped(ctx.context)
                    if stopped:
                        # Nobody is there to ask, on purpose. What is due stays unasked, so the first round after the
                        # start names it.
                        selection = replace(selection, rows=(), overflow=len(selection.rows) + selection.overflow)
                    if stopped or not selection.rows and not selection.reports:
                        provenance = _provenance(ctx, conn, by)
                        _identities(ctx, conn, (ctx.caller, provenance))
                        raw = _raw(ctx, request_id, "system", {
                            "event": "task_recheck_noop", "subject_kind": "actor",
                            "subject_uid": provenance.uid, "subject_alias": provenance.alias}, None)
                        receipt = _prepare(store, ctx, "task.recheck", semantic, (raw,), None,
                                           actors=(provenance,))
                        store.begin_attempt()
                        store.stage(0)
                        try:
                            emit_batch(ctx.root, [raw], require_commit=True)
                        except (OSError, sqlite3.Error) as exc:
                            raise TaskRecordingError(request_id, str(exc)) from exc
                        proof = reconcile_facts(conn, receipt.intent.stages[0].facts)
                        if proof.status != "committed":
                            raise TaskRecordingError(request_id, proof.reason)
                        try:
                            store.outcome(0, "committed")
                        except OSError as exc:
                            raise TaskRecordingError(request_id, "no-op receipt outcome persistence failed",
                                                     recording="committed", request_persisted=False) from exc
                        return RecheckResult(request_id, selection, (), None, None, None, False, stopped)
                    provenance = _provenance(ctx, conn, by)
                    _identities(ctx, conn, (ctx.caller, provenance, manager))
                    body = digest(selection, fleet=ctx.context.fleet.name,
                                  manager=ctx.context.fleet.manager, max_age_h=max_age_h,
                                  by=provenance.alias)
                    primary_id = mint_msg_id()
                    raws = []
                    for index, task in enumerate(selection.rows):
                        link = task.current_assignment.assignment_id if task.current_assignment else None
                        raw = _raw(ctx, request_id, "communication", dict(
                            msg_id=primary_id if index == 0 else mint_msg_id(),
                            sender=ctx.caller.alias, recipient=manager.alias,
                            recipient_raw=ctx.context.fleet.manager,
                            message_class="task_request", command_type="query",
                            work_item_id=task.task_id,
                            body=body if index == 0 else f"{BOOKKEEPING_OPENING}{primary_id}: {task.task_id}",
                            **({"assignment_id": link} if link else {})), None,
                            fact_index=index)
                        raw["source_ref"] = _ref(task, request_id)
                        raws.append(raw)
                    if not raws:
                        raw = _raw(ctx, request_id, "communication", dict(
                            msg_id=primary_id, sender=ctx.caller.alias, recipient=manager.alias,
                            recipient_raw=ctx.context.fleet.manager, message_class="task_request",
                            command_type="query", body=body), None)
                        raw["source_ref"] = f"{REF_PREFIX}reports:{request_id}"
                        raws.append(raw)
                    # The next round starts at this digest's settling line, so the digest carries the moment its reports
                    # were chosen at, not a later look at the clock. Tasks take their turns by their asks' times, so
                    # each ask is a microsecond after the one before it.
                    for place, raw in enumerate(raws):
                        raw["occurred_at"] = (selection.chosen_at + timedelta(microseconds=place)).isoformat()
                    raws.append(_raw(ctx, request_id, "system", {
                        "event": "task_recheck", "subject_kind": "actor",
                        "subject_uid": provenance.uid, "subject_alias": provenance.alias},
                        None, fact_index=len(raws)))
                    receipt = _prepare(store, ctx, "task.recheck", semantic, tuple(raws),
                                       None, recipient=manager.uid, actors=(provenance, manager),
                                       message_id=primary_id, notification=True, route=route)
                    store.begin_attempt()
                    store.stage(0)
                    try:
                        emit_batch(ctx.root, raws, require_commit=True)
                    except (OSError, sqlite3.Error) as exc:
                        raise TaskRecordingError(request_id, str(exc)) from exc
                    proof = reconcile_facts(conn, receipt.intent.stages[0].facts)
                    if proof.status != "committed":
                        raise TaskRecordingError(request_id, proof.reason)
                    try:
                        store.outcome(0, "committed")
                    except OSError as exc:
                        raise TaskRecordingError(request_id, "request outcome persistence failed",
                                                 recording="committed", message_id=primary_id,
                                                 recipient_uid=manager.uid,
                                                 request_persisted=False) from exc
                    return RecheckResult(request_id, selection,
                                         tuple(task.task_id for task in selection.rows), primary_id,
                                         manager.uid, body, False)
        except AckError as exc:
            raise TaskConflictError("another fleet recheck is selecting tasks") from exc
