"""Add one more bot to a team that the workspace started, in one reviewed change.

The person asks for a bot as on the screen for a new team: the one it is made from, its name, how it talks and thinks, and
its job where it has none of its own. A team with several jobs gains exactly what ``bot add`` writes for that bot
(``bot_add.splice_bot``): its block, and its name in its lead's list and in the group's. A website team or a chief of staff by
itself also gets the rules for sharing the work, so its file comes out as if the bot had been there from the start
(``OneMore.grown``); a chief of staff's team gets its first project with it. A bot by itself that does other work takes only
one that is made to lead, and that one runs the team from then on: the first goes on with its work, and gives up what only a
lead may (``_handed_over``). The change rides the mission edit's slot in
the update record (``mission_edit`` with ``kind: bot``), so it has the same receipts, archive and refusal of a render nobody
consented to.

What the new bot may do without asking, and what anyone else on the team may do because of it, is read from the finished files:
for the card, and again from the candidate before anything stops (``rights``). A gain that the card has no words for
refuses the change.

A refusal is a ``MissionError`` whose ``code`` is one fixed word: those of a mission and of a bot's name
(``settings_edit``), ``job_text``, ``team_choices.takes_bot``'s (``works_alone`` for a bot that isn't made to lead, where
only such a one can join), and of ``bot add`` ``bot_waiting``, ``bot_signed_out``,
``recording_off``, ``telegram`` and ``permissions``. ``team_file_differs`` (``TeamFileDiffers``) says where.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
import re
from uuid import uuid4

import yaml

from .bot_add import _permissions, _unused, splice_bot
from .commands.setup import OPENING_RULE
from .composer import WORKER_SUDO_DENY
from .context import Context
from .git_projects import PROJECTS_FOLDER
from .git_update import MissionConflict, UpdateBusyError, UpdateError, _digest, public_mission_outcome
from .mission_edit import (
    MissionError, MissionReceiptMissing, _apply_reviewed, _id, _load, _mission_refusal, _receipt, _review_inputs,
    _review_of, reviewed_source,
)
from .paths import Paths
from .projects_edit import _as_published, _render, _team_files, prove_candidate
from .settings_edit import bot_name
from .team_add import TeamAddRefused, _recording_on, signed_out_bots, waiting_bots
from .team_choices import MODELS, SEVERAL_JOBS, VOICES, ChoicesRefused, free_id, spoken, takes_bot
from .team_from_choices import MARKS, MAY_RAISE, OWN, Differs, OneMore, as_made, lead_does, one_more

#: What a person chooses of a bot, all of it.
CHOSEN = frozenset(("from", "name", "voice", "model", "job"))
SETTINGS = ".claude/settings.local.json"
#: The files of the bots already there that one more bot may change, beside the teams' stamps: ``_gained`` says how.
TEAM_FILES = ("bot.conf", "CLAUDE.md", SETTINGS)
#: Those that it may change, or bring, where the team has to be told how to share the work.
GROWN_FILES = (*TEAM_FILES, ".claude/skills", ".gitconfig")
#: And where the new bot runs the team from then on: the one that did signs its texts in another way.
LED_FILES = (*GROWN_FILES, "tools")
#: The timed jobs that begin there: the lead looks after open work.
GROWN_JOBS = ("manager-checkin", "task-recheck")
#: What the card says of a bot that may do more once the new one is there (``_looks_after``).
LOOKS_AFTER = "Start, stop and look after the new bot."
MERGES = "Put a change into the project, after your OK for each one."
READS_PROJECT = "Read the files in its own copy of the project."
TELEGRAM = "Write to you on Telegram, once you connect it."
#: What it says of each other rule that lets a bot do more, in the card's order.
_MORE = (
    ("Give the others their work, and follow how it goes.", frozenset((
        "Skill(dispatch)", "Skill(dispatch:*)", "Skill(fleet-status)", "Skill(fleet-status:*)", "Skill(fleet-pulse)",
        "Skill(fleet-pulse:*)", "Skill(checkin)", "Skill(checkin:*)", "Bash(claudlobby --json --fleet * checkin list *)",
        "Bash(claudlobby --json --fleet * checkin record *)", "Bash(claudlobby --json --fleet * checkin show *)",
        "Bash(claudlobby --fleet * brief *)", "Bash(claudlobby --fleet * fleet status *)", "Bash(claudron lookup *)",
        "Bash(python3 *issue-intake.py* list *)"))),
    (MERGES, frozenset((
        "Bash(claudlobby --json project merge *)", "Bash(claudlobby task permission --help)"))),
    (READS_PROJECT, frozenset(("Read(./projects/**)",))),
    (TELEGRAM, frozenset(("Bash(*tg-post.sh*)",))),
)
#: The same for each rule that kept a bot from something and is gone.
_WRITES_TO_OTHERS = ("Write to other bots, also those of other teams.",
                     frozenset(("Bash(claudlobby message send *)", "Bash(claudlobby * message send *)")))
_PLANS = ("Plan when it wakes up.", frozenset(("CronCreate", "ScheduleWakeup")))
_FREED = (
    _WRITES_TO_OTHERS,
    ("Write files outside projects.", frozenset(("Edit", "Write", "NotebookEdit"))),
    _PLANS,
    # By itself, whatever else comes with it.
    (MAY_RAISE, frozenset(WORKER_SUDO_DENY)),
)
#: For the bot that worked alone, once the new one runs the team: what it may do more, what it is no longer kept from, and
#: what it does no longer. The first of the last ones is all that a bot by itself needs for a list of work of its own.
_LED_MORE = ((READS_PROJECT, frozenset(("Read(./projects/**)", "Bash(claudlobby task permission --help)"))),)
_LED_FREED = (_WRITES_TO_OTHERS, _PLANS)
_LED_LESS = (
    ("Give itself work, and say when it's done.", frozenset((
        *(f"Bash(claudlobby --json {command})" for command in (
            "task assign *", "task escalate *", "task move *", "task nudge *", "task reassign *", "task withdraw *",
            "task question show *", "task question withdraw *", "assignment deliver *", "assignment reschedule *",
            "workstream open *", "workstream progress *", "workstream block *", "workstream unblock *", "workstream renew *",
            "workstream close *", "workstream prune *", "event list", "event list *", "event show *",
            "fleet start --workers", "fleet stop --workers", "fleet stop --workers --now", "fleet stop --workers --cancel",
            "fleet restart --workers", "fleet reload", "fleet logs", "fleet logs --lines *", "fleet pulse")),
        "Bash(gh pr list *)", "Skill(status)", "Skill(status:*)"))),
    (MERGES, frozenset(("Bash(claudlobby --json project merge *)",))),
    (TELEGRAM, frozenset(("mcp__plugin_telegram_telegram__reply",
                          "Bash(claudlobby --json fleet notify --level * --event * --message *)"))),
)
#: The one thing that a bot may do no longer.
_PROJECT_FILES = "Edit(./projects/**)"
NO_LONGER = "Change files in the project."
#: Why a bot that isn't made to lead can't join one that works alone.
_WORKS_ALONE = "This bot works alone. First bring in one that leads."
#: Why a team takes no bot from the workspace (``team_choices.takes_bot``).
_TAKES_NONE = {"made_another_way": "This team was made another way. Add the bot with claudlobby bot add.",
               "telegram": "This bot is connected to a Telegram chat, which would stay with it.",
               "one_job": "The bots of this team all work on one thing, and aren't told how to share several jobs.",
               "full": "This team has the most bots it can have."}


def valid(wanted):
    """Whether this is a bot that can be asked for: every field, each of its kind. Says nothing of its words."""
    return (type(wanted) is dict and wanted.keys() == CHOSEN
            and all(type(wanted[key]) is str for key in CHOSEN - {"voice"}) and wanted["from"] in MARKS
            and (wanted["voice"] is None or type(wanted["voice"]) is str and wanted["voice"] in VOICES)
            and wanted["model"] in MODELS and (wanted["from"] == OWN or wanted["job"] == ""))


class TeamFileDiffers(MissionError):
    """``team_file_differs``: a place in the team's file that has to change holds something of its own. ``bot`` is None for
    a place of the whole team."""

    def __init__(self, bot, place):
        super().__init__(f"{bot or 'The team'}'s {place} differs from what this version writes. Change it in the team's file.",
                         "team_file_differs")
        self.bot, self.place = bot, place


@dataclass(frozen=True)
class _Joining:
    """The bot, and the team with it, worked out from what the computer has published."""
    snapshot: dict
    path: Path
    projects: str | None
    content: bytes
    updated: bytes
    #: The team as ``updated`` declares it.
    team: object
    name: str
    #: Whether the team has to be told how to share the work, and the name of the first project it gets with that, or None.
    grows: bool
    project: str | None
    chosen: OneMore
    paths: Paths
    #: The bot that worked alone and doesn't lead any more, because the new one does. None for a team that keeps its lead.
    was: str | None = None


def _files(grows, was):
    """The files of the bots already there that the new one may change."""
    return LED_FILES if was is not None else GROWN_FILES if grows else TEAM_FILES


def _chosen(package, wanted):
    try:
        return one_more(wanted, package)
    except ChoicesRefused as exc:
        code = exc.code if exc.code == "name_reads_as_person" else "job_text" if exc.field == "job" else "name_text"
        raise MissionError(str(exc), code) from exc


def _short_name(package, team, chosen, paths):
    """What the computer calls the bot: a name that no bot of the team has or goes by, and that no earlier one had."""
    called = {spoken(str(name)) for bot in team.bots.values() for name in (bot.name, bot.display_name) if name}

    def free(name):
        if name in team.bots or spoken(name) in called:
            return False
        try:
            _unused(package, team.name, name, paths.bot_runtime(name))
        except TeamAddRefused as exc:
            if exc.code in {"folder_taken", "name_used"}:
                return False
            raise
        return True

    name = free_id(chosen.bot.name, chosen.seat.place.usual, free)
    if name is None:
        raise MissionError("This team had too many bots with this name. Choose another one.", "same_name")
    return name


def _joining(package, fleet, wanted, first_project):
    """The change as it would be made now, or its refusal. Renders nothing. ``first_project(fleet)`` gives the name of a
    team's first project, and is asked only for a team that has none and needs one."""
    if not valid(wanted):
        raise MissionError("Select one bot.")
    snapshot, path, content = _review_inputs(package, fleet)
    item, root = snapshot["fleets"][fleet], package.installation.data_root
    team = _load(path, content, item["projects"])
    if team.name != fleet:
        raise MissionError("The selected team declaration changed.")
    declared = yaml.safe_load(content)["fleet"]
    takes = takes_bot(declared)
    if takes not in {"yes", "needs_lead"}:
        raise MissionError(_TAKES_NONE[takes], takes)
    chosen, leads = _chosen(package, wanted), takes == "needs_lead"
    if leads and chosen.seat.place.role != "lead":
        raise MissionError(_WORKS_ALONE, "works_alone")
    bot_name(chosen.bot.name, team)
    paths = Paths(root, package=package, fleet_dir=None if path.parent == root else path.parent)
    if held := waiting_bots(snapshot):
        raise MissionError("At a Claude usage limit: " + ", ".join(held), "bot_waiting")
    if refused := signed_out_bots(snapshot):
        raise MissionError("Signed out of Claude: " + ", ".join(refused), "bot_signed_out")
    _recording_on(paths, team, "bot")
    name = _short_name(package, team, chosen, paths)
    grows, project = SEVERAL_JOBS not in declared["bots"][team.manager]["expertise"], None
    projects = Path.home().resolve() / PROJECTS_FOLDER
    if grows:
        if not declared["defaults"].get("projects"):
            project = first_project(fleet)
        try:
            updated = chosen.grown(content, name, project, package, projects, leads)
        except Differs as exc:
            raise TeamFileDiffers(exc.bot, exc.place) from exc
    else:
        updated = splice_bot(content, name, chosen.entry(team.manager))
    new = _load(path, updated, item["projects"])
    if (new.name, new.manager, set(new.bots)) != (fleet, name if leads else team.manager, {*team.bots, name}):
        raise MissionError("The team file can't be read as this change needs it.", "team_file_edited")
    if leads and not as_made(path, updated, paths, package, projects):
        raise MissionError("This team's file gives its bot more than a card can say. Change that in the team's file.",
                           "permissions")
    return _Joining(snapshot, path, item["projects"], content, updated, new, name, grows, project, chosen, paths,
                    team.manager if leads else None)


