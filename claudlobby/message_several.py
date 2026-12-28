"""``message send`` to several bots of one team (#1636): an ordinary message for each, under one request ID.

The request ID that the sender gives names the group's record: who gets the message, and the request ID of each one's
own ``message.send``, which is made from the group's. It is on disk before the first send. Each recipient's request is on
disk before its own send too, so one without a record, or without an attempt on it, never got anything typed.
One recipient after the other: a send, its receipt and its recording are written for one at a time.
"""

from __future__ import annotations

import sqlite3
import time

from .command_result import CommandFailure, CommandOutput
from .request_receipts import (SEVERAL, SEVERAL_MOST, ReceiptBusy, ReceiptError, RequestIntent, locked_request,
                               semantic_digest, several_request_id)

START_S = 90  # After this long no further send begins. The one that runs goes to its end.
_clock = time.monotonic
_COUNTS = ("received", "held", "failed", "unknown", "not_started")


def _refused(why: str, code: str = "invalid_argument", **more) -> CommandFailure:
    return CommandFailure(code, f"{why}. Nothing was sent", **more)


def one_team(targets, *, own: str, selected: str) -> tuple[str, tuple[str, ...]]:
    """The team of all ``targets`` and their bots, in the order given. One command writes to one team, and a name
    without a team counts as the sender's ``own``. ``selected`` is the team that ``--fleet`` chose."""
    from .message_context import MessageContextError, _parts

    if len(targets) > SEVERAL_MOST:
        raise _refused(f"one command writes to at most {SEVERAL_MOST} bots")
    if selected != own and any("/" not in target for target in targets):
        raise _refused("--fleet names another team than a name without a team does: write TEAM/BOT for each")
    named = []
    for target in targets:
        try:
            named.append(_parts(target, own))
        except MessageContextError as exc:
            raise _refused(f"{target[:80]!r}: {exc}") from exc
    teams = list(dict.fromkeys(team for team, _bot in named))
    if len(teams) > 1:
        raise _refused(f"one command writes to one team, and these names belong to {', '.join(teams)}",
                       hint="Send one command for each team, each with a request ID of its own.")
    for team, bot in named:
        if named.count((team, bot)) > 1:
            raise _refused(f"{team}/{bot} is named twice")
    return teams[0], tuple(bot for _team, bot in named)


def counted(deliveries) -> dict:
    """How many stand how. A message that went in and has no whole receipt is unknown."""
    named = [item if item in _COUNTS else "unknown" for item in deliveries]
    return {name: named.count(name) for name in _COUNTS}


def verdict(counts: dict, *, degraded: bool) -> str | None:
    """The error code of the whole command, or None when every message is in or held."""
    return ("recording_degraded" if degraded else "delivery_unknown" if counts["unknown"] else
            "delivery_failed" if counts["failed"] else "timeout" if counts["not_started"] else None)


def _never_typed(view) -> bool:
    """Only a recorded ``failed`` attempt typed nothing; one without an observation says nothing."""
    return all(item.transport is not None and item.transport.status == "failed" for item in view.transmissions)


def _entry(row, data: dict) -> dict:
    return {"to": row.to, "request_id": row.request_id, "message_id": data.get("message_id", row.message_id),
            "delivery": data.get("delivery", row.delivery), "recording": data.get("recording", row.recording),
            "receipt_observation": data.get("receipt_observation"), "integrity_verdict": data.get("integrity_verdict"),
            "transport_reason": data.get("transport_reason", row.transport_reason)}


