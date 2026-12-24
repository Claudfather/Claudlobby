"""Change a key, and say which bots run with the new one (#3401).

The one operation behind every door that changes a key. Its order is fixed:
the change, its test, a summary, the owner's yes, then the save. Nothing here
prints or asks. Each step returns what there is to show, and the door shows it
and brings the answers back:

    change = begin_set(root=, fleet=, name=, bot=)
                                               what the save would touch, for the
                                               whole fleet or for one bot; it
                                               refuses what could not be saved
    change.test(value)                         the provider's answer, unsaved
    change.already(value)                      whether it is what the file holds:
                                               then there is nothing to save or record
    change.save(value)                         saved, or raises with nothing changed
    change.record()                            what is recorded and told about it
    change.look()                              what each running bot has, now
    change.restart(bot)                        one bot, on a yes for that bot

``key_removal`` takes a key away in the same order, on the same class.

The bots are those of the applied configuration, as the hourly key check reads
them. What a running bot has of the key is looked at in its session
(`session_environment`) and never worked out from its files. A Claude settings
file with a value for the name wins over the session, so that bot has a value of
its own. A connector file can give a connector a value the session does not have
either: the search for the old key in the files a bot starts from covers it.

A value is held in memory only: no result, error, record or argument carries any
part of it, its length or its hash.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
from time import monotonic
from typing import Any, NamedTuple
from urllib.parse import unquote

from . import dotenv, env_tiers, key_problems, session_environment, stop_request
from .command_result import CommandFailure
from .config import TELEGRAM_PLUGIN_TOKEN_VAR, telegram_channel_rel, telegram_handle
from .credentials import DeclarationsUnreadable, declared_and_resolved, unset
from .key_checks import _ALIKE, CHANNEL_TOKEN_FILE, FleetCheck, channel_token, plan_fleet
from .operation_context import resolve_operation_scope
from .paths import managed_settings_path

SOURCE = "connector-keys"

#: What a running bot was seen to have of the key, or why nothing was seen.
NEW, OLD, OWN, ANOTHER, NONE = "new", "old", "own", "another", "none"
UNSEEN, STOPPED = "not_known", "not_running"
#: Where a bot's own value comes from when it is neither its ``.env`` nor its part of fleet.yaml.
SETTINGS = "settings"
#: The places that win over the levels every bot of a fleet reads, where a line is the bot's own.
OF_A_BOT = ("bot", *env_tiers.IN_FLEET_YAML, SETTINGS)
#: The files of Claude's own that can give a connector a value. A connector has it from its start on, as its bot does.
_CLAUDES = ("settings.json", "settings.local.json", "managed-settings.json", ".claude.json", ".config.json")
#: A session that does not answer in this time was not seen. It is there for one that hangs.
_LOOK_S = 60.0
#: A key shorter than this, as in ``credentials.shown_ending``, can be in another text by chance.
_FINDABLE = 12
#: The value on a line that gives one name a value, in a level file, ``bot.conf`` or a JSON file, without its quotes.
#: What stands before it may be part of a key, so it has no use here.
_VALUE = re.compile(r"\s*(?:export\s+)?[A-Za-z_]\w*\s*[=:]\s*(.*?)[,;]?(?:\s+#.*)?\s*")
#: A text in quotes in a JSON file.
_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
#: Linux gives a program no longer NAME=VALUE than this, its end included (MAX_ARG_STRLEN).
_LONGEST = 128 * 1024


def why_again(name: str, value: str) -> str | None:
    """Why ``value`` is to be typed or pasted again, to follow "What you typed", or None. It is asked for again
    because nothing here changes a value: not the space, nor the path, that a person did not mean."""
    if "\n" in value:
        return "is more than one line, and only one can be saved"
    ends = " and ".join(word for word, end in (("begins", value[:1]), ("ends", value[-1:])) if end == " ")
    if ends:
        return f"{ends} with a space, which no provider accepts in a key"
    if name.endswith("_PATH") and value and not value.startswith("/"):
        return "is not a file's whole path: a bot takes it as it stands, so it has to begin with /"
    if len(f"{name}={value}") >= _LONGEST:
        return "is longer than a bot's program can be given"
    return None


def _names_a_key(name: str, declared) -> bool:
    """Whether ``name`` holds a key, which its provider can delete. ``secret`` alone says that nobody signs in
    without it, and that is so for an app's number, a user's name and a key file's path too."""
    if name == TELEGRAM_PLUGIN_TOKEN_VAR:  # which a plain Telegram bot declares nowhere
        return True
    return bool(declared) and all(need.secret for need in declared) and not name.endswith(("_PATH", "_ID", "_USER"))


def _bare(text: str) -> str:
    """``text`` without what a shell takes away: quotes and backslashes, also in the middle of a value."""
    return re.sub(r"\\\n|[\"'\\]", "", text)


def _has_one(keys, text: str, is_key: bool) -> bool:
    """Whether ``text`` is one of ``keys``, as it stands or percent-encoded. It is enough that it holds a key, when
    that is long enough not to be there by chance, or is the password in an address."""
    forms = {_bare(text), _bare(unquote(text))}
    return any(key == form or is_key and (len(key) >= _FINDABLE and key in form or f":{key}@" in form)
               for key in filter(None, map(_bare, keys)) for form in forms)


@dataclass(frozen=True)
class Seen:
    """What one look saw of one bot, and the names under which it has an old key. No value."""

    has: str
    old_in: tuple[str, ...] = ()


