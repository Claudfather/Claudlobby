"""Explicit host-local permission for one tagged peer on one workspace binding."""
from dataclasses import dataclass
import re
from uuid import uuid4

from .owner_access import AccessDenied, AccessUnavailable
from .workspace_assertion import _canonical_uuid


@dataclass(frozen=True)
class ConnectorPeer:
    """Stable node ID from the official native WhoIs realm, never an owner."""

    node_id: str

    def __post_init__(self):
        if type(self.node_id) is not str or not re.fullmatch(r"n[A-Za-z0-9_-]{1,63}", self.node_id):
            raise ValueError("an exact Tailscale stable node ID is required")


@dataclass(frozen=True)
class ConnectorGrant:
    peer: ConnectorPeer
    binding_revision: int
    binding_generation: str
    generation: str


class OwnerConnector:
    def __init__(self, connected):
        self.connected = connected
        self.access = connected.access
        self.workspace = connected.workspace

    @staticmethod
    def _present(conn):
        expected = {"workspace_connector_grant", "connector_challenges", "connector_sessions"}
        found = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN (?,?,?) AND type='table'", sorted(expected))}
        if found and found != expected:
            raise AccessUnavailable()
        if not found:
            return False
        OwnerConnector._schema(conn)
        return True

    @staticmethod
    def _schema(conn):
        expected_grant = [("singleton", "INTEGER", 0, 1), ("node_id", "TEXT", 1, 0),
                          ("binding_revision", "INTEGER", 1, 0), ("binding_generation", "TEXT", 1, 0),
                          ("generation", "TEXT", 1, 0)]
        expected_credentials = [("digest", "TEXT", 0, 1), ("owner_revision", "INTEGER", 1, 0),
                                ("binding_revision", "INTEGER", 1, 0), ("binding_generation", "TEXT", 1, 0),
                                ("binding_snapshot", "TEXT", 1, 0), ("created_at", "REAL", 1, 0),
                                ("expires_at", "REAL", 1, 0)]
        for table, expected in (("workspace_connector_grant", expected_grant),
                                ("connector_challenges", expected_credentials),
                                ("connector_sessions", expected_credentials)):
            columns = [(r["name"], r["type"], r["notnull"], r["pk"])
                       for r in conn.execute(f"PRAGMA table_info({table})")]
            if columns != expected:
                raise AccessUnavailable()

    @staticmethod
    def _grant(conn):
        row = conn.execute("SELECT singleton,node_id,binding_revision,binding_generation,generation "
                           "FROM workspace_connector_grant").fetchone()
        if row is None:
            return None
        if (row["singleton"] != 1 or type(row["binding_revision"]) is not int
                or row["binding_revision"] <= 0
                or not all(_canonical_uuid(row[key]) for key in ("binding_generation", "generation"))):
            raise AccessUnavailable()
        try:
            return ConnectorGrant(ConnectorPeer(row["node_id"]), row["binding_revision"],
                                  row["binding_generation"], row["generation"])
        except ValueError:
            raise AccessUnavailable() from None

    def active_binding(self, conn, peer):
        owner = self.access._grant(conn)
        if type(peer) is not ConnectorPeer or owner is None or not owner.active or not self._present(conn):
            raise AccessDenied("connected_connector_denied")
        grant = self._grant(conn)
        if grant is None or grant.peer != peer:
            raise AccessDenied("connected_connector_denied")
        binding = self.workspace._active_binding(conn, owner.principal)
        if (binding.revision, binding.generation) != (grant.binding_revision, grant.binding_generation):
            raise AccessDenied("connected_connector_denied")
        return binding

    def status(self):
        with self.access._connection() as conn:
            return self._grant(conn) if self._present(conn) else None

    def current(self, expected_workspace):
        """Snapshot the connector and its current workspace in one read."""
        with self.access._connection() as conn:
            owner = self.access._grant(conn)
            if owner is None or not owner.active:
                return None, None
            if not self._present(conn):
                return None, None
            try:
                binding = self.workspace._active_binding(conn, owner.principal)
            except AccessDenied:
                return None, None
            if expected_workspace != {"issuer": binding.issuer, "subject": binding.subject,
                                      "workspace_id": binding.workspace_id}:
                return None, None
            grant = self._grant(conn)
            if grant is not None and (grant.binding_revision, grant.binding_generation) != (
                    binding.revision, binding.generation):
                grant = None
            return binding, grant

    def replace(self, expected_grant, *, peer=None, expected_binding=None):
        """Replace/revoke atomically and retire all credentials for the old grant."""
        with self.access._connection(write=True) as conn:
            self.connected._schema(conn)
            present = self._present(conn)
            if (self._grant(conn) if present else None) != expected_grant:
                raise AccessDenied("connected_connector_denied")
            if expected_binding is not None:
                binding = self.workspace._active_binding(conn, expected_binding.owner.principal)
                if binding != expected_binding:
                    raise AccessDenied("connected_connector_denied")
                if peer is None and (expected_grant is None or
                        (expected_grant.binding_revision, expected_grant.binding_generation) !=
                        (binding.revision, binding.generation)):
                    raise AccessDenied("connected_connector_denied")
            if peer is not None:
                if type(peer) is not ConnectorPeer or expected_binding is None:
                    raise AccessDenied("connected_connector_denied")
                if (expected_grant is not None and
                        (expected_grant.peer, expected_grant.binding_revision, expected_grant.binding_generation)
                        == (peer, binding.revision, binding.generation)):
                    return False
                if not present:
                    conn.execute("""CREATE TABLE workspace_connector_grant(
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),node_id TEXT NOT NULL,
                        binding_revision INTEGER NOT NULL,binding_generation TEXT NOT NULL,
                        generation TEXT NOT NULL)""")
                    self.connected._initialize_connector_credentials(conn)
                    self._schema(conn)
            elif expected_grant is None:
                raise AccessDenied("connected_connector_denied")
            conn.execute("DELETE FROM workspace_connector_grant")
            conn.execute("DELETE FROM connector_challenges")
            conn.execute("DELETE FROM connector_sessions")
            if peer is not None:
                conn.execute("INSERT INTO workspace_connector_grant VALUES(1,?,?,?,?)",
                             (peer.node_id, binding.revision, binding.generation, str(uuid4())))
            return True
