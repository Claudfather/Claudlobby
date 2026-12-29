"""Held public message-read grammar and facade over an active private Plane."""

import builtins
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
import stat

import pytest

from claudlobby.__main__ import main
from claudlobby.plane.db import db_file
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.registries import FIELD_POLICY
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — activation and short socket root
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_task_read_cli import active  # noqa: F401 — active release fixture


def _call(capsys, root, *argv, expected=0):
    assert main(["--root", str(root), "--json", "message", *argv]) == expected
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == 1 and result["request_id"] is None
    assert result["command"] == "message." + argv[0]
    assert result["ok"] is (expected == 0)
    return result


def _generated(monkeypatch, root, bot):
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(root))
    monkeypatch.setenv("FLEET_NAME", "example")
    monkeypatch.setenv("BOT_ID", bot)


def _communication(root, number, *, sender, recipient, reply_to=None, privacy="metadata",
                   occurred_at=None, kind="chat", body="private message body"):
    message_id = f"msg_{number:032x}"
    # Capture is selected by host policy, never by a sender's payload field.
    (root / "state/plane/capture.json").write_text(json.dumps({"*": privacy}))
    payload = {"msg_id": message_id, "sender": sender, "recipient": recipient,
               "recipient_raw": recipient, "message_class": kind, "body": body,
               "privacy": "full"}
    if reply_to is not None:
        payload["reply_to_msg_id"] = reply_to
    event = {"event_type": "communication", "fleet": sender.split(":", 1)[1].split("/", 1)[0],
             "emitter": "message-read-fixture", "payload": payload}
    if occurred_at is not None:
        event["occurred_at"] = occurred_at
    emit_batch(root, [event], require_commit=True)
    return message_id


def _transmission(root, message_id, *, fleet, state):
    digest = "sha256:" + "a" * 64
    payload = {"msg_id": message_id, "attempt_no": 1, "carrier": "tmux",
               "destination": "bot:example/worker", "state": state}
    if state == "received":
        payload.update(received_bytes=12, received_sha256=digest)
    else:
        payload.update(wire_bytes=12, wire_sha256=digest)
    emit_batch(root, [{"event_type": "transmission", "fleet": fleet,
                       "emitter": "message-read-fixture", "payload": payload}], require_commit=True)


def _counts(root):
    with sqlite3.connect(db_file(root)) as conn:
        return (conn.execute("SELECT COUNT(*) FROM identity_registry").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0])


def _readers_for_test_process(package, monkeypatch):
    """Keep native reader imports beside the package pytest actually executes.

    current_runtime supplies the real private Git/config authority; its minimal
    Python tree is not the interpreter running these in-process CLI tests.
    """
    from pathlib import Path
    from claudlobby import brief
    from claudlobby.paths import load_lib_module

    native = Path(brief.__file__).resolve().parent / "_runtime_scripts"
    for name in ("dispatch-overdue.py", "plane-readers.py"):
        assert (native / name).read_bytes() == (package.runtime_native / name).read_bytes()
    def doors(paths):
        assert paths.package == package
        return load_lib_module(native, "dispatch-overdue.py")
    monkeypatch.setattr(brief, "load_dispatch_doors", doors)


