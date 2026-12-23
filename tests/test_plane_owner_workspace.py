"""Optional local authority, synthetic verified evidence; no ingress/network calls."""
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import UUID

import pytest

from claudlobby.__main__ import main
from claudlobby.commands import host_owner
from claudlobby.plane.ids import ensure_host_uid
from claudlobby.plane.owner_access import AccessDenied, AccessUnavailable, OwnerAccess, PrincipalRef, _digest
from claudlobby.plane.owner_workspace import link_code
from claudlobby.plane.workspace_assertion import WorkspaceAttestation
from tests.connected_session import ISSUER, ORIGIN, OWNER
from tests.test_host_owner import terminal

# Synthetic owner databases have no native operator ancestry. Keep the real PTY,
# consent prompts and authority writes; only supply that external fixture fact.
_LOCAL_OPERATOR_FIXTURE = """
import sys
from claudlobby.commands import operator_context
operator_context.require_operator_context = lambda root=None: None
from claudlobby.__main__ import main
raise SystemExit(main(sys.argv[1:]))
"""

OTHER = PrincipalRef("tailscale:controlplane.tailscale.com", "1002")
USER = "00000000-0000-4000-8000-000000000001"
WORKSPACE = "00000000-0000-4000-8000-000000000002"
JTI = "00000000-0000-4000-8000-000000000003"


@pytest.fixture
def local(tmp_path, monkeypatch):
    for name in host_owner._GENERATED:
        monkeypatch.delenv(name, raising=False)
    ensure_host_uid(tmp_path / "state")
    clock = [1800000000.0]
    access = OwnerAccess.initialize(tmp_path, clock=lambda: clock[0])
    challenge = access.begin_pairing(OWNER)
    grant = access.confirm_pairing(challenge.token, expected_principal=OWNER)
    workspace = access.workspace()
    workspace.initialize(expected_owner=grant)
    return access, workspace, grant, clock


def proposed(local):
    _access, workspace, owner, _clock = local
    challenge = workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN)
    # Issued by the clock `stage` checks, after the challenge exists, as a real website signs:
    # a time read before `begin` can fall a second behind the challenge on a real clock.
    issued = int(workspace.access._now())
    attestation = WorkspaceAttestation(ISSUER, USER, WORKSPACE, owner.host_uid,
                                      challenge.nonce, ORIGIN, issued, issued + 120, JTI)
    return workspace.stage(attestation, OWNER)


def call(access, action, *extra):
    return main(["--root", str(access.root), "host", "owner", action, *extra])


def test_optional_schema_absent_is_unavailable_and_the_pairing_still_reads(tmp_path):
    ensure_host_uid(tmp_path / "state")
    access = OwnerAccess.initialize(tmp_path)
    pair = access.begin_pairing(OWNER)
    owner = access.confirm_pairing(pair.token, expected_principal=OWNER)
    with pytest.raises(AccessUnavailable):
        access.workspace().status()
    assert access.current_grant() == owner
    assert "workspace_metadata" not in {r[0] for r in sqlite3.connect(access.path).execute("SELECT name FROM sqlite_master")}


def test_initialization_requires_current_native_pairing(local):
    access, workspace, owner, _ = local
    with pytest.raises(AccessDenied):
        workspace.initialize(expected_owner=replace(owner, revision=0))
    before = access.path.read_bytes()
    with pytest.raises(AccessDenied):
        access.connected().initialize(expected_owner=replace(owner, revision=0), prepare_workspace=True)
    assert access.path.read_bytes() == before
    access.revoke_owner(expected_revision=owner.revision)
    p = access.begin_pairing(PrincipalRef("other-verifier", "human-001"))
    new = access.confirm_pairing(p.token, expected_principal=p.principal)
    with pytest.raises(AccessDenied, match="workspace_native_owner_required"):
        workspace.initialize(expected_owner=new)
    before = access.path.read_bytes()
    with pytest.raises(AccessDenied, match="workspace_native_owner_required"):
        access.connected().initialize(expected_owner=new, prepare_workspace=True)
    assert access.path.read_bytes() == before
    assert access.current_grant() == new


def test_expected_uses_current_challenge_not_untrusted_token_values(local):
    _, workspace, owner, _ = local
    c = workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN)
    assert asdict(workspace.expected(c.nonce, OWNER)) == {
        "issuer": ISSUER, "host_uid": owner.host_uid, "nonce": c.nonce,
        "operational_origin": ORIGIN, "allow_loopback_http": False}
    with pytest.raises(AccessDenied):
        workspace.expected(c.nonce, OTHER)


