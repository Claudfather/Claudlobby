"""One ordinary send to a bot, with a receipt but no transport replay.

The public caller must hold runtime mutation_admission for the whole operation.
This owner neither resolves a route nor verifies receiver delivery. After its
caller's receipt wait finds no receipt, repair_held_delivery may press the Enter
an idle, held box is waiting for (#2105); it never sends the payload again.
"""

from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
import json
import re
import sqlite3
import sys
from typing import Callable, Mapping
from uuid import UUID

from .message_context import HumanReplyRoute, MessageRoute
from .message_payload import (MESSAGE_EMITTER, PERMISSION_NOTICE_EMITTER, MessageBody, encode_communication, encode_transmission,
                              native_message_envelope, native_unlinked_report_envelope)
from .message_queries import pending_transmission_proof
from . import message_transport as _native_transport
from .message_transport import COMPACTING, SESSION_ABSENT, TransportOutcome, send as native_send
from . import planned_restart, stop_request, waiting_messages
from .planned_restart import HELD_CODE
from .plane.capture_policy import capture_mode
from .plane.db import connect_ro, db_file
from .plane.emit_api import _load_capture_config, emit_batch, validate_item
from .plane.fleet_events import fleet_event_request
from .plane.ids import ID_PATTERNS, mint_event_id, mint_msg_id
from .plane.schema_state import require_current_schema
from .recording_alerts import (ChannelOutcome, RecordingAlertOutcome,
                               clear_recording_degraded, notify_recording_degraded)
from .request_facts import expected_fact, reconcile_facts
from .request_receipts import (ReceiptConflict, RequestIntent, RequestReceipt, RequestStore, StagePlan,
                               TransportObservation, locked_request, same_native_route, semantic_digest)
from .report_payload import ReportPayload, encode_report_facts, refuse_bot_folder_artifacts
from .standalone.resources import PackageResources


class MessageConflict(ValueError):
    """Frozen scope, request or Plane proof conflicts; no native effect is authorized."""


class MessageIdentityUnavailable(RuntimeError):
    """A local human has no readable identity proof before native transport."""


@dataclass(frozen=True)
class MessageSendResult:
    request_id: str
    message_id: str
    delivery: str                 # submitted, held, failed, unknown; never receiver-verified
    recording: str                # committed, unrecorded, unknown
    request_persisted: bool
    replayed: bool
    ok: bool
    code: str
    exit_code: int
    retryable: bool = False
    alert: object | None = None
    native_returncode: int | None = None  # the transport's, when it observed one
    transport_reason: str | None = None  # the transport's words for a failed or unknown send


@dataclass(frozen=True)
class NativeAttemptReservation:
    attempt_no: int
    event_id: str
    previous: object | None
    new: bool
    retained: bool


@dataclass(frozen=True)
class RenderedNativeEnvelope:
    message_id: str
    body: str


@dataclass(frozen=True)
class NativeAttemptResult:
    delivery: str
    transmission_recording: str
    observation: TransportObservation | None
    request_persisted: bool
    replayed: bool
    attempt_no: int
    event_id: str


def _identity_proof(conn, route: MessageRoute | HumanReplyRoute) -> None:
    if isinstance(route, HumanReplyRoute):
        expected = (("fleet", route.selected.fleet.name, route.selected_fleet_uid, None),
                    ("actor", route.caller.alias, route.caller.uid, route.caller_fleet_uid),
                    ("actor", route.peer.alias, route.peer.uid, None))
    else:
        expected = (("fleet", route.selected.fleet.name, route.selected_fleet_uid, None),
                    ("fleet", route.peer_context.fleet.name, route.peer_fleet_uid, None),
                    ("actor", route.caller.alias, route.caller.uid, route.caller_fleet_uid),
                    ("actor", route.peer.alias, route.peer.uid, route.peer_fleet_uid),
                    ("actor", route.manager.alias, route.manager.uid, route.selected_fleet_uid))
    if isinstance(route, MessageRoute) and route.origin is not None:
        expected += (("fleet", route.origin.fleet.name, route.caller_fleet_uid, None),)
    for kind, alias, uid, parent in expected:
        row = conn.execute("SELECT uid, parent_uid FROM identity_registry WHERE kind=? AND alias=?",
                           (kind, alias)).fetchone()
        if row is None or row[0] != uid or (parent is not None and row[1] != parent):
            raise MessageConflict("frozen message identity is absent or foreign")


@contextmanager
def _reader(root: Path, route: MessageRoute):
    try:
        conn = connect_ro(db_file(root), timeout=2)
    except (FileNotFoundError, OSError, sqlite3.Error):
        yield None
        return
    with closing(conn):
        try:
            require_current_schema(conn)  # A wrong schema is admission failure, not O1.
            _identity_proof(conn, route)
        except sqlite3.Error:
            yield None
            return
        yield conn


def _proof(root: Path, route: MessageRoute, fact) -> str:
    with _reader(root, route) as conn:
        if conn is None:
            return "unknown"
        status = reconcile_facts(conn, fact if isinstance(fact, tuple) else (fact,)).status
    if status == "conflict":
        raise MessageConflict("stored message fact differs from frozen request")
    return status


def _record(root: Path, route: MessageRoute, raw: dict | tuple[dict, ...], fact, *, store, stage: int | None,
            attempt_no: int | None, persistence: list[bool]) -> str:
    """Only exact absence allows another Plane write; duplicate is not proof."""
    status = _proof(root, route, fact)
    if store is not None and persistence[0] and status in {"unrecorded", "committed"}:
        try:
            if stage is not None:
                old = store.load().stages[stage]
                if old.status in {"prepared", "unrecorded"}:
                    store.stage(stage)
            else:
                item = next(item for item in store.load().message_attempts
                            if item.attempt_no == attempt_no)
                if item.recording_status in {"prepared", "unrecorded"}:
                    store.stage_message_transmission(attempt_no)
        except OSError:
            persistence[0] = False
    if status == "unrecorded":
        try:
            emit_batch(root, list(raw) if isinstance(raw, tuple) else [raw], require_commit=True)
        except (OSError, sqlite3.Error):
            pass  # Reconciliation below decides whether a commit actually happened.
        status = _proof(root, route, fact)
    if store is not None and persistence[0] and status in {"committed", "unrecorded", "unknown"}:
        try:
            if stage is not None and store.load().stages[stage].status == "unknown":
                store.outcome(stage, status)
            elif stage is None and next(item for item in store.load().message_attempts
                                        if item.attempt_no == attempt_no).recording_status == "unknown":
                store.message_transmission_outcome(attempt_no, status)
        except OSError:
            persistence[0] = False
    return status


