"""`brief --start`: an answer of limited size for a session that has just started (#4140).

Two halves. The cut is a pure function of the brief, so its rules are tried on made-up briefs. The command
is tried through the CLI on a made-up fleet with a made-up plane.
"""
from __future__ import annotations

import copy
import json
import os
import time
from uuid import uuid4

import pytest

from claudlobby import brief as brief_module
from claudlobby.__main__ import main
from claudlobby import task_questions
from claudlobby.brief import SCHEMA_VERSION, format_start_brief, start_view
from claudlobby.command_result import CommandResult, emit
from claudlobby.paths import Paths, load_lib_module
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — selected activation
from tests.package_fixtures import source_package
from tests.test_releases import installed  # noqa: F401 — cold fixture dependency
from tests.test_task_write_cli import _call, active  # noqa: F401 — real selected activation fixture

INBOX = "claudlobby --json fleet inbox"
STAMP = "2026-01-02T03:04:05Z"
LONG_STAMP = "2026-01-02T03:04:05.123456+00:00"  # a time as the record writes it
SIZE_LIMIT = 32_000
AROUND = {"brief", "viewer_selection", "source_revision", "config_fingerprint"}  # the answer's `data`


# --- made-up briefs -----------------------------------------------------------


def _item(n: int, *, state="assigned", status="not_due", title=None, stream=None, reason="on time") -> dict:
    queued = state == "queued"
    return {
        "task_id": f"wi_{n:032x}", "title": f"task {n}" if title is None else title, "state": state,
        "admitted_at": f"2026-01-01T{n // 3600:02d}:{n // 60 % 60:02d}:{n % 60:02d}Z",
        "workstream_id": stream, "deadline": None if queued else STAMP,
        "assignment": None if queued else {"assignment_id": f"asg_{n:032x}", "instructions_state": "delivered"},
        "attention": None if queued else {"status": status, "reason": reason, "bot": "worker"},
        "historical_references": [], "issues": [],
    }


def _stream(wid: str, *, title="a workstream", tasks=(), stalled=False, expired=False, text="go on") -> dict:
    return {"id": wid, "title": title, "owner_bot": "worker", "next": text, "last_progress_ts": STAMP,
            "lease_expires_ts": STAMP, "open_task_ids": list(tasks), "stalled": stalled, "lease_expired": expired}


def _wait(wid: str, *, text="a reply") -> dict:
    return {"id": wid, "title": text, "owner_bot": "worker", "blocked_at": STAMP, "age_seconds": 60,
            "note": text, "waiting_on": text, "wait_kind": "declared"}


def _report(n: int, *, text="done") -> dict:
    return {"ts": STAMP, "seq": n, "bot": "worker", "status": "completed", "task_id": f"wi_{n:032x}",
            "summary": text, "pr_url": None}


def _problem(n: int, *, text="x") -> dict:
    return {"type": "bot_down", "bot": "worker", "source": "pulse", "count": 1, "first": STAMP, "last": STAMP,
            "about": {"unit": f"unit-{n}", "detail": text}, "data": {}}


def _group(problems: list) -> dict:
    return {"events": len(problems), "problems": len(problems), "shown": problems,
            "list_command": "claudlobby --json event list --bot lead --critical --since 2026-01-01T03:04:05Z"
                            " --limit 1000"}


def _key_problem(n: int, *, text="set it") -> dict:
    return {"key": f"SERVICE_KEY_{n}", "label": None, "result": "missing", "since": STAMP, "bots": ["worker"],
            "fix": text}


def _bot(name: str, *, left=None) -> dict:
    return {"bot": name, "group": "working", "state": "BUSY", "open": 1,
            "left_alone": None if left is None else {"state": "set", "by": "lead", "until": STAMP, "reason": left}}


