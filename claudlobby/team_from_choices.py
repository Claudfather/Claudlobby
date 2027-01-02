"""The team file for what a person chose, and what the card says about it.

``make`` reads the installed package and nothing else, and writes nothing. The same input gives the same bytes and
the same card. The file is built from the bots, not by editing a ready-made one: each bot is looked up by its mark,
gets the job file of its place and the permissions of its role, and then the lead is set. So a ready-made team, a
changed one and a team put together bot by bot all go the same way, and an untouched ready-made team comes out as it
is shipped (``tests/test_team_from_choices.py``). The card is made from the finished file, never from the choices.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import copy, deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
import re

import yaml

from . import runs_as
from .commands.setup import GREETING, OPENING_RULE, _template_content, kickoff
from .composer import WORKER_SUDO_DENY
from .plane import starter_team, team_words
from .team_choices import SEVERAL_JOBS as SPECIALISTS
from .team_choices import Bot, Choices, Names, Place, names, read, read_bot

SHARED = "project-team"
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
#: The one whose job the person writes.
OWN = "cast.nova"
#: Every bot that a person can add one by one.
MARKS = frozenset((*CAST, "cast.kay", "cast.cara", OWN))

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


#: What can connect a bot to something or let it do more, and how it is started. A bot has none of its own here but what its
#: role allows it.
_GIVES = ("connectors", "account_connectors", "git_credentials", "github_app", "secret_files", "mounts",
          "external_paths", "tools", "hooks", "sandbox", "telegram", "channels", "permission_mode",
          "dangerously_skip_permissions", "extra_flags", "agent_cli", "remote_control")


#: What a card says of a bot that isn't kept from them, which only one that leads is not.
MAY_RAISE = "Use administrator rights, where this account has them."


#: How the first prompt of a bot that leads, or that is alone, began, whatever it and its team were called on the day it was
#: made: with the names in it, and without. What follows ``_GOES_ON`` tells the one from the other.
_BEGAN = re.compile(
    r'Your person calls you "[^\n]+"\. You (?:work alone, as|lead) the team "[^\n]+"\. '
    r"(?:Its mission is in your instructions\. Do not start on it by yourself\.|It has no mission yet\.)"
    r"|If your person gave you and the team names, your instructions say them\. "
    r"You (?:work alone, as a team of one|lead this team)\. "
    r"Its mission, if it has one, is there too\. Do not start on it by yourself\.")
#: Where the prompt goes on in the same words for everybody.
_GOES_ON = " Before you wait, once: "
#: Earlier wordings of what it says there, each with the one that took its place: about the marks in a name, and the
#: greeting before it took up the team's mission.
_SAID_THEN = (("If a name has an apostrophe or a quote mark, leave that mark out. ",
               "Write each name letter for letter, with every mark. "),
              (", with no apostrophes or quote marks inside it (write what is, not the short form). ",
               ". Write an apostrophe inside it the way /fleet-ops shows, and leave none out. "),
              ("in one or two short, plain sentences in your own words. Say who you are, name the team, and ask them "
               "what they want ", GREETING))


class Differs(ValueError):
    """A place in a team's file that another bot would change holds something else than this version writes there: somebody
    changed it by hand, or an earlier version wrote it. ``bot`` is None for a place of the whole team."""

    def __init__(self, bot: str | None, place: str):
        super().__init__(f"{bot or 'The team'}: {place} differs from what this version writes")
        self.bot, self.place = bot, place


@dataclass(frozen=True)
class OneMore:
    """A bot that joins a team which runs already, as the person chose it."""
    bot: Bot
    seat: Seat
    shipped: Mapping[str, dict]

    def entry(self, lead: str) -> dict:
        """Its block of the team file: the one that it has in a team with several jobs from the start."""
        return _member(self.shipped, self.bot, self.seat, lead)

    def grown(self, content: bytes, name: str, project: str | None, package, projects_directory: Path,
              leads: bool = False) -> bytes:
        """The file of a team that has to be told how to share the work before this bot, called ``name``, can join it: the
        website team as it is shipped, or a bot by itself. ``project`` is the name of its first one, or None. ``leads``: this
        bot runs the team from then on.

        ``_remade`` says what stays."""
        def joined(choices, named):
            return (replace(choices, bots=(*choices.bots, replace(self.bot, mark=name)), lead=name if leads else choices.lead),
                    Names(named.team, {**named.bots, name: name}, named.project or project))
        return _remade(content, self.shipped, package, projects_directory, joined)

    def gets_more(self, path: Path, content: bytes, name: str) -> bool:
        """Whether the team's file gives this bot, once it is there, a connection or a right that it would not have on a
        team made here. Somebody wrote that into the file by hand, and the card has no words for it."""
        from .config import load_fleet_snapshot

        body, made = yaml.safe_load(content)["fleet"], self.shipped[WEBSITE]
        own = {key: body[key] for key in ("name", "manager", "service_prefix", "accounts", "teams", "bots") if key in body}
        defaults = {**made["defaults"], "projects": body["defaults"].get("projects", [])}
        plain = yaml.safe_dump({"fleet": {**made, **own, "defaults": defaults}}, sort_keys=False, allow_unicode=True).encode()
        (team, _), (new, _) = (load_fleet_snapshot(path, file, None) for file in (content, plain))
        bot, usual = team.bots[name], new.bots[name]
        return (any(getattr(bot, key) != getattr(usual, key) for key in _GIVES)
                or not set(bot.tool_permissions.allow) <= set(usual.tool_permissions.allow)
                or not set(team.plugins.required) <= set(new.plugins.required))

    def card(self, team, name: str, paths) -> dict:
        """What the card says about it, from the finished team: each line as on the card of a new team, and only while
        this bot's own settings hold it. That nothing is connected holds for a bot that gets nothing ``more``
        (``gets_more``). ``nobody_checks`` and ``nobody_changes`` are about the whole team. One that runs the team asks
        first what the work of the others needs too, and may use administrator rights, which every other bot may not."""
        bot, alone, leads = team.bots[name], copy(team), team.manager == name
        alone.bots = {name: bot}
        allow = {member: starter_team._rules(one, paths) for member, one in team.bots.items()}

        def check(rule):
            return starter_team.holds(rule, alone, paths, [allow[name]])

        row = _row(bot, self.seat, allow[name][0], leads, check)
        changes = row["does"] in _CHANGES
        members = {_does(one, allow[member][0]) for member, one in team.bots.items() if member != team.manager}
        raises = [MAY_RAISE] if leads and not set(WORKER_SUDO_DENY) & set(allow[name][1]) else []
        account = runs_as.facts()
        return {"bot": row, "can": [*_can(check, changes, True, "Write to the others and hand work on.", account), *raises],
                "runs_as": account,
                "asks_first": _asks_first(check, changes or leads and bool(members & _CHANGES)),
                "connected": "No inbox, calendar, shop or account is connected for it.",
                "nobody_checks": "checks" not in members, "nobody_changes": not members & _CHANGES}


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
    seats[OWN] = Seat(Place("adviser", "helper", own_job=True), OWN_JOB, "")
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


def _member(shipped: Mapping[str, dict], bot: Bot, seat: Seat, lead: str, *, website: bool = False) -> dict:
    """A bot that another one leads. The website team's bots show what each role may do."""
    role = "adviser" if seat.place.role == "lead" else seat.place.role
    shape = shipped[WEBSITE]["bots"]["engineer" if role == "engineer" else "reviewer"]
    expertise = [SHARED] if website else [SHARED, SPECIALISTS, seat.job]
    return {**_entry({**shape, "role": role}, bot, expertise, _mission(bot, seat, False)), "reports_to": lead}


