"""The key and credential file names that a vault's repository holds, or that its next commit of
everything would take (#1968).

Names only: no file is opened, and nothing is written. The names are the ones ``project add`` knows. git is
asked in the vault's own repository, to list names, with its file monitor and hooks switched off, so nothing
that the repository's settings name is run.
"""

from __future__ import annotations

import os
import re
import subprocess
import time

from .project_folder_scan import Refused, _program, key_kind, only_shows, shown

TIMEOUT_S = 30.0  # for the whole look at one repository
SHOWN = 3
_OFF = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")


class Unread(Exception):
    """Why a vault was not looked at, in a few words."""


def _git(folder: str, until: float, *args: str) -> subprocess.CompletedProcess:
    """git, in what is left of the repository's time, which ends at *until*."""
    left = until - time.monotonic()
    if left <= 0:
        raise Unread("git did not answer in time")
    try:
        program, path = _program()
    except Refused:
        raise Unread("git is not installed") from None
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(PATH=path, LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    try:
        return subprocess.run([program, *_OFF, "-C", folder, *args], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=left)
    except subprocess.TimeoutExpired:
        raise Unread("git did not answer in time") from None
    except OSError:
        raise Unread("git cannot be run") from None


def _repository(vault: str, until: float) -> str | None:
    """The top of the repository the vault is in, or None when it is in none."""
    done = _git(vault, until, "rev-parse", "--show-toplevel")
    if done.returncode:
        # "(or any" is git's answer when it found no repository, not when it found one it cannot follow
        if b"not a git repository (or any" in done.stderr:
            return None
        raise Unread("git cannot read it")
    return os.fsdecode(done.stdout).rstrip("\n")


def _names(repo: str, until: float, *args: str) -> set[str]:
    done = _git(repo, until, *args)
    if b"could not open directory" in done.stderr:  # git goes on, and would call the rest clean
        raise Unread("part of it cannot be read")
    if done.returncode:
        raise Unread("git cannot list its files")
    return {os.fsdecode(name) for name in done.stdout.split(b"\0") if name}


def _look(repo: str, until: float) -> tuple[list[str], list[str]]:
    """The key file names that are committed, and those that wait to be."""
    committed = set()
    if not _git(repo, until, "rev-parse", "-q", "--verify", "HEAD").returncode:
        committed = _names(repo, until, "ls-tree", "-r", "-z", "--name-only", "--full-tree", "HEAD")
    listed = _names(repo, until, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    waiting = {name for name in listed - committed if os.path.lexists(os.path.join(repo, name))}

    def keys(names):
        return sorted(name for name in names
                      if (kind := key_kind(name)) and not (kind == "maybe" and only_shows(name)))

    return keys(committed), keys(waiting)


def _some(names: list[str]) -> str:
    more = len(names) - SHOWN
    return ", ".join(shown(name) for name in names[:SHOWN]) + (f" and {more} more" if more > 0 else "")


def _detail(committed: list[str], waiting: list[str], place: str, commits_everything: bool) -> str:
    said = []
    for names in ([name for name in waiting if key_kind(name) == kind] for kind in ("key", "maybe")):
        if not names:
            continue
        one = len(names) == 1
        if key_kind(names[0]) == "maybe":
            holds = "may hold a key" if one else "may hold keys"
        else:
            holds = "has the name of a key or credential file" if one else "have the names of key or credential files"
        said.append(f"{_some(names)} {holds} and git does not ignore {'it' if one else 'them'}.")
    if waiting:
        it = "it" if len(waiting) == 1 else "them"
        where = f"the vault or add {it} to the vault's" if place == "vault" else f"the repository or add {it} to its"
        said.append(f"Move {it} out of {where} .gitignore.")
        if commits_everything:
            said.append(f"The next vault sync would commit {it}.")
    for names in ([name for name in committed if key_kind(name) == kind] for kind in ("key", "maybe")):
        if not names:
            continue
        one = len(names) == 1
        holds = "" if key_kind(names[0]) == "key" else " and may hold a key" if one else " and may hold keys"
        said.append(f"{_some(names)} {'is' if one else 'are'} committed{holds}.")
    if committed:
        one = len(committed) == 1
        it, keys = ("it", "key") if one else ("them", "keys")
        sure = any(key_kind(name) == "key" for name in committed)
        unless = "" if sure else " if it holds one" if one else " if they hold any"
        said.append(f"Removing {it} leaves {it} in history, so replace the {keys}{unless}.")
    return " ".join(said)


def _commits_everything(version) -> bool:
    """Whether this engine's sync commits every file git does not ignore: before 0.11.0, when it was read."""
    match = re.match(r"(\d+)\.(\d+)", version or "")
    return bool(match) and (int(match[1]), int(match[2])) < (0, 11)


def rows(vaults: list[str], engine) -> list[tuple[str, str]]:
    """One (status, detail) for each repository that holds a vault, and one for each vault that is in none or
    was not looked at.

    *engine* gives the installed engine's version for a vault, or None; it is asked only when a file waits.
    """
    found, repositories = [], {}
    for vault in vaults:
        began = time.monotonic()
        try:
            repo = _repository(vault, began + TIMEOUT_S)
        except Unread as why:
            found.append(("warn", f"{vault}: not checked: {why}"))
            continue
        if repo is None:
            found.append(("pass", f"{vault}: not in a git repository, so nothing there can be committed"))
        else:
            repositories.setdefault(repo, (time.monotonic() - began, []))[1].append(vault)
    for repo, (spent, held) in repositories.items():
        whole = any(os.path.realpath(vault) != os.path.realpath(repo) for vault in held)
        name = repo if whole else held[0]
        try:
            committed, waiting = _look(repo, time.monotonic() + TIMEOUT_S - spent)
        except Unread as why:
            found.append(("warn", f"{name}: not checked: {why}"))
            continue
        if not committed and not waiting:
            found.append(("pass", f"{name}: no file is named like a key or credential file"))
            continue
        everything = bool(waiting) and _commits_everything(engine(held[0]))
        found.append(("warn", f"{name}: {_detail(committed, waiting, 'repository' if whole else 'vault', everything)}"))
    return found
