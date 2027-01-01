"""A person answers a bot's question from the website, through the real service with a stand-in for the bot."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from threading import Event, Thread
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import (application_questions, message_operations, message_transport, operation_context,
                        task_operations as tasks, task_permissions, task_questions)
from claudlobby.__main__ import main
from claudlobby.message_transport import SESSION_ABSENT, TransportOutcome
from claudlobby.plane import owner_answers, question_reads
from claudlobby.plane.db import connect_ro, db_file
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.owner_source import bind_source
from claudlobby.task_queries import list_task_escalations
from tests.connected_session import owner_service, post_action, renew
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_message_write_cli import _generated
from tests.test_plane_owner_messages import gateway, native_receiver  # noqa: F401
from tests.test_task_read_cli import active  # noqa: F401

NO = {"state": "denied"}
PERSON = "human:paired-owner"


class Site:
    """The website's connection for one person, and one question from the bot ``worker``."""

    def __init__(self, gateway, patch):  # noqa: F811
        self.adapter, self.reader, self.owner, self.ctx, _ = gateway
        self.root, self.store, self.patch = self.adapter.root, self.adapter.access.access, patch
        bind_source(self.root)
        self.app, self.client, self.person = owner_service(self.root, self.adapter.package, self.reader)
        self.real, self.sent = message_operations.send_message, native_receiver(patch)
        self.lead = replace(self.ctx, caller=self.ctx.bots["manager"], caller_fleet_uid=self.ctx.fleet_uid)
        self.worker = replace(self.lead, caller=self.ctx.bots["worker"])
        self.task = tasks.assign(self.lead, str(uuid4()), tasks.admit(
            self.lead, str(uuid4()), title="List the hours").task_id, bot_id="worker")
        self.id = self.ask("Open on Sundays?")

    def ask(self, question):
        tasks.escalate(self.worker, str(uuid4()), self.task.task_id, question=question)
        with closing(connect_ro(db_file(self.root))) as conn:
            return list_task_escalations(conn, fleet_uid=self.ctx.fleet_uid).items[-1].event_id

    def allow(self):
        self.grant = self.store.allow_answers(expected_owner=self.owner, fleet_uid=self.ctx.fleet_uid,
                                              actor_uid=self.ctx.caller.uid, actor_alias=self.ctx.caller.alias)
        return self

    def revoke(self):
        self.store.revoke_answers(expected_owner=self.owner, fleet_uid=self.ctx.fleet_uid)

    def context(self):
        return post_action(self.client, "context", {"room": "example", "kind": "answer"})

    def press(self, body="Yes, until noon.", **change):
        """The fields of one press, as the page would send them."""
        return {"request_id": str(uuid4()), "kind": "answer", "scope": self.context().json()["scope"],
                "target": {"recipient": self.worker.caller.uid, "task_id": self.task.task_id, "question_id": self.id},
                "submitted_at": "2027-01-15T08:00:00.000Z", "body": body, **change}

    def send(self, press, status=200):
        answer = post_action(self.client, "send", press)
        assert answer.status_code == status, answer.text
        return answer.json()

    def receipt(self, press):
        return post_action(self.client, "receipt", {key: press[key] for key in press if key != "body"}).json()

    def read(self, path):
        answer = self.client.get("/api/owner/connected/read/" + path)
        assert answer.status_code == 200, answer.text
        return answer.json()["data"]

    def keep_no_words(self):
        (self.root / "state/plane").mkdir(parents=True, exist_ok=True)
        (self.root / "state/plane/capture.json").write_text(json.dumps({"*": "metadata"}))
        for module in (application_questions, owner_answers):
            self.patch.setattr(module, "runs", lambda *a: True)

    def names(self, path="channel?fleet=example"):
        """Who sent each message of a room, and the question it says it answers."""
        return sorted(((message["sender_alias"], message["answers_question"])
                       for thread in self.read(path)["threads"] for message in thread["messages"]), key=str)

    def answers(self):
        with closing(connect_ro(db_file(self.root))) as conn:
            return conn.execute("SELECT count(*) FROM events WHERE emitter=?", (task_questions.EMITTER,)).fetchone()[0]

    def down(self):
        self.patch.setattr(message_operations, "send_message", _failing(self.real))
        self.patch.setattr(message_transport, "place_for_a_message", lambda *a, **k: "unknown")


