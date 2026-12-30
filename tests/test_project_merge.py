"""`claudlobby project merge`: the exact request, the owner's approval, and the merge into main."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from uuid import uuid4

import pytest

from claudlobby import git_projects as gp, task_operations as tasks, task_permissions as permissions
from claudlobby.config import GitProject
from claudlobby.plane import emit_api
from claudlobby.plane.identity import resolve_party
from claudlobby.plane.inventory import merged_last
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_project_create import git
from tests.test_releases import installed  # noqa: F401
from tests.test_task_operations import estate  # noqa: F401
from tests.test_task_permissions import unreadable_task
from tests.test_task_write_cli import active  # noqa: F401

IDENTITY = ("Lead", "lead@example.invalid")


@pytest.fixture
def shop(tmp_path):
    # In the account's home, outside the data root (the estate's tmp_path).
    bare = Path.home().resolve() / "claudfather-projects" / "shop.git"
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


def _merge(bare, commit):
    return gp.merge_into_main(bare, commit, message="Merge", reflog="test merge", identity=IDENTITY)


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
    """The manager is the team's lead; the worker holds the task's assignment."""
    ctx, conn = estate
    task = tasks.admit(ctx, str(uuid4()), title="Add the shop page")
    tasks.assign(ctx, str(uuid4()), task.task_id, bot_id="worker")
    worker = replace(ctx, caller=ctx.bots["worker"])
    alias = "human:owner"
    uid = resolve_party(conn, alias, now="2026-12-12T00:00:00Z", fleet_uid=ctx.fleet_uid)
    human = replace(ctx, caller=tasks.TaskActor(uid, alias), caller_fleet_uid=None)
    return conn, ctx, worker, human, task, GitProject("shop", local=str(bare))


def _ask(lead, project, task, branch, commit, tmp_path, request_id=None):
    return gp.request_merge(lead, request_id or str(uuid4()), project, task_id=task.task_id, branch=branch,
                            commit=commit, reason="Reviewer approved: shop page", requests_dir=tmp_path / "requests")


def _decide(human, permission, decision="approve"):
    return permissions.decide_permission(human, str(uuid4()), permission.permission_id, decision=decision,
                                         scope_sha256=permission.scope.digest, reason="Looked at it")


def _do(caller, project, branch, commit, permission, request_id=None):
    return gp.merge_project(caller, request_id or str(uuid4()), project, branch=branch, commit=commit,
                            permission_id=permission.permission_id, identity=IDENTITY)


def test_the_request_writes_the_exact_scope_and_saves_it(estate, shop, tmp_path):
    bare, work = shop
    conn, lead, worker, human, task, project = _team(estate, bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    result, saved = _ask(lead, project, task, "task/shop-page", commit, tmp_path)
    scope = result.permission.scope
    assert (scope.action, scope.target, scope.constraints) == (
        "merge", f"shop: branch task/shop-page at {commit}", "into main on this computer; history kept")
    assert result.permission.state == "pending" and result.permission.requester == lead.caller
    record = json.loads(saved.read_text())
    assert record["scope"]["target"] == scope.target and record["task_id"] == task.task_id
    assert record["reason"] == "Reviewer approved: shop page"
    # The scope is the one `task permission check` accepts once approved.
    _decide(human, result.permission)
    assert permissions.require_permission(lead, conn, result.permission.permission_id, scope=scope)
    with pytest.raises(gp.ProjectGitError) as moved:
        _ask(lead, project, task, "task/shop-page", "b" * 40, tmp_path)
    assert moved.value.reason == "branch_moved"


def test_only_the_lead_requests_or_merges_even_while_a_worker_holds_the_task(estate, shop, tmp_path):
    bare, work = shop
    conn, lead, worker, human, task, project = _team(estate, bare)
    start = _main(bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    with pytest.raises(gp.ProjectGitError) as refused:
        _ask(worker, project, task, "task/shop-page", commit, tmp_path)
    assert refused.value.reason == "not_the_lead" and not (tmp_path / "requests").exists()
    # Even a permission the worker got through the generic door does not let it merge.
    worker_permission = permissions.request_permission(
        worker, str(uuid4()), task.task_id, scope=gp.merge_scope("shop", "task/shop-page", commit),
        reason="Ready").permission
    _decide(human, worker_permission)
    with pytest.raises(gp.ProjectGitError) as refused:
        _do(worker, project, "task/shop-page", commit, worker_permission)
    assert refused.value.reason == "not_the_lead" and _main(bare) == start


@pytest.mark.parametrize("where", ["data_root", "not_bare", "link"])
def test_the_origin_must_be_a_real_shared_repository_outside_the_data_root(estate, shop, tmp_path, where):
    bare, work = shop
    conn, lead, worker, human, task, project = _team(estate, bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    if where == "data_root":
        inside = lead.root / "shop.git"
        gp.create_local_project(inside, "shop")
        project = GitProject("shop", local=str(inside.resolve()))
    elif where == "not_bare":
        project = GitProject("shop", local=str(work.resolve() / ".git"))
    else:
        link = Path.home().resolve() / "linked.git"
        link.symlink_to(bare)
        project = GitProject("shop", local=str(link))
    with pytest.raises(gp.ProjectGitError) as refused:
        _ask(lead, project, task, "task/shop-page", commit, tmp_path)
    assert refused.value.reason == "not_a_shared_repository"


def test_only_an_approved_exact_request_merges_once(estate, shop, tmp_path):
    bare, work = shop
    conn, lead, worker, human, task, project = _team(estate, bare)
    start = _main(bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    permission = _ask(lead, project, task, "task/shop-page", commit, tmp_path)[0].permission
    with pytest.raises(tasks.TaskConflictError, match="not been approved"):
        _do(lead, project, "task/shop-page", commit, permission)
    _decide(human, permission)
    other = _commit(work, "task/shop-page", "more", "more")
    for branch, sha in (("task/shop-page", other), ("task/other", commit)):
        with pytest.raises(tasks.TaskConflictError, match="exact scope"):
            _do(lead, project, branch, sha, permission)
    assert _main(bare) == start
    request_id = str(uuid4())
    merged = _do(lead, project, "task/shop-page", commit, permission, request_id)
    assert (merged.before, merged.after, merged.replayed) == (start, commit, False)
    assert merged.as_dict()["merge"] == "fast_forward" and _main(bare) == commit
    again = _do(lead, project, "task/shop-page", commit, permission, request_id)
    assert again.replayed and (again.before, again.after) == (start, commit)
    rows = conn.execute("SELECT detail FROM events WHERE event='project_merged'").fetchall()
    assert len(rows) == 1
    data = json.loads(rows[0][0])
    assert {k: data[k] for k in ("project", "branch", "commit", "before", "after", "commit_subject")} == {
        "project": "shop", "branch": "task/shop-page", "commit": commit, "before": start, "after": commit,
        "commit_subject": "Change page"}
    assert data["permission_id"] == permission.permission_id and data["task_id"] == task.task_id
    ((where, told),) = merged_last(conn, ["example"]).items()
    assert where == ("example", "shop") and told.pop("at")
    assert told == {"branch": "task/shop-page", "task_id": task.task_id, "task_title": "Add the shop page"}


def test_a_recorded_merge_is_answered_when_the_task_view_fails(estate, shop, tmp_path, monkeypatch):
    bare, work = shop
    conn, lead, _worker, human, task, project = _team(estate, bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    permission = _ask(lead, project, task, "task/shop-page", commit, tmp_path)[0].permission
    _decide(human, permission)
    unreadable_task(monkeypatch)
    request_id = str(uuid4())
    merged = _do(lead, project, "task/shop-page", commit, permission, request_id)
    assert (merged.after, merged.replayed) == (commit, False) and _main(bare) == commit
    assert _do(lead, project, "task/shop-page", commit, permission, request_id).replayed
    assert conn.execute("SELECT COUNT(*) FROM events WHERE event='project_merged'").fetchone()[0] == 1


def _merged(estate, bare, tmp_path, commit, branch="task/two"):
    conn, lead, _, human, task, project = _team(estate, bare)
    permission = _ask(lead, project, task, branch, commit, tmp_path)[0].permission
    _decide(human, permission)
    return _do(lead, project, branch, commit, permission)


def _diverged(shop):
    """`main` holds `a`; `task/two` starts before it and adds `b`."""
    bare, work = shop
    start = _main(bare)
    one = _commit(work, "task/one", "a", "a")
    _merge(bare, one)
    return start, one, _commit(work, "task/two", "b", "b", base=start)


def _files(bare, commit):
    return git("ls-tree", "--name-only", commit, cwd=bare).stdout.split()


def _index_parent(bare, commit, parent):
    """Have the repository's commit-graph file name *parent* as the parent of *commit*."""
    assert git("commit-graph", "write", "--reachable", cwd=bare).returncode == 0
    graph = bare / "objects" / "info" / "commit-graph"
    data = bytearray(graph.read_bytes())
    chunks = {bytes(data[at:at + 4]): int.from_bytes(data[at + 4:at + 12], "big")
              for at in range(8, 8 + 12 * data[6], 12)}
    ids = [data[at:at + 20].hex() for at in range(chunks[b"OIDL"], chunks[b"CDAT"], 20)]
    row = chunks[b"CDAT"] + 36 * ids.index(commit) + 20
    data[row:row + 4] = ids.index(parent).to_bytes(4, "big")
    graph.chmod(0o600)
    graph.write_bytes(data)


