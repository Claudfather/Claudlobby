"""`connector keys set --window`: the key window, in a browser on this computer's own screen (#3404). What `connector link
github` and `host github link` do there too is here as well.

The terminal says where the page is and shows the code that it asks for (`key_window_here`). From there on it is the page and
the process of the owner service's window: the process works the change out, saves and restarts, and this command only waits
for its end and says what came of it. A save that has begun is finished, whatever becomes of the page or the terminal.
"""

from __future__ import annotations

from contextlib import suppress
from functools import partial
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import TYPE_CHECKING

from ..command_result import CommandFailure, CommandOutput
from .connector_keys import _finishing, _names, _old_one, _s, _whose, at_a_terminal

if TYPE_CHECKING:
    from ..plane.key_process import KeyProcess

#: What opens an address in the person's own browser, and what says on Linux that there is a screen for one.
MAC_OPENS = "/usr/bin/open"
LINUX_OPENS = "xdg-open"
_SCREENS = ("DISPLAY", "WAYLAND_DISPLAY")
#: How long the page has to ask for the last state, once there is one.
_LAST_LOOK_S = 3
#: The states of a step that is not through.
_UNDER_WAY = frozenset({"started", "fetching", "saving", "restarting"})


def ask_in_a_window(args, names: list[str]) -> CommandOutput:
    return on_this_screen(args, partial(_Window, names=names), without="leave --window out, and type the key at this terminal",
                          again=f"`{_list(args.fleet)}` shows which keys are there")


