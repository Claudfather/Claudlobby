"""Real action engines over synthetic native principal/binding/receiver fixtures."""
import asyncio
from collections import namedtuple
from datetime import datetime, timezone
import hashlib
import json
from uuid import uuid4

import pytest

from claudlobby import message_operations
from claudlobby.message_transport import TransportOutcome
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.owner_task_action_protocol import runtime_fields
from tests.deadline_clock import bounded, move_clock, status
from tests.test_plane_owner_feedback import gateway  # noqa: F401
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_task_read_cli import active  # noqa: F401
from tests.connected_session import ACTIONS as PREFIX, HOST, ORIGIN, OWNER, issue, owner_service


ConnectedGateway = namedtuple(
    "ConnectedGateway", "app client adapter ctx options access owner binding token principal")


@pytest.fixture
def connected_actions(gateway):
    adapter, reader, ctx, options, _ = gateway
    access = adapter.access.access
    _, binding = access.workspace().status()
    # Nothing is granted to begin with: each test allows what it needs.
    access.revoke_feedback(expected_owner=binding.owner, fleet_uid=ctx.fleet_uid)
    app, client, principal = owner_service(adapter.root, adapter.package, reader)
    client.headers.clear()  # `post` and each request name every header
    return ConnectedGateway(app, client, adapter, ctx, options, access, binding.owner, binding, reader.token, principal)


def post(fixture, operation, payload, **extra):
    return fixture[1].post(PREFIX+operation,content=json.dumps(payload),headers={"Origin":ORIGIN,
        "Authorization":"Bearer "+fixture[8],"Content-Type":"application/json","X-Claudlobby-Owner":"1",**extra})


def allow(fixture,kind):
    _,_,_,ctx,_,access,owner,*_=fixture
    return getattr(access,"allow_"+{"message":"messages","nudge":"nudges","feedback":"feedback","answer":"answers","mission":"mission"}[kind])(
        expected_owner=owner,fleet_uid=ctx.fleet_uid,actor_uid=ctx.caller.uid,actor_alias=ctx.caller.alias)


def context(fixture,kind):
    response=post(fixture,"context",{"room":"example",**({"kind":kind} if kind!="message" else {})})
    assert response.status_code==200,response.text
    return response.json()


def row(fixture,kind):
    c=context(fixture,kind);target={"recipient":c["recipients"][0]["id"],"task_id":None}
    if kind!="message":target.update(task_id=fixture[4]["task_id"],assignment_id=None,**runtime_fields(c))
    return {**({"version":2} if kind!="message" else {}),"request_id":str(uuid4()),"kind":kind,
        "scope":c["scope"],"target":target,"submitted_at":"2026-10-10T01:00:00.000Z"}


def receiver(monkeypatch, received=True):
    calls=[]
    def transport(package,destination,*,message_id,body,**kwargs):
        wire=body.encode();digest="sha256:"+hashlib.sha256(wire).hexdigest();calls.append((message_id,body))
        if received:emit_batch(destination.root,[{"event_type":"transmission","emitter":"synthetic-connected-receiver",
            "event_id":"ev_"+uuid4().hex,"occurred_at":datetime.now(timezone.utc).isoformat(),"fleet":destination.fleet,
            "payload":{"msg_id":message_id,"attempt_no":1,"carrier":"tmux","destination":f"bot:{destination.fleet}/{destination.session}",
                "state":"received","received_bytes":len(wire),"received_sha256":digest}}])
        return TransportOutcome("submitted",digest,len(wire),0)
    send=message_operations.send_message;committed=message_operations.send_committed_native_attempt
    monkeypatch.setattr(message_operations,"send_message",lambda *a,**k:send(*a,**k,transport=transport,clear=lambda *a,**k:None))
    monkeypatch.setattr(message_operations,"send_committed_native_attempt",lambda *a,**k:committed(*a,**k,transport=transport))
    monkeypatch.setattr(message_operations,"read_recipient_box",lambda *a,**k:None)
    return calls


