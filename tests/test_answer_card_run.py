"""The computer run with an answer: from its admission to the card, with one operator check."""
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
        return SimpleNamespace(alias="human:ada", fleet="example", replay=False,
                               permission=SimpleNamespace(scope=SimpleNamespace(digest="0" * 64)))

    def approve(action, card, *, expires_at):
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


@pytest.mark.parametrize("configured", [True, False])
def test_the_whole_run_checks_the_started_computer_once_before_its_card(run, tmp_path, monkeypatch, configured):
    """From the start frame through the real admission and ``run_computer`` to the card. Without a settled
    configuration at admission, the answer makes the check of the started computer itself."""
    import pwd
    from claudlobby import context
    from claudlobby.commands import owner_setup_consent
    from claudlobby.plane import owner_access, owner_source
    root = run.root / ".local/share/claudlobby-browser/data"
    (root / "state").mkdir(parents=True)
    if configured:
        (root / "state/config.json").write_text("{}")
    package = SimpleNamespace(installation=object(), source_revision="0" * 40)
    paths = SimpleNamespace(root=root, package=package)
    run.access.root, run.access.path = root, root / "no-owner.db"

    class Channel:
        def __init__(self, *_fds):
            pass

        def hello(self):
            pass

        def start(self, *, computer):
            return {"expected_uid": os.getuid(), "finish_setup": None, "update_record": None, "binding_sha256": "0" * 64,
                    "answer": ANSWER, "operator_check": True}

        def emit(self, kind, **data):
            run.events.append(kind)

    class Profile:
        runtime, receipt_revision = None, package.source_revision
        environment = staticmethod(nullcontext)

        def __init__(self, *_args, **_kwargs):
            pass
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
    owner_stdio.dispatch(SimpleNamespace(stdio_computer=True, stdio_status=False, root=str(root)))
    checks = ([("check", root, owner_stdio.ADMISSION_GATE_SETTLE_S)] if configured
              else [("check", None, None), ("check", root, None)])
    assert run.events == [*checks, "owner", "read", "card", "error"]
