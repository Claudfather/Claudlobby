"""Exercise the entry over the real canonical host gate with synthetic ingress."""

import base64
import hashlib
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
from claudlobby.plane.workspace_entry_assertion import (
    ENROLLMENT_PATH, ENROLLMENT_PURPOSE, ExpectedEntryTicket, PURPOSE,
)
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
def entry(connected_http, monkeypatch):
    from claudlobby.plane import owner_read_entry

    app, access, identity, clock, profile = connected_http
    monkeypatch.setattr(owner_read_entry, "time", SimpleNamespace(time=lambda: clock[0]))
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


def test_configured_entry_selects_connector_transport(entry):
    from claudlobby.plane.owner_entry_dial import ConnectorTransport

    config = replace(entry[1], private_origin="https://xn--bcher-kva.fixture.ts.net",
                     connector_socket="/run/fixture/connector.sock")
    gateway = WorkspaceReadEntry(config)
    with TestClient(gateway, base_url=ENTRY):
        assert isinstance(gateway.client._transport, ConnectorTransport)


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
    path.write_text(json.dumps({**raw, "connector_socket": "/run/fixture/connector.sock"}))
    assert main(args) == 0
    assert calls[-1][0].connector_socket == "/run/fixture/connector.sock"
    for invalid in (None, "relative.sock"):
        path.write_text(json.dumps({**raw, "connector_socket": invalid}))
        assert main(args) != 0
    path.write_text(json.dumps(raw))
    path.chmod(0o644)
    assert main(args) != 0
    assert len(calls) == 2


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

    calls = []
    cancelled = []
    sent = []
    wall = connected_http[3][0]

    async def relay(request):
        calls.append(request)
        loop = asyncio.get_running_loop()
        stalled = loop.create_future()

        def release_if_pending():
            if not stalled.done():
                stalled.set_result(None)

        # The upstream stalls past the ticket's exp. Give the deadline timer
        # a loop turn before releasing a broken relay so the regression
        # fails instead of hanging.
        clock.wall += 1
        clock.monotonic += 1
        loop.call_soon(loop.call_soon, release_if_pending)
        try:
            await stalled
        except asyncio.CancelledError:
            cancelled.append(request)
            raise
        pytest.fail("expired upstream relay was not cancelled")

    gateway, clock = _clocked_gateway(entry, connected_http, monkeypatch, relay)
    clock.wall += .75
    request_headers = headers(entry, connected_http, token="A" * 43, exp=int(wall) + 1)
    request_headers["Host"] = "entry.example.test"

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    async def run():
        with monkeypatch.context() as loop_clock:
            loop_clock.setattr(asyncio.get_running_loop(), "time", lambda: clock.monotonic)
            try:
                await gateway({"type": "http", "method": "GET", "path": PREFIX + "read/summary",
                               "headers": [(key.lower().encode(), value.encode())
                                           for key, value in request_headers.items()]}, receive, send)
            finally:
                await gateway.client.aclose()

    asyncio.run(run())
    starts = [message for message in sent if message["type"] == "http.response.start"]
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    assert len(starts) == 1 and starts[0]["status"] == 403 and json.loads(body) == {"state": "denied"}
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

    _, config, _, _ = entry
    private_body = b'{"private":"data"}'
    sent = []
    cancelled = []
    wall = connected_http[3][0]

    async def relay(request):
        return httpx.Response(200, headers={BINDING: config.binding, "Content-Type": "application/json"},
                              stream=Chunks([private_body]))

    gateway, clock = _clocked_gateway(entry, connected_http, monkeypatch, relay)
    clock.wall += .75
    request_headers = headers(entry, connected_http, token="A" * 43, exp=int(wall) + 1)
    request_headers["Host"] = "entry.example.test"

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def blocked_send(message):
        if message.get("body") != private_body:
            sent.append(message)
            return

        loop = asyncio.get_running_loop()
        stalled = loop.create_future()

        def release_if_pending():
            if not stalled.done():
                stalled.set_result(None)

        def expire_while_blocked():
            clock.wall += 1
            clock.monotonic += 1
            # Give the deadline timer a loop turn before releasing a
            # broken send so the regression fails instead of hanging.
            loop.call_soon(loop.call_soon, release_if_pending)

        loop.call_soon(expire_while_blocked)
        try:
            await stalled
        except asyncio.CancelledError:
            cancelled.append(private_body)
            raise
        pytest.fail("expired private send was not cancelled")

    async def run():
        with monkeypatch.context() as loop_clock:
            loop_clock.setattr(asyncio.get_running_loop(), "time", lambda: clock.monotonic)
            try:
                await gateway({"type": "http", "method": "GET", "path": PREFIX + "read/summary",
                               "headers": [(key.lower().encode(), value.encode())
                                           for key, value in request_headers.items()]}, receive, blocked_send)
            finally:
                await gateway.client.aclose()

    asyncio.run(run())
    assert len(sent) == 1 and sent[0]["type"] == "http.response.start" and sent[0]["status"] == 200
    assert cancelled == [private_body] and gateway._active[False] == 0


