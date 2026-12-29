#!/usr/bin/env python3
"""gh-command.py: how a ``gh`` command line names what it writes, read in one place.

Two programs need the same answer about a ``gh`` command: ``public-write-guard.py``,
which reads what a write would publish before the shell runs it, and
``claudlobby/github_signature.py``, which signs the post the wrapper is about to
send. A second reader would let a body one of them sees pass the other unseen, so
both load this file. The gh of a bot with more than one GitHub login asks it whose
login a call should have: ``gh-command.py owner <arguments>`` prints the owner in small
letters, or an empty line. It is the standard library only, imports nothing from
claudlobby, and runs nothing but ``git`` (to name a checkout's repository).

What it answers, from the arguments alone:
  - ``read(args)``: the group, the verb, the words after them, and each flag with
    its value, whatever way gh accepts it: ``--body x``, ``--body=x``, ``-b x``,
    ``-bx``, ``-b=x`` and ``-eb x``;
  - ``Command.body()``: the text, the file or the standard input a body comes from;
  - ``Command.fields()``: the fields of ``gh api``;
  - ``Command.post_url()`` and ``repository()``: which post, and which repository;
  - ``owner()``: whose login the call should have.

The flag table is each verb's own ``--help`` (gh 2.101.0): only the flags that take
a value are listed, since any other is a switch. A flag gh gained later reads as a
switch, so its separate value reads as a word, never as a body.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable, NamedTuple

GIT_TIMEOUT_S = 10

# verb -> its flags that take a value, as "x:long" or "long"
_PR_LISTS = "add-assignee add-label add-project add-reviewer remove-assignee remove-label remove-project remove-reviewer"
_ISSUE_LISTS = (
    "add-assignee add-blocked-by add-blocking add-label add-project add-sub-issue remove-assignee"
    " remove-blocked-by remove-blocking remove-label remove-project remove-sub-issue"
)
_VALUES = {
    ("issue", "close"): "c:comment duplicate-of r:reason",
    ("issue", "comment"): "attach b:body F:body-file",
    ("issue", "create"): (
        "a:assignee attach blocked-by blocking b:body F:body-file l:label m:milestone parent p:project"
        " recover T:template t:title type"
    ),
    ("issue", "delete"): "",
    ("issue", "develop"): "b:base branch-repo n:name worktree",
    ("issue", "edit"): f"attach b:body F:body-file m:milestone parent t:title type {_ISSUE_LISTS}",
    ("issue", "lock"): "r:reason",
    ("issue", "pin"): "",
    ("issue", "reopen"): "c:comment",
    ("issue", "transfer"): "",
    ("issue", "unlock"): "",
    ("issue", "unpin"): "",
    ("pr", "close"): "c:comment",
    ("pr", "comment"): "attach b:body F:body-file",
    ("pr", "create"): (
        "a:assignee attach B:base b:body F:body-file H:head l:label m:milestone p:project recover"
        " r:reviewer T:template t:title"
    ),
    ("pr", "edit"): f"attach B:base b:body F:body-file m:milestone t:title {_PR_LISTS}",
    ("pr", "lock"): "r:reason",
    ("pr", "merge"): "A:author-email b:body F:body-file match-head-commit t:subject",
    ("pr", "ready"): "",
    ("pr", "reopen"): "c:comment",
    ("pr", "revert"): "b:body F:body-file t:title",
    ("pr", "review"): "b:body F:body-file",
    ("pr", "unlock"): "",
    ("pr", "update-branch"): "",
    ("release", "create"): "discussion-category n:notes F:notes-file notes-start-tag target t:title",
    ("release", "delete"): "",
    ("release", "edit"): "discussion-category n:notes F:notes-file tag target t:title",
    ("release", "upload"): "",
    ("gist", "create"): "d:desc f:filename",
    ("gist", "edit"): "a:add d:desc f:filename r:remove",
    ("label", "create"): "c:color d:description",
    ("label", "edit"): "c:color d:description n:name",
    ("repo", "create"): (
        "d:description g:gitignore h:homepage l:license r:remote s:source t:team p:template"
    ),
    ("repo", "edit"): (
        "add-topic default-branch d:description h:homepage remove-topic squash-merge-commit-message"
        " visibility"
    ),
    ("repo", "clone"): "u:upstream-remote-name",
    ("repo", "fork"): "fork-name remote-name",
    ("repo", "view"): "b:branch q:jq json t:template",
    ("repo", "list"): "q:jq json l:language L:limit t:template topic visibility",
    ("discussion", "comment"): "b:body F:body-file",
    ("discussion", "create"): "b:body F:body-file c:category l:label t:title",
    ("discussion", "edit"): "add-label b:body F:body-file c:category remove-label t:title",
    ("extension", "install"): "pin",
    ("skill", "install"): "agent dir pin scope",
    ("api", ""): (
        "cache F:field H:header hostname input q:jq X:method p:preview f:raw-field t:template"
    ),
}
_ALIASES = {"new": "create", "ls": "list"}
# group -> its verbs whose first word is a repository. A bare name is one of the account's own.
_REPOSITORY_WORD = {
    "extension": {"install"},
    "repo": {"archive", "clone", "create", "delete", "edit", "fork", "set-default", "sync", "unarchive", "view"},
    "skill": {"install", "preview"},
}
# the groups that are about an account or this computer, wherever they run
_NO_REPOSITORY = frozenset(
    "alias auth codespace completion config copilot extension gist gpg-key licenses org preview project search skill"
    " ssh-key status".split()
)

_GITHUB_URL = re.compile(
    r"(?:^|[/@.])github\.com[:/](?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
_API_REPO = re.compile(r"^(?:https://api\.github\.com)?/?repos/(?P<owner>[^/\s]+)/(?P<repo>[^/\s?]+)")
REPO_SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# an issue or pull request URL, as a whole word
_POST_URL = re.compile(
    r"(?i:https?)://(?P<host>[^/\s]+)/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)"
    r"/(?:issues|pull)/\d+(?:[/?#]\S*)?"
)


_API_PATH = re.compile(r"(?:https://api\.github\.com)?/?(?P<kind>[^/\s?]+)(?:/(?P<name>[^/\s?]+))?")
_OWNER = re.compile(r"[A-Za-z0-9_-]+")
# a repository or something in it: by URL, or as host:owner/name, host/owner/name or owner/name
_OWNED = (
    re.compile(r"(?i:[a-z+]+)://(?:[^/\s]*\x40)?[^/\s:\x40]+(?::\d+)?/(?P<owner>[A-Za-z0-9_-]+)/\S+"),
    re.compile(r"(?:(?:[^/\s]*\x40)?[^/\s:\x40]+(?::/?|/))?(?P<owner>[A-Za-z0-9_-]+)/[^/\s]+/?"),
)
# the remotes gh takes before others
_REMOTES = ("upstream", "github", "origin")


def _table(spec: str) -> tuple[dict[str, str], set[str]]:
    """(short letter -> long name, every long name) of the flags that take a value."""
    shorts, longs = {}, set()
    for item in spec.split():
        short, _, name = item.rpartition(":")
        longs.add(name)
        if short:
            shorts[short] = name
    return shorts, longs


def _value_flags(group: str, verb: str) -> tuple[dict[str, str], set[str]]:
    """The value flags of one verb. A verb this table does not hold reads with its
    whole group's, so a flag that takes a value elsewhere is not taken for a switch."""
    spec = _VALUES.get((group, verb))
    if spec is None:
        spec = " ".join(s for (g, _), s in _VALUES.items() if g == group)
    if group not in ("api", "gist"):
        # In all of gh these name a repository and its owner, but for the -o of `repo read-file`, which is a file. So a
        # command that isn't in the table is still about the owner it names.
        spec += " R:repo owner " + ("org" if group == "repo" else "o:org")
    return _table(spec)


