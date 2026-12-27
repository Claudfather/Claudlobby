"""Change what a team or one of its bots is called, its mission, and how a bot talks and thinks, in one reviewed change.

The person asks for a target (``team`` or ``bot:NAME``) and one to four fields, and the team file changes in exactly
those: ``mission``, ``name`` (``display_name``), and for a bot also ``voice`` and ``model``. The change rides the mission
edit's slot in the update record (``mission_edit`` with ``kind: settings``), so it has the same receipts, archive and
refusal of a render nobody consented to, and its candidate check is the projects edit's (``prove_candidate``). The
caller's approval is the only authority (``apply_settings``).

A refusal is a ``MissionError`` whose ``code`` is one fixed word: those of a mission, ``name_text``,
``name_reads_as_person`` and ``same_name``.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import replace
import re
from uuid import uuid4

import yaml

from .config import BOT_SHOWN_MAX, TEAM_SHOWN_MAX
from .git_update import MissionConflict, UpdateBusyError, UpdateError, _digest, public_mission_outcome
from .mission_edit import (
    MissionError, MissionReceiptMissing, _apply_reviewed, _id, _load, _member, _mission, _mission_refusal, _receipt,
    _review_inputs, _review_of, keep_mission, reviewed_source, seen_mission, splice_field, takes_mission, told_mission,
)
from .paths import Paths
from .projects_edit import _as_published, _render, _team_files, prove_candidate
from .team_choices import MODELS, VOICES, ChoicesRefused, reads_as_person, shown_name, spoken

#: Each field and its key in the team file.
KEYS = {"mission": "mission", "name": "display_name", "voice": "voice", "model": "model"}
#: What can be set of a team; a bot has all four.
OF_A_TEAM = frozenset(("mission", "name"))
#: The files of each team bot that such a change may change, beside the teams' composed.json stamps: what the bot is
#: told, how it starts, and the model that a skill of its own asks for. ``_stays`` is what may not change in them.
TEAM_FILES = ("bot.conf", "CLAUDE.md", ".claude/skills")


def _stays(name, content):
    """The part of one of ``TEAM_FILES`` that is the same after a change: of ``bot.conf`` all but the bot's model, of a
    skill all but the model it asks for. ``CLAUDE.md`` is what the change is about."""
    if name == "CLAUDE.md":
        return None
    if name == "bot.conf":
        return [re.sub(rb" --model [^ ']+", b"", line) if line.startswith(b"CLAUDE_FLAGS=") else line
                for line in content.split(b"\n")]
    if name.endswith("/SKILL.md"):
        head, _, text = content.partition(b"\n---")
        return [line for line in head.split(b"\n") if not line.startswith(b"model: ")], text
    return content


def valid(target, wanted):
    """Whether this is a change that can be asked for: known fields, each of its kind. Says nothing of its words."""
    return (isinstance(wanted, dict) and 1 <= len(wanted) and set(wanted) <= set(OF_A_TEAM if target == "team" else KEYS)
            and all(isinstance(value, str) or key == "voice" and value is None for key, value in wanted.items())
            and wanted.get("voice") in {None, *VOICES} and wanted.get("model", "opus") in MODELS)


def _voice_file(voice):
    return None if voice is None else f"voices/{voice}.md"


def _written(key, value):
    """The value as the team file has it."""
    return _voice_file(value) if key == "voice" else value


def now_set(team, member):
    """What each field is set to: "" for no mission, None for anything else that isn't set. A voice that is one of ours
    goes by its name, another by what the team file says."""
    if member is None:
        return {"mission": _mission(team, None), "name": team.display_name}
    bot = team.bots[member]
    ours = {_voice_file(voice): voice for voice in VOICES}
    return {"mission": bot.mission or "", "name": bot.display_name, "voice": ours.get(bot.voice, bot.voice),
            "model": bot.model}


def _typed_name(name, most, what):
    """The name as it is written, or the refusal of one that doesn't read as a name."""
    try:
        return shown_name(name, most, what)
    except ChoicesRefused as exc:
        raise MissionError(str(exc), "name_text") from exc


def _alone_called(name, others):
    if spoken(name) in {spoken(str(other)) for names in others for other in names if other}:
        raise MissionError(f"Another one here is called {name}.", "same_name")
    return name


