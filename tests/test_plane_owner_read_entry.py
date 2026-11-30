"""Exercise the entry over the real canonical host gate with synthetic ingress."""

from dataclasses import asdict, replace
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from claudlobby.plane.owner_connected_http import BINDING_PRECONDITION, PREFIX
from claudlobby.plane.owner_connector import ConnectorPeer
from claudlobby.plane.owner_read_entry import TICKET_HEADER, WorkspaceReadEntry, WorkspaceReadEntryConfig
from claudlobby.plane.workspace_entry_assertion import ExpectedEntryTicket, PURPOSE
from tests.test_plane_owner_connected_http import assertion, connected_http, http
from tests.test_plane_owner_workspace_http import OWNER, PLANE
from tests.test_plane_workspace_assertion import profile

ENTRY = "https://entry.example.test"
PRIVATE = "https://host.example.ts.net"
REF = str(uuid4())
CONTEXT = str(uuid4())
AUTH = TICKET_HEADER.decode()
BINDING = BINDING_PRECONDITION.decode()
SERVICE = "nSyntheticConnector"


def signed(fixture, config, **changes):
    claims = {**asdict(config.ticket), "context_generation": CONTEXT, "iss": config.ticket.issuer,
              "sub": config.ticket.subject, "aud": ENTRY + "/api/workspace-entry", "purpose": PURPOSE,
              "iat": fixture[3][0], "nbf": fixture[3][0], "exp": fixture[3][0] + 30, "jti": str(uuid4())}
    for key in ("issuer", "subject", "entry_origin"):
        del claims[key]
    for key in ("iat", "nbf", "exp"):
        claims[key] = int(claims[key])
    claims.update(changes)
    return jwt.encode(claims, fixture[4][0], algorithm="EdDSA", headers={"kid": fixture[4][1]["kid"]})


@pytest.fixture
def entry(connected_http):
    app, access, identity, _, profile = connected_http
    binding = access.workspace().active_binding(OWNER)
    peer = ConnectorPeer(SERVICE)
    access.connected().connector.replace(None, peer=peer, expected_binding=binding)
    app.connected_reads.verify_connected_peer = app.verify_principal
    app.connected_reads.authority = httpx.URL(PRIVATE).netloc.decode()
    identity[0] = peer
    config = WorkspaceReadEntryConfig(ExpectedEntryTicket(binding.issuer, binding.subject, binding.workspace_id,
        REF, 1, PLANE, ENTRY), PRIVATE, binding.owner.host_uid, binding.generation)
    requests = []
    private = httpx.ASGITransport(app=app)

    async def relay(request):
        requests.append(request)
        return await private.handle_async_request(request)

    gateway = WorkspaceReadEntry(config, upstream_transport=httpx.MockTransport(relay))

    async def keys(_):
        return json.dumps({"keys": [profile[1]]}).encode()

    gateway.keys.get = keys
    return gateway, config, requests, binding


def headers(entry, fixture, *, token=None, **claims):
    return {"Origin": PLANE, AUTH: signed(fixture, entry[1], **claims),
            **({"Authorization": f"Bearer {token}"} if token else {})}


def post(client, suffix, request_headers, body=None):
    return client.post(PREFIX + suffix, json=body if body is not None else {},
                       headers={**request_headers, "X-Claudlobby-Owner": "1"})


def login(client, entry, fixture):
    challenge = post(client, "challenge", headers(entry, fixture))
    assert challenge.status_code == 202, challenge.text
    value = challenge.json()
    issued = post(client, "issue", headers(entry, fixture),
        {"nonce": value["nonce"], "assertion": assertion(fixture, value)})
    assert issued.status_code == 200, issued.text
    return issued.json()["token"]


