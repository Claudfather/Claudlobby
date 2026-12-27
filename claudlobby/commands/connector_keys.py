"""`connector keys`: change keys at a person's terminal, on the one operation in `connector_changes`. Here is what `set`
(`connector_keys_set`) and `remove` (`connector_keys_remove`) share: the terminal, the restarts and how each bot stands.
What only reads the saved keys, `list` and `test`, is in `connector_keys_read`.

What the person is told and asked goes to the terminal itself, apart from the command's output, so a
pipe or `--json` holds no character of a key.
"""

from __future__ import annotations

import codecs
from contextlib import contextmanager, suppress
from dataclasses import asdict
import io
import os
import select
import signal
import sys
import termios
from typing import Callable

from ..command_result import CommandFailure, CommandOutput
from ..reference_hints import APPLY_SETTINGS


#: What ends a program at once unless it says otherwise. The person's terminal would then stay as it was left.
_ENDS = (signal.SIGHUP, signal.SIGQUIT, signal.SIGTERM)


class Terminal:
    """The person's own terminal, opened apart from standard input and output."""

    def __init__(self, stream):
        self._stream = stream
        #: The terminal's settings and what `_ENDS` did, while what is typed is not shown.
        self._showing = None
        self._ends: dict = {}

    def say(self, *lines: str) -> None:
        """Show ``lines``. A terminal that is gone stops nothing: what follows a save still has to happen,
        and no question on it gets a yes."""
        with suppress(OSError):
            self._stream.write("".join(f"{line}\n" for line in lines))
            self._stream.flush()

    def hidden(self, prompt: str) -> str:
        """What is typed or pasted up to Enter, without showing it; "" for Ctrl-D. It ends in a line break when more
        lines came with it. Ctrl-C ends the command, as it does everywhere else.

        Nothing typed after it shows either, until `show`. The system's own editing of a line is off meanwhile:
        macOS takes no more than 1,023 characters in one, and Linux cuts it at 4,095.
        """
        try:
            self._without(termios.ECHO | termios.ICANON | termios.ISIG)
            self._stream.write(prompt)
            self._stream.flush()
            typed = _one_line(self._stream.fileno())
            self._without(termios.ECHO)
        except termios.error as exc:
            raise CommandFailure("conflict", "this terminal cannot hide what is typed; nothing was changed") from exc
        except OSError:  # it is gone
            typed = ""
        except KeyboardInterrupt:
            self.say("")
            raise
        self.say("")
        return typed

    def _without(self, settings: int) -> None:
        """Turn ``settings`` off, out of those the terminal had, and drop what was typed until now."""
        if self._showing is None:
            self._showing = termios.tcgetattr(self._stream)
            self._ends = {one: signal.signal(one, self._leave) for one in _ENDS
                          if signal.getsignal(one) is not signal.SIG_IGN}
        mode = [*self._showing[:6], list(self._showing[6])]
        mode[3] &= ~settings
        if settings & termios.ICANON:
            mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
        termios.tcsetattr(self._stream, termios.TCSAFLUSH, mode)

    def _leave(self, number, _frame) -> None:
        self.show()
        raise SystemExit(128 + number)

    def show(self) -> None:
        """Show what is typed again, and drop what was typed while it was not shown."""
        if self._showing is not None:
            with suppress(termios.error):  # a terminal that is gone shows nothing
                termios.tcsetattr(self._stream, termios.TCSAFLUSH, self._showing)
            self._showing = None
            for one, before in self._ends.items():
                signal.signal(one, before or signal.SIG_DFL)

    def ask(self, prompt: str, *, ends: bool = False) -> str:
        """One answer; "" for Enter alone, Ctrl-C or a terminal that is gone. With ``ends``, where Enter goes on, Ctrl-C ends the
        command instead. What was typed or pasted before the question was on screen answers nothing."""
        from .owner_terminal_consent import drop_typed_ahead

        try:
            self.show()
            drop_typed_ahead(self._stream)
            self._stream.write(prompt)
            self._stream.flush()
            return self._stream.readline().strip()
        except KeyboardInterrupt:
            self.say("")
            if ends:
                raise
            return ""
        except OSError:
            return ""


