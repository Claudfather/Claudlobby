"""Canonical timer attention through the existing active Task CLI fixture."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import shlex
import sqlite3
from uuid import uuid4

import pytest

from claudlobby import application_tasks, message_operations, operation_context, task_recheck
from claudlobby.__main__ import main
from claudlobby.message_transport import TransportOutcome
from claudlobby.plane import PLANE_SCHEMA_VERSION
from claudlobby.plane.db import db_file
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.ids import mint_msg_id
from claudlobby.plane.view import _fetch_channel
from claudlobby.task_state import TASK_EMITTER
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — active fixture dependencies
from tests.plane_fixtures import ro
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_task_write_cli import _call, active  # noqa: F401 — shared private activated fixture
from tests.test_task_state import (_assignment, _deadline_fact, _read, _task,  # noqa: F401 — reducer rows
                                   conn)


@pytest.fixture(autouse=True)
def no_receipt_to_wait_for(monkeypatch):
    """No bot runs here to confirm anything, so a send only looks once."""
    monkeypatch.setattr(application_tasks, "_RECEIPT_WAIT_S", 0)


def _admit(capsys, root, title):
    return _call(capsys, root, "task", "admit", "--title", title,
                 "--request-id", str(uuid4()))["data"]["task_id"]


def _recheck(capsys, root, request_id=None, *, expected=0, **flags):
    argv = ["task", "recheck", "--max-age-h", str(flags.get("max_age_h", 0)),
            "--request-id", request_id or str(uuid4())]
    if "repeat_h" in flags:
        argv.extend(("--repeat-h", str(flags["repeat_h"])))
    if flags.get("dry_run"):
        argv.append("--dry-run")
    if flags.get("by"):
        argv.extend(("--by", flags["by"]))
    return _call(capsys, root, *argv, expected=expected)


def test_recheck_caps_one_digest_and_debounces_per_canonical_task(active, monkeypatch, capsys):  # noqa: F811
    root, _release = active
    monkeypatch.setattr(operation_context, "_local_operator_alias", lambda: "human:operator")
    sent = []
    strict = message_operations.send_committed_native_attempt

    def send_once(*args, **kwargs):
        def native(*_, **options):
            receipt = args[3]
            assert receipt.stages[0].status == "committed"
            with sqlite3.connect(db_file(root)) as conn:
                expected = 8 if not sent else 1
                assert conn.execute("SELECT COUNT(*) FROM communications WHERE source_ref LIKE ?",
                                    (f"task-recheck:%:{receipt.request_id}",)).fetchone()[0] == expected
            sent.append(options["body"])
            return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
        return strict(*args, transport=native, **kwargs)

    monkeypatch.setattr(message_operations, "send_committed_native_attempt", send_once)
    ids = [_admit(capsys, root, f"Queued {index}") for index in range(9)]
    dry = _recheck(capsys, root, dry_run=True)
    assert dry["data"]["task_ids"] == ids[:8] and dry["data"]["overflow"] == 1
    with sqlite3.connect(db_file(root)) as conn:
        before = conn.execute("SELECT COUNT(*) FROM communications").fetchone()[0]
    first_id = str(uuid4())
    first = _recheck(capsys, root, first_id, expected=5, by="bot:example/worker")
    assert first["data"]["task_ids"] == ids[:8]
    assert first["data"]["bookkeeping_asks"] == 8
    assert first["data"]["bookkeeping_delivery"] == "no_individual_proof"
    assert first["data"]["transport"] == "submitted" and len(sent) == 1
    assert all(task_id in sent[0] for task_id in ids[:8]) and ids[8] not in sent[0]
    with sqlite3.connect(db_file(root)) as conn:
        asks = conn.execute("SELECT msg_id, work_item_id, sender_alias, recipient_alias "
                            "FROM communications WHERE source_ref LIKE ? ORDER BY ingest_seq",
                            (f"task-recheck:%:{first_id}",)).fetchall()
        transmissions = conn.execute("SELECT COUNT(*) FROM events WHERE kind='transmission' "
                                     "AND msg_id IN (SELECT msg_id FROM communications WHERE source_ref LIKE ?)",
                                     (f"task-recheck:%:{first_id}",)).fetchone()[0]
        provenance = conn.execute("SELECT subject_kind, subject_alias FROM events "
                                  "WHERE kind='system' AND event='task_recheck' "
                                  "AND source_ref=?", (f"request:{first_id}",)).fetchone()
        assert conn.execute("SELECT COUNT(*) FROM communications").fetchone()[0] == before + 8
    assert [row[1] for row in asks] == ids[:8]
    assert all(row[2:] == ("human:operator", "bot:example/manager") for row in asks)
    assert transmissions == 1
    assert provenance == ("actor", "bot:example/worker")
    replay = _recheck(capsys, root, first_id, expected=5, by="bot:example/worker")
    assert replay["data"]["replayed"] is True
    assert replay["data"]["task_ids"] == ids[:8] and len(sent) == 1
    second = _recheck(capsys, root, expected=5)
    assert second["data"]["task_ids"] == ids[8:]
    assert second["data"]["held"] == 8 and len(sent) == 2


@pytest.mark.parametrize(("outcome", "state"), [
    (TransportOutcome("failed"), "not_sent"),
    (TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0), "sent"),
    (TransportOutcome("unknown"), "unknown"),
])
def test_the_room_carries_whether_each_task_s_ask_was_sent(active, monkeypatch, capsys, outcome, state):  # noqa: F811
    """One digest is sent for all its tasks, so its result is every task's (#3596)."""
    root, _release = active
    monkeypatch.setattr(operation_context, "_local_operator_alias", lambda: "human:operator")
    strict = message_operations.send_committed_native_attempt
    monkeypatch.setattr(message_operations, "send_committed_native_attempt",
                        lambda *args, **kwargs: strict(*args, transport=lambda *_, **__: outcome, **kwargs))
    ids = [_admit(capsys, root, f"Queued {index}") for index in range(3)]
    _recheck(capsys, root, expected=5)

    def asks(limit):
        with ro(root) as conn:
            threads = _fetch_channel(conn, {}, limit, "example")["threads"]
        return {m["work_item_id"]: m.get("recheck") for thread in threads for m in thread["messages"]}

    assert asks(120) == dict.fromkeys(ids, {"state": state})
    # The newest ask alone in the room's window, its digest's own message outside it.
    assert asks(1) == {ids[-1]: {"state": state}}


