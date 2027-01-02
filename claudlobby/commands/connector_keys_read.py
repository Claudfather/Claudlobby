"""`connector keys list` and `connector keys test`: what a person reads of the keys that are saved (#3401).

The end of a key is for a person's own terminal, as in `connector keys set`. A pipe, `--json` and a bot's shell get
"set" in its place. What is known is `key_listing`'s, and a test is the key check's own run (`host_credentials`).

The list has a second form, for a screen (`_screen`): the same rows by the services they belong to, with the catalog
beside them and nothing a key or a path could be read from. The front end's `connectors` read starts `list` for it.
"""

from __future__ import annotations

from itertools import takewhile
import sys

from ..command_result import CommandFailure, CommandOutput
from ..shown_text import shown_key
from ..reference_hints import APPLY_SETTINGS
from .connector_keys import _names, _s, _tested, reading

#: The page with the steps for a key that is missing or refused.
STEPS = "https://github.com/Claudfather/Claudlobby/blob/main/documentation/runbooks/replace-a-key.md"


def _line(label: str, text: str) -> str:
    return f"  {label:<9}  {text}"


def _from(source) -> str:
    from ..env_tiers import IN_FLEET_YAML
    from ..key_listing import in_words

    words = in_words(source.level, source.owner, source.file)
    return words if source.level in IN_FLEET_YAML else f"{words}: {source.file}"


def _answered(test) -> str:
    """The last answer and when. One that works needs no more words than that."""
    from ..key_listing import ELSEWHERE
    from ..key_problems import _when

    if test.state == "never_tested":
        return f"not tested yet: {test.detail}" if test.detail == ELSEWHERE else "never tested"
    if test.state == "not_checked":
        return f"not checked: {_unchecked(test.detail)}"
    if test.state == "not_known":
        return "not known"
    whose = f"for {_names(test.bots)}: " if test.bots else ""
    about = f"{test.tested_with}, which is tested with it, " if test.tested_with else ""
    return f"{whose}{about}{_said(test)} ({_when(test.at)})"


def _said(test) -> str:
    """An answer in the words of `connector keys set`, without the detail of one that works."""
    return "works" if test.state == "works" else _tested(test)


def _unchecked(why: str) -> str:
    return "nothing tests this value" if why in ("", "no check is written for this key") else why.rstrip(".")


def _value(row, shown: bool) -> str:
    from ..credentials import shown_ending

    if row.source.set is None:
        return f"not known: {row.source.unclear}"
    if row.source.level == "secret_files" or row.key.endswith("_PATH"):
        return "the path of a file"  # which its last characters would pass off as a key's
    return shown_ending(row.source.value) if shown and not row.source.unclear else "set"


def _to_run(command: str, by_bot: bool) -> str:
    """``command`` as a step to take. A bot, for which it is refused, is told that a person runs it."""
    return f"a person runs `{command}`" if by_bot else command


def _by(users, what: str) -> list[tuple[str, list[str]]]:
    """Each ``what`` that some of ``users`` have, with their names."""
    return [(one, [user.bot for user in users if getattr(user, what) == one])
            for one in sorted({getattr(user, what) for user in users} - {None})]


def _not_set(listing, row, by_bot: bool) -> list[str]:
    """Why there is no value and what gives one, for the bots that need it. And those that do not."""
    without = [user.bot for user in row.users if not user.instead]
    said = [_to_set(listing, row, without, by_bot)] if without else []
    for key, bots in _by(row.users, "enough"):
        said.append(f"{'' if bots == without else f'for {_names(bots)}, '}{key} in its place is enough")
    for key, bots in _by(row.users, "instead"):
        has = f"{_s(bots, 'has', 'have')} {key} in its place"
        said.append(f"not needed by {_names(bots)}, which {has}" if without else f"not needed: {_names(bots)} {has}")
    return said


