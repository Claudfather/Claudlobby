"""Policy/state tests with synthetic identities, not Tailscale authentication."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading

import pytest

from claudlobby.plane.ids import ensure_host_uid, read_host_uid
from claudlobby.plane.owner_access import (
    AccessDenied, AccessUnavailable, MAX_PENDING, MAX_PENDING_PER_PRINCIPAL, MAX_SESSIONS, OwnerAccess,
    OwnerMessageGrant,
    PAIRING_SECONDS, PrincipalRef, SESSION_SECONDS, _digest,
)
from tests.conftest import constructed_env
from tests.connected_session import ORIGIN, OWNER, connect, issue, pair, renew

OTHER = PrincipalRef(OWNER.namespace, "1002")
FLEET = "fleet_" + "1" * 32
OTHER_FLEET = "fleet_" + "2" * 32
ACTOR = "actor_" + "1" * 32
OTHER_ACTOR = "actor_" + "2" * 32
ALIAS = "human:owner"


@pytest.fixture
def access(tmp_path):
    ensure_host_uid(tmp_path / "state")
    clock = [1_800_000_000.0]
    store = OwnerAccess.initialize(tmp_path, clock=lambda: clock[0])
    return store, clock


def scope(store, host_uid=None):
    return dict(host_uid=host_uid or read_host_uid(store.root / "state"), operational_origin=ORIGIN)


def admitted(store, token, principal=OWNER, *, host_uid=None):
    return store.connected().authorize(token, principal, **scope(store, host_uid)).owner


def action_grant(store, action, token, principal=OWNER, *, host_uid=None, fleet_uid=FLEET):
    """The grant one connected session may use."""
    return store.connected().authorize_action(action, token, principal, fleet_uid=fleet_uid,
                                              **scope(store, host_uid))[1]


def allow_messages(store, owner):
    return store.allow_messages(expected_owner=owner, fleet_uid=FLEET,
                                actor_uid=ACTOR, actor_alias=ALIAS)


def test_action_batch_preserves_matching_grants_and_excludes_permissions(access):
    store, _ = access
    owner = pair(store)
    original = allow_messages(store, owner)
    binding = dict(expected_owner=owner, fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    grants = store.allow_actions(actions=("message", "nudge", "feedback"), **binding)
    assert grants[0] == original
    assert store.allow_actions(actions=("message", "nudge", "feedback"), **binding) == grants
    assert store.local_action_status().permission_grants == ()


def legacy_mission_grant(store, owner, fleet_uid, actor_uid, actor_alias):
    """Represent the original five-column database without running the new approval code."""
    with sqlite3.connect(store.path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS mission_grants (owner_revision INTEGER NOT NULL REFERENCES grants(revision), "
                     "fleet_uid TEXT NOT NULL, actor_uid TEXT NOT NULL, actor_alias TEXT NOT NULL, "
                     "generation TEXT NOT NULL, PRIMARY KEY(owner_revision, fleet_uid))")
        conn.execute("INSERT INTO mission_grants VALUES (?, ?, ?, ?, ?)",
                     (owner.revision, fleet_uid, actor_uid, actor_alias, "a" * 64))


def test_mission_requires_its_own_revocable_fleet_grant(access):
    store, _ = access
    owner = pair(store)
    token = connect(store, owner).token
    binding = dict(expected_owner=owner, fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    allow_messages(store, owner)
    with pytest.raises(AccessDenied, match="mission_not_allowed"):
        action_grant(store, "mission", token)
    # The old five-column grant stays narrow until explicit local approval.
    legacy_mission_grant(store, owner, FLEET, ACTOR, ALIAS)
    before = store.path.read_bytes()
    legacy = action_grant(store, "mission", token)
    assert not legacy.all_missions and store.path.read_bytes() == before
    grant = store.allow_mission(**binding)
    assert grant.all_missions and grant.generation != legacy.generation
    assert store.allow_mission(**binding) == grant
    assert action_grant(store, "mission", token) == grant
    with pytest.raises(AccessDenied):
        action_grant(store, "mission", token, fleet_uid=OTHER_FLEET)
    store.revoke_mission(expected_owner=owner, fleet_uid=FLEET, expected_grant=grant)
    assert store.allow_mission(**binding).generation != grant.generation


def test_mission_renewal_preserves_other_fleet_scope_and_generation(access):
    store, _ = access
    owner = pair(store)
    legacy_mission_grant(store, owner, FLEET, ACTOR, ALIAS)
    legacy_mission_grant(store, owner, OTHER_FLEET, ACTOR, ALIAS)
    other = store.current_mission_grant(expected_owner=owner, fleet_uid=OTHER_FLEET)
    grant = store.allow_mission(expected_owner=owner, fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    assert grant.all_missions and not other.all_missions
    assert store.current_mission_grant(expected_owner=owner, fleet_uid=OTHER_FLEET) == other


def test_action_batch_conflicting_actor_rolls_back_entire_selection(access):
    store, _ = access
    owner = pair(store)
    retained = store.allow_feedback(expected_owner=owner, fleet_uid=FLEET,
                                    actor_uid=OTHER_ACTOR, actor_alias="human:other")
    with pytest.raises(AccessDenied, match="feedback_binding_changed"):
        store.allow_actions(actions=("message", "nudge", "feedback"), expected_owner=owner,
                            fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    status = store.local_action_status()
    assert status.message_grants == status.nudge_grants == ()
    assert status.feedback_grants == (retained,)


def test_action_batch_storage_failure_rolls_back_new_and_retains_existing_grants(access):
    store, _ = access
    owner = pair(store)
    original = allow_messages(store, owner)
    with sqlite3.connect(store.path) as conn:
        conn.executescript("CREATE TABLE feedback_grants (owner_revision INTEGER, fleet_uid TEXT, "
                          "actor_uid TEXT, actor_alias TEXT, generation TEXT); "
                          "CREATE TRIGGER unavailable_feedback BEFORE INSERT ON feedback_grants "
                          "BEGIN SELECT RAISE(ABORT, 'synthetic disk failure'); END;")
    with pytest.raises(AccessUnavailable):
        store.allow_actions(actions=("message", "nudge", "feedback"), expected_owner=owner,
                            fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    status = store.local_action_status()
    assert status.message_grants == (original,)
    assert status.nudge_grants == status.feedback_grants == ()


@pytest.mark.parametrize("actions", [(), ("permission",), ("message", "message"), ("all",)])
def test_action_batch_rejects_missing_duplicate_or_nonordinary_selection(access, actions):
    store, _ = access
    owner = pair(store)
    with pytest.raises(AccessDenied, match="invalid_actions_binding"):
        store.allow_actions(actions=actions, expected_owner=owner,
                            fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    assert store.local_action_status().message_grants == ()


def test_unprepared_reads_and_initialization_do_not_mint_host_identity(tmp_path):
    store = OwnerAccess(tmp_path)
    with pytest.raises(AccessUnavailable):
        store.current_grant()
    with pytest.raises(AccessUnavailable):
        OwnerAccess.initialize(tmp_path)
    assert not list(tmp_path.iterdir())
    ensure_host_uid(tmp_path / "state")
    with pytest.raises(AccessUnavailable):
        store.current_grant()
    assert not (tmp_path / "state/plane").exists()


def test_local_confirmation_is_required_and_state_is_separate(access):
    store, _ = access
    challenge = store.begin_pairing(OWNER)
    assert store.current_grant() is None
    grant = store.confirm_pairing(challenge.token, expected_principal=OWNER)
    assert grant.active and grant.revision == 1
    assert admitted(store, connect(store, grant).token) == grant
    assert not (store.path.parent / "plane.db").exists()
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700


def test_initialization_failure_cannot_publish_partial_authority(tmp_path, monkeypatch):
    ensure_host_uid(tmp_path / "state")
    connect = sqlite3.connect

    class Interrupted(sqlite3.Connection):
        def executescript(self, sql):
            super().executescript(sql)
            raise sqlite3.OperationalError("simulated setup interruption")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, **kw, factory=Interrupted))
        with pytest.raises(AccessUnavailable):
            OwnerAccess.initialize(tmp_path)
    assert not (tmp_path / "state/plane/owner-access.db").exists()
    assert OwnerAccess.initialize(tmp_path).current_grant() is None


def test_first_fleet_initialization_publishes_marker_atomically_and_retries(tmp_path, monkeypatch):
    ensure_host_uid(tmp_path / "state")
    connect, link = sqlite3.connect, os.link

    class Busy(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("INSERT OR IGNORE INTO first_fleet_preparation"):
                raise sqlite3.OperationalError("simulated busy before publication")
            return super().execute(sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, **kw, factory=Busy))
        with pytest.raises(AccessUnavailable):
            OwnerAccess.initialize(tmp_path, before_first_fleet=True)
    assert not (tmp_path / "state/plane/owner-access.db").exists()

    def publish(source, target):
        with connect(source) as conn:
            assert conn.execute("SELECT host_uid,active FROM first_fleet_preparation").fetchone() == (
                read_host_uid(tmp_path / "state"), 1)
        link(source, target)

    monkeypatch.setattr(os, "link", publish)
    store = OwnerAccess.initialize(tmp_path, before_first_fleet=True)
    assert store.first_fleet_pending()
    assert OwnerAccess.initialize(tmp_path, before_first_fleet=True).first_fleet_pending()
    store.retire_first_fleet()
    assert not OwnerAccess.initialize(tmp_path).first_fleet_pending()
    with pytest.raises(AccessUnavailable):
        OwnerAccess.initialize(tmp_path, before_first_fleet=True)
    assert not store.first_fleet_pending()


def test_ordinary_authority_marker_absence_is_not_corruption_recovery(access):
    store, _ = access
    assert not store.first_fleet_pending()
    with sqlite3.connect(store.path) as conn:
        conn.execute("CREATE TABLE first_fleet_preparation(singleton, version, host_uid, active)")
    with pytest.raises(AccessUnavailable):
        store.first_fleet_pending()


@pytest.mark.parametrize("directory_exists", [False, True])
def test_initialization_syncs_authority_directory_and_its_parent(tmp_path, monkeypatch,
                                                               directory_exists):
    state = tmp_path / "state"
    ensure_host_uid(state)
    plane = state / "plane"
    if directory_exists:
        plane.mkdir(mode=0o700)
    synced = []
    fsync = os.fsync

    def record(fd):
        synced.append(os.fstat(fd).st_ino)
        fsync(fd)

    monkeypatch.setattr(os, "fsync", record)
    OwnerAccess.initialize(tmp_path)
    assert state.stat().st_ino in synced, "the new plane entry must be durable in state"
    assert plane.stat().st_ino in synced, "the published authority entry must be durable"


def test_concurrent_initializers_publish_one_complete_store(tmp_path, monkeypatch):
    ensure_host_uid(tmp_path / "state")
    barrier = threading.Barrier(2)
    parent_inode = (tmp_path / "state").stat().st_ino
    synced_by = set()
    fsync = os.fsync

    def record(fd):
        if os.fstat(fd).st_ino == parent_inode:
            synced_by.add(threading.get_ident())
        fsync(fd)

    monkeypatch.setattr(os, "fsync", record)

    def initialize(_):
        barrier.wait(timeout=5)
        return OwnerAccess.initialize(tmp_path)

    with ThreadPoolExecutor(2) as pool:
        one, two = pool.map(initialize, range(2))
    assert one.current_grant() is None and two.current_grant() is None
    assert len(synced_by) == 2, "both initializers must sync the authority directory's parent"
    grant = pair(one)
    assert two.current_grant() == grant
    assert [p.name for p in one.path.parent.iterdir()] == ["owner-access.db"]


def test_pairing_requires_exact_principal_and_is_single_use(access):
    store, _ = access
    challenge = store.begin_pairing(OWNER)
    with pytest.raises(AccessDenied, match="pairing_unavailable"):
        store.confirm_pairing(challenge.token, expected_principal=OTHER)
    grant = store.confirm_pairing(challenge.token, expected_principal=OWNER)
    with pytest.raises(AccessDenied, match="pairing_unavailable"):
        store.confirm_pairing(challenge.token, expected_principal=OWNER)
    with pytest.raises(AccessDenied, match="owner_already_paired"):
        store.begin_pairing(OTHER)
    assert store.current_grant() == grant


@pytest.mark.parametrize("offset", [PAIRING_SECONDS, PAIRING_SECONDS + 1, -1])
def test_expired_or_future_pairing_is_refused(access, offset):
    store, clock = access
    challenge = store.begin_pairing(OWNER)
    clock[0] += offset
    with pytest.raises(AccessDenied, match="pairing_unavailable"):
        store.confirm_pairing(challenge.token, expected_principal=OWNER)
    assert store.current_grant() is None


def test_pairing_does_not_cross_hosts(access, tmp_path):
    store, _ = access
    challenge = store.begin_pairing(OWNER)
    other_root = tmp_path / "other"
    ensure_host_uid(other_root / "state")
    other = OwnerAccess.initialize(other_root)
    with pytest.raises(AccessDenied, match="pairing_unavailable"):
        other.confirm_pairing(challenge.token, expected_principal=OWNER)


def test_competing_confirmations_have_one_winner(access):
    store, _ = access
    candidates = [(store.begin_pairing(principal), principal) for principal in (OWNER, OTHER)]
    barrier = threading.Barrier(2)

    def confirm(item):
        challenge, principal = item
        barrier.wait(timeout=5)
        try:
            return store.confirm_pairing(challenge.token, expected_principal=principal)
        except AccessDenied:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(confirm, candidates))
    winners = [grant for grant in results if grant is not None]
    assert len(winners) == 1 and winners[0].revision == 1
    assert store.current_grant() == winners[0]


def test_read_requires_token_current_principal_and_target_deployment(access, tmp_path):
    store, _ = access
    token = connect(store, pair(store)).token
    connected = store.connected()
    for principal in (OTHER, PrincipalRef("other-verifier", OWNER.subject)):
        with pytest.raises(AccessDenied):
            admitted(store, token, principal)
        with pytest.raises(AccessDenied):
            connected.renew(token, principal, **scope(store))
        with pytest.raises(AccessDenied):
            connected.end(token, principal, **scope(store))
        with pytest.raises(AccessDenied):
            connected.begin(principal)
    with pytest.raises(AccessDenied, match="connected_session_denied"):
        admitted(store, token, host_uid="host_" + "0" * 32)
    assert admitted(store, token).active
    other_root = tmp_path / "other"
    ensure_host_uid(other_root / "state")
    other = OwnerAccess.initialize(other_root)
    connect(other, pair(other))
    with pytest.raises(AccessDenied, match="connected_session_denied"):
        admitted(other, token)


@pytest.mark.parametrize("offset", [SESSION_SECONDS, SESSION_SECONDS + 1, -1])
def test_expired_or_future_session_cannot_read_or_renew(access, offset):
    store, clock = access
    owner = pair(store)
    session = connect(store, owner)
    clock[0] += offset
    with pytest.raises(AccessDenied, match="connected_session_denied"):
        admitted(store, session.token)
    with pytest.raises(AccessDenied, match="connected_session_denied"):
        renew(store, session.reader, owner)


def test_expired_session_does_not_revoke_pairing(access):
    store, clock = access
    grant = pair(store)
    old = connect(store, grant).token
    clock[0] += SESSION_SECONDS
    assert admitted(store, issue(store).token) == grant
    with pytest.raises(AccessDenied):
        admitted(store, old)


def test_renewal_rotates_and_old_token_cannot_be_replayed(access):
    store, clock = access
    owner = pair(store)
    old = connect(store, owner).reader
    clock[0] += SESSION_SECONDS - 1
    new = renew(store, old, owner)
    assert new.token != old.token
    clock[0] += SESSION_SECONDS - 1
    assert admitted(store, new.token).active
    with pytest.raises(AccessDenied):
        admitted(store, old.token)
    with pytest.raises(AccessDenied):
        renew(store, old, owner)


def test_concurrent_renewal_cannot_duplicate_session(access):
    store, _ = access
    owner = pair(store)
    session = connect(store, owner).reader
    barrier = threading.Barrier(2)

    def attempt(_):
        barrier.wait(timeout=5)
        try:
            return renew(store, session, owner)
        except AccessDenied:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert len([result for result in results if result is not None]) == 1
    with pytest.raises(AccessDenied):
        admitted(store, session.token)


def test_applied_revoke_blocks_existing_sessions_renewal_and_new_sessions(access):
    store, clock = access
    grant = pair(store)
    session = connect(store, grant)
    reader = OwnerAccess(store.root, clock=lambda: clock[0])
    assert admitted(reader, session.token) == grant
    removed = store.revoke_owner(expected_revision=grant.revision)
    assert not removed.active and removed.revision == grant.revision + 1
    with pytest.raises(AccessDenied):
        admitted(reader, session.token)
    with pytest.raises(AccessDenied):
        renew(reader, session.reader, grant)
    with pytest.raises(AccessDenied):
        reader.connected().begin(OWNER)


def test_repairing_never_revives_old_credentials_or_stale_revoke(access):
    store, _ = access
    old_challenge = store.begin_pairing(OWNER)
    first = store.confirm_pairing(old_challenge.token, expected_principal=OWNER)
    old = connect(store, first)
    store.revoke_owner(expected_revision=first.revision)
    third = pair(store, OTHER)
    assert third.revision == 3
    with pytest.raises(AccessDenied, match="grant_changed"):
        store.revoke_owner(expected_revision=first.revision)
    with pytest.raises(AccessDenied):
        store.confirm_pairing(old_challenge.token, expected_principal=OWNER)
    with pytest.raises(AccessDenied, match="workspace_already_bound"):
        connect(store, third)  # The first person's link is withdrawn before another is made.
    store.workspace().revoke(expected_binding=old.binding, expected_owner=third)
    current = connect(store, third).token
    for principal in (OWNER, OTHER):
        with pytest.raises(AccessDenied):
            admitted(store, old.token, principal)
    assert admitted(store, current, OTHER) == third
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT revision, active FROM grants ORDER BY revision").fetchall() == [
            (1, 1), (2, 0), (3, 1),
        ]


def test_a_row_in_the_sessions_table_opens_nothing_and_goes_with_the_pairing(access):
    """Version 1 of the store has this table, so a store may arrive with rows in it."""
    store, clock = access
    owner = pair(store)
    token = "A" * 43
    with sqlite3.connect(store.path) as conn:
        conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                     (_digest(token), owner.revision, clock[0], clock[0] + SESSION_SECONDS))

    def rows():
        with sqlite3.connect(store.path) as conn:
            return conn.execute("SELECT count(*) FROM sessions").fetchone()[0]

    opened = OwnerAccess.initialize(store.root, clock=lambda: clock[0])
    opened.prepare_first_fleet()
    opened.validate_storage()
    assert opened.current_grant() == owner
    grant = allow_messages(opened, owner)
    current = connect(opened, owner).token
    assert action_grant(opened, "message", current) == grant
    with pytest.raises(AccessDenied, match="connected_session_denied"):
        admitted(opened, token)
    with pytest.raises(AccessDenied, match="connected_session_denied"):
        action_grant(opened, "message", token)
    assert rows() == 1
    opened.revoke_owner(expected_revision=owner.revision)
    assert rows() == 0


def test_tokens_are_hashed_and_not_in_reprs_or_errors(access):
    store, _ = access
    challenge = store.begin_pairing(OWNER)
    owner = store.confirm_pairing(challenge.token, expected_principal=OWNER)
    session = connect(store, owner)
    assert challenge.token not in repr(challenge)
    assert session.token not in repr(session)
    for path in store.path.parent.iterdir():
        if path.is_file():
            data = path.read_bytes()
            assert challenge.token.encode() not in data and session.token.encode() not in data
    with pytest.raises(AccessDenied) as refused:
        store.confirm_pairing(session.token, expected_principal=OWNER)
    assert session.token not in str(refused.value)
    with pytest.raises(AccessDenied):
        admitted(store, challenge.token)


def test_admission_reads_do_not_change_authority(access):
    store, _ = access
    grant = pair(store)
    token = connect(store, grant).token
    before = store.path.read_bytes()
    assert admitted(store, token) == grant
    with pytest.raises(AccessDenied):
        admitted(store, token, OTHER)
    assert store.path.read_bytes() == before


def test_message_grants_are_absent_until_explicit_local_allow(access):
    store, _ = access
    owner = pair(store)
    token = connect(store, owner).token
    before = store.path.read_bytes()
    with pytest.raises(AccessDenied, match="messages_not_allowed"):
        action_grant(store, "message", token)
    assert store.path.read_bytes() == before
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'message_grants'").fetchone() is None
    assert admitted(store, token) == owner


def test_a_team_s_person_is_the_holder_of_its_message_grant_under_the_paired_owner(access):
    """message open's recipient: read from the owner's own records, never named by a caller."""
    from claudlobby.message_context import team_person
    from claudlobby.task_operations import TaskActor
    store, _ = access
    assert team_person(store.root, FLEET) is None, "no owner"
    owner = pair(store)
    assert team_person(store.root, FLEET) is None, "no message grant"
    allow_messages(store, owner)
    assert team_person(store.root, FLEET) == TaskActor(ACTOR, ALIAS)
    assert team_person(store.root, OTHER_FLEET) is None
    store.revoke_messages(expected_owner=owner, fleet_uid=FLEET)
    assert team_person(store.root, FLEET) is None


def test_explicit_message_allow_is_durable_fleet_scoped_and_revocable(access):
    store, clock = access
    owner = pair(store)
    token = connect(store, owner).token
    approved = allow_messages(store, owner)
    assert approved == OwnerMessageGrant(owner, FLEET, ACTOR, ALIAS, approved.generation)
    assert len(approved.generation) == 64
    assert allow_messages(store, owner) == approved
    reopened = OwnerAccess(store.root, clock=lambda: clock[0])
    assert action_grant(reopened, "message", token) == approved
    with pytest.raises(AccessDenied, match="messages_not_allowed"):
        action_grant(reopened, "message", token, fleet_uid=OTHER_FLEET)
    before = store.path.read_bytes()
    assert action_grant(reopened, "message", token) == approved
    assert store.path.read_bytes() == before
    store.revoke_messages(expected_owner=owner, fleet_uid=FLEET)
    with pytest.raises(AccessDenied, match="messages_not_allowed"):
        action_grant(reopened, "message", token)
    replacement = allow_messages(store, owner)
    assert replacement.generation != approved.generation
    with pytest.raises(AccessDenied, match="message_binding_changed"):
        store.revoke_messages(expected_owner=owner, fleet_uid=FLEET, expected_grant=approved)
    assert store.current_message_grant(expected_owner=owner, fleet_uid=FLEET) == replacement


def legacy_message_grant(store, owner):
    with sqlite3.connect(store.path) as conn:
        conn.execute("CREATE TABLE message_grants (owner_revision INTEGER NOT NULL REFERENCES grants(revision), "
                     "fleet_uid TEXT NOT NULL, actor_uid TEXT NOT NULL, actor_alias TEXT NOT NULL, "
                     "PRIMARY KEY(owner_revision, fleet_uid))")
        conn.execute("INSERT INTO message_grants VALUES (?, ?, ?, ?)",
                     (owner.revision, FLEET, ACTOR, ALIAS))


def test_legacy_generation_is_read_only_then_migrated_without_rebinding_other_fleets(access):
    store, _ = access
    owner = pair(store)
    token = connect(store, owner).token
    legacy_message_grant(store, owner)
    before = store.path.read_bytes()
    old = action_grant(store, "message", token)
    assert old.generation.startswith("legacy_")
    assert store.local_status() == (owner, (old,))
    assert store.path.read_bytes() == before
    new = store.allow_messages(expected_owner=owner, fleet_uid=OTHER_FLEET,
                               actor_uid=OTHER_ACTOR, actor_alias="human:other")
    assert not new.generation.startswith("legacy_")
    assert store.current_message_grant(expected_owner=owner, fleet_uid=FLEET) == old
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT generation FROM message_grants WHERE fleet_uid = ?", (FLEET,)).fetchone()[0] == old.generation
    store.revoke_messages(expected_owner=owner, fleet_uid=FLEET, expected_grant=old)
    assert allow_messages(store, owner).generation != old.generation


def test_legacy_generation_migration_failure_rolls_back_without_partial_schema(access, monkeypatch):
    store, _ = access
    owner = pair(store)
    legacy_message_grant(store, owner)
    before = store.path.read_bytes()
    connect = sqlite3.connect

    class Interrupted(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("UPDATE message_grants SET generation"):
                raise sqlite3.OperationalError("simulated migration interruption")
            return super().execute(sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, **kw, factory=Interrupted))
        with pytest.raises(AccessUnavailable):
            allow_messages(store, owner)
    assert store.path.read_bytes() == before
    with sqlite3.connect(store.path) as conn:
        assert "generation" not in {row[1] for row in conn.execute("PRAGMA table_info(message_grants)")}
    assert allow_messages(store, owner).generation.startswith("legacy_")


@pytest.mark.parametrize("generation", [None, "", "invalid", "0" * 63])
def test_damaged_generation_is_not_repaired_or_admitted(access, generation):
    store, _ = access
    owner = pair(store)
    legacy_message_grant(store, owner)
    allow_messages(store, owner)  # legacy migration permits SQLite NULL; admission never does
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE message_grants SET generation = ?", (generation,))
    before = store.path.read_bytes()
    with pytest.raises(AccessUnavailable, match="generation"):
        store.current_message_grant(expected_owner=owner, fleet_uid=FLEET)
    with pytest.raises(AccessUnavailable, match="generation"):
        allow_messages(store, owner)
    assert store.path.read_bytes() == before


def test_message_binding_is_immutable_until_explicit_revoke(access):
    store, _ = access
    owner = pair(store)
    approved = allow_messages(store, owner)
    with pytest.raises(AccessDenied, match="message_binding_changed"):
        store.allow_messages(expected_owner=owner, fleet_uid=FLEET,
                             actor_uid=OTHER_ACTOR, actor_alias=ALIAS)
    with pytest.raises(AccessDenied, match="message_binding_changed"):
        store.allow_messages(expected_owner=owner, fleet_uid=FLEET,
                             actor_uid=ACTOR, actor_alias="human:other")
    assert store.current_message_grant(expected_owner=owner, fleet_uid=FLEET) == approved
    store.revoke_messages(expected_owner=owner, fleet_uid=FLEET)
    changed = store.allow_messages(expected_owner=owner, fleet_uid=FLEET,
                                   actor_uid=OTHER_ACTOR, actor_alias="human:other")
    assert changed.actor_uid == OTHER_ACTOR and changed.actor_alias == "human:other"


def test_competing_message_approvals_cannot_replace_first_binding(access):
    store, _ = access
    owner = pair(store)
    barrier = threading.Barrier(2)

    def approve(actor_uid):
        barrier.wait(timeout=5)
        try:
            return store.allow_messages(expected_owner=owner, fleet_uid=FLEET,
                                        actor_uid=actor_uid, actor_alias=ALIAS)
        except AccessDenied as exc:
            assert exc.code == "message_binding_changed"
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(approve, (ACTOR, OTHER_ACTOR)))
    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    assert store.current_message_grant(expected_owner=owner, fleet_uid=FLEET) == winners[0]


def test_message_admission_requires_current_session_principal_host_and_fleet(access):
    store, clock = access
    owner = pair(store)
    allow_messages(store, owner)
    token = connect(store, owner).token
    for principal in (OTHER, PrincipalRef("other-verifier", OWNER.subject)):
        with pytest.raises(AccessDenied):
            action_grant(store, "message", token, principal)
    with pytest.raises(AccessDenied, match="connected_session_denied"):
        action_grant(store, "message", token, host_uid="host_" + "0" * 32)
    with pytest.raises(AccessDenied, match="messages_not_allowed"):
        action_grant(store, "message", token, fleet_uid=OTHER_FLEET)
    clock[0] += SESSION_SECONDS
    with pytest.raises(AccessDenied, match="connected_session_denied"):
        action_grant(store, "message", token)


def test_stale_message_approval_and_owner_repairing_do_not_restore_grant(access):
    store, _ = access
    first = pair(store)
    allow_messages(store, first)
    old = connect(store, first)
    store.revoke_owner(expected_revision=first.revision)
    with pytest.raises(AccessDenied, match="grant_changed"):
        allow_messages(store, first)
    with pytest.raises(AccessDenied, match="grant_changed"):
        store.revoke_messages(expected_owner=first, fleet_uid=FLEET)
    current = pair(store, OTHER)
    store.workspace().revoke(expected_binding=old.binding, expected_owner=current)
    token = connect(store, current).token
    with pytest.raises(AccessDenied):
        action_grant(store, "message", old.token)
    with pytest.raises(AccessDenied, match="messages_not_allowed"):
        action_grant(store, "message", token, OTHER)
    with pytest.raises(AccessDenied, match="grant_changed"):
        allow_messages(store, first)


@pytest.mark.parametrize("fleet_uid,actor_uid,actor_alias", [
    ("fleet_short", ACTOR, ALIAS),
    ("FLEET_" + "1" * 32, ACTOR, ALIAS),
    (FLEET, "actor_short", ALIAS),
    (FLEET, "ACTOR_" + "1" * 32, ALIAS),
    (FLEET, ACTOR, "bot:owner"),
    (FLEET, ACTOR, "human:two words"),
    (FLEET, ACTOR, "human:two/slashes"),
    (FLEET, ACTOR, "human:"),
    (None, ACTOR, ALIAS),
])
def test_message_approval_rejects_noncanonical_bindings_without_creating_table(
        access, fleet_uid, actor_uid, actor_alias):
    store, _ = access
    owner = pair(store)
    with pytest.raises(AccessDenied, match="invalid_message_binding"):
        store.allow_messages(expected_owner=owner, fleet_uid=fleet_uid,
                             actor_uid=actor_uid, actor_alias=actor_alias)
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'message_grants'").fetchone() is None


@pytest.mark.parametrize("bad", ["", "short", " " * 43, "é" * 43, None])
def test_malformed_credentials_are_refused(access, bad):
    store, _ = access
    with pytest.raises(AccessDenied, match="invalid_credential"):
        store.confirm_pairing(bad, expected_principal=OWNER)
    connect(store, pair(store))
    with pytest.raises(AccessDenied, match="connected_session_denied"):
        admitted(store, bad)


def test_pairing_capacity_is_shared_between_verified_people(access):
    store, _ = access
    existing = [store.begin_pairing(OWNER) for _ in range(MAX_PENDING_PER_PRINCIPAL)]
    with pytest.raises(AccessDenied, match="pairing_capacity"):
        store.begin_pairing(OWNER)
    # Principal identity is the verified namespace and subject together.
    other_namespace = PrincipalRef("other-verifier", OWNER.subject)
    store.begin_pairing(other_namespace)
    store.begin_pairing(OTHER)
    assert store.confirm_pairing(existing[0].token, expected_principal=OWNER).active


def test_concurrent_requests_share_the_last_personal_slot(access):
    store, _ = access
    for _ in range(MAX_PENDING_PER_PRINCIPAL - 1):
        store.begin_pairing(OWNER)
    barrier = threading.Barrier(2)

    def request(_):
        barrier.wait(timeout=5)
        try:
            return store.begin_pairing(OWNER)
        except AccessDenied as exc:
            assert exc.code == "pairing_capacity"
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(request, range(2)))
    assert sum(result is not None for result in results) == 1
    store.begin_pairing(OTHER)


def test_personal_pairing_capacity_returns_after_expiry(access):
    store, clock = access
    for _ in range(MAX_PENDING_PER_PRINCIPAL):
        store.begin_pairing(OWNER)
    clock[0] += PAIRING_SECONDS
    assert pair(store).active


def test_ephemeral_records_are_bounded_and_expire(access):
    store, clock = access
    for index in range(MAX_PENDING):
        store.begin_pairing(PrincipalRef(OWNER.namespace, f"reader-{index}"))
    with pytest.raises(AccessDenied, match="pairing_capacity"):
        store.begin_pairing(OWNER)
    clock[0] += PAIRING_SECONDS
    owner = pair(store)
    first = connect(store, owner).reader
    for _ in range(MAX_SESSIONS - 1):
        issue(store)
    with pytest.raises(AccessUnavailable):
        issue(store)
    assert admitted(store, renew(store, first, owner).token).active
    clock[0] += SESSION_SECONDS
    assert admitted(store, issue(store).token).active
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT count(*) FROM challenges").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM connected_sessions").fetchone()[0] == 1


def test_initialization_is_idempotent_but_cannot_rebind_copied_state(access, tmp_path):
    store, clock = access
    grant = pair(store)
    token = connect(store, grant).token
    again = OwnerAccess.initialize(store.root, clock=lambda: clock[0])
    assert admitted(again, token) == grant
    other_root = tmp_path / "other"
    ensure_host_uid(other_root / "state")
    other = OwnerAccess.initialize(other_root)
    shutil.copyfile(store.path, other.path)
    with pytest.raises(AccessUnavailable):
        other.current_grant()
    with pytest.raises(AccessUnavailable):
        OwnerAccess.initialize(other_root)


@pytest.mark.parametrize("damage", ["missing", "corrupt", "version", "loose", "symlink", "identity"])
def test_unavailable_authority_fails_closed_without_repair(access, damage):
    store, _ = access
    token = connect(store, pair(store)).token
    if damage == "missing":
        store.path.unlink()
    elif damage == "corrupt":
        store.path.write_bytes(b"not a database")
    elif damage == "version":
        with sqlite3.connect(store.path) as conn:
            conn.execute("UPDATE metadata SET version = 2")
    elif damage == "loose":
        store.path.chmod(0o644)
    elif damage == "symlink":
        target = store.path.with_suffix(".moved")
        store.path.rename(target)
        store.path.symlink_to(target)
    else:
        (store.root / "state/host-uid").write_text("host_" + "0" * 32)
    with pytest.raises(AccessUnavailable):
        admitted(store, token)
    if damage == "missing":
        assert not store.path.exists()
    if damage == "loose":
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o644


def test_session_survives_separate_processes_and_revoke_is_seen(access):
    store, clock = access
    grant = pair(store)
    token = connect(store, grant).token
    program = """
