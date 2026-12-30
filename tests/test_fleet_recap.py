"""`fleet recap`: what one team's record says ended, is blocked and is open. Made-up records only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import shlex
import sqlite3

import pytest

from claudlobby.__main__ import main
from claudlobby.finished_tasks import SUMMARY, TITLE, shortened
from claudlobby.plane.db import db_file
from claudlobby.plane.time import SINCE_FORMS
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — activation and short socket root
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_task_read_cli import _call, _report, active  # noqa: F401 — active release fixture
from tests.test_task_state import _assignment, _event, _task

PULL = "https://github.com/example/shop/pull/12"
NOW = datetime.now(timezone.utc)


def _ago(**back) -> str:
    return (NOW - timedelta(**back)).isoformat()


def _stamp(form="%m-%d %H:%M", **back) -> str:
    """A time ago as the recap writes it in UTC, the zone these cases read in."""
    return (NOW - timedelta(**back)).strftime(form)


def _day(**back) -> str:
    return _stamp("%m-%d", **back)


@pytest.fixture(autouse=True)
def utc(monkeypatch):
    monkeypatch.setattr("claudlobby.plain_words.local_zone", lambda: timezone.utc)


def _ids(root, host):
    from claudlobby.activation_identity import read_current_identity_bindings
    return read_current_identity_bindings(root, "example", package=host.package)


def _wid(name, kind="wi"):
    """A whole ID that keeps the made-up name readable to the test; a report takes no other."""
    return f"{kind}_{name.encode().hex():0>32}"


def _name(task_id):
    return bytes.fromhex(task_id.removeprefix("wi_")).lstrip(b"\0").decode()


class Record:
    """Writes tasks of one team into the plane, each with its title."""

    def __init__(self, root, host):
        self.root, bindings = root, _ids(root, host)
        self.fleet_uid, self.worker = bindings["fleet_uid"], bindings["bots"]["worker"]
        self.conn = sqlite3.connect(db_file(root))  # one for all: the shared helper counts this connection's changes

    def task(self, name, *events, holder=None, fleet_uid=None, admitted=None, **row):
        """A task with one assignment and ``events``, each (word, time, detail or None). A ``cancelled`` one names
        no assignment, as `task withdraw` records it. The record itself began ten days ago; *row* is written
        with every row, as an older producer's name."""
        fleet_uid = fleet_uid or self.fleet_uid
        tid, aid = _wid(name), _wid(name, "asg")
        with self.conn as conn:
            _task(conn, tid, fleet_uid=fleet_uid, **row)
            conn.execute("UPDATE work_items SET title=?, occurred_at=? WHERE work_item_id=?",
                         (f"Task {name}", admitted or _ago(days=5), tid))
            _assignment(conn, aid, tid, fleet_uid=fleet_uid, **row)
            conn.execute("UPDATE assignments SET assignee_uid=? WHERE work_item_id=?", (holder or self.worker, tid))
            for word, at, detail in events:
                _event(conn, tid, None if word == "cancelled" else aid, word, fleet_uid=fleet_uid,
                       actor_uid=self.worker, **row,
                       **({} if detail is None else {"detail": json.dumps(detail)}))
                conn.execute("UPDATE events SET occurred_at=? WHERE ingest_seq=(SELECT MAX(ingest_seq) FROM events)",
                             (at,))
            conn.execute("UPDATE ingest_ledger SET ingested_at=? WHERE ingested_at='t'", (_ago(days=10),))


def _recap(capsys, root, *argv):
    return _call(capsys, root, "fleet", "recap", *argv)["data"]


def _text(capsys, root, *argv):
    assert main(["--root", str(root), "fleet", "recap", *argv]) == 0
    return capsys.readouterr().out.splitlines()


def _named(rows):
    return [_name(row["task_id"]) for row in rows]


def test_recap_has_each_section_and_only_what_ended_in_the_window(active, capsys):
    root, host = active
    record = Record(root, host)
    record.task("done", ("progress", _ago(days=3), None), ("completed", _ago(days=2), {"summary": "Shipped."}))
    record.task("old", ("completed", _ago(days=30), {"summary": "Long ago."}))
    record.task("lost", ("failed", _ago(days=1), {"reason": "The new host\nhas no key"}))
    record.task("dropped", ("cancelled", _ago(days=4), {"reason": "replaced"}))
    record.task("stuck", ("blocked_waiting", _ago(days=2), {"reason": "waits for a test account"}))
    record.task("going", ("progress", _ago(hours=1), None))
    data = _recap(capsys, root)
    assert [_named(data[key]) for key in ("finished", "blocked", "failed", "withdrawn", "open")] == [
        ["done"], ["stuck"], ["lost"], ["dropped"], ["going"]]
    assert data["totals"] == {"finished": 1, "blocked": 1, "failed": 1, "withdrawn": 1, "open": 1}
    assert data["finished"][0]["pr_urls"] == [] and data["blocked"][0]["blocked_reason"] == "waits for a test account"
    since, until = (datetime.fromisoformat(data[key].replace("Z", "+00:00")) for key in ("since", "until"))
    assert timedelta(days=7) <= until - since < timedelta(days=7, minutes=5) and data["record_starts"]
    # A fixed moment: the default is counted from when the command starts, which may be a minute after NOW.
    assert _text(capsys, root, "--since", _ago(days=7)) == [
        f"recap of example since {_stamp(days=7)}",
        "finished (1)",
        f"  {_stamp(days=2)}  Task done  no pull request on record",
        "blocked, failed or withdrawn (3)",
        f"  blocked since {_day(days=2)}  Task stuck    worker: waits for a test account",
        f"  failed {_day(days=1)}         Task lost     The new host has no key",
        f"  withdrawn {_day(days=4)}      Task dropped  replaced",
        "open (1)",
        f"  since {_day(days=5)}  Task going  worker",
    ]


