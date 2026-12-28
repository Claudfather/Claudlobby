"""Public Plane spool and retention operations; kernel modules own the writes."""

from __future__ import annotations

import base64
import binascii
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import os
import re
import shutil
import sqlite3
from time import monotonic, sleep

from .. import record_copy
from ..activation_state import ActivationError
from ..plane import retention
from ..command_result import CommandFailure, CommandOutput
from ..context import resolve_paths
from ..plane.db import connect, connect_ro, db_file
from ..plane.ids import ensure_host_uid
from ..plane.migrations import DowngradeError
from ..plane.schema_state import PendingMigrationError, preflight_schema, require_current_schema
from ..plane.queue_names import SAID, TAG
from ..plane.spool import drain, quarantine_dir, quarantine_entry, spool_dir, spool_entries
from ..plane.queue_paths import scan_spool, spool_path
from ..plane.wal import wal_size
from ..runtime_admission import (RuntimeIdentity, mutation_admission, runtime_release_id,
                                 runtime_provenance)


# A spool entry's name may carry the tag naming the message its transmissions
# name (`plane/queue_names.py`, #2430): `<lead event>[<tag>].json`.
_SPOOL_NAME = re.compile(r"ev_[0-9a-f]{32}(?:" + TAG + r")?" + SAID + r"\.json")
# What else the quarantine holds (#2165): a staged batch or orphan stage that
# replay refused keeps its stage name, `<time_ns>-<lead event>[<tag>][.batch.<pid>].json`.
# `inspect` reads these too; `quarantine` (a move) still takes spool names only.
_QUARANTINED_NAME = re.compile(r"(?:\d+-)?ev_[0-9a-f]{32}(?:" + TAG + r")?" + SAID + r"(?:\.batch\.\d+)?\.json")

QUARANTINE_LIST_LIMIT = 50
QUARANTINE_LIST_MAX = 500
_REASON_READ_BYTES = 4096
_REASON_SHOWN = 300           # as the trust panel cuts a reason


def _root(args):
    try:
        return resolve_paths(root=args.root, fleet=args.fleet, seed=args.seed).root
    except (OSError, ValueError, RuntimeError) as exc:
        raise CommandFailure("invalid_argument", "invalid Plane root or fleet selector") from exc


def _schema_failure(exc):
    if isinstance(exc, PendingMigrationError):
        return CommandFailure("migration_required", f"REFUSED: {exc}")
    return CommandFailure("downgrade", f"REFUSED: {exc}")


