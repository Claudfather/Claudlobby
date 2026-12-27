"""Take a bot off a team that the workspace started and that is stopped, in one reviewed change.

The team's file comes out as that of the same team made without this bot (``team_from_choices.without``), and the others do and
may do what they did. The bot that runs a team can't be taken off it, nor the last one beside it. The bot's folder and its keys
stay on the computer, in a place of their own (``bot_left``), and what the owner approved for it and nobody used is taken back.
The change rides the mission edit's slot in the update record (``mission_edit`` with ``kind: off``), so it has the same receipts,
archive and refusal of a render nobody consented to.

Who may do more or less from then on is read from the finished files of every bot on the computer: for the card, and again from
the candidate before anything stops (``rights``). The others lose the rules about the folder that is gone, and the lead those for
looking after the bot. Whatever else comes or goes has a line on the card (``lead_edit.trades``), or refuses the change.

A refusal is a ``MissionError`` whose ``code`` is one fixed word: those of a mission, ``team_choices.takes_off``'s, ``no_bot``,
``runs_team``, ``telegram``, ``permissions`` and ``needs_update``. ``team_file_differs`` (``bot_edit.TeamFileDiffers``) says where.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
from uuid import uuid4

import yaml

from .bot_edit import SETTINGS, TEAM_FILES, TeamFileDiffers, _conf, _looks_after, _reader, _refusing, _settings, _shut
from .bot_left import Unmovable, keys_of, left_rules, refuse_unmovable
from .git_projects import PROJECTS_FOLDER
from .git_update import MissionConflict, UpdateBusyError, _digest, public_mission_outcome
from .lead_edit import FILES, trades
from .mission_edit import (
    MissionError, MissionReceiptMissing, _apply_reviewed, _id, _load, _mission_refusal, _receipt, _review_inputs,
    _review_of, reviewed_source,
)
from .paths import Paths
from .projects_edit import _as_published, _render, _starts_later, _team_files, prove_candidate
from .stays_up import that_restart
from .team_choices import in_a_chat, takes_off
from .team_from_choices import Differs, as_made, card_without, without

#: Why no bot can be taken off a team from the workspace (``team_choices.takes_off``).
_TAKES_NONE = {"one_bot": "This bot works alone.",
               "made_another_way": "This team was made another way. Bots can't be taken off it here.",
               "two_bots": "The bot that runs this team would be alone then."}


@dataclass(frozen=True)
class _Leaving:
    """The team without the bot, worked out from what the computer has published."""
    snapshot: dict
    path: Path
    content: bytes
    updated: bytes
    #: The team as it is, and as ``updated`` declares it.
    before: object
    team: object
    bot: str
    paths: Paths

    @property
    def home(self):
        return self.paths.bot_runtime(self.bot)


def _leaving(package, fleet, bot):
    """The change as it would be made now, or its refusal. Renders nothing."""
    if type(bot) is not str:
        raise MissionError("Select one bot.")
    snapshot, path, content = _review_inputs(package, fleet)
    item, root = snapshot["fleets"][fleet], package.installation.data_root
    team = _load(path, content, item["projects"])
    if team.name != fleet:
        raise MissionError("The selected team declaration changed.")
    declared = yaml.safe_load(content)["fleet"]
    if bot not in team.bots:  # before the team's own reasons: so it also says that a bot is off the team already
        raise MissionError("This team has no such bot.", "no_bot")
    takes = takes_off(declared)
    if takes != "yes":
        raise MissionError(_TAKES_NONE[takes], takes)
    if bot == team.manager:
        raise MissionError("This bot runs the team.", "runs_team")
    if in_a_chat(declared, bot):
        raise MissionError("This bot is connected to a Telegram chat, which would stay with it.", "telegram")
    projects = Path.home().resolve() / PROJECTS_FOLDER
    try:
        updated = without(content, bot, package, projects)
    except Differs as exc:
        raise TeamFileDiffers(exc.bot, exc.place) from exc
    new = _load(path, updated, item["projects"])
    if (new.name, new.manager, list(new.bots)) != (fleet, team.manager, [name for name in team.bots if name != bot]):
        raise MissionError("The team file can't be read as this change needs it.", "team_file_edited")
    paths = Paths(root, package=package, fleet_dir=None if path.parent == root else path.parent)
    if not as_made(path, updated, paths, package, projects):
        raise MissionError("This team's file gives its bots more than a card can say.", "permissions")
    leaving = _Leaving(snapshot, path, content, updated, team, new, bot, paths)
    try:
        refuse_unmovable(root, leaving.home, keys_of(root, fleet, bot))
    except (Unmovable, OSError) as exc:
        raise MissionError(f"The bot's folder can't be put aside: {exc}", "not_editable") from exc
    return leaving


def jobs_of(team, bot):
    """The timed jobs that are this bot's alone: its briefings."""
    briefing = team.bots[bot].briefing
    return tuple(f"briefing-{bot}-{slot}" for slot in briefing.slots) if briefing else ()


