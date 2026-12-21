"""Real site signature and private state, with bounded native provider fixtures."""
from dataclasses import asdict
import base64
import hashlib
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest

from claudlobby.commands import owner_workspace_attachment as guide
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.plane.workspace_entry_assertion import ATTACHMENT_PURPOSE, ENROLLMENT_PATH, ExpectedAttachment
from tests.test_owner_stdio import pipes, start, wire
from tests.test_plane_workspace_assertion import profile


@pytest.fixture
def carrier(tmp_path, profile, monkeypatch):
    root = tmp_path.resolve()
    directory = root / "state/workspace-attachment"
    (root / "state/owner").mkdir(mode=0o700, parents=True)
    issuer = "https://website.example.test"
    operational = "https://plane.example.test"
    origin = "https://carrier.example.ts.net"
    policy = ExpectedAttachment(issuer, str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4()), operational, origin + ":8443")
    from claudlobby import config
    jobs = {"plane-owner": {"enroll": True, "unit": "service", "script": "$CLAUDLOBBY_CLI",
                            "origin": origin, "workspace_issuer": issuer, "workspace_origin": operational}}
    monkeypatch.setattr(config, "load_host_jobs", lambda: jobs)

    current = [profile[3]["iat"]]
    monkeypatch.setattr(guide, "time", SimpleNamespace(time=lambda: current[0]))
    from claudlobby.plane import owner_read_entry
    monkeypatch.setattr(owner_read_entry, "time", SimpleNamespace(time=lambda: current[0]))
    def keys(supplied, _):
        assert supplied == issuer
        return json.dumps({"keys": [profile[1]]}).encode()

    monkeypatch.setattr(guide, "_keys", keys)
    response = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")

    def proof(**changes):
        claims = {"iss": issuer, "sub": policy.subject, "workspace_id": policy.workspace_id,
            "attachment_id": policy.attachment_id, "attachment_generation": policy.attachment_generation,
            "previous_attachment_generation": policy.previous_attachment_generation,
            "operational_origin": operational, "purpose": ATTACHMENT_PURPOSE, "aud": policy.entry_origin + ENROLLMENT_PATH,
            "iat": current[0], "nbf": current[0], "exp": current[0] + 120, "jti": str(uuid4()),
            "response_sha256": hashlib.sha256(bytes(range(32))).hexdigest(), **changes}
        signed = jwt.encode(claims, profile[0], algorithm="EdDSA", headers={"kid": profile[1]["kid"]})
        return {"ticket": signed, "response": response}

    workspace = {name: getattr(policy, name) for name in ("issuer", "subject", "workspace_id")}
    scope = SimpleNamespace(runtime=None, origin=lambda: origin)
    return root, directory, workspace, scope, proof, jobs, policy


def test_stages_exact_attachment_before_any_target_or_owner_grant(carrier, monkeypatch):
    root, directory, workspace, profile, proof, _, policy = carrier
    approvals = []
    calls = []
    phase = ["new"]

    def login(*, start=False, carrier):
        assert carrier
        calls.append(start)
        if start:
            phase[0] = "approval"
        return phase[0], "https://login.tailscale.com/a/fixture" if phase[0] == "approval" else None

    monkeypatch.setattr(guide, "connector_login_offer", login)
    monkeypatch.setattr(guide, "observe_connector", lambda *, carrier: ("1001", "nSyntheticCarrier"))
    channel = SimpleNamespace(approve=lambda action, scope, **_: approvals.append((action, scope)), check_cancel=lambda: None)
    request = proof()
    assert guide.prepare_attachment(root, channel, workspace, request, profile)["state"] == "workspace_attachment_login_required"
    assert (directory / "claim.json").is_file()
    assert not (directory / "receipt.json").exists()
    phase[0] = "ready"
    assert guide.prepare_attachment(root, channel, workspace, request, profile)["state"] == "workspace_attachment_staged"
    assert calls == [False, True, False]
    assert [action for action, _ in approvals] == ["start_workspace_attachment_login", "seal_workspace_attachment"]
    receipt = directory / "receipt.json"
    record = json.loads(receipt.read_text())
    assert record["binding"] == {"workspace": asdict(policy), "native_user_id": "1001", "stable_node_id": "nSyntheticCarrier"}
    assert record["ticket_sha256"] == hashlib.sha256(request["ticket"].encode()).hexdigest()
    assert record["response"] == request["response"] and request["ticket"] not in receipt.read_text()
    assert receipt.stat().st_mode & 0o777 == 0o600
    assert not (root / "state/plane").exists()