class Flag(NamedTuple):
    name: str  # its long name without the dashes, or "-x" for a letter the table has none for
    value: str | None  # None for a switch
    first: int  # the argument it is in
    last: int  # the last argument it uses: its separate value's, else ``first``
    before: str  # the switches typed before it in the same word: "e" in ``-eb x``


class Field(NamedTuple):
    key: str
    value: str
    raw: bool  # ``-f``: the value is text, whatever it starts with
    flag: Flag

    @property
    def name(self) -> str:
        """The field's own name: ``body`` for ``body`` and for ``comments[][body]``."""
        names = re.findall(r"[A-Za-z_]+", self.key)
        return names[-1].lower() if names else ""


class Command:
    """One ``gh`` command, as its arguments spell it (without ``gh`` itself)."""

    def __init__(self, args: list[str]):
        self.args = list(args)
        self.group = self.verb = ""
        self.flags: list[Flag] = []
        self.after = 0  # where the arguments past the group and the verb start
        self.words: list[tuple[int, str]] = []  # (index, word) past the group and the verb
        self._read()

    def _read(self) -> None:
        # gh finds the group and the verb first, and takes the word after a flag it
        # meets on the way for that flag's value: ``gh -R owner/name pr create``.
        names, k = [], 0
        while k < len(self.args) and len(names) < 2:
            a = self.args[k]
            if a == "--":
                break
            if a.startswith("-") and a != "-":
                alone = "=" not in a and a not in ("--help", "-h", "--version")
                k += 2 if alone and (a.startswith("--") or len(a) == 2) else 1
                continue
            names.append(k)
            if a == "api":
                break
            k += 1
        if names:
            self.group = self.args[names[0]]
            self.after = names[-1] + 1
        if len(names) > 1:
            self.verb = _ALIASES.get(self.args[names[1]], self.args[names[1]])
        shorts, longs = _value_flags(self.group, self.verb)
        k, ended = 0, False
        while k < len(self.args):
            a = self.args[k]
            if k in names:
                k += 1
            elif ended or a == "-" or not a.startswith("-"):
                self.words.append((k, a))
                k += 1
            elif a == "--":
                ended = True
                k += 1
            elif a.startswith("--"):
                k = self._long(k, a, longs)
            else:
                k = self._short(k, a, shorts)

    def _long(self, k: int, a: str, longs: set[str]) -> int:
        name, eq, value = a[2:].partition("=")
        if eq:
            self.flags.append(Flag(name, value, k, k, ""))
        elif name in longs and k + 1 < len(self.args):
            self.flags.append(Flag(name, self.args[k + 1], k, k + 1, ""))
            return k + 2
        else:
            self.flags.append(Flag(name, None, k, k, ""))
        return k + 1

    def _short(self, k: int, a: str, shorts: dict[str, str]) -> int:
        for at, letter in enumerate(a[1:], 1):
            if letter not in shorts:
                self.flags.append(Flag(f"-{letter}", None, k, k, a[1:at]))
                if a[at + 1 : at + 2] == "=":  # a switch given a value: ``-d=false``
                    break
                continue
            value = a[at + 1 :]
            if value:
                self.flags.append(Flag(shorts[letter], value[1:] if value[0] == "=" else value, k, k, a[1:at]))
            elif k + 1 < len(self.args):
                self.flags.append(Flag(shorts[letter], self.args[k + 1], k, k + 1, a[1:at]))
                return k + 2
            else:
                self.flags.append(Flag(shorts[letter], None, k, k, a[1:at]))
            break
        return k + 1

    def has(self, *names: str) -> bool:
        return any(f.name in names for f in self.flags)

    def given(self, *names: str) -> list[Flag]:
        """The flags of these names that carry a value, in the order typed."""
        return [f for f in self.flags if f.name in names and f.value is not None]

    def values(self, *names: str) -> list[str]:
        return [f.value for f in self.given(*names)]

    def rebuilt(self, values: dict[Flag, str], add: list[str] = ()) -> list[str]:
        """The arguments with each of these flags given this value where it was typed,
        as ``--name=value``, and others put right after the verb. In place, a flag
        typed more than once still has its last value last."""
        at = {f.first: f for f in values}
        gone = {k for f in values for k in range(f.first, f.last + 1)}
        out: list[str] = []
        for k, a in enumerate(self.args):
            if k == self.after:
                out += add
            if k in at:
                f = at[k]
                out += [f"-{f.before}"] * bool(f.before) + [f"--{f.name}={values[f]}"]
            elif k not in gone:
                out.append(a)
        return out if self.after < len(self.args) else out + list(add)

    def body(self) -> tuple[str, str] | None:
        """``("text", words)``, ``("file", path)`` or ``("stdin", "-")``; None when the
        command names no body. The last of a repeated flag wins, and a file beats text,
        as in gh."""
        named = [v for v in self.values("body-file", "notes-file") if v]
        if named:
            return ("stdin", "-") if named[-1] == "-" else ("file", named[-1])
        text = self.values("body", "notes")
        return ("text", text[-1]) if text else None

    def fields(self) -> list[Field]:
        """The ``key=value`` fields of ``gh api``, in the order typed."""
        out = []
        for f in self.given("field", "raw-field"):
            key, eq, value = f.value.partition("=")
            if eq:
                out.append(Field(key, value, f.name == "raw-field", f))
        return out

    def endpoint(self) -> str:
        return self.words[0][1] if self.group == "api" and self.words else ""

    def post_url(self, read: Callable[[str], str] = str) -> tuple[int, re.Match] | None:
        """(index, match) of the issue or pull request named by URL: the first word that
        IS such a URL. A flag's value is never one of the words, so a URL in a body, a
        title or a comment is text, not the target."""
        if self.group not in ("issue", "pr"):
            return None
        for k, word in self.words:
            m = _POST_URL.fullmatch(read(word))
            if m:
                return k, m
        return None


