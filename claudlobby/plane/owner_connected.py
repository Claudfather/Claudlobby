"""Purpose-separated connected reads, sharing the canonical owner transaction.

Only trusted callers supply fresh native principals and verified session
attestations. These objects are not proofs by construction. Action admission
requires existing explicit local grants; no grants, cookie sessions, network
or automatic schema initialization are created here.
"""
from dataclasses import asdict, dataclass, field
import json
import math
import secrets

from .owner_access import ACTION_DENIALS, AccessDenied, AccessUnavailable, OwnerGrant, SESSION_SECONDS, MAX_SESSIONS, MAX_PENDING, _canonical_uid, _digest
from .owner_workspace import WorkspaceBinding
from .session_assertion import ExpectedSessionAssertion, SessionAttestation
from .workspace_assertion import LEEWAY_SECONDS, _canonical_32_bytes

CHALLENGE_SECONDS = 120
# Renewals stop this long after the sign-in; then the website signs for the person again.
SESSION_LIMIT_SECONDS = 30 * 24 * 60 * 60
# A session for a connection over the website's page (a lent one) is over this long after its sign-in, renewals
# included. It is kept under its digest with this in front, and so is the challenge that asked for one: a version
# that doesn't know the kind finds neither.
LENT_LIMIT_SECONDS = 12 * 60 * 60
_LENT = "lent:"
#: What a lent session may do to a team, where the person allowed it there.
LENT_ACTIONS = frozenset({"message", "answer"})
_SCHEMA = (
    "CREATE TABLE connected_metadata(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)",
    "INSERT INTO connected_metadata VALUES(1,1)",
    """CREATE TABLE connected_challenges(digest TEXT PRIMARY KEY,owner_revision INTEGER NOT NULL,
       binding_revision INTEGER NOT NULL,binding_generation TEXT NOT NULL,
       binding_snapshot TEXT NOT NULL,created_at REAL NOT NULL,expires_at REAL NOT NULL)""",
    """CREATE TABLE connected_sessions(digest TEXT PRIMARY KEY,owner_revision INTEGER NOT NULL,
       binding_revision INTEGER NOT NULL,binding_generation TEXT NOT NULL,
       binding_snapshot TEXT NOT NULL,created_at REAL NOT NULL,expires_at REAL NOT NULL)""",
)


@dataclass(frozen=True)
class ConnectedChallenge:
    expected: ExpectedSessionAssertion = field(repr=False)
    owner_revision: int
    created_at: float
    expires_at: float
    lent: bool = False


@dataclass(frozen=True)
class ConnectedAdmission:
    owner: OwnerGrant
    binding: WorkspaceBinding
    created_at: float
    expires_at: float
    lent: bool = False


@dataclass(frozen=True)
class ConnectedSession:
    token: str = field(repr=False)
    admission: ConnectedAdmission


def _times(row, lifetime, renewed_for=0):
    """A row's start and end. Renewing a session moves its end and keeps its start, the sign-in."""
    start, end = row["created_at"], row["expires_at"]
    if (not all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in (start, end))
            or not lifetime <= end - start <= lifetime + renewed_for):
        raise AccessUnavailable()
    return start, end


def _key(token, lent):
    return (_LENT if lent else "") + _digest(token)


def _kept(conn, table, token):
    """A token's row, of either kind, and whether it is a lent one's."""
    row = conn.execute(f"SELECT * FROM {table} WHERE digest IN (?,?)", (_key(token, False), _key(token, True))).fetchone()
    if row is None:
        raise AccessDenied("connected_session_denied")
    return row, row["digest"] == _key(token, True)


def _renewable(lent):
    """How long after the sign-in a session may still be renewed."""
    return LENT_LIMIT_SECONDS - SESSION_SECONDS if lent else SESSION_LIMIT_SECONDS


