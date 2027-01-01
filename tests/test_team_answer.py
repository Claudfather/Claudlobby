"""A team's request answered from the workspace: the card from the computer's own records, and the answer.

The records are real (tests/test_task_operations.py's estate: tasks, assignments, reports and
permissions in a real Plane database, and a real shared git repository). The owner's access, the
configuration and the runtime admission are stand-ins, since nothing here is about them.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import git_projects as gp, task_operations as tasks, task_permissions as permissions
from claudlobby.config import BotConfig, FleetConfig, GitProject, ProjectConfig
from claudlobby.plane import team_answer as answer_module
from claudlobby.plane.db import db_file
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.identity import resolve, resolve_party
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.report_payload import ReportPayload
from claudlobby.task_state import TASK_EMITTER, TASK_MOVED
_declared_real = answer_module._declared  # before the fixture stands it in
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_project_create import git
from tests.test_releases import installed  # noqa: F401
from tests.test_task_operations import _manager_route, estate  # noqa: F401
from tests.test_task_write_cli import active  # noqa: F401

ALIAS = "human:owner"
CARD_COMMON = {"alias", "asked_by", "expires_at", "fleet", "kind", "lead_words", "limits", "permission_id", "task"}
MERGE_KEYS = CARD_COMMON | {"project", "branch", "commit", "review", "copy"}
OTHER_KEYS = CARD_COMMON | {"target"}
REVIEW_KEYS = {"state", "by", "verdict", "text", "at"}


class Team:
    """A project team: the lead (the fleet's manager), an engineer, a reviewer, one shared repository."""

    def __init__(self, estate, tmp_path, monkeypatch):
        ctx, self.conn = estate
        for bot in ("reviewer", "engineer"):
            actor = tasks.TaskActor(resolve_party(self.conn, "bot:example/" + bot, now="2026-12-12T00:00:00Z",
                                                  fleet_uid=ctx.fleet_uid), "bot:example/" + bot)
            ctx = replace(ctx, bots={**ctx.bots, bot: actor})
            ctx.context.fleet.bots[bot] = BotConfig(bot, bot, [])
        self.lead = ctx
        self.engineer, self.reviewer = (replace(ctx, caller=ctx.bots[bot]) for bot in ("engineer", "reviewer"))
        uid = resolve_party(self.conn, ALIAS, now="2026-12-12T00:00:00Z", fleet_uid=ctx.fleet_uid)
        self.human = replace(ctx, caller=tasks.TaskActor(uid, ALIAS), caller_fleet_uid=None)
        self.bare = Path.home().resolve() / "claudfather-projects" / f"shop-{uuid4().hex[:8]}.git"
        gp.create_local_project(self.bare, "shop")
        self.work = tmp_path / "work"
        assert git("clone", "--quiet", str(self.bare), str(self.work)).returncode == 0
        self.project = GitProject("shop", local=str(self.bare))
        self.requests = tmp_path / "requests"
        self.sent = []
        self.stamp = SimpleNamespace(check=lambda root, *, package, message=None: None)
        self.owner = ("owner-revision", "binding-1")
        self.aliases = {"example": ALIAS}
        self._patch(monkeypatch)

    def _patch(self, monkeypatch):
        from claudlobby import application_messages, message_context, runtime_admission
        from claudlobby.commands import operator_context
        from claudlobby.plane import owner_source
        monkeypatch.setattr(answer_module, "_aliases", lambda access, installation: (dict(self.aliases), {"example"}))
        monkeypatch.setattr(answer_module, "_bindings", lambda root, package, fleet: (self.lead.host_uid, self.lead.fleet_uid))
        monkeypatch.setattr(answer_module, "_context", lambda root, package, fleet, alias: self.human)
        monkeypatch.setattr(answer_module, "_owner", lambda access: self.owner)
        monkeypatch.setattr(answer_module, "_declared", lambda ctx, requester: {"shop": self.project})
        monkeypatch.setattr(owner_source, "admit_source", lambda conn, host: None)
        monkeypatch.setattr(operator_context, "require_operator_context", lambda root=None, **kw: None)
        monkeypatch.setattr("claudlobby.git_update.read_update", lambda installation: None)
        monkeypatch.setattr("claudlobby.active_config.runtime_read_stamp", lambda root, *, package=None: self.stamp)

        @contextmanager
        def admission(root, **kwargs):
            yield SimpleNamespace()
        monkeypatch.setattr(runtime_admission, "mutation_admission", admission)
        monkeypatch.setattr(runtime_admission.RuntimeIdentity, "current", classmethod(lambda cls: None))
        route = SimpleNamespace(host_uid=self.lead.host_uid, selected_fleet_uid=self.lead.fleet_uid,
                                peer_fleet_uid=self.lead.fleet_uid, caller=self.human.caller,
                                peer=self.lead.caller, caller_fleet_uid=None, release_id=None, revision=None,
                                config_fingerprint=None)
        monkeypatch.setattr(message_context, "resolve_message_route", lambda *a, **k: route)
        monkeypatch.setattr(application_messages, "deliver_bound_message",
                            lambda route, **kwargs: self.sent.append(kwargs["request_id"]))
        import sqlite3
        db = self.lead.root / "owner.db"

        @contextmanager
        def connection(write=False):
            conn = sqlite3.connect(db)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()
        self.access = SimpleNamespace(root=self.lead.root, path=db, _now=lambda: 1000.0, _connection=connection)
        self.package = SimpleNamespace(installation=None)

    def commit(self, branch, name="page", text="page"):
        git("fetch", "-q", "origin", cwd=self.work)
        if git("rev-parse", "--verify", "-q", branch, cwd=self.work).returncode:
            git("switch", "-qc", branch, "origin/main", cwd=self.work)
        else:
            git("switch", "-q", branch, cwd=self.work)
        (self.work / name).write_text(text)
        git("add", name, cwd=self.work)
        git("commit", "-qm", "Change " + name, cwd=self.work)
        assert git("push", "-q", "origin", branch, cwd=self.work).returncode == 0
        return git("rev-parse", "HEAD", cwd=self.work).stdout.strip()

    def task(self, title="Add the shop page"):
        task = tasks.admit(self.lead, str(uuid4()), title=title)
        tasks.assign(self.lead, str(uuid4()), task.task_id, bot_id="engineer")
        return task

    def review(self, task, text, bot="reviewer", reassign=True):
        """The task goes to ``bot``, which reports ``text``; the lead then takes it back."""
        assigned = tasks.reassign(self.lead, str(uuid4()), task.task_id, bot_id=bot, reason="Review it")
        who = replace(self.lead, caller=self.lead.bots[bot])
        tasks.progress(who, str(uuid4()), assigned.assignment_id, ReportPayload("progress", summary=text),
                       route=_manager_route(who))
        return assigned

    def join(self, bot, role):
        """One more bot, with this role in the team's settings."""
        actor = tasks.TaskActor(resolve_party(self.conn, "bot:example/" + bot, now="2026-12-12T00:00:00Z",
                                              fleet_uid=self.lead.fleet_uid), "bot:example/" + bot)
        self.lead.context.fleet.bots[bot] = BotConfig(bot, bot, [], role=role)
        self.lead, self.human = (replace(ctx, bots={**ctx.bots, bot: actor}) for ctx in (self.lead, self.human))

    def report(self, task, text):
        """The reviewer's next report on the assignment it holds."""
        from claudlobby.task_queries import show_task
        current = show_task(self.conn, task.task_id, fleet_uid=self.lead.fleet_uid).current_assignment
        tasks.progress(self.reviewer, str(uuid4()), current.assignment_id, ReportPayload("progress", summary=text),
                       route=_manager_route(self.reviewer))

    def ask_merge(self, task, branch, commit, reason="Reviewer approved: the shop page"):
        return gp.request_merge(self.lead, str(uuid4()), self.project, task_id=task.task_id, branch=branch,
                                commit=commit, reason=reason, requests_dir=self.requests)[0].permission

    def ask(self, task, action, target, constraints="Up to the stated limits"):
        scope = permissions.PermissionScope(action, target, constraints)
        return permissions.request_permission(self.lead, str(uuid4()), task.task_id, scope=scope,
                                              reason="Needed for the release").permission

    def plan(self, permission, decision="approve"):
        return answer_module.plan_answer(self.access, self.package, permission.permission_id, decision)

    def refused(self, permission, code, decision="approve"):
        with pytest.raises(AccessDenied) as refused:
            self.plan(permission, decision)
        assert refused.value.code == code

    def decisions(self):
        rows = self.conn.execute("SELECT event, subject_alias FROM events WHERE emitter=? AND event!='permission_requested'",
                                 (permissions.EMITTER,)).fetchall()
        return [tuple(row) for row in rows]


@pytest.fixture
def team(estate, tmp_path, monkeypatch):
    return Team(estate, tmp_path, monkeypatch)


def _merge_request(team, verdict=None):
    task = team.task()
    commit = team.commit("task/shop-page")
    if verdict is not None:
        team.review(task, verdict.format(commit=commit))
    return task, commit, team.ask_merge(task, "task/shop-page", commit)


def test_a_merge_card_carries_exactly_the_records_keys_and_the_reviewers_own_report(team):
    task, commit, permission = _merge_request(team, "APPROVE {commit} adds the shop page")
    plan = team.plan(permission)
    card = plan.card
    assert set(card) == MERGE_KEYS and set(card["review"]) == REVIEW_KEYS and card["copy"] is None
    assert (card["project"], card["branch"], card["commit"], card["kind"]) == ("shop", "task/shop-page", commit, "merge")
    assert card["alias"] == ALIAS and card["asked_by"] == "manager" and card["fleet"] == "example"
    assert card["task"] == {"id": task.task_id, "title": "Add the shop page"}
    assert card["lead_words"] == "Reviewer approved: the shop page" and card["limits"] == gp.MERGE_CONSTRAINTS
    assert card["review"]["state"] == "found" and card["review"]["by"] == "reviewer"
    assert card["review"]["verdict"] == "approve" and card["review"]["text"] == f"APPROVE {commit} adds the shop page"
    assert card["expires_at"] == plan.expires_at == 1000.0 + 600


def test_the_card_has_no_review_when_the_reviewer_wrote_about_another_commit(team):
    task, commit, _ = _merge_request(team, "APPROVE {commit} fine")
    other = team.commit("task/shop-page", "more", "more")
    permission = team.ask_merge(task, "task/shop-page", other)
    assert team.plan(permission).card["review"] == {key: "none" if key == "state" else None for key in REVIEW_KEYS}


@pytest.mark.parametrize("who", ["engineer", "lead"])
def test_the_engineers_or_leads_report_naming_the_commit_is_no_review(team, who):
    task = team.task()
    commit = team.commit("task/shop-page")
    if who == "engineer":
        team.review(task, f"APPROVE {commit} looks fine to me", bot="engineer")
    else:
        team.review(task, "nothing to say yet")
    permission = team.ask_merge(task, "task/shop-page", commit, reason=f"APPROVE {commit} (the lead's own words)")
    assert team.plan(permission).card["review"]["state"] == "none"


def test_a_note_without_a_clear_verdict_is_unclear_and_the_newest_report_wins(team):
    task, commit, _ = _merge_request(team, "I looked at {commit}; one nit")
    permission = team.ask_merge(task, "task/shop-page", commit)
    review = team.plan(permission).card["review"]
    assert review["state"] == "found" and review["verdict"] == "unclear"
    team.report(task, f"CHANGES {commit} fix the nit")
    assert team.plan(permission).card["review"]["verdict"] == "changes"
    team.report(task, f"APPROVE {'0' * 40} is another commit; {commit}")
    assert team.plan(permission).card["review"]["verdict"] == "unclear"
    team.report(task, "APPROVE " + commit + "\n" + "z" * 600)
    review = team.plan(permission).card["review"]
    assert review["verdict"] == "approve" and len(review["text"]) == 400


def test_a_checker_counts_by_its_role_whatever_it_is_called(team):
    del team.lead.context.fleet.bots["reviewer"]
    team.join("prue", "reviewer")
    team.join("remy", "adviser")
    task = team.task()
    commit = team.commit("task/shop-page")
    team.review(task, f"APPROVE {commit} looks fine to me", bot="remy")
    permission = team.ask_merge(task, "task/shop-page", commit)
    assert team.plan(permission).card["review"]["state"] == "none"
    team.review(task, f"APPROVE {'0' * 40} was the one before", bot="prue")
    permission = team.ask_merge(task, "task/shop-page", commit)
    assert team.plan(permission).card["review"]["state"] == "none"
    team.review(task, f"APPROVE {commit} - static pages match the brief", bot="prue")
    review = team.plan(team.ask_merge(task, "task/shop-page", commit)).card["review"]
    assert (review["state"], review["by"], review["verdict"]) == ("found", "prue", "approve")
    assert review["text"] == f"APPROVE {commit} - static pages match the brief"


def test_of_two_checkers_the_one_that_asks_for_changes_is_told_until_it_agrees(team):
    team.join("prue", "reviewer")
    team.join("rhea", "reviewer")
    task = team.task()
    commit = team.commit("task/shop-page")

    def told(bot, words):
        team.review(task, words.format(commit), bot=bot)
        review = team.plan(team.ask_merge(task, "task/shop-page", commit)).card["review"]
        return review["by"], review["verdict"]
    assert told("rhea", "APPROVE {}") == ("rhea", "approve")
    assert told("prue", "CHANGES {} one price is wrong") == ("prue", "changes")
    assert told("rhea", "APPROVE {} still fine") == ("prue", "changes")
    assert told("prue", "APPROVE {} fixed") == ("prue", "approve")
    assert told("rhea", "I looked at {} again") == ("rhea", "unclear")


def test_the_bot_that_asks_for_the_merge_is_no_checker_of_it(team):
    team.lead.context.fleet.bots["manager"] = replace(team.lead.context.fleet.bots["manager"], role="reviewer")
    task = team.task()
    commit = team.commit("task/shop-page")
    team.review(task, f"APPROVE {commit}", bot="manager")
    permission = team.ask_merge(task, "task/shop-page", commit)
    assert team.plan(permission).card["review"]["state"] == "none"


@pytest.mark.parametrize(("role", "state"), [(None, "found"), ("worker", "found"), ("reviewer", "found"), ("engineer", "none")])
def test_a_bot_called_reviewer_counts_unless_it_was_given_another_role(team, role, state):
    team.lead.context.fleet.bots["reviewer"] = BotConfig("reviewer", "reviewer", [], role=role)
    _, _, permission = _merge_request(team, "APPROVE {commit}")
    assert team.plan(permission).card["review"]["state"] == state


def test_a_fleet_without_a_reviewer_bot_reads_none(team):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    team.human = replace(team.human, bots={k: v for k, v in team.human.bots.items() if k != "reviewer"})
    assert team.plan(permission).card["review"]["state"] == "none"


@pytest.mark.parametrize(("action", "target"), [("deploy", "the shop to production"), ("spend", "40 USD on hosting"),
                                                 ("delete", "the old uploads folder")])
def test_other_requests_carry_the_leads_words_and_no_review(team, action, target):
    task = team.task()
    permission = team.ask(task, action, target, "only once")
    card = team.plan(permission).card
    assert set(card) == OTHER_KEYS and card["kind"] == action
    assert (card["target"], card["limits"], card["lead_words"]) == (target, "only once", "Needed for the release")


def test_the_refusals_come_before_any_card_in_order(team, monkeypatch):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    team.aliases.clear()
    team.refused(permission, "no_team")
    team.aliases["other"] = "human:other"
    team.refused(permission, "no_alias")
    team.aliases.pop("other")
    team.aliases["example"] = ALIAS
    with pytest.raises(AccessDenied) as gone:
        answer_module.plan_answer(team.access, team.package, "perm_" + "0" * 32, "approve")
    assert gone.value.code == "request_gone"
    team.commit("task/shop-page", "later", "later")
    team.refused(permission, "branch_moved")
    team.plan(permission, "decline")  # a "Not yet" does not need the branch to stand still
    monkeypatch.setattr("claudlobby.git_update.read_update", lambda installation: {"phase": "running"})
    team.refused(permission, "busy", "decline")


def test_a_target_that_does_not_parse_is_unreadable_for_a_yes_but_can_be_declined(team):
    task = team.task()
    permission = team.ask(task, "merge", "everything into main", gp.MERGE_CONSTRAINTS)
    team.refused(permission, "request_unreadable")
    assert team.plan(permission, "decline").card is None


def test_a_closed_task_cannot_be_said_yes_to_but_can_be_declined(team):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    tasks.withdraw(team.lead, str(uuid4()), task.task_id, reason="No longer needed")
    team.refused(permission, "not_waiting")
    assert team.plan(permission, "decline").card is None


def test_an_answered_request_is_not_waiting_for_another_answer(team):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    team_answer = answer_module.answer(team.access, team.package, team.plan(permission))
    assert team_answer == {"decision": "approve", "notified": False}
    team.refused(permission, "not_waiting", "decline")
    with team.access._connection() as conn:  # a decision made under any other request id is not this run's
        conn.execute("DELETE FROM team_answers")
    team.refused(permission, "not_waiting")


def test_a_copy_that_the_request_does_not_name_refuses_a_merge(team, monkeypatch):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    assert team.plan(permission).card["copy"] is None
    monkeypatch.setattr(answer_module, "project_copy", lambda project: {"to": "owner/shop"})
    team.refused(permission, "request_unreadable")


def _lapses(plan):
    with pytest.raises(AccessDenied) as lapsed:
        plan.stands()
    assert lapsed.value.code == "preview_lapsed"


def test_a_card_stands_until_anything_it_was_built_from_changes(team, monkeypatch):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    plan = team.plan(permission)
    plan.stands()
    team.owner = ("owner-revision-2", "binding-1")
    _lapses(plan)
    team.owner = ("owner-revision", "binding-2")
    _lapses(plan)
    team.owner = ("owner-revision", "binding-1")
    plan.stands()
    plan.binding["stamp"] = SimpleNamespace(check=lambda root, *, package: (_ for _ in ()).throw(AccessDenied("x")))
    _lapses(plan)
    plan.binding["stamp"] = SimpleNamespace(check=lambda root, *, package: None)
    team.aliases["example"] = "human:renamed"
    _lapses(plan)
    team.aliases["example"] = ALIAS
    plan.stands()
    # A new reviewer report on the commit, a moved branch tip, and a closed task each lapse it.
    team.report(task, f"CHANGES {commit} on second thought")
    _lapses(plan)
    fresh = team.plan(permission)
    team.commit("task/shop-page", "moved", "moved")
    _lapses(fresh)
    tip = gp.branch_tip(team.bare, "task/shop-page")
    git("--git-dir", str(team.bare), "update-ref", "refs/heads/task/shop-page", commit, tip)
    fresh.stands()
    tasks.withdraw(team.lead, str(uuid4()), task.task_id, reason="No longer needed")
    _lapses(fresh)


def test_a_yes_records_one_decision_under_the_name_and_the_lead_is_told_once(team, monkeypatch):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    from claudlobby import application_permissions
    monkeypatch.setattr(application_permissions, "inspect_permission_notification", lambda *a: "received")
    plan = team.plan(permission)
    recorded = answer_module.answer(team.access, team.package, plan)
    assert recorded == {"decision": "approve", "notified": True}
    assert team.decisions() == [("permission_approved", ALIAS)] and len(team.sent) == 1
    # The same answer again is the same request: it replays and never decides or tells twice.
    assert answer_module.answer(team.access, team.package, plan) == recorded
    assert team.decisions() == [("permission_approved", ALIAS)] and len(team.sent) == 1
    state = permissions.read_permission(team.conn, permission.permission_id, root=team.lead.root,
                                        host_uid=team.lead.host_uid, fleet_uid=team.lead.fleet_uid)
    assert state.state == "approved" and state.decision_reason == "Answered from the workspace."
    assert state.decided_by.alias == ALIAS


def test_not_yet_records_a_decline_with_no_card_and_the_lead_is_told(team):
    task, commit, permission = _merge_request(team)
    plan = team.plan(permission, "decline")
    assert plan.card is None
    assert answer_module.answer(team.access, team.package, plan)["decision"] == "decline"
    assert team.decisions() == [("permission_declined", ALIAS)] and len(team.sent) == 1


def _said_no(team, permission):
    plan = team.plan(permission).no()
    plan.stands()
    return plan


def test_a_no_to_the_open_card_is_a_not_yet_and_the_run_after_a_lost_reply_records_no_second_one(team):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    first = answer_module.answer(team.access, team.package, _said_no(team, permission))
    again = team.plan(permission, "decline")  # the page's own second run, after its line broke
    assert first["decision"] == "decline" and again.replay and again.card is None
    assert answer_module.answer(team.access, team.package, again)["decision"] == "decline"
    assert team.decisions() == [("permission_declined", ALIAS)]
    assert len(set(team.sent)) == 1, "sent again as the same notice, never as a second one"
    team.refused(permission, "not_waiting")  # and a yes comes too late


def test_a_second_run_that_looked_before_the_no_was_recorded_adds_nothing(team):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    no, second = _said_no(team, permission), team.plan(permission, "decline")
    answer_module.answer(team.access, team.package, no)
    assert not second.replay and answer_module.answer(team.access, team.package, second)["decision"] == "decline"
    assert team.decisions() == [("permission_declined", ALIAS)] and len(team.sent) == 1


def test_a_no_after_a_yes_was_recorded_leaves_the_yes(team):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    no, yes = _said_no(team, permission), team.plan(permission)  # both were good when they were looked at
    answer_module.answer(team.access, team.package, yes)
    with pytest.raises(tasks.TaskConflictError):
        answer_module.answer(team.access, team.package, no)
    assert team.decisions() == [("permission_approved", ALIAS)] and len(team.sent) == 1


def test_a_no_counts_though_what_only_the_card_showed_moved_on(team):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    shown = team.plan(permission)
    team.commit("task/shop-page", "moved", "moved")
    with pytest.raises(AccessDenied) as lapsed:
        shown.stands()
    assert lapsed.value.code == "preview_lapsed"
    no = shown.no()
    no.stands()
    answer_module.answer(team.access, team.package, no)
    assert team.decisions() == [("permission_declined", ALIAS)]


@pytest.mark.parametrize("meanwhile", ["answered", "another owner", "another name", "the runtime"])
def test_a_no_records_nothing_once_the_request_or_its_person_changed(team, meanwhile):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    no = team.plan(permission).no()
    if meanwhile == "answered":
        answer_module.answer(team.access, team.package, team.plan(permission))
    elif meanwhile == "another owner":
        team.owner = ("owner-revision", "binding-2")
    elif meanwhile == "another name":
        team.aliases["example"] = "human:somebody"
    else:
        def moved(root, *, package, message=None):
            raise AccessDenied("unavailable")
        no.binding["stamp"] = SimpleNamespace(check=moved)
    before = team.decisions()
    with pytest.raises(AccessDenied) as lapsed:
        no.stands()
    assert lapsed.value.code == "preview_lapsed" and team.decisions() == before
    assert before == ([("permission_approved", ALIAS)] if meanwhile == "answered" else [])


def test_a_yes_to_a_card_that_lapsed_records_nothing(team):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    plan = team.plan(permission)
    team.commit("task/shop-page", "moved", "moved")
    with pytest.raises(AccessDenied) as lapsed:
        answer_module.answer(team.access, team.package, plan)
    assert lapsed.value.code == "preview_lapsed" and team.decisions() == [] and team.sent == []


def test_no_grant_is_read_or_written_by_an_answer(team, monkeypatch):
    from claudlobby.plane import owner_access
    for name in ("allow_permissions", "authorize_permission"):
        if hasattr(owner_access.OwnerAccess, name):
            monkeypatch.setattr(owner_access.OwnerAccess, name,
                                lambda *a, **k: pytest.fail("an answer touched a permission grant"))
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    answer_module.answer(team.access, team.package, team.plan(permission))
    for source in ("claudlobby/plane/team_answer.py",):
        text = (Path(__file__).resolve().parent.parent / source).read_text()
        assert "allow_permissions" not in text and "authorize_permission" not in text and "mission_grant" not in text


def test_the_list_has_waiting_requests_only_with_no_scope_reason_or_review_text(team):
    task, commit, merge = _merge_request(team, "APPROVE {commit}")
    deploy = team.ask(team.task("Ship it"), "deploy", "the shop to production")
    declined = team.ask(team.task("Not this"), "spend", "100 USD")
    answer_module.answer(team.access, team.package, team.plan(declined, "decline"))
    listed = answer_module.waiting(team.access, team.package)
    assert set(listed) == {"version", "requests", "more", "unread"}
    assert listed["version"] == 1 and listed["more"] is False and listed["unread"] == []
    assert [row["permission_id"] for row in listed["requests"]] == [deploy.permission_id, merge.permission_id]
    for row in listed["requests"]:
        assert set(row) == {"permission_id", "fleet", "kind", "asked_by", "task_title", "asked_at", "answerable", "project"}
        assert row["answerable"] is True and row["fleet"] == "example" and row["asked_by"] == "manager"
    assert [row["task_title"] for row in listed["requests"]] == ["Ship it", "Add the shop page"]
    assert [row["project"] for row in listed["requests"]] == [None, "shop"], "only a merge names its project"
    assert answer_module.waiting_count(team.access, team.package) == 2


def test_a_row_is_not_answerable_without_a_name_or_a_target_that_parses(team):
    task, commit, merge = _merge_request(team)
    odd = team.ask(team.task("Odd one"), "merge", "everything into main", gp.MERGE_CONSTRAINTS)
    listed = answer_module.waiting(team.access, team.package)
    assert listed["unread"] == [], "a request that cannot be answered here was still read"
    rows = {row["permission_id"]: row["answerable"] for row in listed["requests"]}
    assert rows == {merge.permission_id: True, odd.permission_id: False}
    projects = {row["permission_id"]: row["project"] for row in answer_module.waiting(team.access, team.package)["requests"]}
    assert projects == {merge.permission_id: "shop", odd.permission_id: None}
    team.aliases.clear()
    assert {row["answerable"] for row in answer_module.waiting(team.access, team.package)["requests"]} == {False}


def _ended(team, number):
    """A request nobody can approve any more: its task was withdrawn."""
    task = team.task(f"Given up {number}")
    asked = team.ask(task, "deploy", f"release {number}")
    tasks.withdraw(team.lead, str(uuid4()), task.task_id, reason="No longer needed")
    return asked


def test_a_request_whose_work_has_ended_neither_counts_nor_takes_a_place(team, monkeypatch):
    monkeypatch.setattr(answer_module, "COUNT_CAP", 2)
    moved = team.task("Moved on")
    team.ask(moved, "deploy", "the old way")
    tasks.reassign(team.lead, str(uuid4()), moved.task_id, bot_id="other", reason="Another pair of eyes")
    live = team.ask(team.task("Ship it"), "deploy", "the shop to production")
    for number in range(4):
        _ended(team, number)
    listed = answer_module.waiting(team.access, team.package)
    assert [row["permission_id"] for row in listed["requests"]] == [live.permission_id]
    assert (listed["more"], listed["unread"], answer_module.waiting_count(team.access, team.package)) == (False, [], 1)
    answer_module.answer(team.access, team.package, team.plan(live))
    assert _both(team) == ([], 0, [])


def test_the_cli_list_marks_a_request_that_can_only_be_declined_and_puts_it_last(team, monkeypatch):
    monkeypatch.setattr(answer_module, "CLI_LIMIT", 3)
    bindings = {"host_uid": team.lead.host_uid, "fleet_uid": team.lead.fleet_uid}

    def listed():
        rows, more, unread = answer_module.cli_rows(team.conn, team.lead.root, team.lead.context.fleet, bindings)
        assert unread is False
        return [(row["permission_id"], row["open"]) for row in rows], more
    live = [team.ask(team.task(f"Ship {number}"), "deploy", f"part {number}").permission_id for number in range(2)][::-1]
    first, second = (_ended(team, number) for number in range(2))
    assert listed() == ([(live[0], True), (live[1], True), (second.permission_id, False)], True)
    answer_module.answer(team.access, team.package, team.plan(second, "decline"))
    assert listed() == ([(live[0], True), (live[1], True), (first.permission_id, False)], False), "it can still be declined"
    _unreadable_record(team)
    assert answer_module.cli_rows(team.conn, team.lead.root, team.lead.context.fleet, bindings) == ([], False, True)


def _unreadable_record(team):
    """A record of the team "example" that no read of its tasks can make sense of."""
    emit_batch(team.lead.root, [{"event_type": "system", "emitter": TASK_EMITTER, "fleet": "example", "payload": {
        "event": TASK_MOVED, "subject_kind": "fleet", "subject": "example", "data": {"task_id": "not a move"}}}])


def test_the_list_is_bounded_and_says_when_there_is_more(team):
    task = team.task()
    for number in range(23):
        team.ask(task, "deploy", f"release {number}")
    listed = answer_module.waiting(team.access, team.package)
    assert len(listed["requests"]) == 20 and listed["more"] is True
    assert listed["requests"][0]["asked_at"] >= listed["requests"][-1]["asked_at"]
    assert answer_module.waiting_count(team.access, team.package) == 23


def test_the_count_stops_at_99(team, monkeypatch):
    rows = [("2026-12-12T00:00:00Z", {})] * 150
    monkeypatch.setattr(answer_module, "_waiting_rows", lambda access, package: (rows, True, []))
    assert answer_module.waiting_count(team.access, team.package) == 99


# --- a team that cannot be read is not a team with nothing waiting ------------------------------------
# Two committed teams in one real Plane database: "example", whose records each test breaks, and "other",
# whose one request can always be read.

def _second_team(team, monkeypatch):
    """The team "other", with one request of its own; its permission id."""
    uid = resolve(team.conn, "fleet", "other", now="2026-12-12T00:00:00Z")
    bots = {bot: tasks.TaskActor(resolve_party(team.conn, "bot:other/" + bot, now="2026-12-12T00:00:00Z", fleet_uid=uid),
                                 "bot:other/" + bot) for bot in ("manager", "engineer")}
    fleet = FleetConfig("other", "other", "manager", bots={bot: BotConfig(bot, bot, []) for bot in bots},
                        projects={"site": ProjectConfig("site", "Site", repos=["owner/site"])})
    lead = tasks.TaskOperationContext(replace(team.lead.context, fleet=fleet), team.lead.host_uid, uid, bots["manager"], bots)
    uids = {"example": team.lead.fleet_uid, "other": uid}
    monkeypatch.setattr(answer_module, "_aliases", lambda access, installation: (dict(team.aliases), set(uids)))
    monkeypatch.setattr(answer_module, "_bindings", lambda root, package, name: (team.lead.host_uid, uids[name]))
    task = tasks.admit(lead, str(uuid4()), title="Put the site online")
    tasks.assign(lead, str(uuid4()), task.task_id, bot_id="engineer")
    scope = permissions.PermissionScope("deploy", "the site", "Only this version")
    return permissions.request_permission(lead, str(uuid4()), task.task_id, scope=scope, reason="Ready").permission.permission_id


def _both(team):
    """The list and the count of one computer; they agree, whatever the records say."""
    listed, count = (read(team.access, team.package) for read in (answer_module.waiting, answer_module.waiting_count))
    assert (count is None) == (listed["unread"] != []), "the count is a number exactly when every team was read"
    assert count is None or count == len(listed["requests"])
    return [row["permission_id"] for row in listed["requests"]], count, listed["unread"]


def _receipt(team, permission, event="permission_requested"):
    """The file on this computer that proves the request's row (or, with ``event``, its answer's)."""
    folder = team.lead.root / "state/requests" / team.lead.fleet_uid
    detail, = team.conn.execute("SELECT detail FROM events WHERE source_ref=? AND event=?",
                                ("permission:" + permission.permission_id, event)).fetchone()
    path = folder / (json.loads(detail)["operation_request_id"] + ".json")
    assert path.is_file()
    return path


def _change(team, sql, *values):
    """Change the records in place, as damage would: whatever the database's own rules say."""
    team.conn.execute("PRAGMA foreign_keys=OFF")
    assert team.conn.execute(sql, values).rowcount > 0


def test_a_team_with_no_records_yet_is_read_and_has_nothing_waiting(team, monkeypatch):
    other = _second_team(team, monkeypatch)
    assert _both(team) == ([other], 1, []), "no task and no request is a true nothing"
    team.task()
    assert _both(team) == ([other], 1, []), "and so is a task nobody asked about"


ROOT_READS = pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")


@pytest.mark.parametrize("broken", [
    "damaged receipt", "damaged row", "task gone", "lost answer", "unreadable record",
    pytest.param("closed receipt", marks=ROOT_READS), pytest.param("closed folder", marks=ROOT_READS)])
def test_one_team_that_cannot_be_read_is_named_and_the_others_requests_stay_listed(team, monkeypatch, broken):
    other = _second_team(team, monkeypatch)
    readable = team.ask(team.task("Ship it"), "deploy", "the shop").permission_id
    permission = team.ask(team.task("Clear the photos"), "delete", "the old photos")
    assert _both(team) == ([permission.permission_id, readable, other], 3, [])
    receipt, ref = _receipt(team, permission), "permission:" + permission.permission_id
    left = [readable, other]
    closed = None
    if broken == "damaged receipt":
        receipt.write_text("{")
    elif broken == "damaged row":
        _change(team, "UPDATE events SET detail='{' WHERE source_ref=? AND event='permission_requested'", ref)
    elif broken == "lost answer":  # answered, but nothing proves the answer: neither waiting nor over
        answer_module.answer(team.access, team.package, team.plan(permission, "decline"))
        assert _both(team) == (left, 2, [])
        _receipt(team, permission, "permission_declined").unlink()
    elif broken == "unreadable record":
        _unreadable_record(team)
        left = [other]
    elif broken == "task gone":
        _change(team, "DELETE FROM work_items WHERE work_item_id=?", permission.task_id)
    else:
        closed, left = (receipt, [readable, other]) if broken == "closed receipt" else (receipt.parent, [other])
        mode = closed.stat().st_mode
        closed.chmod(0)
    try:
        assert _both(team) == (left, None, ["example"])
    finally:
        if closed is not None:
            closed.chmod(mode)


def test_a_row_that_is_no_request_of_this_computer_is_not_one_it_could_not_read(team):
    """Any bot can write a row that looks like a request. One that names no receipt this computer could have
    made, one that is not there, or the receipt of something else, is not a request: the team was still read
    in full, so one such row cannot keep a computer at "can't tell"."""
    task = team.task()
    kept, forged, borrowed, invented = (team.ask(task, "deploy", target) for target in ("the shop", "one", "two", "three"))
    _receipt(team, invented).unlink()
    _change(team, "UPDATE events SET detail='{}' WHERE source_ref=?", "permission:" + forged.permission_id)
    other_receipt = team.conn.execute("SELECT detail FROM events WHERE source_ref=?", ("permission:" + kept.permission_id,)).fetchone()[0]
    _change(team, "UPDATE events SET detail=? WHERE source_ref=?", other_receipt, "permission:" + borrowed.permission_id)
    assert _both(team) == ([kept.permission_id], 1, [])


def test_a_computer_restored_without_its_receipts_starts_from_nothing_waiting(team):
    """A backup leaves the receipts out. Nobody can answer the old requests any more, so none of them waits,
    and a request made after the restore is counted as on any computer."""
    team.ask(team.task(), "deploy", "the shop")
    shutil.rmtree(team.lead.root / "state/requests")
    assert _both(team) == ([], 0, [])
    fresh = team.ask(team.task(), "deploy", "the shop again")
    assert _both(team) == ([fresh.permission_id], 1, [])


def test_a_long_life_of_requests_is_can_t_tell_only_while_an_older_one_may_wait(team, monkeypatch):
    """A read proves the newest ones. Of the older ones only one with no recorded answer matters."""
    monkeypatch.setattr(permissions, "WAITING_SCAN", 2)
    task = team.task()
    oldest, *older = (team.ask(task, "deploy", f"release {number}") for number in range(4))
    for permission in older:
        answer_module.answer(team.access, team.package, team.plan(permission, "decline"))
    newest = [team.ask(task, "deploy", target).permission_id for target in ("the shop", "the site")][::-1]

    def more():
        return answer_module.waiting(team.access, team.package)["more"]
    assert (_both(team), more()) == ((newest, None, ["example"]), True)
    receipt = _receipt(team, oldest)
    kept = receipt.rename(receipt.with_suffix(".kept"))
    assert (_both(team), more()) == ((newest, 2, []), False), "an older row that is no request does not wait either"
    kept.rename(receipt)
    answer_module.answer(team.access, team.package, team.plan(oldest))
    assert (_both(team), more()) == ((newest, 2, []), False)
    _receipt(team, older[0], "permission_declined").unlink()
    assert (_both(team), more()) == ((newest, 2, []), False), "an answer this old is trusted without its proof"


@pytest.mark.parametrize("broken", ["a table is missing", "the database is damaged", "the database is gone"])
def test_a_database_that_cannot_be_read_leaves_every_team_unread(team, monkeypatch, broken):
    """A committed team always has its database, so one that is not there was lost: never "nothing waits"."""
    _second_team(team, monkeypatch)
    team.ask(team.task(), "deploy", "the shop")
    path = db_file(team.lead.root)
    if broken == "a table is missing":
        team.conn.execute("PRAGMA legacy_alter_table=ON")
        team.conn.execute("ALTER TABLE events RENAME TO events_lost")
    else:
        team.conn.close()
        for part in ("-wal", "-shm"):
            path.with_name(path.name + part).unlink(missing_ok=True)
        path.unlink() if broken == "the database is gone" else path.write_bytes(b"not a database" * 500)
    before = sorted(team.lead.root.rglob("*"))
    assert _both(team) == ([], None, ["example", "other"])
    assert sorted(team.lead.root.rglob("*")) == before, "the read made something"


def test_a_computer_that_cannot_say_which_teams_it_has_names_none(team, monkeypatch):
    """``unread`` is None then: not "every team was read", and not a team's name either."""
    monkeypatch.setattr(answer_module, "_aliases", lambda access, installation: ({}, None))
    assert _both(team) == ([], None, None)
    monkeypatch.setattr(answer_module, "_aliases", lambda access, installation: ({}, set()))
    assert _both(team) == ([], 0, [])


def test_the_cli_list_matches_the_workspace_list_and_leaves_out_decided_requests(team):
    bindings = {"host_uid": team.lead.host_uid, "fleet_uid": team.lead.fleet_uid}
    fleet = team.lead.context.fleet
    task, commit, merge = _merge_request(team, "APPROVE {commit}")
    deploy = team.ask(team.task("Ship it"), "deploy", "the shop to production")
    declined = team.ask(team.task("Not this"), "spend", "100 USD")
    answer_module.answer(team.access, team.package, team.plan(declined, "decline"))

    @contextmanager
    def reader():
        from claudlobby.plane.db import connect_ro, db_file
        conn = connect_ro(db_file(team.lead.root))
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            conn.close()
    with reader() as conn:
        rows, more, unread = answer_module.cli_rows(conn, team.lead.root, fleet, bindings)
    assert more is unread is False
    assert [row["permission_id"] for row in rows] == [
        row["permission_id"] for row in answer_module.waiting(team.access, team.package)["requests"]] == [
        deploy.permission_id, merge.permission_id]
    by_id = {row["permission_id"]: row for row in rows}
    waiting_projects = {row["permission_id"]: row["project"] for row in answer_module.waiting(team.access, team.package)["requests"]}
    assert waiting_projects[merge.permission_id] == by_id[merge.permission_id]["project"]
    assert (by_id[merge.permission_id]["project"], by_id[merge.permission_id]["branch"]) == ("shop", "task/shop-page")
    assert by_id[merge.permission_id]["task_id"] == task.task_id and "project" not in by_id[deploy.permission_id]


def _answered_twice(team, permission, decision="approve"):
    first = answer_module.answer(team.access, team.package, team.plan(permission, decision))
    plan = team.plan(permission, decision)  # the run again, after the reply was lost
    return first, plan, answer_module.answer(team.access, team.package, plan)


def test_a_run_after_a_lost_reply_answers_again_and_records_one_decision(team, monkeypatch):
    from claudlobby import application_permissions
    monkeypatch.setattr(application_permissions, "inspect_permission_notification", lambda *a: "received")
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    first, plan, second = _answered_twice(team, permission)
    assert plan.replay is True and plan.card is None, "the second run asks no card"
    assert first == second == {"decision": "approve", "notified": True}
    assert team.decisions() == [("permission_approved", ALIAS)] and len(team.sent) == 1


def test_a_run_after_a_lost_reply_also_answers_again_for_a_not_yet(team, monkeypatch):
    task, commit, permission = _merge_request(team)
    first, plan, second = _answered_twice(team, permission, "decline")
    assert plan.replay and second["decision"] == "decline" and team.decisions() == [("permission_declined", ALIAS)]


def test_a_notice_that_did_not_go_the_first_time_is_sent_by_the_run_again(team, monkeypatch):
    from claudlobby import application_messages, application_permissions
    state = {"seen": "unknown", "fail": True}

    def deliver(route, **kwargs):
        if state["fail"]:
            raise OSError("the lead could not be reached")
        team.sent.append(kwargs["request_id"])
        state["seen"] = "received"
    monkeypatch.setattr(application_messages, "deliver_bound_message", deliver)
    monkeypatch.setattr(application_permissions, "inspect_permission_notification", lambda *a: state["seen"])
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    assert answer_module.answer(team.access, team.package, team.plan(permission)) == {"decision": "approve", "notified": False}
    assert team.sent == []
    state["fail"] = False
    again = answer_module.answer(team.access, team.package, team.plan(permission))
    assert again == {"decision": "approve", "notified": True} and len(team.sent) == 1
    assert team.decisions() == [("permission_approved", ALIAS)]
    answer_module.answer(team.access, team.package, team.plan(permission))  # told already: nothing more is sent
    assert len(team.sent) == 1


def test_the_request_id_is_not_one_a_bot_can_work_out_and_a_taken_id_is_replaced(team):
    from uuid import NAMESPACE_URL, uuid5
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    public = str(uuid5(NAMESPACE_URL, f"claudlobby:answer:{permission.permission_id}:approve"))
    kept = answer_module._request_id(team.access, permission.permission_id, "approve")
    assert kept != public and answer_module._request_id(team.access, permission.permission_id, "approve") == kept
    tasks.admit(team.lead, kept, title="A bot took the id first")  # a receipt of another operation under it
    assert answer_module.answer(team.access, team.package, team.plan(permission)) == {"decision": "approve", "notified": False}
    assert team.decisions() == [("permission_approved", ALIAS)]
    assert answer_module._request_id(team.access, permission.permission_id, "approve") != kept


def test_answering_one_request_leaves_the_others_waiting_and_listed(team):
    task = team.task()
    first = team.ask(task, "deploy", "the shop to staging")
    second = team.ask(task, "deploy", "the shop to production")
    answer_module.answer(team.access, team.package, team.plan(first))
    assert team.plan(second).card["permission_id"] == second.permission_id
    listed = [row["permission_id"] for row in answer_module.waiting(team.access, team.package)["requests"]]
    assert listed == [second.permission_id] and answer_module.waiting_count(team.access, team.package) == 1


def test_a_report_with_no_actor_or_another_producer_is_no_review(team):
    task, commit, permission = _merge_request(team, "APPROVE {commit}")
    assert team.plan(permission).card["review"]["state"] == "found"
    team.conn.execute("UPDATE events SET actor_uid=NULL WHERE kind='task' AND event='progress'")
    assert team.plan(permission).card["review"]["state"] == "none"
    team.conn.execute("UPDATE events SET actor_uid=? WHERE kind='task' AND event='progress'", (team.lead.bots["reviewer"].uid,))
    team.conn.execute("UPDATE events SET emitter='someone-else' WHERE kind='task' AND event='progress'")
    assert team.plan(permission).card["review"]["state"] == "none"


def test_a_not_yet_needs_only_the_name_when_the_task_cannot_be_read(team, monkeypatch):
    from claudlobby import task_queries
    task, commit, permission = _merge_request(team, "APPROVE {commit}")

    def unreadable(*args, **kwargs):
        raise task_queries.TaskQueryError("the task cannot be read")
    monkeypatch.setattr(task_queries, "show_task", unreadable)
    team.refused(permission, "request_unreadable")
    plan = team.plan(permission, "decline")
    assert plan.card is None


def _real_access(tmp_path, monkeypatch, starts):
    """An access whose database holds ``starts`` (fleet, state, messages, created_at) as team_starts rows,
    all of its one owner's."""
    import json as jsonlib, sqlite3
    from claudlobby.plane import team_start
    db = tmp_path / "access.db"
    with sqlite3.connect(db) as conn:
        conn.execute(team_start._STARTS)
        for number, (fleet, state, messages, created) in enumerate(starts):
            conn.execute("INSERT INTO team_starts VALUES(?,?,?,?,?)",
                         (f"r{number}", f"p{number}", created, "dispatched",
                          jsonlib.dumps({"fleet": fleet, "owner_revision": 1, **({"messages": messages} if messages else {})})))

    @contextmanager
    def connection(write=False):
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()
    monkeypatch.setattr(team_start, "_committed", lambda root, installation, unread=frozenset(): {"alpha", "beta"})
    return SimpleNamespace(root=tmp_path, path=db, _connection=connection, _own_revisions=lambda conn: {1})


def test_the_team_name_is_the_newest_finished_start_of_each_committed_team(tmp_path, monkeypatch):
    allowed = lambda alias: {"state": "allowed", "alias": alias}  # noqa: E731
    access = _real_access(tmp_path, monkeypatch, [
        ("alpha", "x", allowed("human:old"), 1.0), ("alpha", "x", allowed("human:newest"), 3.0),
        ("alpha", "x", {"state": "in_progress", "alias": "human:unfinished"}, 4.0),  # not finished: skipped
        ("beta", "x", None, 5.0),  # no finish yet
        ("gone", "x", allowed("human:gone"), 6.0),  # not a committed team
    ])
    aliases, fleets = answer_module._aliases(access, None)
    assert aliases == {"alpha": "human:newest"} and fleets == {"alpha", "beta"}


def test_the_declared_projects_are_the_requesting_bots_own(team):
    bots = team.lead.context.fleet.bots
    other = GitProject("other", local=str(team.bare))
    bots["manager"] = replace(bots["manager"], projects=(team.project,))
    bots["engineer"] = replace(bots["engineer"], projects=(other,))
    manager = team.lead.bots["manager"]
    assert set(_declared_real(team.lead, manager)) == {"shop"}
    assert set(_declared_real(team.lead, team.lead.bots["engineer"])) == {"other"}
    assert _declared_real(team.lead, tasks.TaskActor("actor_x", "bot:example/nobody")) == {}
