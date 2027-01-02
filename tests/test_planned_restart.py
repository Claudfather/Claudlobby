"""A send that finds its recipient restarting for an update is held, then delivered once."""

from dataclasses import replace
from functools import partial
import json
import os
import stat
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import message_operations as messages
from claudlobby import message_transport, planned_restart
from claudlobby.message_transport import SESSION_ABSENT, TransportOutcome
from claudlobby.plane.ids import mint_msg_id
from tests.test_message_operations import _call, _receipt, estate  # noqa: F401


def _update(root, request_id, phase="quiesce"):
    (root / "state").mkdir(exist_ok=True)
    (root / "state/update.json").write_text(json.dumps({"request_id": request_id, "phase": phase},
                                                       separators=(",", ":")))


def _worker_dir(route):
    path = route.peer_context.paths.bot_runtime("worker")
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_a_marker_counts_only_while_its_own_update_is_still_running(tmp_path):
    bot = tmp_path / "bot"
    bot.mkdir()
    update = str(uuid4())
    marker = planned_restart.write_marker(bot, request_id=update, reason="projects change")
    assert marker["by"] == "update" and marker["reason"] == "projects change"
    assert planned_restart.active(bot, tmp_path) is None, "no update record: says nothing"
    _update(tmp_path, update)
    assert planned_restart.active(bot, tmp_path)["request_id"] == update
    _update(tmp_path, str(uuid4()))
    assert planned_restart.active(bot, tmp_path) is None, "another update's marker is stale"
    _update(tmp_path, update, phase="done")
    assert planned_restart.active(bot, tmp_path) is None, "a finished update holds nothing"
    _update(tmp_path, update)
    assert planned_restart.active(bot, tmp_path, now=time.time() + planned_restart.MAX_AGE_S) is None
    (tmp_path / "state/update.json").write_text("{not json")
    assert planned_restart.active(bot, tmp_path) is None
    assert planned_restart.clear_marker(bot) and not planned_restart.clear_marker(bot)


def test_held_messages_are_private_and_listed_in_the_order_held(tmp_path):
    (tmp_path / "state").mkdir()
    ids = [str(uuid4()) for _ in range(3)]
    messages_ = [mint_msg_id() for _ in ids]
    for request_id, message_id in zip(ids, messages_):
        planned_restart.hold(tmp_path, {"request_id": request_id, "message_id": message_id})
    held = planned_restart.held(tmp_path)
    assert [item["request_id"] for _, item in held] == ids
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path, _ in held)
    assert stat.S_IMODE((tmp_path / planned_restart.HELD).stat().st_mode) == 0o700
    assert planned_restart.held_message_ids(tmp_path) == set(messages_)
    for bad in ({"request_id": "../escape", "message_id": messages_[0]},
                {"request_id": "-" * 36, "message_id": messages_[0]},
                {"request_id": ids[0], "message_id": "../msg"}):
        with pytest.raises(ValueError):
            planned_restart.hold(tmp_path, bad)


def test_the_lead_reads_one_plain_line():
    assert planned_restart.lead_notice(0, 0, reason="projects change") == (
        "Your team restarted for the projects change and is back. Carry on with your work.")
    assert planned_restart.lead_notice(2, 0, reason="update") == (
        "Your team restarted for an update and is back. 2 messages sent during the restart "
        "reached their teammates. Carry on with your work.")
    assert planned_restart.lead_notice(0, 0, reason="team change") == (
        "Your team restarted for a change of a team and is back. Carry on with your work.")
    assert [planned_restart.restart_reason({"mission_edit": edit}) for edit in (
        {"kind": "settings"}, {"kind": "projects"}, {"kind": "bot"}, {}, None)] == [
            "team change", "projects change", "update", "update", "update"]  # a new bot reads as with `bot add`
    assert [planned_restart.lead_warning(reason=reason).split(" is about")[0] for reason in (
        "team change", "projects change", "update")] == ["A change of a team", "A projects change", "An update"]
    one = planned_restart.lead_notice(1, 1, reason="projects change")
    assert "1 message sent during the restart reached its teammate." in one
    assert "1 message sent during the restart could not be confirmed; ask the teammate before sending again." in one


def _gone(*args, **kwargs):
    return TransportOutcome("failed", reason=SESSION_ABSENT)


