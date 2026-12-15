"""Synthetic authenticated HTTP and native receiver fixtures; no ingress/live proof."""
import asyncio
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from claudlobby.plane import owner_actions
from claudlobby.plane.owner_browser import COOKIE_NAME, create_owner_browser_app
from claudlobby.plane.owner_source import bind_source
from tests.test_plane_owner_messages import gateway, native_owner_gateway, native_receiver  # noqa: F401
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_task_read_cli import active  # noqa: F401
from tests.test_plane_two_fleets import _Sampler
from tests.test_plane_owner_browser import ORIGIN, _post, _raw_http


@pytest.fixture
def browser_actions(gateway):
    adapter, reader, owner, ctx, options = gateway
    bind_source(adapter.root)
    principal = [reader.principal]
    async def verify(_scope):
        return principal[0]
    app = create_owner_browser_app(adapter.root, verify_principal=verify,
        expected_origin=ORIGIN, sampler=_Sampler([]), package=adapter.package)
    client = TestClient(app, base_url=ORIGIN)
    client.cookies.set(COOKIE_NAME, reader.token, domain="plane.example.test", path="/")
    return app, client, adapter, reader, owner, ctx, options, principal


def post(client, action, payload, **kwargs):
    return _post(client, "actions/" + action, body=json.dumps(payload).encode(), **kwargs)


def context(client):
    response = post(client, "context", {"room": "example"})
    assert response.status_code == 200, response.text
    return response.json()


def test_foreground_mission_recompose_refuses_before_updater(browser_actions, monkeypatch):
    from claudlobby import mission_edit
    from claudlobby.commands import operator_context

    _, client, adapter, _, owner, ctx, _, _ = browser_actions
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(adapter.root))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(adapter.package.installation.directory))
    monkeypatch.setattr(operator_context, "require_operator_context", lambda root, **_k: None)
    monkeypatch.setattr(mission_edit, "read_mission", lambda *_, **options: {"mission": "Current mission"})
    monkeypatch.setattr(mission_edit, "recompose_mission", lambda *args, **kwargs: pytest.fail("entered updater"))

    room = {"room": "example"}
    assert post(client, "mission-read", room).status_code == 403
    binding = dict(expected_owner=owner, fleet_uid=ctx.fleet_uid, actor_uid=ctx.caller.uid,
                   actor_alias=ctx.caller.alias)
    grant = adapter.access.allow_mission(**binding)
    first = post(client, "mission-read", room)
    assert first.status_code == 200 and first.json()["mission"] == "Current mission"
    request = dict(room, request_id=str(uuid4()))
    status = post(client, "mission-status", request)
    assert status.status_code == 404 and status.json()["code"] == "mission_operation_unknown"
    response = post(client, "mission-recompose", dict(request, mission="New mission", review="review"))
    assert response.status_code == 409 and "enrolled Plane owner service" in response.json()["message"]

    adapter.access.revoke_mission(expected_owner=owner, fleet_uid=ctx.fleet_uid, expected_grant=grant)
    assert post(client, "mission-read", room).status_code == 403
    adapter.access.allow_mission(**binding)
    second = post(client, "mission-read", room)
    assert second.status_code == 200
    assert second.json()["authority"] != first.json()["authority"]
    assert second.json()["receipt_scope"] == first.json()["receipt_scope"]