def _to_set(listing, row, bots: list[str], by_bot: bool) -> str:
    """What gives ``bots`` a value. What an own empty line hides is what they get without it, which may be nothing."""
    from ..connector_changes import OF_A_BOT
    from ..env_tiers import IN_FLEET_YAML

    source, reads, starts = row.source, _s(bots, "reads", "read"), _s(bots, "it next starts", "they next start")
    command = _to_run(f"claudlobby --fleet {listing.fleet} connector keys set {row.key}", by_bot)
    if source.level == "channel":
        return f"to set it: put it in {source.file} as {row.key}. {_names(bots)} {reads} it when {starts}"
    if not source.level:
        return f"to set it: {command}"
    if source.stops:
        return _stopped(row)[0]
    own = list(takewhile(lambda line: line.empty and line.level in OF_A_BOT, source.lines))
    if not own:
        return f"an empty line in {source.file} gives it no value. To set it: {command}"
    empty = " and ".join(f"an empty line in {_of(line) if line.level in IN_FLEET_YAML else line.file}" for line in own)
    delete = f"Delete {_s(own, 'that line', 'those lines')}"
    if any(line.level in IN_FLEET_YAML for line in own):
        delete += ", which a person applies with" if by_bot else " and apply that with"
        delete += f" `{APPLY_SETTINGS}`"
    behind = next(iter(source.lines[len(own):]), None)
    if behind is None or behind.empty:
        return f"{empty} {_s(own, 'gives', 'give')} it no value. {delete}, then set it for the team: {command}"
    hides = f"{empty} {_s(own, 'hides', 'hide')} the value of {_of(behind)}"
    return f"{hides}. {delete}. {_names(bots)} {reads} that value when {starts}"


def _of(line) -> str:
    from ..key_listing import in_words

    return in_words(line.level, line.owner, line.file)


def _stopped(row) -> tuple[str, str | None] | None:
    """What keeps a bot's shell from this line, which `connector keys set` refuses too, with what the bots get so. And
    what repairs it. An empty line there takes nothing away until then, so it goes first."""
    from ..connector_changes import stopped_shell

    if row.source.stops is None:
        return None
    (at, line), bots = row.source.stops, [user.bot for user in row.users]
    gets = (f"so when {_s(bots, 'it next starts', 'they next start')}, {_names(bots)} {_s(bots, 'gets', 'get')} "
            + (f"no {row.key}" if line.empty else f"the {row.key} of {_of(line)}"))
    if row.source.set is False:
        return (f"an empty line in {row.source.file}, which a bot's shell does not reach, {gets}. Delete that line before you "
                "repair anything above it" + ("" if line.empty else f", or {_s(bots, 'it gets', 'they get')} none")), None
    what, repair = stopped_shell(row.source.file, row.key, at)
    return f"{what}, {gets}{'' if line.empty else ', not this one'}", repair


def _problem(row) -> str | None:
    """What is wrong with the value of a key or a sign-in, or why it is not known. For ``--json``, where no other field
    says why there is no restart for a bot."""
    stopped = _stopped(row)
    return "; ".join(filter(None, (stopped and stopped[0], row.source.unclear))) or None


def _restart(listing, bot: str, command: str, by_bot: bool) -> str:
    """The restart of ``bot``. A bot that is refused it is told who runs it."""
    return f"a person or {listing.manager} runs `{command}`" if by_bot and listing.asked_by not in (
        bot, listing.manager) else command