def _looks_after(rule, name):
    """Whether this is one of the lead's rules for one bot by its name: to look at it, stop it and start it."""
    return re.fullmatch(rf"Bash\(claudlobby --json bot (?:session|logs|handoff|interrupt|compact|start|stop|restart) "
                        rf"{re.escape(name)}(?: --[a-z]+| \*)*\)", rule) is not None


def _reader(builder):
    return lambda file: builder.contents[builder.changes[str(file)].after["sha256"]]


def _only_named(before, after, line):
    """Whether a bot is told the same ``after`` as ``before``, but for the ``line`` that says what people call the new one.
    The first typed name of a team brings the sentence above the names with it, and no other line."""
    from .composer import NAMES_SAID

    was, now = before.decode().split("\n"), after.decode().split("\n")
    if line and now != was and NAMES_SAID in now:
        first, named = now.index(NAMES_SAID), NAMES_SAID in was
        at = first + 1
        while named and at < len(now) and now[at] != line and now[at].startswith("  - "):
            at += 1
        if now[at:at + 1] == [line]:
            now = now[:at if named else first] + now[at + 1:]
    return now == was


def _said(rules, lines, name):
    """The card's lines for these rules, each once. Raises for a rule that no line is about."""
    if left := set(rules).difference(*(known for _, known in lines)):
        raise TeamAddRefused("permissions", f"With {name}, another bot's rules change in a way this can't say: {min(left)}", [name])
    return [line for line, known in lines if known & set(rules)]


