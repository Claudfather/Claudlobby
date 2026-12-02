"""Workspace member read authority through native WhoIs-shaped fixtures, real signing and SQLite."""
from pathlib import Path

from fastapi.testclient import TestClient

from claudlobby.plane.owner_ingress import ServePrincipalVerifier
from tests.test_plane_owner_connected_http import (
    PREFIX, assertion, connected_http, headers, post,
)
from tests.test_plane_owner_connector_first_grant import SOURCE
from tests.test_plane_owner_workspace_http import HOST, OWNER, PLANE, http
from tests.test_plane_workspace_assertion import profile

MEMBER = 1002
NODE = "nWorkspaceMember"


def ingress(fixture):
    app = fixture[0]
    whois = {
        "Node": {"StableID": NODE, "User": MEMBER, "Addresses": [SOURCE + "/32"]},
        "UserProfile": {"ID": MEMBER},
    }
    verifier = ServePrincipalVerifier(tailscale_binary=Path("/usr/bin/true"))

    async def command(*args):
        if args == ("debug", "prefs"):
            return {"ControlURL": "https://controlplane.tailscale.com"}
        assert args == ("whois", "--json", "--proto=tcp", SOURCE)
        return whois

    verifier._command = command
    app.connected_reads.verify_principal = verifier
    app.connected_reads.verify_connected_peer = verifier.connected_peer

    async def unix_proxy(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": None, "headers": [*scope["headers"], (b"x-forwarded-for", SOURCE.encode())]}
        await app(scope, receive, send)

    return unix_proxy, whois


def test_same_user_workspace_node_issues_only_read_scoped_credential(connected_http):
    import pytest

    from claudlobby.plane.owner_access import AccessDenied
    from claudlobby.plane.owner_connected_http import BINDING_PRECONDITION
    from claudlobby.plane.owner_connector import WorkspaceMemberPeer
    from claudlobby.plane.session_assertion import MEMBER_READ_PURPOSE

    app, access, *_ = connected_http
    proxy, whois = ingress(connected_http)
    app.connected_actions.verify_principal = app.connected_reads.verify_principal
    whois["Node"]["User"] = whois["UserProfile"]["ID"] = int(OWNER.subject)
    binding = access.workspace().active_binding(OWNER)
    peer = WorkspaceMemberPeer(OWNER.subject, NODE)
    connector = access.connected().connector
    explicit = {BINDING_PRECONDITION.decode():
                f"{binding.owner.host_uid}:{binding.generation}:{binding.subject}:{binding.workspace_id}"}

    def issue(client, *, extra=None, purpose=None):
        challenge = post(client, "challenge", extra=extra)
        assert challenge.status_code == 202, challenge.text
        c = challenge.json()
        claims = {"purpose": purpose} if purpose else {}
        return post(client, "issue", {"nonce": c["nonce"], "assertion": assertion(connected_http, c, **claims)},
                    extra=extra)

    with TestClient(proxy, base_url=HOST) as client:
        assert post(client, "challenge", extra=explicit).status_code == 403
        connector.replace(None, peer=peer, expected_binding=binding)
        assert issue(client, extra=explicit).status_code == 403
        assert issue(client, purpose=MEMBER_READ_PURPOSE).status_code == 403
        denied = post(client, "challenge", extra=explicit)
        assert denied.status_code == 202
        c = denied.json()
        wrong = {"nonce": c["nonce"], "assertion": assertion(connected_http, c,
            purpose=MEMBER_READ_PURPOSE, workspace_id="00000000-0000-4000-8000-000000000001")}
        assert post(client, "issue", wrong, extra=explicit).status_code == 403
        issued = issue(client, extra=explicit, purpose=MEMBER_READ_PURPOSE)
        assert issued.status_code == 200, issued.text
        assert issued.json()["session_mode"] == "website-read-only"
        token = issued.json()["token"]
        for path, seeded in (("read/channel?fleet=data", "msg_" + "b" * 32),
                             ("read/tasks?fleet=data", "wi_" + "b" * 32)):
            res = client.get(PREFIX + path, headers={**headers(token), **explicit})
            assert res.status_code == 200 and seeded in res.text

        for extra in (None, explicit):
            assert post(client, "actions/context", token=token, extra=extra).status_code == 403
            assert post(client, "renew", token=token, extra=extra).status_code == 403
        with pytest.raises(AccessDenied):
            access.connected().authorize(token, OWNER, host_uid=binding.owner.host_uid, operational_origin=PLANE)
        with pytest.raises(AccessDenied):
            access.connected().authorize_action("message", token, peer, host_uid=binding.owner.host_uid,
                                                fleet_uid="irrelevant", operational_origin=PLANE)
        whois["Node"]["StableID"] = "nAnotherOwnedDevice"
        assert client.get(PREFIX + "read/tasks?fleet=data", headers={**headers(token), **explicit}).status_code == 403
        assert post(client, "challenge", extra=explicit).status_code == 403
        ordinary = issue(client)
        assert ordinary.status_code == 200 and "session_mode" not in ordinary.json()
        whois["Node"]["StableID"] = NODE
        connector.replace(connector.status(), expected_binding=binding)
        assert post(client, "challenge", extra=explicit).status_code == 403
        assert client.get(PREFIX + "read/tasks?fleet=data", headers={**headers(token), **explicit}).status_code == 403


def test_connector_cli_observes_member_again_after_confirmation(connected_http, monkeypatch):
    from ipaddress import ip_address

    from claudlobby.commands import host_owner
    from claudlobby.plane import owner_connector_observation
    from claudlobby.plane.owner_connector import WorkspaceMemberPeer
    from tests.test_host_owner import call, terminal

    _, access, *_ = connected_http
    for name in host_owner._GENERATED:
        monkeypatch.delenv(name, raising=False)
    connector = access.connected().connector
    peer = WorkspaceMemberPeer(str(MEMBER), NODE)
    other = WorkspaceMemberPeer(str(MEMBER), "nOtherWorkspaceMember")
    observations = iter([peer, peer, other, peer, peer])

    def observe(address):
        assert address == ip_address(SOURCE)
        return next(observations)

    monkeypatch.setattr(owner_connector_observation, "observe_workspace_member", observe)
    command = ("allow-workspace-connector", "--peer-address", SOURCE)
    terminal(monkeypatch, iter(["DECLINE\n"]))
    assert call(access, *command) != 0
    assert connector.status() is None
    terminal(monkeypatch, iter(["ALLOW-WORKSPACE-CONNECTOR\n"]))
    assert call(access, *command) != 0
    assert connector.status() is None
    preview = terminal(monkeypatch, iter(["ALLOW-WORKSPACE-CONNECTOR\n"]))
    assert call(access, *command) == 0
    assert connector.status().peer == peer
    assert NODE in preview.getvalue() and "tailscale_user_id" in preview.getvalue()
    terminal(monkeypatch, iter(["REVOKE-WORKSPACE-CONNECTOR\n"]))
    assert call(access, "revoke-workspace-connector") == 0
    assert connector.status() is None