def _brief(items=(), *, streams=(), blocked=(), manager=True, unacked=(), own=(), team=(), **over) -> dict:
    reports = {"cursor": None, "source": "plane", "count": len(unacked),
               "list_command": brief_module.REPORTS_LIST_COMMAND}
    alerts = {"window_hours": 24, **_group(list(own))}
    if manager:
        reports["unacked"] = list(unacked)
        alerts.update(team=_group(list(team)), computer={"events": 0, "operator_command": "o", "shown": []})
    made = {
        "schema": SCHEMA_VERSION, "bot": "lead" if manager else "worker", "fleet": "example", "pause": None,
        "generated_at": STAMP,
        "mission": {"anchor": "Do the work.", "fleet_anchor": "Do the work.", "charter": "/made/up/charter.md",
                    "projects": []},
        "work": {"scope": "fleet" if manager else "assigned", "items": list(items), "issues": []},
        "workstreams": {"active": list(streams), "stalled": [s for s in streams if s["stalled"]],
                        "blocked": list(blocked)},
        "reports": reports, "alerts": alerts, "key_problems": [], "usage_readings": [], "degraded": [],
    }
    made.update(over)
    return made


def _size(view: dict) -> int:
    """The characters of the answer as `--json` prints it: compact, keys sorted."""
    return len(json.dumps(view, sort_keys=True, separators=(",", ":")))


def _printed(view: dict, capsys) -> int:
    """The characters the command prints for this brief, every value around it at its longest."""
    data = dict.fromkeys(AROUND, "0" * 64) | {"brief": view, "viewer_selection": "manager_default"}
    emit(CommandResult(True, "brief", None, "r-" + "0" * 64, data, None), json_output=True)
    return len(capsys.readouterr().out)


# --- the cut ------------------------------------------------------------------


@pytest.mark.parametrize("open_tasks", [0, 50, 100])
def test_the_counts_are_whole_and_ten_tasks_are_listed_with_their_titles_cut(open_tasks):
    items = [_item(n, title=f"{n} " + "t" * 512) for n in range(open_tasks)]
    view = start_view(_brief(items))

    assert view["view"] == "start" and view["counts"]["open"] == open_tasks
    assert view["tasks"]["total"] == open_tasks
    assert view["tasks"]["shown"] == len(view["tasks"]["items"]) == min(open_tasks, 10)
    assert view["tasks"]["list_command"] == "claudlobby --json task list"
    assert all(len(row["title"]) == 200 and row["title"].endswith("…") for row in view["tasks"]["items"])


def test_a_task_row_says_its_ids_state_deadline_attention_and_how_far_its_instructions_got():
    row = start_view(_brief([_item(7, status="overdue", reason="late", stream="ws-1")]))["tasks"]["items"][0]

    assert row == {"bot": "worker", "task_id": f"wi_{7:032x}", "assignment_id": f"asg_{7:032x}",
                   "workstream_id": "ws-1", "state": "assigned", "deadline": STAMP,
                   "attention": {"status": "overdue", "reason": "late"}, "instructions_state": "delivered",
                   "title": "task 7"}


def test_a_leads_task_row_names_the_bot_and_a_workers_row_has_no_name():
    lead = start_view(_brief([_item(1)]))
    worker = start_view(_brief([_item(1)], manager=False))

    assert lead["tasks"]["items"][0]["bot"] == "worker" and "bot" not in worker["tasks"]["items"][0]
    assert f"wi_{1:032x}  worker  assigned" in format_start_brief(lead)
    assert f"wi_{1:032x}  assigned" in format_start_brief(worker)


def test_none_found_is_unknown_and_never_zero_where_a_status_is_not_known():
    items = [_item(n, status="unknown", reason="spawn_unavailable") for n in range(2)]
    items.append(_item(2) | {"attention": None})  # an assigned task with no observation at all
    view = start_view(_brief([*items, _item(3, state="queued")]))

    counts = view["counts"]
    assert (counts["overdue"], counts["orphaned"], counts["deadline_unknown"]) == (None, None, 3)
    text = format_start_brief(view)
    assert "overdue unknown  orphaned unknown  deadline unknown 3" in text
    assert "overdue or orphaned: not known for 3 assigned tasks" in text


def test_a_number_that_was_found_is_kept_beside_a_status_that_is_not_known():
    items = [_item(0, status="overdue"), _item(1, status="overdue"), _item(2, status="unknown")]
    counts = start_view(_brief(items))["counts"]

    assert (counts["overdue"], counts["orphaned"], counts["deadline_unknown"]) == (2, None, 1)


