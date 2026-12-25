"""Record what the key check found, and tell who needs to know (#3400).

``key_checks`` answers whether each key works. This module keeps those
answers in the Plane and turns them into problems:

- **Every answer** is an ``env.key_state`` sample per bot and key, with the
  key's name, its level, its result and any other value at fault. Never the
  value, its length or any of its characters. Samples are kept 30 days.
- **A problem** is one key at one level (``KeyResult.problem``). Only a
  definite answer opens or ends one (#2424): a refusal or an absence opens
  it, ``works`` ends it, and ``no_answer`` or ``unknown`` do neither. One
  that no bot uses any more, at that level, is closed with a message saying
  so, so it never reads as open for good. It stays open while a tool of a
  bot it names cannot be read, since that tool may use the key. Its
  events, ``key_problem_opened``, ``key_problem_reminded`` and
  ``key_problem_recovered``, are kept for good, and the newest says whether it
  is open, since when, and how many reminders went out.
- **One message when it opens**, reminders at 1, 3 and 7 days and then weekly
  with its age, and one when it ends (#1095, #1169: the first message is not
  a reminder). The manager's session and the fleet's Telegram chat get each;
  the bots the problem names get the opening and the end, so they pause that
  work and take it up again.
- **A key that gets no answer** says nothing at first, then "not verified
  since" on the same days, as ``key_unverified_reminded`` and never as a
  problem. A key with no check is left out.
- **A Plane that cannot be read or written** changes nothing about the check:
  the run sends one message naming the keys that fail and saying the record
  could not be used, and no problem message, since without the record each
  run would send it again.
- **A run cut to one key** (``FleetCheck.whole`` is False, as when one is
  saved) opens and ends problems only for the bots and keys it has answers
  for. Every other problem stays as it is, for the next whole run. A whole run
  that began before it read that key as it was then, so it takes the newer
  answer.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from typing import Callable
from uuid import uuid4

from .config import TELEGRAM_PLUGIN_TOKEN_VAR
from .env_tiers import IN_FLEET_YAML, YAML_FILE
from .key_checks import ALERT_CHAT, DEFINITE, SIGN_IN, TOOL_FILE, FleetCheck, KeyResult
from .plane.ids import derive_uid
from .reference_hints import APPLY_SETTINGS

OPENED = "key_problem_opened"
REMINDED = "key_problem_reminded"
RECOVERED = "key_problem_recovered"
UNVERIFIED = "key_unverified_reminded"
EVENTS = (OPENED, REMINDED, RECOVERED, UNVERIFIED)
#: The one message of a run whose record cannot be used.
UNUSABLE = "key_record_unusable"
SOURCE = "key-check"
#: Which way a failing answer reads, worst first, when one problem's bots got
#: different answers (one bot's project is not found, another's is).
_WORST = ("rejected", "lacks_permission", "missing", "works", "unknown", "no_answer")


class RecordUnusable(RuntimeError):
    """The Plane could not be read, or written, for this run."""


def _days(days: int) -> str:
    return f"{days} day" if days == 1 else f"{days} days"


def reminder_due(reminders: int) -> int:
    """The age in days the next reminder waits for: 1, 3, 7, then weekly.
    ``reminders`` counts reminders only; the opening message is not one."""
    return (1, 3, 7)[reminders] if reminders < 3 else 7 * (reminders - 1)


@dataclass(frozen=True)
class Group:
    """One problem identity's answer this run, over every bot that uses it."""

    problem: str
    key: str
    label: str
    where: str
    level: str
    service: str
    #: "failing", "works", "unverified" or "unchecked"; "gone" for an open
    #: problem no bot uses any more.
    state: str
    result: str
    detail: str
    at_fault: str | None
    bots: tuple[str, ...]
    #: The bots whose answer fails, which a problem names.
    affected: tuple[str, ...]

    @property
    def named(self) -> str:
        """The key and its level, as every message names them."""
        return f"{self.label} ({self.where})"


@dataclass(frozen=True)
class Episode:
    """The newest record of one identity: a problem, or a run of no answers."""

    since: datetime
    reminders: int
    open: bool = True
    #: The newest record's own data: what a problem no bot uses any more is
    #: closed under.
    data: dict = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class Record:
    problems: dict[str, Episode]
    unverified: dict[str, Episode]
    #: The last definite answer's time, and the first sample's, per identity,
    #: from the samples the Plane still keeps.
    last_definite: dict[str, datetime]
    first_seen: dict[str, datetime]


