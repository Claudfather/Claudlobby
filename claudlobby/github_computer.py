"""GitHub linked to this computer itself, not to a team (#3403): by a GitHub App that no bot works as. So a person sees which of
their projects at GitHub it reaches, also before there is a team. ``commands/host_github.py`` has the words.

One file for each account at GitHub, ``state/keys/.github/<the account's own number>.key``, holds the App's number and its key.
It is written whole or not at all, so half a link is never there, and the account's next App takes its place. No bot is given
any of it.

What the App reaches is asked at GitHub each time (``look``) and kept nowhere.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
import json
from pathlib import Path
import re

from .dotenv import KEY_FILES, _write_config, key_file_copy, private_folder, refuse_unsafe_destination

_OWN = ".github"  # no team's folder begins with a dot
FOLDER = f"{KEY_FILES}/{_OWN}"
_FILE = re.compile(r"([1-9][0-9]*)\.key")
#: What this computer needs of the App, in the form of ``github_app.NEEDS``.
NEEDS = {"contents": ("Contents", "write", "to fetch a project and to bring work back to it")}
_LINK_AGAIN = "link it again with `claudlobby host github link`"
#: How many projects one answer has at most, and how long it may be as JSON: the website takes 32 KiB of this computer at once.
MOST, _LONGEST = 100, 30 * 1024


@dataclass(frozen=True)
class Link:
    """The App with this ``number`` and ``key``, for one ``account``, by its number and its name when it was linked."""

    account_id: str
    account: str
    number: str
    key: str = field(repr=False)


@dataclass(frozen=True)
class Stand:
    """How the link of one account stands now. ``state`` is one of these:

    - ``linked``: the App reaches these ``projects``, or all that the account has and will have;
    - ``waits``: for the person to do something at GitHub, which is to choose projects (it reaches none), or to end a
      suspension;
    - ``not_told``: GitHub refused or didn't answer, or what is saved can't be read. ``why`` and ``hint`` have the words.
    """

    account_id: str
    account: str | None
    state: str
    suspended: bool = False
    why: str | None = None
    hint: str | None = None
    page: str | None = None  # where its projects are chosen at GitHub
    all_projects: bool = False  # of the account, later ones too
    lacks: tuple[str, ...] = ()
    projects: tuple = field(default=(), repr=False)


def deny_rules(root) -> tuple[str, ...]:
    """The rules about the folder in the settings of every bot, whether or not it is there (``composer.compose_settings_local``).
    With two slashes, as the rules beside them."""
    folder = Path(root) / FOLDER
    return f"Read(/{folder}/**)", f"Edit(/{folder}/**)", f"Bash(*{FOLDER}*)"


def place(root, account_id: str) -> Path:
    return Path(root) / FOLDER / f"{account_id}.key"


def save(root, link: Link) -> None:
    """Link the account to this App, in place of the one it had. An error means that nothing was saved."""
    private_folder(Path(root), _OWN)
    path = place(root, link.account_id)
    refuse_unsafe_destination(path)
    # The key line by line, as in a key file of its own, so that whoever searches files for a word finds a line and not a whole key.
    content = {"account": link.account, "app": link.number, "key": link.key.split("\n")}
    _write_config(path, f"{json.dumps(content, indent=1)}\n".encode(), replace=True, prefix=key_file_copy("github"))
    with suppress(OSError):  # it is saved, whatever comes of this
        for cut_off in path.parent.glob(f"{key_file_copy('github')}*"):  # by a save before this one
            cut_off.unlink(missing_ok=True)


def saved(root) -> dict[str, Link | None]:
    """The link of each account by the account's number, or None for one that can't be read."""
    folder = Path(root) / FOLDER
    try:
        found = sorted((file for path in folder.iterdir() if (file := _FILE.fullmatch(path.name))), key=lambda file: int(file[1]))
    except FileNotFoundError:
        return {}
    return {file[1]: _read(folder / file[0], file[1]) for file in found}


def _read(path: Path, account_id: str) -> Link | None:
    from .connector_changes import read_file
    from .github_app import _ACCOUNT

    try:
        said = json.loads(read_file(path))
        link = Link(account_id, said["account"], said["app"], "\n".join(said["key"]))
        whole = (_ACCOUNT.fullmatch(link.account) and re.fullmatch("[1-9][0-9]*", link.number) and link.key.strip()
                 and isinstance(said["key"], list))
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return None
    return link if whole else None


def session():
    """What asks GitHub, once for each command."""
    from .key_checks import Endpoints, _Session

    return _Session(Endpoints(), None)


def look(session, account_id: str, link: Link | None) -> Stand:
    """Ask GitHub how this account's link stands."""
    from .github_app import NotTold, look_up

    if link is None:
        return Stand(account_id, None, "not_told", why="what is saved for it on this computer can't be read", hint=_LINK_AGAIN)
    try:
        return stand(session, look_up(session, link.number, link.key), link)
    except NotTold as exc:
        return not_told(link, exc)


def not_told(link: Link, exc) -> Stand:
    """The same after a ``NotTold``. An App or a key that was deleted at GitHub comes to life by no new try."""
    from .github_app import NotKnown

    if isinstance(exc, NotKnown):
        return Stand(link.account_id, link.account, "not_told", hint=_LINK_AGAIN,
                     why="GitHub doesn't know this link any more: the App or its key was deleted there")
    return Stand(link.account_id, link.account, "not_told", why=str(exc), hint=exc.hint)


def stand(session, app, link: Link) -> Stand:
    """The same for an ``app`` that GitHub was just asked about. What it doesn't tell raises ``NotTold``."""
    from .github_app import projects

    there = next((one for one in app.installations if one.account_id == link.account_id), None)
    if there is None or there.suspended:
        return Stand(link.account_id, there.account if there else link.account, "waits", suspended=there is not None,
                     page=app.install_page)
    found = projects(session, app, there, link.key)
    # Without a project it waits for the person to choose some, and a screen that reads `--json` has to see that too.
    return Stand(link.account_id, there.account, "linked" if there.all or found else "waits", page=app.install_page,
                 all_projects=there.all, lacks=tuple(there.lacking(NEEDS)), projects=found)


def told(stands: list[Stand], word: str = "") -> dict:
    """What `--json` says: each account, and of their projects those that have ``word`` in their name, the ones that somebody
    last pushed to first. ``total`` counts them all, also those that one answer has no room for."""
    found = sorted((one for its in stands for one in its.projects if word.casefold() in one.name.casefold()),
                   key=lambda one: one.pushed, reverse=True)
    data = {
        "accounts": [{"id": int(one.account_id), "name": one.account, "state": one.state, "suspended": one.suspended,
                      "why": one.why, "hint": one.hint, "page": one.page, "all_projects": one.all_projects,
                      "lacks": [*one.lacks], "projects": len(one.projects)} for one in stands],
        "projects": [{"id": one.number, "name": one.name, "main_branch": one.main_branch, "private": one.private,
                      "archived": one.archived, "size_kb": one.size_kb} for one in found[:MOST]],
        "total": len(found)}
    while data["projects"] and len(json.dumps(data)) > _LONGEST:
        data["projects"].pop()
    return data
