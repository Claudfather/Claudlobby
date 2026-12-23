"""The keys a fleet's bots use, for `connector keys list` (#3401): where each value comes from, what its last test
answered, and which running bot has another one.

It only reads: it asks no provider, records nothing and holds up no bot. Every part is somebody else's: what a bot
needs and gets is `credentials.declared_and_resolved`, what tests it is `key_checks.plan_fleet`, the last answer is
`key_problems.last_run`, and what a running bot has is `connector_changes.Look`. Nothing here prints.

What is not known is said to be. A bot that was not seen is never one that is up to date, and an answer recorded for
another place says nothing of the value that is there now.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
import os
from pathlib import Path
import shlex

from .claude_signin import signed_out
from .command_result import CommandFailure
from .config import TELEGRAM_PLUGIN_TOKEN_VAR
from .connector_changes import (ANOTHER, NEW, NONE, SETTINGS, UNSEEN, Look, _channel_file, _is_stopping, in_settings,
                                restart_command, what_it_has)
from .credentials import declared_and_resolved, unset
from .env_tiers import IN_FLEET_YAML
from .key_checks import SIGN_IN, TOOL_FILE, Answer, _bot_value, channel_token, plan_fleet
from .key_problems import RecordUnusable, group_results, last_run
from .operation_context import resolve_operation_scope

#: The ``.env`` in the folder of a bot's Telegram channel, as `key_checks.KeyResult.level` has it.
CHANNEL = "channel"
#: The levels in the order they are listed in. "" is a value that nothing gives.
LEVELS = ("host", "root", "fleet", "bot", *IN_FLEET_YAML, CHANNEL, SETTINGS, "")
CURRENT = "current"
#: What Claude signs in with when its session has it, in Claude's own order. With none of them it is the account.
_CLAUDES = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
ELSEWHERE = "the last test was of a value from another place"


@dataclass(frozen=True)
class Source:
    """What gives a bot a value, and the value, which stays in memory."""

    level: str
    file: Path | None = None
    #: The bot, where no other one can have this value.
    owner: str = ""
    value: str = field(default="", repr=False)
    #: Why it is not known what a bot gets from there, or None.
    unclear: str | None = None
    #: The level whose value an empty line hides, or "".
    hides: str = ""

    @property
    def set(self) -> bool | None:
        """Whether there is a value: None when that is not known."""
        return bool(self.value) or (None if self.unclear else False)


@dataclass(frozen=True)
class LastTest:
    #: works, failing, unverified, never_tested, not_checked or not_known.
    state: str
    result: str = ""
    detail: str = ""
    at: datetime | None = None
    #: The key whose test uses this value, when it has none of its own.
    tested_with: str | None = None


@dataclass(frozen=True)
class User:
    """One bot that uses a key, and whether it runs with the value that its files give it now."""

    bot: str
    #: current, another, none, not_running or not_known.
    runs_with: str
    seen: bool
    stopping: bool


@dataclass
class Row:
    """One key from one source."""

    key: str
    source: Source
    used_for: set[str] = field(default_factory=set)
    #: The key that its bots have in the place of this one.
    instead: str | None = None
    users: list[User] = field(default_factory=list)
    test: LastTest | None = None


@dataclass
class SignIn:
    """What bots sign in with that is no key of theirs: this computer's GitHub sign-in, or Claude's."""

    service: str
    source: Source
    #: The variable that has it, or "" for an account.
    name: str
    bots: list[str]
    #: The command that signs in, or what to do; "" when that is not known.
    how: str
    #: What to know about ``how``, or "".
    note: str = ""
    test: LastTest | None = None
    #: The bots that Claude refused, by their own records, each with since when in UTC, or None when that is not known.
    refused: dict[str, str | None] = field(default_factory=dict)


@dataclass
class Listing:
    fleet: str
    rows: list[Row]
    sign_ins: list[SignIn]
    #: What cannot be listed: each tool that cannot be read, by its bot, with why.
    unread: dict[tuple[str, str], str]
    #: Why the last answers cannot be read, or None.
    unrecorded: str | None

    def restart(self, row: Row, user: User) -> str | None:
        """The command that gives ``user`` the value of ``row``, when it was seen without that and is not stopping."""
        wants = row.source.set and user.runs_with in (ANOTHER, NONE) and not user.stopping
        return restart_command(self.fleet, user.bot) if wants else None


def read_listing(*, root: Path, fleet: str | None, bot: str | None = None) -> Listing:
    """The keys of the fleet's bots, or of ``bot`` alone. Raises ``credentials.DeclarationsUnreadable`` or
    ``env_tiers.ResolverUnavailable`` when it cannot tell which keys there are; any other part that cannot be read
    is said to be, beside the rest."""
    context, origin = resolve_operation_scope(root=root, fleet=fleet)
    paths, config = context.paths, context.fleet
    if origin is not None and origin.fleet.name != config.name:
        raise CommandFailure("conflict", "a bot can list the keys of its own fleet only")
    if bot is not None and bot not in config.bots:
        raise CommandFailure("not_found", f"{config.name} has no bot by that name",
                             hint=f"its bots are {', '.join(sorted(config.bots))}")
    bots = sorted(config.bots) if bot is None else [bot]
    # The order of `KeyChange.look`: the stops, the sessions, the files, and the sessions again.
    stopping = {one for one in bots if _is_stopping(paths.root, paths.bot_runtime(one))}
    look = Look(paths.root, config.name)
    declared = declared_and_resolved(config, paths)
    plan = plan_fleet(paths, config, declared=declared)
    last, unrecorded = None, None
    try:
        last = last_run(paths.root, config.name)
    except RecordUnusable as exc:
        unrecorded = str(exc)
    except Exception as exc:  # noqa: BLE001 - the keys are listed whatever the Plane does
        unrecorded = type(exc).__name__

    rows: dict[tuple, Row] = {}
    uses: list[tuple[Row, str]] = []
    unread = {}
    for one in bots:
        needs, values = declared[one]
        unread |= {(one, tool): why for tool, why in getattr(needs, "unread", {}).items()}
        targets = {target.key: target for target in plan.targets
                   if target.bot == one and target.level != TOOL_FILE and target.key != SIGN_IN}
        names = {need.name for need in needs} | set(targets) | {
            name for target in targets.values() for name in target.reads if not unset(values.get(name))}
        for name in names:
            source = _source(context, plan, one, name, values, targets.get(name))
            row = rows.setdefault((name, source.level, source.file, source.owner), Row(name, source))
            row.used_for |= _used_for(name, needs, targets.values())
            other = plan.instead.get((one, name))
            if other is not None and not unset(values.get(other)):
                row.instead = other
            uses.append((row, one))
    missed = look.missed()
    for row, one in uses:
        who = config.name, one
        why = missed.get(who, UNSEEN)
        row.users.append(User(one, why or _runs_with(look.had[who], row), not why, one in stopping))
    for row in rows.values():
        if row.source.set is not False:
            row.test = _last_test(row.key, [user.bot for user in row.users], row.source.level, plan, last, unrecorded)
    signed = [*_github(plan, bots, last, unrecorded), *_claude(context, plan, declared, bots)]
    return Listing(config.name, sorted(rows.values(), key=_order), signed, unread, unrecorded)


def _order(row: Row):
    return row.key, LEVELS.index(row.source.level), str(row.source.file or ""), row.source.owner


def _source(context, plan, bot: str, name: str, values, target=None) -> Source:
    """What gives ``bot`` its value for ``name``. ``values`` is what its levels and fleet.yaml give it, and
    ``target`` its own test."""
    found = values.get(name)
    if (given := in_settings(context, bot, name)) is not None:
        return Source(SETTINGS, given[0], value=given[1], hides=found.tier if found is not None and found.value else "")
    own = target is not None and target.service == "telegram" and name == TELEGRAM_PLUGIN_TOKEN_VAR
    if target is not None and target.level == CHANNEL or own and unset(found):
        settings = context.fleet.bots[bot]
        token = channel_token(settings)
        return Source(CHANNEL, _channel_file(settings), bot, token or "",
                      "that file cannot be read" if token is None else None)
    hides = (found.blanked_upstream or ("",))[-1] if found is not None else ""
    if found is not None and found.tier in IN_FLEET_YAML:
        return Source(found.tier, context.paths.fleet_yaml, bot, found.value, hides=hides)
    value, unclear = _bot_value(plan.session, values, name), None
    if isinstance(value, Answer):
        unclear = None if value.result == "missing" else value.detail
        value = found.value if unclear and found is not None else ""
    if found is None:
        return Source("", value=value, unclear=unclear)
    return Source(found.tier, found.path, bot if found.tier == "bot" else "", value, unclear, hides)


def _used_for(name: str, needs, targets) -> set[str]:
    """What declares ``name``, by its own name. For one that only a key's test reads, that key's service."""
    said = {_label(need.origin) for need in needs if need.name == name}
    said |= {"Telegram" for target in targets if target.key == name and target.service == "telegram"}
    return said or {target.service for target in targets if name in target.reads}


def _label(origin: str) -> str:
    kind, _, what = origin.partition("/")
    return {"telegram": "Telegram", "tool": f"the tool {what}", "project": f"project {what}",
            "git_credentials": f"git pushes to {what}"}.get(kind, what)


def _runs_with(had: dict[str, str], row: Row) -> str:
    """What a session with ``had`` has of the value that ``row`` gives its bot now."""
    if row.source.level in (SETTINGS, CHANNEL):
        return UNSEEN  # each is read by Claude or the channel itself, so the session does not show it
    has = what_it_has(had, row.key, row.source.value, (), False).has
    return CURRENT if has == NEW else UNSEEN if row.source.unclear else has


def _last_test(name: str, bots, level: str, plan, last, unrecorded) -> LastTest:
    """What the last test of this value answered. Only an answer recorded for the place that the value is in now
    counts; when it was changed there since, by hand, only the time of the test can tell."""
    if level == SETTINGS:
        return LastTest("not_checked", detail="the key check does not read a Claude settings file")
    ours = [target for target in plan.targets if target.bot in bots]
    tests = [one for one in ours if one.key == name] or [one for one in ours if name in one.reads]
    if not any(one.checked for one in tests):
        said = {one.answer.detail.removeprefix("Not checked: ") for one in tests if one.answer is not None}
        return LastTest("not_checked", detail=min(said, default=""))
    if unrecorded:
        return LastTest("not_known")
    recorded = {(row.bot, row.key): row for row in last.results if row.checked} if last is not None else {}
    now = {(one.bot, one.key): one.level for one in tests if one.checked and (one.bot, one.key) in recorded}
    rows = {who: recorded[who] for who, at in now.items() if recorded[who].level == at}
    if not rows:
        return LastTest("never_tested", detail=ELSEWHERE if now else "")
    # One answer for the value: a failing one before one that is not known, and that before one that works.
    group = min(group_results([replace(row, part_of=None) for row in rows.values()]),
                key=lambda one: ("failing", "unverified", "works").index(one.state))
    same = [who for who, row in rows.items() if row.key == group.key and row.result == group.result]
    main = next((rows[who].part_of for who in same if rows[who].part_of), group.key)
    return LastTest(group.state, group.result, group.detail, max(last.times[who] for who in same),
                    None if main == name else main)


def _github(plan, bots, last, unrecorded) -> list[SignIn]:
    """This computer's GitHub sign-in, when one of ``bots`` uses it."""
    users = [target.bot for target in plan.targets if target.key == SIGN_IN and target.bot in bots]
    return [SignIn("github", Source("computer"), "", users, "gh auth login",
                   test=_last_test(SIGN_IN, users, "computer", plan, last, unrecorded))] if users else []


