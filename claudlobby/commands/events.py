"""Fleet event reads from the Plane, including the canonical public event door.

Every fleet event lands on the plane as a system event anchored on the bot's
actor (or the fleet, or the host) with a ``fleet-events:`` provenance and a
detail carrying ``{source, legacy_ts, data}`` (F18 R1: the plane is the only
recorder). The stdlib readers the bash doors ship (``claudlobby/_runtime_scripts/plane-readers.py``)
render each one back as the row the retired ledgers used to hold. Private
legacy rows keep that shape through one renderer shared with
``plane-lookup.py --events`` and fleet-pulse. ``--critical`` is
the severity the registry stamped at ingest (``SYSTEM_EVENT_SEVERITY``), one
definition.

There is no file to read (F18 closure, R2b): R1 removed every writer, and a
reader that could still open one would read nothing at best and the archive
at worst. There is no flag and no declaration either — the plane is the only
source. An unreachable plane returns a schema-1 unavailable result: "No events
found." from an instrument that could not be reached is a claim about the
estate drawn from nothing, the #1216 class. A reachable plane holding no
event for the fleet prints that line honestly.
"""

from __future__ import annotations

import base64
import binascii
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys

from ..command_result import CommandFailure, CommandOutput
from ..plane.registries import SYSTEM_EVENT_NAMED_BOTS

#: The fields whose words say most about an event: a row shows them first, in this order.
_SAID_FIRST = ("reason", "cause", "error", "message", "detail", "state", "outcome")
#: How long the last column of a plain row and one text in it may be, and how much of a text must still fit for
#: it to be cut into what is left of the column.
_COLUMN, _TEXT, _LEAST = 120, 60, 12


def plane_events_conn(paths):
    """(conn, note): an OPEN read-only plane connection, or ``(None, why)``
    when the plane cannot answer — ``brief.plane_session``'s rule (no fleet
    named, no db, an unopenable or schema-less db, a fleet the plane holds no
    bot of; no flag, no declaration — F18 closure, R2b). The caller closes."""
    from ..brief import plane_session
    plane, note = plane_session(paths)
    if plane is None:
        return None, note
    return plane.conn, None


def collect_plane_events(conn, paths, *, fleet=None, pr=None, bot=None, event_type=None,
                         source=None, critical_only=False, since=None) -> list[dict]:
    """The fleet's events from the plane as legacy rows — the same filters and
    row shape the retired files had, through the stdlib readers the bash
    doors ship (one row rendering; critical = the severity the registry
    stamped at ingest, one definition). A plane that cannot answer (no
    identity for the fleet, a db error) raises RuntimeError — the caller's
    refusal."""
    from ..brief import resolve_fleet_name
    from ..paths import load_lib_module
    pr = pr or load_lib_module(paths.lib, "plane-readers.py")
    if pr is None:
        raise RuntimeError(f"claudlobby/_runtime_scripts/plane-readers.py is not readable under {paths.lib}")
    try:
        rows = pr.fleet_events(conn, fleet or resolve_fleet_name(paths), since=since, bot=bot,
                               event_type=event_type)
    except (pr.PlaneUnreachable, sqlite3.Error, ValueError) as exc:
        raise RuntimeError(str(exc)) from exc
    return [pr.public(r) for r in rows
            if (not source or r.get("source") == source)
            and (not critical_only or r.get("_severity") == "critical")]


def format_event_table(events: list[dict]) -> str:
    """Format events as a human-readable table."""
    if not events:
        return "No events found."

    lines = []
    header = f"{'TIME':<22} {'BOT':<10} {'TYPE':<20} {'SOURCE':<10} {'DETAIL'}"
    lines.append(header)
    lines.append("-" * len(header))

    for ev in events:
        ts = ev.get("ts", "?")
        if len(ts) > 20:
            ts = ts[:19] + "Z"
        bot_name = ev.get("bot", "?")
        ev_type = ev.get("type", "?")
        ev_source = ev.get("source", "?")
        data = ev.get("data", {})

        detail_parts = []
        for k, v in data.items():
            # actor/reason carry a teardown's who and why. Without them the row
            # falls back to raw JSON and is truncated mid-field, so the one
            # question a teardown record exists to answer goes unanswered.
            if k in (
                "session",
                "unit",
                "tool",
                "script",
                "state",
                "detail",
                "event",
                "actor",
                "reason",
            ):
                detail_parts.append(f"{k}={v}")
        detail = ", ".join(detail_parts) or json.dumps(data, separators=(",", ":"))
        if len(detail) > 60:
            detail = detail[:57] + "..."

        lines.append(f"{ts:<22} {bot_name:<10} {ev_type:<20} {ev_source:<10} {detail}")

    return "\n".join(lines)


