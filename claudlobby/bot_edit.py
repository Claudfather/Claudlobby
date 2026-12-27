"""Add one more bot to a team that the workspace started, in one reviewed change.

The person asks for a bot as on the screen for a new team: the one it is made from, its name, how it talks and thinks, and
its job where it has none of its own. The team file gains exactly what ``bot add`` writes for that bot
(``bot_add.splice_bot``): its block, and its name in its lead's list and in the group's. The change rides the mission
edit's slot in the update record (``mission_edit`` with ``kind: bot``), so it has the same receipts, archive and refusal
of a render nobody consented to.

What the new bot may do without asking, and what anyone else on the team may do because of it, is read from the finished files:
for the card, and again from the candidate before anything stops (``rights``). A gain that the card has no words for
refuses the change.

A refusal is a ``MissionError`` whose ``code`` is one fixed word: those of a mission and of a bot's name
(``settings_edit``), ``job_text``, ``team_choices.takes_bot``'s, and of ``bot add`` ``bot_waiting``, ``bot_signed_out``,
``recording_off``, ``telegram`` and ``permissions``.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
import re
from uuid import uuid4

import yaml

from .bot_add import _permissions, _unused, _yaml, splice_bot
from .git_update import MissionConflict, UpdateBusyError, UpdateError, _digest, public_mission_outcome
from .mission_edit import (
    MissionError, MissionReceiptMissing, _apply_reviewed, _id, _load, _mission_refusal, _receipt, _review_inputs,
    _review_of, reviewed_source,
)
from .paths import Paths
from .projects_edit import _as_published, _render, _team_files, prove_candidate
from .settings_edit import bot_name
from .team_add import TeamAddRefused, _recording_on, signed_out_bots, waiting_bots
from .team_choices import MODELS, VOICES, ChoicesRefused, free_id, spoken, takes_bot
from .team_from_choices import MARKS, OWN, OneMore, one_more

#: What a person chooses of a bot, all of it.
CHOSEN = frozenset(("from", "name", "voice", "model", "job"))
SETTINGS = ".claude/settings.local.json"
#: The files of the bots already there that one more bot may change, beside the teams' stamps: ``_gained`` says how.
TEAM_FILES = ("bot.conf", "CLAUDE.md", SETTINGS)
#: What the card says of a bot that may do more once the new one is there (``_looks_after``).
LOOKS_AFTER = "Start, stop and look after the new bot."
#: Why a team takes no bot from the workspace (``team_choices.takes_bot``).
_TAKES_NONE = {"made_another_way": "This team was made another way. Add the bot with claudlobby bot add.",
               "works_alone": "This bot works alone. A team with a lead can take more bots.",
               "one_job": "The bots of this team all work on one thing, and aren't told how to share several jobs.",
               "full": "This team has the most bots it can have."}


def valid(wanted):
    """Whether this is a bot that can be asked for: every field, each of its kind. Says nothing of its words."""
    return (type(wanted) is dict and wanted.keys() == CHOSEN
            and all(type(wanted[key]) is str for key in CHOSEN - {"voice"}) and wanted["from"] in MARKS
            and (wanted["voice"] is None or type(wanted["voice"]) is str and wanted["voice"] in VOICES)
            and wanted["model"] in MODELS and (wanted["from"] == OWN or wanted["job"] == ""))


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
    entry: dict
    chosen: OneMore
    paths: Paths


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


def _joining(package, fleet, wanted):
    """The change as it would be made now, or its refusal. Renders nothing."""
    if not valid(wanted):
        raise MissionError("Select one bot.")
    snapshot, path, content = _review_inputs(package, fleet)
    item, root = snapshot["fleets"][fleet], package.installation.data_root
    team = _load(path, content, item["projects"])
    if team.name != fleet:
        raise MissionError("The selected team declaration changed.")
    takes = takes_bot(yaml.safe_load(content)["fleet"])
    if takes != "yes":
        raise MissionError(_TAKES_NONE[takes], takes)
    chosen = _chosen(package, wanted)
    bot_name(chosen.bot.name, team)
    paths = Paths(root, package=package, fleet_dir=None if path.parent == root else path.parent)
    if held := waiting_bots(snapshot):
        raise MissionError("At a Claude usage limit: " + ", ".join(held), "bot_waiting")
    if refused := signed_out_bots(snapshot):
        raise MissionError("Signed out of Claude: " + ", ".join(refused), "bot_signed_out")
    _recording_on(paths, team, "bot")
    name = _short_name(package, team, chosen, paths)
    entry = chosen.entry(team.manager)
    updated = splice_bot(content, name, entry)
    new = _load(path, updated, item["projects"])
    if (new.name, new.manager, set(new.bots)) != (fleet, team.manager, {*team.bots, name}):
        raise MissionError("The team file can't be read as this change needs it.", "team_file_edited")
    return _Joining(snapshot, path, item["projects"], content, updated, new, name, entry, chosen, paths)


def _looks_after(rule, name):
    """Whether this is one of the lead's rules for one bot by its name: to look at it, stop it and start it."""
    return re.fullmatch(rf"Bash\(claudlobby --json bot (?:session|logs|handoff|interrupt|compact|start|stop|restart) "
                        rf"{re.escape(name)}(?: --[a-z]+| \*)*\)", rule) is not None


