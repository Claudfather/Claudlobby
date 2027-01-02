"""The keys a fleet's bots use, for `connector keys list` (#3401): where each value comes from, what its last test
answered, and which running bot has another one.

It only reads: it asks no provider, records nothing and holds up no bot. Every part is somebody else's: what a bot
needs and gets is `credentials.declared_and_resolved`, what tests it is `key_checks.plan_fleet`, the last answer is
`key_problems.last_run`, the problems that are open are `key_problems.read_record`'s, and what a running bot has is
`connector_changes.Look`. Nothing here prints: the terminal's words and a screen's form of the list are both in
`commands/connector_keys_read.py`.

What is not known is said to be. A bot that was not seen is never one that is up to date, and an answer recorded for
another place says nothing of the value that is there now. Bots share a row only when all of it is true of each.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cache
import os
from pathlib import Path
import shlex

from .claude_signin import refused_session, signed_out
from .command_result import CommandFailure
from .config import TELEGRAM_PLUGIN_TOKEN_VAR
from .connector_changes import (ANOTHER, NEW, NONE, SETTINGS, UNSEEN, Line, Look, _channel_file, _is_stopping, _stops_at,
                                in_settings, lines_giving, refuse_another_teams_bot, restart_command, what_it_has)
from .credentials import declared_and_resolved, unset
from .env_tiers import IN_FLEET_YAML, place
from .github_link import INSTALLATION, KEY, NUMBER
from .github_login import APP, GH_VARIABLES, Login, Logins, named, of_gh, of_git
from .key_checks import (SIGN_IN, TOOL_FILE, Answer, _bot_value, channel_token, plan_fleet, runs_without_token,
                         without_value)
from .key_problems import LastRun, RecordUnusable, group_results, last_run, read_record
from .operation_context import resolve_operation_scope
from .reference_hints import APPLY_SETTINGS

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
    #: For an empty line: every line that gives the bot the name, the one that wins first.
    lines: tuple[Line, ...] = ()
    #: For a line that a bot's shell does not reach: the number of the line that stops it, 0 when that is not known, and
    #: the next line, which the bot then has its value from.
    stops: tuple[int, Line] | None = None

    @property
    def set(self) -> bool | None:
        """Whether there is a value: None when that is not known."""
        return bool(self.value) or (None if self.unclear else False)

    @property
    def sure(self) -> bool:
        """Whether a bot that starts now is known to get this value. Whether an account is signed in is never known."""
        return bool(self.value) and not self.unclear and self.stops is None

    @property
    def skipped(self) -> bool:
        """An empty line that a bot's shell does not reach, so the bot has the value of the next one."""
        return self.set is False and self.stops is not None and not self.stops[1].empty


@dataclass(frozen=True)
class LastTest:
    #: works, failing, unverified, never_tested, not_checked or not_known.
    state: str
    result: str = ""
    detail: str = ""
    at: datetime | None = None
    #: The key whose test uses this value, when it has none of its own.
    tested_with: str | None = None
    #: The bots that this is the answer for, when it is not the one for each that the value is tested for.
    bots: tuple[str, ...] = ()
    #: Another value that the answer says is wrong, by its name, or None.
    at_fault: str | None = None


@dataclass
class User:
    """One bot that uses a key, and whether it runs with the value that its files give it now."""

    bot: str
    stopping: bool
    #: current, another, none, not_running or not_known. None for a sign-in that is no variable, but for a bot whose
    #: session was seen to have one of ``before``: that is another.
    runs_with: str | None = None
    seen: bool = False
    #: The key that the bot has in the place of this one.
    instead: str | None = None
    #: The key that would do in the place of this one, for a bot that has neither.
    enough: str | None = None
    #: The variables that Claude signs in with before it takes this one, when a session has them.
    before: tuple[str, ...] = ()