def _observation(result: TransportOutcome) -> TransportObservation:
    return TransportObservation(result.status, result.wire_sha256, result.wire_bytes,
                                result.native_returncode, result.reason)


def _idle_only(transport: Callable) -> Callable:
    """``transport``, sent only into an idle pane: just before its one native send,
    read_box asks whether a turn is running there, and the native send asks again
    (``idle_only``) on the capture it takes under the recipient's send lock, right
    before it types, since a turn can start while it waits for that lock or for a
    compaction. A busy or unreadable pane is a failed attempt that typed nothing.
    The native send keeps its own refusals of a box holding text or a menu. A
    report's uncertain retry sends through this, unless _refused_while_compacting."""
    def send(package, destination, **options):
        box = _native_transport.read_box(package, destination, busy=True)
        if box in _native_transport.NOT_IDLE:
            return TransportOutcome("failed", reason=_native_transport.NOT_IDLE[box])
        return transport(package, destination, idle_only=True, **options)
    return send


def _refused_while_compacting(receipt: RequestReceipt | None) -> bool:
    """Did a compaction refuse this request, and was nothing of it ever typed? A ``failed``
    attempt typed nothing. Then its retry is the first send it never had (#3041)."""
    seen = [item.observation for item in receipt.message_attempts] if receipt is not None else []
    return (all(item is not None and item.status == "failed" for item in seen)
            and any(item.reason == COMPACTING for item in seen))


def _may_be_in(receipt: RequestReceipt | None) -> bool:
    """Was this message ever typed, or can nobody tell? Only a recorded ``failed`` attempt typed nothing."""
    return receipt is not None and any(item.observation is None or item.observation.status != "failed"
                                       for item in receipt.message_attempts)


def _retry_has_no_submission_proof(root: Path, route: MessageRoute,
                                   message_id: str, prior) -> bool:
    """Receiver proof or a recorded submission forbids another native send.

    For an unobserved reservation, any row at its event ID also forbids retry:
    there is no expected projection with which to reconcile it. Unavailable
    proof never permits a retry. Recorded unknown/failed outcomes alone do not
    establish submission, so an explicit uncertain retry can still proceed.
    Proof for this message still awaiting ingest, queues that cannot be
    inspected, or a dead daemon behind the staged handshake forbid it too;
    unrelated queued work beside a live daemon does not.
    """
    if pending_transmission_proof(root, message_id) != "absent":
        return False
    with _reader(root, route) as conn:
        if conn is None:
            return False
        try:
            submitted = conn.execute(
                "SELECT 1 FROM events WHERE host_uid=? AND msg_id=? AND kind='transmission' "
                "AND event IN ('received', 'pane_submitted') LIMIT 1",
                (route.host_uid, message_id)).fetchone()
            if submitted is not None:
                return False
            if prior is None or prior.observation is not None:
                return True
            event_id = prior.transmission_event_id
            ledger = conn.execute("SELECT 1 FROM ingest_ledger WHERE event_id=?", (event_id,)).fetchone()
            row = conn.execute("SELECT 1 FROM events WHERE event_id=?", (event_id,)).fetchone()
        except sqlite3.Error:
            return False
        return ledger is None and row is None


def reserve_native_attempt(store: RequestStore | None, route: MessageRoute, receipt, *,
                           retry_uncertain: bool, persistence: list[bool],
                           strict: bool = False) -> NativeAttemptReservation:
    """One reservation under the caller's request lock; never acquires another lock.

    A strict task/report caller must already have prepared its frozen receipt.
    A missing O1 receipt is possible only for ordinary or unlinked communication.
    """
    if strict and (store is None or receipt is None or not persistence[0]):
        raise ReceiptConflict("strict native delivery requires a durable request receipt")
    prior = receipt.message_attempts[-1] if receipt and receipt.message_attempts else None
    if (receipt is not None and retry_uncertain
            and not _retry_has_no_submission_proof(route.selected.paths.root, route,
                                                   receipt.intent.message_id, prior)):
        raise ReceiptConflict("reserved native attempt may already have a recorded submission; "
                              "inspect request before retry")
    if prior is not None and not retry_uncertain:
        return NativeAttemptReservation(prior.attempt_no, prior.transmission_event_id,
                                        prior, False, True)
    event_id = mint_event_id()
    updated = receipt
    if store is not None and receipt is not None:
        try:
            updated = store.begin_native_attempt(event_id, retry_uncertain=retry_uncertain)
        except OSError:
            if strict:
                # A post-rename failure may have left a reservation. No send is
                # allowed until a later invocation inspects it under the lock.
                raise
            persistence[0] = False
            updated = store.load()
    retained = (updated is not None and bool(updated.message_attempts)
                and updated.message_attempts[-1].transmission_event_id == event_id)
    if strict and not retained:
        raise ReceiptConflict("strict native reservation could not be proved")
    attempt_no = (updated.attempt if retained else
                  receipt.attempt + 1 if receipt is not None else 1)
    return NativeAttemptReservation(attempt_no, event_id, None, True, retained)