def ssh(fixture, monkeypatch, operation, payload, token=None):
    """One operation over the host's own SSH carrier, answered by the same app."""
    import base64

    from claudlobby.commands import operator_context, owner_api_stdio
    from claudlobby.plane import owner_service
    from tests.test_owner_ssh_api import Client, run_in_thread

    app, _, adapter, *_ = fixture
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(adapter.root))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(adapter.package.installation.directory))
    monkeypatch.setattr(owner_api_stdio, "OPERATIONAL_ORIGIN", ORIGIN)
    monkeypatch.setattr(owner_service, "action_runtime_identity", lambda package: None)
    monkeypatch.setattr(operator_context, "require_operator_context", lambda root, **_k: None)
    app.connected_actions._stopping = False  # each carrier call ends by shutting the app down
    client = Client()
    try:
        thread, outcome = run_in_thread(client, app, "action-" + operation, payload, token or fixture[8], origin=HOST)
        headers = client.frame(10)
        assert headers["type"] == "headers", headers
        body = b""
        while True:
            frame = client.frame(10)
            if frame["type"] == "end":
                break
            body += base64.b64decode(frame["data"])
            client.send("ack", chunk_id=frame["chunk_id"])
        thread.join(5)
        assert outcome == [None]
    finally:
        client.settle()
    return namedtuple("Reply", "status_code text json")(headers["status"], body.decode(), lambda: json.loads(body))


def test_website_roads_refuse_every_mission_operation_even_with_a_grant(connected_actions, monkeypatch):
    from claudlobby import mission_edit
    from claudlobby.commands.owner_api_stdio import operation_request

    fixture = connected_actions
    calls = []
    for name in ("read_mission", "mission_status", "preview_mission", "recompose_mission"):
        monkeypatch.setattr(mission_edit, name, lambda *a, _n=name, **k: calls.append(_n))
    allow(fixture, "message")
    allow(fixture, "mission")
    room, rid = {"room": "example"}, str(uuid4())
    payloads = {"mission-read": room, "mission-preview": {**room, "mission": "Review samples"},
                "mission-recompose": {**room, "mission": "Review samples", "request_id": rid, "review": "a" * 64},
                "mission-status": {**room, "request_id": rid}}
    for operation, payload in payloads.items():
        for extra in ({}, {"target": "team"}):
            if operation == "mission-status" and extra:
                continue
            body = {**payload, **extra}
            response = post(fixture, operation, body)
            assert response.status_code == 403 and response.json() == {"state": "denied"}, operation
            with pytest.raises(ValueError):  # the SSH carrier does not compile it at all
                operation_request("action-" + operation, body, "A" * 43, None)
    assert calls == []
    assert post(fixture, "context", {"room": "example"}).status_code == 200