@pytest.mark.parametrize("field,value", [("issuer", "https://wrong.example.test"),
    ("operational_origin", "https://wrong.example.test"), ("host_uid", "host_" + "f"*32),
    ("subject", "not-uuid"), ("issued_at", True), ("expires_at", 1800000121)])
def test_staging_refuses_mismatch_without_consuming(local, field, value):
    p = proposed(local)
    with pytest.raises(AccessDenied):
        local[1].stage(replace(p.attestation, **{field: value}), OWNER)
    assert local[1].inspect(p.nonce) == p


def test_metadata_immutable_and_digest_only_no_sessions_or_grants(local):
    access, workspace, _, _ = local
    p = proposed(local)
    assert workspace.stage(p.attestation, OWNER) == p
    with pytest.raises(AccessDenied, match="workspace_proposal_changed"):
        workspace.stage(replace(p.attestation, jti=USER), OWNER)
    with sqlite3.connect(access.path) as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
        row = conn.execute("SELECT digest,proposal FROM workspace_challenges").fetchone()
        assert p.nonce not in ''.join(row)
        assert 'nonce' not in json.loads(row[1])
    binding = workspace.confirm(expected_proposal=p)
    UUID(binding.generation)
    assert binding.revision == 1 and binding.workspace_id == WORKSPACE
    assert workspace.status() == ("active", binding)
    status = access.local_action_status()
    assert status.message_grants == status.nudge_grants == status.feedback_grants == ()
    with sqlite3.connect(access.path) as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM workspace_challenges").fetchone()[0] == 0


def test_one_use_clears_competitors_and_fresh_store_cannot_replay(local):
    access, workspace, _, clock = local
    p = proposed(local)
    competitor = proposed(local)
    binding = workspace.confirm(expected_proposal=p)
    fresh = OwnerAccess(access.root, clock=lambda: clock[0]).workspace()
    for candidate in (p, competitor):
        with pytest.raises(AccessDenied):
            fresh.confirm(expected_proposal=candidate)
    assert fresh.status()[1] == binding
    with pytest.raises(AccessDenied, match="workspace_already_bound"):
        fresh.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN)


@pytest.mark.parametrize("delta", [-1, 120])
def test_expiry_and_clock_rollback_refuse_without_binding(local, delta):
    p = proposed(local)
    local[3][0] += delta
    with pytest.raises(AccessDenied):
        local[1].confirm(expected_proposal=p)
    local[3][0] = 1800000000
    assert local[1].status() == ("absent", None)


def test_owner_revision_change_invalidates_staged_proposal_and_bound_workspace(local):
    access, workspace, owner, _ = local
    p = proposed(local)
    binding = workspace.confirm(expected_proposal=p)
    access.revoke_owner(expected_revision=owner.revision)
    pair = access.begin_pairing(OWNER)
    new_owner = access.confirm_pairing(pair.token, expected_principal=OWNER)
    assert workspace.status() == ("stale-owner", binding)
    with pytest.raises(AccessDenied):
        workspace.confirm(expected_proposal=p)
    with pytest.raises(AccessDenied):
        workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN)
    workspace.revoke(expected_binding=binding, expected_owner=new_owner)
    new = workspace.confirm(expected_proposal=proposed(local))
    assert new.owner == new_owner and new.generation != binding.generation


def test_revoke_reallow_generation_fences_old_preview_without_touching_the_pairing(local):
    access, workspace, owner, _ = local
    first = workspace.confirm(expected_proposal=proposed(local))
    revoked = workspace.revoke(expected_binding=first, expected_owner=owner)
    assert not revoked.active and revoked.revision == 2
    current = workspace.confirm(expected_proposal=proposed(local))
    assert current.revision == 3 and current.generation != first.generation
    with pytest.raises(AccessDenied):
        workspace.revoke(expected_binding=first, expected_owner=owner)
    assert workspace.status() == ("active", current)
    assert access.current_grant() == owner