def _failing(send):
    def fails(*args, **kwargs):
        return send(*args, **kwargs, clear=lambda *a, **k: None,
                    transport=lambda *a, **k: TransportOutcome("failed", reason=SESSION_ABSENT))
    return fails


@pytest.fixture
def site(gateway, monkeypatch):  # noqa: F811
    return Site(gateway, monkeypatch)


def test_a_permission_for_messages_answers_nothing_and_says_so(site):
    allowed = post_action(site.client, "context", {"room": "example"})
    refused = site.context()
    assert allowed.status_code == 200 and refused.status_code == 403
    assert refused.json() == {**NO, "code": "answers_not_allowed"}
    press = {**site.allow().press(), "body": "Yes."}
    site.revoke()
    assert site.send(press, 403) == {**NO, "effect": "not_started", "code": "answers_not_allowed"}
    site.store.revoke_messages(expected_owner=site.owner, fleet_uid=site.ctx.fleet_uid)
    assert site.context().json() == NO, "a person who may do neither learns nothing more than for a message"
    assert (site.answers(), site.sent) == (0, [])


def test_an_answer_opens_no_approval_and_its_permission_asks_for_none(site):
    """Writing and answering are all this person may do, as after a team's start. The bot's request still waits."""
    scope = task_permissions.PermissionScope("deploy", "the shop", "Only this once.")
    asked = task_permissions.request_permission(site.worker, str(uuid4()), site.task.task_id, scope=scope,
                                                reason="The shop is ready.").permission
    site.allow()
    sent = site.send(site.press("Yes, I approve it. Deploy the shop."))
    assert sent["status"] == "answered"
    with closing(connect_ro(db_file(site.root))) as conn:
        now = task_permissions.read_permission(conn, asked.permission_id, root=site.root, host_uid=site.ctx.host_uid,
                                               fleet_uid=site.ctx.fleet_uid)
    assert (asked.state, now.state, now.decided_by) == ("pending", "pending", None)
    held = site.store.local_action_status()
    assert (len(held.answer_grants), held.permission_grants, held.mission_grants) == (1, (), ())


def test_an_answer_is_recorded_once_as_the_person_this_computer_knows_and_reaches_the_bot(site):
    told = site.allow().context().json()
    assert (told["actions"], told["max_bytes"]) == (["answer"], 4000)
    assert (told["viewer_actor_uid"], told["viewer_alias"]) == (site.ctx.caller.uid, "human:paired-owner")
    press = site.press()
    first = site.send(press)
    expected = {"version": 1, **{key: press[key] for key in press if key != "body"}, "status": "answered",
                "bot": "worker", "notified": True, "waits_for": None, "later": False}
    assert first == expected == site.receipt(press) == site.send(press)
    site.client.headers["Authorization"] = "Bearer " + renew(site.store, site.reader, site.owner).token
    assert site.receipt(press) == expected
    assert (site.answers(), len(site.sent)) == (1, 1) and '{"answer": "Yes, until noon."}' in site.sent[0][1]

    other = site.send(site.press("No."))
    answer = {"text": "Yes, until noon.", "withheld": False, "by": "human:paired-owner", "via": "website"}
    assert other["status"] == "already_answered" and {**answer, "at": other["answer"]["at"]} == other["answer"]
    assert site.send({**press, "body": "No."})["status"] == "unknown", "the same press with other words"
    assert (site.answers(), len(site.sent)) == (1, 1)

    shown, = site.read(f"tasks/{site.task.task_id}?fleet=example")["task"]["questions"]
    assert (shown["question"], shown["state"], shown["cannot_answer"]) == ("Open on Sundays?", "answered", None)
    whole = {**other["answer"], "bot": "worker", "notified": True, "waits_for": None, "later": False, "chosen": None}
    assert shown["answer"] == whole and shown["choices"] is None
    assert site.read("channel?fleet=example")["answers"] == [
        {"question_id": site.id, "task_id": site.task.task_id, "asked_at": shown["at"], "question": "Open on Sundays?",
         "choices": None, "answer": whole}]
    assert "answers" not in site.read("channel") and site.read("waiting")["waiting"] == []


