"""Read-only message proof against actual SQL, with no transports or emitters."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import runpy
import shutil
from types import SimpleNamespace
import sqlite3
import subprocess
import sys
import time

import pytest

from claudlobby import message_queries as q
from claudlobby.plane import queries as plane_queries
from claudlobby.plane.db import db_file
from claudlobby.plane.migrations import SCHEMA_USER_VERSION, _migration_files, migrate
from claudlobby.task_operations import TaskActor, TaskOperationContext
from tests.ingest_listener import DAEMON_ANSWER, listening_socket, short_socket_dir


HOST = "host_" + "0" * 32
FLEETS = {name: "fleet_" + char * 32 for name, char in (("a", "a"), ("b", "b"), ("c", "c"))}
ACTORS = {alias: TaskActor("actor_" + char * 32, alias) for alias, char in (
    ("bot:a/manager", "1"), ("bot:a/worker", "2"), ("bot:b/worker", "3"),
    ("bot:c/worker", "4"), ("human:operator", "5"), ("system:task-recheck", "6"))}


def mid(number):
    return f"msg_{number:032x}"


@pytest.fixture
def estate(tmp_path):
    path = db_file(tmp_path)
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    migrate(conn)
    conn.execute("PRAGMA journal_mode=WAL")
    for alias, uid in FLEETS.items():
        conn.execute("INSERT INTO identity_registry VALUES (?, 'fleet', ?, NULL, 0, 't', 't')", (uid, alias))
    for actor in ACTORS.values():
        conn.execute("INSERT INTO identity_registry VALUES (?, 'actor', ?, NULL, 0, 't', 't')", (actor.uid, actor.alias))
    context = SimpleNamespace(paths=SimpleNamespace(root=tmp_path))
    ctx = TaskOperationContext(context, HOST, FLEETS["a"], ACTORS["bot:a/manager"], {})
    yield ctx, conn
    conn.close()


def insert(conn, table, **fields):
    event_id = f"ev_{conn.total_changes:032x}"
    seq = conn.execute("INSERT INTO ingest_ledger(event_id, family, ingested_at) VALUES (?, ?, 't')",
                       (event_id, table)).lastrowid
    row = dict(ingest_seq=seq, event_id=event_id, schema_version="1.0.0", host_uid=HOST,
               fleet_uid=FLEETS["a"], occurred_at="2026-09-28T00:00:00Z", ingested_at="t",
               emitter="test", origin="live")
    row.update(fields)
    conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))


def communication(conn, number=1, *, sender="bot:a/manager", recipient="bot:b/worker", **fields):
    row = dict(msg_id=mid(number), sender_uid=ACTORS[sender].uid, sender_alias=sender,
               recipient_uid=ACTORS[recipient].uid, recipient_alias=recipient,
               recipient_raw=recipient, message_class="chat", body="private body",
               body_bytes=12, privacy="full")
    row.update(fields)
    insert(conn, "communications", **row)
    return mid(number)


def transmission(conn, event, *, number=1, fleet="b", destination="bot:b/worker", proof="abc", size=12):
    prefix = "received" if event == "received" else "wire"
    insert(conn, "events", kind="transmission", event=event, msg_id=mid(number), carrier="tmux", attempt_no=1,
           fleet_uid=FLEETS.get(fleet), detail=json.dumps({"destination": destination,
           prefix + "_sha256": "sha256:" + proof * 22, prefix + "_bytes": size,
           "sender": "bot:c/forged-marker-sender"}))


class Clock:
    def __init__(self, callback=None):
        self.now = 0
        self.callback = callback

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        self.now += delay
        if self.callback:
            callback, self.callback = self.callback, None
            callback()


def test_global_id_then_participation_operator_scope_and_capture(estate):
    ctx, conn = estate
    ident = communication(conn)
    receiver = replace(ctx, caller=ACTORS["bot:b/worker"], caller_fleet_uid=FLEETS["b"])
    shown = q.show_message(receiver, ident)
    assert shown.sender == q.MessageIdentity(ACTORS["bot:a/manager"].uid, "bot:a/manager", FLEETS["a"])
    assert shown.destination.alias == "bot:b/worker" and shown.body == "private body"
    assert shown.content == "captured"
    stranger = replace(ctx, caller=ACTORS["bot:a/worker"])
    with pytest.raises(q.MessageNotFoundError):
        q.show_message(stranger, ident)
    operator = replace(ctx, caller=ACTORS["human:operator"], caller_fleet_uid=None)
    assert q.show_message(operator, ident).message_id == ident
    with pytest.raises(q.MessageNotFoundError):
        q.show_message(replace(operator, fleet_uid=FLEETS["c"]), ident)
    with pytest.raises(q.MessageQueryError, match="canonical"):
        q.show_message(ctx, "display-id")
    communication(conn, 2, privacy="metadata")
    redacted = q.show_message(ctx, mid(2))
    assert redacted.body is None and redacted.content == "withheld"
    communication(conn, 3, privacy="preview", truncated=1, body="private")
    assert q.show_message(ctx, mid(3)).content == "partial"


@pytest.mark.parametrize("read", [
    q.show_message, q.receipt, lambda ctx, message_id: q.wait_for_reply(ctx, message_id, timeout=1),
], ids=["show", "receipt", "wait"])
def test_a_message_the_caller_may_not_read_is_not_called_missing(estate, read):
    """One answer for both cases: recorded for two others, or not recorded.

    It says that this caller may not read such an ID, and who may, and never
    that the message does not exist."""
    ctx, conn = estate
    recorded = communication(conn)
    stranger = replace(ctx, caller=ACTORS["bot:a/worker"])
    for message_id in (recorded, mid(99)):
        with pytest.raises(q.MessageNotFoundError) as refused:
            read(stranger, message_id)
        assert str(refused.value) == f"no message this caller may read has the ID {message_id}"
        assert refused.value.hint == ("a bot reads the messages it sent or received, so ask one of the two; "
                                      "an operator reads those of the fleet selected with --fleet")
        assert refused.value.code == "not_found"


def test_framework_sender_is_verified_from_registry_with_recipient_scope(estate):
    ctx, conn = estate
    ident = communication(conn, sender="system:task-recheck", recipient="bot:a/manager",
                          message_class="task_request")
    transmission(conn, "pane_submitted", fleet="a", destination="bot:a/manager")
    transmission(conn, "received", fleet="a", destination="bot:a/manager")
    verified = q.receipt(ctx, ident, destination="a/manager")
    assert verified.exit_code == 0 and verified.integrity_verdict == "delivered"
    assert verified.sender == q.MessageIdentity(ACTORS["system:task-recheck"].uid,
                                                "system:task-recheck", None)
    with pytest.raises(q.MessageNotFoundError):
        q.receipt(replace(ctx, caller=ACTORS["bot:a/worker"]), ident)
    conn.execute("UPDATE communications SET sender_alias='system:forged' WHERE msg_id=?", (ident,))
    assert q.receipt(ctx, ident).receipt_observation == "unavailable"


def test_wrong_fleet_bare_receipt_cannot_corroborate_same_name_or_replace_valid_proof(estate):
    ctx, conn = estate
    stdlib_reader = runpy.run_path(str(Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/plane-readers.py"))
    assert stdlib_reader["DELIVERY_SQL"] == q.DELIVERY_STATUS_SQL
    assert stdlib_reader["RECEIPT_HISTORY_SQL"] == q.RECEIPT_HISTORY_SQL
    ident = communication(conn, recipient_raw="worker")  # historical carrier spelling
    transmission(conn, "pane_submitted", fleet="a", destination="worker")
    transmission(conn, "received", fleet="a", destination="worker")
    refused = q.receipt(ctx, ident, destination="b/worker")
    assert (refused.receipt_observation, refused.integrity_verdict, refused.exit_code) == ("no_history", "unconfirmed", 9)
    for wrong in ("a/worker", "bot:a/worker", "worker"):
        with pytest.raises(q.MessageQueryError, match="does not match"):
            q.receipt(ctx, ident, destination=wrong)
    transmission(conn, "received", fleet="b", destination="worker")
    transmission(conn, "received", fleet="a", destination="bot:b/worker", proof="def")
    final = q.receipt(ctx, ident, destination="bot:b/worker")
    assert (final.receipt_observation, final.integrity_verdict, final.exit_code) == ("received", "delivered", 0)
    assert final.sender.alias == "bot:a/manager"  # never the marker's sender
    transmission(conn, "received", destination="bot:b/worker", proof="def", size=3)
    assert q.receipt(ctx, ident).integrity_verdict == "truncated"
    transmission(conn, "received", destination="b/worker", proof="def", size=12)
    mismatch = q.receipt(ctx, ident)
    assert (mismatch.integrity_verdict, mismatch.exit_code, mismatch.code) == ("altered", 10, "receipt_mismatch")


def test_receipt_history_answers_as_when_it_began_at_the_oldest_delivery(estate):
    _ctx, conn = estate
    oldest_first = ("SELECT EXISTS (SELECT 1 FROM events e WHERE" + plane_queries._RECEIPT_MATCH_SQL + ")"
                    + plane_queries._RECEIPT_PARTIES_SQL + " WHERE c.msg_id=?")

    def answer(number):
        was, now = ([tuple(row) for row in conn.execute(sql, (mid(number),))]
                    for sql in (oldest_first, plane_queries.RECEIPT_HISTORY_SQL))
        assert now == was
        return now

    communication(conn)                                        # to bot:b/worker
    communication(conn, 2, recipient="bot:c/worker")
    assert answer(1) == [(0,)] and answer(99) == []
    transmission(conn, "received", fleet="c")                  # names b's worker, recorded by another fleet
    assert answer(1) == [(0,)]
    transmission(conn, "received")                             # confirmed once, long ago
    for _ in range(20):
        transmission(conn, "pane_submitted")
    assert answer(1) == [(1,)]
    assert answer(2) == [(0,)]                                 # c's worker never confirmed anything


def test_receipt_history_costs_no_more_when_receipts_began_late():
    """From the oldest delivery, every send recorded before the first receipt was walked through."""
    taken = []
    for before_receipts in (5, 500):
        conn = sqlite3.connect(":memory:", isolation_level=None)
        migrate(conn)
        for alias, uid in FLEETS.items():
            conn.execute("INSERT INTO identity_registry VALUES (?, 'fleet', ?, NULL, 0, 't', 't')", (uid, alias))
        for actor in ACTORS.values():
            conn.execute("INSERT INTO identity_registry VALUES (?, 'actor', ?, NULL, 0, 't', 't')", (actor.uid, actor.alias))
        communication(conn)
        for _ in range(before_receipts):
            transmission(conn, "pane_submitted")
        transmission(conn, "received")
        steps: list[None] = []
        conn.set_progress_handler(lambda: steps.append(None), 1)
        assert conn.execute(plane_queries.RECEIPT_HISTORY_SQL, (mid(1),)).fetchone()[0] == 1
        conn.set_progress_handler(None, 0)
        taken.append(len(steps))
    assert taken[0] == taken[1] > 0


def test_receipt_waits_for_late_sender_proof_in_fresh_snapshot(estate, monkeypatch):
    ctx, conn = estate
    ident = communication(conn)
    transmission(conn, "received")
    transmission(conn, "pane_submitted", fleet="c")  # unrelated fleet cannot prove sender bytes
    incomplete = q.receipt(ctx, ident)
    assert (incomplete.receipt_observation, incomplete.integrity_verdict, incomplete.exit_code) == ("received", "unconfirmed", 8)
    clock = Clock(lambda: transmission(conn, "pane_submitted", fleet="a"))
    monkeypatch.setattr(q, "time", clock)
    final = q.receipt(ctx, ident, wait=1)
    assert final.exit_code == 0 and final.integrity_verdict == "delivered" and clock.now == 0.25
    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 3


def test_a_send_typed_then_submitted_later_reaches_a_final_verdict(estate):
    """#3001: a send typed into the box but not submitted (native rc 3) records
    `unknown` with the transport's wire proof. Once the text is submitted
    later, the receiver's row is judged against that proof: a whole arrival
    reads delivered, and one glued to text the box already held reads altered,
    where both read unconfirmed and timed out before."""
    ctx, conn = estate
    whole = communication(conn)
    transmission(conn, "unknown", fleet="a")  # typed, not submitted
    assert q.receipt(ctx, whole).integrity_verdict == "unknown"  # no receipt yet
    transmission(conn, "received")  # submitted later, arrived whole
    final = q.receipt(ctx, whole)
    assert (final.receipt_observation, final.integrity_verdict, final.exit_code) == ("received", "delivered", 0)
    glued = communication(conn, 2)
    transmission(conn, "unknown", number=2, fleet="a")
    transmission(conn, "received", number=2, proof="def", size=40)  # longer, another hash
    mismatch = q.receipt(ctx, glued)
    assert (mismatch.integrity_verdict, mismatch.exit_code, mismatch.code) == ("altered", 10, "receipt_mismatch")
    # Only a tmux fact's proof is read: a channel carrier never typed into a box.
    channel = communication(conn, 3)
    insert(conn, "events", kind="transmission", event="unknown", msg_id=channel, carrier="telegram-tgpost",
           attempt_no=1, detail=json.dumps({"destination": "bot:b/worker",
                                            "wire_sha256": "sha256:" + "abc" * 22, "wire_bytes": 12}))
    transmission(conn, "received", number=3)
    assert q.receipt(ctx, channel).integrity_verdict == "unconfirmed"


def test_no_history_and_a_missing_receipt_end_with_the_wait_without_writes(estate, monkeypatch):
    ctx, conn = estate
    ident = communication(conn)
    transmission(conn, "received", fleet=None, destination="worker")  # unscoped cannot prove a fleet
    clock = Clock()
    monkeypatch.setattr(q, "time", clock)
    for wait in (0, 1):  # at once without a wait, else when it is over
        clock.now = 0
        none = q.receipt(ctx, ident, wait=wait)
        assert (none.receipt_observation, none.code, none.exit_code) == ("no_history", "receipt_unobservable", 9)
        assert clock.now == wait
    assert none.destination.alias == "bot:b/worker" and str(ctx.root) in none.reason
    assert "may" in none.reason
    transmission(conn, "received", number=2)  # destination observability, not this message
    changes, clock.now = conn.total_changes, 0
    missing = q.receipt(ctx, ident, wait=1)
    assert (missing.receipt_observation, missing.integrity_verdict, missing.exit_code) == ("missing", "unknown", 8)
    assert clock.now == 1 and conn.total_changes == changes
    assert not list(ctx.root.rglob("*.jsonl")) and not (ctx.root / "state/requests").exists()


def test_a_bots_first_receipt_is_waited_for(estate, monkeypatch):
    """The first message a bot ever gets: its proof comes a moment after the send looked."""
    ctx, conn = estate
    ident = communication(conn)
    transmission(conn, "pane_submitted", fleet="a")
    clock = Clock(lambda: transmission(conn, "received"))
    monkeypatch.setattr(q, "time", clock)
    first = q.receipt(ctx, ident, wait=10)
    assert (first.receipt_observation, first.integrity_verdict, first.exit_code, clock.now) == ("received", "delivered", 0, 0.25)


def test_a_wait_reads_the_recipients_whole_history_once(estate, monkeypatch):
    """With no receipt to stop at it reads every transmission: again at each look, a large record would end the wait early."""
    ctx, conn = estate
    ident = communication(conn)
    monkeypatch.setattr(q, "time", Clock())
    read, asked = q._snapshot, []
    history = plane_queries.RECEIPT_HISTORY_SQL.partition("?")[0]   # as traced: the parameter filled in

    @contextmanager
    def counted(*args, **kwargs):
        with read(*args, **kwargs) as snapshot:
            snapshot.set_trace_callback(lambda sql: asked.append(sql.startswith(history)))
            yield snapshot
    monkeypatch.setattr(q, "_snapshot", counted)
    assert q.receipt(ctx, ident, wait=2).receipt_observation == "no_history"
    assert len(asked) > 8 and sum(asked) == 1


def received_event(number=1):
    """The receiver hook's event, as plane-socket-client.py finalizes it."""
    return {"event_type": "transmission", "emitter": "dispatch-in-hook", "fleet": "b",
            "event_id": "ev_" + "e" * 32, "occurred_at": "2026-09-28T00:00:00Z",
            "payload": {"msg_id": mid(number), "attempt_no": 1, "carrier": "tmux",
                        "destination": "worker", "state": "received"}}


