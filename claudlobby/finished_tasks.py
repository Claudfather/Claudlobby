"""What the teams finished since a moment, newest first: one read for the CLI and the website's connection.

The caller sends the moment and it carries its own zone: "today" starts where the person is, and this
computer never works it out. The read goes by each event's own time through ``idx_events_actor``, so it
costs what happened since that moment and not what the team ever did, and a finish that was recorded late
still counts on the day it happened. It never relies on the order rows were recorded in: a computer without
a clock battery can record new rows under an old time. An end that names nobody is in no such index: those
few are looked for among the task records taken in since then, and only for them does the clock matter.

Whether a task ended is the task reducer's word (``read_tasks``), never the raw event's.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from dataclasses import dataclass

from .plane.queries import TERMINAL_TASK_EVENTS
from .plane.time import instant_key
from .report_payload import decode_report_body
from .review_queries import newest_review
from .task_queries import TaskQueryError, _after, _cursor, _matches_bot
from .task_state import TASK_EMITTER, TaskStateError, read_moves, read_tasks

#: The most rows one page holds.
PAGE = 50
#: The longest title and result a row shows, in characters; a cut one ends in "…".
TITLE, SUMMARY = 300, 280
#: Which events can end a task in each state. An older producer's release counts as cancelled.
_ENDS = {"completed": ("completed",), "failed": ("failed",),
         "cancelled": tuple(sorted(set(TERMINAL_TASK_EVENTS) - {"completed", "failed"}))}

#: Given ``floor`` (``_floor``) and ``events``, a JSON list. The first half has the ends that name who did it.
_ENDED_SQL = (
    "SELECT e.ingest_seq, e.event_id, e.occurred_at, e.work_item_id, w.fleet_uid"
    " FROM events e INDEXED BY idx_events_actor JOIN work_items w ON w.work_item_id = e.work_item_id"
    " WHERE e.actor_uid IN (SELECT uid FROM identity_registry WHERE kind = 'actor')"
    " AND e.occurred_at >= :floor AND e.kind = 'task' AND e.event IN (SELECT value FROM json_each(:events))"
    " UNION ALL "
    "SELECT e.ingest_seq, e.event_id, e.occurred_at, e.work_item_id, w.fleet_uid"
    " FROM events e INDEXED BY idx_events_kind_seq JOIN work_items w ON w.work_item_id = e.work_item_id"
    " WHERE e.kind = 'task' AND e.ingest_seq > coalesce((SELECT b.ingest_seq FROM events b INDEXED BY idx_events_kind_seq"
    " WHERE b.kind = 'task' AND b.ingested_at < :floor ORDER BY b.ingest_seq DESC LIMIT 1), 0)"
    " AND e.actor_uid IS NULL AND e.occurred_at >= :floor AND e.event IN (SELECT value FROM json_each(:events))")
_REPORT_SQL = (
    "SELECT body, privacy, truncated FROM communications WHERE msg_id = ? AND work_item_id = ?"
    " AND assignment_id = ? AND sender_uid = ? AND emitter = ? AND message_class = 'report'")


class FinishedQueryError(TaskQueryError):
    """A question this read can't take. Its own words reach the person."""
    public_message = True


@dataclass(frozen=True)
class FinishedPage:
    items: tuple[dict, ...]
    next_cursor: str | None
    unread: tuple[str, ...]  # teams that could not be read in full, by name


def shortened(text: str | None, limit: int) -> str | None:
    return text if text is None or len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _moment(since) -> str:
    key = instant_key(since)
    if key is None:
        raise FinishedQueryError("since needs a time with its zone, such as 2026-12-23T00:00:00+01:00")
    return key


def _floor(moment: str) -> str:
    """The earliest text a stored time at or after ``moment`` can have. Rows keep the offset they were
    written with, and an offset is always less than a day."""
    at = datetime.fromisoformat(moment.replace("Z", "+00:00"))
    try:
        return (at - timedelta(days=1)).astimezone(timezone.utc).isoformat()[:19]
    except OverflowError:
        return ""


def _words(event) -> dict:
    try:
        detail = json.loads(event.detail) if event.detail else {}
    except (TypeError, ValueError):
        return {}
    return detail if isinstance(detail, dict) else {}


def words_of(event) -> tuple[str | None, str]:
    """The words an event was recorded with, and whether they are there: "captured", "withheld" or "missing"."""
    detail = _words(event)
    # A report gives a summary, or a reason when it failed or is blocked; taking work back gives a reason.
    text = next((detail[key] for key in ("summary", "reason") if isinstance(detail.get(key), str)), None)
    # The task commands never record these without words, so theirs were kept private. Anybody else's may have been
    # kept private or never given: nothing says which.
    return text, "captured" if text is not None else "withheld" if event.emitter == TASK_EMITTER else "missing"


def _result(conn, event) -> dict:
    """The words and the links the task was ended with. None is "can't be shown", never "there were none"."""
    detail = _words(event)
    text, state = words_of(event)
    owned = event.emitter == TASK_EMITTER
    links = {"pr_url": detail.get("pr_url"), "pr_role": detail.get("pr_role"), "artifacts": None, "issues": None}
    if owned and (event.source_ref or "").startswith("report:"):
        row = conn.execute(_REPORT_SQL, (event.source_ref[len("report:"):], event.task_id, event.assignment_id,
                                         event.actor_uid, TASK_EMITTER)).fetchone()
        report = decode_report_body(row[0], privacy=row[1], truncated=bool(row[2])).payload if row else None
        if report is not None:
            links.update(artifacts=list(report.artifacts), issues=list(report.issues))
    return {"summary": shortened(text, SUMMARY), "summary_state": state, "links": links}


