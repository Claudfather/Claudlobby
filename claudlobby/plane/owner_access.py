"""Host-owned pairing, and the grants a paired owner holds.

This is a policy/state primitive, NOT an identity verifier. A trusted ingress
must establish a human PrincipalRef; the host owner CLI separately authorizes
local pairing/revocation. Neither is supplied by this module. Sessions belong to
``connected()``. See the owner access foundation section of
documentation/architecture/observable-plane.md.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
import time
from typing import Callable, Iterator

from .ids import ID_PATTERNS, read_host_uid

PAIRING_SECONDS = 300
SESSION_SECONDS = 900
MAX_PENDING = 32
MAX_PENDING_PER_PRINCIPAL = 4
MAX_SESSIONS = 32
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_HUMAN_ALIAS = re.compile(r"human:[^\s:/]+")
_GENERATION = re.compile(r"(?:legacy_)?[0-9a-f]{64}")
# Nothing reads ``sessions`` or adds a row: a connected session lives in ``connected_sessions``. The
# table is part of version 1, whose shape every release checks and whose rows revocation clears.
_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE metadata (singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                       version INTEGER NOT NULL, host_uid TEXT NOT NULL);
CREATE TABLE grants (revision INTEGER PRIMARY KEY, namespace TEXT NOT NULL,
                     subject TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0, 1)),
                     changed_at REAL NOT NULL);
CREATE TABLE challenges (digest TEXT PRIMARY KEY, namespace TEXT NOT NULL,
                         subject TEXT NOT NULL, revision INTEGER NOT NULL,
                         created_at REAL NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE sessions (digest TEXT PRIMARY KEY, revision INTEGER NOT NULL REFERENCES grants,
                       created_at REAL NOT NULL, expires_at REAL NOT NULL);
"""
_MESSAGE_GRANTS_SCHEMA = """
CREATE TABLE message_grants (
    owner_revision INTEGER NOT NULL REFERENCES grants(revision),
    fleet_uid TEXT NOT NULL,
    actor_uid TEXT NOT NULL,
    actor_alias TEXT NOT NULL,
    generation TEXT NOT NULL,
    PRIMARY KEY (owner_revision, fleet_uid)
)"""


class AccessDenied(ValueError):
    """A policy refusal. Codes contain no credentials or caller identifiers."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class SaidRefusal(AccessDenied):
    """A refusal whose code the admitted person may be told, since it says what they can do about it."""


class AccessUnavailable(RuntimeError):
    """Missing, incompatible or unreadable authority is never permission."""


#: How long after a card-approved Launch's healthy DONE its finish counts as due though it has not
#: started (``OwnerAccess.messages_pending``). The computer's own finish starts as soon as the Launch is
#: DONE and ends within ``UNATTENDED_FINISH_DEADLINE_S``; past this, a finish that never started is
#: not "not yet", and the missing grant is refused as before.
MESSAGES_DUE_SECONDS = 15 * 60


class AccessPending(AccessDenied):
    """A refusal that is expected to lift by itself: a card-approved Launch's finish has not yet written
    this team's message grant (``OwnerAccess.messages_pending``). Still a refusal everywhere that does
    not name it, so any handler that predates it fails closed; the action carriers answer it as
    ``{"state": "pending", "code": "messages_pending"}`` with status 409."""

    def __init__(self):
        super().__init__("messages_pending")


@dataclass(frozen=True)
class PrincipalRef:
    """Namespaced identity supplied by a verifier, never by browser claims.

    Constructing this value does not verify it. Namespace/subject mechanics
    for Tailscale remain an adapter contract; login/email equality is not one.
    """

    namespace: str
    subject: str

    def __post_init__(self):
        for value in (self.namespace, self.subject):
            if (not isinstance(value, str) or not 1 <= len(value) <= 256
                    or value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value)):
                raise ValueError("principal reference must be nonempty bounded text")


@dataclass(frozen=True)
class VerifiedReader:
    """A verified principal and its session, supplied out of band by ingress.

    Construction does not verify identity. No header, cookie, query string or
    website account identifier is interpreted as authority by this module.
    """

    principal: PrincipalRef
    token: str = field(repr=False)



@dataclass(frozen=True)
class PairingChallenge:
    token: str = field(repr=False)
    principal: PrincipalRef
    expires_at: float


@dataclass(frozen=True)
class OwnerGrant:
    host_uid: str
    principal: PrincipalRef
    revision: int
    active: bool


@dataclass(frozen=True)
class FleetActionGrant:
    """One locally approved actor, fleet and generation under a paired owner."""

    owner: OwnerGrant
    fleet_uid: str
    actor_uid: str
    actor_alias: str
    generation: str


@dataclass(frozen=True)
class OwnerMessageGrant(FleetActionGrant):
    """Ordinary messages."""


@dataclass(frozen=True)
class OwnerNudgeGrant(FleetActionGrant):
    """Task nudges."""


@dataclass(frozen=True)
class OwnerFeedbackGrant(FleetActionGrant):
    """Task comments."""


@dataclass(frozen=True)
class OwnerAnswerGrant(FleetActionGrant):
    """Answers to the questions that bots ask a person."""


@dataclass(frozen=True)
class OwnerPermissionGrant(FleetActionGrant):
    """Task permission decisions."""


@dataclass(frozen=True)
class OwnerMissionGrant(FleetActionGrant):
    """Existing grants authorize only the engineer until explicitly broadened."""

    all_missions: bool = False


@dataclass(frozen=True)
class OwnerMergeGrant(FleetActionGrant):
    """Merges into the team's own projects without asking, once another bot has checked the change."""


