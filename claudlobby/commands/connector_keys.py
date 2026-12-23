"""`connector keys`: change a key at a person's terminal, on the one operation in `connector_changes`.

What the person is told and asked goes to the terminal itself, apart from the command's output, so a
pipe or `--json` holds no character of a key. The value is typed there too, without being shown. It is
never an argument: a shell keeps those in its history, and the computer shows them in its process list.
"""

from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import asdict
import getpass
import io
import signal
import sys
import termios
import warnings

from ..command_result import CommandFailure, CommandOutput


class Terminal:
    """The person's own terminal, opened apart from standard input and output."""

    def __init__(self, stream):
        self._stream = stream
        self._showing = None  # the terminal's settings, while what is typed is not shown

    def say(self, *lines: str) -> None:
        """Show ``lines``. A terminal that is gone stops nothing: what follows a save still has to happen,
        and no question on it gets a yes."""
        with suppress(OSError):
            self._stream.write("".join(f"{line}\n" for line in lines))
            self._stream.flush()

    def hidden(self, prompt: str) -> str:
        """What is typed, without showing it; "" for Enter alone or Ctrl-C.

        Nothing typed after it shows either, until `show`. A pasted key can be more than one line, and
        getpass alone would show the lines that arrive once it has the first.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)  # it would show what is typed
            try:
                if self._showing is None:
                    self._showing = termios.tcgetattr(self._stream)
                    hiding = list(self._showing)
                    hiding[3] &= ~termios.ECHO
                    termios.tcsetattr(self._stream, termios.TCSAFLUSH, hiding)
                return getpass.getpass(prompt, stream=self._stream)
            except (getpass.GetPassWarning, termios.error) as exc:
                raise CommandFailure("conflict", "this terminal cannot hide what is typed; nothing was changed") from exc
            except (EOFError, KeyboardInterrupt):
                self.say()
                return ""

    def show(self) -> None:
        """Show what is typed again, and drop what was typed while it was not shown."""
        if self._showing is not None:
            with suppress(termios.error):  # a terminal that is gone shows nothing
                termios.tcsetattr(self._stream, termios.TCSAFLUSH, self._showing)
            self._showing = None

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
            self.say()
            return ""
        except OSError:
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
        lines.append("  Used by    no bot from here: each one that reads it has a value of its own")
    return lines


def _summary(change, value: str, groups, *, saves: bool) -> list[str]:
    """What there is to say yes to, or, with nothing to save, what the test said."""
    from ..connector_changes import STOPPED
    from ..credentials import shown_ending

    lines = ["", f"  Key        {change.name}, {shown_ending(value)}",
             f"  Saved in   {change.path}" + (", in place of the value there" if change.replaces and saves else "")]
    if change.untested:
        lines.append(f"  Test       not known: {change.untested}")
    elif not groups:
        lines.append("  Test       not tested: nothing checks this value")
    for group in groups:
        about = "" if group.key == change.name else f"{group.label}, which is tested with it, "
        lines.append(f"  Test       {about}{_tested(group)}")
    if change.hides:
        lines.append(f"  Hides      the value at the {' and '.join(change.hides)} level, for this fleet alone")
    bots = change.bots if saves else ()
    stopped = [bot for bot in bots if change.runs_with(bot) == STOPPED]
    stopping = [bot for bot in bots if bot in change.stopping and bot not in stopped]
    running = [bot for bot in bots if bot not in (*stopped, *stopping)]
    if running:
        lines.append(f"  Restart    {_names(running)} {_s(running, 'reads', 'read')} it only at a restart, offered after the save")
    if stopping:
        lines.append(f"  Stopping   {_names(stopping)} {_s(stopping, 'reads', 'read')} it at the next start after the stop")
    if stopped:
        lines.append(f"  Stopped    {_names(stopped)} {_s(stopped, 'reads', 'read')} it when started")
    if change.own:
        lines.append(f"  Unchanged  {_names(change.own)} {_s(change.own, 'keeps a value of its', 'keep values of their')} "
                     "own, at the bot level")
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
    """How each bot stands after the save, and whether anything still runs with the old key."""
    from ..connector_changes import CURRENT, OLD, STOPPED, UNSURE

    lines, rows = [f"{change.name} is saved for {change.fleet}, in {change.path}.", *change.gaps], []
    before = "the old key" if change.had_value else "no key"
    said = {CURRENT: "runs with the new key.", STOPPED: "is not running, and reads the new key when it starts.",
            OLD: f"runs with {before} until it is restarted:", UNSURE: f"may still run with {before}. To be sure, restart it:"}
    behind = []
    for bot in change.bots:
        runs, failed = change.runs_with(bot), restarted.get(bot)
        waits = runs in (OLD, UNSURE) and bot in change.stopping
        line = f"  {bot} " + ("was restarted and " if bot in restarted and failed is None else "")
        if waits:
            line += (f"is stopping and {'still runs' if runs == OLD else 'may still run'} with {before}. It reads the new "
                     "key the next time it starts after it has stopped. If you take the stop back, restart it.")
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
        same = bot in change.own_old
        lines.append(f"  {bot} runs with a value of its own, at the bot level" + (", which is the old key." if same else "."))
        rows.append({"bot": bot, "runs_with": "own_value", "own_value_is_the_old_one": same,
                     "restarted": False, "problem": None})
        behind += [bot] if same else []
    if behind and change.had_value:
        lines.append(f"Keep the old key valid at its provider for now: {_names(behind)} may still use it.")
    elif change.had_value and not change.works:
        lines.append("Keep the old key valid at its provider until this one is known to work.")
    elif change.had_value:
        lines.append(f"No bot of {change.fleet} runs with the old key any more. You can delete it at its provider, "
                     "unless something else uses it.")
    return lines, rows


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
                    f"{change.name} is saved, and nothing after that was finished" if change and change.saved_at else
                    "nothing was changed")) from None
    except NoTerminal:
        require_operator_context(args.root)  # a bot is refused for what it is, with or without a terminal
        raise


def _ask_and_save(terminal, change) -> CommandOutput:
    terminal.say(*_before(change))
    data = {"fleet": change.fleet, "key": change.name, "level": change.level, "file": str(change.path), "saved": False}
    prompt = "  New value, not shown as you type: "
    value = terminal.hidden(prompt)
    while value != value.strip(" "):
        ends = " and ".join(word for word, space in (("begins", value[0]), ("ends", value[-1])) if space == " ")
        terminal.say(f"  What you typed {ends} with a space, which no provider accepts in a key. It was not tested.",
                     "  Type or paste it again without the space, or press Enter to change nothing.")
        value = terminal.hidden(prompt)
    if not value:
        return CommandOutput(data, lines=("Nothing was typed, so nothing was changed.",))
    terminal.say("  Asking its provider...")
    groups = change.test(value)
    data["test"] = [{key: asdict(group)[key] for key in ("key", "level", "state", "result", "detail", "at_fault", "bots")}
                    for group in groups]
    data["untested"] = change.untested
    same = change.saved_already(value)
    terminal.say(*_summary(change, value, groups, saves=not same))
    if same:
        return CommandOutput(data, lines=("That is the value already saved there, so nothing was changed.",))
    if terminal.ask("Save it? Type yes, or press Enter to change nothing: ").lower() not in ("yes", "y"):
        return CommandOutput(data, lines=("Nothing was changed.",))
    with _finishing():
        change.save(value)
        data["saved"] = True
        terminal.say("Saved.")
        try:
            change.record()
        except KeyboardInterrupt:
            change.gaps.append("Recording it was interrupted from this terminal, so its record may be missing.")
        restarted = _restart(terminal, change)
        change.look()
        lines, data["bots"] = _after(change, restarted)
    data["gaps"] = change.gaps
    return CommandOutput(data, lines=tuple(lines))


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
