"""Plan and start one more bot in a team this computer already runs.

The same two steps as ``team_add``, on the same record: ``plan_bot`` only reads, and ``start_bot`` starts
exactly the plan its ``review`` came from. The team's file keeps its bytes until the updater publishes it
with the bot, so a refused start leaves nothing behind. The lead gains the bot in the lists it already keeps.

Refusals are ``team_add.TeamAddRefused``. Besides that module's codes: ``no_team``, ``bot_file``,
``bot_taken``, ``name_used`` (an earlier bot had it), ``other_lead``, ``telegram`` (the bot would start with it),
``team_file_edited`` (written in a way this can't add to) and ``permissions`` (the finished bot would skip the
permission check, or what it may do can't be told) and ``runtime_held`` (no approval for this runtime).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import sqlite3

import yaml

from . import agent_cli
from .active_config import context_from_plan
from .config import load_fleet_snapshot, telegram_handle
from .config_plan import LevelUnopened, read_rendered
from .context import Context
from .git_update import AdditionLapsed, UpdateError, _digest, _redacted, read_update, start_addition
from .mission_edit import MissionError, _key
from .paths import Paths
from .plane.db import connect_ro, db_file
from .plane.identity import lookup
from .projects_edit import _line_after, _render
from .published_state import ChangesNotLive
from .team_add import (TeamAddRefused, _at_rest, _not_live, _parsed, _plan_changed, _ready, _recording_on, _restarts,
                       _saved)

NAME = re.compile(r"[a-z][a-z0-9_-]*")
#: An allow rule for every command.
_ANY_COMMAND = re.compile(r"\*|Bash(\([\s:*]*\))?")
_SKIPS = "it would start without the permission check, by its own settings or the team's defaults."
_CHECKED_MODES = frozenset({"default", "acceptEdits", "plan", "auto", "dontAsk"})
#: The start options known to leave the permission check alone: the ones the composer writes, and a few more.
_ALONE = frozenset({"--remote-control", "--verbose", "--no-chrome", "--disable-slash-commands", "--strict-mcp-config"})
_WITH_VALUE = frozenset({"--permission-mode", "--model", "--effort", "--fallback-model"})
#: start-bot.sh puts the options in a shell line as they are, so a value holds no character the shell acts on.
_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@,+\[\]-]*")


def _entry(content):
    """The bot's name and settings, as its file declares them."""
    try:
        entry = yaml.safe_load(content)
        plain = isinstance(entry, dict) and json.loads(json.dumps(entry)) == entry
    except (yaml.YAMLError, UnicodeError, TypeError, ValueError, RecursionError):
        plain = False
    if not plain:
        raise TeamAddRefused("bot_file", "The bot file is a list of settings: name, expertise and the others.")
    name = entry.pop("name", None)
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise TeamAddRefused("bot_file", "A bot's name is lowercase letters, digits, hyphens and underscores, "
                             "and starts with a letter.")
    if "manages" in entry:
        raise TeamAddRefused("bot_file", "A new bot can't manage others. Remove manages.")
    if entry.get("hooks"):
        raise TeamAddRefused("permissions", f"{name} can't be added with its own hooks: they run without asking. "
                             "Remove hooks.", [name])
    return name, entry


def _end(node):
    """Where a node's last line of text ends. A block's own end lies past the comments after it."""
    while isinstance(node, yaml.CollectionNode) and node.value and not node.flow_style:
        node = node.value[-1][1] if isinstance(node, yaml.MappingNode) else node.value[-1]
    return node.end_mark.index


def _appended(text, node, name):
    """(where, what) adds ``name`` to one list of names."""
    item = name if yaml.safe_load(name) == name else json.dumps(name)
    if not node.flow_style:
        return _line_after(text, _end(node)), " " * node.start_mark.column + f"- {item}\n"
    if node.value:
        return node.value[-1].end_mark.index, f", {item}"
    return node.start_mark.index + 1, item


def _yaml(value, **options):
    return yaml.safe_dump(value, sort_keys=False, allow_unicode=True, width=float("inf"), **options)