def test_website_roads_carry_no_permission_actions_even_with_a_grant(connected_actions, monkeypatch):
    from claudlobby.commands.owner_api_stdio import operation_request

    fixture = connected_actions
    _, _, adapter, ctx, options, access, owner, *_ = fixture
    allow(fixture, "message")
    access.allow_permissions(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                             actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
    task = {"room": "example", "kind": "permission", "task_id": "wi_" + "1" * 32}
    refused = post(fixture, "context", task)
    assert refused.status_code == 403 and refused.json() == {"state": "denied"}
    proposal = {"version": 2, "kind": "permission", "request_id": str(uuid4()), "decision": "approve",
                "scope": {}, "target": {}, "submitted_at": "2026-10-10T01:00:00.000Z", "body": "x"}
    for operation in ("prepare", "send", "receipt"):
        response = post(fixture, operation, proposal)
        assert response.status_code == 403, operation
        assert response.json() == {"state": "denied", **({"effect": "not_started"} if operation == "send" else {})}
    # Stopping and starting a team is the computer run's too: no connected session has a name for it.
    for kind in ("stop", "stop_team", "start", "start_again", "run_team"):
        assert post(fixture, "context", {"room": "example", "kind": kind}).status_code in (400, 403, 422), kind
        for operation in ("prepare", "send", "receipt"):
            assert post(fixture, operation, {**proposal, "kind": kind}).status_code in (400, 403, 422), (kind, operation)
    for kind in ("mission", "Permission", "", None, 7):
        assert post(fixture, "context", {**task, "kind": kind}).status_code == 403
    # The SSH carrier compiles messages and answers only; a permission payload never reaches the app.
    for operation in ("action-context", "action-send", "action-receipt"):
        with pytest.raises(ValueError):
            operation_request(operation, {**proposal, "room": "example"} if operation == "action-context"
                              else proposal, "A" * 43, None)
    # The ordinary message road is unchanged beside it.
    assert post(fixture, "context", {"room": "example"}).status_code == 200
    assert ssh(fixture, monkeypatch, "context", {"room": "example"}).status_code == 200


def test_connected_message_context_marks_the_lead_its_task_contexts_name(connected_actions):
    f=connected_actions;allow(f,"message");allow(f,"nudge")
    message,nudge=context(f,"message"),context(f,"nudge")
    assert len(message["recipients"])>1 and [r for r in message["recipients"] if r.get("lead")]==nudge["recipients"]


@pytest.mark.parametrize("kind",["message","nudge","feedback"])
def test_real_engines_exact_receipt_and_replay(connected_actions,monkeypatch,kind):
    f=connected_actions;allow(f,kind);calls=receiver(monkeypatch);r=row(f,kind);body=" exact comment — café\n  literal <tag> "
    if kind!="message":
        p=post(f,"prepare",{**r,"body":body});assert p.status_code==200,p.text;r=p.json()
    sent=post(f,"send",{**r,"body":body});assert sent.status_code==200,sent.text
    assert sent.json()["status"]=="delivered" and "body" not in sent.json()
    assert post(f,"receipt",r).json()==sent.json()
    assert post(f,"send",{**r,"body":body}).json()==sent.json()
    assert len(calls)==1
    changed=post(f,"send",{**r,"body":body+" changed"});assert changed.status_code in (200,403)
    assert changed.status_code==403 or changed.json()["status"]=="unknown"
    assert len(calls)==1
    assert "set-cookie" not in sent.headers and "access-control-allow-credentials" not in sent.headers


@pytest.mark.parametrize("m,n,f",[(m,n,f) for m in (0,1) for n in (0,1) for f in (0,1)])
def test_http_grants_independent_and_do_not_pause_reads(connected_actions,m,n,f):
    fixture=connected_actions
    for kind,on in (("message",m),("nudge",n),("feedback",f)):
        if on:allow(fixture,kind)
    for kind,on in (("message",m),("nudge",n),("feedback",f)):
        response=post(fixture,"context",{"room":"example",**({"kind":kind} if kind!="message" else {})})
        assert response.status_code==(200 if on else 403)
    assert fixture[1].get("/api/owner/connected/status",headers={"Origin":ORIGIN,"Authorization":"Bearer "+fixture[8]}).status_code==200


@pytest.mark.parametrize("owed",[False,True])
def test_a_message_grant_setup_still_owes_is_pending_only_for_the_message_context(connected_actions,monkeypatch,owed):
    from claudlobby.plane.owner_access import OwnerAccess
    f=connected_actions;asked=[];calls=receiver(monkeypatch)
    monkeypatch.setattr(OwnerAccess,"messages_pending",lambda self,fleet:asked.append(fleet) or owed)
    response=post(f,"context",{"room":"example"})
    expected=(409,{"state":"pending","code":"messages_pending"}) if owed else (403,{"state":"denied"})
    assert (response.status_code,response.json())==expected and asked==["example"]
    # Task contexts, sends and receipts never ask and refuse as before.
    assert (post(f,"context",{"room":"example","kind":"nudge"}).status_code,asked)==(403,["example"])
    allow(f,"message");r=row(f,"message");f[5].revoke_messages(expected_owner=f[6],fleet_uid=f[3].fleet_uid)
    sent=post(f,"send",{**r,"body":"Not yet"})
    assert (sent.status_code,sent.json())==(403,{"state":"denied","effect":"not_started"}) and calls==[]
    assert post(f,"receipt",r).status_code==403 and asked==["example"]


@pytest.mark.parametrize("bad",[{"Origin":"null"},{"Host":"wrong.example.test"},{"Cookie":"fake=x"},{"Authorization":"Bearer fake"},{"X-Claudlobby-Owner":"0"}])
def test_boundaries_have_no_effect(connected_actions,monkeypatch,bad):
    f=connected_actions;allow(f,"message");calls=receiver(monkeypatch);r=row(f,"message")
    response=post(f,"send",{**r,"body":"must not send"},**bad)
    assert response.status_code==403 and calls==[]


def test_closing_binding_and_grant_refusal_withhold_outcome(connected_actions,monkeypatch):
    f=connected_actions;allow(f,"feedback");calls=receiver(monkeypatch);r=row(f,"feedback")
    r=post(f,"prepare",{**r,"body":"comment"}).json()
    action=f[0].connected_actions.actions;original=action.operation
    def revoke(*args):
        result=original(*args);f[5].workspace().revoke(expected_binding=f[7],expected_owner=f[6]);return result
    monkeypatch.setattr(action,"operation",revoke)
    response=post(f,"send",{**r,"body":"comment"})
    assert response.status_code==403 and response.json()=={"state":"denied"} and len(calls)==1


def test_exact_preflight_methods_and_strict_json(connected_actions):
    f=connected_actions;allow(f,"message")
    headers={"Origin":ORIGIN,"Access-Control-Request-Method":"POST","Access-Control-Request-Headers":"Authorization, Content-Type, X-Claudlobby-Owner"}
    response=f[1].options(PREFIX+"send",headers=headers);assert response.status_code==204
    assert response.headers["access-control-allow-origin"]==ORIGIN
    assert f[1].get(PREFIX+"send",headers={"Origin":ORIGIN}).status_code==405
    for raw in ['{"room":"example","room":"example"}', '{"room":NaN}', '[]', '{'+ ' '*33000 +'}']:
        r=f[1].post(PREFIX+"context",content=raw,headers={"Origin":ORIGIN,"Authorization":"Bearer "+f[8],"Content-Type":"application/json","X-Claudlobby-Owner":"1"})
        assert r.status_code==403


def test_action_queue_cancellation_and_shutdown_retain_started_work(connected_actions,monkeypatch):
    import threading
    import httpx
    f=connected_actions;allow(f,"message");handler=f[0].connected_actions
    entered=[];release=threading.Event();original=handler.actions.context
    def held(*args):
        result=original(*args);entered.append(True);assert release.wait(5);return result
    monkeypatch.setattr(handler.actions,"context",held)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=f[0]),base_url=HOST) as client:
            headers={"Origin":ORIGIN,"Authorization":"Bearer "+f[8],"Content-Type":"application/json","X-Claudlobby-Owner":"1"}
            jobs=[asyncio.create_task(client.post(PREFIX+"context",json={"room":"example"},headers=headers)) for _ in range(8)]
            # All eight must be in their action: shutdown ends a job that has not started one.
            # Eight take longer than one: 600 polls of 5 ms, under the 5 s a held action waits.
            for _ in range(600):
                if len(handler._workers)==8 and len(entered)==8:break
                await asyncio.sleep(.005)
            assert len(handler._workers)==8 and len(entered)==8
            jobs[0].cancel()
            with pytest.raises(asyncio.CancelledError):await jobs[0]
            assert len(handler._workers)==8
            overflow=await client.post(PREFIX+"send",json={},headers=headers)
            assert overflow.status_code==503 and overflow.json()["effect"]=="not_started"
            shutdown=asyncio.create_task(handler.shutdown());await asyncio.sleep(.03)
            assert not shutdown.done() and len(handler._workers)==8
            release.set();await shutdown;await asyncio.gather(*jobs[1:]);await asyncio.sleep(0)
            assert not handler._workers
    try:asyncio.run(run())
    finally:release.set()