def test_staged_preview_race_and_transaction_failure_roll_back(local):
    access, workspace, _, _ = local
    p = proposed(local)
    with pytest.raises(AccessDenied):
        workspace.confirm(expected_proposal=replace(p, expires_at=p.expires_at-1))
    with sqlite3.connect(access.path) as conn:
        conn.execute("CREATE TRIGGER fail_consume BEFORE DELETE ON workspace_challenges BEGIN SELECT RAISE(ABORT,'fixture'); END")
    with pytest.raises(AccessUnavailable):
        workspace.confirm(expected_proposal=p)
    assert workspace.status() == ("absent", None)
    assert workspace.inspect(p.nonce) == p


def test_a_new_ask_replaces_the_oldest_one_and_expired_ones_go(local):
    access, workspace, _, clock = local
    awaiting_yes = proposed(local)
    asks = []
    for _ in range(33):
        clock[0] += 1
        asks.append(workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN).nonce)
    def kept():
        with sqlite3.connect(access.path) as conn:
            return {row[0] for row in conn.execute("SELECT digest FROM workspace_challenges")}
    assert kept() == {_digest(nonce) for nonce in (awaiting_yes.nonce, *asks[2:])}
    assert workspace.inspect(awaiting_yes.nonce) == awaiting_yes
    clock[0] += 300
    last = workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN)
    assert kept() == {_digest(last.nonce)}


def test_partial_schema_never_repaired_and_the_pairing_unchanged(local):
    access, workspace, owner, _ = local
    with sqlite3.connect(access.path) as conn:
        conn.execute("DROP TABLE workspace_bindings")
    with pytest.raises(AccessUnavailable):
        workspace.initialize(expected_owner=owner)
    assert access.current_grant() == owner


def test_cli_preview_refusal_and_confirmation_no_secret_echo(local, monkeypatch, capsys):
    access, workspace, _, _ = local
    # CLI's independent clock is wall time; use wall-time synthetic proposal.
    local[3][0] = time.time()
    p = proposed(local)
    code = link_code(p.digest)
    terminal(monkeypatch, iter([code + "\n", "NO\n"]))
    assert call(access, "confirm-workspace") == 4
    assert workspace.status()[0] == "absent"
    output = terminal(monkeypatch, iter([f" {code[:4]} {code[4:]}\n", "BIND-WORKSPACE\n"]))
    assert call(access, "confirm-workspace") == 0
    assert all(v in output.getvalue() for v in (USER, WORKSPACE, ISSUER, ORIGIN, OWNER.subject))
    assert p.nonce not in output.getvalue() + capsys.readouterr().out
    assert call(access, "workspace-status", "--json") == 0
    assert json.loads(capsys.readouterr().out)["data"]["state"] == "active"


def test_cli_nonterminal_and_generated_presence_refuse(local, monkeypatch):
    access = local[0]
    monkeypatch.setattr(host_owner.sys.stdin, "isatty", lambda: False)
    for verb in ("initialize-workspace", "confirm-workspace", "revoke-workspace"):
        assert call(access, verb) == 4
        assert call(access, verb, "--json") == 2
    monkeypatch.setenv("BOT_SERVICE", "")
    assert call(access, "workspace-status", "--json") == 4


@pytest.mark.skipif(os.name != "posix", reason="owner local console requires a POSIX terminal")
def test_real_terminal_confirms_and_refuses_without_issuing_authority(local):
    """Actual private PTY drives shipped console/getpass, synthetic DB only."""
    from tests.test_host_owner_terminal import _command
    access, workspace, _, clock = local
    clock[0] = time.time()
    p = proposed(local)
    for answer, expected_rc in (("NO", 4), ("BIND-WORKSPACE", 0)):
        rc, output = _command(access.root, "confirm-workspace", [
            ("Type the eight-digit code", link_code(p.digest)),
            ("Type BIND-WORKSPACE", answer),
        ], bootstrap=_LOCAL_OPERATOR_FIXTURE)
        assert rc == expected_rc, output
        assert p.nonce not in output
        clock[0] = time.time()
        assert workspace.status()[0] == ("active" if expected_rc == 0 else "absent")
        if expected_rc == 4:
            assert workspace.inspect(p.nonce) == p
    with sqlite3.connect(access.path) as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
    status = access.local_action_status()
    assert status.message_grants == status.nudge_grants == status.feedback_grants == ()


@pytest.mark.parametrize("boundary", ["expired", "rollback"])
def test_confirmation_rechecks_final_write_time(local, monkeypatch, boundary):
    access, workspace, _, clock = local
    p = proposed(local)
    original = clock[0]
    final = p.expires_at if boundary == "expired" else original - 1
    ticks = iter([original, original, final])
    monkeypatch.setattr(access, "_now", lambda: next(ticks, final))
    with pytest.raises(AccessDenied, match="workspace_request_expired"):
        workspace.confirm(expected_proposal=p)
    monkeypatch.setattr(access, "_now", lambda: original)
    assert workspace.status() == ("absent", None)
    assert workspace.inspect(p.nonce) == p


