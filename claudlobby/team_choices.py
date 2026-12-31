"""What a person chose for a new team, read and checked, and what this computer calls each part.

Only calculation: nothing here reads a file, asks the network or writes. The caller
brings the bots a team can be made of (``Place``) and the names that are taken.

``read_bot`` takes one bot of that form, for a team that runs already.

``read`` takes form 1: ``{form, from, name, mission, lead, bots, projects}``, each bot
``{id, from, name, voice, model, job}``, no other fields. Form 2 has one field more, ``answers``, always ``true``: the
page asks that the yes to this team's card also lets the person answer its bots' questions. Form 3 has it too, ``true`` or
``false``, and says that the page can show a team that starts beside others, whose card names every bot that restarts.
Only this form starts one on a computer that has a team (``starts_beside``). ``read`` gives the choices or
raises ``ChoicesRefused``, whose ``code`` is one fixed word. A message may hold a bot's or a project's name, so a log
takes ``code``, ``field`` and ``bot``, never the message. A text that is hidden, too long or unknown is in none of them.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import re
import unicodedata

from .config import BOT_SHOWN_MAX, PROJECT_NAME_RE, TEAM_SHOWN_MAX
from .operation_context import RESERVED_SENDER_NAMES
from .shown_text import has_hidden, something_to_see

#: The highest form this computer takes; it takes each one before it too.
FORM = 3
#: The one that also starts a team where there is one already.
_BESIDE = 3
MISSION_MAX, JOB_MAX, BOTS_MAX = 500, 300, 16
#: The most that the form holds. A new team starts with one at most.
PROJECTS_MAX = 8
#: The voices and models a person is offered. The library and Claude Code know more; those are refused.
VOICES = frozenset((
    "agreeable-workhorse", "calm-incident-commander", "conspiracy-theorist", "curious-researcher", "deadpan-wit",
    "diplomatic-facilitator", "high-energy-jester", "meandering-creative", "meticulous-archivist",
    "minimalist-designer", "optimization-engineer", "patient-teacher", "plain-spoken-editor", "pragmatic-shipper",
    "skeptical-auditor"))
MODELS = frozenset(("haiku", "sonnet", "opus", "fable"))

#: A team's and a bot's name stand together in the path of the bot's terminal socket, which is about 104
#: characters at most on a Mac.
ID_MAX = 30
#: The usual name of a bot that was made to lead and doesn't: its name stays for good.
_MEMBER = "member"
#: How far a taken name is counted up: ``shop``, ``shop-2`` to ``shop-20``.
TRIES = 20
#: The rules that every bot of a team with several jobs has.
SEVERAL_JOBS = "specialist-team"
#: The job of the one bot that can work alone and take others: it becomes their lead.
_CHIEF = ["chief-of-staff"]
#: The bots that are made to lead (``team_from_choices``: the ones with the role ``lead``). One of them by itself leads too.
LEADS = frozenset(("cast.dee", "project-team.lead", "product-engineering.lead", "online-store.lead", "platform-upkeep.lead",
                   "data-platform.lead"))
#: The website team as it is shipped, where all three bots work on one thing.
_WEBSITE = ["project-team.engineer", "project-team.lead", "project-team.reviewer"]
_MARK = re.compile(r"[a-z][a-z0-9.-]{0,39}")
_BOT_MARK = re.compile(r"b[0-9]{1,4}")
#: An ``@`` at the start of a word, which a name can't have.
_AT_WORD = re.compile(r"(?<!\w)@(?=\S)")
_TEAM_FIELDS = {"form", "from", "name", "mission", "lead", "bots", "projects"}
_BOT_FIELDS = {"id", "from", "name", "voice", "model", "job"}

#: Words for a person or the system. A bot may be shown as Lead or Reviewer: a screen says what it does.
_NOT_A_BOT = {*RESERVED_SENDER_NAMES, "you"} - {"lead", "manager", "engineer", "reviewer", "bot", "team"}
#: Letters that Unicode takes for whole ones, not for a letter with an accent.
_WHOLE = str.maketrans({"ø": "o", "đ": "d", "ð": "d", "ł": "l", "ħ": "h", "ı": "i", "ə": "e", "ŋ": "n",
                        "æ": "ae", "œ": "oe", "þ": "th"})
#: Letters drawn like one in ``_NOT_A_BOT``: Cyrillic, Greek, then the others and small capitals.
_LOOKS = str.maketrans("АЕІӀМНОСЅТУҮԜаеіӏмностуүѕһԁԝг" "ΑΕΗΙΜΝΟΣΤΥαεηικνοςτυωγ" "ɑⱭօᴀᴄᴅᴇʜɪʟᴍɴᴏʀꜱᴛᴜᴠᴡʏ",
                       "AEIlMHOCSTYYWaeilmhoctyyshdwr" "AEHIMNOCTYaenikvoctuwy" "aAoacdehilmnorstuvwy")


@dataclass(frozen=True)
class Place:
    """One bot a team can be made of."""
    #: ``engineer`` (the only one that changes files), ``reviewer``, ``adviser`` or ``lead``.
    role: str
    #: Its name here when the typed one gives none, such as ``builder``.
    usual: str
    #: The person writes its job.
    own_job: bool = False


@dataclass(frozen=True)
class Bot:
    mark: str
    place: str
    name: str
    voice: str | None
    model: str
    job: str


@dataclass(frozen=True)
class Choices:
    made_from: str | None
    name: str
    mission: str
    #: The mark of the bot that leads.
    lead: str
    bots: tuple[Bot, ...]
    #: The name the person chose, None without one.
    project: str | None
    #: False for a bot that works alone and changes no files.
    needs_project: bool
    #: Whether the page asked for answers to the bots' questions with the start. No part of the team's file.
    answers: bool = False


@dataclass(frozen=True)
class Names:
    """What the computer calls the team, each bot by its mark, and the project."""
    team: str
    bots: Mapping[str, str]
    project: str | None


class ChoicesRefused(ValueError):
    """``field`` and ``bot`` (its mark) say where. ``team``: the one that ``already_started`` is about."""

    def __init__(self, code: str, message: str, *, field: str | None = None, bot: str | None = None,
                 team: str | None = None):
        super().__init__(message)
        self.code, self.field, self.bot, self.team = code, field, bot, team


def already_started(team: str, *, starting: bool) -> ChoicesRefused:
    """The refusal for choices that this computer has started before, or is starting."""
    return ChoicesRefused("already_started", "This team is starting. Watch it start." if starting
                          else "This team already runs on this computer. Open it.", team=team)


def _broken() -> ChoicesRefused:
    return ChoicesRefused("choices_broken", "This team didn't arrive whole. Reload the page, then try again.")


def _object(value, fields: set[str]) -> dict:
    if type(value) is not dict or value.keys() != fields:
        raise _broken()
    return value


def _mark(value, form: re.Pattern = _MARK) -> str:
    if type(value) is not str or not form.fullmatch(value):
        raise _broken()
    return value


def _words(value, most: int, what: str, field: str, bot: str | None = None, *, needed: bool = False) -> str:
    """One line of the person's words, without spaces at its ends."""
    if type(value) is not str:
        raise _broken()
    text = value.strip()
    if len(text) > most:
        raise ChoicesRefused("too_long", f"{what} is too long: {most} characters at most. Shorten it.",
                             field=field, bot=bot)
    seen = something_to_see(text)
    if has_hidden(text) or needed and text and not seen:
        raise ChoicesRefused("hidden_text", f"{what} has a character that can't be seen. Type it again.",
                             field=field, bot=bot)
    if needed and not text:
        raise _broken()
    return text if seen else ""


