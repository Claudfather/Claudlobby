"""`connector keys`: change a key at a person's terminal, on the one operation in `connector_changes`. Here is `set`, and
what `remove` (`connector_keys_remove`) shares with it. What only reads the saved keys, `list` and `test`, is in
`connector_keys_read`.

What the person is told and asked goes to the terminal itself, apart from the command's output, so a
pipe or `--json` holds no character of a key. The value is typed there too, without being shown. It is
never an argument: a shell keeps those in its history, and the computer shows them in its process list.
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

from ..command_result import CommandFailure, CommandOutput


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
        """What is typed or pasted up to Enter, without showing it; "" for Ctrl-C or Ctrl-D. It ends in a line
        break when more lines came with it.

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

    def ask(self, prompt: str) -> str:
        """One answer; "" for Enter alone, Ctrl-C or a terminal that is gone. What was typed or pasted
        before the question was on screen answers nothing."""
        from .owner_terminal_consent import drop_typed_ahead

        try:
            self.show()
            drop_typed_ahead(self._stream)
            self._stream.write(prompt)
            self._stream.flush()
            return self._stream.readline().strip()
        except KeyboardInterrupt:
            self.say("")
            return ""
        except OSError:
            return ""


def _one_line(fd: int) -> str:
    """The keys of one line, read as they come: Enter ends it, Backspace takes one back, Ctrl-U all of them,
    Ctrl-C and Ctrl-D leave nothing, and Ctrl-Z does nothing. Any other is part of what was typed."""
    decode, line = codecs.getincrementaldecoder("utf-8")("replace").decode, []
    while piece := os.read(fd, 4096):
        text = decode(piece)
        for at, key in enumerate(text, 1):
            if key in "\r\n":
                rest = text[at:]
                while select.select([fd], [], [], 0.2)[0] and (more := os.read(fd, 4096)):
                    rest += decode(more)
                return "".join(line) + ("\n" if rest.strip("\r\n") else "")
            if key in "\x03\x04":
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
def open_terminal():
    refusal = NoTerminal("invalid_argument", "this command asks its questions at a terminal, and there is none here",
                         hint="run it in a terminal of your own")
    if not sys.stdin.isatty():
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


def _before(change) -> list[str]:
    """What is known before the value is typed."""
    lines = [f"{change.name}, for {_whose(change) if change.bot else f'the whole of {change.fleet}'}"]
    if change.bots:
        lines.append(f"  Used by    {_names(change.bots)}")
    else:
        lines.append("  Used by    no bot from here: each one that reads it has a line of its own for it")
    return [*lines, *_also(change)]


def _also(change, so: str = "this reaches them too") -> list[str]:
    """The bots of other teams that a change of this file reaches, and what that is to them."""
    who = [f"{reader.who}, for {reader.why}" if reader.at else f"perhaps {reader.who} ({reader.why})" for reader in change.also]
    return [f"  Also       {'; '.join(who)}: every team of this installation reads this file, so {so}"] if who else []


def _to_restart(change) -> tuple[list[str], list[str], list[str]]:
    """The bots that a change reaches only when they start again: those that run, those that are stopping and those that
    are not running."""
    from ..connector_changes import STOPPED

    late = [bot for bot in sorted((*change.users, *change.holders)) if change.late(bot)]
    return ([bot for bot in late if bot not in change.stopping], [bot for bot in late if bot in change.stopping],
            [bot for bot in change.bots if change.saw(bot).has == STOPPED])


def _answers(change, groups, in_its_place=()) -> list[str]:
    """What the providers said, for the summary."""
    def which(key: str, label: str) -> str:
        return "" if key == change.name else f"{label}, which is {'in its place' if key in in_its_place else 'tested with it'}, "

    if change.untested:
        return [f"  Test       not known: {change.untested}"]
    if not change.bots:
        return ["  Test       not tested: no bot reads it from here"]
    return [f"  Test       {which(group.key, group.label)}{_tested(group)}" for group in groups] or [
        "  Test       not tested: nothing checks this value"]


def _summary(change, value: str, groups) -> list[str]:
    """What there is to say yes to: the save, or, when the file has the value already, only the restarts."""
    from ..credentials import shown_ending
    from ..key_listing import in_words

    lines = ["", f"  Key        {change.name}, {shown_ending(value)}",
             f"  Saved in   {change.path}" + (", in place of the value there" if change.replaces and not change.kept else ""),
             *_answers(change, groups)]
    if change.hides and (change.bots or not change.bot):
        lines.append(f"  Hides      the {_s(change.hides, 'value', 'values')} of {_names(map(in_words, change.hides))}, for "
                     f"{change.bot or 'this team'} alone")
    running, stopping, stopped = _to_restart(change)
    if running and change.kept:
        lines.append(f"  Restart    {_names(running)} {_s(running, 'was', 'were')} not seen to run with it: a restart is "
                     "offered next")
    elif running:
        lines.append(f"  Restart    {_names(running)} {_s(running, 'reads', 'read')} a changed {change.what} only at a "
                     "restart, offered after the save")
    if stopping:
        lines.append(f"  Stopping   {_names(stopping)} {_s(stopping, 'reads', 'read')} a changed {change.what} at the next "
                     "start after the stop")
    if stopped:
        lines.append(f"  Stopped    {_names(stopped)} {_s(stopped, 'reads', 'read')} it when started")
    for bot, path in change.own.items():
        lines.append(f"  Unchanged  {bot} keeps a value of its own, in {path}")
    for bot, path in change.blank.items():
        lines.append(f"  {'No ' + change.what:<9}  {bot}: an empty line in {path} hides the one saved here")
    return [*lines, ""]