def _events_coverage_line(conn, paths, since) -> str:
    """#1658. `events` takes `--since` and rendered the answer as if the window
    were covered; on a plane younger than the window that is an artifact of the
    record's age. See `plane-readers.coverage_line` for why this states rather
    than refuses -- refusal here is already reserved for an UNREACHABLE plane
    (rc 3 above), and under-covered is not unreachable. Events of two types are
    not kept for good: a window that reaches further back says so."""
    from .checkins import _since
    from .status_read import coverage_unknown
    try:
        from ..paths import load_lib_module
        from ..plane.retention import PRUNABLE_SYSTEM_EVENTS, first_pass_complete, pruned_before
        pr = load_lib_module(paths.lib, "plane-readers.py")
        window_s = _window_seconds(since)
        first, last, rows = pr.coverage(conn, count=window_s is None)
        line = pr.coverage_line(first, last, rows, window_s)
        cutoff = pruned_before(conn)
        if cutoff and (not since or _since(since).astimezone(timezone.utc).isoformat() < cutoff):
            line += (f"; {' and '.join(sorted(PRUNABLE_SYSTEM_EVENTS))} events from before"
                     f" {cutoff[:16].replace('T', ' ')}Z are "
                     + ("no longer kept" if first_pass_complete(conn) else "being deleted"))
        return line
    except Exception as exc:
        return coverage_unknown(exc)


def _window_seconds(since) -> float | None:
    """`--since` as seconds, or None when the caller named no window (then the
    answer spans whatever exists and there is nothing to fall short of)."""
    if not since:
        return None
    raw = str(since).strip()
    mult = {"h": 3600.0, "d": 86400.0, "m": 60.0}.get(raw[-1:])
    if mult is not None:
        try:
            return float(raw[:-1]) * mult
        except ValueError:
            return None
    try:
        t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return max((datetime.now(timezone.utc) - t).total_seconds(), 0.0)
    except ValueError:
        return None


def _cursor(scope: dict, after: tuple[str, int], since_instant: str | None) -> str:
    raw = json.dumps({"v": 1, "scope": scope, "after": after, "since_instant": since_instant},
                     sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _after(token: str | None, scope: dict) -> tuple[tuple[str, int], str | None] | None:
    if token is None:
        return None
    try:
        if not 1 <= len(token) <= 4096:
            raise ValueError
        raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        value = json.loads(raw)
        if (not isinstance(value, dict) or set(value) != {"v", "scope", "after", "since_instant"}
                or type(value["v"]) is not int or value["v"] != 1
                or value["scope"] != scope):
            raise ValueError
        key = value["after"]
        if (not isinstance(key, list) or len(key) != 2 or not isinstance(key[0], str)
                or type(key[1]) is not int or key[1] < 1
                or value["since_instant"] is not None
                and not isinstance(value["since_instant"], str)):
            raise ValueError
        return (key[0], key[1]), value["since_instant"]
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise CommandFailure("invalid_argument", "invalid event cursor or changed fleet or filters") from exc


def _item(row: dict, fleet: str) -> dict:
    return {"event_id": row["_event_id"], "fleet": fleet, "occurred_at": row["ts"],
            "bot": row["bot"], "type": row["type"], "source": row["source"],
            "severity": row["_severity"], "data": row["data"],
            "detail_truncated": row["_truncated"], "match": row["_match"]}


def _plain(text: str) -> str:
    """``text`` as a plain row shows it: one line with nothing hidden in it, the home folder as ``~``, and what
    is shaped like a key as [redacted]."""
    from ..git_update import _redacted
    from ..shown_text import without_hidden

    text = " ".join(without_hidden(" ".join(text.split())).split())
    home = str(Path.home())
    if home != "/":
        text = re.sub(re.escape(home) + r"(?![\w-])", "~", text)
    return _redacted(text)


def _quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False) if re.search(r'[ ="]', text) else text


def _listed(entries: list[str], limit: int, unheld: int = 0) -> str:
    """The first of ``entries`` that fit in ``limit`` and how many more there are, the ``unheld`` ones too, which
    the event counted but does not hold. One text is a list of one."""
    from ..finished_tasks import shortened

    total = len(entries) + unheld
    whole = ", ".join([*entries, f"{unheld} more"] if unheld else entries)
    if len(whole) <= limit:
        return whole
    shown = []
    for entry in entries:
        if total == len(shown) + 1 or len(", ".join([*shown, entry, f"{total - len(shown) - 1} more"])) > limit:
            break
        shown.append(entry)
    if shown:
        return ", ".join([*shown, f"{total - len(shown)} more"])
    more = f", {total - 1} more" if total > 1 else ""
    return shortened(entries[0], max(1, limit - len(more))) + more