def test_zero_is_said_where_every_status_is_known_and_a_queued_task_has_none_to_know():
    view = start_view(_brief([_item(0), _item(1, status="past_due"), _item(2, state="queued")]))

    counts = view["counts"]
    assert (counts["overdue"], counts["orphaned"], counts["deadline_unknown"]) == (0, 0, 0)
    assert "not known" not in format_start_brief(view)


def test_an_orphaned_task_behind_sixty_queued_ones_is_shown_first_and_overdue_before_queued():
    items = [_item(n, state="queued") for n in range(60)]
    items += [_item(60, status="overdue"), _item(61, status="orphaned")]
    view = start_view(_brief(items))

    assert [row["task_id"] for row in view["tasks"]["items"][:3]] == [f"wi_{n:032x}" for n in (61, 60, 0)]
    assert view["counts"] | {"open": 62, "queued": 60, "overdue": 1, "orphaned": 1} == view["counts"]


def test_a_blocked_task_behind_ten_overdue_ones_is_still_counted_and_the_cut_names_the_list():
    items = [_item(n, status="overdue") for n in range(10)] + [_item(10, state="blocked")]
    view = start_view(_brief(items))

    assert f"wi_{10:032x}" not in [row["task_id"] for row in view["tasks"]["items"]]
    assert view["counts"]["blocked"] == 1
    assert (view["tasks"]["total"], view["tasks"]["shown"]) == (11, 10)
    assert view["tasks"]["list_command"] == "claudlobby --json task list"
    text = format_start_brief(view)
    assert "blocked 1" in text and "10 of 11" in text


def test_questions_for_a_person_get_no_number_and_their_command_is_always_there():
    view = start_view(_brief())

    assert view["questions_waiting"] == {"counted": False, "list_command": INBOX}
    assert "waiting" not in view["counts"]
    assert INBOX in format_start_brief(view)


def test_a_workers_task_command_lists_that_workers_tasks():
    view = start_view(_brief([_item(1)], manager=False))

    assert view["tasks"]["scope"] == "assigned"
    assert view["tasks"]["list_command"] == "claudlobby --json task list --bot worker"


def test_a_workstream_shared_by_several_tasks_names_three_of_them_and_how_many():
    ids = [f"wi_{n:032x}" for n in range(7)]
    view = start_view(_brief([_item(n, stream="ws-1") for n in range(7)], streams=[_stream("ws-1", tasks=ids)]))

    (row,) = view["workstreams"]["items"]
    assert row["open_tasks"] == {"total": 7, "ids": ids[:3]}
    assert (row["id"], row["owner_bot"], row["next"], row["lease_expires_ts"]) == ("ws-1", "worker", "go on", STAMP)


def test_a_workstream_title_is_said_only_when_no_listed_task_has_said_it():
    streams = [_stream("ws-own", title="task 1"), _stream("ws-other", title="a plan of its own")]
    rows = {row["id"]: row for row in start_view(_brief([_item(1)], streams=streams))["workstreams"]["items"]}

    assert "title" not in rows["ws-own"]
    assert rows["ws-other"]["title"] == "a plan of its own"


def test_stalled_and_expired_workstreams_come_first_among_the_ten():
    streams = [_stream(f"ws-{n:02d}") for n in range(12)]
    streams += [_stream("ws-stalled", stalled=True), _stream("ws-expired", expired=True)]
    part = start_view(_brief(streams=streams))["workstreams"]

    assert [row["id"] for row in part["items"][:3]] == ["ws-stalled", "ws-expired", "ws-00"]
    assert (part["total"], part["shown"]) == (14, 10)
    assert part["list_command"] == "claudlobby --json workstream list"


def test_every_blocked_wait_is_named_and_five_have_their_note():
    view = start_view(_brief(blocked=[_wait(f"ws-{n:02d}") for n in range(14)]))

    named = [row["id"] for row in view["blocked_waits"]["items"]] + view["blocked_waits"]["more_ids"]
    assert named == [f"ws-{n:02d}" for n in range(14)]  # every one, each once
    assert (view["blocked_waits"]["total"], view["blocked_waits"]["shown"]) == (14, 5)
    text = format_start_brief(view)
    assert all(f"ws-{n:02d}" in text for n in range(14))


