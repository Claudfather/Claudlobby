"""The key window's doors: the one page that the computer itself serves (#3404).

    /api/owner/connected/key-window    the app asks for a pass, over the session it has
    /key/open                          the website's own page sends the pass, in a tab of its own, and that becomes the window
    /key/window                        what the window asks, each time with its token
    /key/window.js, /key/window.css    its program and its look, the same for everybody

A pass is for one key of a team or of one bot, or for several that a person pastes. It opens one window, once, within
``PASS_SECONDS``. A window has a token for as long as the owner and the link to the website stay the ones it was opened for.
Of both the service keeps the hash alone, and in its memory alone.

What a person types goes on to a ``KeyProcess``, one for each row, and is not kept here. Every request is admitted anew, and
a refusal says nothing of its reason to who asks.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any, Callable, NamedTuple

from starlette.responses import JSONResponse, Response

from ..stdio_json import unique_object
from .key_process import KeyProcess
from .owner_access import AccessDenied
from .owner_connected_http import _token
from .owner_workspace import WorkspaceBinding
from .owner_workspace_http import _DEADLINE, InvalidRequest, WorkspaceBootstrapHTTP, _header, _json

PASS_PATH, OPEN_PATH, WINDOW_PATH = "/api/owner/connected/key-window", "/key/open", "/key/window"
#: How long a pass opens a window, and how many processes hold typed keys at once: each takes about 50 MB.
PASS_SECONDS, MOST_PROCESSES = 120, 3
#: The largest request of a window. A longer one is refused whole, never read in part.
MOST_BYTES = 512 * 1024
#: How long a request for the state waits for a new one.
WAIT_SECONDS = 4
_PAGE = Path(__file__).with_name("key_window")
_FILES = {"/key/window.js": "text/javascript", "/key/window.css": "text/css"}
#: What the window itself answers: all but the pass, which is the app's.
PAGE_PATHS = (OPEN_PATH, WINDOW_PATH, *_FILES)
#: Where the page has its token, and what it is told in its place that it has none.
_TOKEN_MARK = b"@TOKEN@"
_HEADERS = {
    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
    "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin"}
_A_TEAM, _A_KEY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}"), re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,199}")
#: The steps of ``KeyWindow``, what each is given, and which of them can begin with nothing typed before.
_STEPS = {"open": {}, "enter": {"values": dict, "shown": list}, "paste": {"text": str}, "check": {"number": int},
          "choose": {"number": int, "option": (int, type(None))}, "save": {"number": int}}
_BEGIN = frozenset({"open", "enter", "paste"})


class Row(NamedTuple):
    """What a window is for: ``key``, or several with none, for the team or for ``bot`` alone."""

    fleet: str
    bot: str | None
    key: str | None


@dataclass(eq=False)
class _Window:
    row: Row
    #: The owner and the link to the website, as they were at its pass.
    whose: WorkspaceBinding
    process: KeyProcess | None = None


def _digest(value: str) -> bytes:
    return sha256(value.encode()).digest()


class KeyWindows:
    """The passes, the windows and their processes. ``start`` stands for ``KeyProcess`` and ``now`` for the clock. Each of
    these can wait for a process that starts, so the service's own loop calls none of them but ``stop``."""

    def __init__(self, root: Path, *, start: Callable[..., KeyProcess] = KeyProcess, now: Callable[[], float] = time.monotonic):
        self._root, self._start, self._now, self._lock = root, start, now, threading.Lock()
        self._passes: dict[bytes, tuple[Row, WorkspaceBinding, float]] = {}
        self._windows: dict[bytes, _Window] = {}
        #: Also those of windows that ended during a save.
        self._processes: dict[Row, KeyProcess] = {}
        self._is_stopping = False

    def new_pass(self, row: Row, whose: WorkspaceBinding) -> str:
        """A pass for ``row``. It ends the one before."""
        value, now = secrets.token_urlsafe(32), self._now()
        with self._lock:
            self._passes = {key: one for key, one in self._passes.items() if one[0] != row and now < one[2]}
            self._passes[_digest(value)] = row, whose, now + PASS_SECONDS
        return value

    def open(self, value: str, whose: WorkspaceBinding) -> str | None:
        """Spend a pass, and give the token of the window that it opens, which ends the one before for the same row."""
        with self._lock:
            row, its, until = self._passes.pop(_digest(value), (None, None, 0.0))
            if row is None or its != whose or self._now() >= until or self._is_stopping:
                return None
            for key in [key for key, one in self._windows.items() if one.row == row]:
                self._end(key)
            token = secrets.token_urlsafe(32)
            self._windows[_digest(token)] = _Window(row, whose)
        return token

    def of(self, token: str, whose: WorkspaceBinding) -> _Window | None:
        """The window that has ``token``, which ends once the owner or the link is another."""
        with self._lock:
            window = self._windows.get(_digest(token))
            if window is not None and window.whose != whose:
                self._end(_digest(token))
                return None
        return window

    def ask(self, window: _Window, step: str, given: dict[str, Any]) -> bool:
        """Have the window's process take a step, and start one when it takes the first. False when too many are at work."""
        with self._lock:
            if window not in self._windows.values():  # it ended while this request was on its way
                raise AccessDenied("key_window_denied")
            process = window.process
            if (process is None or not process.is_running) and step in _BEGIN:
                self._processes = {row: one for row, one in self._processes.items() if one.is_running}
                if window.row in self._processes or len(self._processes) >= MOST_PROCESSES:
                    return False
                process = window.process = self._processes[window.row] = self._start(self._root, **window.row._asdict())
        if process is not None:
            process.ask(step, **given)
        return True

    def end(self, token: str) -> None:
        with self._lock:
            self._end(_digest(token))

    def _end(self, key: bytes) -> None:
        window = self._windows.pop(key, None)
        if window is not None and window.process is not None:
            window.process.end()

    def stop(self) -> None:
        """The service stops: every process ends, after the write of a save that has begun."""
        with self._lock:
            self._is_stopping = True
            self._passes, self._windows = {}, {}
            for process in self._processes.values():
                process.stop()


