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
    change.look()                              each bot's session and stop, now
    change.restart(bot)                        one bot, on a yes for that bot
    change.runs_with(bot)                      what its files give it now, or not yet

The bots are those of the applied configuration, as the hourly key check reads
them. A value is held in memory only: no result, error, record or argument
carries any part of it, its length or its hash.
"""

from __future__ import annotations

from contextlib import redirect_stderr
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
from time import monotonic
from typing import Any

from . import dotenv, env_tiers, key_problems, stop_request
from .command_result import CommandFailure
from .credentials import declared_and_resolved
from .key_checks import FleetCheck, channel_token, plan_fleet
from .operation_context import resolve_operation_scope

SOURCE = "connector-keys"

#: What a bot's session has of a key (``session_has``), and a bot with no session.
CURRENT, OLD, UNSURE, STOPPED = "current", "restart", "restart_to_be_sure", "not_running"
#: A session's start file is written about when its shell reads the keys, not exactly then.
_START_SLACK_S = 60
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


def _looks_old(value: str, old, is_key: bool) -> bool:
    """Whether ``value`` is one of ``old``, in this form or another: a reader here keeps the ``;`` or the comment a
    person wrote after a value, and a shell does not. Of a key it is enough that one holds the other."""
    def bare(text: str) -> str:
        return re.sub(r";?(\s+#.*)?$", "", text)

    return any(bare(value) == bare(one) or is_key and (value in one or one in value) for one in old)


def _changed_at(path: Path) -> float | None:
    """When ``path`` got the state it has now, None when it is not there. That is the latest of its times: a file
    put back from a copy keeps the time it was modified, a link has times of its own, and the system sets the
    other time itself."""
    try:
        return max(at for found in (path.stat(), path.lstat()) for at in (found.st_mtime, found.st_ctime))
    except OSError:
        return None


def _told_to_read(start_file: Path) -> set[str] | None:
    """The files a session's shell was told to read by ``.tmux-env``, or None when a line cannot be read here: for
    some characters bash's ``printf %q`` writes a form of its own, ``$'...'``."""
    try:
        lines = [line for line in start_file.read_text(errors="replace").split("\n") if line.startswith(". ")]
        return None if any("$'" in line for line in lines) else {os.path.realpath(shlex.split(line)[1]) for line in lines}
    except (OSError, ValueError, IndexError):
        return None


def session_has(bot_dir: Path, fleet: tuple[Path, float] | None, *, now: float) -> str:
    """Whether the session in ``bot_dir`` has what the level files give it now, for one key: ``CURRENT``, ``OLD``
    when it began before the last change of the ``fleet`` file, given with its time, and else ``UNSURE``.

    ``start-bot.sh`` writes ``.tmux-env``, which names the level files that are there, brings the plugins up to
    date, starts the session, whose shell reads the files that are named, then writes ``data/.spawn``. So a session
    has what a file says now when that file is named and older than ``.tmux-env``, and nothing of a file that is
    neither there nor named. Two files bear on the key, the bot's own one last. With no ``fleet`` the bot's own
    line is what decides. ``OLD`` needs more than a minute, and nothing is known from a start that is not over or
    is still to come, as after a clock was set back.
    """
    own, told = bot_dir / ".env", _told_to_read(bot_dir / ".tmux-env")
    try:
        prepared, started = ((bot_dir / one).stat().st_mtime for one in (".tmux-env", "data/.spawn"))
    except OSError:
        return UNSURE

    def was_read(path: Path, changed: float | None) -> bool:
        named = os.path.realpath(path) in told
        return named and changed < prepared if changed is not None else not named

    if told is None or not prepared <= started <= now or not was_read(own, _changed_at(own)):
        return UNSURE
    if fleet is None or was_read(*fleet):
        return CURRENT
    return OLD if started + _START_SLACK_S < fleet[1] <= now else UNSURE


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


def _shell_gets_to(path: Path, name: str) -> bool:
    """Whether a bot's own shell gets to the line for ``name`` in its own file. One that does not has the fleet's."""
    try:
        return _shell_stops_at(path, name) is None
    except CommandFailure:  # a line that is not to be replaced is there to be read
        return True


