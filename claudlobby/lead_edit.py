"""Let another bot run a team that the workspace started, in one reviewed change.

The bot that led and the one that leads from then on change places (``team_from_choices.led_by``): the new lead gets what
every lead has, and the other one does the job that it was made for. Names, voices, models and missions that a person gave
stay with each bot. The change rides the mission edit's slot in the update record (``mission_edit`` with ``kind: lead``), so
it has the same receipts, archive and refusal of a render nobody consented to.

What the two may do more or no longer is read from the finished files: for the card, and again from the candidate before
anything stops (``rights``). Each rule that comes or goes belongs to one line of the card (``trades``); one that belongs to
none refuses the change. And everybody's finished rules must be those of the same team made with this lead from the start
(``team_from_choices.as_made``), so a right that somebody wrote into the file by hand refuses it too.

A refusal is a ``MissionError`` whose ``code`` is one fixed word: those of a mission, ``team_choices.takes_lead``'s,
``no_bot``, ``already_set``, ``bot_waiting``, ``bot_signed_out`` and ``permissions``. ``team_file_differs``
(``bot_edit.TeamFileDiffers``) says where.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
from uuid import uuid4

import yaml

from .bot_edit import SETTINGS, TEAM_FILES, TeamFileDiffers, _looks_after, _reader, _refusing
from .commands.setup import OPENING_RULE
from .composer import WORKER_SUDO_DENY
from .git_projects import PROJECTS_FOLDER
from .git_update import MissionConflict, UpdateBusyError, _digest, public_mission_outcome
from .mission_edit import (
    MissionError, MissionReceiptMissing, _apply_reviewed, _id, _load, _mission_refusal, _receipt, _review_inputs,
    _review_of, reviewed_source,
)
from .paths import Paths
from .projects_edit import _as_published, _render, _team_files, prove_candidate
from .team_add import signed_out_bots, waiting_bots
from .team_choices import takes_lead
from .team_from_choices import Differs, as_made, card_of_lead, led_by

#: The files of the team's bots that the change may touch. The last two only for the two that change places.
FILES = (*TEAM_FILES, ".claude/skills", "tools")
#: Lines of ``bot.conf`` that say nothing of what a bot may do: its file's digest and who leads. And for the two bots, also
#: the first words and the place in the start order.
_CONF = (b"export FLEET_MANIFEST_SHA256=", b"export MANAGER_TMUX=", b"export MANAGER_TMUX_SOCKET=")
_TRADED_CONF = (*_CONF, b"STARTUP_PROMPT=", b"BOOT_PRIORITY=")
#: Why a team takes no other lead from the workspace (``team_choices.takes_lead``).
_TAKES_NONE = {"one_bot": "This bot works alone. A team needs a second one before another can run it.",
               "made_another_way": "This team was made another way. Change its lead in the team's file.",
               "telegram": "The bot that runs this team is connected to a Telegram chat, which would stay with it."}

LOOKS_AFTER = "Start, stop and look after the others."
MAY_RAISE = "Use administrator rights, where this account has them."
CHANGES_PROJECT = "Change files in the project."
WRITES_ELSEWHERE = "Write files outside projects."
_LISTS = ("list", "list *", "show *")
#: What only a lead may do: the card's line, the rules that allow it, and the ones that keep every other bot from it.
_LEADS = (
    ("Give the others their work, and follow how it goes.", frozenset((
        *(f"Skill({name}{end})" for name in ("dispatch", "fleet-status", "fleet-pulse", "checkin", "status") for end in ("", ":*")),
        *(f"Bash(claudlobby --json {command})" for command in (
            "task assign *", "task escalate *", "task move *", "task nudge *", "task reassign *", "task withdraw *",
            "task question show *", "task question withdraw *", "assignment deliver *", "assignment reschedule *",
            "workstream open *", "workstream progress *", "workstream block *", "workstream unblock *", "workstream renew *",
            "workstream close *", "workstream prune *", *(f"event {some}" for some in _LISTS),
            *(f"--fleet * checkin {some} *" for some in ("list", "record", "show")))),
        "Bash(claudlobby --fleet * brief *)", "Bash(claudlobby --fleet * fleet status *)", "Bash(claudron lookup *)",
        "Bash(gh pr list *)", "Bash(python3 *issue-intake.py* list *)")), frozenset()),
    ("Put a change into the project, after your OK for each one.", frozenset(("Bash(claudlobby --json project merge *)",)),
     frozenset(("Bash(claudlobby project merge *)", "Bash(claudlobby * project merge *)"))),
    (LOOKS_AFTER, frozenset(f"Bash(claudlobby --json fleet {command})" for command in (
        "start --workers", "stop --workers", "stop --workers --now", "stop --workers --cancel", "restart --workers", "reload",
        "logs", "logs --lines *", "pulse")), frozenset()),
    ("Write to you on Telegram, once you connect it.", frozenset((
        "Bash(*tg-post.sh*)", "mcp__plugin_telegram_telegram__reply",
        "Bash(claudlobby --json fleet notify --level * --event * --message *)")), frozenset()),
    # By itself, whatever else comes with it.
    (MAY_RAISE, frozenset(), frozenset(WORKER_SUDO_DENY)),
)
#: The one rule of a lead that no line is about, because it does nothing for a team that runs: a team is greeted once, by the
#: bot that led at its start (``message_context.resolve_owner_opening_route``).
_ONLY_AT_THE_START = frozenset((OPENING_RULE,))
#: The rules about writing files. What they come to is said, not each one: the last two lines of the card.
_PROJECT = "Edit(./projects/**)"
_ANYWHERE = frozenset(("Edit", "Write", "NotebookEdit"))


def trades(before, after, others):
    """``(can, no_longer)``: the card's lines for a bot that takes a team over, or gives it away, by its finished
    ``(allow, deny)`` rules ``before`` and ``after``. ``others`` are the team's other bots. ``ValueError`` for a rule that
    comes or goes and belongs to no line, but for the one in ``_ONLY_AT_THE_START``."""
    (allow, deny), (new_allow, new_deny) = before, after

    def files(allow, deny):
        """What a bot may do with files, or None for rules that these two lines don't tell apart from others."""
        kept, project = deny & _ANYWHERE, bool(deny & {_PROJECT, "Edit"})
        if kept not in (set(), _ANYWHERE) or project == (_PROJECT in allow):
            return None
        return [line for line, may in ((CHANGES_PROJECT, not project), (WRITES_ELSEWHERE, not kept)) if may]
    was, now = files(allow, deny), files(new_allow, new_deny)
    told = {_PROJECT, *_ANYWHERE} if None not in (was, now) else set()

    def lines(gained, freed):
        """For the rules that allow (``gained``) and the ones that keep a bot from something (``freed``), each by itself."""
        said, gained, freed = [], gained - (told & {_PROJECT}) - _ONLY_AT_THE_START, freed - told
        for line, allows, keeps in _LEADS:
            mine = {rule for rule in gained if rule in allows or line == LOOKS_AFTER and any(
                _looks_after(rule, name) for name in others)}
            if mine or freed & keeps:
                said.append(line)
            gained, freed = gained - mine, freed - keeps
        if gained or freed:
            raise ValueError(f"no line says this: {min(gained | freed)}")
        return said
    return ([*lines(new_allow - allow, deny - new_deny), *(line for line in now or () if line not in (was or ()))],
            [*lines(allow - new_allow, new_deny - deny), *(line for line in was or () if line not in (now or ()))])