def test_recap_lists_open_tasks_by_the_time_each_was_admitted(active, capsys):
    root, host = active
    record = Record(root, host)
    record.task("newer", admitted=_ago(days=2))
    record.task("older", ("progress", _ago(hours=1), None), admitted=_ago(days=9))
    rows = _recap(capsys, root)["open"]
    assert _named(rows) == ["older", "newer"]
    assert [datetime.fromisoformat(row["admitted_at"].replace("Z", "+00:00")) for row in rows] == [
        NOW - timedelta(days=9), NOW - timedelta(days=2)]
    assert _text(capsys, root)[1:] == [
        "finished (0)", "blocked, failed or withdrawn (0)", "open (2)",
        f"  since {_day(days=9)}  Task older  worker",
        f"  since {_day(days=2)}  Task newer  worker",
    ]


def test_recap_names_the_pull_request_a_report_named(active, capsys):
    root, host = active
    record = Record(root, host)
    record.task("done")
    _report(root, 1, _wid("done"), _wid("done", "asg"), "completed", "Shipped.", at=_ago(days=1), pr_url=PULL, pr_role="authored")
    assert _recap(capsys, root)["finished"][0]["pr_urls"] == [PULL]
    assert any("Task done" in line and line.endswith(PULL) for line in _text(capsys, root))


def test_recap_of_an_empty_window_and_of_nothing_at_all(active, capsys):
    root, host = active
    nothing = _text(capsys, root)
    assert len([line for line in nothing if "nothing finished, failed or withdrawn, and nothing open." in line]) == 1
    record = Record(root, host)
    record.task("old", ("completed", _ago(days=30), {"summary": "Long ago."}))
    data = _recap(capsys, root)
    assert data["totals"]["finished"] == 0
    record.task("going")
    assert "finished (0)" in _text(capsys, root)
    # A window that begins after the record did has no line about where the record begins.
    later = datetime.now(timezone.utc).isoformat()
    assert not any(line.startswith("the record begins") for line in _text(capsys, root, "--since", later))
    assert any(line.startswith("the record begins") for line in _text(capsys, root, "--since", "30d"))


def test_recap_shows_twenty_a_section_and_says_how_many_there_are(active, capsys):
    root, host = active
    record = Record(root, host)
    for n in range(23):
        record.task(f"e{n:02}", ("completed", _ago(minutes=100 - n), {"summary": "Done."}))
    for n in range(21):  # a section shows 20, so one of this heading's three must have more
        record.task(f"f{n:02}", ("failed", _ago(days=1), {"reason": "No."}))
    for n in range(2):
        record.task(f"b{n:02}", ("blocked_waiting", _ago(days=1), {"reason": "Waits."}))
    for n in range(21):
        record.task(f"o{n:02}")
    data = _recap(capsys, root)
    assert data["totals"]["finished"] == 23 and len(data["finished"]) == 20
    assert _named(data["finished"])[:2] == ["e22", "e21"]  # the newest ends first
    said = _text(capsys, root)
    # Each heading names a whole command, and what it says of the command is true: run each as it is printed.
    for start, words, listed in (
            ("finished (23, newest 20; all: ", ["--state", "completed", "--since"], 23),
            ("blocked, failed or withdrawn (23, showing 22; every task: ", ["--state", "all"], 67),
            ("open (21, oldest 20; with the blocked ones: ", [], 23)):
        command = shlex.split(next(line for line in said if line.startswith(start))[len(start):-1])
        assert command[:7] == ["claudlobby", "--root", str(root), "--fleet", "example", "task", "list"]
        assert command[7:7 + len(words)] == words
        assert main(command[1:]) == 0
        assert capsys.readouterr().out.count("Task ") == listed, start