import json, sys
from pathlib import Path
from claudlobby.plane.owner_access import OwnerAccess, PrincipalRef, AccessDenied
data = json.load(sys.stdin)
store = OwnerAccess(Path(data['root']), clock=lambda: data['now'])
try:
    store.connected().authorize(data['token'], PrincipalRef(*data['principal']), **data['scope'])
except AccessDenied:
    print('denied')
else:
    print('admitted')
"""

    def fresh_process():
        result = subprocess.run([sys.executable, "-c", program], input=json.dumps({
            "root": str(store.root), "now": clock[0], "token": token, "scope": scope(store),
            "principal": [OWNER.namespace, OWNER.subject],
        }), capture_output=True, text=True, timeout=10, env=constructed_env())
        assert result.returncode == 0, result.stderr
        assert token not in result.stdout + result.stderr
        return result.stdout.strip()

    assert fresh_process() == "admitted"
    assert fresh_process() == "admitted"
    store.revoke_owner(expected_revision=grant.revision)
    assert fresh_process() == "denied"


@pytest.mark.parametrize("damage", ["missing", "malformed", "loose", "symlink", "directory", "fifo"])
def test_read_host_uid_never_mints_or_repairs(tmp_path, damage):
    state = tmp_path / "state"
    ensure_host_uid(state)
    path = state / "host-uid"
    if damage == "malformed":
        path.write_text("invalid")
    elif damage == "loose":
        path.chmod(0o644)
    else:
        path.unlink()
        if damage == "symlink":
            target = tmp_path / "identity"
            target.write_text("host_" + "0" * 32)
            target.chmod(0o600)
            path.symlink_to(target)
        elif damage == "directory":
            path.mkdir()
        elif damage == "fifo":
            os.mkfifo(path, 0o600)
    with pytest.raises(ValueError, match="existing host identity"):
        read_host_uid(state)
    if damage == "missing":
        assert not path.exists()
    if damage == "loose":
        assert stat.S_IMODE(path.stat().st_mode) == 0o644



def test_local_message_inspection_is_read_only_without_session_or_repair(access):
    store, _ = access
    owner = pair(store)
    before = store.path.read_bytes()
    with pytest.raises(AccessDenied, match="messages_not_allowed"):
        store.current_message_grant(expected_owner=owner, fleet_uid=FLEET)
    assert store.path.read_bytes() == before
    grant = allow_messages(store, owner)
    before = store.path.read_bytes()
    assert store.current_message_grant(expected_owner=owner, fleet_uid=FLEET) == grant
    assert store.path.read_bytes() == before
    store.revoke_owner(expected_revision=owner.revision)
    with pytest.raises(AccessDenied):
        store.current_message_grant(expected_owner=owner, fleet_uid=FLEET)


def test_expected_message_grant_atomically_refuses_replacement(access):
    store, _ = access
    owner = pair(store)
    original = allow_messages(store, owner)
    store.revoke_messages(expected_owner=owner, fleet_uid=FLEET)
    replacement = store.allow_messages(expected_owner=owner, fleet_uid=FLEET,
                                       actor_uid=OTHER_ACTOR, actor_alias="human:replacement")
    with pytest.raises(AccessDenied, match="message_binding_changed"):
        store.revoke_messages(expected_owner=owner, fleet_uid=FLEET, expected_grant=original)
    assert store.current_message_grant(expected_owner=owner, fleet_uid=FLEET) == replacement
    store.revoke_messages(expected_owner=owner, fleet_uid=FLEET, expected_grant=replacement)
    with pytest.raises(AccessDenied):
        store.current_message_grant(expected_owner=owner, fleet_uid=FLEET)


def test_nudge_grants_are_independent_durable_generations_without_message_migration(access):
    from claudlobby.plane.owner_access import OwnerNudgeGrant
    store, clock = access
    owner = pair(store)
    token = connect(store, owner).token
    legacy_message_grant(store, owner)
    before = store.path.read_bytes()
    with pytest.raises(AccessDenied, match="nudges_not_allowed"):
        action_grant(store, "nudge", token)
    assert store.local_action_status().nudge_grants == ()
    assert store.path.read_bytes() == before
    options = dict(expected_owner=owner, fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    first = store.allow_nudges(**options)
    assert type(first) is OwnerNudgeGrant and len(first.generation) == 64
    assert store.allow_nudges(**options) == first
    with sqlite3.connect(store.path) as conn:
        assert "generation" not in [row[1] for row in conn.execute("PRAGMA table_info(message_grants)")]
    reopened = OwnerAccess(store.root, clock=lambda: clock[0])
    assert action_grant(reopened, "nudge", token) == first
    assert reopened.local_action_status().nudge_grants == (first,)
    with pytest.raises(AccessDenied, match="nudges_not_allowed"):
        action_grant(store, "nudge", token, fleet_uid=OTHER_FLEET)
    with pytest.raises(AccessDenied, match="nudge_binding_changed"):
        store.allow_nudges(**{**options, "actor_uid": OTHER_ACTOR})
    store.revoke_nudges(expected_owner=owner, fleet_uid=FLEET, expected_grant=first)
    assert action_grant(store, "message", token)
    replacement = store.allow_nudges(**options)
    assert replacement.generation != first.generation
    with pytest.raises(AccessDenied, match="nudge_binding_changed"):
        store.revoke_nudges(expected_owner=owner, fleet_uid=FLEET, expected_grant=first)
    assert store.current_nudge_grant(expected_owner=owner, fleet_uid=FLEET) == replacement
    store.revoke_messages(expected_owner=owner, fleet_uid=FLEET)
    assert action_grant(store, "nudge", token) == replacement
    store.revoke_owner(expected_revision=owner.revision)
    with pytest.raises(AccessDenied):
        action_grant(store, "nudge", token)
    current = pair(store)
    with pytest.raises(AccessDenied, match="nudges_not_allowed"):
        store.current_nudge_grant(expected_owner=current, fleet_uid=FLEET)


@pytest.mark.parametrize("change", ["host", "principal", "expired", "rotated"])
def test_nudge_requires_current_reader_and_host(access, change):
    store, clock = access
    owner = pair(store)
    session = connect(store, owner).reader
    store.allow_nudges(expected_owner=owner, fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    before = store.path.read_bytes()
    if change == "expired":
        clock[0] += SESSION_SECONDS + 1
    elif change == "rotated":
        renew(store, session, owner)
        before = store.path.read_bytes()
    with pytest.raises(AccessDenied):
        action_grant(store, "nudge", session.token, OTHER if change == "principal" else OWNER,
                     host_uid="foreign-host" if change == "host" else None)
    assert store.path.read_bytes() == before


def test_feedback_grants_are_independent_durable_generations_without_message_migration(access):
    from claudlobby.plane.owner_access import OwnerFeedbackGrant
    store, clock = access
    owner = pair(store)
    token = connect(store, owner).token
    legacy_message_grant(store, owner)
    before = store.path.read_bytes()
    with pytest.raises(AccessDenied, match="feedback_not_allowed"):
        action_grant(store, "feedback", token)
    assert store.local_action_status().feedback_grants == ()
    assert store.path.read_bytes() == before
    options = dict(expected_owner=owner, fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    first = store.allow_feedback(**options)
    assert type(first) is OwnerFeedbackGrant and len(first.generation) == 64
    assert store.allow_feedback(**options) == first
    with sqlite3.connect(store.path) as conn:
        assert "generation" not in [row[1] for row in conn.execute("PRAGMA table_info(message_grants)")]
    reopened = OwnerAccess(store.root, clock=lambda: clock[0])
    assert action_grant(reopened, "feedback", token) == first
    assert reopened.local_action_status().feedback_grants == (first,)
    with pytest.raises(AccessDenied, match="feedback_not_allowed"):
        action_grant(store, "feedback", token, fleet_uid=OTHER_FLEET)
    with pytest.raises(AccessDenied, match="feedback_binding_changed"):
        store.allow_feedback(**{**options, "actor_uid": OTHER_ACTOR})
    store.revoke_feedback(expected_owner=owner, fleet_uid=FLEET, expected_grant=first)
    assert action_grant(store, "message", token)
    replacement = store.allow_feedback(**options)
    assert replacement.generation != first.generation
    with pytest.raises(AccessDenied, match="feedback_binding_changed"):
        store.revoke_feedback(expected_owner=owner, fleet_uid=FLEET, expected_grant=first)
    assert store.current_feedback_grant(expected_owner=owner, fleet_uid=FLEET) == replacement
    store.revoke_messages(expected_owner=owner, fleet_uid=FLEET)
    assert action_grant(store, "feedback", token) == replacement
    store.revoke_owner(expected_revision=owner.revision)
    with pytest.raises(AccessDenied):
        action_grant(store, "feedback", token)
    current = pair(store)
    with pytest.raises(AccessDenied, match="feedback_not_allowed"):
        store.current_feedback_grant(expected_owner=current, fleet_uid=FLEET)


@pytest.mark.parametrize("change", ["host", "principal", "expired", "rotated"])
def test_feedback_requires_current_reader_and_host(access, change):
    store, clock = access
    owner = pair(store)
    session = connect(store, owner).reader
    store.allow_feedback(expected_owner=owner, fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    before = store.path.read_bytes()
    if change == "expired":
        clock[0] += SESSION_SECONDS + 1
    elif change == "rotated":
        renew(store, session, owner)
        before = store.path.read_bytes()
    with pytest.raises(AccessDenied):
        action_grant(store, "feedback", session.token, OTHER if change == "principal" else OWNER,
                     host_uid="foreign-host" if change == "host" else None)
    assert store.path.read_bytes() == before


def _older_version(monkeypatch):
    """The access file as a version reads it that knows nothing of answers."""
    from claudlobby.plane import owner_access, owner_replacement
    kinds = {kind: held for kind, held in owner_access._ACTION_GRANTS.items() if kind != "answer"}
    real = OwnerAccess._has_grants
    monkeypatch.setattr(owner_access, "_ACTION_GRANTS", kinds)
    monkeypatch.setattr(OwnerAccess, "_has_grants",
                        staticmethod(lambda conn, kind: kind in kinds and real(conn, kind)))
    monkeypatch.setattr(owner_replacement, "_ENDS_WITH_A_CONNECTION", tuple(
        table for table in owner_replacement._ENDS_WITH_A_CONNECTION if table != "answer_grants"))


def test_answering_is_a_permission_of_its_own_and_appears_only_when_it_is_given(access):
    from claudlobby.plane.owner_access import OwnerAnswerGrant
    store, _ = access
    owner = pair(store)
    token = connect(store, owner).token
    binding = dict(expected_owner=owner, fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    store.allow_actions(actions=("message", "nudge", "feedback"), **binding)
    before = store.path.read_bytes()
    with pytest.raises(AccessDenied, match="answers_not_allowed"):
        action_grant(store, "answer", token)
    assert store.local_action_status().answer_grants == () and store.path.read_bytes() == before
    with sqlite3.connect(store.path) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='answer_grants'").fetchall()

    message, first = store.allow_actions(actions=("message", "answer"), **binding)
    assert type(first) is OwnerAnswerGrant and first.generation != message.generation
    assert action_grant(store, "answer", token) == first == store.allow_answers(**binding)
    assert store.local_action_status().answer_grants == (first,)
    with pytest.raises(AccessDenied, match="answers_not_allowed"):
        action_grant(store, "answer", token, fleet_uid=OTHER_FLEET)

    store.revoke_answers(expected_owner=owner, fleet_uid=FLEET, expected_grant=first)
    with pytest.raises(AccessDenied, match="answers_not_allowed"):
        action_grant(store, "answer", token)
    assert store.allow_answers(**binding).generation != first.generation
    store.revoke_owner(expected_revision=owner.revision)
    with pytest.raises(AccessDenied):
        action_grant(store, "answer", token)


def test_taking_back_writing_ends_answering_with_it_or_neither(access):
    store, _ = access
    owner = pair(store)
    connect(store, owner)
    binding = dict(expected_owner=owner, fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    message, answer = store.allow_actions(actions=("message", "answer"), **binding)
    _, elsewhere = store.allow_actions(actions=("message", "answer"), **{**binding, "fleet_uid": OTHER_FLEET})
    ends = dict(expected_owner=owner, fleet_uid=FLEET, expected_grant=message)
    before = store.local_action_status()
    for shown in (None, replace(answer, generation="0" * 64)):  # not what stands: allowed meanwhile, or another one
        with pytest.raises(AccessDenied, match="answer_binding_changed"):
            store.revoke_messages(**ends, expected_answers=shown)
        assert store.local_action_status() == before
    store.revoke_messages(**ends, expected_answers=answer)
    after = store.local_action_status()
    assert [grant.fleet_uid for grant in after.message_grants] == [OTHER_FLEET] and after.answer_grants == (elsewhere,)
    store.allow_messages(**binding)
    assert store.local_action_status().answer_grants == (elsewhere,), "writing alone never brings answering back"


def test_a_version_without_answers_still_reads_the_file_and_what_it_ends_stays_ended(access, monkeypatch):
    store, _ = access
    owner = pair(store)
    connect(store, owner)
    store.prepare_first_fleet()
    binding = dict(expected_owner=owner, fleet_uid=FLEET, actor_uid=ACTOR, actor_alias=ALIAS)
    message, _answer = store.allow_actions(actions=("message", "answer"), **binding)
    with monkeypatch.context() as older:
        _older_version(older)
        store.validate_storage()
        assert store.local_status() == (owner, (message,))
        assert store.allow_messages(**binding) == message
        store.replacement().end(expected=store.replacement().connection())
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT count(*) FROM answer_grants").fetchone() == (1,), "the older one leaves the row"
    again = pair(store)
    token = connect(store, again).token
    assert store.local_action_status().answer_grants == ()
    with pytest.raises(AccessDenied, match="answers_not_allowed"):
        action_grant(store, "answer", token)
