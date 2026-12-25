"""Send a message once its recipient is free, or tell its sender why it did not go in (#3578).

The command writes the copy (waiting_messages) and tries by itself when nothing waits before it and the bot is free. After
that the framework goes on: while a team has copies, keepalive's every-minute job starts ``watch``, which looks once a
second for just under a minute. Nothing is typed unless the bot's own marks and two looks at its screen say that it is
free, and the send looks once more under the lock of the bot's screen.

What the request has on record decides everything, so a process that is killed at any point changes nothing: an attempt
recorded as failed typed nothing and the message goes on waiting; after any other attempt it is never typed again.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import sys
import time

from . import planned_restart, stop_record, stop_request, waiting_messages
from .command_result import CommandFailure

#: keepalive looks at every bot once a minute. After this long without a look, nothing would deliver a waiting message.
_WATCHED_S = 600
#: A bot that is between turns, but whose screen is no place for a message, is looked at again after this.
_LOOK_AGAIN_S = 5
#: Something else goes first, or no turn can run: a usage limit, a prompt after a restart, the bot's own compaction.
_FIRST = (".interrupted", ".compact-request", ".compact-sent")


def _changed(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return None


def _between_turns(root: Path, bot_dir: Path, destination, now: float) -> bool:
    """Do the bot's marks leave room for a message? Files only, no look at its screen."""
    from .claude_signin import signed_out
    from .team_add import LIMIT_FRESH_S
    from .turn_marks import still_starting

    data = bot_dir / "data"
    opened, idle, limit = (_changed(data / name) for name in (".turn-open", ".idle", ".limit"))
    if opened is not None and (idle is None or idle <= opened):  # a turn ended by Escape leaves its mark
        return False
    return not (limit is not None and now - limit <= LIMIT_FRESH_S or any((data / name).exists() for name in _FIRST)
                or signed_out(bot_dir) or stop_request.on_record(root, bot_dir)
                or planned_restart.active(bot_dir, root, now=now)
                or still_starting(root, destination.socket, destination.session))


def _at_rest(package, destination) -> bool:
    from .message_transport import at_rest
    return at_rest(package, destination)


def _cannot_wait(route, now: float) -> str | None:
    """Why the framework could not deliver this message later, in words for its sender."""
    from .message_operations import _load_capture_config, capture_mode

    root, bot = route.selected.paths.root, planned_restart.bot_of(route.peer.alias)
    bot_dir = route.peer_context.paths.bot_runtime(bot)
    if capture_mode(_load_capture_config(root), route.selected.fleet.name) != "full":
        return "this team keeps no message texts, so nothing can keep this one"
    if stop_record.read_stop(bot_dir) is not None:
        return f"{bot} is stopped"
    watched = _changed(bot_dir / "data/.observed")
    if (watched is None or now - watched > _WATCHED_S) and planned_restart.active(bot_dir, root, now=now) is None:
        return f"keepalive does not look at {bot}, so nothing would deliver it later"
    return None


@contextmanager
def _alone(path: Path):
    """Hold this lock file, or say False when another process does. A process that dies lets go of it."""
    handle = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(handle)


def _may_be_in(root: Path, item: dict) -> bool:
    """Was this message ever typed, or can nobody tell? Only an attempt recorded as failed typed nothing."""
    from .request_queries import read_request

    request = read_request(root, item["fleet_uid"], item["request_id"])
    if request.message_id != item["message_id"]:
        raise ValueError("a waiting message differs from its request")
    return any(one.transport is None or one.transport.status != "failed" for one in request.transmissions)


def _deliver(route, item: dict, *, ended: str | None = None):
    """One attempt through the ordinary send. ``ended`` types nothing and is the failed attempt's reason."""
    from .application_messages import deliver_bound_message
    from .message_payload import MessageBody
    from .message_transport import TransportOutcome

    return deliver_bound_message(
        route, body=MessageBody.from_input(item["body"]), request_id=item["request_id"], kind=item["kind"],
        parent_message_id=item["parent_message_id"], retry_uncertain=True, require_durable_request=True, waiting=True,
        transport=None if ended is None else lambda *_a, **_k: TransportOutcome("failed", reason=ended))


def _free_twice(root: Path, package, bot_dir: Path, destination, now, sleep) -> bool:
    for look in (1, 2):
        if not (_between_turns(root, bot_dir, destination, now()) and _at_rest(package, destination)):
            return False
        if look == 1:
            sleep(1)
    return True


def send_when_free(route, *, body, request_id: str, kind: str, minutes: int, parent_message_id: str | None = None,
                   now=time.time, sleep=time.sleep):
    """The command's part, for a bot's message: keep it, put it in now when the recipient is free, else answer that it
    waits. The same request again answers for the message as it stands and sends nothing."""
    from .application_messages import deliver_bound_message, waits_answer
    from .request_queries import RequestNotFoundError, read_request
    from .request_receipts import ReceiptBusy

    package, root = route.selected.paths.package, route.selected.paths.root
    team, bot = route.peer_context.fleet.name, planned_restart.bot_of(route.peer.alias)
    kind = "answer" if parent_message_id is not None else kind
    try:
        read_request(root, route.selected_fleet_uid, request_id)
    except RequestNotFoundError:
        if why := _cannot_wait(route, now()):
            raise CommandFailure("conflict", f"the message cannot wait: {why}. Nothing was recorded or sent",
                                 hint="Send it without --when-idle.", release_id=route.release_id) from None
    new = []

    def keep(message_id):
        record = planned_restart.message_copy(route, request_id=request_id, message_id=message_id, kind=kind,
                                              parent_message_id=parent_message_id, body=body.text)
        new.append(waiting_messages.keep(root, record, team=team, bot=bot, minutes=minutes, now=now()))

    answer = deliver_bound_message(route, body=body, request_id=request_id, kind=kind,
                                   parent_message_id=parent_message_id, require_durable_request=True, keep=keep)
    if not new or waiting_messages.waiting(root, team).get(bot, new)[0] != new[0]:
        return answer
    path = new[0]
    with _alone(path.parent / ".try") as mine:
        if mine and path.exists() and _free_twice(root, package, route.peer_context.paths.bot_runtime(bot),
                                                  route.peer_destination, now, sleep):
            item = waiting_messages.read(path)
            try:
                answer = _deliver(route, item)
            except (CommandFailure, ReceiptBusy):
                if _may_be_in(root, item):
                    path.unlink(missing_ok=True)
                    raise  # this answer tells the sender
            else:
                path.unlink(missing_ok=True)
                return answer
    return waits_answer(route, answer.data)