@dataclass
class Row:
    """One key from one source."""

    key: str
    source: Source
    used_for: set[str] = field(default_factory=set)
    users: list[User] = field(default_factory=list)
    test: LastTest | None = None
    #: What declares it, as a ``RequiredVar.origin`` names it: ``mcp/linear``, ``telegram/writer``. ``used_for`` has the
    #: words for these.
    origins: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Refusal:
    """Claude refused a bot, by the bot's own record."""

    #: Since when, in UTC, or None when that is not known.
    since: str | None
    #: Which sign-in it refused: the "current" one, "another", or "not_known".
    sign_in: str
    #: For "not_known": the newest file saved since the refused session started, or None when that start is not known.
    saved: Path | None = None


@dataclass
class SignIn:
    """What bots sign in with that is no key of theirs: this computer's GitHub sign-in, or Claude's."""

    service: str
    source: Source
    #: The variable that has it, or "" for an account.
    key: str
    #: The command that signs in, or what to do; "" when that is not known.
    how: str
    #: What to know about ``how``, or "".
    note: str = ""
    test: LastTest | None = None
    users: list[User] = field(default_factory=list)
    refused: dict[str, Refusal] = field(default_factory=dict)


@dataclass(frozen=True)
class OnGithub:
    """What one bot signs in to GitHub with."""

    bot: str
    gh: Logins
    git: Logins
    #: That of each GitHub server it has, which is a login beside the two.
    servers: tuple[Login, ...]


@dataclass(frozen=True)
class OwnApp:
    """What the team's own level has of a GitHub App: whether each of its three values is there, and the ``bots`` whose
    number of an App is the team's, so that one which signs in as an App does it as this one. An installation of its own
    makes it no other App. Of those in ``unsure`` that can't be told."""

    number: bool
    installation: bool
    key: bool
    bots: frozenset[str] = frozenset()
    unsure: frozenset[str] = frozenset()


@dataclass
class Listing:
    fleet: str
    rows: list[Row]
    sign_ins: list[SignIn]
    github: list[OnGithub]
    #: What cannot be listed: each tool that cannot be read, by its bot, with why.
    unread: dict[tuple[str, str], str]
    #: Why the last answers cannot be read, or None.
    unrecorded: str | None
    #: The bot that leads the team, and the one that asked for this list, or None.
    manager: str = ""
    asked_by: str | None = None
    #: The key problems that are open, each by ``KeyResult.problem`` with its newest record. None: they cannot be read, or
    #: no screen asks.
    problems: dict[str, dict] | None = None
    #: The answers that ``rows`` have their last tests from, or None.
    last: LastRun | None = field(default=None, repr=False)
    #: None when it can't be told, as with a file of the team that can't be read, and where no screen asks.
    app: OwnApp | None = None
    #: The team that this is the list of: its settings, and where its files and the catalog of connectors are.
    context: object = field(default=None, repr=False)

    def restart(self, row: Row | SignIn, user: User) -> str | None:
        """The command that gives ``user`` the value of ``row``, when it was seen without that and is not stopping."""
        wants = row.source.sure and user.runs_with in (ANOTHER, NONE) and not user.stopping
        return restart_command(self.fleet, user.bot) if wants else None


def in_words(level: str, owner: str = "", file: object = "fleet.yaml") -> str:
    """Where a value comes from, by the level of a listing or of the key check: "the team", or "writer itself"."""
    if level in IN_FLEET_YAML:
        return f"the {place(level, owner, file)}"
    return {"host": "this computer", "root": "this installation", "fleet": "the team", "bot": f"{owner} itself",
            CHANNEL: f"the Telegram channel of {owner}", SETTINGS: "a Claude settings file"}[level]


