"""Send a message, or an assignment's instructions, once the recipient is free, or tell the sender why not (#3578).

A bot's ordinary message that the recipient's input box refused waits here too (``keep_refused``, #2842). It goes in as
soon as the box takes it, also while a turn runs, and before those that wait for a free bot.

The command writes the copy (waiting_messages) and tries by itself when nothing waits before it and the bot is free. After
that the framework goes on: while a team has copies, keepalive's every-minute job starts ``watch``, which looks once a
second for just under a minute. For a free bot nothing is typed unless its own marks and two looks at its screen say that
it is free. The send itself looks once more under the lock of the bot's screen.

What the request has on record decides everything, so a process that is killed at any point changes nothing: an attempt
recorded as failed typed nothing and the message goes on waiting; after any other attempt it is never typed again.

Instructions wait only while they are the newest for an assignment that is still their worker's, and until its deadline:
the look asks for that once a minute, and the delivery again right before it types (assignment_delivery.no_longer_wanted).

A message that ends without being in for certain leaves a notice for its sender in place of its text. The notice is typed
once the sender's session takes it, and is tried once a minute for a day.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import fcntl
import os
from pathlib import Path
import sys
import time

from . import planned_restart, stop_record, stop_request, waiting_messages
from .command_result import CommandFailure
from .stop_record import replace_json
from .task_defaults import WHEN_IDLE_MINUTES, WHEN_IDLE_MOST_MINUTES

#: keepalive looks at every bot once a minute. After this long without a look, nothing would deliver a waiting message.
_WATCHED_S = 600
#: A bot that is between turns, but whose screen is no place for a message, is looked at again after this.
_LOOK_AGAIN_S = 5
#: A copy with no record, or a file written halfway, may belong to a process that is still at it. After this it does not.
_STILL_AT_IT_S = 60
#: A sender whose session takes no notice (its box holds text, its screen cannot be read, it is down) is tried for this long.
_TELL_S = 24 * 3600
#: Something else goes first, or no turn can run: a usage limit, a prompt after a restart, the bot's own compaction.
_FIRST = (".interrupted", ".compact-request", ".compact-sent")


def _log(text: str) -> None:
    print(f"waiting-messages: {text}", file=sys.stderr, flush=True)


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


def _box_takes_it(root: Path, package, bot_dir: Path, destination, now: float) -> bool:
    """Would an ordinary send go in now? A running turn is no reason to wait. What a send would wait for is asked first,
    since that wait would hold up the other bots."""
    from .message_transport import compaction_lease, place_for_a_message
    from .turn_marks import still_starting

    return not (stop_request.on_record(root, bot_dir) or planned_restart.active(bot_dir, root, now=now)
                or still_starting(root, destination.socket, destination.session)
                or place_for_a_message(package, destination) != "empty"
                or compaction_lease(package, destination) is not None)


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


def _for_the_box(route, *, body, message_id: str | None = None, **message) -> dict | None:
    """The copy of this message that waits for the recipient's input box, or None when the framework would not type it
    later. Then its sender has to know now. ``message`` is planned_restart.message_copy's."""
    now = time.time()
    copy = {**planned_restart.message_copy(route, body=body.text, message_id=message_id, **message), "held_for": "box"}
    if _cannot_wait(route, now) is not None or _over(route.selected.paths.root, copy, since=now, now=now) is not None:
        return None
    return copy


def _keep(route, copy: dict) -> None:
    waiting_messages.keep(route.selected.paths.root, copy, team=route.peer_context.fleet.name,
                          bot=planned_restart.bot_of(route.peer.alias), minutes=WHEN_IDLE_MINUTES)


def behind_its_own(route, **message):
    """What keeps a new message behind an older one of its sender that waits for the same input box, or None when there is
    none. The box may be empty again by now, and "stop" must not go in before "start"."""
    if route.origin is None:
        return None
    team, bot = route.peer_context.fleet.name, planned_restart.bot_of(route.peer.alias)
    sender = route.origin.bot_id, route.origin.fleet.name
    older = any(waiting_messages.named(path).sender == sender and waiting_messages.for_the_box(path)
                for path in waiting_messages.waiting(route.selected.paths.root, team).get(bot, ()))
    if not older or (copy := _for_the_box(route, **message)) is None:
        return None
    return lambda message_id: _keep(route, {**copy, "message_id": message_id})


