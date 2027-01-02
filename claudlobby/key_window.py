"""What the key window does with the keys that a person types in it (#3404): the operation of ``connector_changes``, for a page
that asks and shows instead of a terminal.

    window = KeyWindow(root, "crew", key="SENTRY_ACCESS_TOKEN")    or no ``key``, for several that a person pastes
    window.open()                                                  what the page says before anything is typed
    window.enter({"SENTRY_ACCESS_TOKEN": "..."}, shown=["sentry.io"])
    window.paste("SENTRY_ACCESS_TOKEN: ...")                       what was found, and where each key would go
    window.check(1)                                                ask the providers. Nothing is saved
    window.choose(1, 0)                                            settle what a key was found to reach
    window.save(2)                                                 save, record, restart and look

Each step gives back one state for the page, whose ``number`` says which check the next press is for. A press for another one
changes nothing. A state has the end of a key, never a key.

What a person typed is all that lasts from step to step: every one works the change out anew from the files. No key goes to an
address that the page did not show, and the window never joins a new address to a saved key, not even for a test. That is for
the command, which says it before the yes.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import os
from pathlib import Path
import stat
from typing import Any, Callable

from . import connector_changes, connectors, pasted_keys
from .command_result import CommandFailure
from .connector_changes import KeyChange, KeyChanges, KeyFileChange, _set_change, begin_set, read_for
from .credentials import shown_address, shown_ending
from .key_listing import in_words

#: What stands for a value that nobody typed yet, to work out where its key would go.
_NOT_YET = "x"
#: What the page is told is put behind a name or a line and a colon.
_NOT_USED = "no bot here uses a key by that name"
_ALL_THEIR_OWN = "each bot that uses it has a line of its own for it, which this would not change"
_NEW_ADDRESS = "a new address, and this window takes one only together with every key that goes there"


class _Refused(Exception):
    """What was typed cannot be taken as it is. ``left`` says why, as the page is told."""

    def __init__(self, *left: dict):
        super().__init__()
        self.left = [*left]


@dataclass
class _Checked:
    """What the last check was about, which is what a save is for."""

    changes: KeyChanges
    facts: list


class Window:
    """What this window and that for GitHub (``github_window``) do alike: a state for the page whatever a step comes to, and the
    restarts after a save."""

    #: The command that says more, once a step went wrong in a way that has no words here.
    says_more = "connector keys list"

    def __init__(self, root: Path, fleet: str | None, say: Callable[[dict], None], leave: Callable[[], bool]):
        self.root, self.fleet = root, fleet
        self._say, self._is_leaving = say, leave
        #: The step that the page is at.
        self.state: dict = {}
        #: Whether nothing typed or fetched is needed any more.
        self.is_done = False
        self._number = 0
        self._forget()

    def _forget(self) -> None:
        """Drop what only the steps so far were about."""

    @property
    def is_saved(self) -> bool:
        return self.is_done

    def _step(self, step: Callable[[], dict], failed: str = "refused") -> dict:
        """The state after ``step``, whatever happened in it."""
        try:
            self.state = step()
        except _Refused as exc:
            self._forget()
            self.state = {"state": failed, "left": exc.left}
        except Exception as exc:  # noqa: BLE001 - the page has to hear that it went wrong
            self._forget()
            self.state = {"state": failed if isinstance(exc, CommandFailure) else "failed"} | self._in_words(exc)
        self.state |= {"number": self._number, "is_saved": self.is_saved}
        return self.state

    def _in_words(self, exc: Exception) -> dict:
        """Of an error that is not in our own words the page gets the kind, or what the system calls it: its text can hold a
        value."""
        if isinstance(exc, CommandFailure):
            return {"why": str(exc), "hint": exc.error.hint if isinstance(exc.error.hint, str) else None}
        why = os.strerror(exc.errno) if isinstance(exc, OSError) and exc.errno else type(exc).__name__
        return {"why": why, "hint": self._claudlobby(self.says_more)}

    def _claudlobby(self, words: str) -> str:
        return f"claudlobby{f' --fleet {self.fleet}' if self.fleet else ''} {words}"

    def _tell(self, state: str, **more: str) -> None:
        """How far a step is that is still under way."""
        self._say({"state": state, **more, "number": self._number, "is_saved": self.is_saved})

    def _refuse_a_file_of_all_teams(self, reading, command: str) -> None:
        if reading.of_all_teams and [team.fleet.name for team in connector_changes._sessions(self.root)[0]] != [self.fleet]:
            raise CommandFailure("conflict", "every team of this computer reads the file that this is saved in, so it is for the "
                                             "command", hint=command)

    def _restart_the_bots(self, changes: KeyChanges) -> None:
        """Restart the bots that use one of the keys, one after another, for as long as somebody wants that."""
        changes.look()
        for bot in _to_restart(changes)["now"]:
            if self._is_leaving():
                break
            changes.look()  # the one before can have taken minutes, and a bot can start or be stopped in them
            if bot in _to_restart(changes)["now"]:
                self._tell("restarting", bot=bot)
                changes.restart(bot)
        changes.look()


class KeyWindow(Window):
    """One window: for ``key`` alone and what is tested with it, or for any key of the team, or of ``bot`` alone. ``say`` gets
    a state while a step is still under way, and ``leave`` says that no further restart is to begin."""

    def __init__(self, root: Path, fleet: str, *, bot: str | None = None, key: str | None = None,
                 say: Callable[[dict], None] = lambda state: None, leave: Callable[[], bool] = lambda: False):
        self.bot, self.key = bot, key
        super().__init__(root, fleet, say, leave)

    def _forget(self) -> None:
        self._values: dict[str, str] = {}
        #: The provider's words for a value that a key was found to reach, and the names that the person wants none for.
        self._chosen: dict[str, str] = {}
        self._declined: dict[str, str] = {}
        #: What the page is told was left out.
        self._left: list[dict] = []
        #: Where the text had each value, and whose had something behind it that was taken for a comment.
        self._line: dict[str, int] = {}
        self._cut: set[str] = set()
        #: The addresses that the page showed.
        self._shown: set[str] = set()
        self._options: tuple | None = None
        self._checked: _Checked | None = None

    # --- the steps ------------------------------------------------------------------

    def open(self) -> dict:
        """What the page says and asks for before anything is typed."""
        def step() -> dict:
            offered = self._offered()
            if self.key and (why := self._unfit(offered[0])):
                raise _Refused({"name": self.key, "why": why})
            offered, goes_to = [change for change in offered if not self._unfit(change)], {}
            if self.key:
                missing = [change for change in offered if not (change.is_address or _now(change, self._reading))]
                for change in missing:
                    change.value = _NOT_YET
                goes_to = _goes_to(missing, self._reading)
                for change in missing:
                    change.value = ""
            return {"state": "ready", "team": self.fleet, "bot": self.bot, "key": self.key,
                    "keys": [self._row(change, goes_to) | _before(change, self._reading) for change in offered]}
        return self._step(step, "closed")

    def enter(self, values: dict[str, str], shown: list[str]) -> dict:
        """Take the fields of one key's window that the person changed, and only those, and check them at once if they go only
        to addresses that the page had ``shown``."""
        def step() -> dict:
            self._forget()
            offered = {change.name: change for change in self._offered()}
            for name, value in values.items():
                if name not in offered:
                    raise CommandFailure("invalid_argument", "this window is for another key")
                if value:
                    self._take(offered[name], value)
            if self._left:
                raise _Refused(*self._left)
            self._shown = {*shown}
            return self._look_or_check()
        return self._step(step)

    def paste(self, text: str) -> dict:
        """Take a list of keys, and say what was found in it and where each one goes. Nothing is sent yet."""
        def step() -> dict:
            self._forget()
            found = pasted_keys.read(text)
            offered = {change.name: change for change in self._offered([*found.values])}
            shipped = _shipped_names(self._reading.context.paths)
            self._line, self._cut = found.line, found.cut
            self._left = [{"lines": [*one.lines], "why": one.why} for one in found.left]
            for name, value in found.values.items():
                if name in offered:
                    self._take(offered[name], value)
                else:
                    self._left.append({"lines": [found.line[name]], "why": _NOT_USED} | ({"name": name} if name in shipped else {}))
            changes = self._begin()
            return self._found(changes, _goes_to(changes.keys, self._reading)) if changes else self._nothing()
        return self._step(step)

    def check(self, number: int) -> dict:
        """Ask the providers about what was found, at the addresses that the page showed."""
        return self._step(self._look_or_check) if self._is_at(number, "found", "checked") else self.state

    def choose(self, number: int, option: int | None) -> dict:
        """Take one of the values that a key was found to reach, or none of them."""
        def step() -> dict:
            key, names, options = self._options
            words, values = options[option] if option is not None else ("", {})
            for name in names:
                if name in values:
                    self._values[name], self._chosen[name] = values[name], words
                else:
                    self._declined[name] = "no value was given"
            return self._look_or_check()
        known = option is None or self._options and option in range(len(self._options[2]))
        return self._step(step) if self._is_at(number, "choose") and known else self.state

    def save(self, number: int) -> dict:
        """Save what the last check was about, unless something of it has changed since. Then restart the bots that use it."""
        def step() -> dict:
            self._tell("saving")
            changes, facts = self._checked.changes, self._checked.facts
            changes.look()
            now = self._begin()
            if now is None:
                return self._nothing()
            if _facts(now, now._plan()) != facts or not self._write(changes):
                return self._changed()
            return self._restart(changes)
        return self._step(step) if self._is_at(number, "checked") else self.state

    # --- how they go -----------------------------------------------------------------

    def _is_at(self, number: int, *states: str) -> bool:
        return self.state.get("state") in states and number == self._number

    def _offered(self, names: list[str] | None = None) -> list[KeyChange]:
        """What can be typed here, each as a change without a value yet: the window's key first, with what its test needs too,
        or each of ``names`` that a bot uses, or every key."""
        self._reading = reading = read_for(root=self.root, fleet=self.fleet, names=[self.key] if self.key else [], bot=self.bot)
        self._refuse_a_file_of_all_teams(reading, self._command(self.key or "NAME"))
        uses = {name for bot, uses in reading.uses.items() if self.bot in (None, bot) for name in uses}
        if self.key is None:
            return [_set_change(reading, name) for name in (sorted(uses) if names is None else names) if name in uses]
        change = _set_change(reading, self.key)
        with_it = dict.fromkeys(name for one in reading.plan.only(self.key, change.bots).targets
                                for name in (one.part_of or one.key, *one.reads) if name not in (self.key, *one.optional))
        return [change, *(_set_change(reading, name) for name in with_it if name in uses)]

    def _unfit(self, change: KeyChange) -> str | None:
        """Why the window cannot take a value for ``change``, whatever it is."""
        if isinstance(change, KeyFileChange):
            return f"a file, so it is for the command: {self._command(change.name)} --file FILE"
        return None if change.bots else _ALL_THEIR_OWN

    def _take(self, change: KeyChange, value: str) -> None:
        """Keep ``value`` to save, or say what stands against it."""
        why = self._unfit(change)
        if not why and value.startswith("-----BEGIN"):
            why = "what was typed looks like a private key, which is a file"
        if not why and (again := change.why_again(value)):
            why = f"what was typed {again}"
        if why:
            self._leave_out(change.name, why)
        else:
            self._values[change.name] = value

    def _leave_out(self, name: str, why: str, **more) -> None:
        """Forget the value of ``name``, and say why. What another key was found to reach is asked for again without it."""
        for one in (name, *self._chosen):
            self._values.pop(one, None)
        self._chosen, self._declined = {}, {}
        self._left.append({"name": name, "why": why, **more} | (
            {"lines": [self._line[name]]} if name in self._line else {}))

    def _command(self, name: str) -> str:
        return f"claudlobby --fleet {self.fleet} connector keys set {name}" + f" --bot {self.bot}" * bool(self.bot)

    def _begin(self) -> KeyChanges | None:
        """The change that the values make, worked out from the files as they are now, or None when none is left. A value
        that would take a saved key to another address is not one of them."""
        while self._values:
            changes = begin_set(root=self.root, fleet=self.fleet, names=[*self._values], bot=self.bot)
            self._reading = changes._reading
            for one in changes.keys:
                one.take(self._values[one.name])
                one.chosen = self._chosen.get(one.name, "")
            changes.left |= self._declined
            takes_along: dict[str, list] = {}
            for moved in changes.moves():
                for name in {name for name, _value in moved.to} & {*self._values} or {*self._values}:
                    takes_along.setdefault(name, []).append(moved)
            if not takes_along:
                return changes
            for name, moves in takes_along.items():
                self._leave_out(name, _NEW_ADDRESS, keys=sorted({one.key for one in moves}),
                                bots=sorted({one.bot for one in moves}), command=self._command(name))
            if self.key:
                raise _Refused(*self._left)
        return None

    def _nothing(self) -> dict:
        return {"state": "refused", "left": self._left}

    def _found(self, changes: KeyChanges, goes_to: dict[str, list[str]]) -> dict:
        """What is there to check, and where that goes, which the page shows before anything is sent."""
        self._number += 1
        self._checked, self._shown = None, {host for hosts in goes_to.values() for host in hosts}
        return {"state": "found", "left": self._left, "keys": [self._row(one, goes_to) for one in changes.keys]}

    def _look_or_check(self) -> dict:
        """Check what was typed, or show first where it goes when the page did not yet. A refused key is left out of several,
        and the others are asked about again without it, so that what is saved is what was tested."""
        while changes := self._begin():
            goes_to = _goes_to(changes.keys, self._reading)
            if not {host for hosts in goes_to.values() for host in hosts} <= self._shown:
                return self._found(changes, goes_to)
            self._tell("checking")
            changes.test()
            if refused := self._refused(changes):
                for name, detail in refused.items():
                    self._leave_out(name, "its service refuses it", detail=detail)
                if self.key:
                    raise _Refused(*self._left)
                continue
            if found := changes.choices():
                key, theirs, options = found[0]
                self._options = key, [name for name in theirs if any(name in values for _words, values in options)], options
                if len(options) > 1:
                    self._number += 1
                    return {"state": "choose", "key": key, "names": self._options[1], "options": [words for words, _ in options]}
                for name, value in options[0][1].items():
                    self._values[name], self._chosen[name] = value, options[0][0]
                continue
            self._number += 1
            self._checked = _Checked(changes, _facts(changes, changes._whole))
            return {"state": "checked", "left": [*self._left, *({"name": name, "why": why} for name, why in changes.left.items())],
                    "keys": [self._row(one, goes_to) | _answers(one, self._reading) for one in changes.keys],
                    "saved_already": changes.kept, "restarts": _to_restart(changes)}
        return self._nothing()

    def _refused(self, changes: KeyChanges) -> dict[str, str]:
        """The typed values that a provider refuses, each with what it said. A saved key that it refuses is none of them: the
        page says that of it, and what was typed can be saved."""
        found: dict[str, str] = {}
        for group in (group for one in changes.keys for group in one.answers):
            # A value that names something the key cannot reach, such as an organization, comes with a key that works.
            name = group.at_fault or (group.key if group.result == "rejected" else None)
            if name in self._values and group.result in ("rejected", "works"):
                found[name] = group.detail
        return found

    def _changed(self) -> dict:
        """Something of what the last check was about is another now, so nothing was saved, and it takes a new check."""
        now = self._begin()
        return self._found(now, _goes_to(now.keys, self._reading)) | {"changed": True} if now else self._nothing()

    def _write(self, changes: KeyChanges) -> bool:
        """Save and record what the file does not have yet. Whether it had what the yes was for until then."""
        if not changes.kept:
            try:
                changes.save()
            except CommandFailure as exc:
                if exc.error.code != "conflict":
                    raise
                return False
            self.is_done = True
            changes.record(by="window")
        self.is_done = True
        return True

    def _restart(self, changes: KeyChanges) -> dict:
        """Restart the bots that use one of the keys, and say how each stands then."""
        self._restart_the_bots(changes)
        done = {"state": "saved", "left": self._left, "restarts": _to_restart(changes),
                "keys": [self._row(one, {}) | _after(one) for one in changes.keys]}
        self._forget()
        return done

    def _row(self, change: KeyChange, goes_to: dict[str, list[str]]) -> dict:
        """What the page says of one key or value, whether or not it is typed yet."""
        about, theirs = _services(self._reading, change)
        # A team's own connector does not have to say which of its values is a key and which an address.
        shown = change.shown if change.is_open or change.chosen else shown_ending(change.value)
        return {"name": change.name, "kind": "address" if change.is_address else change.what, "is_open": change.is_open,
                "services": about, "from_the_team": theirs, "bots": [*change.bots], "keep_their_own": [*change.own],
                "without_one": [*change.blank], "hides": [*map(in_words, change.hides)], "replaces": change.replaces,
                "goes_to": goes_to.get(change.name, [])} | (
            {"shown": shown, "saved_already": change.kept, "is_found": bool(change.chosen)} if change.value else {}) | (
            {"line": self._line[change.name], "cut": change.name in self._cut} if change.name in self._line else {})


# --- what the page is told ------------------------------------------------------------


def _now(change: KeyChange, reading) -> str:
    """The value that all bots of ``change`` have now, when a person may be shown all of it, or ""."""
    values = {getattr(reading.declared[bot][1].get(change.name), "value", "") for bot in change.bots}
    now = values.pop() if len(values) == 1 else ""
    return now if now and change.is_open and (not change.is_address or shown_address(now) == now) else ""


def _before(change: KeyChange, reading) -> dict:
    """What there is by the name already: a key is never shown."""
    has = any(getattr(reading.declared[bot][1].get(change.name), "value", "") for bot in change.bots)
    return {"has_one": has, "now": _now(change, reading)}


def _services(reading, change: KeyChange) -> tuple[list[dict], bool]:
    """The services that the name is for, in Claudlobby's own words, and whether one is described by a file of the team's:
    that one's words are not repeated, since they could say anything."""
    paths, found, theirs = reading.context.paths, {}, False
    for bot in change.users:
        for need in (need for need in reading.declared[bot][0] if need.name == change.name):
            its = connectors.of_origin(paths, need.origin)
            if its is not None and not its.shipped:
                theirs = True
            elif its is not None and (title := connectors.title(paths, its.name)):
                found.setdefault(title, " ".join(need.description.split()))
    if change.channel:
        found.setdefault("Telegram", "")
    return [{"title": title, "about": about} for title, about in found.items()], theirs


