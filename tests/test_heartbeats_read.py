"""What a read of the heartbeats touches, and that its answers are those of the read of everything.

`EVERY_HEARTBEAT_SQL` is the reader that looked at every heartbeat on record. It
stays here as the measure: each story below is told to it and to the readers in
use, and both must say the same.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from claudlobby import utilization
from claudlobby.plane import time as plane_time
from claudlobby.plane import utilization as plane_utilization
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.time import first_ledger_row, register_instant_key
from tests.plane_setup import initialize_plane
from tests.test_plane_registry_read import _conn, _root
from tests.test_status import mock_fleet, mock_paths  # noqa: F401  (fixtures)

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)
MINUTE, HOUR, DAY = timedelta(minutes=1), timedelta(hours=1), timedelta(days=1)

EVERY_HEARTBEAT_SQL = """
SELECT i.alias, m.occurred_at, m.value
  FROM identity_registry i CROSS JOIN metric_samples m ON m.subject_uid = i.uid AND m.metric = ?
 WHERE claudlobby_instant_key(m.occurred_at) >= claudlobby_instant_key(?) AND i.alias LIKE 'bot:' || ? || '/%'
 ORDER BY i.alias, m.ingest_seq
"""


def _every(conn, fleet, now, *, days=7, metric="bot.heartbeat"):
    """`{bot: [(instant, state), ...]}` from every sample on record."""
    register_instant_key(conn)
    out = {}
    since = (now - timedelta(days=days)).isoformat()
    for alias, at, value in conn.execute(EVERY_HEARTBEAT_SQL, (metric, since, fleet)):
        at = datetime.fromisoformat(at)
        try:
            state = json.loads(value).get("state")
        except (ValueError, AttributeError):
            state = None
        if metric == "bot.heartbeat" and (not isinstance(state, str) or at > now + MINUTE):
            continue
        out.setdefault(alias.rsplit("/", 1)[1].lower(), []).append((at, state))
    return {bot: sorted(entries, key=lambda entry: entry[0]) for bot, entries in out.items()}


def _run(state, start, end=MINUTE, every=5 * MINUTE):
    """Samples in one state from *start* ago to *end* ago."""
    return [(start - i * every, state) for i in range((start - end) // every + 1)]


def _record(root, now, stories, *, metric="bot.heartbeat"):
    """Land `{"fleet/bot": [(how long ago, state[, how long ago it was recorded]), ...]}`.

    A sample is recorded a second after it happened, unless its story says otherwise.
    """
    first = emit_batch(root, [{"event_type": "metric_sample", "emitter": "keepalive", "fleet": bot.split("/")[0],
                               "occurred_at": (now - 60 * DAY).isoformat(),
                               "payload": {"subject_kind": "bot_instance", "subject": f"bot:{bot}",
                                           "metric": metric, "value": {"state": "IDLE"}}} for bot in stories])
    assert all(one.status == "committed" for one in first), first
    rows = sorted(((now - (told[2] if len(told) > 2 else told[0] - timedelta(seconds=1)), bot, told)
                   for bot, story in stories.items() for told in story), key=lambda row: row[0])
    with _conn(root) as conn:
        long_ago = (now - 60 * DAY).isoformat()
        conn.execute("UPDATE ingest_ledger SET ingested_at = ?", (long_ago,))
        conn.execute("UPDATE metric_samples SET ingested_at = ?", (long_ago,))
        for n, (written, bot, (ago, state, *_)) in enumerate(rows):
            noted = written.isoformat()
            at = state[1] if isinstance(state, tuple) else (now - ago).isoformat()
            value = state[0] if isinstance(state, tuple) else json.dumps({"state": state})
            seq = conn.execute("INSERT INTO ingest_ledger (event_id, family, ingested_at)"
                               " VALUES (?, 'metric_sample', ?)", (f"ev-{metric}-{n}", noted)).lastrowid
            conn.execute(
                "INSERT INTO metric_samples (ingest_seq, event_id, schema_version, occurred_at, ingested_at, host_uid,"
                " fleet_uid, emitter, subject_kind, subject_uid, metric, value)"
                " SELECT ?, ?, m.schema_version, ?, ?, m.host_uid, m.fleet_uid, m.emitter, m.subject_kind,"
                " m.subject_uid, m.metric, ? FROM metric_samples m JOIN identity_registry i ON i.uid = m.subject_uid"
                " WHERE i.alias = ? AND m.metric = ? LIMIT 1",
                (seq, f"ev-{metric}-{n}", at, noted, value, f"bot:{bot}", metric))


def _at(ago, hours):
    """An instant as a clock *hours* from UTC writes it."""
    return (NOW - ago).astimezone(timezone(timedelta(hours=hours))).isoformat()


STORIES = {
    "nothing": [],
    "nothing-this-week": _run("IDLE", 9 * DAY, 8 * DAY),
    "one": [(MINUTE, "IDLE")],
    "one-yesterday": [(23 * HOUR, "BUSY")],
    "changes": _run("BUSY", 5 * HOUR, 3 * HOUR) + _run("IDLE", 2 * HOUR + 55 * MINUTE),
    "a-gap": _run("IDLE", 3 * HOUR, 2 * HOUR) + _run("IDLE", HOUR),
    "idle-seven-days": _run("IDLE", 7 * DAY),
    "idle-nine-days": _run("IDLE", 9 * DAY),
    "busy-nine-days": _run("BUSY", 9 * DAY),
    "busy-thirty-hours": _run("IDLE", 40 * HOUR, 30 * HOUR + 5 * MINUTE) + _run("BUSY", 30 * HOUR),
    "since-just-inside": _run("BUSY", 30 * HOUR, DAY) + _run("IDLE", DAY - 5 * MINUTE),
    "since-the-edge": _run("BUSY", 30 * HOUR, DAY + 5 * MINUTE) + _run("IDLE", DAY),
    "since-just-outside": _run("BUSY", 30 * HOUR, DAY + 10 * MINUTE) + _run("IDLE", DAY + 5 * MINUTE),
    "a-long-gap-over-the-edge": _run("IDLE", 3 * DAY, DAY + 5 * MINUTE) + _run("IDLE", DAY - 10 * MINUTE),
    "a-short-gap-over-the-edge": _run("IDLE", 3 * DAY, DAY + 4 * MINUTE) + _run("IDLE", DAY - 4 * MINUTE),
    "a-long-gap-before-the-edge": _run("IDLE", 3 * DAY, 26 * HOUR) + _run("IDLE", 25 * HOUR),
    "silent-for-hours": _run("IDLE", 3 * DAY, 2 * HOUR),
    "silent-since-yesterday": _run("IDLE", 3 * DAY, 25 * HOUR),
    "unreadable-now": _run("IDLE", 30 * HOUR, 6 * MINUTE) + [(MINUTE, "UNKNOWN")],
    "a-clock-ahead": _run("IDLE", 30 * HOUR) + [(-HOUR, "BUSY", timedelta(0))],
    "recorded-late-in-the-day": _run("IDLE", 30 * HOUR) + [(20 * HOUR + MINUTE, "BUSY", timedelta(0))],
    "recorded-late-before-the-day": _run("IDLE", 3 * DAY) + [(26 * HOUR + MINUTE, "BUSY", timedelta(0))],
    "recorded-late-before-the-week": _run("IDLE", 3 * DAY) + [(9 * DAY, "BUSY", timedelta(0))],
    "a-day-recorded-at-once": [(ago, state, HOUR) for ago, state in _run("BUSY", 2 * DAY, 2 * HOUR)]
                              + _run("IDLE", HOUR),
    "other-clocks": [(ago, (json.dumps({"state": "IDLE"}), _at(ago, 14 if n % 2 else -12)))
                     for n, (ago, _) in enumerate(_run("IDLE", 26 * HOUR))],
    "broken-samples": _run("IDLE", 30 * HOUR) + [
        (DAY - MINUTE, ("{", _at(DAY - MINUTE, 0))), (2 * MINUTE, ('{"state": 3}', _at(2 * MINUTE, 0)))],
    "Spelled-Twice": _run("IDLE", 3 * DAY, 25 * HOUR),
    "spelled-twice": _run("IDLE", 25 * HOUR - 5 * MINUTE),
}


@pytest.fixture(scope="module")
def told(tmp_path_factory):
    root = _root(tmp_path_factory.mktemp("told"))
    _record(root, NOW, {**{f"f/{bot}": story for bot, story in STORIES.items()},
                        "f_x/a-stranger": _run("IDLE", 2 * DAY)})
    return root


def _shown(series, now, names=STORIES):
    """What a status makes of each bot's heartbeats."""
    made = {name.lower(): utilization.compute_bot_utilization(name, series.get(name.lower(), []), now=now)
            for name in names}
    return {name: (one.state, one.busy_pct_24h, one.observed_secs_24h, one.idle_since, one.busy_age_secs, one.stall)
            for name, one in made.items()}