def _fields(data: dict) -> list[tuple]:
    """``(place, name, words, is_text)`` for each field a row can show: ``words(limit)`` is the value as written
    there. A text is cleaned and masked alone, never together with its name, so that a name like ``pre_tokens``
    hides no number."""
    from ..finished_tasks import shortened
    from ..git_update import _SECRET_SET

    # A place orders the row. 0 to 6 are the fields said first, then: 7 numbers named as seconds, which say how
    # long, 8 other texts and true/false, 9 lists of texts, 10 other numbers, 11 what is shown only as a size.
    fields = []
    for key, value in data.items():
        if key == "request_id" or value is None or value == "":
            continue
        listed = isinstance(value, list) and bool(value) and all(isinstance(entry, str) for entry in value)
        text = listed or isinstance(value, str)
        if text:
            entries = [said for said in map(_plain, value if listed else [value]) if said]
            if not entries:
                continue
            # A short password has no shape to know it by: a text in a field named like a secret is never shown.
            if _SECRET_SET.search(re.sub(r"\W+", "_", str(key)) + "=x"):
                entries = ["[redacted]"]

            total = data.get(f"{key}_total") if listed else None  # an emitter that caps its list states this
            unheld = max(0, total - len(value)) if type(total) is int else 0

            def words(limit, entries=entries, unheld=unheld):
                return _quoted(_listed(entries, limit, unheld))
            place = 9 if listed else 8
        else:
            if isinstance(value, (dict, list)):
                of = "key" if isinstance(value, dict) else "item"
                size = f"{len(value)} {of}{'' if len(value) == 1 else 's'}"
                said, place = f"{{{size}}}" if of == "key" else f"[{size}]", 11
            else:
                said = json.dumps(value)
                place = 8 if isinstance(value, bool) else 7 if str(key).endswith(("_s", "_seconds")) else 10

            def words(limit, said=said):
                return said
        if key in _SAID_FIRST and place in (8, 10):
            place = _SAID_FIRST.index(key)
        fields.append((place, shortened(_plain(str(key)), _TEXT), words, text))
    return sorted(fields, key=lambda field: field[0])


def _account(data: dict) -> str:
    """The last column of a plain row: what the event's data says, as ``name=value``. A text is cut before it is
    quoted, so no quote is left open, and a last "…" says that fields were left out."""
    if data.keys() == {"reason", "bots"}:  # an alert: its sentence names them, and gets the column
        data = {"reason": data["reason"]}
    fields = _fields(data)
    column = ""
    for at, (_, name, words, text) in enumerate(fields):
        lead = f"{column} {_quoted(name)}=" if column else f"{_quoted(name)}="
        room = _COLUMN - len(lead) - (2 if at + 1 < len(fields) else 0)
        limit = _COLUMN if len(fields) == 1 else _TEXT
        said = words(limit)
        if len(said) > room:
            if not text or column and room < _LEAST:
                return f"{column} …"
            limit = min(limit, room)
            while len(said := words(limit)) > room and limit > 1:  # quotes and escapes take room too
                limit = max(1, limit - (len(said) - room))
        column = lead + said
    return column


def _mark(item: dict, bot: str | None) -> str:
    """What stands before the data of a row that ``--bot`` found by a name in it."""
    if item["match"] != "names":
        return ""
    record = SYSTEM_EVENT_NAMED_BOTS[item["type"]].rpartition(".")[0]
    fleet = item["data"][record].get("fleet") if record else None
    return f"(names {bot} of another fleet) " if fleet and fleet != item["fleet"] else f"(names {bot}) "


def _line(item: dict, computer: bool, every: bool = False, bot: str | None = None) -> str:
    """One row of the plain list, ending in what the event's data says. The computer's rows show their data whole
    (#2109), and a restart's row says who asked, and for which session (#1583)."""
    from ..finished_tasks import shortened

    columns = [item["event_id"], item["occurred_at"], *([item["fleet"]] if every else []), item["bot"],
               item["type"], shortened(_plain(str(item["source"])), _TEXT)]
    if item["detail_truncated"]:
        columns.append("(truncated)")
    elif computer:
        columns.append(json.dumps(item["data"]))
    elif item["type"] == "bot_restarted":
        said = item["data"]
        columns.append(" ".join(f"{word}={json.dumps(said[word]).strip(chr(34))}"
                                for word in ("by", "fresh", "ready", "cause") if word in said))
    elif account := _mark(item, bot) + _account(item["data"]):  # the mark takes no room from the data
        columns.append(account)
    return "\t".join(columns)