ENROLL_RESPONSE_BYTES = bytes(range(32))
ENROLL_RESPONSE = base64.urlsafe_b64encode(ENROLL_RESPONSE_BYTES).decode().rstrip("=")
ENROLL_RESPONSE_SHA256 = hashlib.sha256(ENROLL_RESPONSE_BYTES).hexdigest()


def enrollment_ticket(entry, fixture, **claims):
    return signed(fixture, entry[1], **{
        "aud": ENTRY + ENROLLMENT_PATH,
        "purpose": ENROLLMENT_PURPOSE,
        "exp": int(fixture[3][0]) + 120,
        "response_sha256": ENROLL_RESPONSE_SHA256,
        **claims,
    })


def stage_enrollment(entry, fixture, ticket, response=ENROLL_RESPONSE):
    connector = fixture[1].connected().connector
    digest = hashlib.sha256(ticket.encode("ascii")).hexdigest()
    connector.stage_enrollment(connector.status(), entry[3], ticket_sha256=digest,
        response=response, expires_at=int(fixture[3][0]) + 120)
    return digest


def test_real_workspace_enrollment_redeems_only_the_current_exact_grant(entry, connected_http):
    gateway, config, requests, _ = entry
    ticket = enrollment_ticket(entry, connected_http)
    digest = stage_enrollment(entry, connected_http, ticket)
    proof = {"Origin": config.ticket.issuer, AUTH: ticket}
    with TestClient(gateway, base_url=ENTRY) as client:
        result = client.post(ENROLLMENT_PATH, headers=proof)
        assert result.status_code == 200 and result.json() == {"response": ENROLL_RESPONSE}
        assert "access-control-allow-origin" not in result.headers
        assert BINDING not in result.headers
        assert "no-store" in result.headers["cache-control"]
        assert len(requests) == 1
        request = requests[0]
        assert request.method == "POST" and request.url == PRIVATE + PREFIX + "enrollment"
        assert request.headers[BINDING] == config.binding
        assert request.headers["Origin"] == PLANE
        assert json.loads(request.content) == {"ticket_sha256": digest}
        assert not any(header in request.headers for header in (AUTH, "Cookie", "Authorization"))
        assert ticket.encode() not in request.content

        # A different signed credential for the same fixed tuple cannot obtain the retained proof.
        assert client.post(ENROLLMENT_PATH, headers={**proof, AUTH: enrollment_ticket(entry, connected_http)}).status_code == 403
        connected_http[2][0] = ConnectorPeer("nDifferentConnector")
        assert client.post(ENROLLMENT_PATH, headers=proof).status_code == 403
        connected_http[2][0] = ConnectorPeer(SERVICE)
        connector = connected_http[1].connected().connector
        assert connector.replace(connector.status())
        assert client.post(ENROLLMENT_PATH, headers=proof).status_code == 403


