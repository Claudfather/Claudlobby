"""Private target approval and native-member receipt, independent of carrier state."""
import base64
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import jwt
import pytest

from claudlobby.commands import owner_target_enrollment as guide
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.plane.owner_connected_http import BINDING_PRECONDITION
from claudlobby.plane.owner_connector import WorkspaceMemberPeer
from claudlobby.plane.workspace_entry_assertion import ENROLLMENT_PATH, TARGET_ENROLLMENT_PURPOSE
from tests.test_plane_owner_connected_http import connected_http, http, post
from tests.test_plane_owner_workspace_http import OWNER
from tests.test_plane_workspace_assertion import profile

PRIVATE = "https://host.example.ts.net"
CARRIER = "https://carrier.example.ts.net:8443"
MANAGED = "https://managed.workspace.example"


@pytest.fixture
def candidate(connected_http, monkeypatch):
    app, store, _, clock, signing = connected_http
    binding = store.workspace().active_binding(OWNER)
    workspace = {name: getattr(binding, name) for name in ("issuer", "subject", "workspace_id")}
    reference = {"id": str(uuid4()), "revision": 1}
    peer = WorkspaceMemberPeer(OWNER.subject, "nSyntheticMember")
    raw = bytes(range(32))
    response = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    claim = {"iss": binding.issuer, "sub": binding.subject, "workspace_id": binding.workspace_id,
        "reference_id": reference["id"], "revision": reference["revision"], "attachment_id": str(uuid4()),
        "attachment_generation": str(uuid4()), "native_peer_sha256": guide._peer_digest(peer),
        "context_generation": str(uuid4()), "private_origin": PRIVATE, "host_uid": binding.owner.host_uid,
        "binding_generation": binding.generation, "binding_revision": binding.revision,
        "operational_origin": binding.operational_origin, "purpose": TARGET_ENROLLMENT_PURPOSE,
        "aud": CARRIER + ENROLLMENT_PATH, "response_sha256": hashlib.sha256(raw).hexdigest(),
        "iat": int(clock[0]), "nbf": int(clock[0]), "exp": int(clock[0]) + 120, "jti": str(uuid4())}

    def signed(**changes):
        return {"ticket": jwt.encode({**claim, **changes}, signing[0], algorithm="EdDSA",
                                    headers={"kid": signing[1]["kid"]}), "response": response}

    async def keys(keyset, _):
        assert keyset.url == binding.issuer + "/api/auth/jwks"
        return json.dumps({"keys": [signing[1]]}).encode()

    calls = []
    found = [peer]

    async def observe(digest):
        assert digest == guide._peer_digest(peer)
        calls.append(digest)
        return found[0]

    monkeypatch.setattr(guide.WorkspaceKeyset, "get", keys)
    monkeypatch.setattr(guide, "_observe_member", observe)
    profile = SimpleNamespace(origin=lambda: PRIVATE)
    return SimpleNamespace(app=app, store=store, binding=binding, workspace=workspace, reference=reference,
                           peer=peer, signed=signed, body=claim, found=found, calls=calls, profile=profile)

@pytest.mark.parametrize("entry", [CARRIER, MANAGED])
def test_normal_target_guide_stages_receipt_for_only_the_exact_member(candidate, entry):
    item = candidate
    c = item.store.connected().connector
    got = []
    channel = SimpleNamespace(approve=lambda action, scope, **_: got.append((action, scope)), check_cancel=lambda: None)
    request = item.signed(aud=entry + ENROLLMENT_PATH)
    assert guide.inspect_target(item.store, item.workspace, item.profile) == {
        "state": "workspace_target_candidate", "host_uid": item.body["host_uid"],
        "binding_generation": item.body["binding_generation"], "binding_revision": item.body["binding_revision"]}
    assert guide.enroll_target(item.store, channel, item.workspace, item.reference, request, item.profile) == {
        "state": "workspace_target_enrollment_staged"}
    assert len(item.calls) == 2 and got[0][0] == "enable_workspace_target_enrollment"
    assert c.status().peer == item.peer
    assert not (item.store.root / "state/owner/workspace-read-entry.json").exists()
    assert not (item.store.root / "state/workspace-attachment").exists()

    digest = hashlib.sha256(request["ticket"].encode("ascii")).hexdigest()
    headers = {BINDING_PRECONDITION.decode(): ":".join(item.body[key] for key in
        ("host_uid", "binding_generation", "sub", "workspace_id"))}
    item.app.connected_reads.authority = "host.example.ts.net"

    async def ingress(_):
        return item.found[0]

    item.app.connected_reads.verify_connected_peer = ingress
    with TestClient(item.app, base_url=PRIVATE) as client:
        result = post(client, "enrollment", {"ticket_sha256": digest}, extra=headers)
        assert result.status_code == 200, result.text
        assert result.json() == {"response": request["response"], **{k: item.body[k] for k in
            ("host_uid", "binding_generation", "binding_revision")}}
        assert post(client, "enrollment", {"ticket_sha256": "0" * 64}, extra=headers).status_code == 403
        item.found[0] = WorkspaceMemberPeer(OWNER.subject, "nSyntheticOther")
        assert post(client, "enrollment", {"ticket_sha256": digest}, extra=headers).status_code == 403
        item.found[0] = item.peer
        c.replace(c.status(), expected_binding=item.binding)
        assert post(client, "enrollment", {"ticket_sha256": digest}, extra=headers).status_code == 403