def _shown(item: dict) -> tuple[str, ...]:
    """What `event show` prints under its first line: when, which script, and what the event's data says, a field a
    line, written and masked as `event list` writes it and cut to no column."""
    from .task_read import _recorded_clock

    if item["detail_truncated"]:
        detail = ("(truncated)",)
    else:
        detail = tuple(f"{_quoted(name)}={words(sys.maxsize)}"
                       for _, name, words, _ in _fields(item["data"])) or ("no detail",)
    return (f"when\t{_recorded_clock()(item['occurred_at'])}", f"source\t{_plain(str(item['source']))}", *detail)


def _not_declared(paths, fleet: str, bot: str) -> bool:
    """True only where the fleet's own manifest was read and has no such bot."""
    from ..context import load_context
    try:
        declared = load_context(paths, fleet=fleet).fleet.bots
    except Exception:  # no manifest to go by: say nothing about the bot
        return False
    return bot.lower() not in {name.lower() for name in declared}


def _computer_events(paths) -> sqlite3.Connection:
    """An open plane connection for a read that is not one fleet's, or a refusal: the events recorded for the
    computer (fleet ``_host``), or every fleet's.

    Only the operator reads them: a generated bot session is refused before anything is read.
    """
    from ..paths import load_lib_module
    from .operator_context import require_operator_context

    require_operator_context(paths.root)
    pr = load_lib_module(paths.lib, "plane-readers.py")
    if pr is None:
        raise CommandFailure("unavailable", "selected Plane reader is unavailable", retryable=True)
    try:
        return pr.connect(str(paths.root))
    except (pr.PlaneUnreachable, sqlite3.Error, OSError) as exc:
        raise CommandFailure("unavailable", f"Plane events are unreachable: {exc}", retryable=True) from exc


def _nowhere_declared(paths, recorded: list[str], bot: str) -> bool:
    """True only where every recorded fleet is declared here, every team file was read, and none has the bot."""
    from ..context import declared_paths, load_context
    names, bots = set(), set()
    try:
        for one in declared_paths(paths.root, paths.package):
            fleet = load_context(one).fleet
            names.add(fleet.name)
            bots.update(name.lower() for name in fleet.bots)
    except Exception:  # a team file that cannot be read: say nothing about the bot
        return False
    return set(recorded) <= names and bot.lower() not in bots


def _looked_at(paths, fleet: str | None, filters: dict, recorded: list[str] = ()) -> tuple[str, ...]:
    """What an empty list was searched for, so that it is not read as
    "nothing is recorded"."""
    bot, since = filters["bot"], filters["since"]
    asked = ["this computer" if fleet == "_host" else "all fleets" if fleet is None else f"fleet {fleet}"]
    if bot:
        asked.append(f"--bot {bot}")
    asked += [f"--{key} {filters[key]}" for key in ("type", "source") if filters[key] is not None]
    if filters["critical"]:
        asked.append("--critical")
    asked.append(f"--since {since}" if since else "no --since")
    lines = (f"Looked at: {'; '.join(asked)}.",)
    if bot and bot != "fleet":
        lines += ("--bot finds the events recorded for the bot and those that list it by name,"
                  " not a name that stands only in an event's text.",)
        if fleet is None:
            if _nowhere_declared(paths, recorded, bot):
                lines += ("No bot of that name in any fleet.",)
        elif _not_declared(paths, fleet, bot):
            lines += ("No bot of that name in this fleet.",)
    return lines


