"""The process that has the keys which a person types in the key window (#3404), and nothing else has them.

The key operation keeps what it reads for as long as its process lives. The owner service runs for months, so it starts one of
these for a window and hands the typed values on through a pipe. They end with it: with the window, once they are saved, or
``FORGET_AFTER_S`` after its last answer. The key command starts one too, for a window on the computer's own screen: a Ctrl-C
in the terminal then ends no save halfway.

    process = KeyProcess(root, fleet="crew", key="SENTRY_ACCESS_TOKEN")
    process.ask("enter", values={...}, shown=[...])         False while a step is under way, or once it is to end
    process.told()                                          for the page: how far that is, or what it came to
    process.end()

Each line of the pipe is JSON. Nothing else leaves the process: from before the first of them its output and its errors go
nowhere, since either can hold a value, its arguments say only where it runs, and it leaves no memory dump. One that ends
by itself says so with its last line. One that ends without it, and that nobody told to end, is ``lost``: between two steps with
the state ``before`` that, in the middle of a step with whether that one may have saved something.

For the service it proves anew for each step that it belongs to it, as the app's own actions do, and keeps nothing of that until
the next one: a proof holds up an update, and a window can stay open for hours. A command ``is_admitted`` once, before it
starts this. An update waits for each command that runs, and this one for no longer than its window stands.

A window that gives a team its GitHub App (``link="github"``) goes through the same process, with the steps of ``GithubWindow``:
there the key comes from GitHub and not from a person. So does one that links this computer itself to GitHub, for no team
(``link="computer"``), with those of ``ComputerWindow``.
"""

from __future__ import annotations

import ctypes
from functools import partial
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import resource
import signal
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import Any, BinaryIO, Callable, NoReturn

#: How long a value that was typed and not saved is kept after the last answer.
FORGET_AFTER_S = 15 * 60
_ENTRY = """import sys
sys.path.insert(0, sys.argv[1])
from claudlobby.plane.key_process import main
main(sys.argv[2])
"""
#: The steps that can save, so that none of them is cut off: those of ``KeyWindow``, and those of the two for GitHub.
SAVES = frozenset({"save", "made", "keep", "look"})
_PR_SET_DUMPABLE = 4


class KeyProcess:
    """One such process, as who starts it has it. ``bot`` and ``key`` are those of ``KeyWindow``, and so are the steps, or
    ``link`` says what is linked, "computer" for no team. ``is_admitted`` says that a command starts it which the operator
    runs, so that it asks no further."""

    def __init__(self, root: Path, *, fleet: str | None = None, bot: str | None = None, key: str | None = None,
                 link: str | None = None, is_admitted: bool = False):
        source = Path(__file__).resolve().parents[2]
        self._process = subprocess.Popen([sys.executable, "-I", "-B", "-c", _ENTRY, str(source), str(root)], cwd="/",
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
        self._lock = threading.Lock()
        self._state: dict = {}
        #: How many states there have been.
        self._count = 0
        #: The step that is under way.
        self._step: str | None = None
        self._is_ending = self._has_ended = False
        threading.Thread(target=self._listen, name="key-process", daemon=True).start()
        self._send({"is_admitted": is_admitted, "link": link,
                    "row": {} if link == "computer" else {"fleet": fleet} | ({} if link else {"bot": bot, "key": key})})

    def told(self) -> tuple[int, dict]:
        """The state, and which one it is, so that who asks again knows whether there is a new one."""
        with self._lock:
            return self._count, self._state

    @property
    def is_running(self) -> bool:
        with self._lock:
            return not self._has_ended

    def ask(self, step: str, **given: Any) -> bool:
        """Have it take a step, and say whether it does. ``told`` has what comes of it."""
        with self._lock:
            if self._step or self._is_ending:
                return False
            self._step = step
            self._tell({"state": "started", "step": step})
        self._send({"step": step, **given})
        return True

    def end(self) -> None:
        """Have it end, since its window did: now, or once the save that is under way is through with its restarts."""
        with self._lock:
            self._is_ending = True
            if self._step in SAVES:
                return
        self.stop()

    def stop(self) -> None:
        """Have it end, since the service does: now, or once a save that is under way has the file and its record. It hears
        the same when the service is gone. The signal is for one that has only begun to start, and does not read yet."""
        with self._lock:
            self._is_ending = True
        self._process.terminate()
        try:
            self._process.stdin.close()
        except OSError:
            pass  # it has ended already, with something unread

    def _tell(self, state: dict) -> None:
        self._state, self._count = state, self._count + 1

    def _send(self, line: dict) -> None:
        try:
            self._process.stdin.write(json.dumps(line).encode() + b"\n")
            self._process.stdin.flush()
        except (OSError, ValueError):
            pass  # it has ended, or was told to, and `_listen` says so

    def _listen(self) -> None:
        is_last = False
        with self._process.stdout as said:
            for line in said:
                if not line.endswith(b"\n"):
                    break  # it was killed while it said this
                told = json.loads(line)
                is_last = told["is_last"]
                with self._lock:
                    self._tell(told["state"])
                    if told["is_done"]:
                        self._step = None
                    is_over = self._is_ending and self._step is None
                if is_over:
                    self.stop()
        self._process.wait()
        with self._lock:
            if self._step:
                self._tell({"state": "lost", "may_be_saved": self._step in SAVES})
            elif not (self._is_ending or is_last):  # killed between two steps, and a page that asks for the next one has to hear it
                self._tell({"state": "lost", "may_be_saved": False, "before": self._state.get("before", self._state)})
            self._step, self._is_ending, self._has_ended = None, True, True
        self.stop()


# --- the process itself ------------------------------------------------------------------


def main(root: str) -> NoReturn:
    asked, said = _take_the_pipe()
    _leave_no_dump()
    _Work(Path(root), asked, said).run()


def _take_the_pipe() -> tuple[BinaryIO, BinaryIO]:
    """The pipe, on descriptors that no program started here gets, with nothing left at the usual ones."""
    asked, said = os.dup(0), os.dup(1)
    nothing = os.open(os.devnull, os.O_RDWR)
    for usual in (0, 1, 2):
        os.dup2(nothing, usual)
    os.close(nothing)
    return open(asked, "rb"), open(said, "wb")


def _leave_no_dump() -> None:
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform == "linux":  # where this also keeps the account's other programs out of its memory
        ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)


