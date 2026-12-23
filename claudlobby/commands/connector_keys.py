"""`connector keys`: change a key at a person's terminal, on the one operation in `connector_changes`.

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
    refusal = NoTerminal("invalid_argument", "this command asks for the key at a terminal, and there is none here",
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


def _before(change) -> list[str]:
    """What is known before the value is typed."""
    lines = [f"{change.name}, for the whole of {change.fleet}"]
    if change.bots:
        lines.append(f"  Used by    {_names(change.bots)}")
    else:
        lines.append("  Used by    no bot from here: each one that reads it has a line of its own for it")
    return lines


def _summary(change, value: str, groups) -> list[str]:
    """What there is to say yes to: the save, or, when the file has the value already, only the restarts."""
    from ..connector_changes import CURRENT, STOPPED
    from ..credentials import shown_ending

    lines = ["", f"  Key        {change.name}, {shown_ending(value)}",
             f"  Saved in   {change.path}" + (", in place of the value there" if change.replaces and not change.kept else "")]
    if change.untested:
        lines.append(f"  Test       not known: {change.untested}")
    elif not change.bots:
        lines.append("  Test       not tested: no bot reads it from here")
    elif not groups:
        lines.append("  Test       not tested: nothing checks this value")
    for group in groups:
        about = "" if group.key == change.name else f"{group.label}, which is tested with it, "
        lines.append(f"  Test       {about}{_tested(group)}")
    if change.hides:
        lines.append(f"  Hides      the value at the {' and '.join(change.hides)} level, for this fleet alone")
    runs = {bot: change.runs_with(bot) for bot in change.bots}
    stopped = [bot for bot in runs if runs[bot] == STOPPED]
    stopping = [bot for bot in runs if bot in change.stopping and runs[bot] not in (STOPPED, CURRENT)]
    running = [bot for bot in runs if bot not in (*stopped, *stopping) and runs[bot] != CURRENT]
    if running and change.kept:
        lines.append(f"  Restart    {_names(running)} may still run with an earlier key: a restart is offered next")
    elif running:
        lines.append(f"  Restart    {_names(running)} {_s(running, 'reads', 'read')} it only at a restart, offered after "
                     "the save")
    if stopping:
        lines.append(f"  Stopping   {_names(stopping)} {_s(stopping, 'reads', 'read')} it at the next start after the stop")
    if stopped:
        lines.append(f"  Stopped    {_names(stopped)} {_s(stopped, 'reads', 'read')} it when started")
    if change.own:
        lines.append(f"  Unchanged  {_names(change.own)} {_s(change.own, 'keeps a value of its', 'keep values of their')} "
                     "own, at the bot level")
    if change.blank:
        lines.append(f"  No key     {_names(change.blank)}: an empty line at the bot level hides the one saved here")
    return [*lines, ""]


def _wanted(terminal, bots: list[str]) -> list[str]:
    """The bots a person says yes to, asked again until the answer names only bots offered."""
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


def _after(change, restarted: dict[str, str | None]) -> tuple[list[str], list[dict]]:
    """How each bot stands now, and whether anything still runs with an earlier key."""
    from ..connector_changes import CURRENT, OLD, STOPPED, UNSURE

    if change.kept:
        first = f"{change.name} already had this value for {change.fleet}, in {change.path}, so nothing was saved."
        new, before = "this key", "an earlier key"
    else:
        first = f"{change.name} is saved for {change.fleet}, in {change.path}."
        new, before = "the new key", "the old key" if change.had_value else "no key"
    lines, rows, behind = [first, *change.gaps], [], []
    said = {CURRENT: f"runs with {new}.", STOPPED: f"is not running, and reads {new} when it starts.",
            OLD: f"runs with {before} until it is restarted:", UNSURE: f"may still run with {before}. To be sure, restart it:"}
    for bot in change.bots:
        runs, failed = change.runs_with(bot), restarted.get(bot)
        waits = runs in (OLD, UNSURE) and bot in change.stopping
        line = f"  {bot} " + ("was restarted and " if bot in restarted and failed is None else "")
        if waits:
            line += (f"is stopping and {'still runs' if runs == OLD else 'may still run'} with {before}. It reads {new} "
                     "the next time it starts after it has stopped. If you take the stop back, restart it.")
        else:
            line += said[runs]
        if runs in (OLD, UNSURE):
            behind.append(bot)
            line += "" if waits else f" {change.restart_command(bot)}"
        if failed:
            line += f"\n    Its restart reported: {failed.rstrip('.')}."
        lines.append(line)
        rows.append({"bot": bot, "runs_with": runs, "stopping": runs != STOPPED and bot in change.stopping,
                     "restarted": bot in restarted and failed is None, "problem": failed})
    for bot in change.own:
        same = bot in change.own_old and not change.kept
        lines.append(f"  {bot} runs with a value of its own, at the bot level{', which is the old key' if same else ''}.")
        rows.append({"bot": bot, "runs_with": "own_value", "own_value_is_the_old_one": same,
                     "restarted": False, "problem": None})
        behind += [bot] if same else []
    for bot, path in change.blank.items():
        lines.append(f"  {bot} has no key: the line for {change.name} in {path} is empty, and hides the one saved here. "
                     f"Delete that line, then restart it: {change.restart_command(bot)}")
        rows.append({"bot": bot, "runs_with": "no_key", "restarted": False, "problem": None})
    if change.had_value:
        lines.append(_the_key_before(change, behind))
    return lines, rows


def _the_key_before(change, behind: list[str]) -> str:
    """What to do about the key this one replaced: whether anything here still needs it."""
    where = " and ".join(f"at the {level} level, in {path}" for level, path in (change.old_at or change.hides).items())
    it = "any earlier key" if change.kept else "the old key"
    if change.old_at and not change.kept:
        return (f"The old key is still saved {where}, where other teams on this computer read it: keep it valid at "
                "its provider.")
    if behind:
        return f"Keep {it} valid at its provider for now: {_names(behind)} may still use it."
    if not change.works:
        return f"Keep {it} valid at its provider until this one is known to work."
    if change.kept:
        those = " that reads the key from here" if change.own else ""
        return f"No bot of {change.fleet}{those} runs with an earlier key."
    gone = f"No bot of {change.fleet} runs with the old key any more."
    if change.hides:
        return f"{gone} Other teams on this computer read another {change.name}, {where}."
    return f"{gone} You can delete it at its provider, unless something else uses it."


def _begin(args):
    from ..activation_state import ActivationError
    from ..config_plan import PlanError
    from ..connector_changes import begin_set
    from ..context import resolve_paths
    from ..credentials import DeclarationsUnreadable
    from ..env_tiers import ResolverUnavailable
    from ..operation_context import OperationContextError
    from ..paths import InvalidPathSelector
    from ..releases import ReleaseError

    try:
        return begin_set(root=resolve_paths(root=args.root).root, fleet=args.fleet, name=args.name)
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid fleet or root selector") from exc
    except (DeclarationsUnreadable, ResolverUnavailable) as exc:
        # Unreadable is never empty: which bots read the key is not known (#2968).
        raise CommandFailure("unavailable", f"which bots read this key cannot be told: {exc}") from exc
    except (ActivationError, PlanError, ReleaseError, OperationContextError) as exc:
        raise CommandFailure("conflict", "the selected fleet cannot be verified", hint=str(exc)) from exc


def _set(args) -> CommandOutput:
    if args.extra or "=" in args.name:
        raise CommandFailure(
            "invalid_argument", "connector keys set takes one key's name and nothing after it; nothing was changed",
            hint="it asks for the value, which then stays out of this shell's history and the computer's process list. "
                 "If a key was in what you just typed, create another one at its provider and save that")
    if args.seed:
        raise CommandFailure("invalid_argument", "the seed fleet keeps no keys")
    from .operator_context import require_operator_context

    try:
        with open_terminal() as terminal:
            change = None
            try:
                terminal.say("Checking this computer's services first. This can take some seconds.")
                require_operator_context(args.root)
                change = _begin(args)
                return _ask_and_save(terminal, change)
            except KeyboardInterrupt:
                raise CommandFailure("conflict", "interrupted; " + (
                    f"{change.name} is saved, and nothing after that was finished"
                    if change and change.changed_at and not change.kept else
                    "nothing was changed")) from None
    except NoTerminal:
        require_operator_context(args.root)  # a bot is refused for what it is, with or without a terminal
        raise


def _ask_and_save(terminal, change) -> CommandOutput:
    from ..connector_changes import why_again

    terminal.say(*_before(change))
    data = {"fleet": change.fleet, "key": change.name, "level": change.level, "file": str(change.path), "saved": False}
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
    data["test"] = [{key: asdict(group)[key] for key in ("key", "level", "state", "result", "detail", "at_fault", "bots")}
                    for group in groups]
    data["untested"] = change.untested
    data["already_saved"] = change.already(value)
    terminal.say(*_summary(change, value, groups))
    if change.kept:
        terminal.say("That is the value already saved there, so there is nothing to save.")
    elif terminal.ask("Save it? Type yes, or press Enter to change nothing: ").lower() not in ("yes", "y"):
        return CommandOutput(data, lines=("Nothing was changed.",))
    with _finishing():
        if not change.kept:
            _save(terminal, change, value)
            data["saved"] = True
        restarted = _restart(terminal, change)
        change.look()
        lines, data["bots"] = _after(change, restarted)
    data["gaps"] = change.gaps
    return CommandOutput(data, lines=tuple(lines))


def _save(terminal, change, value: str) -> None:
    change.save(value)
    terminal.say("Saved.")
    try:
        change.record()
    except KeyboardInterrupt:
        change.gaps.append("Recording it was interrupted from this terminal, so its record may be missing.")


def _restart(terminal, change) -> dict[str, str | None]:
    """Restart the bots a person says yes to. Each one's name, with why it is not known to be back or None."""
    from ..connector_changes import OLD, UNSURE

    done: dict[str, str | None] = {}
    change.look()
    # `bot restart` is refused for a stopping bot, and the stop is somebody's wish.
    offered = [bot for bot in change.bots if change.runs_with(bot) in (OLD, UNSURE) and bot not in change.stopping]
    for bot in _wanted(terminal, offered) if offered else ():
        terminal.say(f"Restarting {bot}...")
        try:
            done[bot] = change.restart(bot)
        except KeyboardInterrupt:
            done[bot] = "it was interrupted from this terminal, and may still be under way"
            break
    return done


def dispatch(args) -> CommandOutput:
    if args.public_command == "connector.keys.set":
        return _set(args)
    raise CommandFailure("invalid_argument", "unsupported connector keys command")
