"""A second event under an ID that is already stored (#4154). The same event again is a
replay and answers "duplicate". Another event is refused, and the stored row stays as it
is. What nobody can compare is a replay too, and the answer says what it was.

Made-up teams in a made-up database only.
"""
from __future__ import annotations

import copy
import itertools
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from claudlobby.key_problems import REMINDED, Group, Notice, events as key_events
from claudlobby.host_boot_record import _request as boot_request
from claudlobby.plane.contracts import ContractViolation
from claudlobby.plane.db import connect, db_path
from claudlobby.plane.emit_api import emit, emit_batch
from claudlobby.plane.fleet_events import fleet_event_request
from claudlobby.plane.ids import derive_hex, ensure_host_uid, mint_event_id
from claudlobby.plane.spool import drain, quarantine_dir, spool_write
from claudlobby.plane.workstream_import import plan
from claudlobby.session_export import _system_event
from tests.plane_fixtures import plane_root, ro
from tests.test_plane_daemon import _replay, _stage
from tests.test_plane_retention import NOW, _backdate_all, _root, _sample
from claudlobby.plane.retention import prune_metric_samples

ALPHA, BETA = "bot:example-fleet/alpha", "bot:example-fleet/beta"
AT, LATER = "2026-03-01T08:00:00+00:00", "2026-03-01T09:30:00+00:00"


def _id(kind: str, digit: str) -> str:
    return f"{kind}_{digit * 32}"


PAYLOADS = {
    "task": {"work_item_id": _id("wi", "1"), "assignment_id": _id("asg", "1"), "event": "progress",
             "actor": ALPHA, "summary": "half of it", "workstream_id": "first-goal"},
    "communication": {"msg_id": _id("msg", "1"), "sender": ALPHA, "recipient": BETA,
                      "message_class": "chat", "body": "the first words"},
    "work_item": {"work_item_id": _id("wi", "1"), "title": "The first title", "created_by": ALPHA,
                  "workstream_id": "first-goal"},
    "assignment": {"assignment_id": _id("asg", "1"), "work_item_id": _id("wi", "1"), "assignee": ALPHA,
                   "assigned_by": BETA, "expected_by": AT},
    "workstream": {"workstream_id": "first-goal", "title": "The first goal", "opened_by": ALPHA, "owner": ALPHA},
    "workstream_event": {"workstream_id": "first-goal", "event": "renewed", "actor": ALPHA, "renewed_until": AT},
    "metric_sample": {"subject_kind": "actor", "subject": ALPHA, "metric": "context_tokens", "value": 17},
    "system": {"event": "bot_restarted", "subject_kind": "actor", "subject": ALPHA, "data": {"cause": "first"}},
    "transmission": {"msg_id": _id("msg", "1"), "attempt_no": 1, "carrier": "tmux", "destination": BETA,
                     "state": "pane_submitted"},
    "declaration": {"event": "revision_seen", "subject_kind": "vault", "subject": "first-vault", "vault_rev": "rev-1"},
    "registry_snapshot": {"entity_type": "project", "entity_alias": "example-fleet/first-project", "cause": "generate",
                          "scan_id": "scan-1", "payload": {
                              "key": "first-project", "title": "The first project", "repos": [], "tier": "review",
                              "validation_hash": "v1", "declared_hash": "d1", "schema_version": "1.0.0"}},
}


def _raw(family: str, **changes) -> dict:
    """One valid event; a change goes to the payload, or to the envelope where the payload has no such field."""
    raw = {"event_type": family, "event_id": _id("ev", "a"), "emitter": "example-door", "fleet": "example-fleet",
           "source_ref": "example:1", "occurred_at": AT, "payload": copy.deepcopy(PAYLOADS[family])}
    for name, value in changes.items():
        (raw if name in ENVELOPE else raw["payload"])[name] = value
    return raw


ENVELOPE = {"event_id", "emitter", "fleet", "source_ref", "occurred_at", "observed_at", "import_batch", "origin",
            "correlation_id", "causation_id", "trace_id", "schema_version"}


@pytest.fixture
def root(tmp_path):
    return plane_root(tmp_path, initialize=True)


def _dump(root) -> list:
    """Every stored event and identity, so that "nothing changed" means all of it."""
    with ro(root) as conn:
        return [[tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1")] for table in (
            "ingest_ledger", "events", "communications", "work_items", "assignments", "workstreams",
            "metric_samples", "registry_snapshots", "identity_registry")]


def _refused(root, raw: dict) -> str:
    before = _dump(root)
    with pytest.raises(ContractViolation) as refusal:
        emit(root, raw)
    assert _dump(root) == before
    return str(refusal.value)