@pytest.mark.parametrize("kind", ["replacement", "graft", "commit-graph"])
def test_a_merge_reads_the_shared_repositorys_own_commits(estate, shop, tmp_path, kind):
    bare, work = shop
    _, one, two = _diverged(shop)
    if kind == "graft":
        (bare / "info").mkdir(exist_ok=True)
        (bare / "info" / "grafts").write_text(f"{two} {one}\n")
    elif kind == "commit-graph":
        older, two = two, _commit(work, "task/two", "b", "bb")
        _index_parent(bare, older, one)
    else:
        other = git("commit-tree", f"{two}^{{tree}}", "-p", one, "-m", "Another", cwd=work).stdout.strip()
        assert git("push", "-q", "origin", f"{other}:refs/replace/{two}", cwd=work).returncode == 0
    result = _merged(estate, bare, tmp_path, two)
    assert result.before == one and result.after == _main(bare) != two
    assert _files(bare, result.after) == [".gitignore", "a", "b"]


def _program(tmp_path):
    """A program that leaves a file behind when it runs, and that file."""
    ran, program = tmp_path / "ran", tmp_path / "program"
    program.write_text(f"#!/bin/sh\necho run >> '{ran}'\nexit 1\n")
    program.chmod(0o700)
    return program, ran


def _partial_clone_of(git_dir, program):
    for key, value in (("core.repositoryFormatVersion", "1"), ("extensions.partialClone", "other"),
                       ("remote.other.url", f"ext::{program}"), ("protocol.ext.allow", "always")):
        assert git("--git-dir", str(git_dir), "config", key, value).returncode == 0