def test_the_pause_the_degraded_notes_and_every_bot_left_alone_are_never_cut():
    pause = {"state": "paused", "by": "human:someone", "reason": "r" * 512, "since": STAMP}
    degraded = [{"field": f"f{n}", "mode": "labeled", "issue": "#1", "reason": "d" * 512} for n in range(30)]
    rows = [_bot(f"bot-{n:02d}", left="kept") for n in range(12)]
    view = start_view(_brief(pause=pause, degraded=degraded, bots={"observed_at": STAMP, "items": rows}))

    assert view["pause"] == pause and view["degraded"] == degraded
    assert (view["bots"]["total"], view["bots"]["shown"]) == (12, 10)
    assert [row["bot"] for row in view["bots"]["left_alone"]] == [f"bot-{n:02d}" for n in range(12)]
    assert view["bots"]["list_command"] == "claudlobby --json fleet status"


def test_a_part_that_cannot_be_read_is_unknown_and_never_an_empty_list():
    omitted = [{"field": field, "mode": "omitted", "issue": "#1", "reason": "no plane"}
               for field in ("work", "workstreams", "reports", "alerts", "key_problems", "usage_readings", "bots")]
    view = start_view(_brief(work={}, workstreams={}, reports={}, alerts={}, degraded=omitted, bots={}))

    assert [view[name] for name in ("tasks", "workstreams", "blocked_waits", "reports", "alerts", "bots")] == [{}] * 6
    assert view["key_problems"] is None and view["usage_readings"] is None
    assert set(view["counts"].values()) == {None}
    text = format_start_brief(view)
    for title in ("TASKS", "WORKSTREAMS", "BLOCKED WAITS", "REPORTS", "ALERTS", "KEY PROBLEMS", "BOTS"):
        assert f"{title}: unavailable" in text
    assert "open unknown" in text


def test_the_managers_reports_are_counted_whole_and_five_are_listed():
    view = start_view(_brief(unacked=[_report(n, text="s" * 512) for n in range(50)]))

    reports = view["reports"]
    assert (view["counts"]["unread_reports"], reports["total"], reports["shown"]) == (50, 50, 5)
    assert [row["task_id"] for row in reports["items"]] == [f"wi_{n:032x}" for n in range(5)]
    assert all(len(row["summary"]) == 200 for row in reports["items"])
    assert reports["list_command"] == brief_module.REPORTS_LIST_COMMAND


def test_a_workers_reports_are_a_count_and_a_command():
    made = _brief(manager=False)
    made["reports"]["count"] = 9
    view = start_view(made)

    assert view["reports"] == {"total": 9, "cursor": None, "list_command": brief_module.REPORTS_LIST_COMMAND}
    assert "9 unread" in format_start_brief(view)


def test_alerts_list_five_problems_as_one_line_each_and_five_key_problems():
    view = start_view(_brief(own=[_problem(n, text="d" * 512) for n in range(8)],
                             team=[_problem(n) for n in range(2)],
                             key_problems=[_key_problem(n) for n in range(14)]))

    own, team = view["alerts"]["own"], view["alerts"]["team"]
    assert (own["total"], own["shown"], team["total"], team["shown"]) == (8, 5, 2, 2)
    assert all(isinstance(line, str) and len(line) <= 200 for line in own["items"])
    assert view["counts"]["alert_events"] == 10 and "alerts" not in view["counts"]
    assert (view["key_problems"]["total"], view["key_problems"]["shown"]) == (14, 5)
    assert view["key_problems"]["list_command"] == "claudlobby --json brief --bot lead"


def test_the_computers_alerts_list_five_kinds_and_say_how_many_there_are():
    made = _brief()
    made["alerts"]["computer"] = {"events": 9, "operator_command": "claudlobby event list --host",
                                  "shown": [{"type": f"kind_{n}", "count": 1, "first": STAMP, "last": STAMP}
                                            for n in range(9)]}
    view = start_view(made)

    computer = view["alerts"]["computer"]
    assert (computer["events"], computer["total"], computer["shown"], len(computer["items"])) == (9, 9, 5, 5)
    assert "of 9 kinds" in format_start_brief(view)