@pytest.mark.parametrize("cli", ["claude", "codex"])
@pytest.mark.parametrize("why", ["SESSION_ABSENT", "COMPACTING"])
def test_a_send_to_a_teammate_gone_for_an_update_is_held_then_delivered_once(estate, why, cli):
    """COMPACTING: the slot can still name a bot whose session the update has stopped (#3041)."""
    route, package, conn = estate
    route = replace(route, session_uid="sess_" + "a" * 32,
                    peer_destination=replace(route.peer_destination, agent_cli=cli))
    gone = TransportOutcome("failed", reason=getattr(message_transport, why))
    root = route.selected.paths.root
    update = str(uuid4())
    _update(root, update)
    planned_restart.write_marker(_worker_dir(route), request_id=update, reason="projects change")
    request_id = str(uuid4())
    held = _call(route, package, request_id, transport=lambda *a, **k: gone)
    # Not a failure: the request keeps its UUID and message ID, and the sender is told to wait.
    assert (held.delivery, held.code, held.ok, held.exit_code) == ("held", planned_restart.HELD_CODE, True, 0)
    [(_, record)] = planned_restart.held(root)
    assert (record["request_id"], record["message_id"]) == (request_id, held.message_id)
    assert record["sender_bot"] == "caller" and record["recipient"] == "bot:example/worker"
    assert record["update_request_id"] == update and record["body"] == "Private SECRET body"
    assert planned_restart.held_message_ids(root) == {held.message_id}

    # The restore clears the marker, then delivers it through the ordinary send path.
    planned_restart.clear_marker(_worker_dir(route))
    calls = []
    def back(package, destination, **kwargs):
        calls.append((destination.agent_cli, kwargs["message_id"]))
        return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
    send = partial(messages.send_message, transport=back, notify=lambda *a, **k: None,
                   clear=lambda *a, **k: None)
    resolved = []
    def resolve(frozen, **kwargs):
        resolved.append(kwargs)
        assert frozen == route.receipt_binding()
        return replace(route, session_uid=None)
    report = planned_restart.deliver_held(root, package, resolve=resolve, send=send)
    assert report == {"example": {"delivered": ["worker"], "undelivered": []}}
    assert calls == [(cli, held.message_id)], "delivered once to the original CLI under the same message ID"
    assert [r[0] for r in conn.execute("SELECT sender_session_uid FROM communications")] == [route.session_uid]
    assert resolved[0]["sender_bot"] == "caller" and resolved[0]["human_alias"] is None
    saved = _receipt(route, request_id)
    assert [attempt.observation.status for attempt in saved.message_attempts] == ["failed", "submitted"]
    assert planned_restart.held(root) == [] and planned_restart.held_message_ids(root) == set()
    # Nothing is held any more, so a second pass sends nothing.
    assert planned_restart.deliver_held(root, package, resolve=resolve, send=send) == {}
    assert calls == [(cli, held.message_id)]


@pytest.mark.parametrize("again", [{}, {"retry_uncertain": True}], ids=["again", "retry"])
@pytest.mark.parametrize("why", ["SESSION_ABSENT", "COMPACTING"])
def test_a_second_run_of_a_held_message_answers_held_and_sends_nothing(estate, why, again):
    """Otherwise its sender is told to send it again, and the teammate can get it twice."""
    route, package, _ = estate
    root = route.selected.paths.root
    update, request_id, typed = str(uuid4()), str(uuid4()), []
    _update(root, update)
    planned_restart.write_marker(_worker_dir(route), request_id=update, reason="update")
    first = _call(route, package, request_id,
                  transport=lambda *a, **k: TransportOutcome("failed", reason=getattr(message_transport, why)))
    def back(*args, **kwargs):
        typed.append(kwargs["message_id"])
        return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
    for teammate in ("away", "back"):  # back: the restore cleared the marker, and has the copy still to deliver
        if teammate == "back":
            planned_restart.clear_marker(_worker_dir(route))
        second = _call(route, package, request_id, transport=back, **again)
        assert (second.delivery, second.code, second.ok, second.exit_code, second.message_id) == (
            "held", planned_restart.HELD_CODE, True, 0, first.message_id), teammate
        assert [record["message_id"] for _, record in planned_restart.held(root)] == [first.message_id], teammate
    assert typed == [] and len(_receipt(route, request_id).message_attempts) == 1
    send = partial(messages.send_message, transport=back, notify=lambda *a, **k: None, clear=lambda *a, **k: None)
    report = planned_restart.deliver_held(root, package, resolve=lambda *a, **k: route, send=send)
    assert report == {"example": {"delivered": ["worker"], "undelivered": []}}, "the lead reads no warning"
    assert typed == [first.message_id]