MOMENTS = pytest.mark.parametrize("now", [NOW, NOW - 5 * HOUR, NOW - 2 * DAY, NOW + 2 * HOUR],
                                  ids=["now", "hours-ago", "days-ago", "later"])


@MOMENTS
def test_a_week_of_heartbeats_is_the_week_that_a_read_of_everything_gives(told, now):
    with _conn(told) as conn:
        every = _every(conn, "f", now)
        assert utilization.fleet_heartbeat_series(conn, "f", now) == every
        assert len(every) > 10


@MOMENTS
def test_a_status_says_the_same_as_with_every_heartbeat(told, now):
    with _conn(told) as conn:
        expected = _shown(_every(conn, "f", now), now)
        assert _shown(utilization.present_state_series(conn, "f", now), now) == expected
        for name in STORIES:                        # and a bot alone the same as among the others
            alone = _shown(utilization.present_state_series(conn, "f", now, name), now, [name])
            assert alone == {name.lower(): expected[name.lower()]}


def test_since_when_a_bot_is_idle(told):
    """The comparison above would not see a fault that both readers share."""
    with _conn(told) as conn:
        shown = _shown(utilization.present_state_series(conn, "f", NOW), NOW)
    since = {name: NOW - one[3] for name, one in shown.items() if one[3]}
    assert since == {
        "one": MINUTE, "changes": 2 * HOUR + 55 * MINUTE, "a-gap": HOUR,
        "idle-seven-days": 7 * DAY, "idle-nine-days": 7 * DAY,
        "since-just-inside": DAY - 5 * MINUTE, "since-the-edge": DAY, "since-just-outside": DAY + 5 * MINUTE,
        "a-long-gap-over-the-edge": DAY - 10 * MINUTE, "a-short-gap-over-the-edge": 3 * DAY,
        "a-long-gap-before-the-edge": 25 * HOUR, "a-clock-ahead": 30 * HOUR,
        "recorded-late-in-the-day": 20 * HOUR, "recorded-late-before-the-day": 26 * HOUR,
        "recorded-late-before-the-week": 3 * DAY, "a-day-recorded-at-once": HOUR,
        "other-clocks": 26 * HOUR, "broken-samples": 30 * HOUR, "spelled-twice": 3 * DAY}
    assert {name: one[4] for name, one in shown.items() if one[4]} == {
        "busy-nine-days": 7 * 86400, "busy-thirty-hours": 30 * 3600}


