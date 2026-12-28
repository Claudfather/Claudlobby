"""What waits in the spool under one event ID. The same event again takes the place of the
entry that waits, and keeps its waiting time and its count of failed drains. An event that
says something else waits beside it, and the drain judges the two: the first is stored, the
second goes into quarantine.

Made-up teams in a made-up installation only.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading

import pytest

import claudlobby.plane.spool as spool_module
from claudlobby.plane.db import connect, db_path
from claudlobby.plane.ids import ensure_host_uid
from claudlobby.plane.spool import MAX_ATTEMPTS, quarantine_dir, spool_dir, spool_write
from tests.plane_fixtures import plane_root, ro
from tests.test_same_id_other_event import (
    AT,
    CHANGES,
    LATER,
    PAYLOADS,
    _boot,
    _compaction,
    _drain,
    _id,
    _key_notice,
    _raw,
    _reasons,
    _summary,
)

LOCKED = "database is locked"
LONG_AGO = "2026-02-01T00:00:00+00:00"
DEAD = ".inflight.999999999.deadbeef"  # what a drain that died leaves behind an entry's name


@pytest.fixture
def root(tmp_path):
    return plane_root(tmp_path, initialize=True)


def _wait(root, *events: dict):
    return spool_write(root, list(events), LOCKED)


def _waiting(root) -> dict[str, dict]:
    return {path.name: json.loads(path.read_text()) for path in sorted(spool_dir(root).glob("*.json"))}


def _change(path, **fields) -> None:
    path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))


def _tasks(root) -> list[str]:
    with ro(root) as conn:
        return [row[0] for row in conn.execute("SELECT event FROM events WHERE kind = 'task' ORDER BY ingest_seq")]


def _fails(monkeypatch, meanwhile=lambda: None) -> None:
    """Every try to store fails as a locked database does, after `meanwhile` has run."""
    def locked(*args, **kwargs):
        meanwhile()
        raise sqlite3.OperationalError(LOCKED)
    monkeypatch.setattr(spool_module, "ingest_many", locked)


# -- which entry takes another one's place --------------------------------------

@pytest.mark.parametrize("family, name, value", [change[:3] for change in CHANGES],
                         ids=[f"{change[0]}-{change[1]}-{at}" for at, change in enumerate(CHANGES)])
def test_an_event_that_says_something_else_waits_beside_the_first(tmp_path, family, name, value):
    first, second = _raw(family), _raw(family, **{name: value})
    _wait(tmp_path, first)
    _wait(tmp_path, second)
    assert sorted((entry["requests"] for entry in _waiting(tmp_path).values()), key=str) == sorted(
        ([first], [second]), key=str)


@pytest.mark.parametrize("family", PAYLOADS)
def test_the_same_event_again_takes_the_place_of_the_one_that_waits(tmp_path, family):
    first = _wait(tmp_path, _raw(family))
    again = _raw(family, occurred_at=LATER, observed_at=LATER, import_batch="second-try")
    assert _wait(tmp_path, again) == first
    assert [entry["requests"] for entry in _waiting(tmp_path).values()] == [[again]]


@pytest.mark.parametrize("tell, first, second", [
    (_boot, AT, LATER), (_summary, 3, 4), (_key_notice, "answered 401", "answered 403"), (_compaction, AT, LATER),
], ids=["the start of a computer", "a session's summary", "a key's reminder", "a compaction asked for"])
def test_one_occurrence_told_again_with_other_details_leaves_one_entry(tmp_path, tell, first, second):
    assert _wait(tmp_path, tell(first)) == _wait(tmp_path, tell(second))
    assert len(_waiting(tmp_path)) == 1


def test_a_batch_is_compared_whole(tmp_path):
    second = {"event_id": _id("ev", "b")}
    _wait(tmp_path, _raw("task"), _raw("task", **second))
    _wait(tmp_path, _raw("task"), _raw("task", **second, summary="something else"))
    _wait(tmp_path, _raw("task", occurred_at=LATER), _raw("task", **second, occurred_at=LATER))
    assert len(_waiting(tmp_path)) == 2


def test_an_entry_that_is_no_valid_event_is_kept_as_it_stands(tmp_path):
    odd = {"event_id": _id("ev", "a"), "event_type": "nothing-known", "payload": {"summary": "half of it"}}
    assert _wait(tmp_path, odd) == _wait(tmp_path, odd)
    _wait(tmp_path, {**odd, "payload": {"summary": "something else"}})
    assert len(_waiting(tmp_path)) == 2


# -- what the drain makes of the two ---------------------------------------------

@pytest.mark.parametrize("told, stored", [
    (("progress", "completed"), "progress"),
    (("completed", "progress"), "completed"),
    (("progress", "completed", "progress"), "progress"),
], ids=["one way", "the other way", "the first one again"])
def test_the_first_to_wait_is_stored_and_the_other_goes_into_quarantine(root, told, stored):
    for event in told:
        _wait(root, _raw("task", event=event))
    report = _drain(root)
    assert (report.ingested, report.duplicates, report.quarantined, report.remaining) == (1, 0, 1, 0)
    assert _tasks(root) == [stored]
    (reason,) = _reasons(root)
    assert "differs: event" in reason and "progress" not in reason and "completed" not in reason


def test_a_text_that_one_of_the_two_leaves_out_costs_an_entry_and_no_event(root):
    """Nobody can compare the two here, so both wait, and the drain finds nothing against either."""
    _wait(root, _raw("task"))
    _wait(root, _raw("task", summary=None))
    report = _drain(root)
    assert (report.ingested, report.duplicates, report.quarantined, report.remaining) == (1, 1, 0, 0)


def test_both_stay_in_quarantine_when_neither_can_be_stored(root, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("a made-up fault")
    monkeypatch.setattr(spool_module, "ingest_many", broken)
    for event in ("progress", "completed"):
        _wait(root, _raw("task", event=event))
    assert _drain(root).quarantined == 2
    kept = [json.loads(path.read_text())["requests"][0]["payload"]["event"]
            for path in quarantine_dir(root).glob("*.json")]
    assert sorted(kept) == ["completed", "progress"] and len(_reasons(root)) == 2


def test_an_entry_from_before_the_longer_name_goes_in_beside_the_new_one(root):
    new = _wait(root, _raw("task"))
    (new.parent / f"{_id('ev', 'a')}.np.json").write_text(new.read_text())
    report = _drain(root)
    assert (report.ingested, report.duplicates, report.quarantined, report.remaining) == (1, 1, 0, 0)


# -- the waiting time and the failed drains -----------------------------------------

def test_the_same_event_again_keeps_the_waiting_time_and_the_failed_drains(tmp_path):
    first = _wait(tmp_path, _raw("task"))
    history = [{"at": LONG_AGO, "error": "disk I/O error"}]
    _change(first, spooled_at=LONG_AGO, attempts=3, history=history, error="disk I/O error")
    _wait(tmp_path, _raw("task", occurred_at=LATER))
    (entry,) = _waiting(tmp_path).values()
    assert (entry["spooled_at"], entry["attempts"], entry["history"]) == (LONG_AGO, 3, history)
    assert entry["error"] == LOCKED and entry["requests"][0]["occurred_at"] == LATER


def test_an_event_that_is_sent_again_after_every_failed_drain_does_not_wait_for_ever(root, monkeypatch):
    _fails(monkeypatch)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        _wait(root, _raw("task"))
        report = _drain(root)
        assert (report.remaining, report.quarantined) == ((1, 0) if attempt < MAX_ATTEMPTS else (0, 1)), attempt
    assert _reasons(root) == [f"retries exhausted: {LOCKED}\n"]
    _wait(root, _raw("task"))                     # after that it waits anew, with a count of its own
    assert [entry["attempts"] for entry in _waiting(root).values()] == [0]


@pytest.mark.parametrize("damaged", ["{not json", "[]", "", '{"spooled_at": 7, "attempts": "many", "history": 1}'])
def test_a_damaged_entry_of_the_same_event_is_replaced_by_a_whole_one(root, damaged):
    first = _wait(root, _raw("task"))
    first.write_text(damaged)
    assert _wait(root, _raw("task")) == first
    (entry,) = _waiting(root).values()
    assert (entry["attempts"], entry["history"]) == (0, []) and isinstance(entry["spooled_at"], str)
    assert _drain(root).ingested == 1


# -- the other places that write or drop an entry by its name -------------------------

def test_an_entry_that_came_during_a_failed_drain_stays_beside_the_one_put_back(root, monkeypatch):
    _fails(monkeypatch, meanwhile=lambda: _wait(root, _raw("task", event="completed")))
    _wait(root, _raw("task"))
    assert _drain(root).remaining == 2
    assert sorted((entry["requests"][0]["payload"]["event"], entry["attempts"])
                  for entry in _waiting(root).values()) == [("completed", 0), ("progress", 1)]


def test_the_same_event_sent_during_a_failed_drain_does_not_start_the_count_again(root, monkeypatch):
    _change(_wait(root, _raw("task")), spooled_at=LONG_AGO, attempts=2)
    _fails(monkeypatch, meanwhile=lambda: _wait(root, _raw("task")))
    assert _drain(root).remaining == 1
    (entry,) = _waiting(root).values()
    assert (entry["spooled_at"], entry["attempts"]) == (LONG_AGO, 3)


def _left_by_a_dead_drain(root, **changes):
    path = _wait(root, _raw("task"))
    _change(path, **changes)
    path.rename(path.with_name(path.name + DEAD))
    return path


def test_a_dead_drain_hands_its_time_and_count_to_the_same_event_sent_since(root, monkeypatch):
    path = _left_by_a_dead_drain(root, spooled_at=LONG_AGO, attempts=3)
    assert _wait(root, _raw("task")) == path
    _fails(monkeypatch)
    assert _drain(root).remaining == 1
    (entry,) = _waiting(root).values()
    assert (entry["spooled_at"], entry["attempts"]) == (LONG_AGO, 4)
    assert not list(spool_dir(root).glob("*.inflight.*"))


@pytest.mark.parametrize("left, sent", [("{not json", None), (None, {"history": None}), (None, {"attempts": "many"})])
def test_a_damaged_entry_beside_what_a_dead_drain_held_stops_no_drain(root, left, sent):
    path = _left_by_a_dead_drain(root)
    if left:
        path.with_name(path.name + DEAD).write_text(left)
    _wait(root, _raw("task"))
    if sent:
        _change(path, **sent)
    _wait(root, _raw("task", event_id=_id("ev", "b")))
    report = _drain(root)
    assert (report.ingested, report.quarantined, report.remaining) == (2, 0, 0)
    assert not list(spool_dir(root).glob("*.inflight.*"))


def test_what_a_dead_drain_held_goes_in_before_another_event_sent_since(root):
    _left_by_a_dead_drain(root)
    _wait(root, _raw("task", event="completed"))
    report = _drain(root)
    assert (report.ingested, report.quarantined, report.remaining) == (1, 1, 0)
    assert _tasks(root) == ["progress"]


def test_a_drain_of_reviewed_entries_finds_them_as_they_were_reviewed(root):
    """It takes an entry by its name and its content, so nothing that a dead drain left changes one first."""
    path = _left_by_a_dead_drain(root, spooled_at=LONG_AGO, attempts=3)
    _wait(root, _raw("task"))
    conn = connect(db_path(root))
    try:
        report = spool_module.drain(root, conn, ensure_host_uid(root / "state"),
                                    approved={path.name: hashlib.sha256(path.read_bytes()).hexdigest()})
    finally:
        conn.close()
    assert (report.ingested, report.refused, report.remaining) == (1, (), 0)
    assert not list(spool_dir(root).glob("*.inflight.*"))


# -- several writers at once --------------------------------------------------------

def test_writers_at_the_same_moment_leave_one_whole_entry_for_each_event(tmp_path):
    start = threading.Barrier(8)
    failed = []

    def write(number: int) -> None:
        try:
            start.wait(timeout=20)
            for _ in range(5):
                _wait(tmp_path, _raw("task", event=("progress", "completed")[number % 2]))
        except Exception as exc:  # noqa: BLE001 - shown by the assertion below
            failed.append(exc)

    writers = [threading.Thread(target=write, args=(number,)) for number in range(8)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(timeout=30)
    assert not failed
    assert sorted(entry["requests"][0]["payload"]["event"] for entry in _waiting(tmp_path).values()) == [
        "completed", "progress"]
    assert not list(spool_dir(tmp_path).glob(".*.tmp"))
