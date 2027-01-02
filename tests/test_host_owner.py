"""Local owner command effects against disposable authority only."""

from contextlib import contextmanager
import io
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import application_messages
from claudlobby.__main__ import main
from claudlobby.commands import host_owner
from claudlobby.plane.ids import ensure_host_uid
from claudlobby.plane.db import db_file
from claudlobby.plane.owner_access import AccessDenied, OwnerAccess, PrincipalRef
from tests.connected_session import connect, pair


PRINCIPAL = PrincipalRef("test-verifier", "human-001")


@pytest.fixture
def owner(tmp_path, monkeypatch):
    for name in host_owner._GENERATED:
        monkeypatch.delenv(name, raising=False)
    ensure_host_uid(tmp_path / "state")
    return OwnerAccess.initialize(tmp_path)


def call(store, action, *args):
    return main(["--root", str(store.root), "host", "owner", action, *args])


def terminal(monkeypatch, answers):
    output = io.StringIO()
    output.readline = lambda size=-1: next(answers)

    @contextmanager
    def opened(root):
        yield output

    monkeypatch.setattr(host_owner, "_terminal", opened)
    return output


def unit_ancestry_refuses(monkeypatch):
    """A selected host whose native ancestry places this process in a managed
    unit, with a terminal on stdin that must not open first. Returns the roots
    the operator-context check received."""
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands import operator_context

    roots = []

    def inside_a_unit(root=None):
        roots.append(root)
        raise CommandFailure("conflict", "operation requires an operator shell outside a managed unit")

    def console(*args, **kwargs):
        pytest.fail("the terminal opened before unit ancestry was read")

    monkeypatch.setattr(operator_context, "require_operator_context", inside_a_unit)
    monkeypatch.setattr(host_owner.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(host_owner, "io", SimpleNamespace(FileIO=console, TextIOWrapper=io.TextIOWrapper))
    return roots


def test_status_does_not_initialize_or_mint_identity(tmp_path, capsys):
    assert call(OwnerAccess(tmp_path), "status", "--json") == 6
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == "host.owner.status"
    assert not list(tmp_path.iterdir())


def test_hidden_pairing_serve_flag_dispatches_only_to_foreground_server(tmp_path, monkeypatch, capsys):
    from claudlobby.plane import owner_server
    calls = []
    monkeypatch.setattr(owner_server, "serve", lambda *args, **kwargs: calls.append((args, kwargs)))
    argv = ["--root", str(tmp_path), "host", "owner", "serve", "--origin", "https://host.example.test",
            "--tailscale", "/synthetic/tailscale", "--bootstrap-pairing-origin", "https://plane.example.test"]
    assert main(argv) == 0
    assert calls[0][1]["pairing_origin"] == "https://plane.example.test"
    assert not list(tmp_path.iterdir())
    calls.clear()
    assert main(argv + ["--workspace-issuer", "https://site.example.test", "--workspace-origin", "https://plane.example.test"]) == 2
    assert not calls and not list(tmp_path.iterdir())
    with pytest.raises(SystemExit) as stopped:
        main(["host", "owner", "serve", "--help"])
    assert stopped.value.code == 0
    assert "--bootstrap-pairing-origin" not in capsys.readouterr().out


def test_pairing_flag_never_enters_managed_service_command(tmp_path):
    import sys
    from claudlobby.plane.owner_service import service_command
    command = service_command(tmp_path, tmp_path / "claudlobby", {
        "origin": "https://host.example.test", "tailscale": sys.executable,
        "bootstrap_pairing_origin": "https://plane.example.test"})
    assert "--bootstrap-pairing-origin" not in command
    assert "https://plane.example.test" not in command


def test_managed_service_command_leaves_an_unset_origin_to_the_server(tmp_path):
    import sys
    from claudlobby.plane.owner_service import service_command
    assert service_command(tmp_path, tmp_path / "claudlobby", {"origin": None, "tailscale": sys.executable}) == [
        str(tmp_path / "claudlobby"), "--root", str(tmp_path), "host", "owner", "serve", "--tailscale", sys.executable]
    with pytest.raises(ValueError, match="canonical external HTTPS origin"):
        service_command(tmp_path, tmp_path / "claudlobby", {"origin": "http://host.example.test", "tailscale": sys.executable})


def test_status_reports_pairing_then_revocation_without_secret(owner, capsys):
    challenge = owner.begin_pairing(PRINCIPAL)
    grant = owner.confirm_pairing(challenge.token, expected_principal=PRINCIPAL)
    assert call(owner, "status", "--json") == 0
    output = capsys.readouterr().out
    data = json.loads(output)["data"]
    assert data["state"] == "paired"
    assert data["owner"]["revision"] == grant.revision
    assert data["message_grants"] == []
    assert challenge.token not in output
    owner.revoke_owner(expected_revision=grant.revision)
    assert call(owner, "status", "--json") == 0
    assert json.loads(capsys.readouterr().out)["data"]["state"] == "revoked"


@pytest.mark.parametrize("action", ["initialize", "confirm", "revoke", "bind-source", "setup", "connect", "disconnect"])
def test_changes_require_terminal_and_reject_json(owner, monkeypatch, action):
    monkeypatch.setattr(host_owner.sys.stdin, "isatty", lambda: False)
    assert call(owner, action) == 4
    assert call(owner, action, "--json") == 2
    assert owner.current_grant() is None


@pytest.mark.parametrize("action", ["initialize", "confirm", "revoke", "bind-source", "setup", "connect", "disconnect"])
def test_changes_read_unit_ancestry_before_the_terminal(owner, monkeypatch, capsys, action):
    # No selector variables and a terminal on stdin: unit ancestry refuses,
    # before the terminal opens.
    roots = unit_ancestry_refuses(monkeypatch)
    assert call(owner, action) == 4
    assert "outside a managed unit" in capsys.readouterr().err
    assert [Path(root).resolve() for root in roots] == [owner.root.resolve()]
    assert owner.current_grant() is None


@pytest.mark.parametrize("marker", host_owner._GENERATED)
def test_generated_selectors_refuse_before_access(owner, monkeypatch, marker):
    monkeypatch.setenv(marker, "")
    monkeypatch.setattr(OwnerAccess, "current_grant", lambda *a: pytest.fail("read attempted"))
    assert call(owner, "status") == 4
    assert call(owner, "setup") == 4


def test_explicit_host_scope_required(owner, monkeypatch):
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(owner.root))
    assert main(["host", "owner", "status"]) == 2
    assert main(["--root", str(owner.root), "--fleet", "example", "host", "owner", "status"]) == 2
    assert main(["--root", str(owner.root), "--seed", "host", "owner", "status"]) == 2


