"""A message that waits for its bot still reaches it when another bot of the team leads by then.

The configuration, its publication, the record and the commands are real. Only the bots' screens are made up.
"""

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from functools import partial
import json
import re
from uuid import uuid4

import pytest

from claudlobby import (active_config, application_messages, application_questions, application_waiting, assignment_delivery,
                        message_operations, message_transport, planned_restart, system_notice)
from claudlobby.activation_identity import read_current_identity_bindings
from claudlobby.message_context import (MessageContextError, matches_retained_operator_route, resolve_held_route,
                                        resolve_message_route)
from claudlobby.message_transport import SESSION_ABSENT, TransportOutcome
from claudlobby.operation_context import bind_task_context, resolve_operation_scope
from claudlobby.message_payload import MessageBody
from claudlobby.plane.db import connect_ro, db_file
from claudlobby.request_receipts import NativeDestination, ReceiptConflict, RecordedReplyBinding, same_native_route
from claudlobby.task_operations import TaskConflictError
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_message_context import selected, two_fleet  # noqa: F401
from tests.test_message_write_cli import _human
from tests.test_releases import installed  # noqa: F401
from tests.test_request_receipts import _message_route
from tests.test_task_permissions import _git_cli
from tests.test_task_questions import _box, _noted, _on_their_way, _sweep, desk  # noqa: F401
from tests.test_task_write_cli import _call, active  # noqa: F401

#: What goes to a bot by its name, and what goes to the lead as such.
BY_NAME = ("message.send", "message.reply", "assignment.deliver")
TO_THE_LEAD = ("fleet.reports.submit", "task.nudge", "task.recheck", "task.feedback", "assignment.progress", "assignment.block",
               "assignment.return", "assignment.complete", "assignment.fail")


def _leads(root, package, bot, fleet="example"):
    """Publish the team as it is, but for ``bot`` as its lead."""
    before = active_config.read_current_config(root, installation=package.installation)
    after = deepcopy(before)
    team, ids = after["fleets"][fleet], after["identities"]["fleets"][fleet]
    team["fleet"], changed = re.subn(r'("?manager"?: "?)' + ids["manager"] + r'("?[,\n])', rf"\g<1>{bot}\g<2>", team["fleet"], count=1)
    assert changed == 1
    ids.update(manager=bot, manager_uid=ids["bots"][bot])
    after["fingerprint"] = active_config._fingerprint(after)
    active_config.publish_current_config(after, installation=package.installation, expected_previous=before["fingerprint"])
    assert read_current_identity_bindings(root, fleet, package=package)["manager"] == bot


