"""A person's answer to a question: recorded first, then sent once to the bot that asked.

Below the command line and the website. The caller holds runtime admission and proves the person.
"""

from __future__ import annotations

from contextlib import closing
import json
import sys
from uuid import UUID, uuid5

from . import answers_to_send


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


def recipient(manager, bot_uids, question):
    """The bot an answer goes to: the one that asked, or the lead when that one is no longer in the team."""
    return next((bot for bot, uid in bot_uids.items() if question.asker and uid == question.asker.uid), manager)


def bot_for(ctx, question):
    return recipient(ctx.context.fleet.manager, {bot: actor.uid for bot, actor in ctx.bots.items()}, question)


def _bot_name(conn, uid):
    row = conn.execute("SELECT alias FROM identity_registry WHERE kind='actor' AND uid=?", (uid,)).fetchone()
    return row[0].rsplit("/", 1)[-1] if row else "a bot that is gone"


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


def _send(ctx, package, question, text, *, keep_words, ready):
    """Send a recorded answer if no earlier try can have sent it. Returns (the bot's name, what came of it): as
    ``answer_reached`` says, ``cannot_send`` when no later try can send it either, ``task_ended``, or ``unread``
    when its record can't be read now. The caller holds the answer's own request."""
    from .application_messages import deliver_bound_message
    from .message_context import resolve_message_route
    from .request_receipts import ReceiptConflict
    from .task_operations import _reader

    end, bot = question.end, bot_for(ctx, question)

    def reached():
        """As ``answer_reached``, with the name of the bot and whether a message to it is on record."""
        with _reader(ctx) as conn:
            told, uid = answer_reached(conn, ctx.root, ctx.fleet_uid, end)
            if told == "unknown" and uid is None:
                told = "unread"
            return told, bot if uid in (None, ctx.bots[bot].uid) else _bot_name(conn, uid), uid is not None

    stuck = False
    try:
        told, name, tried = reached()
        if told is not False:
            return name, told
        if not question.task_open:
            return name, "task_ended"
        if name != bot:  # it was addressed to a bot that has left, and a message keeps its address
            return name, "cannot_send"
        route = resolve_message_route(bot, root=ctx.root, fleet=ctx.context.fleet.name, package=package,
                                      caller_context=ctx)
        if (route.host_uid != ctx.host_uid or route.selected_fleet_uid != ctx.fleet_uid
                or route.peer != ctx.bots[bot] or route.caller != ctx.caller):
            raise ValueError("the bot's address changed")
        if not ready(route):
            return bot, False
        deliver_bound_message(route, body=answer_message(question, text), request_id=_message_request(end.request_id),
                              retry_uncertain=tried, caller_context=ctx, require_durable_request=True)
    except ReceiptConflict:
        stuck = tried and _changed_for_good(ctx, end, route, keep_words)
    except Exception:
        pass  # The answer is recorded; what became of the message is read from its own record.
    try:
        told, name, _tried = reached()
    except Exception:
        return bot, "unread"
    return name, "cannot_send" if stuck and told is False else told


def _tell(ctx, package, question, text, *, keep_words, ready=lambda route: True):
    """``_send`` under the answer's own request, so two presses at once, or a press beside the every-minute job, are
    one message. Then the note for that job says what is left to do. Returns (bot, what came of it, whether that job
    sends it later). A private team's never goes later: its words are nowhere but in the command that was typed."""
    from .request_receipts import ReceiptBusy, locked_request

    fleet, question_id = ctx.context.fleet.name, question.question_id
    try:
        with locked_request(ctx.root, ctx.fleet_uid, question.end.request_id):
            bot, told = _send(ctx, package, question, text, keep_words=keep_words, ready=ready)
            if question.end.withheld or told not in (False, "held", "unread", "cannot_send"):
                answers_to_send.forget(ctx.root, fleet, question_id)
                return bot, told, False
            name = answers_to_send.STUCK if told == "cannot_send" else bot
            return bot, told, answers_to_send.note(ctx.root, fleet, question_id, name)
    except (ReceiptBusy, OSError):  # something else is sending it right now, or nothing can be locked
        return bot_for(ctx, question), "unread", False


def answer_and_tell(ctx, package, request_id, question, *, text, keep_words, admit_read=None):
    """Record the answer to a question that was read before, then send it. Returns (result, bot, notified, later):
    the bot it went or goes to, what came of it (True, False, ``held``, ``unknown``, ``cannot_send`` or
    ``task_ended``), and whether the every-minute job sends it later.

    The message has a request ID made from the answer's, so the same answer pressed again is the same message, and
    it goes again only when no earlier try can have sent it. The note for the every-minute job is there before the
    answer is, so a crash in between loses nothing. It stays when no answer is recorded, since it may be another
    person's: that job sends nothing for a question that waits, and takes the note away once the question has ended.
    """
    from .task_questions import answer_question

    if keep_words:
        answers_to_send.note(ctx.root, ctx.context.fleet.name, question.question_id, bot_for(ctx, question), new=True)
    result = answer_question(ctx, request_id, question.question_id, text=text, keep_words=keep_words,
                             admit_read=admit_read)
    if result.replayed:
        _refuse_other_words(ctx, request_id, answer_message(result.question, text))
    bot, told, later = _tell(ctx, package, result.question, text, keep_words=keep_words)
    return result, bot, "unknown" if told == "unread" else told, later