def test_canonical_round_trip_and_only_fixed_downstream_metadata(entry, connected_http):
    gateway, config, requests, _ = entry
    with TestClient(gateway, base_url=ENTRY) as client:
        token = login(client, entry, connected_http)
        proof = headers(entry, connected_http, token=token)
        result = client.get(PREFIX + "read/identities?fleet=data", headers={
            **proof, "X-Forwarded-For": "ignored", "Forwarded": "ignored"})
        assert result.status_code == 200 and result.json()["state"] == "ok"
        assert result.headers["access-control-allow-origin"] == PLANE
        assert "access-control-allow-credentials" not in result.headers and BINDING not in result.headers
        assert requests[-1].url.query == b"fleet=data"
        stream = client.get(PREFIX + "read/stream?once=1", headers={**proof, "Last-Event-ID": "0"})
        assert stream.status_code == 200 and stream.headers["content-type"].startswith("text/event-stream")
        assert "data: " in stream.text
        assert requests[-1].headers["Last-Event-ID"] == "0"
        logout = post(client, "logout", proof)
        assert logout.status_code == 200
        assert client.get(PREFIX + "status", headers=proof).status_code == 403
    for request in requests:
        assert request.url.host == httpx.URL(PRIVATE).host
        assert request.headers[BINDING] == config.binding
        assert request.headers["Origin"] == PLANE
        assert not any(key in request.headers for key in (AUTH, "Cookie", "Forwarded", "X-Forwarded-For"))


@pytest.mark.parametrize("claims", [
    {"sub": str(uuid4())}, {"workspace_id": str(uuid4())}, {"reference_id": str(uuid4())},
    {"context_generation": "invalid"}, {"revision": 2}, {"revision": True}, {"operational_origin": ENTRY},
    {"purpose": "claudfather-workspace-host-session-v1"}, {"aud": ENTRY}, {"iss": PRIVATE},
    {"iat": 1799999970, "nbf": 1799999970, "exp": 1800000000}, {"exp": 1800000031},
])
def test_wrong_ticket_refuses_before_any_downstream(entry, connected_http, claims):
    gateway, _, requests, _ = entry
    with TestClient(gateway, base_url=ENTRY) as client:
        assert post(client, "challenge", headers(entry, connected_http, **claims)).status_code == 403
    assert not requests


def test_uncredentialed_and_out_of_scope_calls_never_reach_host(entry, connected_http):
    gateway, _, requests, _ = entry
    proof = headers(entry, connected_http)
    with TestClient(gateway, base_url=ENTRY) as client:
        assert post(client, "challenge", {"Origin": PLANE}).status_code == 403
        assert post(client, "challenge", {**proof, AUTH: "invalid"}).status_code == 403
        assert post(client, "challenge", {**proof, "Cookie": "session=fake"}).status_code == 403
        assert post(client, "challenge", {**proof, "Origin": PRIVATE}).status_code == 403
        assert post(client, "challenge", {**proof, "Host": "wrong.example.test"}).status_code == 403
        assert post(client, "challenge", {**proof, BINDING: "untrusted"}).status_code == 403
        assert post(client, "challenge", proof, {"bad": True}).status_code == 400
        assert post(client, "issue", proof, {"bad": True}).status_code == 400
        for suffix in ("renew", "setup/state", "actions/send", "read/summary"):
            assert post(client, suffix, proof).status_code == 400
    assert not requests


def test_exact_preflight_is_local_and_grants_no_fetch(entry, connected_http):
    gateway, _, requests, _ = entry
    preflight = {"Origin": PLANE, "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": f"content-type,x-claudlobby-owner,{AUTH}"}
    with TestClient(gateway, base_url=ENTRY) as client:
        response = client.options(PREFIX + "challenge", headers=preflight)
        assert response.status_code == 204 and response.headers["Access-Control-Allow-Origin"] == PLANE
        assert response.headers["Access-Control-Allow-Headers"] == f"content-type, x-claudlobby-owner, {AUTH}"
        assert "Access-Control-Allow-Credentials" not in response.headers
        assert client.options(PREFIX + "challenge", headers={**preflight, "Origin": PRIVATE}).status_code == 403
        assert client.options(PREFIX + "challenge", headers={**preflight, AUTH: "unexpected"}).status_code == 403
        assert client.options(PREFIX + "challenge", headers={**preflight,
            "Access-Control-Request-Headers": f"{AUTH},authorization,content-type,x-claudlobby-owner"}).status_code == 403
        assert client.options(PREFIX + "actions/send", headers=preflight).status_code == 400
        assert client.options(PREFIX + "read/stream?once=1", headers={
            "Origin": PLANE, "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": f"{AUTH},authorization,last-event-id"}).status_code == 204
    assert not requests