@pytest.mark.parametrize("reason", ["unconfigured", "wrong_workspace", "stale_generation", "wrong_origin", "node_changed"])
def test_refuses_unadmitted_or_changed_attachment(carrier, monkeypatch, reason):
    root, directory, workspace, profile, proof, jobs, policy = carrier
    calls = []
    monkeypatch.setattr(guide, "connector_login_offer", lambda **_: calls.append(True) or ("ready", None))
    peers = iter([("1001", "nSyntheticCarrier"), ("1001", "nReplacement")])
    monkeypatch.setattr(guide, "observe_connector", lambda **_: next(peers))
    channel = SimpleNamespace(approve=lambda *_args, **_kwargs: None, check_cancel=lambda: None)
    request = proof()
    if reason == "unconfigured":
        jobs.clear()
    if reason == "wrong_workspace":
        workspace = {**workspace, "workspace_id": str(uuid4())}
    if reason == "stale_generation":
        directory.mkdir(mode=0o700)
        claim = directory / "claim.json"
        claim.write_text(json.dumps(asdict(policy)))
        claim.chmod(0o600)
        request = proof(attachment_generation=str(uuid4()))
    if reason == "wrong_origin":
        profile.origin = lambda: "https://unrelated.example.ts.net"
    with pytest.raises(StdioRefused, match="workspace_attachment_unavailable"):
        guide.prepare_attachment(root, channel, workspace, request, profile)
    assert not (directory / "receipt.json").exists()
    assert bool(calls) == (reason == "node_changed")


def test_attachment_envelope_is_only_accepted_on_existing_login_guide(carrier, pipes):
    from claudlobby.commands.owner_stdio import OwnerStdio

    _, _, workspace, _, proof, _, _ = carrier
    incoming, outgoing, client, _ = pipes
    for operation in ("login", "status"):
        channel = OwnerStdio(incoming, outgoing)
        packet = start(channel.session_id, workspace=workspace, attachment=proof())
        os.write(client, wire(packet))
        if operation == "login":
            assert channel.start(connector=operation) == packet
        else:
            with pytest.raises(StdioRefused):
                channel.start(connector=operation)


def test_native_carrier_requires_matching_official_user_and_stable_node():
    import asyncio

    from claudlobby.plane.owner_access import AccessDenied
    from claudlobby.plane.owner_connector import ConnectorPeer
    from claudlobby.plane.owner_connector_observation import _observe
    from tests.test_plane_owner_connector_first_grant import SOURCE

    node = {"ID": "nWorkspaceCarrier", "UserID": 1001, "TailscaleIPs": [SOURCE], "Tags": []}

    async def dedicated_status():
        return {"BackendState": "Running", "Self": node}

    async def native_status():
        return {"BackendState": "Running", "Self": {"ID": "nNativeCarrierHost"}}

    async def user_node(source):
        assert str(source) == SOURCE
        return "1001", ConnectorPeer("nWorkspaceCarrier")

    native = SimpleNamespace(server_status=native_status, user_node=user_node)
    dedicated = SimpleNamespace(server_status=dedicated_status)
    assert asyncio.run(_observe(dedicated, native, carrier=True)) == ("1001", "nWorkspaceCarrier")
    node["UserID"] = 1002
    with pytest.raises(AccessDenied):
        asyncio.run(_observe(dedicated, native, carrier=True))