def test_recap_says_blocked_since_the_first_block_after_the_task_last_went_on(active, capsys):
    root, host = active
    record = Record(root, host)
    record.task("stuck", ("blocked_waiting", _ago(days=3), {"reason": "waits for a test account"}),
                ("blocked_waiting", _ago(days=1), {"reason": "waits for a new key"}))
    row = _recap(capsys, root)["blocked"][0]
    assert (datetime.fromisoformat(row["blocked_since"].replace("Z", "+00:00")), row["blocked_reason"]) == (
        NOW - timedelta(days=3), "waits for a new key")
    assert f"  blocked since {_day(days=3)}  Task stuck  worker: waits for a new key" in _text(capsys, root)
    with record.conn as conn:
        for word, hours, reason in (("progress", 5, None), ("blocked_waiting", 2, "waits for a review")):
            _event(conn, _wid("stuck"), _wid("stuck", "asg"), word, fleet_uid=record.fleet_uid,
                   actor_uid=record.worker, **({} if reason is None else {"detail": json.dumps({"reason": reason})}))
            conn.execute("UPDATE events SET occurred_at=? WHERE ingest_seq=(SELECT MAX(ingest_seq) FROM events)",
                         (_ago(hours=hours),))
    row = _recap(capsys, root)["blocked"][0]
    assert (datetime.fromisoformat(row["blocked_since"].replace("Z", "+00:00")), row["blocked_reason"]) == (
        NOW - timedelta(hours=2), "waits for a review")


def test_recap_of_a_task_handed_on_and_of_an_expired_assignment(active, capsys):
    root, host = active
    record = Record(root, host)
    record.task("passed", ("reassigned", _ago(days=2), None))
    with record.conn as conn:
        _assignment(conn, _wid("next", "asg"), _wid("passed"), fleet_uid=record.fleet_uid)
        conn.execute("UPDATE assignments SET assignee_uid=? WHERE assignment_id=?", (record.worker, _wid("next", "asg")))
    record.task("lapsed", ("expired", _ago(days=1), None))
    rows = {_name(row["task_id"]): row for row in _recap(capsys, root)["open"]}
    assert rows["passed"]["holder"] == "worker" and rows["lapsed"]["holder"] is None
    assert rows["lapsed"]["expired_at"] and rows["passed"]["expired_at"] is None
    lines = _text(capsys, root)
    assert any("Task passed" in line and "worker (handed on " in line for line in lines)
    assert any("Task lapsed" in line and "nobody (its assignment expired " in line for line in lines)


def test_recap_is_of_one_team(active, capsys):
    root, host = active
    record = Record(root, host)
    record.task("ours", ("completed", _ago(days=1), {"summary": "Done."}))
    record.task("theirs", ("completed", _ago(days=1), {"summary": "Done."}), fleet_uid="fleet_" + "0" * 32)
    record.task("their_open", fleet_uid="fleet_" + "0" * 32)
    data = _recap(capsys, root)
    assert (_named(data["finished"]), data["open"]) == (["ours"], [])


def test_recap_says_that_the_record_has_issues_where_a_task_cannot_be_resolved(active, capsys):
    root, host = active
    record = Record(root, host)
    record.task("two")
    assert _recap(capsys, root)["issues"] == []
    with record.conn as conn:  # a second current assignment: nothing says which one holds it
        _assignment(conn, _wid("other", "asg"), _wid("two"), fleet_uid=record.fleet_uid)
    data = _recap(capsys, root)
    assert data["open"] == [] and "multiple_current_assignments" in [issue["code"] for issue in data["issues"]]
    said, inspect = _text(capsys, root)[-2:]  # as `task list` says it: the task is in no section
    assert said.startswith("The whole team's record") and inspect.startswith("inspect claudlobby ")


def test_recap_files_an_ending_by_the_state_it_left_the_task_in(active, capsys):
    root, host = active
    Record(root, host).task("carried", ("superseded", _ago(days=1), None), emitter="dispatch-task")
    data = _recap(capsys, root)
    assert _named(data["withdrawn"]) == ["carried"] and data["withdrawn"][0]["state"] == "cancelled"
    assert data["totals"]["open"] == 0


def test_recap_refuses_a_since_that_names_no_time(active, capsys):
    root, _ = active
    for typed in (["--since", "1w"], ["--since", "0d"], ["--since", "-1d"]):
        error = _call(capsys, root, "fleet", "recap", *typed, expected=2)["error"]
        assert (error["code"], error["message"]) == ("invalid_argument", SINCE_FORMS), typed


def test_recap_cuts_a_long_title_and_long_words_as_the_finished_list_does(active, capsys):
    root, host = active
    record = Record(root, host)
    record.task("done", ("completed", _ago(days=1), {"summary": "word " * 400}))
    record.task("stuck", ("blocked_waiting", _ago(days=2), {"reason": "word " * 400}))
    with record.conn as conn:
        conn.execute("UPDATE work_items SET title=?", ("title " * 400,))
    data = _recap(capsys, root)
    done, stuck = data["finished"][0], data["blocked"][0]
    assert (done["summary"], done["title"]) == (shortened("word " * 400, SUMMARY), shortened("title " * 400, TITLE))
    assert stuck["blocked_reason"] == shortened("word " * 400, SUMMARY)
    assert max(map(len, _text(capsys, root))) < TITLE + SUMMARY + 100