class _KeyDoor(WorkspaceBootstrapHTTP):
    """What the doors have in common: who may, and a line in the service's log for each refusal."""

    def __init__(self, access, *, windows: KeyWindows, **options):
        super().__init__(access, **options)
        self.windows = windows

    def response_seconds(self, scope):
        return 15

    async def _whose(self, scope) -> WorkspaceBinding:
        """The owner whom Tailscale names now, on this computer, with the link to the website that this service is set up for."""
        principal = await self._principal(scope, _DEADLINE.get())
        host = await self._blocking(self._source)
        binding = await self._blocking(self.workspace.active_binding, principal)
        if (binding.owner.host_uid != host or binding.issuer != self.config.issuer
                or binding.operational_origin != self.config.operational_origin):
            raise AccessDenied("key_window_denied")
        return binding

    async def _perform(self, scope, receive):
        try:
            return await self._take(scope, receive)
        except (Exception, asyncio.CancelledError) as exc:
            print(f"key-window: {scope['path'].rpartition('/')[2]} refused ({type(exc).__name__})", file=sys.stderr, flush=True)
            raise


class KeyPassHTTP(_KeyDoor):
    """The app's request for a pass. It needs the session that a device in the person's own Tailscale has."""

    allowed_headers = "Authorization, Content-Type, X-Claudlobby-Owner"

    async def _take(self, scope, receive):
        if scope["method"] == "OPTIONS":
            asked = {field.strip().lower() for field in (_header(scope, b"access-control-request-headers") or "").split(",")}
            if (_header(scope, b"authorization") is not None or _header(scope, b"access-control-request-method") != "POST"
                    or asked != {field.strip().lower() for field in self.allowed_headers.split(",")}):
                raise AccessDenied("key_window_denied")
            await self._whose(scope)
            return None, 204
        token = _token(scope)
        if (_header(scope, b"x-claudlobby-owner") != "1" or _header(scope, b"cookie") is not None
                or not _is_json(scope)):
            raise AccessDenied("key_window_denied")
        whose = await self._whose(scope)
        await self._blocking(self.access.connected().authorize, token, whose.owner.principal,
                             host_uid=whose.owner.host_uid, operational_origin=self.config.operational_origin)
        payload = await asyncio.wait_for(_json(receive, 1024), 5)
        if payload.keys() != {"fleet", "bot", "key"} or not _is_row(**payload):
            raise InvalidRequest
        value = await self._blocking(self.windows.new_pass, Row(**payload), whose)
        return {"version": 1, "pass": value, "expires_in": PASS_SECONDS}, 200