def splice_bot(content, name, entry):
    """The team's file with the bot, every other byte kept, and the parsed result proved to gain only it.

    The bot goes last in ``fleet.bots``, and into two lists: its lead's ``manages`` when the lead has one,
    and ``workers`` of the group that lead manages when there is exactly one.
    """
    try:
        text = content.decode()
        fleet, root = yaml.safe_load(text)["fleet"], _key(yaml.compose(text, Loader=yaml.SafeLoader), "fleet")
        lead, bots = fleet["manager"], _key(root, "bots")
        groups = [group for group, item in (fleet.get("teams") or {}).items() if item.get("manager") == lead]
        lists = [(fleet["bots"][lead], _key(_key(bots, lead), "manages"), "manages")]
        if len(groups) == 1:
            lists.append((fleet["teams"][groups[0]], _key(_key(_key(root, "teams"), groups[0]), "workers"), "workers"))
        if bots.flow_style or name in fleet["bots"]:
            raise ValueError
        block = _yaml({name: entry}, default_flow_style=None)
        pad = " " * bots.start_mark.column
        edits = [(_line_after(text, _end(bots)), "".join(pad + line for line in block.splitlines(keepends=True)))]
        for parent, node, field in lists:
            if parent.get(field) is not None:
                parent[field] = [*parent[field], name]
                edits.append(_appended(text, node, name))
        fleet["bots"][name] = entry
        expected, newline, result = fleet, "\r\n" if "\r\n" in text else "\n", text
        for at, added in sorted(edits, reverse=True):
            before = newline if added.endswith("\n") and at == len(text) and not text.endswith("\n") else ""
            result = result[:at] + before + added.replace("\n", newline) + result[at:]
        parsed = yaml.safe_load(result)
        if parsed == {**yaml.safe_load(text), "fleet": expected}:
            return result.encode()
    except (MissionError, yaml.YAMLError, KeyError, IndexError, TypeError, AttributeError, ValueError, RecursionError):
        pass
    raise TeamAddRefused("team_file_edited", "The team's file is written in a way this can't add a bot to. "
                         "Write its bots, one below the other, and its lists of names plainly.")


def approved_declaration(record):
    """(path, its bytes, its bytes with the approved bot) for the render, which writes none of them."""
    bot = record["addition_scope"]["bot"]
    path = Path(bot["manifest"])
    content = path.read_bytes()
    same = _digest(content) == bot["source"]
    updated = splice_bot(content, bot["name"], yaml.safe_load(bot["entry"])) if same else None
    if not same or _digest(updated) != bot["proposed"]:
        raise UpdateError("the team's file differs from the one the bot was approved for")
    return path, content, updated


def _permission_modes(flags):
    """Every permission mode the start options name. ValueError for an option or value that isn't known."""
    modes, words = [], iter(flags)
    for word in words:
        option, given, value = word.partition("=")
        if option in _ALONE and not given:
            continue
        value = value if given else next(words, "")
        if option not in _WITH_VALUE or not _VALUE.fullmatch(value):
            raise ValueError("unknown start option")
        if option == "--permission-mode":
            modes.append(value)
    return modes


def _fresh_home(paths, bot):
    """A new worker cannot inherit another session's account, hooks or trusted projects."""
    home = agent_cli.for_bot(bot).private_hook_file(paths, bot.bot_id).parent
    if os.path.lexists(home):
        raise TeamAddRefused("folder_taken", f"{bot.bot_id} already has a private Codex home. "
                             "Choose another name.", [bot.bot_id])


def task_limits(may):
    """Describe native task exceptions separately from the sandbox."""
    return (f"The Codex sandbox is read-only with networking off. Allowed task command prefixes include "
            f"{', '.join(may['allow']) or 'none'}. Forbidden prefixes include {', '.join(may['deny']) or 'none'}.")


