"""Read one retained request and independently inspect its recorded Plane facts.

The result is an observation of one receipt-file read and one database snapshot.
It is not a current request lock, a send queue, or permission to retry an effect.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import UUID

from .plane.db import connect_ro, db_file
from .plane.ids import ID_PATTERNS
from .plane.schema_state import require_current_schema
from .reference_hints import PREFIX_HINT_LIMIT, PREFIX_MIN_HEX, PrefixCandidate, PrefixHint, uuid_shape
from .request_facts import FactProof, reconcile_facts
from .request_receipts import (ExpectedFact, MessageRouteBinding, ReceiptError,
                               TransportObservation, _regular, decode_receipt)


MAX_RECEIPT_BYTES = 4 * 1024 * 1024
_MISSING_HINT = ("No retained request record exists in this fleet; this cannot prove "
                 "that no earlier best-effort message was sent.")


class RequestQueryError(ValueError):
    code = "conflict"


class RequestInvalidArgumentError(RequestQueryError):
    code = "invalid_argument"


class RequestNotFoundError(RequestQueryError):
    code = "not_found"

    def __init__(self, prefix: str | None = None):
        if prefix is None:
            self.hint = _MISSING_HINT
            super().__init__("no retained request record for this fleet")
            return
        # A search by prefix ran and found none (#2380).
        self.hint = PrefixHint(prefix, (), 0, None)
        super().__init__(f"no retained request record in this fleet starts with {prefix}; "
                         "this cannot prove that no earlier best-effort message was sent")


class RequestAmbiguousError(RequestQueryError):
    """A prefix names several retained requests; none is chosen (#2380)."""
    code = "ambiguous_reference"

    def __init__(self, prefix: str, matches: list[str]):
        self.hint = PrefixHint(prefix, tuple(PrefixCandidate(request_id, ("request", "show", request_id))
                                             for request_id in matches[:PREFIX_HINT_LIMIT]), len(matches), None)
        super().__init__(f"{len(matches)} retained requests start with {prefix}; select a canonical request ID")


class RequestUnavailableError(RequestQueryError):
    code = "unavailable"


@dataclass(frozen=True)
class RecordedStage:
    kind: str
    recorded_status: str
    recorded_attempt: int
    expected_facts: tuple[ExpectedFact, ...]
    proof: FactProof | None  # None: this stage has no Plane fact to inspect.


@dataclass(frozen=True)
class RecordedTransmission:
    attempt_no: int
    transmission_event_id: str
    transport: TransportObservation | None  # None: reserved, effect may have happened.
    recorded_status: str
    expected_fact: ExpectedFact | None
    proof: FactProof | None


@dataclass(frozen=True)
class RecordedRecipient:
    """How one recipient of a message to several bots stands, by its own request."""
    to: str
    request_id: str
    message_id: str | None
    delivery: str  # not_started, held, submitted, received, failed, unknown
    recording: str | None
    transport_reason: str | None


@dataclass(frozen=True)
class RequestView:
    request_id: str
    format_version: int
    operation: str
    operation_version: int
    host_uid: str
    fleet_uid: str
    caller_uid: str
    recipient_uid: str | None
    task_id: str | None
    assignment_id: str | None
    message_id: str | None
    semantic_sha256: str
    route: MessageRouteBinding | None
    observed_attempt: int  # Receipt snapshot, not a claim that no later attempt exists.
    stages: tuple[RecordedStage, ...]
    transmissions: tuple[RecordedTransmission, ...]
    # The receipt's provenance: the connected session that sent it, the setup
    # finish, or None (the computer, or an older receipt).
    provenance: dict | None = None
    recipients: tuple[RecordedRecipient, ...] | None = None  # of a message to several bots only


def _scope(root: Path, fleet_uid: str, request_id: str, prefix: bool = False) -> Path:
    if not isinstance(fleet_uid, str) or not re.fullmatch(ID_PATTERNS["fleet"], fleet_uid):
        raise RequestInvalidArgumentError("selected fleet requires a canonical fleet identity")
    try:
        if not isinstance(request_id, str) or str(UUID(request_id)) != request_id:
            raise ValueError("noncanonical request ID")
    except (TypeError, ValueError, AttributeError) as exc:
        shape = uuid_shape(request_id) if prefix else None
        if shape == "short":
            raise RequestInvalidArgumentError(
                f"a request ID prefix needs at least its first {PREFIX_MIN_HEX} hex digits") from exc
        if shape != "prefix":
            raise RequestInvalidArgumentError("request ID must be a canonical UUID") from exc
    path = Path(root)
    if not path.is_absolute():
        raise RequestInvalidArgumentError("selected request root must be absolute")
    try:
        if path.resolve(strict=True) != path:
            raise RequestQueryError("selected request root is redirected")
    except (OSError, RuntimeError) as exc:
        raise RequestUnavailableError("selected request root is unavailable") from exc
    return path


def _requests_dir(stack: ExitStack, root: Path, fleet_uid: str) -> int:
    """The fleet's request directory, no component followed through a symlink."""
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, directory)
    for part in ("state", "requests", fleet_uid):
        directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=directory)
        stack.callback(os.close, directory)
    return directory