@dataclass(frozen=True)
class _Leading:
    """The team with its other lead, worked out from what the computer has published."""
    snapshot: dict
    path: Path
    content: bytes
    updated: bytes
    #: The team as ``updated`` declares it, and who led it until now.
    team: object
    was: str
    paths: Paths


def _leading(package, fleet, lead):
    """The change as it would be made now, or its refusal. Renders nothing."""
    if type(lead) is not str:
        raise MissionError("Select one bot.")
    snapshot, path, content = _review_inputs(package, fleet)
    item, root = snapshot["fleets"][fleet], package.installation.data_root
    team = _load(path, content, item["projects"])
    if team.name != fleet:
        raise MissionError("The selected team declaration changed.")
    takes = takes_lead(yaml.safe_load(content)["fleet"])
    if takes != "yes":
        raise MissionError(_TAKES_NONE[takes], takes)
    if lead not in team.bots:
        raise MissionError("This team has no such bot.", "no_bot")
    if lead == team.manager:
        raise MissionError("This bot runs the team already.", "already_set")
    for code, held, said in (("bot_waiting", waiting_bots(snapshot), "is at a Claude usage limit"),
                             ("bot_signed_out", signed_out_bots(snapshot), "is signed out of Claude")):
        if f"{fleet}/{lead}" in held:
            raise MissionError(f"{lead} {said}.", code)
    projects = Path.home().resolve() / PROJECTS_FOLDER
    try:
        updated = led_by(content, lead, package, projects)
    except Differs as exc:
        raise TeamFileDiffers(exc.bot, exc.place) from exc
    new = _load(path, updated, item["projects"])
    if (new.name, new.manager, list(new.bots)) != (fleet, lead, list(team.bots)):
        raise MissionError("The team file can't be read as this change needs it.", "team_file_edited")
    paths = Paths(root, package=package, fleet_dir=None if path.parent == root else path.parent)
    if not as_made(path, updated, paths, package, projects):
        raise MissionError("This team's file gives its bots more than a card can say. Change its lead in the team's file.",
                           "permissions")
    return _Leading(snapshot, path, content, updated, new, team.manager, paths)