def _running(listing, row, by_bot: bool) -> list[str]:
    """The bots that are not known to run with this value, each with what is, and the restart that gives it to them.
    And those that are being stopped."""
    from ..connector_changes import ANOTHER, NONE, STOPPED, UNSEEN

    stopped, stopping, source = _stopped(row), [], row.source
    lines = [_line("Problem", stopped[0]), _line("To fix", stopped[1])] if stopped and stopped[1] else []
    for user in row.users:
        what = {ANOTHER: "runs with another value", NONE: "runs without it"}.get(user.runs_with)
        if what and source.sure and user.stopping:
            lines.append(_line("Stopping", f"{user.bot} {what} and is stopping: it gets this value when it next starts"))
            continue
        if user.stopping and user.runs_with != STOPPED:
            stopping.append(user.bot)
        if restart := listing.restart(row, user):
            lines.append(_line("Restart", f"{user.bot} {what}: {_restart(listing, user.bot, restart, by_bot)}"))
        elif source.set is False and user.runs_with == ANOTHER:
            lines.append(_line("Still has", f"{user.bot} runs with a value that nothing gives it any more"))
    if stopping:
        lines.append(_line("Stopping", f"{_names(stopping)} {_s(stopping, 'is', 'are')} stopping"))
    if down := [user.bot for user in row.users if user.runs_with == STOPPED]:
        lines.append(_line("Stopped", f"{_names(down)} {_s(down, 'is', 'are')} not running" + (
            f", and {_s(down, 'gets', 'get')} it when started" if source.sure else "")))
    if hidden := [user.bot for user in row.users if user.runs_with == UNSEEN and not user.seen]:
        lines.append(_line("Not known", f"what {_names(hidden)} {_s(hidden, 'runs', 'run')} with could not be seen"))
    if source.set is not False and (unclear := [user.bot for user in row.users if user.runs_with == UNSEEN and user.seen]):
        why = {"settings": "Claude reads that file itself, which a look at the bot does not show",
               "channel": "its Telegram channel read that file when it started, which a look at the bot does not show"}.get(
                   source.level, source.unclear)
        lines.append(_line("Not known", f"whether {_names(unclear)} {_s(unclear, 'runs', 'run')} with it: {why}"))
    elif source.set and source.unclear:
        lines.append(_line("Not known", f"whether a bot gets this value: {source.unclear}"))
    return lines


def _several(label: str, texts: list[str]) -> list[str]:
    return [_line("" if at else label, text) for at, text in enumerate(texts)]


def _key(listing, row, shown: bool, by_bot: bool) -> list[str]:
    lines = ["", f"{row.key}, for {_names(sorted(row.used_for))}"]
    if row.source.set is False:
        lines += _several("Not set", _not_set(listing, row, by_bot))
    else:
        if row.source.level:
            lines.append(_line("From", _from(row.source)))
        lines += [_line("Value", _value(row, shown)), _line("Last test", _answered(row.test))]
    return [*lines, _line("Used by", _names([user.bot for user in row.users])), *_running(listing, row, by_bot)]


def _sign_in(listing, signed, by_bot: bool) -> list[str]:
    from ..connector_changes import restart_command

    if signed.service == "github":
        lines = ["", "This computer's GitHub sign-in", _line("Last test", _answered(signed.test))]
    else:
        where = f"the account in {signed.source.file}" if not signed.key else (
            f"{signed.key}, from {_from(signed.source)}" if signed.source.set else
            f"{signed.key}: {_stopped(signed)[0]}" if signed.source.skipped else f"not known: {signed.source.unclear}")
        lines = ["", "Claude's sign-in", _line("From", where), *_several("State", _refused(signed.refused))]
    lines.append(_line("Used by", _names([user.bot for user in signed.users])))
    if signed.key and signed.source.file:
        lines += _running(listing, signed, by_bot)
    if signed.how:
        how = f"a person does this: {signed.how}" if by_bot and signed.key else _to_run(signed.how, by_bot)
        lines.append(_line("Sign in", how))
    if signed.note:
        lines.append(_line("", signed.note))
    for user in signed.users:
        if not signed.key and user.runs_with and not user.stopping:  # its session has a variable that Claude takes first
            restart = _restart(listing, user.bot, restart_command(listing.fleet, user.bot), by_bot)
            lines.append(_line("Restart", f"{user.bot} runs with another sign-in. Once this account is signed in: {restart}"))
    return lines


def _on_github(listing) -> list[str]:
    """Whose GitHub login each bot has, on one line for those that have the same."""
    def login(one, computers: str = "this computer's sign-in") -> str:
        return {"computer": computers, "app": "the team's GitHub App"}.get(one.kind, f"the key {one.key}")

    def logins(its, *words) -> str:
        return login(its.usual, *words) + "".join(f", for {owner} {login(one, *words)}" for owner, one in its.apart.items())

    bots: dict[str, list[str]] = {}
    for one in listing.github:
        said = f"gh and git use {logins(one.gh)}" if one.gh == one.git else (
            f"gh uses {logins(one.gh)}; git uses {logins(one.git, 'what this computer has for it')}")
        said += "".join(f"; its GitHub server uses {login(server)}" for server in one.servers)
        bots.setdefault(said, []).append(one.bot)
    return ["", "How the bots sign in to GitHub", *(f"  {_names(names)}: {said}" for said, names in bots.items())]