def test_workspace_enrollment_isolated_from_entry_reads_and_accepts_only_empty_shell_post(entry, connected_http):
    gateway, config, requests, _ = entry
    signed_enrollment = enrollment_ticket(entry, connected_http)
    good = {"Origin": config.ticket.issuer, AUTH: signed_enrollment}
    with TestClient(gateway, base_url=ENTRY) as client:
        for response in (
            client.post(ENROLLMENT_PATH, headers={**good, AUTH: signed(connected_http, config)}),
            client.post(ENROLLMENT_PATH, headers={**good, "Origin": PLANE}),
            client.post(ENROLLMENT_PATH, headers={**good, "Cookie": "not-forwarded"}),
            client.post(ENROLLMENT_PATH, headers={**good, "Authorization": "not-forwarded"}),
            client.post(ENROLLMENT_PATH, headers={**good, "Content-Type": "application/json"}),
            client.post(ENROLLMENT_PATH, headers={**good, "Host": "unrelated.example.test"}),
            client.post(ENROLLMENT_PATH, headers={**good, BINDING: config.binding}),
            client.post(ENROLLMENT_PATH, headers=good, content=b"{}"),
            client.post(ENROLLMENT_PATH + "?anything=1", headers=good),
            client.post(ENROLLMENT_PATH.replace("enrollment", "%65nrollment"), headers=good),
            client.get(ENROLLMENT_PATH, headers=good),
            client.options(ENROLLMENT_PATH, headers=good),
            client.post(PREFIX + "enrollment", headers={**good, "Origin": PLANE}),
            post(client, "challenge", headers(entry, connected_http, purpose=ENROLLMENT_PURPOSE)),
            post(client, "issue", {**good, "Origin": PLANE}, {"nonce": "ignored", "assertion": "ignored"}),
        ):
            assert response.status_code in (400, 403)
            assert "response" not in response.json()
        assert not requests


@pytest.mark.parametrize("claims", [
    {"response_sha256": "A" * 64}, {"response_sha256": 1}, {"response_sha256": "a" * 63},
    {"response_sha256": None}, {"aud": ENTRY + "/api/workspace-entry"}, {"purpose": PURPOSE},
    {"context_generation": "bad"}, {"revision": True}, {"reference_id": str(uuid4())},
])
def test_enrollment_wrong_ticket_never_reaches_private_host(entry, connected_http, claims):
    gateway, config, requests, _ = entry
    with TestClient(gateway, base_url=ENTRY) as client:
        ticket = enrollment_ticket(entry, connected_http, **claims)
        assert client.post(ENROLLMENT_PATH, headers={"Origin": config.ticket.issuer, AUTH: ticket}).status_code == 403
        assert not requests


def test_enrollment_ticket_caps_lifetime_without_extending_read_ticket(entry, connected_http):
    gateway, config, requests, _ = entry
    with TestClient(gateway, base_url=ENTRY) as client:
        now = int(connected_http[3][0])
        ticket = enrollment_ticket(entry, connected_http, exp=now + 121)
        assert client.post(ENROLLMENT_PATH, headers={"Origin": config.ticket.issuer, AUTH: ticket}).status_code == 403
        assert post(client, "challenge", headers(entry, connected_http, exp=now + 31)).status_code == 403
        assert not requests


@pytest.mark.parametrize("body", [
    b'{"response":"too-short"}',
    b'{"response":"' + ENROLL_RESPONSE.encode() + b'","extra":false}',
    b'{"response":"different","response":"' + ENROLL_RESPONSE.encode() + b'"}',
    json.dumps({"response": "A" * 43}).encode(),
])
def test_entry_refuses_an_unbound_or_noncanonical_enrollment_response(entry, connected_http, body):
    _, config, _, _ = entry
    calls = []

    async def upstream(request):
        calls.append(request)
        return httpx.Response(200, stream=Chunks([body]), headers={
            "content-type": "application/json", BINDING: config.binding})

    gateway = WorkspaceReadEntry(config, upstream_transport=httpx.MockTransport(upstream))
    gateway.keys.get = entry[0].keys.get
    with TestClient(gateway, base_url=ENTRY) as client:
        proof = enrollment_ticket(entry, connected_http)
        refused = client.post(ENROLLMENT_PATH, headers={"Origin": config.ticket.issuer, AUTH: proof})
        assert refused.status_code == 503 and refused.json() == {"state": "unavailable"}
        assert len(calls) == 1


