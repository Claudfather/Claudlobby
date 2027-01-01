"""Read-only fleet report listing over the existing Plane report decoder."""

from __future__ import annotations

import base64
import binascii
from datetime import datetime, timezone
import json
import shlex
import sqlite3

from ..command_result import CommandFailure, CommandOutput
from ..finished_tasks import shortened
from ..plain_words import visible
from ..plane.time import SINCE_FORMS, moment_back
from ..task_queries import cursor_since
from .task_read import _recorded_clock


def _since(raw: str | None, cursor: str | None = None) -> str | None:
    """The moment *raw* names, in UTC. A time back from now is counted on the first page only: a later page takes the
    moment from its cursor, whose scope then says whether it was made for the same window."""
    if raw is None:
        return None
    back = moment_back(raw)
    if back is not None:
        return cursor_since(cursor) or back.isoformat()
    try:
        instant = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError
        return instant.astimezone(timezone.utc).isoformat()
    except (AttributeError, ValueError, OverflowError) as exc:
        raise CommandFailure("invalid_argument", SINCE_FORMS) from exc


def _cursor(scope: dict, after: tuple[int, str]) -> str:
    payload = json.dumps({"v": 1, "scope": scope, "after": after},
                         sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


# What a read answers when the viewer's read position has moved since the page its cursor came from.
_POSITION_ADVANCED = "report read position advanced after this page"
# The scope keys that hold that position. Only an --unacknowledged read has them: it starts there.
_POSITION = ("prior_seq", "prior_ack_event")


def _only_the_position_moved(held: object, scope: dict) -> bool:
    """Whether a cursor's scope is the read's own but for the viewer's read position, the one
    difference an acknowledgement between two pages makes. The cursor must hold the position as
    every read writes it, none or a whole number. Anything else it differs in is a changed viewer,
    filter or release, or a token no read issued."""
    if not isinstance(held, dict):
        return False
    for key in _POSITION:
        if key not in held or key not in scope or (held[key] is not None and type(held[key]) is not int):
            return False
    return ({key: item for key, item in held.items() if key not in _POSITION}
            == {key: item for key, item in scope.items() if key not in _POSITION})


def _after(token: str | None, scope: dict, release_id: str | None) -> tuple[int, str] | None:
    if token is None:
        return None
    try:
        if not isinstance(token, str) or not 1 <= len(token) <= 4096:
            raise ValueError
        raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        value = json.loads(raw)
        if (not isinstance(value, dict) or set(value) != {"v", "scope", "after"}
                or type(value["v"]) is not int or value["v"] != 1):
            raise ValueError
        key = value["after"]
        if (not isinstance(key, list) or len(key) != 2 or type(key[0]) is not int
                or key[0] < 1 or not isinstance(key[1], str) or not key[1]):
            raise ValueError
        if value["scope"] != scope:
            if not _only_the_position_moved(value["scope"], scope):
                raise ValueError
            raise CommandFailure("conflict", _POSITION_ADVANCED, release_id=release_id)
        return key[0], key[1]
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise CommandFailure("invalid_argument", "invalid report cursor or changed viewer, filters or read position",
                             release_id=release_id) from exc


def _words(row: dict, limit: int | None = None) -> str:
    """A report's summary, cut at ``limit``, or what stands in its place where it can't be shown; on one line."""
    report = row["report"]
    if report["state"] in ("captured", "legacy"):
        text = row["summary"] if limit is None else shortened(row["summary"], limit)
        summary = " ".join(text.split()) or "[summary unavailable]"
    else:
        summary = f"[content {report['state']}]"
    if report["state"] in ("withheld", "truncated", "unsupported"):
        # These decoder states have fixed product-authored reasons. Invalid
        # content can carry nested exception text, which stays out of plain output.
        summary += f" {report['reason']}"
        if report["state"] == "withheld":
            summary += ("; inspect state/plane/capture.json for future records; "
                        "this read cannot recover withheld historical content")
        elif report["state"] == "truncated":
            summary += "; this read cannot reconstruct missing historical content"
        else:
            summary += "; inspect the recorded report and matching installed release before interpreting its evidence"
    elif report["state"] == "invalid":
        summary += " stored report content is missing or invalid; inspect the recorded report and matching installed release"
    return visible(summary)


def _at(clock, recorded: str | None) -> str:
    """A recorded time as ``clock`` writes it, and a dash where none is recorded."""
    return clock(recorded) if recorded else "—"


def _columns(row: dict, clock) -> tuple[str, ...]:
    """What a report's line starts with, here and in the inbox: ID, author, status and time."""
    return (visible(row["message_id"]), visible(row["author"]), visible(row["status"] or "unknown"),
            _at(clock, row.get("occurred_at")))


def _line(row: dict, clock=None) -> str:
    """A report, tab-separated: ID, author, status, time, task, pull request and the whole summary."""
    task = row.get("task_id") or row.get("historical_task_reference")
    link = (row.get("evidence") or {}).get("pr_url")
    return "\t".join((*_columns(row, clock or _recorded_clock()), visible(task) or "—", visible(link) or "—", _words(row)))


def _nothing(args, fleet: str) -> str:
    """That a page holds no report, naming the filters that were given."""
    given = [f"{flag} {visible(value)}" for flag, value in (
        ("--bot", args.bot), ("--status", args.status), ("--workstream", args.workstream),
        ("--since", args.since)) if value is not None]
    if args.unacknowledged:
        given.append("--unacknowledged")
    if not given:
        return f"No {'reports' if args.cursor is None else 'further report'} in fleet {fleet}."
    further = "" if args.cursor is None else "further "
    return f"No {further}report in fleet {fleet} matches {' '.join(given)}."


def _page_lines(args, fleet: str, items: list, next_cursor: str | None, ack_cursor: str | None) -> tuple[str, ...]:
    """A page as text: its reports or that there are none, whether more follow, and, only where the page
    may be acknowledged, how. That acknowledgement reaches no report this read has not shown."""
    clock = _recorded_clock()
    lines = tuple(_line(item, clock) for item in items) or (_nothing(args, fleet),)
    if next_cursor:
        again = ", or, once you have acknowledged, run the read again without one." if ack_cursor else ""
        lines += (f"More reports follow, not shown yet: add --cursor {next_cursor}{again}",)
    if ack_cursor:
        lines += ("To mark as read what this read has shown so far, and nothing after it: "
                  f"claudlobby --json fleet reports ack --through {ack_cursor} --request-id NEW_UUID",)
    return lines


def _storage_hint(root, note) -> str:
    """Classify the reader's fixed refusal families, never its nested errors."""
    note = note if isinstance(note, str) else ""
    if note.startswith("no plane db at "):
        reason = "No Plane database was found at the selected root."
    elif note.startswith("the matcher installed at "):
        reason = "The selected package's Plane reader is unavailable or incompatible; inspect host releases."
    elif note.startswith("no fleet is named"):
        reason = "No fleet was named for this Plane read; supply --fleet from the active selection."
    elif note.startswith("the plane at ") and " holds no bot of fleet" in note:
        reason = "This Plane source has no recorded bot roster for the selected fleet; verify the root and fleet."
    else:
        reason = "The selected Plane report source is unreadable or unavailable."
    prefix = f"claudlobby --root {shlex.quote(str(root))}"
    return (f"{reason} Inspect {prefix} plane status and {prefix} host status; "
            "verify the root and selected release. This read does not create, restore or migrate storage.")


def _item(row: dict) -> dict:
    """Name the canonical public fields without changing the shared decoder."""
    canonical_task = row["work_item_id"] or None
    historical = row["task_id"] or None
    if historical == canonical_task:
        historical = None
    return {
        "message_id": row["plane_msg_id"],
        "author": row["bot"],
        "occurred_at": row["ts"],
        "ingest_seq": row["_seq"],
        "task_id": canonical_task,
        "historical_task_reference": historical,
        "assignment_id": row["assignment_id"] or None,
        "task_event": row["task_event"],
        "status": row["status"] or None,
        "summary": row["summary"],
        "report": row["report"],
        "evidence": {field: row[field] for field in (
            "pr_url", "pr_role", "artifact", "issues", "skill", "progress")},
    }


def _read(args) -> CommandOutput:
    from ..activation_state import ActivationError
    from ..activation_identity import read_current_identity_bindings
    from ..brief import plane_session
    from ..active_config import runtime_read_stamp
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..operation_context import (
        OperationContextError, OperationContextUnavailableError, bind_task_context,
        resolve_operation_scope,
    )
    from ..paths import InvalidPathSelector
    from ..plane.migrations import DowngradeError
    from ..plane.queries import FLEET_REPORT_WORKSTREAMS_SQL, FLEET_WORKSTREAM_RECORDED_SQL
    from ..plane.schema_state import PendingMigrationError, require_current_schema
    from ..report_cursors import CursorError, decode_cursor, issue_cursor, validate_prefix
    from ..releases import ReleaseError

    release_id = None
    try:
        if args.seed:
            raise CommandFailure("conflict", "seed configuration has no report history")
        if type(args.limit) is not int or not 1 <= args.limit <= 1000:
            raise CommandFailure("invalid_argument", "--limit must be from 1 to 1000")
        if args.bot is not None and (not args.bot or args.bot != args.bot.strip()):
            raise CommandFailure("invalid_argument", "--bot requires one exact author")
        if args.status is not None and (not args.status or args.status != args.status.strip()):
            raise CommandFailure("invalid_argument", "--status requires one exact status")
        if args.workstream is not None and (not args.workstream or args.workstream != args.workstream.strip()):
            raise CommandFailure("invalid_argument", "--workstream requires one exact workstream ID")
        since = _since(args.since, args.cursor)
        destination, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
        if destination.paths.seed:
            raise CommandFailure("conflict", "seed configuration has no report history")
        if origin is not None and (origin.bot_id is None or origin.fleet.name != destination.fleet.name):
            raise CommandFailure("conflict", "generated report viewer differs from the selected fleet")
        selected = runtime_read_stamp(destination.paths.root, package=destination.paths.package)
        if selected is None:
            raise CommandFailure("conflict", "active report selection is unavailable")
        release_id = selected.release_id
        bindings = read_current_identity_bindings(destination.paths.root, destination.fleet.name,
                                                   package=destination.paths.package)
        if (bindings["manager"] != destination.fleet.manager
                or set(bindings["bots"]) != set(destination.fleet.bots)):
            raise CommandFailure("conflict", "active report identity bindings differ from frozen fleet",
                                 release_id=release_id)
        viewer = viewer_uid = None
        if origin is not None:
            ctx = bind_task_context(destination, origin=origin)
            viewer, viewer_uid = ctx.caller.alias, ctx.caller.uid
            if (ctx.caller_fleet_uid != bindings["fleet_uid"]
                    or ctx.fleet_uid != bindings["fleet_uid"]
                    or viewer_uid != bindings["bots"].get(origin.bot_id)):
                raise CommandFailure("conflict", "report viewer differs from the selected fleet",
                                     release_id=release_id)
        elif args.unacknowledged:
            raise CommandFailure("conflict", "unacknowledged reports require a generated viewer; ordinary reads have no read position",
                                 release_id=release_id)
        session, _note = plane_session(destination.paths, destination.fleet.name)
        if session is None:
            raise CommandFailure("unavailable", "Plane report storage is unavailable; inspect host status",
                                 retryable=True, release_id=release_id,
                                 hint=_storage_hint(destination.paths.root, _note))
        with session:
            session.conn.execute("BEGIN")
            require_current_schema(session.conn)
            if session.pr.fleet_uid(session.conn, destination.fleet.name) != bindings["fleet_uid"]:
                raise CommandFailure("conflict", "report fleet identity differs from the active binding",
                                     release_id=release_id)
            ack = None
            if origin is not None:
                entry = session.pr.roster(session.conn, destination.fleet.name).get(origin.bot_id.lower())
                if entry is None or viewer_uid not in entry["uids"]:
                    raise CommandFailure("unavailable", "report viewer identity is unavailable",
                                         release_id=release_id)
                ack = session.pr.newest_ack(session.conn, entry["uids"])
            prior_seq = ack["seq"] if ack else None
            prior_ack_seq = ack["landed_seq"] if ack else None
            eligible = (origin is not None and args.unacknowledged and args.bot is None
                        and args.status is None and since is None and args.workstream is None)
            cursor_identity = {"host_uid": bindings["host_uid"],
                               "fleet_uid": bindings["fleet_uid"], "viewer_uid": viewer_uid,
                               **selected.cursor_scope} if eligible else None
            scope = {"fleet_uid": bindings["fleet_uid"], "viewer_uid": viewer_uid,
                     "release_id": release_id, **selected.provenance, "author": args.bot, "status": args.status,
                     "since": since, "workstream": args.workstream, "unacknowledged": args.unacknowledged}
            if moment_back(args.since) is not None:
                scope["window"] = args.since
            if args.unacknowledged:
                # Only an unacknowledged read's rows depend on the viewer's read
                # position: it starts there, so its next page is served only at
                # the position its last page was. Any other listing returns the
                # same rows wherever the position is, so an acknowledgement by the
                # same viewer between its pages leaves its cursor valid (#2837).
                scope.update(prior_seq=prior_seq, prior_ack_event=prior_ack_seq)
            after = None if eligible else _after(args.cursor, scope, release_id)
            # An unacknowledged read starts at the viewer's read position, as
            # the ACK does: nothing at or below it is unacknowledged.
            since_seq = prior_seq if args.unacknowledged else None
            # The workstream each report names (#1053), read over report_rows'
            # own population: the same WHERE and binds, in the same snapshot.
            window = session.pr.since_form(since)
            named = dict(session.conn.execute(FLEET_REPORT_WORKSTREAMS_SQL, (
                bindings["fleet_uid"], destination.fleet.name, window, window,
                since_seq, since_seq)).fetchall())
            # An ID this fleet never recorded is most likely a typo, and an empty
            # page would read as "no reports": refuse it. A workstream that was
            # recorded, open, closed or archived, lists its reports, if any.
            if (args.workstream is not None and args.workstream not in named.values()
                    and session.conn.execute(FLEET_WORKSTREAM_RECORDED_SQL, (
                        args.workstream, bindings["fleet_uid"])).fetchone() is None):
                raise CommandFailure("not_found", "no workstream by that ID: this fleet recorded none, "
                                     "and no report in this read names one", release_id=release_id,
                                     hint="Read the fleet's workstreams with claudlobby --json workstream list.")
            rows = session.pr.report_rows(session.conn, destination.fleet.name,
                                          bot=args.bot, status=args.status, since=since,
                                          since_seq=since_seq)
            if any(row["plane_msg_id"] not in named for row in rows):
                # The two reads share their WHERE and their snapshot, so a row
                # the first missed means they drifted apart: refuse, rather
                # than call that report unnamed.
                raise CommandFailure("conflict", "report workstreams differ from the report rows",
                                     release_id=release_id)
            if args.workstream is not None:
                rows = [row for row in rows if named[row["plane_msg_id"]] == args.workstream]
            if args.unacknowledged:
                rows = session.pr.unacked_rows(rows, prior_seq)
            # The shared reader's historical display order is event time. A
            # report may be backdated, so page only after ingest ordering.
            rows.sort(key=lambda row: (row["_seq"], row["plane_msg_id"]))
            if eligible:
                served = []
                if args.cursor is not None:
                    prefix = decode_cursor(destination.paths.root, args.cursor,
                                           identity=cursor_identity)
                    if prefix.prior_seq != prior_seq or prefix.prior_ack_seq != prior_ack_seq:
                        raise CommandFailure("conflict", _POSITION_ADVANCED,
                                             release_id=release_id)
                    served = validate_prefix(prefix, rows)
                remaining = rows[len(served):]
                page = remaining[:args.limit]
                ack_cursor = (issue_cursor(destination.paths.root, cursor_identity,
                                           prior_seq=prior_seq, prior_ack_seq=prior_ack_seq,
                                           rows=[*served, *page]) if page else args.cursor)
                next_cursor = ack_cursor if len(remaining) > args.limit else None
            else:
                if after is not None:
                    rows = [row for row in rows if (row["_seq"], row["plane_msg_id"]) > after]
                page = rows[:args.limit]
                next_cursor = (_cursor(scope, (page[-1]["_seq"], page[-1]["plane_msg_id"]))
                               if len(rows) > args.limit else None)
                ack_cursor = None
            items = [{**_item(row), "workstream_id": named[row["plane_msg_id"]]} for row in page]
            lines = _page_lines(args, destination.fleet.name, items, next_cursor, ack_cursor)
        selected.check(destination.paths.root, package=destination.paths.package, message='active report selection changed during read')
        return CommandOutput({**selected.provenance, "fleet": destination.fleet.name, "viewer": viewer,
                              "viewer_uid": viewer_uid,
                              "items": items, "next_cursor": next_cursor,
                              "ack_cursor": ack_cursor, "ack_available": ack_cursor is not None},
                             release_id=release_id, lines=lines)
    except CommandFailure:
        raise
    except CursorError as exc:
        code = "unavailable" if exc.unavailable else "invalid_argument"
        raise CommandFailure(code, str(exc), retryable=exc.unavailable,
                             release_id=release_id) from exc
    except OperationContextUnavailableError as exc:
        raise CommandFailure("unavailable", "report identity registry is unavailable",
                             retryable=True, release_id=release_id) from exc
    except OperationContextError as exc:
        raise CommandFailure("conflict", "generated report viewer conflicts with active scope",
                             release_id=release_id) from exc
    except BotNotFoundError as exc:
        raise CommandFailure("conflict", "generated report viewer is not in the active fleet",
                             release_id=release_id) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid report root or fleet selector",
                             release_id=release_id) from exc
    except ActivationError as exc:
        message = str(exc)
        if "executing package differ" in message or "selected release differ" in message:
            raise CommandFailure("release_mismatch", "selected release differs from this CLI") from exc
        if "unavailable" in message:
            raise CommandFailure("unavailable", "active report scope is unavailable",
                                 retryable=True, release_id=release_id) from exc
        raise CommandFailure("conflict", "active report scope is incomplete",
                             release_id=release_id) from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected release is unavailable or mismatched") from exc
    except PlanError as exc:
        raise CommandFailure("conflict", "active report configuration is incomplete",
                             release_id=release_id) from exc
    except (PendingMigrationError, DowngradeError, OSError, sqlite3.Error) as exc:
        raise CommandFailure("unavailable", "Plane report storage is unavailable",
                             retryable=True, release_id=release_id) from exc
    except ValueError as exc:
        raise CommandFailure("invalid_argument", "invalid generated report selector",
                             release_id=release_id) from exc


def dispatch(args) -> CommandOutput:
    return _read(args)