@pytest.mark.parametrize("wrong, status, answer", [
    ("question", 200, "not_found"), ("task", 200, "not_found"), ("recipient", 403, None), ("scope", 403, None),
    ("extra", 403, None), ("text", 403, None), ("empty", 403, "answer_empty"), ("long", 403, "answer_too_long"),
    ("control", 403, "answer_not_allowed_characters"), ("turned", 403, "answer_not_allowed_characters"),
    ("session", 403, None)])
def test_a_wrong_press_records_nothing(site, wrong, status, answer):
    press = site.allow().press()
    if wrong == "question": press["target"]["question_id"] = "ev_" + "f" * 32
    if wrong == "task": press["target"]["task_id"] = "wi_" + "f" * 32
    if wrong == "recipient": press["target"]["recipient"] = site.lead.caller.uid
    if wrong == "scope": press["scope"]["viewer"] = "0" * 64
    if wrong == "extra": press["by"] = "human:other"
    if wrong == "text": press["text"] = press.pop("body")
    if wrong == "empty": press["body"] = " \n"
    if wrong == "long": press["body"] = "é" * 2001
    if wrong == "control": press["body"] = "Yes\x1b[2J"
    if wrong == "turned": press["body"] = "Yes\u202e"
    if wrong == "session": site.client.headers["Authorization"] = "Bearer " + "x" * 43
    came = site.send(press, status)
    if status == 200:
        assert came["status"] == answer
    else:
        assert came == {**NO, "effect": "not_started", **({"code": answer} if answer else {})}
    assert (site.answers(), site.sent) == (0, [])
    assert post_action(site.client, "prepare", {**press, "kind": "answer"}).status_code == 403


def test_nobody_answers_what_no_longer_waits_or_nothing_proves(site):
    press = site.allow().press()
    with site.patch.context() as patch:
        patch.setattr(task_questions, "_asker", lambda *a: None)
        assert site.send(press)["status"] == "not_proven"
    task_questions.withdraw_question(site.worker, str(uuid4()), site.id)
    closed = site.send(press)
    assert (closed["status"], closed["why"]) == ("closed", "withdrawn")
    shown, = site.read(f"tasks/{site.task.task_id}?fleet=example")["task"]["questions"]
    assert (shown["state"], shown["withdrawn_by"], shown["answer"]) == ("withdrawn", "bot:example/worker", None)
    assert (site.answers(), site.sent) == (1, [])
    # The room keeps it: a question that a bot took back is no answer, and it is not lost.
    room = site.read("channel?fleet=example")
    taken, = room["taken_back"]
    assert room["answers"] == [] and not room["answers_window"]["unread"]
    assert taken == {"question_id": site.id, "task_id": site.task.task_id, "asked_at": shown["at"],
                     "question": "Open on Sundays?", "choices": None, "by": "bot:example/worker", "at": taken["at"]}
    assert taken["at"] >= taken["asked_at"] and "taken_back" not in site.read("channel")


def test_a_busy_task_records_nothing_and_the_same_press_works_afterwards(site):
    press = site.allow().press()
    with site.patch.context() as patch:
        def busy(*args, **kwargs):
            raise task_questions.TaskBusyError("being changed")
        patch.setattr(task_questions, "answer_question", busy)
        assert site.send(press)["status"] == "busy" and site.receipt(press)["status"] == "unknown"
    assert site.send(press)["status"] == "answered"