def _one_line(fd: int) -> str:
    """The keys of one line, read as they come: Enter ends it, Backspace takes one back, Ctrl-U all of them, Ctrl-D
    leaves nothing, Ctrl-C is what it is elsewhere, and Ctrl-Z does nothing. Any other is part of what was typed."""
    decode, line = codecs.getincrementaldecoder("utf-8")("replace").decode, []
    while piece := os.read(fd, 4096):
        text = decode(piece)
        for at, key in enumerate(text, 1):
            if key in "\r\n":
                rest = text[at:]
                while select.select([fd], [], [], 0.2)[0] and (more := os.read(fd, 4096)):
                    rest += decode(more)
                return "".join(line) + ("\n" if rest.strip("\r\n") else "")
            if key == "\x03":
                raise KeyboardInterrupt
            if key == "\x04":
                return ""
            if key in "\x7f\b":
                del line[-1:]
            elif key == "\x15":
                line.clear()
            elif key != "\x1a":
                line.append(key)
    return ""


class NoTerminal(CommandFailure):
    """Nobody can be asked here."""


@contextmanager
def open_terminal(piped: bool = False):
    """The person's terminal, for as long as it is needed. ``piped`` says that standard input is a value to read, and so not
    where they type."""
    refusal = NoTerminal("invalid_argument", "this command asks its questions at a terminal, and there is none here",
                         hint="run it in a terminal of your own")
    if not piped and (sys.stdin is None or not sys.stdin.isatty()):
        raise refusal
    try:
        stream = io.TextIOWrapper(io.FileIO("/dev/tty", "r+"), encoding="utf-8", errors="replace", line_buffering=True)
    except OSError as exc:
        raise refusal from exc
    terminal = Terminal(stream)
    try:
        yield terminal
    finally:
        # With no question since the key, the rest of a pasted one would go to the person's shell.
        terminal.show()
        with suppress(OSError):
            stream.close()


@contextmanager
def _finishing():
    """Go on when the terminal is closed, which would end the program: a key on its way into the file is
    still recorded, and its bots are told."""
    before = signal.signal(signal.SIGHUP, lambda *_: None)
    try:
        yield
    finally:
        signal.signal(signal.SIGHUP, before or signal.SIG_DFL)


def _names(bots) -> str:
    bots = list(bots)
    return bots[0] if len(bots) == 1 else f"{', '.join(bots[:-1])} and {bots[-1]}"


def _s(bots, one: str, more: str) -> str:
    return one if len(bots) == 1 else more


def _several(label: str, texts: list[str]) -> list[str]:
    return [f"  {'' if at else label:<9}  {text}" for at, text in enumerate(texts)]


def _tested(group) -> str:
    """One provider's answer, in words that keep a refusal apart from no answer."""
    said = {"rejected": "the provider refuses it", "lacks_permission": "valid, but it may not do what the bots need",
            "missing": "not tested"}.get(group.result, "") if group.state == "failing" else {
                "works": "works", "unverified": "not known: the provider gave no answer, which says nothing about the key"
                if group.result == "no_answer" else "not known"}.get(group.state, "not tested")
    return ": ".join(part for part in (said, group.detail.removeprefix("Not checked: ")) if part)


def _whose(change) -> str:
    """Whom the level that is changed is for, before the file's name or a comma."""
    return f"{change.bot} alone" if change.bot else change.fleet


def _also(change, so: str | None = None) -> list[str]:
    """The bots of other teams that a change of this file reaches, and what that is to them."""
    so = so or "this reaches them too" + ", and their keys for it are used at the new address, untested" * change.is_address
    who = [f"{reader.who}, for {reader.why}" if reader.at else f"perhaps {reader.who} ({reader.why})" for reader in change.also]
    return [f"  Also       {'; '.join(who)}: every team of this installation reads this file, so {so}"] if who else []


def _to_restart(changes) -> tuple[list[str], list[str], list[str], list[str]]:
    """The bots that a change reaches only when they start again: those that run, those that are to be left alone for
    now, those that are stopping and those that are not running."""
    from ..connector_changes import STOPPED

    late = [bot for bot in sorted({bot for one in changes.keys for bot in (*one.users, *one.holders)}) if changes.late(bot)]
    here = [bot for bot in late if bot not in changes.stopping]
    return ([bot for bot in here if bot not in changes.alone], [bot for bot in here if bot in changes.alone],
            [bot for bot in late if bot in changes.stopping],
            sorted({bot for one in changes.keys for bot in one.bots if one.saw(bot).has == STOPPED}))


