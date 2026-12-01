"""First-grant consent binds native observation and a still-absent host grant."""

import asyncio
import os
import socket
from types import SimpleNamespace

import pytest

from claudlobby.commands import owner_stdio
from claudlobby.plane import owner_connector_observation as observation
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.plane.owner_connector import ConnectorPeer
from claudlobby.plane.owner_ingress import NativePrincipalResolver
from tests.test_owner_stdio import pipes, start, wire
from tests.test_plane_owner_connected_http import connected_http, http
from tests.test_plane_owner_workspace_http import OWNER
from tests.test_plane_workspace_assertion import profile

SOURCE = "100.64.0.24"
NODE = "nSyntheticConnector"
TAG = observation.CONNECTOR_TAG


@pytest.mark.parametrize("change", ["valid", "tag", "owner_tag", "source", "id", "same_daemon", "expired", "realm"])
def test_observation_requires_both_official_daemons_and_exact_tagged_source(change):
    def resolver(dedicated):
        resolver = NativePrincipalResolver(tailscale_binary="/bin/sh")
        async def command(*args):
            if args == ("debug", "prefs"):
                return {"ControlURL": "https://untrusted.invalid" if change == "realm" and not dedicated
                        else "https://controlplane.tailscale.com"}
            if args == ("status", "--json", "--peers=false"):
                return {"BackendState": "Running", "Self": {
                    "ID": NODE if dedicated or change == "same_daemon" else "nOwner",
                    "Tags": [] if change == "tag" else [TAG], "TailscaleIPs": [SOURCE]}}
            assert not dedicated and args == ("whois", "--json", "--proto=tcp", SOURCE)
            return {"Node": {"StableID": "nOther" if change == "id" else NODE,
                    "Tags": ["tag:other"] if change == "owner_tag" else [TAG],
                    "Addresses": ["100.64.0.99/32" if change == "source" else SOURCE + "/32"],
                    "Expired": change == "expired"}}
        resolver._command = command
        return resolver
    async def read():
        return await observation._observe(resolver(True), resolver(False))
    if change == "valid":
        assert asyncio.run(read()) == observation.ConnectorObservation(ConnectorPeer(NODE), SOURCE)
    else:
        with pytest.raises(AccessDenied):
            asyncio.run(read())


@pytest.mark.parametrize("change", ["approve", "decline", "cancel", "wrong_workspace", "expired", "invalid_proof", "concurrent_grant",
                                    "binding_revoked", "owner_revoked", "peer_changed", "source_changed"])
def test_first_grant_requires_consent_and_rechecks_authority(connected_http, monkeypatch, change):
    _, access, _, _, _ = connected_http
    connector = access.connected().connector
    binding = access.workspace().active_binding(OWNER)
    workspace = {k: getattr(binding, k) for k in ("issuer", "subject", "workspace_id")}
    selected = observation.ConnectorObservation(ConnectorPeer(NODE), SOURCE)
    replacement = ConnectorPeer("nAnotherConnector")
    reads = []
    def observe():
        reads.append(True)
        if len(reads) == 2 and change in {"peer_changed", "source_changed"}:
            return observation.ConnectorObservation(replacement if change == "peer_changed" else selected.peer,
                                                    "100.64.0.25")
        return selected
    monkeypatch.setattr(observation, "observe_connector", observe)
    from claudlobby.commands import owner_read_entry
    monkeypatch.setattr(owner_read_entry, "derive_config", lambda *a, **kw: "fixture-config")
    monkeypatch.setattr(owner_read_entry, "check_installed_config", lambda *_: None)
    monkeypatch.setattr(owner_read_entry, "persist_installed_config", lambda *_: None)
    proposals = []
    receipt = {"expires_at": int(connected_http[3][0]) + 100, "ticket_sha256": "a" * 64, "response": "A" * 43}
    def approve(action, scope, *, expires_at):
        assert expires_at == receipt["expires_at"]
        proposals.append(action)
        assert action == "enable_workspace_connector_enrollment"
        assert scope == {"node_id": NODE, "tag": TAG, "host_uid": binding.owner.host_uid,
                         "owner_revision": binding.owner.revision, "binding_revision": binding.revision,
                         "binding_generation": binding.generation, "workspace": workspace}
        assert connector.status() is None
        if change == "decline":
            raise owner_stdio.StdioRefused("declined")
        if change == "expired":
            connected_http[3][0] = expires_at
        if change == "concurrent_grant":
            connector.replace(None, peer=replacement, expected_binding=binding)
        if change == "binding_revoked":
            access.workspace().revoke(expected_binding=binding, expected_owner=binding.owner)
        if change == "owner_revoked":
            access.revoke_owner(expected_revision=binding.owner.revision)
    if change == "wrong_workspace":
        workspace["subject"] = "another"
    if change == "invalid_proof":
        receipt["response"] = "bad"
    def cancel():
        if change == "cancel":
            raise owner_stdio.StdioRefused("cancelled")
    def grant():
        return owner_stdio._workspace_connector(access, SimpleNamespace(approve=approve, check_cancel=cancel),
                                               "enroll", workspace, enrollment=receipt, reference={"id": workspace["workspace_id"], "revision": 1})
    if change == "approve":
        assert grant() == {"state": "workspace_connector_enrollment_staged"}
        assert connector.status().peer == selected.peer
        assert connector.enrollment_response(receipt["ticket_sha256"], selected.peer, expected_binding=binding,
            host_uid=binding.owner.host_uid, operational_origin=binding.operational_origin) == receipt["response"]
    else:
        with pytest.raises(owner_stdio.StdioRefused):
            grant()
        if change == "concurrent_grant":
            assert connector.status().peer == replacement
        else:
            assert connector.status() is None
    assert len(proposals) == (0 if change == "wrong_workspace" else 1)

