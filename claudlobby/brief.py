"""claudlobby brief — one read door over the state the fleet already writes.

``claudlobby brief [--bot X] [--json]`` composes five sections off the
plane (once five unrelated files, read by hand-rolled jq against stale schemas):
mission pointers, canonical fleet work, workstreams, unacked reports, and recent critical
events. The fleet's manager gets the unacked reports' rows, the oldest
``REPORT_ROW_LIMIT`` of them; any other viewer gets their count and the command
that lists them (#2159). Skills consume THIS, never the plane db by hand — that is the coupling
the door exists to kill. Explicit ``--usage-since`` adds a bounded transcript
count for the selected viewer; default and boot reads do not scan transcripts. A manager's
full brief also has BOTS (``brief_bots``), how each bot stands: the facts of `fleet status`,
with the end of each bot's newest transcript for the size of its context. Its boot brief names
the bots that have a note to leave them alone.

Read-only by construction. Report acknowledgements use
``claudlobby fleet reports ack``; the pure ``ack_request`` encoder remains
here for the plane event's established shape.

THE TRUST RULE (epic #1102 phase R0)
------------------------------------
The door must never serve a number known to be wrong. Where a trust
prerequisite has not landed, the affected field is either

  * **LABELED** — served, with its bound stated: the value is real but provably
    incomplete; or
  * **OMITTED** — absent from the answer, and the entry says why.

Both land in the envelope's ``degraded`` list, so a consumer reading only
``--json`` still sees every bound. A field that is neither present nor listed
does not exist: silence is never how this door reports a gap.

Which gates bite, and how each is DETECTED rather than assumed — a hardcoded
"still broken" flag would keep crying after the fix landed, which is the same
class of untruth it was added to prevent:

  ``#911`` ledger escaping
      RETIRED with the ledgers (F18 closure): the plane's rows are typed and
      validated at ingest, so a malformed row is refused by the contract and
      recorded as such, never dropped silently by a reader. The re-scan this
      module carried, and its label, went with the files.

  ``#2109`` fleet- and host-level alerts
      LABELED, unconditionally, because the bound is this module's own read. A
      FLEET ALERT is recorded against the fleet (``reload_failed``,
      ``keepalive_failed``, ...), or, from a host job that runs with no fleet,
      against the host (``disk_high``, ``memory_high``, ...). A manager's brief
      reads all three, in a group each, and of the host's events it shows the
      type, how often and when, never the text, which can name another fleet's
      bots; every other brief reads this bot's alone. The label says which, and it
      stays where all are read: a job that did not run records no alert. Which
      types are critical is the one registry,
      ``plane.registries.SYSTEM_EVENT_SEVERITY`` (#903).

  ``#1600`` one entry for each problem
      LABELED only where the entries are not the whole answer: the list is cut
      (the count and the command that lists every event are named), the details
      of an event were cut when it was recorded, or the record begins later
      than the window. Without a label of this kind or of ``#2165``, no entry
      means that this bot had no critical event.

  ``#2106`` utilization
      OMITTED, by design. The brief serves no utilization figure;
      ``claudlobby fleet utilization`` reports each bot's busy share and the
      time observed, from the plane. Recorded as an explicit omission rather
      than left to be inferred from absence, so a consumer asking "where is
      utilization?" gets an answer instead of archaeology.

  ``#894`` fleet-state keying
      NOT REACHED. No field served here reads ``fleet-state.json``; the door's
      only fleet-state contact is the *directory* its cursor lives in. Nothing
      to degrade — stated so the next reader need not re-derive it.

CONSUMING THE SHARED DOORS
--------------------------
Canonical fleet work comes from ``task_state.read_tasks`` in one snapshot.
The native watchdog contributes deadline, progress-grace and restart observations
by current assignment ID; it does not decide task lifecycle. Missing timing
evidence is disclosed separately from the canonical open set.

The reports, alerts and workstreams sections read the plane through the same
rule (``plane_conn``: no flag, no retirement fact, no file; unreachable is not
empty) and OMIT with the note when it cannot answer — ``unacked (0)`` from a
plane that could not be read would be #949 and #1024 exactly, re-created by
the surface built to close them. A missing bots directory prevents reading
``.spawn`` mtimes (#1014); affected assignment attention is labeled unknown
rather than claiming that no work was lost to a restart.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .paths import Paths, load_lib_module
from .pause_record import brief_pause_line, read_pause
from .plain_words import visible
from .source_state import (
    SOURCE_ABSENT,
    SOURCE_OK,
    SOURCE_UNREADABLE,
    probe_dir,
    probe_source,
)
from .usage_reading import reading_line, usage_readings

SCHEMA_VERSION = 3


class BriefIdentityMismatch(ValueError):
    """The Plane view does not match the selected activation's identity."""


def _assert_selected_identity(plane, fleet: str, bot_id: str,
                              expected: tuple[str, str]) -> None:
    """Check frozen fleet and viewer IDs in the already-open Plane snapshot."""
    try:
        fleet_uid = plane.pr.fleet_uid(plane.conn, fleet)
    except plane.pr.PlaneUnreachable as exc:
        raise BriefIdentityMismatch("selected fleet identity is absent from the Plane") from exc
    entry = plane.roster.get(bot_id.lower())
    if fleet_uid != expected[0] or entry is None or entry.get("actor") != expected[1]:
        raise BriefIdentityMismatch("Plane fleet or viewer identity differs from selected activation")

# Critical-event lookback. Fleet events carry no resolution state, so recency is
# the only available proxy for "still unresolved" — which is why the rendered
# header says "last 24h" and not "unresolved". Naming the proxy accurately is
# the honest move; a section titled "unresolved" would be asserting a fact no
# row on the plane records.
ALERT_WINDOW_H = 24

# A fault that lasts is recorded again on every sweep, so the alerts are one entry
# for each problem: how often, since when, last seen (#1600). `--json` keeps the
# ALERT_PROBLEM_LIMIT problems seen last, and a cut is labeled in `degraded[]`, with
# the count and the command that lists the single events.
ALERT_PROBLEM_LIMIT = 20

# The details of an event that only measure (how long, a moment, how often it was
# started again) or that say how it stands just now (whether a turn was running, what
# the screen showed, whether it was resumed; the `state` of a unit too, see `_problems`).
# They differ from one sweep to the next, so they do not tell two problems apart; `data`
# has the newest. Every other detail does, one that no reader knows yet included: that
# can give a line too many, never one that hides a problem.
_MEASURES = re.compile(r"(_seconds|_epoch|_at)$|^(expected_by|restarts|turn|screen|resume)$")

# What a repeat of a team's alert adds at the end of its reason: how long the problem has lasted and how many
# notices of it went out. ``episode_words`` in lib-common.sh writes it; keep the two alike. With other words
# there, each repeat would be counted as a problem of its own.
_REPEAT_WORDS = re.compile(r" Still true after \d+ (d|h|min)( \d+ (h|min))?, \d+(st|nd|rd|th) notice\.$")

# The detail that names a problem in the text form, the first of these it has. The other
# details that tell it apart follow, and each of the two is cut at this many characters.
_PROBLEM_NAMES = ("task_id", "unit", "repo", "project", "server", "script", "event")
_PROBLEM_WIDTH = 60

# What a lead does with the open tasks of a bot that left the team: said here, and to the lead once (bot_left.py).
HAND_ON = "hand each to another bot with claudlobby task reassign, or end it with claudlobby task withdraw"

# What `fleet notify` writes anew into each alert: the same alert told twice differs in these alone.
_ALERT_STAMPS = ("at", "request_id")

# The fleet's events that the brief's key problems section already tells. For the alert chat the key check
# records its message a second time, under a type that fleet-pulse can write too: there only the key check's own.
_KEY_PROBLEM_EVENTS = ("key_problem_opened", "key_problem_reminded")
_ALERT_CHAT_EVENTS = ("alert_pair_unreachable", "alert_target_refused")

_OWN_ALERTS = ("alerts shown are this bot's own critical events; fleet- and host-level alerts (disk_high, "
               "memory_high, reload_failed, ...) are not read here, so absence of an alert is not evidence of health")
_TEAM_ALERTS = ("alerts shown are the critical events recorded for this bot, for its team and for the computer, "
                "those of the computer without their text; a job that did not run records none, so absence of an "
                "alert is not evidence of health")

# Where the text of the computer's events is read: that command refuses a bot.
_OPERATOR_COMMAND = "claudlobby event list --host"

# Rows any ONE text section will print before truncating. The JSON envelope is
# not capped, except its reports, workstreams and alerts sections
# (``REPORT_ROW_LIMIT`` and ``WORKSTREAM_ROW_LIMIT``, below, and
# ``ALERT_PROBLEM_LIMIT``, above).
#
# Measured need, not a round number: this fleet's live brief rendered 335 unacked
# reports as 335 lines. The read door's job is to route attention, and a section
# that has to be scrolled past has already failed at it — the 2026-08-02
# assessment named exactly this ("reinvented the wall-of-text problem at the boot
# layer"), where the payload is re-read for the life of every session that
# carries it. Rows are ordered oldest-first, so the head of a truncated list is
# the end that is rotting: the report that has gone unacted-on longest is the
# #1024 incident shape, not the one that just arrived. Only the alerts begin with
# the problem seen last: a cut must never hide one that is still going on.
TEXT_ROW_LIMIT = 10

# The fleet's unacknowledged reports are the fleet manager's to act on (#2159). A
# viewer that never acknowledges, which is every worker, would carry every report the
# fleet ever filed: 840 rows, 98% of a 353,814-byte worker brief on 2026-10-05, all
# ahead of its own work. So any other viewer gets their count and this command, and
# the manager the oldest REPORT_ROW_LIMIT rows: about a day of one fleet's reports
# (840 in 15 days) and about 20 KB at the measured mean row of 411 bytes. The cut is
# labeled in `degraded[]`, with the count.
REPORTS_LIST_COMMAND = "claudlobby --json fleet reports list --unacknowledged"
REPORT_ROW_LIMIT = 50

# Every task admitted since #1053 has a workstream of its own, so the active
# workstreams grow with the fleet's open work: one row for each open task. Each
# workstream list keeps its oldest WORKSTREAM_ROW_LIMIT rows, the reports bound,
# and a cut is labeled in `degraded[]`, with the count and the command that
# lists them all.
WORKSTREAMS_LIST_COMMAND = "claudlobby --json workstream list"
WORKSTREAM_ROW_LIMIT = 50

# Workstream staleness window, in days, shared with selected fleet policy.
DEFAULT_LEASE_DAYS = 14


def _lease_days(fleet) -> int:
    """Lease window from selected fleet policy, the canonical writer's input."""
    configured = getattr(getattr(fleet, "workstreams", None), "lease_days", None)
    return (
        configured
        if isinstance(configured, int) and configured > 0
        else DEFAULT_LEASE_DAYS
    )