def transmit_native_attempt(route: MessageRoute, package: PackageResources,
                            intent: RequestIntent, *, request_id: str,
                            reservation: NativeAttemptReservation, envelope: RenderedNativeEnvelope,
                            modes, parties: dict[str, str], persistence: list[bool],
                            store: RequestStore | None, at: datetime,
                            transport: Callable = native_send,
                            strict: bool = False) -> NativeAttemptResult:
    """The sole native/observation/transmission leg for frozen message effects.

    A replay may revalidate or record retained facts; it never calls transport.
    The caller remains responsible for its separate communication/task batch.
    """
    if (not isinstance(envelope, RenderedNativeEnvelope) or
            envelope.message_id != intent.message_id or not isinstance(envelope.body, str) or
            not same_native_route(intent.route, route.receipt_binding(), intent.operation)):
        raise MessageConflict("native envelope or route differs from frozen request")
    prior = reservation.previous
    if reservation.new:
        try:
            native = transport(package, route.peer_destination,
                               message_id=intent.message_id, body=envelope.body)
            if not isinstance(native, TransportOutcome):
                native = TransportOutcome("unknown")
        except Exception:
            native = TransportOutcome("unknown")
        observation = _observation(native)
        observation_retained = False
        if store is not None and reservation.retained:
            try:
                store.observe_message_transport(reservation.attempt_no, observation)
                observation_retained = True
            except OSError:
                persistence[0] = False
    else:
        observation = prior.observation
        observation_retained = observation is not None
    tx_status = "unknown"
    if observation is not None:
        try:
            tx_raw = encode_transmission(intent, observation, request_id=request_id,
                                         attempt_no=reservation.attempt_no,
                                         event_id=reservation.event_id,
                                         occurred_at=at.isoformat())
            tx_item, _ = validate_item(tx_raw, modes)
            tx_fact = expected_fact(tx_item, host_uid=route.host_uid,
                                    fleet_uid=route.selected_fleet_uid, parties=parties)
            if (prior is not None and prior.transmission_fact is not None
                    and prior.transmission_fact != tx_fact and observation.status == "unknown"
                    and observation.wire_sha256 is not None):
                # A release before #3001 recorded an `unknown` row without its wire
                # proof; a replay of that request keeps the projection it retained.
                tx_raw = encode_transmission(
                    intent, replace(observation, wire_sha256=None, wire_bytes=None),
                    request_id=request_id, attempt_no=reservation.attempt_no,
                    event_id=reservation.event_id, occurred_at=at.isoformat())
                tx_item, _ = validate_item(tx_raw, modes)
                tx_fact = expected_fact(tx_item, host_uid=route.host_uid,
                                        fleet_uid=route.selected_fleet_uid, parties=parties)
            if prior is not None and prior.transmission_fact is not None and prior.transmission_fact != tx_fact:
                raise ReceiptConflict("retained transmission projection changed")
            if store is not None and observation_retained:
                try:
                    store.prepare_message_transmission(reservation.attempt_no, tx_fact)
                except OSError:
                    persistence[0] = False
            tx_status = _record(route.selected.paths.root, route, tx_raw, tx_fact, store=store,
                                stage=None, attempt_no=reservation.attempt_no,
                                persistence=persistence)
        except Exception:
            if not reservation.new:
                raise  # A replay has no new effect, so an invalid projection is a refusal.
            tx_status = "unknown"  # Preserve the observed native result after a post-send failure.
    return NativeAttemptResult(observation.status if observation is not None else "unknown",
                               tx_status, observation, persistence[0], not reservation.new,
                               reservation.attempt_no, reservation.event_id)


def send_committed_native_attempt(route: MessageRoute, package: PackageResources,
                                  store: RequestStore, receipt: RequestReceipt,
                                  envelope: RenderedNativeEnvelope, *, request_id: str,
                                  retry_uncertain: bool = False, idle_only: bool = False,
                                  transport: Callable = native_send) -> NativeAttemptResult:
    """Notify after a proved task/report batch, using the caller's held request store.

    The caller commits the recording batch under its task lock, then releases
    that lock before entering here. A failed notification never replays that
    batch. No request lock is acquired here, and no O1 best-effort path applies.
    With ``idle_only`` (a report's uncertain retry) the send types only into an
    idle pane (_idle_only).
    A linked report and an assignment delivery can be run again with --retry-uncertain,
    so a compaction that outlives the wait refuses them (``send``'s ``repeatable``). A
    nudge, a feedback and a recheck digest go out once, so they go in then.
    """
    if (not isinstance(store, RequestStore) or not isinstance(receipt, RequestReceipt)
            or receipt.request_id != request_id or receipt.intent.operation not in {
                "task.nudge", "task.recheck", "task.feedback", "assignment.deliver", "assignment.progress", "assignment.block",
                "assignment.return", "assignment.complete", "assignment.fail"}):
        raise MessageConflict("strict native attempt requires a frozen task or linked report request")
    if receipt.intent.operation == "task.feedback" and retry_uncertain:
        raise MessageConflict("feedback notification cannot retry an uncertain attempt")
    if (not isinstance(envelope, RenderedNativeEnvelope) or
            not isinstance(envelope.body, str)):
        raise MessageConflict("typed rendered native envelope required")
    store.assert_locked()
    if store.load() != receipt:
        raise ReceiptConflict("request changed before native notification")
    intent = receipt.intent
    if (not same_native_route(intent.route, route.receipt_binding(), intent.operation)
            or intent.message_id != envelope.message_id
            or package != route.selected.paths.package
            or intent.host_uid != route.host_uid or intent.fleet_uid != route.selected_fleet_uid
            or intent.caller_uid != route.caller.uid or intent.recipient_uid != route.peer.uid):
        raise ReceiptConflict("native notification differs from frozen request or route")
    if receipt.stages[0].status != "committed":
        raise ReceiptConflict("strict native attempt requires committed recording")
    with _reader(route.selected.paths.root, route) as conn:
        if conn is None:
            raise MessageConflict("strict recording proof is unavailable")
        proof = reconcile_facts(conn, intent.stages[0].facts)
        if proof.status != "committed":
            raise MessageConflict("strict recording fact is absent, unavailable or conflicting")
    modes = _load_capture_config(route.selected.paths.root)
    persistence = [True]
    reservation = reserve_native_attempt(store, route, receipt,
                                         retry_uncertain=retry_uncertain,
                                         persistence=persistence, strict=True)
    at = datetime.now(timezone.utc)
    parties = {route.caller.alias: route.caller.uid, route.peer.alias: route.peer.uid}
    if intent.operation.startswith("assignment."):
        transport = partial(transport, repeatable=True)
        # The manager may still be finishing the turn that assigned this work.
        # Wait only on the first linked report attempt, never on a self-report.
        if (intent.operation != "assignment.deliver" and route.peer_destination.agent_cli == "codex"
                and route.caller.uid != route.peer.uid and not receipt.message_attempts and not retry_uncertain):
            transport = partial(transport, wait_for_turn=True)
    if idle_only and not _refused_while_compacting(receipt):
        transport = _idle_only(transport)
    if intent.operation == "task.feedback":
        # JSON quoting can expand the accepted 16 KiB comment to about 96 KiB.
        # Allow the native lock/chunk/display budgets without changing pacing,
        # replay policy or the shorter deadline used by other operations.
        transport = partial(transport, timeout=120)
    return transmit_native_attempt(route, package, intent, request_id=request_id,
                                   reservation=reservation, envelope=envelope, modes=modes,
                                   parties=parties, persistence=persistence, store=store, at=at,
                                   transport=transport, strict=True)