def test_local_mission_legacy_grant_reads_only_the_engineer_mission(browser_actions, monkeypatch):
    from claudlobby import mission_edit
    from claudlobby.commands import operator_context
    from tests.test_plane_owner_access import legacy_mission_grant

    _, client, adapter, _, owner, ctx, _, _ = browser_actions
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(adapter.root))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(adapter.package.installation.directory))
    monkeypatch.setattr(operator_context, "require_operator_context", lambda root, **_k: None)
    monkeypatch.setattr(mission_edit, "read_mission", lambda package, fleet, *, target: {
        "mission": "Review samples", "target": target or "bot:engineer", "targets": ["team", "bot:engineer"]})
    room = {"room": "example"}
    assert post(client, "mission-read", room).status_code == 403
    legacy_mission_grant(adapter.access, owner, ctx.fleet_uid, ctx.caller.uid, ctx.caller.alias)
    legacy = post(client, "mission-read", room)
    assert legacy.status_code == 200
    assert set(legacy.json()) == {"room", "mission", "authority", "receipt_scope"}
    assert post(client, "mission-read", {**room, "target": "team"}).status_code == 403
    assert post(client, "mission-read", {**room, "target": "bot:sample"}).status_code == 403
    team_request = str(uuid4())

    def retained(package, fleet, request_id):
        return {"request_id": request_id, "phase": "done", **({"target": "team"} if request_id == team_request else {})}

    monkeypatch.setattr(mission_edit, "mission_status", retained)
    assert post(client, "mission-status", {**room, "request_id": team_request}).status_code == 403
    assert post(client, "mission-status", {**room, "request_id": str(uuid4())}).status_code == 200
    adapter.access.allow_mission(expected_owner=owner, fleet_uid=ctx.fleet_uid, actor_uid=ctx.caller.uid,
                                 actor_alias=ctx.caller.alias)
    assert post(client, "mission-status", {**room, "request_id": team_request}).json()["target"] == "team"
    assert post(client, "mission-read", {**room, "target": "team"}).json()["targets"] == ["team", "bot:engineer"]


def test_enrolled_owner_mission_recompose_admits_core_operation(native_owner_gateway, monkeypatch):
    from claudlobby import mission_edit
    from claudlobby.plane.owner_mission import OwnerMission

    (adapter, reader, owner, ctx, _), _, _ = native_owner_gateway
    bind_source(adapter.root)
    adapter.access.allow_mission(expected_owner=owner, fleet_uid=ctx.fleet_uid, actor_uid=ctx.caller.uid,
                                 actor_alias=ctx.caller.alias)
    calls = []

    def recompose(package, room, mission, request_id, review, *, authorize, guard, target):
        assert target == "bot:engineer"
        with guard():
            calls.append((package, room, mission, request_id, review, authorize()))
        return {"request_id": request_id, "phase": "quiesce", "config_committed": False}

    monkeypatch.setattr(mission_edit, "recompose_mission", recompose)
    actions = owner_actions.OwnerActions(adapter.root, package=adapter.package)
    request = {"room": "example", "mission": "New mission", "request_id": str(uuid4()), "review": "review"}
    result = OwnerMission(actions).perform("mission-recompose", reader, request)
    assert result["phase"] == "quiesce"
    assert calls == [(adapter.package, "example", "New mission", request["request_id"], "review", result["authority"])]


def metadata(ctx, target):
    return {"scope": ctx["scope"], "kind": "message", "target": {
        "recipient": target, "task_id": None}, "request_id": str(uuid4()),
        "submitted_at": "2026-10-10T01:00:00.000Z"}


def test_context_and_send_receipt_renewal(browser_actions, monkeypatch):
    _, client, adapter, _, _, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch)
    first = context(client)
    assert first["room"] == first["scope"]["fleet"] == "example"
    assert first["simulation"] is False and first["actions"] == ["message"]
    assert first["viewer_actor_uid"] == ctx.caller.uid
    assert first["viewer_actor_uid"] not in first["scope"].values()
    assert {r["id"] for r in first["recipients"]} == {a.uid for a in ctx.bots.values()}
    # Exactly one recipient is marked: the team's configured manager, the lead its task contexts name.
    manager = ctx.context.fleet.manager
    assert [r for r in first["recipients"] if "lead" in r] == [
        {"id": ctx.bots[manager].uid, "label": manager, "lead": True}]
    assert all(set(r) == {"id", "label"} for r in first["recipients"] if r["label"] != manager)
    assert str(adapter.root) not in json.dumps(first)
    assert _post(client, "renew").status_code == 200
    assert context(client) == first
    request = metadata(first, ctx.bots["worker"].uid)
    sent = post(client, "send", {**request, "body": "Synthetic exact body"})
    assert sent.status_code == 200 and sent.json() == {"version": 1, **request, "status": "delivered"}
    assert sent.headers["cache-control"] == "no-store, private"
    assert "body" not in sent.json()
    assert post(client, "receipt", request).json() == sent.json()
    assert post(client, "send", {**request, "body": "Synthetic exact body"}).json() == sent.json()
    assert len(calls) == 1