def test_private_enrollment_requires_post_binding_and_fresh_tagged_peer(entry, connected_http):
    _, config, _, _ = entry
    app, _, identity, _, _ = connected_http
    digest = stage_enrollment(entry, connected_http, enrollment_ticket(entry, connected_http))
    expected = {"Origin": PLANE, BINDING: config.binding, "X-Claudlobby-Owner": "1"}
    path = PREFIX + "enrollment"
    with TestClient(app, base_url=PRIVATE) as client:
        for response in (
            client.post(path, headers={"Origin": PLANE, "X-Claudlobby-Owner": "1"}, json={"ticket_sha256": digest}),
            client.post(path, headers={**expected, BINDING: config.binding.replace(config.binding_generation, str(uuid4()))},
                        json={"ticket_sha256": digest}),
            client.post(path, headers={**expected, AUTH: "unexpected"}, json={"ticket_sha256": digest}),
            client.post(path, headers=expected, json={"ticket_sha256": digest, "extra": True}),
            client.post(path, headers=expected, json={"ticket_sha256": "A" * 64}),
            client.options(path, headers=expected),
            client.get(path, headers=expected),
        ):
            assert response.status_code in (400, 403)
            assert "response" not in response.json()
        identity[0] = OWNER
        denied = client.post(path, headers=expected, json={"ticket_sha256": digest})
        assert denied.status_code == 403 and "response" not in denied.json()
        identity[0] = ConnectorPeer(SERVICE)
        admitted = client.post(path, headers=expected, json={"ticket_sha256": digest})
        assert admitted.status_code == 200 and admitted.json() == {"response": ENROLL_RESPONSE}

        peers = iter((ConnectorPeer(SERVICE), ConnectorPeer("nReplacement")))
        async def drifting_peer(_):
            return next(peers)
        app.connected_reads.verify_connected_peer = drifting_peer
        changed = client.post(path, headers=expected, json={"ticket_sha256": digest})
        assert changed.status_code == 403 and "response" not in changed.json()


def test_enrollment_never_follows_a_private_redirect(entry, connected_http):
    _, config, _, _ = entry
    calls = []

    async def upstream(request):
        calls.append(request)
        return httpx.Response(307, headers={"Location": PRIVATE + PREFIX + "read/summary"})

    gateway = WorkspaceReadEntry(config, upstream_transport=httpx.MockTransport(upstream))
    gateway.keys.get = entry[0].keys.get
    with TestClient(gateway, base_url=ENTRY) as client:
        proof = enrollment_ticket(entry, connected_http)
        response = client.post(ENROLLMENT_PATH, headers={"Origin": config.ticket.issuer, AUTH: proof})
        assert response.status_code == 503 and "location" not in response.headers
        assert len(calls) == 1 and calls[0].url.path == PREFIX + "enrollment"


@pytest.fixture
def configured_enrollment(entry, connected_http, monkeypatch, tmp_path):
    from socketserver import BaseRequestHandler, UnixStreamServer
    from threading import Thread

    from claudlobby import config
    from claudlobby.commands import owner_read_entry
    from claudlobby.plane import owner_setup

    binding = entry[3]
    seen = []
    class OwnerListener(BaseRequestHandler):
        def handle(self):
            with self.request.makefile("rb") as request:
                path = request.readline().decode("ascii").split()[1]
                headers = {}
                while (line := request.readline()) != b"\r\n":
                    key, value = line.decode("ascii").strip().split(":", 1)
                    headers[key.lower()] = value.strip()
            seen.append((path, headers["host"]))
            self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")

    path = tmp_path / "owner.sock"
    with UnixStreamServer(str(path), OwnerListener) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        job = {"enroll": True, "unit": "service", "script": "$CLAUDLOBBY_CLI",
               "origin": PRIVATE, "socket": str(path), "workspace_issuer": binding.issuer,
               "workspace_origin": binding.operational_origin}
        monkeypatch.setattr(config, "load_host_jobs", lambda: {"plane-owner": job})
        monkeypatch.setattr(owner_setup, "managed_setup", lambda root: None)
        try:
            yield owner_read_entry, SimpleNamespace(origin=lambda: PRIVATE), job, seen
        finally:
            server.shutdown()
            thread.join()