@dataclass(frozen=True)
class Degradation:
    """One field this door refuses to serve as plain truth.

    ``mode`` is ``labeled`` (present, bounded) or ``omitted`` (absent by
    design). ``issue`` is the tracking issue whose fix retires the entry.

    ``count`` is how many rows the degradation covers, when that is knowable —
    and on an ``omitted`` entry it is the difference between a hidden true
    positive and a disclosed one. An omission suppresses real rows as well as
    false ones (it must: in that state no row can be adjudicated), so without a
    count "unavailable" reads the same whether it is hiding nothing or hiding a
    dispatch that has been silently rotting for a day. ``None`` means the count
    itself could not be taken, which is stated rather than rendered as 0.
    """

    field: str
    mode: str
    reason: str
    issue: str
    count: int | None = None

    def as_dict(self) -> dict:
        return {
            "field": self.field,
            "mode": self.mode,
            "reason": self.reason,
            "issue": self.issue,
            "count": self.count,
        }


# --- plane reading ------------------------------------------------------------


# Re-exported from ``source_state``, which owns the rule now that five other
# readers need it too (#1216/#1014). Aliases rather than fresh literals so the
# two can never drift: these strings are emitted verbatim in the schema-3
# envelope (``provenance.*.state``) and asserted on by tests, so a second
# definition would be a wire-format fork waiting to happen.
def _iso(epoch: int | None) -> str | None:
    if epoch is None:
        return None
    return (
        datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")
    )


def _epoch(ts: str | None) -> int | None:
    if not ts:
        return None
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError, AttributeError):
        return None


# --- the #835 doors -----------------------------------------------------------


def load_dispatch_doors(paths: Paths):
    """Import ``claudlobby/_runtime_scripts/dispatch-overdue.py`` as a module, or None when unreadable.

    The same ``spec_from_file_location`` seam ``tests/conftest.py`` uses: those
    doors are a standalone stdlib script with no package, and re-implementing
    the join here is precisely what this issue forbids — a second copy would
    drift from the watchdog and the two would disagree about which dispatches
    are open.

    None (rather than a raise) when the file is missing, because the caller has
    a better answer than a traceback: an unavailable door degrades work
    *loudly*. Printing "0 open" because the matcher could not be loaded
    would be the exact failure this door exists to prevent.
    """
    return load_lib_module(paths.lib, "dispatch-overdue.py")


def resolve_fleet_name(paths: Paths) -> str | None:
    """The fleet the plane's rows are keyed by: the overlay's name, else the
    root manifest's ``fleet.name``, else the carriers every session and timer
    carries (``CLAUDLOBBY_FLEET`` / ``FLEET_NAME``) — the matcher's own rule,
    so a root-mode command names the fleet the matcher would (``Paths``
    knows only the overlay's directory; root mode has none)."""
    if paths.fleet_name:
        return paths.fleet_name
    try:
        import yaml
        doc = yaml.safe_load(paths.fleet_yaml.read_text()) or {}
        name = (doc.get("fleet") or {}).get("name") if isinstance(doc, dict) else None
        if name:
            return str(name)
    except Exception:
        pass
    return os.environ.get("CLAUDLOBBY_FLEET") or os.environ.get("FLEET_NAME") or None


def plane_session(paths: Paths, fleet: str | None = None):
    """(plane, note): the matcher's plane session (`claudlobby/_runtime_scripts/dispatch-overdue.py`'s
    `open_plane` — connection, the stdlib readers, the resolved fleet and its
    roster, a context manager) when the plane can answer for this fleet, else
    (None, note). ONE door for every plane read in the package (F18 closure,
    R2b-1): no flag, no retirement fact, no file to fall back on — and
    unreachable is not empty. No db, no schema, an unreadable claudlobby/_runtime_scripts/, no fleet
    name, a matcher that predates the plane-only reader, or a plane that holds
    no bot of the fleet (a wrong root is not "nothing recorded" — the
    matcher's rule, #1014's class) all return the note, and the caller omits
    or refuses with it. The caller closes (or uses ``with``)."""
    # The order of the refusals is the order of the remedies' usefulness: a
    # missing db is named before a missing fleet (a root-mode call with no
    # plane and no manifest wants "no plane db", not "no fleet"), and a root
    # with neither an install nor a db is said to be a wrong root.
    db = paths.root / "state" / "plane" / "plane.db"
    doors = load_dispatch_doors(paths)
    if doors is None or not hasattr(doors, "open_plane"):
        if not db.is_file():
            return None, (f"no plane db at {db} and no claudlobby/_runtime_scripts/dispatch-overdue.py under {paths.root} —"
                          " a wrong root (restore state/plane/plane.db, or name the right root)")
        return None, (f"the matcher installed at {paths.lib / 'dispatch-overdue.py'} is unreadable or"
                      " predates the plane-only reader — pull the install and re-run")
    if not db.is_file():
        return None, f"no plane db at {db} — restore state/plane/plane.db under {paths.root} or name the right root"
    fleet = fleet or resolve_fleet_name(paths)
    if not fleet:
        return None, ("no fleet is named (--fleet <name>, or a fleet.yaml naming one) — the plane's"
                      " rows are per fleet")
    try:
        return doors.open_plane(fleet=fleet, root=str(paths.root)), None
    except doors.PlaneUnreachable as exc:
        return None, (f"{exc} — restore state/plane/plane.db under {paths.root} or name the"
                      " right root")


def plane_conn(paths: Paths, fleet: str | None = None):
    """(conn, readers, note) — ``plane_session`` for a caller that wants the
    bare connection and readers and closes the connection itself."""
    plane, note = plane_session(paths, fleet)
    if plane is None:
        return None, None, note
    return plane.conn, plane.pr, None


# `load_lib_module` now lives in `paths.py` — three consumers, one loader.


# --- report acknowledgement event encoder -------------------------------------


def ack_request(fleet: str, bot: str, *, acked_through_seq: int, acked_through_ts: str,
                count: int) -> dict:
    """Encode `reports_acked` on the viewer's own actor,
    with detail containing the plane's ordering
    authority — the `ingest_seq` the ack reaches (§4) — with the legacy-form
    ts riding for the render and the count for the story."""
    return {
        "event_type": "system", "emitter": "brief", "fleet": fleet,
        "payload": {"event": "reports_acked", "subject_kind": "actor",
                    "subject": f"bot:{fleet}/{bot}",
                    "data": {"acked_through_seq": int(acked_through_seq),
                             "acked_through_ts": acked_through_ts, "count": int(count)}},
    }


# --- sections -----------------------------------------------------------------


def _manages_fleet(fleet, bot_id: str) -> bool:
    """Whether the viewer is the fleet's manager, from the activated config: the one
    question the work and reports sections ask of the viewer's role."""
    return bot_id in fleet.manager_bots()


def _mission_section(fleet, bot, paths: Paths) -> dict:
    """Pointers, not inlined charters (#986 P2: pointers, never derivations).

    The fleet anchor paragraph is carried verbatim because it *is* one
    paragraph and it is what every bot already composes; the charter and any
    project mission files are emitted as resolved paths for the reader to open
    on demand. Inlining them would rebuild the wall-of-text problem at whatever
    surface consumes this.
    """
    charter = None
    if fleet.mission_file:
        charter = str(paths.fleet_config_dir / fleet.mission_file)

    # Projects the bot actually touches, joined on scope repos — the same join
    # the config already models (projects declare `repos`, bots declare scope).
    # A folder project is joined on the bot's own `project` mount instead, and
    # is listed with or without a mission file: it is where the bot may work.
    from .config import project_mount_folder, scope_repos, shares_repo

    bot_repos = scope_repos(bot)
    bot_folder = project_mount_folder((getattr(bot, "mounts", None) or {}).get("project"))
    projects = []
    for key, proj in sorted(getattr(fleet, "projects", {}).items()):
        directory = getattr(proj, "directory", None)
        if directory is not None:
            if directory != bot_folder:
                continue
        elif not proj.mission_file:
            continue
        elif bot_repos and not shares_repo(bot, proj):
            continue
        projects.append(
            {
                "project": key,
                "mission_file": (str(paths.fleet_config_dir / proj.mission_file)
                                 if proj.mission_file else None),
                "directory": directory,
            }
        )

    return {
        "anchor": bot.mission or fleet.mission,
        "fleet_anchor": fleet.mission,
        "charter": charter,
        "projects": projects,
    }


