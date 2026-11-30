"""Local enrollment receipt storage and real typed consent over test pipes."""

from dataclasses import replace
import os
import select
import sqlite3
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby.commands import owner_stdio
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.plane.owner_connector import ConnectorPeer
from tests.test_owner_stdio import pipes, read_frame, start, wire
from tests.test_plane_owner_connected_http import connected_http, http
from tests.test_plane_owner_workspace_http import OWNER, PLANE
from tests.test_plane_workspace_assertion import profile


@pytest.fixture
def approved(connected_http):
    _, access, _, clock, _ = connected_http
    binding = access.workspace().active_binding(OWNER)
    connector = access.connected().connector
    peer = ConnectorPeer("nSyntheticConnector")
    connector.replace(None, peer=peer, expected_binding=binding)
    current = connector.status()
    workspace = {"issuer": binding.issuer, "subject": binding.subject, "workspace_id": binding.workspace_id}
    receipt = {"ticket_sha256": "a" * 64, "response": "A" * 43, "expires_at": int(clock[0]) + 120}
    return access, connector, binding, current, workspace, receipt, clock


def lookup(connector, binding, peer, ticket_sha256, **changes):
    options = {"host_uid": binding.owner.host_uid, "operational_origin": PLANE, "expected_binding": binding}
    return connector.enrollment_response(ticket_sha256, peer, **{**options, **changes})


def test_optional_schema_and_only_one_expiring_receipt_for_exact_connector(approved):
    access, connector, binding, grant, _, receipt, clock = approved
    with pytest.raises(AccessDenied):
        lookup(connector, binding, grant.peer, receipt["ticket_sha256"])
    with sqlite3.connect(access.path) as conn:
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='connector_enrollment'").fetchone() == (0,)
    connector.stage_enrollment(grant, binding, **receipt)
    assert lookup(connector, binding, grant.peer, receipt["ticket_sha256"]) == receipt["response"]
    for peer, digest, details in (
        (ConnectorPeer("nOtherConnector"), receipt["ticket_sha256"], {}),
        (OWNER, receipt["ticket_sha256"], {}),
        (grant.peer, "b" * 64, {}),
        (grant.peer, receipt["ticket_sha256"], {"host_uid": "host_" + "0" * 32}),
        (grant.peer, receipt["ticket_sha256"], {"operational_origin": "https://wrong.example.test"}),
        (grant.peer, receipt["ticket_sha256"], {"expected_binding": replace(binding, generation=str(uuid4()))}),
    ):
        with pytest.raises(AccessDenied):
            lookup(connector, binding, peer, digest, **details)
    replacement = {**receipt, "ticket_sha256": "c" * 64, "response": "B" * 42 + "A"}
    connector.stage_enrollment(grant, binding, **replacement)
    with pytest.raises(AccessDenied):
        lookup(connector, binding, grant.peer, receipt["ticket_sha256"])
    assert lookup(connector, binding, grant.peer, replacement["ticket_sha256"]) == replacement["response"]
    with sqlite3.connect(access.path) as conn:
        assert conn.execute("SELECT count(*) FROM connector_enrollment").fetchone() == (1,)
    clock[0] -= 1
    with pytest.raises(AccessDenied):
        lookup(connector, binding, grant.peer, replacement["ticket_sha256"])
    clock[0] = replacement["expires_at"]
    with pytest.raises(AccessDenied):
        lookup(connector, binding, grant.peer, replacement["ticket_sha256"])


@pytest.mark.parametrize("revocation", ["connector", "replacement", "workspace", "owner"])
def test_authority_changes_clear_the_staged_receipt(approved, revocation):
    access, connector, binding, grant, _, receipt, _ = approved
    connector.stage_enrollment(grant, binding, **receipt)
    if revocation == "connector":
        connector.replace(grant)
    elif revocation == "replacement":
        connector.replace(grant, peer=ConnectorPeer("nReplacement"), expected_binding=binding)
    elif revocation == "workspace":
        access.workspace().revoke(expected_binding=binding, expected_owner=binding.owner)
    else:
        access.revoke_owner(expected_revision=binding.owner.revision)
    with sqlite3.connect(access.path) as conn:
        assert conn.execute("SELECT count(*) FROM connector_enrollment").fetchone() == (0,)
    with pytest.raises(AccessDenied):
        lookup(connector, binding, grant.peer, receipt["ticket_sha256"])