def _reader(builder):
    return lambda file: builder.contents[builder.changes[str(file)].after["sha256"]]


def _only_named(before, after, line):
    """Whether a bot is told the same ``after`` as ``before``, but for the ``line`` that says what people call the new one.
    The first typed name of a team brings the sentence above the names with it."""
    from .composer import NAMES_SAID

    was, now = before.decode().split("\n"), after.decode().split("\n")
    if now != was and line and NAMES_SAID in now:
        first = at = now.index(NAMES_SAID)
        while now[at] != line and at + 1 < len(now) and now[at + 1].startswith("  - "):
            at += 1
        if now[at] == line:
            now = now[:first if NAMES_SAID not in was else at] + now[at + 1:]
    return now == was


def _gained(before, after, home, name, folder, lead, line=None):
    """What the bot in ``home`` may do more once ``name``, with its own ``folder``, is there: its new allow rules, from its
    files as they are rendered ``before`` and ``after``. ``line`` is what anybody else is told of the new bot: how people
    call it. Raises for a change that nobody is told of."""
    def settings(read):
        value = json.loads(read(home / SETTINGS))
        return value, *(value.get("permissions", {}).pop(key, []) for key in ("allow", "deny"))

    def conf(read):
        return [line for line in read(home / "bot.conf").split(b"\n") if not line.startswith(b"export FLEET_MANIFEST_SHA256=")]

    (rest, allow, deny), (new_rest, new_allow, new_deny) = settings(before), settings(after)
    more = [rule for rule in new_allow if rule not in allow]
    # The new bot's folder is closed to the others, as theirs are to it.
    closed = [f"{tool}(/{folder}/**)" for tool in ("Read", "Edit")]
    if (rest != new_rest or conf(before) != conf(after) or [rule for rule in new_allow if rule in allow] != allow
            or [rule for rule in new_deny if rule not in closed] != deny or not set(closed) <= set(new_deny)
            or not lead and (more or not _only_named(before(home / "CLAUDE.md"), after(home / "CLAUDE.md"), line))
            or not all(_looks_after(rule, name) for rule in more)):
        raise TeamAddRefused("permissions", f"With {name}, another bot's rules change in a way this can't say.", [name])
    return more


def _rights(prior, spliced, team, name, paths):
    """``(digest, {bot: its new allow rules})``: what the new bot may do, and what each of the others gains, from the
    team's files as they are rendered without the bot (``prior``) and with it. One render gives one digest. What the new
    bot is told is in it too."""
    from .composer import name_line

    before, after = _reader(prior), _reader(spliced)
    line = name_line(f"`{name}`", team.bots[name].display_name)
    homes = {bot: Path(spliced.effects["bot_paths"][f"{team.name}/{bot}"][0]) for bot in team.bots}
    folder = homes.pop(name)
    _permissions(folder, after, team.bots[name], paths)
    gains = {bot: _gained(before, after, home, name, folder, bot == team.manager, line) for bot, home in homes.items()}
    bound = [{file: _digest(after(folder / file)) for file in TEAM_FILES}, gains]
    return _digest(json.dumps(bound, sort_keys=True).encode()), {bot: rules for bot, rules in gains.items() if rules}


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
    if not _as_published(prior, published, _team_files(prior.effects, team.name, TEAM_FILES)):
        raise MissionError("The team has unpublished changes. Review those before recomposing.", "team_file_edited")
    if validate(team, joining.paths, migration_reader=claudron_compat.vault_migration_reader()).has_errors:
        raise MissionError("The team file would not be valid with this bot.")
    return _rights(prior, _render(package, snapshot, joining.path, joining.content, joining.updated), team, joining.name,
                   joining.paths)


