"""The team file for what a person chose, and what the card says about it.

``make`` reads the installed package and nothing else, and writes nothing. The same input gives the same bytes and
the same card. The file is built from the bots, not by editing a ready-made one: each bot is looked up by its mark,
gets the job file of its place and the permissions of its role, and then the lead is set. So a ready-made team, a
changed one and a team put together bot by bot all go the same way, and an untouched ready-made team comes out as it
is shipped (``tests/test_team_from_choices.py``). The card is made from the finished file, never from the choices.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

import yaml

from .commands.setup import OPENING_RULE, _template_content, kickoff
from .composer import WORKER_SUDO_DENY
from .plane import starter_team, team_words
from .team_choices import Bot, Choices, Names, Place, names, read

SHARED, SPECIALISTS = "project-team", "specialist-team"
WEBSITE, CHIEF = "project-team", "chief-of-staff"
CHIEF_JOB, OWN_JOB, PLANNER = "job-chief-of-staff", "job-own", "job-planner"
#: The ready-made teams, with the name one gets here when the typed one gives none.
TEAMS = {"chief-of-staff": "chief-of-staff", "product-engineering": "product-engineering", "online-store": "online-store",
         "platform-upkeep": "platform-upkeep", "data-platform": "data-platform", "project-team": "website"}
#: Which job each request belongs to, in the teams that have such a file. Whoever leads the team has it.
ROUTING = {"online-store": "job-store-lead", "platform-upkeep": "job-upkeep-lead", "data-platform": "job-data-lead"}
#: The website team's own bots have no job file: their job is all of the work. On a team with other jobs they get one.
WEBSITE_JOBS = {"engineer": "job-builder", "reviewer": "job-reviewer"}
LEAD_MISSION = "Take the owner's requests, hand out the work, and bring back the calls that need them."
#: What a bot that was made to lead does when another one leads, or when it is alone.
PLANNER_MISSION = "Take a request apart, and say what comes first and what could go wrong."
CARE_MISSION = "Draft the answers to customers for the owner to send."

#: The bots a person adds one by one: the bot of a ready-made team that has the same job, and its usual name here.
CAST = {"cast.ivo": ("product-engineering.builder", "builder"), "cast.rhea": ("product-engineering.reviewer", "checker"),
        "cast.sol": ("product-engineering.designer", "designer"), "cast.jo": ("data-platform.analyst", "analyst"),
        "cast.remy": ("online-store.ads", "ad-tester"), "cast.max": ("chief-of-staff.chief-of-staff", "chief-of-staff"),
        "cast.dee": ("product-engineering.lead", "lead"), "cast.oz": ("platform-upkeep.monitor", "lookout"),
        "cast.milo": ("data-platform.docs-scribe", "record-keeper")}

#: After "Nobody here": the work a team made from a ready-made one has no bot for.
WITHOUT = {
    "job-builder": "builds features or fixes faults", "job-senior-engineer": "is made for the hard engineering parts",
    "job-data-engineer": "looks after how data is stored", "job-growth": "drafts launch notes and posts",
    "job-designer": "checks how pages look", "job-metrics": "keeps the definition of each number",
    "job-analyst": "answers questions about your data", "job-pipelines": "builds the steps that bring data in",
    "job-record-keeper": "keeps the project's notes true", "job-lookout": "sorts alerts and logs",
    "job-seo": "helps people find your pages in a search", "job-content": "drafts posts and email campaigns",
    "job-writer": "writes pages, emails and posts", "job-site-copy": "writes product pages", "job-ads": "plans ad tests", "job-customer-care": "drafts answers to customers",
    "job-chief-of-staff": "plans your day", "job-evidence-reviewer": "runs the work to check each claim",
    "job-model-reviewer": "checks whether the numbers in a change are right",
    "job-warehouse-reviewer": "checks what a change costs to run", "job-reviewer": "tries to break each change",
    "job-upkeep-reviewer": "checks that the notes still match a fix"}
#: A job whose work another one does too.
ALSO = {"job-builder": {"job-senior-engineer"}, "job-content": {"job-writer"}, "job-site-copy": {"job-writer"},
        "job-growth": {"job-writer"}}


@dataclass(frozen=True)
class Seat:
    """A bot a team can be made of: its place in the choices, its own job file and its mission."""
    place: Place
    job: str | None
    mission: str


@dataclass(frozen=True)
class Made:
    choices: Choices
    names: Names
    #: The team file, exactly.
    content: bytes
    #: Plain JSON, from the finished file.
    card: dict


def _shipped(package) -> dict[str, dict]:
    return {team: yaml.safe_load((package.seeds / f"examples/teams/{team}/fleet.yaml").read_bytes())["fleet"] for team in TEAMS}


def _seats(shipped: Mapping[str, dict]) -> dict[str, Seat]:
    """Every bot a person can choose, by its mark."""
    seats = {}
    for team, body in shipped.items():
        for name, bot in body["bots"].items():
            job = next((it for it in bot["expertise"] if it.startswith("job-") and it != ROUTING.get(team)), None)
            role, mission = bot.get("role", "lead"), bot["mission"]
            if team == CHIEF:
                role, job = "adviser", CHIEF_JOB
            elif role == "lead":
                job = job or PLANNER
            elif team == WEBSITE:
                job = WEBSITE_JOBS[name]
            seats[f"{team}.{name}"] = Seat(Place(role, name), job, mission)
    for mark, (same, usual) in CAST.items():
        seat = seats[same]
        seats[mark] = Seat(Place(seat.place.role, usual), seat.job, seat.mission)
    seats["cast.kay"] = Seat(Place("adviser", "customer-care"), "job-customer-care", CARE_MISSION)
    seats["cast.cara"] = Seat(Place("engineer", "writer"), "job-writer", "Write pages, emails and posts, as drafts.")
    seats["cast.nova"] = Seat(Place("adviser", "helper", own_job=True), OWN_JOB, "")
    return seats


def _lead(choices: Choices) -> Bot:
    return next(bot for bot in choices.bots if bot.mark == choices.lead)


def _mission(bot: Bot, seat: Seat, leads: bool) -> str:
    if seat.place.own_job:
        return bot.job
    if seat.place.role == "lead" and not leads:
        return CARE_MISSION if seat.job == "job-customer-care" else PLANNER_MISSION
    return LEAD_MISSION if leads and seat.place.role != "lead" else seat.mission


def _entry(shape: dict, bot: Bot, expertise: list[str], mission: str) -> dict:
    """One bot of the file: the rules and permissions of its role, and what the person chose."""
    entry = {**deepcopy(shape), "display_name": bot.name, "made_from": bot.place, "expertise": expertise,
             "model": bot.model, "mission": mission}
    if bot.voice is not None:
        entry["voice"] = f"voices/{bot.voice}.md"
    return entry


def _team_bots(shipped: Mapping[str, dict], choices: Choices, named: Names, seats: Mapping[str, Seat]) -> dict:
    """Two bots or more. The website team's three bots show what each role may do."""
    lead_shape, engineer, reviewer = (shipped[WEBSITE]["bots"][name] for name in ("lead", "engineer", "reviewer"))
    shapes = {"engineer": engineer, "reviewer": reviewer, "adviser": {**reviewer, "role": "adviser"}}
    website = _lead(choices).place == f"{WEBSITE}.lead" and (
        sorted(bot.place for bot in choices.bots) == sorted(f"{WEBSITE}.{name}" for name in shipped[WEBSITE]["bots"]))
    others = [named.bots[bot.mark] for bot in choices.bots if bot.mark != choices.lead]
    bots = {}
    for bot in choices.bots:
        seat, leads = seats[bot.place], bot.mark == choices.lead
        role = "adviser" if seat.place.role == "lead" else seat.place.role
        jobs = [seat.job]
        if leads:
            jobs = [job for job in (seat.job if seat.job != PLANNER else None, ROUTING.get(choices.made_from)) if job]
        entry = _entry(lead_shape if leads else shapes[role], bot, [SHARED] if website else [SHARED, SPECIALISTS, *jobs],
                       _mission(bot, seat, leads))
        if leads:
            entry["manages"] = others
            if not website:  # with several jobs, only the engineers change files
                entry["tool_permissions"] = {"deny": ["Edit(./projects/**)"]}
        else:
            entry["reports_to"] = named.bots[choices.lead]
        bots[named.bots[bot.mark]] = entry
    return bots


