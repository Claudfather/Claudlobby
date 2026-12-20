"""The starter team this computer would start, for the workspace before anything is launched.

Two pure reads over the installed package, for the setup door's ``team`` and ``instructions``
(owner_setup.py ``SetupEngine.team``/``instructions``). Both build the website's starter team from
the installed ``project-team`` template, as the computer run's team start does (fleet ``web-app``, a
new git project under ``~/claudfather-projects``), compose in memory and write nothing: no folder,
no file, no cache. Neither reads an approval, so neither needs one. Whether a starter team is shown
at all (nothing launched, nothing configured) is the engine's call; these only describe it.

Today's nine-card typed guide keeps its own source, ``guide_team_source()``: the ``local-project``
template over one project folder.
"""
import hashlib
import json
from pathlib import Path
import re
import threading

from .. import git_projects
from . import team_words

TEMPLATE = "project-team"
FLEET = "web-app"
#: The folder under the home folder that holds every new project's shared repository.
PROJECTS = git_projects.PROJECTS_FOLDER
#: The first team's project name; a taken name moves on to ``first-project-2`` and so on.
DEFAULT_PROJECT = "first-project"
#: The typed guide's project folder (``guide_team_source``), under the home folder.
GUIDE_PROJECT = f"{git_projects.PROJECTS_FOLDER}/first-team"
#: The most the instructions answer may be, measured on its serialized JSON body (exactly what the
#: door sends). Every hop's limit for ``setup-instructions`` (512 KiB) is above it.
INSTRUCTIONS_MAX = 262144
#: The most parts one bot's card shows; the rest are its routines.
MAX_SHOWN = 8
BOT = re.compile(r"[a-z][a-z0-9-]{0,39}")
# One compose at a time, for both reads, so repeated reads cannot pile up work on the computer.
_COMPOSE = threading.Lock()


