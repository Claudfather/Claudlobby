"""Public check-in reads, one committed decision, and offline selection checks."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
import json
import os
from pathlib import Path
import shlex
import sqlite3
import stat

from ..command_result import CommandFailure, CommandOutput
from ..plain_words import visible
from ..reference_hints import (PREFIX_HINT_LIMIT, PREFIX_MIN_HEX, PREFIX_SCAN_LIMIT, PrefixCandidate,
                               PrefixHint, id_shape, note_prefix)
from ..request_ids import canonical_request_id


def _text_file(name: str, *, cap: int) -> str:
    path = Path(name).expanduser()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("not a regular file")
            raw = stream.read(cap + 1)
        if len(raw) > cap or b"\x00" in raw:
            raise ValueError("file exceeds its bound or is not text")
        return raw.decode("utf-8")
    except (OSError, UnicodeError, ValueError) as exc:
        raise CommandFailure("invalid_argument", "check-in input must be a readable bounded UTF-8 file") from exc


def _json_file(name: str, *, cap: int = 1_048_576) -> dict:
    def _constant(value):
        raise ValueError(f"invalid JSON constant: {value}")

    try:
        value = json.loads(_text_file(name, cap=cap), parse_constant=_constant)
    except (ValueError, RecursionError) as exc:
        raise CommandFailure("invalid_argument", "check-in input must contain valid JSON") from exc
    if not isinstance(value, dict):
        raise CommandFailure("invalid_argument", "check-in input must be a JSON object")
    return value


def _offline(args) -> CommandOutput:
    from ..checkin_selection import DEFECT, INVALID, parse_focus_refs, verify_record

    if args.public_command == "checkin.selection.focus-refs":
        refs = parse_focus_refs(_text_file(args.file, cap=1_048_576))
        return CommandOutput({"refs": refs}, lines=tuple("#" + ref for ref in refs))
    record = _json_file(args.file)
    states = _json_file(args.issue_states) if args.issue_states else None
    try:
        verdict, findings = verify_record(record, states)
    except (TypeError, AttributeError, ValueError) as exc:
        raise CommandFailure("invalid_argument", "selection evidence has invalid structure") from exc
    data = {"verdict": verdict, "findings": findings,
            "unknown_count": sum(item.startswith("UNKNOWN") for item in findings)}
    if verdict in (DEFECT, INVALID):
        # Text mode prints only message and hint, so the findings ride in the message.
        raise CommandFailure("selection_defect" if verdict == DEFECT else "invalid_argument",
                             f"selection evidence is {'defective' if verdict == DEFECT else 'invalid'} "
                             f"({len(findings)} findings): " + "; ".join(findings), data=data)
    return CommandOutput(data, lines=(f"{verdict} (unknown={data['unknown_count']})", *findings))


def _runtime_hint():
    return "inspect the current configuration and claudlobby host update status"


def _scope(args):
    from ..activation_identity import read_current_identity_bindings
    from ..active_config import runtime_read_stamp
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..operation_context import OperationContextError, resolve_operation_scope
    from ..paths import InvalidPathSelector
    from ..releases import ReleaseError

    if args.seed:
        raise CommandFailure("conflict", "seed configuration has no active check-in selection")
    try:
        destination, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
    except (InvalidPathSelector, BotNotFoundError, OperationContextError, PlanError, ReleaseError):
        raise
    except ValueError as exc:
        # A present-but-empty generated selector (or frozen config); values stay private.
        raise CommandFailure("invalid_argument", "invalid generated check-in selector or configuration",
                             hint="generated FLEET_NAME, CLAUDLOBBY_FLEET and BOT_ID must be single "
                                  "non-empty names; pass explicit --root and --fleet") from exc
    if destination.paths.seed:
        raise CommandFailure("conflict", "seed configuration has no active check-in selection")
    root = shlex.quote(str(destination.paths.root))
    restage = f"inspect claudlobby --root {root} host update status and its current configuration"
    selected = runtime_read_stamp(destination.paths.root, package=destination.paths.package)
    if selected is None:
        raise CommandFailure("conflict", "active check-in selection is unavailable",
                             hint=restage)
    bindings = read_current_identity_bindings(destination.paths.root, destination.fleet.name,
                                               package=destination.paths.package)
    selected.check(destination.paths.root, package=destination.paths.package,
                   message='active check-in selection changed during read')
    if (bindings["manager"] != destination.fleet.manager
            or set(bindings["bots"]) != set(destination.fleet.bots)):
        raise CommandFailure("conflict", "active check-in scope differs from frozen bindings",
                             hint="current fleet bots or manager differ; " + restage)
    return destination, origin, selected, bindings


def _said(value) -> str:
    """A value of a record on one line, empty where there is none. These lines are made for `--json` too, so a
    value of an unexpected kind has to be written, not to end the read."""
    return "" if value is None else visible(str(value))


def _task_of(link: dict) -> str:
    return _said(link["task_id"] or link["historical_task_reference"] or "unknown")


def _who(row: dict, no_id: str) -> str:
    """What a decision's line starts with: its ID, who made it and what was decided."""
    return f"{_said(row['checkin_id'] or no_id)}\t{_said(row['actor'])}\t{_said(row['action'] or 'unknown')}"