def _wanted(terminal, change, bots: list[str]) -> list[str]:
    """The bots a person says yes to, asked again until the answer names only bots offered."""
    terminal.say(*(f"{bot} has the old {change.name} in its session{change.unused(bot)}." for bot in bots
                   if bot not in change.users))
    terminal.say(f"A restart stops what {_names(bots)} of {change.fleet} {_s(bots, 'is', 'are')} doing. "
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
        ANOTHER: f"runs with another {what}", NONE: change.without(bot),
        STOPPED: f"is not running, and when it starts it reads {gets}",
        UNSEEN: "could not be looked at, so what it runs with is not known"}[has]
    again = f": {change.restart_command(bot)}"
    if change.late(bot) and bot in change.stopping:
        line += f", and is stopping. It reads {gets} at its next start. If you take the stop back, restart it."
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
        apply = " and apply that with `claudlobby host update apply`" if change.source.get(bot) in IN_FLEET_YAML else ""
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


def _after(change) -> tuple[list[str], list[dict]]:
    """How each bot stands now, and whether anything here still needs the old key."""
    from ..connector_changes import UNSEEN

    whose = _whose(change)
    first = (f"{change.name} already had this value for {whose}, in {change.path}, so nothing was saved." if change.kept
             else f"{change.name} is saved for {whose}, in {change.path}." if change.action == "set"
             else f"{change.name} is removed for {whose}, from {change.path}.")
    lines, rows, keep = [first, *change.gaps], [], change.keep
    for bot in change.users:
        has = change.saw(bot).has
        lines.append(_stands(change, bot))
        rows.append({"bot": bot, "reads": "own_value" if bot in change.own else "no_key" if bot in change.blank
                     else change.reads_from(bot),
                     "runs_with": has, "may_use_the_old_one": has == UNSEEN or bool(change.saw(bot).old_in),
                     "stopping": bot in change.stopping, "restarted": change.is_back(bot),
                     "problem": change.restarted.get(bot)})
    lines += [_stands_by(change, bot) for bot in sorted({*change.holders, *change.restarted} - {*change.users})]
    if keep:
        lines.append(f"Keep the old {change.name} valid at its provider:" + (
            f" {keep[0]}." if len(keep) == 1 else "".join(f"\n  - {why}." for why in keep)))
    elif keep is not None:
        # What the look did, and no more: another place can have the key, and only a person knows of that.
        lines += [f"The old {change.name} was not found. This looked at the variables of every running bot in the teams of this "
                  "installation and, for the key as plain text outside a comment, at:",
                  "  - the files that their bots start from: each .env, their bot.conf and .mcp.json, Claude's settings and account "
                  "files, secret files and Telegram folders.",
                  *([f"  - the files that it found named there: {', '.join(map(str, change.looked_in))}."] if change.looked_in else []),
                  *(["It could not look at:", *(f"  - {one}." for one in change.skipped)] if change.skipped else []),
                  ("If it is in none of that and" if change.skipped else "If") + " nothing else uses it, you can delete it at its "
                  "provider."]
    return lines, rows


@contextmanager
def reading(unknown: str):
    """Refuse, as a ``CommandFailure``, a fleet that cannot be selected, and one whose bots' keys cannot be read,
    which leaves ``unknown``: unreadable is never empty (#2968)."""
    from ..activation_state import ActivationError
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
    except (ActivationError, PlanError, ReleaseError, OperationContextError) as exc:
        raise CommandFailure("conflict", "the selected fleet cannot be verified", hint=str(exc)) from exc


def _set(args) -> CommandOutput:
    from ..connector_changes import begin_set

    return at_a_terminal(
        args, begin_set, _ask_and_save, again="run the command again with the same value to see it",
        why="it asks for the value, which then stays out of this shell's history and the computer's process list. If a key was "
            "in what you just typed, create another one at its provider and save that")


