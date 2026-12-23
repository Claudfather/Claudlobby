"""A team's request answered from the workspace: what waits, the card, and the recorded answer.

The computer run's answer intent (``host_owner_setup._answer_run``) answers one request per run. Its
card is built here, only from this computer's own records: the permission, its task, the declared
project and its git repository, and the reviewer's own report naming that exact commit. Nothing on
the card comes from the website; only the permission id and the decision do.

- ``waiting`` lists what waits for an answer (the ``setup-requests`` read) and ``waiting_count`` is
  ``setup-state``'s ``team.requests_waiting``. Both come from one reading of every team
  (``_waiting_rows``), so the count is a number exactly when the list has no ``unread`` team.
- ``plan_answer`` makes the card for a yes, or the plan of a "Not yet", which has no card. It refuses in
  the run's order before any card.
- ``AnswerCard.stands`` runs when the yes arrives and again inside the recording's read: it rebuilds
  the whole card from the records and compares it with the one that was shown.
- ``answer`` records the decision under the name the team was started with, and the lead is told.

No standing grant is read or written: the decision is recorded for this one request.
"""
from contextlib import closing, contextmanager
import json
import os
import re
from types import SimpleNamespace
from uuid import uuid4

from ..git_projects import (ProjectGitError, _shared, branch_tip, merge_scope, parse_merge_target)
from ..task_state import TASK_EMITTER
from .owner_access import AccessDenied

#: The reason the decision records, for every answer given here.
REASON = "Answered from the workspace."
#: Rows the request list carries; ``more`` says there are others.
LIST_LIMIT = 20
#: ``team.requests_waiting`` stops counting here.
COUNT_CAP = 99
#: Rows ``task permission list`` prints.
CLI_LIMIT = 50
#: The most of the reviewer's report a card carries.
REVIEW_TEXT = 400
_PERMISSION_ID = re.compile(r"perm_[0-9a-f]{32}")
_REVIEWER = "reviewer"
_NO_REVIEW = {"state": "none", "by": None, "verdict": None, "text": None, "at": None}


def project_copy(project):
    """The GitHub copy a merge also updates: ``{"to": "OWNER/NAME"}`` once core keeps one for a project,
    else None. The card reserves the key; nothing sets a copy yet."""
    return None


_ANSWERS = ("CREATE TABLE IF NOT EXISTS team_answers(permission_id TEXT NOT NULL,decision TEXT NOT NULL,"
            "request_id TEXT NOT NULL,PRIMARY KEY(permission_id,decision))")


def _recorded_request_id(access, permission_id, decision):
    """The request id kept for this answer by an earlier run, or None. Reads only."""
    from .provider_signin import _names
    if not os.path.lexists(access.path):
        return None
    with access._connection() as conn:
        if "team_answers" not in _names(conn):
            return None
        row = conn.execute("SELECT request_id FROM team_answers WHERE permission_id=? AND decision=?",
                           (permission_id, decision)).fetchone()
    return None if row is None else row[0]


def _request_id(access, permission_id, decision, *, rotate=False):
    """The one request id of this answer: made at random the first time and kept on this computer, so a
    second run after a lost reply replays it and never decides twice. It is not derived from anything a
    team's bot can read, so a bot cannot take the id first with a request of its own. ``rotate`` replaces
    an id whose receipt belongs to something else."""
    with access._connection(write=True) as conn:
        conn.execute(_ANSWERS)
        if rotate:
            conn.execute("DELETE FROM team_answers WHERE permission_id=? AND decision=?", (permission_id, decision))
        conn.execute("INSERT OR IGNORE INTO team_answers VALUES(?,?,?)", (permission_id, decision, str(uuid4())))
        return conn.execute("SELECT request_id FROM team_answers WHERE permission_id=? AND decision=?",
                            (permission_id, decision)).fetchone()[0]


@contextmanager
def _snapshot(root, host_uid):
    from .db import connect_ro, db_file
    from .owner_source import admit_source
    with closing(connect_ro(db_file(root))) as conn:
        conn.execute("BEGIN")
        admit_source(conn, host_uid)
        yield conn