def test_first_grant_uses_the_existing_entry_config_and_redeems_a_signed_selection(
        entry, connected_http, configured_enrollment, tmp_path, monkeypatch):
    from claudlobby.__main__ import main
    from claudlobby.commands import owner_stdio
    from claudlobby.plane import owner_connector_observation as observation

    caller, native, _, seen = configured_enrollment
    host_app, access, identity, _, _ = connected_http
    binding = entry[3]
    workspace = {name: getattr(binding, name) for name in ("issuer", "subject", "workspace_id")}
    peer = ConnectorPeer(SERVICE)
    selected = observation.ConnectorObservation(peer, "192.0.2.24")
    connector = access.connected().connector
    assert connector.replace(connector.status())
    monkeypatch.setattr(observation, "observe_connector", lambda: selected)
    ticket = enrollment_ticket(entry, connected_http, aud=PRIVATE + ":8443" + ENROLLMENT_PATH)
    receipt = {"ticket_sha256": hashlib.sha256(ticket.encode("ascii")).hexdigest(),
               "response": ENROLL_RESPONSE, "expires_at": int(connected_http[3][0]) + 120}
    approvals = []
    def approve(action, scope, **_):
        approvals.append((action, scope))

    selector = {"id": REF, "revision": 1}
    channel = SimpleNamespace(approve=approve, check_cancel=lambda: None)
    def enroll(reference=selector):
        return owner_stdio._workspace_connector(access, channel, "enroll", workspace,
            enrollment=receipt, reference=reference, profile=native)
    (access.root / "state/owner").mkdir(mode=0o700)
    assert enroll() == {"state": "workspace_connector_enrollment_staged"}
    assert len(approvals) == 1
    assert approvals[0][0] == "enable_workspace_connector_enrollment"
    assert approvals[0][1]["node_id"] == SERVICE
    assert connector.status().peer == peer

    document = access.root / "state/owner/workspace-read-entry.json"
    config = caller.load_config(document)
    assert caller.derive_config(access, native, observed=selected, expected_binding=binding,
                                expected_grant=connector.status(), reference_id=REF, revision=1) == config
    assert config.binding == f"{binding.owner.host_uid}:{binding.generation}:{binding.subject}:{binding.workspace_id}"
    assert config.private_origin == PRIVATE and config.ticket.entry_origin == PRIVATE + ":8443"
    assert config.connector_socket == str(observation.CONNECTOR_SOCKET)
    assert config.ticket.reference_id == REF and config.ticket.revision == 1
    assert seen == [("/owner", "host.example.ts.net")] * 3
    inode = document.stat().st_ino
    assert enroll() == {"state": "workspace_connector_enrollment_staged"}
    assert approvals[-1][0] == "stage_workspace_connector_enrollment"
    with pytest.raises(owner_stdio.StdioRefused, match="workspace_connector_changed"):
        enroll({"id": str(uuid4()), "revision": 1})
    assert len(approvals) == 2
    assert document.stat().st_ino == inode and caller.load_config(document) == config
    assert ticket not in document.read_text()
    assert ENROLL_RESPONSE not in document.read_text()

    listener = tmp_path / "entry.sock"
    upstream = httpx.ASGITransport(app=host_app)
    relayed = []
    async def relay(request):
        relayed.append(request)
        return await upstream.handle_async_request(request)

    def serve(loaded, socket_path):
        assert loaded == config and socket_path == listener
        gateway = WorkspaceReadEntry(loaded, upstream_transport=httpx.MockTransport(relay))
        gateway.keys.get = entry[0].keys.get
        identity[0] = peer
        with TestClient(gateway, base_url=config.ticket.entry_origin) as client:
            # A signed selection for different reference routing cannot reach
            # the private host, even though a real connector has been approved.
            other = enrollment_ticket(entry, connected_http, aud=config.ticket.entry_origin + ENROLLMENT_PATH,
                                      reference_id=str(uuid4()))
            assert client.post(ENROLLMENT_PATH, headers={"Origin": binding.issuer, AUTH: other}).status_code == 403
            assert not relayed
            result = client.post(ENROLLMENT_PATH, headers={"Origin": binding.issuer, AUTH: ticket})
            assert result.status_code == 200 and result.json() == {"response": ENROLL_RESPONSE}
            assert len(relayed) == 1

    monkeypatch.setattr(caller, "serve", serve)
    assert main(["host", "owner", "serve-workspace-read-entry", "--config", str(document),
                 "--socket", str(listener)]) == 0