def staged_receipt(root, number=1, name="1-ev_staged.batch"):
    """The receiver hook's batch as plane-emit.sh stages it while ingest is down."""
    staged = root / "state/plane/staged"
    staged.mkdir(parents=True, exist_ok=True)
    (staged / name).write_text(json.dumps({"events": [received_event(number)]}) + "\n")
    return staged / name


def listed_messages(ctx):
    page = q.list_messages(ctx, since="1d", until="2026-09-28T01:00:00Z", sender=None,
                           recipient=None, kind=None, limit=50, cursor=None, selection={})
    return {item["message_id"]: item for item in page["items"]}


def test_message_list_operator_scope_and_pending_receipt(estate, monkeypatch):
    ctx, conn = estate
    operator = replace(ctx, caller=ACTORS["human:operator"], caller_fleet_uid=None)
    pending = communication(conn)
    inbound = communication(conn, 2, sender="bot:b/worker", recipient="bot:a/manager", fleet_uid=FLEETS["b"])
    foreign = communication(conn, 3, sender="bot:c/worker", recipient="bot:b/worker", fleet_uid=FLEETS["c"])
    other_host = communication(conn, 4, host_uid="host_" + "1" * 32)
    addressed_to_human = communication(conn, 5, recipient="human:operator")
    listed_by_envelope = communication(conn, 6, sender="bot:c/worker", recipient="bot:b/worker")
    transmission(conn, "pane_submitted", fleet="a")

    rows = listed_messages(operator)
    assert set(rows) == {pending, inbound, addressed_to_human, listed_by_envelope}
    for message_id in rows:
        assert q.show_message(operator, message_id).message_id == message_id
    for message_id in (foreign, other_host):
        with pytest.raises(q.MessageNotFoundError):
            q.show_message(operator, message_id)
    assert (rows[pending]["receipt_observation"], rows[pending]["integrity_verdict"]) == ("no_history", "unconfirmed")
    assert (rows[inbound]["receipt_observation"], rows[inbound]["integrity_verdict"]) == ("no_history", "unknown")
    assert rows[addressed_to_human]["receipt_observation"] == "not_applicable"

    batch = staged_receipt(ctx.root)
    staged_bytes = batch.read_bytes()
    with ingest_daemon(monkeypatch):
        rows = listed_messages(operator)
    assert rows[pending]["receipt_observation"] == "pending"
    assert rows[pending]["integrity_verdict"] == "unconfirmed" and rows[pending]["received_at"] is None
    assert batch.read_bytes() == staged_bytes

    batch.write_text("{")
    row = listed_messages(operator)[pending]
    assert row["receipt_observation"] == "unavailable" and row["integrity_verdict"] == "unconfirmed"
    assert row["received_at"] is None


