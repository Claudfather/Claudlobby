"""How far a goal is: its tasks, who has each, its pull request, and first what waits for a person.

``workstream show`` prints it. It only reads, and each fact comes from the reader that already has it: the tasks from
the reducer, a pull request's link and state from the readers of ``task list --merged``, the merge of a project that is
kept on this computer from its own record, an open question from the reader of ``fleet inbox``, a request for a yes
from the one of ``task permission list``.
"""

from __future__ import annotations

from dataclasses import replace
import json
import sqlite3

from . import review_queries
from .finished_tasks import shortened
from .plain_words import visible
from .plane.time import instant_key
from .project_latest import recorded_merges
from .task_permissions import list_task_permissions, read_task_requests
from .task_queries import TaskQueryError
from .task_questions import waiting_questions
from .task_state import read_tasks

#: How many ended tasks are shown, the newest ones. Every task that has not ended is shown.
ENDED = 10
#: The longest title of a task, and the longest question or target of a request, in characters.
TITLE, WORDS = 100, 160
#: The groups in the order they are shown, and the words over each.
_GROUPS = {"waiting": "waits for a person", "in_work": "in work", "queued": "queued", "unresolved": "unresolved",
           "ended": "ended"}


def read_goal(conn, task_ids, *, root, host_uid, fleet_uid, every=False, newest=ENDED, held=None) -> dict:
    """The goal's tasks as ``--json`` shows them, with the pull requests not asked about yet (``ask_github``).

    *conn* is inside a read transaction. ``every`` shows all the ended ones too, not only the ``newest``. ``held`` is
    the team's tasks when the caller has read them in that transaction.
    """
    given, conn.row_factory = conn.row_factory, sqlite3.Row  # the readers below name their columns
    try:
        snapshot = (read_tasks(conn, fleet_uid=fleet_uid, task_ids=task_ids) if held is None else
                    replace(held, tasks=tuple(task for task in held.tasks if task.task_id in task_ids)))
        return _read(conn, snapshot, root=root, host_uid=host_uid, fleet_uid=fleet_uid,
                     newest=None if every else newest)
    finally:
        conn.row_factory = given


def _read(conn, snapshot, *, root, host_uid, fleet_uid, newest) -> dict:
    asked, _ = waiting_questions(conn, snapshot, root=root)
    questions: dict[str, list] = {}
    for one in asked:
        questions.setdefault(one.task_id, []).append(
            {"kind": "question", "question_id": one.event_id, "question": shortened(one.question, WORDS)})

    ended = [task for task in snapshot.tasks if task.state is not None and not task.open]
    ended.sort(key=lambda task: (instant_key(task.terminal_event.occurred_at) or "", task.terminal_event.ingest_seq),
               reverse=True)
    shown = sorted((task for task in snapshot.tasks if task.state is None or task.open),
                   key=lambda task: (task.ingest_seq, task.task_id)) + ended[:newest]
    requests = _requests(conn, shown, root=root, host_uid=host_uid, fleet_uid=fleet_uid)
    merges = _merges(conn, root, shown)

    rows = []
    for task in shown:
        wanted, unread = requests[task.task_id]
        waits = questions.get(task.task_id, []) + wanted
        held, end = task.current_assignment, task.terminal_event
        links, damaged = review_queries.task_report_links(conn, task.task_id, fleet_uid)
        rows.append({
            "task_id": task.task_id, "title": shortened(task.title, TITLE), "group": _group(task, waits),
            "state": task.state, "holder_alias": held and held.assignee_uid,
            "since": _since(task) if task.open else None,
            "ended_at": end and end.occurred_at, "ended_by_alias": end and end.actor_uid,
            "waits_for_person": waits, "requests_unread": unread,
            "pull_requests": [{"url": url, "state": "unknown"} for url in links],
            "merges": merges.get(task.task_id, []), "reports_unread": damaged})
    uids = [row[key] for row in rows for key in ("holder_alias", "ended_by_alias") if row[key]]
    names = {uid: alias for uid, alias in conn.execute(
        "SELECT uid, alias FROM identity_registry WHERE uid IN (SELECT value FROM json_each(?))", (json.dumps(uids),))}
    for row in rows:
        for key in ("holder_alias", "ended_by_alias"):
            row[key] = names.get(row[key], row[key])
    rows.sort(key=lambda row: list(_GROUPS).index(row["group"]))

    counts = {"tasks": len(snapshot.tasks), **{group: sum(row["group"] == group for row in rows) for group in _GROUPS}}
    left_out = len(ended) - counts["ended"]
    counts["ended"] = len(ended)
    return {"tasks": rows, "counts": counts, "left_out": left_out}


def _since(task) -> str:
    """When the one who holds the task got it, or since when nobody has it: it was given back, or only admitted."""
    if task.current_assignment:
        return task.current_assignment.occurred_at
    back = [given.terminal_event for given in task.assignments if given.terminal_event]
    return max(back, key=lambda event: event.ingest_seq).occurred_at if back else task.occurred_at