def _tell(selected, item: dict, text: str) -> None:
    """One short message from the framework to the bot that sent a waiting message."""
    from .active_config import resolve_active_context
    from .system_notice import deliver

    context = resolve_active_context(root=selected.paths.root, fleet=item["sender_fleet"], package=selected.paths.package)
    print("waiting-messages: notice to " + deliver(context, item["sender_bot"], text, source="waiting-messages"),
          file=sys.stderr, flush=True)


def _take(selected, path: Path, item: dict, ended: str | None) -> str:
    """Deliver this copy's message, or end it, and forget the copy unless it goes on waiting."""
    from .message_queries import receipt
    from .operation_context import bind_task_context

    root, package, to = selected.paths.root, selected.paths.package, item["recipient"].removeprefix("bot:")
    route = None
    if not _may_be_in(root, item):
        try:
            route = planned_restart.route_again(root, package, item)
            _deliver(route, item, ended=ended)
        except CommandFailure:
            pass  # its request says what came of it
        except Exception:
            if ended is None or route is not None:
                raise
            # The way to it is gone, with the bot or its team, so no attempt can be recorded. It ends all the same.
        if not _may_be_in(root, item):
            if ended is None:
                return "waits"
            _tell(selected, item, f"Your message {item['message_id']} to {to} did not go in: {ended}. Nothing was typed, "
                                  "and it is not tried again.")
            path.unlink(missing_ok=True)
            return "ended"
    route = route or planned_restart.route_again(root, package, item)
    seen = receipt(bind_task_context(route.selected, origin=route.origin), item["message_id"], destination=route.peer.alias)
    if seen.integrity_verdict != "delivered":
        _tell(selected, item, f"Your message {item['message_id']} to {to} was typed, but nothing shows yet that it "
                              "arrived. It is not typed again. Read its receipt before you send anything twice: claudlobby "
                              f"--json message receipt {item['message_id']} --destination {to}")
    path.unlink(missing_ok=True)
    return "in" if seen.integrity_verdict == "delivered" else "unclear"


def _copies(root: Path, team: str, items: dict) -> dict[str, list[Path]]:
    """The copies that wait, by bot, each read once into ``items``. One that cannot be read stays where it is and stops
    no other: the log names it."""
    found = {}
    for bot, paths in waiting_messages.waiting(root, team).items():
        for path in paths:
            if path not in items:
                try:
                    items[path] = waiting_messages.read(path)
                except (OSError, ValueError) as exc:
                    items[path] = None
                    print(f"waiting-messages: {path}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        if whole := [path for path in paths if items[path] is not None]:
            found[bot] = whole
    return found


def watch(selected, admission, *, seconds: float = 55, now=time.time, clock=time.monotonic, sleep=time.sleep) -> list[str]:
    """Look once a second at the bots of this team for which something waits. Ends when nothing waits any more, or after
    ``seconds``: the next minute's look goes on. ``admission`` is the runtime admission that each effect is made under."""
    from .message_context import _transport

    root, team, package = selected.paths.root, selected.fleet.name, selected.paths.package
    items, free, again, said = {}, set(), {}, []
    end = clock() + seconds
    if not waiting_messages.waiting(root, team):
        return said
    with _alone(root / waiting_messages.FOLDER / team / ".watch") as mine:
        while mine and (copies := _copies(root, team, items)):
            for bot, paths in copies.items():
                try:
                    bot_dir = selected.paths.bot_runtime(bot)
                    stopped = stop_record.read_stop(bot_dir) is not None
                    ended = {path: f"{bot} was stopped" if stopped else f"its time was up and {bot} was not free before"
                             for path in paths if stopped or now() >= items[path]["until"]}
                    todo = list(ended)
                    if not todo and clock() >= again.get(bot, 0):
                        destination = _transport(selected, bot)
                        if not _between_turns(root, bot_dir, destination, now()):
                            free.discard(bot)
                        elif not _at_rest(package, destination):
                            free.discard(bot)
                            again[bot] = clock() + _LOOK_AGAIN_S
                        elif bot in free:  # the second look in a row that finds it free
                            free.discard(bot)
                            todo = paths[:1]
                        else:
                            free.add(bot)
                    for path in todo:
                        with _alone(path.parent / ".try") as ours:
                            if ours and path.exists():
                                with admission():
                                    what = _take(selected, path, items[path], ended.get(path))
                                said.append(f"{items[path]['message_id']} to {bot}: {what}")
                                if what == "waits":  # each attempt goes on record: the next one is the next minute's
                                    again[bot] = end
                except Exception as exc:  # one bot never stops the others, and this one is looked at again
                    print(f"waiting-messages: {bot}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                    again[bot] = clock() + _LOOK_AGAIN_S
            if clock() >= end:
                break
            sleep(1)
    return said