def _aliases(access, installation):
    """The committed teams that were started from the workspace and finished, with the name each was
    started under (the start's recorded ``messages`` alias, state ``allowed``), and every committed team:
    none where no configuration was committed yet, None where it cannot be read. Newest start wins."""
    from ..active_config import config_absent
    from .provider_signin import _names
    from .team_start import _committed, _starts
    fleets = _committed(access.root, installation, unread=None)
    if fleets is None:
        return {}, set() if config_absent(access.root) else None
    if not os.path.lexists(access.path):
        return {}, fleets
    with access._connection() as conn:
        starts = _starts(conn) if "team_starts" in _names(conn) else []
    aliases = {}
    for start in starts:
        messages = start["payload"].get("messages")
        fleet = start["payload"].get("fleet")
        if (fleet in fleets and fleet not in aliases and isinstance(messages, dict)
                and messages.get("state") == "allowed" and isinstance(messages.get("alias"), str)):
            aliases[fleet] = messages["alias"]
    return aliases, fleets


def _bindings(root, package, fleet):
    from ..activation_identity import read_current_identity_bindings
    from .owner_source import source_host_uid
    bound = read_current_identity_bindings(root, fleet, package=package)
    return source_host_uid(root), bound["fleet_uid"]


def _context(root, package, fleet, alias):
    """The task operation context of ``fleet``, with ``alias`` as the human; ``no_alias`` when core has
    no such registered person."""
    from ..active_config import resolve_active_context
    from ..operation_context import OperationContextError, bind_task_context
    try:
        return bind_task_context(resolve_active_context(root=root, fleet=fleet, package=package),
                                 operator_alias=alias)
    except OperationContextError:
        raise AccessDenied("no_alias") from None


def _short(actor):
    """A bot's short name: the id after ``bot:FLEET/``."""
    return actor.alias.rpartition("/")[2]


def _declared(ctx, requester):
    """The projects the requesting bot's team declares, by name."""
    bot = ctx.context.fleet.bots.get(_short(requester))
    return {project.name: project for project in getattr(bot, "projects", ())}


def _merge_parts(ctx, permission):
    """The (project, branch, commit) a merge request names, the project being one its team declares, else None."""
    parsed = parse_merge_target(permission.scope.target)
    if parsed is None or permission.scope != merge_scope(*parsed):
        return None
    project = _declared(ctx, permission.requester).get(parsed[0])
    return None if project is None else (project, parsed[1], parsed[2])