@pytest.mark.parametrize("setting", ["hook", "merge driver", "signature", "missing object"])
def test_a_merge_follows_no_setting_of_the_shared_repository(estate, shop, tmp_path, monkeypatch, setting):
    bare, work = shop
    _, one, two = _diverged(shop)
    program, ran = _program(tmp_path)
    branch = "task/two"
    if setting == "hook":
        program.rename(bare / "hooks" / "reference-transaction")
        git("config", "core.hooksPath", str(bare / "hooks"), cwd=bare)
        git("config", "hook.own.command", str(bare / "hooks" / "reference-transaction"), cwd=bare)
        git("config", "hook.own.event", "reference-transaction", cwd=bare)
    elif setting == "merge driver":
        # Both sides change `a`, in places that merge.
        lines = [f"{number}\n" for number in range(9)]
        base = _commit(work, "task/base", "a", "".join(lines), base=one)
        _merge(bare, base)
        branch = "task/four"
        two = _commit(work, branch, "a", "".join(lines[:-1]) + "end\n", base=base)
        _merge(bare, _commit(work, "task/three", "a", "start\n" + "".join(lines[1:]), base=base))
        one = _main(bare)
        git("config", "merge.own.driver", str(program), cwd=bare)
        (bare / "info").mkdir(exist_ok=True)
        (bare / "info" / "attributes").write_text("* merge=own\n")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "own"))
        (tmp_path / "own" / "git").mkdir(parents=True)
        (tmp_path / "own" / "git" / "attributes").write_text("* -merge\n")
    elif setting == "signature":
        headers, _, text = git("cat-file", "commit", two, cwd=work).stdout.partition("\n\n")
        signed = tmp_path / "signed"
        signed.write_text(f"{headers}\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n"
                          f" -----END PGP SIGNATURE-----\n\n{text}")
        two = git("hash-object", "-t", "commit", "-w", str(signed), cwd=work).stdout.strip()
        branch = "task/four"
        assert git("push", "-q", "origin", f"{two}:refs/heads/{branch}", cwd=work).returncode == 0
        git("config", "log.showSignature", "true", cwd=bare)
        git("config", "gpg.program", str(program), cwd=bare)
    else:
        tree = git("rev-parse", f"{two}^{{tree}}", cwd=work).stdout.strip()
        _partial_clone_of(bare, program)
        (bare / "objects" / tree[:2] / tree[2:]).unlink()
        with pytest.raises(gp.ProjectGitError) as refused:
            _merged(estate, bare, tmp_path, two)
        assert refused.value.reason == "unavailable" and _main(bare) == one and not ran.exists()
        return
    result = _merged(estate, bare, tmp_path, two, branch)
    assert result.before == one and result.after == _main(bare) and not ran.exists()
    assert result.as_dict()["merge"] == "merge_commit" and _files(bare, result.after)[:2] == [".gitignore", "a"]