def _work_section(
    doors, paths: Paths, fleet, bot_id: str, now: int,
    degraded: list[Degradation], *, plane, snapshot=None,
) -> dict:
    """Fleet-owned open work from the canonical reducer, with watchdog attention.

    *snapshot* is the fleet's reducer read, taken once in the brief's snapshot
    for this section and the workstream section; None reads it here."""
    import sqlite3
    from . import task_queries, waiting_messages
    from .task_state import TaskStateError, read_tasks

    try:
        if snapshot is None:
            fleet_uid = plane.pr.fleet_uid(plane.conn, plane.fleet)
            snapshot = read_tasks(plane.conn, fleet_uid=fleet_uid)
    except (sqlite3.Error, TaskStateError, ValueError, doors.PlaneUnreachable) as exc:
        degraded.append(Degradation(
            field="work", mode="omitted", issue="#1747",
            reason=f"canonical fleet work cannot be read: {exc}; no empty list is served"))
        return {}

    manager = _manages_fleet(fleet, bot_id)
    entry = plane.roster.get(bot_id.lower())
    bot_uids = set((entry or {}).get("uids", ()))
    if not manager and not bot_uids:
        degraded.append(Degradation(
            field="work", mode="omitted", issue="#1747",
            reason=f"selected worker {bot_id} has no resolved fleet actor; "
                   "its assignments cannot be selected by UID"))
        return {}

    tasks = sorted(
        (task for task in snapshot.tasks if task.open and
         (manager or (task.current_assignment is not None
                      and task.current_assignment.assignee_uid in bot_uids))),
        key=lambda task: (task.ingest_seq, task.task_id))
    # A bot that left the team keeps its open assignments until somebody else gets them.
    on_team = {name.lower() for name in fleet.bots}
    left = {uid: name for name, entry in plane.roster.items() if name not in on_team for uid in entry["uids"]}
    observations: dict = {}
    assigned_tasks = [task for task in tasks if task.current_assignment is not None]
    if not hasattr(doors, "assignment_attention"):
        if assigned_tasks:
            degraded.append(Degradation(
                field="work.attention", mode="labeled", issue="#1747",
                reason="installed native watchdog has no assignment-keyed attention reader; "
                       "deadline and restart observations are unavailable"))
    else:
        probe = probe_dir(paths.runtime_bots)
        bots_dir = str(paths.runtime_bots) if probe.state == SOURCE_OK else None
        max_age = getattr(doors, "_resolve_max_age",
                          lambda: doors.DEFAULT_OVERDUE_MAX_AGE_S)()
        try:
            observations = doors.assignment_attention(
                plane, assigned_tasks, now=now, max_age=max_age, bots_dir=bots_dir)
        except (sqlite3.Error, ValueError, OSError, doors.PlaneUnreachable) as exc:
            degraded.append(Degradation(
                field="work.attention", mode="labeled", issue="#1747",
                reason=f"assignment attention could not be read: {exc}"))
        if bots_dir is None:
            degraded.append(Degradation(
                field="work.attention", mode="labeled", issue="#1014",
                reason=(f"no bots directory at {paths.runtime_bots}"
                        if probe.state == SOURCE_ABSENT else
                        f"bots directory at {paths.runtime_bots} cannot be listed")
                       + "; session-restart observations are unavailable"))

    try:
        instructions = {assignment_id: one.state for assignment_id, one in task_queries.read_instructions(
            plane.conn, [task.current_assignment for task in assigned_tasks],
            waiting_messages.message_ids(paths.root)).items()}
    except sqlite3.Error as exc:
        instructions = {}
        degraded.append(Degradation(
            field="work.instructions_state", mode="labeled", issue="#3578",
            reason=f"how far the instructions of open assignments got could not be read: {exc}"))

    items = []
    missing_attention = False
    unknown_attention: set[str] = set()
    for task in tasks:
        assignment = task.current_assignment
        attention = observations.get(assignment.assignment_id) if assignment else None
        if assignment and attention is None:
            missing_attention = True
        if attention and attention.get("status") == "unknown":
            unknown_attention.add(attention.get("reason") or "unspecified")
        items.append({
            "task_id": task.task_id, "title": task.title, "state": task.state,
            "admitted_at": task.occurred_at,
            "workstream_id": task.workstream_id,
            "deadline": assignment.expected_by if assignment else None,
            "assignment": ({
                "assignment_id": assignment.assignment_id,
                "assignee_uid": assignment.assignee_uid,
                "assigned_by_uid": assignment.assigned_by_uid,
                "state": assignment.state,
                "left_team": left.get(assignment.assignee_uid),  # the bot that has it, where that one isn't on the team
                "dispatched_at": assignment.occurred_at,
                "instructions_state": instructions.get(assignment.assignment_id),
            } if assignment else None),
            "attention": attention,
            "historical_references": list(task.display_ids),
            "issues": [asdict(issue) for issue in task.issues],
        })
    # #2044: the title IS the dispatch text, the only thing that tells a
    # respawned worker what a row asks. The contract refuses an empty title at
    # ingest, so a missing one is said here, whatever left it so, and is never
    # rendered as a blank that reads like a row with nothing to say.
    untitled = sum(1 for item in items if not (item["title"] or "").strip())
    if untitled:
        degraded.append(Degradation(
            field="work.title", mode="labeled", issue="#2044",
            reason=f"{untitled} open task(s) have no recorded title, so they are "
                   "listed by id only"))
    if missing_attention and not any(d.field == "work.attention" for d in degraded):
        degraded.append(Degradation(
            field="work.attention", mode="labeled", issue="#1747",
            reason="one or more current assignments have no native attention observation; "
                   "their status is unknown"))
    if unknown_attention and not any(d.field == "work.attention" for d in degraded):
        degraded.append(Degradation(
            field="work.attention", mode="labeled", issue="#1014",
            reason="assignment attention is unknown: "
                   + ", ".join(sorted(unknown_attention))))
    return {
        "scope": "fleet" if manager else "assigned", "items": items,
        "issues": [asdict(issue) for issue in snapshot.issues],
    }


def _workstream_section(
    fleet, paths: Paths, now: int, degraded: list[Degradation], plane=None, tasks=None, whole=False
) -> dict:
    """Active workstreams with the stall flags the pulse consumer never shipped.

    Read-only: the registry is the plane's rendering (``plane_workstreams``)
    and nothing here writes it back. ``stalled`` means no progress within the lease window; ``lease
    expired`` means the lease itself has run out. They are independent — a
    renewed workstream keeps its lease while its ``last_progress_ts`` stays put
    (the workstream operation is explicit that renew does not advance
    progress), which is exactly the state worth surfacing. A workstream that
    holds an open task is neither (#1053): its lease runs only while it holds
    none, and its tasks' own deadline watch is in ``work``, by the IDs in its
    ``open_task_ids``. Each list keeps its oldest ``WORKSTREAM_ROW_LIMIT`` rows,
    and a cut is labeled. *tasks* is the fleet's reducer read the brief already
    holds; None lets the registry read its own.
    """
    from .workstreams import blocked_waits, plane_workstreams
    workstreams, note = plane_workstreams(paths, plane=plane, lease_days=_lease_days(fleet),
                                          tasks=tasks)
    if workstreams is None:
        # 'no workstreams' from a plane that could not be read is the silent
        # drop this door exists to refuse: omitted, with the note.
        degraded.append(Degradation(field="workstreams", mode="omitted", reason=note, issue="#1467"))
        return {}

    lease_s = _lease_days(fleet) * 86400
    active, stalled = [], []
    for w in sorted(workstreams.values(), key=lambda x: x.get("opened_ts", "")):
        if w.get("status") != "active":
            continue
        progress = _epoch(w.get("last_progress_ts"))
        lease = _epoch(w.get("lease_expires_ts"))
        open_tasks = list(w.get("open_task_ids") or [])
        entry = {
            "id": w.get("id"),
            "title": w.get("title"),
            "owner_bot": w.get("owner_bot"),
            "next": w.get("next"),
            "last_progress_ts": w.get("last_progress_ts"),
            "lease_expires_ts": w.get("lease_expires_ts"),
            "open_task_ids": open_tasks,
            "stalled": not open_tasks and progress is not None and (now - progress) > lease_s,
            "lease_expired": not open_tasks and lease is not None and lease < now,
        }
        active.append(entry)
        if entry["stalled"] or entry["lease_expired"]:
            stalled.append(entry)
    section = {"active": active, "stalled": stalled,
               "blocked": blocked_waits(workstreams, now)}
    for field, rows in list(section.items()):
        if len(rows) > WORKSTREAM_ROW_LIMIT and not whole:
            degraded.append(Degradation(
                field=f"workstreams.{field}", mode="labeled", issue="#1053", count=len(rows),
                reason=f"showing the oldest {WORKSTREAM_ROW_LIMIT} of {len(rows)} {field}"
                       " workstreams; list them all with " + WORKSTREAMS_LIST_COMMAND))
            section[field] = rows[:WORKSTREAM_ROW_LIMIT]
    return section


def _reports_section(
    paths: Paths, bot_id: str, terminal: set[str], degraded: list[Degradation],
    plane=None, *, manager: bool, whole: bool = False,
) -> dict:
    """Terminal reports newer than the viewer's newest ack — fleet-wide, on purpose.

    Note the deliberate asymmetry with work: selected work is *about*
    ``--bot X``, while this one is *for* ``--bot X to act
    on*. The question #1024 and #949 left unanswered is "what did my workers
    finish that I have not acted on", so filtering to the viewer's own reports
    would answer the wrong one. Every row carries ``bot``, so a consumer that
    does want a narrower view can take it.

    That question is the manager's (``manager``, decided by the caller from the
    activated config), so only the manager's view carries rows, and at most the
    oldest ``REPORT_ROW_LIMIT``. Every view carries ``count`` and
    ``list_command``; a cut, and a view with no rows, are named in ``degraded``
    with the count (#2159).
    """
    # The plane, the only source (F18 R2b) — for the reports AND for the
    # viewer's read position (chunk K: the newest `reports_acked` event on the
    # viewer's actor, compared on `ingest_seq`, the ordering authority; the
    # legacy-form `ts` rides for the render). A plane that cannot answer OMITS
    # the section: "unacked (0)" would assert that no worker is waiting on a
    # decision — #949 and #1024 exactly, re-created by the surface built to
    # close them.
    session, note = (plane, None) if plane is not None else plane_session(paths)
    if session is None:
        degraded.append(Degradation(field="reports", mode="omitted",
                                    reason=f"{note}; '0 unacked' would assert that no worker is waiting"
                                           " on a decision, which is the incident class this section"
                                           " exists to surface",
                                    issue="#1467"))
        return {}
    try:
        # the viewer's read position first (its uids from the session's roster,
        # spanning every alias variant), then only the rows past it
        entry = session.roster.get(bot_id.lower()) or {}
        ack = session.pr.newest_ack(session.conn, entry.get("uids", []))
        rows = session.pr.report_rows(session.conn, session.fleet,
                                      since_seq=ack["seq"] if ack else None)
    except Exception as exc:
        degraded.append(Degradation(field="reports", mode="omitted",
                                    reason=f"the plane cannot answer: {exc}", issue="#1467"))
        return {}
    finally:
        if plane is None:
            session.close()
    stripped = sum(1 for r in rows if r.get("_body_stripped") and r.get("_source") != "task_event")
    if stripped:
        degraded.append(Degradation(field="reports", mode="labeled",
                                    reason=f"{stripped} report(s) hold no summary on the plane (the capture"
                                           " policy kept no body and no task event named one)",
                                    issue="#1444"))
    # ONE rule with the overview card (plane-readers.unacked_rows): terminal or
    # status-less reports past the ack — what the manager sees is what the card
    # counts, and this ack clears both
    unacked = [
        {"ts": r["ts"], "seq": r.get("_seq"), "bot": r["bot"], "status": r["status"],
         "task_id": r["task_id"], "summary": r["summary"], "pr_url": r["pr_url"]}
        for r in session.pr.unacked_rows(rows, ack["seq"] if ack else None, terminal)
    ]
    # `cursor` is the ack's legacy-form ts; the card, not the brief, carries when
    # and by whom. Keys INSIDE a row may be added (additive; `seq` is one); the
    # top-level key set is the contract, `unacked` present in the manager's view only.
    section = {"cursor": ack["ts"] if ack else None, "source": "plane",
               "count": len(unacked), "list_command": REPORTS_LIST_COMMAND}
    if not manager:
        degraded.append(Degradation(
            field="reports.unacked", mode="omitted", issue="#2159", count=len(unacked),
            reason="this viewer is not the fleet's manager, so the brief counts the fleet's"
                   " unacknowledged reports and lists none; list them with "
                   + REPORTS_LIST_COMMAND))
        return section
    if len(unacked) > REPORT_ROW_LIMIT and not whole:
        degraded.append(Degradation(
            field="reports.unacked", mode="labeled", issue="#2159", count=len(unacked),
            reason=f"showing the oldest {REPORT_ROW_LIMIT} of {len(unacked)} unacknowledged"
                   " reports; list them all with " + REPORTS_LIST_COMMAND))
    section["unacked"] = unacked if whole else unacked[:REPORT_ROW_LIMIT]
    return section