def what_it_has(variables: dict[str, str], name: str, value: str, old, is_key: bool, own: str | None = None) -> Seen:
    """What a session with ``variables`` has of ``name``, of which ``value`` is the new one and ``own`` what the bot's
    own file gives. Only a key is looked for under every other name too: another value, such as a number, can be the
    same there by chance."""
    old_in = tuple(sorted(one for one, text in variables.items()
                          if text and (is_key or one == name) and _has_one(old, text, is_key)))
    has = variables.get(name)
    return Seen(NONE if not has else NEW if has == value else OLD if name in old_in else OWN if has == own else ANOTHER,
                old_in)


def _lines_with(old, text: str, is_key: bool) -> list[int]:
    """The numbers of the lines of ``text`` that have an old key and are no comment. A shell reads a line that ends
    in a backslash and the next as one, so when no line has it, each of those is looked at with what follows it."""
    lines = text.split("\n")

    def has(line: str) -> bool:
        if line.lstrip().startswith("#"):
            return False
        value = _VALUE.fullmatch(_bare(line))
        parts = [line.strip(), *_STRING.findall(line), *(value.groups() if value else ())]
        return any(_has_one(old, one, is_key) for one in parts)

    found = [at for at, line in enumerate(lines, 1) if has(line)]
    for at in range(len(lines) - 1, 0, -1) if not found else ():
        end = at
        while end < len(lines) and lines[end - 1].endswith("\\"):
            end += 1
        if end > at and has("\n".join(lines[at - 1:end])):
            return [at]
    return found


def written_in(files, old, is_key: bool) -> tuple[list[tuple[Path, int]], list[Path]]:
    """Where an old key stands as text in ``files``, outside a comment: each file with the number of the line, and
    nothing of its text, which may be part of a key. And the files that could not be read."""
    found, unreadable = [], []
    for path in files:
        try:
            text = path.read_text(errors="replace")
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            unreadable.append(path)
            continue
        found += [(path, at) for at in _lines_with(old, text, is_key)]
    return found, unreadable


class Reader(NamedTuple):
    """One who gets a value from a file that every team of the installation reads, but is of another team."""

    #: "dan of others", or "the team others" where its bots' keys are not known.
    who: str
    #: The team and the bot, or None then.
    at: tuple[str, str] | None = None
    #: What the bot needs it for, or why that is not known.
    why: str = ""


def why_keep(name: str, fleet: str, reads, seen: dict[tuple[str, str], Seen], written, unreadable,
             channel=frozenset(), shared=(), also=(), back=frozenset()) -> list[str]:
    """Why an old key has to stay valid, as one phrase each: every bot that has it or may have it and uses it, by the
    names in ``reads`` for the bots of this ``fleet``, and every file that would give it to a bot. What another
    fleet's bot uses is not known here, so whatever name that has it under counts. A Telegram bot in ``channel`` that
    has no token in its session runs with the one its channel's folder had when it started, unless it came ``back`` from
    a restart since. Other bots read the files in ``shared`` too, and those of ``also`` read this one. When nothing at all
    was ``seen``, there may be other teams."""
    why, users = [], {bot for bot, names in reads.items() if name in names}
    for (team, bot), one in sorted({**{(fleet, bot): Seen(UNSEEN) for bot in users}, **seen}.items()):
        ours, uses = team == fleet, team == fleet and bot in users
        who = bot if ours else f"{bot} of {team}"
        if has := [held for held in one.old_in if not ours or held in reads.get(bot, ())]:
            why.append(f"{who} runs with it" + ("" if ours and has == [name] else f", as {' and '.join(has)}"))
        elif one.has == UNSEEN and (uses or not ours):
            why.append(f"what {who} runs with could not be seen")
        elif one.has == STOPPED and uses:
            why.append(f"{who} is not running, so what it gets has not been seen")
        elif one.has == STOPPED and any(reader.at == (team, bot) for reader in also):
            why.append(f"{who} is not running, so what it gets has not been seen")
        elif one.has == NONE and ours and bot in channel and bot not in back:
            why.append(f"what {who}'s Telegram channel runs with is not in its session, and it read its token when it "
                       "started")
    why += [f"whether {reader.who} uses it is not known: {reader.why}" for reader in also if reader.at is None]
    if not seen:
        why.append("whether a bot of another team runs with it is not known: no running bot could be looked at")
    for path in dict.fromkeys(path for path, _at in written):
        at = [str(at) for one, at in written if one == path]
        made = path.name in ("bot.conf", ".mcp.json")
        why.append(f"{path} has it, in {'line' if len(at) == 1 else 'lines'} {', '.join(at)}, " + (
            "and other bots read it there, so give them another one first" if path in shared else
            "so replace or delete it first in the fleet's own files, which that one is made from" if made else
            "so replace or delete it there first, and restart the bots that start from it" if path.name in _CLAUDES else
            "so replace or delete it there first"))
    return [*why, *(f"{path} could not be read, and may have it" for path in unreadable)]


def _channel_file(bot) -> Path:
    """The ``.env`` in the folder of a Telegram bot's channel, which that reads its token from."""
    return Path.home() / telegram_channel_rel(telegram_handle(bot)) / CHANNEL_TOKEN_FILE


def _settings_files(bot, fleet, paths) -> list[Path]:
    """The Claude settings files of a bot, the one that wins last."""
    from .composer import account_settings_path

    folder, managed = paths.bot_runtime(bot.bot_id) / ".claude", managed_settings_path()
    return [account_settings_path(bot, fleet, paths), folder / "settings.json", folder / "settings.local.json",
            *([managed] if managed else [])]