def bot_name(name, team, member=None):
    """A bot's name as it is written, or the refusal of one that isn't free or doesn't read as a bot's. ``member`` is the
    bot of the team that is to have it, None for a new one."""
    name = _typed_name(name, BOT_SHOWN_MAX, "A bot's name")
    if reads_as_person(name):
        raise MissionError(f"A bot can't be called {name}.", "name_reads_as_person")
    # Its short name too: a command that names one bot must not reach another.
    return _alone_called(name, [(key, bot.name, bot.display_name) for key, bot in team.bots.items() if key != member])


def _team_name(name, snapshot, fleet):
    return _alone_called(_typed_name(name, TEAM_SHOWN_MAX, "The team's name"), [
        (other, (yaml.safe_load(item["fleet"]).get("fleet") or {}).get("display_name"))
        for other, item in snapshot["fleets"].items() if other != fleet])


def splice_settings(content, target, values):
    """Only the asked fields of the target, each proven on its own (``splice_field``)."""
    for key in KEYS:
        if key in values:
            content = splice_field(content, _member(target), KEYS[key], _written(key, values[key]))
    return content


def _has_effect(new, member, values, paths):
    """Raises when a voice or a model would be written and the bot would not talk or think so."""
    from .composer import compose_claude_md

    bot = new.bots[member] if member is not None else None
    if "model" in values and (bot.agent_cli != "claude" or any(
            word.split("=")[0] == "--model" for flag in bot.extra_flags for word in str(flag).split())):
        raise MissionError("This bot's model is set in another way. Change that in the team file.")
    if values.get("voice") is not None and compose_claude_md(bot, new, paths) == compose_claude_md(
            replace(bot, voice=None), new, paths):
        raise MissionError("This bot's instructions don't use a voice. Change that in the team file.")


def _review(package, fleet, target, wanted, request_id, authority, for_card=False):
    from . import claudron_compat
    from .stays_up import that_restart
    from .validator import validate

    if not valid(target, wanted):
        raise MissionError("Select what to change.")
    member = _member(target)
    if wanted.get("mission") is not None:
        seen_mission(package, fleet, wanted["mission"], target)
    snapshot, path, content = _review_inputs(package, fleet)
    item, root = snapshot["fleets"][fleet], package.installation.data_root
    team = _load(path, content, item["projects"])
    if team.name != fleet:
        raise MissionError("The selected team declaration changed.")
    _mission(team, member)  # there is such a bot
    old, values = now_set(team, member), dict(wanted)
    if values.get("name", old["name"]) != old["name"]:
        values["name"] = (_team_name(values["name"], snapshot, fleet) if member is None
                          else bot_name(values["name"], team, member))
    values = {key: value for key, value in values.items()
              if (value.strip() != old[key].strip() if key == "mission" else value != old[key])}
    if not values:
        raise MissionError("This is already set.", "already_set")
    updated = splice_settings(content, target, values)
    new = _load(path, updated, item["projects"])
    if new.name != fleet or any(now_set(new, member)[key] != value for key, value in values.items() if key != "mission"):
        raise MissionError("The team's defaults decide this. Change that in the team file.")
    paths = Paths(root, package=package, fleet_dir=None if path.parent == root else path.parent)
    # What is published must still be what the current declaration renders, so the splice alone explains what changes.
    builder = _render(package, snapshot, path, content)
    published = {row["target"]: row["state"] for row in snapshot["owned_outputs"]}
    if not _as_published(builder, published, _team_files(builder.effects, fleet, TEAM_FILES)):
        raise MissionError("The team has unpublished changes. Review those before recomposing.", "team_file_edited")
    if "mission" in values:
        takes_mission(new, member, values["mission"])
        told_mission(path, updated, item["projects"], new, member, values["mission"], paths)
    _has_effect(new, member, values, paths)
    if validate(new, paths, migration_reader=claudron_compat.vault_migration_reader()).has_errors:
        # A render refusal must never land after the approval.
        raise MissionError("The team file would not be valid with this change.")
    intent = {"kind": "settings", "target": target, "fleet": fleet, "snapshot": snapshot["fingerprint"], "set": values,
              "source": _digest(content), "proposed": _digest(updated), "authority": authority}
    preview = {"fleet": fleet, "target": target, "request_id": request_id,
               "changes": {key: {"old": old[key], "new": value} for key, value in values.items()}}
    if for_card:  # the updater renders the change again and asks once more, so the yes doesn't
        spliced = _render(package, snapshot, path, content, updated)
        about = set() if member is None else {f"{fleet}/{member}"}
        preview["restarts"] = sorted(about | that_restart(spliced, root))
    return preview, intent