def _rights(prior, spliced, team, was):
    """``(digest, lines)``: what every bot of the team may do and is told from then on, and in ``lines`` what the two that
    change places may do more or no longer, as ``{bot: {"can", "no_longer"}}``. Read from the team's files as they are
    rendered as they were (``prior``) and with the other lead. One render gives one digest."""
    before, after = _reader(prior), _reader(spliced)
    homes = {bot: Path(spliced.effects["bot_paths"][f"{team.name}/{bot}"][0]) for bot in team.bots}
    told, lines = {}, {}

    def settings(read, home):
        value = json.loads(read(home / SETTINGS))
        rules = value.get("permissions", {})
        return value, tuple(set(rules.pop(key, ())) for key in ("allow", "deny"))

    def conf(read, home, unsaid):
        return [line for line in read(home / "bot.conf").split(b"\n") if not line.startswith(unsaid)]

    for bot, home in homes.items():
        old, new = ({file: change.after if (change := render.changes.get(str(home / file))) else None for file in FILES}
                    for render in (prior, spliced))
        told[bot], trade = new, bot in (team.manager, was)
        (rest, rules), (new_rest, new_rules) = settings(before, home), settings(after, home)
        unsaid = _TRADED_CONF if trade else _CONF
        if (rest != new_rest or conf(before, home, unsaid) != conf(after, home, unsaid)
                or not trade and (rules != new_rules or any(old[file] != new[file] for file in FILES if file not in TEAM_FILES))):
            raise MissionError(f"With another lead, {bot}'s rules change in a way this can't say.", "permissions")
        if trade:
            try:
                can, no_longer = trades(rules, new_rules, team.bots.keys() - {bot})
            except ValueError as exc:
                raise MissionError(f"With another lead, {bot}'s rules change in a way this can't say: {exc}",
                                   "permissions") from exc
            lines[bot] = {"can": can, "no_longer": no_longer}
    return _digest(json.dumps([told, lines], sort_keys=True).encode()), lines


def _checked_rights(package, leading):
    """``_rights`` for the card. What is published must still be what the current declaration renders, so the other lead
    alone explains what changes; and the team must be valid with it, so no render is refused after the yes."""
    from . import claudron_compat
    from .validator import validate

    snapshot, team = leading.snapshot, leading.team
    prior = _render(package, snapshot, leading.path, leading.content)
    published = {row["target"]: row["state"] for row in snapshot["owned_outputs"]}
    if not _as_published(prior, published, _team_files(prior.effects, team.name, FILES)):
        raise MissionError("The team has unpublished changes. Review those before recomposing.", "team_file_edited")
    if validate(team, leading.paths, migration_reader=claudron_compat.vault_migration_reader()).has_errors:
        raise MissionError("The team file would not be valid with this lead.")
    return _rights(prior, _render(package, snapshot, leading.path, leading.content, leading.updated), team, leading.was)


def _uids(identities, edit):
    """The registered numbers of the bot that leads from then on and of the one that led. ``KeyError`` for a bot that has
    none."""
    bots = identities["fleets"][edit["fleet"]]["bots"]
    return {"lead_uid": bots[edit["lead"]], "was_uid": bots[edit["was"]]}


def _intent(leading, rights, authority):
    who = {"fleet": leading.team.name, "lead": leading.team.manager, "was": leading.was}
    return {"kind": "lead", **who, **_uids(leading.snapshot["identities"], who), "file": leading.updated.decode(),
            "rights": rights, "snapshot": leading.snapshot["fingerprint"], "source": _digest(leading.content),
            "proposed": _digest(leading.updated), "authority": authority}


def identities_with(identities, edit):
    """What the registry says of the teams once the change in ``edit`` is through: as it was, but for the lead of this one
    team, both of them registered in it already. A record that says anything else is a conflict."""
    if (edit or {}).get("kind") != "lead":
        return identities
    team = identities["fleets"].get(edit["fleet"]) or {}
    bots = team.get("bots") or {}
    here = (team.get("manager"), team.get("manager_uid"), bots.get(edit["was"]), bots.get(edit["lead"]))
    if here != (edit["was"], edit["was_uid"], edit["was_uid"], edit["lead_uid"]) or edit["lead"] == edit["was"]:
        raise MissionConflict("the team's bots differ from the approved change of its lead")
    return {**identities, "fleets": {**identities["fleets"], edit["fleet"]: {
        **team, "manager": edit["lead"], "manager_uid": edit["lead_uid"]}}}