def read_listing(*, root: Path, fleet: str | None, bot: str | None = None, screen_s: float | None = None) -> Listing:
    """The keys of the fleet's bots, or of ``bot`` alone. Raises ``credentials.DeclarationsUnreadable`` or
    ``env_tiers.ResolverUnavailable`` when it cannot tell which keys there are; any other part that cannot be read
    is said to be, beside the rest.

    ``screen_s`` is for a screen's form of the list. It is how long the look at the sessions may take, less than at a
    terminal: a bot whose session doesn't answer in that time was not seen. The listing then also has what only that form
    says, and a connector's file that holds something else than keys is skipped, for the form to name."""
    context, origin = resolve_operation_scope(root=root, fleet=fleet)
    paths, config = context.paths, context.fleet
    if origin is not None and origin.fleet.name != config.name:
        raise CommandFailure("conflict", "a bot can list the keys of its own fleet only")
    refuse_another_teams_bot(config, bot)
    bots = sorted(config.bots) if bot is None else [bot]
    # The order of `KeyChange.look`: the stops, the sessions, the files, and the sessions again.
    stopping = {one for one in bots if _is_stopping(paths.root, paths.bot_runtime(one))}
    look = Look(paths.root, config.name, *(() if screen_s is None else (screen_s,)))
    declared = declared_and_resolved(config, paths, **({} if screen_s is None else {"skip_unusable": True}))
    plan = plan_fleet(paths, config, declared=declared)
    last, unrecorded, problems = None, None, None
    try:
        last = last_run(paths.root, config.name)
    except RecordUnusable as exc:
        unrecorded = str(exc)
    except Exception as exc:  # noqa: BLE001 - the keys are listed whatever the Plane does
        unrecorded = type(exc).__name__
    if screen_s is not None and unrecorded is None:
        with suppress(Exception):  # as above, and None says that they are not known
            problems = {identity: episode.data for identity, episode in
                        read_record(paths.root, config.name, samples=False).problems.items() if episode.open}

    stops_at = cache(_stops_at)
    rows: dict[tuple, Row] = {}
    unread = {}
    for one in bots:
        needs, values = declared[one]
        unread |= {(one, tool): why for tool, why in getattr(needs, "unread", {}).items()}
        targets = {target.key: target for target in plan.targets
                   if target.bot == one and target.level != TOOL_FILE and target.key != SIGN_IN}
        no_token = runs_without_token(config.bots[one])  # by design, so none is missing
        names = {need.name for need in needs
                 if not (no_token and need.origin.startswith("telegram/") and unset(values.get(need.name)))}
        names |= set(targets) | {name for target in targets.values() for name in target.reads if not unset(values.get(name))}
        for name in names:
            source = _source(context, plan, one, name, values, stops_at, targets.get(name))
            row = rows.setdefault((name, source), Row(name, source))
            origins = _origins(name, needs, targets.values())
            row.origins |= origins
            row.used_for |= set(map(_label, origins))
            row.users.append(User(one, one in stopping, instead=plan.instead.get((one, name)),
                                  enough=_other_of(plan.neither, one, name)))
    signed = _claude(context, plan, declared, bots, stopping, stops_at, origin is not None)
    # Before the sessions are asked again: a refusal is of one of them.
    refused = {user.bot: (found["since"], *refused_session(bot_dir, [one.source.file] if one.key and one.source.file else ()))
               for one in signed for user in one.users
               if (found := signed_out(bot_dir := paths.bot_runtime(user.bot))) is not None}
    missed = look.missed()
    for row in (*rows.values(), *signed):
        for user in row.users:
            why = missed.get((config.name, user.bot), UNSEEN)
            user.seen = not why
            user.runs_with = _runs_with(look.had[config.name, user.bot], row, user.before) if user.seen else (
                why if row.key else None)  # an account is in no session, so none of it was missed
    for one in signed:
        one.refused = {user.bot: _refusal(user, *refused[user.bot]) for user in one.users if user.bot in refused}
    for row in rows.values():
        if row.source.set is not False:
            row.test = _last_test(row.key, row.users, row.source.level, declared, plan, last, unrecorded)
    signed = [*_github(plan, bots, stopping, last, unrecorded), *signed]
    github = [_on_github(context, plan, one, *declared[one], stops_at) for one in bots]
    app = None
    if screen_s is not None:
        with suppress(Exception):  # the keys are listed whatever this comes to, and None says that it is not known
            app = _own_app(context, declared, plan, stops_at)
    return Listing(config.name, sorted(rows.values(), key=_order), signed, github, unread, unrecorded, config.manager,
                   origin.bot_id if origin is not None else None, problems=problems, last=last,
                   app=app, context=context)