def _shipped_names(paths) -> set[str]:
    return {key for one in (*connectors.servers(paths), *connectors.all_guides(paths)) if one.shipped for key in one.keys}


def _goes_to(keys: list[KeyChange], reading) -> dict[str, list[str]]:
    """The addresses that the test of each of ``keys`` sends a key to. Nothing is sent to tell that."""
    if not keys:
        return {}
    plan = KeyChanges(keys, reading)._plan()
    return {one.name: sorted({host for target in plan.only(one.name, one.bots).targets if target.pending
                              for host in target.sent_to}) for one in keys}


def _answers(change: KeyChange, reading) -> dict:
    """What the providers said of it, for the page to put in words."""
    def title(service: str) -> str:
        return connectors.title(reading.context.paths, service) or service.capitalize()

    return {"answers": [{"key": one.key, "service": title(one.service), "state": one.state, "result": one.result,
                         "detail": one.detail, "at_fault": one.at_fault, "bots": [*one.bots]} for one in change.answers],
            "untested": change.untested}


def _after(change: KeyChange) -> dict:
    """How it stands once it is saved: each bot, and whether the old key can go."""
    old = [shown_ending(one) for one in sorted(change.others)] if change.is_key else []
    return {"standing": change.standing(), "old": old, "keep_the_old_one": change.keep, "not_looked_in": change.skipped,
            "gaps": change.gaps}


