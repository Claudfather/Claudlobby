"""A person's answer to a question: recorded first, then sent once to the bot that asked.

Below the command line and the website. The caller holds runtime admission and proves the person.
"""

from __future__ import annotations

import json
from uuid import UUID, uuid5


def answer_message(question, text):
    """The one message that carries an answer. The fixed part comes first and the person's words are one quoted
    value, since a bot's screen shows a new line as a space and words before it could imitate it. A second try
    has to build the same bytes: change the words only together with the version in ``_message_request``."""
    from .message_payload import MessageBody

    return MessageBody.from_input(
        f"Answer to question {question.question_id} on task {question.task_id}. It approves nothing: merge, deploy, "
        "spend and delete need their own approval. " + json.dumps({"answer": text}, ensure_ascii=False))


def _message_request(answer_request_id):
    return str(uuid5(UUID(answer_request_id), "claudlobby.question.answer.v1"))


def recipient(ctx, question):
    """The bot an answer goes to: the one that asked, or the lead when that one is no longer in the team."""
    return next((bot for bot, actor in ctx.bots.items() if question.asker and actor.uid == question.asker.uid),
                ctx.context.fleet.manager)


def answer_reached(conn, root, fleet_uid, end):
    """(whether a bot has the answer, the UID of the bot it was addressed to). Reads only.

    The first is True, False when it certainly was not sent, ``held`` while an update restarts the bot, or
    ``unknown``. The second is None while no message for it is on record."""
    from .planned_restart import held_message_ids
    from .plane.queries import DELIVERY_STATUS_SQL
    from .request_queries import RequestNotFoundError, RequestQueryError, read_request

    request_id = _message_request(end.request_id)
    try:
        sent = read_request(root, fleet_uid, request_id)
    except RequestNotFoundError:
        # A missing receipt alone does not say that nothing was sent: the message itself may be on record.
        row = conn.execute("SELECT recipient_uid FROM communications WHERE sender_uid=? AND source_ref=?",
                           (end.by.uid, f"request:{request_id}")).fetchone()
        return ("unknown", row[0]) if row else (False, None)
    except RequestQueryError:
        return "unknown", None
    if sent.operation != "message.send" or sent.caller_uid != end.by.uid or sent.message_id is None:
        return "unknown", None
    row = conn.execute(DELIVERY_STATUS_SQL.format(ph="?"), (sent.message_id,)).fetchone()
    if row is not None and row[3] == "delivered":
        told = True
    elif sent.message_id in held_message_ids(root):
        told = "held"
    elif all(attempt.transport is not None and attempt.transport.status == "failed" for attempt in sent.transmissions):
        told = False
    else:
        told = "unknown"
    return told, sent.recipient_uid


def _refuse_other_words(ctx, answer_request_id, body):
    """A private team's record can't say that a repeated request has other words than the first; its message can."""
    from .request_queries import RequestQueryError, read_request
    from .request_receipts import ReceiptConflict, semantic_digest

    try:
        sent = read_request(ctx.root, ctx.fleet_uid, _message_request(answer_request_id))
    except RequestQueryError:
        return
    if sent.semantic_sha256 != semantic_digest({"body": body.text.encode("utf-8"), "kind": "chat"}):
        raise ReceiptConflict("request UUID already has a different answer")


def _changed_for_good(ctx, end, route, keep_words):
    """Whether the message's first try fixed an address or a privacy setting that is no longer the one in force,
    so that no later try can send it. Any other refusal can pass."""
    from .request_queries import RequestQueryError, read_request
    from .request_receipts import same_native_route

    try:
        sent = read_request(ctx.root, ctx.fleet_uid, _message_request(end.request_id))
    except RequestQueryError:
        return False
    return keep_words == end.withheld or not same_native_route(sent.route, route.receipt_binding())


def answer_and_tell(ctx, package, request_id, question_id, *, text, keep_words, admit_read=None):
    """Record the answer, then send it. Returns (result, bot, notified): the bot it went or goes to, and
    ``notified`` as ``answer_reached`` says, or ``cannot_send`` when no later try can send it either.

    The message has a request ID made from the answer's, so the same answer pressed again is the same message.
    It goes again only when no earlier try can have sent it, and the answer's own request stays locked from that
    look until after the send, so two presses at once are one message.
    """
    from .application_messages import deliver_bound_message
    from .message_context import resolve_message_route
    from .request_receipts import ReceiptBusy, ReceiptConflict, locked_request
    from .task_operations import _reader
    from .task_questions import answer_question

    result = answer_question(ctx, request_id, question_id, text=text, keep_words=keep_words, admit_read=admit_read)
    question, bot = result.question, recipient(ctx, result.question)
    body = answer_message(question, text)
    if result.replayed:
        _refuse_other_words(ctx, request_id, body)

    def reached():
        """As ``answer_reached``, with the name of the bot and whether a message to it is on record."""
        with _reader(ctx) as conn:
            told, uid = answer_reached(conn, ctx.root, ctx.fleet_uid, question.end)
            if uid is None or uid == ctx.bots[bot].uid:
                return told, bot, uid is not None
            row = conn.execute("SELECT alias FROM identity_registry WHERE kind='actor' AND uid=?", (uid,)).fetchone()
            return told, row[0].rpartition("/")[2] if row else "a bot that is gone", True

    stuck = False
    try:
        with locked_request(ctx.root, ctx.fleet_uid, request_id):
            told, name, tried = reached()
            if told is not False:
                return result, name, told
            if name != bot:  # it was addressed to a bot that has left, and a message keeps its address
                return result, name, "cannot_send"
            route = resolve_message_route(bot, root=ctx.root, fleet=ctx.context.fleet.name, package=package,
                                          caller_context=ctx)
            if (route.host_uid != ctx.host_uid or route.selected_fleet_uid != ctx.fleet_uid
                    or route.peer != ctx.bots[bot] or route.caller != ctx.caller):
                raise ValueError("the bot's address changed")
            deliver_bound_message(route, body=body, request_id=_message_request(request_id),
                                  retry_uncertain=tried, caller_context=ctx, require_durable_request=True)
    except ReceiptBusy:
        return result, bot, "unknown"  # another press is sending it right now
    except ReceiptConflict:
        stuck = tried and _changed_for_good(ctx, question.end, route, keep_words)
    except Exception:
        pass  # The answer is recorded; what became of the message is read from its own record.
    try:
        told, name, _tried = reached()
    except Exception:
        return result, bot, "unknown"
    return result, name, "cannot_send" if stuck and told is False else told
