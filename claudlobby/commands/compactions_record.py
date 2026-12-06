"""Record the selected fleet's Claude Code compactions on the Plane (#2206).

The pulse runs this each tick; a manager may run it after ``bot compact`` to
see the compaction at once. Each compact_boundary row a bot's transcripts
appended since the last pass becomes one ``compaction`` event, once
(``claudlobby.compactions``), and the first main-chain call after each boundary
becomes one ``compaction_first_call`` event, in the pass that reads the call. A
bot whose transcript cannot be read is named with its reason and records
nothing; only a Plane that refused the events fails the command, and then no
cursor moves.

With ``--dry-run`` the same read runs behind the same checks, and the command
prints what a pass would record now, the boundaries it would leave waiting for a
first call and the saved cursor, and records nothing: no event reaches the Plane,
and the cursor file is neither created nor changed (#3281).
"""

from __future__ import annotations

import sqlite3

from ..command_result import CommandFailure, CommandOutput


def dispatch(args) -> CommandOutput:
    from ..active_config import ActivationError
    from ..compactions import preview_compactions, record_compactions
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..operation_context import OperationContextError, OperationContextUnavailableError
    from ..paths import InvalidPathSelector
    from ..plane import emit_api
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError
    from ..releases import ReleaseError
    from .checkin import _scope

    dry_run = bool(getattr(args, "dry_run", False))
    try:
        destination, origin, selected, _bindings = _scope(args)
        root = destination.paths.root
        from ..runtime_admission import mutation_admission, RuntimeIdentity, runtime_route_matches
        from .message_write import _bound_release
        bound = _bound_release(destination.paths.package, generated=origin is not None)
        with mutation_admission(root, identity=RuntimeIdentity.current(), expected_release=bound) as current:
            if not runtime_route_matches(current, selected, package=destination.paths.package):
                raise CommandFailure("release_mismatch", "current compaction runtime changed",
                                     data=selected.provenance)
            selected.check(root, package=destination.paths.package)
            def emit(raws):
                selected.check(root, package=destination.paths.package)
                return emit_api.emit_batch(root, raws)
            if dry_run:
                data = preview_compactions(destination.paths, destination.fleet)
            else:
                data = record_compactions(destination.paths, destination.fleet, emit=emit)
        lines = _dry_run_lines(data) if dry_run else _record_lines(data)
        selected.check(root, package=destination.paths.package,
                       message="active compaction selection changed during the pass")
        data.update(selected.provenance)
        if data["error"]:
            raise CommandFailure("unavailable", f"compactions not recorded: {data['error']}",
                                 data=data, release_id=selected.release_id)
        return CommandOutput(data, release_id=selected.release_id, lines=lines)
    except CommandFailure:
        raise
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid compaction root or fleet selector") from exc
    except OperationContextUnavailableError as exc:
        raise CommandFailure("unavailable", "compaction identity registry is unavailable") from exc
    except (ActivationError, PlanError, OperationContextError, BotNotFoundError) as exc:
        raise CommandFailure("conflict", "active compaction scope is incomplete") from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected compaction release is unavailable") from exc
    except (OSError, sqlite3.Error, PendingMigrationError, DowngradeError) as exc:
        raise CommandFailure("unavailable", "compaction cursor or transcript source is unavailable") from exc


def _record_lines(data) -> tuple:
    """The text form of a pass: what the Plane took, per bot."""
    return (f"{data['fleet']}: {data['recorded']} compaction(s) recorded, "
            f"{data['first_calls']} first call(s) recorded"
            + (f"; not recorded: {data['error']}" if data["error"] else "") + ".",
            *(f"{row['bot']}: {row['rows']} row(s), {row['recorded']} new, "
              f"{row['duplicates']} already recorded, {row['first_calls']} first call(s); "
              f"read {row['bytes_read']} bytes"
              + (f", skipped {row['skipped_bytes']}" if row["skipped_bytes"] else "")
              + (f"; {len(row['pending'])} waiting for a first call" if row["pending"] else "")
              + (f"; unread: {row['reason']}" if row["reason"] else "")
              for row in data["bots"]))


def _dry_run_lines(data) -> tuple:
    """The text form of a dry run (#3281): what a pass would send now, per bot,
    and the saved cursor. Nothing here was recorded."""
    found = data["found"]
    lines = [f"{data['fleet']}: dry run, nothing recorded: {found['compactions']} compaction(s)"
             f" and {found['first_calls']} first call(s) found; cursor {data['cursor']}"
             + ("" if data["cursor_exists"] else ", none yet")
             + (", unreadable: a pass sets it aside" if data["cursor_reset"] else "") + "."]
    for row in data["bots"]:
        got, waiting = row["found"], len(row["pending"])
        text = (f"{row['bot']}: {row['rows']} row(s), {got['compactions']} compaction(s)"
                f" and {got['first_calls']} first call(s) found; read {row['bytes_read']} bytes")
        if row["skipped_bytes"]:
            text += f", skipped {row['skipped_bytes']}"
        if waiting:
            text += f"; {waiting} waiting for a first call"
        if row["reason"]:
            text += f"; unread: {row['reason']}"
        lines.append(text + _cursor_text(row["cursor"]))
    return tuple(lines)


def _cursor_text(cursor) -> str:
    """A dry run row's saved cursor: its last pass and each followed file's offset."""
    if cursor is None:
        return "; no cursor yet"
    return (f"; cursor: last pass {cursor['pass_at']}"
            + "".join(f", {name} at {offset}" for name, offset in cursor["offsets"].items()))