def _team_bots(shipped: Mapping[str, dict], choices: Choices, named: Names, seats: Mapping[str, Seat]) -> dict:
    """Two bots or more."""
    website = _lead(choices).place == f"{WEBSITE}.lead" and (
        sorted(bot.place for bot in choices.bots) == sorted(f"{WEBSITE}.{name}" for name in shipped[WEBSITE]["bots"]))
    others = [named.bots[bot.mark] for bot in choices.bots if bot.mark != choices.lead]
    bots = {}
    for bot in choices.bots:
        seat = seats[bot.place]
        if bot.mark != choices.lead:
            bots[named.bots[bot.mark]] = _member(shipped, bot, seat, named.bots[choices.lead], website=website)
            continue
        jobs = [job for job in (seat.job if seat.job != PLANNER else None, ROUTING.get(choices.made_from)) if job]
        entry = _entry(shipped[WEBSITE]["bots"]["lead"], bot, [SHARED] if website else [SHARED, SPECIALISTS, *jobs],
                       _mission(bot, seat, True))
        entry["manages"] = others
        if not website:  # with several jobs, only the engineers change files
            entry["tool_permissions"] = {"deny": ["Edit(./projects/**)"]}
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


def _document(choices: Choices, named: Names, seats: Mapping[str, Seat], shipped: Mapping[str, dict], package,
              account_directory: Path, projects_directory: Path) -> dict:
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
    leads["startup_prompt"] += " " + kickoff(alone)
    allowed = leads["tool_permissions"]
    allowed["allow"] = [*allowed.get("allow", ()), OPENING_RULE]
    return document


