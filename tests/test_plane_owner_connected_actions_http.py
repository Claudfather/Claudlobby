"""Real action engines over synthetic native principal/binding/receiver fixtures."""
import asyncio
from collections import namedtuple
from datetime import datetime, timezone
import hashlib
import json
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from claudlobby import message_operations
from claudlobby.message_transport import TransportOutcome
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.owner_browser import create_owner_browser_app
from claudlobby.plane.owner_task_action_protocol import runtime_fields
from claudlobby.plane.owner_workspace_http import WorkspaceBootstrapConfig
from claudlobby.plane.workspace_assertion import WorkspaceAttestation
from claudlobby.plane.session_assertion import SessionAttestation
from tests.deadline_clock import bounded, move_clock, status
from tests.test_plane_owner_feedback import gateway  # noqa: F401
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_task_read_cli import active  # noqa: F401
from tests.test_plane_owner_workspace import OWNER, ISSUER, ORIGIN
from tests.test_plane_two_fleets import _Sampler

HOST="https://host.example.test"
PREFIX="/api/owner/connected/actions/"


@pytest.fixture
def connected_actions(gateway):
    adapter, _, ctx, options, _ = gateway
    return connected_gateway(adapter, ctx, options)


ConnectedGateway = namedtuple(
    "ConnectedGateway", "app client adapter ctx options access owner binding token principal")


def connected_gateway(adapter, ctx, options=None):
    access = adapter.access
    old = access.current_grant()
    if old:
        access.revoke_owner(expected_revision=old.revision)
    pair=access.begin_pairing(OWNER);owner=access.confirm_pairing(pair.token,expected_principal=OWNER)
    ws=access.workspace();ws.initialize(expected_owner=owner)
    c=ws.begin(OWNER,issuer=ISSUER,operational_origin=ORIGIN);now=int(time.time())
    a=WorkspaceAttestation(ISSUER,str(uuid4()),str(uuid4()),owner.host_uid,c.nonce,ORIGIN,now,now+120,str(uuid4()))
    binding=ws.confirm(expected_proposal=ws.stage(a,OWNER))
    store=access.connected();store.initialize(expected_owner=owner);c=store.begin(OWNER)
    token=store.issue(SessionAttestation(c.expected,now,now+120,str(uuid4())),OWNER).token
    principal=[OWNER]
    async def verify(scope):return principal[0]
    app=create_owner_browser_app(adapter.root,verify_principal=verify,expected_origin=HOST,
        sampler=_Sampler([]),package=adapter.package,workspace_bootstrap=WorkspaceBootstrapConfig(ISSUER,ORIGIN))
    client=TestClient(app,base_url=HOST)
    return ConnectedGateway(app,client,adapter,ctx,options,access,owner,binding,token,principal)


def post(fixture, operation, payload, **extra):
    return fixture[1].post(PREFIX+operation,content=json.dumps(payload),headers={"Origin":ORIGIN,
        "Authorization":"Bearer "+fixture[8],"Content-Type":"application/json","X-Claudlobby-Owner":"1",**extra})


