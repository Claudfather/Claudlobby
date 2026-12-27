"""What a team works toward, for its task list and for one task: the goals somebody opened by name (``workstream open``).

Every task also gets a workstream of its own. Nobody set that one as a goal, so it is never one here.
"""
from ..finished_tasks import shortened
from ..task_state import TaskStateError, read_moves, read_tasks, tasks_by_workstream

#: The most goals a list shows, and how many of the newest it looks at for the open ones among them.
SHOWN, LOOKED = 20, 100
#: The longest title it shows, in characters, and the most open tasks it names for one goal. Nothing limits either.
TITLE, OPEN = 300, 200

#: The ID of a task's own workstream (``workstream_operations.TASK_WORKSTREAM_ID``), as SQLite matches it.
OWN = "ws_" + "[0-9a-f]" * 32
_NAMED = f" WHERE w.fleet_uid = ? AND w.workstream_id NOT GLOB '{OWN}'"


def open_goals(conn, fleet_uid: str) -> dict:
    """``goals``, newest first, and ``more_goals`` when there may be others; ``goals`` is None when they can't be read."""
    from ..task_operations import workstream_closed

    rows = conn.execute("SELECT w.workstream_id, w.title, i.alias FROM workstreams w LEFT JOIN identity_registry i"
                        " ON i.uid = w.opened_by_uid" + _NAMED + " ORDER BY w.ingest_seq DESC LIMIT ?",
                        (fleet_uid, LOOKED + 1)).fetchall()
    goals, more = [], len(rows) > LOOKED
    try:
        moves = read_moves(conn, fleet_uid=fleet_uid) if rows else ()
        held = tasks_by_workstream(conn, fleet_uid=fleet_uid, workstream_ids=[row[0] for row in rows], moves=moves)
        for goal, title, by in rows[:LOOKED]:
            if workstream_closed(conn, fleet_uid=fleet_uid, workstream_id=goal, moves=moves,
                                 held=held[goal]) is not None:
                continue
            if len(goals) == SHOWN:
                more = True
                break
            ids = held[goal][0]
            tasks = read_tasks(conn, fleet_uid=fleet_uid, task_ids=ids, moves=moves).tasks if ids else ()
            goals.append({"id": goal, "title": shortened(title, TITLE), "by_alias": by, "tasks": len(tasks),
                          "done": sum(task.state == "completed" for task in tasks),
                          "open_task_ids": [task.task_id for task in tasks if task.terminal_event is None][-OPEN:]})
    except TaskStateError:
        return {"goals": None, "more_goals": False}
    return {"goals": goals, "more_goals": more}


def goal_of(conn, fleet_uid: str, workstream_id: str | None) -> dict | None:
    """The goal a task with this ``workstream_id`` is part of, also once it is closed; None for a task that has none."""
    row = conn.execute("SELECT w.workstream_id, w.title FROM workstreams w" + _NAMED + " AND w.workstream_id = ?",
                       (fleet_uid, workstream_id)).fetchone()
    return row and {"id": row[0], "title": shortened(row[1], TITLE)}
