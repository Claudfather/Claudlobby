"""Commit a linked assignment delivery, then submit one native message attempt.

The public caller holds runtime mutation admission. Request lock precedes the
task owner's lock; the task lock is released before native transport, except for
instructions that waited until their worker was free (#3578): those are typed
under it, so their assignment cannot end just before. This operation never
changes task state or proves receiver acceptance.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import sqlite3
import time
from typing import Callable

from . import delivery_notes, handover_history, waiting_messages
from .message_context import MessageRoute
from .message_operations import (MessageConflict, RenderedNativeEnvelope, _idle_only, _may_be_in, _record,
                                 send_committed_native_attempt)
from .message_payload import MessageBody
from .message_transport import TransportOutcome, send as native_send
from .plane import PLANE_SCHEMA_VERSION
from .plane.emit_api import _load_capture_config, validate_item
from .plane.ids import mint_event_id, mint_msg_id
from .plane.queries import ASSIGNMENT_DELIVERIES_SQL
from .request_facts import expected_fact, reconcile_facts
from .request_receipts import (ReceiptConflict, RequestIntent, StagePlan,
                               locked_request, same_native_route, semantic_digest)
from .standalone.resources import PackageResources
from .task_operations import (TaskConflictError, TaskOperationContext,
                              TaskRecordingError, _identities, _locked_task, _reader)
from .task_queries import read_instructions, show_assignment
from .task_state import TASK_EMITTER, read_moves

#: Why instructions that wait are over once newer ones are on record. Nobody is told: the answer to the newer ones names them.
REPLACED = "newer instructions for the same assignment took its place"
PAST_DEADLINE = "the deadline of its assignment passed"
_ENDED_AS = {"cancelled": "was withdrawn", "reassigned": "was reassigned", "returned_blocked": "was returned",
             "completed": "was completed", "failed": "failed"}


class NoLongerWanted(Exception):
    """Instructions that waited must not go in any more. The text says why."""


class NotesChanged(ReceiptConflict):
    """A repeated request whose vault notes can't be found again as first sent. Nothing is sent."""


@dataclass(frozen=True)
class AssignmentDeliveryResult:
    request_id: str
    task_id: str
    assignment_id: str
    message_id: str
    recording: str
    delivery: str                 # submitted, failed, unknown, not_requested; never receiver-verified
    transmission_recording: str
    request_persisted: bool
    replayed: bool
    attempt_no: int | None
    reason: str | None = None
    native_returncode: int | None = None  # the transport's, when it observed one
    replaces: str | None = None   # the message with the older instructions that still waited, and end now
    history: dict | None = None   # what went along of the task's history (handover_history); None: nothing did
    notes: dict | None = None     # what a search for vault notes answered (delivery_notes); None: none was asked for


def _scope(ctx: TaskOperationContext, route: MessageRoute, package: PackageResources,
           body: MessageBody, waiting: str | None = None) -> None:
    """``waiting``: the request's own record says that the caller led the team when it gave these instructions, and
    ``deliver`` checks that. Another bot may lead by now."""
    if (not isinstance(ctx, TaskOperationContext) or not isinstance(route, MessageRoute)
            or not isinstance(body, MessageBody) or package != route.selected.paths.package
            or package != ctx.context.paths.package):
        raise TaskConflictError("frozen task context, route, package and body are required")
    manager_id = ctx.context.fleet.manager
    giver = route.origin.bot_id if waiting and route.origin is not None else manager_id
    # Human provenance does not authorize a send. The route owner currently
    # resolves generated bots only; a future operator route needs its own proof.
    if (ctx.caller != ctx.bots.get(giver)
            or route.origin.bot_id != giver or route.caller != ctx.caller
            or ctx.caller.alias != f"bot:{ctx.context.fleet.name}/{giver}"):
        raise TaskConflictError("assignment delivery requires the generated fleet manager")
    peer_name = route.peer.alias.rsplit("/", 1)[-1]
    if (route.selected.paths.root != ctx.root or route.origin.paths.root != ctx.root
            or route.peer_context.paths.root != ctx.root
            or route.origin.fleet.name != ctx.context.fleet.name
            or route.selected.fleet.name != ctx.context.fleet.name
            or route.peer_context.fleet.name != ctx.context.fleet.name
            or route.host_uid != ctx.host_uid or route.selected_fleet_uid != ctx.fleet_uid
            or route.caller_fleet_uid != ctx.fleet_uid or route.peer_fleet_uid != ctx.fleet_uid
            or route.manager != ctx.bots.get(manager_id) or ctx.bots.get(peer_name) != route.peer
            or route.peer.alias != f"bot:{ctx.context.fleet.name}/{peer_name}"
            or route.peer_destination.root != ctx.root
            or route.peer_destination.fleet != ctx.context.fleet.name
            or route.peer_destination.session != peer_name
            or route.manager_destination.root != ctx.root
            or route.manager_destination.fleet != ctx.context.fleet.name
            or route.manager_destination.session != manager_id):
        raise TaskConflictError("assignment recipient or fleet differs from the frozen route")