def _refused(refused: dict) -> list[str]:
    """One line for all the bots that Claude refused at the same time and with the same sign-in."""
    lines = []
    for one in dict.fromkeys(refused.values()):
        who = [bot for bot, theirs in refused.items() if theirs == one]
        bots = _names(who)
        since = f", since {one.since[:16].replace('T', ' ')} UTC" if one.since else ""
        if one.sign_in == "current":
            lines.append(f"Claude refuses it for {bots}{since}")
        elif one.sign_in == "another":
            lines.append(f"Claude refused {bots}{since}, with the sign-in that {_s(who, 'it', 'each')} started with, "
                         "which is another one")
        elif one.saved:
            lines.append(f"Claude refused {bots}{since}, in {_s(who, 'a session', 'sessions')} that started before "
                         f"{one.saved} was last saved, so that may not be about this sign-in")
        else:
            lines.append(f"Claude refused {bots}{since}, and which sign-in that was is not known")
    return lines or ["no refusal by Claude is on record"]


def _fails(row) -> bool:
    """Whether a bot needs this key and it is not set, or its last test failed."""
    if row.source.skipped:  # the bots have the value behind an empty line that no shell reaches
        return False
    return any(not user.instead for user in row.users) if row.source.set is False else bool(
        row.test and row.test.state == "failing")


def _json(listing) -> dict:
    def answer(test) -> dict | None:
        return test and {"state": test.state, "result": test.result or None, "detail": test.detail or None,
                         "at": test.at.isoformat() if test.at else None, "tested_with": test.tested_with,
                         "bots": list(test.bots) or None}

    def bots(row) -> list[dict]:
        return [{"bot": user.bot, "runs_with": user.runs_with, "stopping": user.stopping,
                 "restart": listing.restart(row, user)} for user in row.users]

    def login(one) -> dict:
        return {"login": one.kind, "key": one.key or None}

    def logins(its) -> dict:
        return {**login(its.usual), "owners": {owner: login(one) for owner, one in its.apart.items()}}

    def file(source) -> str | None:
        return str(source.file) if source.file else None

    return {
        "fleet": listing.fleet,
        "keys": [{"key": row.key, "used_for": sorted(row.used_for), "level": row.source.level, "file": file(row.source),
                  "set": row.source.set, "problem": _problem(row), "test": answer(row.test),
                  "bots": [{**one, "instead": user.instead} for one, user in zip(bots(row), row.users)]} for row in listing.rows],
        "sign_ins": [{"service": one.service, "level": one.source.level, "file": file(one.source), "key": one.key or None,
                      "problem": _problem(one), "test": answer(one.test), "bots": bots(one), "to_sign_in": one.how or None,
                      "refused": [{"bot": bot, "since": refusal.since, "sign_in": refusal.sign_in,
                                   "saved": str(refusal.saved) if refusal.saved else None}
                                  for bot, refusal in one.refused.items()]} for one in listing.sign_ins],
        "github_logins": [{"bot": one.bot, "gh": logins(one.gh), "git": logins(one.git), "servers": list(map(login, one.servers))}
                          for one in listing.github],
        "unread": [{"bot": bot, "tool": tool, "problem": why} for (bot, tool), why in listing.unread.items()],
        "record_unusable": listing.unrecorded,
    }


#: What a screen is told of the place that a value comes from, by the level of a listing. A Telegram channel's own file is
#: its bot's, as in the ``keys`` read. None is for a key that nothing gives.
_PLACES = {"host": "computer", "computer": "computer", "root": "installation", "fleet": "team", "bot": "bot", "env": "team_file",
           "secret_files": "team_file", "channel": "bot", "settings": "claude_settings", "account": "account"}
#: And of a last test, by ``LastTest.state``. One that is not known is null there.
_STATES = {"works": "works", "failing": "fails", "unverified": "no_answer", "not_checked": "not_tested",
           "never_tested": "never_tested"}
#: What a key is for when no connector declares it, by the kind of a ``RequiredVar.origin``. A login at GitHub is GitHub's.
_OF_GITHUB = ("github_login", "git_credentials")
_CONNECTORS = ("mcp", "integration")


