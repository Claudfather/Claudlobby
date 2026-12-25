"""One short message from the framework itself to a bot, recorded like any other."""

from __future__ import annotations


def deliver(context, bot: str, text: str, *, source: str) -> str:
    """Put ``text`` into this bot's session as a message from ``system:<source>``. Returns what came of it, for a log.

    The notice is recorded before it is typed, so the receipt line it ends in names a message the Plane holds. One
    that the Plane cannot record is typed without that line. Never raises for a carrier or a record that fails."""
    from .message_context import _transport
    from .message_transport import send
    from .plane.emit_api import emit_batch
    from .plane.ids import mint_msg_id

    def fact(family: str, **payload) -> dict:
        return {"event_type": family, "emitter": source, "fleet": context.fleet.name,
                "payload": {"msg_id": message_id, **payload}}

    message_id, gap = mint_msg_id(), ""
    try:
        destination = _transport(context, bot)
        try:
            emit_batch(context.paths.root, [fact(
                "communication", sender=f"system:{source}", recipient=f"bot:{context.fleet.name}/{bot}",
                recipient_raw=bot, message_class="notice", body=text)], require_commit=True)
        except Exception as exc:  # noqa: BLE001 - the notice still goes, without an ID
            message_id, gap = None, f", not recorded ({type(exc).__name__})"
        outcome = send(context.paths.package, destination, message_id=message_id, body=text)
    except Exception as exc:  # noqa: BLE001 - as above
        return f"{bot}: not sent ({type(exc).__name__})"
    if message_id is not None:
        # What went on the wire, which the receiver's own record is judged against.
        proof = ({"wire_sha256": outcome.wire_sha256, "wire_bytes": outcome.wire_bytes}
                 if outcome.wire_sha256 is not None else {})
        try:
            emit_batch(context.paths.root, [fact(
                "transmission", attempt_no=1, carrier="tmux", destination=destination.session,
                state="pane_submitted" if outcome.status == "submitted" else outcome.status, **proof)])
        except Exception as exc:  # noqa: BLE001 - the message itself is recorded
            gap = f", its sending not recorded ({type(exc).__name__})"
    return f"{bot}: {outcome.status}{gap}"
