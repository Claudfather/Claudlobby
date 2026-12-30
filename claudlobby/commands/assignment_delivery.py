"""Public generated-manager assignment delivery over the strict domain owner."""

from __future__ import annotations

import sqlite3

from ..command_result import CommandFailure, CommandOutput


def dispatch(args) -> CommandOutput:
    from ..activation_state import ActivationError
    from ..application_messages import _effect_failure, deliver_bound_assignment
    from ..checkout_age import old_checkout
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..message_context import MessageContextError, resolve_message_route
    from ..message_operations import MessageConflict
    from ..operation_context import (OperationContextError, OperationContextUnavailableError,
                                     bind_task_context, resolve_operation_scope)
    from ..paths import InvalidPathSelector
    from ..plane.contracts import ContractViolation
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError
    from ..releases import ReleaseError
    from ..request_ids import canonical_request_id
    from ..request_receipts import ReceiptBusy, ReceiptConflict, ReceiptError
    from ..runtime_admission import (RuntimeIdentity, mutation_admission,
                                     runtime_release_id, runtime_route_matches)
    from ..task_operations import TaskRecordingError, _reader
    from ..task_queries import TaskQueryError, show_assignment
    from ..task_state import TaskStateError
    from .message_write import _body, _bound_release, _minutes

    release_id = None
    try:
        if args.seed:
            raise CommandFailure("conflict", "seed configuration has no assignment delivery")
        request_id = canonical_request_id(args.request_id)
        if not isinstance(args.assignment_id, str) or not args.assignment_id.strip() or "\0" in args.assignment_id:
            raise CommandFailure("invalid_argument", "ASSIGNMENT_ID requires a task assignment reference")
        minutes = _minutes(args)
        body = _body(args)
        selected, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
        if selected.paths.seed or origin is None or origin.bot_id != selected.fleet.manager:
            raise CommandFailure("conflict", "assignment delivery requires a generated fleet manager")
        bound_release = _bound_release(selected.paths.package, generated=True)
        with mutation_admission(selected.paths.root, identity=RuntimeIdentity.current(),
                                expected_release=bound_release) as release:
            release_id = runtime_release_id(release)
            ctx = bind_task_context(selected, origin=origin)
            if (ctx.caller != ctx.bots.get(selected.fleet.manager)
                    or ctx.caller_fleet_uid != ctx.fleet_uid):
                raise CommandFailure("conflict", "selected fleet manager identity is not the caller",
                                     release_id=release_id)
            with _reader(ctx) as conn:
                view = show_assignment(conn, args.assignment_id, fleet_uid=ctx.fleet_uid)
            workers = [name for name, actor in ctx.bots.items()
                       if actor.uid == view.assignment.assignee_uid]
            if len(workers) != 1:
                raise CommandFailure("conflict", "assignment worker is not a unique active bot",
                                     release_id=release_id)
            route = resolve_message_route(workers[0], root=selected.paths.root,
                                          fleet=selected.fleet.name,
                                          package=selected.paths.package)
            if (not runtime_route_matches(release, route) or route.host_uid != ctx.host_uid
                    or route.selected_fleet_uid != ctx.fleet_uid
                    or route.caller_fleet_uid != ctx.caller_fleet_uid
                    or route.caller != ctx.caller or route.peer != ctx.bots[workers[0]]
                    or route.manager != ctx.caller):
                raise CommandFailure("conflict", "assignment route differs from active task identities",
                                     release_id=release_id)
            if minutes is None:
                result = deliver_bound_assignment(ctx, route, body=body, request_id=request_id,
                                                  assignment_id=args.assignment_id, retry_uncertain=args.retry_uncertain)
            else:
                from ..application_waiting import send_when_free
                result = send_when_free(route, body=body, request_id=request_id, assignment=view.assignment, minutes=minutes)
        data = result.data
        checkout = old_checkout(selected.paths, workers[0], view.task.repo)
        if checkout:
            data = {**data, "checkout": checkout}
        held = data["delivery"] == "held"
        line = (f"{data['task_id']}\t{data['assignment_id']}\t{data['message_id']}\t"
                f"recording={data['recording']}\tdelivery={'held' if held else 'received'}"
                + (f"\treplaces={data['replaces']}" if "replaces" in data else ""))
        notes = (([data["delivery_note"]] if held else []) + ([data["history"]["note"]] if "history" in data else [])
                 + ([checkout["note"]] if checkout else []))
        return CommandOutput(data, release_id=release_id, lines=(line, *(f"{note}." for note in notes)))
    except CommandFailure:
        raise
    except TaskRecordingError as exc:
        data = {"fleet": selected.fleet.name if "selected" in locals() else None,
                "task_id": exc.task_id, "assignment_id": exc.assignment_id,
                "message_id": exc.message_id, "recording": exc.recording,
                "request_persisted": exc.request_persisted, "transport": "not_requested",
                "delivery": "not_requested", "receipt_observation": None,
                "integrity_verdict": None}
        code = "delivery_unknown" if exc.recording == "committed" else "unavailable"
        message = ("assignment intent committed; native delivery was not attempted; inspect the request"
                   if exc.recording == "committed" else
                   "assignment recording is unconfirmed; inspect the request")
        raise _effect_failure(code, message, data=data, request_id=request_id, release_id=release_id) from exc
    except ReceiptBusy as exc:
        raise CommandFailure("conflict", "another invocation holds this request",
                             hint=f"Retry the same request UUID {request_id} after it exits.",
                             retryable=True, release_id=release_id) from exc
    except (ReceiptConflict, MessageConflict) as exc:
        raise CommandFailure("conflict", "assignment request conflicts with recorded history or route",
                             release_id=release_id) from exc
    except ReceiptError as exc:
        raise CommandFailure("conflict", "assignment request receipt is invalid or unsafe",
                             release_id=release_id) from exc
    except TaskQueryError as exc:
        raise CommandFailure(exc.code, str(exc), hint=exc.hint,
                             retryable=exc.retryable, release_id=release_id) from exc
    except ContractViolation as exc:
        raise CommandFailure("conflict", "assignment capture or Plane contract is invalid",
                             release_id=release_id) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid assignment root or fleet selector",
                             release_id=release_id) from exc
    except OperationContextUnavailableError as exc:
        raise CommandFailure("unavailable", "assignment identity registry is unavailable",
                             retryable=True, release_id=release_id) from exc
    except (MessageContextError, OperationContextError, BotNotFoundError,
            ActivationError, PlanError, TaskStateError) as exc:
        raise CommandFailure("conflict", "active assignment scope or state is invalid",
                             release_id=release_id) from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected release is unavailable or mismatched",
                             release_id=release_id) from exc
    except (PendingMigrationError, DowngradeError, OSError, sqlite3.Error) as exc:
        raise CommandFailure("unavailable", "assignment scope or storage is unavailable",
                             release_id=release_id) from exc