@pytest.mark.parametrize("place, reason", [("unknown", "bot"), ("menu", "menu"), ("none", "input_box"), ("held", "typed_text")])
def test_an_answer_that_waits_says_why_in_every_read(site, place, reason):
    site.allow().down()
    site.patch.setattr(message_transport, "place_for_a_message", lambda *a, **k: place)
    press = site.press()
    came = site.send(press)
    waits = {"bot": "worker", "notified": False, "waits_for": reason, "later": True}
    assert {key: came[key] for key in waits} == waits and site.receipt(press) == came
    shown, = site.read(f"tasks/{site.task.task_id}?fleet=example")["task"]["questions"]
    room, = site.read("channel?fleet=example")["answers"]
    assert {key: shown["answer"][key] for key in waits} == {key: room["answer"][key] for key in waits} == waits


@pytest.mark.parametrize("change", ["still allowed", "answers revoked", "allowed anew", "link taken back", "connection ended"])
def test_an_answer_goes_out_later_only_while_its_permission_stands(site, change):
    from claudlobby.activation_identity import read_current_identity_bindings
    send = message_operations.send_message
    site.allow().down()
    site.send(site.press())
    with closing(connect_ro(db_file(site.root))) as conn:
        assert [row[0] for row in conn.execute("SELECT event FROM events WHERE kind='transmission'")] == ["failed"]
    if change in ("answers revoked", "allowed anew"):
        site.revoke()
    if change == "link taken back":
        workspace = site.store.workspace()
        workspace.revoke(expected_binding=workspace.status()[1], expected_owner=site.owner)
    if change == "allowed anew":
        site.allow()
    if change == "connection ended":
        site.store.replacement().end(expected=site.store.replacement().connection())
    site.patch.setattr(message_operations, "send_message", send)
    site.patch.setattr(message_transport, "place_for_a_message", lambda *a, **k: "empty")
    bindings = read_current_identity_bindings(site.root, "example", package=site.adapter.package)
    for _ in range(2):
        came = application_questions.send_waiting_answers(site.ctx.context, bindings)
    if change == "still allowed":
        assert len(site.sent) == 1 and came == []
        return
    assert site.sent == [] and came == []
    with closing(connect_ro(db_file(site.root))) as conn:
        row, = application_questions.answers_on_their_way(
            conn, site.ctx.context, bot_uids=bindings["bots"], host_uid=site.ctx.host_uid, fleet_uid=site.ctx.fleet_uid)
    assert (row["notified"], row["waits_for"]) == ("access_removed", None)


def test_a_team_that_keeps_no_words_is_answered_only_while_its_bot_runs(site):
    (site.root / "state/plane").mkdir(parents=True, exist_ok=True)
    (site.root / "state/plane/capture.json").write_text(json.dumps({"*": "metadata"}))
    running = []
    for module in (application_questions, owner_answers):
        site.patch.setattr(module, "runs", lambda context, bot: bot in running)
    press = site.allow().press("marker-word")
    waiting, = site.read("waiting")["waiting"]
    shown, = site.read(f"tasks/{site.task.task_id}?fleet=example")["task"]["questions"]
    assert waiting["cannot_answer"] == shown["cannot_answer"] == site.send(press)["status"] == "start_team_first"
    assert (site.answers(), site.sent) == (0, [])
    running.append("worker")
    assert site.read("waiting")["waiting"][0]["cannot_answer"] is None
    assert site.send(press)["status"] == "answered" and len(site.sent) == 1
    room, = site.read("channel?fleet=example")["answers"]
    assert (room["answer"]["text"], room["answer"]["withheld"]) == (None, True)
    kept = [path for path in site.root.rglob("*") if path.is_file() and b"marker-word" in path.read_bytes()]
    assert kept == []


def test_the_room_reads_answers_through_the_index_of_the_person_who_gave_them(site):
    with closing(connect_ro(db_file(site.root))) as conn:
        for sql in (question_reads._ANSWERS_SQL, question_reads._TASK_SQL, question_reads._SENT_SQL,
                    question_reads._REQUESTS_SQL):
            plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, dict(
                emitter="e", fleet="f", task="t", limit=1, host="h", ids="[]", persons="[]")))
            assert not [table for table in ("e", "events", "communications") if f"SCAN {table}" in plan], plan