def _permissions(folder, read, context):
    """Bind the effective permissions to the files read at plan and again before publication."""
    from .composer import _resolve_expertise_permissions

    paths, fleet = context.paths, context.fleet
    bot = fleet.bots[context.bot_id]
    if bot.channels or telegram_handle(bot):
        raise TeamAddRefused("telegram", f"{bot.bot_id} would start with Telegram, which a new bot isn't signed in to, "
                             "so its start would fail. Write channels: [] in its file and leave telegram out. "
                             "Turn Telegram on in the team's file once the bot runs.", [bot.bot_id])

    def refuse(why):
        raise TeamAddRefused("permissions", f"{bot.bot_id} can't be added: {why}", [bot.bot_id])

    if bot.agent_cli == "codex":
        from .codex_config import worker_permissions

        _fresh_home(paths, bot)
        try:
            if folder != paths.bot_runtime(bot.bot_id):
                raise ValueError
            may = worker_permissions(context, read)
            layout = agent_cli.for_bot(bot)
            label = f"{fleet.service_prefix}.{bot.bot_id}"
            files = (*layout.policy_files(paths, bot.bot_id)["settings"], folder / "bot.conf",
                     folder / f"{label}.service", folder / f"{label}.plist")
            binding = [(_digest(data), mode) for data, mode in map(read, files)]
        except (KeyError, ValueError, TypeError, OSError):
            refuse("the Codex policy or startup files differ from the worker's settings or are missing.")
        return {**may, "agent_cli": bot.agent_cli, "binding": binding}
    if bot.agent_cli != "claude":
        refuse("what it may do can't be told from its settings.")
    try:
        lines = read(folder / "bot.conf")[0].decode().splitlines()
        started = next(line for line in lines if line.startswith("CLAUDE_FLAGS="))
        flags = " ".join(shlex.split(started)).removeprefix("CLAUDE_FLAGS=").split()
        settings, mode = read(folder / ".claude/settings.local.json")
        allow = json.loads(settings).get("permissions", {}).get("allow", [])
    except (KeyError, StopIteration, ValueError, AttributeError, TypeError):
        refuse("what it may do can't be told.")
    if "--dangerously-skip-permissions" in flags:
        refuse(_SKIPS)
    try:
        modes = _permission_modes(flags)
    except ValueError:
        refuse("what it may do can't be told: it, or its team's defaults, has a start option or value "
               "this command doesn't know.")
    if not modes or set(modes) - _CHECKED_MODES:
        refuse(_SKIPS)
    every = any(map(_ANY_COMMAND.fullmatch, allow))
    if every and not any(map(_ANY_COMMAND.fullmatch, _resolve_expertise_permissions(bot, paths)[0])):
        refuse("its settings let it run any command, which its job doesn't.")
    may = {"mode": modes[-1], "every_command": every, "allow": allow, "flags": flags}
    if bot.system_defaults.hooks:
        # Bind the exact settings reviewed, including the executable hook entries.
        may["binding"] = (_digest(settings), mode)
    return may


def _unused(package, team, name, folder):
    """No earlier bot had the name: its folder would hand over its keys, its handoff and its stop, and its
    identity its tasks and messages."""
    if os.path.lexists(folder):
        raise TeamAddRefused("folder_taken", f"{folder} already exists, from an earlier bot named {name}. "
                             "Move it away, or choose another name.", [name])
    try:
        connection = connect_ro(db_file(package.installation.data_root))
        try:
            known = lookup(connection, "bot_instance", f"bot:{team}/{name}")
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as exc:
        raise TeamAddRefused("busy", "This computer's records can't be read.") from exc
    if known:
        raise TeamAddRefused("name_used", f"{team} had a bot named {name} before, and its tasks and messages are "
                             "still kept under that name. Choose another name.", [name])


def _codex_worker(context):
    """Check the proposed worker before asking the updater for a publishable render."""
    from .codex_config import settings_holds
    from .codex_startup import validate_session
    from .composer import InstructionLimitExceeded
    from .config_staging import fleet_switches, preview_bot

    paths, fleet = context.paths, context.fleet
    bot = fleet.bots[context.bot_id]
    _fresh_home(paths, bot)
    try:
        staged = preview_bot(context, bot, fleet_switches(context))
    except InstructionLimitExceeded as exc:
        holds, detail = (*settings_holds(bot, fleet, paths), "AGENTS.md"), str(exc)
    else:
        may = _permissions(paths.bot_runtime(bot.bot_id), staged.files.__getitem__, context)
        holds = staged.holds
        detail = task_limits(may)
    if holds:
        fields = ["execution adapter qualification (#2149)" if key == "agent_cli" else key for key in holds]
        raise TeamAddRefused(
            "runtime_held", f"{bot.bot_id} would report to {fleet.manager}. Codex startup is blocked by "
            f"{', '.join(fields)}. Check the bot and team defaults. {detail} "
            "Nothing was approved or started.", [bot.bot_id])
    validate_session(fleet, bot.bot_id)
    return may


