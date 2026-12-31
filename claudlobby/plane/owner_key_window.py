"""The key window's doors in the owner service: the one page that it serves (#3404).

    /api/owner/connected/key-window    the app asks for a pass, over the session it has
    /key/open                          the website's own page sends the pass, in a tab of its own, and that becomes the window
    /key/window                        what the window asks, each time with its token
    /key/return                        GitHub sends the browser back, after a person confirmed a new App there (#3403)
    /key/window.js, /key/window.css    its program and its look, the same for everybody

A pass is for one key of a team or of one bot, or for several that a person pastes. It opens one window, once, within
``PASS_SECONDS``. A window has a token for as long as the owner and the link to the website stay the ones it was opened for.
Of both the service keeps the hash alone, and in its memory alone.

A pass can also be for the window that gives a team its GitHub App, or for the one that links this computer itself to GitHub.
Such a window ends when its page goes to GitHub, and its process with it, so that nobody waits for a person who is there. The
page takes along what opens the next one: once, for the same owner, within ``AWAY_SECONDS``.

What a person types goes on to a ``KeyProcess``, one for each row, and is not kept here. Every request is admitted anew, and
a refusal says nothing of its reason to who asks. The page and what it may ask are in ``key_page``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any, Callable, NamedTuple

from starlette.responses import JSONResponse

from . import key_page
from .key_page import AWAY_SECONDS, BEGIN, FILES, HEADERS, OPEN_PATH, RETURN_PATH, WINDOW_PATH, is_json
from .key_process import KeyProcess
from .owner_access import AccessDenied
from .owner_connected_http import _token
from .owner_workspace import WorkspaceBinding
from .owner_workspace_http import _DEADLINE, InvalidRequest, WorkspaceBootstrapHTTP, _header, _json

PASS_PATH = "/api/owner/connected/key-window"
#: How long a pass opens a window, and how many processes hold typed keys at once: each takes about 50 MB.
PASS_SECONDS, MOST_PROCESSES = 120, 3
#: What the window itself answers: all but the pass, which is the app's.
PAGE_PATHS = (OPEN_PATH, WINDOW_PATH, RETURN_PATH, *FILES)
_A_TEAM, _A_KEY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}"), re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,199}")


class Row(NamedTuple):
    """What a window is for: ``key``, or several with none, for the team or for ``bot`` alone. Or a ``link``: the team's to
    "github", or that of the "computer" itself, with no team."""

    fleet: str | None = None
    bot: str | None = None
    key: str | None = None
    link: str | None = None


class _Ticket(NamedTuple):
    """What opens one window: a pass, or what a page took along to GitHub, where its person went for ``account``. It is for the
    owner and the link to the website as they were then."""

    row: Row
    whose: WorkspaceBinding
    until: float
    account: str = ""


@dataclass(eq=False)
class _Window:
    row: Row
    #: As its ticket has them.
    whose: WorkspaceBinding
    account: str = ""
    process: KeyProcess | None = None


def _digest(value: str) -> bytes:
    return sha256(value.encode()).digest()


class KeyWindows:
    """The passes, the windows and their processes. ``start`` stands for ``KeyProcess`` and ``now`` for the clock. Each of
    these can wait for a process that starts, so the service's own loop calls none of them but ``stop``."""

    def __init__(self, root: Path, *, start: Callable[..., KeyProcess] = KeyProcess, now: Callable[[], float] = time.monotonic):
        self._root, self._start, self._now, self._lock = root, start, now, threading.Lock()
        self._passes: dict[bytes, _Ticket] = {}
        #: Those of the pages that are at GitHub.
        self._away: dict[bytes, _Ticket] = {}
        self._windows: dict[bytes, _Window] = {}
        #: Also those of windows that ended during a save.
        self._processes: dict[Row, KeyProcess] = {}
        self._is_stopping = False

    def new_pass(self, row: Row, whose: WorkspaceBinding) -> str:
        """A pass for ``row``. It ends the one before."""
        value, now = secrets.token_urlsafe(32), self._now()
        with self._lock:
            self._passes = {key: one for key, one in self._passes.items() if one.row != row and now < one.until}
            self._passes[_digest(value)] = _Ticket(row, whose, now + PASS_SECONDS)
        return value

    def away(self, window: _Window, account: str) -> str:
        """What brings the page of ``window`` back, which goes to GitHub for ``account`` now. It ends none from before: which
        page a person goes on with there is theirs to choose."""
        value, now = secrets.token_urlsafe(32), self._now()
        with self._lock:
            self._refuse_an_ended(window)
            self._away = {key: one for key, one in self._away.items() if now < one.until}
            self._away[_digest(value)] = _Ticket(window.row, window.whose, now + AWAY_SECONDS, account)
        return value

    def open(self, value: str, whose: WorkspaceBinding, *, is_back: bool = False) -> tuple[str, _Window] | None:
        """Spend a pass, or what a page brings back from GitHub. Gives the window that it opens, with its token. That ends the
        one before for the same row."""
        with self._lock:
            ticket = (self._away if is_back else self._passes).pop(_digest(value), None)
            if ticket is None or ticket.whose != whose or self._now() >= ticket.until or self._is_stopping:
                return None
            for key in [key for key, one in self._windows.items() if one.row == ticket.row]:
                self._end(key)
            token, window = secrets.token_urlsafe(32), _Window(ticket.row, whose, ticket.account)
            self._windows[_digest(token)] = window
        return token, window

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
            self._refuse_an_ended(window)
            process = window.process
            if (process is None or not process.is_running) and step in BEGIN[window.row.link]:
                self._processes = {row: one for row, one in self._processes.items() if one.is_running}
                if window.row in self._processes or len(self._processes) >= MOST_PROCESSES:
                    return False
                process = window.process = self._processes[window.row] = self._start(self._root, **window.row._asdict())
        if process is not None:
            process.ask(step, **given)
        return True

    def _refuse_an_ended(self, window: _Window) -> None:
        """Refuse one that ended while this request was on its way."""
        if window not in self._windows.values():
            raise AccessDenied("key_window_denied")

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
            self._passes, self._away, self._windows = {}, {}, {}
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
                or not is_json(scope)):
            raise AccessDenied("key_window_denied")
        whose = await self._whose(scope)
        await self._blocking(self.access.connected().authorize, token, whose.owner.principal,
                             host_uid=whose.owner.host_uid, operational_origin=self.config.operational_origin)
        payload = await asyncio.wait_for(_json(receive, 1024), 5)
        if not _is_row(payload):
            raise InvalidRequest
        row = Row(**payload) if "fleet" in payload else Row(link="computer")
        value = await self._blocking(self.windows.new_pass, row, whose)
        return {"version": 1, "pass": value, "expires_in": PASS_SECONDS}, 200


