"""The compaction guard's read of the deliveries since a request (#1053).

It runs once a minute while a request waits, so what is on record from before
may not make it longer. It reads the messages to the bot's fleet that landed
since a day before the request, and finds what the read of every message found.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from claudlobby.plane.db import db_file
from claudlobby.plane.emit_api import emit_batch
from tests.conftest import load_lib_module
from tests.plane_fixtures import plane_root, ro

ASKED = int(datetime.now(timezone.utc).timestamp()) - 3600
OLD = 3 * 24 * 60  # minutes: a message from three days before the request
# The statement that went through every message on record.
EVERY_MESSAGE = (
    "SELECT msg_id, occurred_at FROM communications"
    " WHERE assignment_id IS NOT NULL AND command_type = 'task' AND occurred_at > ?"
    " AND recipient_uid IN (SELECT uid FROM identity_registry WHERE lower(alias) = 'bot:f/w1')"
    " ORDER BY occurred_at LIMIT 5")


def _at(minutes: float) -> str:
    """The instant *minutes* after the request (before it, when negative)."""
    return (datetime.fromtimestamp(ASKED, timezone.utc) + timedelta(minutes=minutes)).isoformat()


def _message(n: int, minutes: float, *, to="bot:f/w1", fleet="f", kind="task", message_class="task_request") -> dict:
    """Message *n*, which names an assignment. As a ``task`` it is that assignment's delivery."""
    return {"event_type": "communication", "emitter": "test", "fleet": fleet, "source_ref": f"test:{n}",
            "occurred_at": _at(minutes),
            "payload": {"msg_id": f"msg_{n:032x}", "sender": f"bot:{fleet}/mgr", "recipient": to,
                        "message_class": message_class, "work_item_id": f"wi_{n:032x}",
                        "assignment_id": f"asg_{n:032x}", "body": "t", **({"command_type": kind} if kind else {})}}


def _scene(tmp_path, old: int):
    """A plane with *old* deliveries from three days before the request, which landed then, and what came since."""
    root = plane_root(tmp_path, initialize=True)
    before = [_message(1000 + n, -OLD - n) for n in range(old)]
    since = [_message(1, -10),                                              # before the request
             _message(2, 5),                                                # a delivery
             _message(3, 6, to="bot:f/w2"),                                 # to another bot
             _message(4, 7, kind=None, message_class="report"),
             _message(5, 8, kind="query"),                                  # a nudge, the overdue digest
             _message(6, 9, kind=None, message_class="chat"),
             _message(7, 2, fleet="g"),                                     # from another fleet's manager, recorded late
             *(_message(10 + n, 10 + n) for n in range(4))]
    for batch in filter(None, (before, since)):
        assert {r.status for r in emit_batch(root, batch, require_commit=True)} == {"committed"}
        if batch is before:
            with closing(sqlite3.connect(db_file(root))) as conn, conn:
                conn.execute("UPDATE communications SET ingested_at = occurred_at")
    return root


def _read(root, monkeypatch):
    """What the guard finds, and how many steps SQLite took for it."""
    guard, steps = load_lib_module("compact-guard"), []
    readers = guard._plane_readers()
    connect = readers.connect

    def counting(path):
        conn = connect(path)
        conn.set_progress_handler(lambda: steps.append(None), 1)
        return conn

    monkeypatch.delenv("COMPACT_GUARD_DELIVERIES", raising=False)
    monkeypatch.setattr(readers, "connect", counting)
    monkeypatch.setattr(guard, "_plane_readers", lambda: readers)
    return guard.deliveries_since(str(root), "f", "w1", ASKED), len(steps)


@pytest.mark.parametrize("old", [0, 3])
def test_it_finds_what_the_read_of_every_message_found(tmp_path, monkeypatch, old):
    root = _scene(tmp_path, old)
    found, _steps = _read(root, monkeypatch)
    assert [int(row["msg_id"][4:], 16) for row in found] == [7, 2, 10, 11, 12]  # oldest first, at most 5
    with ro(root) as conn:
        assert found == [dict(row) for row in conn.execute(EVERY_MESSAGE, (_at(0),))]


def test_instructions_that_still_wait_are_no_delivery_and_take_nobodys_place(tmp_path, monkeypatch):
    """They are on record from the hand-over on, and nothing was typed yet (#3578): the compaction goes first."""
    root = _scene(tmp_path, 0)
    lane = root / "state/waiting-messages/f/w1"
    lane.mkdir(parents=True)
    for n in (7, 2, 10, 11):
        (lane / f"0-msg_{n:032x}.json").write_text("{}")
    found, _steps = _read(root, monkeypatch)
    assert [int(row["msg_id"][4:], 16) for row in found] == [12, 13]


def test_it_costs_the_same_however_many_messages_are_on_record(tmp_path, monkeypatch):
    short, long = (_read(_scene(tmp_path / str(old), old), monkeypatch) for old in (1, 200))
    assert short == long