def test_stale_binding_generation_and_revoked_grant_are_refused_by_actual_host(entry, connected_http):
    gateway, config, _, binding = entry
    access = connected_http[1]
    with TestClient(gateway, base_url=ENTRY) as client:
        proof = headers(entry, connected_http, context_generation=str(uuid4()))
        token = login(client, entry, connected_http)
        assert client.get(PREFIX + "status", headers={**proof, "Authorization": f"Bearer {token}"}).status_code == 200
        gateway.config = replace(config, binding_generation=str(uuid4()))
        assert post(client, "challenge", proof).status_code == 403
        assert client.get(PREFIX + "read/summary", headers={**proof, "Authorization": f"Bearer {token}"}).status_code == 403
        with sqlite3.connect(access.path) as conn:
            assert conn.execute("SELECT count(*) FROM connector_challenges").fetchone()[0] == 0
        wrong_workspace = replace(config, ticket=replace(config.ticket, workspace_id=str(uuid4())))
        gateway.config = wrong_workspace
        signed_for_wrong_workspace = {"Origin": PLANE, AUTH: signed(connected_http, wrong_workspace)}
        assert post(client, "challenge", signed_for_wrong_workspace).status_code == 403
        gateway.config = config
        access.workspace().revoke(expected_binding=binding, expected_owner=binding.owner)
        assert post(client, "challenge", proof).status_code == 403
        assert client.get(PREFIX + "status", headers={**proof, "Authorization": f"Bearer {token}"}).status_code == 403


def test_refuse_unacknowledged_or_redirecting_downstream(entry, connected_http):
    _, config, _, _ = entry

    async def keys(_):
        return json.dumps({"keys": [connected_http[4][1]]}).encode()

    for response in (httpx.Response(302, headers={"Location": PRIVATE + "/elsewhere"}),
                     httpx.Response(202, json={"state": "unverified"}),
                     httpx.Response(202, headers={BINDING: config.binding, "Set-Cookie": "private=secret"}, json={})):
        calls = []
        async def relay(request):
            calls.append(request)
            return response

        gateway = WorkspaceReadEntry(config, upstream_transport=httpx.MockTransport(relay))
        gateway.keys.get = keys
        with TestClient(gateway, base_url=ENTRY) as client:
            result = post(client, "challenge", headers(entry, connected_http))
            assert result.status_code == 503 and result.json() == {"state": "unavailable"}
            assert "Location" not in result.headers and "Set-Cookie" not in result.headers
        assert len(calls) == 1


def test_cli_loads_exact_owner_only_configuration(entry, tmp_path, monkeypatch):
    from claudlobby.__main__ import main
    from claudlobby.commands import owner_read_entry

    config = entry[1]
    raw = {**asdict(config.ticket), "private_origin": config.private_origin,
           "host_uid": config.host_uid, "binding_generation": config.binding_generation}
    path = tmp_path / "entry.json"
    path.write_text(json.dumps(raw))
    path.chmod(0o600)
    calls = []
    monkeypatch.setattr(owner_read_entry, "serve", lambda config, path: calls.append((config, path)))
    socket = tmp_path / "entry.sock"
    args = ["host", "owner", "serve-workspace-read-entry", "--config", str(path), "--socket", str(socket)]
    assert main(args) == 0
    assert calls == [(config, socket)]
    path.chmod(0o644)
    assert main(args) != 0
    assert len(calls) == 1


def test_ticket_expiring_during_request_admission_never_reaches_host(entry, connected_http, monkeypatch):
    from claudlobby.plane import owner_read_entry

    gateway, _, requests, _ = entry
    monkeypatch.setattr(owner_read_entry, "time", SimpleNamespace(time=lambda: connected_http[3][0] + 30))
    with TestClient(gateway, base_url=ENTRY) as client:
        assert post(client, "challenge", headers(entry, connected_http)).status_code == 403
    assert not requests


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def test_stream_relays_complete_frames_and_stops_at_an_oversize_frame(entry, connected_http, monkeypatch):
    from claudlobby.plane import owner_read_entry

    _, config, _, _ = entry
    monkeypatch.setattr(owner_read_entry, "_MAX_DATA_BYTES", 128)

    async def relay(request):
        return httpx.Response(200, headers={BINDING: config.binding, "Content-Type": "text/event-stream"},
                              stream=Chunks([b": pi", b"ng\n\n", b"data:" + b"x" * 128, b"\n\n"]))

    gateway = WorkspaceReadEntry(config, upstream_transport=httpx.MockTransport(relay))

    async def keys(_):
        return json.dumps({"keys": [connected_http[4][1]]}).encode()

    gateway.keys.get = keys
    with TestClient(gateway, base_url=ENTRY) as client:
        response = client.get(PREFIX + "read/stream", headers=headers(entry, connected_http, token="A" * 43))
        assert response.status_code == 200
        assert response.content == b": ping\n\n"