def _intent(joining, rights, authority):
    return {"kind": "bot", "fleet": joining.team.name, "name": joining.name, "entry": _yaml(joining.entry), "rights": rights,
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


def preview_unlabelled(package, fleet, wanted):
    """Review one new bot with reads only, for an approval whose label is known only once it is given.

    Returns ``({fleet, request_id, lead, others, **OneMore.card}, rights, review)``. ``others`` has each bot that may do
    more from then on, with what. ``rights`` is for ``apply_bot``; ``review(authority)`` is the review that this preview
    has under that label: it binds the published configuration, the declaration before and after, the bot, what
    everybody may do and the label."""
    request_id = str(uuid4())
    joining = _refusing(_joining, package, fleet, wanted)
    rights, gains = _refusing(_checked_rights, package, joining)
    card = _refusing(joining.chosen.card, joining.team, joining.name, joining.paths)
    preview = {"fleet": fleet, "request_id": request_id, "lead": joining.team.manager, **card,
               "others": [{"bot": bot, "can": [LOOKS_AFTER]} for bot in sorted(gains)]}
    return preview, rights, lambda authority: _review_of(request_id, _intent(joining, rights, authority))


def bot_status(package, fleet, request_id):
    kept = _receipt(package.installation, fleet, _id(request_id))
    if kept is None or kept.get("kind") != "bot":
        raise MissionReceiptMissing("The host has no new bot with that identifier for this team.")
    return public_mission_outcome(kept)


def apply_bot(package, fleet, wanted, request_id, rights, review, *, authorize, guard=nullcontext):
    """Dispatch one reviewed new bot, and return its receipt.

    ``authorize()`` returns the approval's label, the same at both calls under the update lock, or raises; ``guard`` is
    what else must hold there, just before the change is reserved. The bot is worked out anew from the computer as it is; ``rights``
    is the preview's, which ``check_candidate`` works out anew from the candidate. A request id that already has a
    receipt is refused, never replayed."""
    def reviewed(authority):
        intent = _intent(_refusing(_joining, package, fleet, wanted), rights, authority)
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


def _spliced(content, edit):
    return splice_bot(content, edit["name"], yaml.safe_load(edit["entry"]))


def reviewed_declaration(package, record):
    """The original and approved bytes, without writing the declaration."""
    edit = record["mission_edit"]
    path, content = reviewed_source(package, record)
    try:
        updated = _spliced(content, edit)
    except TeamAddRefused as exc:
        raise MissionConflict("the new bot no longer fits its team's declaration") from exc
    if _digest(updated) != edit["proposed"]:
        raise MissionConflict("the team with the new bot differs from its approved declaration")
    return path, content, updated


def check_candidate(current, candidate, rendered, edit, *, package, candidate_source=None):
    """The candidate brings exactly the approved bot, and everybody may do exactly what was approved; anything else is a
    conflict."""
    def approved(prior, spliced):
        item = current["fleets"][edit["fleet"]]
        path, root = Path(item["manifest"]), package.installation.data_root
        team = _load(path, _spliced(item["fleet"].encode(), edit), item["projects"])
        paths = Paths(root, package=package, fleet_dir=None if path.parent == root else path.parent)
        if _rights(prior, spliced, team, edit["name"], paths)[0] != edit["rights"]:
            raise MissionConflict("what the bots may do differs from what was approved")

    prove_candidate(current, candidate, rendered, edit, package=package, candidate_source=candidate_source,
                    splice=lambda content: _spliced(content, edit), names=TEAM_FILES, joins=edit["name"], proves=approved)