def _list_line(row: dict, clock) -> str:
    """One decision: its ID, who and what, then when, the project and the tasks that were given out."""
    tasks = ",".join(dict.fromkeys(map(_task_of, row["dispatches"])))
    return (f"{_who(row, '-')}\t{clock(row['occurred_at'])}"
            f"\t{_said(row['project_key']) or '—'}\t{tasks or '—'}")


def _show_lines(row: dict, checkin_id: str, clock) -> tuple[str, ...]:
    """One decision and why it was made. The words of a question to a person are no part of its record."""
    # How the task stands. A link's outcome says how the assignment made with this check-in ended.
    tasks = ",".join(f"{_task_of(link)} ({link['task_state'] or link['outcome']})" for link in row["dispatches"])
    lines = (_who(row, checkin_id),
             f"when: {clock(row['occurred_at'])}\tproject: {_said(row['project_key']) or '—'}\ttask: {tasks or '—'}")
    if row["record"] is None:
        return (*lines, "No reason is recorded: this decision's record can't be read.")
    surfaced = row["record"].get("raise")
    held = surfaced.get("held") if isinstance(surfaced, dict) else None
    return (*lines, f"reason: {_said(row['rationale'])}",
            f"{'why ask' if row['raise']['decided'] else 'why not ask'}: {_said(row['raise']['reason'])}",
            *(f"held back: {_said(item)}" for item in (held if isinstance(held, list) else ())))


def _filters(args) -> str:
    """The filters in force, written as they are typed."""
    named = [f"--bot {args.bot}"] if args.bot is not None else []
    named.append("--last" if args.last else f"--since {visible(args.since)}")
    if args.raised:
        named.append("--raised")
    return " ".join(named)