@pytest.mark.parametrize("bad", ["scope", "recipient", "kind", "task", "uuid", "extra", "body", "time"])
def test_invalid_binding_or_shape_never_dispatches(browser_actions, monkeypatch, bad):
    _, client, _, _, _, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch)
    request = {**metadata(context(client), ctx.bots["worker"].uid), "body": "Must not send"}
    if bad == "scope": request["scope"]["viewer"] = "forged"
    if bad == "recipient": request["target"]["recipient"] = "actor_" + "f" * 32
    if bad == "kind": request["kind"] = "feedback"
    if bad == "task": request["target"]["task_id"] = "task_" + "a" * 32
    if bad == "uuid": request["request_id"] = "not-a-uuid"
    if bad == "extra": request["actor"] = "human:forged"
    if bad == "body": request["body"] = "x" * 2001
    if bad == "time": request["submitted_at"] = "bad"
    assert post(client, "send", request).status_code == 403
    assert calls == []


@pytest.mark.parametrize("received,altered,expected", [(False, False, "recorded"), (True, True, "recorded")])
def test_only_exact_receiver_integrity_is_delivered(browser_actions, monkeypatch, received, altered, expected):
    _, client, _, _, _, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch, received=received, altered=altered)
    request = metadata(context(client), ctx.bots["worker"].uid)
    assert post(client, "send", {**request, "body": "Exact bytes"}).json()["status"] == expected
    assert post(client, "receipt", request).json()["status"] == expected
    assert len(calls) == 1


def test_missing_request_is_unknown_not_rejected_or_sent(browser_actions, monkeypatch):
    _, client, _, _, _, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch)
    request = metadata(context(client), ctx.bots["worker"].uid)
    assert post(client, "receipt", request).json() == {"version": 1, **request, "status": "unknown"}
    assert calls == []


@pytest.mark.parametrize("failure", ["principal", "ungranted", "source", "origin", "intent", "cookie"])
def test_every_action_authorizes_current_boundary(browser_actions, monkeypatch, failure):
    _, client, adapter, _, owner, ctx, _, principal = browser_actions
    calls = native_receiver(monkeypatch)
    request = {**metadata(context(client), ctx.bots["worker"].uid), "body": "Refused"}
    kwargs = {}
    if failure == "principal":
        from claudlobby.plane.owner_access import PrincipalRef
        principal[0] = PrincipalRef("synthetic-verifier", "other-owner")
    if failure == "ungranted": adapter.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    if failure == "source":
        import sqlite3
        from claudlobby.plane.db import db_file
        with sqlite3.connect(db_file(adapter.root)) as conn:
            conn.execute("UPDATE owner_source_binding SET host_uid=?", ("host_" + "f" * 32,))
    if failure == "origin": kwargs["headers"] = {"Origin": "https://evil.example.test"}
    if failure == "intent": kwargs["drop"] = ["X-Claudlobby-Owner"]
    if failure == "cookie": client.cookies.clear()
    assert post(client, "send", request, **kwargs).status_code == 403
    assert calls == []


@pytest.mark.parametrize("body", [b'{"room":"example","room":"example"}', b'{"room":"example","extra":1}', b'{"room":NaN}', b' ' * 32769])
def test_strict_bounded_json(browser_actions, body):
    _, client, *_ = browser_actions
    assert _post(client, "actions/context", body=body).status_code == 403


def test_source_or_grant_revoked_during_effect_hides_response(browser_actions, monkeypatch):
    _, client, adapter, _, owner, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch)
    request = metadata(context(client), ctx.bots["worker"].uid)
    original = owner_actions.OwnerMessages.inspect
    def revoke(self, *args, **kwargs):
        observed = original(self, *args, **kwargs)
        adapter.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
        return observed
    monkeypatch.setattr(owner_actions.OwnerMessages, "inspect", revoke)
    response = post(client, "send", {**request, "body": "Already admitted"})
    assert response.status_code == 403 and response.json() == {"state": "denied"}
    assert len(calls) == 1


