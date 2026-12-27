"""How many days nothing was fetched into a bot's checkouts of a repository (#1571).

`assignment deliver` tells the manager after the delivery: work that goes into an old checkout is done
on old code, and the checkout can't say so itself, because its own `origin/main` is as old as it is.

Only small files of git are read: no git runs, nothing goes over the network, nothing is written.
A fetch, a failed one too, renews the FETCH_HEAD of the folder it ran in. So an old FETCH_HEAD says that
nothing was fetched since, but for a fetch in a worktree that was removed since; a new one proves
nothing: then nothing is said."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import stat
import time

from .git_projects import _real_folder, plain_origin_url

OLD_DAYS = 3  # from here on the manager is told
FOLDER_LIMIT = 1000  # folders one look opens; with more it says nothing, as the newest may be among the rest
SECONDS = 1.0  # and the time it takes at most
_CLONED = re.compile(r"[0-9a-f]+ [0-9a-f]+ [^\n]*> ([0-9]+) [+-][0-9]{4}\tclone: from ")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_PLAIN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./+@#-]{0,199}")


def old_checkout(paths, bot: str, repo: str | None) -> dict | None:
    """What the manager is told about *bot*'s checkouts of *repo* (``OWNER/REPO``) directly under its
    ``projects/``: nothing was fetched into any of them for OLD_DAYS or more. None when that is not so
    or not sure. It never raises: the delivery is done, and this may not change its answer."""
    try:
        return _look(paths.bot_runtime(bot) / "projects", bot, repo) if repo else None
    except Exception:  # noqa: BLE001 — see above
        return None


def _look(projects: Path, bot: str, repo: str) -> dict | None:
    if not _real_folder(projects):
        return None
    ends, opened = time.monotonic() + SECONDS, 0

    def folders(where):
        nonlocal opened
        with os.scandir(where) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    opened += 1
                    if opened > FOLDER_LIMIT or time.monotonic() > ends:
                        raise TimeoutError
                    yield Path(entry.path)

    # Worktrees share a git folder: each one with its last fetch, None when it isn't of *repo*.
    last: dict[Path, float | None] = {}
    checkouts = []
    for folder in folders(projects):
        git = _git_folder(folder)
        if git is None:
            continue
        shared = Path(os.path.realpath(git / _text(git / "commondir").strip()))
        if shared not in last:
            ours = _is_of(repo, plain_origin_url(shared))
            last[shared] = _last_fetch(shared, folders) if ours else None
            if ours and _days(last[shared]) < OLD_DAYS:
                return None  # the newest is not old, whatever the others are
        if last[shared] is not None:
            is_worktree = os.path.realpath(git) != str(shared)
            checkouts.append((shared, is_worktree, folder.name, git))
    if not checkouts:
        return None
    since = max(last[shared] for shared, *_ in checkouts)
    days = _days(since)
    _, _, name, git = min(found for found in checkouts if last[found[0]] == since)
    if not _PLAIN.fullmatch(name):
        return None
    head = _text(git / "HEAD").strip()
    branch = head.removeprefix("ref: refs/heads/")
    branch = branch if branch != head and _PLAIN.fullmatch(branch) else None
    detached = _COMMIT.fullmatch(head) is not None
    whose, stands = f"{bot}'s checkout", ""
    if len(checkouts) > 1:
        whose = f"The newest of {bot}'s {len(checkouts)} checkouts"
    if branch:
        stands = f" on branch {branch}"
    elif detached:
        stands = " on no branch (detached HEAD)"
    moment = datetime.fromtimestamp(int(since), timezone.utc)
    return {
        "folder": f"projects/{name}",
        "branch": branch,
        "detached": detached,
        "checkouts": len(checkouts),
        "not_fetched_since": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days": days,
        "note": f"{whose} of {repo}, projects/{name}{stands}, has not been fetched for {days} days, "
        "so it may lack newer commits",
    }


def _days(since: float) -> int:
    return int((time.time() - since) // 86400)


def _text(path: Path) -> str:
    """The first 4 KB of a plain file; empty when there is none. A link is not followed, and a pipe can't stop it."""
    try:
        opened = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(opened, "rb") as handle:
            if stat.S_ISREG(os.fstat(opened).st_mode):
                return handle.read(4096).decode("utf-8", "replace")
    except OSError:
        pass
    return ""


def _git_folder(folder: Path) -> Path | None:
    """The git folder of *folder*: its ``.git``, or for a worktree the one that its ``.git`` file names."""
    git = folder / ".git"
    if _real_folder(git):
        return git
    named = _text(git).strip()
    if not named.startswith("gitdir: "):
        return None
    return folder / named.removeprefix("gitdir: ")


def _is_of(repo: str, address: str | None) -> bool:
    ours = rf"(?:^|[/@.])github\.com(?::[0-9]+)?[:/]{re.escape(repo)}(?:\.git)?/?$"
    return bool(address and re.search(ours, address, re.IGNORECASE))


def _last_fetch(shared: Path, folders) -> float:
    """The last fetch into *shared* that its files show: the newest FETCH_HEAD of it and its worktrees, the last
    move of its main branch from origin (a worktree that fetched may be gone), and the time it was cloned.
    ValueError when no file tells."""
    main = _text(shared / "refs/remotes/origin/HEAD").strip().removeprefix("ref: ")
    signs = [
        shared / "FETCH_HEAD",
        shared / "logs" / (main or "refs/remotes/origin/main"),
    ]
    if _real_folder(shared / "worktrees"):
        signs += [worktree / "FETCH_HEAD" for worktree in folders(shared / "worktrees")]
    cloned = _CLONED.match(_text(shared / "logs/HEAD"))
    times = [float(cloned[1])] if cloned else []
    for sign in signs:
        try:
            times.append(os.lstat(sign).st_mtime)
        except FileNotFoundError:
            pass
    return max(times)