def _problems(events: list[dict]) -> list[dict]:
    """The events, oldest first, as one entry for each problem, the one seen last first.

    One problem is one type, bot and source with the same details, but for those
    that only measure or say how it stands just now (``_MEASURES``). The ``state`` of a
    unit is one of those; where no unit is named, as in ``bridge_down``, it is the fault itself.
    A ``fleet_alert`` has its moment and its request besides (``_ALERT_STAMPS``), and the reason of an
    alert that came again ends in ``_REPEAT_WORDS``, after a full stop that the first notice may lack.
    """
    found: dict[tuple, dict] = {}
    for at, event in enumerate(events):
        data = event["data"]
        about = {name: value for name, value in data.items()
                 if not (_MEASURES.search(name) or (name == "state" and "unit" in data)
                         or (event["type"] == "fleet_alert" and name in _ALERT_STAMPS))}
        same = about
        if isinstance(reason := about.get("reason"), str):
            same = about | {"reason": _REPEAT_WORDS.sub("", reason).removesuffix(".")}
        # An event whose details were cut does not say what it is about: it is never counted with another.
        key = (at,) if event["_truncated"] else (
            event["type"], event["bot"], event["source"], json.dumps(same, sort_keys=True))
        one = found.pop(key, {"type": event["type"], "bot": event["bot"], "source": event["source"],
                              "count": 0, "first": event["ts"]})
        found[key] = one | {"about": about, "count": one["count"] + 1, "last": event["ts"], "data": data}
    return list(reversed(found.values()))


def _computer_alerts(session, cutoff: str) -> dict:
    """The critical events recorded for the computer itself, by type, the one seen last first; never their text.

    They are about every team here, and their text can name another team's bots and folders. So nothing of it
    is passed on, and neither is the source, which a caller names freely. A type is the registry's own word,
    because only those are critical.
    """
    found: dict[str, dict] = {}
    if session.conn.execute(session.pr.FLEET_UID_SQL, ("_host",)).fetchone():  # else nothing was ever recorded for it
        for event in session.pr.fleet_events(session.conn, "_host", since=cutoff, critical_only=True):
            kind, at = event["type"], event["ts"]
            one = found.pop(kind, {"type": kind, "count": 0, "first": at})
            found[kind] = one | {"count": one["count"] + 1, "last": at}
    return {"events": sum(one["count"] for one in found.values()), "operator_command": _OPERATOR_COMMAND,
            "shown": list(reversed(found.values()))}


def _alerts_section(
    paths: Paths, bot_id: str, now: int, degraded: list[Degradation], plane=None, *, team: bool = False,
    whole: bool = False
) -> dict:
    """This bot's own critical events within the lookback window, one entry for each problem.

    ``events`` and ``problems`` count the whole window; ``shown`` holds the
    ALERT_PROBLEM_LIMIT problems seen last. With *team*, as a manager's brief asks, ``team`` has
    the same for the events recorded for the fleet itself, but for the key problems, which have a
    section of their own, and ``computer`` what ``_computer_alerts`` says. Labeled on every call
    with how far it reads (#2109) — see the module docstring. Labeled too when this host lost emits (#2165), for every door that shows this section.
    """
    degraded.append(Degradation(field="alerts", mode="labeled", reason=_TEAM_ALERTS if team else _OWN_ALERTS,
                                issue="#2109"))

    _emit_losses_label(paths, now, degraded)
    cutoff = _iso(now - ALERT_WINDOW_H * 3600)

    # The plane, the only source (F18 R2b): no flag, no bots dir, no files. A
    # plane that cannot answer OMITS — an empty list would mean "could not
    # look", not "nothing is wrong", and a false all-clear here is worse than
    # anywhere else in this module.
    session, note = (plane, None) if plane is not None else plane_session(paths)
    if session is None:
        degraded.append(Degradation(field="alerts", mode="omitted",
                                    reason=f"the plane cannot answer: {note} — an empty list would mean"
                                           " 'could not look', not 'nothing is wrong'",
                                    issue="#1467"))
        return {}
    try:
        # One read for both groups, over the stretch of the fleet's events that one bot's read goes through too.
        events = session.pr.fleet_events(session.conn, session.fleet, since=cutoff, bot=None if team else bot_id,
                                         critical_only=True)
        began = session.pr.coverage(session.conn, count=False)[0] or _iso(now)
        starts_later = began > session.pr.since_form(cutoff)
        computer = _computer_alerts(session, cutoff) if team else None
    except (session.pr.PlaneUnreachable, sqlite3.Error, ValueError) as exc:
        degraded.append(Degradation(field="alerts", mode="omitted",
                                    reason=f"the plane cannot answer: {exc}", issue="#1467"))
        return {}
    finally:
        if plane is None:
            session.close()

    def label(reason: str, count: int | None = None) -> None:
        degraded.append(Degradation(field="alerts", mode="labeled", reason=reason, issue="#1600", count=count))

    def group(events: list[dict], whom: str, where: str = "") -> dict:
        problems = _problems(events)
        command = f"claudlobby --json event list --bot {whom} --critical --since {cutoff} --limit 1000"
        if cut := sum(event["_truncated"] for event in events):
            label(f"{where}the details were cut in {cut} of these events, so they do not say what they are about; "
                  "each has an entry of its own", cut)
        if len(problems) > ALERT_PROBLEM_LIMIT and not whole:
            label(f"{where}the {ALERT_PROBLEM_LIMIT} problems seen last of {len(problems)}; every event: {command}",
                  len(problems))
        return {"events": len(events), "problems": len(problems), "list_command": command,
                "shown": problems if whole else problems[:ALERT_PROBLEM_LIMIT]}

    if starts_later:
        label(f"the record begins {began[:19]}, later than the {ALERT_WINDOW_H} h window; "
              "what happened before is unknown")
    if not team:
        return {"window_hours": ALERT_WINDOW_H, **group(events, bot_id)}
    from .key_problems import SOURCE as KEY_CHECK
    names = (bot_id.lower(), f"bot:{session.fleet}/{bot_id}".lower())  # an alias in another case keeps its prefix
    own = [event for event in events if event["bot"].lower() in names]
    shared = [event for event in events if event["bot"] == "fleet" and event["type"] not in _KEY_PROBLEM_EVENTS
              and not (event["type"] in _ALERT_CHAT_EVENTS and event["source"] == KEY_CHECK)]
    return {"window_hours": ALERT_WINDOW_H, **group(own, bot_id),
            "team": group(shared, "fleet", "in the team's alerts, "), "computer": computer}


def _key_problems_section(fleet, bot_id: str, degraded: list[Degradation], plane) -> list[dict]:
    """The key problems open now that this bot should know of: every one for
    the fleet's manager, and those that name this bot for any other (#3400,
    #2109). Each is the newest record ``key_problems`` keeps: the key, its
    level, the result, the bots, since when, and the step that fixes it."""
    import sqlite3

    from .key_problems import open_problems

    try:
        problems = open_problems(plane.conn, fleet.name)
    except (sqlite3.Error, RuntimeError) as exc:
        degraded.append(Degradation(field="key_problems", mode="omitted", issue="#3400",
                                    reason=f"the plane cannot answer: {exc}"))
        return []
    manager = _manages_fleet(fleet, bot_id)
    return [p for p in problems if manager or bot_id in p.get("bots", ())]


def _usage_readings_section(fleet, bot_id: str, now: int, degraded: list[Degradation], plane) -> list[dict]:
    """The weekly-limit readings a person wrote down (#2461), for the fleet's manager, who hands out the work."""
    import sqlite3

    if not _manages_fleet(fleet, bot_id):
        return []
    try:
        return usage_readings(plane.conn, datetime.fromtimestamp(now, timezone.utc))
    except (sqlite3.Error, RuntimeError) as exc:
        degraded.append(Degradation(field="usage_readings", mode="omitted", issue="#2461",
                                    reason=f"the plane cannot answer: {exc}"))
        return []


def _emit_losses_label(paths: Paths, now: int, degraded: list[Degradation]) -> None:
    """#2165: the emits this host did NOT record label `alerts`.

    The critical events `alerts` shows travel the bounded emit path whose losses
    `state/plane/.emit-losses` counts, so a known loss there is an alert that may
    be missing here. It is read from that file, never the plane, so a lagging or
    stopped plane does not hide it. Reaped emits alone add no label: their fate
    is unknown, and a loaded host reaps hundreds a day. Work, reports and
    check-ins commit in-process and are not affected.
    """
    from .plane.health import emit_losses_summary
    losses = emit_losses_summary(paths.root, now)
    if losses["state"] == "unreadable":
        degraded.append(Degradation(
            field="alerts", mode="labeled", issue="#2165",
            reason=("this host's emit-loss counter (state/plane/.emit-losses) cannot be read, so it is "
                    "unknown whether alerts were lost before the plane recorded them; see "
                    "`claudlobby plane doctor`")))
        return
    lost = losses["not_recorded_total"]
    if not lost:
        return
    kinds = ", ".join(f"{kind} {n}" for kind, n in losses["not_recorded"].items()) or "unclassified"
    degraded.append(Degradation(
        field="alerts", mode="labeled", issue="#2165", count=lost,
        reason=(f"{lost} emit(s) on this host were NOT recorded in the last 24 h ({kinds}); an alert "
                "among them cannot appear here. See `claudlobby plane doctor`; the quarantine is "
                "listed by `claudlobby --json plane spool list --quarantined`")))


# --- composition --------------------------------------------------------------


def _fleet_tasks(plane):
    """The fleet's canonical tasks, read once in the brief's snapshot for its work
    and workstream sections (#1053). None when they cannot be read: each section
    then reads for itself and names what it could not serve."""
    from .task_state import read_tasks

    try:
        return read_tasks(plane.conn, fleet_uid=plane.pr.fleet_uid(plane.conn, plane.fleet))
    except Exception:  # noqa: BLE001 — each section's own read reports the cause
        return None