def allow(fixture,kind):
    _,_,_,ctx,_,access,owner,*_=fixture
    return getattr(access,"allow_"+{"message":"messages","nudge":"nudges","feedback":"feedback","mission":"mission"}[kind])(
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


def test_connected_road_refuses_every_mission_operation_even_with_a_grant(connected_actions, monkeypatch):
    from claudlobby import mission_edit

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
            response = post(fixture, operation, {**payload, **extra})
            assert response.status_code == 403 and response.json() == {"state": "denied"}, operation
    assert calls == []
    assert post(fixture, "context", {"room": "example"}).status_code == 200


def test_connected_road_refuses_permission_actions_even_with_a_grant(connected_actions):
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
    # The ordinary message road is unchanged beside it.
    assert post(fixture, "context", {"room": "example"}).status_code == 200



def test_ssh_mission_carrier_binds_real_grant_generation_and_selected_team(connected_actions, monkeypatch):
    from claudlobby import mission_edit

    fixture = connected_actions
    _, _, _, ctx, _, access, owner, *_ = fixture
    room = {"room": "example"}
    binding = dict(expected_owner=owner, fleet_uid=ctx.fleet_uid, actor_uid=ctx.caller.uid,
                   actor_alias=ctx.caller.alias)
    from tests.test_plane_owner_access import legacy_mission_grant

    def read(package, fleet, *, target):
        return {"mission": "Review samples", "target": target or "bot:engineer", "targets": ["team", "bot:engineer"]}

    monkeypatch.setattr(mission_edit, "read_mission", read)
    allow(fixture, "message")
    assert ssh(fixture, monkeypatch, "mission-read", room).status_code == 403
    legacy_mission_grant(access, owner, ctx.fleet_uid, ctx.caller.uid, ctx.caller.alias)
    legacy = ssh(fixture, monkeypatch, "mission-read", room)
    assert legacy.status_code == 200
    assert set(legacy.json()) == {"room", "mission", "authority", "receipt_scope"}
    assert ssh(fixture, monkeypatch, "mission-read", {**room, "target": "team"}).status_code == 403
    assert ssh(fixture, monkeypatch, "mission-read", {**room, "target": "bot:sample"}).status_code == 403
    with monkeypatch.context() as receipts:
        team_request = str(uuid4())

        def retained(package, fleet, request_id):
            selector = {"target": "team"} if request_id == team_request else {}
            return {"request_id": request_id, "phase": "done", **selector}

        receipts.setattr(mission_edit, "mission_status", retained)
        shared = {**room, "request_id": team_request}
        assert ssh(fixture, monkeypatch, "mission-status", shared).status_code == 403
        assert ssh(fixture, monkeypatch, "mission-status", {**room, "request_id": str(uuid4())}).status_code == 200
        grant = access.allow_mission(**binding)
        assert ssh(fixture, monkeypatch, "mission-status", shared).json()["target"] == "team"
    first = ssh(fixture, monkeypatch, "mission-read", room)
    assert first.status_code == 200, first.text
    assert first.json()["room"] == "example" and first.json()["mission"] == "Review samples"
    assert first.json().keys() == legacy.json().keys()
    shared = ssh(fixture, monkeypatch, "mission-read", {**room, "target": "team"})
    assert shared.json()["targets"] == ["team", "bot:engineer"]
    direct = access.open_session(fixture[-1][0])
    assert ssh(fixture, monkeypatch, "mission-read", room, token=direct.token).status_code == 403
    access.revoke_mission(expected_owner=owner, fleet_uid=ctx.fleet_uid, expected_grant=grant)
    assert ssh(fixture, monkeypatch, "mission-read", room).status_code == 403
    access.allow_mission(**binding)
    current = ssh(fixture, monkeypatch, "mission-read", room).json()
    assert current["authority"] != first.json()["authority"]
    assert current["receipt_scope"] == first.json()["receipt_scope"]
    missing = ssh(fixture, monkeypatch, "mission-status", {**room, "request_id": str(uuid4())})
    assert missing.status_code == 404
    assert missing.json() == {"state": "unknown", "code": "mission_operation_unknown"}


@pytest.mark.parametrize("selector", [{}, {"target": "team"}])
def test_ssh_mission_recompose_reaches_core_from_verified_foreground(connected_actions, monkeypatch, selector):
    import base64

    from claudlobby import mission_edit
    from claudlobby.commands import operator_context, owner_api_stdio
    from claudlobby.plane import owner_service
    from tests.test_owner_ssh_api import Client, run_in_thread

    app, _, adapter, ctx, _, access, owner, _, token, _ = connected_actions
    access.allow_mission(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                         actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(adapter.root))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(adapter.package.installation.directory))
    monkeypatch.setattr(owner_api_stdio, "OPERATIONAL_ORIGIN", ORIGIN)
    monkeypatch.setattr(owner_service, "action_runtime_identity", lambda package: None)
    verified_roots = []
    monkeypatch.setattr(operator_context, "require_operator_context", lambda root, **_k: verified_roots.append(root))
    request_id, review = str(uuid4()), "a" * 64
    submitted = {**selector, "room": "example", "mission": "Review samples", "request_id": request_id, "review": review}
    calls = []

    def recompose(package, fleet, mission, operation, digest, *, authorize, guard, target):
        with guard():
            assert len(authorize()) == 64
        calls.append((package, fleet, mission, operation, digest, target))
        return {**selector, "request_id": operation, "phase": "quiesce"}

    monkeypatch.setattr(mission_edit, "recompose_mission", recompose)
    foreground = post(connected_actions, "mission-recompose", submitted)
    assert foreground.status_code == 403 and foreground.json() == {"state": "denied"}
    assert calls == []

    client = Client()
    try:
        thread, outcome = run_in_thread(client, app, "action-mission-recompose", submitted, token, origin=HOST)
        headers, chunk = client.frame(10), client.frame(10)
        assert headers["type"] == "headers" and headers["status"] == 200
        result = json.loads(base64.b64decode(chunk["data"]))
        assert result["request_id"] == request_id and result["phase"] == "quiesce"
        assert result.get("target") == selector.get("target")
        client.send("ack", chunk_id=chunk["chunk_id"])
        assert client.frame()["type"] == "end"
        thread.join(5)
        assert outcome == [None]
    finally:
        client.settle()
    assert verified_roots == [adapter.root] * 2
    assert calls == [(adapter.package, "example", submitted["mission"], request_id, review,
                      selector.get("target", "bot:engineer"))]


