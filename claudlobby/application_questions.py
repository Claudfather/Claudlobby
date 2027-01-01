"""A person's answer to a question: recorded first, then sent once to the bot that asked.

Below the command line and the website. The caller holds runtime admission and proves the person.
"""

from __future__ import annotations

from contextlib import closing
from functools import cached_property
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


def recipient(manager, bot_uids, asker_uid, addressed_uid=None):
    """The bot an answer goes to: the one that its message is addressed to already, else the one that asked, or the lead
    when that one is no longer in the team. So an answer on its way to a lead stays with that bot when another one leads."""
    return next((bot for wanted in (addressed_uid, asker_uid) if wanted
                 for bot, uid in bot_uids.items() if uid == wanted), manager)


def bot_for(ctx, question, addressed_uid=None):
    return recipient(ctx.context.fleet.manager, {bot: actor.uid for bot, actor in ctx.bots.items()},
                     question.asker and question.asker.uid, addressed_uid)


def _bot_name(conn, uid):
    row = conn.execute("SELECT alias FROM identity_registry WHERE kind='actor' AND uid=?", (uid,)).fetchone()
    return row[0].rsplit("/", 1)[-1] if row else "a bot that is gone"


def answer_reached(conn, root, fleet_uid, end, *, held=None):
    """(whether a bot has the answer, the UID of the bot it was addressed to). Reads only.

    The first is True, False when it certainly was not sent, ``held`` while an update restarts the bot, or
    ``unknown``. The second is None while no message for it is on record. ``held``: a read of many answers looks up
    once which messages an update holds."""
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
    elif sent.message_id in (held_message_ids(root) if held is None else held):
        told = "held"
    elif all(attempt.transport is not None and attempt.transport.status == "failed" for attempt in sent.transmissions):
        told = False
    else:
        told = "unknown"
    return told, sent.recipient_uid


def carries_answer(conn, root, message, request_id, question_id, answer, end) -> bool:
    """Whether ``message``, a row of ``communications``, took ``answer``, the recorded event that ``end`` proves, to its
    bot: it is the person's own send under the request made from the answer's, recorded after it, with its words. A
    team that keeps no words has none to compare: there the person's own other message under that request, sent in the
    moment between the answer and its message, would pass."""
    from types import SimpleNamespace

    from .request_facts import reconcile_facts
    from .request_queries import _read_receipt
    from .request_receipts import semantic_digest

    if (request_id != _message_request(end.request_id) or message["sender_uid"] != end.by.uid
            or message["ingest_seq"] < answer["ingest_seq"]):
        return False
    intent = _read_receipt(root, message["fleet_uid"], request_id).intent
    facts = intent.stages[0].facts
    if ((intent.operation, intent.host_uid, intent.caller_uid, intent.message_id)
            != ("message.send", message["host_uid"], end.by.uid, message["msg_id"])
            or [fact.event_id for fact in facts] != [message["event_id"]]):
        return False
    if not end.withheld:
        question = SimpleNamespace(question_id=question_id, task_id=json.loads(answer["detail"])["task_id"])
        body = answer_message(question, end.text)
        if intent.semantic_sha256 != semantic_digest({"body": body.text.encode("utf-8"), "kind": "chat"}):
            return False
    return reconcile_facts(conn, facts).status == "committed"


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
    return keep_words == end.withheld or not same_native_route(sent.route, route.receipt_binding(), sent.operation)


def standing_answer_grants(root):
    """The permissions to answer from the website that stand now, or None when that can't be read. An answer goes out
    only while the one it was given under is among them: a device that lost its access must not go on speaking. So
    none stands while the link to the website is taken back."""
    from .plane.owner_access import AccessDenied, AccessUnavailable, OwnerAccess

    try:
        access = OwnerAccess(root)
        if access.workspace().status()[0] != "active":
            return frozenset()
        status = access.local_action_status()
    except (AccessDenied, AccessUnavailable):
        return None
    return frozenset(grant.generation for grant in status.answer_grants if status.owner.active)


def runs(context, bot):
    """Whether this bot runs now."""
    from .status import _check_tmux_sessions

    return bot in _check_tmux_sessions(context.fleet, context.paths, bots=(bot,))


def _send(ctx, package, question, text, *, keep_words, ready):
    """Send a recorded answer if no earlier try can have sent it. Returns (the bot's name, what came of it): as
    ``answer_reached`` says, ``cannot_send`` when no later try can send it either, ``access_removed`` when the
    permission it was given under no longer stands, ``task_ended``, or ``unread`` when its record can't be read now. The caller holds the answer's own request."""
    from .application_messages import deliver_bound_message
    from .message_context import resolve_message_route
    from .request_receipts import ReceiptConflict
    from .task_operations import _reader

    end, bot = question.end, bot_for(ctx, question)

    def reached():
        """As ``answer_reached``, with the name of the bot and whether a message to it is on record."""
        nonlocal bot
        with _reader(ctx) as conn:
            told, uid = answer_reached(conn, ctx.root, ctx.fleet_uid, end)
            bot = bot_for(ctx, question, uid)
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
        if end.grant is not None:
            standing = standing_answer_grants(ctx.root)
            if standing is None or end.grant not in standing:
                return name, "unread" if standing is None else "access_removed"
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
            if question.end.withheld or told not in (False, "held", "unread", "cannot_send", "access_removed"):
                answers_to_send.forget(ctx.root, fleet, question_id)
                return bot, told, False
            name = answers_to_send.STUCK if told in ("cannot_send", "access_removed") else bot
            return bot, told, answers_to_send.note(ctx.root, fleet, question_id, name)
    except (ReceiptBusy, OSError):  # something else is sending it right now, or nothing can be locked
        return bot_for(ctx, question), "unread", False


