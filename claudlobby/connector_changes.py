"""Change a key, and say which bots run with the new one (#3401).

The one operation behind every door that changes a key. Its order is fixed:
the change, its test, a summary, the owner's yes, then the save. Nothing here
prints or asks. Each step returns what there is to show, and the door shows it
and brings the answers back:

    change = begin_set(root=, fleet=, name=)   what the save would touch; it
                                               refuses what could not be saved
    change.test(value)                         the provider's answer, unsaved
    change.already(value)                      whether it is what the file holds:
                                               then there is nothing to save or record
    change.save(value)                         saved, or raises with nothing changed
    change.record()                            what is recorded and told about it
    change.look()                              what each running bot has, now
    change.restart(bot)                        one bot, on a yes for that bot

The bots are those of the applied configuration, as the hourly key check reads
them. What a running bot has of the key is looked at in its session
(`session_environment`) and never worked out from its files. A connector file or
a Claude settings file can give a connector a value the session does not have:
the search for the old key in the files a bot starts from covers those too.

A value is held in memory only: no result, error, record or argument carries any
part of it, its length or its hash.
"""

from __future__ import annotations

from contextlib import redirect_stderr
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
import os
from pathlib import Path
import re
import subprocess
from time import monotonic
from typing import Any

from . import dotenv, env_tiers, key_problems, session_environment, stop_request
from .command_result import CommandFailure
from .config import TELEGRAM_PLUGIN_TOKEN_VAR, telegram_channel_rel, telegram_handle
from .credentials import declared_and_resolved
from .key_checks import CHANNEL_TOKEN_FILE, FleetCheck, channel_token, plan_fleet
from .operation_context import resolve_operation_scope

SOURCE = "connector-keys"

#: What a running bot was seen to have of the key, or why nothing was seen.
NEW, OLD, OWN, ANOTHER, NONE = "new", "old", "own", "another", "none"
UNSEEN, STOPPED = "not_known", "not_running"
#: A session that does not answer in this time was not seen. It is there for one that hangs.
_LOOK_S = 60.0
#: A key shorter than this, as in ``credentials.shown_ending``, can be in another text by chance.
_FINDABLE = 12
#: A line that gives one name a value, in a level file, ``bot.conf`` or a JSON file, without its quotes.
_LINE = re.compile(r"\s*(?:export\s+)?([A-Za-z_]\w*)\s*[=:]\s*(.*?)[,;]?(?:\s+#.*)?\s*")
#: A value that a shell reads as ``dotenv`` does, however its line is written.
_PLAIN = re.compile(r"[A-Za-z0-9_./,:@%+=-]+")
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
    return bool(declared) and all(need.secret for need in declared) and not name.endswith(("_PATH", "_ID", "_USER"))


def _bare(text: str) -> str:
    """``text`` without what a shell takes away: quotes and backslashes, also in the middle of a value."""
    return re.sub(r"\\\n|[\"'\\]", "", text)


def _has_one(keys, text: str, is_key: bool) -> bool:
    """Whether ``text`` is one of ``keys``. It is enough that it holds one, as an address holds a password, when
    that is a key and long enough not to be there by chance."""
    return any(key in _bare(text) if is_key and len(key) >= _FINDABLE else key == _bare(text)
               for key in map(_bare, keys))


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


def written_in(files, old, is_key: bool) -> tuple[list[tuple[Path, str | None]], list[Path]]:
    """Where an old key stands as text in ``files``, outside a comment: each file, with the variable when the line
    gives it to one. And the files that could not be read."""
    found, unreadable = {}, []
    for path in files:
        try:
            text = path.read_text(errors="replace")
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            unreadable.append(path)
            continue
        for line in _bare(text).splitlines():
            sets = _LINE.fullmatch(line)
            if not line.lstrip().startswith("#") and (
                    _has_one(old, line, is_key) or sets and _has_one(old, sets[2], is_key)):
                found[path, sets and sets[1]] = None
    return list(found), unreadable


