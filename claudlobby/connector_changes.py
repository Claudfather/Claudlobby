"""Change a key, and say which bots run with the new one (#3401).

The one operation behind every door that changes a key. Its order is fixed:
the change, its test, a summary, the owner's yes, then the save. Nothing here
prints or asks. Each step returns what there is to show, and the door shows it
and brings the answers back:

    change = begin_set(root=, fleet=, name=)   what the save would touch; it
                                               refuses what could not be saved
    change.test(value)                         the provider's answer, unsaved
    change.save(value)                         saved, or raises with nothing changed
    change.record()                            what is recorded and told about it
    change.look()                              each bot's session and stop, now
    change.restart(bot)                        one bot, on a yes for that bot
    change.runs_with(bot)                      the new key, or not yet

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
import os
from pathlib import Path
import re
import subprocess
from time import monotonic
from typing import Any

from . import dotenv, env_tiers, key_problems, stop_request
from .command_result import CommandFailure
from .credentials import declared_and_resolved
from .key_checks import FleetCheck, plan_fleet
from .operation_context import resolve_operation_scope

SOURCE = "connector-keys"

#: What a bot's session has of a key that changed (``session_has``), and a bot with no session.
CURRENT, OLD, UNSURE, STOPPED = "current", "restart", "restart_to_be_sure", "not_running"
#: A session's start file is written about when its shell reads the keys, not exactly then.
_START_SLACK_S = 60


def _changed_at(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def session_has(bot_dir: Path, changed: float | None, *, now: float) -> str:
    """Whether the session in ``bot_dir`` began before or after a key changed at ``changed``.

    ``start-bot.sh`` writes ``.tmux-env``, starts the session, whose shell reads the keys through that
    file, then writes ``data/.spawn``. So a session has the new key when ``.tmux-env`` is the newer of
    the two, and otherwise a change within a minute of ``.spawn`` settles nothing. Nor does a time that
    cannot be read or has not come yet, as after a clock was set back.
    """
    started, prepared = _changed_at(bot_dir / "data/.spawn"), _changed_at(bot_dir / ".tmux-env")
    if started is None or changed is None or max(started, changed) > now:
        return UNSURE
    if prepared is not None and changed < prepared <= started:
        return CURRENT
    if abs(started - changed) <= _START_SLACK_S:
        return UNSURE
    return CURRENT if changed < started else OLD


def _shell_stops_at(path: Path) -> int | None:
    """The line of a level file where a shell stops reading it, by ``bash -n``, which runs nothing."""
    try:
        done = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True, errors="replace",
                              env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"})
    except OSError:
        return None
    found = re.search(r": line (\d+): ", done.stderr) if done.returncode else None
    return int(found[1]) if found else None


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
    #: Those of ``own`` whose value is the one this change replaces.
    own_old: tuple[str, ...]
    #: The less specific levels whose value this one takes the place of, for this fleet.
    hides: tuple[str, ...]
    #: Whether the bots had a value before, from any level or a Telegram channel's folder.
    had_value: bool
    #: Whether this level's file had one.
    replaces: bool
    level: str = "fleet"
    #: What the last ``look`` saw. Each bot's session: "ready", "absent", or "unknown" when it could not be
    #: seen. And the bots with a stop on record, which run on until it is carried out or taken back.
    sessions: dict[str, str] = field(default_factory=dict)
    stopping: frozenset[str] = frozenset()
    check: FleetCheck | None = field(default=None, repr=False)
    #: Why the test could not run, when it could not.
    untested: str | None = None
    saved_at: float | None = None
    #: What was not recorded or told after the save, each as one sentence.
    gaps: list[str] = field(default_factory=list)
    _declared: dict = field(default_factory=dict, repr=False)

    @property
    def fleet(self) -> str:
        return self.context.fleet.name

    def saved_already(self, value: str) -> bool:
        """The file holds exactly the line that would be written."""
        try:
            return dotenv.written(self.path).get(self.name) == dotenv.key_line(self.name, value)
        except (OSError, UnicodeDecodeError):
            return False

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
        between the two is seen as a bot that is not running, never as one that runs on.
        """
        paths = self.context.paths
        self.stopping = frozenset(bot for bot in self.bots if _is_stopping(paths.root, paths.bot_runtime(bot)))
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
            self.saved_at = now()
        except OSError as exc:
            raise CommandFailure("unavailable", f"the key was not saved ({exc.strerror or type(exc).__name__}); "
                                                f"{self.path} is as it was") from exc
        except KeyboardInterrupt:
            if not self.saved_already(value):
                raise
            # It came after the new file was in place: the key is saved, so the rest goes on.
            self.saved_at = now()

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

        at = datetime.fromtimestamp(self.saved_at, timezone.utc).isoformat()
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
        """What ``bot`` runs with since the save: ``CURRENT``, ``OLD``, ``UNSURE`` or ``STOPPED``."""
        if self.sessions.get(bot) == "absent":
            return STOPPED
        return session_has(self.context.paths.bot_runtime(bot), self.saved_at,
                           now=datetime.now(timezone.utc).timestamp())

    def restart_command(self, bot: str) -> str:
        return f"claudlobby --fleet {self.fleet} bot restart {bot}"

    def restart(self, bot: str) -> str | None:
        """Restart ``bot``. None when it is back, else why it is not known to be."""
        from .bot_operations import BotLifecycleError, set_bot_running

        try:
            set_bot_running(root=self.context.paths.root, fleet=self.fleet, bot=bot, running=True, restart=True)
        except BotLifecycleError as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - one bot's restart never stops the next, or hides the save
            return f"the restart failed ({type(exc).__name__})"
        return None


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
    level = next(tier for tier in env_tiers.read_tiers(paths, fleet_name=config.name) if tier.tier == "fleet")
    if level.path is None:
        raise CommandFailure("conflict", f"{config.name} has no folder of its own to save a key in")
    values = {bot: declared[bot][1].get(name) for bot in users}
    own = tuple(bot for bot in users if values[bot] is not None and values[bot].tier == "bot")
    bots = tuple(bot for bot in users if bot not in own)
    before = env_tiers.cascade([level]).get(name)
    had = {values[bot].value for bot in bots if values[bot] is not None} - {""}
    old = had | {before.value if before else ""} - {""}
    # A Telegram bot whose own variable is unset runs with the token in its channel's folder.
    elsewhere = any(target.key == name and target.level == "channel" and target.bot in bots for target in targets)
    # An empty assignment hides nothing, but a shell takes it like any other.
    less = {tier: has_value for found in values.values() if found
            for tier, has_value in found.assignments if tier in ("host", "root")}

    dotenv.set_key(level.path, name, "x", check_only=True)
    if less:
        _refuse_unread(level.path, name, "root" if "root" in less else "host")
    return KeyChange(
        context, name, level.path, bots, own, own_old=tuple(bot for bot in own if values[bot].value in old),
        hides=tuple(tier for tier in ("host", "root") if less.get(tier)), had_value=bool(had) or elsewhere,
        replaces=bool(before and before.value), _declared=declared)


def _refuse_unread(path: Path, name: str, other: str) -> None:
    """Refuse when a line above ``name`` stops a bot's shell and a less specific level has the name too.

    A bot gets each key twice: from ``start-bot.sh``, which reads the levels row by row and gets past
    such a line, then from its session's own shell, which does not. The shell's word is the last, so
    the bot would run with the other level's value while every check reads this one. With no such
    value, the first reading stands and nothing is wrong.
    """
    stops = _shell_stops_at(path) if path.exists() else None
    if stops is None:
        return
    rows = path.read_bytes().split(b"\n")
    sets = re.compile(rb"\s*(?:export\s+)?%s\s*=" % name.encode())
    if stops < next((row for row, line in enumerate(rows, 1) if sets.match(line)), len(rows) + 1):
        raise CommandFailure(
            "conflict", f"line {stops} of {path} stops a bot's shell from reading the lines below it, so the bots "
                        f"would run with the {other} level's {name}, not the one saved here; nothing was changed",
            hint="put single quotes around the value on that line, or delete the line, then run the command again")