def _order(row: Row):
    return row.key, LEVELS.index(row.source.level), str(row.source.file or ""), row.users[0].bot


def _other_of(neither, bot: str, name: str) -> str | None:
    """The other key of a pair of which ``bot`` has neither, whichever of the two ``name`` is."""
    return next((b if name == a else a for (who, a), b in neither.items() if who == bot and name in (a, b)), None)


def _source(context, plan, bot: str, name: str, values, stops_at, target=None) -> Source:
    """What gives ``bot`` its value for ``name``. ``values`` is what its levels and fleet.yaml give it, and
    ``target`` its own test."""
    found, lines = values.get(name), tuple(lines_giving(context, bot, name, values.get(name)))
    first, empty = next(iter(lines), None), lines if lines and lines[0].empty else ()
    if first is not None and first.level == SETTINGS:
        return Source(SETTINGS, first.file, value=in_settings(context, bot, name)[1], lines=empty)
    own = target is not None and target.service == "telegram" and name == TELEGRAM_PLUGIN_TOKEN_VAR
    if target is not None and target.level == CHANNEL or own and unset(found):
        settings = context.fleet.bots[bot]
        token = channel_token(settings)
        return Source(CHANNEL, _channel_file(settings), bot, token or "",
                      "that file cannot be read" if token is None else None)
    if first is not None and first.level in IN_FLEET_YAML:
        return Source(first.level, first.file, bot, found.value, lines=empty)
    value, unclear = _bot_value(plan.session, values, name), None
    if isinstance(value, Answer):
        unclear = None if value.result == "missing" else value.detail
        value = found.value if unclear and found is not None else ""
    if first is None:
        return Source("", value=value, unclear=unclear)
    # With no other line for the name there is nothing that a bot could have in the place of this one.
    stops = stops_at(first.file, name) if len(lines) > 1 else None
    return Source(first.level, first.file, first.owner, value, unclear, empty, None if stops is None else (stops, lines[1]))


def _origins(name: str, needs, targets) -> set[str]:
    """What declares ``name``, as a ``RequiredVar.origin`` names it. A Telegram token that no declaration names is its
    bot's, and one that only a key's test reads is of that key's service."""
    said = {need.origin for need in needs if need.name == name}
    said |= {f"telegram/{target.bot}" for target in targets if target.key == name and target.service == "telegram"}
    return said or {f"mcp/{target.service}" for target in targets if name in target.reads}


def _used_for(name: str, needs, targets) -> set[str]:
    """The same, by its own name."""
    return set(map(_label, _origins(name, needs, targets)))


def _own_app(context, declared, plan, stops_at) -> OwnApp | None:
    """What the team's own level has of a GitHub App, by the levels of one of its bots: every bot of a team reads that
    level. Of a bot with a level that can't be read, or with a line that may set one of the three in a form nobody here
    can read, nothing is taken: None when that is so of each. Nothing is asked of GitHub, and no value is kept."""
    names = (NUMBER, INSTALLATION, KEY)

    def clear(levels) -> bool:
        return not any(isinstance(said := _bot_value(plan.session, levels, name), Answer) and said.result != "missing"
                       for name in names)

    numbers = {bot: _source(context, plan, bot, NUMBER, values, stops_at) for bot, (_needs, values) in declared.items()}

    def has_the_teams(source: Source) -> bool | None:
        """Whether that is the team's number, or none at all. None when it can't be told, as with a file of the bot's own
        that can't be read, or with a number of its own where no bot shows the team's to compare it with."""
        if source.unclear or source.stops is not None:
            return None
        if source.level == "fleet" or not source.level:
            return True
        if not source.value or not number:
            return False  # an empty line of its own is no App, and the team has no number to share
        teams = next((its.value for its in numbers.values() if its.level == "fleet" and its.sure), None)
        return None if teams is None else source.value == teams

    each = (values if (its := getattr(values, "levels", None)) is None else its for _needs, values in declared.values())
    levels = next(filter(clear, each), None)  # without a name on it, a level that can't be read is still one
    if levels is None:
        return None
    number, installation, key = (dict(getattr(levels.get(name), "assignments", ())).get("fleet") is True for name in names)
    has = {bot: has_the_teams(source) for bot, source in numbers.items()}
    return OwnApp(number, installation, key, frozenset(bot for bot, its in has.items() if its),
                  frozenset(bot for bot, its in has.items() if its is None))