def _message(site, installation, body, request_id, *, to, bot=None):
    """A message sent at the computer: by the person, or by ``bot`` from its own session."""
    with site.patch.context() as patch:
        if bot:
            _generated(patch, site.root, installation, bot=bot)
        else:
            patch.setattr(operation_context, "_local_operator_alias", lambda: PERSON)
        assert main(["--root", str(site.root), "--json", "message", "send", "--to", to, "--text", body,
                     "--request-id", request_id]) == 0


@pytest.mark.parametrize("team", ["keeps words", "keeps no words", "first try failed"])
def test_the_message_that_carries_an_answer_names_its_question(site, active, team):  # noqa: F811
    if team == "keeps no words":
        site.keep_no_words()
    _message(site, active[1].installation, "Good morning", str(uuid4()), to="worker")
    site.allow()
    if team == "first try failed":
        site.down()
    site.send(site.press())
    assert site.names() == site.names("channel") == [(PERSON, site.id), (PERSON, None)]


def test_a_bots_message_under_an_answers_request_names_no_question(site, active):  # noqa: F811
    """A request ID is text that anybody can choose, and proves nothing."""
    press = site.allow().press()
    body = application_questions.answer_message(
        SimpleNamespace(question_id=site.id, task_id=site.task.task_id), press["body"]).text
    chosen = application_questions._message_request(press["request_id"])
    _message(site, active[1].installation, body, chosen, to="manager", bot="worker")
    assert site.send(press)["status"] == "answered" and site.answers() == 1
    assert site.names() == site.names("channel") == [("bot:example/worker", None)]
    with closing(connect_ro(db_file(site.root))) as conn:
        ids = [row[0] for row in conn.execute("SELECT msg_id FROM communications")]
        assert ids and question_reads.answered_by(conn, ids, root=site.root, host_uid=site.ctx.host_uid) == {}


@pytest.mark.parametrize("words", ["kept", "not kept"])
def test_the_persons_other_message_under_an_answers_request_names_no_question(site, active, words):  # noqa: F811
    if words == "not kept":
        site.keep_no_words()
    press = site.allow().press()
    _message(site, active[1].installation, "Good morning", application_questions._message_request(press["request_id"]),
             to="worker")
    site.send(press)
    assert site.answers() == 1 and site.names() == site.names("channel") == [(PERSON, None)]


@pytest.mark.parametrize("trouble", ["receipt gone", "receipt damaged", "answer's receipt gone", "answer damaged",
                                     "answer changed", "message changed", "another team's"])
def test_what_is_not_proven_names_no_question_and_hides_no_other(site, trouble):
    first, press = site.id, site.allow().press()
    site.send(press)
    site.id = site.ask("Blue?")
    site.send(site.press())
    assert site.names() == sorted([(PERSON, first), (PERSON, site.id)])
    requests = site.root / "state/requests" / site.ctx.fleet_uid
    sent = requests / (application_questions._message_request(press["request_id"]) + ".json")
    if trouble == "receipt gone": sent.unlink()
    if trouble == "receipt damaged": sent.write_text("{")
    if trouble == "answer's receipt gone": (requests / (press["request_id"] + ".json")).unlink()
    change = {"answer damaged": "UPDATE events SET detail='{' WHERE source_ref=?",
              "answer changed": "UPDATE events SET detail=json_set(detail, '$.text', 'No.') WHERE source_ref=?",
              "message changed": "UPDATE communications SET recipient_uid='another' WHERE instr(body, substr(?, 10))",
              "another team's": "UPDATE events SET fleet_uid='another' WHERE source_ref=?"}.get(trouble)
    if change:
        with closing(sqlite3.connect(db_file(site.root))) as conn, conn:
            assert conn.execute(change, ("question:" + first,)).rowcount == 1
    assert site.names() == site.names("channel") == [(PERSON, site.id), (PERSON, None)]


