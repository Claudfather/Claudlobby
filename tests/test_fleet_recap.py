"""`fleet recap`: what one team's record says ended, is blocked and is open. Made-up records only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3

from claudlobby.__main__ import main
from claudlobby.plane.db import db_file
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — activation and short socket root
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_task_read_cli import _call, _report, active  # noqa: F401 — active release fixture
from tests.test_task_state import _assignment, _event, _task

PULL = "https://github.com/example/shop/pull/12"
NOW = datetime.now(timezone.utc)


def _ago(**back) -> str:
    return (NOW - timedelta(**back)).isoformat()


def _ids(root, host):
    from claudlobby.activation_identity import read_current_identity_bindings
    return read_current_identity_bindings(root, "example", package=host.package)


class Record:
    """Writes tasks of one team into the plane, each with its title."""

    def __init__(self, root, host):
        self.root, bindings = root, _ids(root, host)
        self.fleet_uid, self.worker = bindings["fleet_uid"], bindings["bots"]["worker"]

    def task(self, name, *events, holder=None, fleet_uid=None):
        """A task with one assignment and ``events``, each (word, time, detail or None)."""
        fleet_uid = fleet_uid or self.fleet_uid
        with sqlite3.connect(db_file(self.root)) as conn:
            _task(conn, f"wi_{name}", fleet_uid=fleet_uid)
            conn.execute("UPDATE work_items SET title=? WHERE work_item_id=?", (f"Task {name}", f"wi_{name}"))
            _assignment(conn, f"asg_{name}", f"wi_{name}", fleet_uid=fleet_uid)
            conn.execute("UPDATE assignments SET assignee_uid=? WHERE work_item_id=?",
                         (holder or self.worker, f"wi_{name}"))
            for word, at, detail in events:
                _event(conn, f"wi_{name}", f"asg_{name}", word, fleet_uid=fleet_uid, actor_uid=self.worker,
                       **({} if detail is None else {"detail": json.dumps(detail)}))
                conn.execute("UPDATE events SET occurred_at=? WHERE work_item_id=? AND event=?",
                             (at, f"wi_{name}", word))


def _recap(capsys, root, *argv):
    return _call(capsys, root, "fleet", "recap", *argv)["data"]


def _text(capsys, root, *argv):
    assert main(["--root", str(root), "fleet", "recap", *argv]) == 0
    return capsys.readouterr().out.splitlines()


def _named(rows):
    return [row["task_id"].removeprefix("wi_") for row in rows]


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
    lines = _text(capsys, root)
    assert lines[0].startswith("recap of example since ")
    assert [line for line in lines if not line.startswith((" ", "recap", "the record"))] == [
        "finished (1)", "blocked, failed or withdrawn (3)", "open (1)"]
    assert any("Task done" in line and "no pull request on record" in line for line in lines)
    assert any("Task lost" in line and "The new host has no key" in line for line in lines)


def test_recap_names_the_pull_request_a_report_named(active, capsys):
    root, host = active
    record = Record(root, host)
    record.task("done")
    _report(root, 1, "wi_done", "asg_done", "completed", "Shipped.", at=_ago(days=1), pr_url=PULL, pr_role="authored")
    assert _recap(capsys, root)["finished"][0]["pr_urls"] == [PULL]
    assert any("Task done" in line and line.endswith(PULL) for line in _text(capsys, root))


def test_recap_of_an_empty_window_and_of_nothing_at_all(active, capsys):
    root, host = active
    nothing = _text(capsys, root)
    assert len([line for line in nothing if "nothing finished, failed or withdrawn, and nothing open." in line]) == 1
    Record(root, host).task("old", ("completed", _ago(days=30), {"summary": "Long ago."}))
    data = _recap(capsys, root)
    assert data["totals"]["finished"] == 0
    Record(root, host).task("going")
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
    data = _recap(capsys, root)
    assert data["totals"]["finished"] == 23 and len(data["finished"]) == 20
    assert _named(data["finished"])[:2] == ["e22", "e21"]  # the newest ends first
    assert any(line.startswith("finished (23, newest 20; all: task list --state completed --since ")
               for line in _text(capsys, root))


def test_recap_of_a_task_handed_on_and_of_an_expired_assignment(active, capsys):
    root, host = active
    record = Record(root, host)
    record.task("passed", ("reassigned", _ago(days=2), None))
    with sqlite3.connect(db_file(root)) as conn:
        _assignment(conn, "asg_next", "wi_passed", fleet_uid=record.fleet_uid)
        conn.execute("UPDATE assignments SET assignee_uid=? WHERE assignment_id='asg_next'", (record.worker,))
    record.task("lapsed", ("expired", _ago(days=1), None))
    rows = {row["task_id"]: row for row in _recap(capsys, root)["open"]}
    assert rows["wi_passed"]["holder"] == "worker" and rows["wi_lapsed"]["holder"] is None
    assert rows["wi_lapsed"]["expired_at"] and rows["wi_passed"]["expired_at"] is None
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