def test_a_completion_under_the_id_of_a_progress_report_is_refused(root):
    assert emit(root, _raw("task")).status == "committed"
    words = _refused(root, _raw("task", event="completed"))
    assert "idempotency conflict" in words and _id("ev", "a") in words and "differs: event" in words
    assert "completed" not in words and "progress" not in words


CHANGES = [
    ("task", "event", "completed", "event"),
    ("task", "work_item_id", _id("wi", "2"), "work_item_id"),
    ("task", "assignment_id", _id("asg", "2"), "assignment_id"),
    ("task", "assignment_id", None, "assignment_id"),
    ("task", "actor", BETA, "actor"),
    ("task", "summary", "something else", "summary"),
    ("task", "workstream_id", "second-goal", "workstream_id"),
    ("task", "fleet", "second-fleet", "fleet"),
    ("task", "emitter", "second-door", "emitter"),
    ("task", "source_ref", "example:2", "source_ref"),
    ("task", "correlation_id", "second-thread", "correlation_id"),
    ("task", "causation_id", "second-cause", "causation_id"),
    ("communication", "sender", "bot:example-fleet/gamma", "sender"),
    ("communication", "recipient", "bot:second-fleet/beta", "recipient"),
    ("communication", "body", "other words", "body"),
    ("communication", "reply_to_msg_id", _id("msg", "2"), "reply_to_msg_id"),
    ("work_item", "title", "Another title", "title"),
    ("assignment", "assignee", BETA, "assignee"),
    ("assignment", "expected_by", LATER, "expected_by"),
    ("workstream", "owner", BETA, "owner"),
    ("workstream_event", "event", "closed", "event"),
    ("workstream_event", "renewed_until", LATER, "renewed_until"),
    ("metric_sample", "value", 18, "value"),
    ("transmission", "state", "failed", "event"),
    ("transmission", "msg_id", _id("msg", "2"), "msg_id"),
    ("transmission", "attempt_no", 2, "attempt_no"),
    ("declaration", "subject", "second-vault", "subject"),
    ("declaration", "vault_rev", "rev-2", "vault_rev"),
    ("registry_snapshot", "entity_alias", "example-fleet/second-project", "entity"),
    ("registry_snapshot", "payload", {**PAYLOADS["registry_snapshot"]["payload"], "tier": "human"}, "payload_hash"),
    ("system", "event", "bot_stopped", "event"),
    ("system", "subject", BETA, "subject"),
    ("system", "fleet", "second-fleet", "fleet"),
    ("system", "emitter", "second-door", "emitter"),
    ("system", "source_ref", "example:2", "source_ref"),
    ("system", "causation_id", "second-cause", "causation_id"),
]


@pytest.mark.parametrize("family, name, value, named", CHANGES,
                         ids=[f"{change[0]}-{change[1]}-{at}" for at, change in enumerate(CHANGES)])
def test_one_other_field_is_a_conflict_that_names_it_and_no_value(root, family, name, value, named):
    first = _raw(family)
    assert emit(root, first).status == "committed"
    words = _refused(root, _raw(family, **{name: value}))
    assert f"differs: {named}'" in words
    for said in (value, first.get(name, first["payload"].get(name))):
        assert not isinstance(said, str) or said not in words


def test_a_refusal_names_every_field_that_differs(root):
    emit(root, _raw("task"))
    assert "differs: actor, event, summary'" in _refused(
        root, _raw("task", event="completed", actor="bot:example-fleet/nobody-yet", summary="done"))


@pytest.mark.parametrize("family", [family for family in PAYLOADS if family != "registry_snapshot"])
def test_the_same_event_again_is_a_duplicate_whatever_its_times_say(root, family):
    assert emit(root, _raw(family)).status == "committed"
    before = _dump(root)
    again = emit(root, _raw(family, occurred_at=LATER, observed_at=LATER, import_batch="second-try"))
    assert (again.status, again.detail) == ("duplicate", None)
    assert _dump(root) == before


def test_an_older_snapshot_told_again_after_a_newer_one_is_a_duplicate(root):
    """While its state is the newest one, a snapshot is a duplicate before anybody looks at its ID."""
    newer = {**PAYLOADS["registry_snapshot"]["payload"], "tier": "human"}
    assert [emit(root, _raw("registry_snapshot")).status for _ in range(2)] == ["committed", "duplicate"]
    assert emit(root, _raw("registry_snapshot", event_id=_id("ev", "b"), payload=newer)).status == "committed"
    before = _dump(root)
    again = emit(root, _raw("registry_snapshot"))
    assert (again.status, again.detail) == ("duplicate", None)
    assert _dump(root) == before


