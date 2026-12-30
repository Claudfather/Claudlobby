"""Task-scoped permission records owned by the host's canonical Plane.

Requests and decisions are immutable system facts, with the existing request
receipts and task lock providing commit/replay semantics. Public callers supply
an admitted TaskOperationContext; they must authenticate the human separately.
This module neither executes the approved effect nor treats a chat as authority.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
import re

from .plane.ids import ID_PATTERNS, derive_uid
from .request_receipts import ReceiptError, semantic_digest
from .task_operations import (
    TaskActor, TaskConflictError, TaskOperationContext, TaskOperationUnavailableError, _commit, _existing,
    _identities, _locked_task, _own_fleet, _prepare, _raw, _reader,
    _read_snapshot, _replayed,
)
from .task_queries import TaskNotFoundError, TaskQueryError, show_task


EMITTER = "claudlobby.task-permissions.v1"
ACTIONS = ("merge", "deploy", "spend", "delete")
_PERMISSION_ID = r"perm_[0-9a-f]{32}"
_DECISIONS = {"approve": ("pending", "approved"), "decline": ("pending", "declined"),
              "revoke": ("approved", "revoked")}
#: How many of the newest requests a list reads.
WAITING_SCAN = 1000


def _text(value, name, cap):
    if (not isinstance(value, str) or not value.strip()
            or len(value.encode("utf-8")) > cap
            or any(ord(char) < 32 and char not in "\n\t" for char in value)):
        raise TaskQueryError(f"permission {name} requires nonempty text within {cap} bytes")
    return value


@dataclass(frozen=True)
class PermissionScope:
    action: str
    target: str
    constraints: str

    def __post_init__(self):
        if self.action not in ACTIONS:
            raise TaskQueryError("permission action must be merge, deploy, spend or delete")
        _text(self.target, "target", 1024)
        _text(self.constraints, "constraints", 4096)

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict) or set(value) != {"action", "target", "constraints"}:
            raise TaskQueryError("permission scope requires exactly action, target and constraints")
        return cls(**value)

    @property
    def digest(self):
        return semantic_digest(asdict(self))


@dataclass(frozen=True)
class Permission:
    permission_id: str
    request_event_id: str
    task_id: str
    assignment_id: str | None
    requester: TaskActor
    scope: PermissionScope
    reason: str
    state: str
    decided_by: TaskActor | None = None
    decision_reason: str | None = None

    def as_dict(self):
        result = asdict(self)
        result["scope_sha256"] = self.scope.digest
        return result


@dataclass(frozen=True)
class PermissionResult:
    request_id: str
    permission: Permission
    replayed: bool
    recording: str = "committed"
    execution: str = "not_requested"


def _id(value, pattern, name):
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        raise TaskQueryError(f"permission {name} must be a canonical ID")
    return value


def _canonical_fact(root, conn, row, data):
    """Generic ingest can assert an emitter/subject; only an owned receipt proves it.

    The receipt is not a second permission state. Its immutable projection ties
    this exact fact to the admitted command. A committed fact whose response was
    lost remains provable while its receipt stage is still unknown.
    """
    return _fact_proof(root, conn, row, data) is True


#: The operation whose receipt proves each fact of this owner.
_FACT_OPERATIONS = {"permission_requested": "task.permission.request",
                    **{"permission_" + state: "task.permission." + verb
                       for verb, (_before, state) in _DECISIONS.items()}}


def _fact_proof(root, conn, row, data):
    """``proven_intent`` of a permission fact, as True, False or None."""
    intent = proven_intent(root, conn, row, data.get("operation_request_id"), _FACT_OPERATIONS.get(row["event"]),
                           caller_uid=row["subject_uid"])
    return intent and True


def proven_intent(root, conn, row, request_id, operation, *, caller_uid=...):
    """What ``operation`` meant to record as ``row``, from the receipt of the request the row names.

    False when nothing here proves the row: it names no receipt this owner could have written, one that is not
    there, or one of something else. So an invented fact hides no other, and a request whose receipt was lost,
    which nobody could answer any more, is none. None when its receipt is there and damaged. ``caller_uid`` is
    who has to have written it; left out, anybody may have. Shared with ``task_questions``."""
    from .request_facts import reconcile_facts
    from .request_queries import (_read_receipt, _scope, RequestInvalidArgumentError, RequestNotFoundError,
                                  RequestQueryError, RequestUnavailableError)

    try:
        _scope(root, row["fleet_uid"], request_id)
        receipt = _read_receipt(root, row["fleet_uid"], request_id)
    except (RequestInvalidArgumentError, RequestNotFoundError):
        return False
    except RequestUnavailableError as exc:
        raise TaskOperationUnavailableError("command proof is unavailable") from exc
    except RequestQueryError:
        return None
    intent = receipt.intent
    if (intent.operation != operation or intent.host_uid != row["host_uid"]
            or caller_uid is not ... and intent.caller_uid != caller_uid
            or tuple(stage.kind for stage in intent.stages) != ("recording",)
            or len(intent.stages[0].facts) != 1
            or intent.stages[0].facts[0].event_id != row["event_id"]):
        return False
    try:
        proven = (receipt.stages[0].status in {"unknown", "committed"}
                  and reconcile_facts(conn, intent.stages[0].facts).status == "committed")
    except ReceiptError:  # the receipt can be read, and what it says it recorded can't
        proven = False
    if not proven:
        raise TaskConflictError("command proof is incomplete or inconsistent")
    return intent


def read_permission(conn, permission_id, *, root, host_uid, fleet_uid):
    """Read a complete immutable history, refusing missing or conflicting facts."""
    own_snapshot = not conn.in_transaction
    if own_snapshot:
        conn.execute("BEGIN")
    try:
        ref = f"permission:{permission_id}"
        return _reduce(conn, permission_id, _histories(conn, [ref], host_uid=host_uid, fleet_uid=fleet_uid)[ref],
                       root=root)
    finally:
        if own_snapshot:
            conn.rollback()


def read_task_requests(conn, task_ids, *, host_uid, fleet_uid):
    """What ``list_task_permissions`` reads of the fleet's records, for many tasks at once: each task's newest
    request rows, one more than a list looks at, and what is on record under each of those it does look at."""
    rows = {task_id: [] for task_id in task_ids}
    for row in conn.execute(
            "SELECT *, json_extract(detail, '$.task_id') AS asked_for FROM events WHERE kind='system' AND emitter=? "
            "AND host_uid=? AND fleet_uid=? AND event='permission_requested' "
            "AND detail_truncated=0 AND CASE WHEN json_valid(detail) "
            "THEN json_extract(detail, '$.task_id') END IN (SELECT value FROM json_each(?)) ORDER BY ingest_seq DESC",
            (EMITTER, host_uid, fleet_uid, json.dumps(list(rows)))):
        if len(rows[row["asked_for"]]) <= WAITING_SCAN:
            rows[row["asked_for"]].append(row)
    refs = [row["source_ref"] for found in rows.values() for row in found[:WAITING_SCAN]]
    return rows, _histories(conn, refs, host_uid=host_uid, fleet_uid=fleet_uid)


def list_task_permissions(conn, task_id, *, root, host_uid, fleet_uid, task=None, requests=None):
    """Newest 50 proven requests for a task, with explicit scan truncation.

    Unproven generic events cannot hide another request by poisoning its list.
    A genuine request with ambiguous later history is shown as unavailable,
    never as an older approval. ``open`` is false on one whose work has ended or
    moved on. The caller owns source admission and a snapshot. One that lists many
    tasks passes the ``task`` and the ``requests`` (``read_task_requests``) that it
    read in that snapshot, so the fleet's records are not walked for each task.
    """
    _id(task_id, ID_PATTERNS["work_item"], "task")
    task = (task or show_task(conn, task_id, fleet_uid=fleet_uid)).require_resolved()
    if requests is None:
        requests = read_task_requests(conn, [task_id], host_uid=host_uid, fleet_uid=fleet_uid)
    found, histories = requests
    rows = found[task_id]
    items = []
    for row in rows[:WAITING_SCAN]:
        try:
            data = json.loads(row["detail"])
            if not isinstance(data, dict) or not _canonical_fact(root, conn, row, data):
                continue
        except TaskOperationUnavailableError:
            raise
        except (ValueError, TypeError, AttributeError):
            continue  # An unproven diagnostic row cannot disable this task list.
        ref = row["source_ref"]
        if not isinstance(ref, str) or not ref.startswith("permission:"):
            raise TaskConflictError("canonical permission request reference is inconsistent")
        permission_id = ref.removeprefix("permission:")
        try:
            permission = _reduce(conn, permission_id, histories[ref], root=root)
            if permission.task_id != task_id:
                raise TaskConflictError("permission request belongs to a different task")
            item = {**permission.as_dict(), "open": asks_for_open_work(task, permission)}
        except TaskConflictError:
            item = {"permission_id": permission_id, "task_id": task_id, "state": "unavailable"}
        items.append(item)
        if len(items) == 51:
            break
    return tuple(items[:50]), len(items) > 50 or len(rows) > WAITING_SCAN


def _histories(conn, refs, *, host_uid, fleet_uid):
    """What is on record under each of ``refs``, oldest first: a request and the answers to it. One walk over
    the fleet's records, however many are asked for, since nothing indexes them by reference. A reference that
    is not text is left out: its row is no request, and must not cost the others their answer."""
    histories = {ref: [] for ref in refs if isinstance(ref, str)}
    if not histories:
        return histories
    for row in conn.execute(
            "SELECT * FROM events WHERE kind='system' AND emitter=? AND host_uid=? AND fleet_uid=? "
            "AND source_ref IN (SELECT value FROM json_each(?)) ORDER BY ingest_seq",
            (EMITTER, host_uid, fleet_uid, json.dumps(list(histories)))):
        histories[row["source_ref"]].append(row)
    return histories


def _row_permission(conn, row, histories, *, root):
    """The permission a ``permission_requested`` row asked for, or None for a row that is not a request
    of this owner. Raises TaskOperationUnavailableError when its proof cannot be opened, and another
    TaskQueryError when the row, its proof or its later history cannot be read or do not agree."""
    try:
        proof = _fact_proof(root, conn, row, json.loads(row["detail"] or "{}"))  # no detail names no receipt
    except TaskQueryError:
        raise
    except (ValueError, TypeError, AttributeError) as exc:
        raise TaskConflictError("permission request cannot be read") from exc
    if proof is False:
        return None
    ref = row["source_ref"]
    if proof is None or not isinstance(ref, str) or not ref.startswith("permission:"):
        raise TaskConflictError("permission request cannot be proven")
    try:
        return _reduce(conn, ref.removeprefix("permission:"), histories[ref], root=root)
    except TaskOperationUnavailableError as exc:  # only the request's own proof answers "unavailable"
        raise TaskConflictError("permission history cannot be read") from exc


def merge_stands_open(conn, task_id, concerns, *, root, host_uid, fleet_uid):
    """Whether the owner was asked about this merge and hasn't agreed, or that can't be told.

    Every merge request for the task counts, whatever its target says, and one for another task when
    ``concerns(target)``. All of the fleet's requests are looked at, however many, and only those that count are
    proven. One that nobody can prove a request (``_row_permission``) is none; one that can't be read counts.
    The caller owns source admission.
    """
    found = []
    for row in conn.execute(
            "SELECT * FROM events WHERE kind='system' AND emitter=? AND host_uid=? AND fleet_uid=? "
            "AND event='permission_requested' AND detail_truncated=0 ORDER BY ingest_seq",
            (EMITTER, host_uid, fleet_uid)):
        try:
            data = json.loads(row["detail"])
            counts = data["scope"]["action"] == "merge" and (
                data["task_id"] == task_id or concerns(data["scope"]["target"]))
        except (ValueError, TypeError, KeyError):
            counts = True
        if counts:
            found.append(row)
    histories = _histories(conn, [row["source_ref"] for row in found], host_uid=host_uid, fleet_uid=fleet_uid)
    for row in found:
        try:
            permission = _row_permission(conn, row, histories, root=root)
        except TaskQueryError:
            return True
        if permission is not None and permission.state != "approved":
            return True
    return False


def _older_waits(conn, before, *, root, host_uid, fleet_uid):
    """Whether a request older than ``before`` may still wait: one with no later decision on record, unless
    nothing proves it a request (``_row_permission``). A recorded decision counts here without its own
    proof, on purpose: a team's whole life is not proven again at each read. One a history could never
    hold (cut, imported or not an actor's) decides nothing. Two walks over the fleet's records, however
    many requests there are."""
    events = tuple("permission_" + state for _before, state in _DECISIONS.values())
    rows = conn.execute(
        "SELECT r.* FROM events r LEFT JOIN (SELECT source_ref AS ref, MAX(ingest_seq) AS last FROM events "
        "WHERE kind='system' AND emitter=? AND host_uid=? AND fleet_uid=? "
        "AND origin='live' AND detail_truncated=0 AND subject_kind='actor' "
        "AND event IN (" + ",".join("?" * len(events)) + ") GROUP BY source_ref) ON ref=r.source_ref "
        "WHERE r.kind='system' AND r.emitter=? AND r.host_uid=? AND r.fleet_uid=? "
        "AND r.event='permission_requested' AND r.detail_truncated=0 AND r.ingest_seq<? "
        "AND (last IS NULL OR last<r.ingest_seq) ORDER BY r.ingest_seq DESC LIMIT ?",
        (EMITTER, host_uid, fleet_uid, *events, EMITTER, host_uid, fleet_uid, before, WAITING_SCAN + 1)).fetchall()
    refs = [row["source_ref"] for row in rows[:WAITING_SCAN]]
    histories = _histories(conn, refs, host_uid=host_uid, fleet_uid=fleet_uid)
    for row in rows[:WAITING_SCAN]:
        try:
            if _row_permission(conn, row, histories, root=root) is not None:
                return True
        except TaskQueryError:
            return True
    return len(rows) > WAITING_SCAN


def list_waiting_permissions(conn, *, root, host_uid, fleet_uid, limit):
    """The fleet's requests still waiting for a decision, as (items, more, unread).

    ``items`` are (permission, asked_at), newest first: of the newest ``WAITING_SCAN`` requests, the ones
    whose whole history reads ``pending``. ``more`` is true when more than ``limit`` wait, or an older
    request may (``_older_waits``). ``unread`` is true when a request that waits may be missing for want of
    reading it: its proof or its history could not be read, or it is one of those older ones. Such a
    request is left out, never shown as waiting. With neither, nothing that waits is missing. The caller
    owns source admission.
    A row whose detail ingest cut is never a request: this owner's own caps keep its rows under ingest's.
    """
    own_snapshot = not conn.in_transaction
    if own_snapshot:
        conn.execute("BEGIN")
    try:
        rows = conn.execute(
            "SELECT * FROM events WHERE kind='system' AND emitter=? "
            "AND host_uid=? AND fleet_uid=? AND event='permission_requested' "
            f"AND detail_truncated=0 ORDER BY ingest_seq DESC LIMIT {WAITING_SCAN + 1}",
            (EMITTER, host_uid, fleet_uid)).fetchall()
        refs = [row["source_ref"] for row in rows[:WAITING_SCAN]]
        histories = _histories(conn, refs, host_uid=host_uid, fleet_uid=fleet_uid)
        waiting, unread = [], False
        for row in rows[:WAITING_SCAN]:
            try:
                permission = _row_permission(conn, row, histories, root=root)
            except TaskQueryError:
                unread = True
                continue
            if permission is not None and permission.state == "pending":
                waiting.append((permission, row["occurred_at"]))
                if len(waiting) > limit:
                    break
        more = len(waiting) > limit
        if not more and len(rows) > WAITING_SCAN and _older_waits(
                conn, rows[WAITING_SCAN - 1]["ingest_seq"], root=root, host_uid=host_uid, fleet_uid=fleet_uid):
            more = unread = True
        return tuple(waiting[:limit]), more, unread
    finally:
        if own_snapshot:
            conn.rollback()


def permission_runtime_fields(*, release_id=None, source_revision=None, config_fingerprint=None):
    """Immutable decision provenance; omitted CLI metadata keeps its old digest."""
    if source_revision is None and config_fingerprint is None:
        if release_id is None:
            return {}
        if not isinstance(release_id, str) or not re.fullmatch(r"r-[0-9a-f]{64}", release_id):
            raise TaskQueryError("permission decision requires a canonical release")
        return {"release_id": release_id}
    if (release_id is not None or not isinstance(source_revision, str)
            or not re.fullmatch(r"[0-9a-f]{40}", source_revision)
            or not isinstance(config_fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", config_fingerprint)):
        raise TaskQueryError("permission decision requires exact Git runtime provenance")
    return {"release_id": None, "source_revision": source_revision, "config_fingerprint": config_fingerprint}


def permission_decision_digest(permission_id, scope_sha256, reason, *, release_id=None,
                               source_revision=None, config_fingerprint=None):
    """One semantic contract for CLI decisions and browser receipt recovery."""
    _id(permission_id, _PERMISSION_ID, "reference")
    if not isinstance(scope_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", scope_sha256):
        raise TaskQueryError("permission decision requires the displayed scope digest")
    _text(reason, "reason", 2048)
    extra = permission_runtime_fields(release_id=release_id, source_revision=source_revision,
                                     config_fingerprint=config_fingerprint)
    return semantic_digest(dict(permission_id=permission_id, scope_sha256=scope_sha256, reason=reason, **extra))


def _reduce(conn, permission_id, rows, *, root):
    """The permission that ``rows``, everything on record for it in order, add up to."""
    _id(permission_id, _PERMISSION_ID, "reference")
    permission = None
    for row in rows:
        try:
            if row["origin"] != "live" or row["detail_truncated"] or row["subject_kind"] != "actor":
                raise ValueError
            data = json.loads(row["detail"])
            if not isinstance(data, dict):
                raise ValueError
            if not _canonical_fact(root, conn, row, data):
                # In particular, do not ignore a missing revocation receipt and
                # resurrect an older approval. An ambiguous chain denies all use.
                raise ValueError
            if data["permission_id"] != permission_id:
                raise ValueError
            actor = TaskActor(row["subject_uid"], row["subject_alias"])
            _id(actor.uid, ID_PATTERNS["actor"], "actor")
            if row["event"] == "permission_requested" and permission is None:
                if set(data) != {"operation_request_id", "permission_id", "task_id", "assignment_id", "scope", "reason"}:
                    raise ValueError
                _id(data["task_id"], ID_PATTERNS["work_item"], "task")
                if data["assignment_id"] is not None:
                    _id(data["assignment_id"], ID_PATTERNS["assignment"], "assignment")
                if not re.fullmatch(r"bot:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+", actor.alias):
                    raise ValueError
                permission = Permission(permission_id, row["event_id"], data["task_id"],
                    data["assignment_id"], actor, PermissionScope.from_dict(data["scope"]),
                    _text(data["reason"], "reason", 2048), "pending")
            elif permission is not None:
                if (set(data) not in ({"operation_request_id", "permission_id", "request_event_id", "scope_sha256", "reason"},
                                     {"operation_request_id", "permission_id", "request_event_id", "scope_sha256", "reason", "release_id"},
                                     {"operation_request_id", "permission_id", "request_event_id", "scope_sha256", "reason",
                                      "release_id", "source_revision", "config_fingerprint"})
                        or data["request_event_id"] != permission.request_event_id
                        or data["scope_sha256"] != permission.scope.digest
                        or not re.fullmatch(r"human:[^\s:/]+", actor.alias)):
                    raise ValueError
                runtime = {key: data[key] for key in ("release_id", "source_revision", "config_fingerprint") if key in data}
                if permission_runtime_fields(**runtime) != runtime:
                    raise ValueError
                transition = next((pair for pair in _DECISIONS.values()
                                   if row["event"] == "permission_" + pair[1]), None)
                if transition is None or permission.state != transition[0]:
                    raise ValueError
                permission = replace(permission, state=transition[1], decided_by=actor,
                    decision_reason=_text(data["reason"], "reason", 2048))
            else:
                raise ValueError
        except TaskOperationUnavailableError:
            raise
        except (ValueError, TypeError, KeyError) as exc:
            raise TaskConflictError("permission history is incomplete or inconsistent") from exc
    if permission is None:
        raise TaskNotFoundError("permission request has no canonical command proof in this host and fleet")
    return permission


def _read(ctx, conn, permission_id):
    return read_permission(conn, permission_id, root=ctx.root, host_uid=ctx.host_uid, fleet_uid=ctx.fleet_uid)


def asks_for_open_work(task, permission) -> bool:
    """Whether a request's task is still open and still with the assignment it was asked for. When it is not,
    nobody can approve the request."""
    assignment = task.current_assignment.assignment_id if task.current_assignment else None
    return task.open and assignment == permission.assignment_id


def _current(ctx, conn, permission):
    task = show_task(conn, permission.task_id, fleet_uid=ctx.fleet_uid).require_resolved()
    if task.host_uid != ctx.host_uid or not asks_for_open_work(task, permission):
        raise TaskConflictError("permission request belongs to closed work or a different assignment")
    requester = permission.requester
    if requester not in ctx.bots.values():
        raise TaskConflictError("permission requester is no longer a declared bot")
    if requester != ctx.bots[ctx.context.fleet.manager] and (
            task.current_assignment is None or task.current_assignment.assignee_uid != requester.uid):
        raise TaskConflictError("permission requester is not this task's manager or current assignee")
    _identities(ctx, conn, (ctx.caller, requester))


def request_permission(ctx: TaskOperationContext, request_id: str, task_id: str, *,
                       scope: PermissionScope, reason: str, admit_read=None) -> PermissionResult:
    """A declared task worker or manager asks; this never grants authority."""
    from .request_receipts import locked_request

    _own_fleet(ctx)
    if ctx.caller_fleet_uid != ctx.fleet_uid or ctx.caller not in ctx.bots.values():
        raise TaskConflictError("permission requests require a declared bot caller")
    if not isinstance(scope, PermissionScope):
        raise TaskQueryError("a typed permission scope is required")
    _id(task_id, ID_PATTERNS["work_item"], "task")
    _text(reason, "reason", 2048)
    permission_id = derive_uid("perm", f"permission:v1:{ctx.host_uid}:{ctx.fleet_uid}:{request_id}")
    semantic = semantic_digest(dict(task_id=task_id, scope=asdict(scope), reason=reason))
    with locked_request(ctx.root, ctx.fleet_uid, request_id) as store, _reader(ctx) as conn:
        previous = _existing(store, ctx, "task.permission.request", semantic)
        with _locked_task(store, task_id) as check:
            with _read_snapshot(conn, admit_read):
                if _replayed(store, previous, conn):
                    return PermissionResult(request_id, _read(ctx, conn, permission_id), True)
                task = show_task(conn, task_id, fleet_uid=ctx.fleet_uid).require_resolved()
                aid = task.current_assignment.assignment_id if task.current_assignment else None
                if previous and previous.intent.assignment_id != aid:
                    raise TaskConflictError("permission request's original assignment changed")
                pending = Permission(permission_id, "", task_id, aid, ctx.caller, scope, reason, "pending")
                _current(ctx, conn, pending)
                raw = _event(ctx, request_id, permission_id, "requested", dict(
                    permission_id=permission_id, task_id=task_id, assignment_id=aid,
                    scope=asdict(scope), reason=reason), previous)
                receipt = _prepare(store, ctx, "task.permission.request", semantic, (raw,), task_id, aid)
            _commit(store, ctx, conn, receipt, (raw,), check, admit_read=admit_read, read_task=False)
            with _read_snapshot(conn, admit_read):
                return PermissionResult(request_id, _read(ctx, conn, permission_id), False)


def _event(ctx, request_id, permission_id, event, data, previous):
    raw = _raw(ctx, request_id, "system", dict(event="permission_" + event,
        subject_kind="actor", subject=ctx.caller.alias,
        data={**data, "operation_request_id": request_id}), previous)
    raw.update(emitter=EMITTER, source_ref="permission:" + permission_id)
    return raw


def decide_permission(ctx: TaskOperationContext, request_id: str, permission_id: str, *,
                      decision: str, scope_sha256: str, reason: str,
                      admit_read=None, release_id=None, source_revision=None,
                      config_fingerprint=None) -> PermissionResult:
    """Record an authenticated human decision for the displayed exact scope.

    The terminal/browser boundary authenticates the human; a bot or provenance
    alias cannot substitute for that context. Revocation remains available for
    stale work, but a new approval requires the original live task binding.
    """
    from .request_receipts import locked_request

    if ctx.caller_fleet_uid is not None or not re.fullmatch(r"human:[^\s:/]+", ctx.caller.alias):
        raise TaskConflictError("permission decisions require an authenticated human caller")
    if decision not in _DECISIONS:
        raise TaskQueryError("permission decision must be approve, decline or revoke")
    runtime = permission_runtime_fields(release_id=release_id, source_revision=source_revision,
                                        config_fingerprint=config_fingerprint)
    semantic = permission_decision_digest(permission_id, scope_sha256, reason, **runtime)
    operation = "task.permission." + decision
    with locked_request(ctx.root, ctx.fleet_uid, request_id) as store, _reader(ctx) as conn:
        previous = _existing(store, ctx, operation, semantic)
        with _read_snapshot(conn, admit_read):
            first = _read(ctx, conn, permission_id)
        with _locked_task(store, first.task_id) as check:
            with _read_snapshot(conn, admit_read):
                if _replayed(store, previous, conn):
                    return PermissionResult(request_id, _read(ctx, conn, permission_id), True)
                permission = _read(ctx, conn, permission_id)
                if permission.scope.digest != scope_sha256:
                    raise TaskConflictError("permission scope differs from the selected request")
                expected_state, next_state = _DECISIONS[decision]
                if permission.state != expected_state:
                    raise TaskConflictError("permission already decided or not eligible for this decision")
                _identities(ctx, conn, (ctx.caller,))
                if decision == "approve":
                    _current(ctx, conn, permission)
                raw = _event(ctx, request_id, permission_id, next_state,
                    dict(permission_id=permission_id, request_event_id=permission.request_event_id,
                         scope_sha256=scope_sha256, reason=reason,
                         **runtime), previous)
                receipt = _prepare(store, ctx, operation, semantic, (raw,), permission.task_id,
                                   permission.assignment_id)
            _commit(store, ctx, conn, receipt, (raw,), check, admit_read=admit_read, read_task=False)
            with _read_snapshot(conn, admit_read):
                return PermissionResult(request_id, _read(ctx, conn, permission_id), False)


def require_permission(ctx, conn, permission_id, *, scope: PermissionScope):
    """Check the exact bot, scope and current task; never execute an effect.

    Call within the operation's admission boundary, immediately before its
    effect. This read is not a reusable execution token or an execution receipt.
    """
    _own_fleet(ctx)
    permission = _read(ctx, conn, permission_id)
    if not isinstance(scope, PermissionScope) or scope != permission.scope or ctx.caller != permission.requester:
        raise TaskConflictError("permission does not cover this caller and exact scope")
    if permission.state != "approved":
        raise TaskConflictError("permission has not been approved or was revoked")
    _current(ctx, conn, permission)
    return permission