class Team:
    """The lead ``manager`` and the bot ``worker``, with their commands."""

    def __init__(self, active, monkeypatch, capsys):  # noqa: F811
        self.root, self.package, _ = _git_cli(active, monkeypatch)
        _human(monkeypatch, self.package.installation)
        self.patch, self.capsys, self.typed, self.tried, self.away = monkeypatch, capsys, [], [], set()
        send, deliver = message_operations.send_message, assignment_delivery.deliver

        ticks = [0.0]  # the job's own seconds, so that no test waits

        def screen(package, destination, *, message_id, body, **_options):
            self.tried.append((destination.session, body))
            if destination.session in self.away:
                return TransportOutcome("failed", reason=SESSION_ABSENT)
            self.typed.append((destination.session, body))
            return TransportOutcome("submitted", "sha256:" + "0" * 64, len(body), 0)
        for owner, name, stand_in in (
                (message_operations, "read_recipient_box", lambda *a, **k: None),
                (message_transport, "at_rest", lambda *a, **k: True),
                (message_transport, "read_box", lambda *a, **k: "empty"),
                (application_messages, "_RECEIPT_WAIT_S", 0),
                (application_waiting, "watch", partial(
                    application_waiting.watch, clock=lambda: ticks[0], sleep=lambda s: ticks.__setitem__(0, ticks[0] + s))),
                (system_notice, "attempt", lambda context, bot, text, **k: system_notice.Attempt("submitted", "notice", bot)),
                (message_operations, "send_message", lambda *a, **k: send(
                    *a, **k, transport=screen, notify=lambda *a, **k: None, clear=lambda *a, **k: None)),
                (assignment_delivery, "deliver", lambda *a, **k: deliver(*a, **k, transport=screen))):
            monkeypatch.setattr(owner, name, stand_in)
        for bot in ("manager", "worker"):
            self.data(bot).mkdir(parents=True, exist_ok=True)
            (self.data(bot) / ".observed").touch()

    def data(self, bot):
        return self.root / "runtime/bots" / bot / "data"

    def bot(self, name, *argv, expected=0):
        with self.patch.context() as patch:
            for key, value in {"FLEET_NAME": "example", "BOT_ID": name, "CLAUDLOBBY_ROOT": str(self.root),
                               "FLEET_ROOT": str(self.root), "BOT_DIR": str(self.data(name).parent)}.items():
                patch.setenv(key, value)
            return _call(self.capsys, self.root, *argv, expected=expected)

    def assignment(self):
        task = self.bot("manager", "task", "admit", "--title", "List the hours", "--request-id", str(uuid4()))["data"]["task_id"]
        return self.bot("manager", "task", "assign", task, "--bot", "worker", "--request-id", str(uuid4()))["data"]["assignment_id"]

    def minute(self):
        from claudlobby.__main__ import main
        with self.patch.context() as patch:
            patch.setenv("FLEET_NAME", "example")
            assert main(["--root", str(self.root), "_waiting-messages-tick", "example"]) == 0
        return self.capsys.readouterr().out

    def requests(self):
        """Every request's frozen part, as it lies on the disk."""
        return {path.name: json.loads(path.read_text())["intent"] for path in (self.root / "state/requests").rglob("*.json")}


@pytest.fixture
def team(active, monkeypatch, capsys):  # noqa: F811
    return Team(active, monkeypatch, capsys)


@pytest.mark.parametrize("sender, recipient", [("manager", "worker"), ("worker", "manager")],
                         ids=["to the new lead", "to the old lead"])
def test_a_message_held_for_a_restart_arrives_through_a_change_of_lead(team, sender, recipient):
    update, record = str(uuid4()), team.root / "state/update.json"
    record.write_text(json.dumps({**json.loads(record.read_text()), "request_id": update, "phase": "quiesce"}, separators=(",", ":")))
    planned_restart.write_marker(team.data(recipient).parent, request_id=update, reason="team change")
    team.away = {recipient}
    sent = team.bot(sender, "message", "send", "--to", recipient, "--text", "Use the short list.", "--request-id", str(uuid4()))
    assert sent["data"]["delivery"] == "held" and team.typed == []
    frozen = team.requests()
    _leads(team.root, team.package, "worker")
    planned_restart.clear_marker(team.data(recipient).parent)
    team.away = set()
    assert planned_restart.deliver_held(team.root, team.package) == {"example": {"delivered": [recipient], "undelivered": []}}
    # The same words to the same bot, under the same request, which still names the lead of that time.
    first, second = team.tried
    assert first == second == team.typed[0] and first[0] == recipient and first[1].endswith("Use the short list.")
    assert team.requests() == frozen and [one["route"]["manager_alias"] for one in frozen.values()] == ["bot:example/manager"]


