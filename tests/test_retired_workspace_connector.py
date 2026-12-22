"""An approval the workspace connector left in owner storage: seen, removed, never an identity."""
from collections import namedtuple
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

from claudlobby.commands import host_owner
from claudlobby.plane.owner_access import (AccessDenied, AccessUnavailable, OwnerAccess, PrincipalRef,
                                           SESSION_SECONDS, _digest)
from claudlobby.plane.owner_browser import COOKIE_NAME
from claudlobby.plane.owner_ingress import ServePrincipalVerifier
from claudlobby.plane.retired_workspace_connector import RetiredWorkspaceConnector, StoredApproval
from tests.test_host_owner import call, terminal
from tests.test_plane_owner_connected_http import PREFIX, assertion, connected_http, headers, http, login, post
from tests.test_plane_owner_workspace_http import HOST, OWNER, PLANE, post as bootstrap_post
from tests.test_plane_workspace_assertion import profile

GENERATION = "33333333-3333-4333-8333-333333333333"
TAGGED = "nSyntheticConnector"
#: The paired owner's own node, and another person's.
OWN_NODE = f"member:{OWNER.subject}:nSyntheticMember"
OTHER_PERSON = "2002"
OTHER_NODE = f"member:{OTHER_PERSON}:nSyntheticMember"
TOKEN, NONCE, RECEIPT = "A" * 43, "B" * 42 + "A", "C" * 42 + "A"
_CREDENTIAL = ("(digest TEXT PRIMARY KEY,owner_revision INTEGER NOT NULL,\n"
               "       binding_revision INTEGER NOT NULL,binding_generation TEXT NOT NULL,\n"
               "       binding_snapshot TEXT NOT NULL,created_at REAL NOT NULL,expires_at REAL NOT NULL)")
#: The four tables as the version that had the connector created them.
SCHEMA = {
    "workspace_connector_grant": """CREATE TABLE workspace_connector_grant(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),node_id TEXT NOT NULL,
                    binding_revision INTEGER NOT NULL,binding_generation TEXT NOT NULL,
                    generation TEXT NOT NULL)""",
    "connector_challenges": "CREATE TABLE connector_challenges" + _CREDENTIAL,
    "connector_sessions": "CREATE TABLE connector_sessions" + _CREDENTIAL,
    "connector_enrollment": """CREATE TABLE connector_enrollment(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),grant_generation TEXT NOT NULL,
                    ticket_sha256 TEXT NOT NULL,response TEXT NOT NULL,created_at REAL NOT NULL,
                    expires_at INTEGER NOT NULL)""",
}