def test_shown_is_a_number_in_every_part_that_has_it():
    made = _brief([_item(1)], streams=[_stream("ws-1")], blocked=[_wait("ws-2")], unacked=[_report(1)],
                  own=[_problem(1)], team=[_problem(2)], key_problems=[_key_problem(1)],
                  bots={"observed_at": STAMP, "items": [_bot("worker")]})
    made["work"]["issues"] = [{"code": "unreadable_row", "task_id": "wi_1"}]
    made["mission"]["projects"] = [{"project": "site", "mission_file": "/made/up/site.md", "directory": None}]
    found = []

    def walk(value) -> None:
        if isinstance(value, dict):
            found.extend([value["shown"]] if "shown" in value else [])
            for one in value.values():
                walk(one)

    walk(start_view(made))

    assert len(found) == 11 and all(type(number) is int for number in found)


def test_a_key_problem_whose_bot_names_are_cut_says_how_many_bots_there_are():
    many = _key_problem(1) | {"bots": [f"worker-{n:02d}" for n in range(30)]}
    view = start_view(_brief(key_problems=[many, _key_problem(2)]))

    cut, whole = view["key_problems"]["items"]
    assert cut["bots"].endswith("…") and cut["bot_count"] == 30 and "bot_count" not in whole
    assert "… (30 bots)" in format_start_brief(view)


GAP = {"field": "alerts", "mode": "labeled", "issue": "#1747", "count": None, "reason": "a gap"}


def test_a_window_read_in_part_is_never_called_empty_in_the_text_form():
    part = format_start_brief(start_view(_brief(degraded=[GAP])))
    whole = format_start_brief(start_view(_brief()))

    assert part.count("no critical event in what could be read") == 3 and "COMPUTER: none" not in part
    heads = [line for line in part.splitlines() if line.startswith("ALERTS ")]
    assert len(heads) == 2 and all(line.endswith("[degraded: #1747]") for line in heads)
    assert "  ! 1 degraded field(s)" in part.splitlines()[1]
    assert "COMPUTER: none" in whole and "could be read" not in whole and "degraded" not in whole


@pytest.mark.parametrize("field, head", [
    ("work.attention", "TASKS ("), ("workstreams.active", "WORKSTREAMS ("),
    ("workstreams.active", "BLOCKED WAITS ("), ("reports.unacked", "REPORTS unread ("),
    ("key_problems", "KEY PROBLEMS ("), ("bots", "BOTS (")])
def test_a_section_that_was_read_in_part_is_marked_in_the_text_form(field, head):
    note = {"field": field, "mode": "labeled", "issue": "#1", "count": None, "reason": "a gap"}
    made = _brief([_item(1)], degraded=[note], bots={"observed_at": STAMP, "items": [_bot("worker")]})

    lines = format_start_brief(start_view(made)).splitlines()

    (marked,) = [line for line in lines if line.startswith(head)]
    assert marked.endswith("  [degraded: #1]") or marked.endswith(" [degraded: #1]")


def test_free_text_in_the_text_form_stands_on_one_line_and_cannot_act_on_a_screen():
    odd = "first\nsecond\x1b[2Jthird"
    said = "first second\\u001b[2Jthird"
    made = _brief([_item(1, title=odd)], streams=[_stream("ws-1", title=odd + " a", text=odd)],
                  blocked=[_wait("ws-2", text=odd)], unacked=[_report(1, text=odd)],
                  key_problems=[_key_problem(1, text=odd)],
                  pause={"state": "paused", "by": "human:someone", "reason": odd, "since": STAMP},
                  degraded=[{"field": "work", "mode": "labeled", "issue": "#1", "count": None, "reason": odd}])

    text = format_start_brief(start_view(made))

    assert "\x1b" not in text
    lines = [line for line in text.splitlines() if "first" in line]
    # the pause, the task, the workstream, the blocked wait, the report, the key problem, the degraded note
    assert len(lines) == 7 and all(said in line for line in lines)


def test_the_mission_is_two_paths_and_says_where_the_paragraphs_are():
    projects = [{"project": "site", "mission_file": "/made/up/site.md", "directory": None}]
    made = _brief()
    made["mission"]["projects"] = projects
    mission = start_view(made)["mission"]

    assert mission["charter"] == "/made/up/charter.md" and mission["projects"]["items"] == projects
    assert "CLAUDE.md" in mission["note"]
    assert "Do the work." not in json.dumps(mission)