def test_message_list_asks_the_exact_time_only_near_its_window(estate, monkeypatch):
    """The exact instant of a message is a call into Python, so a list asks it only of rows whose own
    day lies near the window, and leaves out none that the instant would keep: an offset can put a
    message's day one before the window or one after it."""
    ctx, conn = estate
    operator = replace(ctx, caller=ACTORS["human:operator"], caller_fleet_uid=None)
    # listed_messages asks for the day from 2026-09-27T01:00:00Z on
    kept = {"2026-09-27T01:00:00Z", "2026-09-26T02:00:00-23:00", "2026-09-28T00:59:59.5Z", "2026-09-29T00:58:00+23:59",
            "2026-09-27 12:00:00+00:00"}
    left_out = {"2026-09-27T00:59:59Z", "2026-09-26T01:59:59-23:00", "2026-09-28T01:00:00+00:00",
                "2026-09-29T00:59:00+23:59"}
    far = {"2026-08-01T00:00:00Z", "2026-09-25T23:59:59Z", "2026-09-30T00:00:00Z", "2027-01-01T00:00:00Z"}
    if sys.version_info >= (3, 11):                                  # older ones read no other form
        kept.add("20260927T120000Z")
        left_out.add("20260801T000000Z")
    sent = {communication(conn, number, occurred_at=at): at
            for number, at in enumerate(sorted(kept | left_out | far), 1)}
    asked, exact = set(), q._utc_key
    monkeypatch.setattr(q, "_utc_key", lambda value: asked.add(value) or exact(value))

    assert {sent[message_id] for message_id in listed_messages(operator)} == kept
    assert asked & set(sent.values()) == kept | left_out