def test_previous_binding_is_frozen_in_proposal_and_confirmation(local):
    _, workspace, owner, _ = local
    first = workspace.confirm(expected_proposal=proposed(local))
    previous = workspace.revoke(expected_binding=first, expected_owner=owner)
    p = proposed(local)
    assert p.previous_state == "revoked" and p.previous_binding == previous
    assert workspace.inspect(p.nonce) == p
    changed = replace(previous, generation=JTI)
    with pytest.raises(AccessDenied, match="workspace_proposal_changed"):
        workspace.confirm(expected_proposal=replace(p, previous_binding=changed))
    assert workspace.status() == ("revoked", previous)
    assert workspace.confirm(expected_proposal=p).revision == previous.revision + 1


def test_cli_displays_prior_binding_from_same_immutable_preview(local, monkeypatch):
    access, workspace, owner, clock = local
    clock[0] = time.time()
    first = workspace.confirm(expected_proposal=proposed(local))
    previous = workspace.revoke(expected_binding=first, expected_owner=owner)
    p = proposed(local)
    output = terminal(monkeypatch, iter([link_code(p.digest) + "\n", "NO\n"]))
    assert call(access, "confirm-workspace") == 4
    text = output.getvalue()
    assert "Previous workspace binding:" in text
    assert '"state": "revoked"' in text
    assert f'"revision": {previous.revision}' in text
    assert previous.generation in text


def test_clock_correction_allows_inspection_and_local_revocation(local):
    access, workspace, owner, clock = local
    binding = workspace.confirm(expected_proposal=proposed(local))
    clock[0] -= 3600
    assert workspace.status() == ("active", binding)
    revoked = workspace.revoke(expected_binding=binding, expected_owner=owner)
    assert not revoked.active and revoked.changed_at == clock[0]
    assert workspace.status()[0] == "revoked"


@pytest.mark.parametrize("timestamp", [-1, float("inf")])
def test_invalid_retained_binding_timestamp_is_unavailable(local, timestamp):
    access, workspace, _, _ = local
    workspace.confirm(expected_proposal=proposed(local))
    with sqlite3.connect(access.path) as conn:
        conn.execute("UPDATE workspace_bindings SET changed_at=?", (timestamp,))
    with pytest.raises(AccessUnavailable):
        workspace.status()


def test_workspace_status_effective_flag_preserves_retained_history(local, capsys):
    access, workspace, owner, _ = local
    binding = workspace.confirm(expected_proposal=proposed(local))
    access.revoke_owner(expected_revision=owner.revision)
    assert call(access, "workspace-status", "--json") == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["state"] == "stale-owner" and data["effective_active"] is False
    assert data["binding"]["active"] is True
    assert data["binding"]["generation"] == binding.generation


def test_workspace_errors_offer_local_remedies_not_repairing(local, monkeypatch, capsys):
    access, workspace, _, clock = local
    p = proposed(local)
    # CLI uses wall time; this deliberately expired synthetic assertion is denied.
    with sqlite3.connect(access.path) as conn:
        conn.execute("UPDATE workspace_challenges SET created_at=1,expires_at=2")
    tty = terminal(monkeypatch, iter([link_code(p.digest) + "\n"] * 3))
    assert call(access, "confirm-workspace") == 4
    error = capsys.readouterr().err
    assert tty.getvalue().count("or its time ran out. Check the code your page shows now.") == 2
    assert "or its time ran out. Nothing was approved" in error and "the code your page shows then" in error
    assert "pairing again" not in error
    with sqlite3.connect(access.path) as conn:
        conn.execute("DROP TABLE workspace_bindings")
    assert call(access, "workspace-status", "--json") == 6
    error = json.loads(capsys.readouterr().out)["error"]["message"]
    assert "initialize-workspace" in error and "optional schema" in error