def test_report_list_pages_ingest_order_and_discloses_capture(active, monkeypatch, capsys):  # noqa: F811
    from claudlobby import brief
    from claudlobby.activation_identity import read_current_identity_bindings
    from claudlobby.report_cursors import decode_cursor
    from claudlobby.report_payload import ReportPayload, encode_report_facts

    root, host = active
    _readers_for_test_process(host.package, monkeypatch)
    _generated(monkeypatch, root, "manager")
    capture = root / "state/plane/capture.json"
    for number, at, privacy, report in (
        (1, "2026-09-28T12:00:00Z", "full", ReportPayload("completed", summary="Visible result")),
        (2, "2026-09-27T12:00:00Z", "metadata", ReportPayload(
            "failed", reason="Private reason", pr_url="https://github.com/o/r/pull/1",
            pr_role="reviewed")),
    ):
        capture.write_text(json.dumps({"*": privacy}))
        facts = encode_report_facts(
            report, fleet="example", sender="bot:example/worker",
            recipient="bot:example/manager", msg_id=f"msg_{number:032x}",
            event_ids=(f"ev_{number * 2:032x}", f"ev_{number * 2 + 1:032x}"),
            occurred_at=at)
        emit_batch(root, facts, require_commit=True)
    before = _counts(root)

    def listed(*flags, expected=0):
        assert main(["--root", str(root), "--json", "fleet", "reports", "list", *flags]) == expected
        result = json.loads(capsys.readouterr().out)
        assert result["command"] == "fleet.reports.list" and result["request_id"] is None
        assert result["release_id"] == None
        return result

    first = listed("--unacknowledged", "--limit", "1")["data"]
    assert [row["message_id"] for row in first["items"]] == [f"msg_{1:032x}"]
    first_item = first["items"][0]
    assert set(first_item) == {"message_id", "author", "occurred_at", "ingest_seq",
                               "task_id", "historical_task_reference", "assignment_id",
                               "task_event", "status", "summary", "report", "evidence",
                               "workstream_id"}
    assert (first_item["author"], first_item["task_id"], first_item["status"]) == (
        "worker", None, "completed")
    assert first_item["report"]["state"] == "captured"
    assert first["next_cursor"] == first["ack_cursor"] and first["ack_available"] is True
    key = root / "state/report-cursor.key"
    assert key.is_file() and stat.S_IMODE(key.stat().st_mode) == 0o600
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    identity = {"host_uid": bindings["host_uid"], "fleet_uid": bindings["fleet_uid"],
                "viewer_uid": first["viewer_uid"], "source_revision": host.snapshot["revision"],
                "config_fingerprint": host.snapshot["fingerprint"]}
    second = listed("--unacknowledged", "--limit", "1", "--cursor", first["next_cursor"])["data"]
    assert [row["message_id"] for row in second["items"]] == [f"msg_{2:032x}"]
    assert second["items"][0]["report"]["state"] == "withheld"
    assert second["items"][0]["summary"] == "" and second["next_cursor"] is None
    assert second["ack_cursor"] and second["ack_available"] is True
    assert second["items"][0]["historical_task_reference"] is None
    assert second["items"][0]["evidence"]["pr_url"] == "https://github.com/o/r/pull/1"
    assert second["items"][0]["evidence"]["pr_role"] == "reviewed"
    assert "Private reason" not in json.dumps(second)
    prefix = decode_cursor(root, second["ack_cursor"], identity=identity)
    assert (prefix.count, prefix.prior_seq, prefix.prior_ack_seq,
            prefix.through_seq, prefix.through_message_id, prefix.through_ts) == (
                2, None, None, second["items"][0]["ingest_seq"],
                second["items"][0]["message_id"], second["items"][0]["occurred_at"])
    tampered = ("A" if first["ack_cursor"][0] != "A" else "B") + first["ack_cursor"][1:]
    assert listed("--unacknowledged", "--cursor", tampered,
                  expected=2)["error"]["code"] == "invalid_argument"
    assert listed("--unacknowledged", "--status", "failed")["data"]["ack_cursor"] is None
    assert listed("--status", "failed", "--limit", "1", "--cursor", first["next_cursor"],
                  expected=2)["error"]["code"] == "invalid_argument"

    for key in ("BOT_ID", "FLEET_NAME", "CLAUDLOBBY_ROOT"):
        monkeypatch.delenv(key)
    ordinary_page = listed("--limit", "1")["data"]
    assert ordinary_page["viewer"] is ordinary_page["viewer_uid"] is None
    assert ordinary_page["ack_cursor"] is None and ordinary_page["ack_available"] is False
    assert [row["message_id"] for row in ordinary_page["items"]] == [f"msg_{1:032x}"]
    assert ordinary_page["next_cursor"]
    ordinary_next = listed("--limit", "1", "--cursor", ordinary_page["next_cursor"])["data"]
    assert [row["message_id"] for row in ordinary_next["items"]] == [f"msg_{2:032x}"]
    ordinary = listed("--status", "failed")["data"]
    assert ordinary["viewer"] is ordinary["viewer_uid"] is None
    assert [row["message_id"] for row in ordinary["items"]] == [f"msg_{2:032x}"]
    assert ordinary["items"][0]["report"]["state"] == "withheld"
    assert ordinary["ack_cursor"] is None and ordinary["ack_available"] is False
    assert main(["--root", str(root), "fleet", "reports", "list", "--status", "failed"]) == 0
    plain = capsys.readouterr().out
    assert "[content withheld]" in plain and "capture policy" in plain
    assert "future records" in plain and "cannot recover" in plain
    assert "Private reason" not in plain
    empty = listed("--since", "2026-09-29T00:00:00Z")["data"]
    assert empty["items"] == [] and empty["next_cursor"] is None
    with monkeypatch.context() as patch:
        patch.setattr(brief, "plane_session", lambda paths, fleet: (None, "plane db unreadable: SECRET-storage-error"))
        unavailable = listed("--since", "2026-09-29T00:00:00Z", expected=6)
    assert unavailable["ok"] is False and unavailable["error"]["code"] == "unavailable"
    assert unavailable["data"] == {}
    assert "unreadable" in unavailable["error"]["hint"]
    assert "plane status" in unavailable["error"]["hint"]
    assert "SECRET-storage-error" not in json.dumps(unavailable)
    for note, says in (("no plane db at /private/example", "No Plane database"),
                       ("the matcher installed at /private/example is unreadable", "Plane reader is unavailable"),
                       ("the plane at /private/example holds no bot of fleet 'example'", "no recorded bot roster")):
        with monkeypatch.context() as patch:
            patch.setattr(brief, "plane_session", lambda paths, fleet, note=note: (None, note))
            refusal = listed(expected=6)
        assert says in refusal["error"]["hint"] and "plane status" in refusal["error"]["hint"]
    refused = listed("--unacknowledged", expected=4)["error"]
    assert refused["code"] == "conflict" and "generated viewer" in refused["message"]
    _generated(monkeypatch, root, "manager")
    assert listed("--unacknowledged", "--cursor", ordinary_page["next_cursor"],
                  expected=2)["error"]["code"] == "invalid_argument"
    assert _counts(root) == before


