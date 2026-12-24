"""Public task permission requests and explicit local operator decisions."""

from contextlib import closing
import json
import sqlite3
from uuid import uuid4

from ..activation_state import ActivationError
from ..caller_markers import ANY_FLEET_SETTING, carries
from ..command_result import CommandFailure, CommandOutput
from ..application_permissions import decide_and_notify_permission, inspect_permission_notification
from ..plain_words import visible


def _scope(path):
    from ..task_permissions import PermissionScope
    from .checkin import _json_file
    try:
        return PermissionScope.from_dict(_json_file(path, cap=16_384))
    except (CommandFailure, ValueError) as exc:
        raise CommandFailure("invalid_argument", "scope file must contain bounded action, target and constraints JSON") from exc


def _task(conn, permission, fleet_uid):
    """The title of a request's task, and whether it is still what was asked for; both None when the task can't
    be read."""
    from ..task_permissions import asks_for_open_work
    from ..task_queries import TaskQueryError, show_task
    from ..task_state import TaskStateError
    try:
        task = show_task(conn, permission.task_id, fleet_uid=fleet_uid).require_resolved()
    except (TaskQueryError, TaskStateError):
        return None, None
    return task.title, asks_for_open_work(task, permission)


def dispatch(args):
    from ..activation_identity import read_current_identity_bindings
    from ..active_config import runtime_read_stamp
    from ..config_plan import PlanError
    from ..operation_context import (
        OperationContextError, resolve_operation_scope, resolve_task_mutation_context,
    )
    from ..plane.db import connect_ro, db_file
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError, require_current_schema
    from ..request_receipts import ReceiptError
    from ..runtime_admission import (RuntimeIdentity, mutation_admission,
                                     runtime_release_id, runtime_provenance)
    from .message_write import _bound_release
    from ..task_operations import TaskRecordingError
    from ..task_permissions import _text, read_permission, request_permission, require_permission
    from ..task_queries import TaskQueryError
    from ..task_state import TaskStateError
    from .host_owner import _approve, _terminal
    from ..request_ids import canonical_request_id
    from . import permission_terminal as person

    release_id = None
    provenance = {}
    verb = args.permission_action
    # A person left something out, at a terminal (``_task_write_parsers``): the terminal asks and fills it in.
    asked = verb in {"approve", "decline"} and None in (args.permission_id, args.scope_sha256, args.reason,
                                                        args.request_id)
    try:
        if args.seed:
            raise CommandFailure("conflict", "seed configuration has no task permissions")
        if asked:
            args.request_id = str(uuid4()) if args.request_id is None else args.request_id
            args.reason = person.REASON if args.reason is None else args.reason
            if visible(args.reason) != args.reason:
                raise CommandFailure("invalid_argument", "--reason must be one line of plain text")
            _text(args.reason, "reason", 2048)  # before anything is shown and asked
        if verb not in {"show", "check", "list"}:
            canonical_request_id(args.request_id)
        scope = _scope(args.scope_file) if verb in {"request", "check"} else None
        selected, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
        root = selected.paths.root

        def waiting():
            """The fleet's requests nobody has answered: rows, whether there are more, whether one was unreadable."""
            from ..plane.team_answer import cli_rows
            nonlocal release_id, provenance
            selection = runtime_read_stamp(root, package=selected.paths.package)
            if selection is None:
                raise CommandFailure("conflict", "no active host selection")
            release_id, provenance = selection.release_id, selection.provenance
            bindings = read_current_identity_bindings(root, selected.fleet.name, package=selected.paths.package)
            with closing(connect_ro(db_file(root))) as conn:
                conn.execute("BEGIN")
                require_current_schema(conn)
                found = cli_rows(conn, root, selected.fleet, bindings)
            selection.check(root, package=selected.paths.package,
                            message="host selection changed during permission read")
            return found

        if verb == "list":
            # Read-only like show, so a bot may run it too: it reads only its own fleet's requests.
            rows, more, unread = waiting()
            lines = [
                f"{row['permission_id']}\t{row['kind']}\t{row['asked_by']}\t{row['task_id']}\t{visible(row['task_title'])}"
                f"\t{visible(row['target'])}" + ("" if row["open"] else "\tits work has ended or moved on: it can only be declined")
                for row in rows]
            if unread:
                lines.append("Some requests could not be read, so more may be waiting than are listed.")
            elif more:
                lines.append("More requests are waiting than are listed.")
            data = {"requests": rows, "more": more, "unread": unread, **provenance}
            return CommandOutput(data, release_id=release_id, lines=tuple(lines) or ("No requests waiting.",))
        if verb == "show":
            selection = runtime_read_stamp(root, package=selected.paths.package)
            if selection is None:
                raise CommandFailure("conflict", "no active host selection")
            release_id = selection.release_id
            provenance = selection.provenance
            bindings = read_current_identity_bindings(root, selected.fleet.name, package=selected.paths.package)
            with closing(connect_ro(db_file(root))) as conn:
                conn.execute("BEGIN")
                require_current_schema(conn)
                permission = read_permission(conn, args.permission_id,
                    root=root, host_uid=bindings["host_uid"], fleet_uid=bindings["fleet_uid"])
            selection.check(root, package=selected.paths.package,
                            message="host selection changed during permission read")
            data = permission.as_dict()
        else:
            is_decision = verb in {"approve", "decline", "revoke"}
            if is_decision and (origin is not None
                                or carries((*ANY_FLEET_SETTING, "CLAUDLOBBY_RELEASE_ID"))):
                raise CommandFailure("conflict", "permission decisions require a local operator, not a generated bot or timer")
            if not is_decision and (origin is None or origin.bot_id is None):
                raise CommandFailure("conflict", "permission request/check requires a generated bot caller")
            expected = _bound_release(selected.paths.package, generated=origin is not None)
            preview = None
            preview_stamp = None
            if is_decision:
                # No identity registration or activation lock while the human
                # considers a decision. Re-admit the same runtime after approval.
                asked_at = None
                with _terminal(root) as terminal:
                    if args.permission_id is None:
                        row = person.choose(terminal, verb, selected.fleet.name, *waiting())
                        args.permission_id, asked_at = row["permission_id"], row["asked_at"]
                    with mutation_admission(root, identity=RuntimeIdentity.current()) as release:
                        expected = release_id = runtime_release_id(release)
                        preview_stamp = runtime_read_stamp(root, package=selected.paths.package)
                        provenance = runtime_provenance(release)
                        bindings = read_current_identity_bindings(root, selected.fleet.name,
                                                                   package=selected.paths.package)
                        with closing(connect_ro(db_file(root))) as conn:
                            conn.execute("BEGIN")
                            require_current_schema(conn)
                            preview = read_permission(conn, args.permission_id, root=root,
                                host_uid=bindings["host_uid"], fleet_uid=bindings["fleet_uid"])
                            title, still_open = _task(conn, preview, bindings["fleet_uid"]) if asked else (None, None)
                        if asked and args.scope_sha256 is None:
                            args.scope_sha256 = preview.scope.digest  # of the very record that is shown
                        if preview.scope.digest != args.scope_sha256:
                            raise CommandFailure("conflict", "selected scope differs from the permission request")
                    if asked:
                        person.confirm(terminal, verb, selected.fleet.name, preview, title=title,
                                       still_open=still_open, asked_at=asked_at)
                        # An installed command finds its own root; another one was told which.
                        person.say_how_to_repeat(terminal, verb, selected.fleet.name, preview, reason=args.reason,
                                                 request_id=args.request_id,
                                                 root=None if selected.paths.package.installation else root)
                    else:
                        terminal.write(json.dumps(preview.as_dict(), ensure_ascii=True, indent=2) + "\n")
                        _approve(terminal, verb.upper())
            with mutation_admission(root, identity=RuntimeIdentity.current(), expected_release=expected) as release:
                release_id = runtime_release_id(release)
                provenance = runtime_provenance(release)
                if preview is not None:
                    preview_stamp.check(root, package=selected.paths.package,
                                        message="runtime changed during confirmation; inspect it again")
                    with closing(connect_ro(db_file(root))) as conn:
                        conn.execute("BEGIN")
                        require_current_schema(conn)
                        current = read_permission(conn, args.permission_id, root=root,
                            host_uid=bindings["host_uid"], fleet_uid=bindings["fleet_uid"])
                    if current != preview:
                        raise CommandFailure("conflict", "permission changed during confirmation; inspect it again")
                ctx = resolve_task_mutation_context(root=root, fleet=selected.fleet.name,
                                                    package=selected.paths.package)
                if verb == "request":
                    result = request_permission(ctx, args.request_id, args.task_id,
                                                scope=scope, reason=args.reason)
                elif verb == "check":
                    with closing(connect_ro(db_file(root))) as conn:
                        conn.execute("BEGIN")
                        require_current_schema(conn)
                        permission = require_permission(ctx, conn, args.permission_id, scope=scope)
                    return CommandOutput({**permission.as_dict(), "allowed": True,
                        "execution": "not_requested", **provenance}, release_id=release_id,
                        lines=(f"{permission.permission_id}\tapproved for exact scope; no effect executed",))
                else:
                    result, notification = decide_and_notify_permission(ctx, selected.paths.package,
                        args.request_id, args.permission_id,
                        decision=verb, scope_sha256=args.scope_sha256, reason=args.reason,
                        **({"release_id": None, **provenance} if provenance else {}))
                data = {**result.permission.as_dict(), "request_id": result.request_id,
                        "recording": result.recording, "replayed": result.replayed,
                        "execution": result.execution}
                if is_decision:
                    data["notification"] = notification
        data.update(provenance)
        lines = (person.outcome(result.permission, notification) if asked
                 else json.dumps(data, ensure_ascii=True, sort_keys=True),)
        return CommandOutput(data, release_id=release_id, lines=lines)
    except CommandFailure:
        raise
    except TaskRecordingError as exc:
        raise CommandFailure("unavailable", str(exc), release_id=release_id,
            data={"recording": exc.recording, "execution": "not_requested",
                  "request_id": exc.request_id}) from exc
    except TaskQueryError as exc:
        raise CommandFailure(exc.code, str(exc), release_id=release_id) from exc
    except (ActivationError, ReceiptError, TaskStateError, PlanError, OperationContextError) as exc:
        raise CommandFailure("conflict", str(exc), release_id=release_id) from exc
    except (OSError, sqlite3.Error, PendingMigrationError, DowngradeError) as exc:
        raise CommandFailure("unavailable", "permission storage or active identity is unavailable",
                             release_id=release_id) from exc