def shown_name(value, most: int, what: str, bot: str | None = None) -> str:
    """The name that a person typed for a team or a bot, without spaces at its ends."""
    name = _words(value, most, what, "name", bot, needed=True)
    if _AT_WORD.search(name):
        raise ChoicesRefused("name_has_at_sign", f"{what} can't have an @ at the start of a word. Take the @ out.",
                             field="name", bot=bot)
    return name


def _letters(text: str) -> str:
    """Without accents, and a wide or styled letter as the plain one."""
    return "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))


def _drawn(text: str) -> str:
    """The same for two words that look alike. Not every script's letters, only the likely ones."""
    text = _letters(text).translate(_LOOKS).casefold().translate(_WHOLE).replace("|", "i")
    text = "".join(filter(str.isalnum, text)).translate(str.maketrans("l10", "iio"))
    return text.replace("rn", "m").replace("vv", "w")


_NOT_A_BOT_DRAWN = frozenset(map(_drawn, _NOT_A_BOT))


def reads_as_person(name: str) -> bool:
    """Whether a bot of this name would look like the person or the system in a room."""
    return _drawn(name) in _NOT_A_BOT_DRAWN


def said(name: str) -> str:
    """The same for two names that a person reads as one. Another accent makes another name: Zoë and Zoe may meet."""
    return "".join(char for char in unicodedata.normalize("NFKC", name).casefold() if char not in "\u200c\u200d\ufe0e\ufe0f")