def store_approval(access, node_id):
    """One approval bound to the current owner and workspace, with a live challenge, session and receipt."""
    binding, now = access.workspace().active_binding(OWNER), access._now()
    snapshot = json.dumps(asdict(binding), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    with sqlite3.connect(access.path) as conn:
        for statement in SCHEMA.values():
            conn.execute(statement)
        conn.execute("INSERT INTO workspace_connector_grant VALUES(1,?,?,?,?)",
                     (node_id, binding.revision, binding.generation, GENERATION))
        for table, secret in (("connector_challenges", NONCE), ("connector_sessions", TOKEN)):
            conn.execute(f"INSERT INTO {table} VALUES(?,?,?,?,?,?,?)",
                         (_digest(secret), binding.owner.revision, binding.revision, binding.generation,
                          snapshot, now, now + 120))
        conn.execute("INSERT INTO connector_enrollment VALUES(1,?,?,?,?,?)",
                     (GENERATION, "a" * 64, RECEIPT, now, int(now) + 120))
    return binding


def rows(access):
    with sqlite3.connect(access.path) as conn:
        return {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in SCHEMA}


Retained = namedtuple("Retained", "app access identity clock binding node_id http")


@pytest.fixture(params=[TAGGED, OWN_NODE, OTHER_NODE], ids=["tagged", "own-node", "other-person"])
def retained(request, connected_http, monkeypatch):
    """An owner store holding an approval of each kind that could be given."""
    for name in host_owner._GENERATED:
        monkeypatch.delenv(name, raising=False)
    app, access, identity, clock, _ = connected_http
    return Retained(app, access, identity, clock, store_approval(access, request.param), request.param,
                    connected_http)


def test_the_revoke_command_shows_the_stored_approval_and_clears_only_it(retained, monkeypatch, capsys):
    _, access, _, _, binding, node_id, _ = retained
    direct, stored = access.open_session(OWNER), rows(access)
    assert all(len(found) == 1 for found in stored.values())
    terminal(monkeypatch, iter(["DECLINE\n"]))
    assert call(access, "revoke-workspace-connector") != 0
    assert rows(access) == stored
    shown = terminal(monkeypatch, iter(["REVOKE-WORKSPACE-CONNECTOR\n"]))
    assert call(access, "revoke-workspace-connector") == 0
    assert f"Retained connector: {node_id} (workspace binding revision {binding.revision})." in shown.getvalue()
    # Every row that belonged to it, and no table.
    assert rows(access) == {table: [] for table in SCHEMA}
    assert access.workspace().active_binding(OWNER) == binding
    assert access.authorize_read(direct.token, OWNER, host_uid=binding.owner.host_uid) == binding.owner
    capsys.readouterr()
    terminal(monkeypatch, iter([]))
    assert call(access, "revoke-workspace-connector") != 0
    assert "no retained workspace connector grant" in capsys.readouterr().err


def test_only_the_approval_that_was_shown_is_removed(retained):
    _, access, *_ = retained
    connector = RetiredWorkspaceConnector(access)
    shown = connector.status()
    assert shown == StoredApproval(retained.node_id, 1, retained.binding.generation, GENERATION)
    with sqlite3.connect(access.path) as conn:
        conn.execute("UPDATE workspace_connector_grant SET node_id='nReplacement'")
    changed = rows(access)
    for expected in (shown, None, asdict(shown)):
        with pytest.raises(AccessDenied):
            connector.revoke(expected)
    assert rows(access) == changed
    connector.revoke(connector.status())
    assert connector.status() is None
    with pytest.raises(AccessDenied):
        connector.revoke(None)


def test_no_approval_was_ever_stored(connected_http, monkeypatch, capsys):
    access = connected_http[1]
    for name in host_owner._GENERATED:
        monkeypatch.delenv(name, raising=False)
    before = access.path.read_bytes()
    assert RetiredWorkspaceConnector(access).status() is None
    terminal(monkeypatch, iter([]))
    assert call(access, "revoke-workspace-connector") != 0
    assert "no retained workspace connector grant" in capsys.readouterr().err
    assert access.path.read_bytes() == before


@pytest.mark.parametrize("damage", [
    "DROP TABLE connector_sessions",
    "ALTER TABLE connector_sessions ADD COLUMN extra TEXT",
    "UPDATE workspace_connector_grant SET node_id='1001'",
    "UPDATE workspace_connector_grant SET node_id='member:0:nSyntheticMember'",
    "UPDATE workspace_connector_grant SET node_id='member:1001:nSyntheticMember:x'",
    "UPDATE workspace_connector_grant SET node_id='member:9223372036854775808:nSyntheticMember'",
    "UPDATE workspace_connector_grant SET binding_revision=0",
    "UPDATE workspace_connector_grant SET generation='other'",
])
def test_an_unreadable_approval_is_reported_and_left_alone(retained, monkeypatch, capsys, damage):
    _, access, *_ = retained
    with sqlite3.connect(access.path) as conn:
        conn.execute(damage)
    before = access.path.read_bytes()
    with pytest.raises(AccessUnavailable):
        RetiredWorkspaceConnector(access).status()
    terminal(monkeypatch, iter(["REVOKE-WORKSPACE-CONNECTOR\n"]))
    assert call(access, "revoke-workspace-connector") != 0
    assert "stored connector approval cannot be read" in capsys.readouterr().err
    assert access.path.read_bytes() == before


SOURCE = "192.0.2.24"
BINDING_HEADER = "X-Claudlobby-Workspace-Binding"


def through_ingress(app, node):
    """The real ingress verifier over a WhoIs answer for the approved peer's own connection."""
    verifier = ServePrincipalVerifier(tailscale_binary=Path("/usr/bin/true"))

    async def command(*args):
        if args == ("debug", "prefs"):
            return {"ControlURL": "https://controlplane.tailscale.com"}
        assert args == ("whois", "--json", "--proto=tcp", SOURCE)
        return {"Node": {**node, "Addresses": [SOURCE + "/32"]}, "UserProfile": {"ID": node["User"]}}

    verifier._command = command
    for road in (app, app.workspace_bootstrap, app.connected_reads, app.connected_actions, app.connected_setup):
        road.verify_principal = verifier

    async def unix_proxy(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": None,
                     "headers": [*scope["headers"], (b"x-forwarded-for", SOURCE.encode())]}
        await app(scope, receive, send)

    return unix_proxy


def approved_node(node_id):
    """WhoIs for the node an approval names: tagged, or one person's own."""
    if node_id == TAGGED:
        return {"StableID": TAGGED, "User": int(OWNER.subject), "Tags": ["tag:claudlobby-workspace-connector"]}
    _, user, stable = node_id.split(":")
    return {"StableID": stable, "User": int(user)}


def refused_everywhere(client, extra=None):
    """The stored session and challenge open nothing on any route this peer can reach."""
    for path in ("status", "read/summary", "read/tasks?fleet=data"):
        result = client.get(PREFIX + path, headers={**headers(TOKEN), **(extra or {})})
        assert (result.status_code, result.json()["state"]) == (403, "denied"), path
    for action in ("renew", "logout", "actions/context", "setup/state"):
        assert post(client, action, token=TOKEN, extra=extra).status_code == 403, action
    used = post(client, "issue", {"nonce": NONCE, "assertion": "signed.elsewhere.entirely"}, extra=extra)
    assert (used.status_code, used.json()) == (403, {"state": "denied"})
    assert client.get("/api/tasks", headers={"Cookie": COOKIE_NAME + "=" + TOKEN}).status_code == 403


def test_the_approved_peer_is_no_owner_and_no_browser(retained):
    """The peer an approval names gets nothing from it. A tagged node and another person are refused
    outright; the owner's own node is an ordinary browser, which must sign in as any browser does."""
    app, access, node_id = retained.app, retained.access, retained.node_id
    before = rows(access)
    with TestClient(through_ingress(app, approved_node(node_id)), base_url=HOST) as client:
        refused_everywhere(client)
        if node_id == OWN_NODE:
            ready = login(client, retained.http)
            assert "session_mode" not in ready and ready["expires_in"] == SESSION_SECONDS
            assert client.get(PREFIX + "read/summary", headers=headers(ready["token"])).status_code == 200
        else:
            assert post(client, "challenge").status_code == 403
            assert bootstrap_post(client, "challenge").status_code == 403
    assert rows(access) == before


def test_the_stored_credentials_never_work_for_the_paired_owner(retained):
    app, access, identity, _, binding, _, _ = retained
    before = rows(access)
    with TestClient(app, base_url=HOST) as client:
        assert identity[0] == OWNER
        refused_everywhere(client)
    with pytest.raises(AccessDenied):
        access.connected().expected(NONCE, OWNER)
    for attempt in (lambda: access.connected().authorize(TOKEN, OWNER, host_uid=binding.owner.host_uid,
                                                         operational_origin=PLANE),
                    lambda: access.authorize_read(TOKEN, OWNER, host_uid=binding.owner.host_uid),
                    lambda: access.renew_session(TOKEN, OWNER)):
        with pytest.raises(AccessDenied):
            attempt()
    assert rows(access) == before


def test_a_stored_approval_never_counts_as_or_extends_an_ordinary_grant(retained):
    """Owner, actions and sessions read exactly as they would with no approval stored."""
    app, access, _, clock, binding, _, _ = retained
    status = access.local_action_status()
    assert status.owner == binding.owner and access.current_grant() == binding.owner
    assert not (status.message_grants or status.nudge_grants or status.feedback_grants
                or status.permission_grants or status.mission_grants)
    other = PrincipalRef(OWNER.namespace, OTHER_PERSON)
    for attempt in (lambda: access.connected().begin(other), lambda: access.open_session(other),
                    lambda: access.workspace().active_binding(other),
                    lambda: access.connected().authorize_action(
                        "message", TOKEN, OWNER, host_uid=binding.owner.host_uid,
                        fleet_uid="fleet_" + "a" * 32, operational_origin=PLANE)):
        with pytest.raises(AccessDenied):
            attempt()
    with TestClient(app, base_url=HOST) as client:
        token = login(client, retained.http)["token"]
        clock[0] += SESSION_SECONDS
        # An ordinary session ends at its own time, whatever is stored beside it.
        assert client.get(PREFIX + "status", headers=headers(token)).status_code == 403
    before = rows(access)
    access.revoke_owner(expected_revision=binding.owner.revision)
    with pytest.raises(AccessDenied):
        access.connected().begin(OWNER)
    with pytest.raises(AccessDenied):
        access.open_session(OWNER)
    assert rows(access) == before


def test_an_older_database_opens_and_keeps_its_rows(retained):
    """Every ordinary owner operation reads and writes beside the four tables, and drops nothing."""
    app, access, _, _, binding, _, _ = retained
    before = rows(access)
    reopened = OwnerAccess(access.root, clock=access._clock)
    with sqlite3.connect(access.path) as conn:
        assert conn.execute("PRAGMA quick_check").fetchone() == ("ok",)
    assert reopened.current_grant() == binding.owner
    assert reopened.workspace().status() == ("active", binding)
    assert reopened.connected().preparation_state() == "ready"
    reopened.connected().initialize(expected_owner=binding.owner, prepare_workspace=True)
    with TestClient(app, base_url=HOST) as client:
        token = login(client, retained.http)["token"]
        token = post(client, "renew", token=token).json()["token"]
        assert post(client, "logout", token=token).status_code == 200
    reopened.workspace().revoke(expected_binding=binding, expected_owner=binding.owner)
    reopened.revoke_owner(expected_revision=binding.owner.revision)
    challenge = reopened.begin_pairing(OWNER)
    reopened.confirm_pairing(challenge.token, expected_principal=OWNER)
    assert rows(access) == before
    with sqlite3.connect(access.path) as conn:
        assert {name: sql for name, sql in conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table'")
                if name in SCHEMA} == SCHEMA


def binding_header(retained, value):
    binding = retained.binding
    return {BINDING_HEADER: value if value != "exact" else
            f"{binding.owner.host_uid}:{binding.generation}:{binding.subject}:{binding.workspace_id}"}


@pytest.mark.parametrize("value", ["exact", "malformed", ""])
def test_the_connector_s_header_is_refused_on_every_read_session_route(retained, value):
    """The header that chose the connector's credentials is refused, never ignored: a signed-in
    browser that sent it was refused before too."""
    app, extra = retained.app, binding_header(retained, value)
    with TestClient(app, base_url=HOST) as client:
        token = login(client, retained.http)["token"]
        for path in ("status", "read/summary", "read/stream?once=1"):
            result = client.get(PREFIX + path, headers={**headers(token), **extra})
            assert (result.status_code, result.json()) == (403, {"state": "denied"}), path
        for action in ("challenge", "issue", "renew", "logout", "enrollment"):
            result = post(client, action, token=None if action in ("challenge", "issue", "enrollment") else token,
                          extra=extra)
            assert (result.status_code, result.json()) == (403, {"state": "denied"}), action
        assert client.options(PREFIX + "status", headers={**headers(), **extra,
            "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"}).status_code == 403
        # Without it the same browser and the same session are answered as ever.
        assert client.get(PREFIX + "read/summary", headers=headers(token)).status_code == 200


@pytest.mark.parametrize("value", ["exact", "malformed"])
def test_the_approved_peer_with_the_connector_s_header_is_refused(retained, value):
    """Exactly the request that opened the connector's session: its peer, its header, its credentials."""
    before = rows(retained.access)
    extra = binding_header(retained, value)
    with TestClient(through_ingress(retained.app, approved_node(retained.node_id)), base_url=HOST) as client:
        refused_everywhere(client, extra)
        for action in ("challenge", "enrollment"):
            result = post(client, action, extra=extra)
            assert (result.status_code, result.json()) == (403, {"state": "denied"}), action
    assert rows(retained.access) == before


def test_the_enrollment_route_is_an_unknown_route(retained):
    app, access, *_ = retained
    before = rows(access)
    with TestClient(app, base_url=HOST) as client:
        result = post(client, "enrollment", {"ticket_sha256": "a" * 64})
        assert (result.status_code, result.json()) == (400, {"state": "invalid_request"})
        assert result.json() == post(client, "no-such-route").json()
    assert rows(access) == before


def test_the_connector_s_signed_purpose_is_not_a_browser_s(retained):
    """A website proof signed for the removed read session opens no session, and spends nothing."""
    app = retained[0]
    with TestClient(app, base_url=HOST) as client:
        c = post(client, "challenge").json()
        signed = assertion(retained.http, c, purpose="claudfather-workspace-member-read-session-v1")
        assert post(client, "issue", {"nonce": c["nonce"], "assertion": signed}).status_code == 403
        assert post(client, "issue", {"nonce": c["nonce"], "assertion": assertion(retained.http, c)}).status_code == 200