def test_cancelled_http_wait_preserves_owned_send(browser_actions, monkeypatch):
    import threading
    app, client, _, reader, _, ctx, _, _ = browser_actions
    request = {**metadata(context(client), ctx.bots["worker"].uid), "body": "Owned pending effect"}
    started, finish, complete = threading.Event(), threading.Event(), threading.Event()
    def operation(*args):
        started.set()
        assert finish.wait(5)
        complete.set()
        return {"status": "unknown"}
    monkeypatch.setattr(app.actions, "operation", operation)
    async def exercise():
        task = asyncio.create_task(_raw_http(app, "/api/owner/actions/send", headers=[
            (b"cookie", f"{COOKIE_NAME}={reader.token}".encode())], chunks=[{
                "type": "http.request", "body": json.dumps(request).encode(), "more_body": False}]))
        while not started.is_set():
            await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        assert app._inflight
        finish.set()
        while app._inflight:
            await asyncio.sleep(.01)
        assert complete.is_set()
    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_missing_current_configuration_returns_generic_unavailable(browser_actions):
    _, client, adapter, *_ = browser_actions
    (adapter.root / "state/config.json").unlink()
    response = post(client, "context", {"room": "example"})
    assert response.status_code == 503 and response.json() == {"state": "unavailable"}


def test_response_body_admission_hides_success_after_revocation(browser_actions, monkeypatch):
    app, client, adapter, _, owner, ctx, _, _ = browser_actions
    request = metadata(context(client), ctx.bots["worker"].uid)
    original = app.actions.admit_response
    def revoke(action, reader, result):
        adapter.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
        return original(action, reader, result)
    monkeypatch.setattr(app.actions, "admit_response", revoke)
    response = post(client, "receipt", request)
    assert response.status_code == 403 and response.json() == {"state": "denied"}
    assert request["request_id"] not in response.text


def test_nested_duplicate_key_refused(browser_actions):
    _, client, *_ = browser_actions
    body = b'{"scope":{"fleet":"example","fleet":"example"}}'
    assert _post(client, "actions/send", body=body).status_code == 403


def test_reused_uuid_different_body_never_claims_new_body_delivered(browser_actions, monkeypatch):
    _, client, _, _, _, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch)
    request = metadata(context(client), ctx.bots["worker"].uid)
    assert post(client, "send", {**request, "body": "First body"}).json()["status"] == "delivered"
    assert post(client, "send", {**request, "body": "Different body"}).json()["status"] == "unknown"
    assert post(client, "receipt", request).json()["status"] == "delivered"
    assert len(calls) == 1


def test_action_worker_saturation_cancellation_and_capacity_recovery(browser_actions, monkeypatch):
    import threading
    app, _, _, reader, *_ = browser_actions
    release = threading.Event()
    entered = []
    lock = threading.Lock()
    def held_context(_reader, _payload):
        with lock:
            entered.append(1)
        assert release.wait(5)
        return {"scope": {"fleet": "example"}, "room": "example"}
    monkeypatch.setattr(app.actions, "context", held_context)
    monkeypatch.setattr(app.actions, "admit_response", lambda *args: None)
    async def request():
        return await _raw_http(app, "/api/owner/actions/context", headers=[
            (b"cookie", f"{COOKIE_NAME}={reader.token}".encode())], chunks=[{
                "type": "http.request", "body": b'{"room":"example"}', "more_body": False}])
    async def exercise():
        requests = [asyncio.create_task(request()) for _ in range(8)]
        try:
            while len(entered) != 8:
                await asyncio.sleep(.01)
            assert app._action_workers == len(app._inflight) == 8
            overflow = await request()
            assert overflow[0]["status"] == 503
            assert b'"state":"unavailable"' in overflow[-1]["body"]
            overflow_send = await _raw_http(app, "/api/owner/actions/send", headers=[
                (b"cookie", f"{COOKIE_NAME}={reader.token}".encode())], chunks=[{
                    "type": "http.request", "body": b"{}", "more_body": False}])
            assert overflow_send[0]["status"] == 503
            assert json.loads(overflow_send[-1]["body"]) == {"state": "unavailable", "effect": "not_started"}
            assert len(entered) == 8
            requests[0].cancel()
            with pytest.raises(asyncio.CancelledError): await requests[0]
            assert app._action_workers == len(app._inflight) == 8
            assert (await request())[0]["status"] == 503
        finally:
            release.set()
            await asyncio.gather(*requests, return_exceptions=True)
            while app._inflight:
                await asyncio.sleep(.01)
        assert app._action_workers == 0
        assert (await request())[0]["status"] == 200
        assert app._action_workers == len(app._inflight) == 0
        assert len(entered) == 9
    asyncio.run(asyncio.wait_for(exercise(), 7))