def spoken(name: str) -> str:
    """The same for two names that a person says alike, also where a dash stands for a space."""
    return " ".join(said(name).replace("-", " ").replace("_", " ").split())


def _whole_bot(value) -> dict:
    """The bot, with every field there and of its kind."""
    raw = _object(value, _BOT_FIELDS)
    _mark(raw["id"], _BOT_MARK)
    for field in ("from", "model", *(["voice"] if raw["voice"] is not None else [])):
        _mark(raw[field])
    if type(raw["name"]) is not str or type(raw["job"]) is not str:
        raise _broken()
    return raw


def _bot(raw: dict, places: Mapping[str, Place]) -> Bot:
    mark, place, voice, model = raw["id"], raw["from"], raw["voice"], raw["model"]
    name = shown_name(raw["name"], BOT_SHOWN_MAX, "A bot's name", mark)

    def refused(code, message, field):
        return ChoicesRefused(code, message, field=field, bot=mark)

    if reads_as_person(name):
        raise refused("name_reads_as_person",
                      f"A bot can't be called {name}: it would look like you or the system in a room. "
                      "Choose another name.", "name")
    job = _words(raw["job"], JOB_MAX, f"The job of {name}", "job", mark)
    if place not in places:
        raise refused("unknown_bot", f"This computer doesn't know the bot {name} is made from. "
                      "Update the computer, then try again.", "from")
    if voice is not None and voice not in VOICES:
        raise refused("unknown_voice", f"This computer doesn't know how {name} should talk. "
                      "Choose another way to talk, or update the computer.", "voice")
    if model not in MODELS:
        raise refused("unknown_model", f"This computer doesn't know the model chosen for {name}. "
                      "Choose another one.", "model")
    if places[place].own_job and not job:
        raise refused("no_job", f"{name} has no job yet. Write one sentence.", "job")
    if job and not places[place].own_job:
        raise refused("job_not_allowed", f"{name} already has a job, so it can't get another one.", "job")
    return Bot(mark, place, name, voice, model, job)


def read_bot(value, places: Mapping[str, Place]) -> Bot:
    """One more bot for a team that runs already, checked as in a new one. It comes without an ``id``: it is the only one."""
    return _bot(_whole_bot({**value, "id": "b1"}), places)


def in_a_chat(team: Mapping, bot: str | None = None) -> bool:
    """Whether this bot is connected to a chat; without one, the bot that leads or that is alone."""
    its = {**team["defaults"], **(team["bots"][bot or team["manager"]] or {})}
    return bool(its.get("telegram") or its.get("channels"))


