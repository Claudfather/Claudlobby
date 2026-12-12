"""`claudlobby project merge`: the exact request, the owner's approval, and the merge into main."""

from __future__ import annotations

from dataclasses import replace
import json
from uuid import uuid4

import pytest

from claudlobby import git_projects as gp, task_operations as tasks, task_permissions as permissions
from claudlobby.config import GitProject
from claudlobby.plane.identity import resolve_party
from tests.test_project_create import git
from tests.test_task_operations import estate  # noqa: F401

IDENTITY = ("Lead", "lead@example.invalid")


@pytest.fixture
def shop(tmp_path):
    bare = tmp_path / "shop.git"
    gp.create_local_project(bare, "shop")
    work = tmp_path / "work"
    assert git("clone", "--quiet", str(bare), str(work)).returncode == 0
    return bare, work


def _commit(work, branch, name, text, *, base="origin/main"):
    git("fetch", "-q", "origin", cwd=work)
    if git("rev-parse", "--verify", "-q", branch, cwd=work).returncode:
        git("switch", "-qc", branch, base, cwd=work)
    else:
        git("switch", "-q", branch, cwd=work)
    (work / name).write_text(text)
    git("add", name, cwd=work)
    git("commit", "-qm", f"Change {name}", cwd=work)
    assert git("push", "-q", "origin", branch, cwd=work).returncode == 0
    return git("rev-parse", "HEAD", cwd=work).stdout.strip()


def _main(bare):
    return gp.branch_tip(bare, "main")


def _merge(bare, commit, reflog="project merge: request r"):
    return gp.merge_into_main(bare, commit, message="Merge", reflog=reflog, identity=IDENTITY)


def test_fast_forward_then_merge_commit_and_the_refusals(shop):
    bare, work = shop
    start = _main(bare)
    one = _commit(work, "task/one", "a", "a")
    assert _merge(bare, one) == (start, one) and _main(bare) == one
    two = _commit(work, "task/two", "b", "b", base=start)
    before, after = _merge(bare, two)
    assert before == one and after not in (one, two)
    assert git("log", "-1", "--format=%P", after, cwd=bare).stdout.split() == [one, two]
    assert git("log", "-1", "--format=%an <%ae>", after, cwd=bare).stdout.strip() == "Lead <lead@example.invalid>"
    for commit, reason in ((two, "already_merged"), ("f" * 40, "commit_missing")):
        with pytest.raises(gp.ProjectGitError) as refused:
            _merge(bare, commit)
        assert refused.value.reason == reason and _main(bare) == after


def test_a_conflict_changes_nothing(shop):
    bare, work = shop
    start = _main(bare)
    _merge(bare, _commit(work, "task/one", "a", "one"))
    main = _main(bare)
    clash = _commit(work, "task/two", "a", "two", base=start)
    with pytest.raises(gp.ProjectGitError) as refused:
        _merge(bare, clash)
    assert refused.value.reason == "merge_conflict" and _main(bare) == main


def test_main_that_moves_during_the_merge_refuses(shop, monkeypatch):
    bare, work = shop
    start = _main(bare)
    mine = _commit(work, "task/mine", "a", "a")
    theirs = _commit(work, "task/theirs", "b", "b", base=start)
    real = gp._run

    def racing(git_dir, *args, **kwargs):
        if args[0] == "update-ref":
            real(git_dir, "update-ref", "refs/heads/main", theirs, start)
        return real(git_dir, *args, **kwargs)

    monkeypatch.setattr(gp, "_run", racing)
    with pytest.raises(gp.ProjectGitError) as refused:
        _merge(bare, mine)
    assert refused.value.reason == "main_moved" and _main(bare) == theirs