def _current_assignment(ctx: TaskOperationContext, route: MessageRoute, view) -> None:
    task = view.task.require_resolved()
    if (not task.open or task.current_assignment != view.assignment
            or view.assignment.assignee_uid != route.peer.uid):
        raise TaskConflictError("assignment is stale, closed or addressed to a different worker")


def _epoch(moment: str) -> float:
    return datetime.fromisoformat(moment.replace("Z", "+00:00")).timestamp()


def past_deadline(assignment, now: float) -> bool:
    """Has the assignment's deadline passed, as the manager last set it?"""
    return assignment.expected_by is not None and _epoch(assignment.expected_by) <= now


def no_longer_wanted(conn, view, message_id: str, *, since: float, now: float) -> str | None:
    """Why the instructions in this message, which waited since ``since``, must not go in any more, or None.

    They go in only while their assignment is the worker's current one, before its deadline, and only while no newer ones
    are on record. A message that is not on record itself, because its command was killed, is older than what was recorded
    after it began to wait."""
    recorded = conn.execute(ASSIGNMENT_DELIVERIES_SQL, (view.assignment.assignment_id,)).fetchall()
    known = any(row[0] == message_id for row in recorded)
    if recorded and recorded[-1][0] != message_id and (known or _epoch(recorded[-1][1]) > since):
        return REPLACED
    if (end := view.assignment.terminal_event) is not None:
        return f"its assignment {_ENDED_AS.get(end.event, 'has ended')}"
    task = view.task.require_resolved()
    if not task.open or task.current_assignment != view.assignment:
        return "its assignment is not the current one any more"
    return PAST_DEADLINE if past_deadline(view.assignment, now) else None


def _communication(route: MessageRoute, body: MessageBody, request_id: str,
                   task_id: str, assignment_id: str, message_id: str,
                   event_id: str, at: str, workstream_id: str | None = None) -> dict:
    return {"event_type": "communication", "schema_version": PLANE_SCHEMA_VERSION,
            "emitter": TASK_EMITTER, "fleet": route.selected.fleet.name,
            "source_ref": f"request:{request_id}", "event_id": event_id,
            "occurred_at": at,
            "payload": {"msg_id": message_id, "sender": route.caller.alias,
                        **({} if route.session_uid is None else {"sender_session_uid": route.session_uid}),
                        "recipient": route.peer.alias,
                        "recipient_raw": route.peer_destination.session,
                        "message_class": "task_request", "command_type": "task",
                        "work_item_id": task_id, "assignment_id": assignment_id,
                        **({} if workstream_id is None else {"workstream_id": workstream_id}),
                        "body": body.text}}


def _recorded_workstreams(conn, ctx: TaskOperationContext, task, previous):
    """The workstreams a delivery's communication may name, in the order tried.

    A first delivery names the task's workstream now (#1053). A retry
    rebuilds its fact and must match the one first recorded, which named the
    task's workstream then: one a move has since taken the task out of, or
    none when a release before #1053 recorded it. So a retry also tries none,
    then each workstream the task's moves name, and no other. The workstream
    is the only field a retry's check relaxes; every other must still match.
    """
    yield task.workstream_id
    if previous is None:
        return
    tried = {task.workstream_id}
    moved = (side for move in read_moves(conn, fleet_uid=ctx.fleet_uid)
             if move.task_id == task.task_id for side in (move.left, move.joined))
    for workstream_id in (None, *moved):
        if workstream_id not in tried:
            tried.add(workstream_id)
            yield workstream_id