def test_an_invented_copy_of_the_message_names_no_question_and_hides_no_other(site):
    site.allow().send(site.press())
    with closing(sqlite3.connect(db_file(site.root))) as conn, conn:
        names = [row[1] for row in conn.execute("PRAGMA table_info(communications)")]
        invented = {"ingest_seq": "1000000", "msg_id": "'msg_" + "f" * 32 + "'", "event_id": "'ev_" + "f" * 32 + "'"}
        values = [invented.get(name, name) for name in names]
        conn.execute(f"INSERT INTO communications ({', '.join(names)}) SELECT {', '.join(values)} FROM communications")
    assert site.names() == site.names("channel") == [(PERSON, site.id), (PERSON, None)]


def test_a_room_opens_when_nobody_can_say_what_its_messages_answer(site):
    site.allow().send(site.press())
    site.patch.setattr(question_reads, "_rows", lambda *a: 1 / 0)
    assert site.names() == site.names("channel") == [(PERSON, None)]


@pytest.mark.parametrize("name", ("BOT_ID", "CLAUDLOBBY_ROOT"))
def test_a_bots_own_session_cannot_answer_for_the_person(site, monkeypatch, name):
    press = site.allow().press()
    monkeypatch.setenv(name, str(site.root))
    assert site.send(press, 403) == {**NO, "effect": "not_started"} and site.answers() == 0 and site.sent == []


def test_the_same_press_beside_the_first_says_answered_and_a_receipt_says_so_before_the_bot_is_told(site):
    press, send = site.allow().press(), message_operations.send_message
    typing, go_on, first = Event(), Event(), []

    def held_open(*args, **kwargs):
        typing.set()
        assert go_on.wait(30)
        return send(*args, **kwargs)
    site.patch.setattr(message_operations, "send_message", held_open)
    sending = Thread(target=lambda: first.append(site.send(press)))
    sending.start()
    try:
        assert typing.wait(30)
        assert site.receipt(press)["status"] == site.send(press)["status"] == "answered"
    finally:
        go_on.set()
        sending.join()
    assert (first[0]["notified"], site.answers(), len(site.sent)) == (True, 1, 1)


def test_one_task_that_cannot_be_read_hides_no_other(site):
    press = site.allow().press()
    site.send(press)
    first, site.task = site.id, tasks.admit(site.lead, str(uuid4()), title="Another")
    site.id = site.ask("Blue?")
    site.send(site.press("Yes."))
    emit_batch(site.root, [{"event_type": "task", "emitter": "nobody-knows", "fleet": "example",
                            "occurred_at": "2027-01-15T08:00:00Z",
                            "payload": {"work_item_id": press["target"]["task_id"], "event": "progress"}}])
    room = site.read("channel?fleet=example")
    assert [row["question_id"] for row in room["answers"]] == [site.id] and room["answers_window"]["unread"]
    task = site.read(f"tasks/{press['target']['task_id']}?fleet=example")["task"]
    assert not task["resolved"] and task["questions"] == [] and task["questions_window"]["unread"]
    assert site.receipt(press)["status"] == "unknown" and first != site.id


def test_many_answers_go_through_the_records_once(site):
    site.allow()
    for number in range(3):
        site.id = site.ask(f"Question {number}?")
        site.send(site.press())
    looks, real = [], task_questions.question_ends
    site.patch.setattr(task_questions, "question_ends", lambda *a, **k: looks.append(1) or real(*a, **k))
    assert len(site.read("channel?fleet=example")["answers"]) == 3 and len(looks) == 1


@pytest.mark.parametrize("trouble", ["no note", "stuck"])
def test_an_answer_that_nothing_will_send_never_says_later(site, trouble):
    from claudlobby import answers_to_send
    site.allow().down()
    if trouble == "no note":
        site.patch.setattr(answers_to_send, "note", lambda *a, **k: False)
    press = site.press()
    came = site.send(press)
    if trouble == "stuck":
        answers_to_send.note(site.root, "example", site.id, answers_to_send.STUCK)
        came = site.receipt(press)
    room, = site.read("channel?fleet=example")["answers"]
    assert (came["notified"], came["later"]) == (room["answer"]["notified"], room["answer"]["later"]) == (
        False if trouble == "no note" else "cannot_send", False)