def test_the_full_brief_named_for_a_cut_list_is_that_of_the_bot_the_brief_is_about():
    made = _brief(manager=False, key_problems=[_key_problem(n) for n in range(6)])
    made["mission"]["projects"] = [{"project": f"site-{n}", "mission_file": f"/made/up/{n}.md", "directory": None}
                                   for n in range(7)]
    made["work"]["issues"] = [{"code": "unreadable_row", "task_id": f"wi_{n:032x}"} for n in range(8)]

    view = start_view(made)
    text = format_start_brief(view)

    asked = "claudlobby --json brief --bot worker"
    assert view["key_problems"]["list_command"] == view["mission"]["projects"]["list_command"] == asked
    assert f"KEY PROBLEMS (5 of 6 — all: {asked})" in text
    assert f"project files (5 of 7 — all: {asked})" in text
    assert "HISTORY ISSUES (5 of 8 — all: claudlobby --json task list --bot worker)" in text
    assert f"unreadable_row task=wi_{0:032x}" in text


def test_a_bot_with_no_charter_and_no_project_file_reads_none():
    made = _brief()
    made["mission"].update(charter=None, projects=[])
    view = start_view(made)

    assert (view["mission"]["charter"], view["mission"]["projects"]) == ("none", "none")
    assert "project files: none" in format_start_brief(view)


def test_the_cut_leaves_the_brief_it_was_given_as_it_was():
    made = _brief([_item(n, title="t" * 512) for n in range(20)], blocked=[_wait("ws-1", text="w" * 512)],
                  unacked=[_report(1, text="s" * 512)])
    before = copy.deepcopy(made)
    start_view(made)

    assert made == before


# --- the fixed size -----------------------------------------------------------


def _worst_case(*, blocked=10, left=10) -> dict:
    """Every list full, the longest IDs and names, and every free text far over its cut."""
    long, name = "x" * 600, "b" * 64
    wid = "ws-" + "w" * 125  # with three digits 131 characters: the longest `workstream open` takes
    items = [_item(n, status="orphaned", title=long, stream=f"{wid}{n:03d}", reason=long) for n in range(100)]
    for item in items:
        item["attention"]["bot"] = name
    streams = [_stream(f"{wid}{n:03d}", title=long + "s", text=long, stalled=True, expired=True,
                       tasks=[f"wi_{t:032x}" for t in range(40)]) | {"owner_bot": name} for n in range(50)]
    waits = [_wait(f"{wid}{n:03d}", text=long) | {"owner_bot": name} for n in range(blocked)]
    reports = [_report(n, text=long) | {"bot": name} for n in range(50)]
    problems = [_problem(n, text=long) | {"bot": name} for n in range(20)]
    bots = [_bot(f"{'b' * 61}{n:03d}", left=long if n < left else None) for n in range(max(left, 40))]
    made = _brief(
        items, streams=streams, blocked=waits, unacked=reports, own=problems, team=problems,
        bot=name, fleet=name,
        pause={"state": "paused", "by": name, "reason": "r" * 200, "since": STAMP},
        key_problems=[{"key": long, "label": long, "result": long, "since": STAMP, "bots": [name] * 20,
                       "fix": long} for _ in range(30)],
        usage_readings=[{"login": name, "used_percent": 100, "age_secs": 86400, "source": "s" * 64,
                         "week_over": False, "dated_ahead": False}] * 2,
        degraded=[{"field": "workstreams.active", "mode": "labeled", "issue": "#1053", "count": 9999,
                   "reason": "d" * 200} for _ in range(8)],
        bots={"observed_at": STAMP, "items": bots})
    made["work"]["issues"] = [{"code": "c" * 40, "task_id": f"wi_{n:032x}"} for n in range(20)]
    made["alerts"]["computer"] = {"events": 99, "operator_command": "claudlobby event list --host",
                                  "shown": [{"type": "t" * 32, "count": 99, "first": STAMP, "last": STAMP}] * 10}
    made["mission"].update(
        charter="/" + "p" * 200,
        projects=[{"project": "p" * 40, "mission_file": "/" + "p" * 200, "directory": None}] * 30)
    return json.loads(json.dumps(made).replace(f'"{STAMP}"', f'"{LONG_STAMP}"'))