def _held_for_restart(route: MessageRoute, result: NativeAttemptResult, *, request_id: str,
                      message_id: str, kind: str, parent_message_id: str | None,
                      body: MessageBody, modes: dict) -> bool:
    """Hold a send whose recipient's session was gone because an update is restarting it.

    Only the transport's own "session not found" counts, or its refusal during a
    compaction, whose lease can outlive that session; both typed nothing. And only
    while the recipient's planned-restart marker names the update still running. The
    restore delivers the held copy once; anything that cannot be kept is the
    ordinary failure it was. A fleet that keeps message metadata only keeps no
    held text either: its sends fail as before.
    """
    if (result.delivery != "failed" or result.observation is None
            or result.observation.reason not in (SESSION_ABSENT, COMPACTING)
            or capture_mode(modes, route.selected.fleet.name) != "full"):
        return False
    root = route.selected.paths.root
    bot_dir = route.peer_context.paths.bot_runtime(planned_restart.bot_of(route.peer.alias))
    marker = planned_restart.active(bot_dir, root)
    # A bot that is to stop takes nothing new, also not for after the update.
    if marker is None or stop_request.on_record(root, bot_dir) is not None:
        return False
    record = planned_restart.held_record(route, request_id=request_id, message_id=message_id, kind=kind,
                                         parent_message_id=parent_message_id, body=body.text, marker=marker,
                                         transmission_event_id=result.event_id)
    try:
        path = planned_restart.hold(root, record)
    except (OSError, ValueError):
        return False
    # The restore may have cleared the marker and listed the held messages meanwhile:
    # then nothing would deliver this copy, so it stays the failure it was.
    if planned_restart.active(bot_dir, root) is None:
        path.unlink(missing_ok=True)
        return False
    return True