@pytest.mark.parametrize("error,status", [("conflict", 403), ("unavailable", 503)])
def test_context_binding_errors_are_generic_and_recover_capacity(browser_actions, monkeypatch, error, status):
    from claudlobby.operation_context import OperationContextError, OperationContextUnavailableError
    app, client, *_ = browser_actions
    exception = OperationContextUnavailableError if error == "unavailable" else OperationContextError
    def missing(*args, **kwargs):
        raise exception("private historical alias and database path")
    monkeypatch.setattr(owner_actions, "bind_task_context", missing)
    response = post(client, "context", {"room": "example"})
    assert response.status_code == status
    assert response.json() == {"state": "denied" if status == 403 else "unavailable"}
    assert "historical" not in response.text
    assert app._action_workers == len(app._inflight) == 0


@pytest.mark.parametrize("owed", [False, True])
def test_a_message_grant_setup_still_owes_is_pending_not_refused(browser_actions, monkeypatch, owed):
    from claudlobby.plane.owner_access import OwnerAccess
    app, client, adapter, _, owner, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch)
    request = {**metadata(context(client), ctx.bots["worker"].uid), "body": "Not yet"}
    adapter.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    asked = []
    monkeypatch.setattr(OwnerAccess, "messages_pending", lambda self, fleet: asked.append(fleet) or owed)
    response = post(client, "context", {"room": "example"})
    expected = (409, {"state": "pending", "code": "messages_pending"}) if owed else (403, {"state": "denied"})
    assert (response.status_code, response.json()) == expected and asked == ["example"]
    # A send and a receipt never ask: they refuse exactly as before.
    sent = post(client, "send", request)
    assert (sent.status_code, sent.json()) == (403, {"state": "denied", "effect": "not_started"}) and calls == []
    request.pop("body")
    assert post(client, "receipt", request).status_code == 403 and asked == ["example"]
    assert app._action_workers == len(app._inflight) == 0


@pytest.mark.parametrize("owed", [False, True])
def test_a_grant_the_finish_writes_while_the_context_is_read_is_admitted(browser_actions, monkeypatch, owed):
    """The finish commits the grant and its "allowed" outcome after the context's first read found no
    grant: whatever ``messages_pending`` then reads, the context reads once more and is admitted."""
    from claudlobby.plane.owner_access import OwnerAccess
    app, client, adapter, _, owner, ctx, _, _ = browser_actions
    first = context(client)
    adapter.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    def finish_lands(self, fleet):
        adapter.access.allow_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                                      actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
        return owed  # An "allowed" outcome reads as nothing owed; a live finish as owed.
    monkeypatch.setattr(OwnerAccess, "messages_pending", finish_lands)
    response = post(client, "context", {"room": "example"})
    assert response.status_code == 200, response.text
    assert {k: v for k, v in response.json().items() if k != "scope"} == {
        k: v for k, v in first.items() if k != "scope"}
    assert app._action_workers == len(app._inflight) == 0


def test_a_rerun_that_still_finds_no_grant_refuses_unless_owed(browser_actions, monkeypatch):
    """A second read that fails for another reason is that refusal, never "pending"."""
    from claudlobby.plane.owner_access import AccessDenied, OwnerAccess
    app, client, adapter, _, owner, ctx, _, _ = browser_actions
    context(client)
    adapter.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    original = OwnerAccess.authorize_read
    asked, refused = [], []
    def session_ends(self, *args, **kwargs):
        if asked:  # The session ended between the two reads: the second admission refuses.
            refused.append(1)
            raise AccessDenied("sign_in_required")
        return original(self, *args, **kwargs)
    monkeypatch.setattr(OwnerAccess, "authorize_read", session_ends)
    monkeypatch.setattr(OwnerAccess, "messages_pending", lambda self, fleet: asked.append(fleet) or True)
    response = post(client, "context", {"room": "example"})
    assert response.status_code == 403 and response.json()["state"] != "pending"
    assert asked == ["example"] and refused == [1]


def test_historical_room_returns_generic_unavailable(browser_actions):
    app, client, *_ = browser_actions
    response = post(client, "context", {"room": "historical-room"})
    assert response.status_code == 503 and response.json() == {"state": "unavailable"}
    assert app._action_workers == 0