def test_initialize_requires_exact_confirmation(tmp_path, monkeypatch):
    ensure_host_uid(tmp_path / "state")
    store = OwnerAccess(tmp_path)
    terminal(monkeypatch, iter(["no\n"]))
    assert call(store, "initialize") == 4
    assert not store.path.exists()
    terminal(monkeypatch, iter(["INITIALIZE\n"]))
    assert call(store, "initialize") == 0
    assert store.current_grant() is None


def test_confirmation_displays_exact_identity_without_printing_challenge(owner, monkeypatch, capsys):
    challenge = owner.begin_pairing(PRINCIPAL)
    output = terminal(monkeypatch, iter(["PAIR\n"]))
    monkeypatch.setattr(host_owner, "_challenge", lambda _: challenge.token)
    assert call(owner, "confirm") == 0
    assert owner.current_grant().principal == PRINCIPAL
    assert PRINCIPAL.subject in output.getvalue()
    captured = capsys.readouterr()
    assert challenge.token not in output.getvalue() + captured.out + captured.err
    assert call(owner, "confirm") == 4  # replay refuses before reading approval


def test_cancelled_pairing_remains_unapproved(owner, monkeypatch):
    challenge = owner.begin_pairing(PRINCIPAL)
    terminal(monkeypatch, iter(["no\n"]))
    monkeypatch.setattr(host_owner, "_challenge", lambda _: challenge.token)
    assert call(owner, "confirm") == 4
    assert owner.current_grant() is None
    assert owner.inspect_pairing(challenge.token).principal == PRINCIPAL