def _iso_ns(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1e9, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _quarantine_cursor(scope: dict, after: tuple[int, str]) -> str:
    raw = json.dumps({"v": 1, "scope": scope, "after": list(after)},
                     sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _quarantine_after(token: str | None, scope: dict) -> tuple[int, str] | None:
    if token is None:
        return None
    try:
        if not 1 <= len(token) <= 4096:
            raise ValueError
        value = json.loads(base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True))
        if (not isinstance(value, dict) or set(value) != {"v", "scope", "after"}
                or value["v"] != 1 or value["scope"] != scope):
            raise ValueError
        key = value["after"]
        if not isinstance(key, list) or len(key) != 2 or type(key[0]) is not int or not isinstance(key[1], str):
            raise ValueError
        return key[0], key[1]
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise CommandFailure("invalid_argument", "invalid quarantine cursor, or one from another root") from exc


def _reason(entry) -> tuple[str | None, str | None, bool]:
    """(the reason's first line, when it was written, readable). The sidecar
    `quarantine_entry` writes first, at the quarantine; absent is no reason."""
    sidecar = entry.with_name(entry.name + ".reason")
    try:
        fd = os.open(sidecar, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None, None, True
    except OSError:
        return None, None, False
    try:
        written = os.fstat(fd).st_mtime_ns
        raw = os.read(fd, _REASON_READ_BYTES)
    except OSError:
        return None, None, False
    finally:
        os.close(fd)
    lines = raw.decode("utf-8", "replace").strip().splitlines()
    return (lines[0].strip()[:_REASON_SHOWN] if lines else ""), _iso_ns(written), True


def _list_quarantined(root, args) -> CommandOutput:
    """Every quarantined entry, newest written first (#2165). Read-only: it lists
    and stats the quarantine through scan_spool and reads each reason sidecar,
    never the plane database or daemon. A quarantine that cannot be enumerated
    is unavailable, never an empty list; an entry gone between the listing and
    its stat is counted as vanished, not dropped silently."""
    limit = QUARANTINE_LIST_LIMIT if getattr(args, "limit", None) is None else args.limit
    if not 1 <= limit <= QUARANTINE_LIST_MAX:
        raise CommandFailure("invalid_argument", f"--limit must be 1-{QUARANTINE_LIST_MAX}")
    scan = scan_spool(root)
    if scan.quarantine_state == "unreadable":
        raise CommandFailure("unavailable", "Plane quarantine cannot be enumerated (a gap, not an empty list)")
    if not spool_path(root).exists() and not db_file(root).exists():
        raise CommandFailure("unavailable", "Plane storage is absent at this root")
    scope = {"root": str(root), "list": "quarantine"}
    after = _quarantine_after(getattr(args, "cursor", None), scope)
    rows, vanished = [], 0
    for path in scan.quarantined:
        try:
            st = path.lstat()
        except FileNotFoundError:
            vanished += 1
            continue
        except OSError as exc:
            raise CommandFailure("unavailable", "a quarantined entry cannot be read") from exc
        rows.append((st.st_mtime_ns, path.name, st.st_size, path))
    rows.sort(key=lambda row: (row[0], row[1]), reverse=True)
    if after is not None:
        rows = [row for row in rows if (row[0], row[1]) < after]
    page = rows[:limit]
    items, unreadable = [], 0
    for mtime_ns, name, size, path in page:
        reason, quarantined_at, readable = _reason(path)
        unreadable += not readable
        items.append({"name": name, "written_at": _iso_ns(mtime_ns), "quarantined_at": quarantined_at,
                      "size": size, "empty": size == 0, "reason": reason})
    next_cursor = _quarantine_cursor(scope, (page[-1][0], page[-1][1])) if len(rows) > limit else None
    coverage = {"state": "ok", "total": len(scan.quarantined), "returned": len(items),
                "vanished": vanished, "reasons_unreadable": unreadable}
    lines = tuple(f"{item['written_at']}  {'EMPTY' if item['empty'] else str(item['size']) + ' B':>9}"
                  f"  {item['name']}  {item['reason'] or '(no reason recorded)'}" for item in items)
    lines = lines or ("No quarantined entries.",)
    if next_cursor:
        lines += (f"next_cursor: {next_cursor}",)
    lines += (f"coverage: {len(items)} of {len(scan.quarantined)} listed, {vanished} vanished,"
              f" {unreadable} reason(s) unreadable",)
    return CommandOutput({"items": items, "next_cursor": next_cursor, "coverage": coverage}, lines=lines)


def spool(args) -> CommandOutput:
    root = _root(args)
    action = args.spool_action
    if action == "list" and getattr(args, "quarantined", False):
        return _list_quarantined(root, args)
    if getattr(args, "limit", None) is not None or getattr(args, "cursor", None) is not None:
        raise CommandFailure("invalid_argument", "--limit and --cursor page the quarantine: use list --quarantined")
    if action == "list":
        scan = scan_spool(root)
        if scan.spool_state == "unreadable" or scan.quarantine_state == "unreadable":
            raise CommandFailure("unavailable", "Plane spool cannot be enumerated")
        if not spool_path(root).exists() and not db_file(root).exists():
            raise CommandFailure("unavailable", "Plane storage is absent at this root")
        try:
            entries = spool_entries(root)
        except OSError as exc:
            raise CommandFailure("unavailable", "Plane spool cannot be read") from exc
        summary = [{"name": entry["_file"], "event_ids": entry.get("event_ids"),
                    "attempts": entry.get("attempts"), "spooled_at": entry.get("spooled_at")}
                   for entry in entries]
        return CommandOutput({"entries": summary}, lines=tuple(
            f"{entry['_file']}  events={entry.get('event_ids')}  attempts={entry.get('attempts')}"
            for entry in entries))
    if action in {"inspect", "quarantine"}:
        name = args.name or ""
        if not (_SPOOL_NAME.fullmatch(name)
                or action == "inspect" and _QUARANTINED_NAME.fullmatch(name)):
            raise CommandFailure("invalid_argument", "invalid spool entry name")
        if action == "inspect":
            scan = scan_spool(root)
            if scan.spool_state == "unreadable" or scan.quarantine_state == "unreadable":
                raise CommandFailure("unavailable", "Plane spool cannot be enumerated")
            if not spool_path(root).exists() and not db_file(root).exists():
                raise CommandFailure("unavailable", "Plane storage is absent at this root")
            source = spool_path(root) / name
            if not source.exists():
                source = spool_path(root) / "quarantine" / name
            if not source.exists():
                raise CommandFailure("not_found", f"no such spool entry: {name}")
            try:
                raw = source.read_bytes()
                # An empty entry is a stage that died before writing (#2164):
                # nothing to parse, which is the answer, not a read failure.
                entry = json.loads(raw) if raw else None
                reason_file = source.with_name(source.name + ".reason")
                reason = reason_file.read_text().strip() if reason_file.exists() else None
            except (OSError, json.JSONDecodeError) as exc:
                raise CommandFailure("unavailable", "spool entry is unreadable") from exc
            return CommandOutput({"name": name, "entry": entry, "empty": not raw, "quarantine_reason": reason},
                                 lines=tuple(filter(None, (f"quarantined: {reason}" if reason else "",
                                                     json.dumps(entry, indent=2, sort_keys=True, default=str)))))
        try:
            with mutation_admission(root, identity=RuntimeIdentity.current(),
                                    expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
                source = spool_dir(root) / name
                if not source.exists():
                    raise CommandFailure("not_found", f"no such spool entry: {name}")
                try:
                    quarantine_entry(root, source, "operator")
                except OSError as exc:
                    # The reason sidecar may already have been written. The
                    # move is unproved; inspect before any explicit retry.
                    raise CommandFailure("commit_unknown", "quarantine outcome unknown; inspect the entry before retrying",
                                         data={"name": name, "quarantined": "unknown", **runtime_provenance(release)},
                                         release_id=runtime_release_id(release)) from exc
                return CommandOutput({"name": name, "quarantined": True, **runtime_provenance(release)},
                                     release_id=runtime_release_id(release), lines=(f"quarantined {name}",))
        except ActivationError as exc:
            raise CommandFailure("release_mismatch", f"spool quarantine refused: {exc}") from exc
    if action != "retry":
        raise CommandFailure("invalid_argument", "unknown spool action")
    try:
        with mutation_admission(root, identity=RuntimeIdentity.current(),
                                expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
            preflight_schema(root)
            conn = connect(db_file(root))
            try:
                require_current_schema(conn)
                host = ensure_host_uid(root / "state")
                report = drain(root, conn, host)
            finally:
                conn.close()
    except ActivationError as exc:
        raise CommandFailure("release_mismatch", f"spool retry refused: {exc}") from exc
    except (PendingMigrationError, DowngradeError) as exc:
        raise _schema_failure(exc) from exc
    except (sqlite3.Error, OSError) as exc:
        # Drain commits per entry. A prior entry may already be recorded.
        raise CommandFailure("commit_unknown", "spool drain outcome unknown; inspect spool and Plane before retrying",
                             data={"drain": "unknown"}) from exc
    data = {"ingested": report.ingested, "duplicates": report.duplicates,
            "quarantined": report.quarantined, "remaining": report.remaining,
            "attempted": report.attempted, "refused": list(report.refused),
            "limited": report.limited, **runtime_provenance(release)}
    line = (f"ingested={report.ingested} duplicates={report.duplicates}"
            f" quarantined={report.quarantined} remaining={report.remaining}")
    if report.quarantined or report.refused:
        raise CommandFailure("conflict", "spool drain quarantined or refused entries; inspect them",
                             data=data)
    if report.remaining or report.limited:
        raise CommandFailure("spooled", "spool entries remain pending; inspect before retrying", data=data)
    return CommandOutput(data, release_id=runtime_release_id(release), lines=(line,))


def prune(args) -> CommandOutput:
    root = _root(args)
    days = args.days if args.days is not None else retention.DEFAULT_RETENTION_DAYS
    if days < 0 or days > 36500:
        raise CommandFailure("invalid_argument", "retention days must be between 0 and 36500")
    if args.dry_run:
        return _prune_under_scope(root, args, days, None)
    try:
        with mutation_admission(root, identity=RuntimeIdentity.current(),
                                expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
            result = _prune_under_scope(root, args, days, runtime_release_id(release))
            result.data.update(runtime_provenance(release))
            return result
    except ActivationError as exc:
        raise CommandFailure("release_mismatch", f"prune refused: {exc}") from exc


#: An update waits until this command has ended, and raises an alert after five minutes.
_NIGHT_S = 240
#: A writer that waits for the lock looks again after at most 100 ms: it gets in during a longer pause.
_PAUSE_S = 0.2
#: Over this much write-ahead file, the next step waits until the daemon has emptied it.
_WAL_LIMIT = 64 * 1024 * 1024
#: A deletion writes, too: no step begins with less than this much free disk.
_FREE_LEAST = 10 ** 9
#: How long a step waits for its turn, in ms: a slow writer is no reason to end the night as failed.
_TURN_MS = 30_000


def _prune_old_rows(root, conn, days: int, dry_run: bool, data: dict) -> str:
    """Delete old system events, in small steps with pauses, for one night's time at most. Returns the line about it.

    Until the backlog is gone, nothing goes without the saved copy of the record: a night that finds none saves one and
    deletes nothing. After that, the copy no longer matters. The backlog is what is older than the shipped window, or
    than a wider one that the copy was saved for.

    `data` counts every step at once, so that an error in the middle hides nothing."""
    newest = retention.newest_row(conn)
    now = datetime.now(timezone.utc)
    kinds = f"older than {days}d, of {sorted(retention.PRUNABLE_SYSTEM_EVENTS)}"
    copy, through, backlog = None, None, retention.DEFAULT_RETENTION_DAYS
    if not retention.first_pass_complete(conn):
        if newest > now.isoformat():
            return "system events: none deleted: the clock is behind the record's last row, so no row's age is certain"
        copy = record_copy.current(root, conn)
        if copy:
            through, backlog = copy["last_row"], max(backlog, copy["days"])
        elif old := retention.old_system_rows(conn, now=now, days=days, most=-1 if dry_run else 1):
            if dry_run:
                return ("system events: would delete none, but save a copy of the record first:"
                        f" {old} row(s) are {kinds}")
            copy = record_copy.save(root, now=now, days=days)
            path = db_file(root).with_name(copy["name"])
            data["record_copy"] = {**record_copy.about(path), "old_rows": copy["old_rows"]}
            return (f"system events: deleted none, but saved a copy of the record first: {record_copy.in_words(path)}."
                    f" It holds {copy['old_rows']} row(s) {kinds}, which go from the next night on")
        elif days > backlog and retention.old_system_rows(conn, now=now, days=backlog, most=1):
            return f"system events: none is {kinds}"
        else:
            through = 0    # no backlog: noted now, and there will never be a copy
    if dry_run:
        data["system_events"] = retention.old_system_rows(conn, now=now, days=days, through=through)
        return f"system events: would delete {data['system_events']} row(s) {kinds} — every other event type is kept"
    folder = db_file(root).parent
    if (shutil.disk_usage(folder).free < _FREE_LEAST
            and retention.old_system_rows(conn, now=now, days=days, through=through, most=1)):
        raise record_copy.OldRowsStay(f"less than {_FREE_LEAST // 10 ** 9} GB is free on the disk of the record")
    conn.execute(f"PRAGMA busy_timeout = {_TURN_MS}")
    until = monotonic() + _NIGHT_S
    for gone in retention.prune_system_events(conn, now=now, days=days, through=through, backlog=backlog):
        data["system_events"] += gone
        sleep(_PAUSE_S)
        while (full := wal_size(root) > _WAL_LIMIT) and monotonic() < until:
            sleep(1)
        if full:
            data["stopped"] = f"the write-ahead file stayed over {_WAL_LIMIT >> 20} MB; the next night goes on"
        elif monotonic() >= until:
            data["stopped"] = "the time for one night is over; the next night goes on"
        elif copy and not record_copy.is_there(root, copy):
            data["stopped"] = "the copy of the record is no longer there; the next night saves a new one"
        elif shutil.disk_usage(folder).free < _FREE_LEAST:
            data["stopped"] = f"less than {_FREE_LEAST // 10 ** 9} GB is free on the disk of the record"
        if data["stopped"]:
            break
    return (f"system events: deleted {data['system_events']} row(s) {kinds} — every other event type is kept"
            + (f". It stopped early: {data['stopped']}" if data["stopped"] else ""))


def _prune_under_scope(root, args, days: int, release_id: str | None) -> CommandOutput:
    path = db_file(root)
    if not path.exists():
        return CommandOutput({"dry_run": args.dry_run, "days": days, "db": "absent",
                              "metric_samples": 0, "system_events": None},
                             release_id=release_id,
                             lines=(f"prune: no plane db at {path} — nothing to age out",))
    data = {"dry_run": args.dry_run, "days": days, "cutoff": None, "metric_samples": None, "system_events": 0,
            "first_pass_complete": None, "record_copy": None, "stopped": None}
    lines = []
    try:
        preflight_schema(root)
        conn = connect_ro(path) if args.dry_run else connect(path)
        try:
            require_current_schema(conn)
            if not args.dry_run:
                # The samples and their watermark form one verdict.
                conn.execute("BEGIN IMMEDIATE")
            try:
                res = retention.prune_metric_samples(conn, days=days, dry_run=args.dry_run)
                if not args.dry_run:
                    conn.commit()
            except Exception:
                if not args.dry_run:
                    conn.rollback()
                raise
            data |= {"cutoff": res.cutoff, "metric_samples": res.candidates if args.dry_run else res.deleted}
            lines.append(f"metric_samples: {'would delete' if args.dry_run else 'deleted'} {data['metric_samples']}"
                         f" rows older than {days}d (cutoff {res.cutoff})")
            with nullcontext() if args.dry_run else record_copy.alone(root):
                lines.append(_prune_old_rows(root, conn, days, args.dry_run, data))
            data["first_pass_complete"] = retention.first_pass_complete(conn)
        finally:
            conn.close()
    except record_copy.OldRowsStay as exc:
        raise CommandFailure("unavailable", f"system events: none deleted, because {exc}", data=data,
                             release_id=release_id, partial_lines=tuple(lines)) from exc
    except (PendingMigrationError, DowngradeError) as exc:
        raise _schema_failure(exc) from exc
    except (sqlite3.Error, OSError) as exc:
        if args.dry_run:
            raise CommandFailure("unavailable", "Plane retention scan unavailable") from exc
        raise CommandFailure("commit_unknown", f"prune stopped in the middle, after {data['system_events']} system"
                             " event(s); inspect Plane before retrying", data=data, partial_lines=tuple(lines)) from exc
    return CommandOutput(data, release_id=release_id, lines=tuple(lines))
