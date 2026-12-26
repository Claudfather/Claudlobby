"""The brief's alerts are one line for each problem, however often it was recorded (#1600)."""

from datetime import datetime, timedelta, timezone

import pytest

from claudlobby.brief import build_brief, format_brief
from claudlobby.plane import ingest
from claudlobby.plane.emit_api import emit_batch
from tests.plane_setup import initialize_plane
from tests.test_brief import _find, _fleet, _losses, _plane_carrier, paths, root  # noqa: F401

NOW = datetime(2026, 9, 2, 12, 5, tzinfo=timezone.utc)
STUCK = {"task_id": "wi_stuck", "assignment_id": "asg_1", "dispatched_at": 1788300000, "expected_by": 1788303600}


def _record(paths, *events, began=30 * 60):  # noqa: F811
    """Events of alex: (type, minutes before NOW, details), in a record that began that many minutes before NOW."""
    initialize_plane(paths.root)
    for written, rows in ((began, [("keepalive", began, {"state": "IDLE"})]), (0, events)):
        with pytest.MonkeyPatch.context() as clock:
            clock.setattr(ingest, "now_iso", lambda: (NOW - timedelta(minutes=written)).isoformat())
            results = emit_batch(paths.root, [{
                "event_type": "system", "emitter": "test", "fleet": "test-fleet",
                "source_ref": f"fleet-events:sha:{written}-{at}",
                "occurred_at": (NOW - timedelta(minutes=ago)).isoformat(),
                "payload": {"event": event, "subject_kind": "actor", "subject": "bot:test-fleet/alex",
                            "data": {"source": "pulse", "data": details}}}
                for at, (event, ago, details) in enumerate(rows)]) if rows else []
        assert {result.status for result in results} <= {"committed"}


def _brief(paths):  # noqa: F811
    brief = build_brief(_fleet(), paths, "alex", int(NOW.timestamp()))
    lines = format_brief(brief).splitlines()
    [head] = [at for at, line in enumerate(lines) if line.startswith("ALERTS")]
    return brief, lines[head:lines.index("", head)]


def test_a_problem_recorded_on_every_sweep_is_one_line_with_its_count(paths):  # noqa: F811
    sweeps = [("overdue_dispatch", 175 - 5 * at, STUCK | {"elapsed_seconds": 300 * at}) for at in range(14)]
    unit = {"unit": "alex.service"}
    _record(paths, ("unit_missing", 24 * 60 - 5, unit), ("unit_missing", 200, unit),
            ("crash_loop", 150, unit | {"restarts": 5}), *sweeps)
    brief, text = _brief(paths)
    alerts = brief["alerts"]
    assert (alerts["window_hours"], alerts["events"], alerts["problems"]) == (24, 17, 3)
    assert [(one["type"], one["count"]) for one in alerts["shown"]] == [
        ("overdue_dispatch", 14), ("crash_loop", 1), ("unit_missing", 2)]
    assert alerts["shown"][0] == {
        "type": "overdue_dispatch", "bot": "alex", "source": "pulse",
        "about": {"task_id": "wi_stuck", "assignment_id": "asg_1"}, "count": 14,
        "first": "2026-09-02T09:10:00Z", "last": "2026-09-02T10:15:00Z", "data": STUCK | {"elapsed_seconds": 3900}}
    assert text[0].startswith("ALERTS: 3 problems in 17 critical events, last 24h, UTC")
    assert text[1:] == ["  overdue_dispatch      wi_stuck  assignment_id asg_1  14 times, 09-02 09:10 to 10:15",
                        "  crash_loop            alex.service  once, 09-02 09:35",
                        "  unit_missing          alex.service  2 times, 09-01 12:10 to 09-02 08:45"]


def test_the_command_for_the_single_events_names_the_bot_and_the_window(paths):  # noqa: F811
    _record(paths, ("unit_missing", 5, {"unit": "alex.service"}))
    brief, text = _brief(paths)
    assert brief["alerts"]["list_command"] == (
        "claudlobby --json event list --bot alex --critical --since 2026-09-01T12:05:00Z --limit 1000")
    assert text[0].startswith("ALERTS: 1 problem in 1 critical event, last 24h, UTC")


@pytest.mark.parametrize("other", [
    ("overdue_dispatch", STUCK | {"task_id": "wi_other"}), ("unit_missing", STUCK),
    ("overdue_dispatch", STUCK | {"a_detail_nobody_knows": 1})], ids=["task", "type", "new detail"])
def test_two_problems_never_share_a_line(paths, other):  # noqa: F811
    event, details = other
    _record(paths, ("overdue_dispatch", 20, STUCK), (event, 10, details), ("overdue_dispatch", 5, STUCK))
    alerts = _brief(paths)[0]["alerts"]
    assert [one["count"] for one in alerts["shown"]] == [2, 1]


def test_a_held_box_is_one_problem_whether_or_not_a_turn_was_running(paths):  # noqa: F811
    held = {"held_since_epoch": 1788300000}
    _record(paths, *(("input_held", 30 - 5 * at, held | {"held_seconds": 1800 + 300 * at, "turn": turn})
                     for at, turn in enumerate(("none", "running", "none"))))
    brief, text = _brief(paths)
    [one] = brief["alerts"]["shown"]
    assert (one["count"], one["about"], one["data"]["turn"]) == (3, {}, "none")
    assert text[1:] == ["  input_held            3 times, 09-02 11:35 to 11:45"]


@pytest.mark.parametrize("event, same, name, values", [
    ("crash_loop", {"unit": "alex.service"}, "state", ("activating/auto-restart", "active/running")),
    ("usage_limit_held", {"limit": "weekly"}, "resume", ("armed", "tried")),
    ("usage_limit_held", {"limit": "weekly"}, "screen", ("menu", "notice"))], ids=["state", "resume", "screen"])