def test_expiry_between_preview_and_confirmation_refuses(owner, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(OwnerAccess, "_now", lambda _: now[0])
    challenge = owner.begin_pairing(PRINCIPAL)
    terminal(monkeypatch, iter([]))
    monkeypatch.setattr(host_owner, "_challenge", lambda _: challenge.token)
    monkeypatch.setattr(host_owner, "_approve", lambda *a: now.__setitem__(0, challenge.expires_at))
    assert call(owner, "confirm") == 4
    assert owner.current_grant() is None


def test_revoke_invalidates_sessions_and_does_not_revoke_replacement(owner, monkeypatch):
    original = pair(owner)
    _, reader, authorization = connect(owner, original)
    assert authorization.authorize_read(reader.token, reader.principal, host_uid=original.host_uid) == original
    terminal(monkeypatch, iter(["REVOKE\n"]))
    assert call(owner, "revoke") == 0
    with pytest.raises(AccessDenied):
        authorization.authorize_read(reader.token, reader.principal, host_uid=original.host_uid)
    challenge = owner.begin_pairing(PRINCIPAL)
    owner.confirm_pairing(challenge.token, expected_principal=PRINCIPAL)

    def concurrent_repair(*args):
        owner.revoke_owner(expected_revision=owner.current_grant().revision)
        fresh = owner.begin_pairing(PRINCIPAL)
        owner.confirm_pairing(fresh.token, expected_principal=PRINCIPAL)

    monkeypatch.setattr(host_owner, "_approve", concurrent_repair)
    assert call(owner, "revoke") == 4
    assert owner.current_grant().active


def test_credential_arguments_are_never_accepted_or_echoed(owner, capsys):
    with pytest.raises(SystemExit) as exc:
        call(owner, "confirm", "--json", "--token", "private-pairing-value")
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "private-pairing-value" not in output.out + output.err
    assert json.loads(output.out)["command"] == "host.owner.confirm"


def test_hidden_input_failure_is_not_allowed_to_echo(owner, monkeypatch):
    terminal(monkeypatch, iter([]))

    def insecure_input(*a, **k):
        import warnings
        warnings.warn("hidden input unavailable", host_owner.getpass.GetPassWarning)
        pytest.fail("fallback continued")

    monkeypatch.setattr(host_owner.getpass, "getpass", insecure_input)
    assert call(owner, "confirm") == 4
    assert owner.current_grant() is None


# Independent activation fixtures use the real frozen config/Plane and runtime
# admission, with an explicitly synthetic release identity/native supervisor.
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_releases import installed  # noqa: F401
from tests.test_task_read_cli import active  # noqa: F401
from tests.test_message_write_cli import _human
from claudlobby.operation_context import resolve_task_mutation_context


@pytest.fixture
def message_owner(active, monkeypatch):
    root, host = active
    _human(monkeypatch, host.installation)
    for name in host_owner._GENERATED:
        monkeypatch.delenv(name, raising=False)
    store = OwnerAccess.initialize(root)
    challenge = store.begin_pairing(PRINCIPAL)
    grant = store.confirm_pairing(challenge.token, expected_principal=PRINCIPAL)
    ctx = resolve_task_mutation_context(root=root, fleet="example", operator_alias="human:local-owner", package=host.package)
    return store, host, grant, ctx



def test_owner_grant_preview_binds_git_configuration_without_a_fake_release(message_owner):
    from dataclasses import replace
    from claudlobby.command_result import CommandFailure
    from claudlobby.standalone.installation import Installation
    from claudlobby.runtime_admission import GitCurrentRuntime

    store, _host, owner, ctx = message_owner
    # Reuse the real owner/Plane identity fixture. This isolates the preview's
    # provenance binding; current Git identity loading is tested by its owner.
    installation = Installation(store.root.parent / "installation", store.root)
    current = GitCurrentRuntime(installation, "a" * 40, "b" * 64, {})
    paths = ctx.context.paths
    preview = host_owner._grant_preview(paths, store, "example", ctx.caller.alias, current)
    assert "release" not in preview
    assert (preview["revision"], preview["config_fingerprint"]) == (current.revision, current.config_fingerprint)
    assert preview["owner"] == owner and preview["actor_uid"] == ctx.caller.uid
    args = SimpleNamespace(target_fleet="example", actor=ctx.caller.alias)
    assert host_owner._approved_action_context(args, paths, store, preview, current).caller == ctx.caller
    changed = replace(current, config_fingerprint="c" * 64)
    with pytest.raises(CommandFailure, match="changed"):
        host_owner._approved_action_context(args, paths, store, preview, changed)
    assert store.local_action_status().message_grants == ()


def allow(store, *extra):
    return call(store, "allow-messages", "--target-fleet", "example", "--actor", "human:local-owner", *extra)


def test_allow_actions_is_explicit_atomic_and_preserves_existing_grants(message_owner, monkeypatch):
    store, _, owner, ctx = message_owner
    original = store.allow_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                                    actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
    args = ("--target-fleet", "example", "--actor", ctx.caller.alias,
            "--capabilities", "messages", "nudges", "feedback")
    output = terminal(monkeypatch, iter(["ALLOW-ACTIONS\n"]))
    assert call(store, "allow-actions", *args) == 0
    first = store.local_action_status()
    assert first.message_grants == (original,)
    assert len(first.nudge_grants) == len(first.feedback_grants) == 1
    assert first.permission_grants == ()
    assert all(value in output.getvalue() for value in
               (owner.host_uid, ctx.fleet_uid, ctx.caller.uid, "messages", "nudges", "feedback"))
    assert output.getvalue().count("Type ALLOW-ACTIONS") == 1
    terminal(monkeypatch, iter(["ALLOW-ACTIONS\n"]))
    assert call(store, "allow-actions", *args) == 0
    assert store.local_action_status() == first


def test_allow_actions_conflict_rolls_back_other_selected_capabilities(message_owner, monkeypatch, capsys):
    store, _, owner, ctx = message_owner
    retained = store.allow_feedback(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                                    actor_uid="actor_" + uuid4().hex, actor_alias="human:another")
    terminal(monkeypatch, iter(["ALLOW-ACTIONS\n"]))
    assert call(store, "allow-actions", "--target-fleet", "example", "--actor", ctx.caller.alias,
                "--capabilities", "messages", "nudges", "feedback") == 4
    assert "feedback" in capsys.readouterr().err
    status = store.local_action_status()
    assert status.message_grants == status.nudge_grants == ()
    assert status.feedback_grants == (retained,)


def test_allow_actions_registers_once_then_requires_selected_action_confirmation(message_owner, monkeypatch):
    store, _, _, _ = message_owner
    args = ("--target-fleet", "example", "--actor", "human:new-actions", "--register-actor",
            "--capabilities", "nudges", "feedback")
    terminal(monkeypatch, iter([]))
    assert call(store, "allow-actions", *(arg for arg in args if arg != "--register-actor")) == 4
    terminal(monkeypatch, iter(["no\n"]))
    assert call(store, "allow-actions", *args) == 4
    with sqlite3.connect(db_file(store.root)) as conn:
        assert not conn.execute("SELECT 1 FROM identity_registry WHERE alias='human:new-actions'").fetchone()
    output = terminal(monkeypatch, iter(["REGISTER\n", "no\n"]))
    assert call(store, "allow-actions", *args) == 4
    assert store.local_action_status().nudge_grants == ()
    with sqlite3.connect(db_file(store.root)) as conn:
        assert conn.execute("SELECT count(*) FROM events WHERE event='operator_first_seen' "
                            "AND subject_alias='human:new-actions'").fetchone()[0] == 1
    assert output.getvalue().count("Type REGISTER") == 1
    output = terminal(monkeypatch, iter(["ALLOW-ACTIONS\n"]))
    assert call(store, "allow-actions", *args) == 0
    status = store.local_action_status()
    assert status.message_grants == status.permission_grants == ()
    assert status.nudge_grants[0].actor_alias == status.feedback_grants[0].actor_alias == "human:new-actions"
    assert "Type REGISTER" not in output.getvalue()


@pytest.mark.parametrize("capabilities", [(), ("--capabilities",), ("--capabilities", "permissions"),
                                          ("--capabilities", "messages", "messages")])
def test_allow_actions_requires_finite_explicit_unique_selection(message_owner, monkeypatch, capabilities):
    store, _, _, ctx = message_owner
    terminal(monkeypatch, iter([]))
    args = ("--target-fleet", "example", "--actor", ctx.caller.alias, *capabilities)
    if capabilities == ("--capabilities", "messages", "messages"):
        assert call(store, "allow-actions", *args) == 2
    else:
        with pytest.raises(SystemExit) as exc:
            call(store, "allow-actions", *args)
        assert exc.value.code == 2
    assert store.local_action_status().message_grants == ()


@pytest.mark.parametrize("change", ["owner", "actor", "fleet", "configuration"])
def test_allow_actions_rechecks_displayed_identity_before_batch(message_owner, monkeypatch, change):
    store, _, owner, ctx = message_owner
    terminal(monkeypatch, iter([]))
    def race(*args):
        if change == "owner":
            store.revoke_owner(expected_revision=owner.revision)
        elif change in {"actor", "fleet"}:
            with sqlite3.connect(db_file(store.root)) as conn:
                conn.execute("UPDATE identity_registry SET uid=? WHERE alias=?",
                             (change + "_" + uuid4().hex, ctx.caller.alias if change == "actor" else "example"))
        else:
            (store.root / "state/config.json").unlink()
    monkeypatch.setattr(host_owner, "_approve", race)
    assert call(store, "allow-actions", "--target-fleet", "example", "--actor", ctx.caller.alias,
                "--capabilities", "messages", "nudges") in (4, 7)
    status = store.local_action_status()
    assert status.message_grants == status.nudge_grants == ()


def test_allow_actions_keeps_local_terminal_and_scope_fences(message_owner, monkeypatch):
    store, _, _, ctx = message_owner
    args = ("--target-fleet", "example", "--actor", ctx.caller.alias, "--capabilities", "messages")
    monkeypatch.setattr(host_owner.sys.stdin, "isatty", lambda: False)
    assert call(store, "allow-actions", *args) == 4
    assert call(store, "allow-actions", *args, "--json") == 2
    assert main(["--root", str(store.root), "--fleet", "example", "host", "owner", "allow-actions", *args]) == 2
    for marker in host_owner._GENERATED:
        with monkeypatch.context() as patch:
            patch.setenv(marker, "")
            assert call(store, "allow-actions", *args) == 4
    assert store.local_action_status().message_grants == ()


def test_allow_and_revoke_display_exact_binding_and_revoke_without_active_config(message_owner, monkeypatch, capsys):
    store, host, owner, ctx = message_owner
    output = terminal(monkeypatch, iter(["ALLOW\n"]))
    assert allow(store) == 0
    grant = store.current_message_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    assert grant.actor_uid == ctx.caller.uid and grant.actor_alias == ctx.caller.alias
    assert all(value in output.getvalue() for value in (owner.principal.subject, owner.host_uid, ctx.fleet_uid, ctx.caller.uid, ctx.caller.alias))
    assert "ordinary messages only" in output.getvalue()
    # Revocation reads only retained authority; no active config or Plane needed.
    (store.root / "state/config.json").unlink()
    db_file(store.root).rename(store.root / "retained-plane")
    capsys.readouterr()
    before = store.path.read_bytes()
    assert call(store, "status", "--json") == 0
    retained = json.loads(capsys.readouterr().out)["data"]["message_grants"]
    assert len(retained) == 1
    assert retained[0]["fleet_uid"] == ctx.fleet_uid
    assert retained[0]["actor_uid"] == ctx.caller.uid
    assert retained[0]["generation"] == grant.generation
    assert call(store, "status") == 0
    assert ctx.fleet_uid in capsys.readouterr().out
    assert store.path.read_bytes() == before
    output = terminal(monkeypatch, iter(["REVOKE-MESSAGES\n"]))
    assert call(store, "revoke-messages", "--fleet-uid", ctx.fleet_uid) == 0
    assert ctx.caller.uid in output.getvalue()
    with pytest.raises(AccessDenied):
        store.current_message_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    assert store.current_grant() == owner


def test_answers_are_allowed_shown_and_taken_back_at_the_terminal(message_owner, monkeypatch, capsys):
    store, _, _, ctx = message_owner
    team = ("--target-fleet", "example", "--actor", ctx.caller.alias)
    output = terminal(monkeypatch, iter(["ALLOW-ACTIONS\n"]))
    assert call(store, "allow-actions", *team, "--capabilities", "answers") == 0
    assert "- answers: answers to questions this fleet's bots ask\n" in output.getvalue()
    status = store.local_action_status()
    assert status.message_grants == () and [grant.actor_uid for grant in status.answer_grants] == [ctx.caller.uid]
    capsys.readouterr()
    assert call(store, "status", "--json") == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["message_grants"] == [] and data["answer_grants"][0]["fleet_uid"] == ctx.fleet_uid
    assert call(store, "status") == 0 and "Answer grant: " in capsys.readouterr().out

    # With both, taking back writing says both and ends both; with writing alone its words stay as they were.
    terminal(monkeypatch, iter(["ALLOW\n"]))
    assert allow(store) == 0
    output = terminal(monkeypatch, iter(["no\n"]))
    assert call(store, "revoke-messages", "--fleet-uid", ctx.fleet_uid) == 4
    assert "Revoke both retained grants for this fleet:\nordinary messages, and answers to its bots' questions.\n" in output.getvalue()
    assert "An answer that still waits for its bot is not sent after that.\n" in output.getvalue()
    assert store.local_action_status().message_grants and store.local_action_status().answer_grants == status.answer_grants
    terminal(monkeypatch, iter(["REVOKE-MESSAGES\n"]))
    assert call(store, "revoke-messages", "--fleet-uid", ctx.fleet_uid) == 0
    assert "Owner ordinary-message and answer grants revoked." in capsys.readouterr().out
    after = store.local_action_status()
    assert after.message_grants == after.answer_grants == ()
    terminal(monkeypatch, iter(["ALLOW\n"]))
    assert allow(store) == 0 and store.local_action_status().answer_grants == ()
    output = terminal(monkeypatch, iter(["REVOKE-MESSAGES\n"]))
    assert call(store, "revoke-messages", "--fleet-uid", ctx.fleet_uid) == 0
    assert "Revoke only this retained ordinary-message grant. Owner read access remains.\n" in output.getvalue()

    for allowed, asks in (("allow-answers", "ALLOW-ANSWERS\n"), ("allow-messages", "ALLOW\n")):
        terminal(monkeypatch, iter([asks]))
        assert call(store, allowed, *team) == 0
    terminal(monkeypatch, iter(["REVOKE-ANSWERS\n"]))
    assert call(store, "revoke-answers", "--fleet-uid", ctx.fleet_uid) == 0
    alone = store.local_action_status()
    assert alone.answer_grants == () and len(alone.message_grants) == 1


def _both_allowed(store, ctx, owner):
    binding = dict(expected_owner=owner, fleet_uid=ctx.fleet_uid, actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
    store.allow_messages(**binding)
    store.allow_answers(**binding)


@pytest.mark.parametrize("taken, word, left", [("revoke-answers", "REVOKE-ANSWERS\n", (1, 0)),
                                               ("revoke-messages", "REVOKE-MESSAGES\n", (0, 0))])
def test_the_teams_name_takes_back_what_its_uid_takes_back(message_owner, monkeypatch, capsys, taken, word, left):
    """A person knows the team's name and not its UID. Either one shows the same words and ends the same permissions."""
    store, _, owner, ctx = message_owner
    seen = []
    for team in (("--fleet-uid", ctx.fleet_uid), ("--target-fleet", "example")):
        _both_allowed(store, ctx, owner)
        output = terminal(monkeypatch, iter([word]))
        assert call(store, taken, *team) == 0
        status = store.local_action_status()
        assert (len(status.message_grants), len(status.answer_grants)) == left
        seen.append((output.getvalue(), capsys.readouterr().out))
    assert seen[0] == seen[1] and json.dumps(ctx.fleet_uid) in seen[0][0]


@pytest.mark.parametrize("taken", ["revoke-answers", "revoke-messages", "revoke-nudges"])
def test_taking_back_wants_the_name_or_the_uid_and_not_both(message_owner, monkeypatch, capsys, taken):
    store, _, owner, ctx = message_owner
    _both_allowed(store, ctx, owner)
    was = store.local_action_status()
    output = terminal(monkeypatch, iter([]))
    for team, said in (((), "one of --target-fleet or --fleet-uid is missing"),
                       (("--target-fleet", "example", "--fleet-uid", ctx.fleet_uid),
                        "--target-fleet and --fleet-uid can't be used together")):
        with pytest.raises(SystemExit) as refused:
            call(store, taken, *team)
        assert refused.value.code == 2 and f"invalid argument: {said}\n" in capsys.readouterr().err
    assert store.local_action_status() == was and output.getvalue() == ""


def test_a_name_no_team_has_takes_nothing_back(message_owner, monkeypatch, capsys):
    store, _, owner, ctx = message_owner
    _both_allowed(store, ctx, owner)
    was = store.local_action_status()
    output = terminal(monkeypatch, iter(["REVOKE-ANSWERS\n"]))
    assert call(store, "revoke-answers", "--target-fleet", "exampel") == 3
    assert ('No team named "exampel" could be read from this computer\'s current configuration. Nothing was taken back.'
            in capsys.readouterr().err)
    # Refused before anything is shown or asked, so no yes can follow it.
    assert store.local_action_status() == was and output.getvalue() == ""


def test_answers_allowed_while_the_person_reads_the_question_end_nothing(message_owner, monkeypatch, capsys):
    store, _, owner, ctx = message_owner
    binding = dict(expected_owner=owner, fleet_uid=ctx.fleet_uid, actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
    store.allow_messages(**binding)
    terminal(monkeypatch, iter([]))
    monkeypatch.setattr(host_owner, "_approve", lambda *_: store.allow_answers(**binding))
    assert call(store, "revoke-messages", "--fleet-uid", ctx.fleet_uid) == 4
    assert "answer grant changed" in capsys.readouterr().err
    status = store.local_action_status()
    assert len(status.message_grants) == len(status.answer_grants) == 1


@pytest.mark.parametrize("action", ["allow-messages", "revoke-messages", "allow-nudges", "revoke-nudges",
                                    "allow-answers", "revoke-answers"])
def test_message_grants_require_terminal_json_refusal_and_explicit_scope(message_owner, monkeypatch, action):
    store, _, _, ctx = message_owner
    extra = ["--target-fleet", "example", "--actor", "human:local-owner"] if action.startswith("allow-") else ["--fleet-uid", ctx.fleet_uid]
    monkeypatch.setattr(host_owner.sys.stdin, "isatty", lambda: False)
    assert call(store, action, *extra) == 4
    assert call(store, action, *extra, "--json") == 2
    assert main(["--root", str(store.root), "--fleet", "example", "host", "owner", action, *extra]) == 2
    for marker in host_owner._GENERATED:
        with monkeypatch.context() as patch:
            patch.setenv(marker, "")
            assert call(store, action, *extra) == 4


@pytest.mark.parametrize("actor", ["bot:example/worker", "human:", "human:two words", "human:x/y"])
def test_allow_actor_must_be_explicit_canonical_human(message_owner, monkeypatch, actor):
    store, *_ = message_owner
    terminal(monkeypatch, iter([]))
    assert call(store, "allow-messages", "--target-fleet", "example", "--actor", actor) == 2


def test_cold_actor_requires_separate_registration_approval_before_any_write(message_owner, monkeypatch):
    store, host, owner, ctx = message_owner
    actor = "human:new-local-owner"
    with sqlite3.connect(db_file(store.root)) as conn:
        before = conn.execute("SELECT count(*) FROM ingest_ledger").fetchone()[0]
    argv = ("--target-fleet", "example", "--actor", actor)
    terminal(monkeypatch, iter([]))
    assert call(store, "allow-messages", *argv) == 4
    terminal(monkeypatch, iter(["no\n"]))
    assert call(store, "allow-messages", *argv, "--register-actor") == 4
    with sqlite3.connect(db_file(store.root)) as conn:
        assert not conn.execute("SELECT 1 FROM identity_registry WHERE alias=?", (actor,)).fetchone()
        assert conn.execute("SELECT count(*) FROM ingest_ledger").fetchone()[0] == before
    output = terminal(monkeypatch, iter(["REGISTER\n", "no\n"]))
    assert call(store, "allow-messages", *argv, "--register-actor") == 4
    with sqlite3.connect(db_file(store.root)) as conn:
        uid = conn.execute("SELECT uid FROM identity_registry WHERE alias=?", (actor,)).fetchone()[0]
        assert conn.execute("SELECT count(*) FROM events WHERE event='operator_first_seen' AND subject_alias=?", (actor,)).fetchone()[0] == 1
    assert uid in output.getvalue()
    with pytest.raises(AccessDenied):
        store.current_message_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    terminal(monkeypatch, iter(["ALLOW\n"]))
    assert call(store, "allow-messages", *argv) == 0
    assert store.current_message_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid).actor_uid == uid


@pytest.mark.parametrize("action", ["allow", "register", "revoke"])
def test_changed_owner_revision_after_display_refuses_message_changes(message_owner, monkeypatch, action):
    store, _, owner, ctx = message_owner
    if action == "revoke":
        store.allow_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid, actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
    terminal(monkeypatch, iter([]))
    def replace_owner(*args):
        store.revoke_owner(expected_revision=owner.revision)
        challenge = store.begin_pairing(PRINCIPAL)
        store.confirm_pairing(challenge.token, expected_principal=PRINCIPAL)
    monkeypatch.setattr(host_owner, "_approve", replace_owner)
    if action == "revoke":
        assert call(store, "revoke-messages", "--fleet-uid", ctx.fleet_uid) == 4
    elif action == "register":
        assert call(store, "allow-messages", "--target-fleet", "example", "--actor", "human:cold-race", "--register-actor") == 4
        with sqlite3.connect(db_file(store.root)) as conn:
            assert not conn.execute("SELECT 1 FROM identity_registry WHERE alias='human:cold-race'").fetchone()
    else:
        assert allow(store) == 4
    with pytest.raises(AccessDenied):
        store.current_message_grant(expected_owner=store.current_grant(), fleet_uid=ctx.fleet_uid)


def test_changed_actor_uid_after_display_refuses_grant(message_owner, monkeypatch):
    store, _, owner, ctx = message_owner
    terminal(monkeypatch, iter([]))
    def change(*args):
        with sqlite3.connect(db_file(store.root)) as conn:
            conn.execute("UPDATE identity_registry SET uid=? WHERE kind='actor' AND alias=?", ("actor_" + uuid4().hex, ctx.caller.alias))
    monkeypatch.setattr(host_owner, "_approve", change)
    assert allow(store) == 4
    with pytest.raises(AccessDenied):
        store.current_message_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid)


@pytest.mark.parametrize("same_actor", [False, True])
def test_revoke_cannot_remove_a_replacement_binding(message_owner, monkeypatch, same_actor):
    store, _, owner, ctx = message_owner
    store.allow_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid, actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
    terminal(monkeypatch, iter([]))
    replacement = []
    def change(*args):
        store.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
        replacement.append(store.allow_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                          actor_uid=ctx.caller.uid if same_actor else "actor_" + uuid4().hex,
                          actor_alias=ctx.caller.alias if same_actor else "human:replacement"))
    monkeypatch.setattr(host_owner, "_approve", change)
    assert call(store, "revoke-messages", "--fleet-uid", ctx.fleet_uid) == 4
    assert store.current_message_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid) == replacement[0]