@pytest.mark.parametrize(("branch", "commit", "reason"), [
    ("main", "a" * 40, "invalid_branch"), ("task/../x", "a" * 40, "invalid_branch"),
    ("-x", "a" * 40, "invalid_branch"), ("task/x", "abc123", "invalid_commit"),
])
def test_malformed_names_refuse(branch, commit, reason):
    with pytest.raises(gp.ProjectGitError) as refused:
        gp.check_branch(GitProject("shop", local="/x"), branch, commit)
    assert refused.value.reason == reason
    with pytest.raises(gp.ProjectGitError) as refused:
        gp.check_branch(GitProject("shop", github="o/shop"), "task/x", "a" * 40)
    assert refused.value.reason == "unsupported_origin"


def _team(estate, bare):
    ctx, conn = estate
    task = tasks.admit(ctx, str(uuid4()), title="Add the shop page")
    tasks.assign(ctx, str(uuid4()), task.task_id, bot_id="worker")
    worker = replace(ctx, caller=ctx.bots["worker"])
    alias = "human:owner"
    uid = resolve_party(conn, alias, now="2026-12-12T00:00:00Z", fleet_uid=ctx.fleet_uid)
    human = replace(ctx, caller=tasks.TaskActor(uid, alias), caller_fleet_uid=None)
    return conn, worker, human, task, GitProject("shop", local=str(bare))


def _ask(worker, project, task, branch, commit, tmp_path, request_id=None):
    return gp.request_merge(worker, request_id or str(uuid4()), project, task_id=task.task_id, branch=branch,
                            commit=commit, reason="Reviewer approved: shop page", requests_dir=tmp_path / "requests")


def _decide(human, permission, decision="approve"):
    return permissions.decide_permission(human, str(uuid4()), permission.permission_id, decision=decision,
                                         scope_sha256=permission.scope.digest, reason="Looked at it")


def _do(worker, project, branch, commit, permission, request_id=None):
    return gp.merge_project(worker, request_id or str(uuid4()), project, branch=branch, commit=commit,
                            permission_id=permission.permission_id, identity=IDENTITY)


