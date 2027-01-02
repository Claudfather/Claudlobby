"""What GitHub says of a GitHub App, asked with the App's own number and key (#3403): its name, the accounts that it is
installed on, and what it may do and reach there. So nobody has to look up more than those two.

And what it takes to have a new one made: whose account it is for (``whose``), the page at GitHub and what stands in its form
(``to_make``), and the App that a person confirmed there, with its number and its key (``take``).

Keeps nothing. The requests, their limits and what an answer without success means are those of the key check
(``key_checks``). What GitHub sends is checked for its form before it is shown or saved.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
import hashlib
import re
from secrets import token_hex
import time
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import quote

from .config import _GITHUB_APP_SLUG_RE
from .key_checks import _github_headers, _openssl, app_jwt

#: What bots' work at GitHub needs of an App: each permission as GitHub's page calls it, the least that is enough, and what it
#: is for.
NEEDS = {
    "contents": ("Contents", "write", "to push branches"),
    "issues": ("Issues", "write", "to file and answer issues"),
    "pull_requests": ("Pull requests", "write", "to open and review pull requests"),
    "statuses": ("Commit statuses", "write", "to show a team's review on a pull request"),
    "checks": ("Checks", "read", "to see whether the checks passed"),
    "actions": ("Actions", "read", "to read why one failed"),
}
_LEVELS = ("read", "write", "admin")
_ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}/[A-Za-z0-9._-]{1,100}")
#: What git takes as a branch's name, and a little more. One that begins with "-" could count as an option.
_BRANCH = re.compile(r"(?!-)[^ ~^:?*\[\\]{1,255}")
#: What GitHub sends the browser back with, once the person confirmed.
_CODE = re.compile(r"[A-Za-z0-9_-]{1,200}")
#: How long an App's name can be there, without what ``to_make`` puts at its end.
MOST_OF_A_NAME = 34 - len("-0000")
_PAGE = 100
#: By how many seconds this computer's clock can be behind GitHub's, or ahead of it, before GitHub takes no signature made here
#: (``app_jwt``).
_BEHIND_S, _AHEAD_S = 540, 60


class NotTold(Exception):
    """GitHub refused, or didn't say it. ``hint`` is what to do about that."""

    def __init__(self, why: str, hint: str | None = None):
        super().__init__(why)
        self.hint = hint


class NotKnown(NotTold):
    """GitHub knows no App with that number and key, as once either was deleted there."""


@dataclass(frozen=True)
class Installation:
    """The App on one ``account``, a person's or an organization's."""

    number: str
    account: str
    permissions: dict[str, str]
    suspended: bool
    account_id: str = ""  # which stays when the account gets another name
    all: bool = False  # it is on every repository of the account, later ones too

    @property
    def lacks(self) -> list[str]:
        """Each of ``NEEDS`` that it may not do there, in the words of GitHub's page."""
        return self.lacking(NEEDS)

    def lacking(self, needs: dict[str, tuple[str, str, str]]) -> list[str]:
        """The same for other ``needs`` in the form of ``NEEDS``."""
        def level(name: str) -> int:
            has = self.permissions.get(name)
            return _LEVELS.index(has) if has in _LEVELS else -1

        return [f"{title}: {'Read-only' if least == 'read' else 'Read and write'}, {why}"
                for name, (title, least, why) in needs.items() if level(name) < _LEVELS.index(least)]


@dataclass(frozen=True)
class App:
    number: str
    name: str  # as in its address at GitHub, which is what its commits and posts are signed with
    owner: str
    installations: tuple[Installation, ...]
    of_an_organization: bool = False
    owner_id: str | None = None  # None for an enterprise's, whose number is of another kind

    @property
    def install_page(self) -> str:
        return f"https://github.com/apps/{self.name}/installations/new"

    @property
    def page(self) -> str:
        """Where its owner changes or deletes it."""
        return f"https://github.com/{_settings(self.owner, self.of_an_organization)}/apps/{self.name}"


@dataclass(frozen=True)
class New:
    """An App that a person just confirmed at GitHub. ``app`` is what GitHub said of it, or None where that has an odd form: the
    key comes only this once, so it isn't refused for that."""

    number: str
    key: str = field(repr=False)
    app: App | None = None


@dataclass(frozen=True)
class Reach:
    """What an ``App`` reaches with one ``Installation``."""

    user: int  # the number of the App's bot account, for its commits
    repositories: tuple[str, ...]