def test_message_list_begins_where_its_window_can_begin_in_the_record(estate, monkeypatch):
    """What was recorded more than a day before the window holds no message of it, so it is not read.
    A message that was recorded late has a late place, however old it is."""
    ctx, conn = estate
    operator = replace(ctx, caller=ACTORS["human:operator"], caller_fleet_uid=None)
    # listed_messages asks for the day from 2026-09-27T01:00:00Z on. Only the exact comparison reads
    # a time without dashes, so it is asked for each such row that is read.
    story = [("2026-08-01T00:00:01+00:00", "20260801T000000Z"), ("2026-09-26T00:59:59+00:00", "20260926T005958Z"),
             ("2026-09-26T01:00:01+00:00", "20260926T010000Z"), ("2026-09-27T12:00:01+00:00", "2026-09-27T12:00:00Z"),
             ("2026-10-09T00:00:00+00:00", "2026-09-27T13:00:00Z")]
    sent = {}
    for number, (recorded, happened) in enumerate(story, 1):
        sent[communication(conn, number, occurred_at=happened)] = happened
        conn.execute("UPDATE ingest_ledger SET ingested_at=?"
                     " WHERE ingest_seq=(SELECT MAX(ingest_seq) FROM ingest_ledger)", (recorded,))
    asked, exact = set(), q._utc_key
    monkeypatch.setattr(q, "_utc_key", lambda value: asked.add(value) or exact(value))

    assert {sent[message_id] for message_id in listed_messages(operator)} == {happened for _, happened in story[3:]}
    assert asked & set(sent.values()) == {happened for _, happened in story[2:]}


@pytest.mark.parametrize("instant, by, day", [
    ("2026-03-01T00:00:00.000000+00:00", -1, "2026-02-28"),
    ("2026-12-31T23:59:59.999999+00:00", 1, "2027-01-01"),
    ("0001-01-01T00:00:00.000000+00:00", -1, "0001-01-01"),
    ("9999-12-31T23:59:59.999999+00:00", 1, "9999-12-31"),
], ids=["month", "year", "first", "last"])
def test_the_day_to_spare_stops_at_either_end_of_the_calendar(instant, by, day):
    assert q._day(instant, by) == day


