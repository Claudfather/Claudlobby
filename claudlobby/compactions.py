"""Each bot's Claude Code compactions, recorded on the plane once each (#2206).

A compaction leaves one ``compact_boundary`` row in the bot's session
transcript (``transcript_usage.compaction_row``): its trigger, the context
before it and, once it ends, after it. Nothing else records one. A pass reads
only what each declared bot's session transcripts appended since the cursor
kept in the fleet's state, and emits each boundary row it finds as one
``compaction`` system event, anchored on the bot's actor at the compaction's
own time, with the ``fleet-events:`` provenance that ``event list`` reads. The
pulse runs a pass each tick through ``claudlobby fleet compactions record``.

The boundary's ``post_tokens`` is only Claude Code's estimate of the compacted
conversation: the bot's next call reads several times more, because every call
also carries the system prompt, tools and instructions. So the same pass records
a second event for each boundary, ``compaction_first_call``: the prompt tokens of
the bot's first main-chain call after it (``transcript_usage.main_call``, the row
test ``context`` in ``fleet status`` uses), with that call's time and model. A
boundary whose call is not yet written is the bot's *pending* boundary, one per
followed transcript, kept in the cursor beside its offset until a pass reads the
call (an automatic compaction's call follows at once; a bot idle after ``/compact``
may take hours). A newer boundary replaces an older pending one, which gets no first
call; a session that never calls again gets none. A pending boundary is dropped,
never matched to a later call, when the bytes after it were not read (skipped past
READ_CAP, or the transcript read afresh from FIRST_READ).

Once each, twice over: a cursor moves past a row only once the plane has taken
its event (committed, duplicate or spooled), and the event id is derived from
the row (fleet, bot, session, row uuid), so a row read again is a duplicate the
plane stores once. Two passes at once are harmless for the same reason.

What a pass cannot read it names, and records nothing for: an unresolved or
missing transcript directory, or an unreadable transcript, is that bot's
``reason``, and its cursor stays where it was, so the rows wait for a pass that
reads. Before a bot's first pass only its own newest session is read, never a
hook's headless one beside it (``transcript_usage.newest_own_session``), from
at most FIRST_READ bytes before its end; a newer session that cannot be told
apart from it is the bot's ``reason`` until a pass can, and so is a run of
headless sessions newer than it that fills the walk's limit
(``transcript_usage.SESSION_WALK_LIMIT``). Bytes appended past READ_CAP in one
pass are skipped and counted (``skipped_bytes``): a boundary row in them is not
recorded. Cost per pass: one directory listing per bot and the bytes appended
since the last pass, never more than READ_CAP per transcript; at a bot's first
pass, the session heads that name its own, at most SESSION_WALK_LIMIT of them.
No new reads for the first call: while a boundary is pending, one more substring
test per appended line, and a row is parsed only on a hit.

A dry run (``record --dry-run``, ``preview_compactions``, #3281) reads what a
pass would read, from the same cursor, and records nothing: it calls no emit and
never saves the cursor, so a missing cursor stays missing and an unreadable one
stays in place. Only the plane can tell a new row from one it already holds, so a
dry run counts the events a pass would send (``found``) and leaves ``recorded``,
``first_calls`` and ``duplicates`` null. A bot with no cursor yet reads what its
first pass would read, its own newest session from at most FIRST_READ bytes
before the end, on every dry run until a pass saves its cursor.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from .plane.ids import derive_uid
from .transcript_usage import (_loads, compaction_row, main_call, newest_own_session,
                               session_transcripts, transcript_source)

CURSOR_FILE = "compaction-cursor.json"
EMITTER = "fleet-compactions"
READ_CAP = 8 * 1024 * 1024
FIRST_READ = 8 * 1024 * 1024
# A followed transcript untouched this long leaves the cursor; if its session
# resumes, it is read again from FIRST_READ and its rows are duplicates.
_FOLLOW_S = 7 * 86400
_ACCEPTED = {"committed", "duplicate", "spooled"}


def compaction_event(fleet: str, bot: str, row: dict, session: str, observed_at: str) -> dict:
    material = "\x1f".join(("compaction", fleet, bot, session, row["uuid"] or row["at"]))
    return {"event_id": derive_uid("ev", material), "event_type": "system",
            "emitter": EMITTER, "fleet": fleet, "occurred_at": row["at"],
            "observed_at": observed_at,
            "source_ref": "fleet-events:sha:" + sha256(material.encode("utf-8")).hexdigest(),
            "payload": {"event": "compaction", "subject_kind": "actor", "subject": f"bot:{fleet}/{bot}",
                        "data": {"source": "compactions", "legacy_ts": row["at"],
                                 "data": {"trigger": row["trigger"],
                                          "pre_tokens": row["pre_tokens"],
                                          "post_tokens": row["post_tokens"],
                                          "session": session}}}}


def first_call_event(fleet: str, bot: str, boundary: dict, call: tuple, session: str,
                     observed_at: str) -> dict:
    """The ``compaction_first_call`` event: the first main-chain call after
    ``boundary`` (``call`` is ``transcript_usage.main_call``'s result), beside the
    boundary's own figures. Its id comes from the boundary, so a row read again
    is a duplicate."""
    tokens, at, model = call
    material = "\x1f".join(("compaction_first_call", fleet, bot, session,
                            boundary["uuid"] or boundary["at"]))
    when = at.isoformat()
    return {"event_id": derive_uid("ev", material), "event_type": "system",
            "emitter": EMITTER, "fleet": fleet, "occurred_at": when,
            "observed_at": observed_at,
            "source_ref": "fleet-events:sha:" + sha256(material.encode("utf-8")).hexdigest(),
            "payload": {"event": "compaction_first_call", "subject_kind": "actor",
                        "subject": f"bot:{fleet}/{bot}",
                        "data": {"source": "compactions", "legacy_ts": when,
                                 "data": {"tokens": tokens, "model": model,
                                          "compacted_at": boundary["at"],
                                          "trigger": boundary["trigger"],
                                          "pre_tokens": boundary["pre_tokens"],
                                          "post_tokens": boundary["post_tokens"],
                                          "boundary": boundary["uuid"],
                                          "session": session}}}}


def _boundaries(path: Path, start: int, end: int, aligned: bool,
                pending: dict | None) -> tuple[list, list, dict | None, int]:
    """The compaction rows in bytes [start, end) of one transcript, the first
    main-chain call after each (``(boundary, call)`` pairs), the boundary still
    waiting for its call, and the offset just past the last complete line: a
    line still being written waits for the next pass. Unless ``start`` is a line
    boundary (``aligned``), the first line began before the read and is dropped.
    ``pending`` is the boundary an earlier pass left waiting; a newer boundary
    replaces it."""
    with open(path, "rb") as fh:
        fh.seek(start)
        data = fh.read(end - start)
    if len(data) != end - start:
        raise OSError("transcript shrank during the read")
    last = data.rfind(b"\n")
    if last < 0:
        return [], [], pending, start
    complete = data[:last + 1]
    if not aligned:
        complete = complete[complete.find(b"\n") + 1:]
    rows, first_calls = [], []
    for line in complete.split(b"\n"):
        if b'"compact_boundary"' in line:
            row = compaction_row(_loads(line))
            if row is not None:
                rows.append(row)
                pending = row
                continue
        if pending is not None and b'"assistant"' in line:
            call = main_call(_loads(line))
            if call is not None:
                first_calls.append((pending, call))
                pending = None
    return rows, first_calls, pending, start + last + 1


def _load(path: Path) -> tuple[dict, bool]:
    """The cursor, and whether an unreadable one was set aside."""
    try:
        cursor = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, False
    except (OSError, ValueError):
        return {}, True
    bots = cursor.get("bots") if isinstance(cursor, dict) and cursor.get("v") == 1 else None
    return (bots, False) if isinstance(bots, dict) else ({}, True)


_PENDING_KEYS = ("at", "trigger", "pre_tokens", "post_tokens", "session", "uuid")


def _pending_in(state: dict) -> dict:
    """The boundaries a bot's cursor holds, by transcript file name. An old
    cursor has none; an entry that is not a boundary (no string ``at``) is
    dropped."""
    held = state.get("pending") if isinstance(state.get("pending"), dict) else {}
    return {name: {key: entry.get(key) for key in _PENDING_KEYS}
            for name, entry in held.items()
            if isinstance(name, str) and isinstance(entry, dict) and isinstance(entry.get("at"), str)}


def _pending_rows(state: dict | None) -> list:
    """The boundaries a saved cursor state still holds, for a result row."""
    return [{"session": entry["session"] or name[:-len(".jsonl")], "boundary": entry["uuid"],
             "compacted_at": entry["at"]}
            for name, entry in sorted(_pending_in(state or {}).items())]


def _save(path: Path, bots: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"v": 1, "bots": bots}, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _read_bot(paths, fleet, bot: str, state: dict, started_ns: int, observed_at: str,
              read_cap: int, first_read: int) -> tuple[dict, list, dict | None]:
    """One bot's pass: its result row, its events, and its next cursor state
    (None keeps the old one whole)."""
    out = {"bot": bot, "rows": 0, "recorded": 0, "first_calls": 0, "duplicates": 0,
           "pending": [], "bytes_read": 0, "skipped_bytes": 0, "reason": None}
    source = transcript_source(paths, fleet, bot)
    if source.directory is None:
        return {**out, "reason": source.issue}, [], None
    sessions, issue = session_transcripts(source.directory)
    if issue:
        return {**out, "reason": issue}, [], None
    followed = state.get("files") if isinstance(state.get("files"), dict) else {}
    last_pass = state.get("pass_ns") if type(state.get("pass_ns")) is int else None
    newest = None
    if last_pass is None:
        chosen, issue = newest_own_session(source.directory, sessions)
        if issue:
            return {**out, "reason": issue}, [], None
        newest = chosen[0] if chosen else None
    held = _pending_in(state)
    keep_after = time.time_ns() - _FOLLOW_S * 10**9
    events, files, waiting = [], {}, {}
    for name, size, mtime_ns in sorted(sessions):
        offset = followed.get(name)
        pending = None
        if type(offset) is int and 0 <= offset <= size:
            if offset == size:
                # Nothing appended: not opened, and dropped once long untouched
                # (its pending boundary with it).
                if mtime_ns >= keep_after:
                    files[name] = offset
                    if name in held:
                        waiting[name] = held[name]
                continue
            start, aligned = offset, True
            pending = held.get(name)
        elif (name != newest if last_pass is None else mtime_ns <= last_pass):
            continue    # history from before the bot was followed
        else:
            start = max(0, size - first_read)
            aligned = start == 0
        if size - start > read_cap:
            out["skipped_bytes"] += size - start - read_cap
            start, aligned = size - read_cap, False
            pending = None      # its call may sit in the bytes skipped
        try:
            rows, calls, pending, files[name] = _boundaries(
                source.directory / name, start, size, aligned, pending)
        except OSError:
            return {**out, "reason": "unreadable_transcript_file"}, [], None
        if pending is not None:
            waiting[name] = pending
        out["bytes_read"] += size - start
        out["rows"] += len(rows)
        session = name[:-len(".jsonl")]
        events.extend(compaction_event(fleet.name, bot, row, row["session"] or session,
                                       observed_at) for row in rows)
        events.extend(first_call_event(fleet.name, bot, boundary, call,
                                       boundary["session"] or session, observed_at)
                      for boundary, call in calls)
    return out, events, {"pass_ns": started_ns, "files": files, "pending": waiting}


def _read_fleet(paths, fleet, cursor: dict, started_ns: int, observed_at: str,
                read_cap: int, first_read: int) -> tuple[list, list, dict]:
    """Every declared bot's read from the cursor, as a pass makes it: the result
    rows, the events (one per event id) and each read bot's next cursor state.
    Writes nothing."""
    rows, events, nexts = [], [], {}
    for bot in sorted(fleet.bots):
        state = cursor.get(bot) if isinstance(cursor.get(bot), dict) else {}
        row, found, nxt = _read_bot(paths, fleet, bot, state, started_ns, observed_at,
                                    read_cap, first_read)
        rows.append(row)
        events.extend(found)
        if nxt is not None:
            nexts[bot] = nxt
    # The same row in two transcripts (a session copied on resume) is one event:
    # a batch carrying an id twice is refused whole.
    return rows, list({event["event_id"]: event for event in events}.values()), nexts


def record_compactions(paths, fleet, *, emit, read_cap: int = READ_CAP,
                       first_read: int = FIRST_READ) -> dict:
    """One pass over the selected fleet's declared bots. ``emit`` takes a list
    of raw requests and returns one outcome (``.status``) for each. Each bot's
    row counts ``recorded`` (``compaction`` events) and ``first_calls``
    (``compaction_first_call`` events) the plane took as new, ``duplicates`` of
    either kind, and its ``pending`` boundaries after the pass."""
    started_ns = time.time_ns()
    observed_at = datetime.now(timezone.utc).isoformat()
    state_file = Path(paths.fleet_state) / CURSOR_FILE
    cursor, reset = _load(state_file)
    rows, unique, nexts = _read_fleet(paths, fleet, cursor, started_ns, observed_at,
                                      read_cap, first_read)
    error = None
    if unique:
        try:
            outcomes = emit(unique)
            statuses = {event["event_id"]: outcome.status
                        for event, outcome in zip(unique, outcomes)}
            if len(statuses) != len(unique) or set(statuses.values()) - _ACCEPTED:
                error = "the plane did not take every event: " + ", ".join(sorted(
                    set(statuses.values()) - _ACCEPTED) or ["missing outcomes"])
        except Exception as exc:  # noqa: BLE001 - reported, and no cursor moves
            error = f"{type(exc).__name__}: {exc}"
    owner = {event["event_id"]: event["payload"]["subject"].rsplit("/", 1)[1] for event in unique}
    if error is None:
        by_bot = {row["bot"]: row for row in rows}
        kinds = {event["event_id"]: event["payload"]["event"] for event in unique}
        for event_id, bot in owner.items():
            counter = ("duplicates" if statuses[event_id] == "duplicate"
                       else "first_calls" if kinds[event_id] == "compaction_first_call"
                       else "recorded")
            by_bot[bot][counter] += 1
        cursor.update(nexts)
    else:
        # Bots whose rows the plane did not take keep their cursor; the rest advance.
        refused = set(owner.values())
        cursor.update({bot: nxt for bot, nxt in nexts.items() if bot not in refused})
    cursor = {bot: state for bot, state in cursor.items() if bot in fleet.bots}
    _save(state_file, cursor)
    for row in rows:
        row["pending"] = _pending_rows(cursor.get(row["bot"]))
    return {"fleet": fleet.name, "error": error, "cursor_reset": reset,
            "recorded": sum(row["recorded"] for row in rows),
            "first_calls": sum(row["first_calls"] for row in rows),
            "cursor": str(state_file), "bots": rows}


def _saved_row(state) -> dict | None:
    """A bot's saved cursor, for a dry run's row: the time of its last pass and
    each followed transcript's offset; None when the cursor holds nothing for it.
    A pass time that is not an integer, or that no date can hold (a hand-edited
    file), reads as None, so the row still prints."""
    if not isinstance(state, dict):
        return None
    pass_ns = state.get("pass_ns") if type(state.get("pass_ns")) is int else None
    try:
        pass_at = (None if pass_ns is None
                   else datetime.fromtimestamp(pass_ns / 10**9, timezone.utc).isoformat())
    except (OverflowError, OSError, ValueError):
        pass_at = None
    files = state.get("files") if isinstance(state.get("files"), dict) else {}
    return {"pass_at": pass_at,
            "offsets": {name: offset for name, offset in sorted(files.items())
                        if type(offset) is int}}


def preview_compactions(paths, fleet, *, read_cap: int = READ_CAP,
                        first_read: int = FIRST_READ) -> dict:
    """A pass's read without the pass (#3281): each declared bot's row as a pass
    would make it, the events it would send by kind (``found``), the boundaries
    it would leave pending, and the saved cursor (each row's ``cursor``). It calls
    no emit and never saves the cursor. ``recorded``, ``first_calls`` and
    ``duplicates`` are None: only the plane can tell a new row from one it holds."""
    started_ns = time.time_ns()
    observed_at = datetime.now(timezone.utc).isoformat()
    state_file = Path(paths.fleet_state) / CURSOR_FILE
    cursor, reset = _load(state_file)
    rows, unique, nexts = _read_fleet(paths, fleet, cursor, started_ns, observed_at,
                                      read_cap, first_read)
    found = {row["bot"]: {"compactions": 0, "first_calls": 0} for row in rows}
    for event in unique:
        kind = ("first_calls" if event["payload"]["event"] == "compaction_first_call"
                else "compactions")
        found[event["payload"]["subject"].rsplit("/", 1)[1]][kind] += 1
    for row in rows:
        saved = cursor.get(row["bot"]) if isinstance(cursor.get(row["bot"]), dict) else None
        row.update(recorded=None, first_calls=None, duplicates=None, found=found[row["bot"]],
                   pending=_pending_rows(nexts.get(row["bot"], saved)),
                   cursor=_saved_row(saved))
    return {"fleet": fleet.name, "dry_run": True, "error": None, "cursor_reset": reset,
            "recorded": None, "first_calls": None,
            "found": {kind: sum(row["found"][kind] for row in rows)
                      for kind in ("compactions", "first_calls")},
            "cursor": str(state_file), "cursor_exists": state_file.exists(), "bots": rows}