def _alone(body: dict, choices: Choices, named: Names, seats: Mapping[str, Seat], project_team: dict) -> dict:
    """One bot. ``body`` is the chief of staff's file: no timers, and no tool that writes files. Its defaults
    get the project here, for a bot that changes one."""
    bot, = choices.bots
    seat, (shape,) = seats[bot.place], body["bots"].values()
    if seat.job == CHIEF_JOB:
        return {named.bots[bot.mark]: _entry(shape, bot, shape["expertise"], seat.mission)}
    expertise = ["solo-team", seat.job]
    if named.project is not None:
        expertise.insert(1, "solo-project")
        engineer, defaults = project_team["bots"]["engineer"]["tool_permissions"], project_team["defaults"]
        body["defaults"]["guardrails"] = defaults["guardrails"]
        body["defaults"]["tool_permissions"]["allow"] = defaults["tool_permissions"]["allow"]
        body["defaults"]["projects"] = [{"name": named.project, "merge": "ask"}]
        reader = project_team["bots"]["reviewer"]["tool_permissions"]["deny"]
        shape = {**shape, "tool_permissions": {"allow": engineer["allow"], "deny": [
            rule for rule in shape["tool_permissions"]["deny"] if rule not in reader]}}
    # A manager may raise its own privileges, and a bot alone is one. This one does the work, so it may not.
    rules = shape["tool_permissions"]
    shape = {**shape, "tool_permissions": {**rules, "deny": [*rules["deny"], *WORKER_SUDO_DENY]}}
    return {named.bots[bot.mark]: _entry(shape, bot, expertise, _mission(bot, seat, False))}