#: Lines of ``bot.conf`` that say nothing of what a bot may do, where a team is told how to share the work: its first words and
#: its projects.
_GROWN_CONF = (b"STARTUP_PROMPT=", b"export PROJECT_TIER_", b"export PROJECT_REPOS_", b"export GIT_CONFIG_GLOBAL=",
               b"export CLAUDLOBBY_PROJECTS=", b"#")
#: And where the new bot runs the team: who that is, and the other one's place in the start order.
_LED_CONF = (*_GROWN_CONF, b"export MANAGER_TMUX=", b"export MANAGER_TMUX_SOCKET=", b"BOOT_PRIORITY=")


def _settings(read, home):
    """A bot's settings without its rules, and the rules: what it may do without asking, and what it is kept from."""
    value = json.loads(read(home / SETTINGS))
    return value, *(set(value.get("permissions", {}).pop(key, [])) for key in ("allow", "deny"))


def _conf(read, home, unsaid):
    return [line for line in read(home / "bot.conf").split(b"\n") if line and not line.startswith(unsaid)]


def _shut(folder):
    """The new bot's folder is closed to the others, as theirs are to it."""
    return {f"{tool}(/{folder}/**)" for tool in ("Read", "Edit")}


def _handed_over(before, after, home, name, folder, kept):
    """``(can, no_longer)``: the card's lines for the bot in ``home`` that worked alone, once ``name``, with its own
    ``folder``, runs the team, from its files as they are rendered ``before`` and ``after``. ``kept`` are the denials that
    every bot has which doesn't lead, for the team's projects. Raises for a rule that comes or goes and has no line, but for
    the one that does nothing after a team's start (``commands.setup.OPENING_RULE``)."""
    (rest, allow, deny), (new_rest, new_allow, new_deny) = _settings(before, home), _settings(after, home)
    shut = _shut(folder)
    if (rest != new_rest or _conf(before, home, _LED_CONF) != _conf(after, home, _LED_CONF) or not shut <= new_deny
            or new_deny - deny - shut - kept):
        raise TeamAddRefused("permissions", f"With {name}, another bot's rules change in a way this can't say.", [name])
    return ([*_said(new_allow - allow, _LED_MORE, name), *_said(deny - new_deny, _LED_FREED, name)],
            _said(allow - new_allow - {OPENING_RULE}, _LED_LESS, name))