def test_existing_entry_redeems_only_the_staged_attachment_without_any_target(carrier, monkeypatch):
    from fastapi.testclient import TestClient

    from claudlobby.commands.owner_read_entry import load_config
    from claudlobby.plane import owner_connector_observation
    from claudlobby.plane.owner_read_entry import AttachmentReadEntry

    root, _, workspace, profile, proof, _, policy = carrier
    monkeypatch.setattr(guide, "connector_login_offer", lambda **_: ("ready", None))
    peer = [("1001", "nWorkspaceCarrier")]
    monkeypatch.setattr(guide, "observe_connector", lambda **_: peer[0])
    monkeypatch.setattr(owner_connector_observation, "observe_connector", lambda **_: peer[0])
    channel = SimpleNamespace(approve=lambda *_args, **_kwargs: None, check_cancel=lambda: None)
    prepared = proof()
    guide.prepare_attachment(root, channel, workspace, prepared, profile)
    config = load_config(root / "state/owner/workspace-read-entry.json")
    app = AttachmentReadEntry(config, root)

    async def keys(ticket):
        return guide._keys(policy.issuer, ticket)

    app.keys.get = keys
    client = TestClient(app, base_url=policy.entry_origin)
    headers = {"Origin": policy.issuer, "X-Claudlobby-Workspace-Access": prepared["ticket"]}
    digest = hashlib.sha256(b'["tailscale:controlplane.tailscale.com","1001","nWorkspaceCarrier"]').hexdigest()
    assert client.post(ENROLLMENT_PATH, headers=headers).json() == {
        "response": prepared["response"], "native_peer_sha256": digest}
    assert client.post(ENROLLMENT_PATH, headers={**headers, "Origin": policy.operational_origin}).status_code == 403
    assert client.post(ENROLLMENT_PATH, headers={**headers, "X-Claudlobby-Workspace-Access": proof()["ticket"]}).status_code == 403
    assert client.get("/api/owner/connected/read/tasks", headers=headers).status_code == 403
    assert client.post("/api/owner/connected/actions/message", headers=headers).status_code == 403
    peer[0] = ("1001", "nWrongCarrier")
    assert client.post(ENROLLMENT_PATH, headers=headers).status_code == 403


def test_inspection_returns_only_native_candidate_and_starts_nothing(carrier, monkeypatch):
    root, _, workspace, profile, _, _, policy = carrier
    monkeypatch.setattr(guide, "connector_login_offer", lambda **_: pytest.fail("inspection has no effects"))
    assert guide.inspect_attachment(workspace, profile) == {
        "state": "workspace_attachment_candidate", "origin": policy.entry_origin}
    assert not (root / "state/workspace-attachment").exists()


def test_attachment_inspection_refuses_a_different_issuer(carrier):
    _, _, workspace, profile, _, _, _ = carrier
    with pytest.raises(StdioRefused, match="workspace_attachment_unavailable"):
        guide.inspect_attachment({**workspace, "issuer": "https://other.example.test"}, profile)