@dataclass(frozen=True)
class Notice:
    event: str
    group: Group
    since: datetime
    reminders: int
    text: str
    #: The bots whose sessions get it besides the manager's.
    bots: tuple[str, ...] = ()
    #: Those that were told of the problem and have it no more, while other bots do.
    left: tuple[str, ...] = ()
    #: How often a bot joined or left it.
    changes: int = 0
    #: Those of ``bots`` that have another key now, which got no answer or cannot be tested.
    unsure: tuple[str, ...] = ()


@dataclass(frozen=True)
class Report:
    groups: tuple[Group, ...]
    notices: tuple[Notice, ...]
    #: None when the record was used; else why not, as the fallback said.
    record_unusable: str | None
    sent: tuple[str, ...]
    #: None when this run's samples were recorded; else why not.
    unrecorded: str | None = None


def group_results(results: tuple[KeyResult, ...] | list[KeyResult]) -> list[Group]:
    """Fold per-bot answers into one per problem identity. A key another
    key's check tests (``part_of``) is that key's, and opens nothing. A key
    that works for one bot works, though a second bot's use of it has no check."""
    by_problem: dict[str, list[KeyResult]] = {}
    for row in results:
        if row.part_of is None:
            by_problem.setdefault(row.problem, []).append(row)
    groups = []
    for problem, rows in sorted(by_problem.items()):
        failing = [r for r in rows if r.failing]
        if failing:
            worst = min(failing, key=lambda r: (_WORST.index(r.result), r.bot))
            state = "failing"
        elif unverified := [r for r in rows if r.result not in DEFINITE and r.checked]:
            worst, state = unverified[0], "unverified"
        elif works := [r for r in rows if r.result == "works"]:
            worst, state = works[0], "works"
        else:
            worst, state = rows[0], "unchecked"
        first = rows[0]
        groups.append(Group(problem, first.key, first.label, first.where, first.level,
                            worst.service, state, worst.result, worst.detail, worst.at_fault,
                            tuple(sorted({r.bot for r in rows})),
                            tuple(sorted({r.bot for r in failing}))))
    return groups


def _fix(group: Group, fleet: str) -> str:
    """The step that fixes it. The Connectors screen, which phase 6 adds,
    comes first once the computer has a workspace link."""
    if group.key == SIGN_IN:
        return "a person runs `gh auth login` on this computer"
    if group.key == ALERT_CHAT:
        return "add the sending bot to the alert chat, or correct the chat in fleet.yaml"
    key = group.at_fault or group.key
    # The command saves for one fleet: a refused key at a wider level would stay there, for every other fleet.
    # A Telegram token with a name of its own is read before the channel folder's, so the command fixes that one.
    again = f"run `claudlobby --fleet {fleet} host credentials check`"
    if group.level in IN_FLEET_YAML:
        file = f"replace the file that {group.where} names for {key}, or " if group.level == YAML_FILE else ""
        return (f"{file}{'correct' if group.at_fault or file else 'set'} {key} under {group.where}, which a person applies "
                f"with `{APPLY_SETTINGS}`, then {again}")
    # Another value at fault may stand at another level than the bot's own, where a new one would only hide it.
    alone = group.bots[0] if group.level == "bot" and not group.at_fault and group.bots else ""
    if group.level in ("host", "root", "bot") and not alone or key == TELEGRAM_PLUGIN_TOKEN_VAR:
        what = f"correct {key}" if group.at_fault else f"set {key}"
        return f"{what} in the {group.where if group.level else 'channel'} .env, then {again}"
    # The bots read this too, and the command refuses them.
    return (f"a person runs `claudlobby --fleet {fleet} connector keys set {key}{alone and f' --bot {alone}'}` in a "
            "terminal on this computer; it asks for the value, tests it and saves it")


def _names(bots: tuple[str, ...]) -> str:
    return ", ".join(bots) if bots else "no bot"