def _gained(before, after, home, name, folder, lead, grows, kept=frozenset(), line=None):
    """``(can, no_longer)``: what the bot in ``home`` may do more once ``name``, with its own ``folder``, is there, and what it
    may do no longer, in the card's lines, from its files as they are rendered ``before`` and ``after``. ``kept`` are the
    denials that keep a project to its copies and its merges: they may begin for the lead with a first project. ``line`` is
    what anybody else is told of the new bot where the team shares its work already: how people call it. Raises for a
    change that nobody is told of."""
    (rest, allow, deny), (new_rest, new_allow, new_deny) = _settings(before, home), _settings(after, home)
    more, less, freed, closed = new_allow - allow, allow - new_allow, deny - new_deny, new_deny - deny
    shut, unsaid = _shut(folder), _GROWN_CONF if grows else ()
    own = {rule for rule in more if _looks_after(rule, name)}
    if (rest != new_rest or _conf(before, home, unsaid) != _conf(after, home, unsaid) or not shut <= new_deny
            or not (lead and grows) and (more != own or own and not lead or less or freed or closed != shut)
            or not (lead or grows) and not _only_named(before(home / "CLAUDE.md"), after(home / "CLAUDE.md"), line)
            or less - {_PROJECT_FILES} or closed - shut - kept - {_PROJECT_FILES}):
        raise TeamAddRefused("permissions", f"With {name}, another bot's rules change in a way this can't say.", [name])
    return ([*_said(more - own, _MORE, name), *([LOOKS_AFTER] if own else ()), *_said(freed, _FREED, name)],
            [NO_LONGER] if _PROJECT_FILES in allow - deny and _PROJECT_FILES not in new_allow - new_deny else [])