def why_keep(name: str, fleet: str, reads, seen: dict[tuple[str, str], Seen], written, unreadable) -> list[str]:
    """Why an old key has to stay valid, as one phrase each: every bot that has it or may have it and uses it, by the
    names in ``reads`` for the bots of this ``fleet``, and every file that would give it to a bot. What another
    fleet's bot uses is not known here, so whatever name that has it under counts."""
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
    for path, variable in written:
        made = path.name in ("bot.conf", ".mcp.json")
        why.append(f"{path} has it" + (f", as {variable}" if variable else "") + ", so replace or delete it " + (
            "first in the fleet's own files, which that one is made from" if made else "there first"))
    return [*why, *(f"{path} could not be read, and may have it" for path in unreadable)]


def _channel_file(bot) -> Path:
    """The ``.env`` in the folder of a Telegram bot's channel, which that reads its token from."""
    return Path.home() / telegram_channel_rel(telegram_handle(bot)) / CHANNEL_TOKEN_FILE


def start_files(contexts) -> list[Path]:
    """Every file the bots of these teams start from that can hold a key: the ``.env`` levels, ``bot.conf``, the
    folder of a Telegram channel, and the files of Claude's that can give a connector a variable."""
    from .composer import account_settings_path

    found = {Path.home() / ".env": None}
    for context in contexts:
        paths, fleet = context.paths, context.fleet
        found |= dict.fromkeys((paths.root / ".env", paths.fleet_config_dir / ".env"))
        for name, bot in fleet.bots.items():
            folder = paths.bot_runtime(name)
            found |= dict.fromkeys((folder / ".env", folder / "bot.conf", folder / ".mcp.json",
                                    folder / ".claude/settings.local.json", account_settings_path(bot, fleet, paths)))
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