def _addresses(changes) -> list[str]:
    """The saved keys that go to another address with this change, which the yes is for too."""
    from ..credentials import shown_address

    alike: dict[tuple, list[str]] = {}
    for one in changes.elsewhere:
        alike.setdefault((one.key, one.to, one.sure, one.new, one.signs), []).append(one.bot)
    said = []
    for (key, to, sure, new, signs), bots in alike.items():
        names, known = [name for name, _value in to], [f"{shown_address(value)} ({name})" for name, value in to if value]
        there = _names(known) if known else "the provider's usual address"
        said.append(
            ("" if sure else f"if {_names(names)} {_s(names, 'is an address', 'are addresses')}, ") + f"{_names(bots)} "
            + (f"{_s(bots, 'signs', 'sign')} in at {there} with the saved {key}" if signs else
               f"{_s(bots, 'sends', 'send')} the saved {key} to {there}")
            + f" from {_s(bots, 'its', 'their')} next start on"
            + (". It was not tested there" if new else ", as another bot does already"))
    return _several("Address", said)


def _answers(change) -> list[str]:
    """What the providers said, for the summary."""
    def which(key: str, label: str) -> str:
        how = "in its place" if key in change.in_its_place else "tested with it"
        return "" if key == change.name else f"{label}, which is {how}, "

    if change.untested:
        return [f"  Test       not known: {change.untested}"]
    if not change.bots:
        return ["  Test       not tested: no bot reads it from here"]
    return [f"  Test       {which(group.key, group.label)}{_tested(group)}" for group in change.answers] or [
        "  Test       not tested: nothing checks this value"]


def _wanted(terminal, changes, bots: list[str]) -> list[str]:
    """The bots a person says yes to, asked again until the answer names only bots offered."""
    terminal.say(*(f"{bot} has the old {one.name} in its session{one.unused(bot)}." for one in changes.keys for bot in bots
                   if bot not in one.users and one.late(bot)))
    terminal.say(f"A restart stops what {_names(bots)} of {changes.fleet} {_s(bots, 'is', 'are')} doing. "
                 f"{_s(bots, 'It then goes', 'Each then goes')} on in the same conversation.")
    if len(bots) == 1:
        prompt = f"Restart {bots[0]} now? Type yes, or press Enter to leave it running: "
    else:
        prompt = (f"Restart {_names(bots)} now? Type yes for all, or the names of some, "
                  "or press Enter to leave them running: ")
    while True:
        answer = terminal.ask(prompt)
        if answer.lower() in ("yes", "y"):
            return bots
        named = answer.replace(",", " ").split()
        if answer.lower() in ("", "no", "n") or set(named) <= set(bots):
            return [bot for bot in bots if bot in named]
        terminal.say(f"That is not yes, or only names out of: {', '.join(bots)}.")