def _to_restart(changes: KeyChanges) -> dict[str, list[str]]:
    """The bots that use one of the keys and get it at their next start: those that a save restarts, and those that somebody
    wants left alone or stopped. One that has an old key in its session and declares no use of it is not restarted for that."""
    running, alone, stopping, stopped = changes.to_restart()
    users = {bot for one in changes.keys for bot in one.users}
    return {"now": [bot for bot in running if bot in users], "left_alone": [bot for bot in alone if bot in users],
            "stopping": [bot for bot in stopping if bot in users], "not_running": stopped}


def _facts(changes: KeyChanges, plan) -> list:
    """All that a yes to ``changes`` is for: whom each reaches, what the file had, and what each test reads and where it asks.
    It holds keys, so it is only compared."""
    return [(one.name, one.bots, one.own, one.blank, one.hides, one.lines, sorted(
                ((target.bot, target.key, target.sent_to, _as_it_is(target.signature or target.answer))
                 for target in plan.only(one.name, one.bots).targets), key=lambda fact: fact[:2]))
            for one in changes.keys]


def _as_it_is(value: Any) -> Any:
    """``value``, and for each file that it names, which one that is and when it was last written."""
    if isinstance(value, tuple):
        return tuple(map(_as_it_is, value))
    if isinstance(value, str) and value.startswith("/"):
        with suppress(OSError):
            file = os.stat(value)
            return value, file.st_dev, file.st_ino, file.st_size, file.st_mtime_ns, stat.S_IMODE(file.st_mode)
    return value