# Fixed internal namespaces. No request or caller chooses a table or grant type.
_ACTION_GRANTS = {"message": ("message_grants", OwnerMessageGrant),
                  "nudge": ("nudge_grants", OwnerNudgeGrant),
                  "feedback": ("feedback_grants", OwnerFeedbackGrant),
                  "answer": ("answer_grants", OwnerAnswerGrant),
                  "permission": ("permission_grants", OwnerPermissionGrant),
                  "mission": ("mission_grants", OwnerMissionGrant),
                  "merge": ("merge_grants", OwnerMergeGrant)}
ACTION_TABLES = tuple(table for table, _ in _ACTION_GRANTS.values())
ACTION_DENIALS = {"message": "messages_not_allowed", "nudge": "nudges_not_allowed",
                  "feedback": "feedback_not_allowed", "answer": "answers_not_allowed",
                  "permission": "permissions_not_allowed", "mission": "mission_not_allowed",
                  "merge": "checked_merges_not_allowed"}


@dataclass(frozen=True)
class OwnerLocalStatus:
    owner: OwnerGrant | None
    message_grants: tuple[OwnerMessageGrant, ...]
    nudge_grants: tuple[OwnerNudgeGrant, ...]
    feedback_grants: tuple[OwnerFeedbackGrant, ...]
    permission_grants: tuple[OwnerPermissionGrant, ...]
    mission_grants: tuple[OwnerMissionGrant, ...] = ()
    answer_grants: tuple[OwnerAnswerGrant, ...] = ()
    merge_grants: tuple[OwnerMergeGrant, ...] = ()


def _digest(token: str) -> str:
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise AccessDenied("invalid_credential")
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _canonical_uid(value: str, kind: str, *, action: str) -> str:
    if not isinstance(value, str) or re.fullmatch(ID_PATTERNS[kind], value) is None:
        raise AccessDenied(f"invalid_{action}_binding")
    return value


def _human_alias(value: str, *, action: str) -> str:
    if not isinstance(value, str) or _HUMAN_ALIAS.fullmatch(value) is None:
        raise AccessDenied(f"invalid_{action}_binding")
    return value


