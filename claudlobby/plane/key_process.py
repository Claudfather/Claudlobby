"""The process that has the keys which a person types in the key window (#3404), and nothing else has them.

The key operation keeps what it reads for as long as its process lives. The owner service runs for months, so it starts one of
these for a window and hands the typed values on through a pipe. They end with it: with the window, once they are saved, or
``FORGET_AFTER_S`` after its last answer.

    process = KeyProcess(root, fleet="crew", key="SENTRY_ACCESS_TOKEN")
    process.ask("enter", values={...}, shown=[...])         False while a step is under way, or once it is to end
    process.state                                           for the page: how far that is, or what it came to
    process.end()

Each line of the pipe is JSON. Nothing else leaves the process: its output and its errors go nowhere, since either can hold a
value, its arguments say only where it runs, and it leaves no memory dump.

It proves anew for each step that it belongs to the owner service, as the app's own actions do, and keeps nothing of that until
the next one: a proof holds up an update, and a window can stay open for hours.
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
_PR_SET_DUMPABLE = 4


class KeyProcess:
    """One such process, as the owner service has it. ``bot`` and ``key`` are those of ``KeyWindow``, and so are the steps."""

    def __init__(self, root: Path, *, fleet: str, bot: str | None = None, key: str | None = None):
        source = Path(__file__).resolve().parents[2]
        self._process = subprocess.Popen([sys.executable, "-I", "-B", "-c", _ENTRY, str(source), str(root)], cwd="/", umask=0o077,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         start_new_session=True)
        self._changed = threading.Condition()
        self._state: dict = {}
        #: The step that is under way.
        self._step: str | None = None
        self._is_ending = self._has_ended = False
        threading.Thread(target=self._listen, name="key-process", daemon=True).start()
        self._send({"fleet": fleet, "bot": bot, "key": key})

    @property
    def state(self) -> dict:
        with self._changed:
            return self._state

    @property
    def is_running(self) -> bool:
        with self._changed:
            return not self._has_ended

    def ask(self, step: str, **given: Any) -> bool:
        """Have it take a step, and say whether it does. What comes of it is in ``state``."""
        with self._changed:
            if self._step or self._is_ending or self._has_ended:
                return False
            self._step, self._state = step, {"state": "started", "step": step}
        self._send({"step": step, **given})
        return True

    def wait(self, seconds: float) -> dict:
        """The state once no step is under way, or after ``seconds``."""
        with self._changed:
            self._changed.wait_for(lambda: self._step is None, seconds)
            return self._state

    def end(self) -> None:
        """Have it end, since its window did: now, or once the save that is under way is through with its restarts."""
        with self._changed:
            self._is_ending = True
            if self._step == "save":
                return
        self.stop()

    def stop(self) -> None:
        """Have it end, since the service does: now, or once a save that is under way has the file and its record. It hears
        the same when the service is gone."""
        with self._changed:
            self._is_ending = True
        try:
            self._process.stdin.close()
        except OSError:
            pass  # it has ended already, with something unread

    def _send(self, line: dict) -> None:
        try:
            self._process.stdin.write(json.dumps(line).encode() + b"\n")
            self._process.stdin.flush()
        except (OSError, ValueError):
            pass  # it has ended, or was told to, and `_listen` says so

    def _listen(self) -> None:
        with self._process.stdout as said:
            for line in said:
                if not line.endswith(b"\n"):
                    break  # it was killed while it said this
                told = json.loads(line)
                with self._changed:
                    self._state = told["state"]
                    if told["is_done"]:
                        self._step = None
                    is_over = self._is_ending and self._step is None
                    self._changed.notify_all()
                if is_over:
                    self.stop()
        self._process.wait()
        with self._changed:
            if self._step:
                self._state = {"state": "lost", "may_be_saved": self._step == "save"}
            self._step, self._has_ended = None, True
            self._changed.notify_all()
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
        self.root, self._asked, self._said = root, asked, said
        self._lines: SimpleQueue[bytes] = SimpleQueue()
        #: Whether it is to end, and whether it has to finish a save first. A signal can come while this thread has the lock.
        self._is_leaving, self._is_saving, self._lock = False, False, threading.RLock()

    def run(self) -> NoReturn:
        for each in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(each, lambda *_: self._leave())
        threading.Thread(target=self._listen, daemon=True).start()
        from ..key_window import KeyWindow

        window = KeyWindow(self.root, say=partial(self._say, is_done=False), leave=lambda: self._is_leaving,
                           **json.loads(self._lines.get()))
        while not (window.is_done or self._is_leaving):
            try:
                asked = json.loads(self._lines.get(timeout=FORGET_AFTER_S))
            except Empty:
                self._say({"state": "forgotten"}, is_done=True)
                break
            step = asked.pop("step")
            with self._lock:
                self._is_saving = step == "save"
            self._say(self._take(partial(getattr(window, step), **asked), window), is_done=True)
            with self._lock:
                self._is_saving = False
        os._exit(0)

    def _take(self, step: Callable[[], dict], window) -> dict:
        from .owner_access import AccessDenied

        try:
            return _for_the_service(self.root, step)
        except AccessDenied:  # also while an update is under way, and what was typed is still there after it
            return {"state": "not_now", "before": window.state}
        except Exception as exc:  # noqa: BLE001 - its text can hold a value, and the page has to hear that it went wrong
            return {"state": "failed", "why": type(exc).__name__, "is_saved": window.is_done}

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

    def _say(self, state: dict, *, is_done: bool) -> None:
        try:
            self._said.write(json.dumps({"state": state, "is_done": is_done}).encode() + b"\n")
            self._said.flush()
        except OSError:
            pass  # the service is gone, which `_listen` hears too


def _for_the_service(root: Path, step: Callable[[], dict]) -> dict:
    """What ``step`` comes to, when this process belongs to the owner service of ``root``. A bot that starts it is refused."""
    from ..resources import get_resources
    from .owner_access import AccessDenied
    from .owner_service import _ACTION_MARKERS, admitted_action

    if not any(name in os.environ for name in _ACTION_MARKERS):  # which `admitted_action` takes for the operator's own
        raise AccessDenied("generated_context_refused")
    return admitted_action(lambda _service: step())(SimpleNamespace(root=root, package=get_resources()))