def _goes_out(question):
    """Whether this answer is one that the every-minute job sends."""
    return question.state == "answered" and question.task_open and not question.end.withheld


def _waits_for(context, bot):
    """Why a message is not typed into this bot's screen now, or None when it can be: ``bot`` (it is not running, or
    can't be seen), ``sign_in``, ``menu``, ``input_box`` (none on the screen) or ``typed_text``. Reads only."""
    from .claude_signin import signed_out
    from .message_context import _transport
    from .message_transport import place_for_a_message

    place = place_for_a_message(context.paths.package, _transport(context, bot))
    if place in ("empty", "held") and signed_out(context.paths.bot_runtime(bot)):
        return "sign_in"  # its input box is there, and Claude refuses every turn
    return {"empty": None, "held": "typed_text", "menu": "menu", "none": "input_box"}.get(place, "bot")


def answers_on_their_way(conn, context, *, bot_uids, host_uid, fleet_uid):
    """The noted answers of open tasks that their bot is not known to have, as rows. Reads only."""
    from .task_queries import TaskQueryError
    from .task_questions import read_question

    root, fleet, seen, rows = context.paths.root, context.fleet.name, {}, []
    for question_id, noted in answers_to_send.waiting(root, fleet):
        try:
            question = read_question(conn, question_id, root=root, host_uid=host_uid, fleet_uid=fleet_uid)
        except TaskQueryError:
            continue  # not of this team, or not to be read: the list of questions says so
        if not _goes_out(question):
            continue
        told, uid = answer_reached(conn, root, fleet_uid, question.end)
        if told is True:
            continue
        bot = recipient(context.fleet.manager, bot_uids, question)
        left = uid not in (None, bot_uids.get(bot))
        if told is False and (left or noted == answers_to_send.STUCK):
            told = "cannot_send"
        if told is False and bot not in seen:
            try:
                seen[bot] = _waits_for(context, bot)
            except Exception:  # a hint only: the rest of the list stands without it
                seen[bot] = "bot"
        rows.append({"question_id": question_id, "task_id": question.task_id,
                     "bot": _bot_name(conn, uid) if left else bot,
                     "answered_by_alias": question.end.by.alias, "answered_at": question.end.at,
                     "notified": told, "waits_for": seen[bot] if told is False else None})
    return rows


def send_waiting_answers(selected, bindings):
    """The every-minute job's step: send each noted answer to a bot that can take it now. Returns [(question ID, the
    bot's name, what came of it)] for those tried or settled. The caller holds runtime admission.

    The person who answered is the sender, by the record, and nothing goes that the record does not prove. Nothing is
    tried while the bot's screen is no place for it, since every try is recorded."""
    from .operation_context import bind_task_context
    from .plane.db import connect_ro, db_file
    from .plane.schema_state import require_current_schema
    from .task_queries import TaskNotFoundError
    from .task_questions import keeps_words, read_question

    root, fleet, package = selected.paths.root, selected.fleet.name, selected.paths.package
    tried, results = False, []

    def takes_it(route):
        nonlocal tried
        tried = _waits_for(selected, route.peer.alias.rpartition("/")[2]) is None
        return tried

    for question_id, noted in answers_to_send.waiting(root, fleet):
        tried = False
        try:
            with closing(connect_ro(db_file(root))) as conn:
                conn.execute("BEGIN")
                require_current_schema(conn)
                question = read_question(conn, question_id, root=root, host_uid=bindings["host_uid"],
                                         fleet_uid=bindings["fleet_uid"])
            if question.state == "waiting":  # its answer may be on its way into the record right now
                continue
            if not _goes_out(question):
                answers_to_send.forget(root, fleet, question_id)
                continue
            if noted == answers_to_send.STUCK:
                continue
            ctx = bind_task_context(selected, operator_alias=question.end.by.alias)
            if ctx.caller != question.end.by:
                raise ValueError("the person who answered is no longer the same record")
            bot, told, _later = _tell(ctx, package, question, question.end.text, keep_words=keeps_words(ctx),
                                      ready=takes_it)
            if tried or told not in (False, "held"):
                results.append((question_id, bot, told))
        except TaskNotFoundError:
            answers_to_send.forget(root, fleet, question_id)
        except Exception as exc:  # one answer never stops the others, and this one is tried again
            print(f"answers: one answer was not sent ({type(exc).__name__})", file=sys.stderr)
    return results