def test_a_task_message_that_opens_like_a_recheck_carries_no_recheck_state(active):  # noqa: F811
    """An assignment's message has the same emitter and free text; only a recheck asks (command type `query`)."""
    root, _release = active
    bodies = [f"{task_recheck.DIGEST_OPENING}read this", f"{task_recheck.BOOKKEEPING_OPENING}msg_{'1' * 32}: read this"]
    emit_batch(root, [{"event_type": "communication", "schema_version": PLANE_SCHEMA_VERSION, "emitter": TASK_EMITTER,
                       "fleet": "example", "source_ref": f"request:{index}", "occurred_at": "2026-01-01T00:00:00Z",
                       "payload": {"msg_id": mint_msg_id(), "sender": "bot:example/manager",
                                   "recipient": "bot:example/worker", "recipient_raw": "worker",
                                   "message_class": "task_request", "command_type": "task", "body": body}}
                      for index, body in enumerate(bodies)], require_commit=True)
    with ro(root) as conn:
        threads = _fetch_channel(conn, {}, 120, "example")["threads"]
    assert {m["body"]: m.get("recheck") for thread in threads for m in thread["messages"]} == dict.fromkeys(bodies)


def test_known_failure_retries_next_tick_and_empty_uuid_stays_empty(active, monkeypatch, capsys):  # noqa: F811
    root, _release = active
    monkeypatch.setattr(operation_context, "_local_operator_alias", lambda: "human:operator")
    calls = []
    strict = message_operations.send_committed_native_attempt

    def send_once(*args, **kwargs):
        def native(*_, **options):
            calls.append(options["body"])
            return TransportOutcome("failed") if len(calls) == 1 else TransportOutcome(
                "submitted", "sha256:" + "b" * 64, 80, 0)
        return strict(*args, transport=native, **kwargs)

    monkeypatch.setattr(message_operations, "send_committed_native_attempt", send_once)
    with sqlite3.connect(db_file(root)) as conn:
        actors_before = conn.execute("SELECT COUNT(*) FROM identity_registry WHERE kind='actor'").fetchone()[0]
    preview = _recheck(capsys, root, dry_run=True)
    assert preview["data"]["task_ids"] == []
    with sqlite3.connect(db_file(root)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM identity_registry WHERE kind='actor'").fetchone()[0] == actors_before
    empty_id = str(uuid4())
    empty = _recheck(capsys, root, empty_id)
    assert empty["data"]["task_ids"] == [] and empty["data"]["recording"] == "committed"
    assert empty["data"]["request_persisted"] is True
    assert empty["data"]["notification"] == "not_requested"
    with sqlite3.connect(db_file(root)) as conn:
        noop = conn.execute("SELECT subject_kind, subject_alias FROM events "
                            "WHERE kind='system' AND event='task_recheck_noop' "
                            "AND source_ref=?", (f"request:{empty_id}",)).fetchone()
    assert noop == ("actor", "human:operator")
    task_id = _admit(capsys, root, "Queue for manager")
    empty_replay = _recheck(capsys, root, empty_id)
    assert empty_replay["data"]["replayed"] is True and empty_replay["data"]["task_ids"] == []
    assert empty_replay["data"]["selection_notes"] is None
    first = _recheck(capsys, root, expected=5)
    assert first["data"]["task_ids"] == [task_id]
    assert first["data"]["transport"] == "failed" and len(calls) == 1
    again = _recheck(capsys, root, expected=5)
    assert again["data"]["task_ids"] == [task_id] and len(calls) == 2
    held = _recheck(capsys, root)
    assert held["data"]["task_ids"] == [] and held["data"]["held"] == 1
    assert len(calls) == 2
    assert main(["--root", str(root), "task", "recheck", "--max-age-h", "0",
                 "--dry-run", "--request-id", str(uuid4())]) == 0
    plain = capsys.readouterr().out
    assert "no task is due" not in plain
    assert "1 task(s) held" in plain and "24h repeat window" in plain
    assert "wait" in plain and len(calls) == 2


def test_private_timer_off_switch_skips_before_request_or_identity(active, monkeypatch, capsys):  # noqa: F811
    root, _release = active
    monkeypatch.setenv("TASK_RECHECK_ENABLED", "0")
    with sqlite3.connect(db_file(root)) as conn:
        before = conn.execute("SELECT COUNT(*) FROM identity_registry").fetchone()[0]
    assert main(["--root", str(root), "_task-recheck-tick", "example"]) == 0
    assert "TASK_RECHECK_ENABLED=0" in capsys.readouterr().out
    with sqlite3.connect(db_file(root)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM identity_registry").fetchone()[0] == before


def test_uncertain_digest_holds_new_uuid_and_escalated_work_is_waiting(active, monkeypatch, capsys):  # noqa: F811
    root, _release = active
    monkeypatch.setattr(operation_context, "_local_operator_alias", lambda: "human:operator")
    calls = []
    strict = message_operations.send_committed_native_attempt

    def send_once(*args, **kwargs):
        def native(*_, **options):
            calls.append(options["body"])
            return TransportOutcome("unknown")
        return strict(*args, transport=native, **kwargs)

    monkeypatch.setattr(message_operations, "send_committed_native_attempt", send_once)
    due = _admit(capsys, root, "Needs review")
    waiting = _admit(capsys, root, "Waiting on human")
    _call(capsys, root, "task", "escalate", waiting, "--question", "Choose scope",
          "--request-id", str(uuid4()))
    first = _recheck(capsys, root, expected=5)
    assert first["data"]["task_ids"] == [due] and first["data"]["waiting"] == 1
    assert first["data"]["transport"] == "unknown" and len(calls) == 1
    held = _recheck(capsys, root)
    assert held["data"]["task_ids"] == [] and held["data"]["uncertain"] == 1
    assert held["data"]["uncertain_request_ids"] == [first["request_id"]]
    assert held["data"]["waiting"] == 1 and len(calls) == 1
    assert any(first["request_id"] in note for note in held["data"]["selection_notes"])
    with sqlite3.connect(db_file(root)) as conn:
        before = conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0]
    assert main(["--root", str(root), "task", "recheck", "--max-age-h", "0",
                 "--dry-run", "--request-id", str(uuid4())]) == 0
    plain = capsys.readouterr().out
    assert "no task is due" not in plain
    assert "1 task(s) held for uncertain prior delivery" in plain
    assert first["request_id"] in plain and "request show" in plain
    assert "1 escalated task(s) waiting on a human" in plain
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(root))
    for scope in ([], ["--root", str(root)], ["--fleet", "example"], ["--root", str(root), "--fleet", "example"]):
        ask = [*scope, "task", "recheck", "--max-age-h", "0", "--dry-run", "--request-id", str(uuid4())]
        cli = shlex.join(["claudlobby", *scope])
        hint = f"inspect {cli} fleet inbox, then {cli} task question show EVENT_ID"
        assert main(ask) == 0
        assert f"waiting on a human; {hint}\n" in capsys.readouterr().out
        assert main(["--json", *ask]) == 0
        assert json.loads(capsys.readouterr().out)["data"]["selection_notes"][-1].endswith(hint)
    assert len(calls) == 1
    with sqlite3.connect(db_file(root)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0] == before


