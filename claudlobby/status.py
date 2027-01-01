"""Fleet health dashboard — ``claudlobby status``.

Aggregates live state from three sources:

1. **tmux** — session presence (alive or not)
2. **systemd / launchd** — service supervision state
3. **the plane** — canonical Task assignments and newest ``bot.heartbeat`` sample (last heartbeat
   + pane state, BUSY/IDLE) and the heartbeat series behind the utilization
   columns (F18 closure R2b; keepalive.log is gone). A plane that cannot answer
   renders those columns ``unknown``, flags health ``?`` and says why under the
   table — never blank-as-healthy.

Output is a one-screen table for the operator's morning check.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import FleetConfig
from .plane.presence import derive_presence
from .paths import Paths, tmux_socket_for_bot
from .claude_signin import signed_out
from . import first_use, leave_alone, planned_restart, screen_menu, session_process, session_release, stop_request
from .stop_record import read_stop, stop_evidence, unit_installed
from .task_queries import read_instructions
from .task_state import TaskSnapshot
from .task_work_queries import CurrentWork, read_fleet_work
from .turn_marks import RUNNING, last_turn, quiet_since, turn_marks
from .uptime import _fmt_duration
from .waiting_messages import message_ids

log = logging.getLogger("claudlobby.status")

# -- Heartbeat age thresholds (seconds) ------------------------------------
_HEARTBEAT_FRESH_SECS = 120  # < 2 min: green, healthy
_HEARTBEAT_WARN_SECS = 600  # < 10 min: default color
_HEARTBEAT_STALE_SECS = 3600  # < 1 hr: yellow warning; beyond = yellow hours

# -- ANSI helpers (disabled when NO_COLOR set or not a tty) ----------------

_COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ


def _sgr(code: str, text: str) -> str:
    if not _COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"


def _green(t: str) -> str:
    return _sgr("32", t)


def _yellow(t: str) -> str:
    return _sgr("33", t)


def _red(t: str) -> str:
    return _sgr("31", t)


def _dim(t: str) -> str:
    return _sgr("2", t)


def _bold(t: str) -> str:
    return _sgr("1", t)


# -- Data collection -------------------------------------------------------

# SubState sentinel for "nobody got an answer" — the supervisor was unreachable,
# too slow, or never asked. Whether the unit is up is UNKNOWN, not false, and it
# is rendered as a third state rather than as a failure (#1044).
#
# Deliberately NOT the string "unknown": systemd reports a literal SubState of
# "unknown" from a call that SUCCEEDED, and conflating a real answer with the
# absence of one is the inverse of this bug.
_SVC_UNDETERMINED = "undetermined"

#: Of a bot whose look at tmux got no answer: `fleet status`, `bot status` and the brief's BOTS say it alike.
SESSION_SILENT = "its session did not answer"
_SILENT_NOTE = f"{SESSION_SILENT}, so whether it runs is not known"


@dataclass(frozen=True)
class OpenAssignment(CurrentWork):
    #: How far its instructions got (task_queries.read_instructions); None when the record can't tell.
    instructions_state: str | None = None


@dataclass
class BotStatus:
    name: str
    state: str = "unknown"  # idle/working/blocked/signed_out/first_use/offline/unknown/stopped/restarting
    current_task: str | None = None
    # How many assignments are open: more than one means current_task is the
    # first by state, then latest transition, of several (#2179).
    open_assignments: int | None = None
    last_completed: str | None = None
    work_assignments: tuple[OpenAssignment, ...] = ()
    work_issues: tuple[dict, ...] = ()
    work_unavailable: str = ""
    #: Why no assignment's instructions_state could be read; "" when the read answered.
    instructions_unavailable: str = ""

    @property
    def work_unresolved(self) -> bool:
        return any(issue["blocking"] for issue in self.work_issues)
    # tmux
    tmux_alive: bool = False
    #: The look at the session got no answer, so whether it is there is not known; tmux_alive stays False.
    session_undetermined: bool = False
    # systemd/launchd
    service_active: bool = False
    # Defaults to the sentinel, not "": collect_fleet_status runs neither check
    # on a host that is not Linux and has no service label, and "we never asked"
    # must not render as "we asked and it is down".
    service_sub: str = _SVC_UNDETERMINED  # e.g. "running", "exited", "dead"
    # the plane's newest heartbeat sample
    last_heartbeat: datetime | None = None
    pane_state: str = ""  # BUSY/IDLE/UNKNOWN
    # why the plane could not answer — heartbeat, pane state and utilization
    # are then UNKNOWN, not absent; "" when it answered
    plane_unreachable: str = ""
    # utilization (populated by collect_fleet_status)
    busy_pct_24h: float | None = None
    idle_since: datetime | None = None
    busy_age_secs: int | None = None
    # #2243: a bot the stop door stopped (state "stopped"): when, by whom and why,
    # from the stop door's record
    stopped_since: str | None = None
    stopped_by: str | None = None
    stop_reason: str | None = None
    # the stop that waits for this bot's step to end (bot_stop.py), and whether the
    # every-minute job, which would finish it, has stopped looking
    stopping: stop_request.StopRequest | str | None = None  # or stop_request.UNREADABLE
    stopping_nobody_looks: bool = False
    # the note that nothing restarts or stops this bot for now (leave_alone.py)
    left_alone: leave_alone.Note | None = None
    # state "restarting": since when an update, which brings the bot back itself, has it on its list
    restarting_since: str | None = None
    # a turn that needs a look (#2206), None for every other: {"state", "since", "error"} (_turn)
    turn: dict | None = None
    # keepalive's last look at the screen of a bot whose session is up (screen_menu.py), None for every other
    screen: screen_menu.Look | None = None
    # state "signed_out": when Claude first refused this bot's sign-in
    signed_out_since: str | None = None
    # state "first_use": the screen of Claude's that its window waits at (first_use.py)
    # and what a person does about it
    first_use: first_use.FirstUse | None = None
    first_use_do: str | None = None
    # the live context (#2206): transcript_usage.current_context's answer,
    # tokens None with its reason when the transcript cannot answer; model
    # (#2979) is the same call's, None with them
    context: dict | None = None
    # the process of its session (#3262): how long it has run and the memory it holds; None without a session
    process: session_process.SessionProcess | None = None
    # the Claude Code release of that session, and of a new start (#3262); None without one, or for another CLI
    release: session_release.SessionRelease | None = None

    @property
    def service_undetermined(self) -> bool:
        """True when nothing ever answered, so up-or-down is not known."""
        return self.service_sub == _SVC_UNDETERMINED

    @property
    def at_a_menu(self) -> bool:
        """A menu or a question waits on its screen, and no other line says so already."""
        return self._screen_counts and self.screen.menu_since is not None

    @property
    def screen_unread(self) -> bool:
        """Nobody read its screen lately, so whether a menu waits there is not known."""
        return self._screen_counts and not self.screen.recent

    @property
    def _screen_counts(self) -> bool:
        return self.screen is not None and self.state not in {"signed_out", "first_use"}


def _current_service_observations(fleet, paths, bots):
    """Exact current Git native bindings; missing evidence stays undetermined."""
    from .active_config import read_current_config
    from .config_units import current_git_declarations
    from .supervision_inventory import collect_enrollment

    unknown = {bot: (False, _SVC_UNDETERMINED, None) for bot in bots}
    try:
        snapshot = read_current_config(paths.root, installation=paths.package.installation,
                                       revision=paths.package.source_revision)
        placement = snapshot.get("supervision")
        manager = placement["manager"] if placement else platform.system()
        declarations = current_git_declarations(snapshot, manager)
        selected = {bot: [row for row in declarations if row.fleet == fleet.name and row.bot == bot
                         and row.scope == "bot" and row.source.suffix in {".service", ".plist"}]
                    for bot in bots}
        if any(len(rows) != 1 for rows in selected.values()):
            return unknown
        names = frozenset(rows[0].source.name for rows in selected.values())
        inventory = collect_enrollment(paths.root, declarations, package=paths.package,
                                       only_names=names).require_complete()
        if inventory.manager != manager:
            return unknown
        result = dict(unknown)
        for bot, rows in selected.items():
            units = [unit for unit in inventory.units if unit.declaration == rows[0]]
            if len(units) != 1:
                continue
            unit = units[0]
            if placement:
                expected = str(Path(placement["directory"]) / rows[0].source.name)
                if any(saved.path != expected for saved in unit.installed):
                    continue
                if manager == "Darwin" and unit.target.rsplit("/", 1)[0] != placement["domain"]:
                    continue
            props = dict(unit.properties)
            state = props.get("ActiveState")
            if state not in {"active", "inactive", "failed", "activating", "deactivating"}:
                continue
            if props.get("LoadState") == "unloaded":
                state = "unloaded"  # launchd does not have the job, which is not a job whose launcher ended
            result[bot] = (state == "active", state, bool(unit.installed))
        return result
    except (OSError, ValueError, RuntimeError):
        return unknown


def service_running(observed: tuple, live: bool) -> bool:
    """Whether one bot's service runs, from its ``_current_service_observations`` answer and
    whether its session is live: the one rule of ``fleet status``, ``bot status`` and ``host doctor``.

    launchd's launcher may end while the bot's private session goes on, so on a Mac an enrolled,
    loaded job that reads inactive runs as long as its session does. The lifecycle owner's
    ``_confirm_running`` accepts the same case.
    """
    active, state, enrolled = observed
    return active or bool(enrolled and live and state == "inactive" and platform.system() == "Darwin")


def _check_tmux_sessions(fleet, paths, bots=None, unanswered: set[str] | None = None,
                         pids: dict[str, int | None] | None = None) -> set[str]:
    """Live bot session names across every per-bot tmux server.

    A bot whose look got no answer is not among them either; ``unanswered`` takes its name.
    ``pids`` takes the process of each live session, None where tmux names no single running one.

    Each bot runs its own server (``tmux -L <socket>``, socket == BOT_SERVICE),
    so a single global ``tmux ls`` is blind to every other socket. Query each
    declared bot's own socket (or only ``bots``) and union the live sessions.
    Relies on the pinned TMUX_TMPDIR (=/tmp, tmux's own default) so a socket
    name resolves to the server start-bot.sh created it on.
    """
    alive: set[str] = set()
    unanswered = set() if unanswered is None else unanswered
    for bot_id in (fleet.bots if bots is None else bots):
        environment = None
        try:
            if paths.package.installation is not None:
                from .supervision import build_supervision_spec
                spec = build_supervision_spec(fleet.bots[bot_id], fleet, paths)
                socket = spec.label
                environment = {**os.environ, "TMUX_TMPDIR": spec.environment["TMUX_TMPDIR"]}
            else:
                socket = tmux_socket_for_bot(paths.bot_runtime(bot_id)) or (
                    f"{fleet.service_prefix}.{bot_id}"
                )
        except (ValueError, OSError, RuntimeError) as exc:
            if paths.package.installation is not None:
                unanswered.add(bot_id)
                continue  # A missing committed target is not a guessed socket.
            if not isinstance(exc, ValueError):
                raise
            # SSOT resolver fail-fasts on a misconfigured bot when FLEET_NAME is
            # set; fall back to the canonical service-name socket so one bad bot
            # doesn't blank the whole dashboard.
            socket = f"{fleet.service_prefix}.{bot_id}"
        look = ["tmux", "-L", socket, "has-session", "-t", bot_id]
        if pids is not None:  # the pane's process is the session's own (start-bot.sh), and the same call names it
            look += [";", "list-panes", "-s", "-t", f"{bot_id}:", "-F", "#{pane_dead}:#{pane_pid}"]
        try:
            out = subprocess.run(
                look,
                capture_output=True, text=True, errors="replace",
                timeout=5, **({"env": environment} if environment is not None else {}),
            )
            if out.returncode == 0:
                alive.add(bot_id)
                if pids is not None:
                    only = re.fullmatch(r"0:([1-9][0-9]*)\n", out.stdout)
                    pids[bot_id] = int(only[1]) if only else None
        except (FileNotFoundError, subprocess.TimeoutExpired):
            unanswered.add(bot_id)
    return alive


def _check_systemd_service(bot_id: str, service_label: str = "") -> tuple[bool, str]:
    """Check systemd user unit. Returns (active, sub_state).

    Keys off the BOT_SERVICE label the installer names the unit after
    (``com.<fleet>.<bot>.service``), mirroring the launchd path; falls back to
    the bare bot id only for a pre-BOT_SERVICE bot.conf.
    """
    label = service_label or bot_id
    unit = f"{label}.service"
    try:
        out = subprocess.run(
            [
                "systemctl",
                "--user",
                "show",
                unit,
                "--property=ActiveState,SubState",
                "--no-pager",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if out.returncode != 0:
            return False, "not-found"
        props = {}
        for line in out.stdout.splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                props[k.strip()] = v.strip()
        active = props.get("ActiveState", "") == "active"
        sub = props.get("SubState", "unknown")
        return active, sub
    except (FileNotFoundError, subprocess.TimeoutExpired):
        # The 5s timeout expires under host load — exactly when this dashboard
        # gets read.
        return False, _SVC_UNDETERMINED


def _check_launchd_service(bot_id: str, service_label: str) -> tuple[bool, str]:
    """Check launchd service. Returns (active, sub_state)."""
    try:
        out = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{service_label}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if out.returncode != 0:
            return False, "not-found"
        return True, "running"
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False, _SVC_UNDETERMINED


def _newest_heartbeat_rows(conn, fleet_name: str, names=None) -> dict[str, dict]:
    """``{bot name (lower-cased): winning row}`` — the fleet's newest
    ``bot.heartbeat`` row per bot, with **case-variant alias collision resolved
    once, here**.

    A bot may hold several instances: a `bot:F/ALEX` sample after `bot:F/alex`
    mints a second, and "last row wins" then lets an OLDER sample overwrite a
    newer one — which rendered a live BUSY bot IDLE (the R2b-1 adversarial
    lens). Newest by ``occurred_at`` (its own instant), falling back to
    ``ingested_at`` for a row without one.

    It exists as ONE function because both STATE and TMUX now read heartbeats,
    and #1615's whole claim is that they cannot disagree. Two collapse sites
    with the same intent is exactly how they would: review of this change
    caught STATE picking by `sorted()` iteration order (an artifact of ASCII
    case) while TMUX picked by recency, so the two columns diverged under the
    very collision the sibling path had already been fixed for. One scan, one
    rule, two projections below — the divergence is now unavailable rather
    than merely tested against.

    ``names`` (lower-cased bot names) keeps only those bots' rows from the
    one read; the collision rule is per bot, so this cannot change a kept
    bot's pick.
    """
    from .plane.queries import LATEST_HEARTBEAT_SQL
    import sqlite3
    prefix = f"bot:{fleet_name}/".lower()
    best: dict[str, tuple[datetime, dict]] = {}
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    for row in cur.execute(LATEST_HEARTBEAT_SQL):
        alias = str(row["alias"] or "")
        if not alias.lower().startswith(prefix):
            continue
        key = alias[len(prefix):].lower()
        if names is not None and key not in names:
            continue
        stamp = row["occurred_at"] or row["ingested_at"]
        try:
            ts = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if key not in best or ts > best[key][0]:
            best[key] = (ts, {"alias": alias, "value": row["value"],
                              "ingested_at": row["ingested_at"],
                              "occurred_at": row["occurred_at"]})
    return {k: v[1] for k, v in best.items()}


def _presence_rows(conn, fleet_name: str, rows: dict | None = None) -> list[dict]:
    """The collision-resolved rows in the shape `derive_presence` documents.

    One row per bot, so `derive_presence` cannot emit two `Presence` entries
    that a later case-folding collapse would have to choose between.

    The alias is rewritten to its CASE-FOLDED form, and that is the second
    half of the same bug: collapsing the heartbeat rows alone is not enough,
    because `derive_presence` unions the recorded aliases with the LIVE pane
    aliases, and those are built from the manifest's spelling. A bot recorded
    as `bot:F/ALEX` and declared as `alex` still minted two verdicts -- the
    recorded one `working`, the live-only one `unknown` -- and the collapse
    then picked by `sorted()` order again. Both halves are keyed the same way
    below, so the union is one entry per bot by construction.

    ``rows`` is an already-read `_newest_heartbeat_rows` result, so a caller
    projecting both digests reads the plane once.
    """
    prefix = f"bot:{fleet_name}/".lower()
    if rows is None:
        rows = _newest_heartbeat_rows(conn, fleet_name)
    return [dict(row, alias=prefix + key) for key, row in rows.items()]


def presence_by_alias(fleet: str, rows: dict, live: dict[str, str], now: datetime):
    """Project one heartbeat read and live observations with identical case folding."""
    panes = [{"fleet": fleet.lower(), "bot": bot.lower(), "status": status}
             for bot, status in live.items()]
    return {pz.alias.lower(): pz for pz in derive_presence(
        _presence_rows(None, fleet, rows), panes, now=now)}


def _latest_heartbeats(conn, fleet_name: str,
                       rows: dict | None = None) -> dict[str, tuple[datetime, str]]:
    """``{bot name (lower-cased): (instant, BUSY|IDLE|UNKNOWN)}`` — the digest
    TMUX reads, projected from `_newest_heartbeat_rows` so it shares the
    case-variant collision rule with the presence path rather than repeating
    it. Presence keeps the ingest clock for freshness; this is the pick.
    ``rows`` as in `_presence_rows`."""
    if rows is None:
        rows = _newest_heartbeat_rows(conn, fleet_name)
    out: dict[str, tuple[datetime, str]] = {}
    for key, row in rows.items():
        stamp = row["occurred_at"] or row["ingested_at"]
        try:
            ts = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        raw = row["value"]
        try:
            state = (json.loads(raw) if isinstance(raw, str) else raw or {}).get("state")
        except (ValueError, AttributeError):
            state = None
        out[key] = (ts, state if isinstance(state, str) else "UNKNOWN")
    return out


def _read_service_label(bot_dir: Path) -> str:
    """Extract BOT_SERVICE from bot.conf."""
    conf = bot_dir / "bot.conf"
    if not conf.is_file():
        return ""
    try:
        for line in conf.read_text().splitlines():
            if line.startswith("BOT_SERVICE="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


def _live_context(paths: Paths, fleet: FleetConfig, bot_id: str) -> dict:
    """The newest main-chain usage row's context, from the reader `fleet
    usage` uses; a reader fault costs this field, never the status read."""
    from .transcript_usage import current_context

    try:
        return current_context(paths, fleet, bot_id)
    except Exception as exc:  # noqa: BLE001 - named in the field, not raised
        return {"tokens": None, "at": None, "model": None,
                "reason": f"context_read_failed: {type(exc).__name__}",
                "session": None, "compacted_after": None, "bytes_read": 0, "cap": None}


_FIRST_CALL_WINDOW = timedelta(days=7)
# A verdict that stands is written again on every sweep, so one older than this is of a pulse
# that has long stopped. It only bounds the read: the marks decide (turn_marks.quiet_since).
_VERDICT_WINDOW = timedelta(days=1)


def _newest_by_bot(rows: list[dict]) -> dict[str, dict]:
    """The newest of these event rows per bot, keyed by the bot's
    lower-cased name (a bot is matched case-insensitively, as its heartbeat is).
    Rows without a readable time are passed over."""
    newest: dict[str, tuple[datetime, dict]] = {}
    for row in rows:
        try:
            at = datetime.fromisoformat(str(row["ts"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        key = str(row.get("bot") or "").lower()
        if key and (key not in newest or at >= newest[key][0]):
            newest[key] = (at, row)
    return {key: row for key, (_at, row) in newest.items()}


def _first_call_of(row: dict | None, session: str | None) -> dict | None:
    """What ``context['compaction_first_call']`` carries: the recorded first
    call after a compaction, only when it is of the session ``context`` reads
    (another session's compaction says nothing of this one's context)."""
    if row is None or not session:
        return None
    data = row.get("data") or {}
    if data.get("session") != session:
        return None
    return {"compacted_at": data.get("compacted_at"), "trigger": data.get("trigger"),
            "pre_tokens": data.get("pre_tokens"), "post_tokens": data.get("post_tokens"),
            "at": row.get("ts_local") or row.get("ts"), "tokens": data.get("tokens"),
            "model": data.get("model")}


def _recorded_stop(bot_dir: Path, installed: bool | None) -> tuple[str | None, dict]:
    """#2243 F8: what the stop door's record says of a bot whose session is gone, and the record.

    ``stopped`` takes fleet-pulse's two facts: no ``installed`` unit file (svc_is_registered)
    and the record. A missing unit with no record is never ``stopped`` (the sweep calls it
    unit_missing). ``unknown``: the record is damaged, or nobody can tell about the unit (None).
    None: the record says nothing, so the state stays."""
    if installed:
        return None, {}
    evidence = stop_evidence(bot_dir.resolve())[0]
    if evidence == "unknown" or (installed is None and evidence == "recorded"):
        return "unknown", {}
    record = read_stop(bot_dir)
    return (None, {}) if installed is None or record is None else ("stopped", record)


def _pulse_verdicts(plane, only: str | None = None) -> dict[str, dict]:
    """The data of the newest ``activity_stuck`` row per bot: the pulse writes one on each sweep
    that finds a turn without a tool call for longer than its limit."""
    since = (datetime.now(timezone.utc) - _VERDICT_WINDOW).isoformat()
    rows = plane.pr.fleet_events(plane.conn, plane.fleet, since=since, bot=only, event_type="activity_stuck")
    return {bot: row.get("data") or {} for bot, row in _newest_by_bot(rows).items()}


def _turn(bs: BotStatus, bot_dir: Path, verdict: dict, now: datetime) -> dict | None:
    """What a person should know of this bot's turn, None when there is nothing.

    ``quiet``: in the middle of a turn without a tool call for too long, which the pulse alone
    judges (``verdict``). ``failed``: its last turn ended on an error and nothing has come after it, the
    pulse's question too (last_turn), and the newest look at its window is from after that end and shows none.
    ``cut_off``: its session is gone, neither stopped on purpose nor for an update, and a turn was open.
    ``since`` is null there: nobody saw when."""
    if not bs.tmux_alive:
        cut_off = bs.state not in {"stopped", "restarting"} and turn_marks(bot_dir)[0] == RUNNING
        return {"state": "cut_off", "since": None, "error": None} if cut_off else None
    if verdict and (since := quiet_since(bot_dir, verdict)) is not None:
        return {"state": "quiet", "since": stop_request.iso(since * 10**9), "error": None}
    ended = last_turn(bot_dir, now.timestamp()) if bs.pane_state != "BUSY" else None
    if ended and ended[1] and bs.last_heartbeat and bs.last_heartbeat.timestamp() > ended[0]:
        return {"state": "failed", "since": stop_request.iso(int(ended[0]) * 10**9), "error": ended[1]}
    return None


def collect_fleet_status(
    fleet: FleetConfig,
    paths: Paths,
    only: str | None = None,
    tasks: TaskSnapshot | None = None,
    processes: bool = True,
) -> list[BotStatus]:
    """Collect status for all bots in the fleet, or for the declared bot
    ``only``: its native tmux/service probes and its heartbeat alone, while
    the Task snapshot stays fleet-wide so work facts read the same either way.
    ``tasks`` is that snapshot when the caller has read it already (the brief).
    ``processes=False`` leaves out the look at the sessions' processes, for a reader that shows none of it."""
    from .utilization import compute_bot_utilization, present_state_series
    bots = list(fleet.bots) if only is None else [only]
    unanswered: set[str] = set()
    pids: dict[str, int | None] | None = {} if processes else None
    tmux_sessions = _check_tmux_sessions(fleet, paths, bots, unanswered, pids)
    session_processes = session_process.read(pids, paths.lib) if pids else {}
    current_services = (_current_service_observations(fleet, paths, bots)
                        if paths.package.installation is not None else None)
    is_linux = platform.system() == "Linux"
    now = datetime.now(timezone.utc)

    # The plane, opened ONCE: the newest heartbeat per bot (heartbeat + pane
    # state) and the heartbeat series (utilization). Unreachable is not
    # empty — every bot then carries the reason and its columns say unknown.
    newest: dict[str, dict] = {}
    heartbeats: dict[str, tuple[datetime, str]] = {}
    first_calls: dict[str, dict] = {}
    verdicts: dict[str, dict] = {}
    series: dict[str, list[tuple[datetime, str]]] = {}
    from .brief import plane_session
    presence: dict = {}
    plane_fleet = ""
    work = None
    work_unavailable = ""
    instructions: dict[str, str | None] = {}
    instructions_unavailable = ""
    plane, plane_unreachable = plane_session(paths)      # the overlay's fleet, else the manifest's
    if plane is not None:
        try:
            newest = _newest_heartbeat_rows(plane.conn, plane.fleet, {b.lower() for b in bots})
            heartbeats = _latest_heartbeats(plane.conn, plane.fleet, newest)
            series = present_state_series(plane.conn, plane.fleet, now, only)
            # #2206: the first call after each compaction, newest per bot, of the
            # last week: the context a compaction really left.
            first_calls = _newest_by_bot(plane.pr.fleet_events(
                plane.conn, plane.fleet, since=(now - _FIRST_CALL_WINDOW).isoformat(),
                event_type="compaction_first_call"))
            verdicts = _pulse_verdicts(plane, only)
            live = {b: "up" if b in tmux_sessions else "down" for b in bots}
            presence = presence_by_alias(plane.fleet, newest, live, now)
            plane_fleet = plane.fleet
        except Exception as exc:                 # a schema the reader cannot use: say so, never blank
            plane_unreachable = f"the plane could not answer: {exc}"
        try:
            work = read_fleet_work(plane.conn, fleet_uid=plane.pr.fleet_uid(plane.conn, plane.fleet),
                                   fleet=plane.fleet, bot_names=list(fleet.bots), snapshot=tasks)
            try:
                instructions = {assignment_id: one.state for assignment_id, one in read_instructions(
                    plane.conn, [task.current_assignment for task in work.tasks
                                 if task.open and task.current_assignment is not None],
                    message_ids(paths.root)).items()}
            except Exception as exc:             # the work itself was read: only this field is unknown
                instructions_unavailable = str(exc)
        except Exception as exc:
            work_unavailable = f"the Task snapshot could not answer: {exc}"
        finally:
            plane.close()
    plane_unreachable = plane_unreachable or ""
    work_unavailable = work_unavailable or plane_unreachable

    results: list[BotStatus] = []
    releases = session_release.read(fleet, paths, [b for b in bots if b in session_processes or b in unanswered]
                                    ) if processes else {}

    for bot_id in bots:
        bs = BotStatus(name=bot_id)
        bot_dir = paths.bot_runtime(bot_id)

        if work is not None:
            bot_work = work.bots[bot_id]
            bs.current_task = bot_work.current_task
            bs.open_assignments = bot_work.open_assignments
            bs.last_completed = bot_work.last_completed
            bs.work_assignments = tuple(
                OpenAssignment(**asdict(one), instructions_state=instructions.get(one.assignment_id))
                for one in bot_work.assignments)
            bs.instructions_unavailable = instructions_unavailable
            bs.work_issues = tuple(asdict(issue) for issue in work.issues)
            bs.work_unavailable = bot_work.unavailable
        else:
            bs.work_unavailable = work_unavailable

        # tmux
        bs.tmux_alive = bot_id in tmux_sessions
        bs.session_undetermined = bot_id in unanswered
        bs.process = (session_process.SessionProcess(reason=SESSION_SILENT)
                      if processes and bs.session_undetermined else session_processes.get(bot_id))
        bs.release = releases.get(bot_id)
        key = bot_id.lower()
        bs.process = _with_idle_cpu(bs.process, newest.get(key, {}).get("value"), heartbeats.get(key, (None,))[0], now)

        # service supervision — key off the BOT_SERVICE label the installer
        # names the unit after (com.<fleet>.<bot>), not the bare bot id.
        label = _read_service_label(bot_dir) if current_services is None else ""
        if current_services is not None:
            bs.service_sub = current_services[bot_id][1]
            bs.service_active = service_running(current_services[bot_id], bs.tmux_alive)
            if bs.session_undetermined and service_running(current_services[bot_id], True) != bs.service_active:
                bs.service_sub = _SVC_UNDETERMINED  # it runs if the session does
        elif is_linux:
            bs.service_active, bs.service_sub = _check_systemd_service(bot_id, label)
        elif label:
            bs.service_active, bs.service_sub = _check_launchd_service(bot_id, label)

        # the plane: heartbeat + pane state, then utilization over the series
        bs.plane_unreachable = plane_unreachable
        if not plane_unreachable:
            bs.last_heartbeat, bs.pane_state = heartbeats.get(bot_id.lower(), (None, ""))
            util = compute_bot_utilization(
                bot_id, series.get(bot_id.lower(), []),
                work.bots[bot_id] if work is not None else None, now=now
            )
            bs.busy_pct_24h = util.busy_pct_24h
            bs.busy_age_secs = util.busy_age_secs
            bs.idle_since = util.idle_since
        context = _live_context(paths, fleet, bot_id)
        # Copied, not changed in place: a reader that returns one dict for every
        # bot must not carry one bot's first call into another's.
        bs.context = None if context is None else {
            **context, "compaction_first_call": _first_call_of(
                first_calls.get(bot_id.lower()), context.get("session"))}

        # STATE and TMUX now answer the SAME question from the SAME verdict.
        # A current blocked assignment decorates an observed idle presence;
        # it cannot turn a BUSY pane into an idle one.
        _pres = presence.get(f"bot:{plane_fleet}/{bot_id}".lower()) if presence else None
        if _pres is not None:
            bs.state = _pres.presence
            if bs.state == "idle" and work is not None and work.bots[bot_id].blocked:
                bs.state = "blocked"
        elif not plane_unreachable:
            bs.state = "unknown"
        else:
            bs.state = "unknown"
        refused = signed_out(bot_dir) if bs.tmux_alive else None
        if refused is not None:  # its own record, so it holds with the plane unreachable too
            bs.state, bs.signed_out_since = "signed_out", refused["since"]
        if bs.tmux_alive and current_services is not None:
            from .supervision_inventory import Adapter
            if seen := first_use.waiting(Adapter(paths.package), bot_dir):
                bs.state, bs.first_use = "first_use", seen
                bs.first_use_do = seen.way_on(bot_id, fleet.name, bot_dir)
        if bs.session_undetermined:
            bs.state = "unknown"
        elif not bs.tmux_alive:
            if current_services is not None:
                installed = current_services[bot_id][2]
            else:
                try:
                    installed = unit_installed(label, system=platform.system()) if label else None
                except OSError:
                    installed = None
            state, record = _recorded_stop(bot_dir, installed)
            bs.state = state or bs.state
            bs.stopped_since, bs.stopped_by, bs.stop_reason = (
                value if isinstance(value, str) else None
                for value in (record.get("stopped_at"), record.get("by"), record.get("reason")))
            if bs.state != "stopped" and (update := planned_restart.active(bot_dir, paths.root)):
                bs.state, bs.restarting_since = "restarting", update.get("started_at")
        if not bs.session_undetermined:  # a look that failed says nothing about the turn
            bs.turn = _turn(bs, bot_dir, verdicts.get(bot_id.lower(), {}), now)
        if bs.tmux_alive:
            bs.screen = screen_menu.last_look(bot_dir)

        if bs.state != "stopped":
            bs.stopping = stop_request.on_record(paths.root, bot_dir)
            bs.stopping_nobody_looks = (isinstance(bs.stopping, stop_request.StopRequest)
                                        and stop_request.nobody_looks(bot_dir, bs.stopping))
        bs.left_alone = leave_alone.standing(bot_dir)  # of a stopped one too: `bot start` refuses for it

        results.append(bs)

    return results


# -- Rendering --------------------------------------------------------------


def _health_indicator(bs: BotStatus) -> str:
    """Single-char health: o healthy, ~ stale, ! blocked, signed out of Claude, at its first-use screens or at a menu,
    x down, ? not known, - down on purpose: stopped (#2243), or restarting for an update."""
    if bs.state in {"stopped", "restarting"}:
        return _dim("-")
    if bs.session_undetermined:
        return _yellow("?")
    if not bs.tmux_alive:
        return _red("x")
    if not bs.service_active:
        # Same precedence as _service_display: a confirmed-active service is
        # never undetermined, so the sentinel is only consulted once we know
        # the unit was not reported active.
        return _yellow("?") if bs.service_undetermined else _red("x")
    if bs.state in {"signed_out", "first_use"}:
        return _red("!")
    if bs.plane_unreachable or bs.work_unavailable or bs.work_unresolved:
        # up by tmux and the service, but the recorded half is unreadable:
        # NOT known healthy (a plane outage read as an all-green fleet is the
        # founding gap of #1361)
        return _yellow("?")
    if bs.last_heartbeat:
        age = (
            datetime.now(timezone.utc) - bs.last_heartbeat.astimezone(timezone.utc)
        ).total_seconds()
        if age > _HEARTBEAT_WARN_SECS:
            return _yellow("~")
    if bs.state == "blocked" or bs.turn or bs.at_a_menu:
        return _yellow("!")
    return _green("o")


def _state_display(bs: BotStatus) -> str:
    """Colorized state string."""
    s = bs.state
    if s in {"idle", "stopped", "restarting"}:
        return _dim(s)
    if s == "working":
        return _green(s)
    if s == "blocked":
        return _yellow(s)
    if s in {"offline", "down", "signed_out", "first_use"}:
        return _red(s)
    if s == "stale" or s == "sampling":
        return _yellow(s)      # the record went quiet / not yet polled -- NOT idle
    return s


def _heartbeat_display(bs: BotStatus) -> str:
    """Relative heartbeat age."""
    if bs.plane_unreachable:
        return _yellow("unknown")
    if bs.last_heartbeat is None:
        return _dim("--")
    age = (
        datetime.now(timezone.utc) - bs.last_heartbeat.astimezone(timezone.utc)
    ).total_seconds()
    if age < _HEARTBEAT_FRESH_SECS:
        return _green(f"{int(age)}s ago")
    if age < _HEARTBEAT_STALE_SECS:
        mins = int(age / 60)
        return f"{mins}m ago" if age < _HEARTBEAT_WARN_SECS else _yellow(f"{mins}m ago")
    hours = int(age / 3600)
    return _yellow(f"{hours}h ago")


def _service_display(bs: BotStatus) -> str:
    """Four states, none mistakable for another at a glance, colour or not.

    green up / dim -- not enrolled / yellow ? not known / red down.
    """
    if bs.service_active:
        return _green("up")
    if bs.service_sub == "not-found":
        return _dim("--")
    if bs.service_undetermined:
        return _yellow("?")
    return _red("down")


def _tmux_display(bs: BotStatus) -> str:
    if bs.tmux_alive:
        if bs.plane_unreachable:
            return "up?"        # alive, pane verdict unknown (the plane is unreachable)
        if bs.pane_state == "BUSY":
            return _green("busy")
        if bs.pane_state == "IDLE":
            return "idle"
        if bs.pane_state == "HELD":
            # #2070: text sits unsubmitted in the input box; an operator Enter
            # clears it, a restart would discard it.
            return _yellow("held")
        if bs.pane_state == "LIMIT":
            # #996: a claude.ai usage limit stopped it; it waits for the reset.
            return _yellow("limit")
        return "up"
    return _yellow("?") if bs.session_undetermined else _red("down")


def _truncate(text: str | None, width: int) -> str:
    if not text:
        return ""
    if len(text) <= width:
        return text
    return text[: width - 1] + "\u2026"


_ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def _visible_len(s: str) -> int:
    """Length of string excluding ANSI escape codes."""
    return len(_ANSI_RE.sub("", s))


def _pad(s: str, width: int) -> str:
    """Left-align s to width, accounting for ANSI escapes."""
    pad_needed = width - _visible_len(s)
    return s + " " * max(0, pad_needed)


def _busy_pct_display(bs: BotStatus) -> str:
    """Busy % today."""
    if bs.plane_unreachable:
        return _yellow("?")
    if bs.busy_pct_24h is None:
        return _dim("--")
    pct = f"{bs.busy_pct_24h:.0f}%"
    if bs.busy_pct_24h >= 70:
        return _green(pct)
    if bs.busy_pct_24h >= 30:
        return pct
    return _dim(pct)


def _idle_since_display(bs: BotStatus, now: datetime) -> str:
    """Relative idle duration."""
    if bs.plane_unreachable:
        return _yellow("?")
    if bs.idle_since is None:
        return _dim("--")
    age = (now - bs.idle_since.astimezone(timezone.utc)).total_seconds()
    if age < 0:
        return _dim("--")
    return _fmt_duration(int(age))


def _busy_age_display(bs: BotStatus) -> str:
    """Age of the observed BUSY heartbeat run, not an assignment clock."""
    if bs.plane_unreachable:
        return _yellow("?")
    if bs.busy_age_secs is None:
        return _dim("--")
    s = _fmt_duration(bs.busy_age_secs)
    if bs.busy_age_secs > 7200:
        return _yellow(s)
    return s


def switches_off_note(fleet_name: str, switch_states: list | None) -> str:
    """The header line naming any TARGET-WORKFLOW door that is off here.

    The dispatch -> re-check -> act-or-escalate -> answer -> close loop is what
    this system is for, and each of its reactions has a switch. A fleet that
    turned one off gets a table where nothing ever chases anything, which reads
    exactly like a fleet where nothing is wrong. So the state is said on the
    line an operator already reads, not only in `doctor`, which is a command
    they have to think to run.

    Scoped to the REACTION doors on purpose — not every off switch. A quieter
    probe or a cold-rung daemon changes latency and detail; these change whether
    anything happens at all. A header that named every knob would be scrolled
    past, which is the same failure as saying nothing.
    """
    from . import switches as _sw

    off = _sw.target_workflow_off(switch_states or [])
    notes = []
    if off:
        notes.append(", ".join(f"{s.switch.key} off on {fleet_name}" for s in off)
                     + " — this reaction will not happen (claudlobby host doctor --switches)")
    unknown = [s for s in switch_states or [] if s.unknown]
    if unknown:
        notes.append("Switch states unknown: " + ", ".join(
            f"{s.switch.key} ({s.unknown_reason})" for s in unknown)
            + " — inspect claudlobby host doctor --switches")
    return "\n".join(notes)


def _context_display(bs: BotStatus) -> str:
    tokens = (bs.context or {}).get("tokens")
    return "?" if tokens is None else short_count(tokens)


def short_count(tokens: int) -> str:
    """``182k``: a number of tokens as the table and the brief's BOTS show it."""
    if tokens < 1000:
        return str(tokens)
    return f"{tokens / 1000:.0f}k" if tokens < 999_500 else f"{tokens / 1_000_000:.1f}M"


def _count(tokens: int | None) -> str:
    return "unknown" if tokens is None else f"{tokens:,}"


def _context_detail(context: dict | None) -> str:
    context = context or {}
    if context.get("tokens") is None:
        return f"unknown ({context.get('reason') or 'not read'})"
    line = (f"{context['tokens']:,} tokens at {context['at']} "
            f"(the newest main-chain call, model {context.get('model') or 'unknown'})")
    after = context.get("compacted_after")
    if after:
        line += (f"; compacted after it at {after['at']}, {_count(after['pre_tokens'])}"
                 f" -> {_count(after['post_tokens'])} (Claude Code's postTokens)")
    elif context.get("compaction_first_call"):
        first = context["compaction_first_call"]
        line += (f"; last compacted at {first['compacted_at']}, {_count(first['pre_tokens'])}"
                 f" -> {_count(first['post_tokens'])} (Claude Code's postTokens); its first call "
                 f"{_count(first['tokens'])} tokens at {first['at']}")
    return line


def _age_display(bs: BotStatus) -> str:
    """How long the process of its session has run."""
    if bs.process is None:
        return _dim("--")
    return _yellow("?") if bs.process.age_secs is None else _fmt_duration(bs.process.age_secs)


def _mebibytes(kib: int) -> str:
    """A size as the swap alert writes it."""
    return f"{(kib + 512) // 1024:,} MiB"


def _memory_display(bs: BotStatus) -> str:
    """What that process and all below it hold, swapped out or not."""
    if bs.process is None:
        return _dim("--")
    if bs.process.resident_kib is None:
        return _yellow("?")
    return _mebibytes(bs.process.resident_kib + (bs.process.swapped_kib or 0))


def _with_idle_cpu(process, value: str | None, at: datetime | None, now: datetime):
    """The process with the idle CPU that its bot's newest heartbeat carries (#3262), if that is a reading of it."""
    if process is None or process.age_secs is None or at is None:
        return process
    try:
        said = json.loads(value)["idle_cpu"]
        read = at - timedelta(seconds=int(said["age_s"]))
        # a reading older than the process is of another one that had its number
        if said["pid"] != process.pid or (now - read).total_seconds() > process.age_secs:
            return process
        return replace(process, idle_cpu_pct=float(said["pct"]), idle_cpu_at=read.isoformat())
    except (KeyError, TypeError, ValueError, OverflowError):
        return process


def _idle_cpu_display(bs: BotStatus) -> str:
    """The share of one core that process takes while no turn runs."""
    if bs.process is None:
        return _dim("--")
    return _yellow("?") if bs.process.idle_cpu_pct is None else f"{bs.process.idle_cpu_pct:.1f}%"


def _idle_cpu_detail(process: session_process.SessionProcess, now: datetime) -> str:
    if process.idle_cpu_pct is None:
        return "not known (no reading of this process was found)"
    ago = (now - datetime.fromisoformat(process.idle_cpu_at)).total_seconds()
    return f"{process.idle_cpu_pct:.1f}% of one core, read {_fmt_duration(max(0, ago))} ago"


def _process_detail(process: session_process.SessionProcess) -> str:
    if process.age_secs is None:
        return f"not known ({process.reason})"
    age = f"up {_fmt_duration(process.age_secs)}"
    if process.resident_kib is None:
        return f"{age}, {process.reason}"
    if process.swapped_kib is None:
        return f"{age}, {_mebibytes(process.resident_kib)} of memory (what is swapped out is not known)"
    return (f"{age}, {_mebibytes(process.resident_kib + process.swapped_kib)} of memory, "
            f"{_mebibytes(process.swapped_kib)} of it swapped out")


def _release_detail(release: session_release.SessionRelease) -> str:
    running = f"Claude Code {release.running or f'not known ({release.reason})'}"
    if release.next_start is None:
        return f"{running}; what a new start takes is not known ({release.next_reason})"
    if release.change == "same":
        return f"{running}, as a new start takes"
    change = f" ({release.change})" if release.change else ""
    return f"{running}; a new start takes {release.next_start}{change}"


def format_table(statuses: list[BotStatus], fleet_name: str,
                 switch_states: list | None = None) -> str:
    """Format the status table as a string."""
    now = datetime.now(timezone.utc)
    lines: list[str] = []

    # Header
    lines.append(_bold(f"Fleet: {fleet_name}"))
    note = switches_off_note(fleet_name, switch_states)
    if note:
        lines.append(_yellow(f"  {note}"))
    lines.append("")

    if not statuses:
        lines.append("  No bots defined.")
        return "\n".join(lines) + "\n"

    # Column widths
    name_w = max(len(bs.name) for bs in statuses)
    name_w = max(name_w, 4)  # min "NAME" header

    # Table header
    hdr = (
        f"  {'':1}  "
        f"{'NAME':<{name_w}}  "
        f"{'STATE':<10}  "
        f"{'SVC':<4}  "
        f"{'TMUX':<4}  "
        f"{'HEARTBEAT':<10}  "
        f"{'BUSY%':<6}  "
        f"{'IDLE':<8}  "
        f"{'BUSY AGE':<8}  "
        f"{'CONTEXT':<7}  "
        f"{'UP FOR':<7}  "
        f"{'MEMORY':<9}  "
        f"{'IDLE CPU':<8}  "
        f"ACTIVITY"
    )
    lines.append(_dim(hdr))
    lines.append(_dim("  " + "\u2500" * (len(hdr) - 2)))

    for bs in statuses:
        indicator = _health_indicator(bs)
        activity = ("work unresolved" if bs.work_unresolved else
                    bs.current_task or _stopped_note(bs) or bs.last_completed or
                    ("work unknown" if bs.work_unavailable else ""))
        # Never pick silently (#2179): the count of the other open assignments
        # is kept clear of the column's truncation.
        others = ((bs.open_assignments or 1) - 1
                  if bs.current_task and activity == bs.current_task else 0)
        more = f" (+{others} open)" if others > 0 else ""
        activity = _truncate(activity, 40 - len(more)) + more
        if bs.work_unresolved or bs.work_unavailable:
            activity_display = _yellow(activity)
        elif bs.current_task:
            activity_display = activity
        elif bs.last_completed:
            activity_display = _dim(activity)
        else:
            activity_display = ""

        row = (
            f"  {indicator}  "
            f"{_pad(bs.name, name_w)}  "
            f"{_pad(_state_display(bs), 10)}  "
            f"{_pad(_service_display(bs), 4)}  "
            f"{_pad(_tmux_display(bs), 4)}  "
            f"{_pad(_heartbeat_display(bs), 10)}  "
            f"{_pad(_busy_pct_display(bs), 6)}  "
            f"{_pad(_idle_since_display(bs, now), 8)}  "
            f"{_pad(_busy_age_display(bs), 8)}  "
            f"{_pad(_context_display(bs), 7)}  "
            f"{_pad(_age_display(bs), 7)}  "
            f"{_pad(_memory_display(bs), 9)}  "
            f"{_pad(_idle_cpu_display(bs), 8)}  "
            f"{activity_display}"
        )
        lines.append(row)

    waiting = [bs for bs in statuses if bs.stopping is not None]
    turns = [bs for bs in statuses if bs.turn]
    unseen = [bs for bs in statuses if bs.session_undetermined]
    alone = [bs for bs in statuses if bs.left_alone]
    menus = [bs for bs in statuses if bs.at_a_menu]
    unread = [bs.name for bs in statuses if bs.screen_unread]
    if waiting or alone or turns or unseen or menus or unread:
        lines.append("")
    for bs in waiting:
        lines.append(f"  {bs.name}: {_stopping_note(bs)}"
                     + (f" {stop_request.NOBODY_LOOKS}" if bs.stopping_nobody_looks else ""))
    lines += [f"  {bs.name}: " + bs.left_alone.line(
        bs.name, gone=not bs.tmux_alive and not bs.session_undetermined) for bs in alone]
    lines += [f"  {bs.name}: {_turn_note(bs.turn, now)}" for bs in turns]
    lines += [f"  {bs.name}: {_SILENT_NOTE}" for bs in unseen]
    lines += [f"  {bs.name}: {_menu_note(bs, now, ' on its screen')}. Look at its screen and choose by the label, "
              "not by the position; no message reaches it until then." for bs in menus]
    if unread:
        lines.append(f"  Screen not read in the last 5 minutes: {', '.join(unread)}. "
                     "Whether a menu waits there is unknown.")
    if behind := [bs.name for bs in statuses if bs.release and bs.release.change == "newer"]:
        lines += ["", f"  A restart would move to a newer Claude Code: {', '.join(behind)}"]

    # Summary
    up_count = sum(1 for bs in statuses if bs.tmux_alive and bs.service_active)
    total = len(statuses)
    working = sum(1 for bs in statuses if bs.state == "working")
    blocked = sum(1 for bs in statuses if bs.state == "blocked")
    undetermined = sum(1 for bs in statuses if bs.service_undetermined or bs.session_undetermined)

    lines.append("")
    why = next((bs.plane_unreachable for bs in statuses if bs.plane_unreachable), "")
    if why:
        lines.append(_yellow(f"  heartbeat, pane state and utilization: unknown — the plane is"
                             f" unreachable ({why}); restore state/plane/plane.db or name the"
                             " right root"))
        lines.append("")
    work_why = next((bs.work_unavailable for bs in statuses if bs.work_unavailable), "")
    if work_why and not why:
        lines.append(_yellow(f"  Task work: unknown ({work_why})"))
        lines.append("")
    elif any(bs.work_unresolved for bs in statuses):
        lines.append(_yellow("  Task work: unresolved reducer issues; inspect JSON or bot detail"))
        lines.append("")
    summary_parts = [f"{up_count}/{total} up"]
    if undetermined:
        # Without this the shortfall in "N/M up" reads as N-M bots being DOWN.
        summary_parts.append(_yellow(f"{undetermined} undetermined"))
    if working:
        summary_parts.append(f"{working} working")
    if quiet := sum(1 for bs in statuses if bs.turn and bs.turn["state"] == "quiet"):
        summary_parts.append(_yellow(f"{quiet} quiet in the middle of a turn"))
    if blocked:
        summary_parts.append(_yellow(f"{blocked} blocked"))
    if menus:
        summary_parts.append(_yellow(f"{len(menus)} waiting at a menu or a question"))
    if updating := sum(1 for bs in statuses if bs.state == "restarting"):
        summary_parts.append(f"{updating} restarting for an update")
    refused = sum(1 for bs in statuses if bs.state == "signed_out")
    if refused:
        summary_parts.append(_red(f"{refused} signed out of Claude"))
    if waits := sum(1 for bs in statuses if bs.first_use):
        summary_parts.append(_red(f"{waits} at Claude's first-use screens (bot status BOT says what to do)"))
    lines.append("  " + ", ".join(summary_parts))

    return "\n".join(lines) + "\n"


def _stopped_note(bs: BotStatus) -> str:
    """`stopped since <UTC> by <caller>` for a recorded stop, else ""."""
    if bs.state != "stopped":
        return ""
    return f"stopped since {bs.stopped_since or 'unknown'} by {bs.stopped_by or 'unknown'}"


def _turn_note(turn: dict, now: datetime) -> str:
    """A turn that needs a look, in words."""
    if turn["state"] == "cut_off":
        return "its session ended in the middle of a turn"
    ago = _fmt_duration(int((now - datetime.fromisoformat(turn["since"].replace("Z", "+00:00"))).total_seconds()))
    if turn["state"] == "quiet":
        return f"in the middle of a turn, with no tool call for {ago}"
    return f"its last turn ended on an error ({turn['error']}) {ago} ago, and nothing has come after it"


def _menu_note(bs: BotStatus, now: datetime, where: str = "") -> str:
    """What waits on its screen, in words. Which menu or question it is, no record says."""
    seen = int((now - datetime.fromisoformat(bs.screen.menu_since.replace("Z", "+00:00"))).total_seconds())
    return f"a menu or a question{where} waits for an answer (seen for {_fmt_duration(max(0, seen))})"


def _stopping_note(bs: BotStatus) -> str:
    """The stop that waits, as `bot stop` said it."""
    stop = bs.stopping
    if stop == stop_request.UNREADABLE:
        return stop_request.unreadable_line(bs.name)
    return stop_request.waiting_line(since=stop_request.iso(stop.requested_ns), by=stop.by,
                                     now=stop.mode == stop_request.NOW, waits_for=stop.waits_for,
                                     waits_on=stop.waits_on, begun=stop.begun)


def format_bot_detail(bs: BotStatus) -> str:
    """Detailed view for a single bot (claudlobby status --bot <name>)."""
    lines: list[str] = []
    lines.append(_bold(bs.name))
    lines.append("")
    lines.append(f"  State:      {_state_display(bs)}")
    if bs.state == "stopped":
        lines.append(f"  Stopped:    {_stopped_note(bs)}"
                     + (f" ({bs.stop_reason})" if bs.stop_reason else ""))
    if bs.state == "restarting":
        lines.append(f"  Update:     restarting for one since {bs.restarting_since or 'unknown'}, and back on its own")
    if bs.turn:
        lines.append(f"  Turn:       {_turn_note(bs.turn, datetime.now(timezone.utc))}")
    if bs.stopping is not None:
        lines.append(f"  Stopping:   {_stopping_note(bs)}")
        if bs.stopping != stop_request.UNREADABLE:
            lines += [f"              {hint}" for hint in stop_request.waiting_hints(
                bs.name, now=bs.stopping.mode == stop_request.NOW, waits_for=bs.stopping.waits_for,
                nobody=bs.stopping_nobody_looks, begun=bs.stopping.begun)]
    if bs.left_alone and bs.left_alone.by is None:
        lines.append(f"  Left alone: {bs.left_alone.line(bs.name)}")
    elif bs.left_alone:
        lines += [f"  Left alone: until {bs.left_alone.end} (set {bs.left_alone.since} by {bs.left_alone.by}): "
                  f"{bs.left_alone.reason}",
                  f"              To take the note away, run bot leave-alone {bs.name} --end."]
    if bs.state == "signed_out":
        lines.append(f"  Claude:     signed out since {bs.signed_out_since or 'unknown'}; it needs a new sign-in")
    if bs.first_use:
        lines.append(f"  Claude:     {bs.first_use}, and does not get past it by itself:")
        lines.append(f"              {bs.first_use_do}")
    ended = bs.service_active and bs.service_sub == "inactive"
    lines.append(f"  Service:    {_service_display(bs)} "
                 f"({'its launcher has ended, the session goes on' if ended else bs.service_sub})")
    lines.append(f"  Tmux:       {_tmux_display(bs)}"
                 + (f" ({_SILENT_NOTE})" if bs.session_undetermined else ""))
    if bs.at_a_menu:
        lines.append(f"  Screen:     {_menu_note(bs, datetime.now(timezone.utc))}")
    elif bs.screen_unread:
        lines.append("  Screen:     not read in the last 5 minutes, so whether a menu waits there is unknown")
    lines.append(f"  Heartbeat:  {_heartbeat_display(bs)}"
                 + (f" (plane unreachable: {bs.plane_unreachable})" if bs.plane_unreachable else ""))

    lines.append(f"  Busy 24h:   {_busy_pct_display(bs)}")
    now = datetime.now(timezone.utc)
    lines.append(f"  Idle since: {_idle_since_display(bs, now)}")
    lines.append(f"  Busy age:   {_busy_age_display(bs)}")
    lines.append(f"  Context:    {_context_detail(bs.context)}")
    if bs.process is not None:
        lines.append(f"  Process:    {_process_detail(bs.process)}")
        lines.append(f"  Idle CPU:   {_idle_cpu_detail(bs.process, now)}")
    if bs.release is not None:
        lines.append(f"  Release:    {_release_detail(bs.release)}")

    if bs.current_task:
        of = (f" (1 of {bs.open_assignments} open)"
              if bs.open_assignments and bs.open_assignments > 1 else "")
        lines.append(f"  Task:       {bs.current_task}{of}")
    for assignment in bs.work_assignments:
        told = (f", instructions {assignment.instructions_state}"
                if assignment.state == "assigned" and assignment.instructions_state else "")
        lines.append(f"  Assignment: {assignment.assignment_id} / {assignment.task_id} ({assignment.state}{told})")
    if bs.instructions_unavailable and bs.work_assignments:
        lines.append(f"  Instructions: unknown ({bs.instructions_unavailable})")
    if bs.last_completed:
        lines.append(f"  Last:       {bs.last_completed}")
    if bs.work_unavailable:
        lines.append(f"  Work:       unknown ({bs.work_unavailable})")
    if bs.work_issues:
        label = "unresolved" if bs.work_unresolved else "issues"
        codes = ", ".join(sorted({issue["code"] for issue in bs.work_issues}))
        lines.append(f"  Work:       {label} ({len(bs.work_issues)} Task issue(s): {codes})")

    return "\n".join(lines) + "\n"


def stopping_facts(bs: BotStatus) -> dict:
    """The stop on record, for the `--json` of `fleet status` and of the brief, under the names that `presence` has
    for it. null for every other bot, and all but `stopping` when it is `unreadable`."""
    stop = bs.stopping if isinstance(bs.stopping, stop_request.StopRequest) else None
    return {
        "stopping": "waiting" if stop else bs.stopping,
        "stopping_since": stop and stop_request.iso(stop.requested_ns),
        "stopping_by": stop and stop.by,
        "stopping_now": stop and stop.mode == stop_request.NOW,
        "stopping_waits_for": stop and stop.waits_for,
        "stopping_waits_on": stop and stop.waits_on,
        "stopping_looked_at": stop and stop_request.iso(stop.looked_ns),
        "stopping_nobody_looks": stop and bs.stopping_nobody_looks,
        "stopping_begun": stop and stop.begun}


def left_alone_facts(bs: BotStatus) -> dict:
    """The note that nothing restarts or stops this bot, for the same two. null without one; its `state` is `set`, or
    `unreadable` with only `until` known."""
    note = bs.left_alone
    return {"left_alone": note and {"state": "unreadable" if note.by is None else "set", **note.data(),
                                    "set_at": note.since}}


def screen_facts(bs: BotStatus) -> dict:
    """What keepalive's looks at its screen say, for the same two. A null ``menu`` means that none was seen on two looks
    in a row up to ``screen_read_at``, and nothing at all where that is null or over 5 minutes old."""
    look = bs.screen or screen_menu.Look()
    return {"menu": look.menu_since and {"since": look.menu_since}, "screen_read_at": look.read_at}


def format_json(statuses: list[BotStatus], fleet_name: str,
                switch_states: list | None = None) -> str:
    """JSON output for scripting."""
    bots = []
    for bs in statuses:
        bots.append(
            {
                "name": bs.name,
                "state": bs.state,
                "service_active": bs.service_active,
                # "inactive" beside a true service_active: a Mac launcher that has
                # ended while its session goes on (service_running)
                "service_sub": bs.service_sub,
                # Explicit: the obvious scripted read is `if not
                # service_active`, which is the same collapse this fixes.
                "service_undetermined": bs.service_undetermined,
                "tmux_alive": bs.tmux_alive,
                # true: the look got no answer, so the false above is not a session that is gone
                "session_undetermined": bs.session_undetermined,
                "last_heartbeat": (
                    bs.last_heartbeat.isoformat() if bs.last_heartbeat else None
                ),
                "pane_state": bs.pane_state or None,
                # the reason heartbeat/pane/utilization are unknown, else null
                "plane_unreachable": bs.plane_unreachable or None,
                "busy_pct_24h": bs.busy_pct_24h,
                "idle_since": (bs.idle_since.isoformat() if bs.idle_since else None),
                # The observed BUSY run, separate from assignment state.
                "busy_age_secs": bs.busy_age_secs,
                # The newest main-chain usage row (#2206); tokens null with a
                # reason when the transcript cannot answer, never 0. Its model
                # (#2979) is null with them.
                "context": bs.context,
                # The session's process, null without a session (#3262). What was not read is null with a
                # reason, never 0; on a Mac nothing says what is swapped out. Its idle CPU is keepalive's last
                # reading of this same process, with the time it was read.
                "process": bs.process and asdict(bs.process),
                # The running release from Claude Code's own record of the process, and the one a new start
                # takes from the path of its program (#3262). No claude is started for either.
                "release": bs.release and asdict(bs.release),
                "current_task": bs.current_task,
                "open_assignments": bs.open_assignments,
                "last_completed": bs.last_completed,
                "work_assignments": [asdict(a) for a in bs.work_assignments],
                "work_issues": list(bs.work_issues),
                "work_unresolved": bs.work_unresolved,
                "work_unavailable": bs.work_unavailable or None,
                # why every instructions_state above is null, else null
                "instructions_unavailable": bs.instructions_unavailable or None,
                # #2243: null unless state is "stopped"
                "stopped_since": bs.stopped_since,
                "stopped_by": bs.stopped_by,
                "stop_reason": bs.stop_reason,
                # null unless state is "restarting"
                "restarting_since": bs.restarting_since,
                # null unless the turn needs a look: `state` is "quiet", "failed" or "cut_off"
                "turn": bs.turn,
                **screen_facts(bs),
                **stopping_facts(bs),
                **left_alone_facts(bs),
                # null unless state is "signed_out"
                "signed_out_since": bs.signed_out_since,
                # null unless state is "first_use": the screen, and what to do
                "first_use": bs.first_use and {"screen": bs.first_use.screen, "do": bs.first_use_do},
            }
        )
    payload: dict = {"fleet": fleet_name, "bots": bots}
    if switch_states is not None:
        # The scripted twin of the header line: a consumer that renders its own
        # dashboard must be able to see a disabled reaction too, and an absent
        # key is not the same claim as an empty list.
        payload["switches_off"] = [
            s.switch.key for s in switch_states
            if s.switch.target_workflow and not s.on and not s.unknown
        ]
        payload["switches_unknown"] = [
            {"key": s.switch.key, "reason": s.unknown_reason}
            for s in switch_states if s.unknown
        ]
        payload["switches_state"] = "unknown" if payload["switches_unknown"] else "read"
    return json.dumps(payload, indent=2) + "\n"