def _clocked_gateway(entry, fixture, monkeypatch, relay):
    from claudlobby.plane import owner_read_entry

    _, config, _, _ = entry
    clock = SimpleNamespace(wall=fixture[3][0], monotonic=100.0)
    monkeypatch.setattr(owner_read_entry, "time", SimpleNamespace(time=lambda: clock.wall))
    monkeypatch.setattr(owner_read_entry, "monotonic", lambda: clock.monotonic)
    gateway = WorkspaceReadEntry(config, upstream_transport=httpx.MockTransport(relay))

    async def keys(_):
        return json.dumps({"keys": [fixture[4][1]]}).encode()

    gateway.keys.get = keys
    return gateway, clock


@pytest.mark.parametrize("suffix", ["read/summary", "status", "challenge", "issue"])
def test_expiry_during_buffered_private_response_withholds_body(entry, connected_http, monkeypatch, suffix):
    _, config, _, _ = entry
    calls = []

    class DelayedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"private":"'
            clock.wall += 10
            yield b'late response"}'

    async def relay(request):
        calls.append(request)
        return httpx.Response(202 if suffix == "challenge" else 200,
            headers={BINDING: config.binding, "Content-Type": "application/json"}, stream=DelayedBody())

    gateway, clock = _clocked_gateway(entry, connected_http, monkeypatch, relay)
    before_expiry = {"exp": int(clock.wall) + 10}
    with TestClient(gateway, base_url=ENTRY) as client:
        if suffix == "challenge":
            response = post(client, suffix, headers(entry, connected_http, **before_expiry))
        elif suffix == "issue":
            response = post(client, suffix, headers(entry, connected_http, **before_expiry),
                            {"nonce": "A" * 43, "assertion": "test"})
        else:
            response = client.get(PREFIX + suffix, headers=headers(entry, connected_http, token="A" * 43,
                                                                   **before_expiry))
        assert response.status_code == 403 and response.json() == {"state": "denied"}
        assert len(calls) == 1, "discarded host responses never replay the original request"


def test_stream_expiry_filters_late_frames_and_fresh_ticket_resumes(entry, connected_http, monkeypatch):
    _, config, _, _ = entry
    calls = []

    class ExpiringStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"id: 4\ndata: first\n\n"
            # A backwards wall-clock correction cannot extend the prior
            # deadline through the monotonic cap.
            clock.wall -= 1
            clock.monotonic += 10
            yield b"id: 5\ndata: late\n\n"

    async def relay(request):
        calls.append(request)
        stream = ExpiringStream() if len(calls) == 1 else Chunks([b"id: 5\ndata: resumed\n\n"])
        return httpx.Response(200, headers={BINDING: config.binding, "Content-Type": "text/event-stream"}, stream=stream)

    gateway, clock = _clocked_gateway(entry, connected_http, monkeypatch, relay)
    with TestClient(gateway, base_url=ENTRY) as client:
        first = client.get(PREFIX + "read/stream", headers=headers(
            entry, connected_http, token="A" * 43, exp=int(clock.wall) + 10))
        assert first.status_code == 200 and first.content == b"id: 4\ndata: first\n\n"
        clock.wall = connected_http[3][0] + 10
        assert client.get(PREFIX + "read/stream", headers=headers(
            entry, connected_http, token="A" * 43, exp=int(clock.wall))).status_code == 403
        resumed = client.get(PREFIX + "read/stream", headers={
            **headers(entry, connected_http, token="A" * 43), "Last-Event-ID": "4"})
        assert resumed.status_code == 200 and resumed.content == b"id: 5\ndata: resumed\n\n"
        assert len(calls) == 2 and calls[-1].headers["Last-Event-ID"] == "4"