def _claude(context, plan, declared, bots) -> list[SignIn]:
    """What Claude signs these bots in with, one entry per place that has it."""
    from .composer import account_settings_path

    found: dict[tuple, SignIn] = {}
    for bot in bots:
        settings, name = context.fleet.bots[bot], ""
        folder = account_settings_path(settings, context.fleet, context.paths).parent
        # start-bot.sh gives Claude no folder for the usual one of the default account, which is not the same to Claude.
        given = None if settings.account == "default" and folder == Path.home() / ".claude" else folder
        source, (how, note) = Source("account", folder), _account_command(given)
        for one in _CLAUDES:
            if (at := _source(context, plan, bot, one, declared[bot][1])).set is not False:
                name, source, how, note = one, at, _new_line(context, one, at) if at.file else "", ""
                break
        signed = found.setdefault((name, source.level, source.file, source.owner, given if not name else None),
                                  SignIn("claude", source, name, [], how, note))
        signed.bots.append(bot)
        if (refused := signed_out(context.paths.bot_runtime(bot))) is not None:
            signed.refused[bot] = refused["since"]
    return list(found.values())


def _account_command(given: Path | None) -> tuple[str, str]:
    """The command that signs in the account whose folder a bot is ``given``, or the usual one for None, and a note
    when the person's own Claude uses another: a plain `claude auth login` would then sign in that one."""
    usual, own = Path.home() / ".claude", os.environ.get("CLAUDE_CONFIG_DIR")
    before = f"CLAUDE_CONFIG_DIR={shlex.quote(str(given))} " if given else "env -u CLAUDE_CONFIG_DIR " if own else ""
    theirs, mine = given or usual, Path(own or usual).expanduser()
    return f"{before}claude auth login", "" if mine == theirs else (
        f"that is not the account claude uses in this terminal, which is in {mine}")


def _new_line(context, name: str, source: Source) -> str:
    """How to replace a sign-in that is a variable: that wins over an account, so `claude auth login` changes nothing."""
    apply = " and apply that with `claudlobby host update apply`" if source.level in IN_FLEET_YAML else ""
    where = f"the line for {name} in {source.file}{apply}; a bot reads it when it starts"
    if name != _CLAUDES[-1]:
        return f"make a new one in the Claude Console and put it in {where}"
    how = f"run `claude setup-token` and put what it prints in {where}"
    if source.file == context.paths.root / ".env" and _page_signs_in(context.paths):
        return f"on this computer's setup page, when it offers a new sign-in; or {how}"
    return how


def _page_signs_in(paths) -> bool:
    """Whether the setup page can save a new Claude sign-in on this computer (``provider.link`` of ``owner_setup``)."""
    try:
        from .plane.owner_setup import _linux
        from .plane.owner_source import STARTED, start_state

        return _linux() and start_state(paths.root, paths.package.installation) in STARTED
    except Exception:  # noqa: BLE001 - then the other way is named, which always works
        return False