def test_a_second_run_promises_nothing_when_the_restore_takes_the_copy_meanwhile(estate, monkeypatch):
    route, package, _ = estate
    root = route.selected.paths.root
    update, request_id = str(uuid4()), str(uuid4())
    _update(root, update)
    planned_restart.write_marker(_worker_dir(route), request_id=update, reason="update")
    assert [_call(route, package, request_id, transport=_gone).delivery for _ in range(2)] == ["held", "held"]
    real = messages._record
    def taken(*args, **kwargs):  # after the run has seen the copy, before it answers
        for path, _ in planned_restart.held(root):
            path.unlink()
        return real(*args, **kwargs)
    monkeypatch.setattr(messages, "_record", taken)
    assert _call(route, package, request_id, transport=_gone).code == "transport_failed"


@pytest.mark.parametrize("outcome", ["failed", "unknown", "reserved", "legacy", "no-reservation"])
def test_interrupted_drain_never_spends_a_second_attempt(estate, monkeypatch, outcome):
    from claudlobby.request_receipts import RequestStore

    route, package, _ = estate
    root = route.selected.paths.root
    update, request_id = str(uuid4()), str(uuid4())
    _update(root, update)
    planned_restart.write_marker(_worker_dir(route), request_id=update, reason="update")
    sent = _call(route, package, request_id, transport=_gone)
    planned_restart.clear_marker(_worker_dir(route))
    [(path, item)] = planned_restart.held(root)
    if outcome == "legacy":
        item.pop("transmission_event_id", None)
        path.write_text(json.dumps(item))
    calls = []

    def transport(*args, **kwargs):
        calls.append(kwargs["message_id"])
        if outcome == "reserved":
            raise SystemExit("interrupted after reservation")
        return TransportOutcome("unknown") if outcome == "unknown" else _gone()

    def interrupt(*args, **kwargs):
        raise OSError("cannot write")

    send = partial(messages.send_message, transport=transport, notify=lambda *a, **k: None,
                   clear=lambda *a, **k: None)
    drain = partial(planned_restart.deliver_held, root, package, resolve=lambda *a, **k: route, send=send)
    if outcome == "no-reservation":
        monkeypatch.setattr(RequestStore, "begin_native_attempt", interrupt)
        assert drain()["example"]["undelivered"] == ["worker"]
        assert not calls and len(_receipt(route, request_id).message_attempts) == 1
        return

    # Interrupt before the held entry can be removed. Reservation may be the only proof.
    with monkeypatch.context() as patch:
        unlink = type(path).unlink
        patch.setattr(type(path), "unlink", lambda p, **kw: interrupt() if p == path else unlink(p, **kw))
        with pytest.raises((SystemExit, OSError)):
            drain()
    assert path.exists() and calls == [sent.message_id]
    prior = _receipt(route, request_id)
    assert len(prior.message_attempts) == 2
    if outcome == "reserved":
        assert prior.message_attempts[-1].observation is None
    assert drain()["example"]["undelivered"] == ["worker"]
    assert calls == [sent.message_id] and _receipt(route, request_id) == prior
    assert not planned_restart.held(root)


@pytest.mark.parametrize("cut", ["busy", "retry-busy", "after-send", "save", "unlink", "after-unlink",
                                 "reservation", "observation", "observation-cut"])
