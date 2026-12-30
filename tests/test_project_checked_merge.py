"""`claudlobby project merge --checked`: a team merges what another bot found good, without asking, where the owner lets it.

Each test starts from a change that would merge, and takes one thing away.
"""

from __future__ import annotations

from dataclasses import replace
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import git_projects as gp, task_operations as tasks
from claudlobby.config import GitProject
from claudlobby.plane.identity import resolve_party
from claudlobby.plane.inventory import merged_last
from claudlobby.plane.owner_access import OwnerAccess
from claudlobby.plane.team_merges import room_merges
from claudlobby.project_latest import approved
from claudlobby.report_payload import ReportPayload
from claudlobby.review_queries import checked_by, checkers
from claudlobby.task_permissions import PermissionScope, request_permission
from claudlobby.task_queries import show_task
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_plane_owner_access import OWNER
from tests.test_project_create import git
from tests.test_project_merge import _ask, _crash_after_the_update, _decide, _do, _main, shop  # noqa: F401
from tests.test_releases import installed  # noqa: F401
from tests.test_task_operations import estate  # noqa: F401
from tests.test_task_write_cli import active  # noqa: F401

BRANCH = "task/page"
SPARE = "spare"


def _id():
    return str(uuid4())


class Shop:
    """A team with a lead (manager), an engineer (worker) and a reviewer (other), and a second reviewer on call."""

    def __init__(self, estate, shop, tmp_path):
        ctx, self.conn = estate
        self.bare, self.work = shop
        self.tmp_path = tmp_path
        alias = "bot:example/" + SPARE
        actor = tasks.TaskActor(resolve_party(self.conn, alias, now="2026-09-28T00:00:00Z", fleet_uid=ctx.fleet_uid), alias)
        fleet = ctx.context.fleet
        bots = {**fleet.bots, "other": replace(fleet.bots["other"], role="reviewer")}
        bots[SPARE] = replace(bots["worker"], bot_id=SPARE, name=SPARE)
        self.lead = replace(ctx, bots={**ctx.bots, SPARE: actor},
                            context=replace(ctx.context, fleet=replace(fleet, bots=bots)))
        person = "human:owner"
        self.human = replace(ctx, caller_fleet_uid=None, caller=tasks.TaskActor(
            resolve_party(self.conn, person, now="2026-12-12T00:00:00Z", fleet_uid=ctx.fleet_uid), person))
        self.project = GitProject("shop", local=str(self.bare))
        self.store = OwnerAccess.initialize(ctx.root)
        self.owner = self.store.confirm_pairing(self.store.begin_pairing(OWNER).token, expected_principal=OWNER)
        self.allow()

    def allow(self):
        self.store.allow_checked_merges(expected_owner=self.owner, fleet_uid=self.lead.fleet_uid,
                                        actor_uid=self.human.caller.uid, actor_alias=self.human.caller.alias)

    def role(self, bot, role):
        fleet = self.lead.context.fleet
        bots = {**fleet.bots, bot: replace(fleet.bots[bot], role=role)}
        self.lead = replace(self.lead, context=replace(self.lead.context, fleet=replace(fleet, bots=bots)))

    def leaves(self, bot):
        """The team without this bot, as ``off_edit`` leaves it."""
        fleet = self.lead.context.fleet
        self.lead = replace(self.lead, bots={name: actor for name, actor in self.lead.bots.items() if name != bot},
                            context=replace(self.lead.context, fleet=replace(fleet, bots={
                                name: config for name, config in fleet.bots.items() if name != bot})))

    def commit(self, branch=BRANCH, files=None, *, base="origin/main", author="worker@example.invalid", committer=None,
               remove=(), move=()):
        git("fetch", "-q", "origin", cwd=self.work)
        if git("rev-parse", "--verify", "-q", branch, cwd=self.work).returncode:
            git("switch", "-qc", branch, base, cwd=self.work)
        else:
            git("switch", "-q", branch, cwd=self.work)
        for name, text in (files or {"page": _id()}).items():
            (self.work / name).parent.mkdir(parents=True, exist_ok=True)
            (self.work / name).write_text(text)
        for name in remove:
            git("rm", "-q", name, cwd=self.work)
        for old, new in move:
            git("mv", old, new, cwd=self.work)
        git("add", "-A", cwd=self.work)
        made = git("commit", "-qm", "Add the page", cwd=self.work, GIT_AUTHOR_EMAIL=author,
                   GIT_COMMITTER_EMAIL=committer or author)
        assert made.returncode == 0, made.stderr
        assert git("push", "-q", "origin", branch, cwd=self.work).returncode == 0
        return git("rev-parse", "HEAD", cwd=self.work).stdout.strip()

    def task(self, project_key="shop", to="worker"):
        task = tasks.admit(self.lead, _id(), title="Add the shop page", project_key=project_key)
        return tasks.assign(self.lead, _id(), task.task_id, bot_id=to).task_id

    def shown(self, task):
        return show_task(self.conn, task, fleet_uid=self.lead.fleet_uid)

    def give(self, task, bot):
        tasks.reassign(self.lead, _id(), task, bot_id=bot, reason="Next step")

    def report(self, task, bot, words, how="progress"):
        """One report of the bot that holds the task."""
        caller = replace(self.lead, caller=self.lead.bots[bot])
        held = self.shown(task).current_assignment
        if all(event.event != "accepted" for event in held.history):
            tasks.accept(caller, _id(), held.assignment_id)
        text = {"summary": words} if how in ("progress", "complete") else {"reason": words}
        verb, status = {"progress": (tasks.progress, "progress"), "block": (tasks.block, "blocked"),
                        "return": (tasks.return_assignment, "blocked"), "complete": (tasks.complete, "completed"),
                        "fail": (tasks.fail, "failed")}[how]
        verb(caller, _id(), held.assignment_id, ReportPayload(status, **text))

    def judge(self, task, commit, bot="other", verdict="APPROVE", how="progress"):
        """The bot checks the commit and the lead takes the task back."""
        self.give(task, bot)
        self.report(task, bot, f"{verdict} {commit}\nThe tests ran.", how)
        self.give(task, "manager")

    def checked(self, commit=None, branch=BRANCH):
        """A task that would merge now, and its commit."""
        commit = commit or self.commit(branch)
        task = self.task()
        self.judge(task, commit)
        return task, commit

    def merge(self, task, commit, *, branch=BRANCH, request_id=None, project=None):
        return gp.merge_checked(self.lead, request_id or _id(), project or self.project, task_id=task,
                                branch=branch, commit=commit)

    def refuses(self, reason, task, commit, **how):
        before = _main(self.bare), self.merges()
        with pytest.raises(gp.ProjectGitError) as refused:
            self.merge(task, commit, **how)
        assert refused.value.reason == reason, refused.value
        assert (_main(self.bare), self.merges()) == before, "nothing changed"
        return str(refused.value)

    def ask(self, task, commit, branch=BRANCH):
        return _ask(self.lead, self.project, SimpleNamespace(task_id=task), branch, commit, self.tmp_path)[0].permission

    def merges(self):
        return [json.loads(row[0])["data"] if "data" in json.loads(row[0]) else json.loads(row[0]) for row in
                self.conn.execute("SELECT detail FROM events WHERE event='project_merged' ORDER BY ingest_seq")]

    def room(self):
        return room_merges(self.conn, root=self.lead.root, host_uid=self.lead.host_uid, fleet_uid=self.lead.fleet_uid)