def test_the_printed_answer_stays_under_the_fixed_size_with_every_list_full(capsys):
    view = start_view(_worst_case())

    assert len(view["workstreams"]["items"][0]["id"]) == 131
    assert _printed(view, capsys) < SIZE_LIMIT
    assert len(format_start_brief(view)) + 200 < SIZE_LIMIT  # with the line that names the viewer


def test_the_workstream_rows_give_way_only_where_the_whole_would_pass_the_size():
    view = start_view(_worst_case())
    streams = view["workstreams"]
    ordinary = start_view(_brief([_item(n, title="t" * 512, stream=f"ws-{n:040d}") for n in range(100)],
                                 streams=[_stream(f"ws-{n:040d}", title="w" * 512, text="n" * 512,
                                                  tasks=[f"wi_{t:032x}" for t in range(9)]) for n in range(12)]))

    assert 0 < streams["shown"] == len(streams["items"]) < 10 and streams["total"] == 50
    assert streams["list_command"] == "claudlobby --json workstream list"
    assert f"WORKSTREAMS ({streams['shown']} of 50" in format_start_brief(view)
    assert (view["tasks"]["shown"], view["blocked_waits"]["shown"], view["reports"]["shown"]) == (10, 5, 5)
    assert ordinary["workstreams"]["shown"] == 10


def test_a_long_part_that_is_never_cut_takes_the_workstream_rows_and_keeps_their_number():
    degraded = [{"field": f"f{n}", "mode": "labeled", "issue": "#1", "reason": "d" * 600} for n in range(60)]
    view = start_view(_brief(streams=[_stream(f"ws-{n}") for n in range(3)], degraded=degraded))

    assert (view["workstreams"]["total"], view["workstreams"]["shown"], view["workstreams"]["items"]) == (3, 0, [])
    assert view["degraded"] == degraded


def test_each_further_blocked_wait_or_bot_left_alone_adds_one_short_entry(monkeypatch):
    monkeypatch.setattr(brief_module, "START_SIZE", 10**9)  # what an entry costs, with no row giving way
    base = _size(start_view(_worst_case()))

    assert _size(start_view(_worst_case(blocked=60))) - base < 50 * 140  # its ID
    assert _size(start_view(_worst_case(left=40))) - base < 30 * 400


def test_more_open_tasks_and_workstreams_change_only_the_counts():
    some = _brief([_item(n) for n in range(50)], streams=[_stream(f"ws-{n:03d}") for n in range(50)])
    more = _brief([_item(n) for n in range(900)], streams=[_stream(f"ws-{n:03d}") for n in range(900)])

    assert abs(_size(start_view(more)) - _size(start_view(some))) < 20


# --- the command --------------------------------------------------------------


def _viewer(active, monkeypatch, capsys, bot="manager"):
    """The made-up fleet's ``bot``, reading through the brief's real shared reader. Returns a CLI caller."""
    root, release = active
    monkeypatch.setattr(brief_module, "load_dispatch_doors",
                        lambda paths: load_lib_module(source_package().native, "dispatch-overdue.py"))
    for key, value in {"CLAUDLOBBY_ROOT": str(root), "FLEET_ROOT": str(root), "FLEET_NAME": "example",
                       "BOT_ID": bot, "BOT_DIR": str(root / "runtime/bots" / bot),
                       "CLAUDLOBBY_INSTALLATION": str(release.directory)}.items():
        monkeypatch.setenv(key, value)
    return lambda *argv, expected=0: _call(capsys, root, *argv, expected=expected)


def _dispatch(root, count: int, *, ts=STAMP, expected_by=None, ref=None) -> list[str]:
    """``count`` made-up tasks assigned to the worker."""
    from tests.plane_fixtures import _live_dispatch

    return [_live_dispatch(root, f"{n:x}{uuid4().hex[:6]}", f"t-{n}", ts=ts, bot="worker", expected_by=expected_by,
                           fleet="example", ref=ref or f"dispatch-log:sha:{uuid4().hex}",
                           title=f"made-up task {n}")[0]
            for n in range(1, count + 1)]


def _ago(seconds: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds))