def _checkers(conn, teams: set[str], known: Mapping[str, Collection[str]]) -> dict[str, dict[str, str]]:
    """The uids of the bots that check each team's work, by id. Of a team that ``known`` doesn't have, only a bot
    called ``reviewer`` is known to."""
    wanted = {f"bot:{team}/{bot}": (team, bot) for team in teams for bot in known.get(team, ("reviewer",))}
    uids: dict[str, dict[str, str]] = {team: {} for team in teams}
    for alias, uid in conn.execute("SELECT alias, uid FROM identity_registry WHERE kind = 'actor'"
                                   " AND alias IN (SELECT value FROM json_each(?))", (json.dumps(sorted(wanted)),)):
        team, bot = wanted[alias]
        uids[team][bot] = uid
    return uids


def _review(task, team: str, uids: dict[str, str]) -> dict | None:
    found = newest_review(task, uids)
    return found and {"by_alias": f"bot:{team}/{found.pop('by')}", **found}


def list_finished(conn: sqlite3.Connection, *, fleets: dict[str, str], since: str | None, state: str = "completed",
                  bot_uid: str | None = None, limit: int = PAGE, cursor: str | None = None,
                  checkers: Callable[[], Mapping[str, Collection[str]]] = dict, window: str | None = None) -> FinishedPage:
    """The tasks of ``fleets`` (uid to name) that ended in ``state`` at or after ``since``, newest first.

    ``window`` is how ``since`` was asked for when it was a time back from now, such as ``7d``. A cursor then holds it
    too, so a page asked for with another window is refused.

    ``checkers`` gives the bots that check each team's work, by the team's name (``review_queries.checkers``). The
    records don't hold that. It is asked only when there is something to tell. The default knows of no team.

    A team whose records can't be read is named in ``unread``, and the others still answer. The caller owns
    the read snapshot. A task ends once and for good, so no task comes twice; one that ends while somebody
    turns the page, or whose end is recorded late, may only be found by asking again from the start.
    ``unread`` is about this page: the pages together were read in full only when none of them names a team.
    """
    if state not in _ENDS:
        raise FinishedQueryError("only completed, failed or cancelled tasks have ended: name one of those states")
    if type(limit) is not int or not 1 <= limit <= PAGE:
        raise FinishedQueryError(f"limit must be between 1 and {PAGE}")
    moment = _moment(since)
    # One team by its id, never all of them: a computer can have more than a cursor can hold.
    scope = {"query": "finished-v1", "fleet_uid": next(iter(fleets)) if len(fleets) == 1 else None,
             "state": state, "since": moment, "bot_uid": bot_uid, "limit": limit}
    if window is not None:  # only then: a cursor made for a time with its zone stays as it was
        scope["window"] = window
    after = _after(cursor, scope)
    ended = []
    for seq, event_id, at, task_id, fleet_uid in conn.execute(
            _ENDED_SQL, {"floor": _floor(moment), "events": json.dumps(_ENDS[state])}):
        key = instant_key(at)
        if fleet_uid in fleets and key is not None and key >= moment and (
                after is None or (key, seq) < (after[1], after[0])):
            ended.append((key, seq, event_id, task_id, fleet_uid))
    ended.sort(reverse=True)

    unread, moves = set(), {}
    for uid in {row[4] for row in ended}:
        try:
            moves[uid] = read_moves(conn, fleet_uid=uid)
        except TaskStateError:
            unread.add(uid)
    ended = [row for row in ended if row[4] in moves]

    found = []
    while ended and len(found) <= limit:
        batch, ended = ended[:limit + 1], ended[limit + 1:]
        tasks = {}
        for uid in {row[4] for row in batch}:
            snapshot = read_tasks(conn, fleet_uid=uid, moves=moves[uid],
                                  task_ids=[row[3] for row in batch if row[4] == uid])
            tasks.update((task.task_id, task) for task in snapshot.tasks)
        for key, seq, event_id, task_id, uid in batch:
            task = tasks[task_id]
            if task.state is None:  # its history doesn't add up, so nobody can say whether it ended
                unread.add(uid)
            elif (task.state == state and task.terminal_event.event_id == event_id
                    and (bot_uid is None or _matches_bot(task, bot_uid))):
                found.append((key, seq, task))
    page = found[:limit]
    names = dict(conn.execute(
        "SELECT uid, alias FROM identity_registry WHERE uid IN (SELECT value FROM json_each(?))",
        (json.dumps([task.terminal_event.actor_uid for *_, task in page]),)).fetchall())
    check = _checkers(conn, {fleets[task.fleet_uid] for *_, task in page}, checkers()) if page else {}
    items = tuple({
        "task_id": task.task_id, "task_title": shortened(task.title, TITLE), "fleet": fleets[task.fleet_uid],
        "fleet_uid": task.fleet_uid, "project_key": task.project_key, "state": state,
        "finished_at": task.terminal_event.occurred_at, "finished_by_uid": task.terminal_event.actor_uid,
        "finished_by_alias": names.get(task.terminal_event.actor_uid), **_result(conn, task.terminal_event),
        "review": _review(task, fleets[task.fleet_uid], check[fleets[task.fleet_uid]])} for *_, task in page)
    token = _cursor(scope, (page[-1][1], page[-1][0])) if len(found) > limit else None
    return FinishedPage(items, token, tuple(sorted(fleets[uid] for uid in unread)))