def _dumped(document: dict) -> bytes:
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode("utf-8")


def _commented(text: str) -> bool:
    """Whether a file holds a comment, which its parsed form doesn't tell."""
    at = 0
    for token in yaml.scan(text, Loader=yaml.SafeLoader):
        if "#" in text[at:token.start_mark.index]:
            return True
        at = max(at, token.end_mark.index)
    return "#" in text[at:]


def _as_declared(body: Mapping, shipped: Mapping[str, dict]) -> tuple[Choices, Names]:
    """The choices that a team's file stands for as it is now. None of the checks of a new team holds here."""
    group, = body["teams"]
    projects = body["defaults"].get("projects") or ()
    bots = tuple(Bot(name, bot["made_from"], bot["display_name"], Path(bot["voice"]).stem if bot.get("voice") else None,
                     bot["model"], bot["mission"]) for name, bot in body["bots"].items())
    return (Choices(next((team for team, made in shipped.items() if group in made["teams"]), None), body["display_name"],
                    body.get("mission", ""), body["manager"], bots, None, bool(projects)),
            Names(body["name"], {name: name for name in body["bots"]}, projects[0]["name"] if projects else None))


def _remade(content: bytes, shipped: Mapping[str, dict], package, projects_directory: Path, change) -> bytes:
    """A team's file after ``change``, which gives the choices and the names of the team as it is to be from those it has.

    The team is made twice as its file declares it, before the change and after it, and only what differs is carried over.
    So names, voices, models and missions stay, and so does every other place. ``Differs`` for a place that would change
    and holds something of its own."""
    text = content.decode()
    if _commented(text):  # writing the file anew would lose it
        raise Differs(None, "comments")
    document = yaml.safe_load(text)
    choices, named = _as_declared(document["fleet"], shipped)
    seats = _seats(shipped)

    def made(choices, named):
        return _document(choices, named, seats, shipped, package, Path("/"), projects_directory)
    return _dumped(_carried(document, made(choices, named), made(*change(choices, named)), ()))


def led_by(content: bytes, lead: str, package, projects_directory: Path) -> bytes:
    """The file of a team with several bots that its bot ``lead`` runs from now on. The two bots change places: the new lead
    gets what every lead has, and the one that led does the job it was made for. The others learn whom they report to."""
    return _remade(content, _shipped(package), package, projects_directory,
                   lambda choices, named: (replace(choices, lead=lead), named))


def without(content: bytes, bot: str, package, projects_directory: Path) -> bytes:
    """The file of a team that its bot ``bot`` isn't on any more. The others stay as they are, and learn who is still there."""
    def change(choices, named):
        return (replace(choices, bots=tuple(one for one in choices.bots if one.mark != bot)),
                replace(named, bots={mark: name for mark, name in named.bots.items() if mark != bot}))
    return _remade(content, _shipped(package), package, projects_directory, change)


def as_made(path: Path, content: bytes, paths, package, projects_directory: Path) -> bool:
    """Whether every bot of the team in ``content`` may do exactly what it may on the same team made here, with this lead
    from the start. If not, somebody wrote something into the file by hand that no card has words for."""
    from .composer import compose_settings_local
    from .config import load_fleet_snapshot

    shipped, body = _shipped(package), yaml.safe_load(content)["fleet"]
    made = _document(*_as_declared(body, shipped), _seats(shipped), shipped, package, Path("/"), projects_directory)
    made["fleet"].update({key: body[key] for key in ("service_prefix", "accounts") if key in body})
    made["fleet"]["defaults"]["projects"] = body["defaults"].get("projects", [])
    (team, _), (usual, _) = (load_fleet_snapshot(path, file, None) for file in (content, _dumped(made)))
    return team.plugins.required == usual.plugins.required and all(
        all(getattr(bot, key) == getattr(usual.bots[name], key) for key in _GIVES)
        and compose_settings_local(bot, team, paths) == compose_settings_local(usual.bots[name], usual, paths)
        for name, bot in team.bots.items())