def test_a_copy_is_read_without_following_its_settings(shop, tmp_path):
    bare, work = shop
    project = GitProject("shop", local=str(bare))
    (tmp_path / "bot" / "projects").mkdir(parents=True)
    copy = work.rename(tmp_path / "bot" / "projects" / "shop")
    program, ran = _program(tmp_path)
    _partial_clone_of(copy / ".git", program)
    assert gp.copy_matches(tmp_path / "bot", project, (_main(bare),))
    assert not gp.copy_matches(tmp_path / "bot", project, ("f" * 40,)) and not ran.exists()


def test_a_merge_leaves_the_repositorys_own_guards_working(estate, shop, tmp_path):
    bare, work = shop
    _, _, two = _diverged(shop)
    guards = [bare / "config", bare / "hooks" / "pre-receive"]
    before = [path.read_bytes() for path in guards]
    _merged(estate, bare, tmp_path, two)
    assert [path.read_bytes() for path in guards] == before
    main = _main(bare)
    _commit(work, "task/next", "c", "c")
    refused = git("push", "origin", "task/next:main", cwd=work)
    assert refused.returncode and "claudlobby project merge" in refused.stderr and _main(bare) == main


def test_a_repository_with_a_short_history_and_its_own_file_modes_still_merges(shop, tmp_path):
    bare, work = shop
    _merge(bare, _commit(work, "task/one", "a", "a"))
    short, near = tmp_path / "short.git", tmp_path / "near"
    assert git("clone", "-q", "--bare", "--depth", "1", f"file://{bare}", str(short)).returncode == 0
    assert git("clone", "-q", str(short), str(near)).returncode == 0
    git("config", "core.sharedRepository", "0660", cwd=short)
    start = _main(short)
    _merge(short, _commit(near, "task/two", "b", "b", base=start))
    _, after = _merge(short, _commit(near, "task/three", "c", "c", base=start))
    assert _files(short, after) == [".gitignore", "a", "b", "c"]
    tree = git("rev-parse", f"{after}^{{tree}}", cwd=short).stdout.strip()
    assert (short / "objects" / tree[:2] / tree[2:]).stat().st_mode & 0o777 == 0o440