def on_this_screen(args, begin, *, without: str, again: str, **options) -> CommandOutput:
    """Have a person do in a browser here what the window of ``begin`` is for. ``without`` says how it goes with no browser,
    and ``again`` what to do after a stop halfway. ``options`` are those of ``at_a_terminal``."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        raise CommandFailure("invalid_argument", "you are signed in from another computer, and the window would open on this one; "
                                                 "nothing was changed", hint=without)
    if sys.platform == "linux" and not any(os.environ.get(one) for one in _SCREENS):
        raise CommandFailure("invalid_argument", "this computer has no screen to open a browser on; nothing was changed",
                             hint=without)
    return at_a_terminal(args, begin, partial(_ask, without=without), again=again, **options)


def _list(fleet: str | None) -> str:
    return "claudlobby" + f" --fleet {fleet}" * bool(fleet) + " connector keys list"


class WindowHere:
    """A window as its command has it: the process, which ``begin`` starts, and what is told at the end."""

    #: As ``KeyProcess`` has them.
    link: str | None = None
    bot: str | None = None
    key: str | None = None
    root: Path
    fleet: str | None = None
    #: The states in which the page has something to do for a person.
    opens = frozenset({"ready"})
    process: KeyProcess

    @property
    def state(self) -> dict:
        return self.process.told()[1]

    @property
    def is_done(self) -> bool:
        """Whether there is something to tell at the end, also after Ctrl-C."""
        raise NotImplementedError

    def begin(self) -> KeyProcess:
        """Start the process, or another one for a page that comes back."""
        from ..plane.key_process import KeyProcess

        self.process = KeyProcess(self.root, fleet=self.fleet, bot=self.bot, key=self.key, link=self.link, is_admitted=True)
        return self.process

    def end(self) -> CommandOutput:
        raise NotImplementedError


class _Window(WindowHere):
    """For keys that a person types, and where it saves them."""

    def __init__(self, *, root: Path, fleet: str | None, bot: str | None, names: list[str]):
        from ..connector_changes import read_for

        read = read_for(root=root, fleet=fleet, names=names, bot=bot)
        self.fleet, self.bot, self.level, self.path = read.context.fleet.name, bot, read.level.tier, read.level.path
        self.root, self.key = root, names[0] if names else None
        self.begin()

    @property
    def is_done(self) -> bool:
        """Whether a save has begun, or was made."""
        state = self.state
        return bool(state.get("is_saved") or state.get("may_be_saved") or state.get("step") == "save"
                    or state.get("state") == "saving")

    def end(self) -> CommandOutput:
        return _end(self)


def _ask(terminal, window: WindowHere, *, without: str) -> CommandOutput:
    from ..plane.key_window_here import NotServed, served

    try:
        window.process.ask("open")
        while (state := window.state).get("state") == "started":  # before a browser opens for nothing
            time.sleep(0.05)
        if state.get("state") not in window.opens:
            raise _refusal(state)
        with served(window.process, link=window.link, begin=window.begin) as door:
            terminal.say("", f"The window is at {door.address}", f"  It asks for this code:  {door.code[:5]} {door.code[5:]}",
                         "  If no browser opens, open that address in one on this computer. Ctrl-C here ends it.")
            terminal.silence()
            _open(door.address)
            _wait(terminal, window, door)
            until = time.monotonic() + _LAST_LOOK_S
            while not door.is_up_to_date and time.monotonic() < until:
                time.sleep(0.05)
            if not (window.is_done or door.is_left or window.state.get("state") == "forgotten"):
                raise CommandFailure("unavailable", "the window stopped before its end; nothing was changed", hint=without)
    except NotServed:
        raise CommandFailure("unavailable", "no address could be opened on this computer for the window; nothing was changed",
                             hint=without) from None
    finally:
        window.process.stop()
    return window.end()


def _refusal(state: dict) -> CommandFailure:
    """Why the window takes nothing, which the page would say as well."""
    why = state.get("why") or "; ".join(f"{one['name']}: {one['why']}" for one in state.get("left", ())) or "it stopped at once"
    return CommandFailure("conflict", f"the window cannot open: {why}; nothing was changed", hint=state.get("hint"))


def _open(address: str) -> None:
    """Open the browser. Where that fails, the address on the terminal has to do."""
    command = [LINUX_OPENS, address]
    if sys.platform == "darwin":
        command = [MAC_OPENS, address]
    with suppress(OSError):
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)


def _wait(terminal, window: WindowHere, door) -> None:
    """Wait until the window has ended, also while its page is at GitHub. Ctrl-C ends it, and so does a closed terminal: a save
    goes on to its end, without further restarts after Ctrl-C."""
    closed: list[bool] = []

    def goes_on() -> bool:
        # The process is asked for twice, since a page that comes back in between has another one.
        return window.process.is_running or door.is_away or window.process.is_running

    def ended() -> None:
        while goes_on():
            if closed:
                door.give_up()
                window.process.end()
            time.sleep(0.1)
    with _finishing(partial(closed.append, True)):
        try:
            ended()
        except KeyboardInterrupt:
            window.process.stop()
            closed.append(True)  # also for a page that is at GitHub, or that came back at this moment
            if window.is_done and window.state.get("state") in _UNDER_WAY:
                terminal.say("The save has begun, so it is finished first.")
            ended()
            if not window.is_done:
                raise


def _end(window: _Window) -> CommandOutput:
    """What came of it, and whether an old key can go, which nothing says again later. How each bot stands was on the page, and
    is in `connector keys list`."""
    from ..connector_changes import ANOTHER, NONE, OLD

    state, look = window.state, _list(window.fleet)
    keys = state["keys"] if state["state"] == "saved" else []
    if window.is_done and not keys:
        raise CommandFailure("unavailable", (
            f"what you entered is saved in {window.path}, but then something went wrong: {state['why']}" if state.get("is_saved")
            else f"the window stopped while it saved, so what you entered may be in {window.path} or not"),
            hint=f"which keys are there, and how the bots stand: `{look}`")
    data = {"fleet": window.fleet, "level": window.level, "bot": window.bot, "file": str(window.path),
            "left_out": [one["name"] for one in state.get("left", ()) if keys and "name" in one],
            "keys": [{"key": one["name"], "saved": not one["saved_already"], "already_saved": one["saved_already"],
                      "bots": one["standing"], "keep_the_old_one": one["keep_the_old_one"], "not_looked_in": one["not_looked_in"],
                      "gaps": one["gaps"]} for one in keys]}
    if not keys:
        return CommandOutput(data, lines=("Nothing was changed." + (
            " The window ends 15 minutes after its last answer." if state["state"] == "forgotten" else ""),))
    new, old = ([one["name"] for one in keys if one["saved_already"] is is_old] for is_old in (False, True))
    # One that could not be looked at is not said to run without it. The list has that one too.
    without = {bot["bot"] for one in keys for bot in one["standing"] if bot["runs_with"] in (OLD, NONE, ANOTHER)}
    late = [bot for bot in (*state["restarts"]["now"], *state["restarts"]["left_alone"]) if bot in without]
    return CommandOutput(data, lines=(
        *([f"{_names(new)} {_s(new, 'is', 'are')} saved for {_whose(window)}, in {window.path}."] if new else []),
        *([f"{_names(old)} {_s(old, 'was', 'were')} there already, in {window.path}."] if old else []),
        *(line for one in keys for line in _old_one(one["name"], one["keep_the_old_one"], one["not_looked_in"])),
        *([f"{_names(late)} still {_s(late, 'runs', 'run')} without {_s(keys, 'it', 'at least one of them')}."] if late else []),
        f"How the bots stand: `{look}`"))