class _Work:
    def __init__(self, root: Path, asked: BinaryIO, said: BinaryIO):
        self.root, self._asked, self._said, self._is_admitted = root, asked, said, False
        self._lines: SimpleQueue[bytes] = SimpleQueue()
        #: Whether it is to end, and whether it has to finish a save first. A signal can come while this thread has the lock.
        self._is_leaving, self._is_saving, self._lock = False, False, threading.RLock()

    def run(self) -> NoReturn:
        for each in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(each, lambda *_: self._leave())
        threading.Thread(target=self._listen, daemon=True).start()
        begins = json.loads(self._lines.get())
        self._is_admitted = begins["is_admitted"]
        if begins["link"] == "computer":
            from ..github_computer_window import ComputerWindow as Window
        elif begins["link"]:
            from ..github_window import GithubWindow as Window
        else:
            from ..key_window import KeyWindow as Window
        window = Window(self.root, say=partial(self._say, is_done=False), leave=lambda: self._is_leaving, **begins["row"])
        while not (window.is_done or self._is_leaving):
            try:
                asked = json.loads(self._lines.get(timeout=FORGET_AFTER_S))
            except Empty:
                self._say({"state": "forgotten", "before": window.state}, is_done=True, is_last=True)
                break
            step = asked.pop("step")
            with self._lock:
                self._is_saving = step in SAVES
            state = self._take(partial(getattr(window, step), **asked), window)
            self._say(state, is_done=True, is_last=window.is_done)
            with self._lock:
                self._is_saving = False
        os._exit(0)

    def _take(self, step: Callable[[], dict], window) -> dict:
        from .owner_access import AccessDenied

        try:
            return step() if self._is_admitted else _for_the_service(self.root, step)
        except AccessDenied:  # also while an update is under way. What this step brought is gone, what one before it did is not
            return {"state": "not_now", "before": window.state}
        except Exception as exc:  # noqa: BLE001 - its text can hold a value, and the page has to hear that it went wrong
            return {"state": "failed", "why": type(exc).__name__, "is_saved": window.is_saved}

    def _listen(self) -> None:
        for line in self._asked:
            self._lines.put(line)
        self._leave()

    def _leave(self) -> None:
        """End now, or after a save that is under way."""
        with self._lock:
            self._is_leaving = True
            if not self._is_saving:
                os._exit(0)

    def _say(self, state: dict, *, is_done: bool, is_last: bool = False) -> None:
        """Say how far a step is, or that it ``is_done``, and whether that ``is_last``: the process ends with it by itself."""
        try:
            self._said.write(json.dumps({"state": state, "is_done": is_done, "is_last": is_last}).encode() + b"\n")
            self._said.flush()
        except OSError:
            pass  # the service is gone, which `_listen` hears too


def _for_the_service(root: Path, step: Callable[[], dict]) -> dict:
    """What ``step`` comes to, when this process belongs to the owner service of ``root``. A bot that starts it is refused."""
    from ..standalone.resources import get_resources
    from .owner_access import AccessDenied
    from .owner_service import _ACTION_MARKERS, admitted_action

    if not any(name in os.environ for name in _ACTION_MARKERS):  # which `admitted_action` takes for the operator's own
        raise AccessDenied("generated_context_refused")
    return admitted_action(lambda _service: step())(SimpleNamespace(root=root, package=get_resources()))