# -- what nobody can compare --------------------------------------------------

def _capture(root, mode: str) -> None:
    (root / "state" / "plane" / "capture.json").write_text(json.dumps({"*": mode}))


@pytest.mark.parametrize("first, second", [("metadata", "full"), ("full", "metadata")])
def test_a_text_that_one_of_the_two_leaves_out_is_named_and_no_conflict(root, first, second):
    _capture(root, first)
    emit(root, _raw("task"))
    _capture(root, second)
    again = emit(root, _raw("task", summary="something else"))
    assert again.status == "duplicate" and again.detail == "not compared, because only one of the two has it: summary"
    assert "differs: event'" in _refused(root, _raw("task", event="completed"))


@pytest.mark.parametrize("first, second", [("metadata", "full"), ("full", "metadata"), ("metadata", "metadata")])
def test_a_message_without_its_text_is_compared_by_the_hash_it_keeps(root, first, second):
    _capture(root, first)
    emit(root, _raw("communication"))
    _capture(root, second)
    again = emit(root, _raw("communication"))
    assert (again.status, again.detail) == ("duplicate", None)
    assert "differs: body'" in _refused(root, _raw("communication", body="other words"))


def test_a_field_that_an_older_version_never_wrote_is_named_and_no_conflict(root):
    emit(root, _raw("task"))
    conn = connect(db_path(root))
    conn.execute("UPDATE events SET detail = json_remove(detail, '$.workstream_id')")
    conn.commit()
    conn.close()
    again = emit(root, _raw("task"))
    assert again.status == "duplicate"
    assert again.detail == "not compared, because only one of the two has it: workstream_id"


def test_a_pruned_row_is_a_duplicate_that_says_it_was_not_compared(tmp_path):
    root = _root(tmp_path)
    (first,) = _sample(root)
    _backdate_all(root, days_old=40, ledger=True)
    conn = connect(db_path(root))
    assert prune_metric_samples(conn, now=NOW).deleted == 1
    conn.close()
    (again,) = _sample(root, event_id=first.event_id)
    assert (again.status, again.detail) == ("duplicate", "not compared, because the stored row was pruned")


# -- the senders that tell of one occurrence more than once ---------------------

def _boot(started_at: str) -> dict:
    return boot_request({"boot_id": "boot-1", "started_at": started_at, "clock": "confirmed", "ended": "not known"})


def _summary(turns: int) -> dict:
    return _system_event("session_summary", fleet="example-fleet", bot="alpha", sid="session-1", seg=1,
                         occurred_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
                         observed_at=datetime(2026, 3, 1, tzinfo=timezone.utc), data={"turns": turns})


def _key_notice(detail: str) -> dict:
    group = Group("example-key", "EXAMPLE_KEY", "Example key", "the team's file", "fleet", "example", "failing",
                  "refused", detail, None, ("alpha",), ("alpha",))
    since = datetime(2026, 3, 1, tzinfo=timezone.utc)
    (raw,) = key_events("example-fleet", [Notice(REMINDED, group, since, 2, "a reminder")], since)
    return raw


def _compaction(requested_at: str) -> dict:
    key = "compact_requested:11111111-1111-4111-8111-111111111111"
    return fleet_event_request("compact_requested", fleet="example-fleet", subject_kind="actor", subject=ALPHA,
                               source="lifecycle", event_id="ev_" + derive_hex(key), key=key,
                               occurred_at=AT, data={"requested_at": requested_at})


@pytest.fixture
def seconds_pass(monkeypatch):
    """An event that is built without a time gets the clock's. Here a second passes between any two looks at it."""
    looks = itertools.count()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 3, 1, 8, tzinfo=tz) + timedelta(seconds=next(looks))

    monkeypatch.setattr("claudlobby.plane.fleet_events.datetime", Clock)


@pytest.mark.parametrize("tell, first, second", [
    (_boot, AT, LATER), (_summary, 3, 4), (_key_notice, "answered 401", "answered 403"), (_compaction, AT, LATER),
], ids=["the start of a computer", "a session's summary", "a key's reminder", "a compaction asked for"])
def test_one_occurrence_told_again_with_other_details_stays_a_duplicate(root, seconds_pass, tell, first, second):
    assert emit(root, tell(first)).status == "committed"
    before = _dump(root)
    again = emit(root, tell(second))
    assert (again.status, again.detail) == ("duplicate", "the details differ, and the stored ones stay")
    assert _dump(root) == before
    assert emit(root, tell(first)).detail is None