def _file(choices: Choices, named: Names, seats: Mapping[str, Seat], shipped: Mapping[str, dict], package,
          account_directory: Path, projects_directory: Path) -> bytes:
    alone, lead = len(choices.bots) == 1, named.bots[choices.lead]
    # The chief of staff's file takes no start without a goal: this one goes again below.
    template, goal, more = (CHIEF, "None.", {}) if alone else (WEBSITE, None, {"goal_optional": True, "project_new": named.project})
    document = yaml.safe_load(_template_content(template, named.team, None, goal, package=package,
                                                account_directory=str(account_directory), **more))
    body = document["fleet"]
    body.pop("mission", None)
    body["display_name"] = choices.name
    if choices.mission:
        body["mission"] = choices.mission
    body["bots"] = (_alone(body, choices, named, seats, shipped[WEBSITE]) if alone
                    else _team_bots(shipped, choices, named, seats))
    for project in body["defaults"].get("projects", ()):
        project["origin"] = {"local": str(projects_directory / f"{named.project}.git")}
    group, = shipped[choices.made_from]["teams"] if choices.made_from in shipped else ("team",)
    body["manager"], body["teams"] = lead, {group: {"manager": lead, "workers": [name for name in body["bots"] if name != lead]}}
    leads = body["bots"][lead]
    leads["startup_prompt"] += " " + kickoff(choices.name, leads["display_name"], choices.mission, alone)
    allowed = leads["tool_permissions"]
    allowed["allow"] = [*allowed.get("allow", ()), OPENING_RULE]
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode("utf-8")


def _job_line(bot, seat: Seat, hands_out: bool, check) -> str:
    """What the bot does, in the words of its job file. A lead changes and checks nothing, whatever it was made for."""
    job = next((it for it in bot.expertise if it == CHIEF or it.startswith("job-") and it not in ROUTING.values()), None)
    if job is None or hands_out and seat.place.role in ("engineer", "reviewer"):
        return team_words.role("lead" if hands_out else bot.role, check)[1]
    return team_words.part("expertise", job)[0]


def _gaps(choices: Choices, shipped: Mapping[str, dict], seats: Mapping[str, Seat], missing_roles: set[str],
          only_notes: bool) -> list[str]:
    """What nobody on this team does, because of who leads or who was taken off. ``only_notes``: the bots that change
    files change nothing but notes."""
    lead = _lead(choices)
    if len(choices.bots) == 1:
        return ["Nobody to lead yet."] if seats[lead.place].place.role == "lead" else []
    here = {seats[bot.place].job for bot in choices.bots if bot is not lead}
    if seats[lead.place].place.role not in ("engineer", "reviewer"):  # advice and drafts stay with a bot that leads
        here.add(seats[lead.place].job)
    wanted = [seats[f"{choices.made_from}.{name}"] for name in shipped.get(choices.made_from, {"bots": ()})["bots"]]
    wanted.append(seats[lead.place])
    lines = [f"Nobody here {WITHOUT[seat.job]}." for seat in wanted
             if seat.place.role not in missing_roles and seat.job in WITHOUT and not here & {seat.job, *ALSO.get(seat.job, ())}]
    if only_notes:
        lines.insert(0, f"Nobody here {WITHOUT['job-builder']}.")
    return list(dict.fromkeys(lines))