def test_final_allow_never_registers_existing_actor(message_owner, monkeypatch):
    store, *_ = message_owner
    terminal(monkeypatch, iter(["ALLOW\n"]))
    monkeypatch.setattr("claudlobby.operation_context.resolve_task_mutation_context",
                        lambda *a, **k: pytest.fail("ALLOW must not register an actor"))
    assert allow(store) == 0


@pytest.mark.parametrize("fleet_uid,code,message", [
    ("bad-fleet", 2, "canonical fleet"),
    ("fleet_" + "0" * 32, 4, "no retained message grant"),
])
def test_revoke_message_errors_do_not_recommend_pairing(message_owner, monkeypatch, capsys, fleet_uid, code, message):
    store, *_ = message_owner
    terminal(monkeypatch, iter([]))
    assert call(store, "revoke-messages", "--fleet-uid", fleet_uid) == code
    output = capsys.readouterr()
    assert message in output.err
    assert "pairing again" not in output.err


def test_existing_actor_binding_requires_local_revoke_not_pairing(message_owner, monkeypatch, capsys):
    store, _, owner, ctx = message_owner
    store.allow_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                         actor_uid="actor_" + uuid4().hex, actor_alias="human:another")
    terminal(monkeypatch, iter(["ALLOW\n"]))
    assert allow(store) == 4
    output = capsys.readouterr()
    assert "revoke the retained grant" in output.err
    assert "pairing again" not in output.err