@contextmanager
def ingest_daemon(monkeypatch, *, answer=DAEMON_ANSWER):
    """Where the receipt check probes the ingest daemon, a real listener on a
    short socket: the daemon's own answer, or with answer=None a listener that
    never answers, as a daemon slower than the check's 0.5 s probe (#2086)."""
    from claudlobby.plane import daemon
    directory = short_socket_dir("rq-")
    try:
        with listening_socket(directory / "s", answer=answer) as path, \
                monkeypatch.context() as scoped:
            scoped.setattr(daemon, "socket_path", lambda _root: path)
            yield path
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_message_list_bounds_unanswered_receipts_per_page(estate, monkeypatch):
    ctx, conn = estate
    # Tied timestamps list the highest ID first.
    pending = communication(conn, 8)
    batch = staged_receipt(ctx.root, 8)
    unresolved = [communication(conn, number) for number in range(2, 8)]
    delivered = communication(conn, 1)
    transmission(conn, "pane_submitted", fleet="a")
    transmission(conn, "received")

    with ingest_daemon(monkeypatch, answer=None):
        start = time.monotonic()
        rows = listed_messages(ctx)
        elapsed = time.monotonic() - start

    # Allow scheduling slack. Six separate 0.5 s timeouts took over 3 s.
    assert 0.45 <= elapsed < 2
    assert rows[pending]["receipt_observation"] == "pending" and batch.exists()
    for message_id in unresolved:
        row = rows[message_id]
        assert (row["receipt_observation"], row["integrity_verdict"], row["received_at"]) == (
            "unavailable", "unknown", None)
    row = rows[delivered]
    assert (row["receipt_observation"], row["integrity_verdict"], row["received_at"]) == (
        "received", "delivered", "2026-09-28T00:00:00Z")


def test_message_list_rereads_committed_proof_even_for_skipped_queue_checks(estate, monkeypatch):
    from claudlobby.plane import daemon
    ctx, conn = estate
    for number in range(1, 5):
        communication(conn, number)
    # 4 will be seen pending. The budget will run out before 1 is checked.
    batches = {n: staged_receipt(ctx.root, n, name=f"{n}-staged.batch") for n in (4, 1)}
    for number in batches:
        transmission(conn, "pane_submitted", fleet="a", number=number)
    transmission(conn, "received", number=99)  # this destination has receipt history
    clock = Clock()
    timeouts = []

    def probe(path, timeout):
        timeouts.append(timeout)
        if len(timeouts) == 1:
            clock.sleep(0.375)
            return "serving"
        if len(timeouts) == 2:
            for number, batch in batches.items():
                transmission(conn, "received", number=number)
                batch.unlink()
        clock.sleep(timeout)
        return "unanswered"

    monkeypatch.setattr(q, "time", clock)
    monkeypatch.setattr(daemon, "probe_daemon_state", probe)
    rows = listed_messages(ctx)
    assert timeouts == [0.5, 0.125]
    assert rows[mid(3)]["receipt_observation"] == "missing"
    assert rows[mid(2)]["receipt_observation"] == "unavailable"
    for number in batches:
        row = rows[mid(number)]
        assert (row["receipt_observation"], row["integrity_verdict"], row["received_at"]) == (
            "received", "delivered", "2026-09-28T00:00:00Z")


def stage(staged, name, events, written):
    """A stage file as a stager leaves it (empty when events is None), last
    written at `written` (epoch seconds)."""
    path = staged / name
    path.write_text("" if events is None else json.dumps({"events": events}) + "\n")
    os.utime(path, (written, written))
    return path


#: An hour before the fixture's messages are recorded (2026-09-28T00:00:00Z).
BEFORE_THE_MESSAGE = datetime(2026, 9, 27, 23, 0, tzinfo=timezone.utc).timestamp()

CLIENT = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/plane-socket-client.py"


def client_stager(staged):
    """Stage events as the socket client does once it has missed the socket:
    finalized, capture-policy-applied and named by the client's own writer."""
    client = runpy.run_path(str(CLIENT))

    def stage_events(*events):
        assert client["_stage_pending"](str(staged), client["_finalize"](list(events)),
                                        "socket transport: timeout") == 7
    return stage_events


def stage_cut_short(staged, *events):
    """What a stager reaped before its first byte leaves: the temp file under the
    client's own name, empty. Its fchmod ends the child, which like the bounded
    emit's SIGKILL runs no cleanup. Returns that file."""
    script = ("import json, os, runpy, sys\n"
              "client = runpy.run_path(sys.argv[1])\n"
              "os.fchmod = lambda *_: os._exit(137)\n"
              "client['_stage_pending'](sys.argv[2], client['_finalize'](json.loads(sys.argv[3])), 'test')\n")
    before = set(staged.iterdir())
    run = subprocess.run([sys.executable, "-c", script, str(CLIENT), str(staged), json.dumps(list(events))],
                         capture_output=True, text=True)
    assert run.returncode == 137, (run.returncode, run.stderr)
    [left] = set(staged.iterdir()) - before
    assert left.stat().st_size == 0
    return left


def tool_call(number):
    """A bot's tool-call event, the bulk of what the hooks stage under load."""
    from claudlobby.plane.fleet_events import fleet_event_request
    return fleet_event_request("tool_call", fleet="a", subject_kind="actor", subject="bot:a/worker",
                               source="vitals", data={"event": "PreToolUse", "tool": "Bash", "n": number})