def test_ticket_deadline_cancels_stalled_upstream_before_private_response(entry, connected_http, monkeypatch):
    import asyncio
    from claudlobby.plane import owner_read_entry

    calls = []
    cancelled = []
    wall = connected_http[3][0]

    async def relay(request):
        calls.append(request)
        try:
            await asyncio.sleep(2)
        finally:
            cancelled.append(True)
        return httpx.Response(200, json={"state": "private"})

    gateway, _ = _clocked_gateway(entry, connected_http, monkeypatch, relay)
    from time import monotonic
    start = monotonic()
    monkeypatch.setattr(owner_read_entry, "monotonic", monotonic)
    monkeypatch.setattr(owner_read_entry, "time", SimpleNamespace(time=lambda: wall + .75 + (monotonic() - start)))
    with TestClient(gateway, base_url=ENTRY) as client:
        response = client.get(PREFIX + "read/summary", headers=headers(
            entry, connected_http, token="A" * 43, exp=int(wall) + 1))
        assert response.status_code == 403 and response.json() == {"state": "denied"}
        assert len(calls) == len(cancelled) == 1


def test_issue_uses_ticket_budget_and_rejects_duplicate_input(entry, connected_http, monkeypatch):
    _, config, _, _ = entry
    calls = []

    async def relay(request):
        calls.append(request)
        return httpx.Response(403)

    gateway, clock = _clocked_gateway(entry, connected_http, monkeypatch, relay)
    proof = headers(entry, connected_http)
    body = {"nonce": "A" * 43, "assertion": "test"}
    with TestClient(gateway, base_url=ENTRY) as client:
        duplicate_header = list(proof.items()) + [(AUTH, proof[AUTH]), ("X-Claudlobby-Owner", "1")]
        assert client.post(PREFIX + "issue", json=body, headers=duplicate_header).status_code == 403
        assert client.post(PREFIX + "issue", content=b'{"nonce":"a","nonce":"b","assertion":"test"}',
                           headers={**proof, "X-Claudlobby-Owner": "1",
                                    "Content-Type": "application/json"}).status_code == 400
        assert not calls
        assert post(client, "issue", proof, body).status_code == 403
        assert len(calls) == 1 and calls[0].extensions["timeout"]["read"] == 30
        clock.wall += 20
        assert post(client, "issue", proof, body).status_code == 403
        assert len(calls) == 2 and calls[1].extensions["timeout"]["read"] == 10


def test_ticket_deadline_releases_a_blocked_client_send(entry, connected_http, monkeypatch):
    import asyncio
    from time import monotonic
    from claudlobby.plane import owner_read_entry

    _, config, _, _ = entry
    sent = []
    cancelled = []
    wall = connected_http[3][0]

    async def relay(request):
        return httpx.Response(200, headers={BINDING: config.binding, "Content-Type": "application/json"},
                              stream=Chunks([b'{"private":"data"}']))

    gateway, _ = _clocked_gateway(entry, connected_http, monkeypatch, relay)
    start = monotonic()
    monkeypatch.setattr(owner_read_entry, "monotonic", monotonic)
    monkeypatch.setattr(owner_read_entry, "time", SimpleNamespace(time=lambda: wall + .75 + (monotonic() - start)))
    request_headers = headers(entry, connected_http, token="A" * 43, exp=int(wall) + 1)
    request_headers["Host"] = "entry.example.test"

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def blocked_send(message):
        if message.get("body"):
            try:
                await asyncio.sleep(2)
            finally:
                cancelled.append(True)
        sent.append(message)

    async def run():
        try:
            await gateway({"type": "http", "method": "GET", "path": PREFIX + "read/summary",
                           "headers": [(key.lower().encode(), value.encode())
                                       for key, value in request_headers.items()]}, receive, blocked_send)
        finally:
            await gateway.client.aclose()

    asyncio.run(run())
    assert len(sent) == 1 and sent[0]["type"] == "http.response.start"
    assert cancelled == [True] and gateway._active[False] == 0