def _texts(conn, ctx: TaskOperationContext, view, body: MessageBody, previous, still_wait, notes: str):
    """The text a delivery may carry, with what it answers about the task's history, in the order tried.

    A first try puts ``notes``, the block of vault notes a search found, under the lead's words, and under them the
    history when a bot held the task before. A repeat types what was first recorded: the message on record, else the
    lead's words alone, else, with no text on record, the history from before the assignment, with the notes where the
    search found them again. The frozen fact decides, as for ``_recorded_workstreams``.
    """
    def told(words, found):
        return (words, None) if found is None else (MessageBody(words.text + found.text), found.facts)

    def composed(words, **options):
        return told(words, handover_history.under(conn, view.task, view.assignment, words=words.text,
                                                  noted=words is not body,
                                                  bots={name: actor.uid for name, actor in ctx.bots.items()},
                                                  **options))

    noted = MessageBody(body.text + notes) if notes else body
    if previous is None:
        yield composed(noted, still_wait=still_wait)
        return
    yield told(body, handover_history.on_record(conn, previous.intent.message_id, words=body.text))
    yield body, None
    yield composed(body)
    if notes:
        yield noted, None
        yield composed(noted)


def _words_on_record(ctx: TaskOperationContext, message_id: str) -> bool:
    """Whether the record holds the whole text of this message, so that a repeat needs no new search."""
    with _reader(ctx) as conn:
        return conn.execute("SELECT 1 FROM communications WHERE msg_id = ? AND privacy = 'full' AND NOT truncated "
                            "AND body IS NOT NULL", (message_id,)).fetchone() is not None


def _native_envelope(route: MessageRoute, body: MessageBody, task_id: str,
                     assignment_id: str, message_id: str) -> RenderedNativeEnvelope:
    text = (f"[Claudlobby assignment delivery]\nTask: {task_id}\n"
            f"Assignment: {assignment_id}\nMessage: {message_id}\n"
            f"From: {route.caller.alias}\nTo: {route.peer.alias}\n\n{body.text}")
    return RenderedNativeEnvelope(message_id, text)


