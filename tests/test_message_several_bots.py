"""``message send`` to several bots of one team (#1636): an ordinary message for each, under one request ID."""

import json
import sqlite3
from uuid import uuid4

import pytest

from claudlobby import (application_messages, message_operations, message_queries, message_several,
                        message_transport, pending_requests, planned_restart, request_receipts)
from claudlobby.__main__ import main
from claudlobby.command_result import CommandFailure
from claudlobby.message_queries import MessageIdentity, ReceiptObservation
from claudlobby.message_transport import TransportOutcome
from claudlobby.plane.ids import derive_uid
from claudlobby.request_receipts import ReceiptError, locked_request, several_request_id
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — short private committed runtime root
from tests.test_message_write_cli import _facts, _generated
from tests.test_operator_messages import _run as _persons_answer, _send as _persons_send, machines  # noqa: F401
from tests.test_task_read_cli import active  # noqa: F401 — active private Plane fixture

TEAM = pytest.mark.parametrize("cold", [{"ada": "testing", "ben": "testing", "cleo": "testing"}], indirect=True)
WIRE = ("sha256:" + "a" * 64, 99)
TEXT = "Private note for everybody"


class Windows:
    """The bots' windows. ``ways`` says what a send to a bot meets, and ``sends`` names whom one was made to."""

    def __init__(self, root, capsys):
        self.root, self.capsys, self.ways, self.sends = root, capsys, {}, []

    def transport(self, _package, to, **_native):
        self.sends.append(to.session)
        way = self.ways.get(to.session, "arrives")
        if way == "killed":
            raise KeyboardInterrupt
        if way == "gone":
            return TransportOutcome("failed", reason=message_transport.SESSION_ABSENT)
        if way == "refused":
            return TransportOutcome("failed", reason="text stands in its box")
        if way == "unclear":
            return TransportOutcome("unknown", *WIRE, 1, reason="a key press failed")
        return TransportOutcome("submitted", *WIRE, 0)

    def receipt(self, ctx, message_id, *, destination, wait):
        team, bot = destination.removeprefix("bot:").split("/")
        peer, way = ctx.bots[bot], self.ways.get(bot, "arrives")
        if way in ("truncated", "altered"):
            return ReceiptObservation(
                message_id, str(self.root), MessageIdentity(ctx.caller.uid, ctx.caller.alias, ctx.caller_fleet_uid),
                MessageIdentity(peer.uid, peer.alias, ctx.fleet_uid), "received", way, 10, "receipt_mismatch", None)
        arrived = way == "arrives"
        return ReceiptObservation(
            message_id, str(self.root), MessageIdentity(ctx.caller.uid, ctx.caller.alias, ctx.caller_fleet_uid),
            MessageIdentity(peer.uid, peer.alias, ctx.fleet_uid), "received" if arrived else "not_observed",
            "delivered" if arrived else "unknown", 0 if arrived else 9, None if arrived else "receipt_unobservable", None)

    def run(self, *words, expected):
        assert main(["--root", str(self.root), "--json", *words]) == expected
        return json.loads(self.capsys.readouterr().out)

    def send(self, *names, request_id, expected, text=TEXT, more=()):
        to = [word for name in names for word in ("--to", name)]
        said = self.run("message", "send", *to, "--text", text, "--request-id", request_id, *more, expected=expected)
        assert said["command"] == "message.send" and said["request_id"] == request_id
        return said

    def records(self):
        return sorted(path.stem for path in (self.root / "state/requests").glob("*/*.json"))