@pytest.mark.parametrize("taken_away", ["the start record", "the folder of the bots", "the read"])
def test_overdue_and_orphaned_are_unknown_where_the_deadline_watch_cannot_tell(
        active, monkeypatch, capsys, taken_away):  # noqa: F811
    root, _ = active
    call = _viewer(active, monkeypatch, capsys)
    for n in range(3):  # a source_ref that is not id-less, so a restart of the bot can be asked about
        _dispatch(root, 1, ts=_ago(7200), expected_by=_ago(3600), ref=f"dispatch-log:made-up-{n}")
    spawn = root / "runtime/bots/worker/data/.spawn"
    spawn.parent.mkdir(parents=True, exist_ok=True)
    spawn.touch()
    os.utime(spawn, (time.time() - 10800,) * 2)

    counts = call("brief", "--start")["data"]["brief"]["counts"]
    assert (counts["overdue"], counts["orphaned"], counts["deadline_unknown"]) == (3, 0, 0)

    if taken_away == "the start record":
        spawn.unlink()
    elif taken_away == "the folder of the bots":
        (root / "runtime/bots").rename(root / "runtime/bots-moved")
    else:
        doors = load_lib_module(source_package().native, "dispatch-overdue.py")

        def refuse(*args, **kwargs):
            raise OSError("made-up read failure")

        monkeypatch.setattr(doors, "assignment_attention", refuse)
        monkeypatch.setattr(brief_module, "load_dispatch_doors", lambda paths: doors)

    view = call("brief", "--start")["data"]["brief"]

    counts = view["counts"]
    assert (counts["open"], counts["overdue"], counts["orphaned"], counts["deadline_unknown"]) == (3, None, None, 3)
    assert any(entry["field"] == "work.attention" for entry in view["degraded"])


@pytest.fixture
def no_question_read(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("brief --start must not read which questions wait")

    monkeypatch.setattr(task_questions, "waiting_questions", refuse)


def test_start_serves_the_cut_answer_and_the_full_brief_stays_as_it_was(
        active, monkeypatch, capsys, no_question_read):  # noqa: F811
    root, _ = active
    call = _viewer(active, monkeypatch, capsys)
    admitted = _dispatch(root, 12)

    answer = call("brief", "--start")["data"]
    view = answer["brief"]
    full = call("brief")["data"]["brief"]
    assert set(answer) <= AROUND  # `_printed` measures what the command prints around the brief

    assert view["view"] == "start" and view["counts"]["open"] == 12
    assert (view["tasks"]["total"], view["tasks"]["shown"]) == (12, 10)
    assert {row["task_id"] for row in view["tasks"]["items"]} <= set(admitted)
    assert view["degraded"] == full["degraded"]
    assert "view" not in full and len(full["work"]["items"]) == 12
    assert "anchor" in full["mission"] and "fleet_anchor" in full["mission"]
    assert _size(view) < SIZE_LIMIT


def test_start_for_a_worker_names_that_workers_commands(active, monkeypatch, capsys):  # noqa: F811
    root, _ = active
    call = _viewer(active, monkeypatch, capsys, bot="worker")
    _dispatch(root, 2)

    view = call("brief", "--start")["data"]["brief"]

    assert view["bot"] == "worker" and view["counts"]["open"] == 2
    assert view["tasks"]["list_command"] == "claudlobby --json task list --bot worker"
    assert "items" not in view["reports"] and "bots" not in view


def test_start_waits_for_the_startup_hooks_as_the_full_brief_does(active, monkeypatch, capsys):  # noqa: F811
    call = _viewer(active, monkeypatch, capsys)

    assert call("brief", "--start", "--startup-wait", "1")["data"]["brief"]["view"] == "start"


def test_start_is_refused_with_usage_since(active, monkeypatch, capsys):  # noqa: F811
    call = _viewer(active, monkeypatch, capsys)

    error = call("brief", "--start", "--usage-since", "24h", expected=2)["error"]

    assert error["code"] == "invalid_argument" and "--start" in error["message"]


def test_start_is_refused_with_boot(active, monkeypatch, capsys):  # noqa: F811
    root, _ = active
    _viewer(active, monkeypatch, capsys)

    assert main(["--root", str(root), "brief", "--start", "--boot"]) == 2  # plain text: --boot takes no --json
    captured = capsys.readouterr()
    assert "--start and --boot cannot be combined" in captured.out + captured.err