def _stands(change, bot: str) -> str:
    """How ``bot`` was seen to run, and what its files give it at a start."""
    from ..connector_changes import ANOTHER, NEW, NONE, OLD, OWN, SETTINGS, STOPPED, UNSEEN
    from ..env_tiers import IN_FLEET_YAML

    what, has, own, blank = change.what, change.saw(bot).has, change.own.get(bot), change.blank.get(bot)
    if bot not in change.users:
        return _stands_by(change, bot)
    saved = change.action == "set"
    gets = f"the value of its own in {own}" if own else f"no {what}" if blank else change.gives(bot)
    line = f"  {bot} {'was restarted and ' if change.is_back(bot) else ''}" + {
        NEW: f"runs with {change.gives(bot)}", OLD: f"runs with the old {what}",
        OWN: f"gets {gets}, which wins over what its session has" if change.source.get(bot) == SETTINGS else f"runs with {gets}",
        ANOTHER: f"runs with {change.another}", NONE: change.without(bot),
        STOPPED: f"is not running, and when it starts it reads {gets}",
        UNSEEN: "could not be looked at, so what it runs with is not known"}[has]
    again = f": {change.restart_command(bot)}"
    if change.late(bot) and bot in change.stopping:
        line += f", and is stopping. It reads {gets} at its next start. If you take the stop back, restart it."
    elif change.late(bot) and not change.is_back(bot) and bot in change.alone:
        line += (f", and is left alone until {change.alone[bot].end}. It reads {gets} at its next restart after that"
                 f"{'.' if blank else again}")
    elif change.late(bot) and not change.is_back(bot):
        line += f". It reads {gets} when it is restarted{'.' if blank else again}"
    elif change.late(bot) and has != UNSEEN:
        over = own or blank or (change.path if saved else has != OLD and change.then[bot].file)
        line += (f", so something in the files it starts from wins over {over}." if over else
                 "." if has == NONE else ", so something in the files it starts from still gives it that.")
    elif has == OLD and own and (change.is_back(bot) or bot in change.own_values):  # its own line gives the old one
        line += f", which is {gets}."
    elif has in (UNSEEN, ANOTHER) or has == OLD and own:
        line += f". It reads {gets} when it starts."
    else:
        line += "."
    if blank and saved:
        apply = f" and apply that with `{APPLY_SETTINGS}`" if change.source.get(bot) in IN_FLEET_YAML else ""
        line += (f"\n    The line for {change.name} in {blank} is empty, and hides the one saved here. Delete that line"
                 f"{apply}, then {'start it.' if has == STOPPED else 'restart it' + again}")
    if failed := change.restarted.get(bot):
        line += f"\n    Its restart reported: {failed.rstrip('.')}."
    return line


def _stands_by(change, bot: str) -> str:
    """How another bot was seen, which has the old key in its session, or had it until its restart."""
    from ..connector_changes import UNSEEN

    seen = change.saw(bot)
    has = ("has the old key in its session" if seen.old_in else
           "could not be looked at, so what it runs with is not known" if seen.has == UNSEEN else
           "no longer has the old key in its session")
    line = (f"  {bot} was restarted and {has}." if change.is_back(bot) else
            f"  {bot} {has}{change.unused(bot)}. " + (
                "It goes at the stop that is under way." if bot in change.stopping else
                f"Only a restart takes it out: {change.restart_command(bot)}"))
    if failed := change.restarted.get(bot):
        line += f"\n    Its restart reported: {failed.rstrip('.')}."
    return line


def _after(changes) -> tuple[list[str], dict[str, list[dict]]]:
    """What came of each key, then for each one how its bots stand now and whether anything here still needs the old one.
    And, by key, what is known of each of those bots, for ``_data``."""
    first, then, rows = [_outcome(one) for one in changes.keys], [], {}
    first += _left(changes)
    for one in changes.keys:
        lines, rows[one.name] = _how_it_stands(one)
        then += ["", f"{one.name}:", *lines] if len(changes.keys) > 1 else lines
    return [*first, *then], rows


def _left(changes, now: bool = False) -> list[str]:
    """The names that stay as they are, by the reason: before the yes with ``now``, or at the end."""
    alike: dict[str, list[str]] = {}
    for name, why in changes.left.items():
        alike.setdefault(why, []).append(name)
    return [f"{_names(names)} {_s(names, 'stays as it', 'stay as they')} " + (
        f"{_s(names, 'is', 'are')}, since {why}" if now else f"{_s(names, 'was', 'were')}, since {why}.")
        for why, names in alike.items()]


def _not_done(changes, done: str) -> tuple[str, ...]:
    """How each name stands when the write failed, which is one step for all of them."""
    lines = [_outcome(one) if one.kept else f"{one.name} was not {done}." for one in changes.keys] + _left(changes)
    return tuple(lines) if len(lines) > 1 else ()


def _outcome(change) -> str:
    whose = _whose(change)
    return (f"{change.name} already {change.already} for {whose}, in {change.path}, so nothing was saved." if change.kept
            else f"{change.name} is saved for {whose}, in {change.path}." + (
                f" The bots read the copy of your file at {change.value}." if change.copies_to else "") if change.action == "set"
            else f"{change.name} is removed for {whose}, from {change.path}.")