@pytest.mark.parametrize("error", [OSError("private filesystem detail"), sqlite3.OperationalError("private database detail")])
def test_message_storage_failure_is_not_misdiagnosed_as_terminal_failure(message_owner, monkeypatch, capsys, error):
    store, *_ = message_owner
    terminal(monkeypatch, iter([]))

    def unavailable(*args):
        raise error

    monkeypatch.setattr(host_owner, "_grant_preview", unavailable)
    assert allow(store) == 6
    output = capsys.readouterr()
    assert "message grant could not be bound or persisted" in output.err
    assert "confirmation did not complete" not in output.err
    assert "private" not in output.err


@pytest.mark.parametrize("operation", ["write", "flush", "readline"])
def test_approval_io_failure_is_confirmation_failure_not_storage_failure(message_owner, monkeypatch, capsys, operation):
    store, _, owner, ctx = message_owner
    console = terminal(monkeypatch, iter(["ALLOW\n"]))
    original_write = console.write

    def hung_up(*args):
        if operation == "write" and not args[0].startswith("Type ALLOW"):
            return original_write(*args)
        raise OSError("synthetic terminal hangup")

    monkeypatch.setattr(console, operation, hung_up)
    assert allow(store) == 4
    output = capsys.readouterr()
    assert "owner confirmation did not complete" in output.err
    assert "could not be bound or persisted" not in output.err
    assert "synthetic terminal hangup" not in output.err
    with pytest.raises(AccessDenied, match="messages_not_allowed"):
        store.current_message_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid)