@dataclass
class KeyChange:
    """One key at the fleet level: what saving it touches, and then what came of it."""

    context: Any = field(repr=False)
    name: str
    path: Path
    #: The bots that read the key from this level once it is saved.
    bots: tuple[str, ...]
    #: The bots that keep a value of their own for it, each with the file that has it: the bot's ``.env``, or
    #: ``bot.conf``, which is read after every ``.env`` and so wins.
    own: dict[str, Path]
    #: The bots an empty line of their own leaves without the key, each with the file that has the line.
    blank: dict[str, Path]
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
    #: The names of the keys each bot of this fleet uses, by what it declares.
    reads: dict[str, set[str]] = field(default_factory=dict)
    #: A file whose old value cannot be told from its text, and what it looks like. A bot seen with that settles it.
    unclear: tuple[Path, str | None] | None = field(default=None, repr=False)
    level: str = "fleet"
    #: The value to save, once there is one.
    value: str = field(default="", repr=False)
    #: What the last ``look`` saw, by fleet and bot: every bot of this installation, other teams' too.
    seen: dict[tuple[str, str], Seen] = field(default_factory=dict)
    #: The bots with a stop on record, which run on until it is carried out or taken back.
    stopping: frozenset[str] = frozenset()
    #: Where it found an old key as text, each file with its variable, and the files it could not read.
    written: list[tuple[Path, str | None]] = field(default_factory=list)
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
    def others(self) -> set[str]:
        """The old values that are not the new one."""
        return self.old - {self.value}

    @property
    def keep(self) -> list[str] | None:
        """Why the key before this one has to stay valid at its provider, as one phrase each, as of the last look.
        Empty when nothing here needs it, and None when no other key was there."""
        unclear = None if self.kept or self.unclear is None or self.unclear[1] in self.old else self.unclear[0]
        if not self.is_key or not (self.others or unclear or self.old and not self.kept):
            return None
        if not unclear and (not self.others or any(
                _has_one((one,), self.value, True) or _has_one((self.value,), one, True) for one in self.others)):
            return ["this one looks like the same key"]
        why = why_keep(self.name, self.fleet, self.reads, self.seen, self.written, self.unreadable)
        if unclear and unclear not in self.unreadable:
            why.append(f"what it was cannot be told from {unclear}")
        return why if self.works else [*why, "this one is not known to work"]

    @property
    def unused_in(self) -> list[str]:
        """The bots of this fleet seen with an old key only under names that they do not use, by what they declare."""
        return [bot for (team, bot), one in sorted(self.seen.items())
                if team == self.fleet and one.old_in and self.is_key and not self.uses_old(bot)]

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
        try:
            plan = plan_fleet(self.context.paths, self.context.fleet, declared=proposed)
            self.check, self.untested = plan.only(self.name, self.bots).run(), None
        except Exception as exc:  # noqa: BLE001 - a test that breaks never stops the save
            self.check, self.untested = None, f"the test could not run ({type(exc).__name__})"
        self.look()
        return key_problems.group_results(self.check.results) if self.check else []

    def look(self) -> None:
        """See what each running bot of this installation has, which of this fleet's are being stopped, and where
        an old key is still written. For the door to ask again each time it uses them: a bot can start, stop,
        restart, or have its stop taken back meanwhile.

        The stops come first. One leaves the record only after its session is gone, so a stop that ends
        between the two is seen as a bot that is not running, never as one that runs on. Each session is asked
        for its process again at the end: a bot that restarted meanwhile was not seen.
        """
        paths, seen = self.context.paths, {}
        self.stopping = frozenset(bot for bot in self.users if _is_stopping(paths.root, paths.bot_runtime(bot)))
        contexts, sessions = _sessions(paths.root)
        first = {who: process() for who, (_session, process) in sessions.items()}
        # Each bot's other keys are in here too, so nothing but this look has it.
        had = {who: process and session_environment.read(process) for who, process in first.items()}
        if self.changed_at is None:
            # A bot with a value of its own says nothing of the one that is saved here.
            self.old |= {(had.get((self.fleet, bot)) or {}).get(self.name, "") for bot in (*self.bots, *self.blank)} - {""}
        old = self.others
        self.written, self.unreadable = written_in(start_files(contexts or (self.context,)), old, self.is_key)
        for who, (session, process) in sessions.items():
            now = process()
            if had[who] and now == first[who]:
                own = self.own_values.get(who[1]) if who[0] == self.fleet else None
                seen[who] = what_it_has(had[who], self.name, self.value, old, self.is_key, own)
            else:
                seen[who] = Seen(STOPPED if session == "absent" and not (now or first[who]) else UNSEEN)
        self.seen = seen

    def saw(self, bot: str) -> Seen:
        """What the last look saw of ``bot``, one of this fleet's."""
        return self.seen.get((self.fleet, bot), Seen(UNSEEN))

    def late(self, bot: str) -> bool:
        """Whether a restart gives ``bot`` something it was not seen with, as far as that can be told."""
        has = self.saw(bot).has
        if bot in self.own:
            return has == NONE or has == ANOTHER and bot in self.own_values or (
                has == OLD and (self.own[bot], self.name) not in self.written)
        return has in (OLD, ANOTHER) or bot in self.bots and has in (NONE, UNSEEN)

    @property
    def works(self) -> bool:
        """The provider took the new value, for every bot that reads it from here."""
        groups = key_problems.group_results(self.check.results) if self.check else []
        return bool(groups) and all(group.state == "works" for group in groups)

    def save(self, value: str) -> None:
        """Save ``value``. A failure raises ``CommandFailure``, with the file as it was."""
        def now() -> float:
            return datetime.now(timezone.utc).timestamp()

        try:
            dotenv.set_key(self.path, self.name, value)
            self.changed_at = now()
        except OSError as exc:
            raise CommandFailure("unavailable", f"the key was not saved ({exc.strerror or type(exc).__name__}); "
                                                f"{self.path} is as it was") from exc
        except KeyboardInterrupt:
            if not self._holds(value):
                raise
            # It came after the new file was in place: the key is saved, so the rest goes on.
            self.changed_at = now()

    def record(self) -> None:
        """Record the save, and the answer to its test. Never raises: the key is saved whatever
        happens here, and what did not is in ``gaps``."""
        self._record("set")
        if self.check is not None and self.check.results:
            self._report()

    def _record(self, action: str) -> None:
        """The ``key_changed`` event: which key, where, what and through what. Never the value, its
        length, its last characters or a hash of it."""
        from .plane.emit_api import emit_batch
        from .plane.fleet_events import fleet_event_request

        at = datetime.fromtimestamp(self.changed_at, timezone.utc).isoformat()
        try:
            raw = fleet_event_request(
                "key_changed", fleet=self.fleet, subject_kind="fleet", subject=self.fleet, source=SOURCE,
                occurred_at=at, data={"key": self.name, "level": self.level, "action": action, "by": "terminal"})
            status = emit_batch(self.context.paths.root, [raw])[0].status
        except Exception as exc:  # noqa: BLE001 - the key is saved whatever the Plane does
            self.gaps.append(f"The change itself was not recorded ({type(exc).__name__}).")
        else:
            if status == "spooled":
                self.gaps.append("The change is not recorded yet: its record waits until the Plane can take it.")

    def _report(self) -> None:
        """Record the test's answer. That ends the key's open problem and tells its bots."""
        missed = []

        def deliver(context, bot: str, text: str) -> str:
            if self.works:
                text += " If your session began before the key was saved, it gets the new one when it next starts."
            said = key_problems._deliver(context, bot, text)
            if said.startswith((f"{bot}: failed", f"{bot}: not sent")):
                missed.append(bot)
            return said

        def notify(context, check, event: str, text: str) -> str:
            with redirect_stderr(io.StringIO()):  # its lines are for a job's log, and this is a person's screen
                said = key_problems._notify(context, check, event, text)
            if "manager failed" in said or "not sent" in said:
                missed.append(context.fleet.manager)
            if "telegram failed" in said:  # and not "unconfigured": then there is no chat to reach
                missed.append("the Telegram chat")
            return said

        again = f"Once the Plane is back, `claudlobby --fleet {self.fleet} host credentials check` records it."
        try:
            report = key_problems.report(self.context, self.check, notify=notify, deliver=deliver)
        except Exception as exc:  # noqa: BLE001 - as above
            self.gaps.append(f"The test's answer was not recorded ({type(exc).__name__}). {again}")
            return
        if why := report.record_unusable or report.unrecorded:
            self.gaps.append(f"The test's answer was not recorded: {why}. {again}")
        if missed:
            self.gaps.append(f"The message about this key did not reach {', '.join(missed)}.")

    def is_back(self, bot: str) -> bool:
        return self.restarted.get(bot, "never asked for") is None

    def restart_command(self, bot: str) -> str:
        return f"claudlobby --fleet {self.fleet} bot restart {bot}"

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


