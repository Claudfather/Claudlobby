"""`message show` tells a message's sender and the operator the request it was sent with."""

import json
import sqlite3
from dataclasses import replace
from uuid import uuid4

import pytest

from claudlobby import application_messages, message_queries as q
from claudlobby.__main__ import main
from claudlobby.plane.db import db_file
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — short private committed runtime root
from tests.test_message_queries import ACTORS, FLEETS, HOST, communication, estate, insert, mid  # noqa: F401
from tests.test_message_read_cli import _communication
from tests.test_message_write_cli import _generated, _human, _native
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_task_read_cli import active  # noqa: F401 — active private Plane fixture


@pytest.fixture(autouse=True)
def no_receipt_to_wait_for(monkeypatch):
    """No bot runs here to confirm anything, so a send only looks once."""
    monkeypatch.setattr(application_messages, "_RECEIPT_WAIT_S", 0)


def _sent(capsys, root, *argv):
    """Run one send; no receiver answers, so it ends as delivery_unknown."""
    request_id = str(uuid4())
    assert main(["--root", str(root), "--json", *argv, "--request-id", request_id]) == 5
    return json.loads(capsys.readouterr().out)["data"]["message_id"], request_id


def _show(capsys, root, message_id):
    assert main(["--root", str(root), "--json", "message", "show", message_id]) == 0
    return json.loads(capsys.readouterr().out)["data"]["message"]


def _lines(capsys, root, message_id):
    assert main(["--root", str(root), "message", "show", message_id]) == 0
    return capsys.readouterr().out.splitlines()


def test_a_send_s_request_is_told_to_its_sender_and_the_operator_only(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    _generated(monkeypatch, root, host.installation)
    _native(monkeypatch, [])
    message_id, request_id = _sent(capsys, root, "message", "send", "--to", "worker", "--text", "Invented note")

    assert _show(capsys, root, message_id)["request_id"] == request_id
    assert _lines(capsys, root, message_id)[1] == f"request {request_id}"

    _generated(monkeypatch, root, host.installation, bot="worker")  # the recipient
    assert "request_id" not in _show(capsys, root, message_id)
    lines = _lines(capsys, root, message_id)
    assert request_id not in "\n".join(lines)
    assert not any(line.startswith("request ") for line in lines)

    _human(monkeypatch, host.installation)
    own, own_request = _sent(capsys, root, "message", "send", "--to", "worker", "--text", "Invented question")
    assert _show(capsys, root, own)["request_id"] == own_request
    assert _show(capsys, root, message_id)["request_id"] == request_id
    assert _lines(capsys, root, message_id)[1] == f"request {request_id}"


def test_a_report_notice_s_request_is_read_from_its_send_attempt(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    _generated(monkeypatch, root, host.installation, bot="worker")
    _native(monkeypatch, [], operation="send_unlinked_report")
    message_id, request_id = _sent(capsys, root, "fleet", "reports", "submit", "--status", "completed",
                                   "--summary", "Invented result")
    with sqlite3.connect(db_file(root)) as conn:  # the message's own row names the report, not the request
        row = conn.execute("SELECT source_ref FROM communications WHERE msg_id=?", (message_id,)).fetchone()
    assert row == (f"report:{message_id}",)

    assert _show(capsys, root, message_id)["request_id"] == request_id
    assert _lines(capsys, root, message_id)[1] == f"request {request_id}"

    _generated(monkeypatch, root, host.installation)  # the manager received it
    assert "request_id" not in _show(capsys, root, message_id)


def test_no_recorded_request_is_null_and_its_line_stays_above_the_body(active, monkeypatch, capsys):  # noqa: F811
    root, _host = active
    message_id = _communication(root, 7, sender="bot:example/manager", recipient="bot:example/worker",
                                privacy="full")
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(root))
    monkeypatch.setenv("FLEET_NAME", "example")
    monkeypatch.setenv("BOT_ID", "manager")

    message = _show(capsys, root, message_id)
    assert "request_id" in message and message["request_id"] is None
    assert _lines(capsys, root, message_id)[1:] == ["request -", "private message body"]


@pytest.mark.parametrize("source_ref", [
    None, "request:not-a-uuid", "task-recheck:invented", "report:" + "msg_" + "0" * 31 + "1"],
    ids=["none", "no-uuid", "digest", "report-never-sent"])
def test_a_reference_that_names_no_request_reads_null(estate, source_ref):  # noqa: F811
    ctx, conn = estate
    ident = communication(conn, **({"source_ref": source_ref} if source_ref else {}))
    message, told = q.show_message_and_request(ctx, ident)
    assert message.message_id == ident and told == {"request_id": None}


def test_only_the_request_of_a_send_attempt_on_this_host_names_a_report_notice(estate):  # noqa: F811
    ctx, conn = estate
    request_id = str(uuid4())
    ident = communication(conn, message_class="report", source_ref="report:" + mid(1))
    attempt = dict(kind="transmission", msg_id=ident, carrier="tmux", attempt_no=1, detail="{}")
    insert(conn, "events", event="received", source_ref="received:invented", **attempt)
    insert(conn, "events", event="pane_submitted", source_ref="request:" + str(uuid4()),
           host_uid="host_" + "f" * 32, **attempt)
    assert q.show_message_and_request(ctx, ident)[1] == {"request_id": None}
    insert(conn, "events", event="pane_submitted", source_ref="request:" + request_id, **attempt)
    assert q.show_message_and_request(ctx, ident)[1] == {"request_id": request_id}
    receiver = replace(ctx, caller=ACTORS["bot:b/worker"], caller_fleet_uid=FLEETS["b"])
    assert q.show_message_and_request(receiver, ident)[1] == {}


def test_a_report_notice_s_attempt_is_sought_by_the_message_index(estate):  # noqa: F811
    _, conn = estate
    plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + q.REPORT_ATTEMPT_SQL, (mid(1), HOST)))
    assert "SEARCH events USING INDEX idx_events_msg" in plan