@pytest.fixture
def windows(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    _generated(monkeypatch, root, host.installation)
    made, real = Windows(root, capsys), message_operations.send_message
    monkeypatch.setattr(application_messages, "_RECEIPT_WAIT_S", 0)
    monkeypatch.setattr(message_operations, "send_message", lambda *a, **k: real(
        *a, transport=made.transport, notify=lambda *_a, **_k: None, clear=lambda *_a, **_k: None, **k))
    monkeypatch.setattr(message_queries, "receipt", made.receipt)
    return made


def _by_bot(said):
    return {item["to"].split("/")[1]: item["delivery"] for item in said["data"]["recipients"]}


# --- One command, one message for each ------------------------------------------------------------------------------


@TEAM
def test_every_bot_gets_a_message_of_its_own_and_the_answer_names_each(windows):
    group = str(uuid4())
    said = windows.send("cleo", "ada", "ben", request_id=group, expected=0)
    data = said["data"]
    assert [item["to"] for item in data["recipients"]] == ["bot:example/cleo", "bot:example/ada", "bot:example/ben"]
    assert windows.sends == ["cleo", "ada", "ben"], "in the order given"
    assert set(data["recipients"][0]) == {"to", "request_id", "message_id", "delivery", "recording",
                                          "receipt_observation", "integrity_verdict", "transport_reason"}
    assert {(item["delivery"], item["recording"], item["receipt_observation"], item["integrity_verdict"])
            for item in data["recipients"]} == {("received", "committed", "received", "delivered")}
    assert data["counts"] == {"received": 3, "held": 0, "failed": 0, "unknown": 0, "not_started": 0}
    assert _facts(windows.root) == (3, 3)
    ids = {item["request_id"] for item in data["recipients"]}
    assert len(ids) == len({item["message_id"] for item in data["recipients"]}) == 3
    assert windows.records() == sorted({group, *ids})
    assert not any(TEXT.encode() in path.read_bytes() for path in (windows.root / "state/requests").glob("*/*.json"))
    assert TEXT not in json.dumps(said)


@TEAM
def test_the_group_and_each_message_of_it_can_be_shown(windows):
    windows.ways.update(ben="refused", cleo="unclear")
    group = str(uuid4())
    said = windows.send("ada", "ben", "cleo", request_id=group, expected=5)
    shown = windows.run("request", "show", group, expected=0)["data"]["request"]
    assert shown["operation"] == "message.send.several" and shown["recipient_uid"] is None
    assert [(row["to"], row["delivery"], row["transport_reason"]) for row in shown["recipients"]] == [
        ("bot:example/ada", "submitted", None), ("bot:example/ben", "failed", "text stands in its box"),
        ("bot:example/cleo", "unknown", "a key press failed")]
    assert ([(row["request_id"], row["message_id"]) for row in shown["recipients"]]
            == [(item["request_id"], item["message_id"]) for item in said["data"]["recipients"]])
    for item in said["data"]["recipients"]:
        one = windows.run("request", "show", item["request_id"], expected=0)["data"]["request"]
        assert one["operation"] == "message.send" and one["message_id"] == item["message_id"]
        assert "recipients" not in one
    assert main(["--root", str(windows.root), "request", "show", group]) == 0
    lines = windows.capsys.readouterr().out.splitlines()
    assert lines[0].startswith(f"{group}\tmessage.send.several/v1\t") and len(lines) == 4
    assert lines[2] == (f"bot:example/ben\trequest={said['data']['recipients'][1]['request_id']}\t"
                        "delivery=failed\treason=text stands in its box")


@TEAM
def test_a_send_to_one_bot_answers_and_records_as_before(windows):
    request_id = str(uuid4())
    data = windows.send("ada", request_id=request_id, expected=0)["data"]
    assert data["delivery"] == "received" and data["destination"]["alias"] == "bot:example/ada"
    assert not {"recipients", "counts"} & set(data)
    path, = (windows.root / "state/requests").glob("*/*.json")
    assert path.stem == request_id and "recipients" not in json.loads(path.read_text())["intent"]
    assert "recipients" not in windows.run("request", "show", request_id, expected=0)["data"]["request"]


# --- One command writes to one team ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("targets", "team", "bots"), [
    (("ada", "ben"), "own", ("ada", "ben")),
    (("ben", "own/cleo"), "own", ("ben", "cleo")),
    (("own/cleo", "ben"), "own", ("cleo", "ben")),
    (("other/ada", "other/ben"), "other", ("ada", "ben")),
])
def test_names_of_one_team_go_together(targets, team, bots):
    assert message_several.one_team(targets, own="own", selected="own") == (team, bots)


@pytest.mark.parametrize("targets", [("ben", "other/cleo"), ("other/cleo", "ben"), ("own/ben", "other/cleo"),
                                     ("other/ada", "third/ada"), ("ada", "ben", "other/cleo")])
def test_names_of_two_teams_are_refused(targets):
    with pytest.raises(CommandFailure, match="one command writes to one team") as refused:
        message_several.one_team(targets, own="own", selected="own")
    assert refused.value.error.code == "invalid_argument"


def test_a_team_chosen_beside_a_name_without_one_is_refused_as_a_mix():
    """A send to one bot takes that name to the chosen team; here it counts as the sender's own team."""
    with pytest.raises(CommandFailure, match="write TEAM/BOT for each"):
        message_several.one_team(("ada", "ben"), own="own", selected="other")
    assert message_several.one_team(("other/ada", "other/ben"), own="own", selected="other") == ("other", ("ada", "ben"))
    assert message_several.one_team(("own/ada", "own/ben"), own="own", selected="other") == ("own", ("ada", "ben"))