def test_started_send_timeout_unknown_then_pure_receipt(connected_actions,monkeypatch):
    import threading
    import httpx
    from claudlobby.plane import owner_connected_actions_http,owner_workspace_http
    f=connected_actions;allow(f,"feedback");calls=receiver(monkeypatch);r=row(f,"feedback");r=post(f,"prepare",{**r,"body":"comment"}).json()
    handler=f[0].connected_actions;entered=threading.Event();release=threading.Event();original=handler.actions.operation
    def held(*args):
        result=original(*args);entered.set();assert release.wait(30);return result
    monkeypatch.setattr(handler.actions,"operation",held)
    async def run():
        advance,paused=move_clock(monkeypatch,owner_connected_actions_http,owner_workspace_http)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=f[0]),base_url=HOST) as client:
            headers={"Origin":ORIGIN,"Authorization":"Bearer "+f[8],"Content-Type":"application/json","X-Claudlobby-Owner":"1"}
            request=asyncio.create_task(client.post(PREFIX+"send",json={**r,"body":"comment"},headers=headers))
            def state():return f"request={status(request)}, entered={entered.is_set()}, calls={len(calls)}, workers={len(handler._workers)}"
            try:
                assert await asyncio.to_thread(entered.wait,10),"waited 10 s for the send to run: "+state()
                # Its deadline passes once the send has run. A 0.5 s deadline could
                # answer first on a slow runner, before the send was entered (#2412).
                advance(handler.response_seconds({"path":PREFIX+"send"}))
                with paused():response=await bounded(request,"the response (loop clock held)",state)  # the answer is due now (#2406)
                assert len(calls)==1 and response.status_code==503 and response.json()=={"state":"unavailable"},state()
                await asyncio.sleep(.01)  # a job that ended with its answer would be gone by now
                assert len(handler._workers)==1,state()
                job,=handler._workers
                release.set()
                with paused():await bounded(job,"the send's job (loop clock held)",state)  # it ends with the send
                assert not handler._workers,state()
                monkeypatch.setattr(handler.actions,"operation",original)
                receipt=await client.post(PREFIX+"receipt",json=r,headers=headers)
                assert receipt.status_code==200 and receipt.json()["status"]=="delivered" and len(calls)==1,receipt.text
            finally:release.set()
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["message", "nudge", "feedback"])
def test_context_uses_one_binding_snapshot_for_both_hashes(connected_actions, monkeypatch, kind):
    from claudlobby.plane.owner_access import VerifiedReader
    from claudlobby.plane.owner_action_authorization import ConnectedActionAuthorization
    f = connected_actions
    allow(f, kind)
    observed = []
    original = ConnectedActionAuthorization.scope_binding
    def binding_once(policy, reader, host):
        binding = original(policy, reader, host)
        observed.append(binding)
        return binding
    monkeypatch.setattr(ConnectedActionAuthorization, "scope_binding", binding_once)
    actions = f[0].connected_actions.actions
    engine = actions if kind == "message" else getattr(actions, "nudges" if kind == "nudge" else "feedback")
    result, grant = engine._context(VerifiedReader(OWNER, f[8]), "example")
    assert len(observed) == 1
    base = [grant.fleet_uid, OWNER.namespace, OWNER.subject, grant.owner.revision,
            grant.generation, grant.actor_uid, grant.actor_alias]
    if kind != "message":
        base.insert(0, "task." + kind)
    def digest(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    assert result["scope"]["workspace"] == digest([str(f[2].root), grant.owner.host_uid, observed[0]])
    assert result["scope"]["viewer"] == digest([*base, observed[0]])


@pytest.mark.parametrize("timed_out", [False, True])
def test_failed_preflight_never_reports_submission_effect(connected_actions, monkeypatch, timed_out):
    f = connected_actions
    handler = f[0].connected_actions
    headers = {"Origin": ORIGIN, "Access-Control-Request-Method": "POST",
               "Access-Control-Request-Headers": "Authorization, Content-Type, X-Claudlobby-Owner"}
    if timed_out:
        async def held_principal(scope):
            await asyncio.sleep(10)
        monkeypatch.setattr(handler, "verify_principal", held_principal)
        monkeypatch.setattr(handler, "response_seconds", lambda scope: .02)
    else:
        headers["Access-Control-Request-Headers"] = "Content-Type"
    response = f[1].options(PREFIX + "send", headers=headers)
    assert response.status_code == (503 if timed_out else 403)
    assert response.json() == {"state": "unavailable" if timed_out else "denied"}


@pytest.mark.parametrize("identity", ["foreground", "generated", "wrong-root"])
def test_foreground_launcher_context_preserves_connected_send_and_original_receipt(
        connected_actions, monkeypatch, identity):
    from claudlobby.commands import operator_context
    f = connected_actions
    allow(f, "message")
    adapter = f[2]
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(adapter.root))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(adapter.package.installation.directory))
    if identity == "generated":
        monkeypatch.setenv("BOT_SERVICE", "")
    elif identity == "wrong-root":
        monkeypatch.setenv("CLAUDLOBBY_ROOT", "/wrong-root")
    checks = []
    monkeypatch.setattr(operator_context, "require_operator_context", lambda root, **_k: checks.append(root))
    calls = receiver(monkeypatch)
    original = row(f, "message")  # Read/grant access alone does not authorize a send.
    sent = post(f, "send", {**original, "body": "Review this private draft"})
    observed = post(f, "receipt", original)
    if identity == "foreground":
        assert sent.status_code == observed.status_code == 200
        assert sent.json()["status"] == observed.json()["status"] == "delivered"
        # One proof for each request: a send looks at its own receipt under the one it began with.
        assert checks == [adapter.root, adapter.root] and len(calls) == 1
    else:
        assert sent.status_code == observed.status_code == 403
        assert checks == [] and calls == []


