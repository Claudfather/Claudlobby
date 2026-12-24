"""Stands in for ``claudlobby/team_from_choices.py`` until it is there: the same call and the same answer.

The choices are read and named by the real ``team_choices``. The team file is the ready-made ``project-team`` with
the person's names, mission and greeting, or its lead alone for one bot; the bots chosen are only on the card.
"""

from __future__ import annotations

from dataclasses import dataclass
import sys
from types import ModuleType

import yaml

from claudlobby.commands.setup import _template_content, kickoff
from claudlobby.team_choices import Choices, Names, Place, names, read

PLACES = {"lead": Place("lead", "lead"), "builder": Place("engineer", "builder"), "checker": Place("reviewer", "checker"),
          "adviser": Place("adviser", "adviser"), "own": Place("adviser", "helper", own_job=True)}


@dataclass(frozen=True)
class Made:
    choices: Choices
    names: Names
    content: bytes
    card: dict


def make(value, package, *, account_directory, projects_directory, taken_teams, taken_projects):
    choices = read(value, PLACES)
    named = names(choices, PLACES, {}, taken_teams=taken_teams, taken_projects=taken_projects)
    document = yaml.safe_load(_template_content("project-team", named.team, None, None, goal_optional=True, package=package,
                                                account_directory=str(account_directory), project_new=named.project or "none"))
    team = document["fleet"]
    lead, alone = next(bot for bot in choices.bots if bot.mark == choices.lead), len(choices.bots) == 1
    team["display_name"] = choices.name
    if choices.mission:
        team["mission"] = choices.mission
    leads = team["bots"][team["manager"]]
    leads["display_name"], leads["startup_prompt"] = lead.name, kickoff(choices.name, lead.name, choices.mission, alone)
    if alone:
        team["bots"] = {team["manager"]: leads}
    if named.project is None:
        team["defaults"].pop("projects")
    card = {"team": {"name": named.team, "shown": choices.name}, "mission": choices.mission or None,
            "lead": {"name": named.bots[lead.mark], "may": ["Hands out the work and talks to you."]},
            "bots": [{"name": named.bots[bot.mark], "shown": bot.name, "from": bot.place, "job": bot.job or "Its job in one line.",
                      "own_job": bool(bot.job), "model": bot.model, "voice": bot.voice,
                      "does": {"engineer": "changes", "reviewer": "checks"}.get(PLACES[bot.place].role, "looks")}
                     for bot in choices.bots],
            "project": named.project, "can": ["Run commands on this computer under your account."],
            "asks_first": ["adding work to your project"], "connected": "No inbox, calendar, shop or account is connected for them.",
            "nobody_checks": not any(PLACES[bot.place].role == "reviewer" for bot in choices.bots),
            "nobody_changes": not any(PLACES[bot.place].role == "engineer" for bot in choices.bots), "gaps": []}
    return Made(choices, named, yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode(), card)


def installed(monkeypatch):
    """The module in its place, unless the real one is there."""
    name = "claudlobby.team_from_choices"
    module = ModuleType(name)
    module.make = make
    monkeypatch.setitem(sys.modules, name, module)
    return module