def test_queued_receiver_proof_is_unavailable_never_missing_and_committed_proof_wins(estate, monkeypatch):
    from claudlobby.plane.spool import spool_write
    ctx, conn = estate
    ident = communication(conn)
    transmission(conn, "pane_submitted", fleet="a")
    transmission(conn, "received", number=2)  # destination history exists
    clock = Clock()
    monkeypatch.setattr(q, "time", clock)
    staged = staged_receipt(ctx.root, number=3, name="1-ev_unrelated.batch").parent
    with ingest_daemon(monkeypatch):
        assert q.receipt(ctx, ident, wait=1).receipt_observation == "missing"  # unrelated work is no gate
        batch = staged_receipt(ctx.root)
        before = sorted(path.name for path in staged.iterdir())
        pending = q.receipt(ctx, ident, wait=1)
        assert (pending.receipt_observation, pending.exit_code, pending.code) == ("unavailable", 6, "unavailable")
        assert pending.integrity_verdict != "delivered" and "staged (pending" in pending.reason
        assert sorted(path.name for path in staged.iterdir()) == before  # readers never drain
        batch.unlink()
        # The daemon's own spool envelope, written by its real owner.
        spooled = spool_write(ctx.root, [received_event()], "database is locked")
        assert q.pending_transmission_proof(ctx.root, ident) == "pending"
        spooled.unlink()
        torn = staged / "2-ev_torn.batch"
        torn.write_text('{"events": [{"event_type": "transmission", "payload": {"msg_id": "msg_')
        assert q.pending_transmission_proof(ctx.root, ident) == "unavailable"
        torn.unlink()
        fifo = staged / "3-ev_fifo.batch"
        os.mkfifo(fifo)  # Must be refused before any blocking open or read.
        assert q.pending_transmission_proof(ctx.root, ident) == "unavailable"
        fifo.unlink()
        assert q.pending_transmission_proof(ctx.root, ident) == "absent"
    # Same staged handshake, only unrelated work queued, no live ingest daemon.
    assert q.pending_transmission_proof(ctx.root, ident, probe_timeout=0.1) == "unavailable"
    down = q.receipt(ctx, ident, wait=0)
    assert (down.receipt_observation, down.exit_code, down.code) == ("unavailable", 6, "unavailable")
    assert "ingest is down" in down.reason
    (ctx.root / "state/plane/spool").rmdir()
    (ctx.root / "state/plane/spool").write_text("not a directory")
    unreadable = q.receipt(ctx, ident, wait=0)
    assert (unreadable.receipt_observation, unreadable.exit_code) == ("unavailable", 6)
    transmission(conn, "received")  # committed receiver proof beside unavailable queues
    final = q.receipt(ctx, ident)
    assert (final.receipt_observation, final.integrity_verdict, final.exit_code) == ("received", "delivered", 0)


def test_orphaned_stages_written_before_the_message_neither_hold_its_proof_nor_fill_the_bound(
        estate, monkeypatch):
    """#2086, path 1. Stagers reaped before their rename leave hidden temp
    stages, and the daemon replays one only once it is an hour old. Past 256
    queued entries, every receipt check whose proof was not yet committed read
    "Plane ingest is down" for that hour, with ingest up. A file last written
    before the message existed cannot hold proof of its transmission, so it is
    neither read nor counted. One written since may hold it: it is still read,
    and still counts toward the bound, which the reason now names."""
    from claudlobby.message_operations import _retry_has_no_submission_proof
    ctx, conn = estate
    ident = communication(conn)
    transmission(conn, "pane_submitted", fleet="a")
    transmission(conn, "received", number=2)  # destination history exists
    staged = ctx.root / "state/plane/staged"
    staged.mkdir(parents=True)
    for n in range(300):
        stage(staged, f".{n}-ev_{n:032x}.batch.{4_000_000 + n}.tmp", [received_event(3)],
              BEFORE_THE_MESSAGE)
    with ingest_daemon(monkeypatch):
        quiet = q.receipt(ctx, ident, wait=0)
        assert (quiet.receipt_observation, quiet.exit_code, quiet.code) == ("missing", 8, "timeout"), \
            quiet.reason
        # The retry gate has no recorded instant: every entry counts, so a resend stays refused.
        assert q.pending_transmission_proof(ctx.root, ident) == "unavailable"
        assert _retry_has_no_submission_proof(ctx.root, None, ident, None) is False
        late = stage(staged, f".9-ev_{'a' * 32}.batch.{os.getpid()}.tmp", [received_event()],
                     time.time())
        pending = q.receipt(ctx, ident, wait=0)
        assert pending.receipt_observation == "unavailable" and "staged (pending" in pending.reason
        late.unlink()
        for n in range(257):
            stage(staged, f"{n}-ev_{n:032x}.batch", [received_event(3)], time.time())
        bound = q.receipt(ctx, ident, wait=0)
    assert (bound.receipt_observation, bound.exit_code, bound.code) == ("unavailable", 6, "unavailable")
    assert bound.reason == ("257 queued Plane entries that may hold this message's proof are more than"
                            " the 256 a receipt check reads; receipt absence is unproven")


def test_an_empty_orphan_written_before_the_message_is_no_torn_entry_for_it(estate, monkeypatch):
    """#2086, at any queue depth. A stager reaped between creating its temp file
    and writing it leaves the file empty (#2164) until replay at the hour, and an
    empty entry reads as torn: every uncommitted receipt check said "Plane ingest
    is down", with one file queued. Written before the message, it cannot hold
    the proof. Written since, it may be a write in progress, so the check still
    cannot tell, and names the entry."""
    ctx, conn = estate
    ident = communication(conn)
    transmission(conn, "received", number=2)
    staged = ctx.root / "state/plane/staged"
    staged.mkdir(parents=True)
    stage(staged, f".1-ev_{'1' * 32}.batch.4000001.tmp", None, BEFORE_THE_MESSAGE)
    with ingest_daemon(monkeypatch):
        quiet = q.receipt(ctx, ident, wait=0)
        assert (quiet.receipt_observation, quiet.exit_code) == ("missing", 8), quiet.reason
        name = f".2-ev_{'2' * 32}.batch.{os.getpid()}.tmp"
        stage(staged, name, None, time.time())
        torn = q.receipt(ctx, ident, wait=0)
    assert (torn.receipt_observation, torn.exit_code, torn.code) == ("unavailable", 6, "unavailable")
    assert torn.reason == (f"queued Plane entry {name} is not a whole batch (a write in progress,"
                           " or one cut short); receipt absence is unproven")


