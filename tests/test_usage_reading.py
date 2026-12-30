"""`host usage-reading` (#2461): a weekly-limit figure that a person writes down, and how managers see it."""

from datetime import datetime, timedelta, timezone
from functools import partial
import sqlite3
import time

import pytest

from claudlobby.__main__ import main
from claudlobby.brief import build_brief, format_brief
from claudlobby.paths import Paths
from claudlobby.plane import emit_api
from claudlobby.plane.db import open_ro
from claudlobby.plane.fleet_events import fleet_event_request
from claudlobby.plane.registries import SYSTEM_EVENT_SEVERITY
from claudlobby.plane.retention import PRUNABLE_SYSTEM_EVENTS
from claudlobby.usage_reading import read_usage_readings, record_usage_reading, usage_readings
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — selected activation
from tests.package_fixtures import source_package
from tests.test_brief import _find, _fleet, _seed_plane_for
from tests.test_releases import installed  # noqa: F401 — cold fixture dependency
from tests.test_task_write_cli import _call, active  # noqa: F401 — real selected activation fixture

HOUR, DAY = 3600, 86400


@pytest.fixture
def computer(active):  # noqa: F811
    """The data folder of a computer with two teams. Each has the manager ari and the worker alex."""
    root, _release = active
    for team in ("north", "south"):
        _seed_plane_for(Paths(root=root, fleet_dir=None, package=source_package()), team)
    return root