def test_the_request_writes_the_exact_scope_and_saves_it(estate, shop, tmp_path):
    bare, work = shop
    conn, worker, human, task, project = _team(estate, bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    result, saved = _ask(worker, project, task, "task/shop-page", commit, tmp_path)
    scope = result.permission.scope
    assert (scope.action, scope.target, scope.constraints) == (
        "merge", f"shop: branch task/shop-page at {commit}", "into main on this computer; history kept")
    assert result.permission.state == "pending" and result.permission.requester == worker.caller
    record = json.loads(saved.read_text())
    assert record["scope"]["target"] == scope.target and record["task_id"] == task.task_id
    assert record["reason"] == "Reviewer approved: shop page"
    # The scope is the one `task permission check` accepts once approved.
    _decide(human, result.permission)
    assert permissions.require_permission(worker, conn, result.permission.permission_id, scope=scope)
    with pytest.raises(gp.ProjectGitError) as moved:
        _ask(worker, project, task, "task/shop-page", "b" * 40, tmp_path)
    assert moved.value.reason == "branch_moved"


def test_only_an_approved_exact_request_merges_once(estate, shop, tmp_path):
    bare, work = shop
    conn, worker, human, task, project = _team(estate, bare)
    start = _main(bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    permission = _ask(worker, project, task, "task/shop-page", commit, tmp_path)[0].permission
    with pytest.raises(tasks.TaskConflictError, match="not been approved"):
        _do(worker, project, "task/shop-page", commit, permission)
    _decide(human, permission)
    other = _commit(work, "task/shop-page", "more", "more")
    for caller, branch, sha in ((worker, "task/shop-page", other), (worker, "task/other", commit),
                                (replace(worker, caller=worker.bots["other"]), "task/shop-page", commit)):
        with pytest.raises(tasks.TaskConflictError, match="exact scope"):
            _do(caller, project, branch, sha, permission)
    assert _main(bare) == start
    request_id = str(uuid4())
    merged = _do(worker, project, "task/shop-page", commit, permission, request_id)
    assert (merged.before, merged.after, merged.replayed) == (start, commit, False)
    assert merged.as_dict()["merge"] == "fast_forward" and _main(bare) == commit
    again = _do(worker, project, "task/shop-page", commit, permission, request_id)
    assert again.replayed and (again.before, again.after) == (start, commit)
    rows = conn.execute("SELECT detail FROM events WHERE event='project_merged'").fetchall()
    assert len(rows) == 1
    data = json.loads(rows[0][0])
    assert {k: data[k] for k in ("project", "branch", "commit", "before", "after", "commit_subject")} == {
        "project": "shop", "branch": "task/shop-page", "commit": commit, "before": start, "after": commit,
        "commit_subject": "Change page"}
    assert data["permission_id"] == permission.permission_id and data["task_id"] == task.task_id


@pytest.mark.parametrize("decision", ["decline", "revoke"])
def test_declined_or_revoked_permission_refuses(estate, shop, tmp_path, decision):
    bare, work = shop
    conn, worker, human, task, project = _team(estate, bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    permission = _ask(worker, project, task, "task/shop-page", commit, tmp_path)[0].permission
    if decision == "revoke":
        _decide(human, permission)
    _decide(human, permission, decision)
    with pytest.raises(tasks.TaskConflictError):
        _do(worker, project, "task/shop-page", commit, permission)
    assert _main(bare) != commit


def test_a_crash_after_the_update_is_recorded_not_merged_again(estate, shop, tmp_path, monkeypatch):
    from claudlobby.plane import emit_api

    bare, work = shop
    conn, worker, human, task, project = _team(estate, bare)
    start = _main(bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    permission = _ask(worker, project, task, "task/shop-page", commit, tmp_path)[0].permission
    _decide(human, permission)
    emit = emit_api.emit_batch

    def crash(*args, **kwargs):
        raise OSError("lost before the record")

    monkeypatch.setattr(emit_api, "emit_batch", crash)
    request_id = str(uuid4())
    with pytest.raises(tasks.TaskRecordingError):
        _do(worker, project, "task/shop-page", commit, permission, request_id)
    assert _main(bare) == commit
    monkeypatch.setattr(emit_api, "emit_batch", emit)
    # Revoked meanwhile: the merge already happened under the approval, so it is recorded.
    _decide(human, permission, "revoke")
    retried = _do(worker, project, "task/shop-page", commit, permission, request_id)
    assert (retried.before, retried.after) == (start, commit) and _main(bare) == commit
    assert git("reflog", "--format=%gs", "main", cwd=bare).stdout.count(f"request {request_id}") == 1
    assert conn.execute("SELECT COUNT(*) FROM events WHERE event='project_merged'").fetchone()[0] == 1


def test_the_merge_verb_parses_both_forms():
    import argparse
    from claudlobby.command_result import CommandFailure, _PUBLIC
    from claudlobby.commands._project_parsers import register_project_merge
    from claudlobby.commands.project_merge import _arguments
    from claudlobby.request_receipts import _OPERATIONS

    parser = argparse.ArgumentParser()
    register_project_merge(parser.add_subparsers())
    common = ["--branch", "task/x", "--commit", "a" * 40, "--request-id", str(uuid4())]
    ask = parser.parse_args(["merge", "--request", "shop", "--task", "t", "--reason", "r", *common])
    do = parser.parse_args(["merge", "shop", "--permission", "perm_x", *common])
    assert (ask.request, ask.project, ask.task_id) == (True, "shop", "t")
    assert (do.request, do.permission_id) == (False, "perm_x")
    _arguments(ask)
    _arguments(do)
    for wrong in ({**vars(ask), "permission_id": "perm_x"}, {**vars(do), "reason": "r"}, {**vars(ask), "task_id": None}):
        with pytest.raises(CommandFailure):
            _arguments(argparse.Namespace(**wrong))
    assert _PUBLIC[("project", "merge")] == "project.merge" and "project.merge" in _OPERATIONS