def _label(origin: str) -> str:
    kind, _, what = origin.partition("/")
    return {"telegram": "Telegram", "tool": f"the tool {what}", "project": f"project {what}",
            "git_credentials": f"git pushes to {what}",
            "github_login": "GitHub" + ("" if what == "*" else f" for {what}")}.get(kind, what)


def _runs_with(had: dict[str, str], row: Row | SignIn, before) -> str | None:
    """What a session with ``had`` has of the value that ``row`` gives its bot now. With one of ``before`` it does not
    use that value, whether it has it or not."""
    if row.source.level in (SETTINGS, CHANNEL):
        return UNSEEN  # each is read by Claude or the channel itself, so the session does not show it
    if any(map(had.get, before)):
        return ANOTHER
    if not row.key:
        return None  # an account, which no session shows
    has = what_it_has(had, row.key, row.source.value, (), False).has
    return CURRENT if has == NEW else UNSEEN if row.source.unclear or row.source.skipped else has


def _last_test(name: str, users, level: str, declared, plan, last, unrecorded) -> LastTest:
    """What the last test of this value answered. Only an answer recorded for the place that the value is in now
    counts; when it was changed there since, by hand, only the time of the test can tell. An answer that a value was
    not there says nothing of one that is there now. ``declared`` is None for this computer's sign-in: no level gives
    it, so whatever words its answer has, none of them is about a value that a level lacked."""
    if level == SETTINGS:
        return LastTest("not_checked", detail="the key check does not read a Claude settings file")
    bots = {user.bot for user in users}
    ours = [target for target in plan.targets if target.bot in bots]
    tests = [one for one in ours if one.key == name] or [one for one in ours if name in one.reads]
    if not any(one.checked for one in tests):
        said = {one.answer.detail.removeprefix("Not checked: ") for one in tests if one.answer is not None}
        return LastTest("not_checked", detail=min(said, default=""))
    if unrecorded:
        return LastTest("not_known")

    def filled_in(row) -> bool:
        return declared is not None and any(
            one == name or not unset(declared[row.bot][1].get(one)) for one in without_value(row.detail))

    recorded = {(row.bot, row.key): row for row in last.results if row.bot in bots and row.checked
                and not filled_in(row)} if last is not None else {}
    now = {(one.bot, one.key): one.level for one in tests if one.checked and (one.bot, one.key) in recorded}
    rows = {who: recorded[who] for who, at in now.items() if recorded[who].level == at}
    if not rows:
        return LastTest("never_tested", detail=ELSEWHERE if now else "")
    # One answer for the value: a failing one before one that is not known, and that before one that works.
    group = min(group_results([replace(row, part_of=None) for row in rows.values()]),
                key=lambda one: ("failing", "unverified", "works").index(one.state))
    same = [who for who, row in rows.items() if (row.key, row.result) == (group.key, group.result) and (
        row.detail == group.detail or group.state == "works")]
    main = next((rows[who].part_of for who in same if rows[who].part_of), group.key)
    theirs, asked = {bot for bot, _key in same}, {one.bot for one in tests if one.checked}
    return LastTest(group.state, group.result, group.detail, max(last.times[who] for who in same),
                    None if main == name else main,
                    () if theirs == asked else tuple(sorted(theirs)), group.at_fault)


def _github(plan, bots, stopping, last, unrecorded) -> list[SignIn]:
    """This computer's GitHub sign-in, when one of ``bots`` uses it."""
    users = [User(target.bot, target.bot in stopping) for target in plan.targets
             if target.key == SIGN_IN and target.bot in bots]
    return [SignIn("github", Source("computer"), "", "gh auth login", users=users,
                   test=_last_test(SIGN_IN, users, "computer", None, plan, last, unrecorded))] if users else []


