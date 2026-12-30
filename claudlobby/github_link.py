"""Link a GitHub App that exists to a team: its number, its installation and a copy of its key, saved in one step (#3403).

One more change on the operation in ``connector_changes``. The names are these three and nothing that a person types, so they
can be saved before any bot of the team uses them. ``github_app`` asks GitHub, and the words are in
``commands/connector_link.py``.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import NamedTuple

from . import github_login
from .connector_changes import KeyChanges, _plain_path, _plainly, _set_change, read_for
from .credentials import needed_by_the_app

NUMBER, INSTALLATION, KEY = "GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY_PATH"


class Saved(NamedTuple):
    """What the team's own file has of an App. None for what it lacks, or what can't be told from its text."""

    number: str | None
    installation: str | None
    key: str | None


def begin_link(*, root: Path, fleet: str | None, bot: None = None) -> KeyChanges:
    """What linking an App to the team would touch. Changes nothing. There is no ``bot``: an App is a team's."""
    needs = needed_by_the_app()
    reading = read_for(root=root, fleet=fleet, names=[need.name for need in needs], bot=bot)
    return KeyChanges([_set_change(reading, need.name, need=need) for need in needs], reading)


def saved(changes: KeyChanges) -> Saved:
    lines = {one.name: one.lines[-1] for one in changes.keys if one.lines}
    return Saved(*((tell(lines[name]) or None) if name in lines else None
                   for name, tell in ((NUMBER, _plainly), (INSTALLATION, _plainly), (KEY, _plain_path))))


class User(NamedTuple):
    """The App that a bot signs in as: its name and the number of its bot account by the settings, and its own number by the
    keys that the bot had before."""

    name: str | None
    account: int | None
    number: str | None


def users(changes: KeyChanges) -> dict[str, User]:
    """The bots of the team that sign in as an App by their settings."""
    found = {}
    for name, bot in sorted(changes.context.fleet.bots.items()):
        if github_login.uses_app(bot):
            app, had = bot.github_app, changes.before(name, NUMBER)
            found[name] = User(app and app.slug, app and app.bot_user_id, had)
    return found


def _named(fleet) -> list[str]:
    """The repositories at GitHub that the team's projects name."""
    return sorted({repo for project in fleet.projects.values() for repo in (
        *project.repos, *([project.git.github] if project.git and project.git.github else [])) if repo.count("/") == 1})


def not_reached(fleet, repositories) -> list[str]:
    """Those that aren't among ``repositories``."""
    has = {one.lower() for one in repositories}
    return [repo for repo in _named(fleet) if repo.lower() not in has]


def of_others(fleet, account: str) -> list[str]:
    """Those that don't belong to ``account``, so that no App of it can reach them."""
    return [repo for repo in _named(fleet) if repo.partition("/")[0].lower() != account.lower()]


def owners(fleet) -> list[str]:
    """The accounts that they belong to, the one with the most of them first."""
    names = {repo.partition("/")[0].lower(): repo.partition("/")[0] for repo in _named(fleet)}
    return [names[one] for one, _times in Counter(repo.partition("/")[0].lower() for repo in _named(fleet)).most_common()]
