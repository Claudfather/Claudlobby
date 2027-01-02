"""What the website reads about bots' questions: a task's questions, a room's answers, and whether one can be answered.

Everything comes from the records. Only an answer that still waits for its bot, or a question of a team that keeps no
words, makes a read look at a bot's screen.
"""
from __future__ import annotations

from functools import cached_property
import json
from uuid import UUID

from ..message_payload import MESSAGE_EMITTER
from ..task_queries import TaskQueryError
from ..task_questions import (_REF, _WHO_CAN_END, EMITTER, _end, answer_fields, choices_data, chosen,
                              read_questions)
from ..task_state import _rows

SHOWN = 50
_TASK_SQL = (
    "SELECT event_id FROM (SELECT event_id, ingest_seq FROM events INDEXED BY idx_events_item"
    " WHERE kind='task' AND work_item_id=:task AND event='escalated' AND fleet_uid=:fleet"
    " UNION SELECT e.event_id, e.ingest_seq FROM assignments a JOIN events e INDEXED BY idx_events_task_assignment"
    " ON e.assignment_id=a.assignment_id WHERE a.work_item_id=:task AND e.kind='task' AND e.work_item_id IS NULL"
    " AND e.event='escalated' AND e.fleet_uid=:fleet) ORDER BY ingest_seq DESC LIMIT :limit")
#: An answer is filed under the person who gave it and a taking back under the bot that did it, so this reads only what
#: those did who can end a question.
_ENDED_SQL = (
    "SELECT e.source_ref FROM events e INDEXED BY idx_events_subject WHERE e.kind='system'"
    f" AND e.subject_uid IN ({_WHO_CAN_END})"
    " AND e.emitter=:emitter AND e.event IN ('question_answered','question_withdrawn') AND e.fleet_uid=:fleet"
    " ORDER BY e.ingest_seq DESC LIMIT :limit")

_SENT_SQL = (
    "SELECT * FROM communications WHERE msg_id IN (SELECT value FROM json_each(:ids)) AND host_uid=:host"
    " AND emitter=:emitter AND source_ref LIKE 'request:%' AND fleet_uid IS NOT NULL")
#: The request of every answer these persons gave. Its row, with the words, is read only for one that matches.
_REQUESTS_SQL = (
    "SELECT e.event_id, e.fleet_uid, e.subject_uid,"
    " CASE WHEN json_valid(e.detail) THEN json_extract(e.detail, '$.operation_request_id') END AS request_id"
    " FROM events e INDEXED BY idx_events_subject WHERE e.kind='system'"
    " AND e.subject_uid IN (SELECT value FROM json_each(:persons))"
    " AND e.emitter=:emitter AND e.event='question_answered' AND e.host_uid=:host")


class _RecordsOnly:
    """In place of ``Outlook`` for a team whose configuration can't be read now."""

    def __init__(self, conn, root, fleet_uid):
        self.conn, self.root, self.fleet_uid = conn, root, fleet_uid

    def of(self, question):
        from ..application_questions import answer_reached

        told = answer_reached(self.conn, self.root, self.fleet_uid, question.end)[0]
        return {"bot": question.asker and question.asker.alias.rpartition("/")[2],
                "notified": told if told is True else "unknown", "waits_for": None, "later": False}


class _Team:
    """One team as it is now, read only when something asks for it. ``context`` is None when it can't be read."""

    def __init__(self, conn, root, fleet, fleet_uid):
        self.conn, self.root, self.fleet, self.fleet_uid = conn, root, fleet, fleet_uid
        self._loaded, self._running = None, {}

    def _load(self):
        from ..activation_identity import read_current_identity_bindings
        from ..active_config import resolve_active_context
        from ..application_questions import Outlook

        if self._loaded is None:
            try:
                context = resolve_active_context(root=self.root, fleet=self.fleet)
                bots = read_current_identity_bindings(self.root, self.fleet, package=context.paths.package)["bots"]
                self._loaded = context, bots, Outlook(self.conn, context, bot_uids=bots, fleet_uid=self.fleet_uid)
            except Exception:  # the records still say what was asked and answered
                self._loaded = None, {}, _RecordsOnly(self.conn, self.root, self.fleet_uid)
        return self._loaded

    @cached_property
    def _keeps_words(self):
        from .emit_api import CaptureConfigError, capture_mode, load_capture_config

        try:
            return capture_mode(load_capture_config(self.root), self.fleet) == "full"
        except CaptureConfigError:  # the answer itself says why it is refused
            return True

    def answer(self, question):
        """The answer as every read of the website shows it, with the choice it took (``chosen``), or None."""
        from ..application_questions import answer_view

        if question.state != "answered":
            return None
        return {**answer_view(question, self._load()[2]), "chosen": chosen(question)}

    def cannot_answer(self, fields):
        """``fields`` of a waiting question, with ``start_team_first`` when only a running bot could get the answer."""
        from ..application_questions import recipient, runs

        if fields["cannot_answer"] is not None or self._keeps_words:
            return fields
        context, bots, _outlook = self._load()
        if context is None:
            return fields
        bot = recipient(context.fleet.manager, bots, fields["asker_uid"])
        if bot not in self._running:
            self._running[bot] = runs(context, bot)
        return fields if self._running[bot] else {**fields, "cannot_answer": "start_team_first"}


def answerable_now(conn, root, fleet, fleet_uid, rows) -> list[dict]:
    """One team's waiting questions, each with ``cannot_answer`` as it is at this moment."""
    team = _Team(conn, root, fleet, fleet_uid)
    return [team.cannot_answer(row) for row in rows]