@pytest.fixture
def team(estate, shop, tmp_path):  # noqa: F811
    return Shop(estate, shop, tmp_path)


# --- the merge itself ----------------------------------------------------------


def test_a_checked_change_merges_and_leaves_one_line(team):
    start = _main(team.bare)
    task, commit = team.checked()
    done = team.merge(task, commit)
    assert done.as_dict() == {"request_id": done.request_id, "project": "shop", "task_id": task, "checked_by": ["other"],
                              "branch": BRANCH, "commit": commit, "before": start, "after": commit, "replayed": False,
                              "merge": "fast_forward"}
    assert _main(team.bare) == commit
    assert git("reflog", "-1", "--format=%gs", "main", cwd=team.bare).stdout.strip() == (
        f"project merge of {BRANCH} at {commit}: task {task}, checked by other, request {done.request_id}")
    (merge,) = team.merges()
    assert merge["checked_by"] == ["other"] and "permission_id" not in merge
    room = team.room()
    (line,) = room["merges"]
    assert {key: line[key] for key in ("by", "checked_by", "project", "branch", "commit", "task_id", "task_title")} == {
        "by": "manager", "checked_by": ["other"], "project": "shop", "branch": BRANCH, "commit": commit, "task_id": task,
        "task_title": "Add the shop page"}
    assert room["merges_window"] == {"limit": 20, "truncated": False, "unread": False}


