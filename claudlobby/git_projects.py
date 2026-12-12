"""Git projects on this computer: the shared repository, and work reaching its `main`.

A local project's shared repository is bare. Each bot keeps its own clone at
``projects/<name>`` (start-bot.sh clones a missing one: ``clone_project_copies``
in lib-common.sh). Work reaches ``main`` only through ``claudlobby project
merge``: the lead requests a merge of one reviewed commit, and after the owner
approves that exact request the same command merges it. A new repository
refuses forced pushes and branch deletions and keeps a reflog of every update.
Bots share one account, so these are accident guards, not a wall.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

#: The home folder holding the shared repositories of new local projects.
PROJECTS_FOLDER = "claudfather-projects"
#: The only file of a new project's starting commit: build output, caches and secrets stay out.
STARTING_GITIGNORE = """\
__pycache__/
.pytest_cache/
node_modules/
.venv/
dist/
build/
.env
.DS_Store
"""
_GUARDS = (("receive.denyNonFastForwards", "true"), ("receive.denyDeletes", "true"),
           ("core.logAllRefUpdates", "always"))
_MAIN = "refs/heads/main"
_STARTER = ("Claudlobby", "claudlobby@project.invalid")
COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
#: A task branch: not main, and none of the ref spellings git refuses (`..`, `//`, `/.`,
#: a trailing `.`, `/` or `.lock`).
BRANCH_RE = re.compile(r"(?!main$)(?!.*(?:\.\.|//|/\.))[A-Za-z0-9][A-Za-z0-9._/-]{0,199}(?<![./])(?<!\.lock)")
MERGE_CONSTRAINTS = "into main on this computer; history kept"


class ProjectGitError(Exception):
    """A refusal with a stable reason; the shared repository is unchanged."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _run(git_dir: Path, *args: str, input: str | None = None,
         identity: tuple[str, str] | None = None) -> subprocess.CompletedProcess:
    # Only the repository's own configuration applies: no ambient repository
    # variables, no global or system config (signing, hooks paths), no prompts.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    if identity is not None:
        env.update(GIT_AUTHOR_NAME=identity[0], GIT_AUTHOR_EMAIL=identity[1],
                   GIT_COMMITTER_NAME=identity[0], GIT_COMMITTER_EMAIL=identity[1])
    try:
        return subprocess.run(["git", f"--git-dir={git_dir}", *args], input=input, env=env,
                              capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProjectGitError("unavailable", "git could not run on the shared repository") from exc


def _git(git_dir: Path, *args: str, **kwargs) -> str:
    result = _run(git_dir, *args, **kwargs)
    if result.returncode:
        raise ProjectGitError("unavailable", f"git {args[0]} failed on the shared repository")
    return result.stdout.strip()


def commit_identity(bot_id: str, name: str, fleet: str) -> tuple[str, str]:
    """A bot's commit author: its title, and `<bot>@<fleet>.invalid` (a domain that never resolves)."""
    title = name if name != bot_id else bot_id.replace("-", " ").title()
    if not title.isprintable():
        title = bot_id
    return title, f"{bot_id}@{fleet}.invalid".lower()


def create_local_project(path: Path, name: str) -> None:
    """Create the shared bare repository at *path*: `main` holds one starting commit.

    Create-only: an existing path refuses and a half-made repository is
    removed again. Nothing else is written but a missing projects folder.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        raise ProjectGitError("project_exists", "a project already exists at that path") from None
    try:
        _git(path, "-c", "init.defaultBranch=main", "init", "--bare", "--quiet")
        for key, value in _GUARDS:
            _git(path, "config", key, value)
        blob = _git(path, "hash-object", "-w", "--stdin", input=STARTING_GITIGNORE)
        tree = _git(path, "mktree", input=f"100644 blob {blob}\t.gitignore\n")
        commit = _git(path, "commit-tree", tree, "-m", f"Start {name}", identity=_STARTER)
        _git(path, "update-ref", "--create-reflog", "-m", f"Start {name}", _MAIN, commit, "")
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise


def is_fresh_project(path: Path, name: str) -> bool:
    """Whether *path* is exactly what create_local_project made: `main` alone, at its starting commit."""
    if path.is_symlink() or not path.is_dir():
        return False
    try:
        if (_git(path, "rev-parse", "--is-bare-repository") != "true"
                or _git(path, "for-each-ref", "--format=%(refname)") != _MAIN):
            return False
        parents, subject, tree = _git(path, "log", "-1", "--format=%P%x00%s%x00%T", _MAIN).split("\0")
        blob = _git(path, "hash-object", "--stdin", input=STARTING_GITIGNORE)
        return (parents, subject) == ("", f"Start {name}") and _git(path, "ls-tree", tree) == f"100644 blob {blob}\t.gitignore"
    except (ProjectGitError, ValueError):
        return False


def ensure_local_project(path: Path, name: str) -> str:
    """Create the project, or accept one that still holds exactly its starting commit."""
    if os.path.lexists(path):
        if is_fresh_project(path, name):
            return "reused"
        raise ProjectGitError("project_exists", "a project with that name already exists on this computer")
    create_local_project(path, name)
    return "created"


def branch_tip(git_dir: Path, branch: str) -> str | None:
    result = _run(git_dir, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}")
    return result.stdout.strip() if result.returncode == 0 else None


def _is_ancestor(git_dir: Path, ancestor: str, descendant: str) -> bool:
    result = _run(git_dir, "merge-base", "--is-ancestor", ancestor, descendant)
    if result.returncode not in (0, 1):
        raise ProjectGitError("unavailable", "git could not compare commits in the shared repository")
    return result.returncode == 0


def recorded_update(git_dir: Path, marker: str) -> tuple[str, str] | None:
    """The (before, after) of the `main` update whose reflog message ends with *marker*."""
    try:
        lines = (git_dir / "logs" / _MAIN).read_text().splitlines()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise ProjectGitError("unavailable", "the shared repository's reflog is unreadable") from exc
    for line in reversed(lines):
        head, _, message = line.partition("\t")
        if message.endswith(marker):
            before, after = head.split(" ")[:2]
            return before, after
    return None


def merge_into_main(git_dir: Path, commit: str, *, message: str, reflog: str,
                    identity: tuple[str, str]) -> tuple[str, str]:
    """Move `main` to include *commit*; return (before, after).

    A fast-forward when `main` is behind the commit, otherwise a merge commit
    with two parents. The update is a compare-and-swap logged under *reflog*:
    a conflict, or a `main` that moved meanwhile, changes nothing.
    """
    before = _git(git_dir, "rev-parse", "--verify", f"{_MAIN}^{{commit}}")
    if _run(git_dir, "cat-file", "-e", f"{commit}^{{commit}}").returncode:
        raise ProjectGitError("commit_missing", "the shared repository does not hold that commit")
    if _is_ancestor(git_dir, commit, before):
        raise ProjectGitError("already_merged", "main already holds that commit")
    if _is_ancestor(git_dir, before, commit):
        after = commit
    else:
        merged = _run(git_dir, "merge-tree", "--write-tree", before, commit)
        if merged.returncode == 1:
            raise ProjectGitError("merge_conflict", "the branch conflicts with main; merge main into the "
                                  "branch, review it again and ask again")
        if merged.returncode:
            raise ProjectGitError("unavailable", "git could not merge in the shared repository")
        tree = merged.stdout.splitlines()[0]
        after = _git(git_dir, "commit-tree", tree, "-p", before, "-p", commit, "-m", message, identity=identity)
    if _run(git_dir, "update-ref", "--create-reflog", "-m", reflog, _MAIN, after, before).returncode:
        raise ProjectGitError("main_moved", "main changed during the merge; nothing was merged, ask again")
    return before, after


# --- the merge request and the merge, through the task permission owner -------

def merge_scope(project: str, branch: str, commit: str):
    """The exact scope the request records and the merge checks, written by one function."""
    from .task_permissions import PermissionScope

    return PermissionScope("merge", f"{project}: branch {branch} at {commit}", MERGE_CONSTRAINTS)


def _shared(project) -> Path:
    if project.local is None:
        raise ProjectGitError("unsupported_origin", "this command merges only a project kept on this computer")
    return Path(project.local)


def check_branch(project, branch: str, commit: str) -> None:
    """Refuse a malformed branch or commit before anything is recorded."""
    if not BRANCH_RE.fullmatch(branch):
        raise ProjectGitError("invalid_branch", "name a task branch, not main, with letters, digits and ._/- only")
    if not COMMIT_RE.fullmatch(commit):
        raise ProjectGitError("invalid_commit", "name the full commit id, not an abbreviation")
    _shared(project)


def request_merge(ctx, request_id: str, project, *, task_id: str, branch: str, commit: str,
                  reason: str, requests_dir: Path):
    """Record a merge request for exactly *commit*, which *branch* holds in the shared repository.

    The scope, reason and task are saved under *requests_dir* first, so a
    restart cannot lose the request (the task-scoped-effects guardrail).
    """
    from .composer import _write_atomic
    from .request_receipts import locked_request
    from .task_permissions import request_permission

    check_branch(project, branch, commit)
    if branch_tip(_shared(project), branch) != commit:
        with locked_request(ctx.root, ctx.fleet_uid, request_id) as store:
            replay = store.load() is not None
        if not replay:
            raise ProjectGitError("branch_moved", f"the shared repository's {branch} is not at that commit; "
                                  "push the branch, then name its current full commit")
    scope = merge_scope(project.name, branch, commit)
    requests_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    saved = requests_dir / f"{request_id}.json"
    _write_atomic(saved, json.dumps({"request_id": request_id, "task_id": task_id, "reason": reason,
                                     "scope": asdict(scope)}, indent=2) + "\n")
    return request_permission(ctx, request_id, task_id, scope=scope, reason=reason), saved


@dataclass(frozen=True)
class MergeResult:
    request_id: str
    project: str
    task_id: str
    permission_id: str
    branch: str
    commit: str
    before: str | None
    after: str | None
    replayed: bool

    def as_dict(self) -> dict:
        kind = None if self.after is None else "fast_forward" if self.after == self.commit else "merge_commit"
        return {**asdict(self), "merge": kind}


def merge_project(ctx, request_id: str, project, *, branch: str, commit: str, permission_id: str,
                  identity: tuple[str, str]) -> MergeResult:
    """Merge *commit* into `main` once its exact request is approved, and record `project_merged`.

    The permission is checked under the task lock immediately before the
    update. The reflog entry names the request, so a retry after a crash
    between the update and its record finds the update instead of merging twice.
    """
    from .request_receipts import locked_request, semantic_digest
    from .task_operations import (TaskConflictError, _commit, _existing, _locked_task, _prepare, _raw,
                                  _reader, _replayed)
    from .task_permissions import _read, require_permission

    check_branch(project, branch, commit)
    git_dir = _shared(project)
    scope = merge_scope(project.name, branch, commit)
    semantic = semantic_digest({"project": project.name, "branch": branch, "commit": commit,
                                "permission_id": permission_id})
    marker = f"request {request_id}"
    subject = _run(git_dir, "log", "-1", "--format=%s", commit).stdout.strip()[:200]
    with locked_request(ctx.root, ctx.fleet_uid, request_id) as store, _reader(ctx) as conn:
        previous = _existing(store, ctx, "project.merge", semantic)
        task_id = _read(ctx, conn, permission_id).task_id
        with _locked_task(store, task_id) as check:
            replayed = _replayed(store, previous, conn)
            recorded = recorded_update(git_dir, marker)
            if replayed:
                return MergeResult(request_id, project.name, task_id, permission_id, branch, commit,
                                   *(recorded or (None, None)), True)
            if recorded is None:
                permission = require_permission(ctx, conn, permission_id, scope=scope)
                recorded = merge_into_main(
                    git_dir, commit, identity=identity,
                    message=f"Merge {branch} into main\n\nTask {task_id}, approved as {permission_id}.",
                    reflog=f"project merge of {branch}: task {task_id}, permission {permission_id}, {marker}")
            else:
                # Updated by this request before its record was written: the
                # approval was checked then. Record what happened.
                permission = _read(ctx, conn, permission_id)
                if permission.scope != scope or permission.requester != ctx.caller:
                    raise TaskConflictError("permission does not cover this caller and exact scope")
            raw = _raw(ctx, request_id, "system", {
                "event": "project_merged", "subject_kind": "actor", "subject": ctx.caller.alias,
                "data": {"project": project.name, "task_id": task_id, "permission_id": permission_id,
                         "branch": branch, "commit": commit, "before": recorded[0], "after": recorded[1],
                         "commit_subject": subject, "operation_request_id": request_id}}, previous)
            receipt = _prepare(store, ctx, "project.merge", semantic, (raw,), task_id, permission.assignment_id)
            _commit(store, ctx, conn, receipt, (raw,), check)
            return MergeResult(request_id, project.name, task_id, permission_id, branch, commit, *recorded, False)