def test_continue_preserves_the_drain_counts_before_notifying(estate, monkeypatch, cut):
    from claudlobby import update_operation
    from tests.test_update_operation import SessionAdapter, Store, _two_bots

    route, package, _ = estate
    root = route.selected.paths.root
    update = str(uuid4())
    _update(root, update, phase="restore")
    worker = _worker_dir(route)
    planned_restart.write_marker(worker, request_id=update, reason="projects change")
    sent = [_call(route, package, str(uuid4()), transport=_gone) for _ in range(2)]
    [(first, _), (second, _)] = planned_restart.held(root)
    data = _two_bots(root)
    data.update(phase="restore", config_committed=True, request_id=update)
    data["consumers"]["a-worker"]["intent"]["bot_binding"][0] = str(worker)
    for item in data["consumers"].values():
        item["restore"] = "done"
    store = Store(data)
    store.root = root
    adapter = SessionAdapter()
    adapter.package = package
    monkeypatch.setattr(update_operation, "read_current_config", lambda *a, **k: data["candidate_config"])
    monkeypatch.setattr(update_operation, "_fleets", lambda *_: {"example": route.selected})
    calls, notices = [], []

    class Cut(BaseException):
        pass

    def transport(*args, **kwargs):
        calls.append(kwargs["message_id"])
        return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)

    def send(*args, **kwargs):
        result = messages.send_message(*args, **kwargs, transport=transport,
                                       notify=lambda *a, **k: None, clear=lambda *a, **k: None)
        if cut in ("after-send", "reservation", "observation-cut") and len(calls) == 1:
            raise Cut()
        return result

    monkeypatch.setattr(planned_restart, "deliver_held", partial(
        planned_restart.deliver_held, resolve=lambda *a, **k: route, send=send))
    monkeypatch.setattr(update_operation, "_notify_lead",
                        lambda context, package, body, request: notices.append((request, body)))

    def save(record):
        if "restart_notices" in record:
            raise OSError("notice save interrupted")
        Store.save(store, record)

    unlink = type(first).unlink
    def remove(path, **kwargs):
        if path == first and cut == "unlink":
            raise OSError("queue unavailable")
        unlink(path, **kwargs)
        if path == first and cut == "after-unlink":
            raise Cut()

    with monkeypatch.context() as patch:
        if cut in ("reservation", "observation", "observation-cut"):
            from claudlobby.request_receipts import RequestStore
            method = "begin_native_attempt" if cut == "reservation" else "observe_message_transport"
            original = getattr(RequestStore, method)

            def fail_once(*args, **kwargs):
                patch.setattr(RequestStore, method, original)
                raise OSError("first receipt write interrupted")

            patch.setattr(RequestStore, method, fail_once)
        if cut == "save":
            patch.setattr(store, "save", save)
        patch.setattr(type(first), "unlink", remove)
        if cut in ("busy", "retry-busy"):
            from claudlobby.git_update import UpdateError
            from claudlobby.request_receipts import locked_request

            def check_paused():
                with pytest.raises(UpdateError, match="held message request"):
                    update_operation.restore_operation(store, adapter)
                assert first.exists() and second.exists() and not calls and not notices
                assert not store.load().get("restart_drain")

            if cut == "busy":
                with locked_request(root, route.selected_fleet_uid, sent[0].request_id):
                    check_paused()
            else:
                # An aged copy no longer suppresses an explicit retry. Restore
                # overlaps its reservation, before the transport reports success.
                first = first.rename(first.with_name("0" * 20 + first.name[20:]))
                def retry(*args, **kwargs):
                    check_paused()
                    return transport(*args, **kwargs)
                _call(route, package, sent[0].request_id, retry_uncertain=True, transport=retry)
        elif cut == "observation":
            update_operation.restore_operation(store, adapter)
        else:
            with pytest.raises((Cut, OSError)):
                update_operation.restore_operation(store, adapter)
            assert not notices and not store.load().get("restarted_notified")
            assert second.exists() and first.exists() == (cut != "after-unlink")
    done = update_operation.restore_operation(store, adapter)
    assert done["restarted_notified"] and not planned_restart.held(root)
    unconfirmed = int(cut in ("reservation", "observation", "observation-cut"))
    assert calls == [result.message_id for result in (sent[1:] if cut == "reservation" else sent)]
    assert notices == [(update, planned_restart.lead_notice(2 - unconfirmed, unconfirmed, reason="projects change"))]