def build_brief(fleet, paths: Paths, bot_id: str, now: int, *,
                selected_identity: tuple[str, str] | None = None, bots: bool = False, whole: bool = False) -> dict:
    """Compose the schema-3 brief document for one bot.

    ``now`` is injected rather than read here so the whole door is a pure
    function of (the plane, clock) and every section is testable without
    freezing time globally. ``bots`` is the one exception: a manager's brief then
    also looks at each bot's session and service, as `fleet status` does (BOTS).
    ``whole`` serves every list uncut, for ``start_view``, which cuts them itself.
    """
    bot = fleet.bots[bot_id]
    degraded: list[Degradation] = []

    doors = load_dispatch_doors(paths)
    terminal = set(
        getattr(doors, "_TERMINAL", None) or {"completed", "failed", "blocked"}
    )

    # ONE plane session for every section (a brief once opened the plane five
    # times and exec'd the readers six — the R2b-1 simplify lens); a plane that
    # cannot answer omits every plane-served section, each field named.
    snapshot = None
    plane, note = plane_session(paths, fleet.name)
    if plane is None:
        for field in ("work", "workstreams", "reports", "alerts", "key_problems", "usage_readings"):
            degraded.append(Degradation(field=field, mode="omitted", issue="#1467",
                                        reason=f"the plane cannot answer: {note} — no state is"
                                               " served rather than a wrong one"))
        _emit_losses_label(paths, now, degraded)
        sections = {"work": {}, "workstreams": {}, "reports": {}, "alerts": {}, "key_problems": [],
                    "usage_readings": []}
    else:
        with plane:
            # The native adapter caches a roster before entering the context.
            # Pin the actual read snapshot, then refresh that roster within it
            # so the identity guard and every section see the same Plane state.
            plane.conn.execute("BEGIN")
            plane.roster = plane.pr.roster(plane.conn, plane.fleet)
            if selected_identity is not None:
                _assert_selected_identity(plane, fleet.name, bot_id, selected_identity)
            snapshot = _fleet_tasks(plane)
            sections = {
                "work": _work_section(doors, paths, fleet, bot_id, now, degraded,
                                      plane=plane, snapshot=snapshot),
                "workstreams": _workstream_section(
                    fleet, paths, now, degraded, plane=plane,
                    tasks=None if snapshot is None else snapshot.tasks, whole=whole),
                "reports": _reports_section(paths, bot_id, terminal, degraded, plane=plane,
                                            manager=_manages_fleet(fleet, bot_id), whole=whole),
                "alerts": _alerts_section(paths, bot_id, now, degraded, plane=plane,
                                          team=_manages_fleet(fleet, bot_id), whole=whole),
                "key_problems": _key_problems_section(fleet, bot_id, degraded, plane),
                "usage_readings": _usage_readings_section(fleet, bot_id, now, degraded, plane),
            }
    # After the snapshot is closed: a look at a session may take seconds. A manager alone has nobody to look after.
    if bots and _manages_fleet(fleet, bot_id) and len(fleet.bots) > 1:
        from .brief_bots import bots_section
        sections["bots"] = bots_section(fleet, paths, bot_id, degraded, tasks=snapshot)
    brief = {
        "schema": SCHEMA_VERSION,
        "bot": bot_id,
        "fleet": fleet.name,
        # #2065: a local record, so it is read when the Plane cannot answer too.
        "pause": read_pause(paths.root, fleet.name),
        "generated_at": _iso(now),
        "mission": _mission_section(fleet, bot, paths),
        **sections,
    }

    # Not served here; recorded so its absence is an answer rather than a gap.
    degraded.append(
        Degradation(
            field="utilization",
            mode="omitted",
            reason=(
                "the brief serves no utilization figure; `claudlobby --json "
                "fleet utilization` reports each bot's busy share and the time observed"
            ),
            issue="#2106",
        )
    )

    brief["degraded"] = [d.as_dict() for d in degraded]
    return brief


# --- rendering ----------------------------------------------------------------


def _row_text(title: str | None) -> str:
    """A row's text on one line: the title clipped exactly as the re-check
    digest clips it (`task_recheck._clip`), so the two surfaces cannot drift,
    or a stated absence, never a blank. ``--json`` keeps the title whole."""
    from .task_recheck import _clip
    return _clip(title) if (title or "").strip() else "(title not recorded)"


# One line under an assignment whose attention does not say what it means (#2546).
# Keyed by (status, reason). `overdue` and `not_due` say it in their names; `unknown`
# is explained by the DEGRADED section. The 45 minutes and 24 hours are the matcher's
# defaults (DEFAULT_PROGRESS_GRACE_S, DEFAULT_OVERDUE_MAX_AGE_S), pinned by
# tests/test_assignee_attention.py. The JSON brief carries status and reason only.
_WATCH_NOTES = {
    ("orphaned", "respawned_after_dispatch"):
        "orphaned: past its deadline, issued to a session that has since restarted; "
        "assignment progress moves it to past_due for 45 minutes (the default), block does not",
    ("past_due", "progress_grace"):
        "past_due: held back by a progress report under 45 minutes old (the default); "
        "without a newer one it reads overdue or orphaned again",
    ("past_due", "max_age_cap"):
        "past_due: more than 24 hours after the dispatch or, once the manager has moved the deadline, after the "
        "move or the new deadline, whichever is later (the default); no longer flagged, and not resolved",
}


#: Shown until the bot accepts its assignment. The other two states need no explanation.
_INSTRUCTIONS_NOTES = {
    "none": "instructions none: no delivery of this assignment is on record",
    "waits": "instructions waits: nothing was typed yet, they go in by themselves as soon as the bot can take them",
    "not_in": "instructions not_in: they did not arrive, or not as they were written; "
              "`assignment show` has the last attempt",
}


def _short(ts: str | None) -> str:
    return (ts or "—")[:19].replace("T", " ")


def problems_text(alerts: dict, event: str) -> str:
    """``3 problems in 17 events``: both totals of an alerts section, with the caller's word for an event."""
    problems, events = alerts["problems"], alerts["events"]
    return f"{problems} problem{'s' * (problems != 1)} in {events} {event}{'s' * (events != 1)}"


def _line(one: dict, said: list[str]) -> str:
    """One entry of a group of alerts: its type, what is said of it, how often, since when and last seen."""
    first, last = (_short(one[end])[5:16] for end in ("first", "last"))
    if one["count"] == 1:
        seen = f"once, {last}"
    else:
        seen = f"{one['count']} times, {first} to {last[6:] if last[:5] == first[:5] else last}"
    return "  ".join(["", f"{one['type']:<20}", *said, seen])


def _problem_line(one: dict) -> str:
    """One problem: its type, its name, the other details that tell it apart, how often, since when and last seen."""
    from .task_recheck import _clip
    about = dict(one["about"])
    name = next((about.pop(known) for known in _PROBLEM_NAMES if about.get(known)), "")
    details = ", ".join(f"{detail} {value}" for detail, value in about.items())
    return _line(one, [_clip(visible(str(part)), _PROBLEM_WIDTH) for part in (name, details) if part])


def _problem_lines(alerts: dict) -> list[str]:
    """The problems of one group of alerts that the text shows, and how to list the rest."""
    shown = alerts["shown"][:TEXT_ROW_LIMIT]
    lines = [_problem_line(one) for one in shown]
    if alerts["problems"] > len(shown):
        lines.append(f"    ... the {len(shown)} seen last of {alerts['problems']} problems; "
                     f"every event: {alerts['list_command']}")
    return lines


def _computer_lines(computer: dict, none: str) -> list[str]:
    """The computer's group of a manager's alerts, with who can read the texts."""
    shown, events = computer["shown"], computer["events"]
    if not events:
        return [f"  COMPUTER: {none}"]
    lines = [_line(one, []) for one in shown[:TEXT_ROW_LIMIT]]
    if more := len(shown) - len(lines):
        lines.append(f"  ... and {more} more kind{'s' * (more > 1)}, seen before these")
    lines.append(f"  The texts are the operator's to read: `{computer['operator_command']}`.")
    return [f"  COMPUTER: {events} critical event{'s' * (events > 1)}", *(f"  {line}" for line in lines)]


def _by_workstream(shown: list, items: list):
    """The WORK rows grouped by workstream (#1053), as (header, item) pairs.

    A group stands in its oldest shown task's place and keeps oldest first
    inside it; the tasks in no workstream group under "no workstream". Each
    header counts its group's open tasks, and says how many of them are shown
    when the row limit cut some.
    """
    totals: dict = {}
    for item in items:
        totals[item.get("workstream_id")] = totals.get(item.get("workstream_id"), 0) + 1
    groups: dict = {}
    for item in shown:
        groups.setdefault(item.get("workstream_id"), []).append(item)
    for workstream_id, members in groups.items():
        label = f"workstream {workstream_id}" if workstream_id else "no workstream"
        total = totals[workstream_id]
        count = f"{total}" if len(members) == total else f"{len(members)} of {total}"
        yield f"  {label}: {count} open task(s)", members[0]
        for item in members[1:]:
            yield None, item