def keep_refused(route, reason: str | None, **message) -> bool:
    """The recipient's input box refused this message, and nothing of it was typed. Keep it until the box takes it. False
    when it cannot wait: no bot sent it, what refused it does not pass by itself, or it would not go in later. Then its
    sender has to know now."""
    from .message_transport import PASSING

    if reason not in PASSING or route.origin is None or route.origin.bot_id is None:
        return False
    try:
        if (copy := _for_the_box(route, **message)) is None:
            return False
        _keep(route, copy)
    except (OSError, ValueError) as exc:
        _log(f"{message['message_id']}: no copy of it could be kept: {type(exc).__name__}: {exc}")
        return False
    return True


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


def _send(route, *, assignment_id: str | None, kind: str, parent_message_id: str | None, **options):
    """A message goes through the ordinary send, the instructions of an assignment through its delivery."""
    from .application_messages import deliver_bound_assignment, deliver_bound_message
    from .operation_context import bind_task_context

    if assignment_id is None:
        return deliver_bound_message(route, kind=kind, parent_message_id=parent_message_id, require_durable_request=True,
                                     **options)
    return deliver_bound_assignment(bind_task_context(route.selected, origin=route.origin), route,
                                    assignment_id=assignment_id, **options)


def _deliver(route, item: dict, *, ended: str | None = None):
    """One attempt. ``ended`` types nothing and is the failed attempt's reason."""
    from .message_payload import MessageBody

    return _send(route, assignment_id=item.get("assignment_id"), body=MessageBody.from_input(item["body"]),
                 request_id=item["request_id"], kind=item["kind"], parent_message_id=item["parent_message_id"],
                 retry_uncertain=True, waiting=item.get("held_for", "idle"), ended=ended,
                 **({} if item.get("notes") is None else {"notes": item["notes"]}))


def _over(root: Path, item: dict, *, since: float, now: float) -> str | None:
    """Why the instructions in this copy, which waits since ``since``, must not go in any more, or None. A read that fails
    ends no wait."""
    from . import assignment_delivery
    from .plane.db import connect_ro, db_file
    from .task_queries import show_assignment

    if "assignment_id" not in item:
        return None
    try:
        with closing(connect_ro(db_file(root))) as conn:
            return assignment_delivery.no_longer_wanted(
                conn, show_assignment(conn, item["assignment_id"], fleet_uid=item["fleet_uid"]), item["message_id"],
                since=since, now=now)
    except Exception as exc:
        _log(f"{item['request_id']}: {type(exc).__name__}: {exc}")
        return None


def _free_twice(root: Path, package, bot_dir: Path, destination, now, sleep) -> bool:
    for look in (1, 2):
        if not (_between_turns(root, bot_dir, destination, now()) and _at_rest(package, destination)):
            return False
        if look == 1:
            sleep(1)
    return True