def _resolve_prefix(root: Path, fleet_uid: str, prefix: str) -> str:
    """The one retained request of this fleet whose ID starts with `prefix` (#2380).

    One listing of the fleet's request directory, which grows with its request
    history: nothing followed, created or read beyond the names.
    """
    matches = []
    try:
        with ExitStack() as stack, os.scandir(_requests_dir(stack, root, fleet_uid)) as entries:
            for entry in entries:
                name = entry.name
                if (name.startswith(prefix) and name.endswith(".json")
                        and uuid_shape(name[:-len(".json")]) == "canonical"):
                    matches.append(name[:-len(".json")])
    except FileNotFoundError as exc:
        raise RequestNotFoundError(prefix) from exc
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise RequestQueryError("retained request path is redirected or not a directory") from exc
        raise RequestUnavailableError("retained request records are unavailable") from exc
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise RequestAmbiguousError(prefix, sorted(matches))
    raise RequestNotFoundError(prefix)


def _read_receipt(root: Path, fleet_uid: str, request_id: str):
    """Follow no request-path symlinks, provision nothing, and bound the read."""
    try:
        with ExitStack() as stack:
            directory = _requests_dir(stack, root, fleet_uid)
            fd = os.open(f"{request_id}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                _regular(stream.fileno())
                if os.fstat(stream.fileno()).st_size > MAX_RECEIPT_BYTES:
                    raise RequestQueryError("retained request record exceeds the read limit")
                data = stream.read(MAX_RECEIPT_BYTES + 1)
            if len(data) > MAX_RECEIPT_BYTES:
                raise RequestQueryError("retained request record exceeds the read limit")
        receipt = decode_receipt(json.loads(data), request_id=request_id, fleet_uid=fleet_uid)
        route = receipt.intent.route
        if isinstance(route, MessageRouteBinding) and route.peer_destination.root != str(root):
            raise RequestQueryError("retained message route belongs to another host root")
        return receipt
    except FileNotFoundError as exc:
        raise RequestNotFoundError() from exc
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise RequestQueryError("retained request path is redirected or not a directory") from exc
        raise RequestUnavailableError("retained request record is unavailable") from exc
    except (ReceiptError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise RequestQueryError("retained request record is invalid or unsafe") from exc


def recorded_recipient(root: Path, fleet_uid: str, alias: str, request_id: str) -> RecordedRecipient:
    """Read one recipient's own request. ``not_started``: its request and its attempt are on disk before anything is
    typed, so without them nothing was. ``held``: it waits for a free recipient, or for the end of an update."""
    from .planned_restart import held_message_ids
    from .waiting_messages import find

    try:
        receipt = _read_receipt(root, fleet_uid, request_id)
    except RequestNotFoundError:
        return RecordedRecipient(alias, request_id, None, "not_started", None, None)
    except RequestQueryError:
        return RecordedRecipient(alias, request_id, None, "unknown", None, "its request record cannot be read")
    message_id = receipt.intent.message_id
    standing = {plan.kind: outcome.status for plan, outcome in zip(receipt.intent.stages, receipt.stages)}
    delivery, last = standing.get("delivery", "unknown"), receipt.message_attempts[-1:]
    reason = last[0].observation.reason if last and last[0].observation is not None else None
    if (delivery in ("prepared", "failed") and message_id is not None
            and (find(root, message_id) is not None or message_id in held_message_ids(root))):
        delivery, reason = "held", None
    return RecordedRecipient(alias, request_id, message_id, "not_started" if delivery == "prepared" else delivery,
                             standing.get("recording"), reason)


def _proof(conn: sqlite3.Connection | None, facts: tuple[ExpectedFact, ...]) -> FactProof | None:
    if not facts:
        return None
    if conn is None:
        return FactProof("unknown", "Plane recording proof is unavailable")
    try:
        return reconcile_facts(conn, facts)
    except ReceiptError:
        return FactProof("unknown", "retained fact projection cannot prove recording")


def read_request(root: Path, fleet_uid: str, request_id: str, *, prefix: bool = False) -> RequestView:
    """Inspect one selected-fleet receipt and exact facts without writing state.

    With `prefix` (the public read door, #2380), the one retained request of
    the fleet that a prefix names also resolves.
    """
    root = _scope(root, fleet_uid, request_id, prefix)
    if uuid_shape(request_id) == "prefix":
        request_id = _resolve_prefix(root, fleet_uid, request_id)
    receipt = _read_receipt(root, fleet_uid, request_id)
    conn = None
    try:
        try:
            conn = connect_ro(db_file(root), timeout=1.0)
            conn.execute("BEGIN")
            require_current_schema(conn)
        except (OSError, sqlite3.Error, RuntimeError):
            if conn is not None:
                conn.close()
            conn = None
        stages = tuple(RecordedStage(plan.kind, outcome.status, outcome.attempt,
                                     plan.facts, _proof(conn, plan.facts))
                       for plan, outcome in zip(receipt.intent.stages, receipt.stages))
        transmissions = tuple(RecordedTransmission(
            item.attempt_no, item.transmission_event_id, item.observation,
            item.recording_status, item.transmission_fact,
            _proof(conn, (item.transmission_fact,)) if item.transmission_fact is not None else None,
        ) for item in receipt.message_attempts)
    finally:
        if conn is not None:
            conn.close()
    intent = receipt.intent
    recipients = None if intent.recipients is None else tuple(
        recorded_recipient(root, fleet_uid, alias, own) for alias, _uid, own in intent.recipients)
    return RequestView(request_id, receipt.format_version, intent.operation, intent.operation_version,
                       intent.host_uid, intent.fleet_uid, intent.caller_uid, intent.recipient_uid,
                       intent.task_id, intent.assignment_id, intent.message_id,
                       intent.semantic_sha256, intent.route, receipt.attempt, stages, transmissions,
                       receipt.provenance, recipients)
