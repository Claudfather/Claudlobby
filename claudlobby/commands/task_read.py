"""Public read-only task and assignment commands over the canonical query owner."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
from functools import partial
import shlex
import sqlite3

from ..command_result import CommandFailure, CommandOutput
from ..plain_words import visible
from ..reference_hints import note_prefix

_PR_STATE_LABELS = {"closed_unmerged": "closed without merging"}
MATCH_PAGE = 50  # the most tasks a `--match` page holds


def _own_fields(record, *nested) -> dict:
    """`asdict(record)` without the named nested fields, which are never copied."""
    own = asdict(replace(record, **dict.fromkeys(nested)))
    for name in nested:
        del own[name]
    return own


def _event_id(event) -> str | None:
    return event.event_id if event else None


def _assignment_record(assignment) -> dict:
    """The assignment's own fields; its closing event is named by ID."""
    record = _own_fields(assignment, "history", "terminal_event")
    record["terminal_event_id"] = _event_id(assignment.terminal_event)
    return record


def _task_record(task) -> dict:
    """The task's own fields and one `_assignment_record` per assignment; the
    current assignment and the closing event are named by ID."""
    record = _own_fields(task, "current_assignment", "assignments", "history", "terminal_event")
    current = task.current_assignment
    record.update(assignments=[_assignment_record(item) for item in task.assignments],
                  current_assignment_id=current.assignment_id if current else None,
                  terminal_event_id=_event_id(task.terminal_event))
    return record


def _event_ledger(*tasks) -> list[dict]:
    """Every event the read carries, once, ordered by (ingest_seq, event_id): each
    task's history, each assignment's history and every closing event, so each
    `terminal_event_id` resolves in the ledger. An event two tasks hold, such as
    one recorded under another task's assignment, appears once."""
    events = {}
    for task in tasks:
        found = [*task.history, task.terminal_event]
        for item in task.assignments:
            found += [*item.history, item.terminal_event]
        for event in found:
            if event is not None:
                events.setdefault(event.event_id, event)
    return [asdict(event) for event in sorted(events.values(), key=lambda e: (e.ingest_seq, e.event_id))]


def _task_page(tasks) -> dict:
    """A page of tasks, as task list and the inbox's work print it: one `_task_record`
    per task, plus `events`, where each event the page's tasks hold appears once."""
    return {"items": [_task_record(task) for task in tasks], "events": _event_ledger(*tasks)}


def _assignment_show_data(view) -> dict:
    """Assignment show: the shown assignment and its task as records that name
    events by ID, plus `events`, where each recorded event appears once."""
    return {"assignment": _assignment_record(view.assignment), "task": _task_record(view.task),
            "events": _event_ledger(view.task)}


def _names(conn, uids, bots: dict) -> dict:
    """uid to name: a bot of the team by its ID there, anybody else in ``uids`` by the name on record."""
    import json

    names = {uid: name for name, uid in bots.items()}
    unnamed = sorted(set(uids) - set(names))
    if unnamed:  # a person, or a bot that is no longer on the team
        names.update(conn.execute("SELECT uid, alias FROM identity_registry WHERE uid IN (SELECT value FROM "
                                  "json_each(?))", (json.dumps(unnamed),)).fetchall())
    return names


def _recorded_clock():
    """Writes a recorded time as `host job status` writes one, in this computer's zone, else as recorded."""
    from datetime import datetime, timezone

    from ..plain_words import local_zone, when
    from ..plane.time import instant_key

    try:
        zone = local_zone()
    except (OSError, ValueError):
        zone = timezone.utc

    def clock(recorded: str) -> str:
        key = instant_key(recorded)
        if key:
            try:
                return when(datetime.fromisoformat(key.replace("Z", "+00:00")), zone)
            except OverflowError:  # year 9999 or 1, where the zone's own time falls outside the calendar
                pass
        return visible(recorded)

    return clock


def _deadline(held, clock, now: str) -> str:
    """The deadline of the assignment that holds a task, with "late" once ``now`` has reached it."""
    from ..plane.time import instant_key

    if held.expected_by is None:
        return "—"
    key = instant_key(held.expected_by)
    return clock(held.expected_by) + (" late" if key and key <= now else "")


