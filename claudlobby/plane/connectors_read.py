"""One team's connectors and keys as they are now: the ``connectors`` read of the front end.

What makes that list (``key_listing.read_listing``) reads the files that have the keys in them, and while it looks at the
running bots it holds every variable of each one. The service that answers the read runs for months and is the one the
website talks to, so it never makes the list itself. For each read it starts the installation's own
``connector keys list`` in its form for a screen, as a process of its own that ends with its answer, and passes on what
that printed. The form has no value and no part of one (``commands/connector_keys_read._screen``), so none reaches this
process.

A process that can't be started, that fails, that takes longer than ``SECONDS`` or that prints anything but such a list
leaves the read with nothing to say: None, which the read answers as "can't tell". That is never an empty list, which is
a team without connectors.

One list is made at a time, whoever asks. Each takes a process with some 50 MB, and while one runs the computer can't
begin certain updates. So a page that asks over and over costs no more than one of them.
"""

from __future__ import annotations

from contextlib import suppress
import json
import os
import selectors
import signal
import subprocess
import threading
import time

#: How long the list may take, inside a read's 15 seconds, with the wait for its turn. Its questions to the bots' sessions
#: take 6 seconds at most (``commands/connector_keys_read._LOOK_FOR_A_SCREEN``, and a quarter of it twice), so none is
#: begun with less than 8 left: it would be ended in the middle of one.
SECONDS, _LEAST = 12, 8
#: The one list that is made now, and how many reads may be here in all. The others wait for their turn. One more is
#: told at once that it can't be told, since each holds one of the few places that all of the service's reads share.
_TURN = threading.Lock()
_HERE = threading.BoundedSemaphore(3)
#: More than a list can come to. A process that prints more has printed something else.
_MOST_BYTES = 2 * 1024 * 1024
#: The parts of the list, each with the kind of its value.
_PARTS = {"fleet": str, "services": list, "other_keys": list, "github": dict, "sign_ins": list, "could_add": list,
          "cannot_tell": list}


def asked_team(conn, root, package, fleet) -> str:
    """The team that the read is asked about, which has to be one: named, on this computer's records, and one of this
    installation's own, by the rule of ``keys`` (``problems_read.own_teams``). Raises ``view.UnknownFleet`` for any
    other, before anything is started for it."""
    from .owner_key_window import _A_TEAM
    from .problems_read import own_teams
    from .view import UnknownFleet, _fleet_scope

    if not isinstance(fleet, str) or fleet == "all" or not _A_TEAM.fullmatch(fleet):
        raise UnknownFleet("name one team of this computer to read its connectors")
    _fleet_scope(conn, fleet)
    own_teams(root, package, fleet)
    return fleet


def _command(root, package, fleet: str) -> list[str]:
    """The installation's own CLI for this list, as ``team_running`` starts it for a team's start: at the path the
    installation has for it, with the Python its launcher names. Without a recorded installation it is the CLI beside
    this interpreter. Never one that is looked up on PATH."""
    asks = ["--root", str(root), "--fleet", fleet, "connector", "keys", "list", "--json", "--for-screen"]
    installation = package.installation
    if installation is None:
        from ..standalone.resources import selected_cli

        return [str(selected_cli()), *asks]
    from ..standalone.installation import _entry_python

    python, _ = _entry_python(installation)
    return [str(python), "-I", "-S", "-B", str(installation.cli), *asks]


def read_connectors(root, package, fleet: str) -> dict | None:
    """The list for ``fleet``, which ``asked_team`` has let through, as its own process printed it. None when that can't
    be told. Nothing that the process says beside the list is kept or passed on: a refusal's words can hold a path."""
    until = time.monotonic() + SECONDS
    if not _HERE.acquire(blocking=False):
        return None
    try:
        if not _TURN.acquire(timeout=max(0, SECONDS - _LEAST)):
            return None
        try:
            said = _printed(root, package, fleet, until)
        finally:
            _TURN.release()
    finally:
        _HERE.release()
    return None if said is None else _the_list(said, fleet)


def _printed(root, package, fleet: str, until: float) -> bytes | None:
    """What the command printed, when it ended well before ``until``. Its errors go nowhere."""
    try:
        process = subprocess.Popen(_command(root, package, fleet), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, cwd="/", start_new_session=True, close_fds=True)
    except (OSError, RuntimeError, ValueError):  # no CLI there, or one that can't be started
        return None
    with process:
        said = _read(process.stdout, until)
        if said is not None:
            with suppress(subprocess.TimeoutExpired):
                return said if process.wait(timeout=max(0.1, until - time.monotonic())) == 0 else None
        _end(process)
    return None


def _read(pipe, until: float) -> bytes | None:
    """All that comes through ``pipe``. None when it goes on after ``until``, when it is more than a list can be, or when
    this service can't read it, as without a descriptor left."""
    said = bytearray()
    with suppress(OSError), selectors.DefaultSelector() as ready:
        ready.register(pipe, selectors.EVENT_READ)
        while len(said) <= _MOST_BYTES:
            if not ready.select(max(0, until - time.monotonic())):
                return None
            part = os.read(pipe.fileno(), 65536)
            if not part:
                return bytes(said)
            said += part
    return None


def _end(process) -> None:
    """End the command: first as Ctrl-C at a terminal does, and a second later its own group goes, whatever is left of
    it. What it asks a bot's session runs in a session of its own, which neither reaches. The command ends each of those by
    its limit, and had the time for all of them (``_LEAST``); only where it was too slow to begin with can one be left.
    Nobody has asked yet how the command ended, so until then the number is still its own."""
    with suppress(OSError):
        os.kill(process.pid, signal.SIGINT)
    _read(process.stdout, time.monotonic() + 1)
    with suppress(OSError):
        os.killpg(process.pid, signal.SIGKILL)


def _the_list(said: bytes, fleet: str) -> dict | None:
    """The list in what the command printed, when that is the answer of a list that went well, for this team, with each
    part of the kind it has. None for anything else."""
    try:
        answer = json.loads(said)
        went_well = answer["ok"] is True and answer["command"] == "connector.keys.list"
        found = answer["data"]
    except (ValueError, KeyError, TypeError, RecursionError):  # no JSON, or no answer of a command
        return None
    if not (went_well and isinstance(found, dict) and found.keys() == _PARTS.keys()
            and all(type(found[part]) is kind for part, kind in _PARTS.items()) and found["fleet"] == fleet
            and all(isinstance(one, dict) for part, kind in _PARTS.items() if kind is list for one in found[part])):
        return None
    return found