def test_withdraw_only_the_retained_native_member(carrier, monkeypatch):
    from claudlobby.plane import owner_connector_observation as provider
    from claudlobby.plane import workspace_entry_preflight

    root, directory, workspace, profile, proof, _, policy = carrier
    approvals, effects = [], []
    member = ("1001", "nWorkspaceCarrier")
    monkeypatch.setattr(guide, "connector_login_offer", lambda **_: ("ready", None))
    monkeypatch.setattr(guide, "observe_connector", lambda **_: member)
    channel = SimpleNamespace(approve=lambda action, scope, **_: approvals.append((action, scope)), check_cancel=lambda: None)
    guide.prepare_attachment(root, channel, workspace, proof(), profile)
    store = SimpleNamespace(root=root, path=root / "absent-owner-database")
    selector = {"attachment_id": policy.attachment_id, "attachment_generation": policy.attachment_generation}
    observed = [provider.CarrierStatus((1, 2, 3), "Stopped", *member, False, False, None, "claudlobby-workspace-connector")]
    monkeypatch.setattr(provider, "carrier_status", lambda: observed[0])
    monkeypatch.setattr(workspace_entry_preflight, "inspect_workspace_entry", lambda *_, **__: "same")
    def change(expected, *, operation, before_dispatch):
        assert expected == observed[0]
        before_dispatch()
        effects.append(operation)
        observed[0] = provider.CarrierStatus((1, 2, 3), "NeedsLogin", None, None, False, False, None, expected.hostname)
        return observed[0]
    monkeypatch.setattr(provider, "change_carrier", change)
    from dataclasses import replace
    healthy = observed[0]
    for unrelated in (replace(healthy, tagged=True), replace(healthy, node="nUnrelated")):
        observed[0] = unrelated
        with pytest.raises(StdioRefused, match="workspace_attachment_unavailable"):
            guide.carrier_lifecycle(store, channel, workspace, {**selector, "operation": "withdraw"}, profile)
    observed[0] = healthy
    with pytest.raises(StdioRefused, match="workspace_attachment_unavailable"):
        guide.carrier_lifecycle(store, channel, workspace, {**selector, "attachment_generation": str(uuid4()),
                                "operation": "withdraw"}, profile)
    assert guide.carrier_lifecycle(store, channel, workspace, {**selector, "operation": "withdraw"}, profile) == {
        "state": "workspace_attachment_withdrawn"}
    assert effects == ["withdraw"]
    assert [action for action, _ in approvals] == ["seal_workspace_attachment", "withdraw_workspace_attachment"]
    assert not (directory / "receipt.json").exists()
    assert not (root / "state/owner/workspace-read-entry.json").exists()


def test_pending_tag_only_clears_with_exact_consent_and_keeps_unknown_receipt(carrier, monkeypatch):
    from claudlobby.plane import owner_connector_observation as provider
    from claudlobby.plane import workspace_entry_preflight
    from claudlobby.plane.owner_access import AccessDenied

    root, directory, workspace, profile, _, _, _ = carrier
    owner_database = root / "fixture-owner"
    owner_database.touch()
    binding = SimpleNamespace(generation=str(uuid4()))
    connector = SimpleNamespace(status=lambda: None, current=lambda *_, **__: (binding, None))
    store = SimpleNamespace(root=root, path=owner_database, connected=lambda: SimpleNamespace(connector=connector))
    pending = provider.CarrierStatus((1, 2, 3), "NeedsMachineAuth", None, None, False, True, "a" * 64,
                                     "claudlobby-workspace-connector")
    monkeypatch.setattr(provider, "carrier_status", lambda: pending)
    monkeypatch.setattr(workspace_entry_preflight, "inspect_workspace_entry", lambda *_, **__: "same")
    dispatches = []
    def uncertain(expected, *, operation, before_dispatch):
        assert expected == pending
        before_dispatch()
        dispatches.append(operation)
        raise AccessDenied("workspace_connector_effect_unknown")
    monkeypatch.setattr(provider, "change_carrier", uncertain)
    channel = SimpleNamespace(approve=lambda *_a, **_k: None, check_cancel=lambda: None)
    connector.status = lambda: object()
    with pytest.raises(StdioRefused, match="workspace_attachment_unavailable"):
        guide.carrier_lifecycle(store, channel, workspace, {"operation": "clear-trial"}, profile)
    assert dispatches == []
    connector.status = lambda: None
    for _ in range(2):
        with pytest.raises(StdioRefused, match="workspace_attachment_withdrawal_unknown"):
            guide.carrier_lifecycle(store, channel, workspace, {"operation": "clear-trial"}, profile)
    assert dispatches == ["clear-trial"]
    assert (directory / "withdrawal.json").exists()