def _match_words(args) -> tuple[str, ...]:
    """The words of `--match`, once what it can't be used with is refused. No refusal says what was typed."""
    from .. import task_match

    words = task_match.words_in(args.match)
    if not words:
        raise CommandFailure("invalid_argument", "--match needs at least one word")
    for given, other in ((args.since is not None, "--since"), (args.merged, "--merged")):
        if given:
            raise CommandFailure("invalid_argument", f"--match and {other} can't be used together")
    if args.limit is not None and not 1 <= args.limit <= MATCH_PAGE:
        raise CommandFailure("invalid_argument", f"with --match, --limit is 1 to {MATCH_PAGE}")
    return words


def _match_lines(args, page, lines: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What `--match` says: each task's line with where the words are, or that no task holds them; then what was
    searched, whether this page covers only part of it, and that the list goes on."""
    from .. import task_match

    clock = _recorded_clock()
    lines = tuple(f"{line}\t{task_match.told(page.found[task.task_id], lambda at: clock(at)[:10])}"
                  for line, task in zip(lines, page.items))
    if not lines:
        further = "" if args.cursor is None else "further "
        lines = (f"No {further}task holds all the words of --match.",)
    if page.unkept:
        lines += (("1 task that this page searched has a text" if page.unkept == 1 else
                   f"{page.unkept} tasks that this page searched have texts")
                  + " that the record does not keep, which can't be searched.",)
    given = " ".join(f"{flag} {visible(value)}" for flag, value in (
        ("--state", None if args.state == "all" else args.state), ("--bot", args.bot), ("--as-of", args.as_of))
        if value is not None)
    tasks = f"{page.searched} task{'' if page.searched == 1 else 's'}"
    scope = (f"{tasks} that match{'es' if page.searched == 1 else ''} {given}" if given
             else f"{tasks} in every state")
    # A later page, or one with more behind it, covers only part of these tasks.
    partly = args.cursor is not None or page.next_cursor is not None
    end = (("This page covers part of the " if partly else "Searched ")
           + f"{scope}: titles, requests, reports, questions and reasons. Answers to questions, comments, "
           "delivered instructions, and the reasons of a move or a permission, are not searched."
           + (" The list goes on." if page.next_cursor else ""))
    return lines, (end,)


def _none_listed(args, fleet: str) -> str:
    """That `task list` has no task to show, naming the filters that were given. The default list is of open tasks."""
    what = "open task" if args.state == "open" else "task"
    given = " ".join(f"{flag} {visible(value)}" for flag, value in (
        ("--state", None if args.state == "open" else args.state), ("--bot", args.bot), ("--since", args.since),
        ("--as-of", args.as_of)) if value is not None)
    if args.cursor is None and not given:
        return f"No open tasks in fleet {fleet}."
    further = "" if args.cursor is None else "further "
    return f"No {further}{what} in fleet {fleet}" + (f" matches {given}." if given else ".")


def _since_window(typed: str, cursor: str | None) -> tuple[str, str | None]:
    """The moment a `--since` list begins at and, when *typed* is a time back from now, *typed* as its window. A later
    page takes the moment from its cursor: counting back again would move the window between the pages."""
    from ..plane.time import SINCE_FORMS, instant_key, moment_back
    back = moment_back(typed)
    if back is not None:
        from ..task_queries import cursor_since
        return cursor_since(cursor) or instant_key(back.isoformat()), typed
    if instant_key(typed) is None:
        raise CommandFailure("invalid_argument", SINCE_FORMS)
    return typed, None


def _command(root, fleet: str, *words: str) -> str:
    """A command about *fleet*, written for a shell; without a *root*, it finds the one of the place it is run in."""
    return shlex.join(["claudlobby", *(() if root is None else ("--root", str(root))), "--fleet", fleet, *words])


def _issue_lines(destination, issues, moment: str | None) -> tuple[str, ...]:
    """That the team's record has *issues*, how many of them are blocking, and the command that shows them; nothing
    without any. They are the whole team's on every page: a task that can't be resolved is in no state's list."""
    if not issues:
        return ()
    blocking = sum(issue.blocking for issue in issues)
    then = () if moment is None else ("--as-of", moment)
    command = _command(destination.paths.root, destination.fleet.name, "task", "list", "--state", "all", *then, "--json")
    return (f"The whole team's record, not only this list, has {len(issues)} issue{'' if len(issues) == 1 else 's'} "
            f"({blocking or 'none'} blocking).",
            f"inspect {command}")


def _list_lines(conn, tasks, bots: dict, moment: str | None) -> tuple[str, ...]:
    """A line a task, tab-separated: ID, state, who holds it, since when, its deadline and title.

    Who reads "nobody" where an open task waits for somebody, "unknown" where the task is unresolved, so that
    the record does not say, and "—" where it is finished.

    Times are written as `host job status` writes them, in this computer's zone. A deadline is late at ``moment``,
    the time `--as-of` asks about, or else now.
    """
    from datetime import datetime, timezone

    from ..plane.time import instant_key

    names = _names(conn, (task.current_assignment.assignee_uid for task in tasks if task.current_assignment), bots)
    now = instant_key(moment or datetime.now(timezone.utc).isoformat())
    clock = _recorded_clock()

    lines = []
    for task in tasks:
        held = task.current_assignment
        who = "unknown" if task.state is None else "nobody" if task.open else "—"
        since = due = "—"
        if held:
            who = visible(names.get(held.assignee_uid, held.assignee_uid))
            since = clock(held.occurred_at)
            due = _deadline(held, clock, now)
        lines.append("\t".join((task.task_id, task.state or "unresolved", who, f"since {since}", f"due {due}",
                                visible(task.title))))
    return tuple(lines)


def _reported(event) -> bool:
    """Whether a task's event is a report, as `assignment progress` and its like record one."""
    from ..task_state import TASK_EMITTER

    return event.emitter == TASK_EMITTER and (event.source_ref or "").startswith("report:")


def _last_report(history):
    return max(filter(_reported, history), key=lambda event: event.ingest_seq, default=None)


def _one_line(event) -> str:
    """The words an event was recorded with, as one line, cut as `task list --since` cuts them."""
    from ..finished_tasks import SUMMARY, shortened, words_of

    text, state = words_of(event)
    return visible(" ".join((f"(result {state})" if text is None else shortened(text, SUMMARY)).split()))


def _who(names: dict):
    """Writes a uid as its name in ``names``, else as it is, and "unknown" where the record does not say who."""
    def who(uid) -> str:
        return visible(names.get(uid, uid)) if uid else "unknown"

    return who


def _held(held, who, clock) -> str:
    """Who holds an open assignment, since when and until when."""
    from datetime import datetime, timezone

    from ..plane.time import instant_key

    now = instant_key(datetime.now(timezone.utc).isoformat())
    return f"{who(held.assignee_uid)}\tsince {clock(held.occurred_at)}\tdue {_deadline(held, clock, now)}"


def _holder_line(label: str, task, who, clock) -> str:
    """Who holds a task that has not ended, or "nobody", or "unknown" where the record does not say."""
    if task.current_assignment:
        return f"{label}\t{_held(task.current_assignment, who, clock)}"
    if task.state is None:
        open_ones = sum(item.current for item in task.assignments)
        return f"{label}\tunknown" + (f"\t{open_ones} assignments are open" if open_ones > 1 else "")
    return f"{label}\tnobody"


def _ended_line(word: str, end, who, clock) -> str:
    line = f"ended\t{word}\t{clock(end.occurred_at)}\tby {who(end.actor_uid)}"
    if not _reported(end):  # a cancellation or a handover: its reason is on no report line
        line += f"\t{_one_line(end)}"
    return line


def _report_line(report, who, clock) -> str:
    return f"report\t{clock(report.occurred_at)}\t{who(report.actor_uid)}\t{_one_line(report)}"


def _show_lines(conn, task, bots: dict) -> tuple[str, ...]:
    """What `task show` prints for a person under its first line, tab-separated: who holds the task or how it
    ended, then the last report recorded on it, from any of its assignments.

    Where the record does not say who, it reads "unknown". A report's words are one line, cut as `task list
    --since` cuts them.
    """
    held, end = task.current_assignment, task.terminal_event
    report = _last_report(task.history)
    names = _names(conn, (uid for uid in (held and held.assignee_uid, end and end.actor_uid,
                                           report and report.actor_uid) if uid), bots)
    who, clock = _who(names), _recorded_clock()

    line = _ended_line(task.state, end, who, clock) if end else _holder_line("holder", task, who, clock)
    if not report:
        return (line,)
    return (line, _report_line(report, who, clock))


#: How `assignment show` words an ending whose recorded name is another word.
_ENDING_WORDS = {"cancelled": "withdrawn", "returned_blocked": "returned"}


def _assignment_lines(conn, view, bots: dict) -> tuple[str, ...]:
    """What `assignment show` prints for a person under its first line, tab-separated: the task's title, who holds
    this assignment, or who held it and how it ended, then the last report recorded on this assignment.

    Where the task went on after the assignment ended, a line says who holds the task now: "nobody" while it
    waits, "unknown" where the record does not say, and "—" once the task has ended too.
    """
    assignment, task = view.assignment, view.task
    end, successor = assignment.terminal_event, task.current_assignment
    report = _last_report(assignment.history)
    names = _names(conn, (uid for uid in (assignment.assignee_uid, successor and successor.assignee_uid,
                                           end and end.actor_uid, report and report.actor_uid) if uid), bots)
    who, clock = _who(names), _recorded_clock()

    lines = [f"task\t{visible(task.title)}"]
    if end is None:
        lines.append(f"holder\t{_held(assignment, who, clock)}")
    else:
        lines.append(f"held by\t{who(assignment.assignee_uid)}\tsince {clock(assignment.occurred_at)}")
        lines.append(_ended_line(_ENDING_WORDS.get(end.event, end.event), end, who, clock))
        if task.terminal_event is None:
            lines.append(_holder_line("holder now", task, who, clock))
        elif task.terminal_event.event_id != end.event_id:  # the task ended later
            lines.append("holder now\t—")
    if report:
        lines.append(_report_line(report, who, clock))
    return tuple(lines)


def _landed(pulls: list[dict]) -> str:
    """What a task's pull requests say together: "merged", "not_merged" or "not_known".

    One that is still open is work that waits, so the task isn't merged, whatever the others say. One that GitHub says
    nothing about could be such work, so the task isn't known. One closed without merging was given up or replaced and
    holds nothing up, but it takes a merged one beside it.
    """
    states = {pull["state"] for pull in pulls}
    if "open" in states:
        return "not_merged"
    if "unknown" in states:
        return "not_known"
    return "merged" if "merged" in states else "not_merged"


def _keep_merged(data: dict, tasks, lines: tuple[str, ...], pr_urls: dict[str, list[str]]) -> tuple[str, ...]:
    """Ask GitHub about the pull requests of a page of open *tasks*, whose links are *pr_urls* by task ID, and leave
    only the merged tasks in *data*. Returns the lines to print.

    A merged task's line is the one of *lines* and its pull requests. One that isn't known begins with "not known"
    instead of its ID, so that no reader of the IDs takes it for a merged one.
    """
    from ..review_queries import fetch_pr_outcomes, pr_key

    asked = fetch_pr_outcomes([url for urls in pr_urls.values() for url in urls])
    outcomes = {pr_key(pull["url"]): pull for pull in asked}
    found = {"merged": [], "not_merged": [], "not_known": []}
    for task, line in zip(tasks, lines):
        pulls = [outcomes[key] for key in dict.fromkeys(map(pr_key, pr_urls[task.task_id]))]
        if pulls:
            states = ", ".join(f"{visible(pull['url'])} {_PR_STATE_LABELS.get(pull['state'], pull['state'])}"
                               for pull in pulls)
            found[_landed(pulls)].append((task, pulls, f"{line}\t{states}"))

    data.update(_task_page([task for task, _, _ in found["merged"]]))
    for item, (_, pulls, _) in zip(data["items"], found["merged"]):
        item["pull_requests"] = pulls
    data["not_known"] = [{"task_id": task.task_id, "title": task.title, "pull_requests": pulls}
                         for task, pulls, _ in found["not_known"]]
    counts = {answer: len(rows) for answer, rows in found.items()}
    asked_about = sum(counts.values())
    data["checked"] = {"tasks": len(tasks), "with_pull_requests": asked_about, **counts}

    summary = f"Tasks on this page: {len(tasks)}. With a pull request: {asked_about}"
    if asked_about:
        summary += ", of them " + ", ".join(f"{count} {answer.replace('_', ' ')}" for answer, count in counts.items())
    summary += ". The list goes on: --cursor continues it." if data["next_cursor"] else ". This is the last page."
    return (*(line for _, _, line in found["merged"]), *(f"not known\t{line}" for _, _, line in found["not_known"]),
            summary)


def _read(args) -> CommandOutput:
    from ..active_config import ActivationError
    from ..activation_identity import read_current_identity_bindings
    from ..active_config import runtime_read_stamp
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..operation_context import (
        OperationContextError, OperationContextUnavailableError, resolve_operation_scope,
    )
    from ..paths import InvalidPathSelector
    from ..plane.db import connect_ro, db_file
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError, require_current_schema
    from ..releases import ReleaseError
    from ..task_queries import (TaskQueryError, assignment_delivery, list_tasks, past_moment, read_instructions,
                                show_assignment, show_task)
    from ..task_state import TaskStateError
    from ..waiting_messages import standing

    try:
        if args.seed:
            raise CommandFailure("conflict", "seed configuration has no task registry")
        destination, _origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
        if destination.paths.seed:
            raise CommandFailure("conflict", "seed configuration has no task registry")
        selected = runtime_read_stamp(destination.paths.root, package=destination.paths.package)
        if selected is None:
            raise CommandFailure("conflict", "active task selection is unavailable")
        bindings = read_current_identity_bindings(destination.paths.root, destination.fleet.name,
                                                   package=destination.paths.package)
        selected.check(destination.paths.root, package=destination.paths.package, message='active task selection changed during read')
        if (bindings["manager"] != destination.fleet.manager
                or set(bindings["bots"]) != set(destination.fleet.bots)):
            raise CommandFailure("conflict", "active task identity bindings differ from frozen fleet")
        bot_uid = None
        if args.public_command == "task.list" and args.bot is not None:
            if args.bot not in destination.fleet.bots:
                command = _command(None if args.root is None else destination.paths.root, destination.fleet.name,
                                   "bot", "list")
                raise CommandFailure("not_found", "bot is not in the active fleet", hint=f"inspect {command}")
            bot_uid = bindings["bots"][args.bot]

        # connect_ro cannot initialize an absent DB, and query_only prevents
        # writes. Keep schema admission and the reducer within one snapshot.
        with closing(connect_ro(db_file(destination.paths.root))) as conn:
            conn.execute("BEGIN")
            require_current_schema(conn)
            words = None
            if args.public_command == "task.list":
                if args.match is not None:
                    words = _match_words(args)
                if args.state is None:
                    args.state = "open" if words is None else "all"
            if args.public_command == "task.list" and args.since is not None and args.as_of is not None:
                raise CommandFailure("invalid_argument", "--as-of and --since can't be used together")
            if args.public_command == "task.list" and args.merged:
                for given, other in ((args.since is not None, "--since"), (args.as_of is not None, "--as-of"),
                                     (args.state in ("completed", "failed", "cancelled", "all"),
                                      f"--state {args.state}")):
                    if given:
                        raise CommandFailure("invalid_argument", f"--merged and {other} can't be used together")
            if args.public_command == "fleet.recap":
                from ..plane.time import instant_key
                from .. import recap
                since, _window = _since_window(args.since, None)
                since = instant_key(since)
                first = conn.execute("SELECT ingested_at FROM ingest_ledger ORDER BY ingest_seq LIMIT 1").fetchone()
                found, said, issues = recap.recap(conn, fleet_uid=bindings["fleet_uid"], since=since,
                                          names_of=lambda uids: _names(conn, uids, bindings["bots"]))
                data = {"fleet": destination.fleet.name, "since": since,
                        "until": instant_key(datetime.now(timezone.utc).isoformat()),
                        "record_starts": instant_key(first[0]) if first else None, **found,
                        "issues": [asdict(issue) for issue in issues]}
                about = partial(_command, None if args.root is None else destination.paths.root,
                                destination.fleet.name)
                lines = () if args.json else (*recap.lines(data, said, one_line=_one_line, command=about),
                                              *_issue_lines(destination, issues, None))
            elif args.public_command == "task.list" and args.since is not None:
                from ..finished_tasks import PAGE, list_finished
                from ..review_queries import checkers
                since, window = _since_window(args.since, args.cursor)
                roles = {bot: config.role for bot, config in destination.fleet.bots.items()}
                page = list_finished(conn, fleets={bindings["fleet_uid"]: destination.fleet.name}, since=since,
                                     window=window, state=args.state, bot_uid=bot_uid,
                                     checkers=lambda: {destination.fleet.name: checkers(roles)},
                                     limit=PAGE if args.limit is None else args.limit, cursor=args.cursor)
                data = {"fleet": destination.fleet.name, "manager": bindings["manager"], "bot": args.bot,
                        "since": since, "items": list(page.items), "next_cursor": page.next_cursor,
                        "unread": list(page.unread)}
                lines = tuple("\t".join((item["finished_at"], item["task_id"], visible(item["task_title"]),
                                         visible(" ".join((item["summary"] or f"(result {item['summary_state']})").split()))))
                              for item in page.items)
                if page.unread:
                    lines += ("Some of this team's tasks could not be read, so more may have ended than are listed.",)
                if page.next_cursor:
                    lines += (f"next_cursor: {page.next_cursor}",)
                if not lines:  # nothing ended, every team's tasks were read, and no further page
                    lines = (_none_listed(args, destination.fleet.name),)
            elif args.public_command == "task.list":
                moment = record_starts = None
                if args.as_of is not None:
                    moment, record_starts = past_moment(conn, args.as_of)
                limit = args.limit if args.limit is not None else 100 if words is None else MATCH_PAGE
                page = list_tasks(conn, fleet_uid=bindings["fleet_uid"], state=args.state, bot_uid=bot_uid,
                                  limit=limit, cursor=args.cursor, as_of=moment, match=words)
                data = {"fleet": destination.fleet.name, "manager": bindings["manager"],
                        "bot": args.bot, **_task_page(page.items),
                        "next_cursor": page.next_cursor, "issues": [asdict(issue) for issue in page.issues]}
                if moment is not None:
                    data.update(as_of=moment, record_starts=record_starts)
                lines = _list_lines(conn, page.items, bindings["bots"], moment)
                also = _issue_lines(destination, page.issues, moment)
                if words is not None:
                    for item in data["items"]:
                        item["matched_in"] = page.found[item["task_id"]]
                    data.update(searched_tasks=page.searched, unkept_tasks=page.unkept)
                    lines, end = _match_lines(args, page, lines)
                    also += end
                if args.merged:
                    from ..review_queries import task_report_pr_urls
                    pr_urls = {task.task_id: task_report_pr_urls(conn, task.task_id, bindings["fleet_uid"])
                               for task in page.items}
                else:
                    lines = (lines or (_none_listed(args, destination.fleet.name),)) + also
                    if page.next_cursor:
                        lines += (f"next_cursor: {page.next_cursor}",)
            elif args.public_command == "task.show":
                from ..review_queries import fetch_pr_outcomes, task_report_pr_urls
                task = show_task(conn, args.task_id, fleet_uid=bindings["fleet_uid"], prefix=True)
                pr_urls = task_report_pr_urls(conn, task.task_id, bindings["fleet_uid"])
                data = {"fleet": destination.fleet.name, "manager": bindings["manager"],
                        "task": _task_record(task), "events": _event_ledger(task)}
                said = () if args.json else _show_lines(conn, task, bindings["bots"])
                lines = note_prefix(data, (f"{task.task_id}\t{task.state or 'unresolved'}\t{visible(task.title)}",
                                           *said), args.task_id, task.task_id)
            else:
                view = show_assignment(conn, args.assignment_id, fleet_uid=bindings["fleet_uid"], prefix=True)
                # The delivery, from the rows `assignment deliver` recorded (#2379).
                delivery = assignment_delivery(conn, view.assignment)
                waits = standing(destination.paths.root, delivery.message_id) if delivery else None
                state = read_instructions(conn, [view.assignment], {delivery.message_id} if waits else ())[
                    view.assignment.assignment_id].state
                data = {"fleet": destination.fleet.name, "manager": bindings["manager"],
                        **_assignment_show_data(view),
                        "delivery": asdict(delivery) if delivery else None, "instructions_state": state}
                if state == "waits":
                    data["delivery"]["waiting"] = waits
                lines = (f"{view.assignment.assignment_id}\t{view.assignment.state}\t"
                         f"{view.task.task_id}",)
                if not args.json:
                    lines += _assignment_lines(conn, view, bindings["bots"])
                if delivery:
                    lines += (f"delivery\t{delivery.message_id}\t{delivery.receipt_observation}\t"
                              f"{delivery.integrity_verdict}",)
                if state:
                    lines += (f"instructions_state\t{state}",)
                if state == "waits":
                    lines += (f"waiting\t{waits['held_until']}\t{waits['waiting_before']}",)
                lines = note_prefix(data, lines, args.assignment_id, view.assignment.assignment_id)
        if args.public_command == "task.show":
            # Release the local read snapshot before waiting for remote PRs.
            outcomes = fetch_pr_outcomes(pr_urls)
            data["pull_requests"] = outcomes
            lines += tuple(f"{visible(pr['url'])}\t{_PR_STATE_LABELS.get(pr['state'], pr['state'])}"
                           for pr in outcomes)
        elif args.public_command == "task.list" and args.merged:
            lines = _keep_merged(data, page.items, lines, pr_urls) + also
            if page.next_cursor:
                lines += (f"next_cursor: {page.next_cursor}",)
        selected.check(destination.paths.root, package=destination.paths.package,
                       message="active task selection changed during read")
        data.update(selected.provenance)
        return CommandOutput(data, release_id=selected.release_id, lines=lines)
    except CommandFailure:
        raise
    except OperationContextUnavailableError as exc:
        raise CommandFailure("unavailable", "task identity registry is unavailable", retryable=True) from exc
    except OperationContextError as exc:
        raise CommandFailure("conflict", "generated task caller context conflicts with active scope") from exc
    except BotNotFoundError as exc:
        raise CommandFailure("conflict", "generated bot origin is not in the active fleet") from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid task root or fleet selector") from exc
    except ActivationError as exc:
        message = str(exc)
        if "executing package differ" in message or "selected release differ" in message:
            raise CommandFailure("release_mismatch", "selected release differs from this CLI") from exc
        if "unavailable" in message:
            raise CommandFailure("unavailable", "active task scope is unavailable", retryable=True) from exc
        raise CommandFailure("conflict", "active task scope or identity binding is incomplete",
                             hint=f"{message}; inspect claudlobby host releases") from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected release is unavailable or mismatched") from exc
    except PlanError as exc:
        raise CommandFailure("conflict", "active task configuration is incomplete") from exc
    except (PendingMigrationError, DowngradeError) as exc:
        raise CommandFailure("unavailable", "Plane schema is not current for this CLI") from exc
    except (OSError, sqlite3.Error) as exc:
        raise CommandFailure("unavailable", "Plane task storage is unavailable", retryable=True) from exc
    except TaskQueryError as exc:
        message = {"invalid_argument": "invalid task list filter or cursor",
                   "not_found": "canonical task or assignment not found",
                   "wrong_reference": "reference is not a canonical ID for this command",
                   "ambiguous_reference": "reference maps to multiple canonical records"}.get(
                       exc.code, "invalid task query")
        if exc.public_message:
            message = str(exc)
        raise CommandFailure(exc.code, message, hint=exc.hint) from exc
    except TaskStateError as exc:
        raise CommandFailure("unavailable", "recorded task state cannot be read safely") from exc
    except ValueError as exc:
        raise CommandFailure("invalid_argument", "invalid generated task selector") from exc


def dispatch(args) -> CommandOutput:
    return _read(args)