@pytest.mark.parametrize("refusal", ["grant", "body", "scope"])
def test_pre_adapter_refusal_only_marks_this_submission(browser_actions, monkeypatch, refusal):
    _, client, adapter, _, owner, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch)
    request = {**metadata(context(client), ctx.bots["worker"].uid), "body": "Kept draft"}
    if refusal == "grant":
        adapter.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    elif refusal == "body": request["body"] = " "
    else: request["scope"] = {**request["scope"], "viewer": "stale-viewer"}
    response = post(client, "send", request)
    assert response.status_code == 403
    assert response.json() == {"state": "denied", "effect": "not_started"}
    assert calls == []
    # Receipt refusal cannot resolve an earlier request, even with no record.
    request.pop("body")
    assert "effect" not in post(client, "receipt", request).json()


@pytest.mark.parametrize("where", ["context", "response"])
def test_unexpected_action_context_error_is_generic_unavailable(browser_actions, monkeypatch, where):
    app, client, *_ = browser_actions
    def malformed(*args):
        raise KeyError("private malformed activation record")
    monkeypatch.setattr(app.actions, "_context" if where == "context" else "admit_response", malformed)
    response = post(client, "context", {"room": "example"})
    assert response.status_code == 503
    assert response.json() == {"state": "unavailable"}
    assert app._action_workers == len(app._inflight) == 0


@pytest.mark.parametrize("where", ["adapter", "held_response"])
def test_post_adapter_failure_never_marks_not_started(browser_actions, monkeypatch, where):
    app, client, adapter, _, owner, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch)
    request = {**metadata(context(client), ctx.bots["worker"].uid), "body": "Admitted effect"}
    if where == "adapter":
        original = owner_actions.OwnerMessages.send
        def revoke(self, *args, **kwargs):
            result = original(self, *args, **kwargs)
            adapter.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
            from claudlobby.plane.owner_access import AccessDenied
            raise AccessDenied("private post effect refusal")
        monkeypatch.setattr(owner_actions.OwnerMessages, "send", revoke)
    else:
        def broken(*args): raise KeyError("private response error")
        monkeypatch.setattr(app.actions, "admit_response", broken)
    response = post(client, "send", request)
    assert response.status_code == (403 if where == "adapter" else 503)
    assert "effect" not in response.json() and "private" not in response.text
    assert len(calls) == 1


def test_reused_delivered_uuid_refusal_does_not_claim_original_rejected(browser_actions, monkeypatch):
    _, client, adapter, _, owner, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch)
    request = {**metadata(context(client), ctx.bots["worker"].uid), "body": "Original bytes"}
    assert post(client, "send", request).json()["status"] == "delivered"
    adapter.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    refused = post(client, "send", request)
    assert refused.json() == {"state": "denied", "effect": "not_started"}
    assert "status" not in refused.json()  # not an original-UUID rejected receipt
    request.pop("body")
    assert "effect" not in post(client, "receipt", request).json()
    assert len(calls) == 1


def reallow_same_actor(adapter, owner, ctx):
    adapter.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    return adapter.access.allow_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid,
        actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)


def test_same_actor_reallow_changes_scope_and_refuses_old_send_and_receipt(browser_actions, monkeypatch):
    _, client, adapter, _, owner, ctx, options, _ = browser_actions
    calls = native_receiver(monkeypatch)
    first = context(client)
    request = metadata(first, ctx.bots["worker"].uid)
    assert post(client, "send", {**request, "body": "First generation bytes"}).json()["status"] == "delivered"
    # Repeating approval is idempotent; explicit revoke/reallow is a new grant.
    same = adapter.access.allow_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid,
        actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
    assert same == options["expected_grant"] and context(client) == first
    replacement = reallow_same_actor(adapter, owner, ctx)
    fresh = context(client)
    assert replacement.generation != same.generation
    assert fresh["scope"]["viewer"] != first["scope"]["viewer"]
    assert {**fresh, "scope": first["scope"]} == first
    # Neither an old retained receipt nor a new UUID with old scope is admitted.
    assert post(client, "receipt", request).json() == {"state": "denied"}
    stale = {**request, "request_id": str(uuid4()), "body": "Stale authority"}
    refusal = post(client, "send", stale)
    assert refusal.status_code == 403
    assert refusal.json() == {"state": "denied", "effect": "not_started"}
    assert len(calls) == 1
    new_request = metadata(fresh, ctx.bots["worker"].uid)
    sent = post(client, "send", {**new_request, "body": "Fresh generation bytes"})
    assert sent.status_code == 200 and sent.json()["status"] == "delivered"
    assert post(client, "receipt", new_request).json() == sent.json()
    assert len(calls) == 2