@pytest.mark.parametrize("entry", [CARRIER, MANAGED])
@pytest.mark.parametrize("field", ["iss", "sub", "private_origin", "workspace_id", "reference_id", "host_uid", "binding_generation"])
def test_target_enrollment_refuses_wrong_signed_selection(candidate, field, entry):
    item = candidate
    channel = SimpleNamespace(approve=lambda *_args, **_kwargs: pytest.fail("unexpected approval"))
    request = item.signed(aud=entry + ENROLLMENT_PATH, **{field: str(uuid4())})
    with pytest.raises(StdioRefused):
        guide.enroll_target(item.store, channel, item.workspace, item.reference, request, item.profile)
    assert not item.calls and item.store.connected().connector.status() is None


@pytest.mark.parametrize("entry", [
    "http://managed.workspace.example", MANAGED + ":443", MANAGED + ":8443", MANAGED + ".",
    "https://Managed.workspace.example", "https://127.0.0.1", "https://[::1]", "https://localhost",
    "https://holder.home.arpa", "https://holder.internal", "https://carrier.example.ts.net",
    PRIVATE, "https://bad-.workspace.example", "https://workspace.12abc",
])
def test_target_enrollment_refuses_noncanonical_managed_audiences(candidate, entry):
    item = candidate
    channel = SimpleNamespace(approve=lambda *_args, **_kwargs: pytest.fail("unexpected approval"))
    with pytest.raises(StdioRefused):
        guide.enroll_target(item.store, channel, item.workspace, item.reference,
                            item.signed(aud=entry + ENROLLMENT_PATH), item.profile)
    assert not item.calls and item.store.connected().connector.status() is None


@pytest.mark.parametrize("origin_key", ["issuer", "operational_origin"])
def test_managed_audience_cannot_reuse_a_reserved_hostname(candidate, origin_key):
    item = candidate
    origin = getattr(item.binding, origin_key)
    channel = SimpleNamespace(approve=lambda *_args, **_kwargs: pytest.fail("unexpected approval"))
    with pytest.raises(StdioRefused):
        guide.enroll_target(item.store, channel, item.workspace, item.reference,
                            item.signed(aud=origin + ENROLLMENT_PATH), item.profile)
    assert not item.calls and item.store.connected().connector.status() is None


def test_target_enrollment_refuses_unsigned_audience_substitution(candidate):
    item = candidate
    request = item.signed(aud=MANAGED + ENROLLMENT_PATH)
    header, _, signature = request["ticket"].split(".")
    claims = {**item.body, "aud": "https://other.workspace.example" + ENROLLMENT_PATH}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    request["ticket"] = ".".join((header, payload, signature))
    channel = SimpleNamespace(approve=lambda *_args, **_kwargs: pytest.fail("unexpected approval"))
    with pytest.raises(StdioRefused):
        guide.enroll_target(item.store, channel, item.workspace, item.reference, request, item.profile)
    assert not item.calls and item.store.connected().connector.status() is None


def test_target_enrollment_rechecks_member_after_approval(candidate):
    item = candidate

    def approve(*_args, **_kwargs):
        item.found[0] = WorkspaceMemberPeer(OWNER.subject, "nSyntheticChanged")

    channel = SimpleNamespace(approve=approve, check_cancel=lambda: None)
    with pytest.raises(StdioRefused):
        guide.enroll_target(item.store, channel, item.workspace, item.reference, item.signed(), item.profile)
    assert len(item.calls) == 2 and item.store.connected().connector.status() is None


def test_target_inspection_refuses_an_unconfigured_private_origin(candidate):
    with pytest.raises(StdioRefused, match="workspace_target_enrollment_unavailable"):
        guide.inspect_target(candidate.store, candidate.workspace, SimpleNamespace(origin=lambda: ""))