#: How long a screen's list waits for the bots' sessions, and then twice a quarter of that for their processes. The read
#: that asks for it has 12 seconds for everything (``plane/connectors_read.SECONDS``), and a session that hangs is a bot
#: that was not seen, not a list that fails.
_LOOK_FOR_A_SCREEN = 4.0


def _is_a_key(name) -> bool:
    """Whether ``name`` can go into an answer, and into the command in it, as the name of a key: one that a key can be
    saved under, and nothing that looks like a key itself: none that begins as one does, and above 40 characters a name has
    words with "_" between them. A team's own file and a record can hold anything there."""
    from ..dotenv import _NAME
    return (isinstance(name, str) and bool(_NAME.fullmatch(name)) and shown_key(name[:40]) == name[:40]
            and (len(name) <= 40 or "_" in name))


def _is_a_name(name) -> bool:
    """The same for a connector or a tool, ``dir/name`` too: never a path of this computer, and nothing that looks like a
    key somebody pasted in the place of a name, which is also why it has 40 characters at most."""
    return (isinstance(name, str) and ".." not in name
            and all(part != "." and shown_key(part) == part for part in name.split("/")))


def _service(origin: str) -> str | None:
    """The connector that an origin of a key is of, by its name in the catalog, or None for what is none."""
    kind, _, what = origin.partition("/")
    return what if kind in _CONNECTORS else "github" if kind in _OF_GITHUB else None


def _unusable(paths, name: str) -> bool:
    """Whether the file of the connector ``name`` can't be used, so that which keys it needs is not known. The walk over
    what a bot needs skips such a file, and "no keys" would be the same answer as for one that needs none."""
    from .. import connectors

    try:
        return any(not isinstance(about, dict)  # which the walk skips as it does a whole file
                   for found in (connectors.find_server(paths, name), connectors.find_guide(paths, name)) if found
                   for about in found.keys.values())
    except ValueError:
        return True


def _would_need(paths, name: str) -> list[str] | None:
    """The keys that a bot with the connector ``name`` would need, by the names they are saved under. None when its file
    can't be used."""
    from types import SimpleNamespace

    from ..config import ConnectorEntry
    from ..mcp_resolve import required_vars

    if _unusable(paths, name):
        return None
    try:
        needs = {need.name for need in required_vars(SimpleNamespace(connectors=[ConnectorEntry(name)]), paths) if need.secret}
    except Exception:  # noqa: BLE001 - one folder that can't be used is said to be, beside the rest
        return None
    return sorted(needs) if all(map(_is_a_key, needs)) else None