def _planned_permissions(package, current, paths, source, updated, team, name, *, live):
    path, projects = paths.fleet_yaml, current["fleets"][team]["projects"]
    try:
        fleet, defaults = load_fleet_snapshot(path, updated, None if projects is None else projects.encode())
        context = Context(paths, fleet, defaults, name)
        expected = None
        _unused(package, team, name, paths.bot_runtime(name))
        if fleet.bots[name].agent_cli == "codex":
            expected = _codex_worker(context)
        builder = _render(package, current, path, source, updated)
    except TeamAddRefused:
        raise
    except LevelUnopened:  # it names the file, and that is no change of the plan
        raise
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RuntimeError) as exc:
        if not live:  # the plan rendered it, so something here changed since
            raise _plan_changed() from exc
        raise TeamAddRefused("bot_file", f"The bot's settings are not valid: {_redacted(str(exc))[:500]}") from exc
    folder = Path(builder.effects["bot_paths"][f"{team}/{name}"][0])
    if folder != paths.bot_runtime(name):
        raise _plan_changed()

    def read(file):
        after = builder.changes[str(file)].after
        return builder.contents[after["sha256"]], after["mode"]

    may = _permissions(folder, read, context)
    if expected is not None and expected != may:
        raise _plan_changed()
    return may


def _rendered_permissions(package, team, name):
    """The same from the render the updater is about to publish."""
    root = package.installation.data_root
    rendered = read_rendered(root, read_update(package.installation)["candidate_render"])
    context = context_from_plan(rendered, team, bot=name, package=package)
    changes = {change.target: change for change in rendered.changes}

    def read(file):
        change = changes[str(file)]
        return rendered.content(change), change.after["mode"]

    return _permissions(Path(rendered.effects["bot_paths"][f"{team}/{name}"][0]), read, context)


def _review(package, team, content, *, live=True):
    """The plan, the addition it starts and what its ``review`` binds, as ``team_add._review``."""
    current = _at_rest(package)
    name, entry = _entry(content)
    if team not in current["fleets"]:
        raise TeamAddRefused("no_team", f"This computer runs no team named {team}.", [team])
    item = current["fleets"][team]
    path, source = Path(item["manifest"]), item["fleet"].encode()
    fleet = yaml.safe_load(source)["fleet"]
    if name in fleet["bots"]:
        raise TeamAddRefused("bot_taken", f"{team} already has a bot named {name}.", [name])
    if entry.setdefault("reports_to", fleet["manager"]) != fleet["manager"]:
        raise TeamAddRefused("other_lead", f"A new bot reports to the team's lead, {fleet['manager']}.", [name])
    root = package.installation.data_root
    paths = Paths(root, package=package, fleet_dir=None if path.parent == root else path.parent)
    _recording_on(paths, _parsed(path, source), "bot")
    settings = _ready(package, current, live=live)
    updated = splice_bot(source, name, entry)
    may = _planned_permissions(package, current, paths, source, updated, team, name, live=live)
    scope = {"manifest": str(path), "source": _digest(source), "proposed": _digest(updated),
             "fleet": team, "name": name, "entry": _yaml(entry)}
    plan = {"team": team, "lead": fleet["manager"], "bot": name, "entry": entry, "mode": may["mode"],
            "every_command": may["every_command"], **_restarts(current)}
    if may.get("agent_cli") == "codex":
        plan["permissions"] = {key: value for key, value in may.items() if key != "binding"}
    bound = {"bot": scope, "config": current["fingerprint"], "revision": package.source_revision,
             "settings": settings, "restart": plan["restart"], "may": may}
    return {**plan, "review": _digest(json.dumps(bound, sort_keys=True).encode())}, bound


def plan_bot(package, team, content):
    """What adding this bot does, with reads only: its settings, whether it runs commands without asking,
    every bot that restarts, and the ``review`` a start must give back."""
    return _review(package, team, content)[0]


def start_bot(package, team, content, review):
    """Start the planned bot: the same settings, on the same computer state, or nothing (``plan_changed``)."""
    plan, bound = _review(package, team, content, live=False)
    if plan["review"] != review:
        raise _plan_changed()

    def checked():
        if _rendered_permissions(package, team, plan["bot"]) != bound["may"]:
            raise AdditionLapsed("what the bot may do differs from its plan; nothing was started")
    try:
        dispatched = start_addition(package.installation, files={}, bot=bound["bot"], previous_config=bound["config"],
                                    settings=bound["settings"], package=package, checked=checked)
    except ChangesNotLive as exc:
        raise _not_live(exc) from exc
    except AdditionLapsed as exc:
        raise _plan_changed() from exc
    except Exception as exc:
        if _saved(package, {"bot": bound["bot"]}):
            raise TeamAddRefused("start_unconfirmed", "The bot is saved, but its start could not be confirmed. "
                                 "Run host update continue to go on.", [plan["bot"]]) from exc
        raise
    return {**plan, "request_id": dispatched["update"]["request_id"], "job": dispatched["job"]}
