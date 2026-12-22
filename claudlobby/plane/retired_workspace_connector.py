"""See and remove a stored workspace connector approval.

An owner-access database may hold one approval, with its challenges, sessions and
enrollment receipt, in four tables of their own. This module reads that approval and
clears those tables. It creates no table, writes no row, and admits nobody.
"""
from dataclasses import dataclass
import re

from .owner_access import AccessDenied, AccessUnavailable
from .workspace_assertion import _canonical_uuid

NODE_ID = re.compile(r"n[A-Za-z0-9_-]{1,63}")
_GRANT = "workspace_connector_grant"
_CREDENTIALS = ("connector_challenges", "connector_sessions")
_ENROLLMENT = "connector_enrollment"
_GRANT_COLUMNS = [("singleton", "INTEGER", 0, 1), ("node_id", "TEXT", 1, 0),
                  ("binding_revision", "INTEGER", 1, 0), ("binding_generation", "TEXT", 1, 0),
                  ("generation", "TEXT", 1, 0)]
_CREDENTIAL_COLUMNS = [("digest", "TEXT", 0, 1), ("owner_revision", "INTEGER", 1, 0),
                       ("binding_revision", "INTEGER", 1, 0), ("binding_generation", "TEXT", 1, 0),
                       ("binding_snapshot", "TEXT", 1, 0), ("created_at", "REAL", 1, 0),
                       ("expires_at", "REAL", 1, 0)]


@dataclass(frozen=True)
class StoredApproval:
    """What was approved, as text. It is not an identity and nothing admits it."""

    node_id: str
    binding_revision: int
    binding_generation: str
    generation: str


def valid_node_id(value):
    """A tagged node's ID, or `member:<user>:<node>` for one person's node."""
    if type(value) is not str:
        return False
    if not value.startswith("member:"):
        return NODE_ID.fullmatch(value) is not None
    _, *parts = value.split(":")
    return (len(parts) == 2 and re.fullmatch(r"[1-9][0-9]{0,18}", parts[0]) is not None
            and int(parts[0]) < 2**63 and NODE_ID.fullmatch(parts[1]) is not None)


def present(conn):
    """True when all three approval tables exist as written; a partial or changed set refuses."""
    expected = {_GRANT, *_CREDENTIALS}
    found = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE name IN (?,?,?) AND type='table'", sorted(expected))}
    if found and found != expected:
        raise AccessUnavailable()
    if not found:
        return False
    for table, columns in ((_GRANT, _GRANT_COLUMNS), *((name, _CREDENTIAL_COLUMNS) for name in _CREDENTIALS)):
        if [(row["name"], row["type"], row["notnull"], row["pk"])
                for row in conn.execute(f"PRAGMA table_info({table})")] != columns:
            raise AccessUnavailable()
    return True


def stored(conn):
    row = conn.execute("SELECT singleton,node_id,binding_revision,binding_generation,generation "
                       f"FROM {_GRANT}").fetchone()
    if row is None:
        return None
    if (row["singleton"] != 1 or type(row["binding_revision"]) is not int
            or row["binding_revision"] <= 0
            or not all(_canonical_uuid(row[key]) for key in ("binding_generation", "generation"))
            or not valid_node_id(row["node_id"])):
        raise AccessUnavailable()
    return StoredApproval(row["node_id"], row["binding_revision"], row["binding_generation"], row["generation"])


def enrollment_present(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (_ENROLLMENT,)).fetchone() is not None


def clear_enrollment(conn):
    if enrollment_present(conn):
        conn.execute(f"DELETE FROM {_ENROLLMENT}")


def clear(conn):
    """Remove the approval with every challenge, session and receipt that belonged to it."""
    clear_enrollment(conn)
    for table in (_GRANT, *_CREDENTIALS):
        conn.execute(f"DELETE FROM {table}")


class RetiredWorkspaceConnector:
    def __init__(self, access):
        self.access = access

    def status(self):
        with self.access._connection() as conn:
            return stored(conn) if present(conn) else None

    def revoke(self, expected: StoredApproval):
        """Clear exactly the approval the person was shown."""
        with self.access._connection(write=True) as conn:
            if type(expected) is not StoredApproval or not present(conn) or stored(conn) != expected:
                raise AccessDenied("connected_connector_denied")
            clear(conn)