def _rights(prior, spliced, team, name, paths, grows, led=None):
    """``(digest, others)``: what the new bot may do, and in ``others`` each other bot that may do more or less from then on,
    as ``{"bot", "can", "no_longer"}``, from the team's files as they are rendered without the bot (``prior``) and with it.
    ``led`` is the bot that ran the team until then, where the new one does from then on. One render gives one digest. What
    every bot is told is in it too."""
    from .composer import name_line
    from .git_projects import deny_rules

    before, after = _reader(prior), _reader(spliced)
    line = name_line(f"`{name}`", team.bots[name].display_name)
    homes = {bot: Path(spliced.effects["bot_paths"][f"{team.name}/{bot}"][0]) for bot in team.bots}

    def files(builder, home):
        """Each file's published state, which has its digest, or a folder's with those of all that is in it."""
        return {file: change.after if (change := builder.changes.get(str(home / file))) else None
                for file in _files(True, led)}
    told = {bot: files(spliced, home) for bot, home in homes.items()}
    kept = frozenset(deny_rules(team.bots[team.manager].projects, lead=True)) if grows else frozenset()
    folder = homes.pop(name)
    if team.bots[name].agent_cli != "claude":
        raise TeamAddRefused("permissions", "This card only describes Claude permissions.", [name])

    def read(file):
        return after(file), spliced.changes[str(file)].after["mode"]

    _permissions(folder, read, Context(paths, team, {}, name))
    others = []
    for bot, home in sorted(homes.items()):
        if bot == led:
            theirs = frozenset(deny_rules(team.bots[bot].projects, lead=False))
            can, no_longer = _handed_over(before, after, home, name, folder, theirs)
            others.append({"bot": bot, "can": can, "no_longer": no_longer})
            continue
        lead, was = bot == team.manager, files(prior, home)
        if not (lead and grows) and any(was[file] != told[bot][file] for file in GROWN_FILES if file not in TEAM_FILES):
            raise TeamAddRefused("permissions", f"With {name}, {bot}'s skills would change.", [name])
        can, no_longer = _gained(before, after, home, name, folder, lead, grows, kept, line)
        if can or no_longer:
            others.append({"bot": bot, "can": can, "no_longer": no_longer})
    return _digest(json.dumps([told, others], sort_keys=True).encode()), others