def takes_bot(team: Mapping) -> str:
    """Whether one more bot can join this team, as its file declares it: ``yes``, or why not in one fixed word.

    ``made_another_way``: not every bot of it was chosen in the workspace, so its lead may have rules that a bot from
    there doesn't fit. ``needs_lead``: a bot by itself that would have to stop doing its work to lead another, so only a bot
    that is made to lead (``LEADS``) can join, and leads from then on; a chief of staff or such a bot by itself takes any.
    ``telegram``: the same, and it is connected to a chat, which would stay with it. ``one_job``: its bots all work on one
    thing, and it isn't the website team as it is shipped, which can be told how to share several jobs. ``full``: it has
    ``BOTS_MAX`` bots."""
    bots = team["bots"]
    if not all((bot or {}).get("made_from") for bot in bots.values()):
        return "made_another_way"
    lead = bots[team["manager"]]
    if len(bots) == 1:
        if lead["expertise"] == _CHIEF or lead["made_from"] in LEADS:
            return "yes"
        return "telegram" if in_a_chat(team) else "needs_lead"
    if not lead.get("manages") or SEVERAL_JOBS not in lead["expertise"] and (
            lead["made_from"] != _WEBSITE[1] or sorted(bot["made_from"] for bot in bots.values()) != _WEBSITE):
        return "one_job"
    return "full" if len(bots) >= BOTS_MAX else "yes"


def takes_lead(team: Mapping) -> str:
    """Whether another bot of this team can run it, as its file declares it: ``yes``, or why not in one fixed word.

    ``one_bot``: it works alone. ``made_another_way``: not every bot of it was chosen in the workspace, or its bots work
    together in a way that no team from there does. ``telegram``: the bot that runs it is connected to a chat."""
    if len(team["bots"]) == 1:
        return "one_bot"
    if takes_bot(team) in {"made_another_way", "one_job"}:
        return "made_another_way"
    return "telegram" if in_a_chat(team) else "yes"


def takes_off(team: Mapping) -> str:
    """Whether one of this team's bots can be taken off it, as its file declares it: ``yes``, or why not in one fixed word.
    The bot that runs it never can.

    ``one_bot``: it works alone. ``made_another_way``: as for ``takes_lead``. ``two_bots``: the one that runs it would be
    alone then, which is another job than running a team."""
    if len(team["bots"]) == 1:
        return "one_bot"
    if takes_bot(team) in {"made_another_way", "one_job"}:
        return "made_another_way"
    return "two_bots" if len(team["bots"]) == 2 else "yes"


def starts_beside(value) -> bool:
    """Whether these choices are of the form that starts a team beside others. Nothing else in them is looked at."""
    return type(value) is dict and type(value.get("form")) is int and value["form"] == _BESIDE