def send_message(route: MessageRoute, package: PackageResources, body: MessageBody, *,
                 request_id: str, kind: str = "chat", retry_uncertain: bool = False,
                 parent_message_id: str | None = None,
                 require_durable_request: bool = False, replay_only: bool = False,
                 trusted_tiers: Mapping[str, str], repeatable: bool = False, idle_only: bool = False,
                 keep: Callable[[str], None] | None = None, waiting: str | None = None,
                 ended: str | None = None, transport: Callable = native_send,
                 notify: Callable = notify_recording_degraded,
                 clear: Callable = clear_recording_degraded,
                 _report: ReportPayload | None = None,
                 _held_attempt: tuple[str, Path, dict, RequestStore] | None = None,
                 provenance: dict | None = None,
                 emitter: str = MESSAGE_EMITTER) -> MessageSendResult:
    """Send once under caller-held runtime admission; inspect or explicitly retry later.

    ReceiptBusy/ReceiptError/MessageConflict and capture-policy failures are
    refusals. Recording outages alone permit the ordinary native attempt (O1).
    IDs and route are frozen before any effect. No request body enters a receipt.
    ``require_durable_request`` refuses before transport unless preparation and
    the native reservation were durably retained. Later recording failures still
    leave an uncertain outcome to inspect, never permission to send again.
    ``provenance`` goes on a newly prepared receipt only, outside its intent.
    ``repeatable`` says that the caller can run this request again (``retry_uncertain``):
    a compaction that outlives the transport's wait then refuses the send, and nothing is
    typed. A person's message and one held for an update go out once, so they go in, and
    so does a send whose recording failed, since a retry needs that record.
    With ``idle_only`` (a report's uncertain retry) the send types only into an idle pane
    (_idle_only), unless _refused_while_compacting.
    A message held for an update (_held_for_restart) goes out once, by the update's restore
    (``_held_attempt``). While its copy waits, any other run of the request sends nothing, the
    uncertain retry included, and answers ``held`` as the first one did.
    ``keep`` makes a new message wait until its recipient is free (#3578): it is called with the
    message's ID just before the message goes on record, so that a process killed in between leaves
    no message on record that nothing delivers, and nothing is tried. Until its copy
    (waiting_messages) is gone, every run of the request answers ``held`` and sends nothing, but for
    the framework's own delivery from that copy (``waiting``: what the copy waited for). For ``idle`` that one
    types only into an idle pane, for ``box`` also while a turn runs, as a first send does. Either types
    never again once an attempt may have reached it. With ``ended`` it does not look at the pane
    and types nothing: the message has ended, and this is the reason that its failed attempt records.
    """
    if not isinstance(route, MessageRoute) or not isinstance(body, MessageBody):
        raise MessageConflict("frozen route and validated body required")
    if (route.origin is not None and route.selected.paths.root != route.origin.paths.root
            or route.selected.paths.root != route.peer_context.paths.root
            or package != route.selected.paths.package):
        raise MessageConflict("message route and package differ")
    if (route.peer_destination.root != route.selected.paths.root
            or route.manager_destination.root != route.selected.paths.root
            or route.peer_destination.fleet != route.peer_context.fleet.name
            or route.manager_destination.fleet != route.selected.fleet.name
            or route.origin is not None and not route.caller.alias.startswith(
                f"bot:{route.origin.fleet.name}/")
            or route.origin is None and (not route.caller.alias.startswith("human:")
                                         or route.caller_fleet_uid is not None)):
        raise MessageConflict("native destination or caller differs from frozen route")
    try:
        if str(UUID(request_id)) != request_id:
            raise ValueError("noncanonical")
    except (ValueError, AttributeError) as exc:
        raise MessageConflict("canonical request UUID required") from exc
    if _report is not None:
        if (route.origin is None or not isinstance(_report, ReportPayload) or body.text != _report.to_body()
                or parent_message_id is not None or kind != "chat"
                or route.origin.fleet.name != route.selected.fleet.name
                or route.caller_fleet_uid != route.selected_fleet_uid
                or route.peer_fleet_uid != route.selected_fleet_uid
                or route.peer != route.manager
                or route.peer_destination != route.manager_destination
                or route.manager.alias != (
                    f"bot:{route.selected.fleet.name}/{route.selected.fleet.manager}")
                or route.manager_destination.session != route.selected.fleet.manager):
            raise MessageConflict("unlinked report requires its frozen fleet manager and typed body")
        operation = "fleet.reports.submit"
    elif parent_message_id is None:
        if kind not in {"question", "notice", "chat"}:
            raise MessageConflict("ordinary send kind must be question, notice or chat")
        operation = "message.send"
    else:
        if kind != "answer" or not isinstance(parent_message_id, str) or not re.fullmatch(
                ID_PATTERNS["msg"], parent_message_id):
            raise MessageConflict("reply requires an exact parent message ID and answer kind")
        operation = "message.reply"
    root = route.selected.paths.root
    try:
        if (root / "state/host-uid").read_text().strip() != route.host_uid:
            raise MessageConflict("active host identity differs from frozen route")
    except OSError as exc:
        raise MessageConflict("active host identity is unavailable") from exc
    if route.origin is None:
        # Unlike generated callers, a human has no retained activation UID.
        # Prove the existing registry binding before creating request state.
        with _reader(root, route) as conn:
            if conn is None:
                raise MessageIdentityUnavailable("local human identity proof is unavailable")

    modes = _load_capture_config(root)  # Invalid capture policy is a refusal.
    if _report is not None:
        semantic_input = {"report": body.text.encode("utf-8")}
    elif parent_message_id is not None:
        semantic_input = {"body": body.text.encode("utf-8"), "kind": kind,
                          "parent_message_id": parent_message_id}
    else:
        semantic_input = {"body": body.text.encode("utf-8"), "kind": kind}
    semantic = semantic_digest(semantic_input)
    parties = {route.caller.alias: route.caller.uid, route.peer.alias: route.peer.uid}
    persistence = [True]
    at = datetime.now(timezone.utc)

    def run(store):
        existing = store.load() if store is not None else None
        if _held_attempt is not None:
            # Under this same request lock, consume only the absence that created the hold.
            # A later reservation is conclusive even if its outcome was never saved.
            # The sender may have withdrawn a provisional copy while we waited for this lock.
            attempt, path, held, _ = _held_attempt
            if path.is_symlink() or json.loads(path.read_text(encoding="utf-8")) != held:
                raise ReceiptConflict("held message changed before reservation")
            prior = existing.message_attempts[-1] if existing and existing.message_attempts else None
            if (not require_durable_request or not retry_uncertain or prior is None
                    or prior.transmission_event_id != attempt or prior.observation is None
                    or prior.observation.status != "failed" or prior.observation.reason not in (SESSION_ABSENT, COMPACTING)):
                raise ReceiptConflict("held message no longer matches its failed attempt")
        if replay_only and (existing is None or retry_uncertain):
            raise ReceiptConflict("unresolved send requires an existing request and no new transmission")
        if existing is not None:
            old = existing.intent
            if (old.operation != operation or old.operation_version != 1
                    or old.host_uid != route.host_uid or old.fleet_uid != route.selected_fleet_uid
                    or old.caller_uid != route.caller.uid or old.recipient_uid != route.peer.uid
                    or old.semantic_sha256 != semantic
                    or not same_native_route(old.route, route.receipt_binding(), operation)):
                raise ReceiptConflict("request UUID already has different message semantics or route")
            waits = not waiting and waiting_messages.find(root, old.message_id) is not None
            if not existing.message_attempts and not retry_uncertain and not waits:
                # An O1 invocation might have sent after a failed reservation.
                # A prepared-only receipt therefore cannot authorize a resend.
                raise ReceiptConflict("prepared message requires an explicit uncertain retry")
            message_id = old.message_id
            event_ids = tuple(fact.event_id for fact in old.stages[0].facts)
            if len(event_ids) != (2 if _report is not None else 1):
                raise ReceiptConflict("frozen message fact count differs from operation")
        else:
            if _report is not None:
                refuse_bot_folder_artifacts(_report)
            waits, message_id = keep is not None, mint_msg_id()
            event_ids = (mint_event_id(), mint_event_id()) if _report is not None else (mint_event_id(),)
        frozen_route = existing.intent.route if existing is not None else route.receipt_binding()
        intent = RequestIntent(operation, 1, route.host_uid, route.selected_fleet_uid,
                               route.caller.uid, route.peer.uid, semantic,
                               (StagePlan("recording"), StagePlan("delivery")),
                               message_id=message_id, route=frozen_route)
        def _facts(emitter_name):
            if _report is not None:
                made = encode_report_facts(_report, fleet=route.selected.fleet.name,
                                           sender=route.caller.alias, recipient=route.manager.alias,
                                           msg_id=message_id, event_ids=event_ids,
                                           occurred_at=at.isoformat(), link=None, session_uid=route.session_uid)
            else:
                made = encode_communication(intent, body, request_id=request_id,
                                            event_id=event_ids[0], occurred_at=at.isoformat(),
                                            kind=None if parent_message_id else kind,
                                            parent_message_id=parent_message_id, emitter=emitter_name,
                                            session_uid=route.session_uid)
            made_raws = made if isinstance(made, tuple) else (made,)
            return made, tuple(expected_fact(validate_item(item, modes)[0], host_uid=route.host_uid,
                                             fleet_uid=route.selected_fleet_uid, parties=parties)
                               for item in made_raws)

        if existing is None:
            raw, facts = _facts(emitter)
        else:
            # A replay keeps the emitter its receipt recorded: an older release prepared the notice under
            # the default, a rolled-back one under the notice marker. Any other emitter fails closed.
            for candidate in (MESSAGE_EMITTER, PERMISSION_NOTICE_EMITTER):
                raw, facts = _facts(candidate)
                if existing.intent.stages[0].facts == facts:
                    break
            else:
                raise ReceiptConflict("capture policy or communication projection changed")
        raws = raw if isinstance(raw, tuple) else (raw,)
        intent = RequestIntent(operation, 1, route.host_uid, route.selected_fleet_uid,
                               route.caller.uid, route.peer.uid, semantic,
                               (StagePlan("recording", facts), StagePlan("delivery")),
                               message_id=message_id, route=frozen_route)
        if keep is not None and existing is None:
            keep(message_id)
        if existing is not None:
            if existing.intent.stages[0].facts != facts:
                raise ReceiptConflict("capture policy or communication projection changed")
            receipt = existing
            intent = existing.intent
        elif store is not None:
            try:
                receipt = store.prepare(intent, provenance=provenance)
            except OSError as exc:
                if require_durable_request:
                    raise ReceiptConflict("durable request preparation failed; inspect the request") from exc
                persistence[0] = False
                # A failure after rename may still have left the prepare
                # visible. Inspect under the held lock; never assume absence.
                receipt = store.load()
                if receipt is not None and receipt.intent != intent:
                    raise ReceiptConflict("request UUID changed during failed prepare")
        else:
            receipt = None

        if waits:
            # No attempt has begun, so the request's own stages stay prepared until the delivery.
            comm_status = _record(root, route, raw, facts, store=None, stage=None,
                                  attempt_no=None, persistence=persistence)
            return MessageSendResult(request_id, message_id, "held", comm_status, persistence[0],
                                     existing is not None, True, waiting_messages.CODE, 0)

        def copy_waits() -> bool:
            return (existing is not None and _held_attempt is None
                    and message_id in planned_restart.held_message_ids(root))

        try:
            reservation = reserve_native_attempt(store, route, receipt,
                                                 retry_uncertain=(retry_uncertain and not copy_waits()
                                                                  and not (waiting and _may_be_in(receipt))),
                                                 persistence=persistence,
                                                 strict=require_durable_request)
        except OSError as exc:
            if not require_durable_request:
                raise
            raise ReceiptConflict("durable native reservation failed; inspect the request") from exc

        comm_status = _record(root, route, raw, facts, store=store, stage=0,
                              attempt_no=None, persistence=persistence)
        envelope = RenderedNativeEnvelope(
            message_id, (native_unlinked_report_envelope(
                intent, body, request_id=request_id,
                recording_degraded=(comm_status != "committed" or not persistence[0]))
                if _report is not None else native_message_envelope(
                    intent, body, request_id=request_id,
                    kind=None if parent_message_id else kind,
                    parent_message_id=parent_message_id,
                    recording_degraded=(comm_status != "committed" or not persistence[0]))))
        native = transport
        if repeatable and comm_status == "committed" and persistence[0]:
            native = partial(native, repeatable=True)
        if ended is not None:
            def native(*_args, **_options):
                return TransportOutcome("failed", reason=ended)
        elif waiting == "idle" or idle_only and not _refused_while_compacting(receipt):
            native = _idle_only(native)
        native_result = transmit_native_attempt(route, package, intent, request_id=request_id,
                                                reservation=reservation, envelope=envelope,
                                                modes=modes, parties=parties, persistence=persistence,
                                                store=store, at=at, transport=native)
        delivery, tx_status = native_result.delivery, native_result.transmission_recording
        # A process killed during transport left no observation to record. That
        # is unknown delivery, not evidence of a recording outage. Do not invent
        # a transmission fact or page the fleet merely because of this replay.
        unobserved_replay = native_result.replayed and native_result.observation is None
        recording = (comm_status if unobserved_replay else
                     "committed" if comm_status == tx_status == "committed" else
                     "unrecorded" if "unrecorded" in (comm_status, tx_status) and
                     "unknown" not in (comm_status, tx_status) else "unknown")
        degraded = recording != "committed" or not persistence[0]
        alert = None
        # Strict owner replay inspects retained evidence only. An absent or
        # expired alert debounce must not turn it into a new outbound page.
        if degraded and not (require_durable_request and not reservation.new):
            component = ("request_receipt" if not persistence[0] else
                         ("report_intent" if _report is not None else "message_intent")
                         if comm_status != "committed" else "transmission_record")
            try:
                alert = notify(route.selected, package, route.manager_destination,
                               request_id=request_id, component=component, at=at,
                               trusted_tiers=trusted_tiers)
            except Exception:
                alert = RecordingAlertOutcome(ChannelOutcome("failed", None, "adapter_error"),
                                              ChannelOutcome("failed", None, "adapter_error"))
                print(f"recording-alert: fleet={route.selected.fleet.name} request={request_id} "
                      "status=failed", file=sys.stderr)
        elif reservation.new:
            try:
                clear(route.selected, package, route.manager_destination,
                      request_id=request_id,
                      component="unlinked_report" if _report is not None else "ordinary_message", at=at)
            except Exception:
                pass
        code = ("recording_degraded" if degraded else
                "submitted" if delivery == "submitted" else "transport_" + delivery)
        # Only a fresh, clean, retained message send is held; a report never is. A replay answers so while its
        # copy waits. That is looked up again here, since the restore may have taken the copy meanwhile.
        if not degraded and delivery == "failed" and (copy_waits() or (
                _report is None and _held_attempt is None and not waiting and reservation.new and store is not None
                and _held_for_restart(route, native_result, request_id=request_id, message_id=message_id,
                                      kind=kind, parent_message_id=parent_message_id, body=body,
                                      modes=modes))):
            delivery, code = "held", HELD_CODE
        accepted = not degraded and delivery in ("submitted", "held")
        return MessageSendResult(request_id, message_id, delivery, recording,
                                 persistence[0], native_result.replayed, accepted,
                                 code, 11 if degraded else (0 if accepted else 5),
                                 alert=alert,
                                 native_returncode=(native_result.observation.native_returncode
                                                    if native_result.observation else None),
                                 transport_reason=(native_result.observation.reason
                                                   if native_result.observation else None))

    # Distinguish unavailable request persistence from an existing receipt.
    # A failed read after lock acquisition never becomes a fresh send.
    try:
        if _held_attempt is None:
            lock = locked_request(root, route.selected_fleet_uid, request_id)
        else:
            # The drain already holds this request while deciding whether to send.
            held_store = _held_attempt[3]
            directory = root.resolve(strict=True) / "state/requests" / route.selected_fleet_uid
            if held_store.path != directory / (request_id + ".json"):
                raise ReceiptConflict("held request lock differs from the selected request")
            held_store.assert_locked()
            lock = nullcontext(held_store)
        store = lock.__enter__()
    except OSError as exc:
        if require_durable_request:
            raise ReceiptConflict("durable request history cannot be locked") from exc
        path = root / "state/requests" / route.selected_fleet_uid / (request_id + ".json")
        try:
            path.lstat()
        except FileNotFoundError:
            persistence[0] = False
            with _reader(root, route) as conn:
                if route.origin is None and conn is None:
                    raise MessageIdentityUnavailable("local human identity proof is unavailable")
                return run(None)
        except OSError as exc:
            raise ReceiptConflict("existing request history cannot be inspected") from exc
        raise ReceiptConflict("existing request history cannot be locked")
    try:
        with _reader(root, route) as conn:
            if route.origin is None and conn is None:
                raise MessageIdentityUnavailable("local human identity proof is unavailable")
            return run(store)
    finally:
        lock.__exit__(None, None, None)