def test_final_write_time_cannot_precede_delayed_assertion_issue(local, monkeypatch):
    access, workspace, owner, clock = local
    created = clock[0]
    challenge = workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN)
    clock[0] += 20
    attestation = WorkspaceAttestation(ISSUER, USER, WORKSPACE, owner.host_uid,
        challenge.nonce, ORIGIN, int(clock[0]), int(clock[0]) + 120, JTI)
    p = workspace.stage(attestation, OWNER)
    clock[0] += 1
    final = created + 2  # after challenge creation, before signed statement validity
    ticks = iter([clock[0], clock[0], final])
    monkeypatch.setattr(access, "_now", lambda: next(ticks, final))
    with pytest.raises(AccessDenied, match="workspace_request_expired"):
        workspace.confirm(expected_proposal=p)
    monkeypatch.setattr(access, "_now", lambda: clock[0])
    assert workspace.status() == ("absent", None)
    assert workspace.inspect(p.nonce) == p


@pytest.mark.parametrize("ahead, works", [(-6, False), (-5, True), (-2, True), (0, True), (2, True), (5, True), (6, False)])
def test_a_website_clock_a_little_off_still_links(local, ahead, works):
    _, workspace, owner, clock = local
    clock[0] = int(clock[0]) + 0.95  # the website signs in whole seconds; this clock has fractions
    challenge = workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN)
    signed = int(clock[0]) + ahead
    note = WorkspaceAttestation(ISSUER, USER, WORKSPACE, owner.host_uid, challenge.nonce, ORIGIN, signed, signed + 120, JTI)
    if not works:
        with pytest.raises(AccessDenied, match="workspace_attestation_mismatch"):
            workspace.stage(note, OWNER)
        return
    staged = workspace.stage(note, OWNER)
    assert staged.expires_at == signed + 120, "the note's end is not stretched"
    found = workspace.inspect_code(link_code(staged.digest))
    clock[0] = staged.expires_at
    with pytest.raises(AccessDenied, match="workspace_request_expired"):
        workspace.confirm(expected_proposal=found)
    clock[0] -= 1
    assert workspace.confirm(expected_proposal=found).active


def test_a_link_is_approved_right_away_when_the_website_clock_is_ahead(local):
    _, workspace, owner, clock = local
    challenge = workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN)
    signed = int(clock[0]) + 5
    staged = workspace.stage(WorkspaceAttestation(ISSUER, USER, WORKSPACE, owner.host_uid, challenge.nonce, ORIGIN,
                                                  signed, signed + 120, JTI), OWNER)
    assert workspace.confirm(expected_proposal=workspace.inspect_code(link_code(staged.digest))).active


@pytest.mark.parametrize("rejection", ["expired", "unknown", "malformed", "unstaged", "expires-at-bind"])
def test_guided_workspace_recovery_requires_new_code_and_fresh_bind(local, monkeypatch, rejection):
    access, workspace, owner, clock = local
    first = proposed(local)
    if rejection == "expired":
        clock[0] = first.expires_at
    elif rejection == "unknown":
        first = replace(first, nonce="A" * 43)
    elif rejection == "malformed":
        first = replace(first, nonce="not a code")
    elif rejection == "unstaged":
        first = replace(first, nonce=workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN).nonce)
    codes = iter([first.nonce, first.nonce, "new"])
    fresh = []
    reads = []
    def read_code(*args, **kwargs):
        code = next(codes)
        reads.append(code)
        if rejection == "unstaged" and len(reads) == 2:
            workspace.stage(replace(first.attestation, nonce=code), OWNER)
        if code == "new":
            fresh.append(proposed(local))
            return fresh[-1].nonce
        return code
    monkeypatch.setattr(host_owner, "_challenge", read_code)
    answers = iter((["BIND-WORKSPACE\n"] if rejection == "expires-at-bind" else []) +
                   ["RETRY\n", "RETRY\n", "BIND-WORKSPACE\n"])
    tty = terminal(monkeypatch, answers)
    original_read = tty.readline
    def answer(size=-1):
        value = original_read(size)
        if rejection == "expires-at-bind" and value == "BIND-WORKSPACE\n" and not fresh:
            clock[0] = first.expires_at
        return value
    tty.readline = answer
    result = host_owner._confirm_workspace(access, tty, owner, recover=True)
    assert result.data["state"] == "active"
    state, binding = workspace.status()
    assert state == "active" and binding.owner == owner and binding.revision == 1
    assert binding.changed_at >= fresh[-1].created_at
    assert access.current_grant() == owner
    assert "pairing again" not in tty.getvalue()
    assert first.nonce not in tty.getvalue() and fresh[-1].nonce not in tty.getvalue()


