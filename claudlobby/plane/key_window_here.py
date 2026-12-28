"""The key window on this computer's own screen (#3404), for the key command: the page and the process of the owner service's
window (``key_page``, ``key_process``), at an address that nothing outside this computer reaches.

    with served(process) as window:
        window.address    http://127.0.0.1:PORT/key/open, which holds no secret: the process list shows what opens it
        window.code       ten letters for the terminal alone. The page asks for them

The code opens one window, once. Who has it reads the terminal of the person who ran the command, and that is all the door
goes by. Every account of this computer can reach the address, and so can every website that is open in its browser. So a
request has to name exactly this address as its host, and all but the page itself come from it, as JSON: a browser sends that
for another website only after a question that nothing here answers. There is no limit on tries, which would be a way to lock
the person out: a thousand of them a second for an hour find the code once in eleven million times.
"""

from __future__ import annotations

from contextlib import contextmanager
import re
import secrets
import socket
import threading
import time
from typing import Iterator

from starlette.responses import JSONResponse, Response

from . import key_page
from .key_page import FILES, HEADERS, OPEN_PATH, WINDOW_PATH, is_json
from .key_process import KeyProcess
from .owner_access import AccessDenied
from .owner_workspace_http import InvalidRequest, _header

HOST = "127.0.0.1"
#: Without I, L and O, which look like others.
LETTERS, HOW_MANY = "ABCDEFGHJKMNPQRSTUVWXYZ", 10


class NotServed(Exception):
    """The address could not be opened."""


class KeyWindowHere:
    """The one window of ``process``, for whoever types ``code``."""

    def __init__(self, process: KeyProcess, port: int):
        self.process, self.authority = process, f"{HOST}:{port}"
        self.address = f"http://{self.authority}{OPEN_PATH}"
        self.code = "".join(secrets.choice(LETTERS) for _ in range(HOW_MANY))
        #: What the page shows with each request, from the code on.
        self._token: str | None = None
        #: Which state of the process the page has.
        self._has = -1

    @property
    def is_left(self) -> bool:
        """Whether the page ended it: its person pressed for that, or closed it."""
        return self._token == ""

    @property
    def is_up_to_date(self) -> bool:
        """Whether nobody waits for a further state: the page has the last one, or there is none, not any more or not yet."""
        return not self._token or self._has == self.process.told()[0]

    async def __call__(self, scope, receive, send) -> None:
        told: dict = {}
        try:
            response = await self._answer(scope, receive, told)
        except AccessDenied:
            response = JSONResponse({"state": "denied"}, 403, headers=HEADERS)
        except (InvalidRequest, TimeoutError):
            response = JSONResponse({"state": "invalid_request"}, 400, headers=HEADERS)
        await response(scope, receive, send)
        self._has = told.get("at", self._has)

    async def _answer(self, scope, receive, told: dict) -> Response:
        """Cookies are no sign of anything here: a browser sends those of every other program at this address too."""
        path = scope["path"]
        if _header(scope, b"host") != self.authority or scope.get("query_string"):
            raise AccessDenied("key_window_denied")
        if scope["method"] == "GET" and path in FILES:
            return key_page.file(path)
        if scope["method"] == "GET" and path == OPEN_PATH and key_page.opens_a_tab(scope):
            return key_page.page()
        if scope["method"] != "POST" or _header(scope, b"origin") != f"http://{self.authority}" or not is_json(scope):
            raise AccessDenied("key_window_denied")
        if path == OPEN_PATH:
            return JSONResponse(await self._let_in(receive), headers=HEADERS)
        if path != WINDOW_PATH or not _are_equal(_header(scope, b"x-key-window") or "", self._token):
            raise AccessDenied("key_window_denied")
        told |= await key_page.answer(receive, process=lambda: self.process, ask=self._ask, end=self._end)
        return JSONResponse(told, headers=HEADERS)

    async def _let_in(self, receive) -> dict:
        """The window's token for the code, in whichever way that is typed. A second one opens nothing."""
        given = key_page.read(await key_page.body(receive, 1024) or b"")
        if given.keys() != {"code"} or not isinstance(given["code"], str):
            raise InvalidRequest
        if self._token is not None:
            raise AccessDenied("key_window_denied")
        if not _are_equal(re.sub(r"[\s-]", "", given["code"]).upper(), self.code):
            return {"state": "wrong_code"}
        self._token = secrets.token_urlsafe(32)
        return {"state": "open", "token": self._token}

    async def _ask(self, step: str, given: dict) -> bool:
        self.process.ask(step, **given)
        return True

    async def _end(self) -> None:
        self._token = ""  # which nobody has
        self.process.end()


def _are_equal(given: str, its: str | None) -> bool:
    return bool(its) and secrets.compare_digest(given.encode(errors="replace"), its.encode())


@contextmanager
def served(process: KeyProcess) -> Iterator[KeyWindowHere]:
    """The window of ``process``, for as long as this lasts. It has a thread of its own, so that Ctrl-C reaches who waits."""
    import uvicorn

    with socket.socket() as listener:
        try:
            listener.bind((HOST, 0))
        except OSError as exc:
            raise NotServed from exc
        window = KeyWindowHere(process, listener.getsockname()[1])
        # No error of a request goes to the terminal, since its text can hold a value. The page hears that nothing came back.
        server = uvicorn.Server(uvicorn.Config(window, lifespan="off", ws="none", log_config=None, log_level="critical",
                                               access_log=False, proxy_headers=False, server_header=False,
                                               timeout_graceful_shutdown=2))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, name="key-window", daemon=True)
        thread.start()
        while not server.started:
            if not thread.is_alive():
                raise NotServed
            time.sleep(0.01)
        try:
            yield window
        finally:
            server.should_exit = True
            thread.join(5)