@TEAM
def test_the_own_team_written_out_is_the_same_team(windows):
    said = windows.send("ben", "example/cleo", request_id=str(uuid4()), expected=0)
    assert _by_bot(said) == {"ben": "received", "cleo": "received"}


@TEAM
@pytest.mark.parametrize(("names", "expected", "why"), [
    (("ben", "other/cleo"), 2, "one command writes to one team"),
    (("other/cleo", "ben"), 2, "one command writes to one team"),
    (("ada", "ben", "dora"), 4, "dora"),
    (("ada", "a b"), 2, "'a b'"),
    (("ada", "ben", "ada"), 2, "example/ada is named twice"),
    (("ada", "ben", "example/ada"), 2, "example/ada is named twice"),
    (("ada", "manager"), 4, "example/manager is the sender"),
    (tuple(f"bot-{n}" for n in range(11)), 2, "at most 10"),
])
def test_one_no_and_nobody_gets_it(windows, names, expected, why):
    said = windows.send(*names, request_id=str(uuid4()), expected=expected)
    assert why in said["error"]["message"] and "othing was sent" in said["error"]["message"]
    assert windows.sends == [] and windows.records() == [] and _facts(windows.root) == (0, 0)


@TEAM
def test_an_empty_name_and_a_text_that_is_no_message_are_refused_before_anybody(windows):
    with pytest.raises(SystemExit) as refused:
        windows.send("ada", " ", request_id=str(uuid4()), expected=2)
    assert refused.value.code == 2
    windows.capsys.readouterr()
    windows.send("ada", "ben", text="", request_id=str(uuid4()), expected=2)
    assert windows.sends == [] and windows.records() == []


@pytest.mark.parametrize("remote", [False, True])
def test_a_person_names_one_bot(machines, capsys, remote):  # noqa: F811
    root, frames, sent = machines
    frames.clear()
    words = _persons_send(root, remote, str(uuid4()))
    said = _persons_answer(capsys, [*words, "--to", "manager"], 2)
    assert "more than one --to is for a bot's message" in said["error"]["message"]
    assert not sent and not frames and not pending_requests._all()
    assert not list((root / "state/requests").glob("*/*.json"))


# --- The same command again -----------------------------------------------------------------------------------------


@TEAM
def test_one_recipient_does_not_stop_the_others_and_a_repeat_sends_nothing(windows):
    windows.ways.update(ada="refused", ben="unclear")
    group = str(uuid4())
    first = windows.send("ada", "ben", "cleo", request_id=group, expected=5)
    assert first["error"]["code"] == "delivery_unknown"
    assert _by_bot(first) == {"ada": "failed", "ben": "unknown", "cleo": "received"}
    assert first["data"]["recipients"][0]["transport_reason"] == "text stands in its box"
    assert first["data"]["counts"] == {"received": 1, "held": 0, "failed": 1, "unknown": 1, "not_started": 0}
    assert "--retry-uncertain" in first["error"]["hint"] and group in first["error"]["hint"]
    windows.ways.clear()
    windows.ways.update(ben="unclear")
    again = windows.send("ada", "ben", "cleo", request_id=group, expected=5)
    assert _by_bot(again) == _by_bot(first) and windows.sends == ["ada", "ben", "cleo"]


@TEAM
def test_the_uncertain_retry_takes_the_failed_ones_only(windows):
    windows.ways.update(ada="refused", ben="unclear")
    group, retry = str(uuid4()), ("--retry-uncertain",)
    first = windows.send("ada", "ben", "cleo", request_id=group, expected=5)
    windows.ways.update(ada="arrives")
    again = windows.send("cleo", "ben", "ada", request_id=group, more=retry, expected=5)
    assert windows.sends == ["ada", "ben", "cleo", "ada"], "in another order it is the same request"
    assert _by_bot(again) == {"ada": "received", "ben": "unknown", "cleo": "received"}
    assert ({item["to"]: item["message_id"] for item in again["data"]["recipients"]}
            == {item["to"]: item["message_id"] for item in first["data"]["recipients"]})
    windows.send("ada", "ben", "cleo", request_id=group, more=retry, expected=5)
    assert windows.sends == ["ada", "ben", "cleo", "ada"], "nobody gets it twice"