def test_only_the_lead_and_only_a_project_kept_here(team, monkeypatch):
    task, commit = team.checked()
    lead = team.lead
    team.lead = replace(lead, caller=lead.bots["worker"])
    team.refuses("not_the_lead", task, commit)
    team.lead = lead
    team.refuses("unsupported_origin", task, commit, project=GitProject("shop", github="owner/shop"))
    from claudlobby.plane import team_answer
    with monkeypatch.context() as patch:
        patch.setattr(team_answer, "project_copy", lambda project: "owner/shop")
        assert "--request" in team.refuses("github_copy", task, commit)
    team.merge(task, commit)


# --- what the owner said -------------------------------------------------------


def test_off_it_asks_until_the_owner_lets_it_and_again_after_a_new_pairing(team):
    task, commit = team.checked()
    team.store.revoke_checked_merges(expected_owner=team.owner, fleet_uid=team.lead.fleet_uid)
    assert "--request" in team.refuses("not_allowed", task, commit)
    # Another team's yes is not this one's.
    team.store.allow_checked_merges(expected_owner=team.owner, fleet_uid="fleet_" + "2" * 32,
                                    actor_uid=team.human.caller.uid, actor_alias=team.human.caller.alias)
    team.refuses("not_allowed", task, commit)
    team.allow()
    team.owner = team.store.revoke_owner(expected_revision=team.owner.revision)
    team.refuses("not_allowed", task, commit)
    team.owner = team.store.confirm_pairing(team.store.begin_pairing(OWNER).token, expected_principal=OWNER)
    team.refuses("not_allowed", task, commit)
    team.allow()
    team.merge(task, commit)


def test_a_grant_that_cannot_be_read_is_none(team):
    task, commit = team.checked()
    team.store.path.write_bytes(b"not a database")
    team.refuses("not_allowed", task, commit)


def _put(team, state, permission):
    if state in ("approved", "revoked"):
        _decide(team.human, permission)
    if state != "waiting" and state != "approved":
        _decide(team.human, permission, {"declined": "decline", "revoked": "revoke"}[state])


@pytest.mark.parametrize("state", ["waiting", "declined", "revoked"])
def test_what_the_owner_has_not_agreed_to_keeps_asking(team, state):
    first = team.commit()
    task = team.task()
    team.give(task, "manager")
    _put(team, state, team.ask(task, first))
    # The same commit, a new one on top of it, and the same commit under another task.
    team.judge(task, first)
    assert "--request" in team.refuses("owner_decides", task, first)
    other = team.checked(first)[0]
    team.refuses("owner_decides", other, first)
    second = team.commit()
    team.judge(task, second)
    team.refuses("owner_decides", task, second)
    team.judge(other, second)
    team.refuses("owner_decides", other, second)


