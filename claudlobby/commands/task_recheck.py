"""Canonical, fleet-scoped Task recheck and its private scheduled entrypoint."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
import math
import os
import re
import shlex
import sqlite3
from uuid import UUID, uuid4

from ..command_result import CommandFailure, CommandOutput, execute


def _validate(args) -> None:
    try:
        if str(UUID(args.request_id)) != args.request_id:
            raise ValueError
    except (TypeError, ValueError, AttributeError) as exc:
        raise CommandFailure("invalid_argument", "--request-id requires a canonical UUID") from exc
    for name in ("max_age_h", "repeat_h"):
        value = getattr(args, name)
        if not math.isfinite(value) or value < 0:
            raise CommandFailure("invalid_argument", f"--{name.replace('_', '-')} must be finite and nonnegative")
    if args.by is not None and not re.fullmatch(
            r"(?:human:[^\s:/]+|bot:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)", args.by):
        raise CommandFailure("invalid_argument", "invalid --by provenance")


#: The words of `box_after_a_send` that let the timer end well without a receipt, as its line says them.
_BOX = {"empty": "is empty", "emptybusy": "is empty, and a turn is running",
        "held": "holds text", "heldbusy": "holds text, and a turn is running"}


def _dispatch(args, *, timed: bool = False) -> CommandOutput:
    from ..activation_identity import read_current_identity_bindings
    from ..active_config import runtime_read_stamp
    from ..message_context import resolve_message_route
    from ..operation_context import resolve_operation_scope, resolve_task_mutation_context
    from ..plane.db import connect_ro, db_file
    from ..plane.schema_state import require_current_schema
    from ..runtime_admission import (RuntimeIdentity, mutation_admission, runtime_release_id,
                                     runtime_provenance, runtime_route_matches)
    from .message_write import _bound_release
    from ..task_recheck import digest, lead_stopped, recheck, sweep

    _validate(args)
    if args.seed:
        raise CommandFailure("conflict", "seed configuration has no task recheck")
    selected, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
    if selected.paths.seed:
        raise CommandFailure("conflict", "seed configuration has no task recheck")
    root = selected.paths.root
    stamp = runtime_read_stamp(root, package=selected.paths.package)
    if stamp is None:
        raise CommandFailure("conflict", "active task selection is unavailable")
    release_id = stamp.release_id
    if args.dry_run:
        # A preview cannot call the mutation binder: a cold local human would
        # register an identity before the dry-run returned.
        bindings = read_current_identity_bindings(root, selected.fleet.name,
                                                   package=selected.paths.package)
        if bindings["manager"] != selected.fleet.manager or set(bindings["bots"]) != set(selected.fleet.bots):
            raise CommandFailure("conflict", "active task bindings differ from the selected fleet")
        with closing(connect_ro(db_file(root))) as conn:
            conn.execute("BEGIN")
            require_current_schema(conn)
            fleet_row = conn.execute("SELECT uid FROM identity_registry WHERE kind='fleet' AND alias=?",
                                     (selected.fleet.name,)).fetchone()
            manager_row = conn.execute("SELECT uid FROM identity_registry WHERE kind='actor' AND alias=?",
                                       (f"bot:{selected.fleet.name}/{selected.fleet.manager}",)).fetchone()
            if (fleet_row is None or fleet_row[0] != bindings["fleet_uid"]
                    or manager_row is None or manager_row[0] != bindings["bots"][selected.fleet.manager]):
                raise CommandFailure("conflict", "frozen fleet identities differ from Plane")
            selection = sweep(conn, root=root, fleet_uid=bindings["fleet_uid"],
                              fleet=selected.fleet.name, manager=selected.fleet.manager,
                              manager_uid=manager_row[0], now=datetime.now(timezone.utc),
                              max_age_h=args.max_age_h, repeat_h=args.repeat_h,
                              bot_uids=frozenset(bindings["bots"].values()))
        stamp.check(root, package=selected.paths.package,
                    message="active task selection changed during preview")
        body = (digest(selection, fleet=selected.fleet.name, manager=selected.fleet.manager,
                       max_age_h=args.max_age_h, by=args.by or "current caller")
                if selection.rows or selection.reports else None)
        stopped = lead_stopped(selected)
        return CommandOutput({"fleet": selected.fleet.name, "manager": selected.fleet.manager,
                              "dry_run": True, "task_ids": [t.task_id for t in selection.rows],
                              "held": selection.held, "uncertain": selection.uncertain,
                              "uncertain_request_ids": list(selection.uncertain_request_ids),
                              "waiting": selection.waiting, "overflow": selection.overflow,
                              "standing_task_ids": list(selection.standing_task_ids),
                              "reports_without_receipt": _reports(selection),
                              "issues": [asdict(issue) for issue in selection.issues],
                              "selection_notes": list(_selection_notes(selection, args)),
                              "lead_stopped": stopped,
                              "digest": body, **stamp.provenance}, release_id=release_id,
                             lines=_for_a_stopped_lead(stopped, selection, "a run sends nothing")
                             + (body or ("recheck: no task is eligible for this sweep"
                                         if selection.held or selection.uncertain or selection.waiting
                                         else "recheck: no task is due"),)
                             + _selection_notes(selection, args) + _standing(selection))

    bound_release = _bound_release(selected.paths.package, generated=origin is not None)
    with mutation_admission(root, identity=RuntimeIdentity.current(),
                            expected_release=bound_release) as release:
        release_id = runtime_release_id(release)
        provenance = runtime_provenance(release)
        stamp.check(root, package=selected.paths.package,
                    message="active task selection changed before recheck")
        ctx = resolve_task_mutation_context(root=root, fleet=selected.fleet.name,
                                            package=selected.paths.package)
        route = resolve_message_route(selected.fleet.manager, root=root,
                                      fleet=selected.fleet.name, package=selected.paths.package,
                                      caller_context=ctx if origin is None else None)
        if (not runtime_route_matches(release, route) or route.host_uid != ctx.host_uid
                or route.selected_fleet_uid != ctx.fleet_uid or route.peer_fleet_uid != ctx.fleet_uid
                or route.caller != ctx.caller or route.caller_fleet_uid != ctx.caller_fleet_uid
                or route.peer != ctx.bots[selected.fleet.manager] or route.manager != route.peer):
            raise CommandFailure("conflict", "manager route differs from frozen task identities",
                                 release_id=release_id)
        result = recheck(ctx, args.request_id, route=route.receipt_binding(),
                         max_age_h=args.max_age_h, repeat_h=args.repeat_h, by=args.by)
        notification, unproven = None, ""
        if result.message_id is not None:
            from ..application_tasks import _committed_notification
            notification = _committed_notification(ctx, route, selected.paths.package, result,
                                                   result.body or "", send_on_replay=False)
    data = {**provenance, "fleet": selected.fleet.name, "manager": selected.fleet.manager,
            "task_ids": list(result.task_ids),
            "bookkeeping_asks": len(result.task_ids),
            "bookkeeping_delivery": "no_individual_proof" if result.message_id else "not_sent",
            "held": None if result.replayed else result.selection.held,
            "uncertain": None if result.replayed else result.selection.uncertain,
            "uncertain_request_ids": list(result.selection.uncertain_request_ids),
            "waiting": None if result.replayed else result.selection.waiting,
            "overflow": None if result.replayed else result.selection.overflow,
            "standing_task_ids": list(result.selection.standing_task_ids),
            "reports_without_receipt": None if result.replayed else _reports(result.selection),
            "issues": [asdict(issue) for issue in result.selection.issues],
            "selection_notes": None if result.replayed else list(_selection_notes(result.selection, args)),
            "lead_stopped": result.lead_stopped,
            "replayed": result.replayed, "recording": "committed",
            "message_id": result.message_id, "recipient_uid": result.recipient_uid,
            "request_persisted": True,
            "notification": "pending" if result.message_id else "not_requested"}
    if notification is not None:
        data.update(notification)
        if notification["notification"] != "received" or notification["request_persisted"] is not True:
            box = _box_after(route, selected.paths, selected.fleet.manager, notification) if timed else None
            if box is None:
                raise CommandFailure("notification_failed",
                                     "recheck asks committed; manager digest is unverified; "
                                     f"inspect request {args.request_id} and message {result.message_id}",
                                     data=data, release_id=release_id)
            unproven = (f"; it was submitted and has no receipt yet, the manager's input box {box};"
                        f" request {args.request_id}, message {result.message_id}")
    if result.replayed:
        lines = (f"recheck: original receipt names {len(result.task_ids)} task(s);"
                 " no new selection or delivery was attempted",)
    elif result.message_id is not None:
        named = [f"{count} {what}" for count, what in (
            (len(result.task_ids), "task(s)"),
            (len(result.selection.reports), "report(s) without a receipt")) if count]
        lines = (f"recheck: {' and '.join(named)} named in one manager digest{unproven}",)
        lines += _selection_notes(result.selection, args)
    else:
        lines = _for_a_stopped_lead(result.lead_stopped, result.selection, "nothing was sent") or (
            "recheck: no task is eligible for this sweep"
            if result.selection.held or result.selection.uncertain or result.selection.waiting
            else "recheck: no task is due",)
        lines += _selection_notes(result.selection, args)
    return CommandOutput(data, release_id=release_id, lines=lines + _standing(result.selection))


def _for_a_stopped_lead(stopped: dict | None, selection, sent: str) -> tuple[str, ...]:
    """The line for a lead that was stopped on purpose: since when, by whom, and how much waits for its start."""
    due = [f"{count} {what}" for count, what in (
        (len(selection.rows) + selection.overflow, "task(s)"),
        (len(selection.reports), "report(s) without a receipt")) if count]
    if stopped is None or not due:
        return ()
    return (f"recheck: the lead is stopped since {stopped['since']} by {stopped['by']}, so {sent};"
            f" {' and '.join(due)} are due and are named once it runs again",)


def _box_after(route, paths, manager: str, notification: dict) -> str | None:
    """What the manager's input box shows after a digest that has no receipt yet, where the timer may end well.

    Only a submitted one counts: its asks come up again by themselves, while those of an uncertain send wait for its
    receipt, and the failed run is what tells somebody. One that arrived altered has its answer. None also where the
    look cannot name the box, or where nothing would page a held one."""
    from ..message_transport import box_after_a_send

    if (notification["notification"] != "submitted" or notification["transport"] != "submitted"
            or notification["request_persisted"] is not True):
        return None
    return _BOX.get(box_after_a_send(paths.package, route.peer_destination, paths.bot_runtime(manager)))


def _reports(selection) -> dict:
    return {"count": len(selection.reports), "message_ids": list(selection.reports), "held": selection.reports_held}


def _selection_notes(selection, args) -> tuple[str, ...]:
    """Explain the canonical selector's exclusions without making a new selection."""
    notes = []
    if selection.held:
        notes.append(f"recheck: {selection.held} task(s) held by the {args.repeat_h:g}h repeat window;"
                     " wait for that window to pass before another recheck")
    if selection.reports_held:
        notes.append(f"recheck: {selection.reports_held} report(s) without a receipt were named by a digest that has"
                     f" none either; they are named again once its {args.repeat_h:g}h repeat window has passed")
    if selection.uncertain:
        ids = ", ".join(selection.uncertain_request_ids)
        notes.append(f"recheck: {selection.uncertain} task(s) held for uncertain prior delivery;"
                     f" inspect the original receipt with claudlobby request show REQUEST_ID: {ids};"
                     " no replacement digest was sent for them")
    if selection.waiting:
        scope = [part for name in ("root", "fleet") if (given := getattr(args, name)) is not None
                 for part in (f"--{name}", str(given))]
        cli = shlex.join(["claudlobby", *scope])
        notes.append(f"recheck: {selection.waiting} escalated task(s) waiting on a human;"
                     f" inspect {cli} fleet inbox, then {cli} task question show EVENT_ID")
    return tuple(notes)