def format_brief(brief: dict) -> str:
    """Sectioned plain text. Degraded fields are marked at the section header
    AND listed in full at the end — the inline marker is where the reader's eye
    already is, the block is where the detail belongs."""
    deg = brief.get("degraded", [])

    def mark(section: str) -> str:
        """Marker for a section header, covering its sub-fields too — the
        scope rule (a degradation on ``work.attention`` still degrades the
        WORK header) lives in ``_section_degraded``, shared with the
        boot renderer: a separately-worded copy per renderer is how that
        invariant dies in one of them silently."""
        entries = _section_degraded(deg, section)
        if not entries:
            return ""
        issues = ", ".join(sorted({e["issue"] for e in entries}))
        return f"  [degraded: {issues}]"

    def rows(items: list) -> tuple[list, list[str]]:
        """First TEXT_ROW_LIMIT items, plus a disclosure line when truncated.

        Silent truncation reads as exhaustive coverage; a capped section that
        does not say so misrepresents what was read.
        """
        if len(items) <= TEXT_ROW_LIMIT:
            return items, []
        return items[:TEXT_ROW_LIMIT], [
            f"    ... showing the oldest {TEXT_ROW_LIMIT} of {len(items)} "
            f"— full list in --json"
        ]

    out: list[str] = []
    out.append(
        f"BRIEF — {brief['bot']} @ {brief['fleet']}   {_short(brief['generated_at'])}"
    )
    if brief.get("pause"):
        out.append(f"  {brief_pause_line(brief['pause'])}")
    out.extend(f"  {reading_line(reading)}" for reading in brief.get("usage_readings", ()))
    if deg:
        out.append(f"  ! {len(deg)} degraded field(s) — see DEGRADED below")
    out.append("")

    m = brief.get("mission") or {}
    out.append("MISSION")
    # Fleet anchor first when the bot has its own: "the mission this fleet
    # serves" is the frame, the bot's line is its slice of it.
    if m.get("fleet_anchor") and m.get("fleet_anchor") != m.get("anchor"):
        out.append(f"  fleet:    {m['fleet_anchor']}")
    if m.get("anchor"):
        out.append(f"  {m['anchor']}")
    if m.get("charter"):
        out.append(f"  charter:  {m['charter']}")
    for p in m.get("projects", []):
        line = f"  project:  {p['project']}"
        if p.get("directory"):
            line += f" in {p['directory']}"
        if p.get("mission_file"):
            line += f" -> {p['mission_file']}"
        out.append(line)
    out.append("")

    if "bots" in brief:
        from .brief_bots import bot_lines
        out += [*bot_lines(brief["bots"], TEXT_ROW_LIMIT, mark("bots")), ""]

    work = brief.get("work")
    out.append(f"WORK{mark('work')}")
    if not work:
        out.append("  (unavailable — see DEGRADED)")
    else:
        items = work["items"]
        scope = "fleet intake" if work["scope"] == "fleet" else "assigned to this bot"
        out.append(f"  {scope}: {len(items)} open task(s)")
        left = sum(1 for item in items if item["assignment"] and item["assignment"]["left_team"])
        if left:
            out.append(f"  {left} of them with a bot that isn't on the team any more: {HAND_ON}")
        shown, more = rows(items)
        for header, item in _by_workstream(shown, items):
            if header:
                out.append(header)
            out.append(
                f"    {item['task_id']}  {item['state']}  {_row_text(item['title'])}"
            )
            assignment = item["assignment"]
            if assignment:
                attention = item["attention"]
                status = attention["status"] if attention else "unavailable"
                told = assignment["instructions_state"] if assignment["state"] == "assigned" else None
                out.append(
                    f"      assignment {assignment['assignment_id']}"
                    f"  due {_short(item['deadline'])}  attention {status}"
                    + (f"  instructions {told}" if told else "")
                    + (f"  {assignment['left_team']} left the team" if assignment["left_team"] else "")
                )
                if told in _INSTRUCTIONS_NOTES:
                    out.append(f"      {_INSTRUCTIONS_NOTES[told]}")
                if attention and attention.get("past_due"):
                    out.append("      PAST DUE (literal deadline; watchdog status above)")
                note = _WATCH_NOTES.get((status, attention.get("reason"))) if attention else None
                if note:
                    out.append(f"      {note}")
            if item["historical_references"]:
                out.append(
                    "      historical references: "
                    + ", ".join(item["historical_references"])
                )
        out.extend(more)
        issues = work["issues"]
        if issues:
            out.append(f"  unresolved history: {len(issues)} issue(s)")
            shown_issues, more_issues = rows(issues)
            for issue in shown_issues:
                out.append(
                    f"    {issue['code']} task={issue['task_id']}"
                    f" assignment={issue['assignment_id'] or '—'}"
                )
            out.extend(more_issues)
        if items:
            out.append("  inspect: claudlobby task show TASK_ID")
            out.append("           claudlobby assignment show ASSIGNMENT_ID")
    out.append("  current escalations: claudlobby fleet inbox")
    out.append("")

    w = brief.get("workstreams") or {}
    out.append(f"WORKSTREAMS{mark('workstreams')}")
    if not w:
        out.append("  (unavailable — see DEGRADED)")
    else:
        if not w.get("active"):
            out.append("  (none active)")
        shown, more = rows(w["active"])
        # The JSON may itself be a cut (WORKSTREAM_ROW_LIMIT): then count against
        # the whole list, and name the door that lists it.
        cut = next((d for d in deg if d["field"] == "workstreams.active" and d.get("count")), None)
        if cut:
            more = [f"    ... showing the oldest {len(shown)} of {cut['count']}"
                    f" — list them all with {WORKSTREAMS_LIST_COMMAND}"]
        for e in shown:
            flags = []
            if e["stalled"]:
                flags.append("STALLED")
            if e["lease_expired"]:
                flags.append("LEASE EXPIRED")
            suffix = ("  " + " ".join(flags)) if flags else ""
            out.append(
                f"  {e['id']:<28} owner={e['owner_bot'] or '—':<10} "
                f"next: {e['next'] or '—'}{suffix}"
            )
        out.extend(more)
        if w.get("blocked"):
            out.append("  BLOCKED WAITS")
            for item in w["blocked"]:
                age = f"{item['age_seconds']}s" if item["age_seconds"] is not None else "unknown age"
                out.append(f"  {item['id']} waiting_on={item['waiting_on'] or 'unknown'} "
                           f"age={age} note={item['note'] or '—'}")
    out.append("")

    r = brief.get("reports") or {}
    if not r:
        # Never render a count here: "unacked (0)" over a plane that could not be read is
        # precisely the all-clear this section exists to stop being wrong about.
        out.append(f"REPORTS{mark('reports')}")
        out.append("  (unavailable — see DEGRADED)")
    else:
        count = r["count"]
        out.append(f"REPORTS — unacked ({count}){mark('reports')}")
        if r.get("cursor"):
            out.append(f"  since {_short(r['cursor'])}")
        if "unacked" not in r:
            if count:
                out.append("  counted, not listed: they are the fleet manager's to act on")
        else:
            # The JSON may itself be a cut (REPORT_ROW_LIMIT), so the disclosure
            # counts against `count`, and the full list is the reports door.
            shown = r["unacked"][:TEXT_ROW_LIMIT]
            for row in shown:
                out.append(
                    f"  {_short(row['ts'])}  {(row['bot'] or '?'):<12} "
                    f"{(row['status'] or '?'):<10} {(row['summary'] or '')[:60]}"
                )
            if count > len(shown):
                out.append(f"    ... showing the oldest {len(shown)} of {count}")
        if count:
            out.append(f"  -> {r['list_command']}")
            if "unacked" in r:
                out.append("     claudlobby fleet reports ack --through ACK_CURSOR --request-id UUID")
    out.append("")

    alerts, gaps = brief.get("alerts") or {}, _section_degraded(deg, "alerts")
    if not alerts or any(entry["mode"] == "omitted" for entry in gaps):
        out.append(f"ALERTS{mark('alerts')}")
        out.append("  (unavailable — see DEGRADED)")
    else:
        window = f"last {alerts['window_hours']}h, UTC{mark('alerts')}"
        whole = _alerts_read_whole(gaps)
        if alerts["problems"]:
            out.append(f"ALERTS: {problems_text(alerts, 'critical event')}, {window}")
        elif whole:
            out.append(f"ALERTS: none in the {window}")
        else:
            out.append(f"ALERTS: no critical event in what could be read of the {window}")
        out.extend(_problem_lines(alerts))
        if team := alerts.get("team"):
            none = "none" if whole else "no critical event in what could be read"
            out.append(f"  TEAM: {problems_text(team, 'critical event') if team['problems'] else none}")
            out.extend(f"  {line}" for line in _problem_lines(team))
            out.extend(_computer_lines(alerts["computer"], none))
    out.append("")
    problems = brief.get("key_problems", [])
    if any(entry["mode"] == "omitted" for entry in _section_degraded(deg, "key_problems")):
        out.append(f"KEY PROBLEMS{mark('key_problems')}")
        out.append("  (unavailable — see DEGRADED)")
        out.append("")
    elif problems:
        out.append(f"KEY PROBLEMS — keys a bot needs that do not work ({len(problems)}){mark('key_problems')}")
        for p in problems:
            out.append(f"  {p.get('label') or p.get('key')} ({p.get('where') or p.get('level')}): "
                       f"{p.get('result')} since {_short(p.get('since'))}; bots: "
                       f"{', '.join(p.get('bots') or ()) or '-'}")
            if p.get("fix"):
                out.append(f"    To fix: {p['fix']}")
        out.append("")
    if "usage" in brief:
        usage = brief["usage"]
        counts = usage["usage"]
        coverage = usage["coverage"]
        out.append("USAGE — Claude transcript token counts")
        out.append(f"  {usage['window']['since']} to {usage['window']['until']}")
        out.append(f"  input={counts['input_tokens']} output={counts['output_tokens']} "
                   f"cache-write={counts['cache_creation_input_tokens']} "
                   f"cache-read={counts['cache_read_input_tokens']} "
                   f"turns={counts['turns']}")
        out.append(f"  coverage={coverage['status']} files={coverage['files_read']} "
                   f"skipped>={coverage['files_skipped_at_least']} "
                   f"issues={','.join(coverage['issues']) or '-'}")
        out.append("  quota=unavailable (no provider observation)")
        context = brief.get("context")
        if context is not None:
            out.append(f"  context now: {context['tokens']:,} tokens (the newest main-chain call, "
                       f"{context['at']})" if context["tokens"] is not None else
                       f"  context now: unknown ({context['reason']})")
        out.append("")
    if deg:
        out.append("DEGRADED — fields this door will not serve as plain truth")
        for e in deg:
            out.append(f"  {e['field']:<14} {e['mode']:<8} {e['issue']}  {e['reason']}")
        out.append("")

    return "\n".join(out)


# --- shared degraded-marker helpers (both renderers) ---------------------------


def _section_degraded(deg: list[dict], section: str) -> list[dict]:
    """Degradations scoped to ``section``, INCLUDING its sub-fields.

    The prefix match is the load-bearing half: a degradation scoped to
    ``work.attention`` still degrades the WORK section — without it a
    clean header floats above a zero that is not a measurement at all, the one
    output this door must never produce. Both renderers consume this; a
    separately-worded copy in each is how the invariant dies in one of them
    silently.
    """
    return [
        e for e in deg if e["field"] == section or e["field"].startswith(section + ".")
    ]


def _alerts_read_whole(gaps: list[dict]) -> bool:
    """Whether a group of alerts with no problem may be called "none": nothing but the section's own bounds
    stands against it. #2109 is its bound, always there. #1600 with a number is a group whose list was cut: such
    a group is never empty, so what is said of an empty one does not hang on it."""
    return all(entry["issue"] == "#2109" or (entry["issue"] == "#1600" and entry.get("count")) for entry in gaps)


def _degraded_mark(entries: list[dict]) -> str:
    """`` [degraded: #x, #y]`` for a section header, or ``""`` when clean."""
    if not entries:
        return ""
    return f" [degraded: {', '.join(sorted({e['issue'] for e in entries}))}]"


# --- the boot payload (#1102 R3 / M1, locked fork R3-F1: O-B+r) ---------------

# Render-time budget for the boot payload, in characters (~4 chars/token, so
# ~250 tokens). Enforced by dropping DETAIL lines lowest-priority-first — never
# the header, the empty/degraded provenance lines, the overflow disclosure, or
# the door line, which are cap-exempt: coverage honesty must not lose by cap
# arithmetic. The constant lives here, alone, so the canary can move it.
BOOT_CHAR_BUDGET = 1000

# Detail rows the boot payload will print across all work states.
# Priority when over: ORPHANED first (the respawned session reading this
# payload is the ONLY natural consumer of the orphan door — dispatch delivery
# is ephemeral tmux and the party that should act no longer exists anywhere
# else), then overdue, then open oldest-first.
BOOT_DETAIL_LIMIT = 3

# The pause line is cap-exempt, so its reason is clipped as a row's title is (#2065).
BOOT_PAUSE_REASON_LIMIT = 80

# What an ORPHANED row means, said once above the rows (#2546). The session reading
# this payload holds the assignment, and its own progress report is what clears
# the status. Cap-exempt like the header; the 45 minutes is the matcher's
# DEFAULT_PROGRESS_GRACE_S, pinned by tests/test_assignee_attention.py.
BOOT_ORPHANED_HINT = ("  orphaned: past its deadline, issued to a session that has since restarted; "
                      "assignment progress clears it for 45 minutes by default")