def test_an_agreed_request_and_one_about_something_else_do_not_ask(team):
    task, commit = team.checked()
    _put(team, "approved", team.ask(task, commit))
    apart = team.commit("task/apart", {"apart": "apart"})
    elsewhere = team.task(to="manager")
    _put(team, "declined", team.ask(elsewhere, apart, "task/apart"))
    # Nor does a declined commit that the project's repository doesn't hold.
    _put(team, "declined", request_permission(team.lead, _id(), elsewhere, scope=gp.merge_scope(
        "shop", "task/gone", "f" * 40), reason="Reviewed").permission)
    team.merge(task, commit)


def test_a_declined_merge_request_in_other_words_counts_for_its_task(team):
    task, commit = team.checked()
    asked = request_permission(team.lead, _id(), task, scope=PermissionScope(
        "merge", "the shop page, please", "Only this one"), reason="Reviewed").permission
    _decide(team.human, asked, "decline")
    team.refuses("owner_decides", task, commit)
    team.merge(team.checked(commit)[0], commit)


@pytest.mark.parametrize("declined", [False, True])
def test_every_request_is_looked_at_however_many_there_are(team, declined):
    task, commit = team.checked()
    team.ask(team.task(to="manager"), team.commit("task/apart", {"apart": "apart"}), "task/apart")
    (apart,) = team.conn.execute("SELECT event_id FROM events WHERE event='permission_requested'").fetchone()
    if declined:
        _put(team, "declined", team.ask(task, commit))
    # 1,100 more about the other change: after the declined one, or before everything.
    columns = ", ".join(row[1] for row in team.conn.execute("PRAGMA table_info(events)")
                        if row[1] not in ("event_id", "ingest_seq"))
    team.conn.execute("PRAGMA foreign_keys=OFF")
    team.conn.execute(
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<1100) "
        f"INSERT INTO events (event_id, ingest_seq, {columns}) SELECT 'ev_' || lower(hex(randomblob(16))), "
        f"{'1000000 + i' if declined else '-i'}, {columns} FROM n, events WHERE event_id=?", (apart,))
    team.conn.commit()
    if declined:
        team.refuses("owner_decides", task, commit)
    else:
        team.merge(task, commit)


def test_a_request_that_cannot_be_read_asks(team):
    task, commit = team.checked()
    _put(team, "approved", team.ask(task, commit))
    team.conn.execute("DROP TRIGGER IF EXISTS events_no_update")
    team.conn.execute("UPDATE events SET detail='{' WHERE event='permission_requested'")
    team.conn.commit()
    team.refuses("owner_decides", task, commit)


# --- what the checkers said ------------------------------------------------------


def test_nobody_was_given_it_to_check(team):
    commit = team.commit()
    task = team.task()
    team.report(task, "worker", f"APPROVE {commit}")  # the engineer isn't one that checks
    team.give(task, "manager")
    assert "--request" in team.refuses("not_checked", task, commit)
    # Nor does the lead's own word count, when it is one that checks.
    team.role("manager", "reviewer")
    team.report(task, "manager", f"APPROVE {commit}")
    team.refuses("not_checked", task, commit)
    team.role("other", "worker")  # a team without one that checks
    team.refuses("not_checked", task, commit)


@pytest.mark.parametrize("words,how", [
    ("Looks fine", "progress"), ("CHANGES {commit}\nThe total is wrong", "progress"), ("APPROVE {short}", "progress"),
    ("APPROVE {before}", "progress"), ("I would APPROVE {commit}", "progress"), ("APPROVE {commit}", None)])
def test_a_checker_that_did_not_find_this_commit_good(team, words, how):
    before, commit = team.commit(), team.commit()
    task = team.task()
    team.give(task, "other")
    if how is not None:
        team.report(task, "other", words.format(commit=commit, short=commit[:12], before=before), how)
    team.give(task, "manager")
    team.refuses("not_approved", task, commit)
    team.judge(task, commit)
    team.merge(task, commit)


@pytest.mark.parametrize("words,how", [
    ("I can't tell whether the total is right", "block"), ("One more thing about {short}", "progress"),
    ("CHANGES {commit}", "progress"), ("Can't go on", "return")])