def test_connected_send_records_the_bound_account_and_revision(connected_actions, monkeypatch):
    from claudlobby.request_queries import read_request
    f = connected_actions
    allow(f, "message")
    calls = receiver(monkeypatch)
    r = row(f, "message")
    sent = post(f, "send", {**r, "body": "Connected example"})
    assert sent.status_code == 200 and sent.json()["status"] == "delivered", sent.text
    adapter, ctx, binding = f[2], f[3], f[7]
    expected = {"carrier": "connected", "account": binding.subject, "binding_revision": binding.revision}
    stored = adapter.root / "state/requests" / ctx.fleet_uid / (r["request_id"] + ".json")
    raw = json.loads(stored.read_bytes())
    assert raw["provenance"] == expected and "provenance" not in raw["intent"]
    assert read_request(adapter.root, ctx.fleet_uid, r["request_id"]).provenance == expected
    assert post(f, "send", {**r, "body": "Connected example"}).json() == sent.json()
    assert json.loads(stored.read_bytes())["provenance"] == expected and len(calls) == 1


def test_an_unexpected_failure_logs_its_class_and_a_refusal_its_code_with_no_identifiers(connected_actions, monkeypatch, capfd):
    f = connected_actions
    allow(f, "message")
    action = f[0].connected_actions.actions

    class PrivateFault(RuntimeError):
        pass

    secret = f[3].caller.uid

    def explode(*args):
        raise PrivateFault("fleet " + secret + " body text")
    monkeypatch.setattr(action, "dispatch", explode)
    response = post(f, "context", {"room": "example"})
    assert (response.status_code, response.json()) == (503, {"state": "unavailable"})
    monkeypatch.undo()
    refused = post(f, "context", {"room": "example", "kind": "nudge"})
    assert refused.status_code == 403
    logged = capfd.readouterr().err
    assert "owner-actions: context answered 503 (PrivateFault)" in logged
    assert "owner-actions: context answered 403 (" in logged and ", code " in logged
    # Never a message text, an identifier, a token or a room name.
    for private in (secret, "body text", f[8], "example"):
        assert private not in logged