def _reviewed(*args, **how):
    """``_review``, with a refusal for whatever the team's file or its folders do to it."""
    try:
        return _review(*args, **how)
    except MissionError:
        raise
    except (UpdateError, ValueError, OSError, yaml.YAMLError, RecursionError) as exc:
        raise MissionError("The team file can't be read as this change needs it.") from exc


def preview_unlabelled(package, fleet, target, wanted):
    """Review one change with reads only, for an approval whose label is known only once it is given.

    Returns ``{fleet, target, request_id, changes, restarts}``, with the ``old`` and ``new`` value of each field that
    would change (one that is set so already is left out) and the bots ("team/bot") that can't stay up through it, those
    that are stopped among them; and ``review(authority)``, the review that this preview has under that label: it binds
    the published configuration, the declaration before and after, the values and the label."""
    request_id = str(uuid4())
    preview, intent = _reviewed(package, fleet, target, wanted, request_id, None, for_card=True)
    return preview, lambda authority: _review_of(request_id, {**intent, "authority": authority})


def settings_status(package, fleet, request_id):
    kept = _receipt(package.installation, fleet, _id(request_id))
    if kept is None or kept.get("kind") != "settings":
        raise MissionReceiptMissing("The host has no settings operation with that identifier for this team.")
    return public_mission_outcome(kept)


def apply_settings(package, fleet, target, values, request_id, review, *, restarts, authorize, guard=nullcontext, by):
    """Dispatch one reviewed change of exactly ``values``, and return its receipt. ``restarts`` is the preview's: no other
    bot restarts for it, and a change that would need another is refused.

    ``authorize()`` returns the approval's label, the same at both calls under the update lock, or raises; ``guard`` is
    what else must hold there, just before the change is reserved; ``by`` is who the history of a mission names. A
    request id that already has a receipt is refused, never replayed."""
    kept = {}

    def reviewed(authority):
        preview, intent = _reviewed(package, fleet, target, values, request_id, authority)
        if intent["set"] != values or _review_of(request_id, intent) != review:
            raise MissionError("The team or the approval changed. Look at it again.", "preview_lapsed")
        if "mission" in values:
            kept.update(before=preview["changes"]["mission"]["old"], after=values["mission"])
        return {**intent, "review": review, "restarts": list(restarts)}

    def replay(_existing):
        raise MissionError("The operation identifier belongs to another change.", "preview_lapsed")

    @contextmanager
    def keeping():
        if kept:
            keep_mission(package, request_id, fleet=fleet, target=target, by=by, **kept)
        with guard():
            yield

    try:
        return _apply_reviewed(package, fleet, request_id, reviewed=reviewed, replay=replay, authorize=authorize,
                               guard=keeping, status=settings_status, refuse=_mission_refusal)
    except UpdateBusyError as exc:
        raise MissionError("A host update is still pending.", "busy") from exc


def reviewed_declaration(package, record):
    """The original and approved bytes, without writing the declaration."""
    edit = record["mission_edit"]
    path, content = reviewed_source(package, record)
    try:
        updated = splice_settings(content, edit["target"], edit["set"])
    except MissionError as exc:
        raise MissionConflict("the change no longer applies to its declaration") from exc
    if _digest(updated) != edit["proposed"]:
        raise MissionConflict("the change differs from its approved declaration")
    return path, content, updated


def check_candidate(current, candidate, rendered, edit, *, package, candidate_source=None):
    """A reviewed change publishes the splice and nothing else; anything more is a conflict."""
    prove_candidate(current, candidate, rendered, edit, package=package, candidate_source=candidate_source,
                    splice=lambda content: splice_settings(content, edit["target"], edit["set"]), names=TEAM_FILES,
                    stays=_stays)