@pytest.mark.parametrize("decision", ["approve", "decline", "expired", "grant_replaced"])
def test_typed_enrollment_requires_consent_without_echoing_secrets(approved, pipes, monkeypatch, decision):
    access, connector, binding, grant, workspace, receipt, clock = approved
    monkeypatch.setattr(owner_stdio, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    incoming, outgoing, client, observer = pipes
    channel = owner_stdio.OwnerStdio(incoming, outgoing)
    channel.hello()
    hello = read_frame(observer)
    session = hello["session_id"]
    os.write(client, wire(start(session, workspace=workspace, enrollment=receipt)))
    request = channel.start(connector="enroll")
    outcomes = []

    def stage():
        try:
            outcomes.append(owner_stdio._workspace_connector(access, channel, "enroll", request["workspace"],
                                                              enrollment=request["enrollment"]))
        except owner_stdio.StdioRefused as exc:
            outcomes.append(exc.code)

    worker = threading.Thread(target=stage, daemon=True)
    worker.start()
    assert select.select([observer], [], [], 2)[0], "no enrollment consent proposal emitted"
    frame = read_frame(observer)
    assert frame["proposal"]["action"] == "stage_workspace_connector_enrollment"
    assert frame["proposal"]["scope"]["workspace"] == workspace
    assert frame["proposal"]["expires_at"] == receipt["expires_at"]
    assert receipt["response"] not in repr(frame)
    assert receipt["ticket_sha256"] not in repr(frame)
    with pytest.raises(AccessDenied):
        lookup(connector, binding, grant.peer, receipt["ticket_sha256"])
    if decision == "grant_replaced":
        connector.replace(grant, peer=ConnectorPeer("nReplacement"), expected_binding=binding)
    elif decision == "expired":
        clock[0] = receipt["expires_at"]
    os.write(client, wire({"version": 1, "type": "decide", "seq": 2, "session_id": session,
        "proposal_id": frame["proposal_id"], "digest": frame["digest"], "approve": decision != "decline"}))
    worker.join(2)
    assert not worker.is_alive()
    if decision == "approve":
        assert outcomes == [{"state": "workspace_connector_enrollment_staged"}]
        assert lookup(connector, binding, grant.peer, receipt["ticket_sha256"]) == receipt["response"]
        status = owner_stdio._workspace_connector(access, channel, "status", workspace)
        assert receipt["ticket_sha256"] not in repr(status) and receipt["response"] not in repr(status)
    else:
        assert outcomes == [{"decline": "declined", "expired": "expired",
                             "grant_replaced": "workspace_connector_changed"}[decision]]
        with pytest.raises(AccessDenied):
            lookup(connector, binding, grant.peer, receipt["ticket_sha256"])


@pytest.mark.parametrize("change", [
    {"ticket_sha256": "A" * 64}, {"response": "A" * 42 + "B"}, {"expires_at": 1800000121},
    {"expires_at": 1800000000}, {"expires_at": 1800000120.0}, {"extra": False},
])
def test_typed_enrollment_start_refuses_invalid_material(approved, pipes, monkeypatch, change):
    _, _, _, _, workspace, receipt, clock = approved
    monkeypatch.setattr(owner_stdio, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    incoming, outgoing, client, _ = pipes
    channel = owner_stdio.OwnerStdio(incoming, outgoing)
    os.write(client, wire(start(channel.session_id, workspace=workspace, enrollment={**receipt, **change})))
    with pytest.raises(owner_stdio.StdioRefused, match="invalid_request"):
        channel.start(connector="enroll")