@pytest.mark.parametrize("answer", ["CANCEL\n", "", "anything\n"])
def test_guided_workspace_recovery_cancel_never_binds(local, monkeypatch, answer):
    from claudlobby.command_result import CommandFailure
    access, workspace, owner, clock = local
    p = proposed(local)
    clock[0] = p.expires_at
    monkeypatch.setattr(host_owner, "_challenge", lambda *a, **k: p.nonce)
    tty = terminal(monkeypatch, iter([answer]))
    with pytest.raises(CommandFailure, match="cancelled"):
        host_owner._confirm_workspace(access, tty, owner, recover=True)
    assert workspace.status() == ("absent", None)
    assert access.current_grant() == owner


def test_guided_workspace_hidden_input_eof_cancels(local, monkeypatch):
    from claudlobby.command_result import CommandFailure
    access, workspace, owner, _ = local
    def eof(*args, **kwargs):
        raise EOFError
    monkeypatch.setattr(host_owner, "_challenge", eof)
    with pytest.raises(CommandFailure, match="cancelled"):
        host_owner._confirm_workspace(access, terminal(monkeypatch, iter([])), owner, recover=True)
    assert workspace.status() == ("absent", None)


def test_guided_workspace_retry_refuses_changed_owner(local, monkeypatch):
    from claudlobby.command_result import CommandFailure
    access, workspace, owner, clock = local
    p = proposed(local)
    clock[0] = p.expires_at
    monkeypatch.setattr(host_owner, "_challenge", lambda *a, **k: p.nonce)
    tty = terminal(monkeypatch, iter([]))
    def changed(size=-1):
        access.revoke_owner(expected_revision=owner.revision)
        return "RETRY\n"
    tty.readline = changed
    with pytest.raises(CommandFailure, match="owner changed"):
        host_owner._confirm_workspace(access, tty, owner, recover=True)
    assert workspace.status() == ("absent", None)


def test_guided_workspace_retry_refuses_changed_binding(local, monkeypatch):
    from claudlobby.command_result import CommandFailure
    access, workspace, owner, clock = local
    p = proposed(local)
    clock[0] = p.expires_at
    monkeypatch.setattr(host_owner, "_challenge", lambda *a, **k: p.nonce)
    tty = terminal(monkeypatch, iter([]))
    changed_binding = []
    def changed(size=-1):
        changed_binding.append(workspace.confirm(expected_proposal=proposed(local)))
        return "RETRY\n"
    tty.readline = changed
    with pytest.raises(CommandFailure, match="binding changed"):
        host_owner._confirm_workspace(access, tty, owner, recover=True)
    assert workspace.status() == ("active", changed_binding[0])


# ---- the eight digits a page shows and the terminal asks for ----

def test_the_code_is_worked_out_the_same_way_on_the_website():
    """The website keeps a copy of this file and its own copy of the function; the digits must agree."""
    samples = json.loads((Path(__file__).parent / "fixtures/workspace_link_codes.json").read_text())
    assert len(samples) >= 3 and any(sample["code"].startswith("0") for sample in samples)
    for sample in samples:
        assert _digest(sample["request"]) == sample["digest"]
        assert link_code(sample["digest"]) == sample["code"]


def test_a_code_finds_its_own_request_and_approves_only_that_one(local):
    _, workspace, _, clock = local
    mine = proposed(local)
    clock[0] += 1
    other = proposed(local)
    found = workspace.inspect_code(link_code(mine.digest))
    assert found.nonce is None and found.attestation.nonce is None
    assert replace(found, nonce=mine.nonce, attestation=mine.attestation) == mine
    # Neither the code nor the digest stands in for the request's own nonce.
    for wrong in (link_code(mine.digest), mine.digest):
        with pytest.raises(AccessDenied):
            workspace.inspect(wrong)
    with pytest.raises(AccessDenied, match="workspace_proposal_changed"):
        workspace.confirm(expected_proposal=replace(found, digest=other.digest))
    with pytest.raises(AccessDenied, match="workspace_proposal_changed"):
        workspace.confirm(expected_proposal=replace(mine, digest=other.digest))
    # Without its nonce, all the rest of what was shown must still be what is stored.
    for changed in ({"expires_at": found.expires_at + 1}, {"created_at": found.created_at - 1},
                    {"attestation": replace(found.attestation, workspace_id=JTI)},
                    {"attestation": replace(found.attestation, subject=JTI)}):
        with pytest.raises(AccessDenied, match="workspace_proposal_changed"):
            workspace.confirm(expected_proposal=replace(found, **changed))
    assert workspace.confirm(expected_proposal=found).workspace_id == WORKSPACE