@pytest.mark.parametrize("change", [False, True], ids=["the same lead", "another lead"])
def test_what_waits_for_a_free_bot_goes_in_whoever_leads(team, change):
    """A message and the instructions of an assignment, each in the bot's next free moment."""
    given = team.assignment()
    for bot in ("manager", "worker"):
        (team.data(bot) / ".turn-open").touch()
    for bot, *argv in (("manager", "assignment", "deliver", given, "--text", "Start with Sunday."),
                       ("worker", "message", "send", "--to", "manager", "--text", "Which year?")):
        answer = team.bot(bot, *argv, "--when-idle", "--request-id", str(uuid4()))
        assert answer["data"]["delivery"] == "held"
    team.minute()
    assert team.typed == []
    if change:
        _leads(team.root, team.package, "worker")
    for bot in ("manager", "worker"):
        (team.data(bot) / ".turn-open").unlink()
    team.minute()
    assert {bot: body.rsplit("\n", 1)[1] for bot, body in team.typed} == {
        "worker": "Start with Sunday.", "manager": "Which year?"} and len(team.typed) == 2
    assert "From: bot:example/manager" in dict(team.typed)["worker"]
    team.minute()
    assert len(team.typed) == 2


def test_only_instructions_on_record_go_on_after_the_change(team):
    """The old lead gives no new ones, not even as if they had waited, and nothing of it is on record."""
    given = team.assignment()
    _leads(team.root, team.package, "worker")
    refused = team.bot("manager", "assignment", "deliver", given, "--text", "One more thing.", "--request-id", str(uuid4()), expected=4)
    assert "generated fleet manager" in refused["error"]["message"]
    before = team.requests()
    for key, value in {"FLEET_NAME": "example", "BOT_ID": "manager", "CLAUDLOBBY_ROOT": str(team.root),
                       "FLEET_ROOT": str(team.root), "BOT_DIR": str(team.data("manager").parent)}.items():
        team.patch.setenv(key, value)
    chosen, origin = resolve_operation_scope(root=team.root, fleet="example")
    ctx, route = bind_task_context(chosen, origin=origin), resolve_message_route("worker", package=team.package)
    for options in ({}, {"waiting": True, "retry_uncertain": True}):
        with pytest.raises(TaskConflictError, match="led the team when" if options else "generated fleet manager"):
            assignment_delivery.deliver(ctx, route, team.package, str(uuid4()), given, MessageBody("One more thing."), **options)
    assert team.typed == [] == team.tried and team.requests() == before
    with closing(connect_ro(db_file(team.root))) as conn:
        assert conn.execute("SELECT count(*) FROM communications").fetchone()[0] == 0


@pytest.mark.parametrize("left", [False, True], ids=["the bot that asked", "the lead, since that bot has left"])
def test_an_answer_that_did_not_go_in_reaches_the_bot_that_it_is_for(desk, left):  # noqa: F811
    from claudlobby.context import get_resources
    if left:
        real = application_questions.recipient
        desk.patch.setattr(application_questions, "recipient", lambda lead, bots, _asker, *to: real(lead, bots, None, *to))
    desk.outcome = "failed"
    desk.answer()
    assert _noted(desk) and len(desk.sent) == 1
    _leads(desk.root, get_resources(), "worker")
    _box(desk, "empty")
    assert _on_their_way(desk) == [(desk.id, "manager", False)]
    # A refusal that can pass, such as one while the configuration is being replaced, doesn't end it.
    with desk.patch.context() as patch:
        def refused(*_args, **_options):
            raise ReceiptConflict("not now")
        patch.setattr(application_messages, "deliver_bound_message", refused)
        _sweep(desk)
    assert _noted(desk) == {desk.id: "manager\n"} and len(desk.sent) == 1
    desk.outcome = "submitted"
    assert "sent" in _sweep(desk)
    assert desk.sent[0] == desk.sent[1] and "To: bot:example/manager" in desk.sent[1]


def test_a_held_way_is_found_again_only_for_what_goes_to_a_bot_by_its_name(selected):  # noqa: F811
    root, package = selected
    before = resolve_message_route("worker", package=package)
    parties = {"root": root, "package": package, "selected_fleet": "example", "sender_fleet": "example",
               "sender_bot": "manager", "human_alias": None}
    _leads(root, package, "worker")
    for operation in BY_NAME:
        again = resolve_held_route(before.receipt_binding(), **parties, operation=operation)
        assert (again.caller, again.peer, again.peer_destination) == (before.caller, before.peer, before.peer_destination)
        assert again.manager.alias == "bot:example/worker"
    for operation in (None, *TO_THE_LEAD):
        with pytest.raises(MessageContextError, match="differs from its frozen request"):
            resolve_held_route(before.receipt_binding(), **parties, operation=operation)