def _card(choices: Choices, named: Names, content: bytes, package, shipped, seats) -> dict:
    from .config import load_fleet_snapshot
    from .paths import Paths

    fleet, _ = load_fleet_snapshot(package.seeds / f"examples/teams/{WEBSITE}/fleet.yaml", content, None)
    root = package.installation.data_root  # nothing is read there: the team has no folder yet
    paths = Paths(root=root, fleet_dir=root / "local" / named.team, package=package)
    rules = {name: starter_team._rules(bot, paths) for name, bot in fleet.bots.items()}
    lead, alone = fleet.bots[fleet.manager], len(choices.bots) == 1

    def check(rule):
        return starter_team.holds(rule, fleet, paths, list(rules.values()))

    def does(name, bot):
        if any(rule.startswith("Edit(./projects/") for rule in rules[name][0]):
            return "notes" if "job-record-keeper" in bot.expertise else "changes"
        return "checks" if bot.role == "reviewer" else "looks"

    bots = [{"name": name, "shown": bot.display_name, "from": bot.made_from,
             "job": bot.mission if OWN_JOB in bot.expertise else _job_line(bot, seats[bot.made_from], bot is lead and not alone, check),
             "own_job": OWN_JOB in bot.expertise, "model": bot.model,
             "voice": Path(bot.voice).stem if bot.voice else None, "does": does(name, bot)}
            for name, bot in fleet.bots.items()]
    members = [bot for bot in bots if bot["name"] != fleet.manager]
    changes = any(bot["does"] in ("changes", "notes") for bot in bots)
    made = {bot["does"] for bot in (bots if alone else members)} & {"changes", "notes"}
    checked = any(bot["does"] == "checks" for bot in members)
    allow, _ = rules[fleet.manager]
    told = starter_team._told(lead, paths)
    may = ["Takes your requests and does the work itself." if alone else "Hands out the work and talks to you."]
    if changes and "Bash(claudlobby --json project merge *)" in allow:
        may.append("Asks for your OK before a change goes into the project.")
    if "you never edit or commit in the project yourself" in told:
        may.append("Is told to change no files in the project.")
    if yaml.safe_load(content)["fleet"]["defaults"]["jobs"]["manager-checkin"]["enroll"]:
        may.append("Looks after open work from time to time, without being asked.")
    if "nothing you have can send, book, pay, buy, cancel or delete for them." in told:
        may.append("Is told to send, book, pay, buy and delete nothing itself.")
    held = _holding(team_words.CAN, check)
    can = ["Run commands on this computer under your account."]
    if "Look things up on the web." in held:
        can.append("Look things up on the web.")
    if changes:
        can.append("Change files in its own copy of the project, on branches of its own." if alone
                   else "Change files in their own copies of the project, on branches of their own.")
        if "Install what the project needs, and run its tests and build." in held:
            can.append("Install what the project needs, and run its tests and build.")
    if not alone:
        can.append("Write to each other and hand work on.")
    can.append("Send you one first message, asking what to do first.")
    missing = ({"engineer"} if not made else set()) | ({"reviewer"} if not checked else set())
    asks = _holding((*team_words.ASKS_FIRST, *team_words.ASKS_FIRST_ALONE), check)
    return {"team": {"name": named.team, "shown": fleet.display_name}, "mission": fleet.mission or None,
            "lead": {"name": fleet.manager, "may": may}, "bots": bots, "project": named.project, "can": can,
            "asks_first": [line for line in asks if changes or line != "adding work to your project"],
            "connected": f"No inbox, calendar, shop or account is connected for {'it' if alone else 'them'}.",
            "nobody_checks": not checked, "nobody_changes": not made,
            "gaps": _gaps(choices, shipped, seats, missing, made == {"notes"})}


def _holding(lines, check) -> list[str]:
    """The lines whose rules all hold, each once."""
    return list(dict.fromkeys(line for line, rules in lines if all(map(check, rules))))


def make(value, package, *, account_directory: Path, projects_directory: Path, taken_teams: Iterable[str],
         taken_projects: Iterable[str]) -> Made:
    """The choices as the JSON held them, made into a team. Raises ``ChoicesRefused`` for what the person or the page
    can change; a broken package raises its own error."""
    shipped = _shipped(package)
    seats = _seats(shipped)
    places = {mark: seat.place for mark, seat in seats.items()}
    choices = read(value, places)
    named = names(choices, places, TEAMS, taken_teams=taken_teams, taken_projects=taken_projects)
    content = _file(choices, named, seats, shipped, package, Path(account_directory), Path(projects_directory))
    return Made(choices, named, content, _card(choices, named, content, package, shipped, seats))