class OwnerConnected:
    def __init__(self, access):
        self.access, self.workspace = access, access.workspace()

    @staticmethod
    def _schema(conn):
        rows = conn.execute("SELECT singleton,version FROM connected_metadata").fetchall()
        if len(rows) != 1 or tuple(rows[0]) != (1, 1):
            raise AccessUnavailable()
        for table in ("connected_challenges", "connected_sessions"):
            conn.execute(f"SELECT digest,owner_revision,binding_revision,binding_generation,binding_snapshot,created_at,expires_at FROM {table} LIMIT 0")

    def preparation_state(self):
        """Read optional preparation only; partial schemas refuse without repair."""
        with self.access._connection() as conn:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
            workspace = bool(names & {"workspace_metadata", "workspace_challenges", "workspace_bindings"})
            connected = bool(names & {"connected_metadata", "connected_challenges", "connected_sessions"})
            if workspace:
                self.workspace._schema(conn)
            if connected:
                self._schema(conn)
                self.workspace._schema(conn)
            return "ready" if workspace and connected else "absent"

    def initialize(self, *, expected_owner, prepare_workspace=False):
        with self.access._connection(write=True) as conn:
            self.access._expected_owner(conn, expected_owner)
            if prepare_workspace:
                self.workspace._initialize(conn, expected_owner=expected_owner)
            self.workspace._schema(conn)
            self.workspace._owner(conn, expected_owner.principal)
            self._prepare(conn)

    def _prepare(self, conn):
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not names & {"connected_metadata", "connected_challenges", "connected_sessions"}:
            for statement in _SCHEMA:
                conn.execute(statement)
        self._schema(conn)  # partial/unsupported schema refuses, never repairs

    def _context(self, conn, principal):
        self._schema(conn)
        binding = self.workspace._active_binding(conn, principal)
        return binding.owner, binding

    def active_binding(self, principal):
        with self.access._connection() as conn:
            return self._context(conn, principal)[1]

    def _now(self):
        now = self.access._now()
        if now < 0:
            raise AccessUnavailable()
        return now

    @staticmethod
    def _matches(row, owner, binding):
        return (row["owner_revision"] == owner.revision and row["binding_revision"] == binding.revision
                and row["binding_generation"] == binding.generation
                and row["binding_snapshot"] == OwnerConnected._snapshot(binding))

    def standing(self, conn):
        """The owner's revision and the link's snapshot that stand now, in the caller's transaction;
        ``setup_denied`` without both. A card counts only while they are the ones it was made under."""
        owner = self.access._grant(conn)
        if owner is None or not owner.active:
            raise AccessDenied("setup_denied")
        self.workspace._schema(conn)
        binding = self.workspace._binding(conn)
        if self.workspace._state(binding, owner) != "active":
            raise AccessDenied("setup_denied")
        return owner.revision, self._snapshot(binding)

    @staticmethod
    def _snapshot(binding):
        return json.dumps(asdict(binding), sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    @staticmethod
    def _expected(nonce, binding):
        return ExpectedSessionAssertion(binding.issuer, binding.subject, binding.workspace_id,
            binding.owner.host_uid, nonce, binding.operational_origin, binding.revision, binding.generation)

    @staticmethod
    def _cleanup(conn, table, now, lifetime, owner, binding):
        conn.execute(f"DELETE FROM {table} WHERE expires_at<=? OR expires_at>? OR owner_revision!=? "
                     "OR binding_revision!=? OR binding_generation!=? OR binding_snapshot!=?",
                     (now, now + lifetime, owner.revision, binding.revision, binding.generation, OwnerConnected._snapshot(binding)))

    def begin(self, principal, *, lent=False):
        """A challenge for one session, of the kind it names: ``issue`` gives it no other."""
        with self.access._connection(write=True) as conn:
            owner, binding = self._context(conn, principal)
            now = self._now()
            self._cleanup(conn, "connected_challenges", now, CHALLENGE_SECONDS, owner, binding)
            # A new ask replaces the oldest one still waiting.
            conn.execute("DELETE FROM connected_challenges WHERE digest IN (SELECT digest FROM connected_challenges "
                         "ORDER BY created_at DESC,rowid DESC LIMIT -1 OFFSET ?)", (MAX_PENDING - 1,))
            nonce = secrets.token_urlsafe(32)
            expires = now + CHALLENGE_SECONDS
            conn.execute("INSERT INTO connected_challenges VALUES(?,?,?,?,?,?,?)",
                         (_key(nonce, lent), owner.revision, binding.revision, binding.generation, self._snapshot(binding), now, expires))
            return ConnectedChallenge(self._expected(nonce, binding), owner.revision, now, expires, lent)

    def _challenge(self, conn, nonce, principal):
        if not _canonical_32_bytes(nonce):
            raise AccessDenied("connected_session_denied")
        owner, binding = self._context(conn, principal)
        row, lent = _kept(conn, "connected_challenges", nonce)
        start, end = _times(row, CHALLENGE_SECONDS)
        if not self._matches(row, owner, binding) or not start <= self._now() < end:
            raise AccessDenied("connected_session_denied")
        return ConnectedChallenge(self._expected(nonce, binding), owner.revision, start, end, lent), owner, binding

    def expected(self, nonce, principal):
        with self.access._connection() as conn:
            return self._challenge(conn, nonce, principal)[0].expected

    def admit_challenge(self, challenge, principal):
        if type(challenge) is not ConnectedChallenge:
            raise AccessDenied("connected_session_denied")
        with self.access._connection() as conn:
            if self._challenge(conn, challenge.expected.nonce, principal)[0] != challenge:
                raise AccessDenied("connected_session_denied")

    def _issue(self, conn, owner, binding, now, valid_from, valid_until, *, lent, signed_in=None):
        self._cleanup(conn, "connected_sessions", now, SESSION_SECONDS, owner, binding)
        if conn.execute("SELECT count(*) FROM connected_sessions").fetchone()[0] >= MAX_SESSIONS:
            raise AccessUnavailable()
        now = self._now()  # final write sample, after cleanup/capacity work
        if not valid_from <= now < valid_until:
            raise AccessDenied("connected_session_denied")
        token = secrets.token_urlsafe(32)
        start, end = now if signed_in is None else signed_in, now + SESSION_SECONDS
        conn.execute("INSERT INTO connected_sessions VALUES(?,?,?,?,?,?,?)",
                     (_key(token, lent), owner.revision, binding.revision, binding.generation, self._snapshot(binding), start, end))
        return ConnectedSession(token, ConnectedAdmission(owner, binding, start, end, lent))

    def issue(self, attestation, principal):
        if type(attestation) is not SessionAttestation:
            raise AccessDenied("connected_session_denied")
        with self.access._connection(write=True) as conn:
            challenge, owner, binding = self._challenge(conn, attestation.expected.nonce, principal)
            now = self._now()
            if (challenge.expected != attestation.expected or attestation.lent is not challenge.lent
                    or type(attestation.issued_at) is not int or type(attestation.expires_at) is not int
                    or not 0 < attestation.expires_at - attestation.issued_at <= CHALLENGE_SECONDS):
                raise AccessDenied("connected_session_denied")
            # The website's clock may be a little ahead, as for its signature. Neither the request's end nor the
            # note's is stretched.
            valid_from = max(challenge.created_at, attestation.issued_at - LEEWAY_SECONDS)
            valid_until = min(challenge.expires_at, attestation.expires_at)
            if not valid_from <= now < valid_until:
                raise AccessDenied("connected_session_denied")
            session = self._issue(conn, owner, binding, now, valid_from, valid_until, lent=challenge.lent)
            conn.execute("DELETE FROM connected_challenges WHERE digest=?", (_key(challenge.expected.nonce, challenge.lent),))
            return session

    def _admit(self, conn, token, principal, host_uid, operational_origin, *, lent=False):
        """``lent``: this use is open to a lent session too. Without it such a session is refused, so whatever
        doesn't say so, setup among it, stays closed to one."""
        if not _canonical_32_bytes(token):
            raise AccessDenied("connected_session_denied")
        owner, binding = self._context(conn, principal)
        row, is_lent = _kept(conn, "connected_sessions", token)
        if is_lent and not lent:
            raise AccessDenied("connected_session_denied")
        start, end = _times(row, SESSION_SECONDS, _renewable(is_lent))
        now = self._now()
        if (not self._matches(row, owner, binding) or not start <= now < end <= now + SESSION_SECONDS
                or host_uid != owner.host_uid or operational_origin != binding.operational_origin):
            raise AccessDenied("connected_session_denied")
        return ConnectedAdmission(owner, binding, start, end, is_lent)

    def authorize(self, token, principal, *, host_uid, operational_origin, lent=False):
        with self.access._connection() as conn:
            return self._admit(conn, token, principal, host_uid, operational_origin, lent=lent)

    def authorize_action(self, kind, token, principal, *, host_uid, fleet_uid, operational_origin):
        """Connected session AND explicit local grant in one read snapshot.

        Fixed kinds only. This never grants, registers, or issues a session.
        Grants remain native-principal/fleet specific, not workspace specific.
        """
        if kind not in ACTION_DENIALS:
            raise AccessDenied("unsupported_owner_action")
        fleet_uid = _canonical_uid(fleet_uid, "fleet", action=kind)
        with self.access._connection() as conn:
            admission = self._admit(conn, token, principal, host_uid, operational_origin, lent=kind in LENT_ACTIONS)
            grant = self.access._action_grant(conn, admission.owner, fleet_uid, kind)
            return admission, grant

    def renew(self, token, principal, *, host_uid, operational_origin):
        with self.access._connection(write=True) as conn:
            admission = self._admit(conn, token, principal, host_uid, operational_origin, lent=True)
            until = min(admission.expires_at, admission.created_at + _renewable(admission.lent))
            conn.execute("DELETE FROM connected_sessions WHERE digest=?", (_key(token, admission.lent),))
            return self._issue(conn, admission.owner, admission.binding, self._now(),
                               admission.expires_at - SESSION_SECONDS, until, lent=admission.lent, signed_in=admission.created_at)

    def end(self, token, principal, *, host_uid, operational_origin):
        with self.access._connection(write=True) as conn:
            admission = self._admit(conn, token, principal, host_uid, operational_origin, lent=True)
            conn.execute("DELETE FROM connected_sessions WHERE digest=?", (_key(token, admission.lent),))