class StarterRefused(ValueError):
    """Not a starter bot, or an answer over the cap. The code names which; no other detail."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def first_team_source():
    """The one place that names the first team a computer run starts: its template, its fleet and the
    folder (under the home folder) that holds its new project's repository. The computer run's folders,
    this read and the team start all read it."""
    return {"template": TEMPLATE, "fleet": FLEET, "projects": PROJECTS}


def guide_team_source():
    """Today's nine-card typed guide's team: the ``local-project`` template over one project folder
    (under the home folder). Only the guide (``host_owner_setup.run``) and its folders card read it."""
    return {"template": "local-project", "fleet": FLEET, "project": GUIDE_PROJECT}


def folders():
    """(projects folder, Claude profile): where new projects live and the fixed local profile's folder,
    as the browser guide sets them (owner_setup_consent.py ``FixedOwnerProfile``). Neither need exist yet."""
    from ..commands.owner_setup_consent import BROWSER_FAMILY, PROVIDER_PROFILE
    home = Path.home()
    return home / first_team_source()["projects"], home / BROWSER_FAMILY / PROVIDER_PROFILE


def compose(goal, package, project=DEFAULT_PROJECT):
    """The first team's file for ``goal`` over the new project ``project``, exactly as a team start
    writes it. Writes nothing. With no goal (None, the workspace's start) the template's mission is kept
    as it is and the lead's first prompt asks the person what to work on (setup.py ``TEAM_KICKOFF``)."""
    from ..commands.setup import _template_content
    _, account = folders()
    return _template_content(TEMPLATE, FLEET, None, goal, account_directory=str(account),
                             project_new=project, package=package, goal_optional=True)


def _template_mission(package):
    """The template's own mission, without any goal."""
    import yaml
    return yaml.safe_load((package.seeds / f"examples/teams/{TEMPLATE}/fleet.yaml").read_bytes())["fleet"]["mission"]


def written_goal(content, package):
    """The goal exactly as a composed team file carries it, or None when its mission has another shape
    (a team composed with no goal carries the template's mission alone: ``goalless``)."""
    import yaml
    mission = (yaml.safe_load(content) or {}).get("fleet", {}).get("mission")
    prefix, suffix = "Approved goal: ", ". " + _template_mission(package)
    if not isinstance(mission, str) or not mission.startswith(prefix) or not mission.endswith(suffix):
        return None
    return mission[len(prefix):-len(suffix)]


def goalless(content, package):
    """Whether a composed team file carries no goal: its mission is exactly the template's own."""
    import yaml
    return (yaml.safe_load(content) or {}).get("fleet", {}).get("mission") == _template_mission(package)


def _load(root, package, content=None, project=DEFAULT_PROJECT):
    from ..config import load_fleet_snapshot
    from ..paths import Paths

    if content is None:
        content = compose(None, package, project)  # what a start from the workspace writes: no goal
    source = package.seeds / f"examples/teams/{TEMPLATE}/fleet.yaml"
    fleet, _ = load_fleet_snapshot(source, content, None)
    # Production composes with the fleet's own folder under local/; it need not exist, and nothing is made.
    paths = Paths(root=Path(root), package=package, fleet_dir=Path(root) / "local" / FLEET)
    revision = f"{package.source_revision}:{hashlib.sha256(content).hexdigest()}"
    return fleet, paths, revision


def effective_parts(bot, fleet, paths):
    """[(kind, name)] for every part the bot is composed with, in compose order, without repeats."""
    from ..composer import resolve_effective_integrations, resolve_effective_protocols, resolve_effective_skills

    manager = bot.bot_id in fleet.manager_bots()
    groups = (("expertise", bot.expertise), ("skills", resolve_effective_skills(bot, fleet, paths, is_manager=manager)),
              ("guardrails", bot.guardrails), ("protocols", resolve_effective_protocols(bot, fleet, paths, is_manager=manager)),
              ("integrations", resolve_effective_integrations(bot, paths)), ("resources", bot.resources),
              ("principles", bot.principles), ("permissions", bot.permissions), ("lessons", bot.lessons),
              ("post_actions", bot.post_actions))
    seen, out = set(), []
    for kind, names in groups:
        for name in names or ():
            if (kind, name) not in seen:
                seen.add((kind, name)); out.append((kind, name))
    return out


def _rules(bot, paths):
    """(allow, deny) as the bot's settings compose them from its config, expertise and guardrails."""
    from ..composer import _resolve_expertise_permissions, _resolve_guardrail_permissions

    expertise_allow, expertise_deny = _resolve_expertise_permissions(bot, paths)
    guardrail_allow, guardrail_deny = _resolve_guardrail_permissions(bot, paths)
    permissions = bot.tool_permissions
    return ([*(permissions.allow or []), *expertise_allow, *guardrail_allow],
            [*(permissions.deny or []), *expertise_deny, *guardrail_deny])


def holds(rule, fleet, paths, rules=None, mission=None):
    """Whether one rule a team-level line rests on holds for this team (team_words).

    ``rules`` is every bot's ``_rules`` when the caller already has them (``_checker``). ``mission``,
    when given, is the mission a mission rule reads instead of the fleet's: the template's own, so a
    goal in the composed mission never makes a line hold."""
    kind, value = rule
    bots = list(fleet.bots.values())
    if kind == "guardrail":
        return all(value in bot.guardrails for bot in bots)
    if kind == "mission":
        said = " ".join(str((fleet.mission if mission is None else mission) or "").split()).lower()
        return " ".join(value.split()).lower() in said
    rules = rules or [_rules(bot, paths) for bot in bots]
    if kind == "not_denied":
        return not any(rule == value or rule.startswith(value + "(") for _, deny in rules for rule in deny)
    if kind == "allowed":
        return any(rule.startswith(value) for allow, _ in rules for rule in allow)
    raise ValueError(f"unknown rule kind {kind!r}")


def _checker(fleet, paths, mission=None):
    """``holds`` for one read, resolving each bot's permissions once."""
    rules = [_rules(bot, paths) for bot in fleet.bots.values()]
    return lambda rule: holds(rule, fleet, paths, rules, mission)


def body_bytes(answer):
    """The answer exactly as the door serializes it (Starlette's JSONResponse)."""
    return json.dumps(answer, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")).encode("utf-8")


def _shown(parts):
    """The parts the words table shows, by group and then in the table's own order, at most MAX_SHOWN;
    every other part is one of the bot's routines."""
    shown = []
    for kind, name in parts:
        words, group = team_words.part(kind, name)
        if group is not None:
            shown.append({"group": group, "name": name, "line": words})
    return sorted(shown, key=lambda item: team_words.rank(item["group"], item["name"]))[:MAX_SHOWN]


def starter_team(root, package, project=DEFAULT_PROJECT):
    """The answer's ``team``: who the starter team is and what each bot is for, over the new project
    ``project`` (the name a start would use). Reads only."""
    with _COMPOSE:
        return _team(root, package, project=project)


def composed_team(root, package, content):
    """The ``team`` answer's shape for exact team-file bytes (a team start's card). Reads only."""
    with _COMPOSE:
        return _team(root, package, content)


def _team(root, package, content=None, project=DEFAULT_PROJECT):
    fleet, paths, revision = _load(root, package, content, project)
    check, managers = _checker(fleet, paths, _template_mission(package)), fleet.manager_bots()
    manager = next((bot for bot in fleet.bots if bot in managers), None)
    members = []
    # Managers first; sorted() keeps the fleet's own order otherwise.
    for bot in sorted(fleet.bots.values(), key=lambda bot: bot.bot_id not in managers):
        title, line = team_words.role(bot.bot_id, check)
        parts = effective_parts(bot, fleet, paths)
        shown = _shown(parts)
        members.append({"id": bot.bot_id, "title": title, "line": line,
                        "reports_to": None if bot.bot_id in managers else bot.reports_to or manager,
                        "model": team_words.model_words(bot.model), "shown": shown, "routines": len(parts) - len(shown)})
    return {"state": "not_started", "template": TEMPLATE, "revision": revision, "owner": "You",
            "can": [line for line, rules in team_words.CAN if all(map(check, rules))],
            "asks_first": [line for line, rules in team_words.ASKS_FIRST if all(map(check, rules))],
            "members": members}


def _plain_home(text):
    """The owner's home folder written as ``~``: plainer to read, and it keeps the account name off the page."""
    home = Path.home()
    if len(home.parts) < 2:
        return text
    return re.sub(re.escape(str(home)) + r"(?=/|$|[^\w.-])", "~", text, flags=re.M)


def starter_instructions(root, package, bot, project=DEFAULT_PROJECT):
    """One starter bot's composed instructions, as this computer would compose them today over the
    new project ``project``. Reads only."""
    from ..composer import compose_claude_md

    if not isinstance(bot, str) or not BOT.fullmatch(bot):
        raise StarterRefused("starter_bot_unknown")
    with _COMPOSE:
        fleet, paths, revision = _load(root, package, project=project)
        if bot not in fleet.bots:
            raise StarterRefused("starter_bot_unknown")
        answer = {"version": 1, "bot": bot, "revision": revision, "text": _plain_home(compose_claude_md(fleet.bots[bot], fleet, paths))}
    if len(body_bytes(answer)) > INSTRUCTIONS_MAX:
        return {"version": 1, "bot": bot, "revision": revision, "too_long": True}
    return answer