def _is_stopping(root: Path, bot_dir: Path) -> bool:
    """Whether a stop is on record for the bot, one that cannot be read included: ``bot restart`` refuses both."""
    try:
        return stop_request.on_record(root, bot_dir) is not None
    except OSError:
        return False  # its restart then says why it is refused


def _sessions(root: Path) -> tuple[tuple, dict]:
    """The applied teams of this installation, and each of their bots' sessions with the call that asks for the
    process in it (``observe_sessions``). Both are empty when that cannot be read."""
    from .directory import published_directory
    from .directory_observations import observe_sessions

    try:
        found = published_directory(root)
        return found.contexts, observe_sessions(found, monotonic() + _LOOK_S)
    except Exception:  # noqa: BLE001 - a session that cannot be seen is one that may run
        return (), {}


def _told(found: env_tiers.Resolution) -> str | None:
    """The value of a level's line, when every shell reads that as ``dotenv`` does."""
    line = dotenv.key_line(found.name, found.value)
    return found.value if _PLAIN.fullmatch(found.value) or dotenv.written(found.path).get(found.name) == line else None


def begin_set(*, root: Path, fleet: str | None, name: str) -> KeyChange:
    """What saving ``name`` for the whole fleet would touch. Changes nothing.

    Refuses, before anybody is asked for a value, a name no bot reads, without repeating it since it
    may be a value typed in the wrong place, and a level file that could not take the key, or whose
    shell would stop before it.
    """
    context, _origin = resolve_operation_scope(root=root, fleet=fleet)
    paths, config = context.paths, context.fleet
    refusal = dotenv.name_refusal(name)
    if refusal is not None:
        raise CommandFailure("invalid_argument", refusal)
    declared = declared_and_resolved(config, paths)
    reads: dict[str, set[str]] = {bot: {need.name for need in needs} for bot, (needs, _values) in declared.items()}
    targets = plan_fleet(paths, config, declared=declared).targets
    for target in targets:
        reads[target.bot].update(target.reads)
        if target.service == "telegram":
            reads[target.bot].add(TELEGRAM_PLUGIN_TOKEN_VAR)  # its token goes to the channel by that name
    users = [bot for bot in sorted(reads) if name in reads[bot]]
    if not users:
        known = sorted({need.name for needs, _values in declared.values() for need in needs})
        raise CommandFailure(
            "not_found", f"no bot of {config.name} reads a key by that name, so nothing was changed",
            hint=(f"its bots read {', '.join(known) or 'no key'}. A connector just added to fleet.yaml counts "
                  "once that is applied with claudlobby host update apply"))
    tiers = {tier.tier: tier for tier in env_tiers.read_tiers(paths, fleet_name=config.name)}
    level = tiers["fleet"]
    if level.path is None:
        raise CommandFailure("conflict", f"{config.name} has no folder of its own to save a key in")
    values = {bot: declared[bot][1].get(name) for bot in users}
    # A line of its own: whether it is empty, the file it is in, and its value where that can be told.
    at_bot = {bot: (found.empty, found.path, _told(found)) for bot, found in values.items()
              if found is not None and found.tier == "bot"}
    for bot in users:
        conf, settings = paths.bot_runtime(bot) / "bot.conf", config.bots[bot]
        if name in settings.env:
            value = str(settings.env[name])
            at_bot[bot] = not value, conf, value if _PLAIN.fullmatch(value) else None
        if name in settings.secret_files:  # a path in the fleet's folder
            at_bot[bot] = False, conf, None
    bots = tuple(bot for bot in users if bot not in at_bot)
    needs = [need for needs, _values in declared.values() for need in needs if need.name == name]
    # A Telegram bot whose own variable is unset runs with the token in its channel's folder.
    tokens = {target.bot: channel_token(config.bots[target.bot]) for target in targets
              if target.key == name and target.service == "telegram" and not getattr(values[target.bot], "value", "")}
    at = {tier: found for tier in ("host", "root", "fleet") if (found := env_tiers.cascade([tiers[tier]]).get(name))}
    fleets, before = at.pop("fleet", None), list(at.values())
    was = fleets or (before[-1] if before else None)
    was = None if was is None or was.empty else was
    old, unclear = {was and _told(was), *tokens.values()} - {"", None}, None
    if was and _told(was) is None:
        unclear = was.path, _bare(was.value)
    for bot, token in tokens.items():
        if token is None:
            unclear = _channel_file(config.bots[bot]), None
    dotenv.set_key(level.path, name, "x", check_only=True)
    stops = _shell_stops_at(level.path, name)
    if stops is not None and at:  # an empty line hides nothing, but a shell takes it like any other
        raise _unread(level.path, name, stops, "root" if "root" in at else "host")
    return KeyChange(
        context, name, level.path, bots, own={bot: path for bot, (empty, path, _) in at_bot.items() if not empty},
        blank={bot: path for bot, (empty, path, _) in at_bot.items() if empty},
        own_values={bot: value for bot, (_, _, value) in at_bot.items() if value}, reads=reads, old=old, unclear=unclear,
        hides=tuple(tier for tier, found in at.items() if not found.empty),
        replaces=bool(fleets and not fleets.empty), what="key" if _names_a_key(name, needs) else "value",
        _declared=declared)


def _unread(path: Path, name: str, stops: int, other: str) -> CommandFailure:
    """The refusal when something above ``name`` stops a bot's shell and a less specific level has the name too.

    A bot gets each key twice: from ``start-bot.sh``, which reads the levels row by row and gets past
    such a line, then from its session's own shell, which does not. The shell's word is the last, so
    the bot would run with the other level's value while every check reads this one. With no such
    value, the first reading stands and nothing is wrong.
    """
    what = (f"line {stops} of {path} stops a bot's shell from reading the lines below it" if stops else
            f"something in {path}, above the line for {name}, has no end, such as an if or a brace, and stops a bot's "
            "shell from reading that line")
    return CommandFailure(
        "conflict", f"{what}, so the bots would run with the {other} level's {name}, not the one saved here; "
                    "nothing was changed",
        hint="put single quotes around the value on that line, or delete the line, then run the command again" if stops
        else "end it, or delete it, then run the command again")