def test_derive_entry_config_refuses_another_installed_host_or_connector(
        entry, connected_http, configured_enrollment):
    from claudlobby.plane.owner_access import AccessDenied
    from claudlobby.plane.owner_connector_observation import ConnectorObservation
    caller, native, installed, _ = configured_enrollment
    access, binding = connected_http[1], entry[3]
    grant = access.connected().connector.status()
    selected = ConnectorObservation(grant.peer, "192.0.2.24")
    with pytest.raises(AccessDenied):
        caller.derive_config(access, native, observed=selected, expected_binding=binding,
                             expected_grant=None, reference_id=REF, revision=1)
    with pytest.raises(AccessDenied):
        caller.derive_config(access, native, observed=ConnectorObservation(ConnectorPeer("nUnrelated"), "192.0.2.25"),
                             expected_binding=binding, expected_grant=grant, reference_id=REF, revision=1)
    installed.update(enroll=False, origin=None)
    with pytest.raises(AccessDenied, match="workspace_entry_listener_absent"):
        caller.derive_config(access, native, observed=selected, expected_binding=binding,
                             expected_grant=grant, reference_id=REF, revision=1)
    installed.update(enroll=True, origin="https://other.example.ts.net")
    with pytest.raises(AccessDenied):
        caller.derive_config(access, native, observed=selected, expected_binding=binding,
                             expected_grant=grant, reference_id=REF, revision=1)


def test_derive_entry_config_refuses_binding_drift_during_native_status(
        entry, connected_http, configured_enrollment):
    from claudlobby.plane.owner_access import AccessDenied
    from claudlobby.plane.owner_connector_observation import ConnectorObservation
    caller, _, _, _ = configured_enrollment
    access, binding = connected_http[1], entry[3]
    grant = access.connected().connector.status()
    selected = ConnectorObservation(grant.peer, "192.0.2.24")
    def drift():
        access.workspace().revoke(expected_binding=binding, expected_owner=binding.owner)
        return PRIVATE
    with pytest.raises(AccessDenied):
        caller.derive_config(access, SimpleNamespace(origin=drift), observed=selected, expected_binding=binding,
                             expected_grant=grant, reference_id=REF, revision=1)


def test_installed_config_recovers_interrupted_private_publication(entry, tmp_path):
    import os
    from claudlobby.commands import owner_read_entry as caller

    directory = tmp_path / "state/owner"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "workspace-read-entry.json"
    pending = directory / ".workspace-read-entry.pending"
    config = entry[1]
    pending.write_text("partial")
    pending.chmod(0o600)
    caller.persist_installed_config(tmp_path, config)
    assert caller.load_config(path) == config and not pending.exists()
    os.link(path, pending)
    caller.check_installed_config(tmp_path, config)
    assert pending.exists()  # Read-only preflight leaves recovery to approved persistence.
    caller.persist_installed_config(tmp_path, config)
    assert caller.load_config(path) == config and not pending.exists()
    other = replace(config, binding_generation=str(uuid4()))
    with pytest.raises(ValueError, match="workspace_entry_config_changed"):
        caller.persist_installed_config(tmp_path, other)
    assert caller.load_config(path) == config