def send_when_free(route, *, body, request_id: str, minutes: int, kind: str = "chat", parent_message_id: str | None = None,
                   assignment=None, notes: str | None = None, now=time.time, sleep=time.sleep):
    """The command's part, for a bot's message: keep it, put it in now when the recipient is free, else answer that it
    waits. The same request again answers for the message as it stands and sends nothing. When the first run was killed
    before the message was on record, it is the first run. With ``assignment`` the message is its instructions, and
    ``notes`` are assignment_delivery.deliver's."""
    from .application_messages import waits_answer
    from .assignment_delivery import past_deadline
    from .request_queries import RequestNotFoundError, read_request

    package, root = route.selected.paths.package, route.selected.paths.root
    team, bot = route.peer_context.fleet.name, planned_restart.bot_of(route.peer.alias)
    kind = "answer" if parent_message_id is not None else kind
    assignment_id = None if assignment is None else assignment.assignment_id
    try:
        known = read_request(root, route.selected_fleet_uid, request_id).message_id
        # Read again after the look for the copy: the message may have gone in between the two.
        if known and waiting_messages.find(root, known) is None and not read_request(
                root, route.selected_fleet_uid, request_id).transmissions:
            raise CommandFailure("conflict", "this message does not wait any more, and its request names no attempt to type it",
                                 hint=f"Read its receipt: claudlobby --json message receipt {known} --destination {team}/{bot}. "
                                      "If it did not arrive and is still needed, send it under a new request ID.",
                                 release_id=route.release_id)
    except RequestNotFoundError:
        why, hint = _cannot_wait(route, now()), "Send it without --when-idle."
        if why is None and assignment is not None and past_deadline(assignment, now()):
            why = "its assignment's deadline has passed"
            hint = "Move the deadline with claudlobby assignment reschedule, then deliver the instructions."
        if why:
            raise CommandFailure("conflict", f"the message cannot wait: {why}. Nothing was recorded or sent",
                                 hint=hint, release_id=route.release_id) from None
    new = []

    def keep(message_id):
        record = planned_restart.message_copy(route, request_id=request_id, message_id=message_id, kind=kind,
                                              parent_message_id=parent_message_id, body=body.text,
                                              assignment_id=assignment_id, notes=notes)
        new.append(waiting_messages.keep(root, record, team=team, bot=bot, minutes=minutes, now=now()))

    answer = _send(route, assignment_id=assignment_id, body=body, request_id=request_id, kind=kind,
                   parent_message_id=parent_message_id, keep=keep, **({} if notes is None else {"notes": notes}))
    if not new or waiting_messages.waiting(root, team).get(bot, new)[0] != new[0]:
        return answer
    path = new[0]
    with _alone(path.parent / ".try") as mine:
        if mine and path.exists() and _free_twice(root, package, route.peer_context.paths.bot_runtime(bot),
                                                  route.peer_destination, now, sleep):
            item = waiting_messages.read(path)
            # The try is the request's second pass, and only the first one counted the history and searched for notes.
            told = {key: answer.data[key] for key in ("history", "notes") if key in answer.data}
            try:
                answer = _deliver(route, item)
            except Exception as exc:
                if _may_be_in(root, item):
                    path.unlink(missing_ok=True)
                    if isinstance(exc, CommandFailure):
                        exc.data.update(told)
                    raise  # this answer tells the sender
                known = exc.data if isinstance(exc, CommandFailure) else {}
                why = known.get("transport_reason") or known.get("reason") or f"{type(exc).__name__}: {exc}"
                _log(f"{item['message_id']}: the command's own try typed nothing: {why}")
            else:
                path.unlink(missing_ok=True)
                answer.data.update(told)
                return answer
    return waits_answer(route, answer.data)


def _outcome(selected, item: dict, ended: str | None) -> str:
    """Try this message once, or put its end on record. ``in``, ``out`` when nothing was typed, or ``unclear``."""
    from .message_queries import receipt
    from .operation_context import bind_task_context

    root, package, route = selected.paths.root, selected.paths.package, None
    if not _may_be_in(root, item):
        try:
            route = planned_restart.route_again(root, package, item)
            _deliver(route, item, ended=ended)
        except CommandFailure:
            pass  # its request says what came of it
        except Exception as exc:
            if ended is None:
                raise
            # The way to it is gone, or its team keeps no texts any more. It ends all the same, without an attempt on record.
            _log(f"{item['message_id']}: its end is not on record: {type(exc).__name__}: {exc}")
        if not _may_be_in(root, item):
            return "out"
    route = route or planned_restart.route_again(root, package, item)
    seen = receipt(bind_task_context(route.selected, origin=route.origin), item["message_id"], destination=route.peer.alias)
    return "in" if seen.integrity_verdict == "delivered" else "unclear"


def _end(path: Path, what: str, now: float, assignment_id: str | None = None) -> None:
    """This copy's message has ended: its text goes now, and its sender is told as soon as that is possible."""
    name = waiting_messages.named(path)
    if assignment_id is not None:
        what = f"with the instructions of assignment {assignment_id} {what}"
    waiting_messages.end(path, {
        "sender_fleet": name.sender_fleet, "sender_bot": name.sender_bot, "notice_id": None, "until": int(now) + _TELL_S,
        "text": f"Your message {name.message_id} to {path.parent.parent.name}/{path.parent.name} {what}"})