def read(args: list[str]) -> Command:
    return Command(args)


# --- which repository -------------------------------------------------------------------


def git(cwd: str, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def github_repo(url: str) -> tuple[str, str] | None:
    m = _GITHUB_URL.search(url.strip())
    return (m.group("owner"), m.group("repo")) if m else None


def parse_repo(s: str | None) -> tuple[str, str] | None:
    """``OWNER/REPO``, ``HOST/OWNER/REPO`` or a URL, as gh takes them. ``("", "")`` is
    another host, None is no repository."""
    if not s:
        return None
    s = s.strip()
    if "github.com" in s:
        return github_repo(s)
    if "://" in s or s.count("/") >= 2:
        return ("", "")  # another host
    s = s[:-4] if s.endswith(".git") else s
    return tuple(s.split("/")) if REPO_SLUG.fullmatch(s) else None


def remote_names(here: str) -> list[str]:
    p = git(here, "remote")
    return p.stdout.split() if p and p.returncode == 0 else []


def remote_repo(here: str, remote: str, push: bool = False) -> tuple[str, str]:
    p = git(here, "remote", "get-url", *(["--push"] if push else []), remote)
    if p is None or p.returncode != 0:
        return ("", "")  # no such remote: nothing goes anywhere through it
    return github_repo(p.stdout) or ("", "")


def checkout_repo(here: str) -> tuple[str, str]:
    """The repository gh resolves from a directory: the remote ``gh repo
    set-default`` marked, else upstream, github, origin, then any other."""
    names = remote_names(here)
    base = git(here, "config", "--get-regexp", r"^remote\..*\.gh-resolved$")
    marked = [
        ln.split(" ")[0][len("remote.") : -len(".gh-resolved")]
        for ln in (base.stdout.splitlines() if base and base.returncode == 0 else [])
        if ln.endswith(" base")
    ]
    order = marked + [n for n in _REMOTES if n in names] + names
    for name in dict.fromkeys(order):
        repo = remote_repo(here, name)
        if repo != ("", ""):
            return repo
    return ("", "")


def repository(
    command: Command,
    here: str | None,
    env_repo: str | None,
    expand: Callable[[str], str | None] = str,
    read: Callable[[str], str] = str,
) -> tuple[str, str] | None:
    """``(owner, repo)`` the command writes to, ``("", "")`` for somewhere that is not
    github.com, None when the command does not say. ``expand`` and ``read`` turn a word
    still in shell form into its value; an argument gh itself receives needs neither."""

    def default():
        if env_repo:
            return parse_repo(env_repo)
        return None if here is None else checkout_repo(here)

    if command.group == "api":
        m = _API_REPO.match(command.endpoint())
        if not m:
            return None
        if "{" in m.group("owner") + m.group("repo"):  # {owner}/{repo}: the current repository
            return default()
        return (m.group("owner"), m.group("repo"))
    at = command.post_url(read)
    if at:  # gh writes where the URL points, whatever directory it runs in and whatever -R says
        m = at[1]
        # the host alone: gh drops userinfo and port
        host = re.sub(r"^.*\x40|:\d*$", "", m.group("host").lower())
        if host != "github.com" and not host.endswith(".github.com"):
            return ("", "")  # another host
        return (m.group("owner"), m.group("repo"))
    flag = command.values("repo")
    if flag:
        return parse_repo(expand(flag[-1]))
    return default()


# --- whose login ------------------------------------------------------------------------


def _owner_of(text: str) -> str:
    """The owner in the name or address of a repository, or "". The host doesn't matter: it can be a name from the
    person's SSH settings, and gh sends no login for github.com to another one."""
    at = next(filter(None, (form.fullmatch(text) for form in _OWNED)), None)
    return at["owner"] if at else ""


def _owner_here(here: str, env_repo: str | None) -> str:
    """The owner of the repository gh takes when a call names none, or "" where there is none.

    ``checkout_repo`` names the repository of a write for the guard and the signer, by the addresses of github.com alone,
    and "" where it can't. Here an SSH name such as ``github.com-work`` counts too, since gh asks ssh what it stands for,
    and a git that doesn't answer ends the call."""
    if env_repo:
        return _owner_of(env_repo)
    remotes, marks = git(here, "remote", "-v"), git(here, "config", "--get-regexp", r"^remote\..*\.gh-resolved$")
    if remotes is None or marks is None:
        sys.exit(f"git didn't say which repository this is: it isn't there, or took over {GIT_TIMEOUT_S} seconds")
    if remotes.returncode and any((folder / ".git").exists() for folder in (Path(here), *Path(here).parents)):
        sys.exit(f"git didn't say which repository this is: {remotes.stderr.strip()}")
    marked = dict(line[len("remote.") :].partition(".gh-resolved")[::2] for line in marks.stdout.splitlines())
    found = {}
    for line in remotes.stdout.splitlines():
        name, _, address = line.partition("\t")
        address = address.partition(" ")[0]
        if ":" in address and (its := _owner_of(address)):
            # gh leaves out a remote elsewhere, then takes a marked one (`gh repo set-default`), then the first
            place = _REMOTES.index(name) if name in _REMOTES else len(_REMOTES)
            found.setdefault(name, (("github.com" not in address.lower(), name not in marked, place), its))
    if not found:
        return ""
    name = min(found, key=lambda name: found[name][0])
    return _owner_of(marked.get(name, "").strip()) or found[name][1]  # the mark is "base", or another repository


def _the_one(owners: list[str]) -> str:
    """The owner that all of ``owners`` are. Each owner can have a login of its own, and a call has one login."""
    apart = {owner.lower(): owner for owner in owners}
    if len(apart) > 1:
        sys.exit(f"it names several owners ({', '.join(apart.values())}), and each can have another login here. "
                 "Make one call for each")
    return owners[0]


def _query_owner(command: Command) -> str | None:
    """The owner that a GraphQL query names, itself or through one of its variables."""
    fields = {f.key: f.value for f in command.fields()}
    for argument in ("owner", "login"):
        found = re.findall(rf'\b{argument}\s*:\s*(?:\$(\w+)|"([^"]*)")', fields.get("query", ""))
        if owners := [name or fields[variable] for variable, name in found if name or fields.get(variable)]:
            return _the_one(owners)
    return fields.get("owner")  # the query is in a file


def _named_owner(command: Command) -> str | None:
    """The owner that a call names. "" when it names somebody or something else, or is about an account; None when it
    leaves the repository to gh."""
    if command.group in ("", "help", "version") or command.has("help", "-h"):
        return ""
    if command.group == "api":
        at = _API_PATH.match(command.endpoint())
        if at and at["kind"] == "graphql":
            name = _query_owner(command)
        else:
            name = at["name"] or "" if at and at["kind"] in ("networks", "orgs", "repos", "users") else ""
        return None if name in ("{owner}", ":owner") else name
    named = [name for value in command.values("owner", "org") for name in value.split(",")]
    if command.group == "search":  # alone in taking more than one repository
        named += [_owner_of(repo) for value in command.values("repo") for repo in value.split(",")]
    if named:
        name = _the_one(named)
        return name if _OWNER.fullmatch(name) else ""
    words = [word for _, word in command.words]
    if command.group in ("agent-task", "discussion", "issue", "pr") and command.verb != "create":
        for word in words:
            if "://" in word and (name := _owner_of(word)):
                return name
    if repo := command.values("repo"):
        return _owner_of(repo[-1])
    if words and command.verb in _REPOSITORY_WORD.get(command.group, ()):
        return _owner_of(words[0])
    if command.group == "repo" and command.verb == "list":
        return words[0] if words else ""
    return "" if command.group in _NO_REPOSITORY else None


def owner(command: Command, here: str, env_repo: str | None) -> str:
    """The owner whose login a call should have, or "" for the bot's usual one.

    It is the owner that the call names, or else that of the repository gh takes where it runs. A GraphQL call that names
    none counts as one about that repository, since it may name a comment or a review by its ID alone."""
    name = _named_owner(command)
    return _owner_here(here, env_repo) if name is None else name


if __name__ == "__main__":
    if sys.argv[1:2] != ["owner"]:
        sys.exit("Usage: gh-command.py owner <gh arguments...>")
    print(owner(read(sys.argv[2:]), os.getcwd(), os.environ.get("GH_REPO")).lower())
