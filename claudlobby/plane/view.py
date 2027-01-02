"""This computer's local reads — `claudlobby plane view` (design walk 2026-08-28).

A read-only daemon over the plane db. It answers JSON reads on `/api/*` and
`/healthz` and serves no page: every screen belongs to the website. Rulings it
implements (the Phase-4 walk + its gauntlet):

* **Strictly read-only, structurally**: every connection opens `mode=ro` with
  `PRAGMA query_only`; the app exposes no non-GET route (pinned). The db path
  is a PURE join — never `db.db_path()`, whose mkdir side effect made the
  read-only daemon write `state/plane/` on a cold root and 500 on an
  unwritable one (gauntlet round, probed).
* **Panel states are SERVER-side facts** (§16: never render zero when the
  source is absent): every endpoint returns ``{state, provenance,
  remediation?, data?}``. State tokens and the directory-at-path
  classification come from `source_state` — the decided-once module — so a
  directory where the db belongs reads ABSENT, never a chmod misdirection
  (the first version re-decided this and got it backwards; pinned now).
* **Story-first channel**: /api/channel returns CONVERSATION THREADS — a
  dispatch, its delivery states, its reports, and its task closure grouped by
  work item OR reply chain, with the chain PROMOTED to any member's work item
  (a reply that omits the id must not split the story — gauntlet, probed both
  directions). The server also stamps the SEMANTIC facts (`delivered`,
  `terminal`, per-tx `activated`) from queries.py's one-definition constants,
  so no client re-derives vocabulary — a client's own copy already
  disagreed live (last-terminal vs the reducer's first-terminal).
* **SSE**: /api/stream pushes ledger rows past a cursor. A connect WITHOUT a
  cursor starts at HEAD (the stream is a refresh trigger, not the source of
  truth — cursor-less connects used to replay the entire ledger, measured at
  108s per viewer per reconnect at estate scale), and reconnects resume from
  the `Last-Event-ID` the browser sends. One pump per connection at operator
  scale; a shared fan-out pump is a scale-time upgrade, not claimed here.

FastAPI/uvicorn live in the OPTIONAL `[plane-ui]` extra (§14 degrade rule) —
this module import-guards them so the core ledger never needs them.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from ..claude_signin import signed_out
from ..context import resolve_paths
from ..finished_tasks import PAGE as FINISHED_PAGE, list_finished, shortened
from ..git_projects import merge_scope, parse_merge_target
from ..planned_restart import held_message_ids
from ..waiting_messages import message_ids as waiting_message_ids
from .health import staged_summary
from ..paths import Paths, load_lib_module, tmux_socket_for_bot
from ..standalone.resources import PackageResources
from ..task_state import TASK_EMITTER, TaskStateError, read_tasks
from ..report_payload import decode_report_body
from ..message_payload import MESSAGE_EMITTER
from ..task_queries import TaskQueryError, read_instructions, task_board_candidates, task_board_candidate_pages
from ..task_questions import waiting_questions
from .question_reads import answered_by, room_answers, task_questions, waiting_answer_fields
from ..task_permissions import (
    EMITTER as PERMISSION_EMITTER, WAITING_SCAN, asks_for_open_work, list_task_permissions, list_waiting_permissions,
    read_task_requests)
from ..task_recheck import digest_message_id

try:  # §14: the optional local reads degrade without disabling the core ledger
    from fastapi import FastAPI, Request
    from starlette.concurrency import run_in_threadpool
    from fastapi.responses import JSONResponse, StreamingResponse
except ImportError as _exc:  # pragma: no cover - exercised via CLI refusal
    FastAPI = None  # type: ignore[assignment]
    _IMPORT_ERROR = _exc
else:
    _IMPORT_ERROR = None

from ..stop_record import deliberate_stop
from ..stop_request import on_record as stop_on_record
from ..turn_marks import turn_marks
from ..source_state import (
    SOURCE_ABSENT,
    SOURCE_OK,
    SOURCE_UNREADABLE,
    probe_source,
)
from .ids import ID_PATTERNS
from .daemon import probe_daemon, socket_path
from .emit_api import CaptureConfigError, capture_mode, load_capture_config
from .goals_read import goal_of, open_goals
from .identity import provisional_actors
from .ingest import CONSTRUCT_TABLES
from .owner_access import AccessUnavailable
from .owner_source import SourceUnavailable, source_host_uid
from .spool import oldest_spooled_at, scan_spool
from .ingest import now_iso as _now_iso
from .inventory import crews, fleet_of, qualified, qualified_labels
from .mission_read import NOT_TOLD, missions, team_checkers
from .inventory import short_alias as _short
from .registry_read import shown_fleet_names
from .presence import STALE_AFTER_S, _parse_iso, derive_presence, presence_counts
from .sampler import PaneSampler, discover_bot_dirs
from .queries import (
    ACTIVATION_TX_EVENTS,
    DELIVERY_STATUS_SQL,
    ATTENTION_ARMS,
    ATTENTION_ARMS_SQL,
    HUMAN_ARMS,
    LATEST_HEARTBEAT_SQL,
    NUDGE_STATE_SQL,
    STALE_TASK_RED_S,
    TERMINAL_TASK_EVENTS,
    OPEN_ASSIGNMENTS_AT_SQL, attention_arms_params, fleet_alias_range,
    fleet_range_params, not_sentinel_sql,
)

_CHANNEL_LIMIT_MAX = 500
_CHANNEL_LINEAGE_HOPS = 32
_CHANNEL_LINEAGE_ANCESTORS = 1000
_CHANNEL_LINEAGE_BATCH = 400
_CHANNEL_LINEAGE_INCOMPLETE = frozenset({
    "missing_parent", "lookup_limit", "hop_limit", "cycle", "invalid_parent"})

# "[BOTCOMMAND] erlich | task | <words> | repo:x | task:t-..." -> "<words>":
# the leading framing AND the trailing ` | key:value` envelope fields are
# carrier structure, not prose (gauntlet: the client-side strip leaked the
# tail on the two most common real message shapes). The verbatim body stays
# in the payload as evidence; `body_words` is the derived render form.
# Each pattern has one way to match a text and the tail is read from its end, so a
# text takes time in step with its length: nothing limits a title when it is written.
_FRAME_RE = re.compile(r"^\[BOT(?:COMMAND|REPORT)\]\s*(?:[^|\s][^|\n]*)?\|\s*(?:[^|\s][^|\n]*)?\|\s*")
_TAIL_FIELD_RE = re.compile(r"\s*[A-Za-z_][A-Za-z0-9_-]*:[^\n]*")


def body_words(text: str | None) -> str | None:
    if not text:
        return text
    out = _FRAME_RE.sub("", text)
    end = len(out)
    while (bar := out.rfind("|", 0, end)) >= 0 and _TAIL_FIELD_RE.fullmatch(out[bar + 1:end].rstrip()):
        end = bar
    return out[:end].strip() or text


def _qualified(alias: str | None) -> str | None:
    """A bot reads `fleet/name` (inventory.qualified — the ONE spelling a
    twin, a cross-fleet name and an all-fleets card share); anything
    without a fleet keeps the view's own short form (`human:chris` ->
    `chris`, which inventory's short rule does not strip)."""
    return qualified(alias) if alias and fleet_of(alias) else _short(alias)


class UnknownFleet(Exception):
    """`?fleet=` named a fleet this plane holds no identity for while it
    holds others. The plane's own rule (plane-lookup: a fleet with no
    identity REFUSES — a wrong name is not "nothing recorded"), applied to
    the view: a typed `unknown` state naming the fleets held, never a
    healthy empty room. The grid and presence routes also know a fleet
    from the sampler's panes (a fleet on disk before its first row)."""


def _fleet_scope(conn: sqlite3.Connection, fleet: str | None) -> str | None:
    """Normalize a route's `fleet` axis ONCE for every per-fleet route: no
    fleet, an empty string or `all` is the host-wide read (None); a named
    fleet must exist on the plane or the route answers `unknown`."""
    if not fleet or fleet == "all":
        return None
    if conn.execute("SELECT 1 FROM identity_registry WHERE kind = 'fleet'"
                    " AND alias = ?", (fleet,)).fetchone() is None:
        held = [r[1] for r in conn.execute(_FLEET_ROWS_SQL)]
        if held:
            raise UnknownFleet(
                f"no fleet '{fleet}' on this plane — it holds: " + ", ".join(held))
        # a plane holding NO fleet yet is not a wrong name: the routes'
        # own idle states carry the staged-activation remedy
    return fleet


_FLEET_ROWS_SQL = (
    "SELECT uid, alias, first_seen, last_seen FROM identity_registry"
    f" WHERE kind = 'fleet' AND {not_sentinel_sql()}"
    " ORDER BY alias")


def _fleet_actors(conn: sqlite3.Connection) -> dict[str, list]:
    """fleet -> its actor rows (uid, alias, provisional): ONE registry scan
    bucketed by inventory.fleet_of, the Python spelling of the fleet axis.
    The fleets door and the overview both ask "which actors belong to
    fleet X" through here, never through a per-fleet LIKE."""
    by_fleet: dict[str, list] = {}
    for r in conn.execute("SELECT uid, alias, provisional FROM identity_registry"
                          " WHERE kind = 'actor'"):
        f = fleet_of(r["alias"])
        if f is not None:
            by_fleet.setdefault(f, []).append(r)
    return by_fleet


def _fetch_fleets(conn: sqlite3.Connection, actors: dict | None = None) -> dict:
    """The host's fleets, from the registry's fleet identities — NEVER
    from the roster rail's last-seen window (U1): that read is LIMIT 200
    newest-first over every participant, so on a host whose bots and
    humans out-chatter a quiet fleet the fleet drops out of the window and
    its tab with it. `_`-prefixed scope sentinels (the `_host` fleet the
    host probe emits under) are not fleets. `bots` is every actor of the
    fleet the plane knows, and `provisional` how many of those are still
    unconfirmed by a registry scan: a mistyped dispatch target mints a
    provisional actor (tombstoned by the next scan), and the count says
    "10 bots, 1 unconfirmed" rather than absorbing the mint into a tenth
    bot — while a fleet that never keyframed (no scan yet) still shows the
    bots it evidently has, all of them unconfirmed. `default` is the fleet whose ROOM moved
    most recently (a communication sent BY the fleet or TO it — the room
    axis, deliberately not the identity's `last_seen`, which every emission
    under the fleet advances, heartbeats included, so a silent fleet with a
    chatty keepalive would win the tab); ties and silence broken
    alphabetically; it is the tab a first visit opens when the viewer has
    never picked one."""
    actors = actors if actors is not None else _fleet_actors(conn)
    names = shown_fleet_names(conn)
    fleets = []
    # fetched whole: each fleet runs two more queries (#1905, db.connect_ro)
    for uid, alias, first_seen, last_seen in conn.execute(_FLEET_ROWS_SQL).fetchall():
        rows = actors.get(alias, [])
        arms = conn.execute(
            "SELECT occurred_at FROM communications WHERE fleet_uid = ?"
            " ORDER BY ingest_seq DESC LIMIT 1", (uid,)).fetchall()
        arms += conn.execute(
            "SELECT occurred_at FROM communications WHERE recipient_fleet = ?"
            " ORDER BY ingest_seq DESC LIMIT 1", (alias,)).fetchall()
        fleets.append({
            "alias": alias, "uid": uid, "display_name": names.get(alias), "first_seen": first_seen,
            "last_seen": last_seen,
            "bots": len(rows),
            "provisional": sum(1 for r in rows if r["provisional"]),
            "last_comm_at": max((r[0] for r in arms if r[0]), default=None)})
    # reverse=True keeps the alphabetical order among equal instants
    ranked = sorted(fleets, key=lambda f: f["last_comm_at"] or "", reverse=True)
    return {"fleets": fleets,
            "default": ranked[0]["alias"] if ranked else None}


def _plane_state_dir(root: Path) -> Path:
    return Path(root) / "state" / "plane"


def _db_file(root: Path) -> Path:
    return _plane_state_dir(root) / "plane.db"


