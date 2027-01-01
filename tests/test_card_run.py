"""The computer run from its admission to its card, with one operator check: an answer, and every other run."""
from __future__ import annotations

from contextlib import nullcontext
import os
from types import SimpleNamespace

import pytest

from claudlobby.command_result import CommandFailure
from claudlobby.commands import host_owner_setup, operator_check, operator_context, owner_stdio
from claudlobby.plane import owner_setup, team_answer

PERMISSION = "perm_" + "0123456789abcdef" * 2
ANSWER = {"permission_id": PERMISSION, "decision": "approve"}


class Shown(Exception):
    """The run got as far as its card."""


@pytest.fixture
def run(tmp_path, monkeypatch):
    """The real ``_answer_run`` and ``plan_answer`` on stand-in records; ``events`` is what happened, in order."""
    root = tmp_path.resolve()
    events, refusing = [], []

    def gate(given=None, *, settle_s=None):
        events.append(("check", given, settle_s))
        if refusing:
            raise CommandFailure("conflict", "operation requires an operator shell")

    def situation(*_args):
        events.append("read")
        return SimpleNamespace(alias="human:ada", fleet="example", replay=False, project=None, commit=None,
                               permission=SimpleNamespace(scope=SimpleNamespace(digest="0" * 64)))

    def approve(action, card, **_kwargs):
        events.append("card")
        raise Shown
    monkeypatch.setattr(operator_context, "require_operator_context", gate)
    monkeypatch.setattr(owner_setup, "_linux", lambda: True)
    monkeypatch.setattr(team_answer, "_owner", lambda access: events.append("owner") or (1, "snapshot"))
    monkeypatch.setattr(team_answer, "_situation", situation)
    monkeypatch.setattr(team_answer, "_card", lambda situation, expires_at: {"permission_id": PERMISSION})
    monkeypatch.setattr("claudlobby.active_config.runtime_read_stamp", lambda root, *, package=None: None)
    access = SimpleNamespace(root=root, _now=lambda: 0.0)

    def go(**kwargs):
        host_owner_setup._answer_run(SimpleNamespace(root=root), access, None, "started", ANSWER,
                                     consent=SimpleNamespace(approve=approve), ssh=None, **kwargs)
    return SimpleNamespace(go=go, events=events, refusing=refusing, root=root, access=access, approve=approve)


def test_a_run_checked_at_admission_shows_its_card_without_a_second_check(run):
    checked = operator_check.OperatorCheck(run.root, settle_s=60)
    with pytest.raises(Shown):
        run.go(checked=checked)
    assert run.events == [("check", run.root, 60), "owner", "read", "card"]


def test_a_run_not_checked_at_admission_checks_once_before_it_reads_anything(run):
    with pytest.raises(Shown):
        run.go()
    assert run.events == [("check", run.root, None), "owner", "read", "card"]


def test_a_run_refused_by_its_check_reads_nothing_and_shows_no_card(run):
    run.refusing.append(True)
    with pytest.raises(CommandFailure):
        run.go()
    assert run.events == [("check", run.root, None)]


def _root(run, monkeypatch):
    return operator_check.OperatorCheck(run.root / "other")


def _process(run, monkeypatch):
    checked = operator_check.OperatorCheck(run.root)
    monkeypatch.setattr(operator_check, "os", SimpleNamespace(getpid=lambda: os.getpid() + 1))
    return checked


def _fields(run, monkeypatch):
    return SimpleNamespace(root=run.root, pid=os.getpid(), covers=lambda root: True)


@pytest.mark.parametrize("given", [_root, _process, _fields, lambda *_: True, lambda *_: "checked"])
def test_a_run_with_any_other_value_makes_its_check(run, monkeypatch, given):
    checked = given(run, monkeypatch)
    run.events.clear()
    run.refusing.append(True)
    with pytest.raises(CommandFailure):
        run.go(checked=checked)
    with pytest.raises(CommandFailure):
        team_answer.plan_answer(run.access, None, PERMISSION, "approve", checked=checked)
    assert run.events == [("check", run.root, None)] * 2