@TEAM
def test_failed_only_reads_failed_and_the_retry_ends_it(windows):
    windows.ways.update(ada="refused")
    group = str(uuid4())
    said = windows.send("ada", "ben", request_id=group, expected=5)
    assert said["error"]["code"] == "delivery_failed" and _by_bot(said) == {"ada": "failed", "ben": "received"}
    windows.ways.clear()
    assert windows.send("ada", "ben", request_id=group, more=("--retry-uncertain",), expected=0)["ok"]


@TEAM
@pytest.mark.parametrize("way", ["truncated", "altered"])
def test_a_text_that_went_in_cut_or_changed_is_unknown_and_goes_in_once(windows, way):
    windows.ways.update(ben=way)
    group = str(uuid4())
    said = windows.send("ada", "ben", request_id=group, expected=5)
    assert said["error"]["code"] == "delivery_unknown" and _by_bot(said) == {"ada": "received", "ben": "unknown"}
    assert said["data"]["counts"]["failed"] == 0 and "--retry-uncertain" not in said["error"]["hint"]
    ben = said["data"]["recipients"][1]
    assert (ben["integrity_verdict"], ben["transport_reason"]) == (way, "its receipt shows another text")
    assert "example/ben unknown (its receipt shows another text)" in said["error"]["message"]
    again = windows.send("ada", "ben", request_id=group, more=("--retry-uncertain",), expected=5)
    assert again["data"]["recipients"] == said["data"]["recipients"] and windows.sends == ["ada", "ben"]


@TEAM
def test_the_hint_names_a_command_that_is_taken(windows):
    """``--when-idle`` and ``--retry-uncertain`` do not go together. Nobody has watched these two, so neither can wait."""
    group, idle = str(uuid4()), ("--when-idle",)
    said = windows.send("ada", "ben", request_id=group, more=idle, expected=5)
    assert _by_bot(said) == {"ada": "failed", "ben": "failed"} and windows.sends == []
    assert "The same command again, with or without --when-idle, tries those" in said["error"]["hint"]
    assert "--retry-uncertain" not in said["error"]["hint"]
    windows.ways.update(ada="refused")
    said = windows.send("ada", "ben", request_id=group, expected=5)
    assert _by_bot(said) == {"ada": "failed", "ben": "received"}
    assert "With --retry-uncertain it also tries" in said["error"]["hint"]
    assert "The same command again" not in said["error"]["hint"], "it sends ada nothing"
    said = windows.send("ada", "ben", request_id=group, more=idle, expected=5)
    assert "With --retry-uncertain in place of --when-idle it also tries" in said["error"]["hint"]
    windows.ways.clear()
    windows.send("ada", "ben", request_id=group, more=("--retry-uncertain",), expected=0)
    assert windows.sends == ["ada", "ben", "ada"]


@TEAM
def test_a_run_that_was_cut_off_goes_on_with_those_never_tried(windows):
    """Cut off while it typed for ben: nobody can tell what ben got, so ben is left alone. cleo was never tried."""
    windows.ways.update(ben="killed")
    group = str(uuid4())
    with pytest.raises(KeyboardInterrupt):
        windows.send("ada", "ben", "cleo", request_id=group, expected=0)
    windows.capsys.readouterr()
    shown = windows.run("request", "show", group, expected=0)["data"]["request"]["recipients"]
    assert [row["delivery"] for row in shown] == ["submitted", "unknown", "not_started"]
    assert shown[2]["message_id"] is None
    windows.ways.update(ben="unclear")
    said = windows.send("ada", "ben", "cleo", request_id=group, expected=5)
    assert windows.sends == ["ada", "ben", "cleo"]
    assert _by_bot(said) == {"ada": "received", "ben": "unknown", "cleo": "received"}