@pytest.mark.parametrize("arrived", [True, False], ids=["with its receipt", "without one"])
def test_a_digest_nobody_saw_go_in_is_judged_by_its_receipt(active, monkeypatch, capsys, arrived):  # noqa: F811
    """With the manager's receipt it counts as sent, and its tasks come up again after the repeat window. Without one
    they stay out."""
    root, _release = active
    monkeypatch.setattr(operation_context, "_local_operator_alias", lambda: "human:operator")
    strict, wire, sent = message_operations.send_committed_native_attempt, "sha256:" + "a" * 64, []

    def send(*args, **kwargs):
        def native(*_, **options):
            sent.append(options["body"])
            return TransportOutcome("unknown", wire, 99, 0)
        return strict(*args, transport=native, **kwargs)

    monkeypatch.setattr(message_operations, "send_committed_native_attempt", send)
    due = _admit(capsys, root, "Needs review")
    first = _recheck(capsys, root, expected=5)["data"]
    assert first["task_ids"] == [due] and first["transport"] == "unknown" and len(sent) == 1
    if arrived:
        emit_batch(root, [{"event_type": "transmission", "emitter": "t", "fleet": "example", "payload": {
            "msg_id": first["message_id"], "attempt_no": 1, "carrier": "tmux", "destination": "manager",
            "state": "received", "received_bytes": 99, "received_sha256": wire}}])
    inside = _recheck(capsys, root)["data"]
    assert (inside["task_ids"], inside["held"], inside["uncertain"]) == ([], int(arrived), int(not arrived))
    later = _recheck(capsys, root, expected=5 if arrived else 0, repeat_h=0)["data"]
    assert (later["task_ids"], later["uncertain"], len(sent)) == (([due], 0, 2) if arrived else ([], 1, 1))