def boot_provenance(paths: Paths, now: int, *, fleet_name: str | None = None,
                    viewer: str | None = None,
                    selected_identity: tuple[str, str] | None = None) -> dict:
    """Canonical task history and registry facts for the boot no-work line."""
    from .task_state import read_tasks
    from .workstreams import lease_days_env

    plane, note = plane_session(paths, fleet_name)
    if plane is None:
        return {"work": {"state": "unreachable", "note": note},
                "registry": {"present": False, "note": note}}
    conn, pr, fleet = plane.conn, plane.pr, plane.fleet
    try:
        conn.execute("BEGIN")
        plane.roster = pr.roster(conn, fleet)
        if selected_identity is not None:
            if viewer is None:
                raise ValueError("selected brief provenance requires a viewer")
            _assert_selected_identity(plane, fleet, viewer, selected_identity)
        snapshot = read_tasks(conn, fleet_uid=pr.fleet_uid(conn, fleet))
        ever = len(snapshot.tasks)
        recent = sum(
            1 for task in snapshot.tasks
            if (epoch := _epoch(task.occurred_at)) is not None
            and epoch >= now - 24 * 3600
        )
        entries = len(pr.workstream_registry(
            conn, fleet, lease_days=lease_days_env(), tasks=snapshot.tasks).get("workstreams", {}))
    except BriefIdentityMismatch:
        raise
    except Exception as exc:
        return {"work": {"state": "unreachable", "note": str(exc)},
                "registry": {"present": False, "note": str(exc)}}
    finally:
        conn.close()
    return {"work": {"state": "ok", "tasks_ever": ever, "tasks_24h": recent,
                     "history_issues": len(snapshot.issues)},
            "registry": {"present": True, "entries": entries}}


def _by_urgency(items: list) -> list:
    """Canonical tasks with the most urgent observations first: orphaned, overdue, queued, the rest."""
    def priority(item: dict) -> int:
        if item["state"] == "queued":
            return 2
        observation = item["attention"] or {}
        return {
            "orphaned": 0, "overdue": 1, "unknown": 3,
            "past_due": 4, "not_due": 5,
        }.get(observation.get("status"), 3)

    return sorted(items, key=lambda item: (priority(item), item["admitted_at"]))


def _boot_detail_lines(work: dict, now: int) -> tuple[list[str], int]:
    """At most three canonical tasks, with the most urgent observations first."""
    ordered = _by_urgency(work["items"])
    lines = []
    for item in ordered[:BOOT_DETAIL_LIMIT]:
        assignment = item["assignment"]
        observation = item["attention"] or {}
        status = "queued" if assignment is None else observation.get("status", "attention unavailable")
        sent_at = assignment["dispatched_at"] if assignment else item["admitted_at"]
        age_s = max(0, now - (_epoch(sent_at) or now))
        age = f"{age_s // 3600}h" if age_s >= 3600 else f"{age_s // 60}m"
        assignment_id = f" / {assignment['assignment_id']}" if assignment else ""
        note = ""
        if status == "overdue":
            overdue_s = observation.get("elapsed_past_deadline_s") or 0
            note = f" (+{overdue_s // 60}m past deadline)"
        lines.append(f"  {status.upper()} {item['task_id']}{assignment_id} — {age} old{note}:"
                     f" {_row_text(item['title'])}")
    return lines, max(0, len(ordered) - BOOT_DETAIL_LIMIT)


def format_boot_brief(brief: dict, prov: dict, *, left_alone: str | None = None) -> str:
    """Bounded SessionStart pointer to canonical work and its read limitations. ``left_alone`` is a manager's line
    about the bots of its team that have a note to leave them alone (``brief_bots.left_alone_at_start``). Like the
    pause line it counts towards the budget and is never dropped."""
    bot = brief["bot"]
    door = (f"full state: claudlobby brief --bot {bot} [--json]"
            " | current escalations and unseen reports: claudlobby fleet inbox")
    header = (
        f"fleet-brief — {bot} @ {brief['fleet']} "
        f"(as of {_short(brief['generated_at'])}, schema {brief['schema']})"
    )
    work_deg = _section_degraded(brief.get("degraded", []), "work")
    issues = ", ".join(sorted({entry["issue"] for entry in work_deg}))
    mark = f" [degraded: {issues}]" if issues else ""
    work = brief.get("work")
    exempt: list[str] = [header]
    if brief.get("pause"):
        exempt.append(brief_pause_line(brief["pause"], limit=BOOT_PAUSE_REASON_LIMIT))
    if left_alone:
        exempt.append(left_alone)
    detail: list[str] = []

    if not work:
        exempt.append(
            f"work UNAVAILABLE — {issues or 'see door'} "
            "(fail-closed, not zero) — see door"
        )
    else:
        items = work["items"]
        queued = sum(item["state"] == "queued" for item in items)
        overdue = sum(
            (item["attention"] or {}).get("status") == "overdue" for item in items)
        orphaned = sum(
            (item["attention"] or {}).get("status") == "orphaned" for item in items)
        history_issues = len(work["issues"])
        if items or history_issues:
            exempt.append(
                f"work: {len(items)} open, {queued} queued, {overdue} overdue, "
                f"{orphaned} orphaned, {history_issues} history issue(s){mark}"
            )
            if orphaned:
                exempt.append(BOOT_ORPHANED_HINT)
            detail, hidden = _boot_detail_lines(work, _epoch(brief["generated_at"]) or 0)
            if hidden:
                exempt.append(f"  (+{hidden} more — door)")
            if history_issues:
                exempt.append("  unresolved history — inspect full state")
        else:
            history = prov.get("work", {})
            if history.get("state") == "ok":
                source = (
                    f"plane: {history.get('tasks_ever', 0)} tasks ever, "
                    f"{history.get('tasks_24h', 0)} in 24h"
                )
            else:
                source = f"plane: {history.get('state', 'unknown')}"
            registry = prov.get("registry", {})
            if registry.get("present"):
                entries = registry.get("entries")
                registry_text = (
                    f"registry: {entries} entr{'y' if entries == 1 else 'ies'}"
                    if entries is not None else "registry: present (unreadable)"
                )
            else:
                registry_text = "registry: unreachable"
            exempt.append(
                f"no open tasks for this bot ({source}); "
                f"{registry_text}{mark}"
            )

    dropped = 0
    def _render() -> str:
        parts = list(exempt) + detail
        if dropped:
            parts.append(f"  (+{dropped} more capped — door)")
        parts.append(door)
        return "\n".join(parts)

    while len(_render()) > BOOT_CHAR_BUDGET and detail:
        detail.pop()
        dropped += 1
    return _render()


# --- the answer of limited size for a fresh start (`brief --start`, #4140) ---------------

START_ROWS = 10      # tasks, workstreams, bots
START_SHORT = 5      # blocked waits with a note, reports, problems of one alert group, kinds of the
                     # computer's alerts, key problems, project files, history issues
START_IDS = 3        # open task IDs of one workstream
START_CHARS = 200    # a task's title, a report's summary, the step that fixes a key problem, one problem's line
START_TEXT = 80      # every other free text
START_SIZE = 31_500  # the whole brief as `--json` writes it; the command prints some 400 characters around it
START_INBOX_COMMAND = "claudlobby --json fleet inbox"
START_MISSION_NOTE = "The mission paragraphs are in this bot's CLAUDE.md."
_FULL_BRIEF = "claudlobby --json brief"


def _cut(text, limit: int = START_TEXT):
    if not isinstance(text, str) or len(text) <= limit:
        return text
    return text[:limit - 1] + "…"


def _written(value) -> int:
    """The characters of ``value`` as ``--json`` writes it."""
    return len(json.dumps(value, sort_keys=True, separators=(",", ":")))


def _part(rows: list, limit: int, command: str, row=lambda one: one) -> dict:
    """The first ``limit`` rows, how many there are, and the command that lists them all."""
    items = [row(one) for one in rows[:limit]]
    return {"total": len(rows), "shown": len(items), "items": items, "list_command": command}


def _start_task(item: dict, lead: bool) -> dict:
    assignment, attention = item["assignment"] or {}, item["attention"]
    named = {"bot": (attention or {}).get("bot")} if lead else {}  # a worker's tasks are all its own
    return {**named, "task_id": item["task_id"], "assignment_id": assignment.get("assignment_id"),
            "workstream_id": item["workstream_id"], "state": item["state"], "deadline": item["deadline"],
            "attention": None if attention is None else {"status": attention.get("status"),
                                                         "reason": _cut(attention.get("reason"))},
            "instructions_state": assignment.get("instructions_state"), "title": _cut(item["title"], START_CHARS)}


def _start_group(group: dict) -> dict:
    """One group of alerts: its counts, and a line for each of the problems seen last."""
    part = _part(group["shown"], START_SHORT, group["list_command"], lambda one: _cut(_problem_line(one), START_CHARS))
    return {**part, "total": group["problems"], "events": group["events"]}