def _screen(listing) -> dict:
    """The same list as a screen reads it: the ``connectors`` read of the front end, whose service starts this command
    for each read and passes the answer on (``plane/connectors_read.py``).

    It has names, kinds and times. Never a value or a part of one, a path, or the words of a check's answer, of a
    refusal or of a file that can't be read, since any of those can hold one. So what is not known is a code here. A key's
    ``id``, its ``help`` and what an open problem says of it are made by the functions that make them for the ``keys``
    read, so a row there and a row here are the same key."""
    from .. import connectors
    from ..github_login import APP
    from ..key_checks import SIGN_IN, KeyResult
    from ..key_problems import group_results
    from ..plane import problems_read as keys_read

    fleet, paths, settings = listing.fleet, listing.context.paths, listing.context.fleet.bots
    answers = [(group, "") for group in group_results(listing.last.results)] if listing.last else []
    cannot_tell: list[dict] = []

    def unknown(what: str, why: str, *, bot: str | None = None, tool: str | None = None, service: str | None = None) -> None:
        """Say once that ``what`` can't be told. Everything here is a code, or a name that was looked at first."""
        said = {"what": what, "why": why, "bot": bot, "tool": tool, "service": service}
        if said not in cannot_tell:
            cannot_tell.append(said)

    def named(name: str, source, test, has: bool | None, users) -> dict:
        """What names a key in one place and says how it stands there: whether it ``has`` a value, its last test, what
        puts it right, and what is wrong while a problem is open for one of its ``users``. The Telegram tokens of a team's
        bots are one problem, so a token that works can stand beside another one's."""
        level, owner = source.level, source.owner or None
        record, opened = (listing.problems or {}).get(KeyResult(owner, name, "", level, "", "").problem), None
        if record is not None:
            try:
                found = keys_read._problem(fleet, keys_read._now(record, answers))
                if found["fix_key"] != SIGN_IN and not _is_a_key(found["fix_key"]):
                    raise ValueError("a value at fault that is no name")
                opened = found if {user.bot for user in users} & set(record["bots"]) else None
            except (KeyError, TypeError, ValueError):  # a record in another shape, of which nothing is passed on
                unknown("problems", "not_in_shape")
        if test is not None and not (test.at_fault is None or _is_a_key(test.at_fault)):
            unknown("last_tests", "not_in_shape")
            test = None
        at_fault = test.at_fault if test is not None and test.state == "failing" else None
        return {"id": opened["id"] if opened else keys_read._id(name, level, at_fault, owner, fleet),
                "place": _PLACES.get(level), "place_bot": owner, "set": has,
                "state": _STATES.get(test.state) if test is not None else None,
                "checked_at": test.at.isoformat() if test is not None and test.at else None,
                "since": opened and opened["since"], "why": opened and opened["why"], "fix_key": opened and opened["fix_key"],
                # The key check reads no Claude settings file, and neither the command nor the window changes one.
                "help": opened["help"] if opened else keys_read._help(name, level, at_fault, owner, fleet)
                if level in keys_read._LEVELS else None}

    def bots(row) -> list[dict]:
        return [{"bot": user.bot, "runs_with": user.runs_with, "restart": listing.restart(row, user) is not None}
                for user in row.users]

    def key(row) -> dict:
        about = named(row.key, row.source, row.test, row.source.set, row.users)
        return {"id": about.pop("id"), "key": row.key, **about,
                "bots": [{**one, "instead": user.instead} for one, user in zip(bots(row), row.users)]}

    def sign_in(one) -> dict:
        # Of the two, the key check tests this computer's GitHub sign-in, which the ``keys`` read has as a row of its own.
        about = named(SIGN_IN, one.source, one.test, None, one.users) if one.service == "github" else {
            "id": None, "place": _PLACES.get(one.source.level), "place_bot": one.source.owner or None,
            "set": one.source.set if one.key else None,  # whether an account is signed in is not known
            "state": None, "checked_at": None, "since": None, "why": None, "fix_key": None, "help": None}
        return {"id": about.pop("id"), "service": one.service, "key": one.key or None, **about, "bots": bots(one),
                "refused": [{"bot": bot, "since": refusal.since, "sign_in": refusal.sign_in}
                            for bot, refusal in one.refused.items()]}

    def lists_of(bot: str, its) -> set[str]:
        """The connectors that ``bot`` has: each by the file that its settings name, and none for a name without one."""
        names: set[str] = set()
        for entry in its.connectors:
            found = {server.name for _, server in connectors.wired(paths, [entry])} | {
                guide.name for guide in connectors.guides(paths, [entry.name])}
            if not found:  # the name stays out: a key that was pasted there has no file either
                unknown("connector", "not_found", bot=bot)
            if not all(map(_is_a_name, found)):
                unknown("connector", "not_a_name", bot=bot)
            if entry.name.endswith("/"):  # the walk over what a bot needs reads no folder of guides yet
                for guide in connectors.guides(paths, [entry.name]):
                    if _is_a_name(guide.name) and not _unusable(paths, guide.name) and guide.keys:
                        unknown("connector", "not_read", bot=bot, service=guide.name)
            names |= set(filter(_is_a_name, found))
        return names

    lists = {bot: lists_of(bot, its) for bot, its in settings.items()}
    nameable = [row for row in listing.rows if _is_a_key(row.key)]
    for row in listing.rows:
        for user in () if _is_a_key(row.key) else row.users:
            unknown("key", "not_a_name", bot=user.bot)
    rows: dict[str, list] = {}
    for row in nameable:
        for service in {_service(origin) for origin in row.origins} - {None}:
            if _is_a_name(service):  # of one that isn't, its bot is named above
                rows.setdefault(service, []).append(row)
    has = sorted({name for names in lists.values() for name in names} | set(rows))
    for name in has:
        if _unusable(paths, name):
            unknown("connector", "unreadable", service=name)
    def own_file(name: str) -> bool:
        """Whether a file of the team's own says what this service is, in the place of the catalog's or beside it."""
        return any(found is not None and not found.shipped
                   for found in (connectors.find_server(paths, name), connectors.find_guide(paths, name)))

    services = [{"id": name, "name": connectors.title(paths, name), "own_file": own_file(name),
                 "bots": sorted({bot for bot, names in lists.items() if name in names}
                                | {user.bot for row in rows.get(name, ()) for user in row.users}),
                 "keys": [key(row) for row in rows.get(name, ())]} for name in has]
    def used_for(origin: str) -> dict:
        kind, _, what = origin.partition("/")
        return {"kind": kind, "name": what if kind != "tool" or _is_a_name(what) else None}  # a bot's and a project's are checked

    other_keys = [{**key(row), "used_for": sorted(map(used_for, row.origins), key=lambda use: (use["kind"], use["name"] or ""))}
                  for row in nameable if not any(_service(origin) for origin in row.origins)]
    sign_ins = [sign_in(one) for one in listing.sign_ins]

    app, linked = listing.app, None
    # By its settings a bot signs in as an App, and only its values say which: one with values of its own has another.
    as_an_app = {one.bot for one in listing.github if one.gh.has(APP) or one.git.has(APP) or APP in one.servers}
    saved = app is not None and (app.number or app.key or app.installation)
    as_app, unsure = (sorted(as_an_app & app.bots), sorted(as_an_app & app.unsure)) if saved else ([], [])
    if app is not None and app.number and app.key:
        # An App that a bot may be using is none that nobody uses: a person could take it away.
        linked = ("in_use" if as_app else None if unsure else "linked_unused") if app.installation else "waits"
    elif app is not None and not (app.number or app.key or app.installation):
        linked = "not_linked"

    for bot, tool in sorted(listing.unread):
        # As with a connector, what the settings say stays out when nothing in a library goes by it.
        known = _is_a_name(tool) and paths.find_library_dir("tools", tool) is not None
        unknown("tool", "unreadable", bot=bot, tool=tool if known else None)
    if listing.unrecorded:
        unknown("last_tests", "unreadable")
    elif listing.problems is None:
        unknown("problems", "unreadable")
    for bot in unsure:
        unknown("github", "unreadable", bot=bot)
    if app is None:
        unknown("github", "unreadable")
    elif linked is None and not (app.number and app.key):
        unknown("github", "partly_saved")
    return {
        "fleet": fleet, "services": services, "other_keys": other_keys, "github": {"state": linked, "bots": as_app},
        "sign_ins": sign_ins,
        "could_add": [{"id": name, "name": connectors.title(paths, name), "own_file": own_file(name),
                       "keys": _would_need(paths, name)}
                      for name in connectors._names(paths.base_library) if name not in has],
        "cannot_tell": cannot_tell}


