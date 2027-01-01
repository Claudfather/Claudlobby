"""First public ordinary send through a private active fleet and real Plane."""

import builtins
from dataclasses import replace
import json
import os
import sqlite3
import subprocess
from uuid import uuid4

import pytest

from claudlobby import (application_messages, application_tasks, assignment_delivery, context, handover_history,
                        message_operations, message_transport, operation_context, task_operations)
from claudlobby.__main__ import main
from claudlobby.message_queries import MessageIdentity, ReceiptObservation
from claudlobby.message_transport import TransportOutcome
from claudlobby.plane.db import db_file
from claudlobby.plane.ids import derive_session_uid, mint_msg_id
from claudlobby.plane.registries import cap_for
from claudlobby.recording_alerts import ChannelOutcome, RecordingAlertOutcome
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — short private committed runtime root
from tests.test_task_read_cli import active  # noqa: F401 — active private Plane fixture


@pytest.fixture(autouse=True)
def no_receipt_to_wait_for(monkeypatch):
    """No bot runs here to confirm anything, so a send only looks once."""
    monkeypatch.setattr(application_messages, "_RECEIPT_WAIT_S", 0)


def _generated(monkeypatch, root, installation, *, bot="manager"):
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(root))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(installation.directory))
    monkeypatch.setenv("FLEET_ROOT", str(root))
    monkeypatch.setenv("BOT_DIR", str(root / f"runtime/bots/{bot}"))
    monkeypatch.setenv("FLEET_NAME", "example")
    monkeypatch.setenv("BOT_ID", bot)
    monkeypatch.delenv("CLAUDLOBBY_RELEASE_ID", raising=False)
    monkeypatch.setattr(context, "selected_cli", lambda **_: installation.cli)


