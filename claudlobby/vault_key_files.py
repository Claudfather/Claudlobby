"""The key and credential file names that a vault's repository holds, or that its next commit of
everything would take (#1968).

Names only: no file is opened, and nothing is written. The names are the ones ``project look`` knows. git is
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
#: What is said of a file that is in the index and not committed: of one, and of several.
_STAGED = ("is staged, so a plain git commit takes it, whatever .gitignore says",
           "are staged, so a plain git commit takes them, whatever .gitignore says")
_ANNOUNCED = ("was announced with `git add -N`: a plain git commit leaves it, `git commit -a` or `git add -A` takes it",
              "were announced with `git add -N`: a plain git commit leaves them, `git commit -a` or `git add -A` "
              "takes them")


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
    env.update(PATH=path, LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1",
               GIT_ALLOW_PROTOCOL="")
    try:
        return subprocess.run([program, *_OFF, "-C", folder, *args], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=left)
    except subprocess.TimeoutExpired:
        raise Unread("git did not answer in time") from None
    except OSError:
        raise Unread("git cannot be run") from None


def _passed_over(vault: str, top: str | None) -> bool:
    """Whether the vault, or a folder above it and below *top*, has a ``.git`` that git did not use.

    The folders are compared as folders, not as text: git can spell one differently.
    """
    folder, below = os.path.realpath(vault), None
    while folder != below:
        try:
            if top is not None and os.path.samefile(folder, top):
                return False
            os.lstat(os.path.join(folder, ".git"))
            return True
        except FileNotFoundError:
            below, folder = folder, os.path.dirname(folder)
        except OSError:
            raise Unread("part of it cannot be read") from None
    return False


def _repository(vault: str, until: float) -> str | None:
    """The top of the repository the vault is in, or None when it is in none."""
    done = _git(vault, until, "rev-parse", "--show-toplevel")
    # "(or any" is git's answer when it used no repository. A ``.git`` folder it cannot use gets the same
    # answer, or is passed over for a repository further up, so the folders are looked at as well.
    none = bool(done.returncode) and b"not a git repository (or any" in done.stderr
    if done.returncode and not none:
        raise Unread("git cannot read it")
    top = None if none else os.fsdecode(done.stdout).rstrip("\n")
    if _passed_over(vault, top):
        raise Unread("git cannot read it")
    return top


def _names(repo: str, until: float, *args: str) -> set[str]:
    done = _git(repo, until, *args)
    if b"could not open directory" in done.stderr:  # git goes on, and would call the rest clean
        raise Unread("part of it cannot be read")
    if done.returncode:
        raise Unread("git cannot list its files")
    return {os.fsdecode(name) for name in done.stdout.split(b"\0") if name}


def _look(repo: str, until: float) -> tuple[list[str], list[str], list[str], list[str]]:
    """The key file names that are committed, those git does not ignore, those that are staged, and those that
    were only announced with ``git add -N``.

    A staged one counts also when it is gone from the folder: the next commit takes it from the index. An
    announced one has nothing staged, so comparing the index with the last commit does not list it.
    """
    committed = set()
    if not _git(repo, until, "rev-parse", "-q", "--verify", "HEAD").returncode:
        committed = _names(repo, until, "ls-tree", "-r", "-z", "--name-only", "--full-tree", "HEAD")
    elif _git(repo, until, "symbolic-ref", "-q", "HEAD").returncode:  # succeeds where there is no commit yet
        raise Unread("git cannot read it")
    listed = _names(repo, until, "ls-files", "-z", "--cached")
    # The repository's own diff settings must not change the answer: they can name an order file that is gone, which
    # stops git, and they can leave submodules out.
    staged = _names(repo, until, "diff", "--cached", "--name-only", "-z", "--no-renames", "--no-ext-diff",
                    "--no-textconv", "--ita-invisible-in-index", "--ignore-submodules=none", "-O/dev/null")
    new = _names(repo, until, "ls-files", "-z", "--others", "--exclude-standard")

    def keys(names):
        return sorted(name for name in names
                      if (kind := key_kind(name)) and not (kind == "maybe" and only_shows(name)))

    waiting = listed - committed
    return keys(committed), keys(new - committed), keys(waiting & staged), keys(waiting - staged)


def _some(names: list[str]) -> str:
    more = len(names) - SHOWN
    return ", ".join(shown(name) for name in names[:SHOWN]) + (f" and {more} more" if more > 0 else "")


def _named(names: list[str], one_state: str, many_state: str) -> list[str]:
    """A sentence for each kind of name: the names, what they hold, and their state in git."""
    said = []
    for group in ([name for name in names if key_kind(name) == kind] for kind in ("key", "maybe")):
        if not group:
            continue
        one = len(group) == 1
        if key_kind(group[0]) == "maybe":
            holds = "may hold a key" if one else "may hold keys"
        else:
            holds = "has the name of a key or credential file" if one else "have the names of key or credential files"
        said.append(f"{_some(group)} {holds} and {one_state if one else many_state}.")
    return said


def _indexed(names: list[str], place: str, states: tuple[str, str]) -> list[str]:
    """The sentences for files in the index: what a commit does with them, and what takes them out."""
    said = _named(names, *states)
    if names:
        each, it = ("", "it") if len(names) == 1 else (" for each", "them")
        said.append(f"Run `git rm --cached FILE`{each}, then add {it} to the {place}'s .gitignore.")
    return said


def _detail(committed: list[str], new: list[str], staged: list[str], announced: list[str], gone: list[str],
            place: str, commits_everything: bool) -> str:
    said = _named(new, "git does not ignore it", "git does not ignore them")
    if new:
        it = "it" if len(new) == 1 else "them"
        where = f"the vault or add {it} to the vault's" if place == "vault" else f"the repository or add {it} to its"
        said.append(f"Move {it} out of {where} .gitignore.")
    said += _indexed(staged, place, _STAGED) + _indexed(announced, place, _ANNOUNCED)
    if commits_everything and (waiting := new + staged + announced):
        said.append(f"The next vault sync would commit {'it' if len(waiting) == 1 else 'them'}.")
    said += _indexed(gone, place, _STAGED)  # after that sentence: the engine's sync takes a deleted file out of the index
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
            committed, new, staged, announced = _look(repo, time.monotonic() + TIMEOUT_S - spent)
        except Unread as why:
            found.append(("warn", f"{name}: not checked: {why}"))
            continue
        # An announced file that is gone from the folder is in no commit to come.
        announced = [file for file in announced if os.path.lexists(os.path.join(repo, file))]
        if not committed and not new and not staged and not announced:
            found.append(("pass", f"{name}: no file is named like a key or credential file"))
            continue
        gone = [file for file in staged if not os.path.lexists(os.path.join(repo, file))]
        staged = [file for file in staged if file not in gone]
        everything = bool(new or staged or announced) and _commits_everything(engine(held[0]))
        place = "repository" if whole else "vault"
        found.append(("warn", f"{name}: {_detail(committed, new, staged, announced, gone, place, everything)}"))
    return found