def test_how_a_problem_stands_just_now_does_not_make_it_two(paths, event, same, name, values):  # noqa: F811
    _record(paths, *((event, 20 - 5 * at, same | {name: value}) for at, value in enumerate(values)))
    [one] = _brief(paths)[0]["alerts"]["shown"]
    assert (one["count"], one["about"], one["data"][name]) == (2, same, values[-1])  # the newest value


def test_a_service_down_beside_its_session_and_without_it_are_two_problems(paths):  # noqa: F811
    down = {"unit": "alex.service"}  # what to do differs, whatever the unit's state
    _record(paths, ("service_down", 20, down | {"state": "failed", "session": "up"}),
            ("service_down", 10, down | {"state": "inactive", "session": "missing"}))
    assert [one["about"] for one in _brief(paths)[0]["alerts"]["shown"]] == [
        down | {"session": "missing"}, down | {"session": "up"}]


def test_the_state_of_a_bridge_is_its_fault_and_not_how_it_stands(paths):  # noqa: F811
    _record(paths, *(("bridge_down", ago, {"state": state})  # it names no unit, and records nothing else
                     for ago, state in ((30, "no_token"), (20, "no_bridge"), (10, "no_token"))))
    brief, text = _brief(paths)
    assert [(one["about"], one["count"]) for one in brief["alerts"]["shown"]] == [
        ({"state": "no_token"}, 2), ({"state": "no_bridge"}, 1)]
    assert text[1:] == ["  bridge_down           state no_token  2 times, 09-02 11:35 to 11:55",
                        "  bridge_down           state no_bridge  once, 09-02 11:45"]


def test_two_problems_of_one_name_say_what_differs(paths):  # noqa: F811
    failed = {"script": "a.sh", "exit_code": 1}
    _record(paths, *(("service_down", ago, {"unit": "alex.service", "state": "failed", "session": session})
                     for ago, session in ((40, "up"), (30, "missing"))),
            *(("script_error", ago, failed | {"message": message}) for ago, message in ((20, "no list"), (10, "x" * 99))))
    long = "exit_code 1, message " + "x" * 39 + "…"  # cut at 60 characters
    assert _brief(paths)[1][1:] == [f"  script_error          a.sh  {long}  once, 09-02 11:55",
                                    "  script_error          a.sh  exit_code 1, message no list  once, 09-02 11:45",
                                    "  service_down          alex.service  session missing  once, 09-02 11:35",
                                    "  service_down          alex.service  session up  once, 09-02 11:25"]


def test_events_whose_details_were_cut_are_never_put_together(paths):  # noqa: F811
    _record(paths, *(("script_error", ago, {"message": "x" * 20_000}) for ago in (20, 10)))
    brief, text = _brief(paths)
    assert [(one["count"], one["about"]) for one in brief["alerts"]["shown"]] == [(1, {}), (1, {})]
    [gap] = _find(brief, "alerts", "#1600")
    assert gap["count"] == 2 and "details were cut" in gap["reason"]
    assert text[1:] == ["  script_error          once, 09-02 11:55", "  script_error          once, 09-02 11:45"]


def test_a_cut_keeps_the_problems_seen_last_and_says_how_many_there_are(paths):  # noqa: F811
    _record(paths, *(("overdue_dispatch", 100 - at, {"task_id": f"wi_{at}"}) for at in range(23)))
    brief, text = _brief(paths)
    alerts = brief["alerts"]
    assert (alerts["problems"], alerts["events"]) == (23, 23)
    assert [one["about"]["task_id"] for one in alerts["shown"]] == [f"wi_{at}" for at in range(22, 2, -1)]
    [cut] = _find(brief, "alerts", "#1600")
    assert cut["mode"] == "labeled" and cut["count"] == 23 and alerts["list_command"] in cut["reason"]
    assert len(text) == 1 + 10 + 1 and text[1].split()[1] == "wi_22"
    assert text[-1] == f"    ... the 10 seen last of 23 problems; every event: {alerts['list_command']}"


def test_none_is_said_only_when_the_whole_window_was_read(paths):  # noqa: F811
    _record(paths)
    brief, text = _brief(paths)
    assert (brief["alerts"]["problems"], brief["alerts"]["shown"]) == (0, [])
    assert len(text) == 1 and text[0].startswith("ALERTS: none in the last 24h, UTC")
    assert _find(brief, "alerts", "#1600") == []


@pytest.mark.parametrize("gap", ["young record", "lost emit"])
def test_no_event_in_a_window_with_a_gap_is_not_none(paths, gap):  # noqa: F811
    _record(paths, began=60 if gap == "young record" else 30 * 60)
    if gap == "lost emit":
        _losses(paths, f"{int(NOW.timestamp()) - 60}\tstage_empty\t-\t.1-ev_x.batch.9.tmp")
    brief, text = _brief(paths)
    assert len(text) == 1 and text[0].startswith("ALERTS: no critical event in what could be read of the last 24h, UTC")
    if gap == "young record":
        [label] = _find(brief, "alerts", "#1600")
        assert label["mode"] == "labeled" and "begins 2026-09-02T11:05" in label["reason"]


def test_a_very_long_name_is_cut(paths):  # noqa: F811
    _record(paths, ("unit_missing", 5, {"unit": "u" * 200}))
    assert _brief(paths)[1][1:] == [f"  unit_missing          {'u' * 60}…  once, 09-02 12:00"]


def test_a_name_with_control_characters_cannot_move_the_line(paths):  # noqa: F811
    _record(paths, ("unit_missing", 5, {"unit": "a\x1b[2J\nb"}))
    [line] = _brief(paths)[1][1:]
    assert line.isprintable() and "once, 09-02 12:00" in line