def _rights(prior, spliced, before, team, bot, root):
    """``(digest, others)``: what every bot of the team may do and is told from then on, and in ``others`` each one that may
    do more or no longer, as ``{"bot", "can", "no_longer"}``. Read from the files of all bots on the computer as they are
    rendered as they were (``prior``) and without the bot. One render gives one digest."""
    was, now = _reader(prior), _reader(spliced)
    homes = {name: Path(paths[0]) for name, paths in prior.effects["bot_paths"].items()}
    gone, told, others = homes.pop(f"{team.name}/{bot}"), {}, []

    def refuse(name):
        raise MissionError(f"Without {bot}, {name}'s rules change in a way this can't say.", "permissions")

    for target in sorted(prior.changes.keys() | spliced.changes.keys()):
        old, new = (render.changes[target].after if target in render.changes else None for render in (prior, spliced))
        owner = next((name for name, home in homes.items() if Path(target).is_relative_to(home)), None)
        if owner is not None and old != new and not owner.startswith(team.name + "/") and not _starts_later(
                target, old, prior, spliced):
            refuse(owner)
    for name, home in homes.items():
        if not {*left_rules(root)} <= _settings(was, home)[2]:
            raise MissionError("This computer needs an update before a bot can be taken off.", "needs_update")
        if not name.startswith(team.name + "/"):
            continue
        name = name.partition("/")[2]
        old, new = ({file: change.after if (change := render.changes.get(str(home / file))) else None for file in FILES}
                    for render in (prior, spliced))
        told[name] = new
        (rest, allow, deny), (new_rest, new_allow, new_deny) = _settings(was, home), _settings(now, home)
        shut = _shut(gone)
        own = {rule for rule in allow if _looks_after(rule, bot)} if name == team.manager else set()
        if (rest != new_rest or _conf(was, home, ()) != _conf(now, home, ()) or not shut <= deny or shut & new_deny
                or any(old[file] != new[file] for file in FILES if file not in TEAM_FILES)):
            refuse(name)
        try:
            can, no_longer = trades((allow - own, deny - shut), (new_allow, new_deny), team.bots.keys() - {name})
        except ValueError as exc:
            raise MissionError(f"Without {bot}, {name}'s rules change in a way this can't say: {exc}", "permissions") from exc
        if can or no_longer:
            others.append({"bot": name, "can": can, "no_longer": no_longer})
    return _digest(json.dumps([told, others], sort_keys=True).encode()), others


def _checked_rights(package, leaving):
    """``(digest, others, restarts)`` for the card: ``_rights``, and the bots ("team/bot") that can't run on through the
    change. What is published must still be what the current declaration renders, so the bot alone explains what changes; and
    the team must be valid without it, so no render is refused after the yes."""
    from . import claudron_compat
    from .validator import validate

    snapshot, team, root = leaving.snapshot, leaving.team, package.installation.data_root
    prior = _render(package, snapshot, leaving.path, leaving.content)
    published = {row["target"]: row["state"] for row in snapshot["owned_outputs"]}
    if not _as_published(prior, published, _team_files(prior.effects, team.name, FILES)):
        raise MissionError("The team has unpublished changes. Review those before recomposing.", "team_file_edited")
    if not _as_published(prior, published, {str(Path(paths[0]) / SETTINGS) for paths in prior.effects["bot_paths"].values()}):
        raise MissionError("This computer needs an update before a bot can be taken off.", "needs_update")
    if validate(team, leaving.paths, migration_reader=claudron_compat.vault_migration_reader()).has_errors:
        raise MissionError("The team file would not be valid without this bot.")
    spliced = _render(package, snapshot, leaving.path, leaving.content, leaving.updated)
    rights, others = _rights(prior, spliced, leaving.before, team, leaving.bot, root)
    return rights, others, sorted(that_restart(spliced, root))


def _number(identities, fleet, bot):
    """The bot's registered number. ``KeyError`` for one that has none."""
    return identities["fleets"][fleet]["bots"][bot]


def _intent(leaving, rights, restarts, taken, authority):
    fleet, bot = leaving.team.name, leaving.bot
    return {"kind": "off", "fleet": fleet, "bot": bot, "bot_uid": _number(leaving.snapshot["identities"], fleet, bot),
            "shown": leaving.before.bots[bot].display_name, "file": leaving.updated.decode(), "rights": rights,
            "restarts": restarts, "taken_back": taken, "snapshot": leaving.snapshot["fingerprint"],
            "source": _digest(leaving.content), "proposed": _digest(leaving.updated), "authority": authority}


