"""Attached-target admission uses signed metadata and fresh site authority."""

import base64
import json
import time
from dataclasses import asdict
from uuid import uuid4

import anyio
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from claudlobby.plane import attachment_target_read
from claudlobby.plane.attachment_target_read import AttachmentTargetRead, TargetIntrospection
from claudlobby.plane.owner_connected_http import BINDING_PRECONDITION, PREFIX
from claudlobby.plane.owner_read_entry import AttachmentEntryConfig, AttachmentReadEntry, TICKET_HEADER
from claudlobby.plane.workspace_entry_assertion import ExpectedAttachment
from claudlobby.plane.workspace_membership import Attachment

SHELL = "https://shell.example.test"
PLANE = "https://plane.example.test"
ENTRY = "https://entry.example.ts.net"
SOCKET = "/tmp/test-target.sock"


def uid():
    return str(uuid4())


@pytest.fixture
def relay(monkeypatch):
    signer = Ed25519PrivateKey.generate()
    public = base64.urlsafe_b64encode(signer.public_key().public_bytes_raw()).decode().rstrip('=')
    key = {"kty": "OKP", "crv": "Ed25519", "kid": "test-key", "x": public, "alg": "EdDSA", "use": "sig"}
    attachment = Attachment(SHELL, uid(), uid(), uid(), uid(), ENTRY)
    async def current_carrier():
        return

    gateway = AttachmentTargetRead(attachment, PLANE, SOCKET, require_current_carrier=current_carrier)
    queries = []
    targets = []
    decisions = []
    closed = []

    class Stream(httpx.AsyncByteStream):
        def __init__(self, body, idle=False):
            self.body = body
            self.idle = idle

        async def __aiter__(self):
            yield self.body
            if self.idle:
                await anyio.sleep_forever()

        async def aclose(self):
            if self.idle:
                closed.append(True)

    def transport(socket, origin):
        assert socket == SOCKET
        async def upstream(request):
            assert request.url.host == httpx.URL(origin).host
            assert request.headers["origin"] == PLANE
            assert request.headers["authorization"] == "Bearer " + "A" * 43
            assert TICKET_HEADER.decode() not in request.headers
            binding = request.headers[BINDING_PRECONDITION.decode()]
            targets.append((origin, binding))
            headers = {BINDING_PRECONDITION.decode(): binding}
            if request.url.path.endswith("/stream"):
                return httpx.Response(200, headers={**headers, "content-type": "text/event-stream"},
                                      stream=Stream(b"id: 1\ndata: {}\n\n", idle=True))
            return httpx.Response(200, headers={**headers, "content-type": "application/json"},
                                  stream=Stream(json.dumps({"session_context": {"binding_revision": 2}} if request.url.path.endswith("/status")
                                                           else {"target": request.url.host}).encode()))
        return httpx.MockTransport(upstream)

    async def introspect(request):
        assert str(request.url) == SHELL + "/api/plane/workspace-entry-ticket"
        assert request.method == "HEAD" and not request.content
        assert "cookie" not in request.headers and "origin" not in request.headers
        queries.append(request.headers["authorization"])
        return httpx.Response(decisions.pop(0) if decisions else 204, headers={"cache-control": "no-store"})

    async def keys(_):
        return json.dumps({"keys": [key]}).encode()

    def issue(private_origin="https://one.example.ts.net", **overrides):
        now = int(time.time())
        claims = {**gateway._fixed_claims, "iat": now, "nbf": now, "exp": now + 30, "jti": uid(),
                  "reference_id": uid(), "revision": 1, "context_generation": uid(), "registration_id": uid(),
                  "private_origin": private_origin, "host_uid": "host_" + "a" * 32, "binding_generation": uid(), "binding_revision": 1}
        claims.update(overrides)
        ticket = jwt.encode(claims, signer, algorithm="EdDSA", headers={"kid": key["kid"]})
        return {"origin": PLANE, TICKET_HEADER.decode(): ticket, "authorization": "Bearer " + "A" * 43}

    gateway.keys.get = keys
    gateway._introspect = TargetIntrospection(SHELL, transport=httpx.MockTransport(introspect))
    monkeypatch.setattr("claudlobby.plane.owner_entry_dial.ConnectorTransport", transport)
    monkeypatch.setattr(attachment_target_read, "_RECHECK_SECONDS", 0.01)
    return gateway, issue, queries, targets, decisions, closed


@pytest.mark.parametrize("session_claim", [{}, {"sid": "abcde123-0000-4000-8000-000000000001"}])
def test_one_attachment_reads_two_verified_targets(relay, session_claim):
    gateway, issue, queries, targets, _, _ = relay
    with TestClient(gateway, base_url=ENTRY) as client:
        for label in ("one", "two"):
            proof = issue(f"https://{label}.example.ts.net", **session_claim)
            response = client.get(PREFIX + "read/identities", headers=proof)
            assert response.status_code == 200, response.text
            assert response.json() == {"target": f"{label}.example.ts.net"}
            assert queries[-2:] == [f"Bearer {proof[TICKET_HEADER.decode()]}"] * 2
    assert [origin for origin, _ in targets] == ["https://one.example.ts.net", "https://two.example.ts.net"]


