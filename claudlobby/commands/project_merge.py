"""`claudlobby project merge`: ask the owner to approve one commit, then merge exactly that commit. Or merge one that
another bot has checked, where the owner lets the team do that without asking."""

import sqlite3

from ..activation_state import ActivationError
from ..command_result import CommandFailure, CommandOutput

_CODES = {"unavailable": "unavailable", "invalid_branch": "invalid_argument", "invalid_commit": "invalid_argument",
          "unsupported_origin": "invalid_argument"}


def _arguments(args):
    if args.checked:
        if args.request or args.task_id is None or args.reason is not None or args.permission_id is not None:
            raise CommandFailure("invalid_argument",
                                 "project merge --checked takes --task, not --request, --reason or --permission")
    elif args.request:
        if args.task_id is None or args.reason is None or args.permission_id is not None:
            raise CommandFailure("invalid_argument", "project merge --request takes --task and --reason, not --permission")
    elif args.permission_id is None or args.task_id is not None or args.reason is not None:
        raise CommandFailure("invalid_argument",
                             "project merge takes --permission from the approved request, not --task or --reason")


def _project(fleet, bot_id, name):
    project = next((entry for entry in fleet.bots[bot_id].projects if entry.name == name), None)
    if project is None:
        raise CommandFailure("not_found", f"{name} is not one of this bot's projects")
    return project


def dispatch(args):
    from ..config_plan import PlanError
    from ..git_projects import ProjectGitError, commit_identity, merge_checked, merge_project, request_merge
    from ..operation_context import OperationContextError, resolve_operation_scope, resolve_task_mutation_context
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError
    from ..request_ids import canonical_request_id
    from ..request_receipts import ReceiptError
    from ..runtime_admission import RuntimeIdentity, mutation_admission, runtime_provenance, runtime_release_id
    from ..task_operations import TaskRecordingError
    from ..task_queries import TaskQueryError
    from ..task_state import TaskStateError
    from .message_write import _bound_release

    release_id = None
    try:
        if args.seed:
            raise CommandFailure("conflict", "seed configuration has no projects")
        canonical_request_id(args.request_id)
        _arguments(args)
        selected, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
        if origin is None or origin.bot_id is None:
            raise CommandFailure("conflict", "project merge requires a generated bot caller")
        bot = selected.fleet.bots[origin.bot_id]
        project = _project(selected.fleet, bot.bot_id, args.project)
        root = selected.paths.root
        expected = _bound_release(selected.paths.package, generated=True)
        with mutation_admission(root, identity=RuntimeIdentity.current(), expected_release=expected) as release:
            release_id = runtime_release_id(release)
            provenance = runtime_provenance(release)
            ctx = resolve_task_mutation_context(root=root, fleet=selected.fleet.name, package=selected.paths.package)
            if args.request:
                result, saved = request_merge(
                    ctx, args.request_id, project, task_id=args.task_id, branch=args.branch, commit=args.commit,
                    reason=args.reason,
                    requests_dir=selected.paths.bot_runtime(bot.bot_id) / "data" / "permission-requests")
                data = {**result.permission.as_dict(), "request_id": result.request_id,
                        "recording": result.recording, "replayed": result.replayed,
                        "execution": "not_requested", "saved": str(saved)}
                line = f"{result.permission.permission_id}\t{result.permission.state}; merge once approved"
            elif args.checked:
                # The project as the configuration that these checks go by has it.
                merged = merge_checked(ctx, args.request_id, _project(ctx.context.fleet, bot.bot_id, args.project),
                                       task_id=args.task_id, branch=args.branch, commit=args.commit)
                data = {**merged.as_dict(), "recording": "committed"}
                line = f"{project.name}\tmain at {merged.after}"
            else:
                merged = merge_project(ctx, args.request_id, project, branch=args.branch, commit=args.commit,
                                       permission_id=args.permission_id,
                                       identity=commit_identity(bot.bot_id, bot.name, selected.fleet.name))
                data = {**merged.as_dict(), "recording": "committed"}
                line = f"{project.name}\tmain at {merged.after}" if merged.after else f"{project.name}\tmerged"
        data.update(provenance)
        return CommandOutput(data, release_id=release_id, lines=(line,))
    except CommandFailure:
        raise
    except ProjectGitError as exc:
        code = _CODES.get(exc.reason, "conflict")
        raise CommandFailure(code, str(exc), release_id=release_id, data={"reason": exc.reason}) from exc
    except TaskRecordingError as exc:
        raise CommandFailure("unavailable", str(exc), release_id=release_id,
            data={"recording": exc.recording, "request_id": exc.request_id}) from exc
    except TaskQueryError as exc:
        raise CommandFailure(exc.code, str(exc), release_id=release_id) from exc
    except (ActivationError, ReceiptError, TaskStateError, PlanError, OperationContextError) as exc:
        raise CommandFailure("conflict", str(exc), release_id=release_id) from exc
    except (OSError, sqlite3.Error, PendingMigrationError, DowngradeError) as exc:
        raise CommandFailure("unavailable", "project merge storage or active identity is unavailable",
                             release_id=release_id) from exc