def test_the_moments_a_session_was_down_are_those_of_a_read_of_everything(tmp_path):
    root = _root(tmp_path)
    _record(root, NOW, {"f/a": _run("x", 9 * DAY, every=HOUR), "f/b": [(6 * DAY, "x", HOUR)]}, metric="bot.session_up")
    with _conn(root) as conn:
        every = {f"bot:f/{bot}": [at for at, _ in seen]
                 for bot, seen in _every(conn, "f", NOW, metric="bot.session_up").items()}
        assert plane_utilization.down_moments(conn, now=NOW, fleet="f") == every
    assert (len(every["bot:f/a"]), len(every["bot:f/b"])) == (168, 1)


class _Asked:
    """A connection that notes each statement with its values."""

    def __init__(self, conn):
        self.conn, self.statements = conn, []

    def execute(self, sql, values=()):
        self.statements.append((sql, values))
        return self.conn.execute(sql, values)

    def __getattr__(self, name):
        return getattr(self.conn, name)


@pytest.mark.parametrize("read", [
    lambda conn: plane_utilization.heartbeat_series(conn, now=NOW, fleet="f"),
    lambda conn: plane_utilization.heartbeat_series(conn, now=NOW, fleet="f", days=1, bot="one"),
    lambda conn: plane_utilization.down_moments(conn, now=NOW, fleet="f")], ids=["week", "one-bot", "session-down"])