def _account_files(bot, fleet, paths) -> list[Path]:
    """The files a bot's Claude account can have connectors of its own in, by the rule of ``claude_config_json`` in
    ``lib-common.sh``: ``.config.json``, the older one, and ``.claude.json``, both in the account's folder. For
    ``~/.claude`` the second is in the home folder instead when the bot is given no folder, so both are looked in."""
    from .composer import account_settings_path

    folder = account_settings_path(bot, fleet, paths).parent
    return [folder / ".config.json", folder / ".claude.json",
            *([Path.home() / ".claude.json"] if folder == Path.home() / ".claude" else [])]


def _settings_env(path: Path) -> dict:
    """The variables that a Claude settings file gives, or none when Claude cannot read them there either."""
    try:
        given = json.loads(path.read_text(encoding="utf-8"))["env"]
    except (OSError, ValueError, LookupError, TypeError):
        return {}
    return given if isinstance(given, dict) else {}


def start_files(contexts) -> list[Path]:
    """Every file the bots of these teams start from that can hold a key: the ``.env`` levels, ``bot.conf``, the
    files that `secret_files:` hands to a bot, the folder of a Telegram channel, and the files of Claude's that can
    give a connector a variable."""
    found = {Path.home() / ".env": None}
    for context in contexts:
        paths, fleet = context.paths, context.fleet
        found |= dict.fromkeys((paths.root / ".env", paths.fleet_config_dir / ".env"))
        for name, bot in fleet.bots.items():
            folder = paths.bot_runtime(name)
            found |= dict.fromkeys((folder / ".env", folder / "bot.conf", folder / ".mcp.json",
                                    *_settings_files(bot, fleet, paths), *_account_files(bot, fleet, paths),
                                    *(paths.fleet_config_dir / one for one in bot.secret_files.values())))
            if telegram_handle(bot) is not None:
                found[_channel_file(bot)] = None
    return list(found)