def test_message_storage_translation_does_not_wrap_unrelated_status_error(owner, monkeypatch):
    from types import SimpleNamespace
    error = sqlite3.OperationalError("unexpected status programming defect")

    def unexpected(*args):
        raise error

    monkeypatch.setattr(OwnerAccess, "local_action_status", unexpected)
    args = SimpleNamespace(root=str(owner.root), fleet=None, seed=False, json=False, owner_action="status")
    with pytest.raises(sqlite3.OperationalError) as caught:
        host_owner.dispatch(args)
    assert caught.value is error


@pytest.mark.parametrize("problem,expected,code", [("unbound", "host owner bind-source", 6),
    ("index", "host owner bind-source", 6), ("foreign", "Do not rebind", 4),
    ("corrupt", "database and schema locally", 6)])
def test_serve_source_failures_have_local_source_remediation(tmp_path, capsys, problem, expected, code):
    import sqlite3
    from claudlobby.plane.db import db_file
    from claudlobby.plane.owner_source import bind_source
    from tests.test_plane_two_fleets import _seed
    _seed(tmp_path)
    store = OwnerAccess.initialize(tmp_path)
    if problem != "unbound": bind_source(tmp_path)
    if problem == "index":
        with sqlite3.connect(db_file(tmp_path)) as conn:
            conn.execute("DROP INDEX owner_source_events_host")
    if problem == "foreign":
        with sqlite3.connect(db_file(tmp_path)) as conn:
            conn.execute("UPDATE owner_source_binding SET host_uid='foreign-host'")
    if problem == "corrupt": db_file(tmp_path).write_bytes(b"not SQLite")
    assert call(store, "serve", "--origin", "https://plane.example.test", "--tailscale", "/unused/binary") == code
    error = capsys.readouterr().err
    assert expected in error and "request pairing again" not in error
    assert str(tmp_path) not in error and "foreign-host" not in error
    if problem in {"foreign", "corrupt"}:
        assert "re-run host owner bind-source" not in error


def test_bind_foreign_source_never_suggests_pairing_or_rebinding(tmp_path, monkeypatch, capsys):
    import sqlite3
    from claudlobby.plane.db import db_file
    from claudlobby.plane.owner_source import bind_source
    from tests.test_plane_two_fleets import _seed
    _seed(tmp_path)
    store = OwnerAccess.initialize(tmp_path)
    bind_source(tmp_path)
    with sqlite3.connect(db_file(tmp_path)) as conn:
        conn.execute("UPDATE communications SET host_uid='foreign-host'")
        conn.execute("UPDATE work_items SET host_uid='foreign-host'")
    terminal(monkeypatch, iter(["BIND\n"]))
    assert call(store, "bind-source") == 4
    error = capsys.readouterr().err
    assert "Do not rebind" in error and "request pairing again" not in error
    assert "re-run host owner bind-source" not in error and "foreign-host" not in error


def test_nudge_console_registration_is_separate_and_status_revoke_need_no_active_config(message_owner, monkeypatch, capsys):
    store, _, owner, ctx = message_owner
    actor = "human:nudge-owner"
    args = ("--target-fleet", "example", "--actor", actor, "--register-actor")
    terminal(monkeypatch, iter(["REGISTER\n", "ALLOW\n"]))
    assert call(store, "allow-nudges", *args) == 4  # message approval word is insufficient
    with pytest.raises(AccessDenied, match="nudges_not_allowed"):
        store.current_nudge_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    output = terminal(monkeypatch, iter(["ALLOW-NUDGES\n"]))
    assert call(store, "allow-nudges", *args) == 0
    grant = store.current_nudge_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    assert "selected-task nudges only" in output.getvalue() and grant.actor_alias == actor
    with pytest.raises(AccessDenied, match="messages_not_allowed"):
        store.current_message_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    (store.root / "state/config.json").unlink()
    db_file(store.root).rename(store.root / "retained-plane")
    capsys.readouterr()
    assert call(store, "status", "--json") == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["message_grants"] == []
    assert data["nudge_grants"][0]["generation"] == grant.generation
    terminal(monkeypatch, iter(["REVOKE-NUDGES\n"]))
    assert call(store, "revoke-nudges", "--fleet-uid", ctx.fleet_uid) == 0
    assert store.current_grant() == owner