def test_only_the_newest_report_counts(team, words, how):
    commit = team.commit()
    task = team.task()
    team.give(task, "other")
    team.report(task, "other", f"APPROVE {commit}")
    team.report(task, "other", words.format(commit=commit, short=commit[:12]), how)
    if how == "return":
        tasks.assign(team.lead, _id(), task, bot_id="manager")
    else:
        team.give(task, "manager")
    team.refuses("not_approved", task, commit)


def test_every_checker_that_was_given_it_agrees(team):
    team.role(SPARE, "reviewer")
    first = team.commit()
    task = team.task()
    team.judge(task, first, SPARE, "CHANGES")
    second = team.commit()
    team.judge(task, second)
    team.refuses("not_approved", task, second)  # the one that asked for changes hasn't seen the new commit
    team.give(task, SPARE)
    team.give(task, "manager")
    team.refuses("not_approved", task, second)  # given again, and it hasn't answered
    team.judge(task, second, SPARE)
    for again in (SPARE, "other"):  # each on its own, though both once found this commit good
        team.give(task, again)
        team.give(task, "manager")
        team.refuses("not_approved", task, second)
        if again == SPARE:
            team.judge(task, second, SPARE)
    team.judge(task, second)
    assert team.merge(task, second).checked_by == ("other", SPARE)


def test_a_checker_given_the_task_again_answers_again(team):
    task, commit = team.checked()
    team.give(task, "other")
    team.give(task, "manager")
    team.refuses("not_approved", task, commit)


@pytest.mark.parametrize("then", [None, "It is out of my hands"])
def test_a_bot_that_asked_for_changes_stands_in_the_way_without_its_role(team, then):
    commit = team.commit()
    task = team.task()
    team.role(SPARE, "reviewer")
    team.give(task, SPARE)
    team.report(task, SPARE, f"CHANGES {commit}")
    if then:
        team.report(task, SPARE, then, "block")
    team.role(SPARE, "worker")
    team.judge(task, commit)
    team.refuses("not_approved", task, commit)
    team.judge(task, commit, SPARE)
    assert team.merge(task, commit).checked_by == ("other",)


def test_the_word_of_a_bot_that_left_lets_nothing_merge(team):
    task, commit = team.checked()
    team.leaves("other")
    assert "--request" in team.refuses("not_checked", task, commit)
    # Another one that checks takes its place, also where the one that left never answered.
    team.role(SPARE, "reviewer")
    team.judge(task, commit, SPARE)
    assert team.merge(task, commit).checked_by == (SPARE,)


def test_a_bot_that_asked_for_changes_and_left_leaves_it_to_the_owner(team):
    team.role(SPARE, "reviewer")
    first = team.commit()
    task = team.task()
    team.judge(task, first, SPARE, "CHANGES")
    second = team.commit()
    team.judge(task, second)
    team.refuses("not_approved", task, second)
    team.leaves(SPARE)
    said = team.refuses("checker_left", task, second)
    assert "--request" in said and "in the reason" in said
    # One that can still look again is asked first.
    team.role("worker", "reviewer")
    team.judge(task, second, "worker", "CHANGES")
    team.role("worker", "worker")
    team.refuses("not_approved", task, second)


def test_the_only_bot_that_checked_asked_for_changes_and_left(team):
    commit = team.commit()
    task = team.task()
    team.judge(task, commit, verdict="CHANGES")
    team.leaves("other")
    team.refuses("checker_left", task, commit)
    team.refuses("checker_left", task, team.commit())


def test_a_commit_by_a_bot_that_left_is_the_owners(team):
    commit = team.commit(author="spare@example.invalid")
    task, _ = team.checked(commit)
    team.leaves(SPARE)
    assert "--request" in team.refuses("other_author", task, commit)