def test_a_send_logs_where_its_time_went_by_step_names_and_milliseconds_only(
        connected_actions, monkeypatch, capfd):
    import re
    f = connected_actions
    allow(f, "message")
    receiver(monkeypatch)
    r = row(f, "message")
    capfd.readouterr()
    sent = post(f, "send", {**r, "body": "Timing example text"})
    assert sent.status_code == 200, sent.text
    lines = [line for line in capfd.readouterr().err.splitlines() if line.startswith("owner-actions: send")]
    assert len(lines) == 1
    match = re.fullmatch(r"owner-actions: send answered 200 in \d+ ms \((.*)\)", lines[0])
    assert match, lines[0]
    steps = [part.rsplit(" ", 2)[0] for part in match.group(1).split(", ")]
    for step in ("admit", "checks", "route", "box read", "record and submit", "receipt wait", "inspect", "closing admit"):
        assert step in steps, steps
    for private in (r["request_id"], "Timing example text", f[3].caller.uid, f[8]):
        assert private not in lines[0]


def test_the_ssh_road_carries_an_answer_and_no_other_shape_of_one(connected_actions, monkeypatch):
    from claudlobby.commands.owner_api_stdio import operation_request

    room = {"room": "example", "kind": "answer"}
    assert ssh(connected_actions, monkeypatch, "context", room).json()["state"] == "denied"
    allow(connected_actions, "answer")
    told = ssh(connected_actions, monkeypatch, "context", room).json()
    assert told["actions"] == ["answer"]
    press = {"request_id": str(uuid4()), "kind": "answer", "scope": told["scope"], "submitted_at": "2027-01-15T08:00:00Z",
             "target": {"recipient": "actor_" + "1" * 32, "task_id": "wi_" + "1" * 32, "question_id": "ev_" + "1" * 32}}
    assert ssh(connected_actions, monkeypatch, "send", {**press, "body": "Yes."}).json()["status"] == "not_found"
    assert ssh(connected_actions, monkeypatch, "send", {**press, "body": "a" * 4001}).json()["code"] == "answer_too_long"
    assert ssh(connected_actions, monkeypatch, "receipt", press).json()["status"] == "unknown"
    for wrong in ({**press, "kind": "message"}, {**press, "kind": "nudge"},
                  *({**press, "target": {**press["target"], **change}} for change in (
                      {"task_id": None}, {"question_id": "ev_1"}, {"question_id": None}, {"more": "x"}))):
        with pytest.raises(ValueError):
            operation_request("action-receipt", wrong, "A" * 43, None)
    for kind in ("message", "nudge", "feedback", "permission"):
        with pytest.raises(ValueError):
            operation_request("action-context", {**room, "kind": kind}, "A" * 43, None)