def _ro_conn(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=1")
    return conn


def _provenance(root: Path, conn: sqlite3.Connection | None) -> dict:
    prov = {"db": str(_db_file(root)), "checked_at": _now_iso()}
    if conn is not None:
        # ORDER BY … LIMIT 1, never MAX(a),MAX(b): the paired aggregates
        # defeat SQLite's min/max optimization into a full ledger scan — on
        # EVERY envelope and every SSE tick (gauntlet, measured ~1000x).
        row = conn.execute(
            "SELECT ingest_seq, ingested_at FROM ingest_ledger"
            " ORDER BY ingest_seq DESC LIMIT 1"
        ).fetchone()
        prov["last_ingest_seq"] = row["ingest_seq"] if row else None
        prov["last_ingest_at"] = row["ingested_at"] if row else None
    return prov


# Below the connected read's 15-second transport deadline. This bounds active
# SQLite work per envelope, not concurrent requests or Python/OS blocking work.
_QUERY_SECONDS = 10.0
_QUERY_PROGRESS_STEPS = 10_000


# Overview-only, request-local labels. Helpers may contain several statements;
# a null statement is deliberately not an attribution to their internal SQL.
_OVERVIEW_QUERY_PHASES = {
    "query_start": None, "overview": None, "capture_config": None,
    "heartbeat": None, "bot_directories": None, "fleet_actors": None, "missions": None,
    "reader_module": None, "fleets": None, "presence": None,
    "open_assignments": "OPEN_ASSIGNMENTS_AT_SQL", "task_summary": None,
    "newest_report": "_NEWEST_REPORT_SQL", "reports_since": "_REPORTS_SINCE_SQL",
    "newest_ack": None, "post_ack_report_rows": None, "post_ack_reduce": None,
    "provenance": None, "host_samples": None, "recorder_state": None,
}
_QUERY_DIAGNOSTIC_MS_MAX = 86_400_000
_QUERY_DIAGNOSTIC_WORK_MAX = 1_000_000


def _safe_query_diagnostic(value):
    """Copy only finite, static timeout metadata through owner sanitization."""
    keys = {"version", "phase", "statement", "elapsed_ms", "phase_elapsed_ms",
            "progress_callbacks"}
    if type(value) is not dict or set(value) != keys:
        return None
    if type(value["version"]) is not int or value["version"] != 1:
        return None
    phase = value["phase"]
    if type(phase) is not str or phase not in _OVERVIEW_QUERY_PHASES:
        return None
    statement = value["statement"]
    expected = _OVERVIEW_QUERY_PHASES[phase]
    if expected is None:
        if statement is not None:
            return None
    elif type(statement) is not str or statement != expected:
        return None
    for key, maximum in (("elapsed_ms", _QUERY_DIAGNOSTIC_MS_MAX),
                         ("phase_elapsed_ms", _QUERY_DIAGNOSTIC_MS_MAX),
                         ("progress_callbacks", _QUERY_DIAGNOSTIC_WORK_MAX)):
        if type(value[key]) is not int or not 0 <= value[key] <= maximum:
            return None
    if value["phase_elapsed_ms"] > value["elapsed_ms"]:
        return None
    return {key: value[key] for key in keys}


class _OverviewQueryDiagnostic:
    """One overview's active phase, not SQL tracing or accumulated history."""

    def start(self, started):
        self.started = self.phase_started = started
        self.phase = "query_start"
        self.progress_callbacks = 0
        self.expiration = None

    def run(self, phase, fn):
        if type(phase) is not str or phase not in _OVERVIEW_QUERY_PHASES:
            raise ValueError("unsupported overview query phase")
        previous = self.phase
        self.phase, self.phase_started = phase, time.monotonic()
        try:
            return fn()
        finally:
            # Freeze at the first budget check, before exception unwinding.
            # A handled non-timeout error must not leave a stale helper label.
            if self.expiration is None:
                self.phase, self.phase_started = previous, time.monotonic()

    def expire(self, now):
        if self.expiration is None:
            self.expiration = (self.phase, self.phase_started, now)

    def progress(self):
        self.progress_callbacks = min(self.progress_callbacks + 1,
                                      _QUERY_DIAGNOSTIC_WORK_MAX)

    def snapshot(self):
        phase, phase_started, now = (self.expiration if self.expiration is not None
                                     else (self.phase, self.phase_started, time.monotonic()))
        def milliseconds(start):
            seconds = now - start
            if not math.isfinite(seconds):
                return _QUERY_DIAGNOSTIC_MS_MAX
            return int(min(_QUERY_DIAGNOSTIC_MS_MAX / 1000, max(0, seconds)) * 1000)
        elapsed = milliseconds(self.started)
        return _safe_query_diagnostic({
            "version": 1, "phase": phase,
            "statement": _OVERVIEW_QUERY_PHASES[phase],
            "elapsed_ms": elapsed,
            "phase_elapsed_ms": min(elapsed, milliseconds(phase_started)),
            "progress_callbacks": self.progress_callbacks,
        })


def _envelope(root: Path, fn, *, admit_connection=None, snapshot=False,
              diagnostic=None):
    """Run `fn(conn)` -> data under the panel-state contract. Classification
    of the pre-connect shape comes from source_state.probe_source — the
    decided-once rule — then sqlite/OS errors classify UNREADABLE. EMPTY
    data is ok-with-empty: legitimately-idle is the reader's word, never the
    server inventing zeros (§16)."""
    db = _db_file(root)

    def fail(state: str, remediation: str) -> dict:
        return {"state": state,
                "provenance": {"db": str(db), "checked_at": _now_iso()},
                "remediation": remediation}

    probe = probe_source(db)
    if probe.state == SOURCE_ABSENT:
        return fail(SOURCE_ABSENT,
                    "no plane db yet — it appears on the first armed emission"
                    " (or `claudlobby plane emit`); check PLANE_EMIT_ENABLED for"
                    " the fleet")
    if probe.state == SOURCE_UNREADABLE:
        return fail(SOURCE_UNREADABLE,
                    "db exists but cannot be opened — check permissions;"
                    " `claudlobby plane doctor`")
    started = time.monotonic()
    deadline = started + _QUERY_SECONDS
    if diagnostic is not None:
        diagnostic.start(started)
    expired = False

    def progress():
        nonlocal expired
        if not expired:
            now = time.monotonic()
            expired = now >= deadline
            if expired and diagnostic is not None:
                diagnostic.expire(now)
        return int(expired)

    def sqlite_progress():
        if diagnostic is not None:
            diagnostic.progress()
        return progress()

    def read_provenance():
        if progress():
            raise sqlite3.OperationalError("interrupted")
        result = _provenance(root, conn)
        if progress():
            raise sqlite3.OperationalError("interrupted")
        return result

    def provenance():
        return (diagnostic.run("provenance", read_provenance)
                if diagnostic is not None else read_provenance())

    try:
        conn = _ro_conn(db)
    except (sqlite3.Error, OSError) as exc:
        return fail(SOURCE_UNREADABLE,
                    f"db cannot be opened: {exc} — `claudlobby plane doctor`")
    try:
        # Admission, query and provenance share one explicit read snapshot.
        if admit_connection is not None or snapshot:
            conn.execute("BEGIN")
            if admit_connection is not None:
                admit_connection(conn)
        # Admission owns and clears its own progress handler. Install ours
        # afterward, retaining one deadline for the body and provenance SQL.
        conn.set_progress_handler(sqlite_progress, _QUERY_PROGRESS_STEPS)
        if progress():
            raise sqlite3.OperationalError("interrupted")
        try:
            data = (diagnostic.run("overview", lambda: fn(conn))
                    if diagnostic is not None else fn(conn))
            return {"state": SOURCE_OK, "provenance": provenance(),
                    "data": data}
        except TaskDetailError as exc:
            return {"state": exc.state, "provenance": provenance(),
                    "remediation": exc.remediation}
        except UnknownFleet as exc:
            return {"state": "unknown", "provenance": provenance(),
                    "remediation": str(exc)}
    except (sqlite3.Error, OSError, TaskStateError) as exc:
        if expired:
            result = {**fail(SOURCE_UNREADABLE,
                            "query timed out — retry this read"),
                      "reason": "query_timeout"}
            if diagnostic is not None:
                result["query_diagnostic"] = diagnostic.snapshot()
            return result
        return fail(SOURCE_UNREADABLE,
                    f"query failed: {exc} — schema drift? run"
                    " `claudlobby plane doctor`")
    finally:
        conn.set_progress_handler(None, 0)
        conn.close()


_channel_names_cache: tuple[float, dict] | None = None


def _channel_names(root: Path) -> dict:
    """Operator map state/plane/channels.json: raw carrier address -> human
    name. mtime-cached (was re-read+parsed per request); a malformed file is
    DISCLOSED via a `_malformed` marker key, never silently an empty map —
    absent and broken have different remedies (gauntlet, structural lens).
    Follow-up (filed): compose the known half from fleet.yaml bindings."""
    global _channel_names_cache
    p = _plane_state_dir(root) / "channels.json"
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return {}
    if _channel_names_cache and _channel_names_cache[0] == mtime:
        return _channel_names_cache[1]
    try:
        loaded = json.loads(p.read_text())
        names = loaded if isinstance(loaded, dict) else {"_malformed": True}
    except (ValueError, RecursionError):  # bytes that are no text, no JSON, or JSON nested past Python's limit
        names = {"_malformed": True}
    except OSError:
        return {}
    _channel_names_cache = (mtime, names)
    return names


# --------------------------------------------------------------------------
# Surface queries (all read-only; semantics from queries.py, never re-derived)
# --------------------------------------------------------------------------

_TERMINAL_SET = frozenset(TERMINAL_TASK_EVENTS)
_ACTIVATION_SET = frozenset(ACTIVATION_TX_EVENTS)

# chunk P (#1501): the RECEIVER's delivery verdict rendered in plain language —
# the honest replacement for reading the sender's `pane_submitted` as
# "delivered". The status is derived ONCE in queries.DELIVERY_STATUS_SQL (the
# receiver's `received` proof joined against the sender's body hash); this only
# names it. TRUNCATED is loud and quantified; a message with no verdict (None —
# nothing was submitted to a pane) shows no delivery line at all.
_DELIVERY_PHRASE = {
    "delivered": "Delivered",
    "unconfirmed": "sent, not yet confirmed",
    "altered": "ARRIVED ALTERED",
}
# A message held while its recipient restarts for an update (planned_restart).
HELD_PHRASE = "Waiting — teammate restarting"
# A message whose sender asked that it waits (message send --when-idle).
WAITS_PHRASE = "Waiting — until it is free"


def _delivery_phrase(row: dict) -> str | None:
    status = row.get("delivery")
    if status is None:
        return None
    if status == "truncated":
        # fold F1: the shortfall is against what was SENT on the wire, not the
        # raw body — the JOIN now returns wire_bytes as the reference size.
        short = (row.get("wire_bytes") or 0) - (row.get("received_bytes") or 0)
        return f"ARRIVED SHORT by {short} bytes"
    return _DELIVERY_PHRASE.get(status, status)


def _digest_state(delivery: str | None, tx: list) -> str:
    """Whether a recheck's digest was sent. Only a recorded failure is `not_sent`; a send with no proof either way is
    `unknown`, never failed."""
    if delivery:
        return "sent"
    return "not_sent" if tx and tx[-1]["event"] == "failed" else "unknown"


def _channel_lineage(conn, comms):
    """Close recent reply ancestry with indexed metadata, never historic bodies.

    The caller owns one read snapshot including provenance/source admission.
    Budgets bound point lookups and every displayed path; incomplete or
    contradictory chains retain conversation IDs but cannot inherit a task.
    Counts describe this bounded window, never the size of historical data.
    """
    metadata = {}

    def fetch(ids):
        for start in range(0, len(ids), _CHANNEL_LINEAGE_BATCH):
            batch = ids[start:start + _CHANNEL_LINEAGE_BATCH]
            rows = conn.execute(
                "SELECT c.msg_id,c.reply_to_msg_id,c.work_item_id,c.host_uid,c.fleet_uid,"
                " s.parent_uid AS sender_fleet_uid,r.parent_uid AS recipient_fleet_uid"
                " FROM communications c LEFT JOIN identity_registry s"
                " ON s.uid=c.sender_uid AND s.kind='actor'"
                " LEFT JOIN identity_registry r ON r.uid=c.recipient_uid AND r.kind='actor'"
                " WHERE c.msg_id IN (" + ",".join("?" * len(batch)) + ")", batch).fetchall()
            metadata.update((mid, None) for mid in batch)
            metadata.update((row["msg_id"], dict(row)) for row in rows)

    fetch([c["msg_id"] for c in comms])
    looked_up = 0
    frontier = set(metadata)
    for _ in range(_CHANNEL_LINEAGE_HOPS):
        parents = sorted({metadata[mid]["reply_to_msg_id"] for mid in frontier
                          if metadata[mid] and metadata[mid]["reply_to_msg_id"]
                          and metadata[mid]["reply_to_msg_id"] not in metadata})
        batch = parents[:_CHANNEL_LINEAGE_ANCESTORS - looked_up]
        if not batch:
            break
        fetch(batch)
        looked_up += len(batch)  # Missing IDs also spend the lookup budget.
        frontier = set(batch)

    groups = {}
    root_of = {}
    for communication in comms:
        mid = communication["msg_id"]
        visited, candidates, fleets, hosts = set(), set(), set(), set()
        reason = None
        for hop in range(_CHANNEL_LINEAGE_HOPS + 1):
            if mid in visited:
                reason = "cycle"
                break
            visited.add(mid)
            row = metadata.get(mid)
            if row is None:
                # Every ID within the hop bound was looked up unless the
                # ancestor budget ran out first.
                reason = "missing_parent" if mid in metadata else "lookup_limit"
                break
            hosts.add(row["host_uid"])
            # Emitting fleet is routing metadata, not a conversation participant.
            fleets.update(value for value in (row["sender_fleet_uid"],
                                              row["recipient_fleet_uid"]) if value)
            if row["work_item_id"]:
                candidates.add(row["work_item_id"])
            parent = row["reply_to_msg_id"]
            if not parent:
                break
            if not re.fullmatch(ID_PATTERNS["msg"], parent):
                reason = "invalid_parent"
                break
            if hop == _CHANNEL_LINEAGE_HOPS:
                reason = "hop_limit"
                break
            mid = parent
        if len(hosts) != 1 or None in hosts:
            reason = "foreign_source"
        # Complete chains share their exact root. Incomplete paths cannot
        # retarget a sibling through an arbitrary/cyclic root choice.
        root = mid if reason is None or reason == "missing_parent" else communication["msg_id"]
        root_of[communication["msg_id"]] = root
        group = groups.setdefault(root, {"tasks": set(), "fleets": set(), "hosts": set(), "reason": None})
        group["tasks"].update(candidates)
        group["fleets"].update(fleets)
        group["hosts"].update(hosts)
        if reason:
            group["reason"] = reason

    task_ids = sorted({task for group in groups.values() for task in group["tasks"]
                       if re.fullmatch(ID_PATTERNS["work_item"], task)})
    tasks = {}
    for start in range(0, len(task_ids), _CHANNEL_LINEAGE_BATCH):
        batch = task_ids[start:start + _CHANNEL_LINEAGE_BATCH]
        rows = conn.execute("SELECT w.work_item_id,w.host_uid,w.fleet_uid,f.parent_uid"
            " FROM work_items w JOIN identity_registry f ON f.uid=w.fleet_uid AND f.kind='fleet'"
            " WHERE w.work_item_id IN (" + ",".join("?" * len(batch)) + ")", batch).fetchall()
        tasks.update((row["work_item_id"], dict(row)) for row in rows)
    def owned(task, host, fleets):
        record = tasks.get(task)
        return (record is not None and record["host_uid"] == host
                and record["parent_uid"] == host and record["fleet_uid"] in fleets)

    task_of = {}
    reasons = {}
    for root, group in groups.items():
        reason = group["reason"]
        task = next(iter(group["tasks"])) if len(group["tasks"]) == 1 else None
        if len(group["tasks"]) > 1:
            reason = "conflicting_tasks"
        if len(group["hosts"]) != 1:
            reason = "foreign_source"
        if task and reason is None and not owned(
                task, next(iter(group["hosts"])), group["fleets"]):
            reason = "invalid_task"
        task_of[root] = task if reason is None else None
        group["reason"] = reason
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
    # A message's OWN recorded task is not inherited ancestry: an incomplete
    # chain keeps it (validated against that row alone) but promotes it to
    # no other message. Contradictory or foreign chains still fail closed.
    direct_of = {}
    for mid, root in root_of.items():
        row = metadata[mid]
        if (row["work_item_id"] and groups[root]["reason"] in _CHANNEL_LINEAGE_INCOMPLETE
                and owned(row["work_item_id"], row["host_uid"],
                          {row["sender_fleet_uid"], row["recipient_fleet_uid"]})):
            direct_of[mid] = row["work_item_id"]
    return root_of, task_of, direct_of, {"max_hops": _CHANNEL_LINEAGE_HOPS,
        "max_ancestor_lookups": _CHANNEL_LINEAGE_ANCESTORS,
        "ancestor_lookups": looked_up, "unresolved_threads": sum(reasons.values()), "reasons": reasons}


def _recent_checkins(conn, fleet):
    """Read the CLI's decision records; these are history, not unresolved asks."""
    from ..commands.checkins import collect_checkins

    limit = 10
    rows = []
    unavailable = False
    selected = [fleet] if fleet else [r["alias"] for r in conn.execute(_FLEET_ROWS_SQL)]
    for name in selected:
        try:
            for row in collect_checkins(conn, name, since=None, bot=None, last=False, limit=limit + 1,
                                        include_dispatches=False):
                rows.append({"checkin_id": row["checkin_id"], "actor_uid": row["actor_uid"],
                    "actor_alias": row["actor"], "actor_short": row["bot"] or row["actor"],
                    "fleet": name, "occurred_at": row["occurred_at"], "ingest_seq": row["ingest_seq"],
                    "action": row["action"], "reason": row["raise"]["reason"],
                    "rationale": row["rationale"], "truncated": row["truncated"]})
        except (ValueError, TypeError, sqlite3.DatabaseError, TaskStateError):
            unavailable = True
    rows.sort(key=lambda r: (_epoch(r["occurred_at"]) or 0, r["ingest_seq"]), reverse=True)
    return {"checkins": rows[:limit], "checkins_state": "unavailable" if unavailable else "ok", "checkins_limit": limit,
            "checkins_truncated": len(rows) > limit}


def _mark_held(channel: dict, held: frozenset[str], phrase: str = HELD_PHRASE) -> dict:
    """The framework delivers a held message once: when its recipient is back from an update, or free."""
    for thread in channel.get("threads", ()) if held else ():
        for message in thread["messages"]:
            if message["msg_id"] in held and message["delivery"] != "delivered":
                message["delivery"], message["delivery_state"] = "unconfirmed", phrase
    return channel


def _with_answered_questions(conn, channel: dict, root) -> dict:
    """Each message names the question it brings a person's answer to, or None, also when that can't be read."""
    messages = [message for thread in channel["threads"] for message in thread["messages"]]
    persons = [message["msg_id"] for message in messages if (message["sender_alias"] or "").startswith("human:")]
    try:
        found = answered_by(conn, persons, root=root, host_uid=source_host_uid(root)) if persons else {}
    except Exception:  # the room is worth more than this
        found = {}
    for message in messages:
        message["answers_question"] = found.get(message["msg_id"])
    return channel


def _with_answers(conn, channel: dict, fleet, root) -> dict:
    """One team's room also has what persons answered there: an answer is a record of its own, not only a message."""
    fleet = _fleet_scope(conn, fleet)
    if fleet is None:
        return channel
    uid = conn.execute("SELECT uid FROM identity_registry WHERE kind='fleet' AND alias=?", (fleet,)).fetchone()
    try:
        host_uid = source_host_uid(root)
    except SourceUnavailable:  # without this computer's own id nothing can be proven
        uid = None
    if uid is None:
        return {**channel, "answers": [], "answers_window": {"limit": 0, "truncated": False, "unread": True}}
    return {**channel, **room_answers(conn, root=root, host_uid=host_uid, fleet=fleet, fleet_uid=uid[0])}


def _fetch_channel(conn: sqlite3.Connection, names: dict, limit: int,
                   fleet: str | None = None, *, report_task: str | None = None) -> dict:
    cols = ("ingest_seq, msg_id, occurred_at, sender_alias,"
            " recipient_alias, recipient_raw, message_class, command_type,"
            " privacy, body, body_bytes, truncated, work_item_id,"
            " assignment_id, reply_to_msg_id, emitter, fleet_uid,"
            " recipient_fleet")
    fleet = _fleet_scope(conn, fleet)
    checkins = _recent_checkins(conn, fleet) if report_task is None else {}
    if report_task is not None:
        # The selected task was admitted by _fetch_task_detail. Reuse channel
        # lineage checks and privacy-aware projection for its indexed reports.
        comms = [dict(r) for r in conn.execute(
            f"SELECT {cols} FROM communications WHERE msg_id IN ("
            "SELECT msg_id FROM communications WHERE work_item_id=?"
            " AND message_class='report' AND emitter=? ORDER BY ingest_seq DESC LIMIT ?)"
            " ORDER BY ingest_seq DESC", (report_task, TASK_EMITTER, limit)).fetchall()]
    elif fleet:
        # Per-team channels are the DEFAULT view (operator ruling 2026-08-29:
        # rooms, not a firehose). A room shows every message that TOUCHES the
        # fleet — sender OR recipient — so a cross-fleet thread stays whole in
        # both rooms (44.6% of this estate's dispatch traffic is cross-fleet;
        # a sender-only predicate halved every such conversation — gauntlet).
        # A UNION of two EQUALITY arms, never `OR recipient_alias LIKE`: the
        # OR forced a full reverse scan (0003 shipped inert against its own
        # query — three reviewers EXPLAIN'd it independently), and LIKE let a
        # fleet named `en_` absorb `eng`'s room. Each arm SEARCHes its index
        # (0003 sender / 0004 recipient_fleet) and early-exits on LIMIT;
        # UNION dedupes the same-fleet-both-arms overlap. Pinned by an
        # EXPLAIN-plan test so the scan cannot silently return.
        comms = [dict(r) for r in conn.execute(
            f"SELECT * FROM (SELECT {cols} FROM communications"
            "  WHERE fleet_uid = (SELECT uid FROM identity_registry"
            "   WHERE kind='fleet' AND alias = ?)"
            "  ORDER BY ingest_seq DESC LIMIT ?)"
            " UNION "
            f"SELECT * FROM (SELECT {cols} FROM communications"
            "  WHERE recipient_fleet = ?"
            "  ORDER BY ingest_seq DESC LIMIT ?)"
            " ORDER BY ingest_seq DESC LIMIT ?",
            (fleet, limit, fleet, limit, limit)).fetchall()]
    else:
        comms = [dict(r) for r in conn.execute(
            f"SELECT {cols} FROM communications"
            " ORDER BY ingest_seq DESC LIMIT ?", (limit,)).fetchall()]
    if not comms:
        return {"threads": [], **checkins}
    # A recheck records one ask per task but sends only its digest, whose result is every ask's (#3596). An ask is known
    # by its body, so a fleet that records no bodies (metadata capture) gets no state, and its page shows no ask line.
    digest_of = {c["msg_id"]: digest for c in comms if c["emitter"] == TASK_EMITTER and c["command_type"] == "query"
                 and (digest := digest_message_id(c["msg_id"], c["body"] or ""))}
    # A digest can be older than this window while the asks that name it are inside.
    msg_ids = sorted({c["msg_id"] for c in comms} | set(digest_of.values()))
    ph = ",".join("?" * len(msg_ids))
    # fold F4: `received` is the RECEIVER's proof, consumed ONLY by the delivery
    # JOIN below (rendered as delivery_state). It must NOT enter the display tx
    # list, or a screen that shows the latest tx would print the raw token
    # "received" as the newest carrier state for every delivered message.
    # Pin the existing key index: planner estimates can otherwise prefer
    # the whole transmission slice. Only per-message chronology is consumed.
    tx_rows = [dict(r) for r in conn.execute(
        f"SELECT msg_id, event, carrier, attempt_no, occurred_at, ingest_seq"
        f" FROM events INDEXED BY idx_events_msg"
        f" WHERE kind='transmission' AND msg_id IN ({ph})"
        f" AND event <> 'received'"
        f" ORDER BY msg_id, ingest_seq", msg_ids).fetchall()]
    tx_by_msg: dict = {}
    for t in tx_rows:
        t["activated"] = t["event"] in _ACTIVATION_SET
        tx_by_msg.setdefault(t["msg_id"], []).append(t)
    # chunk P: the per-message delivery verdict (the receiver's own fact) — one
    # read, keyed by msg_id, from the one definition.
    delivery_by_msg = {r["msg_id"]: dict(r) for r in conn.execute(
        DELIVERY_STATUS_SQL.format(ph=ph), msg_ids).fetchall()}

    # Identity keeps its fleet where it matters (U2): each party's fleet is
    # read off ITS OWN alias (inventory.fleet_of, the one spelling) — never
    # off `fleet_uid`, which is the fleet the row was EMITTED under: a
    # human writing from the data bridge to an eng bot would acquire a
    # fleet, and an eng bot emitting under data would pass as data's own
    # (adversarial lens, both reproduced). A message whose two fleets differ
    # is CROSS-FLEET, and both of its names render fleet-qualified in EVERY
    # room (`eng/erlich -> data/samir`), because inside the data room a bare
    # `erlich` reads as one of data's own. Intra-fleet names stay short in
    # their room; the host-wide read ("all") qualifies every bot through
    # inventory's ONE rule.
    labels = ({} if fleet else qualified_labels(
        a for c in comms for a in (c["sender_alias"], c["recipient_alias"])))
    root_of, wi_of_root, direct_wi, lineage = _channel_lineage(conn, comms)

    threads: dict = {}
    for c in comms:
        r = root_of[c["msg_id"]]
        wi = wi_of_root.get(r) or direct_wi.get(c["msg_id"])
        key = wi or f"chain:{r}"
        t = threads.setdefault(key, {"key": key, "work_item_id": wi,
                                     "messages": []})
        c.pop("fleet_uid", None)   # the emitting fleet: machinery, off the story
        c["sender_fleet"] = fleet_of(c["sender_alias"] or "")
        c["recipient_fleet"] = fleet_of(c["recipient_alias"] or "")
        c["cross_fleet"] = bool(
            c["sender_fleet"] and c["recipient_fleet"]
            and c["sender_fleet"] != c["recipient_fleet"])
        if c["cross_fleet"]:
            c["sender_short"] = _qualified(c["sender_alias"])
            c["recipient_short"] = _qualified(c["recipient_alias"])
        else:
            c["sender_short"] = (labels.get(c["sender_alias"])
                                 or _short(c["sender_alias"]))
            c["recipient_short"] = (labels.get(c["recipient_alias"])
                                    or _short(c["recipient_alias"]))
        if not c["recipient_alias"] and c["recipient_raw"]:
            c["recipient_short"] = names.get(c["recipient_raw"], "Telegram")
        # §11: the raw carrier address is SENSITIVE and the name is resolved
        # server-side — the raw id never rides the wire to a screen.
        c.pop("recipient_raw", None)
        c["body_words"] = body_words(c["body"])
        linked = c["message_class"] == "report" and c["emitter"] == TASK_EMITTER
        # `fleet reports submit` records a bot's typed report to its manager as
        # an ordinary chat. Read it only when it decodes whole; anything else
        # stays the message it was.
        unlinked = (c["message_class"] == "chat" and c["emitter"] == MESSAGE_EMITTER
                    and c["sender_fleet"] is not None)
        decoded = (decode_report_body(c["body"], privacy=c["privacy"],
                                      truncated=bool(c["truncated"]))
                   if linked or unlinked else None)
        if linked or (unlinked and decoded.state == "captured"):
            c["report"] = {"state": decoded.state}
            if decoded.payload is not None:
                report = decoded.payload
                c["body_words"] = report.summary or report.reason
                # Display reported evidence, never infer task or review approval.
                c["report"].update(status=report.status, percent=report.percent,
                                   pr_url=report.pr_url, pr_role=report.pr_role,
                                   artifacts=list(report.artifacts), issues=list(report.issues),
                                   skill=report.skill)
        c["tx"] = tx_by_msg.get(c["msg_id"], [])
        # chunk P: the receiver's verdict for THIS message, story-first.
        _dv = delivery_by_msg.get(c["msg_id"], {})
        c["delivery"] = _dv.get("delivery")
        c["delivery_state"] = _delivery_phrase(_dv)
        if digest := digest_of.get(c["msg_id"]):
            c["recheck"] = {"state": _digest_state(delivery_by_msg.get(digest, {}).get("delivery"),
                                                   tx_by_msg.get(digest, []))}
        t["messages"].append(c)

    wi_ids = [t["work_item_id"] for t in threads.values() if t["work_item_id"]]
    titles: dict = {}
    task_events_by_wi: dict = {}
    if wi_ids:
        ph = ",".join("?" * len(wi_ids))
        titles = {r["work_item_id"]: dict(r) for r in conn.execute(
            "SELECT w.work_item_id,w.title,w.repo,w.fleet_uid,w.host_uid,f.alias AS fleet"
            " FROM work_items w JOIN identity_registry f ON f.uid=w.fleet_uid AND f.kind='fleet'"
            f" WHERE w.work_item_id IN ({ph}) AND f.parent_uid=w.host_uid", wi_ids).fetchall()}
        # Task detail already carries its own bounded canonical history.
        # As above, pin the key lookup while preserving each task's chronology.
        if report_task is None:
            for r in conn.execute(
                f"SELECT work_item_id, assignment_id, event, occurred_at,"
                f" ingest_seq, detail FROM events INDEXED BY idx_events_item WHERE kind='task'"
                f" AND work_item_id IN ({ph}) ORDER BY work_item_id, ingest_seq", wi_ids):
                task_events_by_wi.setdefault(r["work_item_id"], []).append(dict(r))

    out = []
    for t in threads.values():
        t["messages"].sort(key=lambda m: m["ingest_seq"])
        wi = titles.get(t["work_item_id"]) if t["work_item_id"] else None
        t["title"] = body_words((wi or {}).get("title"))
        t["repo"] = (wi or {}).get("repo")
        # Lineage already admitted this task against its host and participant
        # fleets. Its owner is the recorded task fleet, never the emitter/room.
        t["task_link"] = ({"task_id": wi["work_item_id"], "fleet": wi["fleet"],
                           "fleet_uid": wi["fleet_uid"], "host_uid": wi["host_uid"]}
                          if wi else None)
        t["task_events"] = task_events_by_wi.get(t["work_item_id"], [])
        # SEMANTIC stamps from the one-definition constants (queries.py):
        # terminal = FIRST terminal event by ledger order (the monotone
        # reducer's rule — a late terminal never reopens/rewrites);
        # delivered = any activation-class transmission on the thread, or a message whose receipt says so.
        t["terminal"] = next(
            (e["event"] for e in t["task_events"]
             if e["event"] in _TERMINAL_SET), None)
        t["delivered"] = any(
            m["delivery"] == "delivered" or any(x["activated"] for x in m["tx"]) for m in t["messages"])
        # a thread with one cross-fleet message IS a cross-fleet thread —
        # the mark rides the thread, the names ride each message
        t["cross_fleet"] = any(m["cross_fleet"] for m in t["messages"])
        t["latest_seq"] = max(
            [m["ingest_seq"] for m in t["messages"]]
            + [e["ingest_seq"] for e in t["task_events"]])
        out.append(t)
    out.sort(key=lambda t: t["latest_seq"], reverse=True)
    return {"threads": out, "lineage": lineage, **checkins,
            **({"scan_limited": len(comms) == limit} if report_task is not None else {})}


def _stale_tier(arm, now: str) -> str | None:
    """The freshness TIER of a stale_task row (amber → red by age), off the
    arm's OWN `stale_task_at` — the last-activity instant (dispatch, or newest
    progress) the query already stamped, so the tier and the arm cannot read a
    different clock. None when the row is not stale_task; amber below the red
    boundary, red at or past it, so the card reads louder as the held task
    ages. A parse failure degrades to amber (raise soft), never to no-tier."""
    if not arm or not arm["stale_task"]:
        return None
    since = _parse_iso(arm["stale_task_at"])
    ref = _parse_iso(now)
    if since is None or ref is None:
        return "amber"
    return "red" if (ref - since).total_seconds() >= STALE_TASK_RED_S else "amber"


def _task_issue(issue) -> dict:
    return {"code": issue.code, "task_id": issue.task_id,
            "assignment_id": issue.assignment_id, "event_id": issue.event_id,
            "blocking": issue.blocking}


def _task_event(event, aliases: dict[str, str]) -> dict | None:
    if event is None:
        return None
    return {"event": event.event, "event_id": event.event_id,
            "occurred_at": event.occurred_at, "actor_uid": event.actor_uid,
            "actor_alias": aliases.get(event.actor_uid),
            "assignment_id": event.assignment_id}


def _task_assignment(assignment, aliases: dict[str, str], labels: dict[str, str]) -> dict:
    alias = aliases.get(assignment.assignee_uid)
    return {"assignment_id": assignment.assignment_id, "state": assignment.state,
            "assignee_uid": assignment.assignee_uid, "assignee_alias": alias,
            "assignee_short": labels.get(alias) or _short(alias) or assignment.assignee_uid,
            "assigned_by_uid": assignment.assigned_by_uid,
            "assigned_by_alias": aliases.get(assignment.assigned_by_uid),
            "expected_by": assignment.expected_by, "occurred_at": assignment.occurred_at,
            "dispatch_message_id": assignment.dispatch_message_id,
            "terminal_event": _task_event(assignment.terminal_event, aliases)}


# Presentation caps apply AFTER the canonical reducer establishes state. Never
# feed a truncated event history into admission or lifecycle reduction.
_TASK_DETAIL_HISTORY = 500
_TASK_DETAIL_ASSIGNMENTS = 100
_TASK_DETAIL_ASSIGNMENT_HISTORY = 100
_TASK_DETAIL_ISSUES = 100
_TASK_DETAIL_BYTES = 2 * 1024 * 1024
_TASK_DETAIL_REPORTS = 8


class TaskDetailError(Exception):
    def __init__(self, state, remediation):
        self.state, self.remediation = state, remediation
        super().__init__(remediation)


def _detail_window(rows, limit):
    return {"total": len(rows), "shown": min(len(rows), limit),
            "limit": limit, "truncated": len(rows) > limit}


# Public detail projection is deliberate: new reducer/Fact fields must never
# expand the browser response implicitly. Raw event detail remains recorded data.
_DETAIL_TASK_FIELDS = ("task_id", "fleet_uid", "title", "body", "repo", "project_key",
                       "workstream_id", "created_by_uid", "occurred_at", "state")
_DETAIL_ASSIGNMENT_FIELDS = ("assignment_id", "task_id", "assignee_uid", "assigned_by_uid",
                             "expected_by", "dispatch_message_id", "occurred_at", "state")
_DETAIL_EVENT_FIELDS = ("event_id", "task_id", "assignment_id", "event", "actor_uid",
                       "occurred_at", "detail", "deadline", "successor_id")


def _detail_event(event, aliases):
    if event is None:
        return None
    alias = aliases.get(event.actor_uid)
    return {**{key: getattr(event, key) for key in _DETAIL_EVENT_FIELDS},
            "actor_alias": alias, "actor_short": _short(alias) or event.actor_uid}


def _detail_assignment(assignment, aliases):
    result = {key: getattr(assignment, key) for key in _DETAIL_ASSIGNMENT_FIELDS}
    assignee, assigner = aliases.get(assignment.assignee_uid), aliases.get(assignment.assigned_by_uid)
    result.update(assignee_alias=assignee, assignee_short=_short(assignee) or assignment.assignee_uid,
        assigned_by_alias=assigner, assigned_by_short=_short(assigner) or assignment.assigned_by_uid,
        terminal_event=_detail_event(assignment.terminal_event, aliases),
        history=[_detail_event(e, aliases) for e in assignment.history[-_TASK_DETAIL_ASSIGNMENT_HISTORY:]],
        history_window=_detail_window(assignment.history, _TASK_DETAIL_ASSIGNMENT_HISTORY),
        brief=None)  # _add_briefs has the texts, once everything else has its room
    return result


def _task_attention_reasons(arm, escalation):
    return (["escalated"] if escalation else []) + [
        name for name, _s, _a, _w in ATTENTION_ARMS
        if name != "escalated" and arm and arm[name]]


def _without_refused_tries(conn, arms: dict, assignments, waiting) -> dict:
    """The arms of these assignments, by ID. While instructions wait until their bot is free, a try that was refused typed
    nothing and the next one follows by itself: that is no failed send."""
    tried = [one for one in assignments if waiting and one.assignment_id in arms and arms[one.assignment_id]["send_failed"]]
    told = read_instructions(conn, tried, waiting) if tried else {}
    return arms | {aid: {**arms[aid], "send_failed": 0} for aid, one in told.items() if one.state == "waits"}


def _detail_attention(conn, task, asked, waiting=frozenset()):
    # ``asked`` are the task's waiting questions, oldest first, from the full canonical reduction: one
    # still counts when its event is outside the display.
    escalation = next(iter(asked), None)
    arm = None
    if task.open and task.current_assignment and not task.blockers:
        arm = conn.execute(ATTENTION_ARMS_SQL + " AND a.assignment_id=?",
            (*attention_arms_params(_now_iso()), task.current_assignment.assignment_id)).fetchone()
        if arm:
            arm, = _without_refused_tries(conn, {arm["assignment_id"]: arm}, [task.current_assignment], waiting).values()
    reasons = _task_attention_reasons(arm, escalation)
    lead = reasons[0] if reasons and reasons[0] in HUMAN_ARMS else None
    return {"attention": bool(reasons) or bool(task.blockers), "attention_reason": reasons,
            "attention_since": escalation.occurred_at if escalation else arm[reasons[0] + "_at"] if reasons else None,
            "attention_question": escalation.question if escalation else arm[lead + "_question"] if lead else None,
            "attention_by": escalation.by if escalation else arm[lead + "_by"] if lead else None,
            "attention_act_reason": arm[lead + "_reason"] if lead and not escalation else None}


def _permission_attention(conn, root, task, requests=None):
    """Discovery only: decisions and authority remain in the permission owner. A request nobody can approve
    any more waits for nobody. An ended task never opens again, so nothing on it can. ``requests`` is what
    ``read_task_requests`` read for a page of tasks, by host and team."""
    if task.terminal_event is not None:
        return 0, False
    try:
        items, truncated = list_task_permissions(conn, task.task_id, root=root,
            host_uid=task.host_uid, fleet_uid=task.fleet_uid, task=task,
            requests=(requests or {}).get((task.host_uid, task.fleet_uid)))
        pending = sum(item["state"] == "pending" and item["open"] for item in items)
        incomplete = truncated or any(item["state"] == "unavailable" for item in items)
    except (TaskQueryError, TaskStateError):
        pending, incomplete = 0, True
    return pending, incomplete


def _add_permission_attention(conn, root, task, card, requests=None):
    pending, incomplete = _permission_attention(conn, root, task, requests)
    card["permission_pending"] = pending
    card["permission_incomplete"] = incomplete
    if pending:
        card["attention_reason"].append("permission_pending")
    if incomplete:
        card["attention_reason"].append("permission_unavailable")
    card["attention"] = card["attention"] or bool(pending) or incomplete


def _add_briefs(conn, data, told):
    """What each bot is asked to do: the text of the message that brings it the assignment. The newest come first. One
    that would take the answer past its limit is left at None, like one whose text isn't on record whole."""
    task = data["task"]
    rows = [row for row in (task["current_assignment"], *reversed(task["assignments"])) if row]
    messages = sorted({one.message_id for one in told.values() if one.message_id})
    texts = dict(conn.execute(f"SELECT msg_id, body FROM communications WHERE msg_id IN ({','.join('?' * len(messages))})"
                              " AND fleet_uid=? AND work_item_id=? AND truncated=0",
                              (*messages, task["fleet_uid"], task["task_id"])).fetchall())
    room = _TASK_DETAIL_BYTES - len(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    for row in rows:
        text = body_words(texts.get(told[row["assignment_id"]].message_id))
        size = len(json.dumps(text, ensure_ascii=False).encode("utf-8"))
        if size <= room:
            row["brief"], room = text, room - size


def _fetch_task_detail(conn, task_id, fleet, names=None, *, root):
    """One opaque ID, one recorded fleet UID, one canonical read projection.

    Task bodies are stored work-item content; missing content is not invented
    from a communication preview. Linked reports get a separate bounded read;
    other conversation remains the channel's recent window. No mutations.
    """
    if not re.fullmatch(ID_PATTERNS["work_item"], task_id):
        raise TaskDetailError("invalid", "A canonical task ID is required.")
    if not isinstance(fleet, str) or not fleet or fleet == "all" or len(fleet) > 240:
        raise TaskDetailError("unknown", "Select the task's recorded team to read its detail.")
    _fleet_scope(conn, fleet)
    row = conn.execute("SELECT w.fleet_uid FROM work_items w JOIN identity_registry i"
                       " ON i.uid=w.fleet_uid AND i.kind='fleet'"
                       " WHERE w.work_item_id=? AND i.alias=?", (task_id, fleet)).fetchone()
    if row is None:
        raise TaskDetailError("not_found", "No canonical task record exists in this team for this ID.")
    # The shipped selected-ID reducer preserves legacy siblings and malformed
    # cross-links required to interpret this task, without reading the board.
    snapshot = read_tasks(conn, fleet_uid=row[0], task_ids=(task_id,))
    task = snapshot.get(task_id)
    if task is None:
        raise TaskDetailError("not_found", "No canonical task record exists in this team for this ID.")
    assignments = task.assignments[-_TASK_DETAIL_ASSIGNMENTS:]
    history = task.history[-_TASK_DETAIL_HISTORY:]
    # Include actors from every displayed event and both terminal projections,
    # including a current assignment outside the assignment display window.
    displayed_assignments = [*assignments]
    if task.current_assignment and task.current_assignment not in displayed_assignments:
        displayed_assignments.append(task.current_assignment)
    events = [*history, task.terminal_event]
    actors = {task.created_by_uid}
    for assignment in displayed_assignments:
        actors.update((assignment.assignee_uid, assignment.assigned_by_uid))
        events.extend(assignment.history[-_TASK_DETAIL_ASSIGNMENT_HISTORY:])
        events.append(assignment.terminal_event)
    actors.update(event.actor_uid for event in events if event and event.actor_uid)
    actors = sorted(uid for uid in actors if uid)
    aliases = {}
    # Match the board reader's batches; assignment histories can exceed SQLite's
    # variable limit even though each visible history is individually capped.
    for start in range(0, len(actors), 400):
        batch = actors[start:start + 400]
        aliases.update(conn.execute("SELECT uid, alias FROM identity_registry WHERE uid IN ("
            + ",".join("?" * len(batch)) + ")", batch).fetchall())
    result = {key: getattr(task, key) for key in _DETAIL_TASK_FIELDS}
    result["goal"] = goal_of(conn, task.fleet_uid, task.workstream_id)
    result.update(fleet=fleet, created_by_alias=aliases.get(task.created_by_uid),
        resolved=not task.blockers,
        current_assignment=_detail_assignment(task.current_assignment, aliases) if task.current_assignment else None,
        assignments=[_detail_assignment(a, aliases) for a in assignments],
        history=[_detail_event(e, aliases) for e in history],
        terminal_event=_detail_event(task.terminal_event, aliases),
        issues=[_task_issue(i) for i in task.issues[:_TASK_DETAIL_ISSUES]],
        display_ids=list(task.display_ids[:_TASK_DETAIL_ISSUES]),
        history_window=_detail_window(task.history, _TASK_DETAIL_HISTORY),
        assignments_window=_detail_window(task.assignments, _TASK_DETAIL_ASSIGNMENTS),
        issues_window=_detail_window(task.issues, _TASK_DETAIL_ISSUES),
        display_ids_window=_detail_window(task.display_ids, _TASK_DETAIL_ISSUES))
    asked = [item for item in waiting_questions(conn, snapshot, root=root)[0] if item.task_id == task.task_id]
    waiting = waiting_message_ids(root)
    result.update(_detail_attention(conn, task, asked, waiting))
    _add_permission_attention(conn, root, task, result)
    result["delivery"] = None
    told = read_instructions(conn, displayed_assignments, waiting)
    if task.current_assignment:
        now = told[task.current_assignment.assignment_id]
        result["current_assignment"]["instructions_state"] = now.state
        if now.message_id:
            result["delivery"] = {"message_id": now.message_id, "integrity": now.integrity}
    data = {"task": result, "payload_limit_bytes": _TASK_DETAIL_BYTES}
    if len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > _TASK_DETAIL_BYTES:
        raise TaskDetailError("unavailable", "Task detail exceeds this view's size limit; use claudlobby task show for the canonical record.")
    result.update(task_questions(conn, task_id, root=root, host_uid=task.host_uid, fleet=fleet,
                                 fleet_uid=task.fleet_uid, waiting=[item.event_id for item in asked]))
    while result["questions"] and len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > _TASK_DETAIL_BYTES:
        result["questions"].remove(next((row for row in result["questions"] if row["state"] != "waiting"),
                                        result["questions"][0]))
        result["questions_window"]["truncated"] = True
    reports = _fetch_channel(conn, names or {}, _TASK_DETAIL_REPORTS + 1, fleet, report_task=task_id)
    result["report_threads"] = [t for t in reports["threads"] if t["work_item_id"] == task_id]
    result["reports_window"] = {"limit": _TASK_DETAIL_REPORTS,
        "truncated": bool(reports.get("scan_limited") or reports.get("lineage", {}).get("unresolved_threads"))}
    if result["report_threads"]:
        # Admitted messages for one task share one thread, oldest first. Drop
        # whole older messages; reports must never crowd out the task itself.
        thread = result["report_threads"][0]
        while thread["messages"] and (len(thread["messages"]) > _TASK_DETAIL_REPORTS
                or len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > _TASK_DETAIL_BYTES):
            thread["messages"].pop(0)
            result["reports_window"]["truncated"] = True
        if not thread["messages"]:
            result["report_threads"] = []
    if len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > _TASK_DETAIL_BYTES:
        # Even the added envelope can exceed the remaining budget. Absence is
        # explicitly unavailable to clients, never an assertion of no reports.
        del result["report_threads"], result["reports_window"]
    _add_briefs(conn, data, told)
    return data


def _query_tasks(conn: sqlite3.Connection, fleet: str | None = None, *, root: Path,
                 summary_only: bool = False, cursor: str | None = None,
                 _candidate_page=None) -> dict:
    """Recent fleet-owned Tasks, with current-assignment evidence kept separate.

    The work-item query enforces the 200-card cap before any board projection;
    the existing Task reducer then supplies lifecycle for only those IDs. An
    empty slice still audits the selected fleet for orphan task history.
    Summary reads share this selection and canonical reduction, but stop before
    presentation-only aliases, delivery/nudge evidence and card formatting.
    """
    waiting = waiting_message_ids(root)
    own_snapshot = not conn.in_transaction
    if own_snapshot:
        conn.execute("BEGIN")
    try:
        fleet = _fleet_scope(conn, fleet)
        fleet_names = {row[0]: row[1] for row in conn.execute(
            "SELECT uid, alias FROM identity_registry WHERE kind='fleet'")}
        selected_uid = next((uid for uid, name in fleet_names.items() if name == fleet), None)
        if fleet is not None and selected_uid is None:
            if summary_only:
                return {"attention_count": 0, "overdue_count": 0, "truncated": False}
            return {"tasks": [], "attention_count": 0, "issues": [],
                    "issue_count": 0, "issue_limit": 50, "issue_scope": "fleet",
                    "limit": 200, "truncated": False,
                    **({"goals": [], "more_goals": False} if cursor is None else {})}
        try:
            candidates, next_cursor = (_candidate_page if _candidate_page is not None
                                       else task_board_candidates(conn, fleet_uid=selected_uid, cursor=cursor))
        except TaskQueryError as exc:
            raise TaskDetailError("invalid", "Task page no longer matches this host and team; refresh tasks.") from exc
        truncated = next_cursor is not None
        selected = {row[0] for row in candidates}
        reducer_fleets = {row[1] for row in candidates if row[1]}
        if not reducer_fleets and selected_uid:
            reducer_fleets.add(selected_uid)
        if not reducer_fleets and fleet is None:
            reducer_fleets.update(fleet_names)
        snapshots, unreadable = {}, {}
        for uid in reducer_fleets:
            try:
                snapshots[uid] = read_tasks(conn, fleet_uid=uid,
                                            task_ids=tuple(row[0] for row in candidates if row[1] == uid)
                                            if candidates or cursor else None)
            except TaskStateError as exc:  # one team's: its tasks come as unresolved, and an issue names it
                unreadable[uid] = exc
        if unreadable and (fleet is not None or unreadable.keys() == fleet_names.keys()):
            raise next(iter(unreadable.values()))  # the one team asked for, or every team there is
        escalations = {}  # by task, the question that has waited longest
        for snapshot in snapshots.values():
            for item in waiting_questions(conn, snapshot, root=root)[0]:
                escalations.setdefault(item.task_id, item)
        tasks = [task for snapshot in snapshots.values() for task in snapshot.tasks
                 if task.task_id in selected]
        by_id = {task.task_id: task for task in tasks}
        issues = [{"code": "unreadable_team", "fleet": fleet_names.get(uid), "task_id": None,
                   "assignment_id": None, "event_id": None, "blocking": True} for uid in unreadable]
        issues += [issue for snapshot in snapshots.values() for issue in snapshot.issues]
        for task_id, uid in candidates:
            if uid is None or task_id not in by_id:
                issues.append({"code": "unresolved_task", "task_id": task_id,
                               "assignment_id": None, "event_id": None, "blocking": True})
        current = {task.current_assignment.assignment_id: task
                   for task in tasks if task.open and task.current_assignment and not task.blockers}
        ids = list(current)
        arms = {}
        if ids:
            ph = ",".join("?" * len(ids))
            now = _now_iso()
            arms = {row["assignment_id"]: row for row in conn.execute(
                ATTENTION_ARMS_SQL + f" AND a.assignment_id IN ({ph})",
                (*attention_arms_params(now), *ids))}
            arms = _without_refused_tries(conn, arms, [task.current_assignment for task in current.values()], waiting)
        # Only a candidate filter: raw events never establish permission state.
        # Batch once so tasks without requests do not repeat canonical reduction.
        permission_tasks = set()
        permission_fleets = sorted(reducer_fleets)
        if selected and permission_fleets:
            # 0014 seeks only permission requests, including when none exist.
            # Historical helper reads retain their available index; raw events
            # remain candidates, never authority for permission decisions.
            schema = conn.execute("PRAGMA user_version").fetchone()[0]
            permission_index = (" INDEXED BY idx_events_permission_requests" if schema >= 14
                                else " INDEXED BY idx_events_fleet_system" if schema >= 9 else "")
            permission_tasks = {tuple(row) for row in conn.execute(
                "SELECT DISTINCT host_uid, fleet_uid, json_extract(detail, '$.task_id') "
                "FROM events" + permission_index + " WHERE kind='system' AND emitter=? AND fleet_uid IN ("
                + ",".join("?" * len(permission_fleets)) + ") "
                "AND event='permission_requested' AND detail_truncated=0 "
                "AND CASE WHEN json_valid(detail) "
                "THEN json_extract(detail, '$.task_id') END IN ("
                + ",".join("?" * len(selected)) + ")",
                (PERMISSION_EMITTER, *permission_fleets, *selected))}
        # One read of the records for each team on the page, not one for each task. An ended task needs none.
        asking = {}
        for task in tasks:
            if task.terminal_event is None and (task.host_uid, task.fleet_uid, task.task_id) in permission_tasks:
                asking.setdefault((task.host_uid, task.fleet_uid), []).append(task.task_id)
        requests = {(host, uid): read_task_requests(conn, ids_, host_uid=host, fleet_uid=uid)
                    for (host, uid), ids_ in asking.items()}
        if summary_only:
            attention = overdue = 0
            for task_id, _uid in candidates:
                task = by_id.get(task_id)
                if task is None:
                    attention += 1
                    continue
                assignment = task.current_assignment if task.open else None
                arm = arms.get(assignment.assignment_id if assignment else None)
                reasons = _task_attention_reasons(arm, escalations.get(task_id))
                pending, incomplete = (0, False)
                if (task.host_uid, task.fleet_uid, task.task_id) in permission_tasks:
                    pending, incomplete = _permission_attention(conn, root, task, requests)
                attention += bool(reasons) or bool(task.blockers) or bool(pending) or incomplete
                overdue += "overdue" in reasons
            return {"attention_count": attention, "overdue_count": overdue,
                    "truncated": truncated}
        actor_ids = {task.created_by_uid for task in tasks}
        actor_ids.update(event.actor_uid for task in tasks for event in task.history
                         if event.actor_uid)
        actor_ids.update(uid for task in tasks for assignment in task.assignments
                         for uid in (assignment.assignee_uid, assignment.assigned_by_uid))
        aliases = {}
        actor_ids = sorted(actor_ids)
        for start in range(0, len(actor_ids), 400):
            batch = actor_ids[start:start + 400]
            aliases.update(conn.execute(
                "SELECT uid, alias FROM identity_registry WHERE uid IN ("
                + ",".join("?" * len(batch)) + ")", batch).fetchall())
        labels = ({} if fleet else qualified_labels(
            aliases.get(task.current_assignment.assignee_uid)
            for task in tasks if task.current_assignment))
        nudges = {}
        instructions = {}
        if ids:
            nudges = {row["assignment_id"]: row for row in conn.execute(
                NUDGE_STATE_SQL + f" AND a.assignment_id IN ({ph})", ids)}
            instructions = read_instructions(conn, [task.current_assignment for task in current.values()], waiting)
        cards = []
        for task_id, _uid in candidates:
            task = by_id.get(task_id)
            if task is None:
                cards.append({"task_id": task_id, "state": None, "resolved": False,
                              "issues": [{"code": "unresolved_task", "blocking": True}],
                              "attention": True, "attention_reason": [],
                              "current_assignment": None})
                continue
            assignment = task.current_assignment if task.open else None
            aid = assignment.assignment_id if assignment else None
            arm = arms.get(aid)
            escalation = escalations.get(task_id)
            reasons = _task_attention_reasons(arm, escalation)
            lead = reasons[0] if reasons and reasons[0] in HUMAN_ARMS else None
            nudge = nudges.get(aid)
            told = instructions.get(aid)
            message_id = told.message_id if told else assignment.dispatch_message_id if assignment else None
            card = {
                "task_id": task.task_id, "fleet_uid": task.fleet_uid,
                "fleet": fleet_names.get(task.fleet_uid), "title": body_words(task.title),
                "state": task.state, "created_at": task.occurred_at,
                "created_by_uid": task.created_by_uid,
                "created_by_alias": aliases.get(task.created_by_uid),
                "repo": task.repo, "project_key": task.project_key,
                "workstream_id": task.workstream_id,
                "current_assignment": ({**_task_assignment(assignment, aliases, labels),
                                        "dispatch_message_id": message_id,
                                        "instructions_state": told.state if told else None}
                                       if assignment else None),
                "assignment_count": len(task.assignments),
                "assignment_history": [_task_assignment(a, aliases, labels)
                                       for a in task.assignments[-5:]],
                "last_event": _task_event(max(task.history, key=lambda e: e.ingest_seq)
                                          if task.history else None, aliases),
                "terminal_event": _task_event(task.terminal_event, aliases),
                "issues": [_task_issue(issue) for issue in task.issues],
                "resolved": not task.blockers,
                "delivery": ({"message_id": message_id,
                              "integrity": told.integrity if told else None}
                             if message_id else None),
                "attention": bool(reasons) or bool(task.blockers),
                "attention_reason": reasons,
                "attention_since": (escalation.occurred_at if escalation else
                                    arm[reasons[0] + "_at"] if reasons else None),
                "attention_question": (escalation.question if escalation else
                                       arm[f"{lead}_question"] if lead else None),
                "attention_by": (escalation.by if escalation else
                                 arm[f"{lead}_by"] if lead else None),
                "attention_act_reason": arm[f"{lead}_reason"] if lead and not escalation else None,
                "stale_tier": _stale_tier(arm, now) if arm else None,
                "nudged_at": nudge["nudged_at"] if nudge else None,
                "nudged_by": nudge["nudged_by"] if nudge else None,
            }
            if (task.host_uid, task.fleet_uid, task.task_id) in permission_tasks:
                _add_permission_attention(conn, root, task, card, requests)
            cards.append(card)
        rendered_issues = [(_task_issue(issue) if not isinstance(issue, dict) else issue)
                           for issue in issues]
        return {"tasks": cards, "attention_count": sum(bool(card["attention"]) for card in cards),
                "issues": rendered_issues[:50], "issue_count": len(rendered_issues),
                "issue_limit": 50, "issues_truncated": len(rendered_issues) > 50,
                "issue_scope": "displayed_tasks" if candidates else "fleet",
                "limit": 200, "truncated": truncated,
                **(open_goals(conn, selected_uid) if selected_uid and cursor is None else {}),
                "task_page": {"version": 1, "cursor": cursor, "next_cursor": next_cursor}}
    finally:
        if own_snapshot:
            conn.rollback()


def _fetch_tasks(conn: sqlite3.Connection, fleet: str | None = None, *, root: Path,
                 cursor: str | None = None) -> dict:
    return _query_tasks(conn, fleet, root=root, cursor=cursor)


def _fetch_task_summary(conn: sqlite3.Connection, fleet: str | None = None, *, root: Path,
                        _candidate_page=None) -> dict:
    return _query_tasks(conn, fleet, root=root, summary_only=True,
                        _candidate_page=_candidate_page)


#: Rows ``/api/waiting`` answers; ``more`` says there are others.
_WAITING_LIMIT = 100
#: The longest title and question such a row shows, in characters. Nothing limits a title when it is written, and a
#: row stays until somebody answers, so one long text must not keep the whole list from arriving.
_WAITING_TITLE, _WAITING_QUESTION = 300, 2000
#: Every task a bot ever raised to a person, with its team: candidates only, the reducer says which still wait.
_RAISED_TASKS_SQL = (
    "SELECT DISTINCT w.fleet_uid, w.work_item_id FROM events e"
    " LEFT JOIN assignments a ON e.work_item_id IS NULL AND a.assignment_id = e.assignment_id"
    " JOIN work_items w ON w.work_item_id = COALESCE(e.work_item_id, a.work_item_id)"
    " WHERE e.kind = 'task' AND e.event = 'escalated'")


def _team_waiting(conn: sqlite3.Connection, uid: str, alias: str, raised: set, *, root: Path,
                  host_uid: str | None) -> tuple[list[dict], bool, bool]:
    """One team's part of ``_fetch_waiting``: its rows, whether it has others, and whether some that wait may
    be missing because they could not be read."""
    if host_uid is None:
        requests, more, missed = (), False, True
    else:  # all it can find: they come newest first, and a cut here would drop the ones that waited longest
        requests, more, missed = list_waiting_permissions(
            conn, root=root, host_uid=host_uid, fleet_uid=uid, limit=WAITING_SCAN)
    wanted = raised | {permission.task_id for permission, _ in requests}
    if not wanted:
        return [], more, missed
    try:
        snapshot = read_tasks(conn, fleet_uid=uid, task_ids=wanted)
    except (TaskStateError, TaskQueryError):  # a record of this team that nobody can read; the others still answer
        return [], more, True

    def row(kind, task, asked_at, asked_by_uid, **extra):
        return {"kind": kind, "fleet": alias, "fleet_uid": uid, "task_id": task.task_id,
                "task_title": shortened(task.title, _WAITING_TITLE), "asked_at": asked_at,
                "asked_by_uid": asked_by_uid, **extra}

    # A task has no state while it is unfinished and its history does not add up. What it asked may still wait.
    missed = missed or any(task.state is None for task in snapshot.tasks)
    rows = []
    for permission, asked_at in requests:
        task, scope = snapshot.get(permission.task_id), permission.scope
        if task is None:
            missed = True
        elif asks_for_open_work(task, permission):
            merge = parse_merge_target(scope.target)
            project, branch, _ = merge if merge and scope == merge_scope(*merge) else (None, None, None)
            rows.append(row(scope.action, task, asked_at, permission.requester.uid,
                            permission_id=permission.permission_id, target=scope.target, project=project, branch=branch))
    asked, unread = waiting_questions(conn, snapshot, root=root)
    missed = missed or bool(unread)
    for item in asked:
        rows.append(row("question", snapshot.get(item.task_id), item.occurred_at, item.actor_uid,
                        event_id=item.event_id, unread=item.event_id in unread,
                        question=shortened(item.question, _WAITING_QUESTION)))
    return rows, more, missed


def _fetch_waiting(conn: sqlite3.Connection, fleet: str | None = None, *, root: Path) -> dict:
    """What waits for a person's answer in one team or in all of them, oldest first: the requests of
    ``task permission list`` and the raised questions of ``inbox``.

    The board shows the newest 200 tasks and says only that something waits; this goes by the requests and
    the raises themselves, so an old one stays on the list. A request whose task has ended, or has gone to
    somebody else since, is left out: it can no longer be approved. A team that could not be read in full is
    named in ``unread``: an empty list means "nothing waits" only when ``unread`` is empty and ``more`` false.
    """
    fleet = _fleet_scope(conn, fleet)
    try:
        host_uid = source_host_uid(root)
    except SourceUnavailable:  # without this computer's own id no request can be proven
        host_uid = None
    raised: dict[str, set] = {}
    for uid, task_id in conn.execute(_RAISED_TASKS_SQL):
        raised.setdefault(uid, set()).add(task_id)
    rows, more, unread = [], False, []
    for uid, alias, *_ in conn.execute(_FLEET_ROWS_SQL).fetchall():
        if fleet is not None and alias != fleet:
            continue
        found, cut, missed = _team_waiting(conn, uid, alias, raised.get(uid, set()), root=root, host_uid=host_uid)
        rows += found
        more = more or cut
        if missed:
            unread.append(alias)
    rows.sort(key=lambda item: (_epoch(item["asked_at"]) or 0, item["task_id"]))
    more = more or len(rows) > _WAITING_LIMIT
    rows = rows[:_WAITING_LIMIT]
    names = dict(conn.execute(
        "SELECT uid, alias FROM identity_registry WHERE uid IN (SELECT value FROM json_each(?))",
        (json.dumps([item["asked_by_uid"] for item in rows]),)).fetchall())
    for item in rows:
        item["asked_by_alias"] = names.get(item["asked_by_uid"])
    waiting_answer_fields(conn, root, rows)
    return {"waiting": rows, "more": more, "unread": unread, "limit": _WAITING_LIMIT}


def _fetch_finished(conn: sqlite3.Connection, since: str | None, state: str, fleet: str | None = None,
                    cursor: str | None = None, *, checkers=dict) -> dict:
    """What one team or all of them finished at or after ``since``, newest first (``finished_tasks``)."""
    fleet = _fleet_scope(conn, fleet)
    fleets = {uid: alias for uid, alias, *_ in conn.execute(_FLEET_ROWS_SQL) if fleet is None or alias == fleet}
    try:
        page = list_finished(conn, fleets=fleets, since=since, state=state, cursor=cursor, checkers=checkers)
    except TaskQueryError as exc:
        raise TaskDetailError("invalid", str(exc)) from exc
    return {"finished": list(page.items), "since": since, "state": state, "more": page.next_cursor is not None,
            "next_cursor": page.next_cursor, "unread": list(page.unread), "limit": FINISHED_PAGE}


# The rail renders PARTICIPANTS. The 2b registry scan mints an identity
# for every entity it keyframes — 200+ library items, projects, the host,
# the vault, and a bot_instance twin per actor — and an unfiltered read
# flooded the fleet rail with all of them (operator-flagged: "it used to
# only have bots!"). Entity identities belong to the registry surfaces
# (chunk B), not the roster.
_RAIL_KINDS = ("fleet", "actor")   # humans resolve as actors


def _fetch_identities(conn: sqlite3.Connection,
                      fleet: str | None = None) -> dict:
    ph = ",".join("?" * len(_RAIL_KINDS))
    scope, params = "", list(_RAIL_KINDS)
    fleet = _fleet_scope(conn, fleet)
    if fleet:
        # the room's participants (U1): the fleet itself, its bots, and every
        # human — a human is a participant of every room (the operator talks
        # to both fleets and belongs to neither)
        scope = (" AND ((kind = 'fleet' AND alias = ?)"
                 f"  OR (kind = 'actor' AND ({fleet_alias_range()}"
                 "   OR alias LIKE 'human:%')))")
        params += [fleet, *fleet_range_params(fleet)]
    rows = []
    for r in conn.execute(
        "SELECT uid, kind, alias, provisional, first_seen, last_seen"
        f" FROM identity_registry WHERE kind IN ({ph})"
        f" AND {not_sentinel_sql()}"
        f"{scope} ORDER BY last_seen DESC LIMIT 200", params):
        row = dict(r)
        row["short"] = _short(row["alias"])
        # WHICH FLEET a rail row belongs to, stamped here (fold F5): a fleet
        # identity is its own fleet, a bot reads it off its alias through
        # inventory.fleet_of — the ONE Python spelling of the axis — and a
        # human is `null`, belonging to every room and no fleet. A screen
        # groups the roster on this; one had a third spelling of the rule
        # (splitting on the FIRST `/` where fleet_of takes the LAST), which
        # a fleet name containing a slash would have split differently.
        row["fleet"] = (row["alias"] if row["kind"] == "fleet"
                        else fleet_of(row["alias"]))
        # a human actor is legitimately-provisional (never in a roster to
        # confirm) — do NOT badge it as an unconfirmed suspect
        if row["alias"].startswith("human:"):
            row["provisional"] = 0
        rows.append(row)
    if not fleet:
        # the host-wide rail: twins across fleets read `fleet/name`
        labels = qualified_labels(r["alias"] for r in rows if r["kind"] == "actor")
        for row in rows:
            row["short"] = labels.get(row["alias"]) or row["short"]
    return {"identities": rows}


# FTS markers: snippet() must not hand the client pre-built markup (every
# body is bot-authored text that the client escapes wholesale), so matches
# are bracketed with markers the client swaps for <mark> AFTER escaping the
# whole string. The markers are PER-REQUEST RANDOM (control byte + hex —
# untouched by esc()), bound as snippet() parameters and shipped in the
# payload: a bot-authored body cannot predict them, so a literal \x01 in a
# message can never forge a highlight (gauntlet, probed — fixed markers
# could).


def _fts_query(q: str) -> str:
    """User text -> safe FTS5 query: each whitespace token double-quoted
    (implicit AND). Kills advanced MATCH syntax deliberately — an unbalanced
    quote or stray NEAR( from a human search must never read as a syntax
    ERROR (which the envelope would misclassify as source trouble). Control
    bytes are stripped FIRST: a NUL terminates the bound string mid-quote,
    defeating the quoting into exactly that misclassification (the 8th
    hostile shape — gauntlet, probed)."""
    q = "".join(c if c >= " " else " " for c in q)
    toks = [t.replace('"', '""') for t in q.split()]
    return " ".join(f'"{t}"' for t in toks)


def _room_filter(fleet: str) -> tuple[str, list]:
    """The room axis — sender fleet OR recipient fleet — as a filter clause.
    Search uses this post-MATCH form (FTS drives the query, so the OR is a
    cheap filter); the CHANNEL must keep its UNION-of-equality-arms form
    (0004's measured lesson) — an axis change (e.g. a third arm) visits
    both sites."""
    return (" (fleet_uid = (SELECT uid FROM identity_registry"
            "  WHERE kind='fleet' AND alias = ?)"
            "  OR recipient_fleet = ?)"), [fleet, fleet]


def _fetch_search(conn: sqlite3.Connection, q: str, fleet: str | None,
                  limit: int) -> dict:
    fleet = _fleet_scope(conn, fleet)
    # §11 completeness clause: search must STATE what it cannot see — both
    # halves of the spec's wording, "redacted OR TRUNCATED". body IS NULL =
    # no words at all (metadata capture / body-less send); truncated = the
    # words were CUT at the capture cap, so a term past the cap is
    # unfindable while the row still looks searchable (external review,
    # probed with a term at byte 16390). TWO count queries, each predicate
    # in its own WHERE — never FILTER aggregates: SQLite cannot use a
    # partial index whose predicate lives only inside a FILTER, so the
    # combined form scanned every room row past all four partials
    # (external round 2, measured 43ms -> 1ms at 500k). Pinned by an
    # index-USAGE EXPLAIN test, not mere index existence.
    def _completeness_count(pred: str) -> int:
        sql = f"SELECT COUNT(*) FROM communications WHERE {pred}"
        params: list = []
        if fleet:
            clause, params = _room_filter(fleet)
            sql += " AND" + clause
        return conn.execute(sql, params).fetchone()[0]

    unsearchable = _completeness_count("body IS NULL")
    partially_indexed = _completeness_count(
        "truncated = 1 AND body IS NOT NULL")

    out = {"query": q, "unsearchable": unsearchable,
           "partially_indexed": partially_indexed}
    match = _fts_query(q)
    if not match:
        return {**out, "results": []}
    mopen = "\x01" + secrets.token_hex(4) + "\x01"
    mclose = "\x02" + secrets.token_hex(4) + "\x02"
    sql = (
        "SELECT c.ingest_seq, c.msg_id, c.occurred_at, c.sender_alias,"
        " c.recipient_alias, c.message_class, c.work_item_id,"
        " snippet(comms_fts, 0, ?, ?, ' … ', 12) AS snip"
        " FROM comms_fts JOIN communications c"
        "   ON c.ingest_seq = comms_fts.rowid"
        " WHERE comms_fts MATCH ?")
    params: list = [mopen, mclose, match]
    if fleet:
        # Unqualified columns bind to `c` unambiguously — comms_fts declares
        # only `body` (measured; the earlier .replace() qualification was
        # probed fragile against substring column names — round 2).
        clause, extra = _room_filter(fleet)
        sql += " AND" + clause
        params.extend(extra)
    # ORDER BY the FTS rowid, never c.ingest_seq: identical order by
    # construction (rowid IS ingest_seq under 0005), but the rowid form
    # rides FTS5's internal index and early-exits on LIMIT where the column
    # form temp-B-tree-sorts every match (measured 123ms -> 0.2ms at 100k
    # rows — gauntlet). Pinned by an EXPLAIN test.
    sql += " ORDER BY comms_fts.rowid DESC LIMIT ?"
    params.append(limit)
    rows = [dict(r) for r in conn.execute(sql, params)]
    # the host-wide read qualifies twins (U2b) — a hit attributed to `one`
    # on a two-fleet host names nobody
    labels = ({} if fleet else qualified_labels(
        a for r in rows for a in (r["sender_alias"], r["recipient_alias"])))
    for row in rows:
        sa, ra = row.pop("sender_alias"), row.pop("recipient_alias")
        row["sender_short"] = labels.get(sa) or _short(sa)
        row["recipient_short"] = labels.get(ra) or _short(ra)
    return {**out, "results": rows,
            "marker_open": mopen, "marker_close": mclose}


def _fetch_trust(conn: sqlite3.Connection, root: Path) -> dict:
    """The trust/gaps surface (§16 F8): what the plane can and cannot see —
    refused events (quarantine, with reasons), not-yet-ingested (spool),
    per-door emitter freshness, per-fleet capture policy + last activity,
    unconfirmed identities. The panel that keeps an empty board honest."""
    # Gaps = events that ARRIVED and were refused. Quarantine entries carry
    # a .reason sidecar; sample the newest few verbatim.
    # Quarantine: LISTABILITY probed via source_state.probe_dir (the
    # decided-once rule) — an unreadable dir must never read as
    # quarantined=0 (the false all-clear this panel exists to kill;
    # macOS glob swallows PermissionError silently — probed). Entries are
    # guarded per-file: the daemon mutates this dir concurrently, and one
    # reaped-between-glob-and-stat entry must not take down the whole
    # panel (probed TOCTOU); a directory named *.json is not an event.
    quarantined, reasons = 0, []
    # Same shared door as the spool count (scan_spool — external rounds 3+4:
    # enumeration-atomic, state-bearing, one definition across surfaces).
    qscan = scan_spool(root)
    quarantine_state = qscan.quarantine_state
    if quarantine_state == "ok":
        entries = _quarantined_entries(qscan)  # the ONE count (shared w/ header)
        quarantined = len(entries)
        for _, f in entries[:5]:
            sidecar = f.with_name(f.name + ".reason")
            try:
                # the door writes reason + newline — strip for display
                reason = sidecar.read_text(encoding="utf-8", errors="replace")[:300].strip()
            except OSError:
                reason = "(no reason recorded)"
            reasons.append({"event": f.name, "reason": reason})
    spool, spool_oldest, spool_state = _spool_pending(root)

    # Per-door freshness: every emitter ever seen, across EVERY envelope-
    # bearing table — the roster is ingest.py's _CONSTRUCT_TABLE registry
    # (+ events), never a hand-list (the first version hand-listed three of
    # five tables and a door whose only activity was workstream opens read
    # as NEVER FIRED — the exact misread this panel exists to prevent;
    # gauntlet, all three reviewers). Freshness is keyed on ingest_seq —
    # the schema's ordering authority — never MAX(occurred_at): emitter
    # clocks skew (the RTC-less Pi future-stamps at every boot, and one
    # future timestamp would shadow real freshness forever), and mixed-
    # offset ISO strings compare lexically wrong (probed). Aggregates are
    # pushed into each arm so the outer GROUP BY sees per-table rollups,
    # not every row (measured 735ms -> 470ms at 505k rows, unindexed).
    tables = ["events", *sorted(set(CONSTRUCT_TABLES.values()))]
    arms = " UNION ALL ".join(
        f"SELECT emitter, MAX(ingest_seq) AS seq, COUNT(*) AS n"
        f" FROM {t} GROUP BY emitter" for t in tables)
    emitters = [dict(r) for r in conn.execute(
        f"SELECT emitter, MAX(seq) AS last_seq, SUM(n) AS events"
        f" FROM ({arms}) GROUP BY emitter ORDER BY last_seq DESC")]
    for e in emitters:
        row = conn.execute(
            "SELECT ingested_at FROM ingest_ledger WHERE ingest_seq = ?",
            (e.pop("last_seq"),)).fetchone()
        e["last_at"] = row["ingested_at"] if row else None

    # Per-fleet: capture policy (the words-vs-metadata knob) + last comm.
    # A fleet with a policy but no rows is a DORMANT emitter — unarmed or
    # never fired; the difference is compose-side and disclosed as such.
    try:
        capture = load_capture_config(root)
        capture_state = "ok"
    except CaptureConfigError:
        capture, capture_state = {}, "malformed"
    # Liveness keyed on ingest_seq -> LEDGER time, the same rule the emitter
    # panel already followed — MAX(occurred_at) trusts producer clocks, and
    # one 2099-dated row from a skewed producer pinned a fleet at "0s ago"
    # forever (external review, probed). Producer time is not shown here;
    # if it ever is, it must be labeled producer-reported/untrusted.
    fleets = [dict(r) for r in conn.execute(
        "SELECT i.alias AS fleet, MAX(c.ingest_seq) AS last_seq,"
        " COUNT(c.msg_id) AS comms"
        " FROM identity_registry i"
        " LEFT JOIN communications c ON c.fleet_uid = i.uid"
        " WHERE i.kind='fleet' GROUP BY i.alias")]
    for f in fleets:
        seq = f.pop("last_seq")
        row = conn.execute(
            "SELECT ingested_at FROM ingest_ledger WHERE ingest_seq = ?",
            (seq,)).fetchone() if seq is not None else None
        f["last_comm_at"] = row["ingested_at"] if row else None
    seen = {f["fleet"] for f in fleets}
    for f in fleets:
        f["capture"] = capture_mode(capture, f["fleet"])  # the ONE rule
    for alias, mode in sorted(capture.items()):
        if alias != "*" and alias not in seen:
            fleets.append({"fleet": alias, "last_comm_at": None, "comms": 0,
                           "capture": mode,
                           "note": "policy declared, no events ever —"
                                   " dormant (unarmed or never fired)"})

    provisional = conn.execute(
        "SELECT COUNT(*) FROM identity_registry WHERE provisional = 1"
    ).fetchone()[0]
    return {
        "quarantined": quarantined,
        "quarantine_state": quarantine_state,
        "quarantine_reasons": reasons,
        "staged": staged_summary(root),
        "spool_pending": spool,
        "spool_oldest_at": spool_oldest,
        "spool_state": spool_state,
        "emitters": emitters,
        "fleets": fleets,
        "capture_config": capture_state,
        "provisional_identities": provisional,
        "provisional_actor_suspects": len(provisional_actors(conn)),
    }


def _spool_pending(root: Path) -> tuple[int, str | None, str]:
    """(pending count, oldest spooled_at, source state). Doctor's definition —
    NON-recursive *.json in the spool dir (the first version rglob'd, which
    counted quarantine + sidecars + inflight claims — gauntlet).
    spool_dir()/spool_entries() are not callable here — they mkdir, and this
    daemon is read-only — so the DEFINITION is replicated with this note as
    the drift guard. The state is probed, never inferred from an empty glob:
    an unreadable spool (or spool PARENT — external review's blocker) must
    surface as 'unreadable', because the numeric zero is a lie there and a
    green zero from a tree the reader cannot reach is the false all-clear
    this whole panel exists to kill. ABSENT stays a legitimate zero — the
    spool dir is created lazily on first spooled event."""
    # THE spool definition — spool.scan_spool, shared with plane status and
    # plane doctor so the three surfaces can never disagree about the same
    # tree (external round 4: doctor printed a green zero for the exact
    # spool this panel called unreadable). State-bearing and enumeration-
    # atomic (scan_dir inside); the count is withheld unless readable.
    sc = scan_spool(root)
    if sc.spool_state == "unreadable":
        return 0, None, "unreadable"
    return len(sc.pending), oldest_spooled_at(sc.pending), "ok"


# --------------------------------------------------------------------------
# Presence inputs — shared by /api/presence and /api/overview (U3), so the
# strip's per-fleet verdicts are the SAME derivation the presence panel
# shows, never a second copy of its scoping.
# --------------------------------------------------------------------------

def _stale_after_s() -> float:
    # the staleness horizon is keepalive's active window (a separate
    # process, so an env knob is the only carrier) — coupled, not a twin
    # literal; default matches the keepalive default
    try:
        return float(os.environ.get("KEEPALIVE_ACTIVE_WINDOW_S",
                                    STALE_AFTER_S))
    except ValueError:
        return STALE_AFTER_S


def _live_panes(sampler) -> tuple[list, bool]:
    """The sampler's live half: (panes, degraded). It must fail
    INDEPENDENTLY of the recorded half: snapshot() is a pure cache read,
    but a raise or a shape without "panes" must not 500 a panel and take
    the recorded half down with it (probed) — degrade to no live poll,
    disclosed, exactly as the db side does."""
    if not sampler.available:
        return [], False
    try:
        return list(sampler.snapshot().get("panes", [])), False
    except Exception:  # noqa: BLE001 — a read door must not crash
        return [], True


def _bot_records(root: Path, live: list, bot_dirs: dict | None = None) -> dict:
    """What each bot's own folder says beyond its heartbeat, by alias, as
    `derive_presence` takes it: a Claude sign-in that was refused, its turn marks,
    a stop that waits for its step to end, and for a pane the live poll found dead the
    stop door's record, which tells stopped from crashed."""
    if bot_dirs is None:
        bot_dirs = {(fleet, bot): path for fleet, bot, path in discover_bot_dirs(root)}
    out = {f"bot:{fleet}/{bot}": record for (fleet, bot), path in bot_dirs.items()
           if (record := signed_out(path)) is not None}
    found = {}
    for pane in live:
        bot_dir = bot_dirs.get((pane.get("fleet"), pane.get("bot")))
        if pane.get("status") == "down" and bot_dir is not None:
            try:
                label = tmux_socket_for_bot(bot_dir)  # the unit's label by construction
            except ValueError:
                label = ""
            stop = deliberate_stop(bot_dir, label)
            if stop is not None:
                found[f"bot:{pane['fleet']}/{pane['bot']}"] = stop
    marks = {f"bot:{fleet}/{bot}": turn_marks(path) for (fleet, bot), path in bot_dirs.items()}
    stopping = {f"bot:{fleet}/{bot}": stop for (fleet, bot), path in bot_dirs.items()
                if (stop := stop_on_record(root, path)) is not None}
    return {"stops": found, "signed_out": out, "marks": marks, "stopping": stopping}


def _heartbeat_rows(conn: sqlite3.Connection) -> list[dict]:
    return [dict(zip(("alias", "value", "ingested_at"), row))
            for row in conn.execute(LATEST_HEARTBEAT_SQL)]


def _scope_presence(recorded: list, live: list, fleet: str) -> tuple[list, list]:
    """Both halves scoped to ONE fleet (U1): a tab's verdicts and counts
    are the room's, not the host's — and a twin-named bot on the other
    fleet never joins this room's count. Exact on the fleet segment, like
    every SQL arm (queries.fleet_alias_range): a case-variant fleet name
    is a different fleet on the plane, so it is a different room here."""
    prefix = f"bot:{fleet}/"
    return ([r for r in recorded
             if str(r.get("alias") or "").startswith(prefix)],
            [p for p in live if p.get("fleet") == fleet])


# --------------------------------------------------------------------------
# The two-fleet overview strip (U3): one row per fleet, one host row
# --------------------------------------------------------------------------

# the room's newest report: the channel's UNION-of-equality-arms form
# (0003 sender arm / 0004 recipient arm — never an OR, 0004's lesson)
_NEWEST_REPORT_SQL = (
    "SELECT occurred_at FROM ("
    " SELECT * FROM (SELECT occurred_at, ingest_seq FROM communications"
    "  WHERE fleet_uid = ? AND message_class = 'report'"
    "  ORDER BY ingest_seq DESC LIMIT 1)"
    " UNION"
    " SELECT * FROM (SELECT occurred_at, ingest_seq FROM communications"
    "  WHERE recipient_fleet = ? AND message_class = 'report'"
    "  ORDER BY ingest_seq DESC LIMIT 1))"
    " ORDER BY ingest_seq DESC LIMIT 1")
_REPORTS_SINCE_SQL = (
    "SELECT COUNT(*) FROM ("
    " SELECT msg_id FROM communications WHERE fleet_uid = ?"
    "  AND message_class = 'report' AND occurred_at >= ?"
    " UNION"
    " SELECT msg_id FROM communications WHERE recipient_fleet = ?"
    "  AND message_class = 'report' AND occurred_at >= ?)")
_HOST_METRICS = (
    "host.load", "host.mem_available_mb", "host.disk_free_gb",
    "host.thermal_flags", "host.undervoltage", "host.boot_time",
    "host.plane_wal_bytes",
)
_HOST_SAMPLES_SQL = (
    "SELECT metric, value, occurred_at, ingest_seq FROM metric_samples"
    " WHERE subject_uid=? AND metric=? AND subject_kind='host'"
    " ORDER BY ingest_seq DESC LIMIT 1"
)

# The ingest-lag warning threshold, stamped by the API so a JSON
# consumer gets the state and not only the number (structural lens)
_INGEST_LAG_WARN_S = 120


def _plane_readers(paths: Paths):
    """The package's native `plane-readers.py` — the reader brief and
    `fleet reports list` answer through — so the card counts EXACTLY the
    rows the manager's brief lists (`report_rows` + `unacked_rows`, one rule);
    None when the install carries no readable copy (disclosed on the card)."""
    return load_lib_module(paths.lib, "plane-readers.py")


def _host_samples(conn: sqlite3.Connection) -> dict | None:
    """metric -> {value, occurred_at} for the host probe's newest facets;
    None when the probe has never recorded (dormant, or armed on another
    host) — absent is not an empty dashboard."""
    # Jump between subjects through the leading subject_uid index key rather
    # than scanning every retained sample for DISTINCT. Historical subjects
    # absent from today's registry remain included; an empty table yields none.
    subjects = [row[0] for row in conn.execute(
        "WITH RECURSIVE subjects(subject_uid) AS ("
        " SELECT MIN(subject_uid) FROM metric_samples"
        " UNION ALL SELECT (SELECT MIN(subject_uid) FROM metric_samples"
        " WHERE subject_uid > subjects.subject_uid)"
        " FROM subjects WHERE subject_uid IS NOT NULL)"
        " SELECT subject_uid FROM subjects WHERE subject_uid IS NOT NULL")]
    newest = {}
    for subject in subjects:
        for metric in _HOST_METRICS:
            row = conn.execute(_HOST_SAMPLES_SQL, (subject, metric)).fetchone()
            if row is not None and (metric not in newest or row[3] > newest[metric][3]):
                newest[metric] = row
    rows = list(newest.values())
    if not rows:
        return None

    def _val(raw):
        try:
            return json.loads(raw)   # `value` is the JSON the emitter sent
        except (TypeError, ValueError):
            return raw
    return {r[0]: {"value": _val(r[1]), "occurred_at": r[2]} for r in rows}


def _wal_state(samples: dict | None) -> str | None:
    """'over' when the probe's newest WAL size passes the ceiling, 'ok' under
    it, None when there is no usable sample (absent is not ok)."""
    from .wal import WAL_CEILING_BYTES
    v = ((samples or {}).get("host.plane_wal_bytes") or {}).get("value")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return "over" if v > WAL_CEILING_BYTES else "ok"


def _spawn_epoch(bot_dir: Path) -> int | None:
    """Mtime of `<bot_dir>/data/.spawn` — start-bot.sh touches it on EVERY
    start, so it dates the current incarnation of the session — the same
    reading as `dispatch-overdue.py`'s `_spawn_epoch` (a stdlib script every
    consumer shells, so it is mirrored, not imported); None = no such file,
    and the matcher's rule for that is "not an orphan" (the row stays
    overdue), never a guess. Raises OSError when nobody can tell, where
    the script answers None."""
    try:
        return int((bot_dir / "data" / ".spawn").stat().st_mtime)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _overdue_dispatches(conn, pr, doors, fleet: str, bot: str, uids: list, now: int) -> list[int]:
    """When each of the bot's open dispatches was sent that can be an orphan: the watchdog's clock calls it
    overdue (the deadline in force, the expiry cap, the progress grace) and it has a legacy task ID. A task
    given with `task assign` has none: it is in the bot's brief after a restart."""
    return [sent for sent, _due, _late, task_id, _asg, verdict in pr.past_due_rows(
        conn, fleet, bot, now=now, max_age=doors._resolve_max_age(),
        progress_grace=doors._resolve_progress_grace(), entry={"uids": uids})
        if verdict == "overdue" and task_id]


def _epoch(iso: str | None) -> float | None:
    d = _parse_iso(str(iso)) if iso else None   # presence's parser, not an eighth
    return d.timestamp() if d else None


def _fetch_overview(conn: sqlite3.Connection, paths: Paths, live: list,
                    live_poll: str, *, diagnostic=None) -> dict:
    """The strip's rows. Every figure is a PLANE fact through the doors
    that already define it — never a bare zero where a source is absent:

    * `bots` — `_fetch_fleets`'s actor count, with its unconfirmed
      (provisional) part disclosed beside it, never absorbed.
    * `crew` — the bots on record now with their shown names, so a screen that has only the strip can
      name one. `bots` counts more: removed ones, and those only a message named.
    * `mission`, `mission_more`, `takes_bot`, `takes_lead`, `takes_off`, `settings_change`, `projects_change`, `bot_change`,
      `lead_change`, `off_change` — the team's saved mission, whether it takes one more bot or another lead or can lose one,
      and where a change of the team, of a bot, of the team's projects, a bot that joins, another lead or a bot that leaves
      stands (`mission_read.missions`); None where nobody can tell, never "" for that.
    * `presence` — `derive_presence` over the SAME scoped halves the
      presence panel uses; `live_poll` says whether the sampler answered.
    * `open` — the MATCHER's rule, `OPEN_ASSIGNMENTS_AT_SQL` per actor as
      of now: the same count `claudlobby brief --bot`, fleet-pulse and
      `dispatch-overdue.py` show (its sibling closure retires a re-dispatch
      of one task id when a later one completes). ONE definition of open,
      so the strip can never disagree with the watchdog on the same fleet;
      per actor because the query is indexed on the assignee.
    * `open` — assignment axis (work assigned to this fleet's bots), kept
      separate from the work-ownership axis below (`open_scope`).
    * `attention` / `overdue` — tasks this fleet OWNS, through the board's
      shared bounded query and canonical attention/permission definitions.
      Overdue is tasks with the deadline arm; `attention_truncated` discloses
      the same task cap as the board, without building its presentation.
      None + `attention_reason` when this fleet's task records cannot be read.
    * `orphaned` — the watchdog's split (#835): an id'd dispatch that is
      overdue by its clock (so not past the expiry cap, nor within the
      progress grace) and older than the bot's `.spawn` was lost to a
      restart. It needs the
      bot's DIRECTORY, so a fleet with none under the view's root reports
      None + a reason (UNKNOWN is not zero — #1014's rule). So does one
      whose overdue dispatch went to a bot whose folder nobody can open.
    * `newest_report_at` / `reports_24h` — `report`-class communications
      on the room axis (sent by the fleet OR to it).
    * `unacked` — the same axis past the fleet's newest ack (chunk K:
      `fleet reports ack` records a `reports_acked` event; the manager is whoever
      acks, the newest ack of any actor wins); None + a reason when the
      fleet has never acked — no read position is a different fact from a
      backlog, and "everything ever" would be a number nobody asked for.
    * `last_activity_at` — the fleet identity's `last_seen`: LEDGER time,
      advanced by every emission under the fleet (a producer clock would
      let one future-stamped row pin a fleet at "0s ago" forever).
    * `capture` — the recorder's policy through `capture_mode`, the ONE
      rule, as /api/trust reads it.
    The host row is recorder state plus ingest lag, latest samples and the installed version; `totals` is
    those rows summed once for the header — with the disclosures a sum
    swallows (`_totals`)."""
    from datetime import datetime, timedelta, timezone
    phase = diagnostic.run if diagnostic is not None else lambda _name, fn: fn()
    root = paths.root
    now_dt = datetime.now(timezone.utc)
    day_ago = (now_dt - timedelta(hours=24)).isoformat()
    try:
        capture = phase("capture_config", lambda: load_capture_config(root))
        capture_state = "ok"
    except CaptureConfigError:
        capture, capture_state = {}, "malformed"
    recorded = phase("heartbeat", lambda: _heartbeat_rows(conn))
    stale_after = _stale_after_s()
    shut: set = set()
    bot_dirs = phase("bot_directories", lambda: {
        (fl, b): d for fl, b, d in discover_bot_dirs(root, shut=shut)})
    records = phase("bot_directories", lambda: _bot_records(root, live, bot_dirs))
    actors = phase("fleet_actors", lambda: _fleet_actors(conn))
    pr = phase("reader_module", lambda: _plane_readers(paths))
    doors = phase("reader_module", lambda: load_lib_module(paths.lib, "dispatch-overdue.py"))
    fl = phase("fleets", lambda: _fetch_fleets(conn, actors))
    crew = phase("fleets", lambda: crews(conn))
    mission_of = phase("missions", lambda: missions(root, paths.package.installation))
    # Same admitted snapshot and canonical first pages; no cross-request cache.
    task_pages = phase("task_summary", lambda: task_board_candidate_pages(
        conn, fleet_uids=(f["uid"] for f in fl["fleets"])))
    rows = []
    for f in fl["fleets"]:
        alias = f["alias"]
        mine = actors.get(alias, [])
        uids = [r["uid"] for r in mine]
        alias_of = {r["uid"]: r["alias"] for r in mine}
        rec, lv = _scope_presence(recorded, live, alias)
        verdicts = phase("presence", lambda: derive_presence(
            rec, lv, now=now_dt, **records, stale_after_s=stale_after))
        # open rows: (uid, occurred_at, source_ref, assignment_id, expected_by,
        # deadline_set_at), the deadline in force (#2469)
        open_rows = phase("open_assignments", lambda: [
            (uid, *r) for uid in uids for r in conn.execute(
                OPEN_ASSIGNMENTS_AT_SQL, (uid,) + (None,) * 10)])
        open_n = len(open_rows)
        # Ownership-axis summary shares the board's bounded canonical task and
        # permission reduction, without constructing its cards/evidence.
        attention_reason = None
        try:
            task_summary = phase("task_summary", lambda: _fetch_task_summary(
                conn, alias, root=root, _candidate_page=task_pages[f["uid"]]))
        except TaskStateError as exc:  # this fleet's alone; the others keep their figures
            task_summary = {"attention_count": None, "overdue_count": None, "truncated": True}
            attention_reason = f"this fleet's task records cannot be read: {exc}"
        attention = task_summary["attention_count"]
        overdue = task_summary["overdue_count"]
        orphaned: int | None = 0
        orphaned_reason = None
        fleet_dirs = {b.lower(): d for (fl_, b), d in bot_dirs.items() if fl_ == alias}
        fleet_shut = {b.lower() for fl_, b in shut if fl_ == alias}
        if not fleet_dirs:
            orphaned, orphaned_reason = None, (
                "none of this fleet's bot folders can be opened" if fleet_shut else
                "no bot directories for this fleet under the view's root —"
                " orphan-ness compares a dispatch against the bot's .spawn")
        elif pr is None or doors is None:
            orphaned, orphaned_reason = None, (
                "the install's watchdog scripts are unreadable, so nobody can tell which dispatches are overdue")
        else:
            # the watchdog's bot is its lower-cased name, with every identity that has it
            now = int(now_dt.timestamp())
            uids_of: dict = {}
            for uid in uids:
                uids_of.setdefault((_short(alias_of[uid]) or "").lower(), []).append(uid)
            for bot in sorted({(_short(alias_of[uid]) or "").lower()
                               for uid, _at, ref, _asg, expected_by, _set in open_rows
                               if (pr._epoch(expected_by) or now) < now and pr._task_id(ref)}):
                sent = _overdue_dispatches(conn, pr, doors, alias, bot, uids_of[bot], now)
                if not sent:
                    continue
                bot_dir = fleet_dirs.get(bot)
                try:
                    spawn = _spawn_epoch(bot_dir) if bot_dir else None
                    unopened = bot_dir is None and bot in fleet_shut
                except OSError:  # its data folder
                    spawn, unopened = None, True
                if unopened:
                    orphaned, orphaned_reason = None, (
                        f"{bot}'s folder can't be opened, so nobody can tell whether a restart lost its dispatches")
                    break
                orphaned += sum(spawn is not None and spawn > at for at in sent)
        newest = phase("newest_report", lambda: conn.execute(
            _NEWEST_REPORT_SQL, (f["uid"], alias)).fetchone())
        reports_24h = phase("reports_since", lambda: conn.execute(
            _REPORTS_SINCE_SQL, (f["uid"], day_ago, alias, day_ago)).fetchone()[0])
        unacked, unacked_reason, acked_by, acked_at = None, None, None, None
        if pr is None:
            unacked_reason = ("the install's claudlobby/_runtime_scripts/plane-readers.py is unreadable — the card"
                              " cannot count what the brief lists")
        elif not uids:
            unacked_reason = "no actor of this fleet on the plane — nobody could have acked"
        else:
            # the fleet's newest readable ack by ANY of its actors (the manager
            # is whoever acks; the card is a glance), then the rows past it
            # through the SAME rule brief's list applies (unacked_rows)
            ack = phase("newest_ack", lambda: pr.newest_ack(conn, uids))
            if ack is None:
                unacked_reason = (
                    "no ack recorded — `claudlobby fleet reports ack` has never run for this fleet; "
                    "run `claudlobby --json fleet reports list --unacknowledged` to get "
                    "ACK_CURSOR, then `claudlobby fleet reports ack --through ACK_CURSOR "
                    "--request-id UUID`"
                )
            else:
                past = phase("post_ack_report_rows", lambda: pr.report_rows(conn, alias, since_seq=ack["seq"]))
                unacked = phase("post_ack_reduce", lambda: len(
                    pr.unacked_rows(past, ack["seq"], pr.TERMINAL_STATUSES)))
                acked_by, acked_at = _short(ack["by"]), ack["acked_at"]
        rows.append({
            "alias": alias, "uid": f["uid"], "display_name": f["display_name"],
            **mission_of.get(alias, NOT_TOLD),
            "crew": crew.get(alias, []), "bots": f["bots"], "provisional": f["provisional"],
            "presence": {"counts": presence_counts(verdicts),
                         "live_poll": live_poll},
            "open": open_n, "open_scope": "assigned_to_fleet_bots",
            "attention": attention, "overdue": overdue,
            "attention_scope": "owning_fleet_tasks",
            "attention_truncated": task_summary["truncated"],
            "attention_reason": attention_reason,
            "orphaned": orphaned, "orphaned_reason": orphaned_reason,
            "newest_report_at": newest[0] if newest else None,
            "reports_24h": reports_24h,
            "unacked": unacked, "unacked_reason": unacked_reason,
            "acked_by": acked_by, "acked_at": acked_at,
            "last_activity_at": f["last_seen"],
            "last_comm_at": f["last_comm_at"],
            "capture": capture_mode(capture, alias),
        })
    prov = phase("provenance", lambda: _provenance(root, conn))
    last_in = _epoch(prov.get("last_ingest_at"))
    lag = (round(max(0.0, now_dt.timestamp() - last_in), 1)
           if last_in is not None else None)
    samples = phase("host_samples", lambda: _host_samples(conn))
    host = {
        **phase("recorder_state", lambda: _recorder_state(root)),
        # Exact ledger size is an explicit /api/summary?counts=true diagnostic; counting
        # all history on every overview refresh can exhaust the read budget.
        "rows": None, "rows_reason": "not_counted",
        "last_ingest_at": prov.get("last_ingest_at"),
        # lag from LEDGER time; None (never a zero) when nothing was ingested
        "ingest_lag_s": lag,
        "ingest_lag_state": ("none" if lag is None
                             else "warn" if lag > _INGEST_LAG_WARN_S else "ok"),
        "samples": samples,
        # the WAL ceiling's verdict is the API's (#1905), like the lag state:
        # a screen only renders it. None when the probe never recorded one.
        "wal_state": _wal_state(samples),
        # The installed commit, for a page that says whether an update is there. None: this copy doesn't know it.
        "version": paths.package.source_revision or None,
    }
    return {"fleets": rows, "default": fl["default"], "host": host,
            "capture_config": capture_state,
            "totals": {**_totals(rows, live_poll),
                       "recorder_gaps": _recorder_gaps(host)}}


# worst-first: the header must not report a healthy poll because one fleet's
# was fine (§16 — a disclosure a total swallows is a total that lies)
_POLL_RANK = {"ok": 0, "degraded": 1, "unavailable": 2}


def _totals(rows: list[dict], live_poll: str) -> dict:
    """The host-wide totals the header renders, summed HERE with the
    disclosures the cards carry (chunk L fold, #1479): a screen once summed
    `bots`/`working`/`attention`/`overdue` itself and dropped the unconfirmed
    part and the live-poll state on the way — one definition of a total, and
    it ships the caveats with the number. `fleets` is the count summed over,
    so a header can say "no fleet recorded" rather than four zeros. A sum over
    a fleet that cannot tell its own figure is None: a smaller number would
    pass for the whole."""
    def _sum(pick) -> int:
        return sum(int(pick(r) or 0) for r in rows)

    def _sum_known(key) -> int | None:
        return None if any(r[key] is None for r in rows) else _sum(lambda r: r[key])

    worst = max((r["presence"]["live_poll"] for r in rows),
                key=lambda s: _POLL_RANK.get(s, 3), default=live_poll)
    return {
        "fleets": len(rows),
        "bots": _sum(lambda r: r["bots"]),
        "provisional": _sum(lambda r: r["provisional"]),
        "working": _sum(lambda r: r["presence"]["counts"].get("working")),
        "attention": _sum_known("attention"),
        "overdue": _sum_known("overdue"),
        "live_poll": worst,
    }


# The spool should drain in seconds; entries older than this mean ingest is
# STALLED (a wedged or down daemon still lets plane-emit spool, so a growing
# spool with an aging head is how a blind recorder shows itself). Generous, so
# a burst that is draining does not read as a stall.
RECORDER_SPOOL_STALL_S = 600


def _quarantined_entries(qscan) -> list:
    """The quarantine files newest-first — the ONE count the trust panel and
    the header gap both read, so they cannot disagree (external round's rule:
    a divergence here is the false all-clear this whole surface exists to
    kill). Per-file guarded: the daemon reaps this dir concurrently, and one
    entry reaped between glob and stat must not take the count down."""
    entries = []
    for f in qscan.quarantined:
        try:
            if f.is_file():
                entries.append((f.stat().st_mtime, f))
        except OSError:
            continue  # reaped mid-walk — skip the entry, never crash
    entries.sort(reverse=True)
    return entries


def _recorder_gaps(state: dict) -> list:
    """The recorder failing to RECORD — the worst failure, because it makes an
    empty board a lie, so it belongs in the header beside the presence counts,
    not buried on the trust tab. A PURE function of `_recorder_state` (plus its
    `quarantined`): no re-reading, so the header and the Host card read one
    truth. Each gap carries a stable `kind`, a plain-language `label`, and a
    `severity`. Daemon liveness is deliberately NOT duplicated here — it is
    already on the Host card, and a down daemon surfaces anyway as the spool
    backs up (spool_stalled)."""
    gaps = []
    q = state.get("quarantined") or 0
    if q:
        gaps.append({"kind": "quarantined", "count": q, "severity": "high",
                     "label": f"{q} event{'s' if q != 1 else ''} refused"})
    if state.get("quarantine_state") == "unreadable":
        # cannot list the refused events — the false all-clear this surface
        # exists to kill (a green zero from a tree the reader cannot reach)
        gaps.append({"kind": "quarantine_unreadable", "severity": "high",
                     "label": "quarantine unreadable"})
    if state.get("spool_state") == "unreadable":
        gaps.append({"kind": "spool_unreadable", "severity": "high",
                     "label": "spool unreadable"})
    elif (state.get("spool_files") or 0) > 0 and state.get("spool_oldest_at"):
        try:
            oldest = datetime.fromisoformat(
                state["spool_oldest_at"].replace("Z", "+00:00"))
            # a spooled_at may be naive (a producer that dropped its offset) —
            # treat it as UTC rather than raising on aware-minus-naive
            if oldest.tzinfo is None:
                oldest = oldest.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - oldest).total_seconds()
        except (ValueError, AttributeError, TypeError):
            age = None
        if age is not None and age > RECORDER_SPOOL_STALL_S:
            n = state["spool_files"]
            gaps.append({"kind": "spool_stalled", "count": n, "severity": "high",
                         "label": f"ingest stalled — {n} pending"})
    return gaps


def _recorder_state(root: Path) -> dict:
    """The recorder's liveness and spool, shared by the summary and the
    Host card. Socket path honors PLANE_SOCKET like the shim and doctor
    (the first version re-derived the default path — the exact
    overridden-socket defect the last gauntlet fixed in doctor,
    re-imported). Liveness is a PROBE, not file presence: a crashed
    daemon's stale socket file stats fine (health from an artifact — the
    fail-toward-fine direction). `quarantined` is the refused-event count
    (the same door and count the trust panel reads) so the header gap and
    the trust tab cannot disagree."""
    spool, spool_oldest, spool_state = _spool_pending(root)
    qscan = scan_spool(root)
    quarantined = len(_quarantined_entries(qscan))
    sock = Path(os.environ["PLANE_SOCKET"]) if os.environ.get("PLANE_SOCKET") \
        else socket_path(Path(root))
    return {
        "ingest_socket_present": sock.exists(),
        "daemon_serving": bool(sock.exists() and probe_daemon(sock)),
        "spool_files": spool,
        "spool_oldest_at": spool_oldest,
        "spool_state": spool_state,
        "quarantined": quarantined,
        "quarantine_state": qscan.quarantine_state,
    }


def _fetch_summary(conn: sqlite3.Connection, root: Path, *, include_counts: bool = False) -> dict:
    # Frequent screen and health reads need recorder state, not full history scans.
    counts = None
    if include_counts:
        counts = {}
        for t in ("communications", "work_items", "assignments", "workstreams",
                  "events", "identity_registry", "ingest_ledger"):
            counts[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    return {"counts": counts, "counts_state": "counted" if include_counts else "not_counted",
            **_recorder_state(root)}


# --------------------------------------------------------------------------
# Shutdown: the held-stream release (chunk L fold, #1479)
# --------------------------------------------------------------------------

def begin_shutdown(app) -> None:
    """Tell every held SSE stream to finish NOW.

    Called from the RUNNER's signal hook, which is the only moment that
    works: uvicorn sets `should_exit` on the signal, then waits
    `timeout_graceful_shutdown` for in-flight requests, and sends the
    lifespan shutdown only AFTER that wait (`uvicorn/server.py::shutdown`).
    An event set in the lifespan's shutdown branch alone would therefore be
    set BY the streams' own cancellation, far too late to prevent it —
    measured with this hook removed and that branch left in place: 5.23s to
    exit, against 5.18s for no event at all and 0.26s for this.

    Safe from a signal handler: the set is handed to the loop with
    `call_soon_threadsafe`, which also wakes it. A view with no running
    lifespan (a bare `create_app` in a test) has no event and no streams to
    release, so this is a no-op."""
    state = getattr(app, "state", None)
    event = getattr(state, "shutting_down", None)
    if event is None:
        return
    loop = getattr(state, "loop", None)
    def stop_reads():
        state.finite_reads.stopping = True
        event.set()
    if loop is not None and loop.is_running():
        loop.call_soon_threadsafe(stop_reads)
    else:   # pragma: no cover - the loop is gone; nothing is streaming
        stop_reads()


def _stopping(app) -> bool:
    event = getattr(getattr(app, "state", None), "shutting_down", None)
    return bool(event is not None and event.is_set())


async def _idle_tick(app, seconds: float) -> bool:
    """The stream's idle wait: `seconds`, or less if the daemon starts to
    stop. True = stopping (the caller ends the response)."""
    event = getattr(getattr(app, "state", None), "shutting_down", None)
    if event is None:
        await asyncio.sleep(seconds)
        return False
    try:
        await asyncio.wait_for(event.wait(), timeout=seconds)
    except (asyncio.TimeoutError, TimeoutError):
        return False
    return True


# --------------------------------------------------------------------------
# App factory
# --------------------------------------------------------------------------

def create_app(
    root: Path, sampler: PaneSampler | None = None, *,
    package: PackageResources | None = None,
    admit_connection=None, claude=None,
):
    if FastAPI is None:  # pragma: no cover
        raise RuntimeError(
            "this computer's local reads need the [plane-ui] extra: "
            f"pip install -e '.[plane-ui]' ({_IMPORT_ERROR})"
        )
    paths = resolve_paths(root=root, package=package)
    root = paths.root
    sampler = sampler or PaneSampler(root)

    from contextlib import asynccontextmanager
    from .finite_reads import FiniteReads, FiniteReadMiddleware
    finite_reads = FiniteReads()

    @asynccontextmanager
    async def _lifespan(_app):  # pragma: no cover - exercised live
        # The held-stream release (chunk L fold, #1479). Created INSIDE the
        # running loop and published on app.state; `begin_shutdown` sets it
        # the moment the daemon is asked to stop, and the SSE generators end
        # their response normally instead of being cancelled at the graceful
        # ceiling. Also set on the way out, for a runner that reaches the
        # lifespan's shutdown first (uvicorn does not — see begin_shutdown).
        finite_reads.stopping = False
        _app.state.shutting_down = asyncio.Event()
        _app.state.loop = asyncio.get_running_loop()
        sampler.start()
        try:
            yield
        finally:
            _app.state.shutting_down.set()
            await finite_reads.shutdown()
            await sampler.stop()

    # An address this app does not serve is a plain 404, never a redirect.
    app = FastAPI(title="observable plane", docs_url=None, redoc_url=None,
                  openapi_url=None, redirect_slashes=False, lifespan=_lifespan)
    app.state.finite_reads = finite_reads
    app.state.sampler = sampler  # the one live poll; the owner door's parts read asks it whether a team runs
    app.add_middleware(FiniteReadMiddleware, owner=finite_reads)
    started_at = _now_iso()

    def envelope(fn, *, snapshot=False, diagnostic=None):
        try:
            result = _envelope(root, fn, admit_connection=admit_connection,
                               snapshot=snapshot, diagnostic=diagnostic)
        except OSError as exc:
            if admit_connection is None:
                raise
            raise AccessUnavailable("owner source unavailable") from exc
        if admit_connection is not None and result["state"] in {SOURCE_ABSENT, SOURCE_UNREADABLE}:
            if result["state"] == SOURCE_UNREADABLE and result.get("reason") == "query_timeout":
                # The closing owner gate still re-admits this response. Expose
                # only the retry signal, never source paths or partial data.
                sanitized = {"state": SOURCE_UNREADABLE, "reason": "query_timeout",
                             "remediation": "query timed out — retry this read"}
                detail = _safe_query_diagnostic(result.get("query_diagnostic"))
                if diagnostic is not None and detail is not None:
                    sanitized["query_diagnostic"] = detail
                return sanitized
            raise AccessUnavailable("owner source unavailable")
        return result

    @app.get("/api/summary")
    def summary(counts: bool = False):
        return JSONResponse(envelope(lambda c: _fetch_summary(c, root, include_counts=True)
                                     if counts else _fetch_summary(c, root)))

    @app.get("/api/channel")
    def channel(limit: int = 120, fleet: str | None = None):
        limit = max(1, min(int(limit), _CHANNEL_LIMIT_MAX))
        names = _channel_names(root)
        held, waits = frozenset(held_message_ids(root)), waiting_message_ids(root)
        return JSONResponse(
            envelope(lambda c: _with_answers(c, _with_answered_questions(
                c, _mark_held(_mark_held(_fetch_channel(c, names, limit, fleet), held), waits, WAITS_PHRASE), root),
                fleet, root), snapshot=True))

    @app.get("/api/tasks")
    def tasks(fleet: str | None = None, cursor: str | None = None):
        return JSONResponse(envelope(lambda c: _fetch_tasks(c, fleet, root=root, cursor=cursor)))

    @app.get("/api/tasks/{task_id}")
    def task_detail(task_id: str, fleet: str | None = None):
        # The same snapshot also supplies provenance for ordinary local views.
        names = _channel_names(root)
        return JSONResponse(envelope(lambda c: _fetch_task_detail(c, task_id, fleet, names, root=root),
                                     snapshot=True))

    @app.get("/api/waiting")
    def waiting(fleet: str | None = None):
        """Every request and question that waits for a person, all teams or one."""
        return JSONResponse(envelope(lambda c: _fetch_waiting(c, fleet, root=root), snapshot=True))

    @app.get("/api/finished")
    def finished(since: str | None = None, state: str = "completed", fleet: str | None = None,
                 cursor: str | None = None):
        """What the teams finished since the moment the caller names, all of them or one."""
        return JSONResponse(envelope(lambda c: _fetch_finished(
            c, since, state, fleet, cursor, checkers=lambda: team_checkers(root, paths.package.installation)), snapshot=True))

    @app.get("/api/keys")
    def keys(fleet: str | None = None):
        """The key problems a person has to put right, all teams or one, as the last key check recorded them."""
        from .problems_read import read_keys
        return JSONResponse(envelope(lambda c: read_keys(c, root, paths.package, _fleet_scope(c, fleet)), snapshot=True))

    @app.get("/api/jobs")
    def jobs():
        """This installation's own jobs that are failed now, by its service manager."""
        from .problems_read import read_jobs
        probe = envelope(lambda c: None)  # who may read is settled before the service manager is asked
        if probe["state"] != SOURCE_OK:
            return JSONResponse(probe)
        found = read_jobs(root, paths.package)
        about = {"source": "service manager", "checked_at": _now_iso()}
        if found is None:
            return JSONResponse({"state": "unavailable", "provenance": about, "remediation":
                                 "the service manager could not be read; `claudlobby host supervision failed` says why"})
        return JSONResponse({"state": SOURCE_OK, "provenance": about, "data": found})

    @app.get("/api/connectors")
    def connectors(fleet: str | None = None):
        """One team's connectors and their keys, as its files, its running bots and the last tests say now."""
        from .connectors_read import asked_team, read_connectors
        # Who may read, and of which team, is settled before anything is started for it.
        probe = envelope(lambda c: asked_team(c, root, paths.package, fleet))
        if probe["state"] != SOURCE_OK:
            return JSONResponse(probe)
        found = read_connectors(root, paths.package, fleet)
        about = {"source": "connector keys list", "checked_at": _now_iso()}
        if found is None:
            return JSONResponse({"state": "unavailable", "provenance": about, "remediation":
                                 "the list could not be made now; try again, and if that doesn't help, "
                                 "`claudlobby --fleet TEAM connector keys list` says why"})
        return JSONResponse({"state": SOURCE_OK, "provenance": about, "data": found})

    @app.get("/api/identities")
    def identities(fleet: str | None = None):
        return JSONResponse(
            envelope(lambda c: _fetch_identities(c, fleet)))

    @app.get("/api/fleets")
    def fleets():
        """The fleet dimension (U1): every fleet the host records, with the
        tab a first visit should open. Read from the registry's fleet
        identities, never the rail's bounded window."""
        return JSONResponse(envelope(_fetch_fleets))

    @app.get("/api/grid")
    def grid(focus: str | None = None, fleet: str | None = None):
        """Thumbnail grid from the ONE bounded sampler (§14: browsers read
        the cache; sampling cadence is viewer-count-invariant). `focus=bot`
        raises that pane's cadence/height for a short TTL — view-internal
        lens state, touching neither fleet nor db; the read-only ruling is
        about the FLEET, and this endpoint stays observational."""
        if admit_connection is not None and (not sampler.available or fleet in {None, "", "all"}):
            envelope(lambda c: None)
        if not sampler.available:
            return JSONResponse({
                "state": "unavailable",
                "provenance": {"source": "tmux", "checked_at": _now_iso()},
                "remediation": "tmux not found on the view daemon's PATH —"
                               " the grid needs it; channel/tasks are"
                               " unaffected (§14 degradable)",
            })
        fleet = fleet if fleet != "all" else None
        if fleet:
            probe = envelope(lambda c: _fleet_scope(c, fleet))
            if probe.get("state") == "unknown" and fleet not in {
                    p.get("fleet") for p in sampler.snapshot().get("panes", [])}:
                return JSONResponse(probe)
        if focus:
            sampler.focus(focus, fleet)
        snap = sampler.snapshot()
        if fleet and not focus:
            # the tab's grid (U4): one fleet's panes; a twin-named bot on the
            # other fleet keeps its own slot rather than colliding into this
            # one (panes are keyed (fleet, bot) by the sampler already)
            snap = {**snap, "panes": [p for p in snap["panes"]
                                      if p.get("fleet") == fleet]}
        if focus:
            # The focus overlay renders ONE pane — ship one, not all 18
            # (measured 6.3x payload waste). Filter on the flag the sampler
            # stamped: focus() already resolved the (fleet, bot) ambiguity,
            # and a second half-copy of that predicate shipped TWO panes for
            # twin-named bots (gauntlet round 2, probed).
            snap = {**snap, "panes": [p for p in snap["panes"]
                                      if p["focused"]]}
        # `no_turn` is for `step` in the presence read, which weighs it with the bot's marks
        snap = {**snap, "panes": [{key: value for key, value in p.items() if key != "no_turn"}
                                  for p in snap["panes"]]}
        return JSONResponse({
            "state": SOURCE_OK,
            "provenance": {"source": "tmux capture-pane", "pid": os.getpid(),
                           "checked_at": _now_iso()},
            "data": snap,
        })

    @app.get("/api/presence")
    def presence(fleet: str | None = None):
        """The Lane C presence derivation (chunk 2): the latest recorded
        heartbeat per bot joined with the sampler's live liveness poll into
        one verdict of `PRESENCE_STATES` + header
        counts. The two inputs have opposite failure modes and are fetched
        independently — a db that cannot answer returns the panel state
        (the sampler half still renders); the sampler being unavailable
        just leaves every live status ``sampling`` (the recorded half
        still types staleness). Never a table; computed per request."""
        now = datetime.now(timezone.utc)
        # the live half fails INDEPENDENTLY of the recorded half (the
        # endpoint's own law) — `_live_panes` owns that rule for this
        # panel and the overview strip alike
        live, sampler_degraded = _live_panes(sampler)
        fleet = fleet if fleet != "all" else None
        if fleet:
            probe = envelope(lambda c: _fleet_scope(c, fleet))
            if probe.get("state") == "unknown" and fleet not in {
                    p.get("fleet") for p in live}:
                return JSONResponse(probe)
        env = envelope(_heartbeat_rows)
        recorded = env["data"] if env["state"] == SOURCE_OK else []
        if fleet:
            # the tab's verdicts and counts (U1) — both halves scoped to
            # the fleet, so the header strip is the room's, not the host's
            recorded, live = _scope_presence(recorded, live, fleet)
        records = _bot_records(paths.root, live)
        rows = derive_presence(recorded, live, now=now, **records,
                               stale_after_s=_stale_after_s())
        body = {"data": {"bots": [r.__dict__ for r in rows],
                         "counts": presence_counts(rows),
                         "sampler_available": (sampler.available
                                               and not sampler_degraded)}}
        if env["state"] != SOURCE_OK:
            # recorded half unreachable — still serve the live half, and
            # DISCLOSE the recorded gap (never a silent zero for a source
            # that failed); a screen must show this, never swallow it
            body["state"] = env["state"]
            body["provenance"] = env.get("provenance", {})
            body["remediation"] = env.get("remediation")
            body["data"]["recorded_unavailable"] = True
        else:
            body["state"] = SOURCE_OK
            body["provenance"] = {
                "source": "heartbeat samples + live sampler",
                "checked_at": _now_iso()}
        return JSONResponse(body)

    @app.get("/api/overview")
    def overview():
        """The two-fleet overview strip (U3): one row per fleet the host
        records — bots, presence, open/attention/overdue/orphaned, report
        freshness, activity, capture policy — and one host row (recorder,
        spool, ingest lag). Every figure through the door that already
        defines it; a figure whose source is absent is None + a reason,
        never a zero (§16). GET, read-only like every route."""
        live, degraded = _live_panes(sampler)
        live_poll = ("unavailable" if not sampler.available
                     else "degraded" if degraded else "ok")
        diagnostic = _OverviewQueryDiagnostic()
        answer = envelope(
            lambda c: _fetch_overview(c, paths, live, live_poll, diagnostic=diagnostic),
            snapshot=True, diagnostic=diagnostic)
        if answer["state"] == SOURCE_OK:
            # How Claude is signed in here is no record of the plane's: the app's owner says it. None: it can't.
            answer["data"]["host"]["claude"] = claude() if claude else None
        return JSONResponse(answer)

    @app.get("/api/inventory")
    def inventory(fleet: str | None = None):
        """Fleet inventory (#1405): what is active on a fleet — bots (compact
        equipment summary), projects, and library items with a used_by
        rollup. A pure read over chunk B's registry doors; the content the
        v1 rail demoted, given its own room. `fleet` omitted = every fleet
        this host records."""
        from .inventory import fleet_inventory
        return JSONResponse(
            envelope(lambda c: fleet_inventory(c, _fleet_scope(c, fleet))))

    @app.get("/api/equipment")
    def equipment(alias: str):
        """One bot's composition + registry change history (#1405). A bot
        with no current keyframe is a typed `idle` state with a remedy —
        absent ≠ empty, never a bare {} a screen would draw as a blank
        card."""
        from .inventory import bot_equipment
        env = envelope(lambda c: bot_equipment(c, alias))
        if env.get("state") == SOURCE_OK and env.get("data") is None:
            return JSONResponse({
                "state": "idle",
                "provenance": env.get("provenance", {}),
                "remediation": f"no current keyframe for {alias} — a keyframe is "
                               "recorded when the host's first team is set up; check "
                               "the recorded rows against the authored fleet with "
                               "`claudlobby --root <data-root> --fleet <fleet> "
                               "plane registry --verify`",
            })
        return JSONResponse(env)

    @app.get("/api/org")
    def org(fleet: str | None = None):
        """The reporting tree from the fleet keyframe (Phase 6): a pure
        read; no fleet keyframe yet is a typed idle state, never {}."""
        from .orgchart import org_tree
        env = envelope(lambda c: org_tree(c, _fleet_scope(c, fleet)))
        if env.get("state") == SOURCE_OK and env.get("data") is None:
            return JSONResponse({"state": "idle", "provenance": env.get("provenance", {}),
                                 "remediation": "no fleet keyframe yet — a keyframe is "
                                                "recorded when the host's first team is "
                                                "set up; check the recorded rows against "
                                                "the authored fleet with `claudlobby "
                                                "--root <data-root> --fleet <fleet> "
                                                "plane registry --verify`"})
        return JSONResponse(env)

    @app.get("/api/utilization")
    def utilization(fleet: str | None = None):
        """Busy/idle % per bot from the recorded heartbeat samples (Phase 6),
        the legacy rollup's math over the plane's series — one definition."""
        from .utilization import bot_utilization
        return JSONResponse(envelope(
            lambda c: bot_utilization(c, fleet=_fleet_scope(c, fleet))))

    @app.get("/api/search")
    def search(q: str = "", fleet: str | None = None, limit: int = 50):
        limit = max(1, min(int(limit), 200))
        return JSONResponse(
            envelope(lambda c: _fetch_search(c, q, fleet, limit)))

    @app.get("/api/trust")
    def trust():
        return JSONResponse(
            envelope(lambda c: _fetch_trust(c, root)))

    @app.get("/healthz")
    def healthz():
        # ONE envelope, ONE connection (the first version ran two — a db
        # failing between them KeyError'd the health endpoint into a raw
        # 500, probed). 503 on any non-ok state: this endpoint is a
        # data-freshness probe, documented as such in the runbook.
        def probe(conn):
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            data = {"schema_user_version": version,
                    "view_started_at": started_at,
                    "corrective": {
                        "daemon": "launchctl kickstart -k"
                                  " gui/$UID/claudlobby-plane-daemon"
                                  "  (or systemctl --user restart"
                                  " claudlobby-plane-daemon)",
                        "doctor": "claudlobby plane doctor",
                    }}
            data.update(_fetch_summary(conn, root))
            return data

        env = envelope(probe)
        return JSONResponse(env, status_code=200 if env["state"] == SOURCE_OK
                            else 503)

    @app.get("/api/stream")
    async def stream(request: Request, cursor: int | None = None,
                     once: int = 0):
        """SSE ledger tail. Cursor resolution: `Last-Event-ID` (browser
        reconnect) > explicit ?cursor= > HEAD. `once=1` emits one batch/ping
        and closes — the bounded seam tests and curl use.

        The stream ENDS ITSELF when the daemon is stopping (chunk L fold,
        #1479): the idle tick waits on the shutdown event OR one second, so
        the response completes normally and the process exits at once. The
        first build wrapped the tail in `except CancelledError`, which
        suppressed nothing — the cancellation lands on the ASGI task inside
        starlette, not on this generator: with the wrapper in place a real
        SIGTERM still took 5.18s and still printed the traceback."""
        last_event_id = request.headers.get("last-event-id")

        async def gen():
            if last_event_id and last_event_id.isdigit():
                last = int(last_event_id)
                if admit_connection is not None:
                    await run_in_threadpool(envelope, lambda c: None)
            elif cursor is not None:
                last = int(cursor)
                if admit_connection is not None:
                    await run_in_threadpool(envelope, lambda c: None)
            else:
                head = await run_in_threadpool(envelope, lambda c: c.execute(
                    "SELECT ingest_seq FROM ingest_ledger"
                    " ORDER BY ingest_seq DESC LIMIT 1").fetchone())
                last = (head.get("data") or {"ingest_seq": 0})["ingest_seq"] \
                    if head["state"] == SOURCE_OK and head.get("data") else 0
            yield "retry: 3000\n\n"
            async for frame in _tail(last):
                yield frame

        async def _tail(last: int):
            last_source_state = SOURCE_OK
            while True:
                if await request.is_disconnected() or _stopping(request.app):
                    return
                env = await run_in_threadpool(envelope, lambda c: [
                    dict(r) for r in c.execute(
                        "SELECT ingest_seq, family, ingested_at"
                        " FROM ingest_ledger WHERE ingest_seq > ?"
                        " ORDER BY ingest_seq LIMIT 500", (last,))])
                if env["state"] == SOURCE_OK and env["data"]:
                    last_source_state = SOURCE_OK
                    rows = env["data"]
                    last = rows[-1]["ingest_seq"]
                    payload = json.dumps({"rows": rows, "cursor": last})
                    yield f"id: {last}\ndata: {payload}\n\n"
                elif env["state"] != SOURCE_OK:
                    # Deduplicated: one typed frame per state CHANGE, not a
                    # 1/s spam of identical envelopes (gauntlet).
                    if env["state"] != last_source_state:
                        last_source_state = env["state"]
                        yield f"event: source\ndata: {json.dumps(env)}\n\n"
                    else:
                        yield ": ping\n\n"
                else:
                    last_source_state = SOURCE_OK
                    yield ": ping\n\n"
                if once:
                    return
                if await _idle_tick(request.app, 1.0):
                    return   # the daemon is stopping — end the response

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store"})

    return app
