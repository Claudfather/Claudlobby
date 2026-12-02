"""Explicit host-local permission for one tagged peer on one workspace binding."""
from dataclasses import dataclass
from hmac import compare_digest
import math
import re
from uuid import uuid4

from .owner_access import AccessDenied, AccessUnavailable
from .workspace_assertion import _canonical_32_bytes, _canonical_uuid

from .workspace_entry_assertion import ENROLLMENT_LIFETIME, SHA256


def valid_enrollment(ticket_sha256, response, expires_at, *, now):
    return (type(ticket_sha256) is str and SHA256.fullmatch(ticket_sha256) is not None
            and _canonical_32_bytes(response)
            and type(expires_at) is int and now < expires_at <= now + ENROLLMENT_LIFETIME)


def _enrollment_table_exists(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='connector_enrollment'").fetchone() is not None


def clear_enrollment(conn):
    if _enrollment_table_exists(conn):
        conn.execute("DELETE FROM connector_enrollment")


@dataclass(frozen=True)
class ConnectorPeer:
    """Stable node ID from the official native WhoIs realm, never an owner."""

    node_id: str

    def __post_init__(self):
        if type(self.node_id) is not str or not re.fullmatch(r"n[A-Za-z0-9_-]{1,63}", self.node_id):
            raise ValueError("an exact Tailscale stable node ID is required")


@dataclass(frozen=True)
class WorkspaceMemberPeer:
    """Exact native user and node, for an explicitly approved read grant."""

    subject: str
    stable_node_id: str

    def __post_init__(self):
        if (type(self.subject) is not str or not re.fullmatch(r"[1-9][0-9]{0,18}", self.subject)
                or int(self.subject) >= 2**63):
            raise ValueError("invalid Tailscale user ID")
        ConnectorPeer(self.stable_node_id)

    @property
    def node_id(self):
        return f"member:{self.subject}:{self.stable_node_id}"


BINDING_PRECONDITION = b"x-claudlobby-workspace-binding"


def is_connector_peer(peer):
    return type(peer) in (ConnectorPeer, WorkspaceMemberPeer)


@dataclass(frozen=True)
class ConnectorGrant:
    peer: ConnectorPeer | WorkspaceMemberPeer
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
            stored = row["node_id"]
            if not isinstance(stored, str):
                raise ValueError
            if stored.startswith("member:"):
                _, subject, node = stored.split(":")
                peer = WorkspaceMemberPeer(subject, node)
            else:
                peer = ConnectorPeer(stored)
            return ConnectorGrant(peer, row["binding_revision"], row["binding_generation"], row["generation"])
        except ValueError:
            raise AccessUnavailable() from None

    def active_binding(self, conn, peer):
        return self._active_context(conn, peer)[0]

    def _active_context(self, conn, peer):
        owner = self.access._grant(conn)
        if not is_connector_peer(peer) or owner is None or not owner.active or not self._present(conn):
            raise AccessDenied("connected_connector_denied")
        grant = self._grant(conn)
        if grant is None or grant.peer != peer:
            raise AccessDenied("connected_connector_denied")
        binding = self.workspace._active_binding(conn, owner.principal)
        if (binding.revision, binding.generation) != (grant.binding_revision, grant.binding_generation):
            raise AccessDenied("connected_connector_denied")
        return binding, grant

    def stage_enrollment(self, expected_grant, expected_binding, *, ticket_sha256, response, expires_at, first_peer=None, persist_config=None):
        """Stage the receipt and, when approved, create the first grant atomically."""
        with self.access._connection(write=True) as conn:
            if first_peer is not None:
                if expected_grant is not None or type(first_peer) is not ConnectorPeer:
                    raise AccessDenied("connector_enrollment_denied")
                self._replace(conn, None, peer=first_peer, expected_binding=expected_binding)
                expected_grant = self._grant(conn)
            if expected_grant is None:
                raise AccessDenied("connector_enrollment_denied")
            binding, grant = self._active_context(conn, expected_grant.peer)
            now = self.access._now()
            if (grant != expected_grant or binding != expected_binding
                    or not valid_enrollment(ticket_sha256, response, expires_at, now=now)):
                raise AccessDenied("connector_enrollment_denied")
            if not _enrollment_table_exists(conn):
                conn.execute("""CREATE TABLE connector_enrollment(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),grant_generation TEXT NOT NULL,
                    ticket_sha256 TEXT NOT NULL,response TEXT NOT NULL,created_at REAL NOT NULL,
                    expires_at INTEGER NOT NULL)""")
            conn.execute("INSERT INTO connector_enrollment(singleton,grant_generation,ticket_sha256,response,created_at,expires_at) "
                         "VALUES(1,?,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET grant_generation=excluded.grant_generation,"
                         "ticket_sha256=excluded.ticket_sha256,response=excluded.response,created_at=excluded.created_at,"
                         "expires_at=excluded.expires_at",
                         (grant.generation, ticket_sha256, response, now, expires_at))
            if persist_config is not None:
                persist_config()
                if not valid_enrollment(ticket_sha256, response, expires_at, now=self.access._now()):
                    raise AccessDenied("connector_enrollment_denied")

    def enrollment_response(self, ticket_sha256, peer, *, expected_binding, host_uid, operational_origin):
        """Release only the matching, unexpired proof through authenticated connector ingress."""
        if type(ticket_sha256) is not str or SHA256.fullmatch(ticket_sha256) is None:
            raise AccessDenied("connector_enrollment_denied")
        with self.access._connection() as conn:
            binding, grant = self._active_context(conn, peer)
            if (binding != expected_binding or binding.owner.host_uid != host_uid
                    or binding.operational_origin != operational_origin or not _enrollment_table_exists(conn)):
                raise AccessDenied("connector_enrollment_denied")
            row = conn.execute("SELECT grant_generation,ticket_sha256,response,created_at,expires_at "
                               "FROM connector_enrollment WHERE singleton=1").fetchone()
            if row is None or row["grant_generation"] != grant.generation:
                raise AccessDenied("connector_enrollment_denied")
            created_at = row["created_at"]
            if (type(created_at) not in (int, float) or not math.isfinite(created_at)
                    or not valid_enrollment(row["ticket_sha256"], row["response"], row["expires_at"],
                                            now=created_at)):
                raise AccessUnavailable()
            if (not created_at <= self.access._now() < row["expires_at"]
                    or not compare_digest(row["ticket_sha256"], ticket_sha256)):
                raise AccessDenied("connector_enrollment_denied")
            return row["response"]

    def status(self):
        with self.access._connection() as conn:
            return self._grant(conn) if self._present(conn) else None

    def current(self, expected_workspace, *, include_ungranted=False):
        """Snapshot the connector and its current workspace in one read."""
        with self.access._connection() as conn:
            owner = self.access._grant(conn)
            if owner is None or not owner.active:
                return None, None
            present = self._present(conn)
            if not present and not include_ungranted:
                return None, None
            grant = self._grant(conn) if present else None
            try:
                binding = self.workspace._active_binding(conn, owner.principal)
            except AccessDenied:
                return None, None
            if expected_workspace != {"issuer": binding.issuer, "subject": binding.subject,
                                      "workspace_id": binding.workspace_id}:
                return None, None
            if grant is not None and (grant.binding_revision, grant.binding_generation) != (
                    binding.revision, binding.generation):
                if include_ungranted:
                    raise AccessDenied("connected_connector_denied")
                grant = None
            return binding, grant

    def replace(self, expected_grant, *, peer=None, expected_binding=None):
        """Replace/revoke atomically and retire all credentials for the old grant."""
        with self.access._connection(write=True) as conn:
            return self._replace(conn, expected_grant, peer=peer, expected_binding=expected_binding)

    def _replace(self, conn, expected_grant, *, peer, expected_binding):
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
            if not is_connector_peer(peer) or expected_binding is None:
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
        clear_enrollment(conn)
        conn.execute("DELETE FROM workspace_connector_grant")
        conn.execute("DELETE FROM connector_challenges")
        conn.execute("DELETE FROM connector_sessions")
        if peer is not None:
            conn.execute("INSERT INTO workspace_connector_grant VALUES(1,?,?,?,?)",
                         (peer.node_id, binding.revision, binding.generation, str(uuid4())))
        return True