def test_cross_fleet_participant_capture_and_receipt_proof(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    parent = _communication(root, 1, sender="bot:other/worker", recipient="bot:example/worker")
    before = _counts(root)
    _generated(monkeypatch, root, "worker")
    shown = _call(capsys, root, "show", parent)
    assert shown["release_id"] == None
    message = shown["data"]["message"]
    assert message["sender"]["alias"] == "bot:other/worker"
    assert message["destination"]["alias"] == "bot:example/worker"
    assert message["content"] == "withheld" and message["body"] is None
    assert "private message body" not in json.dumps(shown)
    assert main(["--root", str(root), "message", "show", parent]) == 0
    plain = capsys.readouterr().out
    assert "[content withheld]" in plain and "private message body" not in plain

    _generated(monkeypatch, root, "manager")
    assert _call(capsys, root, "show", parent, expected=3)["error"]["code"] == "not_found"
    _generated(monkeypatch, root, "worker")
    no_history = _call(capsys, root, "receipt", parent, "--destination", "worker", expected=9)
    assert no_history["data"]["receipt_observation"] == "no_history"
    assert no_history["data"]["integrity_verdict"] == "unknown"
    assert no_history["data"]["root"] == str(root)
    assert _call(capsys, root, "receipt", parent, "--destination", "other/worker",
                 expected=2)["error"]["code"] == "invalid_argument"
    assert _counts(root) == before

    _transmission(root, parent, fleet="example", state="received")
    pending = _call(capsys, root, "receipt", parent, expected=8)
    assert pending["error"]["retryable"] is True
    assert (pending["data"]["receipt_observation"], pending["data"]["integrity_verdict"]) == (
        "received", "unconfirmed")
    _transmission(root, parent, fleet="other", state="pane_submitted")
    verified = _call(capsys, root, "receipt", parent)
    assert verified["data"]["integrity_verdict"] == "delivered"
    assert verified["data"]["sender"]["alias"] == "bot:other/worker"

    captured = _communication(root, 4, sender="bot:other/worker",
                              recipient="bot:example/worker", privacy="full")
    assert main(["--root", str(root), "message", "show", captured]) == 0
    assert "private message body" in capsys.readouterr().out


def test_message_list_pages_visible_ties_and_filters_without_bodies(active, monkeypatch, capsys):
    root, host = active
    at = "2026-09-28T12:00:00Z"
    parties = {"sender": "bot:other/worker", "recipient": "bot:example/worker", "privacy": "full"}
    first = _communication(root, 3, occurred_at=at, **parties)
    second = _communication(root, 2, occurred_at="2026-09-28T08:00:00-04:00", reply_to=first, **parties)
    _communication(root, 4, occurred_at=at, kind="notice", **parties)
    after = _communication(root, 5, occurred_at="2026-09-28T12:00:01Z", **parties)
    _communication(root, 6, occurred_at="2026-09-28T11:00:00.999999Z", **parties)
    foreign = _communication(root, 7, occurred_at=at, sender="bot:other/worker",
                             recipient="bot:other/manager")
    _transmission(root, first, fleet="other", state="pane_submitted")
    _transmission(root, first, fleet="example", state="received")
    before = _counts(root)
    _generated(monkeypatch, root, "worker")
    window = ("--since", "1h", "--until", "2026-09-28T12:00:01Z")
    filters = ("--from", "other/worker", "--to", "worker", "--kind", "chat")
    page = _call(capsys, root, "list", *window, *filters, "--limit", "1")["data"]
    assert page["source_revision"] == host.snapshot["revision"]
    item, = page["items"]
    assert item["message_id"] == first and page["next_cursor"]
    assert item["receipt_observation"] == "received" and item["integrity_verdict"] == "delivered"
    assert item["received_at"]
    shown = _call(capsys, root, "show", first)["data"]["message"]
    for field in ("message_id", "occurred_at", "sender", "destination", "message_class", "reply_to_message_id"):
        assert item[field] == shown[field]
    assert "private message body" in shown["body"]
    assert "body" not in item and "private message body" not in json.dumps(page)
    cursor = ("--cursor", page["next_cursor"])
    page_two = _call(capsys, root, "list", *window, *filters, *cursor, "--limit", "1")["data"]
    item, = page_two["items"]
    assert item["message_id"] == second and item["reply_to_message_id"] == first
    assert item["receipt_observation"] == "missing" and item["integrity_verdict"] == "unknown"
    assert item["received_at"] is None and page_two["next_cursor"] is None
    assert _call(capsys, root, "list", *window, *cursor, expected=2)["error"]["code"] == "invalid_argument"
    assert _call(capsys, root, "list", *window, "--cursor", "broken!", expected=2)["error"]["code"] == "invalid_argument"
    assert _call(capsys, root, "show", after)["ok"]  # readable, but past the window

    _generated(monkeypatch, root, "manager")
    assert _call(capsys, root, "list", *window, *filters)["data"]["items"] == []
    assert _call(capsys, root, "list", *window, *filters, *cursor, expected=2)["error"]["code"] == "invalid_argument"
    for denied in (first, foreign):
        assert _call(capsys, root, "show", denied, expected=3)["error"]["code"] == "not_found"

    _generated(monkeypatch, root, "worker")
    assert main(["--root", str(root), "message", "list", "--json", *window, "--to", "other/manager"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["items"] == []
    for flags in (("--since", "8d"), ("--since", "bad"), ("--limit", "101"), ("--kind", "bad")):
        assert _call(capsys, root, "list", *window, *flags, expected=2)["error"]["code"] == "invalid_argument"
    assert _counts(root) == before


def test_message_list_answers_for_the_first_day_of_the_calendar(active, monkeypatch, capsys):  # noqa: F811
    """No day comes before it, so the list reads the record from its first row on."""
    root, _ = active
    parties = {"sender": "bot:other/worker", "recipient": "bot:example/worker"}
    first = _communication(root, 1, occurred_at="0001-01-01T12:00:00Z", **parties)
    _communication(root, 2, occurred_at="2026-09-28T12:00:00Z", **parties)
    _generated(monkeypatch, root, "worker")
    window = ("--since", "0001-01-01T00:00:00Z", "--until", "0001-01-02T00:00:00Z")
    assert [item["message_id"] for item in _call(capsys, root, "list", *window)["data"]["items"]] == [first]


def test_reply_wait_facade_and_read_only_context_refusal(active, monkeypatch, capsys):  # noqa: F811
    from claudlobby import message_queries

    root, host = active
    parent = _communication(root, 2, sender="bot:other/worker", recipient="bot:example/worker")
    _generated(monkeypatch, root, "worker")
    with monkeypatch.context() as patch:
        patch.setattr(message_queries, "wait_for_reply", lambda _ctx, mid, *, timeout:
                      message_queries.ReplyObservation(mid, None, 8, "timeout", "no direct reply yet"))
        timed = _call(capsys, root, "wait", parent, "--for", "reply", "--timeout", "1", expected=8)
    assert timed["release_id"] == None
    assert timed["data"] == {"message_id": parent, "reply": None,
        "source_revision": host.snapshot["revision"], "config_fingerprint": host.snapshot["fingerprint"]}
    assert timed["error"]["retryable"] is True
    reply = _communication(root, 3, sender="bot:example/worker", recipient="bot:other/worker",
                           reply_to=parent)
    observed = _call(capsys, root, "wait", parent, "--for", "reply", "--timeout", "1")
    assert observed["data"]["reply"]["message_id"] == reply

    monkeypatch.delenv("BOT_ID")
    monkeypatch.delenv("FLEET_NAME")
    monkeypatch.setattr("claudlobby.operation_context._local_operator_alias", lambda: "human:unrecorded")
    before = _counts(root)
    missing = _call(capsys, root, "show", parent, expected=6)
    assert missing["error"]["code"] == "unavailable"
    assert "do not register" in missing["error"]["message"]
    assert _counts(root) == before
    _generated(monkeypatch, root, "worker")
    offline = root / "plane-db-offline"
    db_file(root).rename(offline)
    for args in (("show", parent), ("receipt", parent)):
        unavailable = _call(capsys, root, *args, expected=6)
        assert unavailable["error"]["code"] == "unavailable"
        assert unavailable["error"]["retryable"] is True
    assert not db_file(root).exists()


_WAIT = ("--for", "reply", "--timeout", "1")
_BODY_CAP = FIELD_POLICY[("communication", "body")]["cap"]


def _asked(root, number=2, **reply):
    """A question of another fleet's worker, and with `reply` the answer it got."""
    question = _communication(root, number, sender="bot:other/worker", recipient="bot:example/worker")
    if not reply:
        return question
    return question, _communication(root, 3, sender="bot:example/worker", recipient="bot:other/worker",
                                    reply_to=question, **reply)


def test_message_wait_prints_the_reply_it_waited_for(active, monkeypatch, capsys):  # noqa: F811
    root, _ = active
    body = "Both pages are ready.\n\tThe second one" + chr(27) + "c still needs\r a picture." + chr(0x202e) + "\n"
    question, reply = _asked(root, body=body, privacy="full")
    _generated(monkeypatch, root, "worker")
    before = _counts(root)
    assert main(["--root", str(root), "message", "wait", question, *_WAIT]) == 0
    assert capsys.readouterr().out == (
        f"{question}\t{reply}\n"
        f"{reply}\tbot:example/worker\tbot:other/worker\tcaptured\n"
        "Both pages are ready.\n\tThe second one\\u001bc still needs\\r a picture.\\u202e\n\n")
    answered = _call(capsys, root, "wait", question, *_WAIT)["data"]
    assert set(answered) == {"message_id", "reply", "source_revision", "config_fingerprint"}
    assert answered["reply"]["body"] == body
    assert _counts(root) == before


@pytest.mark.parametrize(("recorded", "content", "words"), [
    ({"privacy": "metadata"}, "withheld", ["[content withheld]"]),
    ({"privacy": "full", "body": "x" * (_BODY_CAP + 1)}, "partial", ["x" * _BODY_CAP, "[content partial]"]),
], ids=("withheld", "partial"))
def test_message_wait_says_when_the_reply_is_not_whole(active, monkeypatch, capsys,  # noqa: F811
                                                       recorded, content, words):
    root, _ = active
    question, reply = _asked(root, **recorded)
    _generated(monkeypatch, root, "worker")
    assert main(["--root", str(root), "message", "wait", question, *_WAIT]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{question}\t{reply}", f"{reply}\tbot:example/worker\tbot:other/worker\t{content}", *words]


def test_message_wait_names_the_full_id_before_the_reply(active, monkeypatch, capsys):  # noqa: F811
    root, _ = active
    question, reply = _asked(root, int("5" * 32, 16), privacy="full")
    _generated(monkeypatch, root, "worker")
    assert main(["--root", str(root), "message", "wait", question[:12], *_WAIT]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{question}\t{reply}", f"resolved from prefix {question[:12]}: {question}",
        f"{reply}\tbot:example/worker\tbot:other/worker\tcaptured", "private message body"]


def test_message_wait_without_a_reply_prints_no_words(active, monkeypatch, capsys):  # noqa: F811
    root, _ = active
    question = _asked(root)
    _generated(monkeypatch, root, "worker")
    assert main(["--root", str(root), "message", "wait", question, *_WAIT]) == 8
    captured = capsys.readouterr()
    assert captured.out == "" and "direct reply not observed within 1.0s" in captured.err


def test_help_does_not_import_message_query_owner(monkeypatch, capsys):
    original = builtins.__import__

    def reject(name, *args, **kwargs):
        if name.endswith(("message_read", "message_queries")):
            raise ImportError("read dependency loaded during help")
        return original(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "__import__", reject)
        with pytest.raises(SystemExit) as exited:
            main(["message", "receipt", "--help"])
        assert exited.value.code == 0
        assert "--wait" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exited:
        main(["--json", "message", "wait", "--bad=private-value"])
    assert exited.value.code == 2
    syntax = json.loads(capsys.readouterr().out)
    assert syntax["command"] == "message.wait"
    assert syntax["error"]["code"] == "invalid_argument"
    assert "private-value" not in json.dumps(syntax)


def test_git_message_read_keeps_private_viewer_gate_and_honest_provenance(active, monkeypatch, capsys):
    from tests.test_task_read_cli import _use_git_current
    root = active[0]
    message_id = _communication(root, 902, sender="bot:example/manager", recipient="bot:example/worker")
    root, package, snapshot = _use_git_current(active, monkeypatch)
    _generated(monkeypatch, root, "worker")
    result = _call(capsys, root, "show", message_id)
    assert result["release_id"] is None
    assert result["data"]["config_fingerprint"] == snapshot["fingerprint"]
    assert result["data"]["source_revision"] == package.source_revision
    _generated(monkeypatch, root, "observer")
    denied = _call(capsys, root, "show", message_id, expected=4)
    assert denied["ok"] is False


def test_git_report_cursor_binds_revision_and_config_and_legacy_shape_is_unchanged(tmp_path):
    from claudlobby.report_cursors import _identity, CursorError
    git = {"host_uid": "host-example", "fleet_uid": "fleet-example", "viewer_uid": "actor-example",
           "source_revision": "a" * 40, "config_fingerprint": "b" * 64}
    assert _identity(git) == git
    legacy = {"host_uid": "host-example", "fleet_uid": "fleet-example", "viewer_uid": "actor-example",
              "release_id": "r-example", "activation_id": "a-example", "plan_id": "p-example"}
    assert _identity(legacy) == legacy
    with pytest.raises(CursorError):
        _identity({**git, "release_id": "r-example"})
    with pytest.raises(CursorError):
        _identity({**git, "config_fingerprint": None})


def test_git_report_pages_and_ack_bind_same_current_config_and_replay_once(active, monkeypatch, capsys):
    from uuid import uuid4
    from claudlobby import active_config
    from claudlobby.report_payload import ReportPayload, encode_report_facts
    from tests.test_task_read_cli import _use_git_current
    root = active[0]
    (root / "state/plane/capture.json").write_text('{"*":"full"}')
    for number in (910, 911):
        emit_batch(root, encode_report_facts(ReportPayload("completed", summary="Git report"),
            fleet="example", sender="bot:example/worker", recipient="bot:example/manager",
            msg_id=f"msg_{number:032x}", event_ids=(f"ev_{number * 2:032x}", f"ev_{number * 2 + 1:032x}"),
            occurred_at="2026-10-01T12:00:00Z"), require_commit=True)
    root, package, snapshot = _use_git_current(active, monkeypatch)
    _readers_for_test_process(package, monkeypatch)
    _generated(monkeypatch, root, "manager")
    def call(*args, expected=0):
        assert main(["--root", str(root), "--json", "fleet", "reports", *args]) == expected
        return json.loads(capsys.readouterr().out)
    first = call("list", "--unacknowledged", "--limit", "1")
    assert first["release_id"] is None and first["data"]["source_revision"] == package.source_revision
    second = call("list", "--unacknowledged", "--limit", "1", "--cursor", first["data"]["next_cursor"])
    assert len(second["data"]["items"]) == 1
    request = str(uuid4())
    cursor = second["data"]["ack_cursor"]
    ack = call("ack", "--through", cursor, "--request-id", request)
    assert ack["data"]["count"] == 2 and ack["data"]["replayed"] is False
    assert ack["data"]["config_fingerprint"] == snapshot["fingerprint"]
    replay = call("ack", "--through", cursor, "--request-id", request)
    assert replay["data"]["replayed"] is True
    changed = json.loads(json.dumps(snapshot))
    changed["fleets"]["example"]["fleet"] += "\n# next reviewed epoch\n"
    changed["fingerprint"] = active_config._fingerprint(changed)
    active_config.publish_current_config(changed, installation=package.installation,
                                         expected_previous=snapshot["fingerprint"])
    mismatch = call("list", "--unacknowledged", "--cursor", cursor, expected=2)
    assert mismatch["error"]["code"] == "invalid_argument"


_HOUR = ("--since", "1h", "--until", "2026-09-28T12:00:01Z")


def _plain(capsys, root, *argv):
    """The lines `message list` prints without --json."""
    assert main(["--root", str(root), "message", "list", *argv]) == 0
    return capsys.readouterr().out.splitlines()


def _listed(capsys, root, *argv):
    data = _call(capsys, root, "list", *argv)["data"]
    return [item["message_id"] for item in data["items"]], data["next_cursor"]


def _five(root):
    """Five messages of one worker, newest first: confirmed, sent and not confirmed, to a person, from another
    fleet with nothing sent, and arrived short."""
    ids = []
    for number, minute, sender, recipient, kind in (
            (1, 50, "bot:example/manager", "bot:example/worker", "task_request"),
            (2, 40, "bot:example/worker", "bot:example/manager", "report"),
            (3, 30, "bot:example/worker", "human:sam", "answer"),
            (4, 20, "bot:other/worker", "bot:example/worker", "chat"),
            (5, 10, "bot:other/manager", "bot:example/worker", "chat")):
        ids.append(_communication(root, number, sender=sender, recipient=recipient, kind=kind, privacy="full",
                                  occurred_at=f"2026-09-28T11:{minute}:00Z"))
    _transmission(root, ids[0], fleet="example", state="pane_submitted")
    _transmission(root, ids[4], fleet="other", state="pane_submitted")  # the sender's fleet records the send
    _transmission(root, ids[1], fleet="example", state="pane_submitted")
    _transmission(root, ids[0], fleet="example", state="received")
    emit_batch(root, [{"event_type": "transmission", "fleet": "example", "emitter": "message-read-fixture",
                       "payload": {"msg_id": ids[4], "attempt_no": 1, "carrier": "tmux", "state": "received",
                                   "destination": "bot:example/worker", "received_bytes": 3,
                                   "received_sha256": "sha256:" + "b" * 64}}], require_commit=True)
    return ids


def test_message_list_reads_as_one_line_per_message(active, monkeypatch, capsys):  # noqa: F811
    root, _ = active
    ids = _five(root)
    _generated(monkeypatch, root, "worker")
    monkeypatch.setattr("claudlobby.plain_words.local_zone", lambda: timezone.utc)
    before = _counts(root)
    lines = _plain(capsys, root, *_HOUR)
    assert lines == [
        f"{ids[0]}\t2026-09-28 11:50 UTC\tmanager\tworker\ttask_request\treceived\tdelivered",
        f"{ids[1]}\t2026-09-28 11:40 UTC\tworker\tmanager\treport\tno_history\tunconfirmed",
        f"{ids[2]}\t2026-09-28 11:30 UTC\tworker\thuman:sam\tanswer\tnot_applicable\tnot_applicable",
        f"{ids[3]}\t2026-09-28 11:20 UTC\tother/worker\tworker\tchat\tmissing\tunknown",
        f"{ids[4]}\t2026-09-28 11:10 UTC\tother/manager\tworker\tchat\treceived\ttruncated",
        "Messages on this page: 5, since 2026-09-28 11:00 UTC until 2026-09-28 12:00 UTC. This is the last page."]
    assert "private message body" not in "\n".join(lines)
    # One digit of a second: the query takes it, and Python 3.10 alone would not.
    assert _plain(capsys, root, "--since", "1h", "--until", "2026-09-28T12:00:00.5Z") == lines
    assert _counts(root) == before


def test_message_list_not_arrived_is_asked_before_paging(active, monkeypatch, capsys):  # noqa: F811
    root, _ = active
    ids = _five(root)
    _generated(monkeypatch, root, "worker")
    monkeypatch.setattr("claudlobby.plain_words.local_zone", lambda: timezone.utc)
    # To a bot with no receipt on record: not the person's, and not the one that arrived short.
    assert _listed(capsys, root, *_HOUR, "--not-arrived") == ([ids[1], ids[3]], None)
    first, cursor = _listed(capsys, root, *_HOUR, "--not-arrived", "--limit", "1")
    assert first == [ids[1]] and cursor
    assert _listed(capsys, root, *_HOUR, "--not-arrived", "--limit", "1", "--cursor", cursor) == ([ids[3]], None)
    refused = _call(capsys, root, "list", *_HOUR, "--cursor", cursor, expected=2)
    assert refused["error"]["code"] == "invalid_argument"
    lines = _plain(capsys, root, *_HOUR, "--not-arrived", "--limit", "1")
    assert lines[0].startswith(ids[1] + "\t") and lines[1:] == [
        "Messages on this page: 1, since 2026-09-28 11:00 UTC until 2026-09-28 12:00 UTC. "
        "The list goes on: --cursor continues it.", f"next_cursor: {cursor}"]


def test_message_list_takes_the_last_day_when_no_time_is_given(active, monkeypatch, capsys):  # noqa: F811
    root, _ = active
    now = datetime.now(timezone.utc)
    parties = {"sender": "bot:example/manager", "recipient": "bot:example/worker"}
    recent = _communication(root, 1, occurred_at=(now - timedelta(hours=23)).isoformat(), **parties)
    _communication(root, 2, occurred_at=(now - timedelta(hours=25)).isoformat(), **parties)
    _generated(monkeypatch, root, "worker")
    assert _listed(capsys, root) == ([recent], None)
    line, summary = _plain(capsys, root)
    assert line.startswith(recent + "\t")
    assert summary.startswith("Messages on this page: 1, since ") and summary.endswith(". This is the last page.")
    empty, = _plain(capsys, root, "--from", "worker")
    assert empty.startswith("Messages on this page: 0, since ") and empty.endswith(". This is the last page.")


def test_message_list_words_a_queued_proof_as_receipt_does(active, monkeypatch, capsys):  # noqa: F811
    from claudlobby.message_queries import QueuedProof

    root, _ = active
    _communication(root, 1, sender="bot:example/manager", recipient="bot:example/worker",
                   occurred_at="2026-09-28T11:30:00Z")
    _generated(monkeypatch, root, "worker")
    monkeypatch.setattr("claudlobby.message_queries.queued_transmission_proof",
                        lambda *args, **kwargs: QueuedProof("pending"))
    assert _plain(capsys, root, *_HOUR)[0].endswith("\tunavailable\tunknown")
    item, = _call(capsys, root, "list", *_HOUR)["data"]["items"]
    assert item["receipt_observation"] == "pending"  # --json keeps its own word


def test_message_list_json_keeps_its_fields(active, monkeypatch, capsys):  # noqa: F811
    root, _ = active
    _five(root)
    _generated(monkeypatch, root, "worker")
    assert main(["--root", str(root), "message", "list", "--json", *_HOUR]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert "since_at" not in data and {"items", "next_cursor", "source_revision"} <= set(data)
    assert set(data["items"][0]) == {
        "message_id", "occurred_at", "sender", "destination", "message_class", "reply_to_message_id",
        "receipt_observation", "integrity_verdict", "received_at"}


def test_message_list_at_the_first_day_of_the_calendar_reads_as_lines(active, monkeypatch, capsys):  # noqa: F811
    """A zone behind UTC has no time for that day, so it is written in UTC."""
    root, _ = active
    first = _communication(root, 1, sender="bot:other/worker", recipient="bot:example/worker",
                           occurred_at="0001-01-01T00:00:00Z")
    _generated(monkeypatch, root, "worker")
    monkeypatch.setattr("claudlobby.plain_words.local_zone", lambda: timezone(timedelta(hours=-5), "EST"))
    line, summary = _plain(capsys, root, "--since", "0001-01-01T00:00:00Z", "--until", "0001-01-02T00:00:00Z")
    # A year below 1000 is written with or without its zeros, as the system writes it.
    assert re.match(rf"{first}\t0*1-01-01 00:00 UTC\t", line)
    assert re.search(r"since 0*1-01-01 00:00 UTC until 0*1-01-01 19:00 EST\.", summary)


def test_message_list_help_names_the_columns_in_order(capsys):
    try:
        status = main(["message", "list", "--help"])
    except SystemExit as ended:
        status = ended.code
    words = " ".join(capsys.readouterr().out.split())
    assert status == 0
    assert "ID, time, from, to, kind, receipt observation, integrity verdict" in words