def _read(args) -> CommandOutput:
    from ..commands.checkins import _since, collect_checkins, summarize
    from ..plane.db import connect_ro, db_file
    from ..plane.schema_state import require_current_schema
    from ..paths import load_lib_module
    from ..workstreams import blocked_waits
    from datetime import datetime, timezone
    from .task_read import _recorded_clock

    destination, _origin, selected, bindings = _scope(args)
    prefix = None
    if args.public_command == "checkin.list":
        if args.bot is not None and args.bot not in destination.fleet.bots:
            raise CommandFailure("not_found", "bot is not in the active fleet")
        if args.limit is not None and args.limit <= 0:
            raise CommandFailure("invalid_argument", "--limit must be positive")
        if args.summary and (args.last or args.limit is not None):
            raise CommandFailure("invalid_argument", "--summary requires an untruncated time window")
        try:
            since = None if args.last else _since(args.since)
        except ValueError as exc:
            raise CommandFailure("invalid_argument", str(exc)) from exc
    else:
        shape = id_shape(args.checkin_id, "ck_")
        if shape == "short":
            raise CommandFailure("invalid_argument",
                                 f"a check-in ID prefix needs at least {PREFIX_MIN_HEX} hex digits after ck_")
        if shape is None:
            raise CommandFailure("invalid_argument", "check-in ID must have canonical ck_<32hex> form "
                                 f"or be a prefix of one (ck_ and at least {PREFIX_MIN_HEX} of its hex digits)")
        prefix = args.checkin_id if shape == "prefix" else None
    with closing(connect_ro(db_file(destination.paths.root))) as conn:
        conn.execute("BEGIN")
        require_current_schema(conn)
        fleet = conn.execute("SELECT uid FROM identity_registry WHERE kind='fleet' AND alias=?",
                             (destination.fleet.name,)).fetchone()
        if fleet is None or fleet[0] != bindings["fleet_uid"]:
            raise CommandFailure("conflict", "Plane fleet differs from active check-in scope")
        if args.public_command == "checkin.list":
            rows = collect_checkins(conn, destination.fleet.name, since=since, bot=args.bot,
                                    last=args.last, raised=args.raised, limit=args.limit)
        else:
            # A prefix (#2380) runs the full ID's query with a range on the
            # check-in's ref in place of equality (the same plan), returning at
            # most PREFIX_SCAN_LIMIT + 1 rows.
            rows = collect_checkins(conn, destination.fleet.name, since=None, bot=None,
                                    last=False, checkin_id=None if prefix else args.checkin_id,
                                    checkin_prefix=prefix,
                                    limit=PREFIX_SCAN_LIMIT + 1 if prefix else 1)
        readers = load_lib_module(destination.paths.lib, "plane-readers.py")
        if readers is None or not hasattr(readers, "workstream_registry"):
            raise CommandFailure("unavailable", "Plane workstream reader is unavailable")
        waits = blocked_waits(readers.workstream_registry(
            conn, destination.fleet.name,
            lease_days=destination.fleet.workstreams.lease_days)["workstreams"],
            int(datetime.now(timezone.utc).timestamp()))
    selected.check(destination.paths.root, package=destination.paths.package,
                   message='active check-in selection changed during read')
    if args.public_command == "checkin.show":
        ids = sorted({(row["checkin_ref"] or "").split("checkin:", 1)[-1] for row in rows})
        if prefix and len(rows) > PREFIX_SCAN_LIMIT:
            raise CommandFailure("ambiguous_reference", f"more than {PREFIX_SCAN_LIMIT} check-in decisions "
                                 f"start with {prefix}; give more of the ID")
        if prefix and len(ids) > 1:
            raise CommandFailure(
                "ambiguous_reference",
                f"{len(ids)} check-in decisions start with {prefix}; select a canonical check-in ID",
                hint=PrefixHint(prefix, tuple(PrefixCandidate(checkin_id, ("checkin", "show", checkin_id))
                                              for checkin_id in ids[:PREFIX_HINT_LIMIT]), len(ids), None))
        if not rows and prefix:
            raise CommandFailure("not_found", f"no check-in decision in the selected fleet starts with {prefix}",
                                 hint=PrefixHint(prefix, (), 0, None))
        if not rows:
            raise CommandFailure("not_found", "check-in decision is not in the selected fleet")
        row = rows[0]
        data = {"fleet": destination.fleet.name, "decision": row, "current_workstream_waits": waits}
        lines = note_prefix(data, _show_lines(row, ids[0], _recorded_clock()), args.checkin_id, ids[0])
        return CommandOutput({**data, **selected.provenance}, release_id=selected.release_id, lines=lines)
    data = {"fleet": destination.fleet.name, "bot": args.bot,
            "since": None if args.last else since.isoformat(), "limit": args.limit,
            "items": rows, "current_workstream_waits": waits,
            "wait_observation": "declared workstream waits only; ordinary questions are not covered"}
    if args.summary:
        data["summary"] = summarize(rows)
    clock = _recorded_clock()
    lines = tuple(_list_line(row, clock) for row in rows)
    if not rows:
        lines = (f"No check-in in fleet {destination.fleet.name} matches {_filters(args)}.",)
    if args.summary:
        totals = data["summary"]["totals"]
        lines = (f"{totals['checkins']} check-ins; {totals['raised']} raised; "
                 f"{totals['no_record']} unreadable records",)
    if waits:
        lines += tuple(f"workstream wait {item['id']}\ton={visible(item['waiting_on']) or 'unknown'}"
                       f"\tsince {clock(item['blocked_at']) if item['blocked_at'] else '—'}"
                       f"\tnote={visible(item['note'])}" for item in waits)
    return CommandOutput({**data, **selected.provenance}, release_id=selected.release_id, lines=lines)


