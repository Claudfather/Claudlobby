"""How a project stands: what waits for a person, its open goals with their next step, who has each task, what ended.

``project show`` prints it below what the configuration says. It only reads, and each fact comes from the reader that
already has it: the goals from the registry of ``workstream list``, the tasks from the one of ``workstream show``. A
goal that ``workstream prune`` archived is in neither, and still gives its tasks their project. It asks GitHub nothing,
so a pull request is shown by its address alone.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re

from .goal_tasks import read_goal
from .plain_words import local_zone, visible
from .plane.queries import FLEET_WORKSTREAM_PROJECTS_SQL
from .plane.time import instant_key
from .task_state import read_tasks
from .workstream_operations import TASK_WORKSTREAM_ID

#: The most goals, open tasks and ended tasks that are shown.
GOALS, OPEN, ENDED = 5, 10, 3
#: The characters of a line, and the least that is left of a title or of a person's words when they are cut to fit in.
WIDTH, LEAST = 80, 20


def read_project(conn, key: str, *, registry, root, host_uid, fleet_uid) -> dict:
    """The goals and tasks of the project *key*, as ``--json`` shows them.

    *conn* is inside a read transaction, and *registry* gives the team's workstreams for the tasks read in it. A task
    goes by the project recorded on it, else by its goal's. A goal that names no project goes by its tasks', and so
    can stand in two."""
    team = read_tasks(conn, fleet_uid=fleet_uid)
    streams = registry(team.tasks)
    named = {wid: project for wid, project in conn.execute(FLEET_WORKSTREAM_PROJECTS_SQL, (fleet_uid,)) if project}
    projects = {task.task_id: task.project_key or named.get(task.workstream_id) for task in team.tasks}
    here = {task_id for task_id, project in projects.items() if project == key}
    goals = [row for wid, row in streams.items()
             if not TASK_WORKSTREAM_ID.fullmatch(wid) and row["status"] in ("active", "blocked")
             and (row["project"] == key or row["project"] is None and here.intersection(row["task_ids"]))]
    goals.reverse()  # the registry has the oldest first, and its times have whole seconds
    goals.sort(key=lambda row: (_waits(row), row["last_progress_ts"], row["opened_ts"]), reverse=True)

    found = read_goal(conn, here, root=root, host_uid=host_uid, fleet_uid=fleet_uid, newest=ENDED, held=team)
    still = [row for row in found["tasks"] if row["group"] != "ended"]
    rows = still[:OPEN] + [row for row in found["tasks"] if row["group"] == "ended"]
    for row in rows:
        row["pull_requests"] = [{"url": pull["url"]} for pull in row["pull_requests"]]
    return {"state": "read", "reason": None,
            "goals": [{"workstream_id": row["id"], "title": row["title"], "next": row["next"], "status": row["status"],
                       "waiting_on": row.get("waiting_on"), "blocked_note": row.get("blocked_note"),
                       "tasks": len(row["task_ids"]), "open_task_ids": row["open_task_ids"]} for row in goals[:GOALS]],
            "tasks": rows, "counts": {"goals": len(goals), "goals_waiting": sum(map(_waits, goals)), **found["counts"]},
            "left_out": {"goals": len(goals[GOALS:]), "open": len(still[OPEN:]), "ended": found["left_out"]},
            "open_without_project": sum(task.terminal_event is None and projects[task.task_id] is None
                                        for task in team.tasks)}


def _waits(goal: dict) -> bool:
    """Whether the goal waits for a person, as its lead declared it."""
    return goal["status"] == "blocked" and (goal.get("waiting_on") or "").startswith("human:")


def project_lines(work: dict, fleet: str) -> list[str]:
    """A line for each goal and task, under the words of its group."""
    if work["state"] != "read":
        return [f"How it stands can't be read: {visible(work['reason'])}."]
    counts, left, lines = work["counts"], work["left_out"], []

    def group(words, number, rows):
        if number:
            lines.append(f"{words}: {number}")
            lines.extend(rows)

    def tasks(name):
        return [line for row in work["tasks"] if row["group"] == name for line in _task(row, fleet)]

    group("waits for a person", counts["goals_waiting"] + counts["waiting"], [
        _line(goal["workstream_id"], last=(f"the goal waits for {visible(goal['waiting_on'])}: ",
                                           goal["blocked_note"] or "(its note is not on record)"))
        for goal in work["goals"] if _waits(goal)] + tasks("waiting"))
    group("open goals", counts["goals"], [
        _line(goal["workstream_id"], title=None if _says_its_title(goal) else goal["title"], fixed=[_progress(goal)],
              last=("next: ", goal["next"]) if goal["next"] else ("no next step", "")) for goal in work["goals"]])
    for name, words in (("in_work", "in work"), ("queued", "queued"), ("unresolved", "unresolved"), ("ended", "ended")):
        group(words, counts[name], tasks(name))
    if not lines:
        lines.append("No goal and no task is recorded for it.")
    if work["open_without_project"]:
        lines.append(f"open tasks that name no project: {work['open_without_project']}. All: claudlobby task list")
    rest = [f"{left['goals']} goal{'s' * (left['goals'] > 1)} (claudlobby workstream list)"] if left["goals"] else []
    ones = [f"{left[name]} {name}" for name in ("open", "ended") if left[name]]
    if ones:
        rest.append(f"{' and '.join(ones)} task{'s' * (left['open'] + left['ended'] > 1)} "
                    "(claudlobby task list --state all)")
    return lines + ([f"not shown: {', '.join(rest)}"] if rest else [])


def _says_its_title(goal: dict) -> bool:
    """Whether the goal's ID has every word of its title, as one that was made from it: the line needs it only once."""
    words = set(re.findall(r"\w+", goal["title"].lower()))
    return bool(words) and words <= set(re.findall(r"\w+", goal["workstream_id"].lower()))


