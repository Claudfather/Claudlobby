#!/usr/bin/env python3
"""plane-lookup.py — the plane answered by TASK ID.

Every dispatch stamps ``source_ref = "dispatch-log:<task_id>"`` on the
plane work_item and assignment it emits — a stable ref shape, the only
thing the name still means — and two doors resolve through it:
``report-back.sh`` recovers the work_item / assignment ids for its own
emission, and ``dispatch-task.sh --supersedes`` needs the superseded
dispatch's plane ids to set ``supersedes_msg_id`` and emit a terminal
``superseded`` event. Canonical task mutations use the public CLI; this
native reader also supplies fleet-pulse's current escalation projection.

Stdlib-only, like ``dispatch-overdue.py`` — a bash door must not pay the
package import on every call. Read-only (``mode=ro`` + ``query_only``).

Output: ``<work_item_id> <assignment_id> <dispatch_msg_id>`` for the LATEST
matching assignment (by ingest order), or nothing. Exit codes follow the
unreachable ≠ empty rule (source_state): 0 found · 0 not-found (empty
stdout, a note on stderr — a stamped id is NOT proof the row exists; the
caller says so and carries on) · 3 unreachable (no db, or unopenable) ·
2 usage.
"""

from __future__ import annotations

import argparse
import os
import json
import re
import sqlite3
import sys
import time
from datetime import datetime

# stdlib mirror of plane.ids.ID_PATTERNS["session"].
SESSION_UID = re.compile(r"^sess_[0-9a-f]{32}$")

# The package twin of this read went with the importer (F18 R3); the dispatch
# door's supersession closure and the report door's link ride this stdlib read
# (a bash door cannot import the package).
SQL = (
    "SELECT a.work_item_id, a.assignment_id, a.dispatch_msg_id, i.alias"
    " FROM assignments a"
    " LEFT JOIN identity_registry i ON i.uid = a.assignee_uid"
    " WHERE a.source_ref = ?"
    " ORDER BY a.ingest_seq DESC"
)


