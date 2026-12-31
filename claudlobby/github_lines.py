"""The ``github`` line that says what a bot has today (#3402).

By its older settings a bot's ``gh`` and ``git`` sign in as the team's App or as this computer does. An update writes that
down on the bot, in the one line that names a login. This is which line: ``connector_lists`` puts it into the text, and
``connector_conversion`` says when, and leaves out a bot that would get anything else with it.

A bot with a GitHub server, with the connector ``github-app``, or with another login for some owners gets no line here and
is read as before. So does one whose ``gh`` has a saved token that its ``git`` may not have, one of which nobody can tell the
login, and one with a token in a Claude settings file: Claude gives that to each of the bot's commands, and a token that a
command brings itself counts before the line's login.
"""

from __future__ import annotations

import json

import yaml

from .connector_changes import _settings_files
from .git_update import _named
from .github_login import APP, GH_VARIABLES, named
from .key_listing import on_github

#: The two after ``GH_VARIABLES`` are for a GitHub of a company's own.
_TOKENS = (*GH_VARIABLES, "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
_BY_HAND = ". To name its login all the same, write its `github` line yourself and run claudlobby config apply"


def lines_for(context) -> tuple[dict[str, dict], dict[str, str]]:
    """What the line of each bot of the team says, and why another bot has to stay as it is, in words.

    One that signs in as the App and lacks one of its three values would lose GitHub with a line. The older settings take
    such a value from the App that was set up last on this computer, whichever that is, and a line never does."""
    lines, left, fleet = {}, {}, context.fleet.name
    for bot, (today, lacks, untold) in on_github(context).items():
        settings = context.fleet.bots[bot]
        if named(settings) is not None or today.git.apart or any(
                entry.name == "github-app" or entry.name == "github" and entry.server for entry in settings.connectors):
            continue
        if untold := _in_claudes_settings(context, settings) or untold and untold + _BY_HAND:
            left[bot] = untold
            continue
        login = today.git.usual
        if login == APP and lacks:
            left[bot] = (f"it has no {_named(lacks)} of its own. claudlobby --fleet {fleet} connector link github --existing "
                         "saves what is missing, and the next update looks again")
            continue
        guide = {} if any(entry.name == "github" for entry in settings.connectors) else {"guide": False}
        if today.gh.usual != login:  # that is a saved token, and nobody can tell whether git asks gh for it
            left[bot] = (f"its `gh` signs in with {today.gh.usual.key} and its `git` "
                         + ("as the team's App" if login == APP else "with what this computer has for it")
                         + ", and a line names one login for both"
                         + to_choose({"login": "app" if login == APP else {"key": today.gh.usual.key}} | guide))
            continue
        lines[bot] = {"login": login.kind} | guide
    return lines, left


def to_choose(line: dict) -> str:
    """How a person gives a bot the ``line`` that an update doesn't."""
    said = yaml.safe_dump(line, default_flow_style=True, sort_keys=False, width=1000).strip()
    return f". To choose that all the same, put `github: {said}` into its `connectors:` and run claudlobby config apply"


def _in_claudes_settings(context, bot) -> str | None:
    """The Claude settings file that gives ``bot`` a token for ``gh``, or that nobody can read, in words. Such a token counts
    before a line too, so what helps for one is to take it out."""
    for path in _settings_files(bot, context.fleet, context.paths):
        try:
            found = json.loads(path.read_bytes().strip() or "{}")
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return (f"{path} can't be read, and it can give the bot a {GH_VARIABLES[0]}. Once it can be read, the next update "
                    "looks again")
        given = found.get("env") if isinstance(found, dict) else None
        if name := next((one for one in _TOKENS if isinstance(given, dict) and given.get(one)), None):
            return f"{path} gives it a {name}, which `gh` takes before any other login" + (
                ", a line's too. Once it is taken out there, `gh` signs in with what else the bot has, and the next update looks "
                "again" if name in GH_VARIABLES else
                " at the GitHub of a company's own" + _BY_HAND)
    return None