@dataclass
class KeyChange:
    """One key at the fleet level: what saving it touches, and then what came of it."""

    context: Any = field(repr=False)
    name: str
    path: Path
    #: The bots that read the key from this level once it is saved.
    bots: tuple[str, ...]
    #: The bots that keep a value of their own for it, at the bot level.
    own: tuple[str, ...]
    #: The bots an empty line of their own leaves without the key, each with the file that has the line.
    blank: dict[str, Path]
    #: What a bot with no line of its own had before, from any level or a Telegram channel's folder.
    old: frozenset[str] = field(repr=False)
    #: Those of ``own`` whose value looks like one of ``old``.
    own_old: tuple[str, ...]
    #: The less specific levels whose value this one takes the place of, for this fleet, and their files.
    hides: dict[str, Path]
    #: Those of ``hides`` whose value looks like one of ``old``, so other fleets go on with it.
    old_at: dict[str, Path]
    #: Whether there was any, one that cannot be read included.
    had_value: bool
    #: Whether this level's file had a value.
    replaces: bool
    #: "key", or "value" for what no provider can delete.
    what: str
    #: Something above the key's line keeps a bot's own shell from it. The bot then has the key as
    #: ``start-bot.sh`` read it, before the first of the files ``session_has`` goes by.
    unread: bool = False
    level: str = "fleet"
    #: What the last ``look`` saw. Each bot's session: "ready", "absent", or "unknown" when it could not be
    #: seen. And the bots with a stop on record, which run on until it is carried out or taken back.
    sessions: dict[str, str] = field(default_factory=dict)
    stopping: frozenset[str] = frozenset()
    check: FleetCheck | None = field(default=None, repr=False)
    #: Why the test could not run, when it could not.
    untested: str | None = None
    #: When the value was saved, here or, with ``kept``, by whatever wrote the file last.
    changed_at: float | None = None
    #: The file had the value already, so nothing is saved.
    kept: bool = False
    #: The value to save looks like one of ``old``, so there is no other key to let go of.
    same: bool = False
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
        """Whether the file has ``value`` already. Which bots began since is still worth knowing, and for that
        the change is as old as the file."""
        if self._holds(value) and (at := _changed_at(self.path)) is not None:
            self.kept, self.changed_at = True, at
        self.same = not self.kept and _looks_old(value, self.old, self.what == "key")
        return self.kept

    def test(self, value: str) -> list[key_problems.Group]:
        """Ask the provider about ``value`` as the bots would use it, before it is saved.

        Refuses, as ``CommandFailure``, a value a level file cannot hold. A provider that refuses the
        key, or gives no answer, is an answer here. A test that breaks leaves ``untested``.
        """
        dotenv.set_key(self.path, self.name, value, check_only=True)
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
        """See each bot's session and any stop on record for it, as ``bot status`` does. For the door to
        ask again each time it uses them: a bot can start, stop, or have its stop taken back meanwhile.

        The stops come first. One leaves the record only after its session is gone, so a stop that ends
        between the two is seen as a bot that is not running, never as one that runs on. A look that is
        interrupted has seen nothing.
        """
        paths = self.context.paths
        self.sessions, self.stopping = {}, frozenset()
        self.stopping = frozenset(bot for bot in self.users if _is_stopping(paths.root, paths.bot_runtime(bot)))
        self.sessions = _sessions(paths.root, self.fleet)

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

    def runs_with(self, bot: str) -> str:
        """What ``bot`` runs with: ``CURRENT``, what its files give it now, ``OLD``, the key before this change,
        ``UNSURE``, one or the other, or ``STOPPED``. A line of its own gives it that, whatever is saved here."""
        session = self.sessions.get(bot)
        if session == "absent":
            return STOPPED
        fleet = (self.path, self.changed_at or math.inf) if bot in self.bots else None
        has = session_has(self.context.paths.bot_runtime(bot), fleet, now=datetime.now(timezone.utc).timestamp())
        if has == CURRENT and self.unread and bot in self.bots and not self.is_back(bot):
            return UNSURE
        # The file may have changed for another reason than this key, and a bot that was not seen may not run.
        return UNSURE if has == OLD and (self.kept or session != "ready") else has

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


def _sessions(root: Path, fleet: str) -> dict[str, str]:
    """Each bot's session as ``bot list`` sees it, {} when that cannot be read."""
    from .directory import published_directory
    from .directory_observations import LOCAL_SECONDS, observe_bots

    try:
        found = observe_bots(published_directory(root, fleet), deadline=monotonic() + LOCAL_SECONDS)
        return {row["bot_id"]: row["session"] for row in found["items"]}
    except Exception:  # noqa: BLE001 - a session that cannot be seen is one that may run
        return {}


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
    at_bot = {bot: found for bot, found in values.items()
              if found is not None and found.tier == "bot" and _shell_gets_to(found.path, name)}
    bots = tuple(bot for bot in users if bot not in at_bot)
    needs = [need for needs, _values in declared.values() for need in needs if need.name == name]
    # A Telegram bot whose own variable is unset runs with the token in its channel's folder.
    tokens = {channel_token(config.bots[target.bot]) for target in targets
              if target.key == name and target.service == "telegram"}
    is_key = _names_a_key(name, needs) and None not in tokens  # one that cannot be read cannot be compared
    at = {tier: found for tier in ("host", "root", "fleet") if (found := env_tiers.cascade([tiers[tier]]).get(name))}
    fleets, before = at.pop("fleet", None), list(at.values())
    was = fleets or (before[-1] if before else None)
    old = frozenset(tokens | {was.value if was else ""}) - {"", None}
    dotenv.set_key(level.path, name, "x", check_only=True)
    stops = _shell_stops_at(level.path, name)
    if stops is not None and at:  # an empty line hides nothing, but a shell takes it like any other
        raise _unread(level.path, name, stops, "root" if "root" in at else "host")
    return KeyChange(
        context, name, level.path, bots, own=tuple(bot for bot, found in at_bot.items() if not found.empty),
        blank={bot: found.path for bot, found in at_bot.items() if found.empty}, old=old,
        own_old=tuple(bot for bot, found in at_bot.items() if not found.empty and _looks_old(found.value, old, is_key)),
        hides={tier: found.path for tier, found in at.items() if not found.empty},
        old_at={tier: found.path for tier, found in at.items() if not found.empty and _looks_old(found.value, old, is_key)},
        had_value=bool(old) or None in tokens, replaces=bool(fleets and not fleets.empty),
        what="key" if is_key else "value", unread=stops is not None, _declared=declared)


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
