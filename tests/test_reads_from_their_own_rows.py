"""Four reads that start at their own rows, however long the record is.

SQLite picks an index by what it knows of the record's size. That can be
missing, or be the size of the record's first few rows: a newer SQLite gathers
its figures once, in the daemon's own step, and keeps them while the record
grows. Each of these reads has an index that leads to its own rows, and was
given one that leads through far more. Each case reads a short and a long
record, without figures and with those of the first rows: the same answer, and
the added rows cost no steps of their own.

How a question ended has no such index. That read starts at those who can end one.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import brief, task_questions, task_recheck
from claudlobby.plane.daemon import PlaneDaemon
from claudlobby.plane.db import connect, db_file
from claudlobby.plane.emit_api import emit_batch
from tests.plane_fixtures import F, _stdlib_readers, plane_root, ro
from tests.test_sample_gaps import ANN, BEN, Team, at
from tests.test_task_operations import estate  # noqa: F401
from tests.test_task_questions import asked  # noqa: F401

PR = _stdlib_readers()
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
FIGURES = pytest.mark.parametrize("figures", [False, True], ids=["no-figures", "figures-of-the-first-rows"])
# The two statements behind `fleet uptime` that went through every sample and every system event.
EVERY_SAMPLE = (
    "SELECT m.occurred_at, m.metric, m.value FROM metric_samples m"
    " JOIN identity_registry i ON i.uid = m.subject_uid"
    " WHERE lower(i.alias) = lower(?) AND m.metric IN ('bot.heartbeat', 'bot.session_up')"
    " AND m.occurred_at >= ? ORDER BY m.occurred_at, m.ingest_seq")
EVERY_RESTART = (
    "SELECT e.occurred_at FROM events e WHERE e.kind = 'system' AND e.event = 'keepalive_restart'"
    " AND e.source_ref LIKE 'fleet-events:%' AND lower(e.subject_alias) = lower(?) AND e.occurred_at >= ?")


def _ago(minutes: float) -> str:
    return (NOW - timedelta(minutes=minutes)).isoformat()


def _record(root, raws) -> None:
    assert {r.status for r in emit_batch(root, list(raws), require_commit=True)} == {"committed"}


def _gather_figures(root, one_row=False) -> None:
    """The daemon's own step, on the record as it stands. An older SQLite gathers nothing there, so ANALYZE does.
    With *one_row*, the figures become those of tables with a single row, as at the first start of a daemon."""
    PlaneDaemon(root)._optimize()
    with closing(connect(db_file(root))) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone():
            conn.execute("ANALYZE")
        for index, figures in conn.execute("SELECT idx, stat FROM sqlite_stat1").fetchall() if one_row else ():
            conn.execute("UPDATE sqlite_stat1 SET stat = ? WHERE idx = ?", (re.sub(r"\d+", "1", figures), index))


def _counted(conn, read):
    """What *read* gives, and how many steps SQLite took for it. The first, uncounted read prepares the statements:
    newer versions of SQLite count that as well, and Python keeps them prepared for the next read."""
    read()
    steps: list[None] = []
    conn.set_progress_handler(lambda: steps.append(None), 1)
    try:
        return read(), len(steps)
    finally:
        conn.set_progress_handler(None, 0)


def _sample(fleet, bot, minutes, metric="bot.heartbeat", value=None):
    return {"event_type": "metric_sample", "emitter": "keepalive", "fleet": fleet, "occurred_at": _ago(minutes),
            "payload": {"subject_kind": "bot_instance", "subject": f"bot:{fleet}/{bot}", "metric": metric,
                        "value": {"state": "IDLE"} if value is None else value}}


def _event(name, fleet, bot, minutes):
    return {"event_type": "system", "emitter": "keepalive", "fleet": fleet, "occurred_at": _ago(minutes),
            "source_ref": f"fleet-events:sha:{uuid4().hex}",
            "payload": {"event": name, "subject_kind": "actor", "subject": f"bot:{fleet}/{bot}",
                        "data": {"source": "keepalive", "legacy_ts": _ago(minutes), "data": {}}}}


def _message(minutes, source_ref, **payload):
    return {"event_type": "communication", "emitter": "claudlobby.tasks.v1", "fleet": F, "occurred_at": _ago(minutes),
            "source_ref": source_ref,
            "payload": {"msg_id": f"msg_{uuid4().hex}", "sender": f"bot:{F}/mgr", "recipient": f"bot:{F}/w1",
                        "body": "t", **payload}}


def _uptime_scene(tmp_path, figures=False):
    """Two bots of fleet f and one of fleet g, with samples and restarts in the last hour and from two days before."""
    root = plane_root(tmp_path, initialize=True)
    if figures:
        _record(root, [_sample(F, "w2", 3001), _event("tool_call", F, "w2", 3001)])
        _gather_figures(root)
    _record(root, [
        _sample(F, "w1", 50), _sample(F, "w1", 40, "bot.session_up", False), _sample(F, "w1", 3000),
        _sample(F, "w2", 45), _sample("g", "w1", 44),
        _event("keepalive_restart", F, "w1", 39), _event("keepalive_restart", F, "w1", 3000),
        _event("keepalive_restart", F, "w2", 38), _event("keepalive_restart", "g", "w1", 37)])
    return root


@pytest.mark.parametrize("since", ["window", "all"])
def test_a_bots_uptime_has_the_rows_of_the_reads_of_everything(tmp_path, since):
    since = _ago(60) if since == "window" else ""
    with ro(_uptime_scene(tmp_path)) as conn:
        restarts = PR.keepalive_restarts(conn, F.upper(), since)  # names in another case, as the readers take them
        assert set(restarts) == {f"bot:{F}/w1", f"bot:{F}/w2"}
        for bot in ("W1", "W2"):
            args = (f"bot:{F}/{bot}", since)
            rows = sorted(tuple(row) for row in conn.execute(PR.HEARTBEAT_ENTRIES_SQL, args))
            assert rows and rows == sorted(tuple(row) for row in conn.execute(EVERY_SAMPLE, args))
            assert sorted(restarts[args[0].lower()]) == sorted(when for (when,) in conn.execute(EVERY_RESTART, args))
            entries = PR.keepalive_entries(conn, F, bot, since)
            assert PR.keepalive_entries(conn, F, bot, since, restarts) == entries and (restarts[args[0].lower()][0], "RESTART") in entries


@FIGURES
def test_a_bots_uptime_is_read_from_its_own_samples_and_its_fleets_window(tmp_path, figures):
    root = _uptime_scene(tmp_path, figures)

    def read():
        with ro(root) as conn:
            return _counted(conn, lambda: PR.keepalive_entries(conn, F, "W1", _ago(60)))

    found, short = read()
    assert found == [(_ago(50), "IDLE"), (_ago(40), "DOWN"), (_ago(39), "RESTART")]
    # Other bots' samples, another fleet's events in the window, and this fleet's from before it.
    _record(root, [raw for n in range(100) for raw in (
        _sample(F, "w2", n), _sample("g", "w1", n), _event("tool_call", "g", "w1", n / 2),
        _event("tool_call", F, "w2", 3000 + n))])
    assert read() == (found, short)


def test_fleet_uptime_reads_the_restarts_once_for_all_bots_of_the_team(tmp_path, monkeypatch, capsys):
    team = Team(tmp_path, monkeypatch, capsys)
    team.serve(ann=ANN, ben=BEN)
    _record(team.data, [{**_event("keepalive_restart", F, bot, 0), "occurred_at": at(clock).isoformat()}
                        for bot, clock in (("ann", "05:00:00"), ("ann", "08:00:00"), ("ben", "06:00:00"))])
    sent: list[str] = []
    opened = brief.plane_session

    def traced(*args):
        plane, note = opened(*args)
        plane.conn.set_trace_callback(sent.append)
        return plane, note

    monkeypatch.setattr(brief, "plane_session", traced)
    data, _text = team.run("uptime", "--window", "24h")
    assert {bot: found["24h"]["restart_events"] for bot, found in data["bots"].items()} == {"ann": 2, "ben": 1}
    assert len([sql for sql in sent if "keepalive_restart" in sql]) == 2, "once for --json and once for the text"


@FIGURES
def test_the_newest_recheck_of_a_task_is_read_from_the_tasks_own_messages(tmp_path, figures):
    root = plane_root(tmp_path, initialize=True)
    if figures:
        _record(root, [_message(60, "test:0", message_class="chat")])
        _gather_figures(root)
    first, second, other = ("wi_" + digit * 32 for digit in "123")

    def recheck(task, minutes):
        return _message(minutes, f"task-recheck:{task}:-:{uuid4()}", message_class="task_request",
                        command_type="query", work_item_id=task)

    _record(root, [recheck(first, 50), recheck(first, 40), recheck(second, 45), recheck(other, 30),
                   _message(20, "test:1", message_class="chat")])

    def read():
        with ro(root) as conn:
            fleet_uid = PR.fleet_uid(conn, F)
            tasks = [SimpleNamespace(task_id=task) for task in (first, second)]
            return _counted(conn, lambda: task_recheck._latest_asks(conn, fleet_uid, tasks))

    found, short = read()
    assert {key: at for key, (_ref, at) in found.items()} == {(first, None): _ago(40), (second, None): _ago(45)}
    _record(root, [_message(n, f"test:{n + 2}", message_class="chat") for n in range(200)])
    assert read() == (found, short)


@pytest.mark.parametrize("figures", ["none", "of-the-first-rows", "of-one-row"])
def test_a_question_is_read_by_its_own_id(asked, figures):  # noqa: F811
    if figures != "none":
        _gather_figures(asked.lead.root, one_row=figures == "of-one-row")
    found, short = _counted(asked.conn, asked.read)
    assert found.question == "Open on Sundays?"
    _record(asked.lead.root, [
        {"event_type": "task", "emitter": "report-back", "fleet": "example", "occurred_at": _ago(n),
         "source_ref": f"report-back:msg_{uuid4().hex}",
         "payload": {"work_item_id": "wi_" + "9" * 32, "assignment_id": "asg_" + "9" * 32, "event": "progress",
                     "actor": "bot:example/other"}}
        for n in range(200)])
    again, long = _counted(asked.conn, asked.read)
    # The question's IDs are random. Where another row comes to stand behind its own in an index, SQLite takes a
    # step more to see where they end, once, however many rows follow.
    assert again == found and long - short < 200, "less than one step for each event more"


@pytest.mark.parametrize("figures", ["none", "of-the-first-rows", "of-one-row"])
@pytest.mark.parametrize("end", ["waits", "answered", "withdrawn"])
def test_how_a_question_ended_is_read_from_those_who_can_end_it(asked, end, figures):  # noqa: F811
    root, team = asked.lead.root, "example"
    if figures != "none":
        _gather_figures(root, one_row=figures == "of-one-row")
    if end == "answered":
        asked.answer()
    elif end == "withdrawn":
        asked.withdraw(asked.lead)

    def read():
        ends, unread = task_questions.question_ends(asked.conn, [asked.id], root=root, fleet_uid=asked.lead.fleet_uid)
        return {key: (item.state, item.by) for key, item in ends.items()}, unread

    found, short = _counted(asked.conn, read)
    by = {"waits": None, "answered": asked.human.caller, "withdrawn": asked.lead.caller}[end]
    assert found == ({asked.id: (end, by)} if by else {}, set())
    # What another team's bot did, and what was recorded about this team itself.
    of_the_team = {"event": "tool_call", "subject_kind": "fleet", "subject": team, "data": {}}
    _record(root, [raw for n in range(100) for raw in (
        _event("tool_call", "g", "w1", n), {**_event("tool_call", team, "w1", n), "payload": of_the_team})])
    again, long = _counted(asked.conn, read)
    assert again == found and long - short < 200, "less than one step for each event more"
