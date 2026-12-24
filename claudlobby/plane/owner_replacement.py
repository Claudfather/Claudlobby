"""Replace this computer's owner connection in one write, or end it.

A connection is the pairing (whose Tailscale account), the website link under it, and what hangs on
them: sessions, waiting requests and each team's action grants. A computer that was connected before
still has an old one, perhaps for another person. ``open`` lets exactly one next owner ask for a link
beside it for a short time; ``replace`` ends the old connection and starts the new one in a single
write, after the local yes. Until that write the old one works, and a request that ends or is never
approved changes nothing.

As in ``owner_access``, nothing here checks who calls it: a local operator's command does, and it
passes an owner that Tailscale named. Asking for a link gives no read and no action.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
import math
from uuid import uuid4

from .owner_access import (ACTION_TABLES, AccessDenied, AccessUnavailable, OwnerAccess, OwnerGrant,
                           PrincipalRef)
from .owner_workspace import WorkspaceBinding, WorkspaceProposal, native_owner
from .workspace_assertion import _canonical_uuid, _origin

#: How long a next owner may ask before the local command has to open again.
OPEN_SECONDS = 900
REPLACEMENT = "connection_replacement"
_SCHEMA = f"""CREATE TABLE IF NOT EXISTS {REPLACEMENT}(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    generation TEXT NOT NULL, owner_revision INTEGER NOT NULL, binding_revision INTEGER NOT NULL,
    namespace TEXT NOT NULL, subject TEXT NOT NULL, issuer TEXT NOT NULL, operational_origin TEXT NOT NULL,
    created_at REAL NOT NULL, expires_at REAL NOT NULL)"""
#: What waits for a yes to a pairing or a link, and the replacement that let it in.
REQUESTS = ("challenges", "workspace_challenges", REPLACEMENT)
# ``team_plans`` are cards for a team start that nobody said yes to yet. ``setup_grant`` and ``setup_link``, the
# approvals of a guided setup and of a Claude sign-in, stay as history: each names the exact link it was given
# under, and stops standing with it.
_ENDS_WITH_A_CONNECTION = (*REQUESTS, "sessions", "connected_challenges", "connected_sessions", "team_plans",
                           *ACTION_TABLES)


@dataclass(frozen=True)
class Connection:
    """What is stored now, for a person to read before it ends. Either part may be missing or ended."""

    owner: OwnerGrant | None
    binding: WorkspaceBinding | None

    @property
    def works(self) -> bool:
        """Whether the paired person's website account can ask this computer for a session."""
        owner, link = self.owner, self.binding
        return owner is not None and owner.active and link is not None and link.active and link.owner == owner


@dataclass(frozen=True)
class Replacement:
    """One open replacement. ``owner`` is the pairing as it will be, so it isn't active yet."""

    generation: str
    owner: OwnerGrant
    issuer: str
    operational_origin: str
    previous: Connection
    created_at: float
    expires_at: float


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _stored(access, conn):
    workspace = access.workspace()
    binding = None
    if "workspace_metadata" in _tables(conn):
        workspace._schema(conn)
        binding = workspace._binding(conn)
    return Connection(access._grant(conn), binding)


def _revisions(connection):
    owner, binding = connection.owner, connection.binding
    return (owner.revision if owner else 0), (binding.revision if binding else 0)


def open_replacement(access: OwnerAccess, conn) -> Replacement | None:
    """The replacement that is open now, in the caller's transaction. One that ran out is none, and
    so is one for a connection that has changed since."""
    if REPLACEMENT not in _tables(conn):
        return None
    row = conn.execute(f"SELECT * FROM {REPLACEMENT}").fetchone()
    if row is None:
        return None
    start, end = row["created_at"], row["expires_at"]
    if (not all(isinstance(value, (int, float)) and math.isfinite(value) for value in (start, end))
            or not 0 <= start < end <= start + OPEN_SECONDS or not _canonical_uuid(row["generation"])
            or not _origin(row["issuer"], False) or not _origin(row["operational_origin"], False)):
        raise AccessUnavailable()
    previous = _stored(access, conn)
    if (row["owner_revision"], row["binding_revision"]) != _revisions(previous) or not start <= access._now() < end:
        return None
    host_uid = conn.execute("SELECT host_uid FROM metadata").fetchone()[0]
    owner = OwnerGrant(host_uid, native_owner(PrincipalRef(row["namespace"], row["subject"])),
                       row["owner_revision"] + 1, False)
    return Replacement(row["generation"], owner, row["issuer"], row["operational_origin"], previous, start, end)