def card_of_lead(team, was: str, paths, content: bytes, package) -> dict:
    """What the card says of a team that another bot runs from now on, from the finished file: what its lead does
    (``lead_does``), the bot ``was`` that led it as it is from then on, and what nobody does any more."""
    seats = _seats(_shipped(package))
    rules = {name: starter_team._rules(bot, paths) for name, bot in team.bots.items()}

    def check(rule):
        return starter_team.holds(rule, team, paths, list(rules.values()))

    members = {_does(bot, rules[name][0]) for name, bot in team.bots.items() if name != team.manager}
    return {"leads": lead_does(team, paths, content),
            "was": _row(team.bots[was], seats[team.bots[was].made_from], rules[was][0], False, check),
            "nobody_checks": "checks" not in members, "nobody_changes": not members & _CHANGES}


def card_without(before, after, bot: str, paths, package) -> dict:
    """What the card says of the team ``after`` that ``bot`` left, and of that bot as it is on the team ``before``: also what
    it did and nobody does from then on."""
    seats = _seats(_shipped(package))
    rules = {name: starter_team._rules(it, paths) for name, it in before.bots.items()}

    def check(rule):
        return starter_team.holds(rule, before, paths, list(rules.values()))

    does = {name: _does(it, rules[name][0]) for name, it in before.bots.items() if name != before.manager}
    left = {does[name] for name in after.bots if name in does}
    return {"bot": _row(before.bots[bot], seats[before.bots[bot].made_from], rules[bot][0], False, check),
            "nobody_checks": does[bot] == "checks" and "checks" not in left,
            "nobody_changes": does[bot] in _CHANGES and not left & _CHANGES}


#: Nothing at this place.
_NOTHING = object()


def _carried(here, before, after, at: tuple[str, ...]):
    """``here`` with what differs between ``before`` and ``after``, in the order of ``after``."""
    if after is _NOTHING and at[:2] == ("fleet", "bots") and len(at) == 3:
        return after  # a bot that isn't on the team any more takes all of its own with it, also what somebody wrote there
    if not all(type(value) is dict for value in (here, before, after)):
        if before == after or here == after or at[:1] == ("fleet",) and at[1:2] == ("bots",) and at[3:] == ("mission",) and here != before:
            return here  # a mission that the person gave stays
        if at[3:] == ("startup_prompt",) and before is not _NOTHING:
            first, _, rest = str(here).partition(_GOES_ON)
            for then, now in _SAID_THEN:  # ``before`` is made anew, so it has today's words already
                rest = rest.replace(then, now)
            start, _, same = before.partition(_GOES_ON)
            began = _BEGAN.search(start)
            if began and rest == same and first.startswith(start[:began.start()]) and _BEGAN.fullmatch(
                    first, began.start()):
                return after
        if here != before:
            raise Differs(at[2] if at[1:2] == ("bots",) and len(at) > 2 else None, ".".join(at[3 if at[1:2] == ("bots",) else 1:]))
        return after
    values = {key: _carried(*(value.get(key, _NOTHING) for value in (here, before, after)), (*at, key))
              for key in dict.fromkeys((*after, *here, *before))}
    return {key: value for key, value in values.items() if value is not _NOTHING}


#: What ``_does`` says of a bot that changes files.
_CHANGES = {"changes", "notes"}


def _does(bot, allow) -> str:
    """What a bot does with the project's files, by its own rules."""
    if any(rule.startswith("Edit(./projects/") for rule in allow):
        return "notes" if "job-record-keeper" in bot.expertise else "changes"
    return "checks" if bot.role == "reviewer" else "looks"


def _row(bot, seat: Seat, allow, hands_out: bool, check) -> dict:
    """One bot on a card."""
    own_job = OWN_JOB in bot.expertise
    return {"name": bot.bot_id, "shown": bot.display_name, "from": bot.made_from,
            "job": bot.mission if own_job else _job_line(bot, seat, hands_out, check), "own_job": own_job,
            "model": bot.model, "voice": Path(bot.voice).stem if bot.voice else None, "does": _does(bot, allow)}


def _can(check, changes: bool, one: bool, talks: str | None, account: dict) -> list[str]:
    """What a team, or ``one`` bot, can do. ``talks``: how it reaches the others. ``account``: the one its commands run
    in (``runs_as.facts``)."""
    held = _holding(team_words.CAN, check)
    can = [runs_as.sentence(account)]
    if "Look things up on the web." in held:
        can.append("Look things up on the web.")
    if changes:
        can.append("Change files in its own copy of the project, on branches of its own." if one
                   else "Change files in their own copies of the project, on branches of their own.")
        if "Install what the project needs, and run its tests and build." in held:
            can.append("Install what the project needs, and run its tests and build.")
    return can if talks is None else [*can, talks]


def _asks_first(check, changes: bool) -> list[str]:
    return [line for line in _holding((*team_words.ASKS_FIRST, *team_words.ASKS_FIRST_ALONE), check)
            if changes or line != "adding work to your project"]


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