def _checked_rights(package, joining):
    """``_rights`` for the card. What is published must still be what the current declaration renders, so the new bot
    alone explains what changes; and the team must be valid with it, so no render is refused after the yes."""
    from . import claudron_compat
    from .validator import validate

    snapshot, team = joining.snapshot, joining.team
    if joining.chosen.gets_more(joining.path, joining.updated, joining.name):
        raise MissionError("This team's file gives its bots more than a card can say. Add the bot with claudlobby bot add.",
                           "permissions")
    prior = _render(package, snapshot, joining.path, joining.content)
    published = {row["target"]: row["state"] for row in snapshot["owned_outputs"]}
    if not _as_published(prior, published, _team_files(prior.effects, team.name, _files(joining.grows, joining.was))):
        raise MissionError("The team has unpublished changes. Review those before recomposing.", "team_file_edited")
    if validate(team, joining.paths, migration_reader=claudron_compat.vault_migration_reader()).has_errors:
        raise MissionError("The team file would not be valid with this bot.")
    return _rights(prior, _render(package, snapshot, joining.path, joining.content, joining.updated), team, joining.name,
                   joining.paths, joining.grows, joining.was)


def _intent(joining, rights, authority):
    fleet, was = joining.team.name, joining.was
    led = {} if was is None else {"was": was, "was_uid": joining.snapshot["identities"]["fleets"][fleet]["bots"][was]}
    return {"kind": "bot", "fleet": fleet, "name": joining.name, "shown": joining.chosen.bot.name, **led,
            "grows": joining.grows, "project": joining.project, "file": joining.updated.decode(), "rights": rights,
            "snapshot": joining.snapshot["fingerprint"], "source": _digest(joining.content),
            "proposed": _digest(joining.updated), "authority": authority}


def _refusing(work, *args):
    """``work(*args)``, with a refusal for whatever the team's file, its folders or its settings do to it."""
    try:
        return work(*args)
    except MissionError:
        raise
    except TeamAddRefused as exc:
        raise MissionError(str(exc), exc.code) from exc
    except (UpdateError, ValueError, KeyError, TypeError, AttributeError, OSError, yaml.YAMLError, RecursionError) as exc:
        raise MissionError("The team file can't be read as this change needs it.") from exc


