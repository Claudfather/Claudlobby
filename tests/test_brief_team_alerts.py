"""#2109: a manager's brief also shows its team's alerts, and those of the computer without their text."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from claudlobby import brief as brief_module
from claudlobby import key_problems
from claudlobby.brief import build_brief, format_brief
from claudlobby.plane import ingest
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.registries import SYSTEM_EVENT_SEVERITY
from tests.plane_setup import initialize_plane
from tests.test_brief import _find, _fleet, paths, root  # noqa: F401
from tests.test_debounce_notify import _run

NOW = datetime(2026, 9, 2, 12, 5, tzinfo=timezone.utc)
TEAM, MANAGER, WORKER, BEGAN = "test-fleet", "ari", "alex", 25 * 60
DEAD, NO_ROOM = {"state": "dead"}, {"reason": "no room"}
OWN_NOTE = ("alerts shown are this bot's own critical events; fleet- and host-level alerts (disk_high, memory_high, "
            "reload_failed, ...) are not read here, so absence of an alert is not evidence of health")


def _record(paths, *events, fleet=TEAM, clock_of=timezone.utc):  # noqa: F811
    """Events: (type, whom it is recorded for, minutes before NOW, details[, source]); the team itself is "fleet",
    the computer "host" with ``fleet="_host"``. Their time is written in the zone *clock_of*. The record begins
    25 hours before NOW."""
    initialize_plane(paths.root)
    first = [("keepalive", MANAGER, BEGAN, {"state": "IDLE"})] if fleet != "_host" else []
    for written, rows in ((BEGAN, first), (0, events)):
        raw = [{"event_type": "system", "emitter": "test", "fleet": fleet,
                "source_ref": f"fleet-events:sha:{fleet}-{written}-{at}",
                "occurred_at": (NOW - timedelta(minutes=ago)).astimezone(clock_of).isoformat(),
                "payload": {"event": event, "subject_kind": whom if whom in ("fleet", "host") else "actor",
                            "subject": {"fleet": fleet, "host": "a-computer"}.get(whom, f"bot:{fleet}/{whom}"),
                            "data": {"source": source[0] if source else "test", "data": details}}}
               for at, (event, whom, ago, details, *source) in enumerate(rows)]
        with pytest.MonkeyPatch.context() as clock:
            clock.setattr(ingest, "now_iso", lambda: (NOW - timedelta(minutes=written)).isoformat())
            assert not raw or {one.status for one in emit_batch(paths.root, raw)} == {"committed"}


def _told(number, message="disk is full", event="job_failed"):
    """The details of one `fleet notify`: its moment and its request are new each time."""
    return {"event": event, "message": message, "request_id": f"request-{number}", "at": f"2026-09-02T10:0{number}:00Z"}


def _brief(paths, bot=MANAGER):  # noqa: F811
    brief = build_brief(_fleet(), paths, bot, int(NOW.timestamp()))
    lines = format_brief(brief).splitlines()
    [head] = [at for at, line in enumerate(lines) if line.startswith("ALERTS")]
    return brief, lines[head:lines.index("", head)]


def test_a_managers_brief_has_its_teams_alerts_in_a_group_of_their_own(paths):  # noqa: F811
    _record(paths, ("bridge_down", MANAGER, 50, DEAD), ("reload_failed", "fleet", 40, NO_ROOM),
            ("session_missing", WORKER, 30, {}), ("fleet_notice", "fleet", 20, _told(1)))
    _record(paths, ("reload_failed", "fleet", 40, {"reason": "of another team"}), fleet="other-fleet")
    brief, text = _brief(paths)
    alerts = brief["alerts"]
    assert [(one["type"], one["bot"]) for one in alerts["shown"]] == [("bridge_down", MANAGER)]
    assert (alerts["events"], alerts["problems"]) == (1, 1)
    team = alerts["team"]
    assert (team["events"], team["problems"]) == (1, 1)
    assert [(one["type"], one["bot"], one["about"]) for one in team["shown"]] == [
        ("reload_failed", "fleet", NO_ROOM)]
    assert team["list_command"] == alerts["list_command"].replace(f"--bot {MANAGER}", "--bot fleet")
    assert text[0].startswith("ALERTS: 1 problem in 1 critical event, last 24h, UTC")
    assert text[1:] == ["  bridge_down           state dead  once, 09-02 11:15",
                        "  TEAM: 1 problem in 1 critical event",
                        "    reload_failed         reason no room  once, 09-02 11:25",
                        "  COMPUTER: none"]


def test_a_workers_brief_stays_as_it_was(paths):  # noqa: F811
    _record(paths, ("bridge_down", WORKER, 50, DEAD), ("reload_failed", "fleet", 40, NO_ROOM))
    brief, text = _brief(paths, WORKER)
    assert "team" not in brief["alerts"] and brief["alerts"]["events"] == 1
    assert len(text) == 2 and "TEAM" not in "".join(text)
    [note] = _find(brief, "alerts", "#2109")
    assert note["reason"] == OWN_NOTE


def test_a_managers_own_alerts_are_those_of_a_read_for_that_bot_alone(paths):  # noqa: F811
    _record(paths, ("bridge_down", MANAGER.upper(), 50, DEAD), ("bridge_down", MANAGER, 45, DEAD),
            ("bridge_down", "ariel", 40, DEAD), ("overdue_dispatch", MANAGER, 30, {"task_id": "wi_1"}))
    plane, _ = brief_module.plane_session(paths, TEAM)
    with plane:
        own = brief_module._alerts_section(paths, MANAGER, int(NOW.timestamp()), [], plane=plane)
    managers = _brief(paths)[0]["alerts"]
    assert own["events"] == 3 and {name: managers[name] for name in own} == own


def test_an_alert_told_again_and_again_is_one_line(paths):  # noqa: F811
    _record(paths, *[("fleet_alert", "fleet", 90 - 10 * n, _told(n)) for n in range(1, 5)],
            ("fleet_alert", "fleet", 20, _told(5, message="disk is slow")),
            ("fleet_alert", "fleet", 10, _told(6, event="rollout_check_failed")))
    brief, text = _brief(paths)
    team = brief["alerts"]["team"]
    assert (team["events"], team["problems"]) == (6, 3)
    assert team["shown"][2]["about"] == {"event": "job_failed", "message": "disk is full"}
    assert team["shown"][2]["data"] == _told(4)
    assert text[1:] == ["  TEAM: 3 problems in 6 critical events",
                        "    fleet_alert           rollout_check_failed  message disk is full  once, 09-02 11:55",
                        "    fleet_alert           job_failed  message disk is slow  once, 09-02 11:45",
                        "    fleet_alert           job_failed  message disk is full  4 times, 09-02 10:45 to 11:15",
                        "  COMPUTER: none"]


def test_what_a_repeat_says_of_time_and_number_makes_no_other_problem(paths):  # noqa: F811
    again = "keepalive failed for alex. Still true after {} notice."
    texts = ["keepalive failed for alex", *map(again.format, ("15 min, 2nd", "1 h 5 min, 3rd", "2 d, 11th"))]
    _record(paths, *[("keepalive_failed", "fleet", 90 - 10 * at, {"reason": one}, "alert")
                     for at, one in enumerate(texts)])
    team = _brief(paths)[0]["alerts"]["team"]
    assert (team["events"], team["problems"]) == (4, 1)
    [one] = team["shown"]
    assert one["count"] == 4 and one["about"] == one["data"] == {"reason": texts[-1]}


@pytest.mark.parametrize("other", ["keepalive failed for ari. Still true after 15 min, 2nd notice.",
                                   "keepalive failed for alex. Still true after 15 min, 2nd notice. Look at its timer.",
                                   "keepalive failed for alex. Still true after a while, 2nd notice."])
def test_only_that_form_at_the_end_is_left_out_of_the_comparison(paths, other):  # noqa: F811
    _record(paths, *[("keepalive_failed", "fleet", ago, {"reason": one}, "alert")
                     for ago, one in ((40, "keepalive failed for alex"), (30, other))])
    assert _brief(paths)[0]["alerts"]["team"]["problems"] == 2


@pytest.mark.parametrize("first", ["keepalive failed for alex", "Look at the timer of alex."])
def test_the_words_that_a_repeat_really_gets_are_left_out(paths, tmp_path, first):  # noqa: F811
    """They come from ``debounce_notify`` itself, so a change to them there has to reach ``_REPEAT_WORDS`` too."""
    minute, hour, day = 60, 3600, 86400
    # How long the problem has lasted, and how many notices of it went out before.
    repeats = ((minute, 1), (hour, 2), (hour + 5 * minute, 3), (day, 10), (2 * day + 3 * hour, 20))
    texts = [first, *_run(tmp_path / "pulse", "".join(f"""
        printf 'another|0' > "$state/bot1.session_alerted"
        printf '%s|{notices}' "$(( $(date +%s) - {age} ))" > "$state/bot1.session_alerted.since"
        debounce_notify "$state" bot1 session_alerted _notify "{first}" "manager" 0 ""
        """ for age, notices in repeats))]
    assert len(set(texts)) == 1 + len(repeats), "each repeat got words of its own"
    _record(paths, *[("keepalive_failed", "fleet", 90 - 10 * at, {"reason": one}, "alert")
                     for at, one in enumerate(texts)])
    team = _brief(paths)[0]["alerts"]["team"]
    assert (team["events"], team["problems"]) == (len(texts), 1), texts


def test_the_request_of_another_event_still_tells_two_problems_apart(paths):  # noqa: F811
    _record(paths, *[("compaction_not_proven", WORKER, 50 - n, {"request_id": f"request-{n}"}) for n in (1, 2)])
    assert _brief(paths, WORKER)[0]["alerts"]["problems"] == 2


@pytest.mark.parametrize("event", ["key_problem_opened", "key_problem_reminded"])
def test_a_key_problem_has_its_own_section_and_is_not_told_twice(paths, event):  # noqa: F811
    _record(paths, (event, "fleet", 40, {"key": "SOME_KEY"}), ("reload_failed", "fleet", 30, NO_ROOM))
    team = _brief(paths)[0]["alerts"]["team"]
    assert [one["type"] for one in team["shown"]] == ["reload_failed"] and team["events"] == 1


@pytest.mark.parametrize(("refused", "event"), [(False, "alert_pair_unreachable"), (True, "alert_target_refused")])
def test_the_key_checks_alert_on_the_alert_chat_is_left_out_and_the_pulses_stays(paths, refused, event):  # noqa: F811
    _record(paths, (event, "fleet", 30, {"message": "of the pulse"}, "alert"))
    at = NOW - timedelta(minutes=40)
    group = key_problems.Group("a-problem", key_problems.ALERT_CHAT, "The alert chat", "", "team", "Telegram",
                               "failing", "rejected", "chat not found", None, (), ())
    raw = key_problems.events(TEAM, [key_problems.Notice(key_problems.OPENED, group, at, 0, "It fails.")], at,
                              refused=refused)
    assert {one.status for one in emit_batch(paths.root, raw)} == {"committed"}
    with brief_module.plane_session(paths, TEAM)[0] as plane:
        both = [row["source"] for row in plane.pr.fleet_events(plane.conn, TEAM, event_type=event)]
    assert both == [key_problems.SOURCE, "alert"]
    team = _brief(paths)[0]["alerts"]["team"]
    assert [(one["type"], one["source"]) for one in team["shown"]] == [(event, "alert")] and team["events"] == 1


def test_a_managers_note_says_what_is_read_and_what_a_missing_alert_means(paths):  # noqa: F811
    _record(paths)
    brief, text = _brief(paths)
    [note] = _find(brief, "alerts", "#2109")
    assert note["mode"] == "labeled"
    assert note["reason"] == (
        "alerts shown are the critical events recorded for this bot, for its team and for the computer, those of the "
        "computer without their text; a job that did not run records none, so absence of an alert is not evidence of "
        "health")
    assert text[0].startswith("ALERTS: none in the last 24h, UTC")
    assert text[1:] == ["  TEAM: none", "  COMPUTER: none"]


def test_more_of_the_teams_problems_than_fit_are_counted_with_the_command_for_all(paths):  # noqa: F811
    _record(paths, *[("reload_failed", "fleet", 200 - n, {"reason": f"cause {n}"}) for n in range(25)])
    brief, text = _brief(paths)
    team = brief["alerts"]["team"]
    assert team["problems"] == 25 and [one["about"]["reason"] for one in team["shown"][::19]] == ["cause 24", "cause 5"]
    [cut] = _find(brief, "alerts", "#1600")
    assert cut["count"] == 25
    assert cut["reason"] == ("in the team's alerts, the 20 problems seen last of 25; "
                             f"every event: {team['list_command']}")
    assert text[-2] == f"      ... the 10 seen last of 25 problems; every event: {team['list_command']}"


def test_a_window_with_a_gap_never_says_that_the_team_has_none(paths, monkeypatch):  # noqa: F811
    monkeypatch.setattr(brief_module, "ALERT_WINDOW_H", 72)  # the record begins 25 hours before
    _record(paths)
    assert _brief(paths)[1][1:] == [
        f"  {whose}: no critical event in what could be read" for whose in ("TEAM", "COMPUTER")]


@pytest.mark.parametrize(("cut", "others"), [("fleet", ["ALERTS", "  COMPUTER"]), (MANAGER, ["  TEAM", "  COMPUTER"])])
@pytest.mark.parametrize("details", [[{"reason": f"cause {n}"} for n in range(25)], [{"reason": "x" * 20_000}]],
                         ids=["more than fit", "details cut"])
def test_a_group_that_was_read_whole_says_none_though_another_was_cut(paths, cut, others, details):  # noqa: F811
    _record(paths, *[("reload_failed", cut, 200 - at, one) for at, one in enumerate(details)])
    brief, text = _brief(paths)
    assert len(_find(brief, "alerts", "#1600")) == 1
    said = [line.split(": ", 1) for line in text if ": n" in line]
    assert [whose for whose, _ in said] == others and all(words.split(" ")[0] == "none" for _, words in said)


def test_a_managers_brief_has_the_computers_alerts_by_type_and_never_their_text(paths):  # noqa: F811
    _record(paths, ("reload_failed", "fleet", 40, NO_ROOM))
    _record(paths, ("disk_high", "host", 90, {"mount": "/"}, "disk-monitor"), ("info_only", "host", 80, {}),
            ("disk_high", "host", 30, {"mount": "/backup"}, "disk-monitor"),
            ("unit_failed", "host", 20, {"unit": "a-job.service"}, "a-job"), fleet="_host")
    brief, text = _brief(paths)
    at = {ago: f"2026-09-02T{clock}:00Z" for ago, clock in ((90, "10:35"), (30, "11:35"), (20, "11:45"))}
    assert brief["alerts"]["computer"] == {
        "events": 3, "operator_command": "claudlobby event list --host",
        "shown": [{"type": "unit_failed", "count": 1, "first": at[20], "last": at[20]},
                  {"type": "disk_high", "count": 2, "first": at[90], "last": at[30]}]}
    assert text[text.index("  COMPUTER: 3 critical events"):] == [
        "  COMPUTER: 3 critical events",
        "    unit_failed           once, 09-02 11:45",
        "    disk_high             2 times, 09-02 10:35 to 11:35",
        "    The texts are the operator's to read: `claudlobby event list --host`."]
    assert brief["alerts"]["team"]["events"] == 1 and brief["alerts"]["events"] == 0
    brief, text = _brief(paths, WORKER)
    assert "computer" not in brief["alerts"] and "COMPUTER" not in "".join(text)


def test_the_computers_times_have_the_form_of_the_other_groups(paths):  # noqa: F811
    _record(paths, ("reload_failed", "fleet", 40, NO_ROOM))
    _record(paths, ("disk_high", "host", 40, {}), fleet="_host", clock_of=timezone(timedelta(hours=-4)))
    brief, text = _brief(paths)
    team, computer = (brief["alerts"][whose]["shown"][0] for whose in ("team", "computer"))
    assert computer["first"] == computer["last"] == team["first"] == "2026-09-02T11:25:00Z"
    assert "    disk_high             once, 09-02 11:25" in text


def test_the_computers_alerts_name_no_bot_no_team_and_no_folder(paths):  # noqa: F811
    names = ("othello", "night-watch", "/srv/ledger-books")
    rows = [(event, "host", 60 - at, {"detail": f"{name} is at fault", name: name, "unit": f"claudlobby-{name}.timer"},
             source.format(name))
            for at, (name, source, event) in enumerate(
                (name, source, event) for name in names for source in ("{}", "job-{}", "{}.timer", "disk-monitor")
                for event in ("memory_thrash", "script_error", "vault_sync_failed"))]
    _record(paths)
    _record(paths, *rows, fleet="_host")
    with brief_module.plane_session(paths, TEAM)[0] as plane:
        told = json.dumps(plane.pr.fleet_events(plane.conn, "_host"))
    brief, _text = _brief(paths)
    assert brief["alerts"]["computer"]["events"] == len(rows)
    for name in names:
        assert told.count(name) > 9, "the rows do name it"
        assert name not in format_brief(brief) and name not in json.dumps(brief)


def test_more_of_the_computers_alerts_than_fit_are_counted(paths):  # noqa: F811
    _record(paths)
    events = [name for name, severity in SYSTEM_EVENT_SEVERITY.items() if severity == "critical"][:13]
    _record(paths, *[(event, "host", 60 - at, {}) for at, event in enumerate(events)], fleet="_host")
    brief, text = _brief(paths)
    assert [one["type"] for one in brief["alerts"]["computer"]["shown"]] == events[::-1]
    assert text[-2:] == ["    ... and 3 more kinds, seen before these",
                         "    The texts are the operator's to read: `claudlobby event list --host`."]