def _record(args) -> CommandOutput:
    from ..active_config import runtime_read_stamp
    from ..checkin_operations import record_checkin, validate_content
    from ..operation_context import resolve_task_mutation_context
    from ..plane.ids import derive_uid
    from ..runtime_admission import RuntimeIdentity, mutation_admission

    request_id = canonical_request_id(args.request_id)
    decision = _json_file(args.file, cap=16_384)
    selection_file = _json_file(args.selection_file, cap=16_384) if args.selection_file else None
    destination, origin, selected, bindings = _scope(args)
    if origin is not None and (origin.fleet.name != destination.fleet.name
                               or origin.bot_id != destination.fleet.manager):
        raise CommandFailure("conflict", "generated check-in caller must be the selected fleet manager")
    checkin_id = derive_uid("ck", f"checkin:v1:{bindings['host_uid']}:{bindings['fleet_uid']}:{request_id}")
    validate_content(decision, selection_file, checkin_id=checkin_id)
    if args.dry_run:
        return CommandOutput({"validated": True, "checkin_id": None, "recording": "not_attempted", **selected.provenance},
                             release_id=selected.release_id,
                             lines=("Check-in input valid; nothing recorded.",))
    from .message_write import _bound_release
    from ..runtime_admission import runtime_route_matches, runtime_release_id
    bound_release = _bound_release(destination.paths.package, generated=origin is not None)
    with mutation_admission(destination.paths.root, identity=RuntimeIdentity.current(),
                            expected_release=bound_release) as release:
        if (not runtime_route_matches(release, selected, package=destination.paths.package)
                or runtime_read_stamp(destination.paths.root, package=destination.paths.package) != selected):
            raise CommandFailure("release_mismatch", "selected check-in release changed",
                                 retryable=origin is None, data=selected.provenance,
                                 hint="retry the same --request-id" if origin is None else
                                 ("inspect the current configuration and claudlobby host update status"
                                  if selected.kind == "git" else
                                  "a generated caller stays on its bound release; inspect claudlobby host releases"))
        ctx = resolve_task_mutation_context(root=destination.paths.root,
                                            fleet=destination.fleet.name,
                                            package=destination.paths.package)
        if ctx.host_uid != bindings["host_uid"] or ctx.fleet_uid != bindings["fleet_uid"]:
            raise CommandFailure("conflict", "check-in mutation identity differs from active selection")
        result = record_checkin(ctx, selected, decision, selection_file, request_id=request_id)
    data = {"fleet": destination.fleet.name, **asdict(result), **selected.provenance}
    return CommandOutput(data, release_id=runtime_release_id(release),
                         lines=(f"{result.checkin_id}\t{result.actor}\t"
                                f"recording={result.recording}\treplayed={result.replayed}",))


def dispatch(args) -> CommandOutput:
    from ..active_config import ActivationError
    from ..checkin_contract import ContractError
    from ..checkin_operations import CheckinError
    from ..checkin_selection import RecordError
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..operation_context import OperationContextError, OperationContextUnavailableError
    from ..paths import InvalidPathSelector
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError
    from ..releases import ReleaseError
    from ..request_receipts import ReceiptError
    from ..task_state import TaskStateError

    if args.public_command.startswith("checkin.selection."):
        return _offline(args)
    try:
        return _record(args) if args.public_command == "checkin.record" else _read(args)
    except CommandFailure:
        raise
    except ContractError as exc:
        # Every defect, so one correction can fix them all.
        raise CommandFailure("invalid_argument",
                             f"invalid check-in decision ({len(exc.reasons)} defects): "
                             + "; ".join(exc.reasons), data={"reasons": list(exc.reasons)}) from exc
    except RecordError as exc:
        raise CommandFailure("invalid_argument", f"invalid selection evidence: {exc}") from exc
    except CheckinError as exc:
        data = asdict(exc.result) if exc.result is not None else {}
        raise CommandFailure(exc.code, str(exc), hint=exc.hint, retryable=exc.retryable,
                             data={**(exc.data or {}), **data}) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid check-in root or fleet selector",
                             hint=str(exc)) from exc
    except OperationContextUnavailableError as exc:
        raise CommandFailure("unavailable", "check-in identity registry is unavailable",
                             retryable=True) from exc
    except (ActivationError, PlanError, OperationContextError, BotNotFoundError) as exc:
        # Authored scope causes name selectors and identities, not config values.
        raise CommandFailure("conflict", "active check-in scope is incomplete",
                             hint=_runtime_hint()) from exc
    except TaskStateError as exc:
        raise CommandFailure("conflict", "check-in history cannot be interpreted safely",
                             hint="inspect claudlobby host doctor") from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected release is unavailable or mismatched",
                             hint=_runtime_hint()) from exc
    except (PendingMigrationError, DowngradeError) as exc:
        raise CommandFailure("unavailable", "Plane schema is not current for this CLI") from exc
    except ReceiptError as exc:
        raise CommandFailure("conflict", "check-in request state is invalid") from exc
    except (OSError, sqlite3.Error) as exc:
        raise CommandFailure("unavailable", "check-in Plane storage is unavailable",
                             retryable=True) from exc