def test_first_grant_refuses_browser_supplied_peer_identity(pipes):
    incoming, outgoing, client, _ = pipes
    channel = owner_stdio.OwnerStdio(incoming, outgoing)
    os.write(client, wire(start(channel.session_id, workspace={}, node_id=NODE)))
    with pytest.raises(owner_stdio.StdioRefused):
        channel.start(connector="enroll")


def test_local_socket_must_be_in_private_runtime_directory():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        directory = Path(runtime)
        path = directory / "daemon.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(path))
            observation._private_socket(path)
            link = directory / "alias.sock"
            link.symlink_to(path)
            with pytest.raises(AccessDenied):
                observation._private_socket(link)
            directory.chmod(0o777)
            with pytest.raises(AccessDenied):
                observation._private_socket(path)


@pytest.mark.parametrize("reference,ok", [
    ({"id": "01234567-89ab-4def-a012-3456789abcde", "revision": 1}, True),
    ({"id": "01234567-89ab-4def-a012-3456789abcde", "revision": True}, False),
    ({"id": "01234567-89ab-4def-a012-3456789abcde", "revision": 2**53}, False),
    ({"id": "01234567-89ab-4def-a012-3456789abcde", "revision": 1, "path": "/tmp"}, False),
    ({"id": "other", "revision": 1}, False), (None, False),
])
def test_only_canonical_saved_reference_is_admitted(pipes, reference, ok):
    import time
    incoming, outgoing, client, _ = pipes
    channel = owner_stdio.OwnerStdio(incoming, outgoing)
    uid = "01234567-89ab-4def-a012-3456789abcde"
    workspace = {"issuer": "https://shell.example", "subject": uid, "workspace_id": uid}
    receipt = {"ticket_sha256": "a" * 64, "response": "A" * 43, "expires_at": int(time.time()) + 100}
    os.write(client, wire(start(channel.session_id, workspace=workspace, enrollment=receipt, reference=reference)))
    if ok:
        assert channel.start(connector="enroll")["reference"] == reference
    else:
        with pytest.raises(owner_stdio.StdioRefused):
            channel.start(connector="enroll")


def test_missing_socket_is_not_configured_and_identity_refusal_is_distinct(connected_http, monkeypatch):
    access = connected_http[1]
    binding = access.workspace().active_binding(OWNER)
    workspace = {k: getattr(binding, k) for k in ("issuer", "subject", "workspace_id")}
    def request():
        return owner_stdio._workspace_connector(access, None, "enroll", workspace, reference={"id": binding.workspace_id, "revision": 1})
    def missing():
        raise FileNotFoundError()
    monkeypatch.setattr(observation, "observe_connector", missing)
    with pytest.raises(owner_stdio.StdioRefused, match="workspace_connector_not_configured"):
        request()
    def denied():
        raise AccessDenied("workspace_connector_identity_refused")
    monkeypatch.setattr(observation, "observe_connector", denied)
    with pytest.raises(AccessDenied, match="workspace_connector_identity_refused"):
        request()
    assert access.connected().connector.status() is None


def test_enrollment_expiring_during_config_publication_rolls_back_authority(connected_http):
    _, access, _, clock, _ = connected_http
    binding = access.workspace().active_binding(OWNER)
    connector = access.connected().connector
    receipt = {"ticket_sha256": "a" * 64, "response": "A" * 43, "expires_at": int(clock[0]) + 120}
    def expire():
        clock[0] = receipt["expires_at"]
    with pytest.raises(AccessDenied):
        connector.stage_enrollment(None, binding, first_peer=ConnectorPeer(NODE), persist_config=expire, **receipt)
    assert connector.status() is None