def clear(conn, tables):
    """Empty those of ``tables`` that this computer has, in the caller's transaction."""
    for name in _tables(conn).intersection(tables):
        conn.execute(f"DELETE FROM {name}")


class OwnerReplacement:
    """Shares ``OwnerAccess``'s private file and transactions, where every part of a connection is kept."""

    def __init__(self, access: OwnerAccess):
        self.access = access

    def connection(self) -> Connection:
        with self.access._connection() as conn:
            return _stored(self.access, conn)

    def prepare(self, *, expected: Connection) -> None:
        """What the owner service needs before it can start for a website: empty storage for links and sessions.
        No request is let in and nothing that is stored changes."""
        with self.access._connection(write=True) as conn:
            self._expected(conn, expected)
            self._prepare(conn)

    def _prepare(self, conn):
        self.access.workspace()._prepare(conn)
        self.access.connected()._prepare(conn)

    def _expected(self, conn, expected):
        if type(expected) is not Connection or _stored(self.access, conn) != expected:
            raise AccessDenied("connection_changed")

    def open(self, person: PrincipalRef, *, issuer: str, operational_origin: str,
             expected: Connection) -> Replacement:
        """Let ``person``, whom Tailscale names as this computer's owner, ask for a link beside
        ``expected``, the connection that the local person was shown. A request from before counts no
        more, and opening again ends the one that was open."""
        if not _origin(issuer, False) or not _origin(operational_origin, False):
            raise AccessDenied("invalid_workspace_configuration")
        with self.access._connection(write=True) as conn:
            self._expected(conn, expected)
            self._prepare(conn)
            conn.execute(_SCHEMA)
            clear(conn, REQUESTS)
            now = self.access._now()
            conn.execute(f"INSERT INTO {REPLACEMENT} VALUES(1,?,?,?,?,?,?,?,?,?)",
                         (str(uuid4()), *_revisions(expected), person.namespace, person.subject,
                          issuer, operational_origin, now, now + OPEN_SECONDS))
            opened = open_replacement(self.access, conn)  # as every request reads it, so the person is checked too
            if opened is None:
                raise AccessUnavailable()
            return opened

    def close(self, opened: Replacement) -> None:
        """Without a yes: the old connection stays as it was. Another one, opened since, stays open."""
        with self.access._connection(write=True) as conn:
            row = conn.execute(f"SELECT generation FROM {REPLACEMENT}").fetchone()
            if row is not None and row["generation"] == opened.generation:
                clear(conn, ("workspace_challenges", REPLACEMENT))

    def replace(self, opened: Replacement, *, expected_proposal: WorkspaceProposal) -> Connection:
        """After the local yes to exactly ``expected_proposal``. The old pairing, link, sessions,
        waiting requests and action grants end, and the new pairing and link stand, or none of it."""
        if type(expected_proposal) is not WorkspaceProposal:
            raise AccessDenied("workspace_proposal_changed")
        workspace = self.access.workspace()
        with self.access._connection(write=True) as conn:
            current = open_replacement(self.access, conn)
            if current is None or current != opened:
                raise AccessDenied("workspace_replacement_changed")
            if workspace._proposal(conn, expected_proposal.digest, nonce=expected_proposal.nonce) != expected_proposal:
                raise AccessDenied("workspace_proposal_changed")
            clear(conn, _ENDS_WITH_A_CONNECTION)
            self.access._add_grant(conn, current.owner.revision, current.owner.principal, active=True)
            binding = workspace._bind(conn, expected_proposal)
            started = Connection(self.access._grant(conn), binding)
            if started.owner != dataclasses.replace(current.owner, active=True) or binding.owner != started.owner:
                raise AccessUnavailable()
            return started

    def end(self, *, expected: Connection) -> Connection:
        """End ``expected`` and start nothing. History stays, and so do the teams. Ending what has
        ended already only drops requests that still wait."""
        with self.access._connection(write=True) as conn:
            self._expected(conn, expected)
            clear(conn, _ENDS_WITH_A_CONNECTION)
            if expected.binding is not None and expected.binding.active:
                self.access.workspace()._unbind(conn, expected.binding)
            if expected.owner is not None and expected.owner.active:
                self.access._add_grant(conn, expected.owner.revision + 1, expected.owner.principal, active=False)
            return _stored(self.access, conn)