def _progress(goal: dict) -> str:
    every = goal["tasks"]
    return f"{every - len(goal['open_task_ids'])} of {every} ended" if every else "no task yet"


def _task(row: dict, fleet: str) -> list[str]:
    """The task's line. Below it when it waits for a person, its ID and the one that the answer takes: the question's
    or the request's."""
    who = visible(row["holder_alias"].removeprefix(f"bot:{fleet}/")) if row["holder_alias"] else "nobody"
    unread = ["not every request for a yes can be read"] if row["requests_unread"] else []
    if row["group"] == "ended":
        return [_line(title=row["title"], fixed=[f"{row['state']} {day(row['ended_at'])}", _work(row)])]
    if row["group"] == "unresolved":
        return [_line(title=row["title"], fixed=["its record doesn't add up"])]
    if row["group"] != "waiting":
        state = f", {row['state']}" if row["holder_alias"] else ""
        return [_line(title=row["title"], fixed=[f"{who} since {day(row['since'])}{state}", *unread])]
    waits = row["waits_for_person"]
    first, many = waits[0], f" (1 of {len(waits)})" if len(waits) > 1 else ""
    asks, answer = (
        ((f"question{many}: ", first["question"] or "(its words are not on record)"), first["question_id"])
        if first["kind"] == "question" else
        ((f"asks to {first['kind']}{many}: {visible(first['target'])}", ""), first["permission_id"]))
    return [_line(title=row["title"], fixed=[who, *unread], last=asks), f"    {row['task_id']} | {answer}"]


def _work(row: dict) -> str:
    """The newest pull request of an ended task, as it was recorded, or its merge in a project kept on this computer."""
    pulls = [visible(pull["url"]) for pull in row["pull_requests"]] + [
        f"merged into main of {visible(one['project'])} at {one['commit'][:12]}" for one in row["merges"]]
    if not pulls:
        return "a report can't be read" if row["reports_unread"] else "no pull request"
    return pulls[-1] + (f" and {len(pulls) - 1} more" if len(pulls) > 1 else "")


def _line(*names: str, title: str | None = None, fixed=(), last: tuple[str, str] = ("", "")) -> str:
    """One line. The title and the words after *last*'s first part are cut to fit into ``WIDTH``, and nothing else is: a
    line with a long ID, a long address or a long target of a request is longer."""
    parts = [*names, "", *fixed] if title is not None else [*names, *fixed]
    ends = [last[0]] if last != ("", "") else []
    room = WIDTH - 2 - len(" | ".join([*parts, *ends]))
    words = visible(last[1])
    if title is not None:
        title = title if title.strip() else "(no title)"
        shown = _fit(title, max(LEAST, room - min(len(words), max(LEAST, room // 2))))
        parts[len(names)] = shown
        room -= len(shown)
    if ends:
        parts.append(last[0] + _fit(last[1], max(LEAST, room)))
    return "  " + " | ".join(parts)


def _fit(text: str, limit: int) -> str:
    """*text* with its control characters written out, cut between two of its own so that it has *limit* at most."""
    if len(visible(text)) <= limit:
        return visible(text)
    text = text[:limit]
    while len(visible(text)) >= limit:
        text = text[:-1]
    return visible(text).rstrip() + "…"


def day(recorded: str | None) -> str:
    """The day of a recorded time where this computer stands."""
    key = instant_key(recorded) if recorded else None
    if key is None:
        return visible(recorded or "unknown")
    try:
        zone = local_zone()
    except (OSError, ValueError):
        zone = timezone.utc
    try:
        return datetime.fromisoformat(key.replace("Z", "+00:00")).astimezone(zone).strftime("%Y-%m-%d")
    except OverflowError:  # the first or the last year, where the zone's own time falls outside the calendar
        return visible(recorded)