@pytest.mark.parametrize("action", ["context", "send", "receipt"])
def test_same_actor_reallow_denies_held_response(browser_actions, monkeypatch, action):
    app, client, adapter, _, owner, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch)
    request = metadata(context(client), ctx.bots["worker"].uid)
    payload = {"room": "example"} if action == "context" else request
    if action == "send": payload = {**request, "body": "Effect before response fence"}
    original = app.actions.admit_response
    def rotate_then_admit(which, reader, result):
        reallow_same_actor(adapter, owner, ctx)
        return original(which, reader, result)
    with monkeypatch.context() as held:
        held.setattr(app.actions, "admit_response", rotate_then_admit)
        response = post(client, action, payload)
    assert response.status_code == 403 and response.json() == {"state": "denied"}
    assert request["request_id"] not in response.text
    assert len(calls) == (1 if action == "send" else 0)
    assert context(client)["scope"]["viewer"] != request["scope"]["viewer"]


def test_same_actor_reallow_during_inspection_hides_effect_result(browser_actions, monkeypatch):
    _, client, adapter, _, owner, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch)
    request = metadata(context(client), ctx.bots["worker"].uid)
    original = owner_actions.OwnerMessages.inspect
    def rotate_after_inspect(self, *args, **kwargs):
        observed = original(self, *args, **kwargs)
        reallow_same_actor(adapter, owner, ctx)
        return observed
    with monkeypatch.context() as held:
        held.setattr(owner_actions.OwnerMessages, "inspect", rotate_after_inspect)
        response = post(client, "send", {**request, "body": "Admitted old generation"})
    assert response.status_code == 403 and response.json() == {"state": "denied"}
    assert len(calls) == 1
    assert context(client)["scope"]["viewer"] != request["scope"]["viewer"]


@pytest.mark.parametrize("received", [True, False])
@pytest.mark.parametrize("failure", ["invalid_body", "presemantic_policy"])
def test_recovery_never_classifies_old_uuid_proof_for_different_body(browser_actions, monkeypatch, received, failure):
    from claudlobby import message_operations
    _, client, _, _, _, ctx, _, _ = browser_actions
    calls = native_receiver(monkeypatch, received=received)
    request = metadata(context(client), ctx.bots["worker"].uid)
    original = post(client, "send", {**request, "body": "Original authored bytes"})
    assert original.json()["status"] == ("delivered" if received else "recorded")
    different = "Different valid bytes"
    if failure == "invalid_body":
        different += "\0"
    else:
        def fail_before_semantic(*args):
            raise message_operations.MessageConflict("synthetic presemantic policy refusal")
        monkeypatch.setattr(message_operations, "_load_capture_config", fail_before_semantic)
    response = post(client, "send", {**request, "body": different})
    assert response.status_code == 200
    assert response.json() == {"version": 1, **request, "status": "unknown"}
    assert post(client, "receipt", request).json() == original.json()
    assert len(calls) == 1  # inspection does not resend either body


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT"])
def test_send_method_refusal_preserves_allow_without_effect_claim(browser_actions, method):
    _, client, *_ = browser_actions
    response = client.request(method, "/api/owner/actions/send")
    assert response.status_code == 405 and response.headers["Allow"] == "POST"
    if method != "HEAD": assert "effect" not in response.json()


def test_direct_session_action_send_records_no_provenance(browser_actions, monkeypatch):
    _, client, adapter, _, _, ctx, _, _ = browser_actions
    native_receiver(monkeypatch)
    request = metadata(context(client), ctx.bots["worker"].uid)
    sent = post(client, "send", {**request, "body": "Synthetic direct body"})
    assert sent.status_code == 200 and sent.json()["status"] == "delivered"
    stored = adapter.root / "state/requests" / ctx.fleet_uid / (request["request_id"] + ".json")
    assert "provenance" not in json.loads(stored.read_bytes())