def _group(task, waits) -> str:
    if task.state is None:
        return "unresolved"
    if not task.open:
        return "ended"
    return "waiting" if waits else "in_work" if task.current_assignment else "queued"


def _requests(conn, tasks, *, root, host_uid, fleet_uid) -> dict[str, tuple[list[dict], bool]]:
    """For each task the requests that wait for a yes and can still get one, and whether some could not be read."""
    found = {}
    read = read_task_requests(conn, [task.task_id for task in tasks], host_uid=host_uid, fleet_uid=fleet_uid)
    for task in tasks:
        waits, unread = [], False
        try:
            items, unread = ((), False) if task.blockers else list_task_permissions(
                conn, task.task_id, root=root, host_uid=host_uid, fleet_uid=fleet_uid, task=task, requests=read)
        except TaskQueryError:
            items, unread = (), True
        for item in items:
            if item["state"] == "unavailable":
                unread = True
            elif item["state"] == "pending" and item["open"]:
                waits.append({"kind": item["scope"]["action"], "permission_id": item["permission_id"],
                              "target": shortened(item["scope"]["target"], WORDS)})
        found[task.task_id] = (waits[::-1], unread)
    return found


def _merges(conn, root, tasks) -> dict[str, list[dict]]:
    """What was merged for these tasks in projects that are kept on this computer. A record that doesn't name all
    three of a merge is no merge that can be shown."""
    named = ("project", "branch", "commit")
    ids, merges = {task.task_id for task in tasks}, {}
    if ids:
        for one in recorded_merges(conn, root, after=min(task.ingest_seq for task in tasks) - 1,
                                   wanted=lambda merge: merge["task_id"] in ids and {*named} <= merge.keys()):
            merges.setdefault(one["task_id"], []).append({key: one[key] for key in named})
    return merges


def ask_github(found: dict) -> None:
    """Fill in the state of every pull request that is shown, asked of GitHub within one time limit for all of them."""
    links = [[pull["url"] for pull in row["pull_requests"]] for row in found["tasks"]]
    for row, pulls in zip(found["tasks"], review_queries.pr_outcomes_by_task(links)):
        row["pull_requests"] = pulls


def goal_lines(found: dict, fleet: str) -> list[str]:
    """A line for each task under the words of its group."""
    counts, lines = found["counts"], []
    if not counts["tasks"]:
        return ["no tasks yet"]
    lines.append(f"{counts['ended']} of {counts['tasks']} tasks ended")
    for group, words in _GROUPS.items():
        if counts[group]:
            lines.append(f"{words}: {counts[group]}")
            lines += ["  " + _line(row, fleet) for row in found["tasks"] if row["group"] == group]
    if any(pull["state"] == "unknown" for row in found["tasks"] for pull in row["pull_requests"]):
        lines.append(f'"unknown": GitHub did not say within {review_queries.PR_OUTCOME_BUDGET_S} seconds '
                     "whether it is merged")
    return lines


def left_out_line(found: dict, goal: str) -> list[str]:
    if not found["left_out"]:
        return []
    ended = found["counts"]["ended"]
    return [f"{ended - found['left_out']} of {ended} ended tasks shown. All: claudlobby workstream show {goal} --all"]


def _line(row: dict, fleet: str) -> str:
    def name(alias):
        return visible(alias.removeprefix(f"bot:{fleet}/")) if alias else "unknown"

    parts = [f"{row['task_id']} {visible(row['title']) if (row['title'] or '').strip() else '(no title)'}"]
    if row["group"] == "unresolved":
        parts.append("its record doesn't add up")
    elif row["group"] == "ended":
        parts.append(f"{row['state']} by {name(row['ended_by_alias'])}")
    else:
        parts.append(f"{name(row['holder_alias'])}, {row['state']}" if row["holder_alias"] else "nobody")
    work = ([review_queries.pr_words(row["pull_requests"])] if row["pull_requests"] else []) + [
        f"merged into main of {visible(one['project'])}: {visible(one['branch'])} at {one['commit'][:12]}"
        for one in row["merges"]]
    if work:
        parts.append(", ".join(work))
    if row["reports_unread"]:
        parts.append("a report can't be read, so a pull request may be missing")
    elif not work and row["group"] != "unresolved" and row["state"] != "queued":
        parts.append("no pull request")
    for one in row["waits_for_person"]:
        if one["kind"] == "question":
            parts.append(f"question {one['question_id']}: "
                         + (visible(one["question"]) if one["question"] else "(its words are not on record)"))
        else:
            parts.append(f"asks to {one['kind']} {one['permission_id']}: {visible(one['target'])}")
    if row["requests_unread"]:
        parts.append("not every request for a yes can be read")
    return " | ".join(parts)