def send_unlinked_report(route: MessageRoute, package: PackageResources, report: ReportPayload, *,
                         request_id: str, retry_uncertain: bool = False,
                         trusted_tiers: Mapping[str, str],
                         transport: Callable = native_send,
                         notify: Callable = notify_recording_degraded,
                         clear: Callable = clear_recording_degraded) -> MessageSendResult:
    """Report to this fleet's manager without consulting or changing task state.

    Its uncertain retry types only into an idle pane (send_message's ``idle_only``)."""
    if not isinstance(report, ReportPayload):
        raise MessageConflict("typed report payload required")
    return send_message(route, package, MessageBody(report.to_body()), request_id=request_id,
                        retry_uncertain=retry_uncertain, trusted_tiers=trusted_tiers, repeatable=True,
                        idle_only=retry_uncertain, transport=transport,
                        notify=notify, clear=clear, _report=report)


def record_reply_to_human(route: HumanReplyRoute, package: PackageResources, body: MessageBody, *,
                          request_id: str, parent_message_id: str | None) -> MessageSendResult:
    """Record a bot's answer to its human sender; carry it nowhere (#2068).

    A human has no pane, so nothing is submitted and no transmission is
    written: delivery stays not_requested. The answer is the recorded
    communication, linked to its question, which the asking session reads
    with `message wait --for reply`. With no carrier to fall back on, the
    request is durable before any write, and an unproven recording fails.

    With no parent (None) it is the lead's one opening to the person who holds
    its team's message grant (``message open``, ``resolve_owner_opening_route``):
    an ordinary ``message.send`` of kind chat, recorded the same way.
    """
    if not isinstance(route, HumanReplyRoute) or not isinstance(body, MessageBody):
        raise MessageConflict("frozen human reply route and validated body required")
    root = route.selected.paths.root
    if package != route.selected.paths.package or route.origin.paths.root != root:
        raise MessageConflict("human reply route and package differ")
    try:
        if str(UUID(request_id)) != request_id:
            raise ValueError("noncanonical")
    except (ValueError, AttributeError) as exc:
        raise MessageConflict("canonical request UUID required") from exc
    opening = parent_message_id is None
    if not opening and (not isinstance(parent_message_id, str)
                        or not re.fullmatch(ID_PATTERNS["msg"], parent_message_id)):
        raise MessageConflict("reply requires an exact parent message ID")
    operation = "message.send" if opening else "message.reply"
    try:
        if (root / "state/host-uid").read_text().strip() != route.host_uid:
            raise MessageConflict("active host identity differs from frozen route")
    except OSError as exc:
        raise MessageConflict("active host identity is unavailable") from exc
    modes = _load_capture_config(root)  # Invalid capture policy is a refusal.
    semantic = semantic_digest({"body": body.text.encode("utf-8"), "kind": "chat"} if opening else
                               {"body": body.text.encode("utf-8"), "kind": "answer",
                                "parent_message_id": parent_message_id})
    parties = {route.caller.alias: route.caller.uid, route.peer.alias: route.peer.uid}
    binding = route.receipt_binding(parent_message_id)
    at = datetime.now(timezone.utc)
    persistence = [True]
    with locked_request(root, route.selected_fleet_uid, request_id) as store:
        existing = store.load()
        if existing is not None:
            old = existing.intent
            if (old.operation != operation or old.operation_version != 1
                    or old.host_uid != route.host_uid or old.fleet_uid != route.selected_fleet_uid
                    or old.caller_uid != route.caller.uid or old.recipient_uid != route.peer.uid
                    or old.semantic_sha256 != semantic or not same_native_route(old.route, binding)
                    or len(old.stages[0].facts) != 1):
                raise ReceiptConflict("request UUID already has different message semantics or route")
            message_id, event_id = old.message_id, old.stages[0].facts[0].event_id
        else:
            message_id, event_id = mint_msg_id(), mint_event_id()
        frozen = existing.intent.route if existing is not None else binding
        draft = RequestIntent(operation, 1, route.host_uid, route.selected_fleet_uid,
                              route.caller.uid, route.peer.uid, semantic, (StagePlan("recording"),),
                              message_id=message_id, route=frozen)
        raw = encode_communication(draft, body, request_id=request_id, event_id=event_id,
                                   occurred_at=at.isoformat(), parent_message_id=parent_message_id,
                                   session_uid=route.session_uid)
        facts = (expected_fact(validate_item(raw, modes)[0], host_uid=route.host_uid,
                               fleet_uid=route.selected_fleet_uid, parties=parties),)
        if existing is not None:
            if existing.intent.stages[0].facts != facts:
                raise ReceiptConflict("capture policy or communication projection changed")
            receipt = existing
        else:
            receipt = store.prepare(RequestIntent(
                operation, 1, route.host_uid, route.selected_fleet_uid, route.caller.uid,
                route.peer.uid, semantic, (StagePlan("recording", facts),),
                message_id=message_id, route=frozen))
        if receipt.stages[0].status != "committed":
            store.begin_attempt()  # each invocation that may write is its own attempt
        status = _record(root, route, raw, facts, store=store, stage=0, attempt_no=None,
                         persistence=persistence)
    committed = status == "committed"
    return MessageSendResult(request_id, message_id, "not_requested", status, persistence[0],
                             existing is not None, committed, "ok" if committed else "unavailable",
                             0 if committed else 6, retryable=not committed)