@pytest.mark.parametrize("code", ["", "1234567", "123456789", "1234567a", "١٢٣٤٥٦٧٨", "1234 567", None, 12345678])
def test_only_eight_plain_digits_are_a_code(local, code):
    with pytest.raises(AccessDenied, match="invalid_credential"):
        local[1].inspect_code(code)


def test_a_code_is_refused_unstaged_expired_unknown_or_shared(local, monkeypatch):
    from claudlobby.plane import owner_workspace
    _, workspace, _, clock = local
    asked = workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN)
    with pytest.raises(AccessDenied, match="workspace_proposal_missing"):
        workspace.inspect_code(link_code(_digest(asked.nonce)))
    p = proposed(local)
    wrong = f"{(int(link_code(p.digest)) + 1) % 10**8:08d}"
    with pytest.raises(AccessDenied, match="workspace_request_expired"):
        workspace.inspect_code(wrong)
    with monkeypatch.context() as shared:
        shared.setattr(owner_workspace, "link_code", lambda digest: "00000001")
        with pytest.raises(AccessDenied, match="workspace_code_shared"):
            workspace.inspect_code("00000001")
    clock[0] = p.expires_at
    with pytest.raises(AccessDenied, match="workspace_request_expired"):
        workspace.inspect_code(link_code(p.digest))
    assert workspace.status() == ("absent", None)


def test_the_command_asks_again_for_a_wrong_or_late_code_and_stops_after_three(local, monkeypatch, capsys):
    access, workspace, owner, clock = local
    first = proposed(local)
    good = link_code(first.digest)
    wrong = f"{(int(good) + 1) % 10**8:08d}"

    # The request ran out while the person read it: the next code is asked for, and a waiting one is never shown.
    later = []
    def answers():
        yield wrong + "\n"
        yield good + "\n"
        clock[0] = first.expires_at
        later.append(proposed(local))
        yield "BIND-WORKSPACE\n"
        assert link_code(later[0].digest) not in tty.getvalue()
        yield link_code(later[0].digest) + "\n"
        yield "BIND-WORKSPACE\n"
    script = answers()
    tty = terminal(monkeypatch, script)
    assert host_owner._confirm_workspace(access, tty, owner).data["state"] == "active"
    assert workspace.status()[1].workspace_id == WORKSPACE
    assert tty.getvalue().count("No waiting request has that code, or its time ran out.") == 2

    workspace.revoke(expected_binding=workspace.status()[1], expected_owner=owner)
    proposed(local)
    from claudlobby.command_result import CommandFailure
    with pytest.raises(CommandFailure, match="Nothing was approved"):
        host_owner._confirm_workspace(access, terminal(monkeypatch, iter(["1\n", wrong + "\n", "x\n"])), owner)
    with pytest.raises(CommandFailure, match="cancelled"):
        host_owner._confirm_workspace(access, terminal(monkeypatch, iter(["\n"])), owner)
    assert workspace.status()[0] == "revoked"


def test_the_command_uses_neither_of_two_requests_with_one_code(local, monkeypatch):
    from claudlobby.command_result import CommandFailure
    from claudlobby.plane import owner_workspace
    access, workspace, owner, _ = local
    proposed(local)
    proposed(local)
    monkeypatch.setattr(owner_workspace, "link_code", lambda digest: "00000001")
    tty = terminal(monkeypatch, iter(["0000 0001\n", "\n"]))
    with pytest.raises(CommandFailure, match="cancelled"):
        host_owner._confirm_workspace(access, tty, owner)
    assert "Two waiting requests have that code, so neither was used." in tty.getvalue()
    assert workspace.status() == ("absent", None)


def test_the_command_takes_a_code_again_that_came_before_the_website_finished(local, monkeypatch):
    access, workspace, owner, _ = local
    asked = workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN)
    code = link_code(_digest(asked.nonce))
    def answers():
        yield code + "\n"
        issued = int(access._now())
        workspace.stage(WorkspaceAttestation(ISSUER, USER, WORKSPACE, owner.host_uid, asked.nonce, ORIGIN,
                                             issued, issued + 120, JTI), OWNER)
        yield code + "\n"
        yield "BIND-WORKSPACE\n"
    tty = terminal(monkeypatch, answers())
    assert host_owner._confirm_workspace(access, tty, owner).data["state"] == "active"
    assert "The website hasn't finished sending that request." in tty.getvalue()