def send_to_each(routes, *, body, kind: str, request_id: str, retry_uncertain: bool, waits: bool,
                 deliver) -> CommandOutput:
    """Send ``body`` over each of ``routes``, which the caller resolved and checked, all of one team.

    ``deliver(route, request_id, retry)`` sends one message, or answers for one that is on record already, and returns
    its data or raises what a send to one bot raises. A repeat sends to those that were never tried, with
    ``retry_uncertain`` also to those whose every attempt failed, and to nobody else. ``waits``: the command has
    ``--when-idle``."""
    from .message_operations import MessageConflict
    from .request_queries import RequestQueryError, read_request, recorded_recipient
    from .runtime_admission import runtime_provenance

    first = routes[0]
    root, fleet_uid = first.selected.paths.root, first.selected_fleet_uid
    for route in routes:
        if route.peer.uid == route.caller.uid:
            raise _refused(f"{route.peer.alias.removeprefix('bot:')} is the sender", "conflict")
    own = {route.peer.uid: several_request_id(request_id, route.peer.uid) for route in routes}
    intent = RequestIntent(SEVERAL, 1, first.host_uid, fleet_uid, first.caller.uid, None,
                           semantic_digest({"body": body.text.encode("utf-8"), "kind": kind}), (),
                           recipients=tuple(sorted((route.peer.alias, route.peer.uid, own[route.peer.uid])
                                                   for route in routes)))
    entries, degraded, refused = {}, False, 0

    def on_record(route):
        return recorded_recipient(root, fleet_uid, route.peer.alias, own[route.peer.uid])

    def view_of(route):
        try:
            return read_request(root, fleet_uid, own[route.peer.uid])
        except RequestQueryError:
            return None  # nothing on record, or a record that the send itself refuses

    with locked_request(root, fleet_uid, request_id) as store:
        store.prepare(intent)
        new = {route.peer.uid: on_record(route).delivery == "not_started" for route in routes}
        began = _clock()
        # Those never tried go first: the others may each wait for a receipt, and would use up the time.
        for number, route in enumerate(sorted(routes, key=lambda route: not new[route.peer.uid])):
            row = on_record(route)
            if number and _clock() - began >= START_S:
                entries[route.peer.uid] = _entry(row, {})
                continue
            view = view_of(route)
            retry = view is not None and row.delivery != "held" and _never_typed(view) and (
                not view.transmissions or retry_uncertain)
            try:
                data = deliver(route, own[route.peer.uid], retry)
            except CommandFailure as exc:
                degraded |= exc.error.code == "recording_degraded"
                data = exc.data if exc.data.get("message_id") else {"transport_reason": exc.error.message}
            except ReceiptBusy:
                data = {"transport_reason": "another invocation holds its request"}
            except (ReceiptError, MessageConflict, OSError, sqlite3.Error):
                data = {"transport_reason": "its request could not be kept or read"}
            row = on_record(route)
            if "message_id" not in data and row.delivery == "not_started":
                data["delivery"] = "failed"  # refused before anything of it was typed
                refused += 1
            elif data.get("integrity_verdict") in ("truncated", "altered"):
                # It was typed, so it is none of the failed ones, which a retry may send again.
                data = {**data, "delivery": "unknown", "transport_reason": "its receipt shows another text"}
            entries[route.peer.uid] = _entry(row, data)
    said = [entries[route.peer.uid] for route in routes]
    counts = counted(item["delivery"] for item in said)
    data = {**runtime_provenance(first), "fleet": first.selected.fleet.name,
            "sender": {"uid": first.caller.uid, "alias": first.caller.alias}, "recipients": said, "counts": counts}
    code = verdict(counts, degraded=degraded)
    if code is None:
        return CommandOutput(data, release_id=first.release_id, lines=tuple(
            f"{item['to']}\t{item['message_id']}\trecording={item['recording']}\tdelivery={item['delivery']}"
            for item in said))
    raise CommandFailure(code, _in_words(said, counts), data=data, release_id=first.release_id,
                         retryable=code == "timeout", hint=_what_next(counts, refused, waits, request_id))


def _in_words(said, counts) -> str:
    good = counts["received"] + counts["held"]
    words = {"not_started": "not started", "submitted": "submitted without a whole receipt"}
    rest = "; ".join(f"{item['to'].removeprefix('bot:')} {words.get(item['delivery'], item['delivery'])}"
                     + (f" ({item['transport_reason']})" if item["transport_reason"] else "")
                     for item in said if item["delivery"] not in ("received", "held"))
    return f"{good} of {len(said)} messages are received or held" + (f"; {rest}" if rest else "")


def _what_next(counts, refused: int, waits: bool, request_id: str) -> str:
    """``refused``: how many of the failed ones were refused before their send. A plain repeat tries those again."""
    steps = []
    if counts["not_started"]:
        steps.append("The same command again goes on with those not started.")
    if refused:
        steps.append(f"The same command again{', with or without --when-idle,' if waits else ''} tries those once more "
                     "that were refused before their send.")
    if counts["failed"] > refused:
        steps.append(f"With --retry-uncertain{' in place of --when-idle' if waits else ''} it also tries those once "
                     "more whose send failed.")
    return " ".join([*steps, "It never sends anybody the message twice.",
                     f"Inspect claudlobby --json request show {request_id}."])
