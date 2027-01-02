"""Offline report round trip. Substitute pane I/O, never a receipt or its integrity verdict."""

from contextlib import closing
import json
import sqlite3
from uuid import uuid4

import pytest

from claudlobby import assignment_delivery, message_operations
from claudlobby.message_transport import TransportOutcome
from claudlobby.plane.db import db_file
from claudlobby.plane.ids import derive_session_uid
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_message_write_cli import _assigned, _generated
from tests.test_plane_dispatch_in import _arrival, _env, _hookjson, _run as receive, _wire_proof
from tests.test_plane_events_door import _serving
from tests.test_plane_lookup import _run as lookup
from tests.test_report_retry_uncertain import _run
from tests.test_task_read_cli import active  # noqa: F401


def _session(monkeypatch, root, host, bot, cli, session):
    _generated(monkeypatch, root, host.installation, bot=bot)
    monkeypatch.setenv("CLAUDLOBBY_AGENT_CLI", cli)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session if cli == "claude" else str(uuid4()))
    monkeypatch.setenv("CODEX_SESSION_ID", session if cli == "codex" else str(uuid4()))
    monkeypatch.setenv("CODEX_THREAD_ID", session)


def _connect(monkeypatch, owner, name, transport):
    original = getattr(owner, name)
    monkeypatch.setattr(owner, name, lambda *a, **kw: original(*a, transport=transport, **kw))


@pytest.mark.parametrize("cold,manager_cli,worker_cli", [
    ({"manager": {"expertise": ["orchestration"], "agent_cli": manager},
      "worker": {"expertise": ["testing"], "agent_cli": worker}}, manager, worker)
    for manager in ("claude", "codex") for worker in ("claude", "codex")
], indirect=["cold"])
@pytest.mark.parametrize("alter", [False, True])
def test_manager_receives_only_intact_linked_result(
        active, manager_cli, worker_cli, alter, monkeypatch, capsys, scratch_plane_env):  # noqa: F811
    root, host = active
    lead, worker, retry = str(uuid4()), str(uuid4()), str(uuid4())
    _session(monkeypatch, root, host, "manager", manager_cli, lead)
    _, task, assignment = _assigned(root)
    job = assignment.assignment_id
    sent = []

    def transport(package, destination, *, message_id, body, repeatable, wait_for_turn=False):
        assert repeatable is True
        assert wait_for_turn is (destination.session == "manager" and manager_cli == "codex")
        digest, safe, size = _wire_proof(body)
        bot = destination.session
        sent.append((bot, destination.agent_cli, message_id, safe, digest, size))
        if alter and bot == "manager":
            safe = safe.replace("sample one", "sample two")
        env = _env(root, scratch_plane_env=scratch_plane_env, FLEET_NAME="example", BOT_ID=bot,
                   PLANE_SOCKET=str(socket))
        result = receive(_hookjson(_arrival(safe, message_id), ensure_ascii=True,
                                   codex=destination.agent_cli == "codex"), env)
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
        return TransportOutcome("submitted", digest, size, 0)

    _connect(monkeypatch, assignment_delivery, "deliver", transport)
    _connect(monkeypatch, message_operations, "send_committed_native_attempt", transport)
    with _serving(root, scratch_plane_env) as socket:
        send = ("assignment", "deliver", job, "--text", "Read the sample.", "--request-id", str(uuid4()))
        delivery = _run(capsys, root, *send, expected=0)["data"]
        assert delivery["delivery"] == "received" and delivery["integrity_verdict"] == "delivered"
        duplicate = _run(capsys, root, *send, expected=0)["data"]
        assert duplicate["replayed"] and duplicate["message_id"] == delivery["message_id"]
        assert len(sent) == 1
        _session(monkeypatch, root, host, "worker", worker_cli, worker)
        accept = ("assignment", "accept", job, "--request-id", str(uuid4()))
        assert _run(capsys, root, *accept, expected=0)["data"]["state"] == "active"
        _session(monkeypatch, root, host, "worker", worker_cli, retry)
        assert _run(capsys, root, *accept, expected=0)["data"]["replayed"]
        _session(monkeypatch, root, host, "worker", worker_cli, worker)
        complete = ("assignment", "complete", job, "--summary", "Checked sample one.",
                    "--request-id", str(uuid4()))
        status = 5 if alter else 0
        first = _run(capsys, root, *complete, expected=status)["data"]
        assert first["state"] == "completed" and first["recording"] == "committed"
        assert first["integrity_verdict"] == ("altered" if alter else "delivered")
        assert (first["notification"] == "received") is (not alter)
        _session(monkeypatch, root, host, "worker", worker_cli, retry)
        replay = _run(capsys, root, *complete, expected=status)["data"]
        assert replay["replayed"] and replay["message_id"] == first["message_id"]

    assert [call[:3] for call in sent] == [
        ("worker", worker_cli, delivery["message_id"]), ("manager", manager_cli, first["message_id"])]
    for marker in (task.task_id, job, first["message_id"], "Checked sample one."):
        assert marker in sent[1][3]
    uid = derive_session_uid(worker, worker_cli)
    with closing(sqlite3.connect(db_file(root).as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT event, session_uid FROM events WHERE assignment_id=? "
                            "AND event IN ('accepted','completed') ORDER BY ingest_seq", (job,)).fetchall() == [
            ("accepted", uid), ("completed", uid)]
        assert conn.execute("SELECT message_class, sender_session_uid, msg_id FROM communications "
                            "WHERE assignment_id=? ORDER BY ingest_seq", (job,)).fetchall() == [
            ("task_request", derive_session_uid(lead, manager_cli), delivery["message_id"]),
            ("report", uid, first["message_id"])]
        receipts = conn.execute("SELECT msg_id, detail FROM events WHERE event='received' "
                                "ORDER BY ingest_seq").fetchall()
    assert len(receipts) == len(sent)
    for (msg, detail), (bot, _, expected, _, digest, size) in zip(receipts, sent):
        proof = json.loads(detail)
        assert (msg, proof["destination"], proof["received_bytes"]) == (expected, bot, size)
        assert (proof["received_sha256"] == digest) is (not alter or bot != "manager")

    results = lookup(root, "--session", uid)
    assert results.returncode == 0 and not results.stderr
    assert [row.rsplit(" ", 1)[0] for row in results.stdout.splitlines()] == [
        f"task {task.task_id} {job} accepted",
        # encode_report_facts writes the notice and its transition together, in this order.
        f"message {first['message_id']} bot:example/manager",
        f"task {task.task_id} {job} completed",
    ]
    replayed = lookup(root, "--session", derive_session_uid(retry, worker_cli))
    assert replayed.returncode == 0 and not replayed.stdout and "no task events" in replayed.stderr