def identities_without(identities, edit):
    """What the registry says of the teams once the change in ``edit`` is through: as it was, but for the one bot that is off
    its team. A record that says anything else is a conflict."""
    team = identities["fleets"].get(edit["fleet"]) or {}
    bots = team.get("bots") or {}
    if bots.get(edit["bot"]) != edit["bot_uid"] or team.get("manager") == edit["bot"]:
        raise MissionConflict("the team's bots differ from the approved change")
    return {**identities, "fleets": {**identities["fleets"], edit["fleet"]: {
        **team, "bots": {name: uid for name, uid in bots.items() if name != edit["bot"]}}}}


def preview_unlabelled(package, fleet, bot):
    """Review a team without one of its bots with reads only, for an approval whose label is known only once it is given.

    Returns ``({fleet, request_id, lead, bot, others, nobody_checks, nobody_changes, projects}, rights, restarts, folder,
    review)``. ``bot`` is the one that leaves, as it is now, ``others`` has each bot that may do more or no longer from then
    on, and ``projects`` are the team's that the bot works on.
    ``restarts`` are the bots ("team/bot") that can't run on through the change, and ``folder`` is the bot's.
    ``rights`` and ``restarts`` are for ``apply_off``; ``review(taken, authority)`` is the review that this preview has under
    that label: it binds the published configuration, the declaration before and after, the bot by name and number, what
    everybody may do and is told, who restarts, what is taken back (``taken``, as ``_valid_edit`` has it), and the label."""
    request_id = str(uuid4())
    leaving = _refusing(_leaving, package, fleet, bot)
    rights, others, restarts = _refusing(_checked_rights, package, leaving)
    card = _refusing(card_without, leaving.before, leaving.team, bot, leaving.paths, package)
    preview = {"fleet": fleet, "request_id": request_id, "lead": leaving.team.manager, **card, "others": others,
               "projects": sorted(project.name for project in leaving.before.bots[bot].projects)}
    _refusing(_intent, leaving, rights, restarts, None, "")  # the bot is registered
    return preview, rights, restarts, leaving.home, lambda taken, authority: _review_of(
        request_id, _intent(leaving, rights, restarts, taken, authority))


def off_status(package, fleet, request_id):
    kept = _receipt(package.installation, fleet, _id(request_id))
    if kept is None or kept.get("kind") != "off":
        raise MissionReceiptMissing("The host has no change with that identifier that takes a bot off this team.")
    return public_mission_outcome(kept)


def apply_off(package, fleet, bot, request_id, rights, restarts, taken, review, *, authorize, guard=nullcontext):
    """Dispatch one reviewed change that takes a bot off its team, and return its receipt.

    ``authorize()`` returns the approval's label, the same at both calls under the update lock, or raises; ``guard`` is
    what else must hold there, just before the change is reserved. The team is worked out anew from the computer as it is;
    ``rights``, ``restarts`` and ``taken`` are the preview's, and ``check_candidate`` works the rights out anew from the
    candidate. A request id that already has a receipt is refused, never replayed."""
    def reviewed(authority):
        intent = _refusing(_intent, _refusing(_leaving, package, fleet, bot), rights, restarts, taken, authority)
        if _review_of(request_id, intent) != review:
            raise MissionError("The team or the approval changed. Look at it again.", "preview_lapsed")
        return {**intent, "review": review}

    def replay(_existing):
        raise MissionError("The operation identifier belongs to another change.", "preview_lapsed")

    try:
        return _apply_reviewed(package, fleet, request_id, reviewed=reviewed, replay=replay, authorize=authorize,
                               guard=guard, status=off_status, refuse=_mission_refusal)
    except UpdateBusyError as exc:
        raise MissionError("A host update is still pending.", "busy") from exc


def reviewed_declaration(package, record):
    """The original and approved bytes, without writing the declaration."""
    edit = record["mission_edit"]
    path, content = reviewed_source(package, record)
    updated = edit["file"].encode()
    if _digest(updated) != edit["proposed"]:
        raise MissionConflict("the team without the bot differs from its approved declaration")
    return path, content, updated


def check_candidate(current, candidate, rendered, edit, *, package, candidate_source=None):
    """The candidate has the team without exactly the approved bot, and everybody may do exactly what was approved; anything
    else is a conflict."""
    try:
        item = current["fleets"][edit["fleet"]]
        before, team = (_load(Path(item["manifest"]), text.encode(), item["projects"])
                        for text in (item["fleet"], edit["file"]))
        jobs = jobs_of(before, edit["bot"])
    except (ValueError, KeyError) as exc:
        raise MissionConflict("the team without the bot can't be read") from exc

    def approved(prior, spliced):
        if (team.manager != before.manager or before.bots.keys() - team.bots.keys() != {edit["bot"]}
                or _rights(prior, spliced, before, team, edit["bot"], package.installation.data_root)[0] != edit["rights"]):
            raise MissionConflict("what the bots may do differs from what was approved")

    prove_candidate(current, candidate, rendered, edit, package=package, candidate_source=candidate_source,
                    splice=lambda _content: edit["file"].encode(), names=TEAM_FILES, leaves=edit["bot"],
                    ends=jobs, proves=approved)