def answer_and_tell(ctx, package, request_id, question, *, text, keep_words, grant=None, admit_read=None):
    """Record the answer to a question that was read before, then send it. Returns (result, bot, notified, later):
    the bot it went or goes to, what came of it (True, False, ``held``, ``unknown``, ``cannot_send``,
    ``access_removed`` or ``task_ended``), and whether the every-minute job sends it later.

    The message has a request ID made from the answer's, so the same answer pressed again is the same message, and
    it goes again only when no earlier try can have sent it. The note for the every-minute job is there before the
    answer is, so a crash in between loses nothing. It stays when no answer is recorded, since it may be another
    person's: that job sends nothing for a question that waits, and takes the note away once the question has ended.
    """
    from .task_questions import answer_question

    if keep_words:
        answers_to_send.note(ctx.root, ctx.context.fleet.name, question.question_id, bot_for(ctx, question), new=True)
    result = answer_question(ctx, request_id, question.question_id, text=text, keep_words=keep_words, grant=grant,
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


class Outlook:
    """What became of a team's answers on the way to their bots, and why one still waits. Reads only, and looks at
    each bot's screen and at the permissions once at most, and only when an answer needs it."""

    def __init__(self, conn, context, *, bot_uids, fleet_uid):
        self.conn, self.context, self.bot_uids, self.fleet_uid = conn, context, bot_uids, fleet_uid
        self._screens = {}

    def _screen(self, bot):
        if bot not in self._screens:
            try:
                self._screens[bot] = _waits_for(self.context, bot)
            except Exception:  # a hint only: the rest of the read stands without it
                self._screens[bot] = "bot"
        return self._screens[bot]

    @cached_property
    def notes(self):
        """The bot's name, or ``STUCK``, for each answer that the every-minute job knows of."""
        return dict(answers_to_send.waiting(self.context.paths.root, self.context.fleet.name))

    @cached_property
    def _held(self):
        from .planned_restart import held_message_ids

        return held_message_ids(self.context.paths.root)

    @cached_property
    def _standing(self):
        return standing_answer_grants(self.context.paths.root)

    def of(self, question):
        """{``bot``: whom it goes to, ``notified``: as ``answer_and_tell``, ``waits_for``: as ``_waits_for``,
        ``later``: whether it still goes out by itself, which takes a note}."""
        end, note = question.end, self.notes.get(question.question_id)
        told, uid = answer_reached(self.conn, self.context.paths.root, self.fleet_uid, end, held=self._held)
        bot = recipient(self.context.fleet.manager, self.bot_uids, question.asker and question.asker.uid, uid)
        left = uid not in (None, self.bot_uids.get(bot))
        if told is False:
            if not question.task_open:
                told = "task_ended"
            elif end.grant is not None and self._standing is not None and end.grant not in self._standing:
                told = "access_removed"
            elif left or note == answers_to_send.STUCK:
                told = "cannot_send"
        waits = told is False and not end.withheld
        return {"bot": _bot_name(self.conn, uid) if left else bot, "notified": told,
                "waits_for": self._screen(bot) if waits else None, "later": (waits or told == "held") and note is not None}


def recorded_answer(end) -> dict:
    """What was answered, by whom, when and on which road."""
    return {"text": end.text, "withheld": end.withheld, "by": end.by.alias, "at": end.at,
            "via": "website" if end.grant else "terminal"}


def answer_view(question, outlook) -> dict:
    """The answer to an answered question as every read of the website shows it."""
    return {**recorded_answer(question.end), **outlook.of(question)}


def answers_on_their_way(conn, context, *, bot_uids, host_uid, fleet_uid):
    """The noted answers of open tasks that their bot is not known to have, as rows. Reads only."""
    from .task_queries import TaskQueryError
    from .task_questions import read_questions

    outlook, rows = Outlook(conn, context, bot_uids=bot_uids, fleet_uid=fleet_uid), []
    for question_id, question in read_questions(conn, outlook.notes, root=context.paths.root, host_uid=host_uid,
                                                fleet_uid=fleet_uid).items():
        if isinstance(question, TaskQueryError) or not _goes_out(question):
            continue  # not of this team, or not to be read: the list of questions says so
        came = outlook.of(question)
        if came["notified"] is True:
            continue
        rows.append({"question_id": question_id, "task_id": question.task_id, "bot": came["bot"],
                     "answered_by_alias": question.end.by.alias, "answered_at": question.end.at,
                     "notified": came["notified"], "waits_for": came["waits_for"]})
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