def test_a_plan_made_alone_checks_first(run):
    team_answer.plan_answer(run.access, None, PERMISSION, "approve")
    assert run.events == [("check", run.root, None), "owner", "read"]


def test_a_refused_check_raises(run):
    run.refusing.append(True)
    with pytest.raises(CommandFailure):
        operator_check.OperatorCheck(run.root)


@pytest.fixture
def whole(run, monkeypatch):
    """``go(intent, configured)``: from the start frame through the real admission and ``run_computer``, on
    stand-in records. Without a settled configuration at admission, a run checks the started computer itself."""
    import pwd
    from claudlobby import context
    # Bind the console's real OwnerAccess before dispatch imports it with the fixture's stand-in.
    from claudlobby.commands import host_owner  # noqa: F401
    from claudlobby.commands import owner_setup_consent
    from claudlobby.plane import owner_access, owner_source
    root = run.root / ".local/share/claudlobby-browser/data"
    (root / "state").mkdir(parents=True)
    package = SimpleNamespace(installation=object(), source_revision="0" * 40)
    paths = SimpleNamespace(root=root, package=package)
    run.access.root, run.access.path = root, root / "no-owner.db"
    intent = {}

    class Channel:
        def __init__(self, *_fds):
            pass

        def hello(self):
            pass

        def start(self, *, computer):
            return {"expected_uid": os.getuid(), "finish_setup": None, "update_record": None, "binding_sha256": "0" * 64,
                    "operator_check": True, **intent}

        def emit(self, kind, **data):
            run.events.append(kind)

    class Profile:
        runtime, receipt_revision = None, package.source_revision
        environment = staticmethod(nullcontext)

        def __init__(self, *_args, **_kwargs):
            pass

        def prepare_provider(self, consent, paths):
            run.events.append("card")
            raise Shown
    monkeypatch.setattr(owner_stdio, "OwnerStdio", Channel)
    monkeypatch.setattr(owner_stdio, "_selectors", lambda args: None)
    monkeypatch.setattr(owner_setup_consent, "FixedOwnerProfile", Profile)
    monkeypatch.setattr(owner_setup_consent, "StdioGuideConsent", lambda channel: SimpleNamespace(approve=run.approve))
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(run.root)))
    monkeypatch.setattr(context, "resolve_paths", lambda **_kw: paths)
    monkeypatch.setattr(owner_access, "OwnerAccess", lambda root: run.access)
    monkeypatch.setattr(owner_source, "fresh_owner_setup", lambda *_a, **_k: None)
    monkeypatch.setattr(owner_source, "start_state", lambda *_a: "started")
    monkeypatch.setattr(owner_setup, "managed_setup", lambda root: package)

    def go(asked, configured):
        intent.update(asked)
        if configured:
            (root / "state/config.json").write_text("{}")
        owner_stdio.dispatch(SimpleNamespace(stdio_computer=True, stdio_status=False, root=str(root)))
        return run.events
    return SimpleNamespace(go=go, root=root, admission=("check", root, owner_stdio.ADMISSION_GATE_SETTLE_S),
                           quick=("check", None, None), own=("check", root, None))


def _planned(run, monkeypatch, module, name):
    """The plan's own reading, which a run reaches right after its check: it ends the run here."""
    def plan(*_args, **_kwargs):
        run.events.append("card")
        raise Shown
    monkeypatch.setattr(module, name, plan)


def _change(module, name):
    def ready(run, monkeypatch):
        import importlib
        _planned(run, monkeypatch, importlib.import_module(f"claudlobby.plane.{module}"), name)
    return ready