def test_local_lifecycle_uses_supported_socket_operations_and_checks_before_dispatch(monkeypatch):
    from claudlobby.plane import owner_connector_observation as provider
    from claudlobby.plane.owner_access import AccessDenied

    current = provider.CarrierStatus((1, 2, 3), "NeedsLogin", None, None, False, True, "a" * 64,
                                     "claudlobby-workspace-connector")
    def observe():
        return current
    monkeypatch.setattr(provider, "carrier_status", observe)
    calls = []
    persisted = [b'{"ID":"retained"}']
    def request(expected, method, endpoint, status, body=None, *, before_dispatch=None):
        assert expected == current
        if before_dispatch:
            before_dispatch()
        calls.append((method, endpoint, status, body))
        return persisted[0]
    monkeypatch.setattr(provider, "_carrier_request", request)
    mark = lambda: calls.append("dispatch")
    with pytest.raises(AccessDenied):
        provider.change_carrier(current, operation="clear-trial", before_dispatch=mark)
    assert calls == [("GET", "profiles/current", 200, None)]
    calls.clear()
    persisted[0] = b'{"ID":""}'
    provider.change_carrier(current, operation="clear-trial", before_dispatch=mark)
    assert calls == [("GET", "profiles/current", 200, None), "dispatch", ("PUT", "profiles/", 201, None)]
    calls.clear()
    provider.change_carrier(current, operation="withdraw", before_dispatch=mark)
    assert calls == ["dispatch", ("POST", "logout", 204, None)]


@pytest.mark.parametrize(("operation", "selection", "accepted"), [
    ("login", {"attachment_lifecycle": {"operation": "clear-trial"}}, True),
    ("status", {"attachment_lifecycle": {"operation": "clear-trial"}}, False),
    ("status", {"attachment_inspect": True}, False),
    ("status", {"target_inspect": True}, True),
    ("login", {"target_inspect": True}, False),
    ("login", {"attachment_inspect": True, "attachment_lifecycle": {"operation": "clear-trial"}}, False),
])
def test_combined_guide_keeps_inspection_and_withdrawal_in_their_own_operation(
    carrier, pipes, operation, selection, accepted,
):
    from claudlobby.commands.owner_stdio import OwnerStdio

    _, _, workspace, _, _, _, _ = carrier
    incoming, outgoing, client, _ = pipes
    channel = OwnerStdio(incoming, outgoing)
    packet = start(channel.session_id, workspace=workspace, **selection)
    os.write(client, wire(packet))
    if accepted:
        assert channel.start(connector=operation) == packet
    else:
        with pytest.raises(StdioRefused):
            channel.start(connector=operation)


def test_clear_trial_refuses_a_replaced_pending_provider_approval(carrier, monkeypatch):
    import asyncio
    from claudlobby.plane import owner_connector_observation as provider, workspace_entry_preflight
    from claudlobby.plane.owner_ingress import _CONTROL_URL

    root, directory, workspace, profile, _, _, _ = carrier
    owner_database = root / "fixture-owner"
    owner_database.touch()
    binding = SimpleNamespace(generation=str(uuid4()))
    connector = SimpleNamespace(status=lambda: None, current=lambda *_, **__: (binding, None))
    store = SimpleNamespace(root=root, path=owner_database, connected=lambda: SimpleNamespace(connector=connector))
    approval = ["https://login.tailscale.com/a/first"]

    async def command(verb, *_):
        if verb == "debug":
            return {"ControlURL": _CONTROL_URL, "AdvertiseTags": [provider.CONNECTOR_TAG],
                    "Hostname": "claudlobby-workspace-connector"}
        return {"BackendState": "NeedsLogin", "AuthURL": approval[0]}

    monkeypatch.setattr(provider, "carrier_status", lambda: asyncio.run(
        provider._carrier_status(SimpleNamespace(_command=command), (1, 2, 3))))
    monkeypatch.setattr(workspace_entry_preflight, "inspect_workspace_entry", lambda *_, **__: "same")

    def approve(action, scope):
        assert action == "clear_ungranted_workspace_connector"
        assert set(scope) == {*workspace, "entry_origin", "binding_generation"}
        approval[0] = "https://login.tailscale.com/a/replacement"

    monkeypatch.setattr(provider, "change_carrier", lambda *_, **__: pytest.fail("replacement must not be cleared"))
    channel = SimpleNamespace(approve=approve, check_cancel=lambda: None)
    with pytest.raises(StdioRefused, match="workspace_attachment_unavailable"):
        guide.carrier_lifecycle(store, channel, workspace, {"operation": "clear-trial"}, profile)
    assert not (directory / "withdrawal.json").exists()