def _see_receipt(path: Path) -> str:
    return (f"Its receipt says whether it arrived: claudlobby --json message receipt {waiting_messages.named(path).message_id} "
            f"--destination {path.parent.parent.name}/{path.parent.name}")


def _take(selected, path: Path, item: dict, ended: str | None, now: float) -> str:
    """Deliver this copy's message, or end it. The copy goes unless its message goes on waiting. With ``ended`` this never
    fails for what the message needs: its record, its route or its team's settings."""
    from .assignment_delivery import PAST_DEADLINE, REPLACED, NoLongerWanted
    from .request_queries import RequestNotFoundError

    try:
        came = _outcome(selected, item, ended)
    except NoLongerWanted as exc:
        return _take(selected, path, item, str(exc), now)
    except RequestNotFoundError:
        if now - waiting_messages.named(path).at < _STILL_AT_IT_S:
            return "waits"
        came, ended = "out", "its command ended before the message was on record"
    except Exception as exc:
        if ended is None:
            raise
        _log(f"{item['message_id']}: {type(exc).__name__}: {exc}")
        came = "unclear"
    if came == "out" and ended is None:
        return "waits"
    if came == "in":
        path.unlink(missing_ok=True)
        return came
    if came == "out" and ended == REPLACED:  # the answer to the newer ones named this message
        path.unlink(missing_ok=True)
        return "ended"
    if came == "out":
        more = (" Move the deadline with claudlobby assignment reschedule and deliver the instructions again, or reassign the "
                "task." if ended == PAST_DEADLINE else "")
        _end(path, f"did not go in: {ended}. Nothing was typed, and it is not tried again.{more}", now, item.get("assignment_id"))
        return "ended"
    _end(path, "may have been typed, but nothing shows yet that it arrived. It is not typed again. " + _see_receipt(path), now,
         item.get("assignment_id"))
    return came


def _tell(selected, notice: Path, now: float) -> None:
    """Try once to tell a sender how its message ended. While its session takes nothing, the notice stays."""
    from .active_config import resolve_active_context
    from .message_context import _transport
    from .message_transport import compaction_lease
    from .system_notice import attempt
    from .turn_marks import still_starting

    try:
        item = waiting_messages.read(notice)
    except ValueError as exc:
        _log(f"{notice}: {type(exc).__name__}: {exc}")
        item = None
    if item is not None and now < item["until"]:
        context = resolve_active_context(root=selected.paths.root, fleet=item["sender_fleet"], package=selected.paths.package)
        # A transport wait can outlast the whole watch. Leave this notice for the next minute
        # so other bots get their second look. Transport still checks again before sending.
        destination = _transport(context, item["sender_bot"])
        if (still_starting(destination.root, destination.socket, destination.session)
                or compaction_lease(selected.paths.package, destination) is not None):
            _log(f"notice to {destination.fleet}/{destination.session} deferred: starting or compacting")
            return
        tried = attempt(context, item["sender_bot"], item["text"], source="waiting-messages", again=item["notice_id"],
                        repeatable=True)
        _log(f"notice to {tried.said}")
        if tried.status == "failed":
            if tried.message_id != item["notice_id"]:
                replace_json(notice.parent, notice.name, {**item, "notice_id": tried.message_id})
            return
    elif item is not None:
        _log(f"notice to {item['sender_bot']}: not typed within a day, and not tried again: {item['text']}")
    notice.unlink(missing_ok=True)


def _each(paths, act) -> None:
    """``act`` on each of these files. One that fails stops no other and is there again in the next minute."""
    for path in paths:
        try:
            act(path)
        except Exception as exc:
            _log(f"{path}: {type(exc).__name__}: {exc}")


def _clear_up(root: Path, team: str, now: float) -> None:
    """What a killed process left: a file written halfway, and the copy of a message whose end is written already."""
    def half(path):
        if (written := _changed(path)) is not None and now - written >= _STILL_AT_IT_S:
            path.unlink(missing_ok=True)

    _each(waiting_messages.halves(root, team), half)
    _each(waiting_messages.notices(root, team), lambda path: path.with_suffix(".json").unlink(missing_ok=True))