def test_an_approval_that_was_taken_back_with_the_bot_asks_again(team):
    commit = team.commit()
    task = team.task(to=SPARE)
    asked = request_permission(replace(team.lead, caller=team.lead.bots[SPARE]), _id(), task, scope=gp.merge_scope(
        "shop", BRANCH, commit), reason="Reviewed").permission
    team.human = replace(team.human, bots=team.lead.bots)
    _put(team, "revoked", asked)
    team.leaves(SPARE)
    team.judge(task, commit)
    assert "--request" in team.refuses("owner_decides", task, commit)


# --- whose commits, and what they change ---------------------------------------


@pytest.mark.parametrize("author,committer", [
    ("other@example.invalid", None), ("worker@example.invalid", "other@example.invalid"),
    ("somebody@else.invalid", None), ("somebody@else.invalid", "worker@example.invalid"),
    ("worker@example.invalid", "somebody@else.invalid"),
    ("worker@other-team.invalid", None)])
def test_every_commit_is_by_one_of_the_team_that_did_not_check_it(team, author, committer):
    team.commit(author=author, committer=committer)
    commit = team.commit()  # the last one is the engineer's
    task, _ = team.checked(commit)
    assert "--request" in team.refuses("other_author", task, commit)


def test_the_repositorys_own_names_for_people_change_nothing(team):
    team.commit(files={".mailmap": "Worker <worker@example.invalid> <somebody@else.invalid>\n"})
    commit = team.commit(author="somebody@else.invalid")
    git("--git-dir", str(team.bare), "config", "mailmap.blob", commit + ":.mailmap")
    team.refuses("other_author", team.checked(commit)[0], commit)


@pytest.mark.parametrize("path", [
    "CLAUDE.md", "shop/deep/agents.MD", ".Claude/settings.json", "shop/.claude/skills/x.md", ".github/workflows/x.yml",
    ".husky/pre-commit", ".githooks/pre-push", ".mcp.json", "CLAUDE.local.md", "vercel.json", "app/Dockerfile", "Procfile",
    "docker-compose.yml", "docker-compose.yaml", "compose.yml", "wrangler.toml", "wrangler.jsonc", "lefthook.yaml",
    ".lefthook.yml", ".lefthook.yaml", ".circleci/config.yml", "Jenkinsfile", "app/Dockerfile.prod"])
def test_what_steers_the_bots_or_puts_a_project_online_is_the_owners(team, path):
    commit = team.commit(files={path: "text"})
    assert "--request" in team.refuses("steering_files", team.checked(commit)[0], commit)


@pytest.mark.parametrize("how", [{"remove": ["shop/CLAUDE.md"]}, {"move": [("shop/CLAUDE.md", "shop/notes.md")]}])
def test_taking_such_a_file_away_is_the_owners_too(team, how):
    ground = team.commit("task/ground", {"shop/CLAUDE.md": "The shop's rules, which are long enough to be found again.\n"})
    gp._git(team.bare, "update-ref", "refs/heads/main", ground)
    commit = team.commit(**how, files={"page": "page"})
    team.refuses("steering_files", team.checked(commit)[0], commit)


def test_ordinary_files_with_similar_names_merge(team):
    commit = team.commit(files={"src/hooks/use-cart.js": "x", "docs/claude.md.txt": "x", "github/readme.md": "x",
                                "docs/dockerfile-notes.md": "x",
                                "caf\u00e9 menu.txt": "x"})
    team.merge(team.checked(commit)[0], commit)


# --- branch and main -----------------------------------------------------------


def test_the_branch_is_at_that_commit(team):
    task, commit = team.checked()
    team.commit()
    team.refuses("branch_moved", task, commit)
    team.refuses("commit_missing", task, "f" * 40)
    team.refuses("invalid_commit", task, commit[:12])
    team.refuses("invalid_branch", task, commit, branch="main")