def _how_it_stands(change) -> tuple[list[str], list[dict]]:
    from ..connector_changes import UNSEEN

    lines, rows, keep = [*change.gaps], [], change.keep
    for bot in change.users:
        has = change.saw(bot).has
        lines.append(_stands(change, bot))
        rows.append({"bot": bot, "reads": "own_value" if bot in change.own else "no_key" if bot in change.blank
                     else change.reads_from(bot),
                     "runs_with": has, "may_use_the_old_one": has == UNSEEN or bool(change.saw(bot).old_in),
                     "stopping": bot in change.stopping, "restarted": change.is_back(bot),
                     "problem": change.restarted.get(bot)})
    lines += [_stands_by(change, bot) for bot in change.besides]
    if keep:
        lines.append(f"Keep the old {change.name} valid at its provider:" + (
            f" {keep[0]}." if len(keep) == 1 else "".join(f"\n  - {why}." for why in keep)))
    elif keep is not None:
        # What the look did, and no more: another place can have the key, and only a person knows of that.
        lines += [f"The old {change.name} was not found. This looked at the variables of every running bot in the teams of this "
                  "installation and, for the key as plain text outside a comment" + (
                      " and for the path of its old file" if change.files.names else "") + ", at:",
                  "  - the files that their bots start from: each .env, their bot.conf and .mcp.json, Claude's settings and account "
                  "files, secret files and Telegram folders; and this account's settings for a GitHub App.",
                  *([f"  - the files that it found named there: {', '.join(map(str, change.looked_in))}."] if change.looked_in else []),
                  *(["It could not look at:", *(f"  - {one}." for one in change.skipped)] if change.skipped else []),
                  ("If it is in none of that and" if change.skipped else "If") + " nothing else uses it, you can delete it at its "
                  "provider."]
    if old := change.old_files:
        them = _s(old, "it", "them")
        lines.append(f"Older {_s(old, 'file', 'files')} of {change.name}, still there: {', '.join(old)}. " + (
            f"Delete {them} too once nothing uses {them}" if keep == [] else
            f"Leave {them} there until no bot and no other program reads {them}") + ": no file is deleted here.")
    return lines, rows


@contextmanager
def reading(unknown: str):
    """Refuse, as a ``CommandFailure``, a fleet that cannot be selected, and one whose bots' keys cannot be read,
    which leaves ``unknown``: unreadable is never empty (#2968). Before the first team's start there is none to read."""
    from ..activation_state import ActivationError
    from ..active_config import NothingCommitted
    from ..config_plan import PlanError
    from ..credentials import DeclarationsUnreadable
    from ..env_tiers import ResolverUnavailable
    from ..operation_context import OperationContextError
    from ..paths import InvalidPathSelector
    from ..releases import ReleaseError

    try:
        yield
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid fleet or root selector") from exc
    except (DeclarationsUnreadable, ResolverUnavailable) as exc:
        raise CommandFailure("unavailable", f"{unknown}: {exc}") from exc
    except OSError as exc:
        raise CommandFailure("unavailable", f"{unknown}: {exc.filename or 'a file'} could not be read "
                                            f"({exc.strerror or type(exc).__name__})") from exc
    except NothingCommitted as exc:
        raise CommandFailure("conflict", "no team of this installation has started yet, so no bot uses a key", hint=(
            "prepare the first team with claudlobby fleet setup and its --plan-only, unless that is done, then start it with "
            "claudlobby host update continue")) from exc
    except (ActivationError, PlanError, ReleaseError, OperationContextError) as exc:
        raise CommandFailure("conflict", "the selected fleet cannot be verified", hint=str(exc)) from exc


def refuse_words(args, words, takes: str, why: str) -> None:
    """Refuse what was typed besides the name of a key, without repeating it, since it may be a key. ``takes`` says what the
    command takes instead, and ``why`` why it takes no more."""
    option = "`--fleet` goes before `connector`. " if any(one.startswith("--fleet") for one in words) else ""
    raise CommandFailure(
        "invalid_argument", f"{args.public_command.replace('.', ' ')} takes {takes}; nothing was changed",
        hint=option + why[:1].upper() * bool(option) + why[bool(option):])