def start_view(brief: dict) -> dict:
    """The full brief (built with ``whole=True``) as a fresh session reads it. A pure cut: nothing is read here.

    Every list that is cut says how many there are and names the command that lists them all. A part that could
    not be read is ``{}`` or None, with its entry in ``degraded``, never an empty list. ``overdue`` and
    ``orphaned`` are what was found: where none was found and an assigned task's status is not known, they are
    None, and ``deadline_unknown`` says how many such tasks there are. The pause, ``degraded``, the ID of every
    blocked wait and every bot left alone are never cut. No number is given for the questions that wait for a
    person, because the full brief does not read them: the command is always named instead.
    """
    degraded = brief["degraded"]
    unread = {entry["field"] for entry in degraded if entry["mode"] == "omitted"}
    work, streams = brief.get("work") or {}, brief.get("workstreams") or {}
    reports, alerts = brief.get("reports") or {}, brief.get("alerts") or {}
    counts = dict.fromkeys(("open", "queued", "overdue", "orphaned", "deadline_unknown", "blocked",
                            "workstreams", "unread_reports", "alert_events"))

    tasks, shown_titles = {}, set()
    if work:
        items = work["items"]
        watched = [(item["attention"] or {}).get("status") for item in items if item["assignment"]]
        unknown = sum(status in (None, "unknown") for status in watched)
        # A number found is kept. Finding none is a zero only when every status is known.
        counts.update(open=len(items), queued=sum(item["state"] == "queued" for item in items),
                      overdue=watched.count("overdue") or (None if unknown else 0),
                      orphaned=watched.count("orphaned") or (None if unknown else 0),
                      deadline_unknown=unknown, blocked=sum(item["state"] == "blocked" for item in items))
        command = "claudlobby --json task list" + ("" if work["scope"] == "fleet" else f" --bot {brief['bot']}")
        ordered = _by_urgency(items)
        shown_titles = {item["title"] for item in ordered[:START_ROWS]}
        lead = work["scope"] == "fleet"
        tasks = {"scope": work["scope"],
                 **_part(ordered, START_ROWS, command, lambda item: _start_task(item, lead)),
                 "history_issues": _part(work["issues"], START_SHORT, command,
                                         lambda one: {"code": one["code"], "task_id": one["task_id"]})}

    def stream(entry: dict) -> dict:
        open_tasks = entry["open_task_ids"]
        row = {"id": entry["id"], "owner_bot": entry["owner_bot"], "next": _cut(entry["next"]),
               "lease_expires_ts": entry["lease_expires_ts"], "stalled": entry["stalled"],
               "lease_expired": entry["lease_expired"],
               "open_tasks": {"total": len(open_tasks), "ids": open_tasks[:START_IDS]}}
        if entry["title"] not in shown_titles:  # said once: a task's own workstream carries its title
            row["title"] = _cut(entry["title"])
        return row

    workstreams, blocked_waits = {}, {}
    if streams:
        counts["workstreams"] = len(streams["active"])
        first = sorted(streams["active"], key=lambda one: not (one["stalled"] or one["lease_expired"]))
        workstreams = _part(first, START_ROWS, WORKSTREAMS_LIST_COMMAND, stream)
        blocked_waits = {**_part(streams["blocked"], START_SHORT, WORKSTREAMS_LIST_COMMAND,
                                 lambda one: {"id": one["id"], "owner_bot": one["owner_bot"],
                                              "title": _cut(one["title"]), "blocked_at": one["blocked_at"],
                                              "waiting_on": _cut(one["waiting_on"]), "note": _cut(one["note"])}),
                         "more_ids": [one["id"] for one in streams["blocked"][START_SHORT:]]}

    served_reports = {}
    if reports:
        counts["unread_reports"] = reports["count"]
        served_reports = {"total": reports["count"], "cursor": reports["cursor"],
                          "list_command": reports["list_command"]}
        if "unacked" in reports:
            rows = [{"ts": one["ts"], "bot": one["bot"], "status": one["status"], "task_id": one["task_id"],
                     "summary": _cut(one["summary"], START_CHARS)} for one in reports["unacked"][:START_SHORT]]
            served_reports.update(shown=len(rows), items=rows)

    served_alerts = {}
    if alerts and "alerts" not in unread:
        served_alerts = {"window_hours": alerts["window_hours"], "own": _start_group(alerts)}
        counts["alert_events"] = alerts["events"]
        if "team" in alerts:
            computer = alerts["computer"]
            kinds = computer["shown"][:START_SHORT]
            served_alerts.update(team=_start_group(alerts["team"]), computer={
                "events": computer["events"], "operator_command": computer["operator_command"],
                "total": len(computer["shown"]), "shown": len(kinds), "items": kinds})
            counts["alert_events"] += alerts["team"]["events"] + computer["events"]

    def key_problem(one: dict) -> dict:
        bots = one.get("bots") or ()
        names = ", ".join(bots)
        row = {"key": _cut(one.get("label") or one.get("key")), "result": _cut(one.get("result")),
               "since": one.get("since"), "bots": _cut(names), "fix": _cut(one.get("fix"), START_CHARS)}
        if row["bots"] != names:
            row["bot_count"] = len(bots)
        return row

    full_brief = f"{_FULL_BRIEF} --bot {brief['bot']}"  # without --bot it answers for whoever asks
    problems = None if "key_problems" in unread else _part(
        brief["key_problems"], START_SHORT, full_brief, key_problem)

    mission = brief["mission"]
    projects = mission["projects"]
    view = {
        "schema": brief["schema"], "view": "start", "bot": brief["bot"], "fleet": brief["fleet"],
        "pause": brief["pause"], "generated_at": brief["generated_at"], "counts": counts, "tasks": tasks,
        "questions_waiting": {"counted": False, "list_command": START_INBOX_COMMAND},
        "workstreams": workstreams, "blocked_waits": blocked_waits, "reports": served_reports,
        "alerts": served_alerts, "key_problems": problems,
        "usage_readings": None if "usage_readings" in unread else brief["usage_readings"],
        "mission": {"note": START_MISSION_NOTE, "charter": mission["charter"] or "none",
                    "projects": _part(projects, START_SHORT, full_brief) if projects else "none"},
        "degraded": degraded,
    }
    if "bots" in brief:
        view["bots"] = _start_bots(brief["bots"])
    # An ID stands in many rows and can be long. Where the whole would pass the size, the workstreams give up
    # rows, the least pressing first: how many there are and the command that lists them stay.
    while workstreams and workstreams["items"] and _written(view) > START_SIZE:
        workstreams["items"].pop()
        workstreams["shown"] -= 1
    return view


def _start_bots(section: dict) -> dict:
    if not section:
        return {}
    rows = section["items"]
    part = _part(rows, START_ROWS, "claudlobby --json fleet status",
                 lambda row: {"bot": row["bot"], "group": row["group"], "state": row["state"], "open": row["open"]})
    part["left_alone"] = [{"bot": row["bot"], "until": row["left_alone"]["until"], "by": row["left_alone"]["by"],
                           "reason": _cut(row["left_alone"]["reason"])} for row in rows if row["left_alone"]]
    return {"observed_at": section["observed_at"], **part}


def _plain(value) -> str:
    """A record's free text for the short form: one line, with what would act on a screen written out."""
    return visible(" ".join(str(value).split()))


def format_start_brief(view: dict) -> str:
    """The same cuts as plain text. A section that was read in part is marked, as in the full form."""
    def said(value) -> str:
        return "unknown" if value is None else str(value)

    def of(part: dict) -> str:
        return f"{part.get('shown', 0)} of {part['total']} — all: {part['list_command']}"

    degraded = view["degraded"]

    def mark(field: str) -> str:
        return _degraded_mark(_section_degraded(degraded, field))

    out = [f"BRIEF (start) — {view['bot']} @ {view['fleet']}   {_short(view['generated_at'])}"]
    if view["pause"]:
        out.append(f"  {_plain(brief_pause_line(view['pause']))}")
    out.extend(f"  {reading_line(reading)}" for reading in view["usage_readings"] or ())
    if degraded:
        out.append(f"  ! {len(degraded)} degraded field(s) — see DEGRADED below")
    out.append("  " + "  ".join(f"{name.replace('_', ' ')} {said(n)}" for name, n in view["counts"].items()))
    if unknown := view["counts"]["deadline_unknown"]:
        out.append(f"  overdue or orphaned: not known for {unknown} assigned task{'s' * (unknown > 1)}")
    out.append(f"  questions waiting for a person are not counted here: {view['questions_waiting']['list_command']}")

    def section(title: str, field: str, part, lines) -> None:
        if not part:
            out.append(f"{title}: unavailable — see DEGRADED{mark(field)}")
            return
        out.append(f"{title} ({of(part)}){mark(field)}")
        out.extend(lines(part))

    section("TASKS", "work", view["tasks"], lambda part: [
        f"  {one['task_id']}  " + (f"{one['bot'] or '-'}  " if "bot" in one else "") + f"{one['state']}  "
        f"{(one['attention'] or {}).get('status') or '-'}  due {_short(one['deadline'])}"
        f"  instructions {one['instructions_state'] or '-'}"
        f"  assignment {one['assignment_id'] or '-'}  {_plain(one['title'] or '')}"
        for one in part["items"]])
    issues = (view["tasks"] or {}).get("history_issues")
    if issues and issues["total"]:
        out.append(f"HISTORY ISSUES ({of(issues)}){mark('work')}")
        out.extend(f"  {one['code']} task={one['task_id']}" for one in issues["items"])
    section("WORKSTREAMS", "workstreams", view["workstreams"], lambda part: [
        f"  {one['id']}  next: {_plain(one['next'] or '—')}  lease {_short(one['lease_expires_ts'])}"
        + ("  STALLED" if one["stalled"] else "") + ("  LEASE EXPIRED" if one["lease_expired"] else "")
        + f"  open tasks ({one['open_tasks']['total']}): {', '.join(one['open_tasks']['ids']) or '-'}"
        + (f"  {_plain(one['title'])}" if one.get("title") else "")
        for one in part["items"]])
    section("BLOCKED WAITS", "workstreams", view["blocked_waits"], lambda part: [
        *(f"  {one['id']} waiting_on={_plain(one['waiting_on'] or 'unknown')} note={_plain(one['note'] or '—')}"
          for one in part["items"]),
        *([f"  also waiting: {', '.join(part['more_ids'])}"] if part["more_ids"] else [])])
    reports = view["reports"]
    if not reports:
        out.append(f"REPORTS: unavailable — see DEGRADED{mark('reports')}")
    elif "items" not in reports:
        out.append(f"REPORTS: {reports['total']} unread, not listed here — all: "
                   f"{reports['list_command']}{mark('reports')}")
    else:
        out.append(f"REPORTS unread ({of(reports)}){mark('reports')}")
        out.extend(f"  {_short(one['ts'])}  {one['bot']}  {one['status']}  {_plain(one['summary'] or '')}"
                   for one in reports["items"])
    alerts = view["alerts"]
    if not alerts:
        out.append(f"ALERTS: unavailable — see DEGRADED{mark('alerts')}")
    else:
        whole = _alerts_read_whole(_section_degraded(degraded, "alerts"))
        none = "none" if whole else "no critical event in what could be read"
        for name in ("own", "team"):
            if group := alerts.get(name):
                out.append(f"ALERTS {name}, last {alerts['window_hours']}h ({of(group)}){mark('alerts')}")
                out.extend(f"  {line}" for line in group["items"] or [none])
        if computer := alerts.get("computer"):
            out.extend(_computer_lines({**computer, "shown": computer["items"]}, none))
            if computer["total"] > computer["shown"]:
                out.append(f"    ... the {computer['shown']} seen last of {computer['total']} kinds")
    section("KEY PROBLEMS", "key_problems", view["key_problems"], lambda part: [
        f"  {_plain(one['key'])}: {_plain(one['result'])}; bots: {_plain(one['bots'] or '-')}"
        + (f" ({one['bot_count']} bots)" if "bot_count" in one else "")
        + f"; to fix: {_plain(one['fix'] or '-')}"
        for one in part["items"]])
    if "bots" in view:
        section("BOTS", "bots", view["bots"], lambda part: [
            *(f"  {one['bot']}  {one['state']}  open {said(one['open'])}" for one in part["items"]),
            *(f"  left alone: {one['bot']} until {one['until']}" for one in part["left_alone"])])
    mission = view["mission"]
    out.append(f"MISSION: {mission['note']}  charter: {_plain(mission['charter'])}")
    if mission["projects"] == "none":
        out.append("  project files: none")
    else:
        out.append(f"  project files ({of(mission['projects'])})")
        out.extend(f"  project {one['project']}: {_plain(one['mission_file'] or one['directory'])}"
                   for one in mission["projects"]["items"])
    for entry in degraded:
        out.append(f"DEGRADED {entry['field']} {entry['mode']} {entry['issue']}  {_plain(entry['reason'])}")
    return "\n".join(out)