def _team(state):
    def ready(run, monkeypatch):
        from claudlobby import git_update
        from claudlobby.plane import team_start
        monkeypatch.setattr(team_start, "team_state", lambda *_a: {"state": state, "request_id": "r"})
        monkeypatch.setattr(team_start, "recorded_start", lambda *_a: None if state == "none" else SimpleNamespace(
            fleet="example", start={"goal": None}, alias="human:ada", answers=False))
        monkeypatch.setattr(git_update, "read_update", lambda installation: {"request_id": "r"})
        monkeypatch.setattr(host_owner_setup, "_can_finish", lambda *_a: True)
        _planned(run, monkeypatch, team_start, "_planning")
    return ready


def _link(run, monkeypatch):
    from claudlobby.standalone import installation
    from claudlobby.plane import provider_signin
    monkeypatch.setattr(provider_signin, "environment_linked", lambda root: False)
    monkeypatch.setattr(provider_signin, "signin_running", lambda root: False)
    monkeypatch.setattr(provider_signin, "environment_ready", lambda root, **_kw: None)
    monkeypatch.setattr(provider_signin, "LinkStore", lambda store: SimpleNamespace(standing=lambda: (1, "snapshot")))
    monkeypatch.setattr(installation, "_check_maintenance", lambda *_a, **_k: None)


CHOICES = {"choices": {}, "team_id": "t"}
RUNS = {
    "answer": ({"answer": ANSWER}, None),
    "link": ({"link_claude": True}, _link),
    "team": ({"start_team": {"goal": "Build a page"}}, _team("none")),
    "choices": ({"start_team": CHOICES}, _team("none")),
    "finish": ({"start_team": {}}, _team("goal_unsent")),
    "project": ({"project": {"intent": "new_project", "fleet": "example", "name": "shop"}}, _change("team_projects", "plan_change")),
    "running": ({"run_team": {"fleet": "example", "do": "stop"}}, _change("team_running", "plan_running")),
    "settings": ({"settings": {"fleet": "example", "target": "team", "set": {}}}, _change("team_settings", "plan_settings")),
    "add a bot": ({"add_bot": {"fleet": "example", "bot": {}}}, _change("team_bot", "plan_bot")),
    "lead": ({"set_lead": {"fleet": "example", "lead": "b"}}, _change("team_lead", "plan_lead")),
    "take off": ({"take_off": {"fleet": "example", "bot": "b"}}, _change("team_off", "plan_off")),
    "answers": ({"allow_answers": {"fleet": "example"}}, _change("answers_allow", "plan_answers")),
}


def test_every_intent_of_a_start_is_among_the_runs_here():
    assert {key for asked, _ in RUNS.values() for key in asked} == owner_stdio._INTENTS


@pytest.mark.parametrize("name", RUNS)
def test_every_run_checks_the_started_computer_once_before_its_card(run, whole, monkeypatch, name):
    asked, ready = RUNS[name]
    if ready is not None:
        ready(run, monkeypatch)
    between = ["owner", "read"] if name == "answer" else []
    assert whole.go(asked, configured=True) == [whole.admission, *between, "card", "error"]
    run.events.clear()
    (whole.root / "state/config.json").unlink()
    assert whole.go(asked, configured=False) == [whole.quick, whole.own, *between, "card", "error"]


@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.parametrize("name", RUNS)
def test_every_run_refused_by_its_check_shows_no_card(run, whole, monkeypatch, name, configured):
    asked, ready = RUNS[name]
    if ready is not None:
        ready(run, monkeypatch)
    gate = operator_context.require_operator_context

    def refusing(given=None, **settle):
        gate(given, **settle)
        if given is not None:
            raise CommandFailure("conflict", "operation requires an operator shell")
    monkeypatch.setattr(operator_context, "require_operator_context", refusing)
    checks = [whole.admission] if configured else [whole.quick, whole.own]
    assert whole.go(asked, configured=configured) == [*checks, "error"]


def test_a_start_after_its_yes_makes_its_own_check(run):
    from claudlobby.plane import team_start
    run.refusing.append(True)
    with pytest.raises(CommandFailure):
        team_start.start_team(run.access, "plan", "0" * 64, None, "human:ada", "shop")
    assert run.events == [("check", run.root, None)]
