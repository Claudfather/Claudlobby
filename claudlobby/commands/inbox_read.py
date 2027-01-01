"""Read-only fleet inbox: open work, a selected viewer's reports, and attention."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import sqlite3

from ..command_result import CommandFailure, CommandOutput
from ..plain_words import visible

_ON_ITS_WAY = {False: "{bot} does not have it yet, and it goes out once {bot} is running and its input box is empty",
               "held": "{bot} is restarting for an update and gets it when it is back",
               "unknown": "nothing confirms yet that {bot} got it",
               "sign_in": "{bot} is signed out of Claude. Sign it in and send it any message. The answer follows once it has replied",
               "menu": "{bot} has a menu or a question on its screen, and the answer goes out once that is closed",
               "input_box": "{bot} shows no input box. It may be starting, or waiting for a sign-in or an answer",
               "typed_text": "text is waiting in {bot}'s input box, and the answer goes out once that is sent or cleared",
               "cannot_send": "it can't be sent to {bot} any more, so send the team a message instead",
               "access_removed": "it was not sent, because the permission it was given under was removed"}

_START_FIRST = "\tto answer it, start the team first"
#: A question that offers choices: `task question show` lists them.
_CHOICES = "\tchoices={count}"


def dispatch(args) -> CommandOutput:
    from ..activation_identity import read_current_identity_bindings
    from ..activation_state import ActivationError
    from ..application_questions import answers_on_their_way
    from ..brief import ALERT_WINDOW_H, Degradation, _alerts_section, plane_session, problems_text
    from ..active_config import runtime_read_stamp
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..finished_tasks import SUMMARY
    from ..inbox_queries import InboxCursorError, project_inbox
    from ..operation_context import (OperationContextError, OperationContextUnavailableError,
                                     resolve_operation_scope)
    from ..paths import InvalidPathSelector
    from ..plane.migrations import DowngradeError
    from ..plane.question_reads import answerable_now
    from ..plane.schema_state import PendingMigrationError, require_current_schema
    from ..releases import ReleaseError
    from ..task_queries import TaskQueryError, read_instructions
    from ..task_state import TaskStateError
    from ..waiting_messages import message_ids
    from .report_read import _at, _columns, _words, _item as report_item
    from .task_read import _list_lines, _recorded_clock, _task_page

    release_id = None
    try:
        if args.seed:
            raise CommandFailure("conflict", "seed configuration has no fleet inbox")
        if type(args.limit) is not int or not 1 <= args.limit <= 1000:
            raise CommandFailure("invalid_argument", "--limit must be from 1 to 1000")
        destination, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
        if destination.paths.seed:
            raise CommandFailure("conflict", "seed configuration has no fleet inbox")
        selected = runtime_read_stamp(destination.paths.root, package=destination.paths.package)
        if selected is None:
            raise CommandFailure("conflict", "active inbox selection is unavailable")
        release_id = selected.release_id
        bindings = read_current_identity_bindings(destination.paths.root, destination.fleet.name,
                                                   package=destination.paths.package)
        if (bindings["manager"] != destination.fleet.manager
                or set(bindings["bots"]) != set(destination.fleet.bots)):
            raise CommandFailure("conflict", "active inbox identity bindings differ from frozen fleet",
                                 release_id=release_id)
        if origin is not None and (origin.fleet.name != destination.fleet.name
                                   or origin.bot_id not in destination.fleet.bots):
            raise CommandFailure("conflict", "generated inbox viewer differs from the selected fleet",
                                 release_id=release_id)
        if args.bot is not None:
            if args.bot not in destination.fleet.bots:
                raise CommandFailure("not_found", "viewer bot is not in the active fleet",
                                     release_id=release_id)
            viewer_bot, selected_by = args.bot, "explicit"
        elif origin is not None:
            viewer_bot, selected_by = origin.bot_id, "generated"
        else:
            viewer_bot, selected_by = bindings["manager"], "manager_default"
        viewer_uid = bindings["bots"][viewer_bot]
        session, _note = plane_session(destination.paths, destination.fleet.name)
        if session is None:
            raise CommandFailure("unavailable", "Plane inbox storage or its shared reader is unavailable",
                                 retryable=True, release_id=release_id)
        with session:
            session.conn.execute("BEGIN")
            require_current_schema(session.conn)
            if session.pr.fleet_uid(session.conn, destination.fleet.name) != bindings["fleet_uid"]:
                raise CommandFailure("conflict", "inbox fleet identity differs from active binding",
                                     release_id=release_id)
            entry = session.pr.roster(session.conn, destination.fleet.name).get(viewer_bot.lower())
            if entry is None or viewer_uid not in entry["uids"]:
                raise CommandFailure("unavailable", "selected viewer history is unavailable",
                                     release_id=release_id)
            if not all(hasattr(session.pr, method) for method in (
                    "report_rows", "unacked_rows", "newest_ack")):
                raise CommandFailure("unavailable", "installed Plane inbox reader is incomplete",
                                     release_id=release_id)
            scope = {"host_uid": bindings["host_uid"], "fleet_uid": bindings["fleet_uid"],
                     "viewer_uid": viewer_uid, **selected.cursor_scope,
                     "limit": args.limit}
            page = project_inbox(session.conn, session.pr, root=destination.paths.root, fleet=destination.fleet.name,
                                 fleet_uid=bindings["fleet_uid"], viewer_uids=entry["uids"],
                                 scope=scope, limit=args.limit, cursor=args.cursor)
            task_rows = _list_lines(session.conn, page.work, bindings["bots"], None)
            degraded = []
            try:
                instructions = {assignment_id: one.state for assignment_id, one in read_instructions(
                    session.conn, [task.current_assignment for task in page.work if task.current_assignment is not None],
                    message_ids(destination.paths.root)).items()}
            except sqlite3.Error as exc:  # the work itself was read: only this field is unknown
                instructions = {}
                degraded.append(Degradation(
                    field="work.instructions_states", mode="labeled", issue="#3578",
                    reason=f"how far the instructions of open assignments got could not be read: {exc}"))
            questions = answerable_now(session.conn, destination.paths.root, destination.fleet.name,
                                       bindings["fleet_uid"], page.recorded_escalations)
            from ..workstreams import blocked_waits
            waits = blocked_waits(session.pr.workstream_registry(
                session.conn, destination.fleet.name,
                lease_days=destination.fleet.workstreams.lease_days,
                tasks=page.snapshot.tasks)["workstreams"],
                int(datetime.now(timezone.utc).timestamp()))
            on_their_way = answers_on_their_way(
                session.conn, destination, bot_uids=bindings["bots"], host_uid=bindings["host_uid"],
                fleet_uid=bindings["fleet_uid"])
            alerts = _alerts_section(destination.paths, viewer_bot,
                                     int(datetime.now(timezone.utc).timestamp()),
                                     degraded, plane=session)
            alert_omitted = any(item.field == "alerts" and item.mode == "omitted"
                                for item in degraded)
            alert_labeled = any(item.field == "alerts" and item.mode == "labeled"
                                for item in degraded)
        selected.check(destination.paths.root, package=destination.paths.package, message='active inbox selection changed during read')
        reports = [report_item(row) for row in page.reports]
        viewer = f"bot:{destination.fleet.name}/{viewer_bot}"
        if alert_omitted:
            alerts_said = "unavailable"
        elif alerts["problems"]:
            alerts_said = problems_text(alerts, "event")
        else:  # "none" only when the whole window was read; #2109 is the section's own bound, always there
            read = all(item.issue == "#2109" for item in degraded if item.field == "alerts")
            alerts_said = "none" if read else "none in what could be read"
        data = {"fleet": destination.fleet.name, "manager": bindings["manager"],
                "viewer": viewer, "viewer_uid": viewer_uid, "viewer_selection": selected_by,
                "work": {**_task_page(page.work), "instructions_states": instructions,
                         "issues": [asdict(issue) for issue in page.issues]},
                "reports": {"items": reports, "ack_cursor": None,
                            "read_position": {"acked_through_seq": page.prior_seq,
                                              "ack_event_seq": page.prior_ack_seq}},
                "attention": {"recorded_escalations": questions,
                              "answers_on_their_way": on_their_way,
                              "blocked_workstream_waits": waits,
                              "escalation_observation": "currently_open_task_escalations_including_queued_work",
                              "alerts": None if alert_omitted else alerts,
                              "alert_window_hours": ALERT_WINDOW_H,
                              "alert_read_position": None,
                              "alerts_observation": ("unavailable" if alert_omitted else
                                                     "recent_recorded_incomplete" if alert_labeled else
                                                     "recent_recorded"),
                              "degraded": [asdict(item) for item in degraded]},
                "next_cursor": page.next_cursor}
        lines = (f"Fleet {destination.fleet.name}; report/alert view for {viewer} ({selected_by})",
                 f"Open work on this page: {len(page.work)}; unseen reports on this page: {len(reports)}; "
                 f"currently open task escalations (including queued work): {len(questions)}; "
                 f"critical alerts in last {ALERT_WINDOW_H}h: {alerts_said}")
        # Until a bot accepts its assignment, the row also says how far its instructions got.
        fresh = {task.task_id: instructions.get(task.current_assignment.assignment_id) for task in page.work
                 if task.state == "assigned" and task.current_assignment is not None}
        lines += tuple(f"task {row}"  # as `task list` writes it, so the two say the same of a task
                       + (f"\tinstructions {fresh[task.task_id]}" if fresh.get(task.task_id) else "")
                       for task, row in zip(page.work, task_rows))
        if page.issues:
            blocking = sum(issue.blocking for issue in page.issues)
            lines += (f"Work history caveat: {len(page.issues)} recorded issue(s), "
                      f"{blocking} blocking; this page's open-work count is not a fleet all-clear.",)
            lines += tuple(
                f"work issue {issue.code}\ttask={issue.task_id}"
                f"{f' assignment={issue.assignment_id}' if issue.assignment_id else ''}"
                f"{f' event={issue.event_id}' if issue.event_id else ''}"
                f"\t{'blocking' if issue.blocking else 'nonblocking'}"
                for issue in page.issues)
        clock = _recorded_clock()
        lines += tuple("report " + "\t".join((*_columns(row, clock), _words(row, SUMMARY))) for row in reports)
        lines += tuple(
            f"task escalation {row['task_id']}\tassignment={row['assignment_id'] or '-'}"
            f"\tevent={row['event_id']}\tquestion={visible(row['question'])}"
            f"{_CHOICES.format(count=len(row['choices'])) if row.get('choices') else ''}"
            f"{_START_FIRST if row['cannot_answer'] == 'start_team_first' else ''}"
            for row in questions)
        lines += tuple(f"answer to {row['question_id']}\ttask={row['task_id']}\tsaved; "
                       + _ON_ITS_WAY.get(row["waits_for"], _ON_ITS_WAY[row["notified"]]).format(bot=row["bot"]) for row in on_their_way)
        lines += tuple(f"workstream wait {row['id']}\ton={visible(row['waiting_on']) or 'unknown'}"
                       f"\tsince {_at(clock, row['blocked_at'])}\tnote={visible(row['note'])}" for row in waits)
        lines += tuple(f"inbox {item.field} {item.mode}: {item.reason}" for item in degraded)
        if page.next_cursor:
            lines += (f"next_cursor: {page.next_cursor}",)
        data.update(selected.provenance)
        return CommandOutput(data, release_id=release_id, lines=lines)
    except CommandFailure:
        raise
    except OperationContextUnavailableError as exc:
        raise CommandFailure("unavailable", "inbox identity registry is unavailable",
                             retryable=True, release_id=release_id) from exc
    except (OperationContextError, BotNotFoundError) as exc:
        raise CommandFailure("conflict", "generated inbox context conflicts with active scope",
                             release_id=release_id) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid inbox root or fleet selector",
                             release_id=release_id) from exc
    except ActivationError as exc:
        message = str(exc)
        if "executing package differ" in message or "selected release differ" in message:
            raise CommandFailure("release_mismatch", "selected release differs from this CLI") from exc
        if "unavailable" in message:
            raise CommandFailure("unavailable", "active inbox scope is unavailable",
                                 retryable=True, release_id=release_id) from exc
        raise CommandFailure("conflict", "active inbox scope is incomplete",
                             release_id=release_id) from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected release is unavailable or mismatched") from exc
    except PlanError as exc:
        raise CommandFailure("conflict", "active inbox configuration is incomplete",
                             release_id=release_id) from exc
    except (PendingMigrationError, DowngradeError) as exc:
        raise CommandFailure("unavailable", "Plane schema is not current for this CLI",
                             release_id=release_id) from exc
    except (OSError, sqlite3.Error, RuntimeError, TaskStateError) as exc:
        raise CommandFailure("unavailable", "recorded fleet inbox cannot be read safely",
                             retryable=True, release_id=release_id) from exc
    except (InboxCursorError, TaskQueryError) as exc:
        raise CommandFailure("invalid_argument", "invalid inbox limit or cursor",
                             release_id=release_id) from exc
    except ValueError as exc:
        raise CommandFailure("invalid_argument", "invalid generated inbox selector",
                             release_id=release_id) from exc