class KeyWindowHTTP(_KeyDoor):
    """The window: a page, and what it asks."""

    async def __call__(self, scope, receive, send):
        path = scope["path"]
        if path in FILES:
            is_asked = ([value for key, value in scope["headers"] if key == b"host"] == [self.authority.encode()]
                        and scope["method"] == "GET" and not scope.get("query_string"))
            response = key_page.file(path) if is_asked else JSONResponse({"state": "denied"}, 403, headers=HEADERS)
        else:
            body, status = await self._in_time(scope, receive)
            response = (JSONResponse(body, status, headers=HEADERS) if path == WINDOW_PATH
                        else key_page.page(**body) if status == 200 else key_page.page(status=status))
        await response(scope, receive, send)

    async def _take(self, scope, receive):
        is_back = scope["path"] == RETURN_PATH
        if (_header(scope, b"host") != self.authority or scope["method"] != ("GET" if is_back else "POST")
                or bool(scope.get("query_string")) is not is_back or _header(scope, b"authorization") is not None):
            raise AccessDenied("key_window_denied")
        return await (self._back(scope) if is_back else
                      (self._open if scope["path"] == OPEN_PATH else self._window)(scope, receive))

    async def _open(self, scope, receive):
        """The website's own page opens a tab with a form.

        Cookies are left alone, unread: a browser sends those of any other web app on this computer along with the form."""
        if (_header(scope, b"origin") != self.config.issuer or not key_page.opens_a_tab(scope)
                or _header(scope, b"content-type") != "application/x-www-form-urlencoded"):
            raise AccessDenied("key_window_denied")
        whose = await self._whose(scope)
        name, _, value = (await key_page.body(receive, 64) or b"").decode("ascii", "replace").partition("=")
        return self._opened(await self._blocking(self.windows.open, value, whose) if name == "pass" else None)

    async def _back(self, scope):
        """GitHub sends the browser back to a page that begins anew. The code beside what it brings is the page's to use."""
        if not key_page.opens_a_tab(scope):
            raise AccessDenied("key_window_denied")
        whose = await self._whose(scope)
        return self._opened(await self._blocking(partial(self.windows.open, is_back=True), key_page.brought_back(scope), whose))

    def _opened(self, opened):
        """What the page of a window is told, or a refusal where there is none."""
        if opened is None:
            raise AccessDenied("key_window_denied")
        token, window = opened
        return {"token": token, "link": window.row.link, "account": window.account}, 200

    async def _window(self, scope, receive):
        token = _header(scope, b"x-key-window") or ""
        if (_header(scope, b"origin") != "https://" + self.authority or _header(scope, b"cookie") is not None
                or not is_json(scope)):
            raise AccessDenied("key_window_denied")
        try:
            window = await self._blocking(self.windows.of, token, await self._whose(scope))
        except AccessDenied:  # the page hears that it has ended, so it does
            await self._blocking(self.windows.end, token)
            raise
        if window is None:
            raise AccessDenied("key_window_denied")
        return await key_page.answer(
            receive, link=window.row.link, process=lambda: window.process,
            ask=partial(self._blocking, self.windows.ask, window), end=partial(self._blocking, self.windows.end, token),
            away=partial(self._blocking, self.windows.away, window), until=_DEADLINE.get() - 1), 200


def _is_row(asked: dict[str, Any]) -> bool:
    """Whether that is what a window can be for: a key or several, the team's link to GitHub, or the computer's own."""
    def is_called(name: str, form: re.Pattern) -> bool:
        return isinstance(asked[name], str) and bool(form.fullmatch(asked[name]))

    if "link" in asked:
        return asked["link"] == "github" and (asked.keys() == {"link"} or asked.keys() == {"fleet", "link"}
                                              and is_called("fleet", _A_TEAM))
    return (asked.keys() == {"fleet", "bot", "key"} and is_called("fleet", _A_TEAM)
            and (asked["bot"] is None or is_called("bot", _A_TEAM)) and (asked["key"] is None or is_called("key", _A_KEY)))