@pytest.mark.parametrize("boundary", ["allow", "revoke"])
def test_nudge_console_refuses_owner_or_generation_replacement(message_owner, monkeypatch, boundary):
    store, _, owner, ctx = message_owner
    binding = dict(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                   actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
    first = store.allow_nudges(**binding)
    terminal(monkeypatch, iter([]))
    replacement = []
    def race(*args):
        if boundary == "revoke":
            store.revoke_nudges(expected_owner=owner, fleet_uid=ctx.fleet_uid)
            replacement.append(store.allow_nudges(**binding))
        else:
            store.revoke_owner(expected_revision=owner.revision)
            challenge = store.begin_pairing(PRINCIPAL)
            store.confirm_pairing(challenge.token, expected_principal=PRINCIPAL)
    monkeypatch.setattr(host_owner, "_approve", race)
    if boundary == "revoke":
        assert call(store, "revoke-nudges", "--fleet-uid", ctx.fleet_uid) == 4
        assert store.current_nudge_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid) == replacement[0]
        assert replacement[0].generation != first.generation
    else:
        assert call(store, "allow-nudges", "--target-fleet", "example", "--actor", ctx.caller.alias) == 4


def test_feedback_console_registration_is_separate_and_status_revoke_need_no_active_config(message_owner, monkeypatch, capsys):
    store, _, owner, ctx = message_owner
    actor = "human:feedback-owner"
    args = ("--target-fleet", "example", "--actor", actor, "--register-actor")
    terminal(monkeypatch, iter(["REGISTER\n", "ALLOW\n"]))
    assert call(store, "allow-feedback", *args) == 4  # message approval word is insufficient
    with pytest.raises(AccessDenied, match="feedback_not_allowed"):
        store.current_feedback_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    output = terminal(monkeypatch, iter(["ALLOW-FEEDBACK\n"]))
    assert call(store, "allow-feedback", *args) == 0
    grant = store.current_feedback_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    assert "task-linked comments" in output.getvalue() and grant.actor_alias == actor
    with pytest.raises(AccessDenied, match="messages_not_allowed"):
        store.current_message_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    (store.root / "state/config.json").unlink()
    db_file(store.root).rename(store.root / "retained-plane")
    capsys.readouterr()
    assert call(store, "status", "--json") == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["message_grants"] == []
    assert data["feedback_grants"][0]["generation"] == grant.generation
    terminal(monkeypatch, iter(["REVOKE-FEEDBACK\n"]))
    assert call(store, "revoke-feedback", "--fleet-uid", ctx.fleet_uid) == 0
    assert store.current_grant() == owner