def test_a_gone_session_with_no_running_update_stays_an_ordinary_failure(estate, monkeypatch):
    route, package, _ = estate
    root = route.selected.paths.root
    planned_restart.write_marker(_worker_dir(route), request_id=str(uuid4()), reason="update")
    failed = _call(route, package, str(uuid4()), transport=_gone)
    assert (failed.delivery, failed.code, failed.ok) == ("failed", "transport_failed", False)
    assert planned_restart.held(root) == []
    # Nor is a message for a bot that is to stop: it would start another step after the update.
    update = str(uuid4())
    _update(root, update)
    planned_restart.write_marker(_worker_dir(route), request_id=update, reason="update")
    for standing in ("unreadable", SimpleNamespace(waits_for="team")):  # the second is a lead that goes last
        with monkeypatch.context() as stopping:
            stopping.setattr(messages.stop_request, "on_record", lambda *_a, standing=standing: standing)
            assert _call(route, package, str(uuid4()), transport=_gone).code == "transport_failed"
    assert planned_restart.held(root) == []
    # Any other refusal is never held, even mid-update.
    update = str(uuid4())
    _update(root, update)
    planned_restart.write_marker(_worker_dir(route), request_id=update, reason="update")
    refused = _call(route, package, str(uuid4()),
                    transport=lambda *a, **k: TransportOutcome("failed", reason="recipient menu open"))
    assert refused.code == "transport_failed" and planned_restart.held(root) == []


def test_one_held_message_that_cannot_go_is_reported_and_never_tried_again(tmp_path, capfd):
    (tmp_path / "state").mkdir()
    for name in ("first", "second"):
        planned_restart.hold(tmp_path, {"request_id": str(uuid4()), "message_id": mint_msg_id(),
                                        "fleet_uid": "fleet", "selected_fleet": "example",
                                        "recipient": "bot:example/" + name, "body": "text"})
    report = planned_restart.deliver_held(tmp_path, None, resolve=None, send=None)
    assert report == {"example": {"delivered": [], "undelivered": ["first", "second"]}}
    assert planned_restart.held(tmp_path) == []
    err = capfd.readouterr().err
    assert "one held message was not delivered" in err and "text" not in err


def test_the_shell_reads_the_same_marker(tmp_path):
    import subprocess
    from tests.package_fixtures import source_package
    bot = tmp_path / "bot"
    bot.mkdir()
    update = str(uuid4())
    planned_restart.write_marker(bot, request_id=update, reason="update")
    lib = source_package().native / "lib-common.sh"
    def shell():
        return subprocess.run(["/bin/bash", "-c", '. "$1" >/dev/null 2>&1; bot_planned_restart "$2" "$3"',
                               "t", str(lib), str(bot), str(tmp_path)],
                              env={"PATH": os.environ["PATH"]}).returncode
    assert shell() == 1, "no update record"
    (tmp_path / "state").mkdir()
    (tmp_path / "state/update.json").write_text(json.dumps(
        {"phase": "quiesce", "request_id": update}, sort_keys=True, separators=(",", ":")))
    assert shell() == 0
    (tmp_path / "state/update.json").write_text(json.dumps(
        {"phase": "done", "request_id": update}, sort_keys=True, separators=(",", ":")))
    assert shell() == 1
    (tmp_path / "state/update.json").write_text(json.dumps(
        {"phase": "restore", "request_id": update}, sort_keys=True, separators=(",", ":")))
    planned_restart.write_marker(bot, request_id=update, reason="update", now=time.time() - 3700)
    assert shell() == 1, "an hour-old marker is stale"


def test_the_sweeps_read_a_planned_restart_before_calling_a_bot_down():
    """CI runs pytest only: the bash readers are pinned at the source, the helper above by subprocess."""
    from pathlib import Path
    scripts = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts"
    reconcile = (scripts / "reconcile-fleet.sh").read_text()
    assert reconcile.index('bot_planned_restart "$bot_dir"; then restarting=') < reconcile.index('unsup_down="$unsup_down $b"')
    assert "restarting for an update; back on its own (nothing to start)" in reconcile
    pulse = (scripts / "fleet-pulse.sh").read_text()
    loop = pulse.index('for bot_dir in "${sweep_dirs[@]}"; do')
    assert loop < pulse.index('if bot_planned_restart "$bot_dir"; then') < pulse.index("_resolve_manager_token", loop)
    summary = pulse.index('for _s_bot_dir in "${sweep_dirs[@]}"; do')
    assert summary < pulse.index('if bot_planned_restart "$_s_bot_dir"; then')