def _review(ctx, task, commit):
    """The reviewer's own report that names ``commit``, else none.

    Only the assignee that is the team's bot ``reviewer`` counts, on this task; a report counts only
    when its text holds the request's full commit id, and the newest such report wins. The verdict is
    the first line's ``APPROVE <commit>`` or ``CHANGES <commit>``, else ``unclear``.
    """
    reviewer = ctx.bots.get(_REVIEWER)
    if reviewer is None:
        return dict(_NO_REVIEW)
    owned = {a.assignment_id for a in task.assignments if a.assignee_uid == reviewer.uid}
    events = {event.event_id: event for event in task.history}
    for assignment in task.assignments:
        events.update({event.event_id: event for event in assignment.history})
    newest = None
    for event in events.values():
        if event.event != "progress" or event.assignment_id not in owned:
            continue
        # Only the task owner's own report counts, and it always names its sender. An event with no actor
        # comes from generic ingest, which a bot may call with any fields, so it is never a review.
        if event.emitter != TASK_EMITTER or event.actor_uid != reviewer.uid:
            continue
        try:
            summary = json.loads(event.detail or "")["summary"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(summary, str) and commit in summary and (newest is None or event.ingest_seq > newest[0].ingest_seq):
            newest = (event, summary)
    if newest is None:
        return dict(_NO_REVIEW)
    event, summary = newest
    first = summary.strip().splitlines()[0] if summary.strip() else ""
    found = re.match(r"(APPROVE|CHANGES) " + re.escape(commit) + r"(?![0-9a-f])", first)
    return {"state": "found", "by": _REVIEWER,
            "verdict": found[1].lower() if found else "unclear", "text": summary[:REVIEW_TEXT],
            "at": event.occurred_at}


class _Situation:
    """What this computer's records say about one request, read once."""

    def __init__(self, fleet, alias, ctx, permission, task, project, branch, commit, replay=False):
        self.fleet, self.alias, self.ctx, self.permission, self.task = fleet, alias, ctx, permission, task
        self.project, self.branch, self.commit, self.replay = project, branch, commit, replay


def _find(access, package, permission_id, aliases, fleets):
    """The fleet whose records hold ``permission_id`` and the permission; ``request_gone`` otherwise."""
    from ..task_permissions import read_permission
    from ..task_queries import TaskNotFoundError
    for fleet in sorted(fleets):
        try:
            host_uid, fleet_uid = _bindings(access.root, package, fleet)
        except Exception:
            continue
        with _snapshot(access.root, host_uid) as conn:
            try:
                return fleet, read_permission(conn, permission_id, root=access.root,
                                              host_uid=host_uid, fleet_uid=fleet_uid)
            except TaskNotFoundError:
                continue
    raise AccessDenied("request_gone")


def _is_ours(access, ctx, permission, alias, decision):
    """Whether ``permission`` was decided by this computer's own answer: this decision, by ``alias``, recorded
    under the request id kept for it."""
    from ..request_queries import read_request
    request_id = _recorded_request_id(access, permission.permission_id, decision)
    if request_id is None or permission.decided_by is None or permission.decided_by.alias != alias:
        return False
    try:
        saved = read_request(ctx.root, ctx.fleet_uid, request_id)
    except Exception:
        return False
    return saved.operation == "task.permission." + decision and saved.caller_uid == ctx.caller.uid


def _situation(access, package, permission_id, decision):
    """Read the request and refuse, in the run's order: ``no_team``, ``request_gone``, ``not_waiting``,
    ``no_alias``, ``request_unreadable``, ``branch_moved`` (a yes only) and ``busy``.

    A "Not yet" needs only the recorded name: it is also given to a request the computer cannot show a card
    for (the target does not parse, the branch moved, the task has closed)."""
    from ..git_update import read_update
    from ..task_operations import TaskConflictError
    from ..task_permissions import _current
    from ..task_queries import TaskQueryError, show_task
    from ..task_state import TaskStateError
    root = access.root
    aliases, fleets = _aliases(access, package.installation)
    if not aliases:
        raise AccessDenied("no_team")
    fleet, permission = _find(access, package, permission_id, aliases, fleets)
    decided = permission.state != "pending"
    if decided and permission.state != {"approve": "approved", "decline": "declined"}[decision]:
        raise AccessDenied("not_waiting")
    if fleet not in aliases:
        raise AccessDenied("no_alias" if not decided else "not_waiting")
    alias = aliases[fleet]
    ctx = _context(root, package, fleet, alias)
    if decided:
        # Already decided: only this run's own earlier answer (the same decision, under the request id this
        # computer kept for it, by this name) is answered again, so a lost reply or a lost notice is mended.
        if not _is_ours(access, ctx, permission, alias, decision):
            raise AccessDenied("not_waiting")
        return _Situation(fleet, alias, ctx, permission, None, None, None, None, replay=True)
    approve = decision == "approve"
    try:
        with _snapshot(root, ctx.host_uid) as conn:
            task = show_task(conn, permission.task_id, fleet_uid=ctx.fleet_uid).require_resolved()
            if approve:
                _current(ctx, conn, permission)
    except TaskConflictError:
        if approve:
            raise AccessDenied("not_waiting") from None  # its task closed or moved on: nothing to say yes to
        task = None
    except (TaskQueryError, TaskStateError):
        if approve:
            raise AccessDenied("request_unreadable") from None
        task = None  # "Not yet" is also given to a request whose task cannot be read
    project = branch = commit = None
    if permission.scope.action == "merge":
        parts = _merge_parts(ctx, permission)
        if parts is None:
            if approve:
                raise AccessDenied("request_unreadable")
        else:
            project, branch, commit = parts
            if approve:
                try:
                    tip = branch_tip(_shared(project), branch)
                except ProjectGitError:
                    raise AccessDenied("request_unreadable") from None
                if tip != commit:
                    raise AccessDenied("branch_moved")
                copy = project_copy(project)
                if copy is not None and copy["to"] not in permission.scope.constraints:
                    raise AccessDenied("request_unreadable")  # the request did not name the copy it would update
    try:
        record = read_update(package.installation)
    except FileNotFoundError:
        record = None
    if record is not None and (record["phase"] != "done" or record.get("health_errors")):
        raise AccessDenied("busy")
    return _Situation(fleet, alias, ctx, permission, task, project, branch, commit)


def _card(situation, expires_at):
    """The card of a yes, from ``situation``'s records alone."""
    permission, task = situation.permission, situation.task
    card = {"alias": situation.alias, "asked_by": _short(permission.requester), "expires_at": expires_at,
            "fleet": situation.fleet, "kind": permission.scope.action, "lead_words": permission.reason,
            "limits": permission.scope.constraints, "permission_id": permission.permission_id,
            "task": {"id": task.task_id, "title": task.title}}
    if permission.scope.action == "merge":
        card.update(project=situation.project.name, branch=situation.branch, commit=situation.commit,
                    review=_review(situation.ctx, task, situation.commit), copy=project_copy(situation.project))
    else:
        card["target"] = permission.scope.target
    return card


def _owner(access):
    """The owner's revision and the workspace binding's snapshot a card is made under."""
    from .owner_connected import OwnerConnected
    with access._connection() as conn:
        owner = access._grant(conn)
        if owner is None or not owner.active:
            raise AccessDenied("setup_denied")
        workspace = access.workspace()
        workspace._schema(conn)
        binding = workspace._binding(conn)
        if workspace._state(binding, owner) != "active":
            raise AccessDenied("setup_denied")
        return owner.revision, OwnerConnected._snapshot(binding)


class AnswerCard:
    """One answer as the run asks it: the card (None for "Not yet"), the plan's expiry and what it stood on."""

    def __init__(self, access, package, permission_id, decision, card, expires_at, binding, replay=False):
        self.replay = replay  # the answer was recorded by an earlier run: no card, only the notice is mended
        self.access, self.package = access, package
        self.permission_id, self.decision = permission_id, decision
        self.card, self.expires_at, self.binding = card, expires_at, binding
        self.alias = binding["alias"]

    def as_plan(self):
        return {"card": self.card, "expires_at": self.expires_at, "binding": self.binding}

    def stands(self):
        """``preview_lapsed`` unless everything the card stood on still holds, checked in order: the owner
        and workspace binding; the permission, still waiting with the same scope; its task; the whole card
        rebuilt from the records and equal to the shown one (the branch tip, a new reviewer report, the name
        and the copy all count); the runtime."""
        from ..command_result import CommandFailure
        binding = self.binding
        try:
            if _owner(self.access) != (binding["owner_revision"], binding["binding_snapshot"]):
                raise AccessDenied("preview_lapsed")
            situation = _situation(self.access, self.package, self.permission_id, self.decision)
            if (situation.permission.scope.digest != binding["scope_sha256"] or situation.alias != self.alias
                    or situation.fleet != binding["fleet"] or situation.replay != self.replay):
                raise AccessDenied("preview_lapsed")
            if self.card is not None and _card(situation, self.expires_at) != self.card:
                raise AccessDenied("preview_lapsed")
            binding["stamp"].check(self.access.root, package=self.package)
        except (AccessDenied, CommandFailure):
            raise AccessDenied("preview_lapsed") from None


def plan_answer(access, package, permission_id, decision):
    """The answer's plan: the operator gate, then the refusals, then the card of a yes (``card`` is None
    for a "Not yet"). Reads only; nothing is written."""
    from ..commands import operator_context
    from ..active_config import runtime_read_stamp
    from .owner_setup import PLAN_SECONDS
    if (not isinstance(permission_id, str) or _PERMISSION_ID.fullmatch(permission_id) is None
            or decision not in ("approve", "decline")):
        raise AccessDenied("request_unreadable")
    root = access.root
    operator_context.require_operator_context(root)
    revision, snapshot = _owner(access)
    situation = _situation(access, package, permission_id, decision)
    expires_at = access._now() + PLAN_SECONDS
    binding = {"owner_revision": revision, "binding_snapshot": snapshot, "alias": situation.alias,
               "fleet": situation.fleet, "scope_sha256": situation.permission.scope.digest,
               "stamp": runtime_read_stamp(root, package=package)}
    card = _card(situation, expires_at) if decision == "approve" and not situation.replay else None
    return AnswerCard(access, package, permission_id, decision, card, expires_at, binding, situation.replay)


def answer(access, package, plan):
    """Record the answer under the card's name, once, and tell the lead; returns ``{decision, notified}``.

    The decision is recorded for this one request: no standing grant, no mission grant. The effect
    itself is never run (the lead merges, or does the work, later). The same request id replays a
    decision recorded by an earlier run whose reply was lost. ``notified`` is true only when the lead's
    notice is confirmed received."""
    from ..application_permissions import decide_and_notify_permission
    from ..runtime_admission import RuntimeIdentity, mutation_admission, runtime_provenance
    from ..request_receipts import ReceiptConflict
    from ..task_permissions import read_permission
    root, decision = access.root, plan.decision
    binding = plan.binding
    with mutation_admission(root, identity=RuntimeIdentity.current()) as release:
        provenance = runtime_provenance(release)
        ctx = _context(root, package, binding["fleet"], plan.alias)

        def admitted(conn):
            from .owner_source import admit_source
            admit_source(conn, ctx.host_uid)
            now = read_permission(conn, plan.permission_id, root=root, host_uid=ctx.host_uid, fleet_uid=ctx.fleet_uid)
            if now.state == "pending":  # an answer already recorded replays instead
                plan.stands()

        for attempt in (0, 1):
            request_id = _request_id(access, plan.permission_id, decision, rotate=attempt == 1)
            try:
                result, notice = decide_and_notify_permission(
                    ctx, package, request_id, plan.permission_id,
                    decision=decision, scope_sha256=binding["scope_sha256"], reason=REASON, admit_read=admitted,
                    resend=plan.replay, **({"release_id": None, **provenance} if provenance else {}))
                break
            except ReceiptConflict:
                # The kept id's receipt is not this answer's (something else took the id): a new id, once.
                if attempt or plan.replay:
                    raise
    return {"decision": decision, "notified": notice == "received"}


def _waiting_rows(access, package):
    """Every team's waiting requests as (asked_at, row), newest first, from each team up to one more than
    the count shows; whether a team has others; and the names of the teams not read in full, None when the
    computer cannot say even which teams it has. A request whose work has ended or moved on is not waiting:
    nobody can approve it (``asks_for_open_work``), and ``task permission list`` is where it can still be
    declined. Reads only, and never raises: what it cannot read, it names.

    A committed team always has its identities and its database: the updater makes both before it lists
    the team. So neither missing is "nothing yet"; that is a computer with no team, or a team whose
    records hold no request.
    """
    from ..task_operations import TaskConflictError
    from ..task_permissions import WAITING_SCAN, _current, asks_for_open_work, list_waiting_permissions
    from ..task_queries import TaskQueryError
    from ..task_state import read_tasks
    root = access.root
    try:
        aliases, fleets = _aliases(access, package.installation)
    except Exception:
        fleets = None
    if fleets is None:
        return [], False, None
    rows, more, unread = [], False, []
    for fleet in sorted(fleets):
        missed = False
        try:
            host_uid, fleet_uid = _bindings(root, package, fleet)
            try:
                ctx = _context(root, package, fleet, aliases[fleet]) if fleet in aliases else None
            except AccessDenied:
                ctx = None
            with _snapshot(root, host_uid) as conn:
                items, cut, missed = list_waiting_permissions(conn, root=root, host_uid=host_uid,
                                                              fleet_uid=fleet_uid, limit=WAITING_SCAN)
                more = more or cut
                snapshot = read_tasks(conn, fleet_uid=fleet_uid, task_ids={item.task_id for item, _ in items})
                listed = 0
                for permission, asked_at in items:
                    task = snapshot.get(permission.task_id)
                    if task is None or task.state is None:  # unfinished, with a history that does not add up
                        missed = True
                        continue
                    if not asks_for_open_work(task, permission):
                        continue
                    listed += 1
                    if listed > COUNT_CAP + 1:
                        more = True
                        break
                    answerable = ctx is not None
                    if answerable:
                        try:
                            _current(ctx, conn, permission)
                        except (TaskConflictError, TaskQueryError):
                            answerable = False
                    project = None
                    if answerable and permission.scope.action == "merge":
                        parts = _merge_parts(ctx, permission)
                        answerable = parts is not None
                        project = None if parts is None else parts[0].name
                    rows.append((asked_at, {"permission_id": permission.permission_id, "fleet": fleet,
                        "kind": permission.scope.action, "asked_by": _short(permission.requester),
                        "task_title": task.title, "asked_at": asked_at, "answerable": answerable,
                        "project": project}))
        except Exception:
            missed = True
        if missed:
            unread.append(fleet)
    rows.sort(key=lambda item: item[0], reverse=True)
    return rows, more, unread


def cli_rows(conn, root, fleet, bindings):
    """``task permission list``: the selected fleet's requests nobody has answered, from the same query the
    workspace's request list uses, as (rows, more, unread): ``unread`` says that one which waits may be missing
    because it could not be read. A row carries the request, its task, the target and when it was asked, and a
    merge also its project and branch. ``open`` is false once the request's work has ended or moved on: it can
    only be declined then, so those come after all the others. Reads only."""
    from ..task_permissions import WAITING_SCAN, asks_for_open_work, list_waiting_permissions
    from ..task_state import read_tasks
    items, more, unread = list_waiting_permissions(conn, root=root, host_uid=bindings["host_uid"],
                                                   fleet_uid=bindings["fleet_uid"], limit=WAITING_SCAN)
    snapshot = read_tasks(conn, fleet_uid=bindings["fleet_uid"], task_ids={item.task_id for item, _ in items})
    rows = []
    for permission, asked_at in sorted(items, key=lambda item: item[1], reverse=True):
        task = snapshot.get(permission.task_id)
        if task is None or task.state is None:  # unfinished, with a history that does not add up
            unread = True
            continue
        row = {"permission_id": permission.permission_id, "kind": permission.scope.action,
               "asked_by": _short(permission.requester), "task_id": task.task_id, "task_title": task.title,
               "target": permission.scope.target, "asked_at": asked_at, "open": asks_for_open_work(task, permission)}
        if permission.scope.action == "merge":
            parts = _merge_parts(SimpleNamespace(context=SimpleNamespace(fleet=fleet)), permission)
            row.update(project=None if parts is None else parts[0].name, branch=None if parts is None else parts[1])
        rows.append(row)
    rows.sort(key=lambda row: not row["open"])
    return rows[:CLI_LIMIT], more or len(rows) > CLI_LIMIT, unread


def waiting(access, package):
    """The ``setup-requests`` answer: at most 20 waiting requests, newest first, with no scope, reason or
    review text: the card shows those, and of them ``/api/waiting`` shows the target. ``unread`` names the teams that could not be
    read in full, so more may wait than is listed; None when the computer cannot say even which teams it
    has."""
    rows, more, unread = _waiting_rows(access, package)
    return {"version": 1, "requests": [row for _, row in rows[:LIST_LIMIT]],
            "more": more or len(rows) > LIST_LIMIT, "unread": unread}


def waiting_count(access, package):
    """``team.requests_waiting``: how many requests wait, up to 99; None, "can't tell", unless every team
    was read in full."""
    rows, _, unread = _waiting_rows(access, package)
    return min(len(rows), COUNT_CAP) if unread == [] else None