def test_recompose_reports_approval_change_at_guarded_reservation(connected_actions, monkeypatch):
    from claudlobby import mission_edit

    _, _, adapter, _, _, access, *_ = connected_actions
    authorities = iter(("old-approval", "new-approval"))
    review = "a" * 64
    preview = {"review": review, "changed": True}
    intent = {"snapshot": "original", "source": mission_edit._digest(b"declaration")}
    monkeypatch.setattr(mission_edit, "_review", lambda *args: (preview, intent))
    monkeypatch.setattr(mission_edit, "_review_inputs",
                        lambda *args: ({"fingerprint": "original"}, None, b"declaration"))

    def prepare(store, *, target, reserve_mission, mission_owner):
        with reserve_mission():
            pytest.fail("a changed approval must not reserve an update")

    monkeypatch.setattr(mission_edit, "_prepare_update_locked", prepare)
    with pytest.raises(mission_edit.MissionError, match="approval changed"):
        mission_edit.recompose_mission(adapter.package, "example", "Review samples", str(uuid4()), review,
                                       authorize=lambda: next(authorities), guard=access.mission_reservation)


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
    assert post(f,"context",{"room":"example"},Authorization="Bearer "+f[5].open_session(OWNER).token).status_code==403
    for raw in ['{"room":"example","room":"example"}', '{"room":NaN}', '[]', '{'+ ' '*33000 +'}']:
        r=f[1].post(PREFIX+"context",content=raw,headers={"Origin":ORIGIN,"Authorization":"Bearer "+f[8],"Content-Type":"application/json","X-Claudlobby-Owner":"1"})
        assert r.status_code==403


def test_action_queue_cancellation_and_shutdown_retain_started_work(connected_actions,monkeypatch):
    import threading
    import httpx
    f=connected_actions;allow(f,"message");handler=f[0].connected_actions
    entered=threading.Event();release=threading.Event();original=handler.actions.context
    def held(*args):
        result=original(*args);entered.set();assert release.wait(5);return result
    monkeypatch.setattr(handler.actions,"context",held)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=f[0]),base_url=HOST) as client:
            headers={"Origin":ORIGIN,"Authorization":"Bearer "+f[8],"Content-Type":"application/json","X-Claudlobby-Owner":"1"}
            jobs=[asyncio.create_task(client.post(PREFIX+"context",json={"room":"example"},headers=headers)) for _ in range(8)]
            for _ in range(200):
                if len(handler._workers)==8 and entered.is_set():break
                await asyncio.sleep(.005)
            assert len(handler._workers)==8 and entered.is_set()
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
        # send observes its original receipt internally; explicit receipt observes it again.
        assert checks == [adapter.root, adapter.root, adapter.root] and len(calls) == 1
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