@pytest.mark.parametrize("boundary", ["allow", "revoke"])
def test_feedback_console_refuses_owner_or_generation_replacement(message_owner, monkeypatch, boundary):
    store, _, owner, ctx = message_owner
    binding = dict(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                   actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
    first = store.allow_feedback(**binding)
    terminal(monkeypatch, iter([]))
    replacement = []
    def race(*args):
        if boundary == "revoke":
            store.revoke_feedback(expected_owner=owner, fleet_uid=ctx.fleet_uid)
            replacement.append(store.allow_feedback(**binding))
        else:
            store.revoke_owner(expected_revision=owner.revision)
            challenge = store.begin_pairing(PRINCIPAL)
            store.confirm_pairing(challenge.token, expected_principal=PRINCIPAL)
    monkeypatch.setattr(host_owner, "_approve", race)
    if boundary == "revoke":
        assert call(store, "revoke-feedback", "--fleet-uid", ctx.fleet_uid) == 4
        assert store.current_feedback_grant(expected_owner=owner, fleet_uid=ctx.fleet_uid) == replacement[0]
        assert replacement[0].generation != first.generation
    else:
        assert call(store, "allow-feedback", "--target-fleet", "example", "--actor", ctx.caller.alias) == 4


def test_fresh_initialize_is_explicit_git_and_cancel_leaves_no_identity(tmp_path, monkeypatch):
    from claudlobby.standalone import resources
    from claudlobby.standalone.installation import Installation
    store = OwnerAccess(tmp_path)
    terminal(monkeypatch, iter(["INITIALIZE\n"]))
    assert call(store, "initialize") == 6  # Existing missing-identity behavior.
    assert call(store, "initialize", "--before-first-fleet") == 7
    assert not (tmp_path / "state/host-uid").exists()
    package = SimpleNamespace(installation=Installation(tmp_path.parent / "managed",tmp_path),source_revision="a"*40)
    monkeypatch.setattr(resources,"get_resources",lambda:package)
    terminal(monkeypatch, iter(["no\n"]))
    assert call(store, "initialize", "--before-first-fleet") == 4
    assert not (tmp_path / "state/host-uid").exists()
    output = terminal(monkeypatch, iter(["INITIALIZE\n"]))
    assert call(store, "initialize", "--before-first-fleet") == 0
    assert "no activation" in output.getvalue()
    assert store.current_grant() is None
    assert not db_file(tmp_path).exists()


@pytest.mark.parametrize('answer',['','skip\n'])
def test_setup_messages_skip_never_registers_or_grants(message_owner,monkeypatch,answer):
    from claudlobby.context import resolve_paths
    store,*_=message_owner
    output=terminal(monkeypatch,iter([answer]))
    result=host_owner._setup_messages(resolve_paths(root=store.root),store,output,'example')
    assert result['state']=='skipped'
    assert store.local_action_status().message_grants==()


def test_setup_messages_uses_only_existing_messages_approval(message_owner,monkeypatch):
    from claudlobby.context import resolve_paths
    store,_,_,ctx=message_owner
    output=terminal(monkeypatch,iter([ctx.caller.alias+'\n','ALLOW-ACTIONS\n']))
    result=host_owner._setup_messages(resolve_paths(root=store.root),store,output,'example')
    assert result['state']=='allowed'
    status=store.local_action_status()
    assert len(status.message_grants)==1
    assert status.nudge_grants==status.feedback_grants==status.answer_grants==status.permission_grants==()
    assert 'choose Check again' in output.getvalue()


@pytest.mark.parametrize('answer',['no\n','',KeyboardInterrupt()])
def test_setup_messages_after_registration_decline_is_not_a_grant(message_owner,monkeypatch,answer):
    from claudlobby.context import resolve_paths
    store,*_=message_owner
    output=terminal(monkeypatch,iter(()));answers=iter(['human:guide-new\n','REGISTER\n',answer])
    def read(_=-1):
        result=next(answers)
        if isinstance(result,BaseException):raise result
        return result
    output.readline=read
    assert host_owner._setup_messages(resolve_paths(root=store.root),store,output,'example')['state']=='skipped'
    assert store.local_action_status().message_grants==()
    with sqlite3.connect(db_file(store.root)) as conn:
        assert conn.execute("SELECT count(*) FROM events WHERE event='operator_first_seen' AND subject_alias='human:guide-new'").fetchone()[0]==1


def test_setup_messages_storage_failure_is_error_not_skip_or_retry(message_owner,monkeypatch):
    from claudlobby.context import resolve_paths
    from claudlobby.command_result import CommandFailure
    store,_,_,ctx=message_owner;calls=[]
    def refused(**kwargs):calls.append(True);raise OSError('synthetic storage unavailable')
    monkeypatch.setattr(store,'allow_actions',refused)
    output=terminal(monkeypatch,iter([ctx.caller.alias+'\n','ALLOW-ACTIONS\n']))
    with pytest.raises(CommandFailure) as caught:host_owner._setup_messages(resolve_paths(root=store.root),store,output,'example')
    assert caught.value.error.code=='unavailable' and calls==[True]
    assert 'No new message approval was completed' not in output.getvalue()


def test_setup_messages_interrupted_store_keeps_unknown_commit_truth(message_owner,monkeypatch):
    from claudlobby.context import resolve_paths
    store,_,_,ctx=message_owner;original=store.allow_actions;calls=[]
    def interrupted(**kwargs):
        calls.append(True);original(**kwargs);raise KeyboardInterrupt
    monkeypatch.setattr(store,'allow_actions',interrupted)
    output=terminal(monkeypatch,iter([ctx.caller.alias+'\n','ALLOW-ACTIONS\n']))
    with pytest.raises(KeyboardInterrupt):host_owner._setup_messages(resolve_paths(root=store.root),store,output,'example')
    assert calls==[True] and len(store.local_action_status().message_grants)==1
    assert 'No new message approval was completed' not in output.getvalue()


def test_setup_dispatch_drains_terminal_before_post_context_exec(tmp_path, monkeypatch):
    from claudlobby.command_result import CommandOutput
    from claudlobby.commands import host_owner_setup
    events = []

    @contextmanager
    def console(_):
        events.append("terminal open")
        try:
            yield io.StringIO()
        finally:
            events.append("terminal closed")

    @contextmanager
    def interrupted():
        events.append("signals installed")
        try:
            yield
        finally:
            events.append("signals restored")

    result = CommandOutput({"state": "launch_handoff"})
    monkeypatch.setattr(host_owner, "_terminal", console)
    monkeypatch.setattr(host_owner_setup, "interrupted", interrupted)
    monkeypatch.setattr(host_owner_setup, "run", lambda *args: result)

    def handoff(paths, actual):
        assert actual is result
        assert events == ["terminal open", "signals installed", "signals restored", "terminal closed"]
        raise OSError("synthetic exec refusal")

    monkeypatch.setattr(host_owner, "_post_setup_handoff", handoff)
    args = SimpleNamespace(root=str(tmp_path), fleet=None, seed=False, json=False, owner_action="setup")
    with pytest.raises(OSError, match="synthetic exec refusal"):
        host_owner.dispatch(args)



def test_card_finish_registers_the_name_and_sends_the_goal_through_the_local_path(message_owner, monkeypatch):
    """The setup finish's real reach (04b1): taken names, registration without a card, and one send to
    the lead with the setup finish's provenance, matched from its durable receipt."""
    from claudlobby.commands.host_owner_setup import _CardEffects, _Halt, _sent, goal_request_id
    from tests.test_message_write_cli import _native
    store, _host, owner, ctx = message_owner
    paths = ctx.context.paths
    card = _CardEffects(paths, store, SimpleNamespace(fleet="example"))
    taken = card.taken()
    assert {"local-owner", *ctx.bots} <= taken and "ada-lovelace" not in taken
    def withdrawn():
        raise _Halt("revoked")
    with pytest.raises(_Halt):  # Refused inside the registration's admission: no name is written.
        card.register("human:ada-lovelace", withdrawn)
    assert "ada-lovelace" not in card.taken()
    ids = card.register("human:ada-lovelace", lambda: None)
    assert ids["owner"] == owner and ids["fleet_uid"] == ctx.fleet_uid
    assert ids["lead_uid"] == ctx.bots[ctx.context.fleet.manager].uid and ids["actor_uid"].startswith("actor_")
    assert "ada-lovelace" in card.taken() and card.register("human:ada-lovelace", withdrawn) == ids
    request_id = goal_request_id(str(uuid4()))
    assert card.receipt(ids["fleet_uid"], request_id) is None
    calls, checked = [], []
    _native(monkeypatch, calls)
    monkeypatch.setattr(application_messages, "_RECEIPT_WAIT_S", 0)  # none will come
    def refuse(ctx, route):
        raise _Halt("revoked")
    with pytest.raises(_Halt):
        card.send("human:ada-lovelace", request_id, "Ship the signup form", refuse)
    assert calls == [] and card.receipt(ids["fleet_uid"], request_id) is None, "a refused check sends nothing"
    def check(ctx, route):
        checked.append((ctx.caller.uid, ctx.caller.alias, route.peer.uid))
    try:
        card.send("human:ada-lovelace", request_id, "Ship the signup form", check)
    except Exception:
        pass  # Delivery proof is read from the receipt, as the finish does.
    assert checked == [(ids["actor_uid"], "human:ada-lovelace", ids["lead_uid"])] and len(calls) == 1
    view = card.receipt(ids["fleet_uid"], request_id)
    assert view.provenance == {"carrier": "setup_finish"}
    value = {"actor_uid": ids["actor_uid"], "lead_uid": ids["lead_uid"]}
    assert _sent(view, value, "Ship the signup form") == {"state": "sent"}
    assert _sent(view, value, "Another body") == {"state": "unknown", "reason": "request_id_taken"}
    assert store.local_action_status().message_grants == (), "the send path never grants"


@pytest.mark.parametrize("action", ["allow-setup", "revoke-setup", "allow-actions", "revoke-messages", "setup"])
def test_owner_commands_without_terminal_still_refused(owner, monkeypatch, action):
    """The rule's one exception is ``setup --_finish-setup`` only: every other owner change, and ``setup``
    without it, still needs an interactive operator terminal, refused before the gate or any read."""
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands import operator_context
    monkeypatch.setattr(host_owner.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(host_owner, "_unattended_finish", lambda root: pytest.fail("the exception was taken"))
    monkeypatch.setattr(operator_context, "require_operator_context",
                        lambda root=None: pytest.fail("the gate ran before the terminal refusal"))
    args = SimpleNamespace(root=str(owner.root), fleet=None, seed=False, json=False, owner_action=action,
                           finish_setup=None)
    with pytest.raises(CommandFailure, match="owner changes require an interactive operator terminal"):
        host_owner.dispatch(args)