def test_a_bots_samples_are_read_from_a_place_in_the_record(told, read):
    """The index has no time in it: without a first place, each bot's samples are all read, the oldest too."""
    with _conn(told) as conn:
        asked = _Asked(conn)
        read(asked)
        plans = [[step[3] for step in conn.execute(f"EXPLAIN QUERY PLAN {sql}", values)]
                 for sql, values in asked.statements if "metric_samples" in sql]
    assert len(plans) == 1
    seek = "idx_samples_subject (subject_uid=? AND metric=? AND ingest_seq>?)"
    assert [step for step in plans[0] if seek in step], plans


def test_a_status_reads_a_week_only_for_a_bot_whose_state_is_older_than_a_day(
        mock_fleet, mock_paths, monkeypatch):  # noqa: F811
    from claudlobby import status

    now = datetime.now(timezone.utc)
    stories = {"test-fleet/alice": _run("BUSY", 12 * DAY, 3 * HOUR) + _run("IDLE", 2 * HOUR + 55 * MINUTE),
               "test-fleet/bob": _run("IDLE", 12 * DAY + 30 * timedelta(seconds=1))}
    (mock_paths.root / "state" / "plane").mkdir(parents=True)
    initialize_plane(mock_paths.root)
    _record(mock_paths.root, now, stories)
    looked = []

    def register(conn):
        conn.create_function("claudlobby_instant_key", 1, lambda at: looked.append(at) or plane_time.instant_key(at))

    monkeypatch.setattr(plane_utilization, "register_instant_key", register)
    monkeypatch.setattr(status, "_check_tmux_sessions", lambda *args: {"alice", "bob"})
    monkeypatch.setattr(status, "_check_systemd_service", lambda *args: (True, "exited"))
    alice, bob = status.collect_fleet_status(mock_fleet, mock_paths)

    first = {bot: max(ago for ago, _ in story if (now - ago).isoformat() in looked) for bot, story in stories.items()}
    assert first["test-fleet/alice"] <= 2 * DAY         # her day, and one to spare
    assert 7 * DAY < first["test-fleet/bob"] <= 8 * DAY  # his week, and a day to spare
    assert now - alice.idle_since == 2 * HOUR + 55 * MINUTE
    assert timedelta(0) <= 7 * DAY - (now - bob.idle_since) < 5 * MINUTE


def test_a_week_that_lacks_a_bot_leaves_it_its_day(told, monkeypatch):
    """The two places are looked for apart: after a clock ahead and one behind, the week's can come last."""
    found = plane_utilization.first_row_since
    monkeypatch.setattr(plane_utilization, "first_row_since",
                        lambda conn, since: found(conn, since) if since >= NOW - 2 * DAY else 10 ** 9)
    with _conn(told) as conn:
        day = utilization.fleet_heartbeat_series(conn, "f", NOW, "idle-nine-days", days=1)
        assert day["idle-nine-days"] and not utilization.fleet_heartbeat_series(conn, "f", NOW, "idle-nine-days")
        assert utilization.present_state_series(conn, "f", NOW, "idle-nine-days") == day


# ── a computer whose clock was wrong for a while ──────────────────────────

def _ledger(moments):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE ingest_ledger"
                 " (ingest_seq INTEGER PRIMARY KEY AUTOINCREMENT, ingested_at TEXT NOT NULL)")
    conn.executemany("INSERT INTO ingest_ledger (ingested_at) VALUES (?)", [(at.isoformat(),) for at in moments])
    return conn