def _ago(seconds):
    """The time that many seconds ago, as a person types it, in a zone of their own."""
    return (datetime.now(timezone(timedelta(hours=1))) - timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _record(capsys, root, *options, expected=0):
    return _call(capsys, root, "host", "usage-reading", "record", "--used", "90", "--source", "usage page", *options,
                 expected=expected)


def _down():
    raise sqlite3.OperationalError("unable to open database file")


def _event(**data):
    """A reading as another writer's event, whole but for what is named here."""
    now = datetime.now(timezone.utc)
    whole = {"login": None, "used_percent": 40, "source": "other page", "read_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
             "resets_at": None, "written_at": now.isoformat(timespec="microseconds"), "by": "operator"}
    return fleet_event_request("usage_reading", fleet="_host", subject_kind="fleet", subject="_host", source="other",
                               data={**whole, **data})


def _shown(capsys, root):
    return _call(capsys, root, "host", "usage-reading", "show")["data"]["usage_readings"]


def _brief(root, team="north", bot="ari", *, days=0):
    """The brief of this bot, so many days from now."""
    return build_brief(_fleet(name=team), Paths(root=root, fleet_dir=None, package=source_package()), bot,
                       int(time.time()) + days * DAY)


def _said(brief):
    """What the brief says between its heading and the mission, but for the count of what it cannot serve."""
    text = format_brief(brief).splitlines()
    return [line.strip() for line in text[1:text.index("")] if "degraded field" not in line]


def test_a_reading_written_once_reaches_the_managers_of_both_teams(computer, capsys):
    typed = _ago(3 * HOUR + 24 * 60)
    answer = _record(capsys, computer, "--read-at", typed)["data"]
    assert answer["replaces"] is None
    for team in ("north", "south"):
        assert _said(_brief(computer, team)) == ["week 90 % used, read 3h24m ago (usage page)"]
        assert _said(_brief(computer, team, "alex")) == [] == _brief(computer, team, "alex")["usage_readings"]
    reading, = _brief(computer)["usage_readings"]
    assert 0 <= reading.pop("age_secs") - (3 * HOUR + 24 * 60) < 60
    assert datetime.fromisoformat(reading.pop("read_at").replace("Z", "+00:00")) == datetime.fromisoformat(typed)
    assert reading == {"login": None, "used_percent": 90, "source": "usage page", "by": "operator", "resets_at": None,
                       "week_over": False, "dated_ahead": False}


def test_a_reading_is_not_one_more_computer(computer, capsys):
    """A question for this computer's own figures finds the computer by itself, because there is only one."""
    emit_api.emit_batch(computer, [{
        "event_type": "metric_sample", "emitter": "host-probe", "fleet": "_host", "occurred_at": _ago(60),
        "payload": {"subject_kind": "host", "subject": "desk", "metric": "host.swap_pages",
                    "value": {"in": 1, "out": 2}}}])
    _record(capsys, computer)
    answer = _call(capsys, computer, "plane", "samples", "host.swap_pages")["data"]
    assert (answer["subject"], len(answer["samples"])) == ("desk", 1)


def test_the_reading_written_last_stands_for_its_login(computer, capsys):
    """So a typing mistake is put right by writing again, also with an earlier time. Another login keeps its own."""
    _record(capsys, computer, "--used", "9")
    _record(capsys, computer, "--used", "40", "--login", "second")
    assert main(["--root", str(computer), "host", "usage-reading", "record", "--used", "90", "--source", "usage page",
                 "--read-at", _ago(2 * HOUR)]) == 0
    stands = "week 90 % used, read 2h00m ago (usage page)"
    assert capsys.readouterr().out.splitlines() == [
        f"Written down: {stands}", "It replaces: week 9 % used, read just now (usage page)",
        "The full brief of every manager on this computer shows it, with its age."]
    both = [stands, "login second: week 40 % used, read just now (usage page)"]
    assert _said(_brief(computer)) == both
    assert main(["--root", str(computer), "host", "usage-reading", "show"]) == 0
    assert capsys.readouterr().out.splitlines() == both


def test_no_figure_is_shown_once_the_week_is_over(computer, capsys):
    """It is over at the time that was named for it, else 7 days after the reading. After 14 days nothing is said."""
    _record(capsys, computer)
    _record(capsys, computer, "--login", "second", "--resets-at", _ago(-2 * DAY))
    figure = "week 90 % used, read {}d0h ago (usage page)"
    over = "the week has started again since the last reading (read {}d0h ago, usage page)"
    for days, first, second in ((1, figure, figure), (2, figure, over), (6, figure, over), (7, over, over)):
        brief = _brief(computer, days=days)
        assert _said(brief) == [first.format(days), "login second: " + second.format(days)]
        assert [reading["used_percent"] for reading in brief["usage_readings"]] == [
            90 if line is figure else None for line in (first, second)]
    assert _said(_brief(computer, days=14)) == [] == _brief(computer, days=14)["usage_readings"]


@pytest.mark.parametrize("first, second, looks", [
    (timedelta(hours=1), timedelta(0), (timedelta(0), timedelta(minutes=65))),
    (timedelta(0), timedelta(days=-2), (timedelta(days=-2), timedelta(0), timedelta(hours=1)))],
    ids=["ahead at the first reading", "behind at the second reading"])
def test_a_wrong_clock_never_brings_a_replaced_reading_back(computer, first, second, looks):
    """40 is written, then 90, and the clock is wrong for one of them by the time that is named. It is looked at while
    the clock is wrong, once it is right, and later."""
    now = datetime.now(timezone.utc)
    for used, wrong in ((40, first), (90, second)):
        record_usage_reading(computer, now + wrong, used=used, source="usage page")
    for look in looks:
        assert [reading["used_percent"] for reading in read_usage_readings(computer, now + look)] == [90], look


def test_a_reading_dated_ahead_of_the_clock_shows_no_figure(computer, capsys):
    """The clock was set back since, or it was ahead when the reading was written. The next reading puts it right."""
    _record(capsys, computer, "--read-at", _ago(6 * DAY))
    ahead = _brief(computer, days=-30)
    assert _said(ahead) == ["no figure: the last reading is dated later than this computer's clock (usage page)"]
    reading, = ahead["usage_readings"]
    assert (reading["used_percent"], reading["age_secs"], reading["week_over"], reading["dated_ahead"]) == (
        None, None, False, True)
    record_usage_reading(computer, datetime.now(timezone.utc) + timedelta(days=30), used=10, source="other page")
    assert _said(_brief(computer)) == ["no figure: the last reading is dated later than this computer's clock (other page)"]
    _record(capsys, computer)
    assert _said(_brief(computer)) == ["week 90 % used, read just now (usage page)"]


def test_a_replaced_reading_does_not_come_back(computer, capsys):
    """The one that stands was read longer ago than the one it replaced, and is too old to be shown before that one."""
    _record(capsys, computer, "--used", "9")
    _record(capsys, computer, "--read-at", _ago(6 * DAY))
    assert _said(_brief(computer, days=7)) == [
        "the week has started again since the last reading (read 13d0h ago, usage page)"]
    assert _said(_brief(computer, days=9)) == []


def test_what_is_no_reading_is_refused_by_name(computer, capsys):
    """A number behind a time's flag is that many seconds ago."""
    for flag, value in (
        ("--used", "101"), ("--used", "-1"),
        ("--read-at", "yesterday"), ("--read-at", "2026-01-05T08:31"), ("--read-at", -HOUR), ("--read-at", 8 * DAY),
        ("--resets-at", HOUR), ("--resets-at", -8 * DAY),
        ("--source", "  "), ("--source", "two\nlines"), ("--source", "x" * 81), ("--source", "someone@example.com"),
        ("--login", "someone@example.com"), ("--login", ""),
    ):
        error = _record(capsys, computer, flag, value if isinstance(value, str) else _ago(value), expected=2)["error"]
        assert error["code"] == "invalid_argument" and error["message"].startswith(flag + " "), (flag, value)
    assert _shown(capsys, computer) == []


def test_only_a_person_writes_one_down(computer, capsys, monkeypatch):
    for caller, value in (("BOT_ID", "ari"), ("FLEET_ROOT", str(computer / "local" / "north")),  # a timer has this
                          ("CLAUDLOBBY_TIMER_CONTEXT", "ari")):
        with monkeypatch.context() as env:
            env.setenv(caller, value)
            refused = _record(capsys, computer, expected=4)
        assert refused["error"]["message"] == "only a person at this computer may write down a usage reading", caller
    assert _shown(capsys, computer) == []


def test_a_team_cannot_be_named(computer, capsys):
    error = _call(capsys, computer, "--fleet", "north", "host", "usage-reading", "show", expected=2)["error"]
    assert error["message"] == "a usage reading belongs to this computer and to no team: leave --fleet and --seed out"


def test_a_reading_that_the_shared_record_does_not_take_waits_nowhere(computer, capsys, monkeypatch):
    """One that came into the record later would replace a newer one. So the person hears of it and writes it again."""
    _record(capsys, computer, "--used", "40")
    with monkeypatch.context() as away:
        away.setattr(emit_api, "emit_batch", partial(emit_api.emit_batch, conn_factory=_down))
        error = _record(capsys, computer, expected=6)["error"]
    assert error["code"] == "unavailable" and error["message"].startswith(
        "the shared record did not take the reading (unable to open database file), and nothing is kept for later. ")
    _call(capsys, computer, "plane", "spool", "retry")
    assert [reading["used_percent"] for reading in _shown(capsys, computer)] == [40]


def test_without_a_reading_the_brief_says_nothing(computer, capsys):
    brief = _brief(computer)
    assert brief["usage_readings"] == [] == _said(brief) and _find(brief, "usage_readings") == []
    assert main(["--root", str(computer), "host", "usage-reading", "show"]) == 0
    assert capsys.readouterr().out == "The shared record has no weekly-limit reading of the last 14 days.\n"


def test_a_brief_that_cannot_read_them_says_so(computer, monkeypatch):
    def unreadable(_conn, _now):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("claudlobby.brief.usage_readings", unreadable)
    brief = _brief(computer)
    entry, = _find(brief, "usage_readings", "#2461")
    assert entry["mode"] == "omitted" and "database is locked" in entry["reason"]
    assert brief["usage_readings"] == [] == _said(brief)


def test_an_event_that_is_no_reading_is_passed_over(computer, capsys):
    """Any writer's event can be anything. A manager's brief and the command go on with the readings that are some."""
    _record(capsys, computer)
    emit_api.emit_batch(computer, [_event(**wrong) for wrong in (
        {"login": 5}, {"login": ["second"]}, {"login": "two words"}, {"used_percent": "40"}, {"used_percent": 101},
        {"source": None}, {"source": "two\nlines"}, {"by": "timer"}, {"resets_at": 5}, {"written_at": None},
        {"written_at": "2026-01-05T08:31:00"}, {"read_at": 5}, {"read_at": "yesterday"}, {"read_at": "2026-01-05T08:31"},
        {"read_at": "9999-12-31T23:59:59Z"})])
    emit_api.emit_batch(computer, [fleet_event_request(
        "usage_reading", fleet="_host", subject_kind="fleet", subject="_host", source="other", data={})])
    for readings in (_brief(computer)["usage_readings"], _shown(capsys, computer)):
        assert [reading["used_percent"] for reading in readings] == [90]
    emit_api.emit_batch(computer, [_event()])  # with nothing wrong it is a reading like any other
    assert [reading["used_percent"] for reading in _shown(capsys, computer)] == [40]


def test_the_computers_other_events_cost_a_brief_nothing(computer, capsys):
    """A computer's timers write an event every few minutes. The steps SQLite takes for the reading stay the same."""
    _record(capsys, computer)

    def steps():
        conn, _why = open_ro(computer)
        taken = []
        conn.set_progress_handler(lambda: taken.append(None), 1)
        assert [reading["used_percent"] for reading in usage_readings(conn, datetime.now(timezone.utc))] == [90]
        conn.close()
        return len(taken)

    before = steps()
    emit_api.emit_batch(computer, [fleet_event_request(
        "vault_sync", fleet="_host", subject_kind="host", subject="desk", source="timer", data={"run": run})
        for run in range(300)])
    assert steps() < before + 20


def test_a_reading_is_a_notice_and_kept_for_good():
    assert SYSTEM_EVENT_SEVERITY["usage_reading"] == "notice" and "usage_reading" not in PRUNABLE_SYSTEM_EVENTS