def _on_github(context, plan, bot: str, needs, values, stops_at) -> OnGithub:
    """What ``bot`` signs in to GitHub with. Without a login in its ``github`` line, ``gh`` takes one of its variables first."""
    settings = context.fleet.bots[bot]
    gh, servers = of_gh(settings), []
    for name in GH_VARIABLES if named(settings) is None else ():
        at = _source(context, plan, bot, name, values, stops_at)
        if at.set is not False or at.skipped:
            gh = Logins(Login("key", name))
            break
    for entry in settings.connectors:
        if entry.server and entry.name == "github":
            servers += [Login("key", need.name) for need in needs if need.origin == "mcp/github"]
        elif entry.server and entry.name == "github-app":
            servers.append(APP)
    return OnGithub(bot, gh, of_git(settings), tuple(servers))


def _refusal(user: User, since: str | None, newest: bool, saved) -> Refusal:
    """Which sign-in Claude refused ``user``, of whose last refused session `refused_session` has ``newest`` and
    ``saved``. What that session was seen to have decides, and the times of the files only when it was not seen."""
    if user.runs_with is None:
        return Refusal(since, CURRENT)  # an account: those files say nothing of it, nor did a look
    if newest and user.runs_with in (CURRENT, ANOTHER, NONE):
        return Refusal(since, CURRENT if user.runs_with == CURRENT else ANOTHER)
    return Refusal(since, CURRENT) if saved == [] else Refusal(since, UNSEEN, saved[0] if saved else None)


def _claude(context, plan, declared, bots, stopping, stops_at, by_bot) -> list[SignIn]:
    """What Claude signs these bots in with, one entry per place that has it."""
    from .composer import account_settings_path

    found: dict[tuple, SignIn] = {}
    for bot in bots:
        settings, key, before = context.fleet.bots[bot], "", []
        folder = account_settings_path(settings, context.fleet, context.paths).parent
        # start-bot.sh gives Claude no folder for the usual one of the default account, which is not the same to Claude.
        given = None if settings.account == "default" and folder == Path.home() / ".claude" else folder
        source, (how, note) = Source("account", folder), _account_command(given, by_bot)
        for one in _CLAUDES:
            at = _source(context, plan, bot, one, declared[bot][1], stops_at)
            if at.set is not False or at.skipped:
                key, source, how, note = one, at, _new_line(context, one, at) if at.file and not at.skipped else "", ""
                break
            if at.level != SETTINGS:  # an empty one there takes away what the session has
                before.append(one)
        signed = found.setdefault((key, source, given if not key else None), SignIn("claude", source, key, how, note))
        signed.users.append(User(bot, bot in stopping, before=tuple(before)))
    return list(found.values())


def _account_command(given: Path | None, by_bot: bool) -> tuple[str, str]:
    """The command that signs in the account whose folder a bot is ``given``, or the usual one for None, and a note
    when the person's own Claude uses another: a plain `claude auth login` would then sign in that one. A bot does not
    know the terminal it will be run in, so it gets the command that is right in any."""
    usual, own = Path.home() / ".claude", os.environ.get("CLAUDE_CONFIG_DIR")
    before = f"CLAUDE_CONFIG_DIR={shlex.quote(str(given))} " if given else "env -u CLAUDE_CONFIG_DIR " if own or by_bot else ""
    theirs, mine = given or usual, Path(own or usual).expanduser()
    return f"{before}claude auth login", "" if by_bot or mine == theirs else (
        f"that is not the account claude uses in this terminal, which is in {mine}")


def _new_line(context, name: str, source: Source) -> str:
    """How to replace a sign-in that is a variable: that wins over an account, so `claude auth login` changes nothing."""
    apply = f" and apply that with `{APPLY_SETTINGS}`" if source.level in IN_FLEET_YAML else ""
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