# -- a batch, and the two queues ------------------------------------------------

@pytest.mark.parametrize("event", ["progress", "completed"])
def test_a_new_event_beside_a_stored_id_is_refused_as_before(root, event):
    emit(root, _raw("task"))
    before = _dump(root)
    with pytest.raises(RuntimeError, match="mixed state"):
        emit_batch(root, [_raw("task", event=event), _raw("task", event_id=_id("ev", "b"))])
    assert _dump(root) == before


def _drain(root):
    conn = connect(db_path(root))
    try:
        return drain(root, conn, ensure_host_uid(root / "state"))
    finally:
        conn.close()


def _reasons(root) -> list[str]:
    folder = quarantine_dir(root)
    return [one.read_text() for one in sorted(folder.glob("*.reason"))] if folder.is_dir() else []


def _spooled(root, batches: list) -> None:
    for batch in batches:
        spool_write(root, batch, "database is locked")


def _staged(root, batches: list) -> None:
    for number, batch in enumerate(batches):
        _stage(root / "state" / "plane" / "staged", f"{number}-example.batch", batch)


@pytest.mark.parametrize("put, take", [(_spooled, _drain), (_staged, _replay)], ids=["spool", "staged"])
def test_a_waiting_conflict_is_kept_in_quarantine_and_the_next_one_goes_in(root, put, take):
    emit(root, _raw("task"))
    put(root, [[_raw("task", event="completed")], [_raw("task", event_id=_id("ev", "b"), event="completed")]])
    report = take(root)
    assert report.quarantined == 1 and report.duplicates == 0
    (reason,) = _reasons(root)
    assert _id("ev", "a") in reason and "differs: event" in reason and "completed" not in reason
    with ro(root) as conn:
        assert [tuple(row) for row in conn.execute("SELECT event_id, event FROM events ORDER BY 1")] == [
            (_id("ev", "a"), "progress"), (_id("ev", "b"), "completed")]
    before = _dump(root)
    second = take(root)
    assert second.quarantined == second.duplicates == 0
    assert _dump(root) == before and len(_reasons(root)) == 1


def test_an_import_edited_after_a_spooled_try_is_kept_in_quarantine(root):
    def rows(next_step: str, batch: str) -> list:
        doc = {"workstreams": {"first-goal": {"title": "The first goal", "opened_ts": AT, "next": next_step,
                                              "last_progress_ts": LATER, "owner_bot": "alpha"}}}
        return [{**raw, "schema_version": "1.0.0"} for raw in plan(
            doc, {}, fleet="example-fleet", import_batch=batch).events]

    ends = []
    for step, batch in (("the first step", "batch-1"), ("the first step", "batch-2"), ("an edited step", "batch-3")):
        _spooled(root, [rows(step, batch)])
        report = _drain(root)
        ends.append((report.ingested, report.duplicates, report.quarantined))
    assert ends == [(1, 0, 0), (0, 1, 0), (0, 0, 1)]
    (reason,) = _reasons(root)
    assert "differs: goal" in reason and "differs: next_step" in reason and "edited" not in reason
    with ro(root) as conn:
        assert [row[0] for row in conn.execute("SELECT goal FROM workstreams")] == ["the first step"]


def test_an_id_that_nobody_used_yet_is_stored_as_ever(root):
    assert emit(root, _raw("task", event_id=mint_event_id())).status == "committed"


def test_the_command_refuses_another_event_and_names_what_differs(root):
    """The case as it was reported: progress, then completed, by the command and under one ID."""
    def ask(**changes) -> tuple:
        done = subprocess.run(
            [sys.executable, "-m", "claudlobby", "--root", str(root), "--json", "plane", "emit", "task",
             "--file", "-", "--require-commit"],
            input=json.dumps(_raw("task", **changes)), capture_output=True, text=True)
        return done.returncode, json.loads(done.stdout), done.stdout + done.stderr

    def status(answer: dict) -> str:
        return answer["data"]["outcomes"][0]["status"]

    code, answer, _ = ask()
    assert (code, status(answer)) == (0, "committed")
    code, answer, _ = ask(occurred_at=LATER)
    assert (code, status(answer)) == (0, "duplicate")
    before = _dump(root)
    code, answer, printed = ask(event="completed", summary="all of it")
    assert (code, answer["ok"], answer["error"]["code"]) == (2, False, "invalid_argument")
    assert f"{_id('ev', 'a')} is already stored as another event; differs: event" in answer["error"]["message"]
    assert "completed" not in printed and "all of it" not in printed
    assert _dump(root) == before