# --- the receipt-gated idle Enter repair (#2105) ------------------------------------
# The transport presses Enter once and never verifies it (PANE_SEND_VERIFY_TICKS=0),
# and defers this repair to its owner. It supersedes S2-03's "no automatic Enter
# repair" (documentation/plans/archive/2026-09-30-unified-cli-finalization.md) for one
# case only: a box that still holds this message's text, or one paste chip in a box that
# was empty just before the send, in a pane where pane_is_busy sees no running turn
# and no menu is open, gets at most the two Enters the operator recipe and Chris's
# rule for clog allow. The payload itself is never sent twice.

_REPAIR_RECHECK_S = 12
# The looks after which the message may be in, its receipt only late: a turn runs, or the box holds nothing to submit.
_MAY_BE_IN = frozenset({"busy", "not-held"})


@dataclass(frozen=True)
class EnterRepairAttempt:
    at: str
    verdict: str
    pressed: bool
    match: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class HeldDeliveryRepair:
    attempts: tuple[EnterRepairAttempt, ...]
    recording: str  # committed, unknown, or not_requested when nothing was pressed

    @property
    def pressed(self) -> int:
        return sum(1 for attempt in self.attempts if attempt.pressed)

    @property
    def match(self) -> str | None:
        first = next((attempt for attempt in self.attempts if attempt.pressed), None)
        if first is None or first.match is None:
            return None
        return "chip" if first.match.startswith("chip") else first.match

    def as_dict(self) -> dict:
        return {"pressed": self.pressed, "match": self.match, "recording": self.recording,
                "attempts": [asdict(attempt) for attempt in self.attempts]}