@TEAM
def test_a_message_that_was_prepared_and_never_typed_goes_in(windows, monkeypatch):
    """Its request was on disk and the run ended before the attempt was. Every message of a group needs both on disk
    before anything is typed, so nothing was."""
    real, group = message_operations.reserve_native_attempt, str(uuid4())

    def cut(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(message_operations, "reserve_native_attempt", cut)
    with pytest.raises(KeyboardInterrupt):
        windows.send("ada", "ben", request_id=group, expected=0)
    windows.capsys.readouterr()
    monkeypatch.setattr(message_operations, "reserve_native_attempt", real)
    shown = windows.run("request", "show", group, expected=0)["data"]["request"]["recipients"]
    assert [row["delivery"] for row in shown] == ["not_started", "not_started"] and windows.sends == []
    assert _by_bot(windows.send("ada", "ben", request_id=group, expected=0)) == {"ada": "received", "ben": "received"}
    assert sorted(windows.sends) == ["ada", "ben"]


@TEAM
def test_no_recipient_is_started_after_ninety_seconds_and_the_same_command_goes_on(windows, monkeypatch):
    now, real = [0.0], windows.transport

    def slow(*args, **native):
        now[0] += 50
        return real(*args, **native)
    monkeypatch.setattr(message_several, "_clock", lambda: now[0])
    monkeypatch.setattr(windows, "transport", slow)
    group = str(uuid4())
    said = windows.send("ada", "ben", "cleo", request_id=group, expected=8)
    assert said["error"]["code"] == "timeout" and said["error"]["retryable"]
    assert windows.sends == ["ada", "ben"] and _by_bot(said)["cleo"] == "not_started"
    assert said["data"]["recipients"][2]["message_id"] is None and said["data"]["counts"]["not_started"] == 1
    said = windows.send("ada", "ben", "cleo", request_id=group, expected=0)
    assert windows.sends == ["ada", "ben", "cleo"] and set(_by_bot(said).values()) == {"received"}


@TEAM
def test_on_a_repeat_those_never_tried_come_first(windows, monkeypatch):
    """The others only answer from their records, and each of them may wait for its receipt."""
    now = [0.0]
    monkeypatch.setattr(message_several, "_clock", lambda: now[0])
    monkeypatch.setattr(message_several, "START_S", 0)
    windows.ways.update(ada="unclear", ben="unclear")
    group = str(uuid4())
    assert _by_bot(windows.send("ada", "ben", "cleo", request_id=group, expected=5)) == {
        "ada": "unknown", "ben": "not_started", "cleo": "not_started"}, "the first one always goes"
    said = windows.send("ada", "ben", "cleo", request_id=group, expected=5)
    assert windows.sends == ["ada", "ben"] and list(_by_bot(said)) == ["ada", "ben", "cleo"]
    assert _by_bot(said) == {"ada": "unknown", "ben": "unknown", "cleo": "not_started"}


@TEAM
def test_a_second_run_at_the_same_time_is_refused(windows):
    from claudlobby.activation_identity import read_current_identity_bindings
    from claudlobby.context import get_resources
    group = str(uuid4())
    fleet_uid = read_current_identity_bindings(windows.root, "example", package=get_resources())["fleet_uid"]
    with locked_request(windows.root, fleet_uid, group):
        said = windows.send("ada", "ben", request_id=group, expected=4)
    assert said["error"]["retryable"] and "another invocation holds this request" in said["error"]["message"]
    assert windows.sends == []


@TEAM
def test_the_same_id_takes_no_other_text_kind_or_names(windows):
    group = str(uuid4())
    windows.send("ada", "ben", request_id=group, expected=0)
    for names, more in ((("ada", "ben"), {"text": "Another private note"}),
                        (("ada", "ben"), {"more": ("--kind", "question")}),
                        (("ada", "ben", "cleo"), {}), (("ada", "cleo"), {}), (("ada",), {})):
        said = windows.send(*names, request_id=group, expected=4, **more)
        assert "conflicts with recorded history" in said["error"]["message"]
    single = str(uuid4())
    windows.send("ada", request_id=single, expected=0)
    windows.send("ada", "ben", request_id=single, expected=4)
    assert windows.sends == ["ada", "ben", "ada"]


# --- What a recipient's window or an update does --------------------------------------------------------------------


@TEAM
def test_a_bot_that_restarts_for_an_update_gets_it_from_the_update(windows, monkeypatch):
    bot_dir = windows.root / "runtime/bots/ben"
    marker = planned_restart.write_marker(bot_dir, request_id=str(uuid4()), reason="update")
    monkeypatch.setattr(planned_restart, "active", lambda bot, root, **_: marker if bot.name == "ben" else None)
    windows.ways.update(ben="gone")
    group = str(uuid4())
    said = windows.send("ada", "ben", "cleo", request_id=group, expected=0)
    assert _by_bot(said) == {"ada": "received", "ben": "held", "cleo": "received"}
    assert said["data"]["counts"]["held"] == 1
    shown = windows.run("request", "show", group, expected=0)["data"]["request"]["recipients"]
    assert [row["delivery"] for row in shown] == ["submitted", "held", "submitted"]
    windows.send("ada", "ben", "cleo", request_id=group, more=("--retry-uncertain",), expected=0)
    assert windows.sends == ["ada", "ben", "cleo"], "the update delivers it"


@TEAM
def test_each_one_can_wait_until_it_is_free(windows, monkeypatch):
    monkeypatch.setattr(message_transport, "at_rest", lambda package, destination: True)
    for bot in ("ada", "ben"):
        for name in (".observed", ".turn-open"):
            (windows.root / f"runtime/bots/{bot}/data/{name}").touch()
    group = str(uuid4())
    said = windows.send("ada", "ben", "cleo", request_id=group, more=("--when-idle",), expected=5)
    assert _by_bot(said) == {"ada": "held", "ben": "held", "cleo": "failed"}
    assert "cannot wait" in said["data"]["recipients"][2]["transport_reason"], "nobody has watched cleo"
    assert windows.sends == [] and said["data"]["counts"]["held"] == 2
    shown = windows.run("request", "show", group, expected=0)["data"]["request"]["recipients"]
    assert [row["delivery"] for row in shown] == ["held", "held", "not_started"]
    again = windows.send("ada", "ben", "cleo", request_id=group, expected=0)
    assert _by_bot(again) == {"ada": "held", "ben": "held", "cleo": "received"} and windows.sends == ["cleo"]


@TEAM
def test_a_recording_that_fails_is_said_and_the_others_still_get_theirs(windows, monkeypatch):
    real, seen = message_operations.emit_batch, []

    def recorder(root, raws, **kwargs):
        if raws[0]["event_type"] == "communication" and not seen:
            seen.append(True)
            raise sqlite3.OperationalError("private recorder outage")
        return real(root, raws, **kwargs)
    monkeypatch.setattr(message_operations, "emit_batch", recorder)
    said = windows.send("ada", "ben", request_id=str(uuid4()), expected=11)
    assert said["error"]["code"] == "recording_degraded" and windows.sends == ["ada", "ben"]
    assert [item["recording"] for item in said["data"]["recipients"]] == ["unrecorded", "committed"]


@TEAM
def test_without_the_group_s_record_nobody_gets_it(windows, monkeypatch):
    def full(*_args, **_kwargs):
        raise OSError("no space")
    monkeypatch.setattr(request_receipts.RequestStore, "_save", full)
    windows.send("ada", "ben", request_id=str(uuid4()), expected=6)
    assert windows.sends == [] and _facts(windows.root) == (0, 0)


@pytest.mark.parametrize(("deliveries", "degraded", "code"), [
    (("received", "held"), False, None),
    (("received", "not_started"), False, "timeout"),
    (("failed", "not_started"), False, "delivery_failed"),
    (("failed", "unknown", "not_started"), False, "delivery_unknown"),
    (("received", "submitted"), False, "delivery_unknown"),
    (("failed", "unknown", "not_started"), True, "recording_degraded"),
])
def test_the_exit_names_what_matters_most(deliveries, degraded, code):
    assert message_several.verdict(message_several.counted(deliveries), degraded=degraded) == code


# --- The record -----------------------------------------------------------------------------------------------------


@TEAM
def test_a_group_s_record_is_read_only_when_it_is_whole(windows):
    group = str(uuid4())
    windows.send("ada", "ben", request_id=group, expected=0)
    path, = (windows.root / "state/requests").glob(f"*/{group}.json")
    good = json.loads(path.read_text())
    fleet_uid, rows = path.parent.name, good["intent"]["recipients"]

    def read(**intent):
        return request_receipts.decode_receipt({**good, "intent": {**good["intent"], **intent}},
                                               request_id=group, fleet_uid=fleet_uid)
    assert read().intent.recipients == tuple(tuple(row) for row in rows)
    assert [row[0] for row in rows] == ["bot:example/ada", "bot:example/ben"]
    assert all(row[2] == several_request_id(group, row[1]) for row in rows)
    stranger = derive_uid("actor", "fixture:other/cleo")
    for bad in (None, [], rows[:1], rows[::-1], [rows[0], rows[0]], [rows[0], [*rows[1][:2], str(uuid4())]],
                [rows[0], ["bot:other/cleo", stranger, several_request_id(group, stranger)]],
                [rows[0], ["bot:example/bo", *rows[0][1:]]], [rows[0], ["human:somebody", *rows[1][1:]]],
                [rows[0], rows[1][:2]], [rows[0], [None, *rows[1][1:]]], "ab"):
        with pytest.raises(ReceiptError):
            read(recipients=bad)
    for field in ({"operation": "message.send"}, {"recipient_uid": rows[0][1]}, {"route": {}}):
        with pytest.raises(ReceiptError):
            read(**field)