@dataclass(frozen=True)
class Project:
    """A repository, as GitHub has it in a list."""

    number: int  # which stays when it gets another name or owner
    name: str
    main_branch: str | None  # GitHub names one for an empty repository too. None for a name that this computer doesn't take
    private: bool
    archived: bool
    size_kb: int
    pushed: str  # when something last came to it, or ""


def look_up(session, number: str, key: str) -> App:
    """The App with this ``number``, which ``key`` signs for."""
    jwt = _signed(session, number, key)
    reply = session.fetch("GET", f"{session.endpoints.github}/app", _github_headers(jwt))
    if reply.status in (401, 404) and session.incident(session.github_page) is None:
        raise _refused(reply, key)
    return _app(number, _json(session, reply), lambda: _pages(session, "/app/installations", jwt))


def _app(number: str, said: dict, installations: Callable[[], Iterable[dict]] = tuple) -> App:
    account = _of(said, "owner", dict)
    return App(number, _form(_GITHUB_APP_SLUG_RE, said.get("slug")), _account(account), tuple(
        Installation(str(_of(one, "id", int)), _account(on := _of(one, "account", dict)),
                     _of(one, "permissions", dict, empty=True), one.get("suspended_at") is not None, str(_of(on, "id", int)),
                     one.get("repository_selection") == "all")
        for one in installations()), account.get("type") == "Organization",
        str(_of(account, "id", int)) if account.get("login") else None)


def reach(session, app: App, installation: Installation, key: str) -> Reach:
    """What ``app`` reaches at ``installation``, by a new token for it, as the bots get one for each call."""
    token = _token(session, app, installation, key)
    names = tuple(_form(_REPOSITORY, one.get("full_name")) for one in
                  _pages(session, "/installation/repositories", token, "repositories"))
    user = _json(session, session.fetch("GET", f"{session.endpoints.github}/users/{quote(f'{app.name}[bot]')}",
                                        _github_headers(token)))
    return Reach(_of(user, "id", int), names)


def projects(session, app: App, installation: Installation, key: str) -> tuple[Project, ...]:
    """Every repository that ``app`` reaches at ``installation``, with what a person picks one by."""
    return tuple(Project(
        _of(one, "id", int), _form(_REPOSITORY, one.get("full_name")), _branch(one.get("default_branch")),
        one.get("private") is not False, one.get("archived") is True, _of(one, "size", int, empty=True),
        str(one.get("pushed_at") or ""))
        for one in _pages(session, "/installation/repositories", _token(session, app, installation, key), "repositories"))


def _token(session, app: App, installation: Installation, key: str) -> str:
    jwt = _signed(session, app.number, key)  # anew, since a person can have taken minutes to choose
    reply = session.fetch("POST", f"{session.endpoints.github}/app/installations/{installation.number}/access_tokens",
                          _github_headers(jwt))
    token = _of(_json(session, reply), "token", str)
    session.hold(token)
    return token


def whose(session, name: str) -> tuple[str, str | None]:
    """The account called ``name``, as GitHub writes it, and whether it is a "person" or an "organization", or None where GitHub
    doesn't say. The one question that is asked without a key."""
    if not _ACCOUNT.fullmatch(name):
        raise NotTold("that is no name of an account at GitHub")
    reply = session.fetch("GET", f"{session.endpoints.github}/users/{name}", _github_headers())
    said = reply.json()
    if not isinstance(said, dict) or reply.status not in (200, 404):
        return name, None
    if reply.status == 404:
        raise NotTold(f"GitHub knows no account called {name}")
    return _account(said), {"User": "person", "Organization": "organization"}.get(str(said.get("type")))


def to_make(account: str, *, name: str, what_for: str, needs: dict[str, tuple[str, str, str]], of_an_organization: bool,
            workflows: bool) -> tuple[str, dict]:
    """GitHub's page to make an App of ``account`` on, and what its form is sent: an App for that account alone, which GitHub
    calls nowhere, with these ``needs`` in the form of ``NEEDS`` and nothing else. The person can change the name there. No two
    at GitHub have the same, so this one has something at its end that hardly any other has."""
    permissions = {one: least for one, (_title, least, _why) in needs.items()} | {"metadata": "read"}
    return f"https://github.com/{_settings(account, of_an_organization)}/apps/new", {
        "name": f"{name}-{token_hex(2)}", "url": f"https://github.com/{account}", "description": what_for, "public": False,
        "default_permissions": permissions | ({"workflows": "write"} if workflows else {})}


