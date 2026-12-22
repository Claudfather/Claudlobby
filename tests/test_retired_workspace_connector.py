"""An approval the workspace connector left in owner storage: seen, removed, never an identity."""
from dataclasses import asdict
import json
import sqlite3

import pytest

from claudlobby.commands import host_owner
from claudlobby.plane.owner_access import AccessDenied, AccessUnavailable, _digest
from claudlobby.plane.retired_workspace_connector import RetiredWorkspaceConnector, StoredApproval
from tests.test_host_owner import call, terminal
from tests.test_plane_owner_connected_http import connected_http, http
from tests.test_plane_owner_workspace_http import OWNER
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


@pytest.fixture(params=[TAGGED, OWN_NODE, OTHER_NODE], ids=["tagged", "own-node", "other-person"])
def retained(request, connected_http, monkeypatch):
    """An owner store holding an approval of each kind that could be given."""
    for name in host_owner._GENERATED:
        monkeypatch.delenv(name, raising=False)
    app, access, identity, clock, _ = connected_http
    return app, access, identity, clock, store_approval(access, request.param), request.param


def test_the_revoke_command_shows_the_stored_approval_and_clears_only_it(retained, monkeypatch, capsys):
    _, access, _, _, binding, node_id = retained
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
    assert shown == StoredApproval(retained[5], 1, retained[4].generation, GENERATION)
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