def _readers():
    """The stdlib plane readers beside this file — ONE read-only open (schema
    probe + transient retry) for every stdlib door (chunk 6a fold)."""
    import importlib.util
    src = os.path.join(os.path.dirname(os.path.realpath(__file__)), "plane-readers.py")
    spec = importlib.util.spec_from_file_location("plane_readers", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _with_plane(root: str, fn) -> int:
    """The connect ladder every mode shares: unreachable → rc 3 (never empty),
    a fleet the plane never saw (the readers refuse) → rc 3, a db error → rc 3,
    a window start that is not an instant → rc 2; the connection closed either
    way. *fn(pr, conn)* prints the mode's answer and returns its rc."""
    pr = _readers()
    try:
        conn = pr.connect(root)
    except pr.PlaneUnreachable as exc:
        print(f"plane-lookup: {exc} — unreachable, not empty", file=sys.stderr)
        return 3
    try:
        return fn(pr, conn)
    except pr.PlaneUnreachable as exc:
        print(f"plane-lookup: {exc} — unreachable, not empty", file=sys.stderr)
        return 3
    except sqlite3.Error as exc:
        print(f"plane-lookup: db unreadable: {exc}", file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"plane-lookup: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()


def _assignee_key(alias):
    """The (fleet, name) an `--assignee` value and a registry alias compare
    by — lowercased, the legacy grep's own case-insensitivity. None for an
    absent value; an alias the registry could not name is NOT a match (fail
    CLOSED), which the caller gets by comparing None against a real key."""
    if not alias:
        return None
    fl, _, name = alias.rpartition("/")
    return (fl.lower(), name.lower())


def _open_idless(a) -> int:
    """`--open-idless --fleet F --bot B`: `<work_item_id> <assignment_id>` per
    OPEN id-less dispatch of the bot (cutover chunk 6a) — what report-back.sh
    closes on the bot's next terminal report, as the legacy ledger closes
    id-less rows by any later terminal report. Empty = nothing open (rc 0);
    unreachable = rc 3."""
    def fn(pr, conn):
        for wi, asg in pr.open_idless_assignments(conn, a.fleet, a.bot):
            print(f"{wi} {asg}")
        return 0
    return _with_plane(a.root, fn)


def _all_open(a) -> int:
    """`--task-id <id> --all-open`: `<work_item_id> <assignment_id>
    <dispatch_msg_id|-> <assignee_alias|-> <fleet_alias|->` for EVERY open
    assignment carrying the id, newest first (chunk M-A, #1481).

    The plain `--task-id` mode answers the LATEST match and stops, which is
    right for the two doors that already know the assignee. `task-act.sh`
    does not — a manager holds task ids, not the roster — so it needs the
    whole open set to refuse an ambiguous id by NAMING the rows instead of
    silently acting on the newest. Empty = nothing open under that id, which
    is not the same fact as no such id; the caller says which.

    `--assignee` NARROWS it, the same fail-closed rule the plain mode applies
    (an assignee the registry cannot name is not a match) — the fold's F5:
    the flag was accepted and silently ignored here, so a caller that thought
    it had disambiguated got the whole ambiguous set back. The acts' own
    `--assignment <asg_id>` narrows THIS list in the caller rather than
    querying by assignment, so the row acted on provably carries the task id
    the caller named."""
    def fn(pr, conn):
        rows = pr.open_assignments_for_task(conn, a.task_id)
        want = _assignee_key(a.assignee)
        for r in rows:
            if want and _assignee_key(r["assignee"]) != want:
                continue
            print(f"{r['work_item_id']} {r['assignment_id']}"
                  f" {r['dispatch_msg_id'] or '-'} {r['assignee'] or '-'}"
                  f" {r['fleet'] or '-'}")
        return 0
    return _with_plane(a.root, fn)


def _by_assignment(a) -> int:
    """`--by-assignment <asg_id> [--any-state]`: `<work_item_id>
    <assignment_id> <dispatch_msg_id|-> <assignee|-> <fleet|-> <source_ref|-> <session_uid|->`
    for the one assignment, or nothing. OPEN only unless `--any-state`.

    The acts' asg-first door (#1492): the re-check digest hands a manager
    `asg_` ids, and an id-less row has no task id to name — its real key is
    the content hash in `source_ref`. `task-act.sh` resolves the `asg_` id to
    that key here and acts through the by-task-id path, so the act stamps the
    row's real `dispatch-log:sha:<hex>` rather than a fabricated
    `dispatch-log:asg_...`; the refusal reads `--any-state` to name the sha
    key even for a row it will not act on. Empty = no such (open) assignment
    (rc 0); unreachable = rc 3."""
    def fn(pr, conn):
        row = pr.assignment_by_id(conn, a.by_assignment, open_only=not a.any_state)
        if row is not None:
            print(f"{row['work_item_id']} {row['assignment_id']}"
                  f" {row['dispatch_msg_id'] or '-'} {row['assignee'] or '-'}"
                  f" {row['fleet'] or '-'} {row['source_ref'] or '-'} {row['session_uid'] or '-'}")
        return 0
    return _with_plane(a.root, fn)


def _recipient_field(alias: str | None) -> str:
    """Keep a free-form alias in one field, distinct from a missing recipient."""
    from urllib.parse import quote

    if alias is None:
        return "-"
    if alias == "-":
        return "%2D"
    return quote(alias, safe=":/@") or '""'


def _by_session(a) -> int:
    """One snapshot in ledger order. Each line is either
    task <wi> <asg|-> <event> <at> or message <msg> <recipient|-> <at>.
    No matches give a stderr note and rc 0. An unavailable Plane gives rc 3.
    """
    def fn(pr, conn):
        rows = conn.execute(
            "SELECT ingest_seq, 'task', work_item_id, assignment_id, event, occurred_at"
            " FROM events WHERE kind='task' AND session_uid=?"
            " UNION ALL"
            " SELECT ingest_seq, 'message', msg_id, recipient_alias, NULL, occurred_at"
            " FROM communications WHERE sender_session_uid=? ORDER BY ingest_seq",
            (a.session, a.session)).fetchall()
        for _, family, item, link, event, at in rows:
            if family == "task":
                print(f"task {item} {link or '-'} {event} {at}")
            else:
                print(f"message {item} {_recipient_field(link)} {at}")
        if not rows:
            print("plane-lookup: no task events or communications for this session", file=sys.stderr)
        return 0
    return _with_plane(a.root, fn)


def _checkin_id(a) -> int:
    """`--checkin-id ck_<32hex>`: print the id when a `checkin_decision` system
    event carries `source_ref = checkin:<id>` (manager check-in spec §7), else
    nothing plus a stderr note -- the `--task-id` contract: a stamped id is not
    proof the row exists, the caller says so and carries on. Unreachable = rc 3."""
    def fn(pr, conn):
        row = conn.execute(
            "SELECT 1 FROM events WHERE kind = 'system' AND event = 'checkin_decision'"
            " AND source_ref = ? LIMIT 1", (f"checkin:{a.checkin_id}",)).fetchone()
        if row is None:
            print(f"plane-lookup: no checkin_decision with id {a.checkin_id}", file=sys.stderr)
            return 0
        print(a.checkin_id)
        return 0
    return _with_plane(a.root, fn)


def _checkin_early(a) -> int:
    """`--checkin-early --fleet F --bot B`: the msg id, one per line and oldest
    first, of each report that brings manager B's check-in beat before its
    minimum gap (#2842). Which reports those are is one rule, shared with the
    digest of `task recheck`: `reports_without_receipt` in plane-readers.py.
    The trigger the early beat records is newer than the report, so a report
    brings the beat early at most once. When B has never recorded a receipt, a
    missing one proves nothing: a note on stderr, and no report counts.

    This reads committed rows only: a receipt still queued for ingest is the
    caller's to rule out, before this read. Empty = none (rc 0); unreachable =
    rc 3, and a fleet the plane never saw is unreachable, as for `--events`."""
    def fn(pr, conn):
        shown, unproven = pr.reports_without_receipt(conn, a.fleet, a.bot)
        if unproven:
            print(f"plane-lookup: no receipt has ever been recorded for {a.bot!r}, so a missing"
                  f" receipt proves nothing: {unproven} report(s) do not bring"
                  " the check-in early", file=sys.stderr)
        for msg, _at in shown:
            print(msg)
        return 0
    return _with_plane(a.root, fn)


# `--checkin-quiet`: what changed for a fleet since its manager's last beat.
# Each read seeks an index from the watermark up (the unique ingest_seq of
# work_items and assignments, idx_events_kind_seq, idx_intents_fleet_seq and
# idx_intents_recipient_fleet), so it reads only the rows since the last beat.
# Every read takes the same named binds; {marks} names the manager's uids.
_QUIET_DECISION_SQL = (
    "SELECT source_ref FROM events"
    " WHERE kind = 'system' AND event = 'checkin_decision'"
    " AND subject_uid IN ({marks}) AND ingest_seq > :seq ORDER BY ingest_seq DESC LIMIT 1")
_QUIET_LEDGER_SQL = ("SELECT ingest_seq, ingested_at FROM ingest_ledger"
                     " WHERE ingest_seq <= :seq ORDER BY ingest_seq DESC")
_QUIET_CHANGES = (
    ("tasks", "SELECT COUNT(*) FROM work_items WHERE ingest_seq > :mark AND fleet_uid = :fleet_uid"),
    ("assignments", "SELECT COUNT(*) FROM assignments WHERE ingest_seq > :mark"
     " AND fleet_uid = :fleet_uid"),
    ("task_events", "SELECT COUNT(*) FROM events WHERE kind = 'task' AND ingest_seq > :mark"
     " AND fleet_uid = :fleet_uid"),
    ("workstream_events", "SELECT COUNT(*) FROM events WHERE kind = 'workstream'"
     " AND ingest_seq > :mark AND fleet_uid = :fleet_uid"),
    ("alerts", "SELECT COUNT(*) FROM events WHERE kind = 'system' AND ingest_seq > :mark"
     " AND fleet_uid = :fleet_uid AND severity = 'critical'"),
    # `fleet resume` ended a pause (#2065): the beat it held fires, also when
    # nothing else moved.
    ("resumed", "SELECT COUNT(*) FROM events WHERE kind = 'system' AND ingest_seq > :mark"
     " AND fleet_uid = :fleet_uid AND event = 'fleet_resumed'"),
    # A message sent in, to or from the fleet by anyone but this manager: a
    # report, a request, a question, an answer, a person's message. The two
    # arms are counted apart so each seeks its own index.
    ("messages", "SELECT COUNT(*) FROM communications WHERE fleet_uid = :fleet_uid"
     " AND ingest_seq > :mark AND sender_uid NOT IN ({marks})"),
    ("messages", "SELECT COUNT(*) FROM communications WHERE recipient_fleet = :fleet"
     " AND ingest_seq > :mark AND (fleet_uid IS NULL OR fleet_uid <> :fleet_uid)"
     " AND sender_uid NOT IN ({marks})"),
)


def _instant(iso):
    """Epoch seconds of a stored ISO instant, or None. `Z` is read as UTC, so
    the system python3 (3.9) parses what the beat stamps."""
    if not iso:
        return None
    try:
        at = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at.timestamp() if at.tzinfo else None


def _checkin_quiet(a) -> int:
    """`--checkin-quiet --fleet F --bot B --max-quiet-s N`: whether manager
    B's check-in beat can skip the model call because nothing it reads has
    changed. One line, TAB-separated:

    - `unchanged <trigger_at> <checkin_id>`: B's newest `checkin_triggered`
      was stamped at <trigger_at>, less than N seconds ago; B recorded a
      `checkin_decision` after it (<checkin_id>); and nothing below was
      ingested after the last ledger row at or before that stamp.
    - `changed <reason> <detail>`, reason one of: `no_trigger` (no beat
      recorded for B), `ceiling` (the newest beat is N seconds old or older;
      detail is its age), `unrecorded` (no decision after the newest beat,
      so the check-in it started never finished), or the first kind of row
      found since the beat, detail its count: `tasks` (work items),
      `assignments`, `task_events`, `workstream_events`, `alerts` (a
      critical system event), `resumed` (a `fleet_resumed` event: a pause of
      the fleet ended) or `messages` (a communication in, to or from the fleet
      that B did not send).

    The watermark is the ledger, not the trigger's own row: the check-in reads
    only after the beat sent `/checkin`, so a row ingested after that send is
    one it may not have shown. A trigger that reached the Plane late (staged
    through an outage) walks the ledger back to its stamp, so rows ingested
    between the send and the late trigger still count. Heartbeats, metric
    samples, delivery transmissions, other non-critical system events (the
    beat's own rows among them) and B's own messages never count. rc 0 either way,
    3 unreachable, 2 usage: the caller skips only on `unchanged` and fires on
    anything else, its read failing included."""
    def say(*fields) -> int:
        print("\t".join(str(f) for f in fields))
        return 0

    def fn(pr, conn):
        fleet_uid = pr.fleet_uid(conn, a.fleet)
        newest = pr.fleet_events(conn, a.fleet, bot=a.bot, event_type="checkin_triggered",
                                 descending=True, limit=1)
        entry = pr.bot_entry(conn, a.fleet, a.bot)
        if not newest or entry is None:
            return say("changed", "no_trigger", "-")
        trigger = newest[0]
        at = _instant(trigger["_occurred_at"])
        if at is None:
            return say("changed", "no_trigger", "unreadable stamp")
        age = int(time.time() - at)
        if age >= a.max_quiet_s:
            return say("changed", "ceiling", f"{age}s")
        marks = ",".join(f":u{i}" for i in range(len(entry["uids"])))
        binds = {f"u{i}": uid for i, uid in enumerate(entry["uids"])}
        binds.update(seq=trigger["_ingest_seq"], mark=0, fleet_uid=fleet_uid, fleet=a.fleet)
        decision = conn.execute(_QUIET_DECISION_SQL.format(marks=marks), binds).fetchone()
        if decision is None:
            return say("changed", "unrecorded", "-")
        for row_seq, ingested_at in conn.execute(_QUIET_LEDGER_SQL, binds):
            row_at = _instant(ingested_at)
            if row_at is not None and row_at <= at:
                binds["mark"] = row_seq
                break
        for reason, sql in _QUIET_CHANGES:
            n = conn.execute(sql.format(marks=marks), binds).fetchone()[0]
            if n:
                return say("changed", reason, n)
        ref = decision[0] or ""
        return say("unchanged", trigger["_occurred_at"],
                   ref[len("checkin:"):] if ref.startswith("checkin:") else "-")
    return _with_plane(a.root, fn)


#: The most one Telegram message holds. Telegram says "characters" and not how it counts them, and refuses a longer
#: one whole. So this counts the way that gives the most: UTF-16 units, where an emoji is two.
TELEGRAM_MOST = 4096
#: Stands between the choices of one row, and no choice can hold it (`task_questions.read_choices`).
CHOICE_SEP = "\x1f"
_CUT = "… (cut here, the question is longer)"


def _units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _cut(text: str, most: int) -> str:
    """`text` as it is when it fits in `most`, else its start and the words that say so."""
    if _units(text) <= most:
        return text
    kept, room = [], most - _units(_CUT)
    for char in text:
        room -= _units(char)
        if room < 0:
            break
        kept.append(char)
    return "".join(kept).rstrip() + _CUT


def _escalated(a) -> int:
    """`--escalated --fleet F`: `<event_id> <task_id> <by> <occurred_at>
    <waits> <choices> <question>` per OPEN escalation, oldest first, TAB-separated
    so a question containing spaces survives the read; newlines are stripped for
    the same reason. `waits` is 0 once a person answered the question or it was
    taken back, else 1. `choices` is `-` for a question that offers none, else one
    `N. name (recommended): line` each, with CHOICE_SEP between them. The question
    stands last, because it can be empty. The page made of a row fits in one
    Telegram message: the choices are kept whole (four of the longest take a third
    of it) and the question is cut. Empty = nothing escalated (rc 0);
    unreachable = rc 3."""
    def fn(pr, conn):
        for row in pr.escalated_rows(conn, a.fleet, root=a.root):
            question = " ".join((row["question"] or "").split())
            by = " ".join((row["by"] or "-").split()) or "-"
            choices = [f"{number}. {one.name}{' (recommended)' if one.recommended else ''}"
                       f"{f': {one.line}' if one.line else ''}" for number, one in enumerate(row["choices"], 1)]
            # What else fleet-pulse.sh's `_task_escalations` puts on the page: its first words, and a line for each choice.
            # A line break counts as two here, in case Telegram counts it so.
            around = (_units(f"NEEDS YOU ({a.fleet}): task {row['task_id']} escalated by {by}: ")
                      + sum(2 + _units(one) for one in choices))
            print("\t".join((row["event_id"], row["task_id"], by, row["occurred_at"],
                             "1" if row["waits"] else "0", CHOICE_SEP.join(choices) or "-",
                             _cut(question, TELEGRAM_MOST - around))))
        return 0
    return _with_plane(a.root, fn)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--root", required=True, action="append")
    ap.add_argument("--task-id", default=None)
    ap.add_argument("--assignee", default=None,
                    help="bot:<fleet>/<name>; name part compared case-insensitively")
    ap.add_argument("--all-open", action="store_true",
                    help="--task-id: print EVERY open assignment carrying the id, not just the"
                    " latest (the task-loop acts refuse an ambiguous id rather than guessing);"
                    " --assignee narrows it")
    ap.add_argument("--escalated", action="store_true",
                    help="print the fleet's OPEN escalations, tab-separated (needs --fleet) —"
                    " fleet-pulse.sh's `_task_escalations` reads this for the `escalated` task"
                    " event and pages the operator once per escalation event")
    ap.add_argument("--open-idless", action="store_true",
                    help="list the bot's OPEN id-less assignments (needs --fleet and --bot)")
    ap.add_argument("--session", action="append",
                    help="host-wide lookup for exactly one root and one session UID, in ledger order. One line per"
                    " task <wi> <asg|-> <event> <at> or message <msg> <recipient|-> <at>."
                    ' Recipient aliases are percent-encoded, with "" for an empty alias.'
                    " Empty result gives a stderr note and exit 0. Unavailable Plane exits 3.")
    ap.add_argument("--by-assignment", default=None,
                    help="resolve ONE assignment by its asg id to '<wi> <asg> <msg|-> <assignee|->"
                    " <fleet|-> <source_ref|-> <session_uid|->' (the acts' asg-first door #1492); OPEN only unless"
                    " --any-state")
    ap.add_argument("--any-state", action="store_true",
                    help="--by-assignment: match a CLOSED assignment too (the refusal reads this to"
                    " name the sha key of a row it will not act on)")
    ap.add_argument("--checkin-id", default=None,
                    help="print the id when a checkin_decision carries source_ref checkin:<id>, else"
                    " nothing + a note (dispatch-task.sh --checkin asks before it joins)")
    ap.add_argument("--events", action="store_true",
                    help="print the fleet's events as legacy JSONL rows, oldest first (needs --fleet;"
                    " --since <iso> bounds; --bot / --type filter) — Phase B, the bot-events ledger from the plane")
    ap.add_argument("--escalation", action="store_true",
                    help="print '<bot> <type> <latest>' per (bot, critical type) landed strictly after"
                    " --since (needs --fleet; --type narrows to one type) — fleet-pulse's question, ONE read")
    ap.add_argument("--since", default=None,
                    help="an ISO instant; a naive one is the host's local clock (fleet-pulse's window)")
    ap.add_argument("--type", default=None)
    ap.add_argument("--workstreams", action="store_true",
                    help="print the fleet's workstream registry JSON from the plane (needs --fleet;"
                    " --lease-days for a never-renewed lease) — cutover A2, the door's read side")
    ap.add_argument("--lease-days", type=int)
    ap.add_argument("--or-empty", action="store_true",
                    help="--workstreams: a fleet the plane holds no identity for renders the EMPTY"
                         " registry instead of refusing (the writer's first open of a fresh fleet)")
    ap.add_argument("--checkin-early", action="store_true",
                    help="print the msg id of each report that brings --bot's check-in beat before"
                    " its minimum gap: unacknowledged, addressed to it, after its newest"
                    " checkin_triggered, and with no receipt for its notice (needs --fleet and"
                    " --bot; #2842)")
    ap.add_argument("--checkin-quiet", action="store_true",
                    help="print `unchanged <trigger_at> <checkin_id>` when nothing --bot's check-in"
                    " reads has changed since its newest checkin_triggered, which is younger than"
                    " --max-quiet-s and has a checkin_decision after it; else `changed <reason>"
                    " <detail>` (needs --fleet, --bot and --max-quiet-s)")
    ap.add_argument("--max-quiet-s", type=int, default=None)
    ap.add_argument("--fleet", default=None)
    ap.add_argument("--bot", default=None)
    a = ap.parse_args(argv)
    if a.session is not None:
        if len(a.session) != 1 or len(a.root) != 1:
            ap.error("session lookup requires exactly one --root and one --session")
        a.session = a.session[0]
        if not SESSION_UID.fullmatch(a.session):
            ap.error("--session expects a session UID (sess_ and 32 lowercase hex digits). "
                     "Use claudlobby.plane.ids.derive_session_uid(native_id, agent_cli).")
        if any(value != ap.get_default(name) for name, value in vars(a).items()
               if name not in {"root", "session"}):
            ap.error("--session takes only --root and a session UID")
    a.root = a.root[-1]  # Other modes retain argparse's last-value behavior.
    if not a.root:
        # An empty root is CLAUDLOBBY_ROOT unset in the caller: unreachable, not empty.
        print("plane-lookup: --root is empty (CLAUDLOBBY_ROOT unset?) — unreachable",
              file=sys.stderr)
        return 3
    if a.session is not None:
        return _by_session(a)
    if a.lease_days is None:
        a.lease_days = 14
    if a.checkin_id:
        return _checkin_id(a)
    if a.checkin_early:
        if not (a.fleet and a.bot):
            ap.error("--checkin-early needs --fleet and --bot")
        return _checkin_early(a)
    if a.checkin_quiet:
        if not (a.fleet and a.bot and a.max_quiet_s and a.max_quiet_s > 0):
            ap.error("--checkin-quiet needs --fleet, --bot and a --max-quiet-s of 1 or more")
        return _checkin_quiet(a)
    if a.escalated:
        if not a.fleet:
            ap.error("--escalated needs --fleet")
        return _escalated(a)
    if a.open_idless:
        if not (a.fleet and a.bot):
            ap.error("--open-idless needs --fleet and --bot")
        return _open_idless(a)
    if a.by_assignment:
        return _by_assignment(a)
    if a.workstreams:
        if not a.fleet:
            ap.error("--workstreams needs --fleet")
        if a.or_empty and not os.path.exists(os.path.join(a.root, "state", "plane", "plane.db")):
            # The WRITER's first verb on a host whose plane has not been created
            # yet — the first emission creates it, under this same root, so the
            # writer trusts the root exactly as far as its own emit will: an
            # existing directory renders the empty registry, anything else refuses.
            if os.path.isdir(a.root):
                print(json.dumps(_readers().EMPTY_REGISTRY, separators=(",", ":"), sort_keys=True))
                return 0
            print(f"plane-lookup: {a.root} is not a directory — unreachable, not empty", file=sys.stderr)
            return 3

        def fn(pr, conn):
            print(json.dumps(pr.workstream_registry(conn, a.fleet, lease_days=a.lease_days, or_empty=a.or_empty),
                             separators=(",", ":"), sort_keys=True))
            return 0
        return _with_plane(a.root, fn)
    if a.events or a.escalation:
        if not a.fleet:
            ap.error("--events / --escalation need --fleet")
        if a.escalation and not a.since:
            ap.error("--escalation needs --since <instant>")

        def fn(pr, conn):
            if a.escalation:
                for (bot, ev), at in sorted(pr.escalation(conn, a.fleet, a.since,
                                                          event_type=a.type).items()):
                    print(f"{bot} {ev} {at}")
            else:
                for row in pr.fleet_events(conn, a.fleet, since=a.since, bot=a.bot, event_type=a.type):
                    print(json.dumps(pr.public(row), separators=(",", ":")))
            return 0
        return _with_plane(a.root, fn)
    if not a.task_id:
        ap.error("--task-id is required (or --open-idless / --escalated)")
    if a.all_open:
        return _all_open(a)
    want = _assignee_key(a.assignee)

    def fn(pr, conn):
        rows = conn.execute(SQL, (f"dispatch-log:{a.task_id}",)).fetchall()
        for wi, asg, msg, alias in rows:
            if want:
                # Fail CLOSED: an assignee the registry cannot name is not a match.
                if _assignee_key(alias) != want:
                    continue
            print(f"{wi} {asg} {msg or ''}".rstrip())
            return 0
        print(f"plane-lookup: no plane row for dispatch-log:{a.task_id}"
              f"{' / ' + a.assignee if a.assignee else ''} — not found (legacy fallback applies)",
              file=sys.stderr)
        return 0
    return _with_plane(a.root, fn)


if __name__ == "__main__":
    sys.exit(main())