def test_a_persons_deadline_less_assignment_is_a_standing_goal(active, monkeypatch, capsys):  # noqa: F811
    # #2011 on the canonical reducer: a person's promise decides. With no
    # deadline their assignment is a disclosed standing goal, never re-asked on
    # age; past its deadline it is due and named to the current fleet manager
    # (the only recheck route; the assigner is never looked up as a pane).
    root, _release = active
    monkeypatch.setattr(operation_context, "_local_operator_alias", lambda: "human:operator")
    goal = _admit(capsys, root, "Standing goal")
    _call(capsys, root, "task", "assign", goal, "--bot", "worker", "--expected-by", "none",
          "--request-id", str(uuid4()))
    late = _admit(capsys, root, "Person deadline passed")
    _call(capsys, root, "task", "assign", late, "--bot", "worker", "--expected-by",
          (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
          "--request-id", str(uuid4()))
    by_bot = _admit(capsys, root, "Manager open-ended work")
    _call(capsys, root, "task", "assign", by_bot, "--bot", "worker", "--expected-by", "none",
          "--by", "bot:example/manager", "--request-id", str(uuid4()))
    preview = _recheck(capsys, root, dry_run=True)
    assert preview["data"]["task_ids"] == [late, by_bot]
    assert preview["data"]["standing_task_ids"] == [goal]
    assert goal not in preview["data"]["digest"]

    calls = []
    strict = message_operations.send_committed_native_attempt

    def send_once(*args, **kwargs):
        def native(*_, **options):
            calls.append(options["body"])
            return TransportOutcome("submitted", "sha256:" + "c" * 64, 99, 0)
        return strict(*args, transport=native, **kwargs)

    monkeypatch.setattr(message_operations, "send_committed_native_attempt", send_once)
    result = _recheck(capsys, root, expected=5)
    assert result["data"]["task_ids"] == [late, by_bot]
    assert result["data"]["standing_task_ids"] == [goal]
    assert len(calls) == 1 and goal not in calls[0]
    with sqlite3.connect(db_file(root)) as conn:
        targets = conn.execute("SELECT DISTINCT recipient_alias FROM communications "
                               "WHERE source_ref LIKE 'task-recheck:%'").fetchall()
    assert targets == [("bot:example/manager",)]


def test_a_moved_deadline_restarts_the_age_clock_as_a_reassign_did(conn):  # noqa: F811
    """#2469: once a manager moves a bot's assignment to an open-ended deadline,
    its age counts from the move, as a same-worker reassign's new assignment
    counted from its own dispatch, and not from the original dispatch."""
    from claudlobby.task_recheck import _due

    _task(conn, "wi_wait")
    _assignment(conn, "asg_wait", "wi_wait")            # dispatched 2026-09-01T00:00Z
    _deadline_fact(conn, "wi_wait", "asg_wait", None, "2026-09-02T23:00:00Z")
    task = _read(conn, "wi_wait")
    noon = datetime(2026, 9, 3, 12, tzinfo=timezone.utc)   # 60 h after dispatch, 13 h after the move
    assert not _due(task, noon, 48 * 3600)
    assert _due(task, noon + timedelta(hours=36), 48 * 3600)



def test_git_recheck_preview_and_uncertain_original_request_are_not_retargeted(active, monkeypatch, capsys):
    import json
    from claudlobby import active_config
    from tests.test_task_permissions import _git_cli
    from claudlobby.request_queries import read_request
    root, package, snapshot = _git_cli(active, monkeypatch)
    task_id = _admit(capsys, root, 'Synthetic Git recheck')
    preview = _recheck(capsys, root, dry_run=True)
    assert preview['release_id'] is None and preview['data']['task_ids'] == [task_id]
    assert preview['data']['config_fingerprint'] == snapshot['fingerprint']
    calls = []
    strict = message_operations.send_committed_native_attempt
    def send_once(*args, **kwargs):
        def native(*_args, **options):
            calls.append(options['body'])
            return TransportOutcome('submitted', 'sha256:' + 'a' * 64, 99, 0)
        return strict(*args, transport=native, **kwargs)
    monkeypatch.setattr(message_operations, 'send_committed_native_attempt', send_once)
    monkeypatch.setattr(message_operations, 'read_recipient_box', lambda *a, **k: None)
    request_id = str(uuid4())
    first = _recheck(capsys, root, request_id, expected=5)
    assert first['data']['source_revision'] == snapshot['revision'] and len(calls) == 1
    from claudlobby.activation_identity import read_current_identity_bindings
    fleet_uid = read_current_identity_bindings(root, 'example', package=package)['fleet_uid']
    original = read_request(root, fleet_uid, request_id)
    assert original.route.release_id is None and original.route.config_fingerprint == snapshot['fingerprint']
    again = _recheck(capsys, root, request_id, expected=5)
    assert again['data']['replayed'] and len(calls) == 1
    changed = json.loads(json.dumps(snapshot))
    changed['fleets']['example']['fleet'] += '\n# New effective input\n'
    changed['fingerprint'] = active_config._fingerprint(changed)
    active_config.publish_current_config(changed, installation=package.installation,
                                         expected_previous=snapshot['fingerprint'])
    # Provenance changes do not replace the original same-party native request.
    # Its notification still reads as submitted and unverified, and cannot license a resend.
    recovered = _recheck(capsys, root, request_id, expected=5)
    assert recovered['error']['code'] == 'notification_failed'
    assert recovered['data']['replayed'] and recovered['data']['notification'] == 'submitted'
    assert read_request(root, fleet_uid, request_id) == original and len(calls) == 1


def test_git_recheck_refuses_route_from_another_config_before_recording(active, monkeypatch, capsys):
    from dataclasses import replace
    from claudlobby import message_context
    from tests.test_task_permissions import _git_cli
    root, package, snapshot = _git_cli(active, monkeypatch)
    _admit(capsys, root, 'Synthetic route mismatch')
    calls = []
    monkeypatch.setattr(message_operations, 'send_committed_native_attempt', lambda *a, **k: calls.append(1))
    resolve = message_context.resolve_message_route
    monkeypatch.setattr(message_context, 'resolve_message_route',
                        lambda *a, **k: replace(resolve(*a, **k), config_fingerprint='f' * 64))
    request_id = str(uuid4())
    _recheck(capsys, root, request_id, expected=4)
    assert not calls and not list((root / 'state/requests').rglob(request_id + '.json'))


def test_a_digest_starts_with_the_opening_a_screen_knows_it_by():
    """The website shows a recheck as an event line by these openings, so their spelling is fixed here."""
    assert task_recheck.DIGEST_OPENING == "[Claudlobby task recheck] "
    assert task_recheck.BOOKKEEPING_OPENING == "Bookkeeping ask in digest "
    body = task_recheck.digest(task_recheck.RecheckSelection((), 0, 0, 0, 0, ()), fleet="f",
                               manager="lead", max_age_h=24, by="human:owner")
    assert body.startswith(task_recheck.DIGEST_OPENING)
