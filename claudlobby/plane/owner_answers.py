"""A person's answer to a bot's question, given on the website: who may answer, the answer, and what became of it.

Its permission is its own, so one for messages answers nothing. What is recorded and sent is what
``claudlobby task question answer`` records and sends; only the way the person is known differs.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path

from ..activation_identity import read_current_identity_bindings
from ..active_config import resolve_active_context
from ..application_questions import Outlook, answer_and_tell, bot_for, recorded_answer, runs
from ..operation_context import OperationContextError, bind_task_context
from ..request_receipts import ReceiptBusy
from ..runtime_admission import mutation_admission
from ..task_queries import TaskNotFoundError, TaskQueryError
from ..task_questions import (ANSWER_BYTES, QuestionClosedError, TaskBusyError, answer_problem, keeps_words,
                              read_question)
from .db import connect_ro, db_file
from .owner_access import AccessDenied, AccessUnavailable, SaidRefusal
from .owner_action_authorization import action_authorization
from .owner_action_binding import check_owner_binding
from .owner_actions import ActionNotStarted, _exact, _opaque, _text, request_fields
from .owner_service import action_runtime_identity, admitted_action, check_action_process
from .owner_source import inspect_source
from .schema_state import require_current_schema


def _words(text) -> None:
    problem = answer_problem(text) if isinstance(text, str) else "unreadable"
    if problem == "unreadable":
        raise AccessDenied("invalid_action_body")
    if problem:
        raise SaidRefusal("answer_" + problem)


class OwnerAnswers:
    def __init__(self, root: Path, *, package, authorization):
        self.root, self.package = Path(root), package
        self.authorization = action_authorization(self.root, authorization)

    def _bind(self, reader, room):
        """(what the person is told, their permission, the team as they act in it, its records' ids), all from now."""
        _text(room)
        host = inspect_source(self.root)
        access = self.authorization
        access.authorize_read(reader.token, reader.principal, host_uid=host, lent=True)
        bindings = read_current_identity_bindings(self.root, room, package=self.package)
        target = dict(host_uid=host, fleet_uid=bindings["fleet_uid"])
        try:
            grant = access.authorize_answer(reader.token, reader.principal, **target)
        except AccessDenied as exc:
            if exc.code != "answers_not_allowed":
                raise
            access.authorize_message(reader.token, reader.principal, **target)  # refuses as for a message
            raise SaidRefusal("answers_not_allowed") from exc
        ctx = bind_task_context(resolve_active_context(root=self.root, fleet=room, package=self.package),
                                operator_alias=grant.actor_alias)
        if ctx.context.fleet.name != room:
            raise AccessDenied("answer_binding_changed")
        check_owner_binding(ctx, host=host, bindings=bindings, grant=grant, refusal="answer_binding_changed")
        binding = access.scope_binding(reader, host)
        scope = {"workspace": _opaque([str(self.root), host, binding]), "host": host, "fleet": room,
                 "viewer": _opaque(["task.question.answer", grant.fleet_uid, reader.principal.namespace,
                                    reader.principal.subject, grant.owner.revision, grant.generation,
                                    grant.actor_uid, grant.actor_alias, binding])}
        return {"version": 1, "room": room, "scope": scope, "simulation": False, "actions": ["answer"],
                "viewer_actor_uid": grant.actor_uid, "viewer_alias": grant.actor_alias,
                "max_bytes": ANSWER_BYTES}, grant, ctx, bindings

    def context(self, reader, payload):
        _exact(payload, {"room", "kind"})
        return self._bind(reader, payload["room"])[0]

    def admit_response(self, action, reader, result):
        current = self._bind(reader, result["room"] if action == "context" else result["scope"]["fleet"])[0]
        shown, now = (result, current) if action == "context" else (result["scope"], current["scope"])
        if shown != now:
            raise AccessDenied("answer_binding_changed")

    def operation(self, action, reader, payload):
        try:
            fields = request_fields(action, payload, target={"recipient", "task_id", "question_id"})
            if action == "send":
                _words(payload["body"])
            came = self._admitted(action, reader, payload)
        except (AccessDenied, AccessUnavailable, OperationContextError) as exc:
            if action == "send":
                raise ActionNotStarted(exc) from exc
            raise
        return {"version": 1, **{key: payload[key] for key in fields}, **came}

    @admitted_action
    def _admitted(self, action, reader, payload):
        check_action_process(self.root, self.package)
        context, grant, ctx, bindings = self._bind(reader, payload["scope"]["fleet"])
        if payload["scope"] != context["scope"]:
            raise AccessDenied("action_scope_mismatch")
        return self._answer(reader, payload, grant) if action == "send" else self._receipt(payload, ctx, bindings)

    def _read(self, payload, ctx, bindings):
        """(the question that was named, what became of its answer when this very press gave it, else None)."""
        with closing(connect_ro(db_file(self.root))) as conn:
            conn.execute("BEGIN")
            require_current_schema(conn)
            question = read_question(conn, payload["target"]["question_id"], root=self.root,
                                     host_uid=ctx.host_uid, fleet_uid=ctx.fleet_uid)
            if question.task_id != payload["target"]["task_id"]:
                raise TaskNotFoundError("this task has no such question")
            outlook = Outlook(conn, ctx.context, bot_uids=bindings["bots"], fleet_uid=ctx.fleet_uid)
            return question, outlook.of(question) if self._mine(question, payload, ctx) else None

    @staticmethod
    def _mine(question, payload, ctx):
        return (question.state == "answered" and question.end.request_id == payload["request_id"]
                and question.end.by == ctx.caller)

    @staticmethod
    def _answered(came):
        return {"status": "answered", **came}

    def _receipt(self, payload, ctx, bindings):
        try:
            came = self._read(payload, ctx, bindings)[1]
        except TaskQueryError:
            return {"status": "unknown"}
        return self._answered(came) if came else {"status": "unknown"}

    def _answer(self, reader, payload, granted):
        """Record the answer and send it. Every refusal before the record says so; from the record on, what is known
        comes from the record, and "unknown" is the answer when that can't be read."""
        with mutation_admission(self.root, identity=action_runtime_identity(self.package)):
            check_action_process(self.root, self.package)
            context, grant, ctx, bindings = self._bind(reader, payload["scope"]["fleet"])
            if grant != granted or payload["scope"] != context["scope"]:
                raise AccessDenied("answer_binding_changed")
            try:
                question, came = self._read(payload, ctx, bindings)
            except TaskNotFoundError:
                return {"status": "not_found"}
            except TaskQueryError as exc:  # nobody can say what became of it, so nothing is added
                raise AccessUnavailable("the question can't be read") from exc
            if came is None:
                if question.state != "waiting":
                    return self._closed(question)
                if question.asker is None:
                    return {"status": "not_proven"}
            if question.asker is None or payload["target"]["recipient"] != question.asker.uid:
                raise AccessDenied("action_scope_mismatch")
            try:
                keep = keeps_words(ctx)
            except ValueError as exc:
                raise AccessUnavailable("this team's privacy setting can't be read") from exc
            if not keep and question.state == "waiting" and not runs(ctx.context, bot_for(ctx, question)):
                return {"status": "start_team_first"}
            otherwise = "unknown"
            try:
                answer_and_tell(ctx, self.package, payload["request_id"], question, text=payload["body"],
                                keep_words=keep, grant=grant.generation)
            except (TaskBusyError, ReceiptBusy):  # also this very press, still on its way: then it may be recorded
                otherwise = "busy"
            except QuestionClosedError:
                pass  # somebody was faster; the record says who
            except Exception:
                return {"status": "unknown"}
            try:
                question, came = self._read(payload, ctx, bindings)
            except TaskQueryError:
                return {"status": "unknown"}
            if came:
                return self._answered(came)
            return {"status": otherwise} if question.state == "waiting" else self._closed(question)

    @staticmethod
    def _closed(question):
        if question.state == "answered":
            return {"status": "already_answered", "answer": recorded_answer(question.end)}
        return {"status": "closed", "why": question.state}