def dispatch(args) -> CommandOutput:
    """Canonical ``event list/show`` over the existing Plane renderer."""
    from ..brief import resolve_fleet_name
    from ..context import generated_selectors, resolve_paths
    from ..paths import InvalidPathSelector
    from .checkins import _since

    if args.seed:
        raise CommandFailure("conflict", "seed configuration has no fleet event history")
    if args.event_action == "list" and not 1 <= args.limit <= 1000:
        raise CommandFailure("invalid_argument", "--limit must be from 1 to 1000")
    computer = getattr(args, "host", False)
    every = getattr(args, "all_fleets", False)
    if every and args.fleet:
        raise CommandFailure("invalid_argument", "--all-fleets reads every fleet: leave out --fleet")
    if every and computer:
        raise CommandFailure("invalid_argument", "--host and --all-fleets read different rows: leave out"
                             " --all-fleets for the computer's, or --host for the fleets'")
    if computer and (args.fleet or args.bot):
        raise CommandFailure("invalid_argument", "--host reads what is recorded for this computer,"
                             " which belongs to no fleet and no bot: leave out --fleet and --bot")
    typed = getattr(args, "since", None)
    since = None
    if typed:
        try:
            since = _since(typed).isoformat()
        except (ValueError, OverflowError) as exc:
            raise CommandFailure("invalid_argument", str(exc)) from exc

    try:
        selected_fleet = None if computer or every else generated_selectors(fleet=args.fleet, seed=args.seed)[0]
        paths = resolve_paths(root=args.root, fleet=selected_fleet, seed=args.seed)
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", str(exc)) from exc
    except ValueError as exc:
        raise CommandFailure("invalid_argument", "invalid event root or fleet selector") from exc
    except (FileNotFoundError, OSError, RuntimeError) as exc:
        raise CommandFailure("unavailable", "event root or installed package is unavailable",
                             retryable=True) from exc
    fleet = "_host" if computer else None if every else selected_fleet or resolve_fleet_name(paths)
    conn, note = (_computer_events(paths), None) if computer or every else plane_events_conn(paths)
    if conn is None:
        raise CommandFailure("unavailable", f"Plane events are unreachable: {note}", retryable=True)
    try:
        from ..plane.schema_state import require_current_schema, PendingMigrationError
        from ..plane.migrations import DowngradeError
        try:
            require_current_schema(conn)
        except PendingMigrationError as exc:
            raise CommandFailure("migration_required", f"Plane events require migration: {exc}") from exc
        except DowngradeError as exc:
            raise CommandFailure("downgrade", f"Plane events refuse a newer database: {exc}") from exc
        from ..paths import load_lib_module
        pr = load_lib_module(paths.lib, "plane-readers.py")
        if pr is None:
            raise RuntimeError("selected Plane reader is unavailable")
        if args.event_action == "show":
            rows = pr.fleet_events(conn, fleet, event_id=args.event_id)
            if not rows:
                raise CommandFailure("not_found", "event ID is not recorded in the selected fleet")
            item = _item(rows[0], fleet)
            said = () if getattr(args, "json", False) else _shown(item)
            return CommandOutput({"event": item}, lines=(
                f"{item['event_id']}\t{item['type']}\t{item['bot']}\t{item['occurred_at']}", *said))
        filters = {"bot": args.bot, "type": args.type, "source": args.source,
                   "critical": args.critical, "since": typed}
        scope = {"root": str(paths.root), "fleet": fleet, **filters}
        cursor = _after(args.cursor, scope)
        after = cursor[0] if cursor else None
        if cursor:
            since = cursor[1]
        nothing = computer and conn.execute(pr.FLEET_UID_SQL, (fleet,)).fetchone() is None
        asked = {"since": since, "bot": args.bot, "named_in": SYSTEM_EVENT_NAMED_BOTS, "event_type": args.type,
                 "source": args.source, "critical_only": args.critical, "after": after, "limit": args.limit + 1}
        if every:
            rows = pr.every_fleet_events(conn, **asked)
        else:
            rows = [] if nothing else pr.fleet_events(conn, fleet, descending=True, **asked)
        page = rows[:args.limit]
        next_cursor = (_cursor(scope, (page[-1]["_occurred_at"], page[-1]["_ingest_seq"]), since)
                       if len(rows) > args.limit else None)
        coverage = _events_coverage_line(conn, paths, typed)
        items = [_item(row, row["_fleet"] if every else fleet) for row in page]
        # Only the plain list has words to build: --json gives the data as recorded and loads no masker.
        said = () if getattr(args, "json", False) else tuple(
            _line(item, computer, every, args.bot) for item in items)
        lines = said if items else ("No events found.", *_looked_at(
            paths, fleet, filters, pr.recorded_fleets(conn) if every else ()))
        if next_cursor:
            lines += (f"next_cursor: {next_cursor}",)
        if every:
            lines += ("The computer's own events are not in this list: `claudlobby event list --host` shows them.",)
        lines += (coverage,)
        return CommandOutput({"items": items, "next_cursor": next_cursor, "coverage": coverage,
                              "fleet": fleet, "filters": filters,
                              "source_revision": paths.package.source_revision}, lines=lines)
    except (sqlite3.Error, RuntimeError, ValueError) as exc:
        raise CommandFailure("unavailable", f"Plane events are unreachable: {exc}", retryable=True) from exc
    finally:
        conn.close()