def deliver(ctx: TaskOperationContext, route: MessageRoute, package: PackageResources,
            request_id: str, assignment_id: str, body: MessageBody, *,
            retry_uncertain: bool = False, keep: Callable[[str], None] | None = None, waiting: str | None = None,
            ended: str | None = None, notes: str | None = None,
            transport: Callable = native_send) -> AssignmentDeliveryResult:
    """Record intent under the task lock; send only after exact committed proof.

    ``keep``, ``waiting`` and ``ended`` are for instructions that wait until their worker is free (#3578), as in
    message_operations.send_message. ``keep`` is called with the new message's ID just before the request is on
    record, and nothing is typed. While their copy waits, every other run of the request answers ``held`` and types
    nothing. ``waiting`` is the framework's own delivery from that copy, and says what the copy waited for: with ``idle`` it
    types only into an idle pane. It never types after an attempt that may have typed the text, and raises NoLongerWanted
    when they must not go in any more (no_longer_wanted). ``ended`` types nothing and records a failed attempt with this
    reason. ``notes`` are the words to search the lead's vault for (delivery_notes); what is found goes under the lead's
    words.
    """
    _scope(ctx, route, package, body, waiting)
    modes = _load_capture_config(ctx.root)
    semantic = semantic_digest({"assignment_id": assignment_id,
                                "body": body.text.encode("utf-8"),
                                **({} if notes is None else {"notes": notes.encode("utf-8")})})
    at = datetime.now(timezone.utc).isoformat()
    with locked_request(ctx.root, ctx.fleet_uid, request_id) as store:
        previous = store.load()
        if previous is not None:
            old = previous.intent
            if (old.operation != "assignment.deliver" or old.operation_version != 1
                    or old.host_uid != ctx.host_uid or old.fleet_uid != ctx.fleet_uid
                    or old.caller_uid != ctx.caller.uid or old.recipient_uid != route.peer.uid
                    or old.assignment_id != assignment_id or old.semantic_sha256 != semantic
                    or not same_native_route(old.route, route.receipt_binding(), old.operation)):
                raise ReceiptConflict("request UUID already has different assignment delivery semantics")
        if waiting and (previous is None or previous.intent.route.manager_uid != ctx.caller.uid):
            raise TaskConflictError("waiting instructions come from the bot that led the team when it gave them")
        # Before the task is locked: a search may take as long as delivery_notes.SECONDS. So the message's time is that
        # after it, and the copies that wait are read after it.
        found, noted = None, None
        if notes is not None and (previous is None or not _words_on_record(ctx, previous.intent.message_id)):
            found = delivery_notes.search(ctx, notes, under=body.text)
            at = datetime.now(timezone.utc).isoformat()
        # The copies that wait, before the assignment is read from the record.
        still_wait, replaces, history = waiting_messages.message_ids(ctx.root), None, None
        waits = keep is not None if previous is None else not waiting and previous.intent.message_id in still_wait
        with _reader(ctx) as conn:
            first = show_assignment(conn, assignment_id, fleet_uid=ctx.fleet_uid)
            task_id = first.task.task_id
        if previous is not None and previous.intent.task_id != task_id:
            raise ReceiptConflict("assignment task differs from frozen delivery")

        def held(recording: str, persisted: bool) -> AssignmentDeliveryResult:
            return AssignmentDeliveryResult(request_id, task_id, assignment_id, message_id, recording, "held",
                                            "not_requested", persisted, bool(previous), None, waiting_messages.CODE,
                                            replaces=replaces, history=history, notes=noted)

        def submit() -> AssignmentDeliveryResult:
            """One native attempt at the delivery on record."""
            try:
                receipt = store.load()
            except OSError:
                return AssignmentDeliveryResult(request_id, task_id, assignment_id, message_id,
                                                "committed", "not_requested", "unknown", False,
                                                bool(previous), None, "request_history_unavailable",
                                                replaces=replaces, history=history, notes=noted)
            native_transport = transport
            if ended is not None:
                def native_transport(*_args, **_options):
                    return TransportOutcome("failed", reason=ended)
            elif waiting == "idle":
                native_transport = _idle_only(transport)
            envelope = _native_envelope(route, text, task_id, assignment_id, message_id)
            try:
                native = send_committed_native_attempt(route, package, store, receipt, envelope,
                                                       request_id=request_id,
                                                       retry_uncertain=retry_uncertain and not (waiting and _may_be_in(receipt)),
                                                       transport=native_transport)
            except (OSError, sqlite3.Error, MessageConflict) as exc:
                return AssignmentDeliveryResult(request_id, task_id, assignment_id, message_id,
                                                "committed", "not_requested", "unknown", True,
                                                bool(previous), None, type(exc).__name__,
                                                replaces=replaces, history=history, notes=noted)
            return AssignmentDeliveryResult(request_id, task_id, assignment_id, message_id,
                                            "committed", native.delivery,
                                            native.transmission_recording, native.request_persisted,
                                            native.replayed, native.attempt_no,
                                            reason=(native.observation.reason
                                                    if native.observation else None),
                                            native_returncode=(native.observation.native_returncode
                                                               if native.observation else None),
                                            replaces=replaces, history=history, notes=noted)

        with _locked_task(store, task_id) as check:
            with _reader(ctx) as conn:
                view = show_assignment(conn, assignment_id, fleet_uid=ctx.fleet_uid)
                _identities(ctx, conn, (route.peer,))
                message_id = previous.intent.message_id if previous else mint_msg_id()
                event_id = (previous.intent.stages[0].facts[0].event_id
                            if previous else mint_event_id())
                # A retry tries each text and each workstream its first record may
                # name (``_texts``, ``_recorded_workstreams``); every other field must match.
                for (text, history), workstream_id in (
                        (told, workstream_id) for told in _texts(
                            conn, ctx, view, body, previous, still_wait,
                            delivery_notes.block(found.lines) if found else "")
                        for workstream_id in _recorded_workstreams(conn, ctx, view.task, previous)):
                    raw = _communication(route, text, request_id, task_id, assignment_id,
                                         message_id, event_id, at, workstream_id)
                    item, _ = validate_item(raw, modes)
                    fact = expected_fact(item, host_uid=ctx.host_uid, fleet_uid=ctx.fleet_uid,
                                         parties={ctx.caller.alias: ctx.caller.uid,
                                                  route.peer.alias: route.peer.uid})
                    intent = RequestIntent("assignment.deliver", 1, ctx.host_uid, ctx.fleet_uid,
                                           ctx.caller.uid, route.peer.uid, semantic,
                                           (StagePlan("recording", (fact,)), StagePlan("delivery")),
                                           task_id=task_id, assignment_id=assignment_id,
                                           message_id=message_id,
                                           route=previous.intent.route if previous else route.receipt_binding())
                    if previous is None or previous.intent == intent:
                        break
                if previous is not None and previous.intent != intent:
                    if found is not None:  # searched again, because the record does not hold what was first sent
                        raise NotesChanged("the vault notes this request first went with can't be found again, "
                                           "so nothing was sent")
                    raise ReceiptConflict("delivery fact or capture policy differs from frozen request")
                if notes is not None:
                    lines = delivery_notes.lines_of(text.text[len(body.text):])
                    noted = delivery_notes.answer(found) if previous is None else {
                        "lines": lines, "note": "the notes are those of the message first recorded" if lines
                        else "no note went along with the message first recorded"}
                proof = (reconcile_facts(conn, (fact,)).status if previous else "unrecorded")
                if proof == "conflict":
                    raise ReceiptConflict("delivery communication differs from frozen request fact")
                if proof == "unknown":
                    raise TaskRecordingError(request_id, "delivery communication proof is unavailable")
                if previous is not None and previous.stages[0].status == "committed" and proof != "committed":
                    raise ReceiptConflict("committed delivery fact is absent")
                prior_native = previous.message_attempts[-1] if previous and previous.message_attempts else None
                if waiting:
                    if ended is not None and proof == "unrecorded":
                        raise TaskConflictError("the delivery is not on record, so its end is not either")
                    copy = waiting_messages.find(ctx.root, message_id)
                    if ended is None and not _may_be_in(previous) and (why := no_longer_wanted(
                            conn, view, message_id, since=waiting_messages.named(copy).at if copy else 0, now=time.time())):
                        raise NoLongerWanted(why)
                elif not (waits and previous) and (proof != "committed" or prior_native is None or retry_uncertain):
                    _current_assignment(ctx, route, view)
                if previous is None:
                    if still_wait:
                        older = read_instructions(conn, [view.assignment])[assignment_id].message_id
                        replaces = older if older in still_wait else None
                    if keep is not None:
                        keep(message_id)
                    receipt = store.prepare(intent)
                else:
                    receipt = previous
                if proof == "unrecorded":
                    if receipt.stages[0].status == "unknown":
                        receipt = store.outcome(0, "unrecorded")
                    if receipt.attempt == 0 or receipt.stages[0].status == "unrecorded":
                        receipt = store.begin_attempt()
                    check()
                    persisted = [True]
                    proof = _record(ctx.root, route, raw, fact, store=store, stage=0,
                                    attempt_no=None, persistence=persisted)
                    if waits:
                        return held(proof, persisted[0])
                    if proof != "committed":
                        raise TaskRecordingError(request_id, "delivery intent did not commit durably")
                    if not persisted[0]:
                        return AssignmentDeliveryResult(
                            request_id, task_id, assignment_id, message_id,
                            "committed", "not_requested", "unknown", False,
                            bool(previous), None, "request_history_unavailable",
                            replaces=replaces, history=history, notes=noted)
                elif receipt.stages[0].status == "unknown":
                    receipt = store.outcome(0, "committed")
                elif receipt.stages[0].status != "committed":
                    raise ReceiptConflict("recorded delivery has no compatible request attempt")
                if waits:
                    return held("committed", True)
            if waiting:
                check()
                return submit()
        # No task lock is held during any other native transport or any later receipt wait.
        return submit()
