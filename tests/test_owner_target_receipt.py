"""The existing carrier receipt route dials one exact private target only."""
import base64
import hashlib
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import jwt
import pytest

from claudlobby.commands import owner_workspace_attachment as guide
from claudlobby.commands.owner_read_entry import load_config
from claudlobby.plane import owner_connector_observation, owner_target_receipt as relay
from claudlobby.plane.owner_read_entry import AttachmentReadEntry
from claudlobby.plane.workspace_entry_assertion import ENROLLMENT_PATH
from tests.test_owner_workspace_attachment import carrier
from tests.test_plane_workspace_assertion import profile

PRIVATE = "https://host.example.ts.net"
USER = "1001"
NODE = "nWorkspaceCarrier"


@pytest.fixture
def ready_carrier(carrier, monkeypatch, profile):
    root, _, workspace, runtime, attach, _, policy = carrier
    monkeypatch.setattr(guide, "connector_login_offer", lambda **_: ("ready", None))
    monkeypatch.setattr(guide, "observe_connector", lambda **_: (USER, NODE))
    monkeypatch.setattr(owner_connector_observation, "observe_connector", lambda **_: (USER, NODE))
    channel = SimpleNamespace(approve=lambda *_args, **_kwargs: None, check_cancel=lambda: None)
    guide.prepare_attachment(root, channel, workspace, attach(), runtime)
    config = load_config(root / "state/owner/workspace-read-entry.json")
    app = AttachmentReadEntry(config, root)

    async def keys(ticket):
        return guide._keys(policy.issuer, ticket)

    app.keys.get = keys
    now = profile[3]["iat"]
    raw = bytes(range(32))
    response = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    claim = {"iss": policy.issuer, "sub": policy.subject, "workspace_id": policy.workspace_id,
        "attachment_id": policy.attachment_id, "attachment_generation": policy.attachment_generation,
        "native_peer_sha256": hashlib.sha256(b'["tailscale:controlplane.tailscale.com","1001","nWorkspaceCarrier"]').hexdigest(),
        "reference_id": str(uuid4()), "revision": 1, "context_generation": str(uuid4()),
        "private_origin": PRIVATE, "host_uid": "host_" + "a" * 32, "binding_generation": str(uuid4()),
        "binding_revision": 1, "operational_origin": policy.operational_origin, "purpose": relay.PURPOSE,
        "aud": policy.entry_origin + ENROLLMENT_PATH, "iat": now, "nbf": now, "exp": now + 120, "jti": str(uuid4()),
        "response_sha256": hashlib.sha256(raw).hexdigest()}

    def signed(**changes):
        return jwt.encode({**claim, **changes}, profile[0], algorithm="EdDSA", headers={"kid": profile[1]["kid"]})

    body = {"response": response, **{key: claim[key] for key in ("host_uid", "binding_generation", "binding_revision")}}
    return config, app, claim, signed, body


def test_redeem_target_uses_only_signed_origin_and_checks_exact_private_receipt(ready_carrier, monkeypatch):
    import json

    config, app, claim, signed, body = ready_carrier
    received = []
    binding = ":".join(claim[k] for k in ("host_uid", "binding_generation", "sub", "workspace_id"))
    ticket = signed()

    async def upstream(request):
        received.append(request)
        assert str(request.url) == PRIVATE + "/api/owner/connected/enrollment"
        assert request.headers["x-claudlobby-workspace-binding"] == binding
        assert request.headers["origin"] == claim["operational_origin"]
        assert json.loads(request.content) == {"ticket_sha256": hashlib.sha256(ticket.encode()).hexdigest()}
        return httpx.Response(200, headers={"Content-Type": "application/json", "X-Claudlobby-Workspace-Binding": binding},
                              stream=httpx.ByteStream(json.dumps(body).encode()))

    def transport(socket, origin):
        assert socket == config.connector_socket and origin == PRIVATE
        return httpx.MockTransport(upstream)

    monkeypatch.setattr(relay, "ConnectorTransport", transport)
    client = TestClient(app, base_url=config.ticket.entry_origin)
    headers = {"Origin": config.ticket.issuer, "X-Claudlobby-Workspace-Access": ticket}
    assert client.post(ENROLLMENT_PATH, headers=headers).json() == body
    for patch in ({"attachment_generation": str(uuid4())}, {"native_peer_sha256": "0" * 64},
                  {"private_origin": "https://host.example.ts.net:8443"}):
        refused = {**headers, "X-Claudlobby-Workspace-Access": signed(**patch)}
        assert client.post(ENROLLMENT_PATH, headers=refused).status_code == 403
    assert len(received) == 1
    body["binding_revision"] += 1
    assert client.post(ENROLLMENT_PATH, headers=headers).status_code == 403
    assert client.post("/api/owner/connected/actions/message", headers=headers).status_code == 403
