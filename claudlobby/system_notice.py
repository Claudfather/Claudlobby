"""One short message from the framework itself to a bot, recorded like any other."""

from __future__ import annotations

from typing import NamedTuple


class Attempt(NamedTuple):
    """What came of one attempt. ``failed`` typed nothing; after any other word the notice is in, or may be."""

    status: str
    message_id: str | None  # the notice on record, None where the Plane could not record it
    said: str  # for a log


def deliver(context, bot: str, text: str, *, source: str) -> str:
    """Put ``text`` into this bot's session as a message from ``system:<source>``. Returns what came of it, for a log.
    Never raises for a carrier or a record that fails."""
    return attempt(context, bot, text, source=source).said


def attempt(context, bot: str, text: str, *, source: str, again: str | None = None, repeatable: bool = False) -> Attempt:
    """One attempt at such a notice. Never raises for a carrier or a record that fails.

    The notice is recorded before it is typed, so the receipt line it ends in names a message the Plane holds. One
    that the Plane cannot record is typed without that line. ``again`` names a notice on record whose first attempt
    failed: this one goes under the same ID and adds to its record only when it did not fail too. ``repeatable`` says
    that the caller tries again: a compaction that outlives the send's wait is then a failed attempt."""
    from .message_context import _transport
    from .message_transport import send
    from .plane.emit_api import emit_batch
    from .plane.ids import mint_msg_id

    def fact(family: str, **payload) -> dict:
        return {"event_type": family, "emitter": source, "fleet": context.fleet.name,
                "payload": {"msg_id": message_id, **payload}}

    message_id, recorded, gap = again or mint_msg_id(), again, ""
    try:
        destination = _transport(context, bot)
        if again is None:
            try:
                emit_batch(context.paths.root, [fact(
                    "communication", sender=f"system:{source}", recipient=f"bot:{context.fleet.name}/{bot}",
                    recipient_raw=bot, message_class="notice", body=text)], require_commit=True)
                recorded = message_id
            except Exception as exc:  # noqa: BLE001 - the notice still goes, without an ID
                message_id, gap = None, f", not recorded ({type(exc).__name__})"
        outcome = send(context.paths.package, destination, message_id=message_id, body=text,
                       **({"repeatable": True} if repeatable else {}))
    except Exception as exc:  # noqa: BLE001 - as above
        return Attempt("failed", recorded, f"{bot}: not sent ({type(exc).__name__})")
    if message_id is not None and (again is None or outcome.status != "failed"):
        # What went on the wire, which the receiver's own record is judged against.
        proof = ({"wire_sha256": outcome.wire_sha256, "wire_bytes": outcome.wire_bytes}
                 if outcome.wire_sha256 is not None else {})
        try:
            emit_batch(context.paths.root, [fact(
                "transmission", attempt_no=1 if again is None else 2, carrier="tmux", destination=destination.session,
                state="pane_submitted" if outcome.status == "submitted" else outcome.status, **proof)])
        except Exception as exc:  # noqa: BLE001 - the message itself is recorded
            gap = f", its sending not recorded ({type(exc).__name__})"
    return Attempt(outcome.status, recorded, f"{bot}: {outcome.status}{gap}")