def test_a_live_backlog_of_other_work_neither_holds_the_proof_nor_fills_the_bound(estate, monkeypatch):
    """#2430. Under load a hook misses its socket deadline, and every hook emit
    on the host then stages for a minute, so the queue held hundreds of batches
    written after a message, nearly all of them other bots' tool calls. While it
    stayed past 256 entries, every receipt check whose proof was not yet
    committed read "unavailable". The writers now name each batch for the
    message its transmissions name, so other work is neither read nor counted.
    The message's own proof, staged by the same writer, is still found."""
    from claudlobby.plane.spool import spool_write
    ctx, conn = estate
    ident = communication(conn)
    transmission(conn, "pane_submitted", fleet="a")
    transmission(conn, "received", number=2)  # destination history exists
    stage_events = client_stager(ctx.root / "state/plane/staged")
    for n in range(300):
        stage_events(tool_call(n))
    stage_events(received_event(3))  # another message's proof
    spool_write(ctx.root, [tool_call(300)], "database is locked")
    with ingest_daemon(monkeypatch):
        quiet = q.receipt(ctx, ident, wait=0)
        assert (quiet.receipt_observation, quiet.exit_code, quiet.code) == ("missing", 8, "timeout"), \
            quiet.reason
        assert q.pending_transmission_proof(ctx.root, ident) == "absent"  # nor does it refuse a resend
        stage_events(received_event())
        pending = q.receipt(ctx, ident, wait=0)
    assert pending.receipt_observation == "unavailable" and "staged (pending" in pending.reason, \
        pending.reason


def test_another_bots_stage_cut_short_is_no_torn_entry_for_this_message(estate, monkeypatch):
    """#2430, at any queue depth. A stage still being written, or one whose
    stager was reaped before its first byte, is not a whole batch. Written after
    a message, it made that message's uncommitted receipt read "unavailable",
    whatever it was a stage of. Its name now says which message its
    transmissions name, so a cut-short stage of other work is set aside. One cut
    short on this message's proof still leaves absence unproven."""
    ctx, conn = estate
    ident = communication(conn)
    transmission(conn, "received", number=2)
    staged = ctx.root / "state/plane/staged"
    staged.mkdir(parents=True)
    stage_cut_short(staged, tool_call(1))
    with ingest_daemon(monkeypatch):
        quiet = q.receipt(ctx, ident, wait=0)
        assert (quiet.receipt_observation, quiet.exit_code) == ("missing", 8), quiet.reason
        own = stage_cut_short(staged, received_event())
        torn = q.receipt(ctx, ident, wait=0)
    assert (torn.receipt_observation, torn.exit_code, torn.code) == ("unavailable", 6, "unavailable")
    assert torn.reason == (f"queued Plane entry {own.name} is not a whole batch (a write in progress,"
                           " or one cut short); receipt absence is unproven")


def test_a_proof_nested_past_the_walk_leaves_absence_unproven(estate, monkeypatch):
    """#2446. A batch nested past the depth the writers' name walk reaches is
    written untagged, as an older writer's is, so the receipt check reads it.
    Its own match walks the same way and gave out at the same depth, so the
    check raised a RecursionError. An entry it cannot read leaves absence
    unproven, and the check names the entry."""
    ctx, conn = estate
    ident = communication(conn)
    transmission(conn, "received", number=2)  # destination history exists
    copy = received_event()
    for _ in range(250):  # 500 containers: within what json reads, about 990
        copy = {"data": [copy]}
    staged = ctx.root / "state/plane/staged"
    staged.mkdir(parents=True)
    name = f"{time.time_ns()}-ev_{'d' * 32}.batch"
    stage(staged, name, [{**tool_call(1), "payload": {"event": "copied", "data": copy}}], time.time())
    with ingest_daemon(monkeypatch):
        deep = q.receipt(ctx, ident, wait=0)
    assert (deep.receipt_observation, deep.exit_code, deep.code) == ("unavailable", 6, "unavailable")
    assert deep.reason == (f"queued Plane entry {name} is nested deeper than a receipt check reads;"
                           " receipt absence is unproven")


def test_a_spooled_proof_a_door_held_in_a_tuple_is_found(estate):
    """#2446. json writes a tuple as a list, so the receipt check's match finds
    a proof a door held in a tuple, but the name walk passed tuples by: the
    batch was named for no transmission and the check set its entry aside.
    That is the fail-open side: an "absent" the retry gate reads as licence
    for another send."""
    from claudlobby.plane.spool import spool_write
    ctx, conn = estate
    ident = communication(conn)
    copied = {**tool_call(1), "event_id": "ev_" + "c" * 32,
              "payload": {"event": "copied", "data": {"events": (received_event(),)}}}
    spool_write(ctx.root, [copied], "database is locked")
    assert q.pending_transmission_proof(ctx.root, ident) == "pending"


def test_a_listening_daemon_slower_than_the_probe_leaves_absence_unproven_not_ingest_down(
        estate, monkeypatch):
    """#2086, path 2, below the bound. Under #1693's load the daemon answered in
    1-3 s, so the check's 0.5 s probe missed a serving daemon and the receipt
    read "Plane ingest is down". A daemon that has not answered may still hold
    unstaged proof, so absence stays unproven, but the reason says what the
    probe saw. Only a socket nothing listens on reads as ingest down."""
    ctx, conn = estate
    ident = communication(conn)
    transmission(conn, "received", number=2)
    (ctx.root / "state/plane/staged").mkdir(parents=True)  # the staged handshake: a daemon must answer
    with ingest_daemon(monkeypatch, answer=None):
        slow = q.receipt(ctx, ident, wait=0)
        assert q.pending_transmission_proof(ctx.root, ident) == "unavailable"  # a resend stays refused
    assert (slow.receipt_observation, slow.exit_code, slow.code) == ("unavailable", 6, "unavailable")
    assert slow.reason == ("the Plane daemon is listening but did not answer within 0.5s, so it is"
                           " slow or stuck (a stopped daemon refuses the connection); receipt"
                           " absence is unproven")
    down = q.receipt(ctx, ident, wait=0)  # nothing listens on the root's own socket
    assert down.reason == ("Plane ingest is down: nothing listens on its socket; receipt absence"
                           " is unproven")