def _copies(root: Path, team: str, items: dict, now: float) -> dict[str, list[Path]]:
    """The copies that wait, by bot, each read once into ``items``. One that cannot be read stops no other: the log names
    it, and its message ends, since its text is lost. Where only the reading failed, that is after the longest wait."""
    found = {}
    for bot, paths in waiting_messages.waiting(root, team).items():
        for path in paths:
            if path not in items:
                try:
                    items[path] = waiting_messages.read(path)
                except (OSError, ValueError) as exc:
                    items[path] = None
                    _log(f"{path}: {type(exc).__name__}: {exc}")
                    if isinstance(exc, ValueError) or now - waiting_messages.named(path).at >= WHEN_IDLE_MOST_MINUTES * 60:
                        _each([path], lambda path: _end(path, "is not tried any more: its copy cannot be read. "
                                                        + _see_receipt(path), now))
        if whole := [path for path in paths if items[path] is not None]:
            found[bot] = whole
    return found


def watch(selected, admission, *, seconds: float = 55, now=time.time, clock=time.monotonic, sleep=time.sleep) -> list[str]:
    """Look once a second at the bots of this team for which something waits. Ends when nothing waits any more, or after
    ``seconds``: the next minute's look goes on. ``admission`` is the runtime admission that each effect is made under.
    A sender that is still to be told of an end is tried once in each run."""
    from .message_context import _transport

    root, team, package = selected.paths.root, selected.fleet.name, selected.paths.package
    items, free, again, broke, asked, told, said = {}, set(), {}, set(), set(), set(), []
    end = clock() + seconds

    def tell(notice):
        told.add(notice)
        with admission():
            _tell(selected, notice, now())

    if not any(look(root, team) for look in (waiting_messages.waiting, waiting_messages.notices, waiting_messages.halves)):
        return said
    with _alone(root / waiting_messages.FOLDER / team / ".watch") as mine:
        if mine:
            _clear_up(root, team, now())
        while mine:
            copies = _copies(root, team, items, now())
            for bot, paths in copies.items():
                try:
                    bot_dir = selected.paths.bot_runtime(bot)
                    left = (f"{bot} isn't on the team any more" if bot not in selected.fleet.bots else
                            f"{bot} was stopped" if stop_record.read_stop(bot_dir) is not None else None)
                    ended = {path: left or "its time was up" for path in paths if left or now() >= items[path]["until"]}
                    for path in paths:
                        if path not in ended and path not in asked:
                            asked.add(path)
                            if why := _over(root, items[path], since=waiting_messages.named(path).at, now=now()):
                                ended[path] = why
                    todo = list(ended)
                    # Behind a refused message whose try broke off, its sender's others wait for the next minute too.
                    paths = [path for path in paths if (bot, waiting_messages.named(path).sender) not in broke]
                    if not todo and paths and clock() >= again.get(bot, 0):
                        destination = _transport(selected, bot)
                        if refused := [path for path in paths if items[path].get("held_for") == "box"]:
                            free.discard(bot)
                            if _box_takes_it(root, package, bot_dir, destination, now()):
                                todo = refused[:1]
                            else:
                                again[bot] = clock() + _LOOK_AGAIN_S
                        elif not _between_turns(root, bot_dir, destination, now()):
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
                            if not ours or not path.exists():
                                continue
                            try:
                                with admission():
                                    what = _take(selected, path, items[path], ended.get(path), now())
                            except Exception as exc:  # it stops no other: they go on, and this one is tried in the next minute
                                _log(f"{items[path]['message_id']} to {bot}: {type(exc).__name__}: {exc}")
                                if items[path].get("held_for") == "box":
                                    broke.add((bot, waiting_messages.named(path).sender))
                                items[path] = None
                                continue
                            said.append(f"{items[path]['message_id']} to {bot}: {what}")
                            if what == "waits":  # each attempt goes on record: the next one is the next minute's
                                again[bot] = float("inf")
                                items[path] = None if path in ended else items[path]
                except Exception as exc:  # one bot never stops the others, and this one is looked at again
                    _log(f"{bot}: {type(exc).__name__}: {exc}")
                    again[bot] = clock() + _LOOK_AGAIN_S
            _each([notice for notice in waiting_messages.notices(root, team) if notice not in told], tell)
            if not copies or clock() >= end:
                break
            sleep(1)
    return said