def at_a_terminal(args, begin, go, *, again: str, piped: bool = False) -> CommandOutput:
    """``begin`` the changes that ``args`` asks for, with the person who runs this, and ``go`` on with them at their terminal.
    ``again`` is said to who stops it halfway."""
    if args.seed:
        raise CommandFailure("invalid_argument", "the seed fleet keeps no keys")
    from ..context import resolve_paths
    from .operator_context import require_operator_context

    try:
        with open_terminal(piped) as terminal:
            changes = None
            try:
                terminal.say("Checking this computer's services first. This can take some seconds.")
                require_operator_context(args.root)
                with reading("which bots read this key cannot be told"):
                    changes = begin(root=resolve_paths(root=args.root).root, fleet=args.fleet, bot=args.bot)
                return go(terminal, changes)
            except KeyboardInterrupt:
                raise CommandFailure("conflict", "interrupted; " + (
                    f"what was done until then stands: {again}" if changes and changes.is_done else "nothing was changed")) from None
    except NoTerminal:
        require_operator_context(args.root)  # a bot is refused for what it is, with or without a terminal
        raise


def _data(changes, done: str, bots: dict[str, list[dict]] | None = None, more: Callable = lambda change: {}) -> dict:
    """What `--json` says, with the same fields however far the command came. ``done`` is what was done to a key, ``bots`` has
    how the bots of each one stand, once that was looked at at the end, and ``more`` gives what only one command has."""
    fields = ("key", "level", "state", "result", "detail", "at_fault", "bots")
    return {
        "fleet": changes.fleet, "level": changes.level, "bot": changes.bot, "file": str(changes.path), "left_out": [*changes.left],
        "keys": [{"key": one.name, done: one.changed_at is not None, **more(one),
                  "test": [{name: asdict(group)[name] for name in fields} for group in one.answers], "untested": one.untested,
                  "bots": (bots or {}).get(one.name, []), "keep_the_old_one": None if bots is None else one.keep,
                  "not_looked_in": [] if bots is None else one.skipped, "older_files": [] if bots is None else [*one.old_files],
                  "gaps": one.gaps} for one in changes.keys]}


def finish(terminal, changes, done: str, write: Callable, data: Callable) -> CommandOutput:
    """``write`` the changes a person said yes to, unless the file has them already. Then record them, offer the restarts and
    say how each bot stands. ``done`` is what was done to a key, and ``data`` gives what `--json` says at the end."""
    terminal.show()  # first, since it gives each signal its old meaning back
    with _finishing():
        try:
            if not changes.kept:
                try:
                    write()
                except CommandFailure as exc:
                    exc.data, exc.partial_lines = data(), _not_done(changes, done)
                    raise
                with suppress(KeyboardInterrupt):
                    terminal.say(f"{done.capitalize()}.")
                    if changes.waits:
                        terminal.say("  Asking at the new address...")
                        terminal.say(*dict.fromkeys(line for one in changes.test_there() for line in _answers(one)))
                changes.record()
            _restart(terminal, changes)
            changes.look()
        except KeyboardInterrupt:
            if not (changes.kept or any(one.changed_at for one in changes.keys)):
                raise
            changes.saw_nothing()  # a look that was not finished
        lines, bots = _after(changes)
        return CommandOutput(data(bots), lines=tuple(lines))


def _restart(terminal, changes) -> None:
    """Restart the bots a person says yes to."""
    changes.look()
    # `bot restart` is refused for a stopping bot and for one to be left alone, and both are somebody's wish.
    offered = _to_restart(changes)[0]
    wanted = _wanted(terminal, changes, offered) if offered else []
    if wanted:
        changes.look()  # an answer can take minutes, and a bot can start or be stopped in them
    for bot in wanted:
        if not changes.late(bot) or bot in changes.stopping or bot in changes.alone:
            continue
        terminal.say(f"Restarting {bot}...")
        try:
            changes.restart(bot)
        except KeyboardInterrupt:
            break  # `restarted` has what is known of it


def dispatch(args) -> CommandOutput:
    from . import connector_keys_read, connector_keys_remove, connector_keys_set

    if args.public_command == "connector.keys.set":
        return connector_keys_set.ask_and_save(args)
    if args.seed:
        raise CommandFailure("invalid_argument", "the seed fleet keeps no keys")
    if args.public_command == "connector.keys.remove":
        return connector_keys_remove.remove(args)
    if args.public_command == "connector.keys.list":
        return connector_keys_read.list_keys(args)
    if args.public_command == "connector.keys.test":
        return connector_keys_read.check_keys(args)
    raise CommandFailure("invalid_argument", "unsupported connector keys command")