def test_reply_wait_ignores_wrong_peer_and_descendants_then_returns_first_direct_reply(estate, monkeypatch):
    ctx, conn = estate
    ident = communication(conn)
    communication(conn, 2, sender="bot:a/worker", recipient="bot:a/manager", reply_to_msg_id=ident)
    communication(conn, 3, sender="bot:b/worker", recipient="bot:a/manager", reply_to_msg_id=mid(2))
    communication(conn, 4, sender="bot:b/worker", recipient="bot:c/worker", reply_to_msg_id=ident)
    clock = Clock()
    monkeypatch.setattr(q, "time", clock)
    assert q.wait_for_reply(ctx, ident, timeout=1).exit_code == 8 and clock.now == 1

    def replies():
        communication(conn, 5, sender="bot:b/worker", recipient="bot:a/manager", reply_to_msg_id=ident,
                      occurred_at="2026-09-29T00:00:00Z")
        communication(conn, 6, sender="bot:b/worker", recipient="bot:a/manager", reply_to_msg_id=ident,
                      occurred_at="2026-09-27T00:00:00Z")
    clock.callback = replies
    reply = q.wait_for_reply(ctx, ident, timeout=1)
    assert reply.exit_code == 0 and reply.reply.message_id == mid(5) and clock.now == 1.25


def test_v12_direct_reply_index_upgrade_preserves_history_and_order(tmp_path):
    path = db_file(tmp_path)
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path, isolation_level=None) as conn:
        conn.row_factory = sqlite3.Row
        for number, sql in _migration_files():
            if number <= 12:
                conn.executescript(sql)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 12
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='idx_intents_reply'").fetchone() is None
        conn.execute("BEGIN IMMEDIATE")
        for alias, uid in FLEETS.items():
            conn.execute("INSERT INTO identity_registry VALUES (?, 'fleet', ?, NULL, 0, 't', 't')",
                         (uid, alias))
        for actor in ACTORS.values():
            conn.execute("INSERT INTO identity_registry VALUES (?, 'actor', ?, NULL, 0, 't', 't')",
                         (actor.uid, actor.alias))
        parent = communication(conn)
        for number in range(2, 4098):
            communication(conn, number, sender="bot:b/worker", recipient="bot:a/manager")
        first = communication(conn, 4098, sender="bot:b/worker", recipient="bot:a/manager",
                              reply_to_msg_id=parent, occurred_at="2026-09-29T00:00:00Z")
        communication(conn, 4099, sender="bot:b/worker", recipient="bot:a/manager",
                      reply_to_msg_id=parent, occurred_at="2026-09-27T00:00:00Z")
        conn.execute("COMMIT")
        rows = [tuple(row) for row in conn.execute(
            "SELECT ingest_seq, event_id, msg_id, reply_to_msg_id FROM communications ORDER BY ingest_seq")]
        ledger = [tuple(row) for row in conn.execute(
            "SELECT ingest_seq, event_id FROM ingest_ledger ORDER BY ingest_seq")]
        cursor = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='ingest_ledger'").fetchone()[0]
        assert migrate(conn) == SCHEMA_USER_VERSION
        assert migrate(conn) == SCHEMA_USER_VERSION  # repeated explicit apply is a no-op
        assert [tuple(row) for row in conn.execute(
            "SELECT ingest_seq, event_id, msg_id, reply_to_msg_id FROM communications ORDER BY ingest_seq")] == rows
        assert [tuple(row) for row in conn.execute(
            "SELECT ingest_seq, event_id FROM ingest_ledger ORDER BY ingest_seq")] == ledger
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name='ingest_ledger'").fetchone()[0] == cursor
        params = (parent, ACTORS["bot:b/worker"].uid, ACTORS["bot:a/manager"].uid, HOST)
        plan = conn.execute("EXPLAIN QUERY PLAN " + q.DIRECT_REPLY_SQL, params).fetchall()
        assert any("idx_intents_reply" in row[3] for row in plan)
        context = SimpleNamespace(paths=SimpleNamespace(root=tmp_path))
        ctx = TaskOperationContext(context, HOST, FLEETS["a"], ACTORS["bot:a/manager"], {})
        reply = q.wait_for_reply(ctx, parent, timeout=1)
        assert reply.exit_code == 0 and reply.reply.message_id == first


def test_absent_pending_storage_and_invalid_waits_never_initialize(estate, tmp_path):
    ctx, conn = estate
    missing_root = tmp_path / "missing"
    context = SimpleNamespace(paths=SimpleNamespace(root=missing_root))
    missing = replace(ctx, context=context)
    result = q.receipt(missing, mid(1))
    assert (result.receipt_observation, result.integrity_verdict, result.exit_code) == ("unavailable", "unknown", 6)
    assert not missing_root.exists()
    assert q.wait_for_reply(missing, mid(1), timeout=1).exit_code == 6
    with pytest.raises(q.MessageUnavailableError):
        q.show_message(missing, mid(1))
    for call in (lambda: q.receipt(ctx, mid(1), wait=61),
                 lambda: q.receipt(ctx, mid(1), wait=float("nan")),
                 lambda: q.wait_for_reply(ctx, mid(1), timeout=0)):
        with pytest.raises(q.MessageQueryError):
            call()
    conn.execute("PRAGMA user_version=0")
    assert q.receipt(ctx, mid(1)).exit_code == 6
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