def list_keys(args) -> CommandOutput:
    from ..context import resolve_paths
    from ..key_listing import read_listing
    from ..operation_context import is_generated_caller

    for_screen = getattr(args, "for_screen", False)
    if for_screen and args.bot:
        raise CommandFailure("invalid_argument", "a screen's form of the list is of a whole team, so it takes no --bot")
    with reading("which keys the bots use cannot be told"):
        listing = read_listing(root=resolve_paths(root=args.root).root, fleet=args.fleet, bot=args.bot,
                               screen_s=_LOOK_FOR_A_SCREEN if for_screen else None)
    if for_screen:
        return CommandOutput(_screen(listing))
    by_bot = is_generated_caller()
    shown = sys.stdout.isatty() and not by_bot  # and nothing in `data` has any part of a value
    whose = f"{args.bot}, a bot of {listing.fleet}" if args.bot else listing.fleet
    lines = [f"The keys of {whose}" if listing.rows else f"{args.bot} uses no key." if args.bot else
             f"No bot of {listing.fleet} uses a key."]
    if listing.unrecorded:
        lines.append(f"The last tests cannot be read: {listing.unrecorded}.")
    for row in listing.rows:
        lines += _key(listing, row, shown, by_bot)
    for (bot, tool), why in listing.unread.items():
        lines += ["", f"The keys that {bot}'s tool {tool} reads are not listed, because it cannot be read: {why}",
                  "Until it can be read, `connector keys` sets and removes no key of this team."]
    lines += _on_github(listing)
    for signed in listing.sign_ins:
        lines += _sign_in(listing, signed, by_bot)
    if any(map(_fails, listing.rows)):
        lines += ["", f"A key that is missing or does not work, step by step: {STEPS}"]
    return CommandOutput(_json(listing), lines=tuple(lines))