def read(value, places: Mapping[str, Place]) -> Choices:
    """The choices, every field checked. ``value`` is what the JSON held."""
    if type(value) is not dict or type(value.get("form")) is not int:
        raise _broken()
    if not 1 <= value["form"] <= FORM:  # before the fields: another form may have others
        raise ChoicesRefused("choices_form", "This computer can't read this team. Update the computer, then try again.",
                             field="form")
    raw = _object(value, _TEAM_FIELDS | ({"answers"} if value["form"] > 1 else set()))
    answers = raw.get("answers", False)
    if type(answers) is not bool or value["form"] == 2 and not answers:
        raise _broken()
    made_from = None if raw["from"] is None else _mark(raw["from"])
    lead = None if raw["lead"] is None else _mark(raw["lead"], _BOT_MARK)
    if type(raw["bots"]) is not list or not raw["bots"] or type(raw["projects"]) is not list:
        raise _broken()
    if len(raw["bots"]) > BOTS_MAX:
        raise ChoicesRefused("too_many_bots", f"A team has {BOTS_MAX} bots at most. Take one off.", field="bots")
    if len(raw["projects"]) > PROJECTS_MAX:
        raise _broken()
    projects = [_mark(name, PROJECT_NAME_RE) for name in raw["projects"]]
    marks = [_whole_bot(one)["id"] for one in raw["bots"]]
    if any(len(set(some)) != len(some) for some in (projects, marks)) or lead is not None and lead not in marks:
        raise _broken()
    name = shown_name(raw["name"], TEAM_SHOWN_MAX, "The team's name")
    mission = _words(raw["mission"], MISSION_MAX, "The mission", "mission")

    bots = tuple(_bot(one, places) for one in raw["bots"])
    seen = set()
    for bot in bots:
        if said(bot.name) in seen:
            raise ChoicesRefused("same_name", f"Two bots are called {bot.name}. Give one another name.",
                                 field="name", bot=bot.mark)
        seen.add(said(bot.name))
    alone = len(bots) == 1
    if lead is None:
        if not alone:
            raise ChoicesRefused("no_lead", "Nobody leads this team. Choose who does.", field="lead")
        lead = marks[0]
    needs_project = not alone or places[bots[0].place].role == "engineer"
    if projects and not needs_project:
        raise ChoicesRefused("no_project_needed", f"{bots[0].name} works without a project when alone. "
                             "Take the project out, or add a bot.", field="projects")
    if len(projects) > 1:
        raise ChoicesRefused("too_many_projects", "A new team starts with one project. "
                             "You can add the others once it runs.", field="projects")
    return Choices(made_from, name, mission, lead, bots, projects[0] if projects else None, needs_project, answers)


def _id(typed: str, usual: str) -> str:
    """The typed name in this computer's letters, or ``usual`` when it gives none that may be used."""
    plain = _letters(typed).casefold().translate(_WHOLE)
    name = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:ID_MAX].rstrip("-")
    return name if name[:1].isalpha() and name not in RESERVED_SENDER_NAMES else usual


def _counted(name: str) -> Iterable[str]:
    yield name
    for number in range(2, TRIES + 1):
        end = f"-{number}"
        yield name[:ID_MAX - len(end)].rstrip("-") + end


def free_id(typed: str, usual: str, free) -> str | None:
    """What this computer calls one bot that joins a team: the first name for which ``free(name)`` holds, or None."""
    return next((name for name in _counted(_id(typed, _MEMBER if usual == "lead" else usual)) if free(name)), None)


def names(choices: Choices, places: Mapping[str, Place], teams: Mapping[str, str], *,
          taken_teams: Iterable[str] = (), taken_projects: Iterable[str] = ()) -> Names:
    """What the computer calls everything. The same choices and taken names always give the same ones.

    ``teams`` gives the usual name of each ready-made team. ``taken_teams`` holds every name a new team can't
    have, whether for a team, its folder, its service or an earlier team's records. A project that a stopped start
    left behind and that may be used is not in ``taken_projects``.
    """
    used, bots = set(), {}
    for bot in choices.bots:
        usual = places[bot.place].usual
        if usual == "lead" and bot.mark != choices.lead:
            usual = _MEMBER
        bots[bot.mark] = next(name for name in _counted(_id(bot.name, usual)) if name not in used)
        used.add(bots[bot.mark])

    # A Mac's folders don't tell capitals apart.
    no_team, no_project = ({name.casefold() for name in taken} for taken in (taken_teams, taken_projects))
    if choices.project in no_project:
        raise ChoicesRefused("project_exists", f"There is already a project called {choices.project} on this "
                             "computer. Choose another name.", field="projects")
    if choices.needs_project and not choices.project:
        no_team |= no_project  # the project gets the team's name
    for team in _counted(_id(choices.name, teams.get(choices.made_from, "my-team"))):
        if team not in no_team:
            return Names(team, bots, (choices.project or team) if choices.needs_project else None)
    raise ChoicesRefused("no_free_name", "This computer has too many teams with this name. Choose another one.",
                         field="name")