def test_installed_config_preserves_fresh_owner_admission(entry, tmp_path):
    from claudlobby.commands import owner_read_entry as caller
    from claudlobby.plane.ids import ensure_host_uid
    from claudlobby.plane.owner_access import OwnerAccess
    from claudlobby.plane.owner_source import fresh_owner_setup

    root = tmp_path / "fresh"
    directory = root / "state/owner"
    directory.mkdir(mode=0o700, parents=True)
    ensure_host_uid(root / "state")
    OwnerAccess.initialize(root, before_first_fleet=True)
    fresh_owner_setup(root)

    caller.persist_installed_config(root, entry[1])
    assert caller.load_config(directory / "workspace-read-entry.json") == entry[1]
    fresh_owner_setup(root)


def test_installed_launcher_starts_the_actual_private_reader(entry, tmp_path):
    import shutil
    import subprocess
    import sys
    import sysconfig
    import tempfile
    import time
    from pathlib import Path

    from claudlobby.commands.owner_read_entry import config_document
    from claudlobby.plane.owner_connector_observation import CONNECTOR_SOCKET
    from tests.conftest import constructed_env
    from tests.test_package_resources import REPO, _run, _stable_launcher

    installation = _stable_launcher(tmp_path)
    shutil.copytree(REPO / "claudlobby", installation.source / "claudlobby", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("_artifact.json", "_resources", "__pycache__"))
    _run([sys.executable, "-m", "venv", "--without-pip", installation.environment], tmp_path)
    purelib = Path(_run([installation.environment / "bin/python", "-c",
                        "import sysconfig; print(sysconfig.get_path('purelib'))"], tmp_path).strip())
    (purelib / "test-dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n")
    config = replace(entry[1], ticket=replace(entry[1].ticket, entry_origin=PRIVATE + ":8443"),
                     connector_socket=str(CONNECTOR_SOCKET))
    config_path = installation.data_root / "state/owner/workspace-read-entry.json"
    config_path.parent.mkdir(parents=True, mode=0o700)
    config_path.write_text(json.dumps(config_document(config)))
    config_path.chmod(0o600)
    outside = installation.data_root / "outside.json"
    shutil.copy2(config_path, outside)

    with tempfile.TemporaryDirectory(prefix="cf-entry-", dir="/tmp") as private:
        socket = Path(private) / "entry.sock"
        prefix = [str(installation.cli), "host", "owner", "serve-workspace-read-entry", "--socket", str(socket)]
        kwargs = {"cwd": installation.data_root, "env": constructed_env()}
        refused = subprocess.run([*prefix, "--config", str(outside)], **kwargs, capture_output=True, timeout=15)
        assert refused.returncode != 0 and not socket.exists()
        assert b"exact owner-only configuration" in refused.stderr
        with subprocess.Popen([*prefix, "--config", str(config_path)], **kwargs,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                deadline = time.monotonic() + 10
                with httpx.Client(transport=httpx.HTTPTransport(uds=str(socket)), timeout=0.25) as client:
                    while True:
                        try:
                            response = client.options("http://localhost" + PREFIX + "challenge", headers={
                                "Host": PRIVATE.removeprefix("https://") + ":8443",
                                "Origin": PLANE,
                                "Access-Control-Request-Method": "POST",
                                "Access-Control-Request-Headers": f"content-type,x-claudlobby-owner,{AUTH}",
                            })
                            break
                        except httpx.TransportError:
                            assert child.poll() is None, child.communicate(timeout=1)
                            assert time.monotonic() < deadline, "installed reader did not answer"
                            time.sleep(0.05)
                assert response.status_code == 204
                assert response.headers["Access-Control-Allow-Origin"] == PLANE
            finally:
                child.terminate()
                child.communicate(timeout=10)
        assert not socket.exists()