def take(session, code: str) -> New:
    """The App that a person just confirmed, for the ``code`` that GitHub sent them back with. It gives the key only this once.
    Two more secrets come along, for what no App here does, and go nowhere."""
    session.hold(_form(_CODE, code))
    said = _json(session, session.fetch("POST", f"{session.endpoints.github}/app-manifests/{code}/conversions",
                                        _github_headers()))
    session.hold(*(one for name in ("pem", "client_secret", "webhook_secret") if isinstance(one := said.get(name), str)))
    number, key = str(_of(said, "id", int)), _of(said, "pem", str)
    _public, failed = _openssl(["pkey", "-pubout"], key.encode(), "that key")
    if failed is not None and failed.result == "rejected":  # one that can't be tried just now is kept: there is no second
        raise _odd()
    try:
        return New(number, key, _app(number, said))
    except NotTold:
        return New(number, key)


def _settings(account: str, of_an_organization: bool) -> str:
    return f"organizations/{account}/settings" if of_an_organization else "settings"


def _signed(session, number: str, key: str) -> str:
    jwt, failed = app_jwt(session, number, key, "that file")
    if failed is not None:
        raise NotTold(failed.detail, "The right file is the .pem that GitHub downloads when you press \"Generate a private key\". "
                                     "One that was cut short, or saved with the line ends of Windows, can't be used either"
                      if failed.result == "rejected" else None)
    return jwt


def _refused(reply, key: str) -> NotTold:
    """GitHub's 401 has one text for every cause but the clock, which its answer tells."""
    if minutes := _clock_is_off(reply):
        return NotTold(f"this computer's clock is about {abs(minutes)} min {'ahead of' if minutes > 0 else 'behind'} GitHub's, "
                       "and GitHub takes no signature with such a time", "Set the clock, then try again")
    public, _failed = _openssl(["pkey", "-pubout", "-outform", "DER"], key.encode(), "that file")
    print_ = base64.b64encode(hashlib.sha256(public).digest()).decode()
    return NotKnown(
        "GitHub knows no App with that number and this key",
        "Open the App's page at GitHub. Its App ID is the number at the top, not the Client ID below it. Under \"Private keys\" "
        f"it shows each key that it takes, and the one in your file is SHA256:{print_}. When that isn't there, the file is "
        "another App's, or the key was deleted: generate a new one there")


def _clock_is_off(reply) -> int:
    """By how many minutes this computer's clock is ahead of GitHub's, or less than 0 when it is behind, where that is enough to
    be refused for."""
    try:
        ahead = time.time() - parsedate_to_datetime(reply.headers["date"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return 0
    return 0 if -_BEHIND_S < ahead < _AHEAD_S else round(ahead / 60)


def _json(session, reply) -> dict:
    answer = session.verdict(reply, page=session.github_page)
    if answer is not None:
        raise NotTold(f"GitHub: {answer.detail}")
    said = reply.json()
    if not isinstance(said, dict):
        raise _odd()
    return said


def _pages(session, path: str, token: str, within: str | None = None) -> Iterator[dict]:
    """Every item of a list at GitHub, or of the one that each page has as ``within``."""
    page = 0
    while True:
        page += 1
        reply = session.fetch("GET", f"{session.endpoints.github}{path}?per_page={_PAGE}&page={page}", _github_headers(token))
        if within is not None:
            items: Any = _json(session, reply).get(within)
        elif (answer := session.verdict(reply, page=session.github_page)) is not None:
            raise NotTold(f"GitHub: {answer.detail}")
        else:
            items = reply.json()
        if not isinstance(items, list) or not all(isinstance(one, dict) for one in items):
            raise _odd()
        yield from items
        if len(items) < _PAGE:
            return


def _of(said: dict, name: str, kind: type, empty: bool = False):
    value = said.get(name)
    if not isinstance(value, kind) or isinstance(value, bool) or not (value or empty):
        raise _odd()
    return value


def _form(form: re.Pattern, value: Any) -> str:
    if not isinstance(value, str) or not form.fullmatch(value):
        raise _odd()
    return value


def _branch(value: Any) -> str | None:
    """A name with something in it that nobody sees is none, and hides no other repository."""
    return value if isinstance(value, str) and _BRANCH.fullmatch(value) and value.isprintable() else None


def _account(said: dict) -> str:
    """The name of a person or an organization, or of an enterprise, which has it under another word."""
    return _form(_ACCOUNT, said.get("login") or said.get("slug"))


def _odd() -> NotTold:
    return NotTold("GitHub answered in a form that it doesn't use, so nothing was taken from it")