class KeyWindowHTTP(_KeyDoor):
    """The window: a page, and what it asks."""

    async def __call__(self, scope, receive, send):
        path = scope["path"]
        if path in _FILES:
            await self._file(scope)(scope, receive, send)
            return
        body, status = await self._in_time(scope, receive)
        if path == OPEN_PATH:
            token = body["token"] if status == 200 else ""
            page = (_PAGE / "window.html").read_bytes().replace(_TOKEN_MARK, token.encode())
            await Response(page, status, headers=_HEADERS, media_type="text/html")(scope, receive, send)
        else:
            await JSONResponse(body, status, headers=_HEADERS)(scope, receive, send)

    def _file(self, scope) -> Response:
        name = scope["path"]
        if [value for key, value in scope["headers"] if key == b"host"] != [self.authority.encode()] or (
                scope["method"] != "GET" or scope.get("query_string")):
            return JSONResponse({"state": "denied"}, 403, headers=_HEADERS)
        return Response((_PAGE / name.rpartition("/")[2]).read_bytes(), headers=_HEADERS, media_type=_FILES[name])

    async def _take(self, scope, receive):
        if (_header(scope, b"host") != self.authority or scope.get("query_string") or scope["method"] != "POST"
                or _header(scope, b"authorization") is not None):
            raise AccessDenied("key_window_denied")
        return await (self._open if scope["path"] == OPEN_PATH else self._window)(scope, receive)

    async def _open(self, scope, receive):
        """The website's own page opens a tab with a form. A frame can't, nor a program: a browser says of both what they are.

        Cookies are left alone, unread: a browser sends those of any other web app on this computer along with the form."""
        if (_header(scope, b"origin") != self.config.issuer or _header(scope, b"sec-fetch-mode") not in (None, "navigate")
                or _header(scope, b"sec-fetch-dest") not in (None, "document")
                or _header(scope, b"content-type") != "application/x-www-form-urlencoded"):
            raise AccessDenied("key_window_denied")
        whose = await self._whose(scope)
        name, _, value = (await _body(receive, 64) or b"").decode("ascii", "replace").partition("=")
        token = await self._blocking(self.windows.open, value, whose) if name == "pass" else None
        if token is None:
            raise AccessDenied("key_window_denied")
        return {"token": token}, 200

    async def _window(self, scope, receive):
        token = _header(scope, b"x-key-window") or ""
        if (_header(scope, b"origin") != "https://" + self.authority or _header(scope, b"cookie") is not None
                or not _is_json(scope)):
            raise AccessDenied("key_window_denied")
        try:
            window = await self._blocking(self.windows.of, token, await self._whose(scope))
        except AccessDenied:  # the page hears that it has ended, so it does
            await self._blocking(self.windows.end, token)
            raise
        if window is None:
            raise AccessDenied("key_window_denied")
        raw = await _body(receive, MOST_BYTES)
        if raw is None:
            return {"state": "too_long", "most": MOST_BYTES}, 200
        asked = _read(raw)
        step = asked.pop("step", None)
        if step == "end" and not asked:
            await self._blocking(self.windows.end, token)
            return {"state": "ended"}, 200
        if step == "state" and asked.keys() == {"seen"} and type(asked["seen"]) is int:
            return await self._told(window, asked["seen"]), 200
        if type(step) is not str or step not in _STEPS or not _fits(asked, _STEPS[step]):
            raise InvalidRequest
        if not await self._blocking(self.windows.ask, window, step, asked):
            return {"state": "busy"}, 200
        return await self._told(window), 200

    async def _told(self, window: _Window, seen: int | None = None) -> dict:
        """The state of the window's process, with a number for it: the next one after ``seen``, or that one after a while."""
        if window.process is None:
            raise InvalidRequest
        until = min(time.monotonic() + WAIT_SECONDS, _DEADLINE.get() - 1)
        at, state = window.process.told()
        while at == seen and time.monotonic() < until:
            await asyncio.sleep(0.1)
            at, state = window.process.told()
        return {**state, "at": at}


def _is_json(scope) -> bool:
    return (_header(scope, b"content-type") or "").split(";", 1)[0].lower() == "application/json"


def _is_row(fleet: Any, bot: Any, key: Any) -> bool:
    return (isinstance(fleet, str) and bool(_A_TEAM.fullmatch(fleet))
            and (bot is None or isinstance(bot, str) and bool(_A_TEAM.fullmatch(bot)))
            and (key is None or isinstance(key, str) and bool(_A_KEY.fullmatch(key))))


def _fits(given: dict, takes: dict) -> bool:
    """Whether a step is given what it takes, and nothing else."""
    if given.keys() != takes.keys() or not all(
            isinstance(given[name], kind) and not isinstance(given[name], bool) for name, kind in takes.items()):
        return False
    return all(isinstance(one, str) for one in (*given.get("values", {}).values(), *given.get("shown", ())))


async def _body(receive, most: int) -> bytes | None:
    """The whole body, or None for one of more than ``most``, of which nothing is looked at."""
    async def read() -> bytes | None:
        raw, is_too_long = bytearray(), False
        while True:
            message = await receive()
            if message["type"] != "http.request":
                raise InvalidRequest
            is_too_long |= len(raw) + len(message.get("body", b"")) > most
            if not is_too_long:
                raw.extend(message.get("body", b""))
            if not message.get("more_body", False):
                return None if is_too_long else bytes(raw)
    return await asyncio.wait_for(read(), 10)


def _read(raw: bytes) -> dict:
    try:
        asked = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        raise InvalidRequest from None
    if type(asked) is not dict:
        raise InvalidRequest
    return asked