def _standing(selection) -> tuple[str, ...]:
    ids = selection.standing_task_ids
    if not ids:
        return ()
    return (f"recheck: {len(ids)} standing goal(s) a person assigned without a deadline"
            f" not re-checked: {', '.join(ids[:5])}{' …' if len(ids) > 5 else ''}",)


def dispatch(args, *, timed: bool = False) -> CommandOutput:
    from ..active_config import ActivationError as ActiveConfigError
    from ..activation_state import ActivationError
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..message_context import MessageContextError
    from ..operation_context import OperationContextError, OperationContextUnavailableError
    from ..paths import InvalidPathSelector
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError
    from ..releases import ReleaseError
    from ..request_receipts import ReceiptBusy, ReceiptConflict, ReceiptError
    from ..task_operations import TaskRecordingError
    from ..task_queries import TaskQueryError
    from ..task_recheck import RecheckUnresolved
    from ..task_state import TaskStateError

    try:
        return _dispatch(args, timed=timed)
    except CommandFailure:
        raise
    except RecheckUnresolved as exc:
        raise CommandFailure("unavailable", str(exc),
                             data={"issues": [asdict(issue) for issue in exc.issues]}) from exc
    except TaskRecordingError as exc:
        raise CommandFailure("unavailable", str(exc),
                             data={"recording": exc.recording,
                                   "request_persisted": exc.request_persisted,
                                   "message_id": exc.message_id}) from exc
    except (OperationContextUnavailableError, PendingMigrationError, DowngradeError,
            sqlite3.Error, OSError) as exc:
        raise CommandFailure("unavailable", "recheck identity or Plane storage is unavailable",
                             retryable=True) from exc
    except (ReceiptBusy, ReceiptConflict) as exc:
        raise CommandFailure("conflict", "recheck request conflicts with recorded history or another sweep") from exc
    except ReceiptError as exc:
        raise CommandFailure("invalid_argument", "recheck request receipt is invalid") from exc
    except TaskQueryError as exc:
        raise CommandFailure(exc.code, str(exc), hint=exc.hint,
                             retryable=exc.retryable) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid recheck root or fleet selector") from exc
    except (ActiveConfigError, ActivationError, PlanError, BotNotFoundError,
            MessageContextError, OperationContextError, TaskStateError, ReleaseError) as exc:
        raise CommandFailure("conflict", "active recheck scope or state is incomplete") from exc


def tick(args) -> int:
    """Generated timer adapter: one fresh request, the same public owner. A digest that was submitted and has no
    receipt yet ends the run well where a look can name the manager's input box; by hand it is a failure."""
    if os.environ.get("TASK_RECHECK_ENABLED") == "0":
        print("task-recheck: OFF here (TASK_RECHECK_ENABLED=0); no re-check will be sent")
        return 0
    args.fleet = args.tick_fleet
    args.request_id = str(uuid4())
    args.max_age_h = 48.0
    args.repeat_h = 24.0
    args.dry_run = False
    args.by = None
    args.public_command = "task.recheck"
    return execute("task.recheck", lambda: dispatch(args, timed=True), json_output=False,
                   request_id=args.request_id)