def check_keys(args) -> CommandOutput:
    from ..connector_changes import in_settings, quiet_notify
    from ..key_problems import report
    from .host_credentials import run_check

    #: The bots that have a value from a Claude settings file, which the check does not read, by the key it tested.
    elsewhere: dict[tuple[str, str], list[str]] = {}

    def record(context, check):
        for row in check.results:
            # An answer for neither key of a pair is about the other one too.
            for key in (row.key, *(one for (bot, one), its in check.neither.items() if (bot, its) == (row.bot, row.key))):
                if row.bot in context.fleet.bots and (given := in_settings(context, row.bot, key)) is not None:
                    elsewhere.setdefault((row.bot, row.part_of or row.key), []).append(
                        f"{row.bot} has {key} from {given[0]}, which was not tested" if given[1] else
                        f"{row.bot} has no {key}: the line for it in {given[0]} is empty")
        return report(context, check, notify=quiet_notify)

    return run_check(args, name=args.name, say=lambda result: _tested_now(result, args.name, elsewhere), record=record)


def _in_its_place(found, name: str) -> list[str]:
    """The bots that the other key of a pair answers for, of which one is enough: they have that one, or neither."""
    return [f"{name}: {why.format(_names(bot for (bot, _key), its in others.items() if its == other), other)}."
            for others, why in ((found.instead, "not tested for {}, because {} is used in its place"),
                                (found.neither, "for {}, the answer of {} is that of both, because one of the two is enough"))
            for other in sorted(set(others.values()))]


def _tested_now(result, name: str | None, elsewhere) -> list[str]:
    from ..connector_changes import unreached
    from ..key_checks import TOOL_FILE
    from ..key_listing import in_words
    from ..key_problems import OPENED, RECOVERED, _fix

    done, fleet = result.report, result.fleet
    lines = [f"The keys of {fleet}, tested now"] if name is None else []
    in_its_place = _in_its_place(result.found, name) if name else []
    if not done.groups and not in_its_place:
        lines = [f"{name}: not checked, because nothing tests this value." if name else
                 f"No bot of {fleet} uses a key that can be tested."]
    for group in done.groups:
        lines += ["", group.label] if lines else [group.label]
        if group.level not in ("", "computer", TOOL_FILE):
            lines.append(_line("From", in_words(group.level, _names(group.bots))))
        whose = f"for {_names(group.affected)}: " if group.affected not in ((), group.bots) else ""
        lines.append(_line("Test", group.detail if group.level == TOOL_FILE else f"{whose}{_said(group)}"
                           if group.state != "unchecked"
                           else f"not checked: {_unchecked(group.detail.removeprefix('Not checked: '))}"))
        if group.state == "failing":
            lines.append(_line("To fix", _fix(group, fleet)))
        tested = [bot for bot in group.bots if (bot, group.key) not in elsewhere]
        lines += _several("Used by", [_names(tested) if tested else "no bot", *(
            why for bot in group.bots for why in elsewhere.get((bot, group.key), ()))])
    lines += ["", *in_its_place] if lines and in_its_place else in_its_place
    after = []
    for notice in done.notices:
        after.append({
            OPENED: "This is a new problem: {}. Its bots and the manager get a message.",
            RECOVERED: "The problem with {} has ended. Its bots and the manager get a message.",
        }.get(notice.event, "The manager gets a reminder about {}.").format(notice.group.named))
    if done.unrecorded:
        after.append(f"The answers were not recorded: {done.unrecorded}.")
    if done.record_unusable:
        after.append(f"The record of earlier answers could not be used: {done.record_unusable}. "
                     "So no problem was opened or ended.")
    if missed := unreached(done.sent, "the manager"):
        after.append(f"A message about a key did not reach {', '.join(dict.fromkeys(missed))}.")
    return [*lines, *([""] if after else []), *after]