@pytest.mark.skipif(os.name != "posix", reason="owner local console requires a POSIX terminal")
@pytest.mark.parametrize("paste", ["{code}\nBIND-WORKSPACE\n", "{code}" + " " * 24 + "BIND-WORKSPACE\n",
                                   "{code}\n" + "BIND-WORKSPACE\n" * 3])
def test_a_paste_at_the_code_question_never_answers_the_next_one(local, paste):
    """The yes is typed after the details are on screen, or it is no yes."""
    from tests.test_host_owner_terminal import _command
    access, workspace, _, clock = local
    clock[0] = time.time()
    p = proposed(local)
    typed = paste.format(code=link_code(p.digest))
    dialogue = [("Type the eight-digit code", typed.removesuffix("\n"))]
    if typed.startswith(link_code(p.digest) + "\n"):
        dialogue.append(("Type BIND-WORKSPACE", "NO"))
    else:
        dialogue.append(("That isn't eight digits.", ""))
    rc, output = _command(access.root, "confirm-workspace", dialogue, bootstrap=_LOCAL_OPERATOR_FIXTURE)
    assert rc == 4 and "cancelled" in output, output
    clock[0] = time.time()
    assert workspace.status() == ("absent", None) and workspace.inspect(p.nonce) == p


@pytest.mark.skipif(os.name != "posix", reason="owner local console requires a POSIX terminal")
def test_a_long_line_or_unreadable_bytes_are_one_wrong_code(local):
    from tests.test_host_owner_terminal import _command
    access, workspace, _, clock = local
    clock[0] = time.time()
    p = proposed(local)
    for wrong in ("https://example.test/" + "x" * 100, "\udcff" * 8):
        rc, output = _command(access.root, "confirm-workspace", [
            ("Type the eight-digit code", wrong), ("That isn't eight digits.", link_code(p.digest)),
            ("Type BIND-WORKSPACE", "NO")], bootstrap=_LOCAL_OPERATOR_FIXTURE)
        assert rc == 4 and "cancelled" in output, output
    assert workspace.status() == ("absent", None)


def test_the_command_says_a_link_exists_before_asking_for_a_code(local, monkeypatch, capsys):
    access, workspace, owner, _ = local
    workspace.confirm(expected_proposal=proposed(local))
    def refused():
        output = terminal(monkeypatch, iter([]))
        assert call(access, "confirm-workspace") == 4
        assert "already has a workspace link" in capsys.readouterr().err
        assert "eight-digit" not in output.getvalue()
    refused()
    # Also one from an earlier pairing: it is in the way of a new link until it is ended here.
    access.revoke_owner(expected_revision=owner.revision)
    access.confirm_pairing(access.begin_pairing(OWNER).token, expected_principal=OWNER)
    refused()


def test_the_link_state_is_for_exactly_this_website_page_account_and_workspace(local):
    access, workspace, owner, _ = local
    mine = {"issuer": ISSUER, "operational_origin": ORIGIN, "subject": USER, "workspace_id": WORKSPACE}
    assert workspace.link_state(OWNER, **mine) == ("not_linked", owner.host_uid)
    proposed(local)
    assert workspace.link_state(OWNER, **mine)[0] == "not_linked", "waiting is not linked"
    binding = workspace.confirm(expected_proposal=proposed(local))
    assert workspace.link_state(OWNER, **mine) == ("linked", owner.host_uid)
    for name, value in (("issuer", "https://other.example.test"), ("operational_origin", "https://other.example.test"),
                        ("subject", JTI), ("workspace_id", JTI)):
        assert workspace.link_state(OWNER, **{**mine, name: value})[0] == "other_link", name
    with pytest.raises(AccessDenied):
        workspace.link_state(OTHER, **mine)
    # Paired again: the old link serves nothing and is in the way of a new one until it is ended here.
    access.revoke_owner(expected_revision=owner.revision)
    again = access.confirm_pairing(access.begin_pairing(OWNER).token, expected_principal=OWNER)
    assert workspace.link_state(OWNER, **mine)[0] == "other_link"
    workspace.revoke(expected_binding=binding, expected_owner=again)
    assert workspace.link_state(OWNER, **mine)[0] == "not_linked"