@pytest.mark.parametrize("overrides", [
    {"workspace_id": uid()}, {"generation": uid()}, {"sub": uid()},
    {"registration_id": ""}, {"binding_revision": False}, {"revision": True}, {"private_origin": "https://one.example.ts.net:444"},
    {"private_origin": "https://127.0.0.1"}, {"purpose": "legacy"}, {"unrecognized": "field"},
    {"sid": None}, {"sid": 1}, {"sid": "ABCDe123-0000-4000-8000-000000000001"},
    {"sid": "not-a-session-id"}, {"sid": "abcde123-0000-4000-8000-000000000001", "unrecognized": "field"},
])
def test_wrong_or_malformed_signed_scope_denied_before_issuer_and_dial(relay, overrides):
    gateway, issue, queries, targets, _, _ = relay
    with TestClient(gateway, base_url=ENTRY) as client:
        assert client.get(PREFIX + "read/identities", headers=issue(**overrides)).status_code == 403
    assert queries == targets == []


def test_withdrawal_refuses_before_dial_and_before_releasing_response(relay):
    gateway, issue, _, targets, decisions, _ = relay
    proof = issue()
    with TestClient(gateway, base_url=ENTRY) as client:
        decisions[:] = [403]
        assert client.get(PREFIX + "read/identities", headers=proof).status_code == 403
        assert targets == []
        decisions[:] = [204, 403]
        result = client.get(PREFIX + "read/identities", headers=proof)
        assert result.status_code == 403 and result.json() == {"state": "denied"}
        assert len(targets) == 1
        decisions[:] = [503]
        assert client.get(PREFIX + "read/identities", headers=proof).status_code == 503
        assert len(targets) == 1


def test_idle_stream_closes_when_site_withdraws(relay):
    gateway, issue, queries, _, decisions, closed = relay
    decisions[:] = [204, 204, 403]
    with TestClient(gateway, base_url=ENTRY) as client:
        result = client.get(PREFIX + "read/stream", headers=issue())
    assert result.status_code == 200 and result.content == b"id: 1\ndata: {}\n\n"
    assert len(queries) == 3 and closed == [True]


def test_unsupported_routes_and_browser_binding_fail_without_dial(relay):
    gateway, issue, queries, targets, _, _ = relay
    with TestClient(gateway, base_url=ENTRY) as client:
        proof = issue()
        assert client.get(PREFIX + "read/identities", headers={**proof,
            BINDING_PRECONDITION.decode(): "untrusted"}).status_code == 403
        assert client.post(PREFIX + "actions", headers=proof).status_code == 400
        assert client.post("/api/workspace-entry/enrollment", headers=proof).status_code == 400
    assert queries == targets == []


def test_session_context_revision_must_match_exact_target_ticket(relay):
    gateway, issue, _, _, _, _ = relay
    with TestClient(gateway, base_url=ENTRY) as client:
        assert client.get(PREFIX + "status", headers=issue()).status_code == 403
        assert client.get(PREFIX + "status", headers=issue(binding_revision=2)).status_code == 200


def test_existing_listener_requires_durable_receipt_and_exact_live_carrier(relay, tmp_path, monkeypatch):
    gateway, issue, _, targets, _, _ = relay
    claims = gateway._fixed_claims
    attached = ExpectedAttachment(SHELL, claims["sub"], claims["workspace_id"], claims["attachment_id"],
                                  claims["generation"], uid(), PLANE, ENTRY)
    from claudlobby.plane import owner_connector_observation

    monkeypatch.setattr(owner_connector_observation, "CONNECTOR_SOCKET", type(tmp_path)(SOCKET))
    observed = [("1001", "nAttached")]
    monkeypatch.setattr(owner_connector_observation, "observe_connector", lambda **_: observed[0])
    root = tmp_path.resolve()
    listener = AttachmentReadEntry(AttachmentEntryConfig(attached, SOCKET), root)
    listener._target_reads.keys = gateway.keys
    listener._target_reads._introspect = gateway._introspect

    request = PREFIX + "read/identities"
    with TestClient(listener, base_url=ENTRY) as client:
        assert client.get(request, headers=issue()).status_code == 403
        assert targets == []
        directory = root / "state/workspace-attachment"
        directory.mkdir(parents=True, mode=0o700)
        receipt = directory / "receipt.json"
        receipt.write_text(json.dumps({"binding": {"workspace": asdict(attached), "native_user_id": "1001",
                                                  "stable_node_id": "nAttached"}}))
        receipt.chmod(0o600)
        assert client.get(request, headers=issue()).status_code == 200
        observed[0] = ("1002", "nAttached")
        assert client.get(request, headers=issue()).status_code == 403
        observed[0] = ("1001", "nDifferentNode")
        assert client.get(request, headers=issue()).status_code == 403
        assert len(targets) == 1