def at_a_terminal(args, begin, go, *, again: str, why: str) -> CommandOutput:
    """Begin a change of the key ``args`` names, with the person who runs this, and ``go`` on with it at their terminal.
    ``why`` is said to who typed more than a name, and ``again`` to who stops it halfway."""
    if args.extra or "=" in args.name:
        option = "`--fleet` goes before `connector`. " if any(one.startswith("--fleet") for one in args.extra) else ""
        raise CommandFailure(
            "invalid_argument", f"{args.public_command.replace('.', ' ')} takes one key's name, and only --bot and --json after "
                                "it; nothing was changed", hint=option + why[:1].upper() * bool(option) + why[bool(option):])
    if args.seed:
        raise CommandFailure("invalid_argument", "the seed fleet keeps no keys")
    from ..context import resolve_paths
    from .operator_context import require_operator_context

    try:
        with open_terminal() as terminal:
            change = None
            try:
                terminal.say("Checking this computer's services first. This can take some seconds.")
                require_operator_context(args.root)
                with reading("which bots read this key cannot be told"):
                    change = begin(root=resolve_paths(root=args.root).root, fleet=args.fleet, name=args.name, bot=args.bot)
                return go(terminal, change)
            except KeyboardInterrupt:
                done = change and (change.restarted or change.changed_at and not change.kept)
                raise CommandFailure("conflict", "interrupted; " + (
                    f"what was done until then stands: {again}" if done else "nothing was changed")) from None
    except NoTerminal:
        require_operator_context(args.root)  # a bot is refused for what it is, with or without a terminal
        raise


def _ask_and_save(terminal, change) -> CommandOutput:
    from ..connector_changes import why_again

    terminal.say(*_before(change))
    data = _data(change, "saved")
    prompt = "  New value, not shown as you type: "
    value = terminal.hidden(prompt)
    while why := why_again(change.name, value):
        terminal.say(f"  What you typed {why}. It was not tested.",
                     "  Type or paste it again, or press Enter to change nothing.")
        value = terminal.hidden(prompt)
    if not value:
        return CommandOutput(data, lines=("Nothing was typed, so nothing was changed.",))
    terminal.say("  Asking its provider...")
    groups = change.test(value)
    data |= _tests(change, groups)
    data["already_saved"] = change.already(value)
    terminal.say(*_summary(change, value, groups))
    if change.kept:
        terminal.say("That is the value already saved there, so there is nothing to save.")
    elif terminal.ask("Save it? Type yes, or press Enter to change nothing: ").lower() not in ("yes", "y"):
        return CommandOutput(data, lines=("Nothing was changed.",))
    return finish(terminal, change, data, "saved", lambda: change.save(value))


def _data(change, done: str) -> dict:
    return {"fleet": change.fleet, "key": change.name, "level": change.level, "bot": change.bot, "file": str(change.path),
            done: False}


def _tests(change, groups) -> dict:
    return {"test": [{key: asdict(group)[key] for key in ("key", "level", "state", "result", "detail", "at_fault", "bots")}
                     for group in groups], "untested": change.untested}


def finish(terminal, change, data: dict, done: str, write) -> CommandOutput:
    """``write`` the change a person said yes to, unless the file has it already. Then record it, offer the restarts and
    say how each bot stands. ``done`` is what ``data`` calls it."""
    terminal.show()  # first, since it gives each signal its old meaning back
    with _finishing():
        try:
            if not change.kept:
                write()
                _record(terminal, change, done)
                data[done] = True
            _restart(terminal, change)
            change.look()
        except KeyboardInterrupt:
            if not (change.changed_at or change.kept):
                raise
            data[done] = not change.kept
            change.saw_nothing()  # a look that was not finished
        lines, data["bots"] = _after(change)
        data["keep_the_old_one"], data["not_looked_in"] = change.keep, change.skipped
    data["gaps"] = change.gaps
    return CommandOutput(data, lines=tuple(lines))


def _record(terminal, change, done: str) -> None:
    try:
        terminal.say(f"{done.capitalize()}.")
        change.record()
    except KeyboardInterrupt:
        change.gaps.append("Recording it was interrupted from this terminal, so its record may be missing.")


def _restart(terminal, change) -> None:
    """Restart the bots a person says yes to."""
    change.look()
    # `bot restart` is refused for a stopping bot, and the stop is somebody's wish.
    offered = _to_restart(change)[0]
    wanted = _wanted(terminal, change, offered) if offered else []
    if wanted:
        change.look()  # an answer can take minutes, and a bot can start or be stopped in them
    for bot in wanted:
        if not change.late(bot) or bot in change.stopping:
            continue
        terminal.say(f"Restarting {bot}...")
        try:
            change.restart(bot)
        except KeyboardInterrupt:
            break  # `restarted` has what is known of it


def dispatch(args) -> CommandOutput:
    if args.public_command == "connector.keys.set":
        return _set(args)
    from . import connector_keys_read, connector_keys_remove

    if args.seed:
        raise CommandFailure("invalid_argument", "the seed fleet keeps no keys")
    if args.public_command == "connector.keys.remove":
        return connector_keys_remove.remove(args)
    if args.public_command == "connector.keys.list":
        return connector_keys_read.list_keys(args)
    if args.public_command == "connector.keys.test":
        return connector_keys_read.check_keys(args)
    raise CommandFailure("invalid_argument", "unsupported connector keys command")