#: Six days of rows, one every five minutes.
ROWS = [NOW - ago for ago, _ in _run("x", 6 * DAY)]


def _started_with_an_old_clock(at, length):
    """ROWS, and before row *at* the *length* rows of a start whose clock was more than a year behind."""
    return ROWS[:at] + [ROWS[at] - 400 * DAY + i * MINUTE for i in range(length)] + ROWS[at:]


def test_a_start_with_an_old_clock_hides_no_row_before_it():
    since, missed = NOW - DAY, 0
    first = 1 + next(n for n, at in enumerate(ROWS) if at >= since - DAY)
    for at in range(first, len(ROWS), 7):
        for length in (1, 4, 30):
            conn = _ledger(_started_with_an_old_clock(at, length))
            spare = (since - DAY).isoformat()
            missed += first_ledger_row(conn, lambda written: written >= spare) > first
            if at - first >= length:                # as many rows before it as in it, or more
                assert plane_time.first_row_since(conn, since) == first, (at, length)
    assert missed, "halving alone finds each of them: these rows prove nothing"


def test_the_first_place_when_the_clock_was_always_right():
    conn = _ledger(ROWS)
    first = 1 + next(n for n, at in enumerate(ROWS) if at >= NOW - 2 * DAY)
    assert plane_time.first_row_since(conn, NOW - DAY) == first
    assert plane_time.first_row_since(conn, NOW - 30 * DAY) == 1
    assert plane_time.first_row_since(conn, NOW + 30 * DAY) == len(ROWS) + 1
    assert plane_time.first_row_since(_ledger([]), NOW) == 1


def test_a_clock_that_ran_ahead_only_moves_the_first_place_back():
    ahead = [at + 300 * DAY if 100 <= n < 104 else at for n, at in enumerate(ROWS)]
    first = 1 + next(n for n, at in enumerate(ROWS) if at >= NOW - 2 * DAY)
    assert plane_time.first_row_since(_ledger(ahead), NOW - DAY) <= first


@pytest.mark.parametrize(("on_record", "halving_hides"), [(6 * DAY, False), (37 * HOUR + 40 * MINUTE, True)])
def test_a_status_after_a_start_with_an_old_clock(tmp_path, on_record, halving_hides):
    """The computer was off; its first samples carry a time long past, until the network set the clock.

    Halving looks first at the middle of the record: in the younger one that is inside the start 19 hours ago.
    """
    root = _root(tmp_path)
    _record(root, NOW, {"f/a": _run("IDLE", on_record),
                        "f/b": _run("IDLE", on_record, 3 * HOUR) + _run("BUSY", 175 * MINUTE)})
    old = """UPDATE {} SET {} WHERE ingest_seq IN (SELECT ingest_seq FROM metric_samples
             WHERE occurred_at >= ? AND occurred_at < ?)"""
    hidden = 0
    conn = _conn(root)
    for hours in range(4, 47, 3):
        start = NOW - hours * HOUR
        values = (start.isoformat(), (start + 20 * MINUTE).isoformat())
        back = "strftime('%Y-%m-%dT%H:%M:%S+00:00', ingested_at, '-400 days')"
        conn.execute(old.format("ingest_ledger", f"ingested_at = {back}"), values)
        conn.execute(old.format("metric_samples", f"ingested_at = {back}, occurred_at = {back}"), values)
        every = _every(conn, "f", NOW)
        assert utilization.fleet_heartbeat_series(conn, "f", NOW) == every
        assert _shown(utilization.present_state_series(conn, "f", NOW), NOW, "ab") == _shown(every, NOW, "ab")
        spare = (NOW - 2 * DAY).isoformat()
        place = first_ledger_row(conn, lambda written: written >= spare)
        hidden += conn.execute("SELECT COUNT(*) FROM metric_samples WHERE ingest_seq < ? AND occurred_at >= ?",
                               (place, (NOW - DAY).isoformat())).fetchone()[0]
        conn.rollback()
    conn.close()
    assert bool(hidden) == halving_hides, "whether halving alone hides samples of the day"
