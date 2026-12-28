"""The key window's page and what it may ask, the same for both of its doors (#3404): the owner service's, for a browser in the
person's own Tailscale (``owner_key_window``), and the key command's, on the computer's own screen (``key_window_here``).

A door settles who may. Then ``answer`` takes one request of the page: a step for the ``KeyProcess`` that has the typed keys,
or a look at how far that is.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from typing import Any, Awaitable, Callable

from starlette.responses import Response

from ..stdio_json import unique_object
from .key_process import KeyProcess
from .owner_workspace_http import InvalidRequest, _header

OPEN_PATH, WINDOW_PATH = "/key/open", "/key/window"
FILES = {"/key/window.js": "text/javascript", "/key/window.css": "text/css"}
#: The largest request of a window. A longer one is refused whole, never read in part.
MOST_BYTES = 512 * 1024
#: How long a request for the state waits for a new one.
WAIT_SECONDS = 4
HEADERS = {
    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
    "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin"}
#: The steps of ``KeyWindow``, what each is given, and which of them can begin with nothing typed before.
STEPS = {"open": {}, "enter": {"values": dict, "shown": list}, "paste": {"text": str}, "check": {"number": int},
         "choose": {"number": int, "option": (int, type(None))}, "save": {"number": int}}
BEGIN = frozenset({"open", "enter", "paste"})
_FOLDER = Path(__file__).with_name("key_window")
#: Where the page has its token, and what it is told in its place that it has none.
_TOKEN_MARK = b"@TOKEN@"


def page(token: str = "", status: int = 200) -> Response:
    """The page itself. Without a token it says that it opens nothing, or asks for the code on the computer's own screen."""
    return Response((_FOLDER / "window.html").read_bytes().replace(_TOKEN_MARK, token.encode()), status, headers=HEADERS,
                    media_type="text/html")


def file(path: str) -> Response:
    """One of ``FILES``."""
    return Response((_FOLDER / path.rpartition("/")[2]).read_bytes(), headers=HEADERS, media_type=FILES[path])


def opens_a_tab(scope) -> bool:
    """Whether a browser asks for a page of its own. A frame and a program can't, and a browser says of both what they are."""
    return (_header(scope, b"sec-fetch-mode") in (None, "navigate") and _header(scope, b"sec-fetch-dest") in (None, "document"))


def is_json(scope) -> bool:
    return (_header(scope, b"content-type") or "").split(";", 1)[0].lower() == "application/json"


async def answer(receive, *, process: Callable[[], KeyProcess | None], ask: Callable[[str, dict], Awaitable[bool]],
                 end: Callable[[], Awaitable[None]], until: float = float("inf")) -> dict:
    """What the page is told for one request. ``process`` is the window's own, once there is one. ``ask`` has it take a step,
    and says whether there was room for it. ``until`` is when the request has to be through."""
    raw = await body(receive, MOST_BYTES)
    if raw is None:
        return {"state": "too_long", "most": MOST_BYTES}
    asked = read(raw)
    step = asked.pop("step", None)
    if step == "end" and not asked:
        await end()
        return {"state": "ended"}
    if step == "state" and asked.keys() == {"seen"} and type(asked["seen"]) is int:
        return await _told(process(), until, asked["seen"])
    if type(step) is not str or step not in STEPS or not _fits(asked, STEPS[step]):
        raise InvalidRequest
    if not await ask(step, asked):
        return {"state": "busy"}
    return await _told(process(), until)


async def _told(process: KeyProcess | None, until: float, seen: int | None = None) -> dict:
    """The state of the window's process, with a number for it: the next one after ``seen``, or that one after a while."""
    if process is None:
        raise InvalidRequest
    until = min(until, time.monotonic() + WAIT_SECONDS)
    at, state = process.told()
    while at == seen and time.monotonic() < until:
        await asyncio.sleep(0.1)
        at, state = process.told()
    return {**state, "at": at}


def _fits(given: dict, takes: dict) -> bool:
    """Whether a step is given what it takes, and nothing else."""
    if given.keys() != takes.keys() or not all(
            isinstance(given[name], kind) and not isinstance(given[name], bool) for name, kind in takes.items()):
        return False
    return all(isinstance(one, str) for one in (*given.get("values", {}).values(), *given.get("shown", ())))


async def body(receive, most: int) -> bytes | None:
    """The whole body, or None for one of more than ``most``, of which nothing is looked at."""
    async def whole() -> bytes | None:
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
    return await asyncio.wait_for(whole(), 10)


def read(raw: bytes) -> dict[str, Any]:
    try:
        asked = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        raise InvalidRequest from None
    if type(asked) is not dict:
        raise InvalidRequest
    return asked