def test_a_person_still_sees_what_became_of_an_answer_from_before_the_change(desk):  # noqa: F811
    from claudlobby.context import get_resources
    request_id = str(uuid4())
    desk.answer(request_id=request_id)

    def shown():
        return desk.call("request", "show", application_questions._message_request(request_id))["data"]["message"]
    before = shown()
    assert before
    _leads(desk.root, get_resources(), "worker")
    assert shown() == before


def test_a_person_still_reads_a_message_from_before_the_change(two_fleet, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    from claudlobby import context

    root, package, _ = two_fleet
    route = resolve_message_route("other/worker", package=package)
    view = SimpleNamespace(route=replace(route.receipt_binding(), caller_alias="human:operator", caller_fleet_uid=None),
                           host_uid=route.host_uid, fleet_uid=route.selected_fleet_uid, recipient_uid=route.peer.uid,
                           operation="message.send")
    for key in ("BOT_ID", "FLEET_ROOT", "BOT_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(context, "get_resources", lambda: package)
    _leads(root, package, "worker", fleet="origin")
    stamp = active_config.runtime_read_stamp(root, package=package)
    assert matches_retained_operator_route(route.selected, stamp, view)
    view.operation = "task.feedback"
    assert not matches_retained_operator_route(route.selected, stamp, view)


def test_the_rule_changes_nothing_but_the_lead_of_the_same_team(tmp_path):  # noqa: F811
    """With the lead unchanged every request reads as before, whatever else differs."""
    route = _message_route(tmp_path)
    lead, peer = route.manager_destination, route.peer_destination
    other = {"manager_uid": "actor_" + "7" * 32, "manager_alias": route.manager_alias.rsplit("/", 1)[0] + "/second",
             "manager_destination": replace(lead, socket="second", session="second")}
    differ = [replace(route, **one) for one in (
        {"caller_fleet_uid": "fleet_" + "8" * 32}, {"peer_fleet_uid": "fleet_" + "8" * 32}, {"caller_alias": "bot:fleet-a/x"},
        {"recipient_alias": "bot:fleet-a/x"}, {"peer_destination": replace(peer, socket="x")},
        {"peer_destination": replace(peer, session="x")}, {"peer_destination": replace(peer, tmux_tmpdir="/x")})]
    moved = replace(route, manager_destination=replace(lead, socket="x"))  # the same lead, at another address
    stamped = replace(route, activation_id="other", plan_id="other", release_id="other")
    for operation in (None, *BY_NAME, *TO_THE_LEAD):
        assert same_native_route(route, route, operation) and same_native_route(route, stamped, operation)
        assert not any(same_native_route(route, one, operation) for one in (*differ, moved)), operation
        assert not any(same_native_route(route, replace(one, **other), operation) for one in differ), operation
        assert same_native_route(route, replace(route, **other), operation) is (operation in BY_NAME)
        for elsewhere in ({"fleet": "fleet-z"}, {"root": "/elsewhere"}):
            foreign = {**other, "manager_destination": replace(other["manager_destination"], **elsewhere)}
            assert not same_native_route(route, replace(route, **foreign), operation), operation
        assert not same_native_route(route, None, operation) and same_native_route(None, None, operation)
    assert isinstance(lead, NativeDestination)
    to_a_person = RecordedReplyBinding("a", "b", "c", route.peer_fleet_uid, route.caller_alias, "human:owner", None)
    assert not same_native_route(route, to_a_person, "message.reply")
    assert same_native_route(to_a_person, replace(to_a_person, release_id="d"), "message.reply")