def _card(choices: Choices, named: Names, content: bytes, package, shipped, seats, account: dict | None = None) -> dict:
    from .config import load_fleet_snapshot
    from .paths import Paths

    fleet, _ = load_fleet_snapshot(package.seeds / f"examples/teams/{WEBSITE}/fleet.yaml", content, None)
    root = package.installation.data_root  # nothing is read there: the team has no folder yet
    paths = Paths(root=root, fleet_dir=root / "local" / named.team, package=package)
    rules = {name: starter_team._rules(bot, paths) for name, bot in fleet.bots.items()}
    lead, alone = fleet.bots[fleet.manager], len(choices.bots) == 1

    def check(rule):
        return starter_team.holds(rule, fleet, paths, list(rules.values()))

    bots = [_row(bot, seats[bot.made_from], rules[name][0], bot is lead and not alone, check) for name, bot in fleet.bots.items()]
    members = [bot for bot in bots if bot["name"] != fleet.manager]
    changes = any(bot["does"] in _CHANGES for bot in bots)
    made = {bot["does"] for bot in (bots if alone else members)} & _CHANGES
    checked = any(bot["does"] == "checks" for bot in members)
    account = runs_as.facts() if account is None else account
    can = [*_can(check, changes, alone, None if alone else "Write to each other and hand work on.", account),
           "Send you one first message, with one first question."]
    missing = ({"engineer"} if not made else set()) | ({"reviewer"} if not checked else set())
    return {"team": {"name": named.team, "shown": fleet.display_name}, "mission": fleet.mission or None,
            "lead": {"name": fleet.manager, "may": lead_does(fleet, paths, content)}, "bots": bots, "project": named.project, "can": can,
            "runs_as": account,
            "asks_first": _asks_first(check, changes),
            "connected": f"No inbox, calendar, shop or account is connected for {'it' if alone else 'them'}.",
            "nobody_checks": not checked, "nobody_changes": not made,
            "gaps": _gaps(choices, shipped, seats, missing, made == {"notes"})}


def lead_does(fleet, paths, content: bytes) -> list[str]:
    """What the card says of the bot that leads, or that is alone, by its finished rules and the file ``content``."""
    lead, alone = fleet.bots[fleet.manager], len(fleet.bots) == 1
    allow, told = starter_team._rules(lead, paths)[0], starter_team._told(lead, paths)
    does = ["Takes your requests and does the work itself." if alone else "Hands out the work and talks to you."]
    if "Bash(claudlobby --json project merge *)" in allow and any(
            _does(bot, starter_team._rules(bot, paths)[0]) in _CHANGES for bot in fleet.bots.values()):
        does.append("Asks for your OK before a change goes into the project.")
    if "you never edit or commit in the project yourself" in told:
        does.append("Is told to change no files in the project.")
    if yaml.safe_load(content)["fleet"]["defaults"]["jobs"]["manager-checkin"]["enroll"]:
        does.append("Looks after open work from time to time, without being asked.")
    if "nothing you have can send, book, pay, buy, cancel or delete for them." in told:
        does.append("Is told to send, book, pay, buy and delete nothing itself.")
    return does


def _holding(lines, check) -> list[str]:
    """The lines whose rules all hold, each once."""
    return list(dict.fromkeys(line for line, rules in lines if all(map(check, rules))))


def one_more(value, package) -> OneMore:
    """One bot as the JSON held it (``team_choices.read_bot``), for a team that runs already."""
    shipped = _shipped(package)
    seats = _seats(shipped)
    bot = read_bot(value, {mark: seat.place for mark, seat in seats.items()})
    return OneMore(bot, seats[bot.place], shipped)


def make(value, package, *, account_directory: Path, projects_directory: Path, taken_teams: Iterable[str],
         taken_projects: Iterable[str], shown: dict | None = None) -> Made:
    """The choices as the JSON held them, made into a team. Raises ``ChoicesRefused`` for what the person or the page
    can change; a broken package raises its own error. ``shown``: the ``runs_as`` of the card a person is saying yes to,
    which this card then says again in place of a new look at the account."""
    shipped = _shipped(package)
    seats = _seats(shipped)
    places = {mark: seat.place for mark, seat in seats.items()}
    choices = read(value, places)
    named = names(choices, places, TEAMS, taken_teams=taken_teams, taken_projects=taken_projects)
    content = _dumped(_document(choices, named, seats, shipped, package, Path(account_directory), Path(projects_directory)))
    return Made(choices, named, content, _card(choices, named, content, package, shipped, seats, shown))