def test_the_sender_is_told_plainly_to_wait(monkeypatch):
    from claudlobby import application_messages
    from claudlobby.application_result import ApplicationOutcome
    from claudlobby.commands import message_write
    data = {"message_id": "msg_x", "recording": "committed", "delivery": "held",
            "delivery_note": planned_restart.describe("worker") + "; this message reaches it then"}
    monkeypatch.setattr(application_messages, "deliver_bound_message",
                        lambda *a, **k: ApplicationOutcome(data))
    output = message_write.deliver_bound_message(object(), request_id="r")
    assert output.lines == ("msg_x\trecording=committed\tdelivery=held",
                            "worker is restarting for an update and will be back on its own; this message "
                            "reaches it then. Do not resend it or escalate.")


def test_a_fleet_that_keeps_metadata_only_keeps_no_held_text(estate):
    route, package, _ = estate
    root = route.selected.paths.root
    update = str(uuid4())
    _update(root, update)
    planned_restart.write_marker(_worker_dir(route), request_id=update, reason="update")
    (root / "state/plane").mkdir(parents=True, exist_ok=True)
    (root / "state/plane/capture.json").write_text(json.dumps({"*": "metadata"}))
    failed = _call(route, package, str(uuid4()), transport=_gone)
    assert (failed.delivery, failed.code) == ("failed", "transport_failed")
    assert planned_restart.held(root) == []


def test_a_hold_written_as_the_restore_finishes_is_withdrawn(estate, monkeypatch):
    route, package, _ = estate
    root = route.selected.paths.root
    update = str(uuid4())
    _update(root, update)
    planned_restart.write_marker(_worker_dir(route), request_id=update, reason="update")
    real = planned_restart.hold
    snapshot = []
    def hold_then_restore_finishes(*args):
        path = real(*args)
        # Restore has read this provisional copy, but the sender still owns the request lock.
        planned_restart.clear_marker(_worker_dir(route))
        snapshot.extend(planned_restart.held(root))
        _update(root, update, phase="done")
        return path
    monkeypatch.setattr(planned_restart, "hold", hold_then_restore_finishes)
    request = str(uuid4())
    failed = _call(route, package, request, transport=_gone)
    assert failed.code == "transport_failed" and planned_restart.held(root) == []
    assert len(snapshot) == 1
    monkeypatch.setattr(planned_restart, "held", lambda *args, **kwargs: snapshot)
    send = partial(messages.send_message, transport=lambda *a, **kw: pytest.fail("sent a withdrawn message"))
    planned_restart.deliver_held(root, package, resolve=lambda *a, **kw: route, send=send)
    assert len(_receipt(route, request).message_attempts) == 1


def test_interrupted_former_lead_notice_is_not_repeated(estate, monkeypatch):
    from claudlobby import update_operation
    from tests.test_update_operation import Store, _two_bots

    route, package, _ = estate
    data = _two_bots(route.selected.paths.root)
    data["mission_edit"] = {"kind": "lead", "fleet": "example", "lead": "manager", "was": "worker"}
    data["restart_notices"] = {"example": {"status": "submitted"}}
    store = Store(data)
    store.root = route.selected.paths.root
    monkeypatch.setattr(update_operation, "_fleets", lambda *_: {"example": route.selected})
    sent = []

    def interrupted(context, package, body, request):
        sent.append(context.fleet.manager)
        raise SystemExit("cut after submission")

    monkeypatch.setattr(update_operation, "_notify_lead", interrupted)
    with pytest.raises(SystemExit):
        update_operation._resume_restarted(store, store.load(), package)
    update_operation._resume_restarted(store, store.load(), package)
    assert sent == ["worker"]


def test_a_stranded_copy_stops_saying_its_message_waits(tmp_path):
    (tmp_path / "state").mkdir()
    message_id = mint_msg_id()
    path = planned_restart.hold(tmp_path, {"request_id": str(uuid4()), "message_id": message_id})
    assert planned_restart.held_message_ids(tmp_path) == {message_id}
    old = f"{time.time_ns() - (planned_restart.MAX_AGE_S + 60) * 10**9:020d}" + path.name[20:]
    path.rename(path.with_name(old))
    assert planned_restart.held_message_ids(tmp_path) == set()
    # Held again by the next update, it still has one copy, so it is delivered once.
    path = planned_restart.hold(tmp_path, {"request_id": path.name[21:57], "message_id": message_id})
    assert [kept for kept, _ in planned_restart.held(tmp_path)] == [path]
    os.chmod(tmp_path / planned_restart.HELD, 0o755)
    assert planned_restart.held(tmp_path) == [], "a loose directory is not trusted"