def preview_unlabelled(package, fleet, wanted, first_project):
    """Review one new bot with reads only, for an approval whose label is known only once it is given.

    Returns ``({fleet, request_id, lead, leads, project, others, **OneMore.card}, rights, review)``. ``others`` has each
    bot that may do more or less from then on, with what. ``leads`` says what the lead does from then on, and is empty where
    that stays as it is. ``lead`` is the new bot itself where it runs the team from then on, which only a bot that worked
    alone gets: then ``others`` is that one. ``project`` is the name of the first project that the team gets with the bot, or None
    (``first_project``: ``_joining``). ``rights`` is for ``apply_bot``; ``review(authority)`` is the review that this
    preview has under that label: it binds the published configuration, the declaration before and after, the bot, what
    everybody may do and is told, and the label."""
    request_id = str(uuid4())
    joining = _refusing(_joining, package, fleet, wanted, first_project)
    rights, others = _refusing(_checked_rights, package, joining)
    card = _refusing(joining.chosen.card, joining.team, joining.name, joining.paths)
    leads = _refusing(lead_does, joining.team, joining.paths, joining.updated) if joining.grows else []
    _refusing(_intent, joining, rights, "")  # the bot that ran the team is registered
    preview = {"fleet": fleet, "request_id": request_id, "lead": joining.team.manager, "leads": leads,
               "project": joining.project, **card, "others": others}
    return preview, rights, lambda authority: _review_of(request_id, _intent(joining, rights, authority))


def bot_status(package, fleet, request_id):
    kept = _receipt(package.installation, fleet, _id(request_id))
    if kept is None or kept.get("kind") != "bot":
        raise MissionReceiptMissing("The host has no new bot with that identifier for this team.")
    return public_mission_outcome(kept)


def apply_bot(package, fleet, wanted, project, request_id, rights, review, *, authorize, guard=nullcontext):
    """Dispatch one reviewed new bot, and return its receipt.

    ``authorize()`` returns the approval's label, the same at both calls under the update lock, or raises; ``guard`` is
    what else must hold there, just before the change is reserved. The bot is worked out anew from the computer as it is;
    ``project`` and ``rights`` are the preview's, and ``check_candidate`` works the rights out anew from the candidate. A
    request id that already has a receipt is refused, never replayed."""
    def reviewed(authority):
        intent = _refusing(_intent, _refusing(_joining, package, fleet, wanted, lambda _fleet: project), rights, authority)
        if _review_of(request_id, intent) != review:
            raise MissionError("The team or the approval changed. Look at it again.", "preview_lapsed")
        return {**intent, "review": review}

    def replay(_existing):
        raise MissionError("The operation identifier belongs to another change.", "preview_lapsed")

    try:
        return _apply_reviewed(package, fleet, request_id, reviewed=reviewed, replay=replay, authorize=authorize,
                               guard=guard, status=bot_status, refuse=_mission_refusal)
    except UpdateBusyError as exc:
        raise MissionError("A host update is still pending.", "busy") from exc


def reviewed_declaration(package, record):
    """The original and approved bytes, without writing the declaration."""
    edit = record["mission_edit"]
    path, content = reviewed_source(package, record)
    updated = edit["file"].encode()
    if _digest(updated) != edit["proposed"]:
        raise MissionConflict("the team with the new bot differs from its approved declaration")
    return path, content, updated


def check_candidate(current, candidate, rendered, edit, *, package, candidate_source=None):
    """The candidate brings exactly the approved bot, and everybody may do exactly what was approved; anything else is a
    conflict."""
    def approved(prior, spliced):
        item = current["fleets"][edit["fleet"]]
        path, root = Path(item["manifest"]), package.installation.data_root
        team = _load(path, edit["file"].encode(), item["projects"])
        paths = Paths(root, package=package, fleet_dir=None if path.parent == root else path.parent)
        if (team.manager == edit["name"]) != (was is not None) or _rights(
                prior, spliced, team, edit["name"], paths, edit["grows"], was)[0] != edit["rights"]:
            raise MissionConflict("what the bots may do differs from what was approved")

    was = edit.get("was")
    prove_candidate(current, candidate, rendered, edit, package=package, candidate_source=candidate_source,
                    splice=lambda _content: edit["file"].encode(), names=_files(edit["grows"], was),
                    joins=edit["name"], begins=GROWN_JOBS if edit["grows"] else (),
                    trades=(edit["name"], was) if was is not None else (), proves=approved)