def _shell_stops_at(path: Path, name: str) -> int | None:
    """What keeps a shell from the line that sets ``name`` in a level file, or will once it is saved: the number
    of a line above it, 0 when that is not known, and None when the shell gets there.

    ``bash -n``, which runs nothing, is given the file up to that line. What is below it stops no shell before it,
    and what is open above it, such as an ``if`` with no ``fi``, is told only at the end of what is read.
    """
    line = dotenv.key_line(name, "x")
    text = dotenv._with_line(path.read_bytes() if path.exists() else b"", name, line + "\n", path)
    rows = text.split(b"\n")
    upto = rows.index(line.encode()) + 1
    try:
        done = subprocess.run(["bash", "-n"], input=b"\n".join(rows[:upto]) + b"\n", capture_output=True,
                              env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"})
    except OSError:
        return None
    if done.returncode == 0 and not done.stderr:
        return None
    said = done.stderr.decode(errors="replace").partition("\n")[0]  # the next one repeats the line itself
    found = re.search(r"(?:at|on) line (\d+)", said) or re.search(r"^bash: line (\d+): ", said)
    return int(found[1]) if found and int(found[1]) < upto else 0


def _stops_at(path: Path, name: str) -> int | None:
    try:
        return _shell_stops_at(path, name)
    except (OSError, CommandFailure):  # a line that sets it in another way, so ``_bot_value`` says what is not known
        return None


class Look:
    """One look at the running bots: what each one's Claude was started with, held in memory only and only while the
    look lasts, since each bot's other keys are in it too. Every bot of this installation, or those of one fleet.

    Each session is asked for its process again at the end (``missed``): a bot that restarted meanwhile was not seen.
    """

    def __init__(self, *scope):
        self.contexts, self._sessions = _sessions(*scope)
        self._first = _processes(self._sessions)
        self.had = {who: process and session_environment.read(process) for who, process in self._first.items()}

    def missed(self) -> dict[tuple[str, str], str | None]:
        """Each bot looked at, by fleet and bot: None when it was seen, else ``STOPPED`` or ``UNSEEN``."""
        now = _processes(self._sessions)
        return {who: None if self.had[who] and now[who] == self._first[who] else
                STOPPED if session == "absent" and not (now[who] or self._first[who]) else UNSEEN
                for who, (session, _process) in self._sessions.items()}


@dataclass
class KeyChange:
    """One key at the fleet's level, or at one bot's: what saving it touches, and then what came of it."""

    context: Any = field(repr=False)
    name: str
    path: Path
    #: The bots that read the key from this level once it is saved.
    bots: tuple[str, ...]
    #: The bots that keep a value of their own for it, each with the place that has it, in words: the bot's
    #: ``.env``, its part of fleet.yaml, or a Claude settings file.
    own: dict[str, str]
    #: The bots an empty line of their own leaves without the key, each with the place that has the line.
    blank: dict[str, str]
    #: The values of ``name`` before this one: what the files gave, and what its bots were seen with before the save.
    old: set[str] = field(repr=False)
    #: The less specific levels whose value this one takes the place of, for this fleet.
    hides: tuple[str, ...]
    #: Whether this level's file had a value.
    replaces: bool
    #: "key", or "value" for what no provider can delete.
    what: str
    #: What the lines of ``own`` give, where that can be told from their text.
    own_values: dict[str, str] = field(default_factory=dict, repr=False)
    #: Which place each bot of ``own`` and ``blank`` has its line in: "bot", `env_tiers.IN_FLEET_YAML` or ``SETTINGS``.
    source: dict[str, str] = field(default_factory=dict)
    #: The Telegram bots whose token this is. With none in its session, a channel reads the one in its own folder.
    channel: frozenset[str] = frozenset()
    #: The names of the keys each bot of this fleet uses, by what it declares.
    reads: dict[str, set[str]] = field(default_factory=dict)
    #: A file whose old value cannot be told from its text, and what it looks like. A bot seen with that settles it.
    unclear: tuple[Path, str | None] | None = field(default=None, repr=False)
    level: str = "fleet"
    #: The bot whose own level it is, or None for the fleet's.
    bot: str | None = None
    #: Those of other teams that get the key from this level's file too (``read_for``).
    also: tuple[Reader, ...] = ()
    #: The variable that names a file which may hold the same key, where a bot has one (``read_for``).
    beside: str | None = None
    #: For one bot's level: the files of the less specific ones, which other bots read too.
    shared: tuple[Path, ...] = ()
    #: The value to save, once there is one.
    value: str = field(default="", repr=False)
    #: What the last ``look`` saw, by fleet and bot: every bot of this installation, other teams' too.
    seen: dict[tuple[str, str], Seen] = field(default_factory=dict)
    #: The bots with a stop on record, which run on until it is carried out or taken back.
    stopping: frozenset[str] = frozenset()
    #: Where it found an old key as text, each file with the number of the line, and the files it could not read.
    written: list[tuple[Path, int]] = field(default_factory=list)
    unreadable: list[Path] = field(default_factory=list)
    check: FleetCheck | None = field(default=None, repr=False)
    #: Why the test could not run, when it could not.
    untested: str | None = None
    #: When the value was saved here.
    changed_at: float | None = None
    #: The file had the value already, so nothing is saved.
    kept: bool = False
    #: The bots a restart was asked for, each with why it is not known to be back, or None.
    restarted: dict[str, str | None] = field(default_factory=dict)
    #: What was not recorded or told after the save, each as one sentence.
    gaps: list[str] = field(default_factory=list)
    _declared: dict = field(default_factory=dict, repr=False)

    @property
    def fleet(self) -> str:
        return self.context.fleet.name

    @property
    def users(self) -> list[str]:
        """Every bot that needs the key, wherever it reads it."""
        return sorted((*self.bots, *self.own, *self.blank))

    def _holds(self, value: str) -> bool:
        """The file holds exactly the line that would be written."""
        try:
            return dotenv.written(self.path).get(self.name) == dotenv.key_line(self.name, value)
        except (OSError, UnicodeDecodeError):
            return False

    def already(self, value: str) -> bool:
        """Whether the file has ``value`` already. Then the keys before it are what the bots are seen with."""
        self.kept = self._holds(value)
        return self.kept

    @property
    def is_key(self) -> bool:
        return self.what == "key"

    @property
    def given(self) -> set[str]:
        """What the bots have instead of an old value once they start again."""
        return {self.value}

    def due(self, bot: str | None) -> str:
        """The one of ``given`` that ``bot`` gets, of this fleet, or None for another's."""
        return self.value

    @property
    def others(self) -> set[str]:
        """The old values that are none of those."""
        return self.old - self.given

    @property
    def keep(self) -> list[str] | None:
        """Why the key before this one has to stay valid at its provider, as one phrase each, as of the last look.
        Empty when nothing here needs it, and None when no other key was there."""
        unclear = None if self.kept or self.unclear is None or self.unclear[1] in self.old else self.unclear[0]
        if not self.is_key or not (self.others or unclear or self.old and not self.kept):
            return None
        if not unclear and (not self.others or any(
                _has_one((one,), new, True) or _has_one((new,), one, True) for one in self.others for new in self.given)):
            return [f"{self.this} looks like the same key"]
        why = why_keep(self.name, self.fleet, self.reads, self.seen, self.written, self.unreadable, self.channel,
                       self.shared, self.also, {bot for bot in self.restarted if self.is_back(bot)})
        if self.beside:
            why.append(f"whether the file that {self.beside} names has the same key was not looked at")
        if unclear and unclear not in self.unreadable:
            why.append(f"what it was cannot be told from {unclear}")
        return [*why, *self.unproven]

    #: What the bots have instead of an old key, as `keep` calls it.
    this = "this one"

    @property
    def unproven(self) -> list[str]:
        """Why that itself leaves an old key wanted, as `keep` says it."""
        missing = [bot for bot in self.bots if self.is_back(bot) and self.saw(bot).has in (NONE, ANOTHER) and self.late(bot)
                   and self.reads_from(bot) != "no_key"]
        return [f"{self.this} is not known to work"] * (not self.works) + [
            f"{bot} was restarted and was not seen with {self.this}" for bot in missing]

    def gives(self, bot: str) -> str:
        """What ``bot`` gets when it starts, in words. One of ``bots``, or one that was seen with that already."""
        return f"the new {self.what}"

    def without(self, bot: str) -> str:
        """That ``bot`` runs with no value for the name, in words."""
        return f"runs without {self.name}"

    def reads_from(self, bot: str) -> str:
        """Where it gets that from: a level, or "no_key"."""
        return self.level

    @property
    def unused_in(self) -> list[str]:
        """The bots of this fleet seen with an old key only under names that they do not use, by what they declare."""
        return [bot for (team, bot), one in sorted(self.seen.items())
                if team == self.fleet and one.old_in and self.is_key and not self.uses_old(bot)]

    @property
    def unused_not_seen(self) -> list[str]:
        """The bots of this fleet that do not use the key, by what they declare, and could not be looked at."""
        return [bot for bot in sorted(self.reads)
                if self.is_key and bot not in self.users and self.saw(bot).has == UNSEEN]

    def uses_old(self, bot: str) -> bool:
        return not self.reads.get(bot, set()).isdisjoint(self.saw(bot).old_in)

    def test(self, value: str) -> list[key_problems.Group]:
        """Ask the provider about ``value`` as the bots would use it, before it is saved.

        Refuses, as ``CommandFailure``, a value a level file cannot hold. A provider that refuses the
        key, or gives no answer, is an answer here. A test that breaks leaves ``untested``.
        """
        dotenv.set_key(self.path, self.name, value, check_only=True)
        self.value = value
        proposed = {}
        for bot, (needs, values) in self._declared.items():
            if bot in self.bots:
                values = copy.copy(values)
                values[self.name] = env_tiers.Resolution(self.name, value, self.level, None)
            proposed[bot] = needs, values
        return self._ask(lambda: plan_fleet(self.context.paths, self.context.fleet, declared=proposed))

    def _ask(self, plan) -> list[key_problems.Group]:
        """Run the tests that this key is part of in what ``plan`` returns, for the bots that read it from here."""
        try:
            self.check, self.untested = plan().only(self.name, self.bots).run(), None
        except Exception as exc:  # noqa: BLE001 - a test that breaks never stops the change
            self.check, self.untested = None, f"the test could not run ({type(exc).__name__})"
        self.look()
        return key_problems.group_results(self.check.results) if self.check else []

    def look(self) -> None:
        """See what each running bot of this installation has, which of this fleet's are being stopped, and where
        an old key is still written. For the door to ask again each time it uses them: a bot can start, stop,
        restart, or have its stop taken back meanwhile.

        The stops come first. One leaves the record only after its session is gone, so a stop that ends
        between the two is seen as a bot that is not running, never as one that runs on.
        """
        paths, seen = self.context.paths, {}
        self.stopping = frozenset(bot for bot in self.users if _is_stopping(paths.root, paths.bot_runtime(bot)))
        look = Look(paths.root)
        if self.changed_at is None:
            # A bot with a value of its own says nothing of the one that is saved here.
            self.old |= {(look.had.get((self.fleet, bot)) or {}).get(self.name, "") for bot in (*self.bots, *self.blank)} - {""}
        old = self.others
        self.written, self.unreadable = written_in(start_files(look.contexts or (self.context,)), old, self.is_key)
        for who, missed in look.missed().items():
            bot = who[1] if who[0] == self.fleet else None
            one = Seen(missed) if missed else what_it_has(look.had[who], self.name, self.due(bot), old, self.is_key,
                                                          self.own_values.get(bot))
            if not missed and self.source.get(bot) == SETTINGS and one.has != OLD:
                # Claude puts that file's value over the session's, which so does not show what a connector gets.
                one = Seen(OWN if bot in self.own else NONE, one.old_in)
            seen[who] = one
        self.seen = seen

    def saw(self, bot: str) -> Seen:
        """What the last look saw of ``bot``, one of this fleet's."""
        return self.seen.get((self.fleet, bot), Seen(UNSEEN))

    def late(self, bot: str) -> bool:
        """Whether a restart gives ``bot`` something it was not seen with, as far as that can be told."""
        has = self.saw(bot).has
        if bot in self.own:
            own = self.own_values.get(bot)
            return has == NONE or has in (OLD, ANOTHER) and own is not None and not _has_one(self.others, own, self.is_key)
        return has in (OLD, ANOTHER) or bot in self.bots and has in (NONE, UNSEEN)

    @property
    def works(self) -> bool:
        """The provider took the new value, for every bot that reads it from here."""
        groups = key_problems.group_results(self._answered()) if self.check else []
        return bool(groups) and all(group.state == "works" for group in groups)

    def _answered(self) -> list:
        """The results of ``check`` that are about what the bots have instead of an old key."""
        return list(self.check.results)

    def save(self, value: str) -> None:
        """Save ``value``. A failure raises ``CommandFailure``, with the file as it was."""
        self._write(lambda: dotenv.set_key(self.path, self.name, value), lambda: self._holds(value), "saved")

    def _write(self, write, is_done, done: str) -> None:
        def now() -> float:
            return datetime.now(timezone.utc).timestamp()

        try:
            write()
            self.changed_at = now()
        except OSError as exc:
            raise CommandFailure("unavailable", f"the key was not {done} ({exc.strerror or type(exc).__name__}); "
                                                f"{self.path} is as it was") from exc
        except KeyboardInterrupt:
            if not is_done():
                raise
            # It came after the new file was in place: that much is done, so the rest goes on.
            self.changed_at = now()

    def record(self) -> None:
        """Record the change, and the answer to its test. Never raises: the file is changed whatever
        happens here, and what did not is in ``gaps``."""
        self._record(self.action)
        if self.check is not None and self.check.results:
            self._report()

    #: What was done, as its record has it.
    action = "set"

    def _record(self, action: str) -> None:
        """The ``key_changed`` event: which key, where, what and through what. Never the value, its
        length, its last characters or a hash of it."""
        from .plane.emit_api import emit_batch
        from .plane.fleet_events import fleet_event_request

        at = datetime.fromtimestamp(self.changed_at, timezone.utc).isoformat()
        try:
            raw = fleet_event_request(
                "key_changed", fleet=self.fleet, subject_kind="fleet", subject=self.fleet, source=SOURCE,
                occurred_at=at, data={"key": self.name, "level": self.level, **({"bot": self.bot} if self.bot else {}),
                                      "action": action, "by": "terminal"})
            status = emit_batch(self.context.paths.root, [raw])[0].status
        except Exception as exc:  # noqa: BLE001 - the file is changed whatever the Plane does
            self.gaps.append(f"The change itself was not recorded ({type(exc).__name__}).")
        else:
            if status == "spooled":
                self.gaps.append("The change is not recorded yet: its record waits until the Plane can take it.")

    def _report(self) -> None:
        """Record the test's answer. That ends the key's open problem and tells its bots."""
        def deliver(context, bot: str, text: str) -> str:
            return key_problems._deliver(context, bot, text + (
                self.told_when_it_works if self.works and self.due(bot) else ""))

        again = f"Once the Plane is back, `claudlobby --fleet {self.fleet} host credentials check` records it."
        try:
            report = key_problems.report(self.context, self.check, notify=quiet_notify, deliver=deliver, saved=False)
        except Exception as exc:  # noqa: BLE001 - as above
            self.gaps.append(f"The test's answer was not recorded ({type(exc).__name__}). {again}")
            return
        if why := report.record_unusable or report.unrecorded:
            self.gaps.append(f"The test's answer was not recorded: {why}. {again}")
        if missed := unreached(report.sent, self.context.fleet.manager):
            self.gaps.append(f"The message about this key did not reach {', '.join(missed)}.")

    #: What a bot that is told that the key works gets to know besides, since it may run with the one before.
    told_when_it_works = " If your session began before the key was saved, it gets the new one when it next starts."

    def is_back(self, bot: str) -> bool:
        return self.restarted.get(bot, "never asked for") is None

    def restart_command(self, bot: str) -> str:
        return restart_command(self.fleet, bot)

    def restart(self, bot: str) -> None:
        """Restart ``bot``, and keep in ``restarted`` what came of it."""
        from .bot_operations import BotLifecycleError, set_bot_running

        self.restarted[bot] = "it was interrupted from this terminal, and may still be under way"
        try:
            set_bot_running(root=self.context.paths.root, fleet=self.fleet, bot=bot, running=True, restart=True)
        except BotLifecycleError as exc:
            self.restarted[bot] = str(exc)
        except Exception as exc:  # noqa: BLE001 - one bot's restart never stops the next, or hides the save
            self.restarted[bot] = f"the restart failed ({type(exc).__name__})"
        else:
            self.restarted[bot] = None


def restart_command(fleet: str, bot: str) -> str:
    return f"claudlobby --fleet {fleet} bot restart {bot}"


def quiet_notify(context, check, event: str, text: str) -> str:
    """``key_problems._notify`` without its lines for a job's log: this is a person's screen."""
    with redirect_stderr(io.StringIO()):
        return key_problems._notify(context, check, event, text)


def unreached(sent, manager: str) -> list[str]:
    """Whom the messages about a key did not reach, by what their carriers said (``key_problems.Report.sent``)."""
    missed = []
    for said in sent:
        who, _, how = said.partition(": ")
        if who not in (*key_problems.EVENTS, key_problems.UNUSABLE):
            missed += [who] if how.startswith(("failed", "not sent")) else []
            continue
        if "manager failed" in how or "not sent" in how:
            missed.append(manager)
        if "telegram failed" in how:  # and not "unconfigured": then there is no chat to reach
            missed.append("the Telegram chat")
    return missed


def _is_stopping(root: Path, bot_dir: Path) -> bool:
    """Whether a stop is on record for the bot, one that cannot be read included: ``bot restart`` refuses both."""
    try:
        return stop_request.on_record(root, bot_dir) is not None
    except OSError:
        return False  # its restart then says why it is refused


def _sessions(root: Path, fleet: str | None = None) -> tuple[tuple, dict]:
    """The applied teams of this installation, or ``fleet`` alone, and each of their bots' sessions with the call that
    asks for the process in it (``observe_sessions``). Both are empty when that cannot be read."""
    from .directory import published_directory
    from .directory_observations import observe_sessions

    try:
        found = published_directory(root, fleet)
        return found.contexts, observe_sessions(found, monotonic() + _LOOK_S)
    except Exception:  # noqa: BLE001 - a session that cannot be seen is one that may run
        return (), {}


def _processes(sessions: dict) -> dict:
    """The process in each of ``sessions`` now. They are asked at the same time, so one that hangs holds up no other."""
    with ThreadPoolExecutor() as pool:
        return dict(zip(sessions, pool.map(lambda one: one[1](), sessions.values())))


def _told(found: env_tiers.Resolution) -> str | None:
    """The value of a level's line without a comment behind it, when its form is one that every shell reads alike."""
    alike = _ALIKE.fullmatch(dotenv.written(found.path).get(found.name, "").partition("=")[2])
    return next((one for one in alike.groups() if one is not None), None) if alike else None


def _own_line(context, bot: str, name: str, found, level: str) -> tuple[str, str, str | None] | None:
    """The line of its own that ``bot`` has for ``name`` and that wins over ``level``: which place it is in, that place
    in words, and its value, None when that cannot be told. ``found`` is what the bot resolves it to."""
    line = next(iter(lines_giving(context, bot, name, found)), None)
    if line is None or line.level not in OF_A_BOT or line.level == level:
        return None
    if line.level == SETTINGS:
        return SETTINGS, str(line.file), in_settings(context, bot, name)[1]
    if line.level == "bot":
        return "bot", str(line.file), _told(found)
    return line.level, f"the {env_tiers.place(line.level, bot, line.file)}", found.value


class Line(NamedTuple):
    """A line that gives a bot a value for one name: where it is, and whether it is empty. Never the value."""

    level: str
    #: None for a line of a wider level that does not win.
    file: Path | None
    empty: bool
    #: The bot, for a line that no other one can have.
    owner: str = ""


def lines_giving(context, bot: str, name: str, found) -> list[Line]:
    """Every line that gives ``bot`` a value for ``name``, the one that wins first: a Claude settings file's, then
    fleet.yaml's, then those of its levels. ``found`` is what the bot resolves the last two to."""
    paths = context.paths
    lines = [Line(SETTINGS, path, not given) for path, given in _in_settings(context, bot, name)]
    if found is None:
        return lines
    own = {**dict.fromkeys(env_tiers.IN_FLEET_YAML, paths.fleet_yaml), "bot": paths.bot_runtime(bot) / ".env"}
    for level, has_value in reversed(found.assignments or ((found.tier, bool(found.value)),)):
        if level == "root" and lines and lines[-1].level == "fleet" and paths.fleet_config_dir == paths.root:
            continue  # a fleet in the installation's own folder has one file for both
        file = found.path if level == found.tier and found.path else own.get(level)
        lines.append(Line(level, file, not has_value, bot if level in own else ""))
    return lines


def _in_settings(context, bot: str, name: str) -> list[tuple[Path, str]]:
    """The Claude settings files that give ``bot`` a value for ``name``, the one that wins first, each with that."""
    files = _settings_files(context.fleet.bots[bot], context.fleet, context.paths)
    return [(path, str(given)) for path in reversed(files) if (given := _settings_env(path).get(name)) is not None]


def in_settings(context, bot: str, name: str) -> tuple[Path, str] | None:
    """The Claude settings file that gives ``bot`` a value for ``name``, the one that wins, and that value."""
    return next(iter(_in_settings(context, bot, name)), None)


def bots_using(plan, name: str, done: str, besides=(), bot: str | None = None, reads=None) -> list[str]:
    """The bots that use ``name``, by a ``FleetPlan`` or by ``reads`` from one, or ``bot`` alone. A name that none uses is
    refused, without being repeated since it may be a value typed in the wrong place; ``done`` is what so was not done.
    The refusal names the keys that they do use, with those of ``besides``."""
    reads = {one: names for one, names in (plan.reads if reads is None else reads).items() if bot in (None, one)}
    if users := [one for one in sorted(reads) if name in reads[one]]:
        return users
    needs = [plan.needs[one] for one in reads]
    known = sorted({need.name for one in needs for need in one}.union(besides))
    unread = sorted({tool for one in needs for tool in getattr(one, "unread", {})})
    who, theirs = (f"{bot} reads no", "it reads") if bot else (f"no bot of {plan.fleet.name} reads a", "its bots read")
    raise CommandFailure(
        "not_found", f"{who} key by that name, so nothing was {done}",
        hint=(f"{theirs} {', '.join(known) or 'no key'}. A connector just added to fleet.yaml counts "
              "once that is applied with claudlobby host update apply")
        + (f". Which keys these tools read cannot be told: {', '.join(unread)}" if unread else ""))


def refuse_another_teams_bot(config, bot: str | None) -> None:
    """Refuse a ``bot`` that the fleet does not have, without repeating what was typed."""
    if bot is not None and bot not in config.bots:
        raise CommandFailure("not_found", f"{config.name} has no bot by that name",
                             hint=f"its bots are {', '.join(sorted(config.bots))}")


class Reading(NamedTuple):
    """What a change of one key is worked out from, read once."""

    context: Any
    #: `declared_and_resolved`, with every tool readable.
    declared: dict
    plan: Any
    #: The level that is changed, and the less specific ones, the least specific first.
    level: env_tiers.EnvTier
    wider: list[env_tiers.EnvTier]
    #: The names of the keys each bot uses.
    uses: dict[str, set[str]]
    #: The same, with the name that a Telegram bot's channel has its token under.
    reads: dict[str, set[str]]
    #: Those of other teams that get ``name`` from the same file.
    also: tuple[Reader, ...]
    #: The variable that names a file which may hold the same key, where a bot has one.
    beside: str | None


def read_for(*, root: Path, fleet: str | None, name: str, bot: str | None) -> Reading:
    """Read what a change of ``name`` for the whole fleet, or for ``bot`` alone, is worked out from.

    Refuses a name that no key can have, a bot that is not the fleet's, and a tool that cannot be read: then which
    bots use the key is not known."""
    context, _origin = resolve_operation_scope(root=root, fleet=fleet)
    paths, config = context.paths, context.fleet
    refusal = dotenv.name_refusal(name)
    if refusal is not None:
        raise CommandFailure("invalid_argument", refusal)
    refuse_another_teams_bot(config, bot)
    declared = declared_and_resolved(config, paths)
    for one, (needs, _values) in declared.items():
        for why in getattr(needs, "unread", {}).values():
            raise DeclarationsUnreadable(one, ValueError(why))
    plan = plan_fleet(paths, config, declared=declared)
    uses, reads = plan.reads, plan.reads
    for target in plan.targets:
        if target.service == "telegram":  # one with no name of its own for its token declares none
            uses[target.bot].add(target.key)
            reads[target.bot] |= {target.key, TELEGRAM_PLUGIN_TOKEN_VAR}  # which start-bot.sh gives every channel
    file = f"{name}_PATH"
    beside = file if any(not unset(values.get(file)) for _needs, values in declared.values()) else None
    tiers = env_tiers.read_tiers(paths, bot_name=bot, fleet_name=config.name)
    at = next(at for at, tier in enumerate(tiers) if tier.tier == ("fleet" if bot is None else "bot"))
    if tiers[at].path is None:
        raise CommandFailure("conflict", f"{config.name} has no folder of its own to save a key in")
    # A fleet in the installation's own folder has one file for two levels, and the other teams read it as the second.
    wider = [tier for tier in tiers[:at] if tier.path != tiers[at].path]
    also = tuple(_other_teams(context, name, tiers[at].path)) if len(wider) < at else ()
    return Reading(context, declared, plan, tiers[at], wider, uses, reads, also, beside)


def _other_teams(context, name: str, path: Path) -> list[Reader]:
    """The bots of the installation's other teams that get ``name`` from ``path``, and those for which that is not
    known."""
    from .key_listing import _used_for

    contexts, found = _sessions(context.paths.root)[0], []
    if not contexts:
        return [Reader("another team", why="the teams could not be looked up")]
    for team in contexts:
        paths, fleet = team.paths, team.fleet
        if fleet.name == context.fleet.name:
            continue
        try:
            declared = declared_and_resolved(fleet, paths)
            plan = plan_fleet(paths, fleet, declared=declared)
        except (DeclarationsUnreadable, env_tiers.ResolverUnavailable):
            found.append(Reader(f"the team {fleet.name}", why="its keys cannot be read"))
            continue
        for bot, (needs, values) in declared.items():
            if not any(line.file == path for line in lines_giving(team, bot, name, values.get(name))[:1]):
                continue
            who, targets = f"{bot} of {fleet.name}", [target for target in plan.targets if target.bot == bot]
            if uses := _used_for(name, needs, targets):
                found.append(Reader(who, (fleet.name, bot), " and ".join(sorted(uses))))
            elif unread := getattr(needs, "unread", None):
                found.append(Reader(who, why=f"which keys its tool {min(unread)} reads cannot be told"))
    return found


def begin_set(*, root: Path, fleet: str | None, name: str, bot: str | None = None) -> KeyChange:
    """What saving ``name`` for the whole fleet, or for ``bot`` alone, would touch. Changes nothing.

    Refuses, before anybody is asked for a value, a name no bot reads, without repeating it since it
    may be a value typed in the wrong place, and a level file that could not take the key, or whose
    shell would stop before it.
    """
    context, declared, plan, level, wider, uses, reads, also, beside = read_for(root=root, fleet=fleet, name=name, bot=bot)
    config, targets, users = context.fleet, plan.targets, bots_using(plan, name, "changed", bot=bot, reads=uses)
    values = {one: declared[one][1].get(name) for one in users}
    at_bot = {one: line for one, found in values.items() if (line := _own_line(context, one, name, found, level.tier))}
    bots = tuple(one for one in users if one not in at_bot)
    needs = [need for needs, _values in declared.values() for need in needs if need.name == name]
    # A Telegram bot whose own variable is unset runs with the token in its channel's folder.
    tokens = {target.bot: channel_token(config.bots[target.bot]) for target in targets
              if target.bot in values and target.key == name and target.service == "telegram"
              and not getattr(values[target.bot], "value", "")}
    at = {tier.tier: found for tier in (*wider, level) if (found := env_tiers.cascade([tier]).get(name))}
    here, before = at.pop(level.tier, None), list(at.values())
    was = here or (before[-1] if before else None)
    was = None if was is None or was.empty else was
    old, unclear = {was and _told(was), *tokens.values()} - {"", None}, None
    if was and _told(was) is None:
        unclear = was.path, _bare(was.value)
    for one, token in tokens.items():
        if token is None:
            unclear = _channel_file(config.bots[one]), None
    dotenv.set_key(level.path, name, "x", check_only=True)
    stops = _shell_stops_at(level.path, name)
    if stops is not None and at:  # an empty line hides nothing, but a shell takes it like any other
        raise _unread(level.path, name, stops, list(at)[-1])
    return KeyChange(
        context, name, level.path, bots, **own_lines(at_bot), channel=channels(targets, name), reads=reads, old=old,
        unclear=unclear, level=level.tier, bot=bot, also=also, beside=beside,
        shared=tuple(tier.path for tier in wider if bot),
        hides=tuple(tier for tier, found in at.items() if not found.empty),
        replaces=bool(here and not here.empty), what="key" if _names_a_key(name, needs) else "value",
        _declared=declared)


def channels(targets, name: str) -> frozenset[str]:
    """The Telegram bots whose token ``name`` is, by their own name for it or by the one that every channel reads."""
    return frozenset(target.bot for target in targets if target.service == "telegram"
                     and name in (target.key, TELEGRAM_PLUGIN_TOKEN_VAR))


def own_lines(at_bot: dict[str, tuple[str, str, str | None]]) -> dict[str, dict[str, str]]:
    """The fields of a ``KeyChange`` that say what lines of their own its bots have, by ``_own_line`` for each."""
    return dict(own={one: place for one, (_, place, value) in at_bot.items() if value != ""},
                blank={one: place for one, (_, place, value) in at_bot.items() if value == ""},
                own_values={one: value for one, (_, _, value) in at_bot.items() if value},
                source={one: source for one, (source, _, _) in at_bot.items()})


def _unread(path: Path, name: str, stops: int, other: str) -> CommandFailure:
    """The refusal when something above ``name`` stops a bot's shell and a less specific level has the name too.

    A bot gets each key twice: from ``start-bot.sh``, which reads the levels row by row and gets past
    such a line, then from its session's own shell, which does not. The shell's word is the last, so
    the bot would run with the other level's value while every check reads this one. With no such
    value, the first reading stands and nothing is wrong.
    """
    what, repair = stopped_shell(path, name, stops)
    return CommandFailure(
        "conflict", f"{what}, so the bots would run with the {other} level's {name}, not the one saved here; "
                    "nothing was changed", hint=f"{repair}; then run the command again")


def stopped_shell(path: Path, name: str, stops: int) -> tuple[str, str]:
    """What ``_shell_stops_at`` found, in words, and what repairs it. An empty line below it takes nothing away until a
    shell reaches it, so whatever key that is for, it goes first."""
    first = "first delete each line below {} that has a name and no value, unless that is meant to take the key away; then "
    if stops:
        return (f"line {stops} of {path} stops a bot's shell from reading the lines below it",
                first.format(f"line {stops}") + f"put single quotes around the value on line {stops}, or delete line {stops} "
                "if no bot needs it")
    return (f"something in {path}, above the line for {name}, has no end, such as an if or a brace, and stops a bot's "
            "shell from reading that line", first.format("it") + "end it, or delete it")