def _when(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def decide(groups: list[Group], record: Record, now: datetime, fleet: str, *,
           whole: bool = True, neither: dict[tuple[str, str], str] | None = None) -> list[Notice]:
    """What to record and say this run. Pure: the record in, the notices out.
    A run that is not ``whole`` ends a problem only when it has an answer about
    that key for every bot the problem names. ``neither`` is ``FleetCheck``'s:
    a bot with neither key of a pair has its answer under the other one."""
    answered = {(bot, g.key) for g in groups for bot in g.bots}
    unread = {bot for g in groups if g.level == TOOL_FILE for bot in g.bots}
    failing = {(bot, g.key) for g in groups for bot in g.affected}
    failing |= {(bot, key) for (bot, key), other in (neither or {}).items() if (bot, other) in failing}
    works = {(bot, g.key) for g in groups if g.state == "works" for bot in g.bots}
    unsure = {(bot, g.key) for g in groups if g.state in ("unverified", "unchecked") for bot in g.bots}

    def told(data: dict) -> tuple[str, ...]:
        return tuple(b for b in data.get("bots") or () if isinstance(b, str))

    def may_end(data: dict) -> bool:
        bots = data.get("bots") or ()
        return whole or bool(bots) and all((bot, data.get("key")) in answered for bot in bots)

    def may_be_used(data: dict) -> bool:
        """A tool that cannot be read may use the key, and no other row says where its bot gets that."""
        return any(bot in (data.get("bots") or ()) and (bot, data.get("key")) not in answered for bot in unread)

    notices = []
    for g in groups:
        problem = record.problems.get(g.problem)
        open_ = problem is not None and problem.open
        if g.state == "failing":
            before = told(problem.data) if open_ else ()
            joined = tuple(b for b in g.affected if b not in before)
            left = tuple(b for b in before if (b, g.key) in works)  # with a value from another level
            # One that it did not ask about, or got no answer for, still has the problem.
            still = {b for b in before if (b, g.key) not in works | failing and (
                not whole or b in unread or (b, g.key) in answered)}
            g = replace(g, affected=tuple(sorted({*g.affected, *still})))
            body = f"{g.named}: {g.detail}. Bots: {_names(g.affected)}. To fix: {_fix(g, fleet)}."
            if not open_:
                notices.append(Notice(OPENED, g, now, 0, f"Key problem since {_when(now)}: {body}", joined))
                continue
            days = (now - problem.since).days
            due = days >= reminder_due(problem.reminders)
            if joined or left or due:
                said = ([f"now for {_names(joined)} too"] * bool(joined) + [f"no longer for {_names(left)}"] * bool(left)
                        + [f"still open after {_days(days)}"] * due)
                notices.append(Notice(REMINDED, g, problem.since, problem.reminders + due,
                                      f"Key problem, {', '.join(said)}: {body}", joined, left,
                                      _changes(problem.data) + bool(joined or left)))
        elif g.state == "works" and open_ and may_end(problem.data):
            elsewhere = tuple(b for b in told(problem.data) if b not in g.bots and (b, g.key) in works | unsure)
            notices.append(Notice(RECOVERED, g, problem.since, problem.reminders,
                                  f"Key problem ended: {g.named} works again. "
                                  f"It was open since {_when(problem.since)}.", (*g.bots, *elsewhere),
                                  unsure=tuple(b for b in elsewhere if (b, g.key) not in works)))
        elif g.state == "unverified":
            since = record.last_definite.get(g.problem)
            episode = record.unverified.get(g.problem)
            if since is None:
                since = episode.since if episode is not None else record.first_seen.get(g.problem, now)
            reminders = episode.reminders if episode is not None and episode.since == since else 0
            days = (now - since).days
            if days >= reminder_due(reminders):
                notices.append(Notice(UNVERIFIED, g, since, reminders + 1,
                                      f"Not verified since {_when(since)} ({_days(days)}): "
                                      f"{g.named}. "
                                      f"{g.detail}. No answer is no evidence the key is dead."))
    checked = {g.problem for g in groups}
    for identity, problem in sorted(record.problems.items()):
        if not problem.open or identity in checked:
            continue
        if may_end(problem.data) and not may_be_used(problem.data):
            # No bot uses the key at this level any more: it was removed, or
            # moved to another level, which is a problem identity of its own.
            # Its problem ends here, or it would read as open for good.
            # A bot whose value from elsewhere fails too was told so above, and takes up nothing yet.
            gone = _gone(identity, problem.data)
            paused = tuple(b for b in told(problem.data) if (b, gone.key) not in failing)
            notices.append(Notice(RECOVERED, gone, problem.since, problem.reminders,
                                  f"Key problem closed: {gone.named} is no longer "
                                  f"used by any bot at that level. It was open since "
                                  f"{_when(problem.since)}.", paused,
                                  unsure=tuple(b for b in paused if (b, gone.key) in unsure - works)))
        elif left := tuple(b for b in told(problem.data) if (b, problem.data.get("key")) in works):
            # The run did not ask about it, as when one bot gets a key of its own.
            at_fault = problem.data.get("at_fault")
            g = replace(_gone(identity, problem.data), state="failing", result=str(problem.data.get("result") or ""),
                        detail=str(problem.data.get("detail") or ""), at_fault=at_fault if isinstance(at_fault, str) else None,
                        affected=tuple(b for b in told(problem.data) if b not in left))
            notices.append(Notice(REMINDED, g, problem.since, problem.reminders,
                                  f"Key problem, no longer for {_names(left)}: {g.named}: {g.detail}. "
                                  f"Bots: {_names(g.affected)}. To fix: {_fix(g, fleet)}.", (), left,
                                  _changes(problem.data) + 1))
    return notices


def _changes(data: dict) -> int:
    """How often a bot joined or left the problem, by its newest record. One made before that was counted has none."""
    return data["changes"] if isinstance(data.get("changes"), int) else 0


def _gone(identity: str, data: dict) -> Group:
    """The group a problem no bot uses any more is closed under, from its
    newest record."""
    key = str(data.get("key") or identity.partition("@")[0])
    return Group(identity, key, str(data.get("label") or key), str(data.get("where") or "not set"),
                 str(data.get("level") or ""), str(data.get("service") or ""), "gone", "",
                 "no bot uses it at this level any more", None, (), ())


# ----------------------------------------------------------------------
# The Plane
# ----------------------------------------------------------------------


def _parse(at: str) -> datetime:
    value = datetime.fromisoformat(at)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


#: Every record of this module is about the fleet itself, and the read seeks
#: the events with that subject, as the one of a task's moves does. No index
#: serves these names: by them alone it went through the fleet's whole history.
_EVENTS_SQL = (
    "SELECT e.event, e.detail FROM events e INDEXED BY idx_events_subject"
    " WHERE e.kind = 'system' AND e.subject_uid = ?1 AND e.fleet_uid = ?1"
    " AND e.source_ref LIKE 'fleet-events:%' AND e.event IN (?2, ?3, ?4, ?5)"
    " ORDER BY julianday(e.occurred_at), e.ingest_seq")
#: The samples of a fleet's bots, through the samples' subject index. ``whole``
#: is NULL for a value that is no JSON, which does not say what run it is of:
#: it is neither, and ``_answers`` skips it.
_SAMPLES_OF = (
    "WITH s AS (SELECT m.ingest_seq, m.occurred_at, m.value, i.alias,"
    " CASE WHEN json_valid(m.value) THEN json_extract(m.value, '$.partial') IS NULL END AS whole FROM identity_registry i"
    " JOIN metric_samples m ON m.subject_uid = i.uid AND m.metric = 'env.key_state'"
    " WHERE i.kind = 'bot_instance' AND i.parent_uid = ? AND m.fleet_uid = ?)")
_SAMPLES_SQL = _SAMPLES_OF + (
    " SELECT json_extract(value, '$.problem') AS problem,"
    " MAX(CASE WHEN json_extract(value, '$.result') IN (%s) THEN julianday(occurred_at) END),"
    " MIN(julianday(occurred_at)) FROM s WHERE json_valid(value) GROUP BY problem"
    % ", ".join(f"'{result}'" for result in sorted(DEFINITE)))


def _from_julian(day: float | None) -> datetime | None:
    """SQLite's day number as a time, to the second, so the same sample reads
    as the same instant on every run."""
    if day is None:
        return None
    return datetime(2000, 1, 1, 12, tzinfo=timezone.utc) + timedelta(seconds=round((day - 2451545.0) * 86400))


def _fleet_uid(conn, fleet: str) -> str | None:
    """The fleet's Plane identity, None before its first record."""
    from .plane.identity import lookup
    from .plane.schema_state import require_current_schema

    require_current_schema(conn)
    return lookup(conn, "fleet", fleet)


def _records(conn, uid: str | None) -> list[tuple[str, dict]]:
    """(event, data) for each record this module wrote, oldest first; any
    other row is skipped, never a crash."""
    out = []
    for event, detail in conn.execute(_EVENTS_SQL, (uid, *EVENTS)).fetchall() if uid else ():
        try:
            data = json.loads(detail)["data"]
            if isinstance(data["problem"], str) and isinstance(data.get("reminders", 0), int):
                _parse(data["since"])
                out.append((event, data))
        except (ValueError, KeyError, TypeError):
            continue
    return out


def _episodes(events: list[tuple[str, dict]]) -> tuple[dict[str, Episode], dict[str, Episode]]:
    """The newest problem record, and the newest no-answer record, of each identity."""
    problems: dict[str, Episode] = {}
    unverified: dict[str, Episode] = {}
    for event, data in events:
        episode = Episode(_parse(data["since"]), data.get("reminders", 0), open=event != RECOVERED,
                          data=data)
        (unverified if event == UNVERIFIED else problems)[data["problem"]] = episode
    return problems, unverified


def _read_plane(root, read: Callable):
    """``read(conn)`` on a read-only Plane connection, closed after. Raises
    ``RecordUnusable`` when the Plane cannot be opened or read, never
    answering for it."""
    from .plane.db import open_ro

    conn, why = open_ro(root)
    if conn is None:
        raise RecordUnusable(why or "the Plane cannot be opened")
    try:
        return read(conn)
    except (sqlite3.Error, RuntimeError) as exc:
        raise RecordUnusable(f"the Plane cannot be read: {exc}") from exc
    finally:
        conn.close()


def read_record(root, fleet: str, *, samples: bool = True) -> Record:
    """The newest problem and no-answer record of each identity in ``fleet``,
    and, with ``samples``, when each was last answered definitely and first
    seen (only a no-answer reminder needs them, and they cost a pass over the
    bots' key samples). Raises ``RecordUnusable`` when the Plane cannot answer: an
    unreadable record is never read as an empty one, which would open every
    problem again."""
    def read(conn):
        uid = _fleet_uid(conn, fleet)
        seen = conn.execute(_SAMPLES_SQL, (uid, uid)).fetchall() if uid and samples else []
        return _records(conn, uid), seen

    events, seen = _read_plane(root, read)
    problems, unverified = _episodes(events)
    last_definite = {p: d for p, d in ((p, _from_julian(day)) for p, day, _ in seen) if p and d}
    first_seen = {p: d for p, d in ((p, _from_julian(day)) for p, _, day in seen) if p and d}
    return Record(problems, unverified, last_definite, first_seen)


def open_problems(conn, fleet: str) -> list[dict]:
    """The problems open now, each its newest record's data, oldest first, on a
    connection the caller holds (``brief`` reads them in its one Plane
    session). Raises ``sqlite3.Error`` or ``RuntimeError`` when the Plane
    cannot answer."""
    problems, _ = _episodes(_records(conn, _fleet_uid(conn, fleet)))
    return sorted((e.data for e in problems.values() if e.open), key=lambda data: data["since"])


def samples(fleet: str, results, now: datetime, *, whole: bool = True) -> list[dict]:
    """One ``env.key_state`` sample per bot and key: names, never values. The
    detail is the one the problem messages carry, every key the run held
    already replaced; ``checked`` and ``part_of`` let ``last_run`` group the
    answers as the run did, and ``partial`` marks those of a run that was not
    ``whole``."""
    at = now.astimezone(timezone.utc).isoformat()
    return [{"event_type": "metric_sample", "emitter": SOURCE, "fleet": fleet,
             "occurred_at": at,
             "payload": {"subject_kind": "bot_instance", "subject": f"bot:{fleet}/{row.bot}",
                         "metric": "env.key_state",
                         "value": {"key": row.key, "level": row.level, "result": row.result,
                                   "at_fault": row.at_fault, "problem": row.problem,
                                   "service": row.service, "detail": row.detail,
                                   "checked": row.checked, "part_of": row.part_of,
                                   **({} if whole else {"partial": True})},
                         "status": "alert" if row.failing else "ok" if row.result == "works" else "warn"}}
            for row in results]


@dataclass(frozen=True)
class LastRun:
    """What is recorded of a fleet's keys: the answers of its newest whole key
    check, with those of the keys tested alone since. Before there is a whole
    one, the newest answer of each key that was tested alone."""

    #: When the whole check was recorded. Without one, the time of the oldest
    #: of ``results``: no answer is older than what a reader says of them all.
    at: datetime
    results: tuple[KeyResult, ...]
    #: When each answer was recorded, by bot and key: never before ``at``.
    times: dict[tuple[str, str], datetime] = field(default_factory=dict)


#: The newest whole run's (every sample of one run carries the run's time, the
#: last column), then those of the runs cut to one key since, which take the
#: place of its answers. With no whole run, every sample, and no such time.
_LAST_RUN_SQL = _SAMPLES_OF + (
    ", run AS (SELECT ingest_seq, occurred_at FROM s"
    " WHERE whole ORDER BY ingest_seq DESC LIMIT 1)"
    " SELECT s.alias, s.occurred_at, s.value, run.occurred_at FROM s LEFT JOIN run ON 1"
    " WHERE run.ingest_seq IS NULL OR s.occurred_at = run.occurred_at"
    " OR (s.ingest_seq > run.ingest_seq AND NOT s.whole)"
    " ORDER BY s.ingest_seq")


def _answers(fleet: str, rows) -> dict[tuple[str, str], tuple[str, KeyResult]]:
    """The newest answer per bot and key in ``rows`` of (alias, time, value, ...), with its time."""
    results: dict[tuple[str, str], tuple[str, KeyResult]] = {}
    prefix = f"bot:{fleet}/"
    for alias, at, value, *_run in rows:
        try:
            data = json.loads(value)
            key, level, result = str(data["key"]), str(data.get("level") or ""), str(data["result"])
        except (ValueError, KeyError, TypeError):
            continue  # not a sample this module wrote
        at_fault, part_of = data.get("at_fault"), data.get("part_of")
        # A sample written before `checked` was recorded: its "Not checked"
        # rows are the ones that read `unknown`.
        checked = data["checked"] is not False if "checked" in data else result != "unknown"
        bot = str(alias).removeprefix(prefix)
        results[bot, key] = at, KeyResult(
            bot, key, str(data.get("service") or ""), level, result,
            str(data.get("detail") or ""), at_fault if isinstance(at_fault, str) else None,
            checked, part_of if isinstance(part_of, str) else None)
    return results


def _with_newer(root, fleet: str, check: FleetCheck, now: datetime) -> FleetCheck:
    """``check`` with the answer of any key tested alone since it began, as when one is saved meanwhile."""
    def read(conn):
        uid, began = _fleet_uid(conn, fleet), (now - timedelta(seconds=check.seconds)).isoformat()
        return conn.execute(_SAMPLES_OF + " SELECT alias, occurred_at, value FROM s WHERE NOT whole"
                            " AND julianday(occurred_at) > julianday(?) ORDER BY ingest_seq", (uid, uid, began)).fetchall()

    newer = _answers(fleet, _read_plane(root, read))
    return replace(check, results=tuple(newer.get((row.bot, row.key), ("", row))[1] for row in check.results))


def last_run(root, fleet: str) -> LastRun | None:
    """What the newest whole key check recorded for ``fleet``, by hand or
    hourly: one ``KeyResult`` per bot and key. A key tested alone since, as when
    it is saved, has that newer answer. With no whole check on record, as in the
    first hour of an installation, it is the newest answer of each key tested
    alone, and ``at`` is the time of the oldest of them. None is for a fleet
    with no answer at all. Raises ``RecordUnusable`` when the Plane cannot
    answer, or none of those samples can be read, never reading either as no
    run or an empty one. ``host doctor`` and ``connector keys list`` read it, so
    they show the job's own answers."""
    def read(conn):
        uid = _fleet_uid(conn, fleet)
        return conn.execute(_LAST_RUN_SQL, (uid, uid)).fetchall() if uid else []

    rows = _read_plane(root, read)
    results = _answers(fleet, rows)
    if not rows:
        return None
    if not results:
        # Read as a run with no answers, the record would pass as "0 work".
        raise RecordUnusable(f"none of the {len(rows)} newest key answer(s) can be read")
    times = {who: _parse(at) for who, (at, _row) in results.items()}
    whole = rows[0][3]
    return LastRun(_parse(whole) if whole else min(times.values()), tuple(row for _at, row in results.values()), times)


def _event_data(notice: Notice, fleet: str) -> dict:
    g = notice.group
    return {"problem": g.problem, "key": g.key, "label": g.label, "level": g.level,
            "where": g.where, "service": g.service, "result": g.result, "at_fault": g.at_fault,
            "detail": g.detail, "fix": _fix(g, fleet), "bots": list(g.affected or notice.bots or g.bots),
            "since": notice.since.astimezone(timezone.utc).isoformat(),
            "reminders": notice.reminders, "changes": notice.changes}


def events(fleet: str, notices: list[Notice], now: datetime, *, refused: bool = False) -> list[dict]:
    """The notices' records. Each event id is derived from what it records,
    so a run that is tried again records nothing twice. ``refused``: the
    alert chat is declared with no sender (``AlertRoute.refused``)."""
    from .plane.fleet_events import fleet_event_request

    at = now.astimezone(timezone.utc).isoformat()
    raw = []
    for notice in notices:
        data = _event_data(notice, fleet)
        key = f"{fleet}:{notice.event}:{data['problem']}:{data['since']}:{data['reminders']}"
        if notice.changes:  # one that a bot joined or left is no other reminder by its number
            key += f":{notice.changes}"
        common = dict(fleet=fleet, subject_kind="fleet", subject=fleet, source=SOURCE, data=data,
                      occurred_at=at, legacy_ts=at, event_id=derive_uid("ev", key), key=key)
        if notice.event == OPENED:
            raw.append(fleet_event_request("key_problem_opened", **common))
        elif notice.event == REMINDED:
            raw.append(fleet_event_request("key_problem_reminded", **common))
        elif notice.event == RECOVERED:
            raw.append(fleet_event_request("key_problem_recovered", **common))
        else:
            raw.append(fleet_event_request("key_unverified_reminded", **common))
        if notice.group.key == ALERT_CHAT and notice.event in (OPENED, REMINDED):
            # The alert chat's own record, under the types fleet-pulse and the
            # observability guide already name for it.
            pair = {**common, "data": {"reason": notice.text},
                    "event_id": derive_uid("ev", "pair:" + key), "key": "pair:" + key}
            raw.append(fleet_event_request("alert_target_refused", **pair) if refused
                       else fleet_event_request("alert_pair_unreachable", **pair))
    return raw


# ----------------------------------------------------------------------
# The run
# ----------------------------------------------------------------------


def report(context, check: FleetCheck, *, now: datetime | None = None,
           read: Callable = read_record, emit: Callable | None = None,
           notify: Callable | None = None, deliver: Callable | None = None, saved: bool = True) -> Report:
    """Record ``check`` and send what it calls for. Nothing here raises for a
    Plane or a carrier that fails: each is reported, and the key check stands.

    ``saved`` says that it tested what the files held. A key saved while it ran
    was tested then, and that answer takes the place of this one. It is False for
    the test of a value that is being saved: an answer recorded meanwhile is about
    the value before."""
    now = now or datetime.now(timezone.utc)
    fleet = context.fleet.name
    root = context.paths.root
    if emit is None:
        from .plane.emit_api import emit_batch as emit
    notify = notify or _notify
    deliver = deliver or _deliver
    if saved:
        with suppress(RecordUnusable):  # told below
            check = _with_newer(root, fleet, check, now)
    groups = group_results(check.results)
    unrecorded = None
    try:
        emit(root, samples(fleet, check.results, now, whole=check.whole))
    except Exception as exc:  # noqa: BLE001 - samples are history; the problems below still run
        unrecorded = f"this run's answers were not recorded ({type(exc).__name__})"
    unusable = None
    notices: list[Notice] = []
    try:
        record = read(root, fleet, samples=any(g.state == "unverified" for g in groups))
    except RecordUnusable as exc:
        unusable = str(exc)
    else:
        notices = decide(groups, record, now, fleet, whole=check.whole, neither=check.neither)
        if notices:
            refused = bool(check.route and check.route.refused)
            try:
                emit(root, events(fleet, notices, now, refused=refused), require_commit=True)
            except Exception as exc:  # noqa: BLE001 - see the module docstring
                unusable = f"the Plane could not record this run ({type(exc).__name__})"
                notices = []
    sent, went_on = [], set()
    if unusable is not None and check.whole:
        failing = [g for g in groups if g.state == "failing"]
        listed = "; ".join(f"{g.named}: {g.detail}" for g in failing) or "no key fails"
        text = (f"Key check: the record of key problems could not be used ({unusable}), so no "
                f"problem can be opened, reminded or ended until it can. Failing now: {listed}.")
        sent.append(notify(context, check, UNUSABLE, text))
    for notice in notices:
        sent.append(notify(context, check, notice.event, notice.text))
        for bot in (*notice.bots, *notice.left):
            # A bot no longer in the fleet has no session to tell.
            if bot == context.fleet.manager or bot not in context.fleet.bots:
                continue
            left = bot in notice.left
            if left or notice.event == RECOVERED:
                if (bot, notice.group.key) in went_on:
                    continue  # it had the key's problem at two levels, and one end of it is enough
                went_on.add((bot, notice.group.key))
            sent.append(deliver(context, bot, _bot_text(notice, bot, left)))
    return Report(tuple(groups), tuple(notices), unusable, tuple(s for s in sent if s), unrecorded)


def _bot_text(notice: Notice, bot: str, left: bool = False) -> str:
    g = notice.group
    if left:
        return (f"[key problem ended] {g.named} still does not work, but you have another one now, which does. "
                "Take up the work you paused for it.")
    if notice.event == RECOVERED:
        now = "is no longer used at that level" if g.state == "gone" else "works again"
        if bot in notice.unsure:
            return (f"[key problem ended] {g.named} {now}. The one that you have instead could not be tested, so it is not known "
                    "to work. Take up the work you paused, and say so if it still fails.")
        return f"[key problem ended] {g.named} {now}. Take up the work you paused for it."
    return (f"[key problem] {g.named} does not work: {g.detail}. "
            "Pause the work that needs it; you will be told when it works again.")


def _notify(context, check: FleetCheck, event: str, text: str) -> str:
    """The manager's session and the fleet's Telegram chat, through the
    fleet's one alert carrier (``recording_alerts``), sent as the bot the key
    check found can reach the chat."""
    from .message_context import _transport
    from .recording_alerts import send_fleet_notification

    tiers = dict(check.route.tiers) if check.route is not None else {}
    try:
        manager = _transport(context, context.fleet.manager)
        outcome = send_fleet_notification(context, context.paths.package, manager, message=text,
                                          event=event, request_id=str(uuid4()),
                                          at=datetime.now(timezone.utc), trusted_tiers=tiers)
    except Exception as exc:  # noqa: BLE001 - a carrier failure is reported, never raised
        return f"{event}: not sent ({type(exc).__name__})"
    return f"{event}: manager {outcome.manager.status}, telegram {outcome.telegram.status}"


def _deliver(context, bot: str, text: str) -> str:
    """One bot's session, through the message transport.

    The notice is recorded before it is typed, so the receipt line it ends in
    names a message the Plane holds. One the Plane cannot record is typed
    without that line: the problem's own record is already committed, so no
    later run would tell this bot again."""
    from .message_context import _transport
    from .message_transport import send
    from .plane.emit_api import emit_batch
    from .plane.ids import mint_msg_id

    def fact(family: str, **payload) -> dict:
        return {"event_type": family, "emitter": SOURCE, "fleet": context.fleet.name,
                "payload": {"msg_id": message_id, **payload}}

    message_id, gap = mint_msg_id(), ""
    try:
        destination = _transport(context, bot)
        try:
            emit_batch(context.paths.root, [fact(
                "communication", sender=f"system:{SOURCE}", recipient=f"bot:{context.fleet.name}/{bot}",
                recipient_raw=bot, message_class="notice", body=text)], require_commit=True)
        except Exception as exc:  # noqa: BLE001 - the notice still goes, without an ID
            message_id, gap = None, f", not recorded ({type(exc).__name__})"
        outcome = send(context.paths.package, destination, message_id=message_id, body=text)
    except Exception as exc:  # noqa: BLE001 - as above
        return f"{bot}: not sent ({type(exc).__name__})"
    if message_id is not None:
        # What went on the wire, which the receiver's own record is judged against.
        proof = ({"wire_sha256": outcome.wire_sha256, "wire_bytes": outcome.wire_bytes}
                 if outcome.wire_sha256 is not None else {})
        try:
            emit_batch(context.paths.root, [fact(
                "transmission", attempt_no=1, carrier="tmux", destination=destination.session,
                state="pane_submitted" if outcome.status == "submitted" else outcome.status, **proof)])
        except Exception as exc:  # noqa: BLE001 - the message itself is recorded
            gap = f", its sending not recorded ({type(exc).__name__})"
    return f"{bot}: {outcome.status}{gap}"