def test_a_lent_session_sends_where_the_person_allowed_it_and_does_nothing_else(connected_actions, monkeypatch):
    calls = receiver(monkeypatch)
    lent = connected_actions._replace(token=issue(connected_actions.access, connected_actions.owner.principal, lent=True).token)
    assert post(lent, "context", {"room": "example"}).status_code == 403  # no permission for the team yet
    for kind in ("message", "nudge", "feedback", "answer"):
        allow(connected_actions, kind)
    message = row(lent, "message")
    sent = post(lent, "send", {**message, "body": "Hello"})
    assert sent.status_code == 200 and sent.json()["status"] == "delivered", sent.text
    assert post(lent, "receipt", message).json()["status"] == "delivered"
    # An answer gets as far as with any other session: here, to a question that isn't there.
    told = context(lent, "answer")
    press = {"request_id": str(uuid4()), "kind": "answer", "scope": told["scope"], "submitted_at": "2027-01-15T08:00:00Z",
             "target": {"recipient": "actor_" + "1" * 32, "task_id": "wi_" + "1" * 32, "question_id": "ev_" + "1" * 32}}
    assert post(lent, "send", {**press, "body": "Yes."}).json()["status"] == "not_found"
    assert post(lent, "receipt", press).json()["status"] == "unknown"
    before = len(calls)
    for kind in ("nudge", "feedback"):
        payload = row(connected_actions, kind)
        assert post(lent, "context", {"room": "example", "kind": kind}).status_code == 403
        for operation in ("prepare", "receipt", "send"):
            assert post(lent, operation, payload).status_code == 403
    for operation in ("prepare", "mission-read", "mission-preview", "mission-recompose", "mission-status"):
        assert post(lent, operation, message).status_code == 403
    assert len(calls) == before
    connected_actions.access.revoke_messages(expected_owner=connected_actions.owner, fleet_uid=connected_actions.ctx.fleet_uid)
    assert post(lent, "send", {**message, "request_id": str(uuid4()), "body": "Hello"}).status_code == 403