def open_work(conn, fleet_uid, lead_uid, was_uid):
    """How many tasks of this team are open: ``{"all", "lead", "was"}``, with the last two how many of them these two bots
    have now."""
    from .task_state import read_tasks
    tasks = [task for task in read_tasks(conn, fleet_uid=fleet_uid).tasks if task.open]
    having = [task.current_assignment.assignee_uid for task in tasks if task.current_assignment]
    return {"all": len(tasks), "lead": having.count(lead_uid), "was": having.count(was_uid)}


def preview_unlabelled(package, fleet, lead):
    """Review one change of a team's lead with reads only, for an approval whose label is known only once it is given.

    Returns ``({fleet, request_id, lead, was, leads, others, nobody_checks, nobody_changes}, rights, review)``. ``was`` is the
    bot that led, as it is from then on, ``leads`` what the new lead does, and ``others`` has the two with what each may do
    more or no longer. ``rights`` is for ``apply_lead``; ``review(authority)`` is the review that this preview has under that
    label: it binds the published configuration, the declaration before and after, both bots by name and number, what
    everybody may do and is told, and the label."""
    request_id = str(uuid4())
    leading = _refusing(_leading, package, fleet, lead)
    rights, lines = _refusing(_checked_rights, package, leading)
    card = _refusing(card_of_lead, leading.team, leading.was, leading.paths, leading.updated, package)
    others = [{"bot": bot, **lines[bot]} for bot in (lead, leading.was)]
    preview = {"fleet": fleet, "request_id": request_id, "lead": lead, **card, "others": others}
    _refusing(_intent, leading, rights, "")  # both bots are registered
    return preview, rights, lambda authority: _review_of(request_id, _intent(leading, rights, authority))


def lead_status(package, fleet, request_id):
    kept = _receipt(package.installation, fleet, _id(request_id))
    if kept is None or kept.get("kind") != "lead":
        raise MissionReceiptMissing("The host has no change of the lead with that identifier for this team.")
    return public_mission_outcome(kept)


def apply_lead(package, fleet, lead, request_id, rights, review, *, authorize, guard=nullcontext):
    """Dispatch one reviewed change of a team's lead, and return its receipt.

    ``authorize()`` returns the approval's label, the same at both calls under the update lock, or raises; ``guard`` is
    what else must hold there, just before the change is reserved. The team is worked out anew from the computer as it is;
    ``rights`` is the preview's, and ``check_candidate`` works the rights out anew from the candidate. A request id that
    already has a receipt is refused, never replayed."""
    def reviewed(authority):
        intent = _refusing(_intent, _refusing(_leading, package, fleet, lead), rights, authority)
        if _review_of(request_id, intent) != review:
            raise MissionError("The team or the approval changed. Look at it again.", "preview_lapsed")
        return {**intent, "review": review}

    def replay(_existing):
        raise MissionError("The operation identifier belongs to another change.", "preview_lapsed")

    try:
        return _apply_reviewed(package, fleet, request_id, reviewed=reviewed, replay=replay, authorize=authorize,
                               guard=guard, status=lead_status, refuse=_mission_refusal)
    except UpdateBusyError as exc:
        raise MissionError("A host update is still pending.", "busy") from exc


def reviewed_declaration(package, record):
    """The original and approved bytes, without writing the declaration."""
    edit = record["mission_edit"]
    path, content = reviewed_source(package, record)
    updated = edit["file"].encode()
    if _digest(updated) != edit["proposed"]:
        raise MissionConflict("the team with its other lead differs from its approved declaration")
    return path, content, updated


def check_candidate(current, candidate, rendered, edit, *, package, candidate_source=None):
    """The candidate gives the team exactly the approved lead, and everybody may do exactly what was approved; anything
    else is a conflict."""
    def approved(prior, spliced):
        item = current["fleets"][edit["fleet"]]
        team = _load(Path(item["manifest"]), edit["file"].encode(), item["projects"])
        if team.manager != edit["lead"] or _rights(prior, spliced, team, edit["was"])[0] != edit["rights"]:
            raise MissionConflict("what the bots may do differs from what was approved")

    prove_candidate(current, candidate, rendered, edit, package=package, candidate_source=candidate_source,
                    splice=lambda _content: edit["file"].encode(), names=FILES, trades=(edit["lead"], edit["was"]),
                    proves=approved)