def read_recipient_box(route: MessageRoute, package: PackageResources) -> str:
    """read_box for this route's recipient, taken just before a send (#2105): a
    paste chip carries no message id, so the repair presses one only when the
    box was ``empty`` before the send."""
    return _native_transport.read_box(package, route.peer_destination)


def repair_held_delivery(route: MessageRoute, package: PackageResources, message_id: str, *,
                         observe: Callable[[float], object], first, recheck_s: float | None = None,
                         box_before: str | None = None, press=None, record=None, now=None):
    """Press the Enter a held delivery is waiting for, at most twice (#2105).

    ``first`` is the caller's receipt observation after its own wait. Only when it
    found no receipt (``missing`` or ``no_history``; never ``unavailable``, where the
    proof is still queued) does this look at the recipient's box. Each look presses
    ONE Enter, and only on the pane reader's text, tail or chip verdict; a chip only
    when ``box_before`` (the owner's read_box just before its send) is ``empty``,
    since a chip carries no message id. An owner that sent nothing itself, a
    repeated request, passes None: it presses only on text that carries this
    message's id. A chip, and a text taller than the window, stay in the box then,
    and the caller reads ``chip-unproven`` or ``tail-unproven`` as the look's
    verdict and that the delivery is not confirmed. A second look
    comes only after a further ``recheck_s`` receipt wait (``observe``) found no
    receipt, and presses only on the same match: a first Enter can only strip the CR
    a swallowed Enter left in the box (#1236), and the second then submits. Never a
    third Enter, never the payload. Any press is recorded on the Plane as
    ``delivery_enter_repaired`` with every look, so a held, then repaired delivery
    is visible and a misfire on someone else's paste can be found. It is recorded
    even when a receipt read after the press raises; the error then goes on up.

    A look that presses nothing because a turn runs (``busy``) or because the box holds
    nothing to submit (``not-held``) gives a late receipt one more ``recheck_s``, and no
    look follows it. An open menu reads ``not-held`` too: there the wait finds nothing.
    Any other look that presses nothing ends at once.

    Returns ``(None, first)`` when no look was due, else ``(repair, observation)``
    with the last receipt observation."""
    if getattr(first, "receipt_observation", None) not in {"missing", "no_history"}:
        return None, first
    press = press or _native_transport.press_held_enter
    clock = now or (lambda: datetime.now(timezone.utc))
    wait = _REPAIR_RECHECK_S if recheck_s is None else recheck_s
    attempts: list[EnterRepairAttempt] = []
    observed, expect = first, None
    recording = "not_requested"
    try:
        for _look in (1, 2):
            at = clock()
            outcome = press(package, route.peer_destination, message_id=message_id, expect=expect,
                            before=box_before)
            attempts.append(EnterRepairAttempt(at.isoformat(), outcome.verdict, outcome.pressed,
                                               outcome.match, outcome.reason))
            if not outcome.pressed and outcome.verdict not in _MAY_BE_IN:
                break
            expect = outcome.match
            observed = observe(wait)
            if not outcome.pressed or getattr(observed, "receipt_observation", None) == "received":
                break
    finally:
        # A press is recorded even when the receipt read after it raised.
        if any(attempt.pressed for attempt in attempts):
            recording = (record or _record_enter_repair)(route, message_id, tuple(attempts), observed)
    return HeldDeliveryRepair(tuple(attempts), recording), observed


def _record_enter_repair(route: MessageRoute, message_id: str,
                         attempts: tuple[EnterRepairAttempt, ...], observed) -> str:
    """One fleet event on the recipient: what was matched and every look."""
    at = datetime.now(timezone.utc)
    pressed = next(attempt for attempt in attempts if attempt.pressed)
    chip = pressed.match if pressed.match and pressed.match.startswith("chip") else None
    raw = fleet_event_request(
        "delivery_enter_repaired", fleet=route.peer_destination.fleet, subject_kind="actor",
        subject=route.peer.alias, source="message",
        data={"msg_id": message_id, "sender": route.caller.alias,
              "match": "chip" if chip else pressed.match, "chip": chip,
              "enters": sum(1 for attempt in attempts if attempt.pressed),
              "attempts": [asdict(attempt) for attempt in attempts],
              "receipt": getattr(observed, "receipt_observation", None)},
        occurred_at=at.isoformat(), legacy_ts=at.isoformat(),
        key=f"delivery_enter_repaired:{message_id}")
    try:
        recorded = emit_batch(route.selected.paths.root, [raw], require_commit=True)[0]
    except Exception:
        return "unknown"
    return "committed" if recorded.status in {"committed", "duplicate"} else "unknown"