@pytest.mark.parametrize("decision", ["decline", "revoke"])
def test_declined_or_revoked_permission_refuses(estate, shop, tmp_path, decision):
    bare, work = shop
    conn, lead, worker, human, task, project = _team(estate, bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    permission = _ask(lead, project, task, "task/shop-page", commit, tmp_path)[0].permission
    if decision == "revoke":
        _decide(human, permission)
    _decide(human, permission, decision)
    with pytest.raises(tasks.TaskConflictError):
        _do(lead, project, "task/shop-page", commit, permission)
    assert _main(bare) != commit


def _crash_after_the_update(monkeypatch, run, target=(emit_api, "emit_batch")):
    """Run with the record lost after main moved: by default in the write itself."""
    def crash(*args, **kwargs):
        raise OSError("lost before the record")

    with monkeypatch.context() as patch:
        patch.setattr(*target, crash)
        with pytest.raises((OSError, tasks.TaskRecordingError)):
            run()


def test_a_crash_after_the_update_is_recorded_not_merged_again(estate, shop, tmp_path, monkeypatch):
    bare, work = shop
    conn, lead, worker, human, task, project = _team(estate, bare)
    start = _main(bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    permission = _ask(lead, project, task, "task/shop-page", commit, tmp_path)[0].permission
    _decide(human, permission)
    request_id = str(uuid4())
    _crash_after_the_update(monkeypatch, lambda: _do(lead, project, "task/shop-page", commit, permission, request_id))
    assert _main(bare) == commit
    # Revoked meanwhile: the merge already happened under the approval, so it is recorded.
    _decide(human, permission, "revoke")
    retried = _do(lead, project, "task/shop-page", commit, permission, request_id)
    assert (retried.before, retried.after) == (start, commit) and _main(bare) == commit
    assert git("reflog", "--format=%gs", "main", cwd=bare).stdout.count(f"request {request_id}") == 1
    assert conn.execute("SELECT COUNT(*) FROM events WHERE event='project_merged'").fetchone()[0] == 1


def test_a_retry_records_only_the_exact_approved_update_main_still_holds(estate, shop, tmp_path, monkeypatch):
    bare, work = shop
    conn, lead, worker, human, task, project = _team(estate, bare)
    start = _main(bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    permission = _ask(lead, project, task, "task/shop-page", commit, tmp_path)[0].permission
    _decide(human, permission)
    request_id = str(uuid4())
    _crash_after_the_update(monkeypatch, lambda: _do(lead, project, "task/shop-page", commit, permission,
                                                     request_id), target=(tasks, "_prepare"))
    assert _main(bare) == commit
    # The same request id with another commit and a pending permission finds no update of its own.
    other = _commit(work, "task/other", "other", "other", base=start)
    pending = _ask(lead, project, task, "task/other", other, tmp_path)[0].permission
    with pytest.raises(tasks.TaskConflictError, match="not been approved"):
        _do(lead, project, "task/other", other, pending, request_id)
    # An update logged for a permission never approved is not recorded as its merge.
    forged = {"task_id": task.task_id, "permission_id": pending.permission_id, "request_id": str(uuid4())}
    gp._git(bare, "update-ref", "-m", gp.reflog_message("task/other", other, **forged), "refs/heads/main",
            other, commit)
    with pytest.raises(tasks.TaskConflictError, match="exact scope"):
        _do(lead, project, "task/other", other, pending, forged["request_id"])
    # Nor is an update that main no longer holds.
    gp._git(bare, "update-ref", "refs/heads/main", start, other)
    with pytest.raises(gp.ProjectGitError) as refused:
        _do(lead, project, "task/shop-page", commit, permission, request_id)
    assert refused.value.reason == "not_merged"
    assert conn.execute("SELECT COUNT(*) FROM events WHERE event='project_merged'").fetchone()[0] == 0


def test_the_cli_requests_and_merges_for_the_lead_only(active, shop, monkeypatch, capsys):
    from contextlib import contextmanager
    from io import StringIO
    from claudlobby import message_operations, operation_context
    from claudlobby.commands import host_owner
    from tests.test_plane_owner_messages import native_receiver
    from tests.test_task_write_cli import _call

    native_receiver(monkeypatch)
    monkeypatch.setattr(message_operations, "read_recipient_box", lambda *a, **k: None)
    root, release = active
    bare, work = shop
    start = _main(bare)
    commit = _commit(work, "task/shop-page", "page", "page")
    project = GitProject("shop", local=str(bare))
    resolve = operation_context.resolve_operation_scope

    def with_project(**kwargs):
        selected, origin = resolve(**kwargs)
        fleet = selected.fleet
        fleet = replace(fleet, bots={bot_id: replace(bot, projects=(project,)) for bot_id, bot in fleet.bots.items()})
        return replace(selected, fleet=fleet), origin and replace(origin, fleet=fleet)

    monkeypatch.setattr(operation_context, "resolve_operation_scope", with_project)
    tid = _call(capsys, root, "task", "admit", "--title", "Shop page", "--request-id", str(uuid4()))["data"]["task_id"]

    def as_bot(bot, *argv, expected=0):
        with monkeypatch.context() as patch:
            for key, value in {"FLEET_NAME": "example", "BOT_ID": bot, "CLAUDLOBBY_ROOT": root, "FLEET_ROOT": root,
                               "BOT_DIR": root / "runtime/bots" / bot,
                               "CLAUDLOBBY_INSTALLATION": release.directory}.items():
                patch.setenv(key, str(value))
            return _call(capsys, root, *argv, "--request-id", str(uuid4()), expected=expected)

    ask = ["project", "merge", "--request", "shop", "--task", tid, "--branch", "task/shop-page",
           "--commit", commit, "--reason", "Reviewer approved: shop page"]
    assert as_bot("worker", *ask, expected=4)["data"]["reason"] == "not_the_lead"
    requested = as_bot("manager", *ask)["data"]
    assert requested["state"] == "pending" and requested["execution"] == "not_requested"
    assert Path(requested["saved"]).is_relative_to(root / "runtime/bots/manager/data/permission-requests")
    merge = ["project", "merge", "shop", "--branch", "task/shop-page", "--commit", commit,
             "--permission", requested["permission_id"]]
    assert "not been approved" in as_bot("manager", *merge, expected=4)["error"]["message"]

    @contextmanager
    def terminal(where):
        stream = StringIO()
        stream.readline = lambda cap: "APPROVE\n"
        yield stream

    monkeypatch.setattr(host_owner, "_terminal", terminal)
    _call(capsys, root, "task", "permission", "approve", requested["permission_id"], "--scope-sha256",
          requested["scope_sha256"], "--reason", "Looked at it", "--request-id", str(uuid4()))
    assert as_bot("worker", *merge, expected=4)["data"]["reason"] == "not_the_lead"
    merged = as_bot("manager", *merge)["data"]
    assert (merged["before"], merged["after"], merged["merge"]) == (start, commit, "fast_forward")
    assert merged["recording"] == "committed" and _main(bare) == commit


def test_the_merge_verb_parses_both_forms():
    import argparse
    from claudlobby.command_result import CommandFailure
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
    assert ask.public_command == do.public_command == "project.merge" and "project.merge" in _OPERATIONS


@pytest.mark.parametrize(("project", "branch", "commit"), [
    ("shop", "task/wi_1-page", "a" * 40), ("my-app-2", "task/x.y_z/q", "0123456789abcdef" * 4),
    ("a", "feature", "f" * 40),
])
def test_the_merge_target_parses_back_to_what_merge_scope_wrote(project, branch, commit):
    scope = gp.merge_scope(project, branch, commit)
    assert gp.parse_merge_target(scope.target) == (project, branch, commit)
    assert gp.merge_scope(*gp.parse_merge_target(scope.target)) == scope


@pytest.mark.parametrize("target", [
    "", "everything into main", "shop: branch main at " + "a" * 40, "shop: branch task/x at " + "a" * 39,
    "shop: branch task/x at " + "A" * 40, "Shop: branch task/x at " + "a" * 40, "shop: branch task/x at " + "a" * 40 + " ",
    " shop: branch task/x at " + "a" * 40, "shop:  branch task/x at " + "a" * 40, "shop: branch task/../x at " + "a" * 40,
    "shop: branch task/x at " + "a" * 40 + "\nmore", "shop: branch task x at " + "a" * 40, None, 7,
])
def test_a_target_merge_scope_would_not_write_does_not_parse(target):
    assert gp.parse_merge_target(target) is None
