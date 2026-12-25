"""Synthetic native/local authority only; no browser or live issuer proof."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
import sqlite3

import pytest

from claudlobby.plane.owner_access import ACTION_DENIALS, AccessDenied, AccessUnavailable, OwnerAccess, _digest
from claudlobby.plane.session_assertion import SessionAttestation
from tests.connected_session import pair
from tests.test_plane_owner_workspace import local, proposed, OWNER, OTHER, USER, ORIGIN, call, _LOCAL_OPERATOR_FIXTURE
from tests.test_host_owner import terminal


@pytest.fixture
def connected(local):
    access, workspace, owner, clock = local
    binding = workspace.confirm(expected_proposal=proposed(local))
    store = access.connected()
    store.initialize(expected_owner=owner)
    return store, access, workspace, binding, clock


def evidence(store, clock, challenge=None):
    c = challenge or store.begin(OWNER)
    return SessionAttestation(c.expected, int(clock[0]), int(clock[0]) + 120, USER)


def admit(store, token, binding, principal=OWNER):
    return store.authorize(token, principal, host_uid=binding.owner.host_uid, operational_origin=ORIGIN)


def lent_session(store, clock):
    return store.issue(replace(evidence(store, clock, store.begin(OWNER, lent=True)), lent=True), OWNER)


def renew(store, token, binding):
    return store.renew(token, OWNER, host_uid=binding.owner.host_uid, operational_origin=ORIGIN)


@pytest.mark.parametrize("asked", [True, False])
def test_a_session_is_always_of_the_kind_that_was_asked_for(connected, asked):
    store, access, _, binding, clock = connected
    challenge = store.begin(OWNER, lent=asked)
    with sqlite3.connect(access.path) as conn:
        kept = conn.execute("SELECT digest FROM connected_challenges").fetchall()
    assert kept == [("lent:" * asked + _digest(challenge.expected.nonce),)]
    said = evidence(store, clock, challenge)
    with pytest.raises(AccessDenied, match="connected_session_denied"):
        store.issue(replace(said, lent=not asked), OWNER)
    session = store.issue(replace(said, lent=asked), OWNER)  # the refusal used nothing up
    assert session.admission.lent is asked
    with pytest.raises(AccessDenied):
        store.expected(challenge.expected.nonce, OWNER)  # each challenge opens one session


def test_a_lent_session_is_refused_wherever_nobody_said_it_may(connected):
    store, access, _, binding, clock = connected
    session = lent_session(store, clock)
    target = dict(host_uid=binding.owner.host_uid, operational_origin=ORIGIN)
    with pytest.raises(AccessDenied, match="connected_session_denied"):
        admit(store, session.token, binding)
    assert store.authorize(session.token, OWNER, lent=True, **target) == session.admission
    assert session.admission.lent
    fleet = "fleet_" + "1" * 32
    for kind, refusal in ACTION_DENIALS.items():
        with pytest.raises(AccessDenied) as refused:
            store.authorize_action(kind, session.token, OWNER, fleet_uid=fleet, **target)
        # Of the two it may do, the refusal is the person's missing permission; the rest it may not ask for.
        assert refused.value.code == (refusal if kind in {"message", "answer"} else "connected_session_denied")


def test_a_lent_session_keeps_its_kind_and_is_over_after_twelve_hours(connected):
    store, _, _, binding, clock = connected
    session, start = lent_session(store, clock), clock[0]
    while clock[0] < start + 12 * 60 * 60 - 900 - 600:
        clock[0] += 600
        session = renew(store, session.token, binding)
        assert session.admission.lent and session.admission.created_at == start
        with pytest.raises(AccessDenied):
            admit(store, session.token, binding)
    clock[0] = start + 12 * 60 * 60 - 901
    session = renew(store, session.token, binding)
    assert session.admission.expires_at == start + 12 * 60 * 60 - 1
    clock[0] += 1
    with pytest.raises(AccessDenied):
        renew(store, session.token, binding)
    where = dict(host_uid=binding.owner.host_uid, operational_origin=ORIGIN, lent=True)
    assert store.authorize(session.token, OWNER, **where)  # a refused renewal leaves the last one to its own end
    clock[0] = start + 12 * 60 * 60 - 1
    with pytest.raises(AccessDenied):
        store.authorize(session.token, OWNER, **where)


def test_a_lent_row_that_lasts_past_twelve_hours_is_unavailable(connected):
    store, access, _, binding, clock = connected
    session = lent_session(store, clock)
    with sqlite3.connect(access.path) as conn:
        conn.execute("UPDATE connected_sessions SET created_at=?,expires_at=?",
                     (clock[0] - 12 * 60 * 60, clock[0] + 1))
    with pytest.raises(AccessUnavailable):
        store.authorize(session.token, OWNER, host_uid=binding.owner.host_uid, operational_origin=ORIGIN, lent=True)


def test_an_older_version_finds_no_lent_session_and_its_sign_out_removes_it(connected):
    store, access, _, binding, clock = connected
    session, other = lent_session(store, clock), store.issue(evidence(store, clock), OWNER)
    with sqlite3.connect(access.path) as conn:
        kept = {row[0] for row in conn.execute("SELECT digest FROM connected_sessions")}
        # What every version before this one asks for.
        assert not conn.execute("SELECT * FROM connected_sessions WHERE digest=?", (_digest(session.token),)).fetchall()
    assert kept == {"lent:" + _digest(session.token), _digest(other.token)}
    store.end(session.token, OWNER, host_uid=binding.owner.host_uid, operational_origin=ORIGIN)
    with sqlite3.connect(access.path) as conn:
        assert conn.execute("SELECT digest FROM connected_sessions").fetchall() == [(_digest(other.token),)]
    assert admit(store, other.token, binding) == other.admission


def test_what_stands_is_the_active_owner_and_their_active_link(connected):
    store, access, workspace, binding, _ = connected

    def standing():
        with access._connection() as conn:
            return store.standing(conn)
    assert standing() == (binding.owner.revision, store._snapshot(binding))
    access.revoke_owner(expected_revision=binding.owner.revision)
    with pytest.raises(AccessDenied, match="setup_denied"):
        standing()
    owner = pair(access)  # paired again: the link still belongs to the pairing before
    with pytest.raises(AccessDenied, match="setup_denied"):
        standing()
    workspace.revoke(expected_binding=binding, expected_owner=owner)
    with pytest.raises(AccessDenied, match="setup_denied"):
        standing()


def test_optional_read_never_initializes(local):
    access, *_ = local
    before = access.path.read_bytes()
    with pytest.raises(AccessUnavailable):
        access.connected().begin(OWNER)
    assert before == access.path.read_bytes()


def test_no_binding_no_session_and_partial_schema_never_repairs(local):
    access, _, owner, _ = local
    store = access.connected(); store.initialize(expected_owner=owner)
    with pytest.raises(AccessDenied):
        store.begin(OWNER)
    with sqlite3.connect(access.path) as conn:
        conn.execute("DROP TABLE connected_sessions")
    with pytest.raises(AccessUnavailable):
        store.initialize(expected_owner=owner)


def test_combined_initialization_prepares_missing_workspace_only_explicitly(local):
    access, _, owner, _ = local
    with sqlite3.connect(access.path) as conn:
        for table in ("workspace_metadata", "workspace_challenges", "workspace_bindings"):
            conn.execute(f"DROP TABLE {table}")
    before = access.path.read_bytes()
    with pytest.raises(AccessUnavailable):
        access.connected().initialize(expected_owner=owner)
    assert access.path.read_bytes() == before
    access.connected().initialize(expected_owner=owner, prepare_workspace=True)
    assert access.workspace().status() == ("absent", None)
    with sqlite3.connect(access.path) as conn:
        for table in ("workspace_challenges", "workspace_bindings", "connected_challenges", "connected_sessions"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    after = access.path.read_bytes()
    access.connected().initialize(expected_owner=owner, prepare_workspace=True)
    assert access.path.read_bytes() == after
    assert access.local_action_status().owner == owner


@pytest.mark.parametrize("partial", ["workspace", "connected"])
def test_combined_initialization_partial_schema_rolls_back(local, partial):
    access, _, owner, _ = local
    with sqlite3.connect(access.path) as conn:
        if partial == "workspace":
            conn.execute("DROP TABLE workspace_bindings")
        else:
            for table in ("workspace_metadata", "workspace_challenges", "workspace_bindings"):
                conn.execute(f"DROP TABLE {table}")
            conn.execute("CREATE TABLE connected_metadata(singleton INTEGER PRIMARY KEY, version INTEGER)")
            conn.execute("INSERT INTO connected_metadata VALUES(1,1)")
    before = access.path.read_bytes()
    with pytest.raises(AccessUnavailable):
        access.connected().initialize(expected_owner=owner, prepare_workspace=True)
    assert access.path.read_bytes() == before


def test_combined_initialization_preserves_retained_authority(connected):
    store, access, workspace, binding, clock = connected
    session = store.issue(evidence(store, clock), OWNER)
    challenge = store.begin(OWNER)
    before = access.path.read_bytes()
    store.initialize(expected_owner=binding.owner, prepare_workspace=True)
    assert access.path.read_bytes() == before
    assert workspace.status() == ("active", binding)
    assert admit(store, session.token, binding) == session.admission
    assert store.expected(challenge.expected.nonce, OWNER) == challenge.expected
    assert access.current_grant() == binding.owner


def test_one_use_hash_only_read_credential(connected):
    store, access, _, binding, clock = connected
    attestation = evidence(store, clock)
    session = store.issue(attestation, OWNER)
    assert admit(store, session.token, binding) == session.admission
    with pytest.raises(AccessDenied):
        store.issue(attestation, OWNER)
    with pytest.raises(AccessDenied):
        admit(store, attestation.expected.nonce, binding)
    with sqlite3.connect(access.path) as conn:
        row = conn.execute("SELECT digest FROM connected_sessions").fetchone()
        assert row == (_digest(session.token),)
        assert conn.execute("SELECT count(*) FROM connected_challenges").fetchone()[0] == 0
    assert session.token.encode() not in access.path.read_bytes()
    assert attestation.expected.nonce.encode() not in access.path.read_bytes()
    assert "token=" not in repr(session)


def test_competing_issue_consumes_once(connected):
    store, _, _, binding, clock = connected
    e = evidence(store, clock)
    def attempt(_):
        try:
            return store.issue(e, OWNER)
        except AccessDenied:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert sum(r is not None for r in results) == 1
    admit(store, next(r.token for r in results if r), binding)


@pytest.mark.parametrize("ahead, works", [(-3, True), (0, True), (2, True), (5, True), (6, False)])
def test_a_website_clock_a_little_off_still_opens_a_session(connected, ahead, works):
    store, _, _, binding, clock = connected
    note = evidence(store, clock)
    note = replace(note, issued_at=note.issued_at + ahead, expires_at=note.expires_at + ahead)
    if works:
        session = store.issue(note, OWNER)
        assert session.admission.created_at == clock[0]
        admit(store, session.token, binding)
    else:
        with pytest.raises(AccessDenied):
            store.issue(note, OWNER)


def test_a_note_from_a_slow_website_clock_ends_when_it_says(connected):
    store, _, _, _, clock = connected
    note = evidence(store, clock)
    note = replace(note, issued_at=note.issued_at - 3, expires_at=note.expires_at - 3)
    clock[0] = note.expires_at
    with pytest.raises(AccessDenied):
        store.issue(note, OWNER)
    clock[0] -= 1
    assert store.issue(note, OWNER).token


@pytest.mark.parametrize("change", ["principal", "origin", "host"])
def test_bound_reader_refusals(connected, change):
    store, _, _, binding, clock = connected
    session = store.issue(evidence(store, clock), OWNER)
    with pytest.raises(AccessDenied):
        store.authorize(session.token, OTHER if change == "principal" else OWNER,
            host_uid="host_" + "f"*32 if change == "host" else binding.owner.host_uid,
            operational_origin="https://wrong.example" if change == "origin" else ORIGIN)


def test_host_local_rotation_no_assertion_and_logout_only_one_session(connected):
    store, access, _, binding, clock = connected
    first = store.issue(evidence(store, clock), OWNER)
    second = store.issue(evidence(store, clock), OWNER)
    clock[0] += 2
    renewed = store.renew(first.token, OWNER, host_uid=binding.owner.host_uid, operational_origin=ORIGIN)
    with pytest.raises(AccessDenied):
        admit(store, first.token, binding)
    admit(store, renewed.token, binding)
    store.end(renewed.token, OWNER, host_uid=binding.owner.host_uid, operational_origin=ORIGIN)
    with pytest.raises(AccessDenied):
        admit(store, renewed.token, binding)
    admit(store, second.token, binding)


def test_renewals_end_thirty_days_after_the_sign_in(connected, monkeypatch):
    import claudlobby.plane.owner_connected as module
    store, access, _, binding, clock = connected
    assert module.SESSION_LIMIT_SECONDS == 30 * 24 * 60 * 60
    monkeypatch.setattr(module, "SESSION_LIMIT_SECONDS", 2000)
    where = {"host_uid": binding.owner.host_uid, "operational_origin": ORIGIN}
    signed_in = clock[0]
    session = store.issue(evidence(store, clock), OWNER)
    for later in (800, 800, 399):
        clock[0] += later
        session = store.renew(session.token, OWNER, **where)
        assert (session.admission.created_at, session.admission.expires_at) == (signed_in, clock[0] + 900)
        assert admit(store, session.token, binding) == session.admission
    clock[0] = signed_in + 2000
    with pytest.raises(AccessDenied):
        store.renew(session.token, OWNER, **where)
    # The refusal took nothing away: the session runs to its own end, and a new sign-in starts another count.
    assert admit(store, session.token, binding) == session.admission
    again = store.issue(evidence(store, clock), OWNER)
    assert again.admission.created_at == clock[0]
    store.renew(again.token, OWNER, **where)
    clock[0] = session.admission.expires_at
    with pytest.raises(AccessDenied):
        admit(store, session.token, binding)


@pytest.mark.parametrize("final", [2000, 1599])
def test_a_renewal_that_ends_outside_its_time_keeps_the_session(connected, monkeypatch, final):
    import claudlobby.plane.owner_connected as module
    store, access, _, binding, clock = connected
    monkeypatch.setattr(module, "SESSION_LIMIT_SECONDS", 2000)
    where = {"host_uid": binding.owner.host_uid, "operational_origin": ORIGIN}
    signed_in = clock[0]
    session = store.issue(evidence(store, clock), OWNER)
    for later in (800, 800):
        clock[0] += later
        session = store.renew(session.token, OWNER, **where)
    clock[0] = signed_in + 1999
    samples = iter([clock[0], clock[0], signed_in + final])
    access._clock = lambda: next(samples)
    with pytest.raises(AccessDenied):
        store.renew(session.token, OWNER, **where)
    access._clock = lambda: clock[0]
    assert admit(store, session.token, binding) == session.admission


def test_a_clock_set_back_before_the_last_renewal_admits_nothing(connected):
    store, access, _, binding, clock = connected
    session = store.issue(evidence(store, clock), OWNER)
    clock[0] += 600
    renewed = store.renew(session.token, OWNER, host_uid=binding.owner.host_uid, operational_origin=ORIGIN)
    clock[0] -= 1
    with pytest.raises(AccessDenied):
        admit(store, renewed.token, binding)
    store.issue(evidence(store, clock), OWNER)
    with sqlite3.connect(access.path) as conn:
        assert conn.execute("SELECT count(*) FROM connected_sessions").fetchone() == (1,)


@pytest.mark.parametrize("start,end", [(0, 899), (0, 30 * 24 * 60 * 60 + 901), (1, 0)])
def test_a_session_row_with_impossible_times_is_unavailable(connected, start, end):
    store, access, _, binding, clock = connected
    session = store.issue(evidence(store, clock), OWNER)
    with sqlite3.connect(access.path) as conn:
        conn.execute("UPDATE connected_sessions SET created_at=?,expires_at=?", (clock[0] + start, clock[0] + end))
    with pytest.raises(AccessUnavailable):
        admit(store, session.token, binding)


def test_revoked_generation_and_repaired_owner_cannot_revive(connected):
    store, access, workspace, binding, clock = connected
    session = store.issue(evidence(store, clock), OWNER)
    workspace.revoke(expected_binding=binding, expected_owner=binding.owner)
    with pytest.raises(AccessDenied):
        admit(store, session.token, binding)
    new_binding = workspace.confirm(expected_proposal=proposed((access, workspace, binding.owner, clock)))
    assert new_binding.generation != binding.generation
    with pytest.raises(AccessDenied):
        admit(store, session.token, new_binding)
    current = store.issue(evidence(store, clock), OWNER)
    access.revoke_owner(expected_revision=binding.owner.revision)
    with pytest.raises(AccessDenied):
        admit(store, current.token, new_binding)
    p = access.begin_pairing(OWNER)
    access.confirm_pairing(p.token, expected_principal=OWNER)
    with pytest.raises(AccessDenied):
        admit(store, current.token, new_binding)


@pytest.mark.parametrize("final", [1800000120.0, 1799999999.0])
def test_final_issue_time_refusal_rolls_back_nonce_and_session(connected, final):
    store, access, _, _, clock = connected
    e = evidence(store, clock)
    samples = iter([clock[0], clock[0], final])
    access._clock = lambda: next(samples)
    with pytest.raises(AccessDenied):
        store.issue(e, OWNER)
    access._clock = lambda: clock[0]
    assert store.expected(e.expected.nonce, OWNER) == e.expected
    with sqlite3.connect(access.path) as conn:
        assert conn.execute("SELECT count(*) FROM connected_sessions").fetchone()[0] == 0


def test_final_renew_time_failure_keeps_original(connected):
    store, access, _, binding, clock = connected
    s = store.issue(evidence(store, clock), OWNER)
    samples = iter([clock[0], clock[0], s.admission.expires_at])
    access._clock = lambda: next(samples)
    with pytest.raises(AccessDenied):
        store.renew(s.token, OWNER, host_uid=binding.owner.host_uid, operational_origin=ORIGIN)
    access._clock = lambda: clock[0]
    admit(store, s.token, binding)


def test_init_cli_preview_refusal_then_explicit_initialize(local, monkeypatch):
    access, _, _, _ = local
    t = terminal(monkeypatch, iter(["NO\n"]))
    assert call(access, "initialize-connected") == 4
    assert "No binding, session or action grant" in t.getvalue()
    t = terminal(monkeypatch, iter(["INITIALIZE-CONNECTED\n"]))
    assert call(access, "initialize-connected") == 0
    assert "optional connected read-session storage" in t.getvalue()


@pytest.mark.parametrize("answers,rc", [(["NO\n"], 4),
    (["INITIALIZE-WORKSPACE\n", "NO\n"], 4),
    (["INITIALIZE-WORKSPACE\n", "INITIALIZE-CONNECTED\n"], 0)])
def test_combined_cli_requires_both_confirmations_before_writes(local, monkeypatch, answers, rc):
    access, _, _, _ = local
    with sqlite3.connect(access.path) as conn:
        for table in ("workspace_metadata", "workspace_challenges", "workspace_bindings"):
            conn.execute(f"DROP TABLE {table}")
    before = access.path.read_bytes()
    output = terminal(monkeypatch, iter(answers))
    assert call(access, "initialize-connected", "--prepare-workspace") == rc
    assert "No binding, session or action grant" in output.getvalue()
    assert "workspace authority and connected read-session storage" in output.getvalue()
    if rc:
        assert access.path.read_bytes() == before
    else:
        assert access.workspace().status() == ("absent", None)


def test_combined_cli_owner_change_during_confirmation_refuses(local, monkeypatch):
    access, _, owner, _ = local
    snapshots = []
    def answers():
        yield "INITIALIZE-WORKSPACE\n"
        access.revoke_owner(expected_revision=owner.revision)
        snapshots.append(access.path.read_bytes())
        yield "INITIALIZE-CONNECTED\n"
    terminal(monkeypatch, answers())
    assert call(access, "initialize-connected", "--prepare-workspace") == 4
    assert access.path.read_bytes() == snapshots[0]


@pytest.mark.skipif(os.name != "posix", reason="controlling terminal requires POSIX")
def test_real_private_terminal_initialization_and_refusal(local):
    from tests.test_host_owner_terminal import _command
    access, _, _, _ = local
    rc, text = _command(access.root, "initialize-connected", [("Type INITIALIZE-CONNECTED", "NO")], bootstrap=_LOCAL_OPERATOR_FIXTURE)
    assert rc == 4 and "No binding, session or action grant" in text
    rc, text = _command(access.root, "initialize-connected", [("Type INITIALIZE-CONNECTED", "INITIALIZE-CONNECTED")], bootstrap=_LOCAL_OPERATOR_FIXTURE)
    assert rc == 0 and "storage initialized" in text
    with sqlite3.connect(access.path) as conn:
        assert conn.execute("SELECT count(*) FROM connected_sessions").fetchone()[0] == 0
    before = access.path.read_bytes()
    rc, text = _command(access.root, "initialize-connected", [
        ("Type INITIALIZE-WORKSPACE", "INITIALIZE-WORKSPACE"),
        ("Type INITIALIZE-CONNECTED", "INITIALIZE-CONNECTED"),
    ], bootstrap=_LOCAL_OPERATOR_FIXTURE, args=("--prepare-workspace",), on_prompt=lambda _: (
        access.path.read_bytes() == before or pytest.fail("storage changed before consent completed")))
    assert rc == 0 and "workspace authority and connected read-session storage" in text
    assert access.path.read_bytes() == before


def test_a_new_ask_replaces_the_oldest_one_and_no_session(connected):
    store, _, _, binding, clock = connected
    session = store.issue(evidence(store, clock), OWNER)
    asks = [store.begin(OWNER, lent=bool(number % 2)) for number in range(33)]  # both kinds share the room
    with pytest.raises(AccessDenied):
        store.expected(asks[0].expected.nonce, OWNER)
    for ask in asks[1:]:
        assert store.expected(ask.expected.nonce, OWNER) == ask.expected
    store.issue(evidence(store, clock, asks[2]), OWNER)
    admit(store, session.token, binding)


def test_capacity_refusal_keeps_challenge_and_full_retained_binding_is_checked(connected, monkeypatch):
    import claudlobby.plane.owner_connected as module
    store, access, _, binding, clock = connected
    monkeypatch.setattr(module, "MAX_SESSIONS", 1)
    first = store.issue(evidence(store, clock), OWNER)
    e = evidence(store, clock)
    with pytest.raises(AccessUnavailable):
        store.issue(e, OWNER)
    assert store.expected(e.expected.nonce, OWNER) == e.expected
    # Even syntactically valid metadata alteration without a generation change
    # cannot move a retained credential to another account.
    with sqlite3.connect(access.path) as conn:
        conn.execute("UPDATE workspace_bindings SET subject=? WHERE revision=?", ("00000000-0000-4000-8000-000000000004", binding.revision))
    with pytest.raises(AccessDenied):
        admit(store, first.token, binding)


def test_preparation_state_is_read_only_and_partial_schema_refuses(local):
    access, _, owner, _ = local
    before = access.path.read_bytes()
    assert access.connected().preparation_state() == "absent"
    assert access.path.read_bytes() == before
    access.connected().initialize(expected_owner=owner)
    assert access.connected().preparation_state() == "ready"
    with sqlite3.connect(access.path) as conn:
        conn.execute("DROP TABLE connected_sessions")
    before = access.path.read_bytes()
    with pytest.raises(AccessUnavailable): access.connected().preparation_state()
    assert access.path.read_bytes() == before