class OwnerAccess:
    """Explicit, host-scoped state, separate from the append-only Plane ledger.

    Pairing names the one owner. Each action needs its own explicit local grant
    under that pairing; a message grant confers no nudge, comment, answer, permission or
    mission authority. ``connected()`` admits a session and its grants on every
    request; never cache its result. This class performs no delivery. The optional
    ``workspace()`` door binds local workspace metadata but issues no session.
    Same-UID processes/root can alter its files and are outside this boundary.
    """

    def __init__(self, root: Path, *, clock: Callable[[], float] = time.time):
        self.root = Path(root).absolute()
        self.path = self.root / "state/plane/owner-access.db"
        self._clock = clock

    @classmethod
    def initialize(cls, root: Path, *, clock: Callable[[], float] = time.time,
                   before_first_fleet: bool = False) -> OwnerAccess:
        """Explicit preparation only; never invoked by a read or runtime startup.

        Requires the existing installation identity. Existing authority is
        validated, never reinitialized, migrated, or rebound here.
        """
        store = cls(root, clock=clock)
        try:
            host_uid = read_host_uid(store.root / "state")
            if store.path.parent.is_symlink():
                raise ValueError("redirected authority directory")
            store.path.parent.mkdir(mode=0o700, exist_ok=True)
            if stat.S_IMODE(store.path.parent.stat().st_mode) != 0o700:
                raise ValueError("authority directory must be private")
            if not os.path.lexists(store.path):
                fd, name = tempfile.mkstemp(prefix=".owner-access-", dir=store.path.parent)
                os.close(fd)
                temporary = Path(name)
                try:
                    conn = sqlite3.connect(temporary, isolation_level=None)
                    try:
                        conn.execute("PRAGMA synchronous = FULL")
                        conn.executescript(_SCHEMA)
                        conn.execute("INSERT INTO metadata VALUES (1, 1, ?)", (host_uid,))
                        if before_first_fleet:
                            store._prepare_first_fleet(conn, host_uid)
                        conn.commit()
                    finally:
                        conn.close()
                    # Publish complete bytes only; a competing initializer wins
                    # without losing its grants. A crash can leave private temp
                    # litter, never an incomplete authority at the final path.
                    try:
                        os.link(temporary, store.path)
                    except FileExistsError:
                        pass
                finally:
                    temporary.unlink()
            with store._connection() as conn:
                if before_first_fleet:
                    store._first_fleet_preparation(conn)
            # The plane directory's entry lives in state. Sync it even when
            # another initializer created it, before acknowledging the store.
            for path in (store.path.parent.parent, store.path.parent):
                directory = os.open(path, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise AccessUnavailable("owner authority could not be initialized") from exc
        return store

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = None
        try:
            host_uid = read_host_uid(self.root / "state")
            info = self.path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or self.path.parent.is_symlink()
                    or stat.S_IMODE(self.path.parent.stat().st_mode) != 0o700):
                raise AccessUnavailable("owner authority must be private regular storage")
            mode = "rw" if write else "ro"
            conn = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True,
                                   isolation_level=None, timeout=5)
            conn.row_factory = sqlite3.Row
            if write:
                conn.execute("PRAGMA foreign_keys = ON")
                # Unlike FULL, EXTRA also syncs the folder once the rollback journal is gone, so a restart
                # right after a revoke or a replacement was reported doesn't undo it.
                conn.execute("PRAGMA synchronous = EXTRA")
            else:
                conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                metadata = conn.execute("SELECT * FROM metadata").fetchall()
            except sqlite3.OperationalError as exc:
                if "readonly" not in str(exc):  # its error code has a name only from Python 3.11
                    raise
                self._undo_cut_off_write()
                metadata = conn.execute("SELECT * FROM metadata").fetchall()
            if (len(metadata) != 1 or metadata[0]["version"] != 1
                    or metadata[0]["host_uid"] != host_uid):
                raise AccessUnavailable("owner authority version or installation mismatch")
            yield conn
            if write:
                conn.commit()
        except AccessDenied:
            raise
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise AccessUnavailable("owner authority is unavailable") from exc
        finally:
            if conn is not None:
                conn.close()  # uncommitted changes roll back, including policy refusals

    def _undo_cut_off_write(self) -> None:
        """A kill or a power loss during a write leaves half of it in the file and the way back beside it.
        SQLite goes back at the next open that may write, so without this every read would refuse until then."""
        conn = sqlite3.connect(f"{self.path.as_uri()}?mode=rw", uri=True, isolation_level=None, timeout=5)
        try:
            conn.execute("SELECT 1 FROM metadata").fetchone()
        finally:
            conn.close()

    def prepare_first_fleet(self) -> None:
        """Explicit local preparation only, after sealed-release/fresh-host checks."""
        with self._connection(write=True) as conn:
            self._prepare_first_fleet(conn, read_host_uid(self.root / "state"))
            self._first_fleet_preparation(conn)

    @staticmethod
    def _prepare_first_fleet(conn, host_uid):
        conn.execute("CREATE TABLE IF NOT EXISTS first_fleet_preparation ("
                     "singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL, "
                     "host_uid TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN(0,1)))")
        conn.execute("INSERT OR IGNORE INTO first_fleet_preparation VALUES (1,1,?,1)", (host_uid,))

    def _first_fleet_preparation(self, conn, *, allow_retired=False):
        rows = conn.execute("SELECT singleton,version,host_uid,active FROM first_fleet_preparation").fetchall()
        if (len(rows) != 1 or tuple(rows[0])[:3] != (1, 1, read_host_uid(self.root / "state"))
                or rows[0]["active"] not in (0, 1) or not allow_retired and rows[0]["active"] != 1):
            raise AccessUnavailable("fresh owner preparation is unavailable")

    def first_fleet_pending(self) -> bool:
        with self._connection() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='first_fleet_preparation'").fetchone():
                return False  # Ordinary authority never requested optional preparation.
            self._first_fleet_preparation(conn, allow_retired=True)
            return bool(conn.execute("SELECT active FROM first_fleet_preparation").fetchone()[0])

    def retire_first_fleet(self) -> None:
        """After bootstrap binds its new recorder; idempotent on resumed bootstrap."""
        with self._connection(write=True) as conn:
            self._first_fleet_preparation(conn, allow_retired=True)
            conn.execute("UPDATE first_fleet_preparation SET active=0 WHERE singleton=1")

    def validate_storage(self, *, allow_retired_first_fleet: bool = False) -> None:
        """Read-only validation for preserving authority during first activation."""
        with self._connection() as conn:
            if conn.execute("PRAGMA quick_check").fetchall()[0][0] != "ok":
                raise AccessUnavailable("owner authority is unavailable")
            conn.execute("SELECT revision,namespace,subject,active,changed_at FROM grants LIMIT 0")
            conn.execute("SELECT digest,namespace,subject,revision,created_at,expires_at FROM challenges LIMIT 0")
            conn.execute("SELECT digest,revision,created_at,expires_at FROM sessions LIMIT 0")
            self._grant(conn)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables & {"workspace_metadata", "workspace_challenges", "workspace_bindings"}:
                self.workspace()._schema(conn)
                self.workspace()._binding(conn)
            if tables & {"connected_metadata", "connected_challenges", "connected_sessions"}:
                self.connected()._schema(conn)
            self._first_fleet_preparation(conn, allow_retired=allow_retired_first_fleet)

    def workspace(self):
        """Optional local workspace authority, sharing this store's transactions."""
        from .owner_workspace import OwnerWorkspace
        return OwnerWorkspace(self)

    def connected(self):
        """Optional connected credentials and explicit-grant admission; never initialize on access."""
        from .owner_connected import OwnerConnected
        return OwnerConnected(self)

    def replacement(self):
        """Replace or end the whole connection in one write; nothing is open until a local command opens it."""
        from .owner_replacement import OwnerReplacement
        return OwnerReplacement(self)

    def _now(self) -> float:
        value = self._clock()
        if not math.isfinite(value):
            raise AccessUnavailable("host clock is unavailable")
        return value

    @staticmethod
    def _grant(conn: sqlite3.Connection) -> OwnerGrant | None:
        row = conn.execute("SELECT * FROM grants ORDER BY revision DESC LIMIT 1").fetchone()
        if row is None:
            return None
        host_uid = conn.execute("SELECT host_uid FROM metadata").fetchone()[0]
        return OwnerGrant(host_uid, PrincipalRef(row["namespace"], row["subject"]),
                          row["revision"], bool(row["active"]))

    @staticmethod
    def _owner(conn: sqlite3.Connection, principal: PrincipalRef) -> OwnerGrant:
        grant = OwnerAccess._grant(conn)
        if grant is None or not grant.active or grant.principal != principal:
            raise AccessDenied("owner_not_paired")
        return grant

    @staticmethod
    def _expected_owner(conn: sqlite3.Connection, expected_owner: OwnerGrant) -> OwnerGrant:
        grant = OwnerAccess._grant(conn)
        if (not isinstance(expected_owner, OwnerGrant) or grant is None
                or not grant.active or grant != expected_owner):
            raise AccessDenied("grant_changed")
        return grant

    @staticmethod
    def _own_revisions(conn: sqlite3.Connection) -> set[int]:
        """Every pairing of the current owner, this one and earlier ones; none without a current owner."""
        return {row[0] for row in conn.execute(
            "SELECT mine.revision FROM grants mine JOIN (SELECT * FROM grants ORDER BY revision DESC LIMIT 1) now "
            "ON now.active = 1 AND mine.active = 1 AND mine.namespace = now.namespace AND mine.subject = now.subject")}

    @staticmethod
    def _has_grants(conn: sqlite3.Connection, action: str) -> bool:
        table, _ = _ACTION_GRANTS[action]
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone() is not None

    @staticmethod
    def _legacy_generation(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
        # Old stores already durably bind these fields. Retain their generation
        # across the explicit local migration, without writing during reads.
        host_uid = conn.execute("SELECT host_uid FROM metadata").fetchone()[0]
        binding = [host_uid, row["owner_revision"], row["fleet_uid"],
                   row["actor_uid"], row["actor_alias"]]
        return "legacy_" + hashlib.sha256(json.dumps(binding).encode("utf-8")).hexdigest()

    @staticmethod
    def _prepare_message_grants(conn: sqlite3.Connection) -> None:
        """Upgrade only inside an explicit local grant write transaction."""
        if not OwnerAccess._has_grants(conn, "message"):
            conn.execute(_MESSAGE_GRANTS_SCHEMA)
        elif "generation" not in {row["name"] for row in conn.execute("PRAGMA table_info(message_grants)")}:
            rows = conn.execute("SELECT * FROM message_grants").fetchall()
            conn.execute("ALTER TABLE message_grants ADD COLUMN generation TEXT")
            for row in rows:
                conn.execute("UPDATE message_grants SET generation = ? "
                             "WHERE owner_revision = ? AND fleet_uid = ?",
                             (OwnerAccess._legacy_generation(conn, row),
                              row["owner_revision"], row["fleet_uid"]))

    @staticmethod
    def _prepare_grants(conn: sqlite3.Connection, action: str) -> None:
        if action == "message":
            OwnerAccess._prepare_message_grants(conn)
        elif not OwnerAccess._has_grants(conn, action):
            # New action grants start with generations; existing message rows
            # neither migrate nor confer any authority in this namespace.
            table, _ = _ACTION_GRANTS[action]
            conn.execute(_MESSAGE_GRANTS_SCHEMA.replace("message_grants", table))
        if action == "mission" and "all_missions" not in {
                row["name"] for row in conn.execute("PRAGMA table_info(mission_grants)")}:
            # Migrating the table must not broaden another fleet's existing approval.
            conn.execute("ALTER TABLE mission_grants ADD COLUMN all_missions INTEGER NOT NULL "
                         "DEFAULT 0 CHECK (all_missions IN (0, 1))")

    @staticmethod
    def _action_grant(conn: sqlite3.Connection, owner: OwnerGrant,
                      fleet_uid: str, action: str):
        table, grant_type = _ACTION_GRANTS[action]
        if not OwnerAccess._has_grants(conn, action):
            raise AccessDenied(ACTION_DENIALS[action])
        row = conn.execute(f"SELECT * FROM {table} WHERE owner_revision = ? AND fleet_uid = ?",
                           (owner.revision, fleet_uid)).fetchone()
        if row is None:
            raise AccessDenied(ACTION_DENIALS[action])
        try:
            _canonical_uid(fleet_uid, "fleet", action=action)
            actor_uid = _canonical_uid(row["actor_uid"], "actor", action=action)
            actor_alias = _human_alias(row["actor_alias"], action=action)
        except AccessDenied as exc:
            raise AccessUnavailable(f"owner {action} grant is invalid") from exc
        generation = (row["generation"] if "generation" in row.keys() else
                      OwnerAccess._legacy_generation(conn, row) if action == "message" else None)
        if not isinstance(generation, str) or not _GENERATION.fullmatch(generation):
            raise AccessUnavailable(f"owner {action} grant generation is invalid")
        if action == "mission" and "all_missions" in row.keys():
            if row["all_missions"] not in (0, 1):
                raise AccessUnavailable("owner mission grant scope is invalid")
            return OwnerMissionGrant(owner, fleet_uid, actor_uid, actor_alias, generation, bool(row["all_missions"]))
        return grant_type(owner, fleet_uid, actor_uid, actor_alias, generation)

    def current_grant(self) -> OwnerGrant | None:
        """Local inspection only. Exposing this result requires its own gate."""
        with self._connection() as conn:
            return self._grant(conn)

    def messages_pending(self, fleet: str) -> bool:
        """Read only: whether a card-approved Launch's finish is about to write or is writing this team's
        message grant, so a missing grant is "not yet" rather than a refusal.

        True only when all of these hold:
        - the retained setup approval stands (``allowed``: active, in its window, its workspace binding
          current), carries the messages mark, names this team and has a reserved Launch;
        - that Launch actually ran: the current update record is this approval's operation, names the
          reserved request and is healthy DONE;
        - its finish is live or due: either a process holds the finish's lock now and no outcome is
          recorded (no ``messages`` record, or ``in_progress``), or nothing at all is recorded yet and
          the update record was written less than ``MESSAGES_DUE_SECONDS`` ago.

        A finish that ended (allowed, kept, name taken, withdrawn, stale, failed), one that died while
        ``in_progress``, a Launch that never reached healthy DONE, a finish that never started within the
        window, or anything unreadable is False, and the caller refuses as before. Never grants or
        writes; the lock is only probed. The caller asks only after the session was admitted and the
        grant row was found missing, and reads the grant once more afterwards."""
        from ..git_update import healthy_done
        from ..commands.host_owner_setup import finish_running
        from .owner_setup import OwnerSetup, managed_setup
        try:
            setup = OwnerSetup(self)
            with self._connection() as conn:
                retained = setup._retained_state(conn)
                grant = retained.grant
                if (retained.state != "allowed" or grant is None or grant.messages is None
                        or grant.fleet != fleet or retained.launch_id is None):
                    return False
                row = conn.execute("SELECT payload FROM setup_previews WHERE generation=?",
                                   (grant.generation,)).fetchone()
                if row is None:
                    return False
                finish = json.loads(row["payload"]).get("messages")
            if finish is not None and not (isinstance(finish, dict) and finish.get("state") == "in_progress"):
                return False
            record = setup.operation(grant)
            if (record is None or record.get("request_id") != retained.launch_id
                    or not healthy_done(record)):
                return False
            if finish_running(self.root, retained.launch_id):
                return True
            if finish is not None:
                return False  # In progress with no live finish: it died.
            installation = managed_setup(self.root, grant, current=False).installation
            written = os.stat(installation.data_root / "state" / "update.json", follow_symlinks=False).st_mtime
            return -60 <= time.time() - written < MESSAGES_DUE_SECONDS
        except Exception:
            return False

    def local_action_status(self) -> OwnerLocalStatus:
        """Read retained grants together; no active config, sessions or repair."""
        with self._connection() as conn:
            owner = self._grant(conn)
            return OwnerLocalStatus(owner, *(self._retained(conn, owner, action) for action in (
                "message", "nudge", "feedback", "permission", "mission", "answer", "merge")))

    def _retained(self, conn, owner, action):
        """Every grant of one kind that this owner keeps."""
        if owner is None or not self._has_grants(conn, action):
            return ()
        table, _ = _ACTION_GRANTS[action]
        fleets = conn.execute(f"SELECT fleet_uid FROM {table} "
            "WHERE owner_revision = ? ORDER BY fleet_uid", (owner.revision,)).fetchall()
        return tuple(self._action_grant(conn, owner, row["fleet_uid"], action) for row in fleets)

    def local_status(self) -> tuple[OwnerGrant | None, tuple[OwnerMessageGrant, ...]]:
        """Compatibility read of pairing and its retained ordinary-message grants."""
        status = self.local_action_status()
        return status.owner, status.message_grants

    def begin_pairing(self, principal: PrincipalRef) -> PairingChallenge:
        """After trusted human verification, request separate local approval."""
        with self._connection(write=True) as conn:
            grant = self._grant(conn)
            if grant is not None and grant.active:
                raise AccessDenied("owner_already_paired")
            now = self._now()
            conn.execute("DELETE FROM challenges WHERE expires_at <= ? OR created_at > ?", (now, now))
            total, personal = conn.execute(
                "SELECT count(*), count(CASE WHEN namespace = ? AND subject = ? THEN 1 END) "
                "FROM challenges", (principal.namespace, principal.subject),
            ).fetchone()
            if total >= MAX_PENDING or personal >= MAX_PENDING_PER_PRINCIPAL:
                raise AccessDenied("pairing_capacity")
            token = secrets.token_urlsafe(32)
            expires = now + PAIRING_SECONDS
            conn.execute("INSERT INTO challenges VALUES (?, ?, ?, ?, ?, ?)",
                         (_digest(token), principal.namespace, principal.subject,
                          grant.revision if grant else 0, now, expires))
            return PairingChallenge(token, principal, expires)

    def _add_grant(self, conn, revision, principal, *, active):
        conn.execute("INSERT INTO grants VALUES (?, ?, ?, ?, ?)",
                     (revision, principal.namespace, principal.subject, int(active), self._now()))

    def confirm_pairing(self, token: str, *, expected_principal: PrincipalRef) -> OwnerGrant:
        """Local approval of the exact displayed challenge AND principal.

        A remote caller must never be able to invoke this method. It does
        not itself prove local console presence or distinguish same-UID bots.
        Every request from before it ends, also one for a link and one let in by a replacement.
        """
        from .owner_replacement import REQUESTS, clear
        digest = _digest(token)
        with self._connection(write=True) as conn:
            now = self._now()
            row = conn.execute("SELECT * FROM challenges WHERE digest = ?", (digest,)).fetchone()
            grant = self._grant(conn)
            revision = grant.revision if grant else 0
            if (row is None or not row["created_at"] <= now < row["expires_at"]
                    or row["revision"] != revision or (grant is not None and grant.active)
                    or PrincipalRef(row["namespace"], row["subject"]) != expected_principal):
                raise AccessDenied("pairing_unavailable")
            self._add_grant(conn, revision + 1, expected_principal, active=True)
            clear(conn, REQUESTS)
            return self._owner(conn, expected_principal)

    def inspect_pairing(self, token: str) -> PairingChallenge:
        """Local console preview only; never expose this lookup remotely.

        The subsequent confirmation rechecks expiry, revision and principal in
        its write transaction. Previewing a request does not consume or grant it.
        """
        digest = _digest(token)
        with self._connection() as conn:
            now = self._now()
            row = conn.execute("SELECT * FROM challenges WHERE digest = ?", (digest,)).fetchone()
            grant = self._grant(conn)
            revision = grant.revision if grant else 0
            if (row is None or not row["created_at"] <= now < row["expires_at"]
                    or row["revision"] != revision or (grant is not None and grant.active)):
                raise AccessDenied("pairing_unavailable")
            return PairingChallenge(token, PrincipalRef(row["namespace"], row["subject"]),
                                    row["expires_at"])

    def _allow_action(self, action, expected_owner, fleet_uid, actor_uid, actor_alias):
        with self._connection(write=True) as conn:
            return self._allow_action_in(conn, action, expected_owner, fleet_uid, actor_uid, actor_alias)

    def allow_actions(self, *, actions: tuple[str, ...], expected_owner: OwnerGrant,
                      fleet_uid: str, actor_uid: str, actor_alias: str):
        """Locally approve an explicit ordinary-action selection in one transaction.

        Matching retained grants keep their generations, including requests
        already prepared against them. Permission decisions use their own door.
        """
        if (not actions or any(action not in ("message", "nudge", "feedback", "answer") for action in actions)
                or len(set(actions)) != len(actions)):
            raise AccessDenied("invalid_actions_binding")
        with self._connection(write=True) as conn:
            return tuple(self._allow_action_in(conn, action, expected_owner, fleet_uid, actor_uid, actor_alias)
                         for action in actions)

    def _allow_action_in(self, conn, action, expected_owner, fleet_uid, actor_uid, actor_alias):
        """Shared canonical grant writer; the caller owns the transaction."""
        fleet_uid = _canonical_uid(fleet_uid, "fleet", action=action)
        actor_uid = _canonical_uid(actor_uid, "actor", action=action)
        actor_alias = _human_alias(actor_alias, action=action)
        table, _ = _ACTION_GRANTS[action]
        owner = self._expected_owner(conn, expected_owner)
        self._prepare_grants(conn, action)
        row = conn.execute(f"SELECT actor_uid, actor_alias FROM {table} "
            "WHERE owner_revision = ? AND fleet_uid = ?", (owner.revision, fleet_uid)).fetchone()
        if row is not None:
            if row["actor_uid"] != actor_uid or row["actor_alias"] != actor_alias:
                raise AccessDenied(f"{action}_binding_changed")
        else:
            conn.execute(f"INSERT INTO {table} (owner_revision, fleet_uid, actor_uid, actor_alias, generation) "
                         "VALUES (?, ?, ?, ?, ?)",
                (owner.revision, fleet_uid, actor_uid, actor_alias, secrets.token_hex(32)))
        if action == "mission":
            # Only explicit approval upgrades a legacy grant. A matching renewal keeps its generation.
            conn.execute("UPDATE mission_grants SET all_missions = 1, generation = ? "
                         "WHERE owner_revision = ? AND fleet_uid = ? AND all_missions = 0",
                         (secrets.token_hex(32), owner.revision, fleet_uid))
        return self._action_grant(conn, owner, fleet_uid, action)

    def _current_action(self, action, expected_owner, fleet_uid):
        fleet_uid = _canonical_uid(fleet_uid, "fleet", action=action)
        with self._connection() as conn:
            owner = self._expected_owner(conn, expected_owner)
            return self._action_grant(conn, owner, fleet_uid, action)

    def _revoke_action(self, action, expected_owner, fleet_uid, expected_grant):
        with self._connection(write=True) as conn:
            self._revoke_action_in(conn, action, expected_owner, fleet_uid, expected_grant)

    def _revoke_action_in(self, conn, action, expected_owner, fleet_uid, expected_grant):
        """Shared canonical grant remover, gives how many ended; the caller owns the transaction."""
        fleet_uid = _canonical_uid(fleet_uid, "fleet", action=action)
        table, _ = _ACTION_GRANTS[action]
        owner = self._expected_owner(conn, expected_owner)
        if expected_grant is not None and self._action_grant(conn, owner, fleet_uid, action) != expected_grant:
            raise AccessDenied(f"{action}_binding_changed")
        if self._has_grants(conn, action):
            self._prepare_grants(conn, action)
            return conn.execute(f"DELETE FROM {table} WHERE owner_revision = ? AND fleet_uid = ?",
                                (owner.revision, fleet_uid)).rowcount
        return 0

    def allow_messages(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                       actor_uid: str, actor_alias: str) -> OwnerMessageGrant:
        """Local approval only; caller binds current registry IDs separately."""
        return self._allow_action("message", expected_owner, fleet_uid, actor_uid, actor_alias)

    def current_message_grant(self, *, expected_owner: OwnerGrant,
                              fleet_uid: str) -> OwnerMessageGrant:
        """Local read-only inspection, without provisioning or repair."""
        return self._current_action("message", expected_owner, fleet_uid)

    def revoke_messages(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                        expected_grant: OwnerMessageGrant | None = None,
                        expected_answers: OwnerAnswerGrant | None = None) -> None:
        """Locally end writing to a team, and answering its questions with it: one yes gives both.

        Both end in one write or neither does. With ``expected_grant``, what was shown must still stand:
        that grant, and ``expected_answers`` or no permission to answer.
        """
        with self._connection(write=True) as conn:
            self._revoke_action_in(conn, "message", expected_owner, fleet_uid, expected_grant)
            ended = self._revoke_action_in(conn, "answer", expected_owner, fleet_uid, expected_answers)
            if ended and expected_grant is not None and expected_answers is None:
                raise AccessDenied("answer_binding_changed")

    def allow_nudges(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                     actor_uid: str, actor_alias: str) -> OwnerNudgeGrant:
        """Explicit local approval of task nudges, independent of messages.

        Caller must bind the active fleet and registered human first. An active
        binding is immutable; revoke before allowing a replacement actor.
        """
        return self._allow_action("nudge", expected_owner, fleet_uid, actor_uid, actor_alias)

    def current_nudge_grant(self, *, expected_owner: OwnerGrant,
                            fleet_uid: str) -> OwnerNudgeGrant:
        """Local retained-grant inspection, without active selection or repair."""
        return self._current_action("nudge", expected_owner, fleet_uid)

    def revoke_nudges(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                      expected_grant: OwnerNudgeGrant | None = None) -> None:
        """Revoke this capability only; exact generation fences a replacement."""
        self._revoke_action("nudge", expected_owner, fleet_uid, expected_grant)

    def allow_feedback(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                       actor_uid: str, actor_alias: str) -> OwnerFeedbackGrant:
        """Local task-comment approval; caller binds the existing human actor."""
        return self._allow_action("feedback", expected_owner, fleet_uid, actor_uid, actor_alias)

    def current_feedback_grant(self, *, expected_owner: OwnerGrant,
                               fleet_uid: str) -> OwnerFeedbackGrant:
        """Read retained feedback authority without active selection or repair."""
        return self._current_action("feedback", expected_owner, fleet_uid)

    def revoke_feedback(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                        expected_grant: OwnerFeedbackGrant | None = None) -> None:
        """Revoke only feedback; the exact generation fences replacements."""
        self._revoke_action("feedback", expected_owner, fleet_uid, expected_grant)

    def allow_answers(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                      actor_uid: str, actor_alias: str) -> OwnerAnswerGrant:
        """Local approval of answers to bots' questions; a permission for messages never includes it."""
        return self._allow_action("answer", expected_owner, fleet_uid, actor_uid, actor_alias)

    def current_answer_grant(self, *, expected_owner: OwnerGrant, fleet_uid: str) -> OwnerAnswerGrant:
        """Local read of the permission to answer questions, without repair."""
        return self._current_action("answer", expected_owner, fleet_uid)

    def revoke_answers(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                       expected_grant: OwnerAnswerGrant | None = None) -> None:
        """End only the permission to answer; the exact generation fences a replacement."""
        self._revoke_action("answer", expected_owner, fleet_uid, expected_grant)

    def allow_mission(self, *, expected_owner, fleet_uid, actor_uid, actor_alias):
        return self._allow_action("mission", expected_owner, fleet_uid, actor_uid, actor_alias)

    def current_mission_grant(self, *, expected_owner, fleet_uid):
        return self._current_action("mission", expected_owner, fleet_uid)

    def revoke_mission(self, *, expected_owner, fleet_uid, expected_grant):
        self._revoke_action("mission", expected_owner, fleet_uid, expected_grant)

    def allow_permissions(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                          actor_uid: str, actor_alias: str) -> OwnerPermissionGrant:
        """Local approval of permission decisions, independent of other actions."""
        return self._allow_action("permission", expected_owner, fleet_uid, actor_uid, actor_alias)

    def current_permission_grant(self, *, expected_owner: OwnerGrant,
                                 fleet_uid: str) -> OwnerPermissionGrant:
        return self._current_action("permission", expected_owner, fleet_uid)

    def revoke_permissions(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                           expected_grant: OwnerPermissionGrant | None = None) -> None:
        self._revoke_action("permission", expected_owner, fleet_uid, expected_grant)

    def allow_checked_merges(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                             actor_uid: str, actor_alias: str) -> OwnerMergeGrant:
        """Local approval that a team merges a checked change into its own projects without asking for each one."""
        return self._allow_action("merge", expected_owner, fleet_uid, actor_uid, actor_alias)

    def current_merge_grant(self, *, expected_owner: OwnerGrant, fleet_uid: str) -> OwnerMergeGrant:
        return self._current_action("merge", expected_owner, fleet_uid)

    def revoke_checked_merges(self, *, expected_owner: OwnerGrant, fleet_uid: str,
                              expected_grant: OwnerMergeGrant | None = None) -> None:
        self._revoke_action("merge", expected_owner, fleet_uid, expected_grant)

    def merging_teams(self) -> frozenset[str]:
        """The teams, by uid, that the owner of this computer lets merge checked changes now."""
        if not os.path.lexists(self.path):
            return frozenset()  # nobody was ever paired here
        with self._connection() as conn:
            owner = self._grant(conn)
            if owner is None or not owner.active:
                return frozenset()
            return frozenset(grant.fleet_uid for grant in self._retained(conn, owner, "merge"))

    def revoke_owner(self, *, expected_revision: int) -> OwnerGrant:
        """Local removal, guarded against a stale approval revoking a new pairing."""
        if type(expected_revision) is not int or expected_revision < 1:
            raise AccessDenied("grant_changed")
        with self._connection(write=True) as conn:
            grant = self._grant(conn)
            if grant is None or not grant.active or grant.revision != expected_revision:
                raise AccessDenied("grant_changed")
            self._add_grant(conn, grant.revision + 1, grant.principal, active=False)
            conn.execute("DELETE FROM sessions")
            conn.execute("DELETE FROM challenges")
            return self._grant(conn)