def _human(monkeypatch, installation):
    for key in ("CLAUDLOBBY_ROOT", "FLEET_ROOT", "BOT_DIR", "FLEET_NAME", "CLAUDLOBBY_FLEET",
                "BOT_ID", "BOT_NAME", "CLAUDLOBBY_RELEASE_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(context, "selected_cli", lambda **_: installation.cli)
    monkeypatch.setattr(operation_context, "_local_operator_alias", lambda: "human:operator")


def _call(capsys, root, *args, expected):
    assert main(["--root", str(root), "--json", "message", "send", *args]) == expected
    output = json.loads(capsys.readouterr().out)
    assert output["command"] == "message.send" and output["schema_version"] == 1
    assert output["ok"] is (expected == 0)
    return output


def _reply_call(capsys, root, *args, expected):
    assert main(["--root", str(root), "--json", "message", "reply", *args]) == expected
    output = json.loads(capsys.readouterr().out)
    assert output["command"] == "message.reply" and output["schema_version"] == 1
    assert output["ok"] is (expected == 0)
    return output


def _delivery_call(capsys, root, *args, expected):
    assert main(["--root", str(root), "--json", "assignment", "deliver", *args]) == expected
    output = json.loads(capsys.readouterr().out)
    assert output["command"] == "assignment.deliver" and output["schema_version"] == 1
    assert output["ok"] is (expected == 0)
    return output


def _assigned(root):
    from claudlobby.operation_context import bind_task_context, resolve_operation_scope
    selected, origin = resolve_operation_scope(root=root)
    ctx = bind_task_context(selected, origin=origin)
    task = task_operations.admit(ctx, str(uuid4()), title="Private CLI delivery")
    assigned = task_operations.assign(ctx, str(uuid4()), task.task_id, bot_id="worker")
    return ctx, task, assigned


def _native(monkeypatch, calls, *, operation="send_message", telegram="unconfigured"):
    real = getattr(message_operations, operation)
    def wrapped(*args, **kwargs):
        def transport(*_, **native):
            calls.append(native["body"])
            return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
        return real(*args, transport=transport,
                    notify=lambda *a, **k: RecordingAlertOutcome(
                        ChannelOutcome("submitted", True), ChannelOutcome(telegram, True)),
                    clear=lambda *a, **k: None, **kwargs)
    monkeypatch.setattr(message_operations, operation, wrapped)


def _facts(root):
    with sqlite3.connect(db_file(root)) as conn:
        return (conn.execute("SELECT count(*) FROM communications").fetchone()[0],
                conn.execute("SELECT count(*) FROM events WHERE kind='transmission'").fetchone()[0])


def test_send_is_submitted_once_and_replay_waits_for_final_integrity(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    from claudlobby import message_context
    from tests.test_message_transport import _private_recipient, _read_submissions

    with _private_recipient("cli-send") as (_, _, log, private, _):
        # The real command and Plane use a private tmux input box in place of the worker.
        original = message_context._transport

        def recipient(ctx, bot):
            destination = original(ctx, bot)
            return replace(destination, socket=private.socket, tmux_tmpdir=private.tmux_tmpdir)

        monkeypatch.setattr(message_context, "_transport", recipient)
        request_id = str(uuid4())
        argv = ("--to", "worker", "--text", "Private SECRET message", "--request-id", request_id)
        first = _call(capsys, root, *argv, expected=5)
        assert first["release_id"] is None
        assert first["error"]["code"] == "delivery_unknown"
        assert first["data"]["recording"] == "committed"
        assert first["data"]["transport"] == first["data"]["delivery"] == "submitted"
        assert first["data"]["request_persisted"] and not first["data"]["replayed"]
        assert _facts(root) == (1, 1)
        assert "Private SECRET message" not in json.dumps(first)
        receipt_file = next((root / "state/requests").glob(f"*/{request_id}.json"))
        assert b"Private SECRET message" not in receipt_file.read_bytes()

        replay = _call(capsys, root, *argv, expected=5)
        assert replay["data"]["message_id"] == first["data"]["message_id"]
        assert replay["data"]["replayed"] and _facts(root) == (1, 1)
        text = _read_submissions(log).decode()
        assert text.count("Private SECRET message") == 1
        assert text.endswith(f"⟦plane:{first['data']['message_id']}⟧\n") and len(text.splitlines()) == 1


def test_final_receipt_is_required_for_success_and_mismatch_fails(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    calls = []
    _native(monkeypatch, calls)
    from claudlobby import message_queries
    def observation(ctx, message_id, *, destination, wait):
        assert destination == "bot:example/worker" and 0 <= wait <= 60
        sender = MessageIdentity(ctx.caller.uid, ctx.caller.alias, ctx.caller_fleet_uid)
        peer = ctx.bots["worker"]
        recipient = MessageIdentity(peer.uid, peer.alias, ctx.fleet_uid)
        verdict = observation.verdict
        return ReceiptObservation(message_id, str(root), sender, recipient, "received",
                                  verdict, 0 if verdict == "delivered" else 10,
                                  None if verdict == "delivered" else "receipt_mismatch", None)
    monkeypatch.setattr(message_queries, "receipt", observation)
    observation.verdict = "delivered"
    good = _call(capsys, root, "--to", "worker", "--text", "Private body",
                 "--request-id", str(uuid4()), expected=0)
    assert good["data"]["delivery"] == "received"
    assert good["data"]["transport"] == "submitted"
    observation.verdict = "altered"
    bad = _call(capsys, root, "--to", "worker", "--text", "Other private body",
                "--request-id", str(uuid4()), expected=5)
    assert bad["error"]["code"] == "delivery_failed"
    assert bad["data"]["delivery"] == "failed" and len(calls) == 2


def test_recording_outage_keeps_submitted_effect_and_alert_truth(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    calls = []
    _native(monkeypatch, calls)
    original = message_operations.emit_batch
    def recorder(root_path, raws, **kwargs):
        if raws[0]["event_type"] == "communication":
            raise sqlite3.OperationalError("private recorder outage")
        return original(root_path, raws, **kwargs)
    monkeypatch.setattr(message_operations, "emit_batch", recorder)
    request_id = str(uuid4())
    output = _call(capsys, root, "--to", "worker", "--text", "Private O1 body",
                   "--request-id", request_id, expected=11)
    assert output["error"]["code"] == "recording_degraded"
    assert output["error"]["retryable"] is False
    assert output["data"]["recording"] == "unrecorded"
    assert output["data"]["transport"] == "submitted"
    assert output["data"]["alert"]["manager"]["status"] == "submitted"
    assert len(calls) == 1 and "Recording degraded" in calls[0]
    assert "Private O1 body" not in json.dumps(output)
    assert request_id in output["error"]["hint"]
    assert main(["--root", str(root), "message", "send", "--to", "worker",
                 "--text", "Private O1 body", "--request-id", request_id]) == 11
    error = capsys.readouterr().err
    assert output["data"]["message_id"] in error and request_id in error
    assert "recording unrecorded" in error and "delivery submitted" in error
    assert "manager=submitted" in error and "do not automatically resend" in error
    assert "Private O1 body" not in error and len(calls) == 1


def test_unread_tiers_fail_only_a_telegram_alert_with_no_target(active, monkeypatch, capsys):
    """The escalation target comes from the active fleet.yaml, so an alert can
    reach Telegram while the .env tiers are unreadable, and it stays reported as
    sent (#2234). Only an alert with no target fails for the unread tiers."""
    root, host = active
    _generated(monkeypatch, root, host.installation)
    from claudlobby import application_messages as message_write
    monkeypatch.setattr(message_write, "_alert_tiers", lambda route: ({}, False))
    original = message_operations.emit_batch
    def recorder(root_path, raws, **kwargs):
        if raws[0]["event_type"] == "communication":
            raise sqlite3.OperationalError("private recorder outage")
        return original(root_path, raws, **kwargs)
    monkeypatch.setattr(message_operations, "emit_batch", recorder)
    for telegram, reported in (("carrier_accepted", ("carrier_accepted", None)),
                               ("unconfigured", ("failed", "selected_tiers_unavailable"))):
        with monkeypatch.context() as patch:
            _native(patch, [], telegram=telegram)
            output = _call(capsys, root, "--to", "worker", "--text", "Private body",
                           "--request-id", str(uuid4()), expected=11)
        alert = output["data"]["alert"]["telegram"]
        assert (alert["status"], alert["reason"]) == reported


def test_busy_send_request_is_retryable_with_same_uuid(active, monkeypatch, capsys):
    from claudlobby.request_receipts import ReceiptBusy
    root, host = active
    _generated(monkeypatch, root, host.installation)
    request_id = str(uuid4())

    def busy(*args, **kwargs):
        raise ReceiptBusy("request lock held")

    monkeypatch.setattr(message_operations, "send_message", busy)
    result = _call(capsys, root, "--to", "worker", "--text", "private",
                   "--request-id", request_id, expected=4)
    assert result["error"]["retryable"] and request_id in result["error"]["hint"]
    assert _facts(root) == (0, 0)


def _compacting(monkeypatch):
    """Every recipient compacts while ``lease`` holds a number. The real send runs, on a clock of its
    own, and ``typed`` is what it put into a pane."""
    now, lease, typed = [0.0], [300.0], []
    monkeypatch.setattr(application_tasks, "_RECEIPT_WAIT_S", 0)
    monkeypatch.setattr(message_transport, "_clock", lambda: now[0])
    monkeypatch.setattr(message_transport, "_sleep", lambda seconds: now.append(now.pop() + seconds))
    monkeypatch.setattr(message_transport, "compaction_lease", lambda *_: lease[0])

    def run(command, *, input, **_):
        if len(command) == 8 and command[5].endswith("/pane_send.py"):
            typed.append(input)
            answer = b"transport-v1\tinvoked\ntransport-v1\tresult\t0\tsha256:" + b"a" * 64 + b"\t99\n"
        else:  # a look at the pane: a turn runs in it, the compaction or the next one, and its box is empty
            answer = b"esc to interrupt\n> \n"
        return subprocess.CompletedProcess(command, 0, answer, b"")
    monkeypatch.setattr(message_transport, "_run", run)
    return lease, typed


@pytest.mark.parametrize("command", ["message.send", "fleet.reports.submit", "assignment.deliver",
                                     "assignment.progress"])
def test_a_compaction_refuses_a_send_and_the_same_request_goes_in_later(active, monkeypatch, capsys, command):
    """#3041. Text typed into a compacting pane can sit in its box long after, and shuts every other
    message out. So nothing is typed, and the answer says why and what to do. The later run is the
    first to type, so it goes into a busy pane, as any first send does."""
    root, host = active
    _generated(monkeypatch, root, host.installation)
    assigned = _assigned(root)[2].assignment_id
    argv = {"message.send": ("--to", "worker", "--text", "Hello"),
            "fleet.reports.submit": ("--status", "progress", "--summary", "Half done"),
            "assignment.deliver": (assigned, "--text", "Hello"),
            "assignment.progress": (assigned, "--summary", "Half done")}[command]
    if command in ("fleet.reports.submit", "assignment.progress"):
        _generated(monkeypatch, root, host.installation, bot="worker")
    lease, typed = _compacting(monkeypatch)
    argv = ["--root", str(root), "--json", *command.split("."), *argv, "--request-id", str(uuid4())]

    for again in ([], ["--retry-uncertain"]):  # the second one still meets the compaction
        assert main([*argv, *again]) == 5
        refused = json.loads(capsys.readouterr().out)
        data = refused["data"]
        assert data["transport"] == "failed" and data["recording"] in ("committed", "unchanged")
        assert message_transport.COMPACTING in (data.get("transport_reason"), data.get("reason"))
        assert "run the same command again with --retry-uncertain" in refused["error"]["hint"]
        assert typed == []

    lease[0] = None
    assert main([*argv, "--retry-uncertain"]) == 5  # no bot runs here to confirm it
    sent = json.loads(capsys.readouterr().out)["data"]
    assert sent["transport"] == "submitted" and sent["message_id"] == data["message_id"]
    assert len(typed) == 1


def test_the_advice_to_run_it_again_needs_a_complete_record():
    data = {"transport_reason": message_transport.COMPACTING, "recording": "committed", "request_persisted": True}
    assert "--retry-uncertain" in application_messages._repeat_hint(data)
    for gap in ({"recording": "unrecorded"}, {"transmission_recording": "unknown"}, {"request_persisted": False}):
        assert application_messages._repeat_hint({**data, **gap}) is None


@pytest.mark.parametrize("command", ["message.send", "task.nudge"])
def test_a_send_that_comes_once_only_goes_in_during_a_compaction(active, monkeypatch, capsys, command):
    """A person's message and a nudge can't be run again under their request: a refusal would lose them."""
    root, host = active
    _generated(monkeypatch, root, host.installation)
    argv = ("--to", "worker", "--text", "Hello")
    if command == "task.nudge":
        argv = (_assigned(root)[1].task_id, "--reason", "Is this still moving?")
    else:
        _human(monkeypatch, host.installation)
    _, typed = _compacting(monkeypatch)
    assert main(["--root", str(root), "--json", *command.split("."), *argv, "--request-id", str(uuid4())]) == 5
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["transport"] == "submitted" and len(typed) == 1


def test_local_human_sends_and_replies_only_to_a_bot_sender(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    _human(monkeypatch, host.installation)
    calls = []
    _native(monkeypatch, calls)
    from claudlobby.plane import emit_api

    def first_contact_unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("first-contact recorder unavailable")
    with monkeypatch.context() as outage:
        outage.setattr(emit_api, "emit_batch", first_contact_unavailable)
        cold = _call(capsys, root, "--to", "worker", "--text", "Cold human message",
                     "--request-id", str(uuid4()), expected=6)
    assert cold["error"]["code"] == "unavailable" and calls == []
    with sqlite3.connect(db_file(root)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM identity_registry WHERE alias='human:operator'").fetchone()[0] == 0

    request_id = str(uuid4())
    argv = ("--to", "worker", "--text", "Private human message", "--request-id", request_id)
    sent = _call(capsys, root, *argv, expected=5)
    assert sent["data"]["sender"]["alias"] == "human:operator"
    assert sent["data"]["destination"]["alias"] == "bot:example/worker"
    assert sent["data"]["recording"] == "committed" and len(calls) == 1
    receipt_file = next((root / "state/requests").glob(f"*/{request_id}.json"))
    stored = json.loads(receipt_file.read_text())
    assert stored["intent"]["route"]["caller_fleet_uid"] is None
    assert stored["intent"]["caller_uid"] == sent["data"]["sender"]["uid"]
    replay = _call(capsys, root, *argv, expected=5)
    assert replay["data"]["replayed"] and len(calls) == 1

    # A historical bot→human parent can be answered through the existing bot
    # destination. This fixture does not invent a public bot→human carrier.
    parent = mint_msg_id()
    from claudlobby.plane.emit_api import emit_batch
    assert emit_batch(root, [{"event_type": "communication", "emitter": "test",
                              "fleet": "example", "source_ref": f"test:{parent}",
                              "payload": {"msg_id": parent, "sender": "bot:example/worker",
                                          "recipient": "human:operator", "recipient_raw": "human:operator",
                                          "message_class": "question", "body": "Historical bot question"}}],
                      require_commit=True)[0].status == "committed"
    answered = _reply_call(capsys, root, parent, "--text", "Private human answer",
                           "--request-id", str(uuid4()), expected=5)
    assert answered["data"]["sender"]["uid"] == sent["data"]["sender"]["uid"]
    assert answered["data"]["destination"]["alias"] == "bot:example/worker"
    assert answered["data"]["reply_to_message_id"] == parent and len(calls) == 2

    original = message_operations.emit_batch
    def recorder(root_path, raws, **kwargs):
        if raws[0]["event_type"] == "communication":
            raise sqlite3.OperationalError("private recorder outage")
        return original(root_path, raws, **kwargs)
    with monkeypatch.context() as outage:
        outage.setattr(message_operations, "emit_batch", recorder)
        degraded = _call(capsys, root, "--to", "worker", "--text", "Human O1 recovery note",
                         "--request-id", str(uuid4()), expected=11)
    assert degraded["data"]["sender"]["alias"] == "human:operator"
    assert degraded["data"]["recording"] == "unrecorded" and len(calls) == 3

    # A reply to the human is recorded on the Plane and carried by nothing (#2068).
    _generated(monkeypatch, root, host.installation, bot="worker")
    recorded = _reply_call(capsys, root, sent["data"]["message_id"],
                           "--text", "Recorded for the human", "--request-id", str(uuid4()), expected=0)
    assert recorded["data"]["destination"]["alias"] == "human:operator"
    assert recorded["data"]["delivery"] == recorded["data"]["transport"] == "not_requested"
    assert len(calls) == 3, "no pane received the answer"


def test_a_bot_answers_a_human_sender_on_the_plane(active, monkeypatch, capsys):  # noqa: F811
    """An operator's session asked a bot over the plane and the bot had no door to answer:
    `message reply` refused a `human:` sender (#2068). The answer is recorded on the plane,
    linked to the question, readable by the session that asked, and submitted to no pane,
    because the asker has none."""
    root, host = active
    _human(monkeypatch, host.installation)
    calls = []
    _native(monkeypatch, calls)
    asked = _call(capsys, root, "--to", "worker", "--text", "Reply with your path and readiness",
                  "--request-id", str(uuid4()), expected=5)
    question = asked["data"]["message_id"]
    assert len(calls) == 1

    _generated(monkeypatch, root, host.installation, bot="worker")
    request_id = str(uuid4())
    before = _facts(root)
    answered = _reply_call(capsys, root, question, "--text", "Ready; nothing in flight",
                           "--request-id", request_id, expected=0)
    assert answered["data"]["reply_to_message_id"] == question
    assert answered["data"]["destination"]["alias"] == "human:operator"
    assert answered["data"]["recording"] == "committed"
    assert len(calls) == 1, "no pane received the answer: the human has none"
    assert _facts(root)[0] == before[0] + 1
    replay = _reply_call(capsys, root, question, "--text", "Ready; nothing in flight",
                         "--request-id", request_id, expected=0)
    assert replay["data"]["replayed"] is True and _facts(root)[0] == before[0] + 1

    _human(monkeypatch, host.installation)
    assert main(["--root", str(root), "--json", "message", "wait", question,
                 "--for", "reply", "--timeout", "1"]) == 0
    waited = json.loads(capsys.readouterr().out)
    assert waited["data"]["reply"]["message_id"] == answered["data"]["message_id"]


def test_a_reply_to_a_human_has_no_receipt_or_carrier_and_send_stays_refused(active, monkeypatch, capsys):  # noqa: F811
    """The guards on #2068's reply to a human: it reports no delivery stage,
    `message receipt` says not applicable (never missing), `message show`
    renders a human destination with no fleet, and a bot still cannot `message
    send` to a human, so it answers only someone who asked it."""
    root, host = active
    _human(monkeypatch, host.installation)
    calls = []
    _native(monkeypatch, calls)
    question = _call(capsys, root, "--to", "worker", "--text", "Are you ready?",
                     "--request-id", str(uuid4()), expected=5)["data"]["message_id"]
    _generated(monkeypatch, root, host.installation, bot="worker")
    data = _reply_call(capsys, root, question, "--text", "Ready", "--request-id", str(uuid4()),
                       expected=0)["data"]
    assert (data["delivery"], data["transport"]) == ("not_requested", "not_requested")
    assert data["receipt_observation"] is None and data["integrity_verdict"] is None

    assert main(["--root", str(root), "--json", "message", "receipt", data["message_id"]]) == 0
    observed = json.loads(capsys.readouterr().out)["data"]
    assert observed["receipt_observation"] == observed["integrity_verdict"] == "not_applicable"
    assert main(["--root", str(root), "--json", "message", "show", data["message_id"]]) == 0
    shown = json.loads(capsys.readouterr().out)["data"]["message"]
    assert shown["destination"] == {"uid": data["destination"]["uid"], "alias": "human:operator",
                                    "fleet_uid": None}
    assert shown["reply_to_message_id"] == question

    refused = _call(capsys, root, "--to", "human:operator", "--text", "Unprompted",
                    "--request-id", str(uuid4()), expected=4)
    assert refused["error"]["code"] == "conflict" and len(calls) == 1


def test_a_message_that_waits_is_kept_shown_and_sent_by_the_minute_job(active, monkeypatch, capsys):  # noqa: F811
    """The whole way of `--when-idle` (#3578) over the command line. No bot runs here, so no receipt comes and the sender
    gets the command that reads it."""
    root, host = active
    _generated(monkeypatch, root, host.installation)
    calls, notices = [], []
    _native(monkeypatch, calls)
    monkeypatch.setattr(message_transport, "at_rest", lambda package, destination: True)
    monkeypatch.setattr(message_transport, "read_box", lambda *a, **k: "empty")
    monkeypatch.setattr(message_transport, "send", lambda package, to, *, message_id, body, repeatable: notices.append(
        (to.session, message_id, body)) or TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0))

    def marks(bot, *names):
        for name in names:
            (root / f"runtime/bots/{bot}/data").mkdir(parents=True, exist_ok=True)
            (root / f"runtime/bots/{bot}/data/{name}").touch()

    def read(*words, expected):
        assert main(["--root", str(root), "--json", *words]) == expected
        return json.loads(capsys.readouterr().out)

    def minute(bot):
        (root / f"runtime/bots/{bot}/data/.turn-open").unlink(missing_ok=True)
        assert main(["--root", str(root), "_waiting-messages-tick", "example"]) == 0
        return capsys.readouterr().out

    marks("worker", ".observed", ".turn-open")
    request_id = str(uuid4())
    argv = ("--to", "worker", "--text", "Private waiting message", "--request-id", request_id, "--when-idle")
    waits = _call(capsys, root, *argv, expected=0)["data"]
    assert (waits["delivery"], waits["held_for"], waits["waiting_before"], calls) == ("held", "idle", 0, [])
    said, sent = {key: waits[key] for key in ("held_for", "held_until", "waiting_before")}, waits["message_id"]
    assert main(["--root", str(root), "message", "send", *argv]) == 0 and calls == [], "the same command, in words"
    assert capsys.readouterr().out == f"{sent}\trecording=committed\tdelivery=held\n{waits['delivery_note']}.\n"
    receipt = read("message", "receipt", sent, "--destination", "example/worker", expected=9)  # no bot here has confirmed one
    assert receipt["data"]["waiting"] == said and "waits until its recipient is free" in receipt["error"]["message"]
    assert read("request", "show", request_id, expected=0)["data"]["waiting"] == said

    assert minute("worker") == f"waiting-messages: {sent} to worker: unclear\n"
    assert len(calls) == 1 and "Private waiting message" in calls[0]
    (_session, notice, text), = notices
    assert text.startswith(f"Your message {sent} to example/worker may have been typed, but nothing shows yet") and notice != sent
    assert _facts(root) == (2, 2), "the notice is on record too"
    assert minute("worker") == "waiting-messages: none went in\n" and not list((root / "state/waiting-messages").glob("*/*/0*"))
    assert "waiting" not in read("message", "receipt", sent, "--destination", "example/worker", expected=9)["data"]
    assert _call(capsys, root, *argv, expected=5)["data"]["replayed"] and len(calls) == 1

    _generated(monkeypatch, root, host.installation, bot="worker")
    marks("manager", ".observed", ".turn-open")
    reply = _reply_call(capsys, root, sent, "--text", "Private answer", "--request-id", str(uuid4()),
                        "--when-idle", "5", expected=0)["data"]
    assert reply["delivery"] == "held" and len(calls) == 1
    assert minute("manager") == f"waiting-messages: {reply['message_id']} to manager: unclear\n" and len(calls) == 2


def test_when_idle_refuses_what_it_cannot_do_before_anything_is_recorded(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    calls = []
    _native(monkeypatch, calls)
    argv = ("--to", "worker", "--text", "Private refused message", "--when-idle")
    _generated(monkeypatch, root, host.installation)
    for more, why in ((("0",), "from 1 to 1440"), (("1441",), "from 1 to 1440"),
                      (("--retry-uncertain",), "do not go together")):
        refused = _call(capsys, root, *argv, *more, "--request-id", str(uuid4()), expected=2)
        assert refused["error"]["code"] == "invalid_argument" and why in refused["error"]["message"]
    _human(monkeypatch, host.installation)
    refused = _call(capsys, root, *argv, "--request-id", str(uuid4()), expected=2)
    assert "--when-idle is for a bot's message" in refused["error"]["message"]
    assert calls == [] and _facts(root) == (0, 0)


def test_instructions_that_wait_go_in_by_the_minute_job_or_end_with_their_assignment(active, monkeypatch, capsys):  # noqa: F811
    """The whole way of `assignment deliver --when-idle` (#3578) over the command line."""
    root, host = active
    _generated(monkeypatch, root, host.installation)
    ctx, task, assigned = _assigned(root)
    calls, notices, real = [], [], assignment_delivery.deliver
    typed = TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
    monkeypatch.setattr(assignment_delivery, "deliver", lambda *args, **options: real(
        *args, transport=lambda *_, **native: calls.append(native["body"]) or typed, **options))
    monkeypatch.setattr(message_transport, "at_rest", lambda package, destination: True)
    monkeypatch.setattr(message_transport, "read_box", lambda *a, **k: "empty")
    monkeypatch.setattr(message_transport, "send",
                        lambda package, to, *, message_id, body, repeatable: notices.append((to.session, body)) or typed)
    data = root / "runtime/bots/worker/data"
    data.mkdir(parents=True, exist_ok=True)
    (data / ".observed").touch()

    def hand(text, *more, expected=0):
        (data / ".turn-open").touch()
        return _delivery_call(capsys, root, assigned.assignment_id, "--text", text, "--when-idle", *more, expected=expected)

    def minute():
        assert main(["--root", str(root), "_waiting-messages-tick", "example"]) == 0
        return capsys.readouterr().out

    request_id = str(uuid4())
    for more, why in ((("0",), "from 1 to 1440"), (("--retry-uncertain",), "do not go together")):
        assert why in hand("refused", *more, "--request-id", str(uuid4()), expected=2)["error"]["message"]
    first = hand("Private first brief", "60", "--request-id", request_id)["data"]
    assert (first["delivery"], first["held_for"], first["recording"], first["task_id"], calls) == (
        "held", "idle", "committed", task.task_id, [])
    assert "or its assignment's deadline" in first["delivery_note"] and "integrity_verdict" in first
    assert main(["--root", str(root), "assignment", "deliver", assigned.assignment_id, "--text", "Private first brief",
                 "--when-idle", "60", "--request-id", request_id]) == 0
    assert capsys.readouterr().out == (f"{task.task_id}\t{assigned.assignment_id}\t{first['message_id']}\trecording=committed\t"
                                       f"delivery=held\n{first['delivery_note']}.\n")
    show = ("assignment", "show", assigned.assignment_id)
    assert main(["--root", str(root), "--json", *show]) == 0
    shown = json.loads(capsys.readouterr().out)["data"]
    assert shown["instructions_state"] == "waits" and shown["delivery"]["message_id"] == first["message_id"]
    assert shown["delivery"]["waiting"] == {key: first[key] for key in ("held_for", "held_until", "waiting_before")}
    assert main(["--root", str(root), *show]) == 0
    assert capsys.readouterr().out.splitlines()[-2:] == ["instructions_state\twaits", f"waiting\t{first['held_until']}\t0"]
    second = hand("Private second brief", "--request-id", str(uuid4()))["data"]
    assert second["replaces"] == first["message_id"] and first["message_id"] in second["delivery_note"]
    assert minute() == f"waiting-messages: {first['message_id']} to worker: ended\n" and calls == [] == notices

    (data / ".turn-open").unlink()
    assert minute() == f"waiting-messages: {second['message_id']} to worker: unclear\n"
    assert len(calls) == 1 and "Private second brief" in calls[0]
    (bot, text), = notices
    assert bot == "manager" and f"with the instructions of assignment {assigned.assignment_id} may have been typed" in text

    third = hand("Private third brief", "--request-id", str(uuid4()))["data"]
    task_operations.withdraw(ctx, str(uuid4()), task.task_id, reason="Not needed")
    assert minute() == f"waiting-messages: {third['message_id']} to worker: ended\n" and len(calls) == 1
    assert "did not go in: its assignment was withdrawn" in notices[1][1]
    assert "stale, closed" in hand("too late", "--request-id", str(uuid4()), expected=4)["error"]["message"]


def _open_call(capsys, root, *args, expected):
    assert main(["--root", str(root), "--json", "message", "open", *args]) == expected
    output = json.loads(capsys.readouterr().out)
    assert output["command"] == "message.open" and output["schema_version"] == 1
    assert output["ok"] is (expected == 0)
    return output


def test_a_team_lead_opens_once_with_the_person_who_holds_its_message_grant(active, monkeypatch, capsys):  # noqa: F811
    """message open: a team started with no goal has its lead greet its person and ask what to work on.
    Only the lead, from its own runtime, of a team started with no goal; only to the person core reads from
    the start's finish; text only, one short paragraph; recorded once beside the team's start and carried by
    nothing. It waits for that person, and any second opening is already_opened, even with its receipt gone."""
    from claudlobby import message_context, request_receipts
    from claudlobby.activation_identity import read_current_identity_bindings
    from claudlobby.plane import team_start
    from claudlobby.task_operations import TaskActor
    root, host = active
    _human(monkeypatch, host.installation)
    calls = []
    _native(monkeypatch, calls)
    person = _call(capsys, root, "--to", "worker", "--text", "Hello", "--request-id", str(uuid4()),
                   expected=5)["data"]["sender"]
    ids = read_current_identity_bindings(root, "example", package=host.package)
    start_id = str(uuid4())
    # The owner's records as a no-goal start's finish leaves them: the state, and the opening beside the start.
    state = {"refusal": None, "opening": None}

    def opening(_root, fleet):
        assert fleet == "example"
        if state["refusal"] is not None:
            raise state["refusal"]
        if state["opening"] is not None:
            raise message_context.AlreadyOpened("opened")
        return message_context.TeamOpening(start_id, ids["fleet_uid"], state.get("led", ids["bots"]["manager"]),
                                           TaskActor(person["uid"], person["alias"]))

    def record(_access, request_id, value):
        assert request_id == start_id and state["opening"] in (None, value)
        state["opening"] = value
    monkeypatch.setattr(message_context, "team_opening", opening)
    monkeypatch.setattr(team_start, "record_opening", record)
    text = "Hi, I lead your new team. What should we work on first?"
    # A person's own session, and a bot that is not the lead, cannot open.
    assert _open_call(capsys, root, "--text", text, expected=4)["error"]["code"] == "conflict"
    _generated(monkeypatch, root, host.installation, bot="worker")
    assert _open_call(capsys, root, "--text", text, expected=4)["error"]["code"] == "conflict"
    # The lead's name without its own runtime: BOT_DIR (or FLEET_ROOT) must be present and the lead's.
    _generated(monkeypatch, root, host.installation)
    (root / "runtime/bots/manager").mkdir(parents=True, exist_ok=True)
    for missing in ("BOT_DIR", "FLEET_ROOT"):
        with monkeypatch.context() as patch:
            patch.delenv(missing)
            assert _open_call(capsys, root, "--text", text, expected=4)["error"]["code"] == "conflict", missing
    # Text only, one short paragraph: no file, no line breaks or controls, at most 500 characters.
    with pytest.raises(SystemExit) as exited:
        main(["--root", str(root), "--json", "message", "open", "--file", str(root / "state/host-uid")])
    assert exited.value.code == 2
    capsys.readouterr()
    for bad in ("line one\nline two", "x" * 501, " padded", "bidi \u202e text", "bell \x07"):
        refused = _open_call(capsys, root, "--text", bad, expected=2)
        assert refused["error"]["code"] == "invalid_argument" and refused["data"] == {"reason": "opening_format"}
        # A reason the lead can act on, to retry once.
        assert refused["error"]["message"].startswith("opening_format: ") and "once more" in refused["error"]["message"]
    assert "501 characters, more than 500" in _open_call(capsys, root, "--text", "x" * 501, expected=2)["error"]["message"]
    assert _open_call(capsys, root, "--text", "Hi \U0001F44B\u200d\U0001F4BB what next?" + "x" * 470,
                      "--wait", "0", expected=0)["data"]["recording"] == "committed", "near the cap, an emoji sequence"
    state["opening"] = None
    # Not a team started with no goal: refused at once, with its own reason.
    state["refusal"] = message_context.NotGoallessStart("goal")
    refused = _open_call(capsys, root, "--text", text, expected=4)
    assert refused["error"]["code"] == "conflict" and refused["data"] == {"reason": "not_a_goalless_start"}
    # Another bot led at the start, and nobody greeted: the one that leads now is told what its first prompt says to skip.
    state["refusal"], state["led"] = None, ids["bots"]["worker"]
    refused = _open_call(capsys, root, "--text", text, "--wait", "540", expected=4)
    assert refused["data"] == {"reason": "not_a_goalless_start"} and "led the team at its start" in refused["error"]["message"]
    del state["led"]
    # Before anyone may message the team: it waits up to --wait, then says why.
    state["refusal"] = message_context.OwnerNotReady("not yet")
    waiting = _open_call(capsys, root, "--text", text, "--wait", "0", expected=6)
    assert waiting["error"]["code"] == "unavailable" and waiting["data"] == {"reason": "owner_not_ready"}
    assert _open_call(capsys, root, "--text", text, "--wait", "541", expected=2)["error"]["code"] == "invalid_argument"
    state["refusal"] = None
    # The receipt of the trial opening above is removed, so this test opens afresh, as a team whose
    # records were reset would.
    receipt = root / "state/requests" / ids["fleet_uid"] / f"{request_receipts.opening_request_id(ids['fleet_uid'])}.json"
    receipt.unlink()
    before = _facts(root)
    session = str(uuid4())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    opened = _open_call(capsys, root, "--text", text, expected=0)["data"]
    with sqlite3.connect(db_file(root)) as conn:
        assert conn.execute("SELECT sender_session_uid FROM communications WHERE msg_id=?",
                            (opened["message_id"],)).fetchone() == (derive_session_uid(session),)
    assert opened["destination"] == {"uid": person["uid"], "alias": person["alias"]}
    assert opened["sender"]["alias"] == "bot:example/manager" and opened["recording"] == "committed"
    assert (opened["transport"], opened["delivery"]) == ("not_requested", "not_requested")
    assert opened["request_id"] == request_receipts.opening_request_id(ids["fleet_uid"])
    assert state["opening"] == {"request_id": opened["request_id"], "message_id": opened["message_id"]}
    assert len(calls) == 1, "no pane received it: the person has none"
    assert _facts(root)[0] == before[0] + 1
    assert main(["--root", str(root), "--json", "message", "show", opened["message_id"]]) == 0
    shown = json.loads(capsys.readouterr().out)["data"]["message"]
    assert shown["destination"]["alias"] == person["alias"] and shown["reply_to_message_id"] is None
    # Once recorded beside the team's start, any opening is refused, the same text too.
    for again_text in (text, "Hello again!"):
        again = _open_call(capsys, root, "--text", again_text, expected=4)
        assert again["error"]["code"] == "conflict" and again["data"] == {"reason": "already_opened"}
    # Either record alone holds it: the receipt with the owner's record lost, the owner's record with the
    # receipt removed.
    recorded, state["opening"] = state["opening"], None
    again = _open_call(capsys, root, "--text", "A different greeting.", expected=4)
    assert again["data"] == {"reason": "already_opened"}
    state["opening"] = recorded
    receipt.unlink()
    again = _open_call(capsys, root, "--text", "Hello once more!", expected=4)
    assert again["data"] == {"reason": "already_opened"}
    assert _facts(root)[0] == before[0] + 1


def test_a_carrier_less_send_is_only_the_team_s_opening():
    """The encoder refuses a no-parent send recorded for a person under any request id but the opening's."""
    from claudlobby.message_payload import MessageBody, MessagePayloadError, encode_communication
    from claudlobby.request_receipts import RecordedReplyBinding, RequestIntent, StagePlan, opening_request_id
    fleet = "fleet_" + "2" * 32
    intent = RequestIntent("message.send", 1, "host_" + "1" * 32, fleet, "actor_" + "3" * 32, "actor_" + "4" * 32,
                           "0" * 64, (StagePlan("recording"),), message_id="msg_" + "5" * 32,
                           route=RecordedReplyBinding("a", "p", "r", fleet, "bot:x/lead", "human:owner", None))
    body = MessageBody.from_input("Hi")
    with pytest.raises(MessagePayloadError, match="one opening"):
        encode_communication(intent, body, request_id=str(uuid4()), event_id="ev_" + "6" * 32,
                             occurred_at="2026-12-16T00:00:00+00:00")
    encoded = encode_communication(intent, body, request_id=opening_request_id(fleet), event_id="ev_" + "6" * 32,
                                   occurred_at="2026-12-16T00:00:00+00:00")
    assert encoded["payload"]["recipient"] == "human:owner" and "reply_to_msg_id" not in encoded["payload"]


def test_reply_requires_recorded_recipient_and_replays_to_parent_sender(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    calls = []
    _native(monkeypatch, calls)
    parent = _call(capsys, root, "--to", "worker", "--text", "Private parent",
                   "--request-id", str(uuid4()), expected=5)["data"]["message_id"]
    reply_id = str(uuid4())
    args = (parent, "--text", "Private answer", "--request-id", reply_id)
    wrong_peer = _reply_call(capsys, root, *args, expected=4)
    assert wrong_peer["error"]["code"] == "conflict" and len(calls) == 1
    _generated(monkeypatch, root, host.installation, bot="worker")
    missing = _reply_call(capsys, root, mint_msg_id(), "--text", "Private answer",
                          "--request-id", str(uuid4()), expected=3)
    assert missing["error"]["code"] == "not_found" and len(calls) == 1
    first = _reply_call(capsys, root, *args, expected=5)
    assert first["data"]["reply_to_message_id"] == parent
    assert first["data"]["destination"]["alias"] == "bot:example/manager"
    assert first["data"]["transport"] == "submitted" and len(calls) == 2
    replay = _reply_call(capsys, root, *args, expected=5)
    assert replay["data"]["replayed"] and replay["data"]["message_id"] == first["data"]["message_id"]
    assert len(calls) == 2 and "Private answer" not in json.dumps(replay)
    with sqlite3.connect(db_file(root)) as conn:
        row = conn.execute("SELECT message_class, reply_to_msg_id FROM communications WHERE msg_id=?",
                           (first["data"]["message_id"],)).fetchone()
    assert row == ("answer", parent)


def test_a_reply_without_a_request_id_makes_its_own_and_a_repeat_sends_nothing(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    calls = []
    _native(monkeypatch, calls)
    _human(monkeypatch, host.installation)
    asked = _call(capsys, root, "--to", "worker", "--text", "What can you do?",
                  "--request-id", str(uuid4()), expected=5)["data"]["message_id"]
    _generated(monkeypatch, root, host.installation)
    from_bot = _call(capsys, root, "--to", "worker", "--text", "Are you free?",
                     "--request-id", str(uuid4()), expected=5)["data"]["message_id"]
    _generated(monkeypatch, root, host.installation, bot="worker")
    before = _facts(root)[0]

    first = _reply_call(capsys, root, asked, "--text", "Shops and pages.", expected=0)
    again = _reply_call(capsys, root, asked, "--text", "Shops and pages.", expected=0)
    assert first["data"]["destination"]["alias"] == "human:operator"  # who wrote the message, from the records
    assert again["data"]["replayed"] and not first["data"]["replayed"]
    assert again["data"]["message_id"] == first["data"]["message_id"] and _facts(root)[0] == before + 1
    assert first["request_id"] == again["request_id"]
    assert main(["--root", str(root), "--json", "request", "show", first["request_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["request"]["message_id"] == first["data"]["message_id"]

    # Other words are another answer, and so are the same words under an ID of the caller's own.
    for more in (("--text", "Games too."), ("--text", "Shops and pages.", "--request-id", str(uuid4()))):
        assert not _reply_call(capsys, root, asked, *more, expected=0)["data"]["replayed"]
    assert _facts(root)[0] == before + 3 and len(calls) == 2, "a person has no pane"

    # A reply to a bot is typed once, however often the command runs.
    typed = [_reply_call(capsys, root, from_bot, "--text", "Yes.", expected=5) for _ in range(2)]
    assert typed[1]["data"]["replayed"] and len(calls) == 3
    assert typed[0]["request_id"] == typed[1]["request_id"] != first["request_id"]


@pytest.mark.parametrize("first, second", ((("--when-idle",), ()), ((), ("--when-idle",))), ids=("waits-first", "typed-first"))
def test_the_same_reply_with_and_without_when_idle_is_one_message(active, monkeypatch, capsys, first, second):  # noqa: F811
    root, host = active
    calls = []
    _native(monkeypatch, calls)
    _generated(monkeypatch, root, host.installation)
    asked = _call(capsys, root, "--to", "worker", "--text", "Are you free?",
                  "--request-id", str(uuid4()), expected=5)["data"]["message_id"]
    data = root / "runtime/bots/manager/data"
    data.mkdir(parents=True, exist_ok=True)
    for mark in (".observed", ".turn-open"):  # the recipient is at work
        (data / mark).touch()
    _generated(monkeypatch, root, host.installation, bot="worker")
    before, typed = _facts(root)[0], len(calls)

    code = 0 if first else 5  # waiting is an answer; a typed one has no receipt here, as no bot runs
    one = _reply_call(capsys, root, asked, "--text", "Yes.", *first, expected=code)
    two = _reply_call(capsys, root, asked, "--text", "Yes.", *second, expected=code)
    assert one["request_id"] == two["request_id"] and one["data"]["message_id"] == two["data"]["message_id"]
    assert one["data"]["delivery"] == two["data"]["delivery"] and (two["data"]["delivery"] == "held") is bool(first)
    assert two["data"]["replayed"]
    assert _facts(root)[0] == before + 1 and len(calls) == typed + (0 if first else 1), "one record, typed at most once"


def test_bad_context_release_and_file_refuse_before_native(active, monkeypatch, capsys, tmp_path):  # noqa: F811
    root, host = active
    calls = []
    _native(monkeypatch, calls)
    _generated(monkeypatch, root, host.installation)
    invalid = tmp_path / "invalid-message.txt"
    invalid.write_bytes(b"\xff")
    _call(capsys, root, "--to", "worker", "--file", str(invalid),
          "--request-id", str(uuid4()), expected=2)
    fifo = tmp_path / "message.fifo"
    os.mkfifo(fifo)
    _call(capsys, root, "--to", "worker", "--file", str(fifo),
          "--request-id", str(uuid4()), expected=2)
    monkeypatch.setenv("CLAUDLOBBY_RELEASE_ID", "r-" + "0" * 64)
    wrong = _call(capsys, root, "--to", "worker", "--text", "Valid",
                  "--request-id", str(uuid4()), expected=7)
    assert wrong["error"]["code"] == "release_mismatch" and calls == []


def test_a_refused_body_names_its_own_cause(active, monkeypatch, capsys, tmp_path):  # noqa: F811
    root, host = active
    calls = []
    _native(monkeypatch, calls)
    _generated(monkeypatch, root, host.installation)
    cap, message = cap_for("communication", "body"), tmp_path / "message.txt"
    # A file is read one byte past the limit. In the last one that is inside a character.
    for raw, says in ((b" \n", "message body is empty"), (b"\xff", "message file must be UTF-8"),
                      ("é".encode() * cap, f"message body is over the limit of {cap} bytes")):
        message.write_bytes(raw)
        refused = _call(capsys, root, "--to", "worker", "--file", str(message), "--request-id", str(uuid4()), expected=2)
        assert refused["error"]["message"].startswith(says)
    assert calls == []


def test_unlinked_report_routes_to_own_manager_without_task_effect(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    _ctx, task, assigned = _assigned(root)
    with sqlite3.connect(db_file(root)) as conn:
        before = conn.execute("SELECT event_id FROM events WHERE kind='task' ORDER BY ingest_seq").fetchall()
        from claudlobby.task_state import read_tasks
        task_before = next(item for item in read_tasks(conn, fleet_uid=_ctx.fleet_uid).tasks
                           if item.task_id == task.task_id)
        assert task_before.open and task_before.current_assignment.assignment_id == assigned.assignment_id
    _generated(monkeypatch, root, host.installation, bot="worker")
    calls = []
    _native(monkeypatch, calls, operation="send_unlinked_report")
    args = ["--root", str(root), "--json", "fleet", "reports", "submit",
            "--status", "completed", "--summary", "Private unlinked result",
            "--artifact", "https://example.test/evidence",
            "--pr", "https://github.com/o/r/pull/7", "--pr-role", "reviewed",
            "--request-id", str(uuid4())]
    assert main(args + ["--percent", "50"]) == 2
    invalid = json.loads(capsys.readouterr().out)
    assert invalid["command"] == "fleet.reports.submit" and calls == []
    assert main(args) == 5
    first = json.loads(capsys.readouterr().out)
    assert first["command"] == "fleet.reports.submit"
    assert first["data"]["destination"]["alias"] == "bot:example/manager"
    assert first["data"]["recording"] == "committed"
    assert first["data"]["report_status"] == "completed"
    assert first["data"]["task_id"] is first["data"]["assignment_id"] is None
    assert len(calls) == 1 and "Private unlinked result" not in json.dumps(first)
    assert main(args) == 5
    replay = json.loads(capsys.readouterr().out)
    assert replay["data"]["replayed"] and len(calls) == 1
    with sqlite3.connect(db_file(root)) as conn:
        assert conn.execute("SELECT event_id FROM events WHERE kind='task' ORDER BY ingest_seq").fetchall() == before
        from claudlobby.task_state import read_tasks
        still_open = next(item for item in read_tasks(conn, fleet_uid=_ctx.fleet_uid).tasks
                          if item.task_id == task.task_id)
        assert still_open == task_before
        row = conn.execute("SELECT message_class, work_item_id, assignment_id, body FROM communications "
                           "WHERE msg_id=?", (first["data"]["message_id"],)).fetchone()
        assert row[:3] == ("report", None, None)
        assert json.loads(row[3])["artifacts"] == ["https://example.test/evidence"]
        marker = conn.execute("SELECT detail FROM events WHERE event='report_status'").fetchone()
        assert marker is not None
        data = json.loads(marker[0])
        assert data["pr_url"] == "https://github.com/o/r/pull/7"
        assert data["pr_role"] == "reviewed"
        assert data["msg_id"] == first["data"]["message_id"]


def test_help_and_syntax_do_not_import_message_effect_owner(monkeypatch, capsys):
    original = builtins.__import__
    def reject(name, *args, **kwargs):
        if name.endswith(("message_write", "message_operations", "message_transport")):
            raise ImportError("message effect owner loaded during help")
        return original(name, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(builtins, "__import__", reject)
        with pytest.raises(SystemExit) as exited:
            main(["message", "send", "--help"])
        assert exited.value.code == 0
        assert "--retry-uncertain" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exited:
        main(["--json", "message", "send", "--bad=private-value"])
    output = json.loads(capsys.readouterr().out)
    assert exited.value.code == 2 and output["command"] == "message.send"
    assert "private-value" not in json.dumps(output)
    with pytest.raises(SystemExit) as exited:
        main(["--json", "fleet", "reports", "submit", "--bad=private-value"])
    output = json.loads(capsys.readouterr().out)
    assert exited.value.code == 2 and output["command"] == "fleet.reports.submit"
    assert "private-value" not in json.dumps(output)


def test_assignment_deliver_submits_once_and_requires_final_receipt(active, monkeypatch, capsys, tmp_path):  # noqa: F811
    root, host = active
    _generated(monkeypatch, root, host.installation)
    ctx, task, assigned = _assigned(root)
    body = tmp_path / "assignment.txt"
    body.write_text("Private assignment delivery", encoding="utf-8")
    calls = []
    real = assignment_delivery.deliver
    def injected(*args, **kwargs):
        def transport(*_, **native):
            calls.append(native["body"])
            return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
        return real(*args, transport=transport, **kwargs)
    monkeypatch.setattr(assignment_delivery, "deliver", injected)
    argv = (assigned.assignment_id, "--file", str(body), "--request-id", str(uuid4()))
    first = _delivery_call(capsys, root, *argv, expected=5)
    assert first["error"]["code"] == "delivery_unknown"
    assert first["data"]["recording"] == "committed"
    assert first["data"]["transport"] == first["data"]["delivery"] == "submitted"
    assert first["data"]["task_id"] == task.task_id
    assert first["data"]["assignment_id"] == assigned.assignment_id
    assert first["data"]["request_persisted"] and len(calls) == 1
    assert "Private assignment delivery" not in json.dumps(first)
    stored = next((root / "state/requests").glob(f"*/{argv[-1]}.json"))
    assert b"Private assignment delivery" not in stored.read_bytes()
    replay = _delivery_call(capsys, root, *argv, expected=5)
    assert replay["data"]["replayed"] and replay["data"]["message_id"] == first["data"]["message_id"]
    assert len(calls) == 1 and _facts(root) == (1, 1)

    from claudlobby import message_queries
    def verified(query_ctx, message_id, *, destination, wait):
        assert message_id == first["data"]["message_id"]
        assert destination == "bot:example/worker" and 0 <= wait <= 60
        sender = MessageIdentity(query_ctx.caller.uid, query_ctx.caller.alias, query_ctx.caller_fleet_uid)
        peer = query_ctx.bots["worker"]
        recipient = MessageIdentity(peer.uid, peer.alias, query_ctx.fleet_uid)
        return ReceiptObservation(message_id, str(root), sender, recipient, "received",
                                  "delivered", 0, None, None)
    monkeypatch.setattr(message_queries, "receipt", verified)
    success = _delivery_call(capsys, root, *argv, expected=0)
    assert success["data"]["delivery"] == "received" and len(calls) == 1
    # A matching receiver proof does not restore a failed request-history write.
    def persistence_lost(*args, **kwargs):
        return replace(injected(*args, **kwargs), request_persisted=False)
    monkeypatch.setattr(assignment_delivery, "deliver", persistence_lost)
    partial = _delivery_call(capsys, root, *argv, expected=5)
    assert partial["data"]["delivery"] == "received"
    assert partial["data"]["request_persisted"] is False and len(calls) == 1


def test_assignment_deliver_refuses_stale_before_native(active, monkeypatch, capsys, tmp_path):  # noqa: F811
    root, host = active
    _generated(monkeypatch, root, host.installation)
    ctx, task, assigned = _assigned(root)
    task_operations.withdraw(ctx, str(uuid4()), task.task_id, reason="No longer assigned")
    body = tmp_path / "assignment.txt"
    body.write_text("Private stale delivery", encoding="utf-8")
    result = _delivery_call(capsys, root, assigned.assignment_id, "--file", str(body),
                            "--request-id", str(uuid4()), expected=4)
    assert result["error"]["code"] == "conflict"
    assert _facts(root) == (0, 0)


@pytest.mark.parametrize("cold", [{"reviewer": "testing"}], indirect=True)
def test_assignment_deliver_text_preserves_distinct_worker_and_reviewer_handoffs(
    active, monkeypatch, capsys, tmp_path,  # noqa: F811
):
    from hashlib import sha256

    from claudlobby.plane.emit_api import emit_batch
    from claudlobby.report_payload import ReportPayload

    root, host = active
    _generated(monkeypatch, root, host.installation)
    ctx, task, implementation = _assigned(root)
    submitted = []
    real = assignment_delivery.deliver

    def injected(*args, **kwargs):
        def transport(_, destination, *, message_id, body, **_options):
            wire = body.encode("utf-8")
            digest = "sha256:" + sha256(wire).hexdigest()
            submitted.append((destination.session, message_id, body, len(wire), digest))
            return TransportOutcome("submitted", digest, len(wire), 0)

        return real(*args, transport=transport, **kwargs)

    monkeypatch.setattr(assignment_delivery, "deliver", injected)
    monkeypatch.setattr(message_operations, "read_recipient_box", lambda *_: None)
    monkeypatch.setattr(message_operations, "repair_held_delivery", lambda *_, first, **__: (None, first))

    def confirm(destination):
        session, msg_id, _, size, digest = submitted[-1]
        assert session == destination
        emit_batch(root, [{"event_type": "transmission", "emitter": "dispatch-in-hook", "fleet": "example",
                           "payload": {"msg_id": msg_id, "attempt_no": 1, "carrier": "tmux",
                                       "destination": destination, "state": "received",
                                       "received_bytes": size, "received_sha256": digest}}],
                   require_commit=True)

    implement = "Prépare le formulaire d'inscription.\n署名の手順も確認してください。"
    original_request = str(uuid4())
    original = (implementation.assignment_id, "--text", implement, "--request-id", original_request)
    assert main(["--json", "assignment", "deliver", *original]) == 5
    first = json.loads(capsys.readouterr().out)
    assert first["command"] == "assignment.deliver" and not first["ok"]
    assert first["error"]["code"] == "delivery_unknown"
    assert first["data"]["task_id"] == task.task_id
    assert first["data"]["recording"] == "committed" and first["data"]["request_persisted"]
    assert first["data"]["destination"]["uid"] == ctx.bots["worker"].uid
    assert "Prépare" not in json.dumps(first, ensure_ascii=False)
    request_record, = (root / "state/requests").glob(f"*/{original_request}.json")
    assert "Prépare" not in request_record.read_text()

    same = tmp_path / "same-instructions.txt"
    same.write_bytes(implement.encode("utf-8"))
    replay = _delivery_call(capsys, root, implementation.assignment_id, "--file", str(same),
                            "--request-id", original_request, expected=5)
    assert replay["data"]["replayed"] and replay["data"]["message_id"] == first["data"]["message_id"]
    changed = _delivery_call(capsys, root, implementation.assignment_id, "--text", "Changed instructions",
                             "--request-id", original_request, expected=4)
    assert changed["error"]["code"] == "conflict"
    assert len(submitted) == 1 and _facts(root) == (1, 1)

    confirm("worker")
    delivered = _delivery_call(capsys, root, *original, expected=0)["data"]
    assert delivered["replayed"] and delivered["delivery"] == "received"
    assert delivered["integrity_verdict"] == "delivered"
    assert len(submitted) == 1

    _generated(monkeypatch, root, host.installation, bot="worker")
    assert main(["--root", str(root), "--json", "assignment", "accept", implementation.assignment_id,
                 "--request-id", str(uuid4())]) == 0
    capsys.readouterr()
    selected, origin = operation_context.resolve_operation_scope(root=root)
    worker_ctx = operation_context.bind_task_context(selected, origin=origin)
    task_operations.progress(worker_ctx, str(uuid4()), implementation.assignment_id,
                             ReportPayload("progress", summary="Implementation ready for review"))

    _generated(monkeypatch, root, host.installation)
    assert main(["--root", str(root), "--json", "task", "reassign", task.task_id, "--bot", "reviewer",
                 "--reason", "Independent review", "--request-id", str(uuid4())]) == 0
    review_id = json.loads(capsys.readouterr().out)["data"]["assignment_id"]
    assert review_id != implementation.assignment_id
    review = "Review the implementation and report your verdict."
    review_request = (review_id, "--text", review, "--request-id", str(uuid4()))
    _generated(monkeypatch, root, host.installation, bot="reviewer")
    refused = _delivery_call(capsys, root, *review_request, expected=4)
    assert refused["error"]["code"] == "conflict" and len(submitted) == 1

    _generated(monkeypatch, root, host.installation)
    second = _delivery_call(capsys, root, *review_request, expected=5)["data"]
    assert second["destination"]["uid"] == ctx.bots["reviewer"].uid
    assert "history" not in first["data"]
    assert second["history"]["note"] == "the task's history went along: 1 earlier report"
    confirm("reviewer")
    received = _delivery_call(capsys, root, *review_request, expected=0)["data"]
    assert received["delivery"] == "received" and received["history"]["state"] == "as_first_recorded"
    assert main(["--root", str(root), "assignment", "deliver", *review_request]) == 0
    assert capsys.readouterr().out.splitlines()[1:] == [
        "the message is the one first recorded, with the task's history."]

    review_as_typed = submitted[1][2].split("\n\n", 1)[1]
    assert review_as_typed.startswith(f"{review}\n\n{handover_history.HEADING}\n")
    assert 'worker, progress: "Implementation ready for review"\nMore: ' in review_as_typed
    assert [(msg_id, envelope.split("\n\n", 1)[1]) for _, msg_id, envelope, _, _ in submitted] == [
        (first["data"]["message_id"], implement), (second["message_id"], review_as_typed),
    ]
    with sqlite3.connect(db_file(root)) as conn:
        assert conn.execute("SELECT work_item_id, assignment_id, sender_uid, recipient_uid, body "
                            "FROM communications WHERE message_class='task_request' ORDER BY ingest_seq").fetchall() == [
            (task.task_id, implementation.assignment_id, ctx.caller.uid, ctx.bots["worker"].uid, implement),
            (task.task_id, review_id, ctx.caller.uid, ctx.bots["reviewer"].uid, review_as_typed),
        ]


@pytest.mark.parametrize("body", [[], ["--text", "Private text", "--file", "private.txt"]])
def test_assignment_deliver_requires_exactly_one_body(body, capsys):
    with pytest.raises(SystemExit) as exited:
        main(["--json", "assignment", "deliver", "assignment", "--request-id", str(uuid4()), *body])
    output = json.loads(capsys.readouterr().out)
    assert exited.value.code == 2 and output["command"] == "assignment.deliver"
    assert "Private text" not in json.dumps(output) and "private.txt" not in json.dumps(output)


def test_assignment_deliver_text_checks_byte_cap_before_recording(active, monkeypatch, capsys):
    from claudlobby.plane.registries import cap_for

    root, host = active
    _generated(monkeypatch, root, host.installation)
    _, _, assigned = _assigned(root)
    request_id = str(uuid4())
    body = "a" * (cap_for("communication", "body") - 1) + "é"
    refused = _delivery_call(capsys, root, assigned.assignment_id, "--text", body,
                             "--request-id", request_id, expected=2)
    assert refused["error"]["code"] == "invalid_argument"
    assert _facts(root) == (0, 0) and not list((root / "state/requests").glob(f"*/{request_id}.json"))


def _show_call(capsys, root, assignment_id):
    assert main(["--root", str(root), "--json", "assignment", "show", assignment_id]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["command"] == "assignment.show" and output["ok"] is True
    return output["data"]


def test_assignment_show_names_its_delivery_attempts_and_receipt(active, monkeypatch, capsys, tmp_path):  # noqa: F811
    """#2379: `assignment show` reads the delivery from what `assignment deliver`
    committed: its message, request, attempts and the receiver's newest receipt.
    A re-delivery under a new request becomes the delivery it names. Read by an
    ID prefix (#2380), it answers the same, with the prefix note last."""
    from claudlobby.plane.emit_api import emit_batch
    root, host = active
    _generated(monkeypatch, root, host.installation)
    _ctx, _task, assigned = _assigned(root)
    assert _show_call(capsys, root, assigned.assignment_id)["delivery"] is None
    real = assignment_delivery.deliver
    def injected(*args, **kwargs):
        return real(*args, transport=lambda *_, **__: TransportOutcome(
            "submitted", "sha256:" + "a" * 64, 99, 0), **kwargs)
    monkeypatch.setattr(assignment_delivery, "deliver", injected)
    body = tmp_path / "assignment.txt"
    body.write_text("Private assignment delivery", encoding="utf-8")
    request_id = str(uuid4())
    first = _delivery_call(capsys, root, assigned.assignment_id, "--file", str(body),
                           "--request-id", request_id, expected=5)["data"]
    delivery = _show_call(capsys, root, assigned.assignment_id)["delivery"]
    assert delivery["message_id"] == first["message_id"]
    assert delivery["message_ids"] == [first["message_id"]]
    assert delivery["request_id"] == request_id and delivery["recorded_at"]
    assert delivery["attempts"] == 1
    assert delivery["last_attempt"]["attempt_no"] == first["attempt_no"]
    assert delivery["last_attempt"]["state"] == "pane_submitted"
    assert (delivery["receipt_observation"], delivery["integrity_verdict"]) == ("not_recorded", "unconfirmed")
    assert delivery["received_at"] is None
    # The receiver's prompt hook records arrival with the hash of what arrived
    # (claudlobby/_runtime_scripts/plane-dispatch-in.sh builds this event).
    emit_batch(root, [{"event_type": "transmission", "emitter": "dispatch-in-hook", "fleet": "example",
                       "payload": {"msg_id": first["message_id"], "attempt_no": 1, "carrier": "tmux",
                                   "destination": "worker", "state": "received",
                                   "received_bytes": 99, "received_sha256": "sha256:" + "a" * 64}}],
               require_commit=True)
    delivery = _show_call(capsys, root, assigned.assignment_id)["delivery"]
    assert (delivery["receipt_observation"], delivery["integrity_verdict"]) == ("received", "delivered")
    assert delivery["received_at"] >= delivery["recorded_at"]
    second = _delivery_call(capsys, root, assigned.assignment_id, "--file", str(body),
                            "--request-id", str(uuid4()), expected=5)["data"]
    delivery = _show_call(capsys, root, assigned.assignment_id)["delivery"]
    assert delivery["message_id"] == second["message_id"] != first["message_id"]
    assert delivery["message_ids"] == [first["message_id"], second["message_id"]]
    assert delivery["attempts"] == 1 and delivery["receipt_observation"] == "not_recorded"
    assert main(["--root", str(root), "assignment", "show", assigned.assignment_id]) == 0
    plain = capsys.readouterr().out.splitlines()
    assert [line.split("\t")[:2] for line in plain if line.startswith("delivery\t")] == [
        ["delivery", second["message_id"]]]
    # By an ID prefix: the full ID's data and lines, and the prefix note last.
    prefix = assigned.assignment_id[:12]
    full = _show_call(capsys, root, assigned.assignment_id)
    by_prefix = _show_call(capsys, root, prefix)
    assert by_prefix.pop("resolved_from_prefix") == {"prefix": prefix, "id": assigned.assignment_id}
    assert by_prefix == full and full["delivery"]["message_id"] == second["message_id"]
    assert main(["--root", str(root), "assignment", "show", prefix]) == 0
    assert capsys.readouterr().out.splitlines() == [
        *plain, f"resolved from prefix {prefix}: {assigned.assignment_id}"]


def _git_generated(active, monkeypatch, *, bot="manager"):
    """Same private Plane/identity fixture, admitted under current Git provenance."""
    from tests.test_task_read_cli import _use_git_current
    root, host = active
    _generated(monkeypatch, root, host.installation, bot=bot)
    return _use_git_current(active, monkeypatch)


def test_git_send_retains_original_unknown_request_without_resend(active, monkeypatch, capsys):
    root, package, snapshot = _git_generated(active, monkeypatch)
    calls = []
    _native(monkeypatch, calls)
    request = str(uuid4())
    argv = ("--to", "worker", "--text", "Private Git message", "--request-id", request)
    first = _call(capsys, root, *argv, expected=5)
    assert first["release_id"] is None
    assert first["data"]["source_revision"] == package.source_revision
    assert first["data"]["config_fingerprint"] == snapshot["fingerprint"]
    replay = _call(capsys, root, *argv, expected=5)
    assert replay["data"]["message_id"] == first["data"]["message_id"]
    assert replay["data"]["replayed"] and len(calls) == 1
    stored = json.loads(next((root / "state/requests").glob(f"*/{request}.json")).read_text())
    assert stored["intent"]["route"]["release_id"] is None
    assert stored["intent"]["route"]["revision"] == package.source_revision


@pytest.mark.parametrize("defect", ["revision", "config_fingerprint", "installation", "sealed_env", "artifact_env"])
def test_git_send_rejects_mixed_or_changed_route_before_effect(active, monkeypatch, capsys, defect):
    from claudlobby import message_context
    from claudlobby.standalone.installation import Installation
    root, package, snapshot = _git_generated(active, monkeypatch)
    original = message_context.resolve_message_route
    def changed(*args, **kwargs):
        route = original(*args, **kwargs)
        if defect in {"revision", "config_fingerprint"}:
            return replace(route, **{defect: "b" * (40 if defect == "revision" else 64)})
        if defect == "installation":
            other = replace(package, installation=Installation(root.parent / "other-installation", root))
            selected = replace(route.selected, paths=replace(route.selected.paths, package=other))
            return replace(route, selected=selected)
        return route
    if defect in {"sealed_env", "artifact_env"}:
        monkeypatch.setenv("CLAUDLOBBY_RELEASE_ID" if defect == "sealed_env" else "CLAUDLOBBY_ARTIFACT_ID",
                           "r-" + "b" * 64)
    else:
        monkeypatch.setattr(message_context, "resolve_message_route", changed)
    calls = []
    _native(monkeypatch, calls)
    before = _facts(root)
    refused = _call(capsys, root, "--to", "worker", "--text", "Not sent",
                    "--request-id", str(uuid4()), expected=7)
    assert refused["error"]["code"] == "release_mismatch"
    assert not calls and _facts(root) == before


def test_git_bot_human_reply_records_the_whole_reviewed_file_once(active, monkeypatch, capsys, tmp_path):
    root, host = active
    _human(monkeypatch, host.installation)
    calls = []
    _native(monkeypatch, calls)
    asked = _call(capsys, root, "--to", "worker", "--text", "Private question",
                  "--request-id", str(uuid4()), expected=5)
    root, package, snapshot = _git_generated(active, monkeypatch, bot="worker")
    parent_id = asked["data"]["message_id"]
    acknowledgement = _reply_call(capsys, root, parent_id, "--text", "I’ll review the checklist.",
                                  "--request-id", str(uuid4()), expected=0)["data"]
    checklist = (
        "1. Verify the résumé.\n"
        "2. Open the project.\n"
        "3. Check the entry point.\n"
        "4. Run the checks.\n"
        "5. Read the results.\n"
        "6. Verify scope.\n"
        "7. Record the review.\n"
        "8. Confirm completion.\n"
    )
    artifact = tmp_path / "reviewed-checklist.md"
    artifact.write_bytes(checklist.encode("utf-8"))
    argv = (parent_id, "--file", str(artifact), "--request-id", str(uuid4()))
    first = _reply_call(capsys, root, *argv, expected=0)
    replay = _reply_call(capsys, root, *argv, expected=0)
    final = first["data"]
    assert first["release_id"] is None and final["source_revision"] == package.source_revision
    assert final["config_fingerprint"] == snapshot["fingerprint"]
    assert final["message_id"] != acknowledgement["message_id"]
    assert final["reply_to_message_id"] == acknowledgement["reply_to_message_id"] == parent_id
    assert replay["data"]["replayed"] and replay["data"]["message_id"] == final["message_id"]
    assert (final["delivery"], final["transport"]) == ("not_requested", "not_requested")
    assert len(calls) == 1

    assert main(["--root", str(root), "--json", "message", "show", final["message_id"]]) == 0
    shown = json.loads(capsys.readouterr().out)["data"]["message"]
    assert shown["body"] == checklist
    assert shown["reply_to_message_id"] == parent_id


def test_git_assignment_delivery_preserves_unknown_without_resend(active, monkeypatch, capsys, tmp_path):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    _ctx, _task, assigned = _assigned(root)
    root, package, snapshot = _git_generated(active, monkeypatch)
    body = tmp_path / "git-assignment.txt"
    body.write_text("Private Git assignment")
    calls = []
    real = assignment_delivery.deliver
    def injected(*args, **kwargs):
        def transport(*_, **native):
            calls.append(native["body"])
            return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
        return real(*args, transport=transport, **kwargs)
    monkeypatch.setattr(assignment_delivery, "deliver", injected)
    argv = (assigned.assignment_id, "--file", str(body), "--request-id", str(uuid4()))
    session = str(uuid4())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    first = _delivery_call(capsys, root, *argv, expected=5)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", str(uuid4()))
    replay = _delivery_call(capsys, root, *argv, expected=5)
    with sqlite3.connect(db_file(root)) as conn:
        assert conn.execute("SELECT sender_session_uid FROM communications WHERE assignment_id=?",
                            (assigned.assignment_id,)).fetchall() == [(derive_session_uid(session),)]
    assert first["release_id"] is None
    assert first["data"]["source_revision"] == package.source_revision
    assert first["data"]["config_fingerprint"] == snapshot["fingerprint"]
    assert replay["data"]["message_id"] == first["data"]["message_id"]
    assert replay["data"]["replayed"] and len(calls) == 1


def test_reports_submit_cli_records_session_and_replays_after_clear(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation, bot="worker")
    calls = []
    _native(monkeypatch, calls, operation="send_unlinked_report")
    args = ["--root", str(root), "--json", "fleet", "reports", "submit", "--status", "progress",
            "--summary", "Session CLI canary", "--request-id", str(uuid4())]
    session = str(uuid4())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    assert main(args) == 5
    assert not json.loads(capsys.readouterr().out)["data"]["replayed"]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", str(uuid4()))
    assert main(args) == 5
    assert json.loads(capsys.readouterr().out)["data"]["replayed"]
    assert len(calls) == 1
    with sqlite3.connect(db_file(root)) as conn:
        assert conn.execute("SELECT sender_session_uid FROM communications").fetchone()[0] == derive_session_uid(session)