def test_a_commit_without_what_main_has_is_never_merged_with_a_merge_commit(team):
    start = _main(team.bare)
    first, one = team.checked()
    two = team.commit("task/two", {"two": "two"}, base=start)
    second = team.checked(two)[0]
    team.merge(first, one)
    assert "merge main into the branch" in team.refuses("behind_main", second, two, branch="task/two")
    git("fetch", "-q", "origin", cwd=team.work)
    git("switch", "-q", "task/two", cwd=team.work)
    author = {"GIT_AUTHOR_EMAIL": "worker@example.invalid", "GIT_COMMITTER_EMAIL": "worker@example.invalid"}
    assert git("merge", "-q", "--no-edit", "origin/main", cwd=team.work, **author).returncode == 0
    assert git("push", "-q", "origin", "task/two", cwd=team.work).returncode == 0
    mended = git("rev-parse", "HEAD", cwd=team.work).stdout.strip()
    team.refuses("not_approved", second, mended, branch="task/two")
    team.judge(second, mended)
    assert team.merge(second, mended, branch="task/two").after == mended == _main(team.bare)


@pytest.mark.parametrize("contained", [True, False])
def test_main_that_moves_between_the_checks_and_the_merge_refuses(team, monkeypatch, contained):
    start = _main(team.bare)
    middle = team.commit()
    apart = team.commit("task/apart", {"apart": "apart"}, base=start)
    task, commit = team.checked(team.commit())
    real = gp._run
    moved = middle if contained else apart

    def racing(git_dir, *args, **kwargs):
        if args[0] == "update-ref":
            real(git_dir, "update-ref", "refs/heads/main", moved, start)
        return real(git_dir, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(gp, "_run", racing)
        with pytest.raises(gp.ProjectGitError) as refused:
            team.merge(task, commit)
    assert refused.value.reason == "main_moved" and _main(team.bare) == moved and not team.merges()


# --- the task --------------------------------------------------------------------


def test_the_task_is_open_for_this_project_and_with_the_lead(team):
    commit = team.commit()
    plain = team.task(project_key=None)
    team.judge(plain, commit)
    assert "--request" in team.refuses("other_project", plain, commit)
    task, _ = team.checked(commit)
    team.give(task, "worker")
    team.refuses("task_not_held", task, commit)
    team.give(task, "manager")
    team.report(task, "manager", "Done", "complete")
    team.refuses("task_closed", task, commit)


# --- again -----------------------------------------------------------------------


def test_the_same_request_answers_the_same_and_another_finds_it_merged(team):
    task, commit = team.checked()
    request = _id()
    first = team.merge(task, commit, request_id=request)
    team.store.revoke_checked_merges(expected_owner=team.owner, fleet_uid=team.lead.fleet_uid)
    team.report(task, "manager", "Done", "complete")
    assert team.merge(task, commit, request_id=request) == replace(first, replayed=True)
    team.refuses("already_merged", task, commit)
    assert len(team.merges()) == 1


@pytest.mark.parametrize("where", ["in the write", "before it"])
@pytest.mark.parametrize("again", ["the same", "another"])
def test_a_merge_that_was_cut_off_is_recorded_once(team, monkeypatch, where, again):
    start = _main(team.bare)
    task, commit = team.checked()
    request = _id()
    target = {"before it": {"target": (tasks, "_prepare")}, "in the write": {}}[where]
    _crash_after_the_update(monkeypatch, lambda: team.merge(task, commit, request_id=request), **target)
    assert _main(team.bare) == commit and not team.merges()
    # Off meanwhile, and closed: the merge happened under the yes, so it is recorded.
    team.store.revoke_checked_merges(expected_owner=team.owner, fleet_uid=team.lead.fleet_uid)
    done = team.merge(task, commit, request_id=request if again == "the same" else _id())
    assert (done.before, done.after, done.checked_by) == (start, commit, ("other",))
    if again == "another":
        team.refuses("already_merged", task, commit, request_id=request)
    else:
        assert team.merge(task, commit, request_id=request).replayed
    team.refuses("already_merged", task, commit)
    assert len(team.merges()) == 1 == len(team.room()["merges"])
    assert git("reflog", "--format=%gs", "main", cwd=team.bare).stdout.count("checked by") == 1


def test_a_merge_the_owner_approved_is_never_recorded_as_a_checked_one(team, monkeypatch):
    task, commit = team.checked()
    permission = team.ask(task, commit)
    _decide(team.human, permission)
    request = _id()
    _crash_after_the_update(monkeypatch, lambda: _do(team.lead, team.project, BRANCH, commit, permission, request))
    assert _main(team.bare) == commit
    team.refuses("already_merged", task, commit)
    _do(team.lead, team.project, BRANCH, commit, permission, request)
    (merge,) = team.merges()
    assert merge["permission_id"] == permission.permission_id and "checked_by" not in merge


def test_a_commit_that_main_already_went_past(team):
    first = team.commit()
    second = team.commit()
    task = team.task()
    team.judge(task, first)
    gp._git(team.bare, "update-ref", "refs/heads/main", second)
    team.refuses("already_merged", task, first)


def test_a_logged_merge_that_main_no_longer_holds_is_not_recorded(team, monkeypatch):
    start = _main(team.bare)
    task, commit = team.checked()
    _crash_after_the_update(monkeypatch, lambda: team.merge(task, commit), target=(tasks, "_prepare"))
    gp._git(team.bare, "update-ref", "refs/heads/main", start)
    team.refuses("not_merged", task, commit)


def test_the_projects_folder_can_follow_a_checked_merge(team):
    """``approved`` is where the team's `main` may be when the folder's latest is taken."""
    start = _main(team.bare)
    team.merge(*team.checked())
    assert approved(team.lead.root, "shop", {"merges_after": 0, "mains": [start]}) == [_main(team.bare)] != [start]


# --- beside it ------------------------------------------------------------------


def test_the_card_and_the_finished_work_read_as_they_did(team):
    """The owner's card and the finished-work list keep their own, looser reading of the same reports."""
    from claudlobby.review_queries import review_of
    team.role(SPARE, "reviewer")
    task, commit = team.checked()
    team.judge(task, commit, SPARE, "CHANGES")
    shown = team.shown(task)
    uids = {bot: team.lead.bots[bot].uid for bot in checkers({"other": "reviewer", SPARE: "reviewer"})}
    assert checked_by(shown, uids, commit, lead=team.lead.caller.uid, team=set(uids.values())) == ((), "not_approved")
    bot, _, _, verdict = review_of(shown, uids, commit)
    assert (bot, verdict) == (SPARE, "changes")


def test_the_room_shows_only_what_the_merge_wrote(team):
    task, commit = team.checked()
    asked = team.commit("task/asked", {"asked": "asked"}, base=_main(team.bare))
    other = team.task()
    permission = team.ask(other, asked, "task/asked")
    _decide(team.human, permission)
    team.merge(task, commit)
    _do(team.lead, team.project, "task/asked", asked, permission)
    newest, first = team.room()["merges"]
    assert (newest["commit"], newest["checked_by"]) == (asked, []) and first["checked_by"] == ["other"]
    assert [told["branch"] for told in merged_last(team.conn, ["example"]).values()] == ["task/asked"]


def test_the_form_takes_a_task_and_nothing_of_the_asking_form():
    import argparse
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands._project_parsers import register_project_merge
    from claudlobby.commands.project_merge import _arguments
    parser = argparse.ArgumentParser()
    register_project_merge(parser.add_subparsers())
    asked = parser.parse_args(["merge", "shop", "--checked", "--task", "t", "--branch", BRANCH, "--commit", "a" * 40,
                               "--request-id", _id()])
    assert asked.checked and asked.public_command == "project.merge"
    _arguments(asked)
    for wrong in ({"task_id": None}, {"request": True}, {"reason": "r"}, {"permission_id": "perm_x"}):
        with pytest.raises(CommandFailure):
            _arguments(argparse.Namespace(**{**vars(asked), **wrong}))