def waiting_answer_fields(conn, root, rows) -> None:
    """Add to each question among ``rows`` who asked it and why nobody can answer it."""
    asked = {row["event_id"]: row.pop("unread") for row in rows if row["kind"] == "question"}
    found = answer_fields(conn, asked, {name for name, unproven in asked.items() if unproven}, root=root)
    teams = {}
    for row in rows:
        if row["kind"] == "question":
            team = teams.setdefault(row["fleet_uid"], _Team(conn, root, row["fleet"], row["fleet_uid"]))
            row.update(team.cannot_answer(found[row["event_id"]]))


def task_questions(conn, task_id, *, root, host_uid, fleet, fleet_uid, waiting=()) -> dict:
    """The newest questions of one task, oldest first, each with its state and its answer. Those that wait for a
    person (``waiting``, oldest first) are always among them."""
    ids = [row[0] for row in conn.execute(_TASK_SQL, dict(task=task_id, fleet=fleet_uid, limit=SHOWN + 1))]
    others = [item for item in ids if item not in waiting][:max(0, SHOWN - len(waiting))]
    shown = [item for item in ids if item in waiting or item in others]
    shown += [item for item in reversed(waiting) if item not in ids]
    team, rows, unread = _Team(conn, root, fleet, fleet_uid), [], False
    for question in read_questions(conn, shown, root=root, host_uid=host_uid, fleet_uid=fleet_uid).values():
        if isinstance(question, TaskQueryError):
            unread = True
            continue
        who, waits = question.asker, question.state == "waiting"
        fields = {"question_id": question.question_id, "asker_uid": who and who.uid, "asker_alias": who and who.alias,
                  "choices": choices_data(question.choices), "cannot_answer": None if who or not waits else "not_proven"}
        rows.append({**(team.cannot_answer(fields) if waits else fields), "question": question.question,
                     "at": question.asked_at, "state": question.state,
                     "withdrawn_by": question.end.by.alias if question.state == "withdrawn" else None,
                     "answer": team.answer(question)})
    return {"questions": rows[::-1], "questions_window": {"limit": SHOWN, "truncated": len(ids) > SHOWN,
                                                          "unread": unread}}


def room_answers(conn, *, root, host_uid, fleet, fleet_uid) -> dict:
    """What became of one team's questions lately, newest first: those that persons answered (``answers``), and those
    that a bot took back (``taken_back``), so that a room can keep a question it showed. Only a proven end counts.
    The window is for both together."""
    refs = [row[0] for row in conn.execute(_ENDED_SQL, dict(emitter=EMITTER, fleet=fleet_uid, limit=SHOWN + 1))]
    ids = list(dict.fromkeys(ref.partition(":")[2] for ref in refs[:SHOWN] if isinstance(ref, str)))
    team, answers, taken_back, unread = _Team(conn, root, fleet, fleet_uid), [], [], False
    for question in read_questions(conn, ids, root=root, host_uid=host_uid, fleet_uid=fleet_uid).values():
        if isinstance(question, TaskQueryError):
            unread = True
            continue
        row = {"question_id": question.question_id, "task_id": question.task_id, "asked_at": question.asked_at,
               "question": question.question, "choices": choices_data(question.choices)}
        if question.state == "answered":
            answers.append({**row, "answer": team.answer(question)})
        elif question.state == "withdrawn":
            taken_back.append({**row, "by": question.end.by.alias, "at": question.end.at})
    return {"answers": answers, "taken_back": taken_back,
            "answers_window": {"limit": SHOWN, "truncated": len(refs) > SHOWN, "unread": unread}}


def answered_by(conn, msg_ids, *, root, host_uid) -> dict:
    """The question that each of these messages of persons brings an answer to, by message ID. Only what the records
    prove is in it: a request ID alone is text that anybody can choose. Two queries find the few messages that may
    carry an answer, and only for one that matches are two small files read, at every read."""
    from ..application_questions import _message_request, carries_answer

    sent = {}
    for row in _rows(conn, _SENT_SQL, dict(ids=json.dumps(list(msg_ids)), host=host_uid, emitter=MESSAGE_EMITTER)):
        request_id = row["source_ref"].removeprefix("request:")
        if _made_from_another(request_id):
            sent.setdefault((row["fleet_uid"], row["sender_uid"], request_id), []).append(row)
    if not sent:
        return {}
    found, matches = {}, {}
    for row in _rows(conn, _REQUESTS_SQL, dict(persons=json.dumps(sorted({key[1] for key in sent})),
                                               host=host_uid, emitter=EMITTER)):
        try:
            key = row["fleet_uid"], row["subject_uid"], _message_request(row["request_id"])
        except (ValueError, TypeError, AttributeError):  # nothing this owner writes
            continue
        if key in sent:
            matches[row["event_id"]] = key
    for answer in _rows(conn, "SELECT * FROM events WHERE event_id IN (SELECT value FROM json_each(?))",
                        (json.dumps(list(matches)),)):
        key = matches[answer["event_id"]]
        for message in sent[key]:  # an invented row hides no other
            try:
                question_id = answer["source_ref"].removeprefix(_REF)
                end = _end(conn, root, answer, question_id)
                if end and carries_answer(conn, root, message, key[2], question_id, answer, end):
                    found[message["msg_id"]] = question_id
            except Exception:  # not proven, and one that can't be read takes neither the others nor the room down
                continue
    return found


def _made_from_another(request_id) -> bool:
    """A cheap first look: the request of an answer's message is always made from another ID, most others are random."""
    try:
        return UUID(request_id).version == 5
    except ValueError:
        return False
