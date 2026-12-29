"""The ``keys`` and ``jobs`` reads: what a person has to put right on a computer.

The key check's own records are made by its own ``report`` in a real Plane. Replaced: the applied configuration's
teams, and the service manager's answer.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from claudlobby import key_problems as kp
from claudlobby.config import TELEGRAM_PLUGIN_TOKEN_VAR
from claudlobby.key_checks import ALERT_CHAT, SIGN_IN, TOOL_FILE
from claudlobby.plane import problems_read, view
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.fleet_events import fleet_event_request
from claudlobby.plane.owner_key_window import _is_row
from claudlobby.supervision_inventory import InventoryError
from tests.fixtures.key_crew import like
from tests.package_fixtures import source_package
from tests.plane_fixtures import plane_root
from tests.test_key_problems import Run, at, check, row


@pytest.fixture
def computer(tmp_path, monkeypatch):
    """Two teams, ``shop`` with its key check off, and what the reads answer about them."""
    root = plane_root(tmp_path, initialize=True)
    teams = {"crew": True, "shop": False}
    monkeypatch.setattr(problems_read, "_teams", like("claudlobby.plane.problems_read._teams", lambda *_: teams))
    client = TestClient(view.create_app(root, package=source_package()))

    def team(name):
        run = Run(root)
        run.context.fleet = SimpleNamespace(name=name, manager="manager", bots=run.context.fleet.bots)
        return run

    def read(what="keys", state="ok"):
        answer = client.get("/api/" + what).json()
        assert answer["state"] == state, answer
        return answer.get("data")
    return SimpleNamespace(root=root, teams=teams, crew=team("crew"), shop=team("shop"), read=read)


def dead(**more):
    return row(**{"result": "rejected", "detail": "HTTP 401 for /home/user/.env", **more})


def half_a_record(root, team, when, **more):
    """An open problem of ``team`` whose record has lost the most of what it said."""
    emit_batch(root, [fleet_event_request(
        kp.OPENED, fleet=team, subject_kind="fleet", subject=team, source=kp.SOURCE, occurred_at=when,
        data={"problem": "HALF@fleet", "since": when, "reminders": 0, **more})], require_commit=True)


def refuses(why):
    def read(*_, **__):
        raise why
    return read


def test_no_row_a_recent_check_and_nothing_unread_is_every_key_works(computer):
    assert computer.read() == {"problems": [], "more": False, "others": [], "more_others": False, "unread": [], "checks": [
        {"fleet": "crew", "hourly": True, "checked_at": None, "unsure": 0},
        {"fleet": "shop", "hourly": False, "checked_at": None, "unsure": 0}]}
    computer.crew(check(row()), at())
    computer.crew(check(row(), whole=False), at(hours=3))  # one key alone says nothing of the others
    assert computer.read()["checks"][0] == {"fleet": "crew", "hourly": True, "checked_at": at().isoformat(), "unsure": 0}


def test_a_key_every_team_reads_is_one_row_with_each_team_and_the_first_time(computer):
    computer.shop(check(dead(level="host", result="lacks_permission")), at())
    computer.crew(check(dead(level="host"), dead(level="host", bot="writer")), at(hours=1))
    data = computer.read()
    assert data["problems"] == [{
        "id": "LINEAR_API_KEY@host", "service": "linear", "key": "LINEAR_API_KEY", "place": "computer", "place_bot": None,
        "why": "rejected", "fix_key": "LINEAR_API_KEY", "since": at().isoformat(),
        "teams": [{"fleet": "crew", "bots": ["crew/worker", "crew/writer"]}, {"fleet": "shop", "bots": ["shop/worker"]}],
        "help": {"code": "change_shared_file", "command": None, "window": None}}]
    assert "/home/user" not in json.dumps(data) and "401" not in json.dumps(data)
    assert computer.read("keys?fleet=shop")["problems"][0]["teams"] == [{"fleet": "shop", "bots": ["shop/worker"]}]
    assert [each["fleet"] for each in computer.read("keys?fleet=shop")["checks"]] == ["shop"]
    computer.read("keys?fleet=nobody", state="unknown")


def test_a_teams_own_key_is_that_teams_problem_and_goes_once_the_key_works(computer):
    computer.crew(check(dead()), at())
    computer.shop(check(dead(), dead(bot="writer", level="bot", key="SENTRY_TOKEN", service="sentry")), at(hours=1))
    rows = computer.read()["problems"]
    assert [(one["id"], one["place"], one["place_bot"]) for one in rows] == [
        ("LINEAR_API_KEY@fleet/crew", "team", None), ("LINEAR_API_KEY@fleet/shop", "team", None),
        ("SENTRY_TOKEN@bot:writer/shop", "bot", "writer")]
    assert rows[2]["help"] == {
        "code": "set_key", "command": "claudlobby --fleet shop connector keys set SENTRY_TOKEN --bot writer",
        "window": {"fleet": "shop", "bot": "writer", "key": "SENTRY_TOKEN"}}
    computer.crew(check(row()), at(hours=2))
    assert [one["id"] for one in computer.read()["problems"]] == [one["id"] for one in rows[1:]]


def test_another_value_at_fault_is_each_teams_own(computer):
    for run in (computer.crew, computer.shop):
        run(check(row(level="host", at_fault="LINEAR_TEAM", detail="no such team")), at())
    rows = computer.read()["problems"]
    assert [(one["id"], one["why"], one["key"], one["fix_key"]) for one in rows] == [
        (f"LINEAR_API_KEY@host/{team}", "other_value", "LINEAR_API_KEY", "LINEAR_TEAM") for team in ("crew", "shop")]


def test_no_answer_is_no_problem_and_never_reads_as_a_key_that_works(computer):
    for day in range(9):
        computer.crew(check(row(result="no_answer", detail="timed out"), row(key="OTHER", result="unknown", checked=False),
                            row(key="GOOD")), at(days=day))
    data = computer.read()
    assert data["problems"] == [] and [each["unsure"] for each in data["checks"]] == [2, 0]


def test_a_row_says_what_the_newest_answer_is_and_since_when_it_is_open(computer):
    computer.crew(check(dead(), dead(bot="writer")), at())
    computer.crew(check(dead(result="lacks_permission")), at(hours=1))  # no message of its own, so no newer record
    first, = computer.read()["problems"]
    assert (first["why"], first["since"], first["teams"]) == (
        "lacks_permission", at().isoformat(), [{"fleet": "crew", "bots": ["crew/worker"]}])
    computer.crew(check(row(at_fault="LINEAR_TEAM", detail="no such team")), at(hours=2))
    then, = computer.read()["problems"]
    assert (then["id"], then["why"], then["fix_key"], then["since"]) == (
        first["id"], "other_value", "LINEAR_TEAM", at().isoformat())
    computer.crew(check(row(result="no_answer", detail="timed out")), at(hours=3))  # it stays open, as last recorded
    last = computer.read()
    assert [one["id"] for one in last["problems"]] == [first["id"]] and last["checks"][0]["unsure"] == 0


@pytest.mark.parametrize("level", ["host", "root", "fleet", "bot", "env", "secret_files", "channel", ""])
@pytest.mark.parametrize("key,at_fault", [
    ("LINEAR_API_KEY", None), ("LINEAR_API_KEY", "LINEAR_TEAM"), (TELEGRAM_PLUGIN_TOKEN_VAR, None)])
def test_the_help_is_the_step_the_key_checks_own_message_names(level, key, at_fault):
    group, = kp.group_results([dead(level=level, key=key, at_fault=at_fault)])
    said, help_ = kp._fix(group, "crew"), problems_read._help(key, level, at_fault, "worker", "crew")
    assert (help_["code"] == "set_key") == ("connector keys set" in said) == (help_["command"] is not None)
    assert help_["command"] is None or f"`{help_['command']}`" in said
    # The key window opens for just what that command sets, and its door takes the row as it is.
    row = help_["window"]
    assert (row is None) == (help_["command"] is None) and (row is None or _is_row(**row) and help_["command"] == (
        f"claudlobby --fleet {row['fleet']} connector keys set {row['key']}" + (f" --bot {row['bot']}" if row["bot"] else "")))
    if help_["code"] != "set_key":
        place = {"change_shared_file": level, "change_team_file": "fleet" if level == "fleet" else "worker",
                 "change_bot_file": "channel" if level in ("channel", "") else "worker"}[help_["code"]]
        assert place in said


def test_the_sign_in_of_github_and_the_alert_chat_have_steps_of_their_own(computer):
    signed_out = dead(key=SIGN_IN, level="computer", service="github")
    for run in (computer.crew, computer.shop):
        run(check(signed_out, dead(key=ALERT_CHAT, level="computer", service="telegram")), at())
    rows = {one["id"]: one for one in computer.read()["problems"]}
    assert set(rows) == {SIGN_IN + "@computer", f"{ALERT_CHAT}@computer/crew", f"{ALERT_CHAT}@computer/shop"}
    assert rows[SIGN_IN + "@computer"]["help"] == {"code": "sign_in_github", "command": "gh auth login", "window": None}
    assert len(rows[SIGN_IN + "@computer"]["teams"]) == 2 and rows[SIGN_IN + "@computer"]["place"] == "computer"
    chat = rows[f"{ALERT_CHAT}@computer/crew"]
    assert (chat["place"], chat["help"]) == ("team", {"code": "alert_chat", "command": None, "window": None})


def others(data):
    return [(one["id"], one["state"], one["checked_at"]) for one in data["others"]]


def test_a_key_without_a_problem_is_listed_with_its_place_its_bots_and_what_replaces_it(computer):
    computer.crew(check(row(), row(bot="writer"), dead(key="DEAD_KEY"),
                        row(bot="writer", key="SENTRY_TOKEN", level="bot", service="sentry"),
                        row(key="OTHER", service="other", result="unknown", checked=False),
                        row(key="SLOW", service="posthog", result="no_answer", detail="timed out for /home/user/.env"),
                        row(key="tool odd", service="odd", level=TOOL_FILE, result="unknown")), at())
    data = computer.read()
    assert [one["key"] for one in data["problems"]] == ["DEAD_KEY"] and data["unread"] == []
    assert data["checks"][0]["unsure"] == 3  # OTHER, SLOW and the tool
    assert data["others"][0] == {
        "id": "LINEAR_API_KEY@fleet/crew", "service": "linear", "key": "LINEAR_API_KEY", "place": "team", "place_bot": None,
        "teams": [{"fleet": "crew", "bots": ["crew/worker", "crew/writer"]}],
        "help": {"code": "set_key", "command": "claudlobby --fleet crew connector keys set LINEAR_API_KEY",
                 "window": {"fleet": "crew", "bot": None, "key": "LINEAR_API_KEY"}},
        "state": "works", "checked_at": at().isoformat()}
    assert [(one["key"], one["state"], one["place"], one["place_bot"]) for one in data["others"][1:]] == [
        ("OTHER", "not_tested", "team", None), ("SLOW", "no_answer", "team", None), ("SENTRY_TOKEN", "works", "bot", "writer")]
    assert data["others"][3]["help"]["command"] == "claudlobby --fleet crew connector keys set SENTRY_TOKEN --bot writer"
    assert "/home/user" not in json.dumps(data) and "timed out" not in json.dumps(data) and "HTTP" not in json.dumps(data)


def test_a_key_tested_alone_has_the_time_of_that_answer(computer):
    computer.crew(check(row(), row(key="SECOND")), at())
    computer.crew(check(row(), whole=False), at(hours=1))
    assert others(computer.read()) == [("LINEAR_API_KEY@fleet/crew", "works", at(hours=1).isoformat()),
                                       ("SECOND@fleet/crew", "works", at().isoformat())]


def test_a_key_every_team_reads_is_one_row_with_the_answer_that_says_least_for_it(computer):
    computer.crew(check(row(level="host")), at())
    computer.shop(check(row(level="host"), row(level="host", bot="writer")), at(hours=1))
    one, = computer.read()["others"]
    assert (one["place"], one["help"], one["checked_at"]) == (
        "computer", {"code": "change_shared_file", "command": None, "window": None}, at(hours=1).isoformat())
    assert one["teams"] == [{"fleet": "crew", "bots": ["crew/worker"]}, {"fleet": "shop", "bots": ["shop/worker", "shop/writer"]}]
    computer.crew(check(row(level="host", result="no_answer")), at(hours=2))
    computer.shop(check(row(level="host")), at(hours=3))
    assert others(computer.read()) == [("LINEAR_API_KEY@host", "no_answer", at(hours=2).isoformat())]
    computer.crew(check(dead(level="host")), at(hours=4))  # a problem in one team is the row of them all
    data = computer.read()
    assert [one["id"] for one in data["problems"]] == ["LINEAR_API_KEY@host"] and data["others"] == []
    assert others(computer.read("keys?fleet=shop")) == [("LINEAR_API_KEY@host", "works", at(hours=3).isoformat())]


@pytest.fixture
def no_problem_on_record(monkeypatch):
    monkeypatch.setattr(problems_read, "open_problems", like("claudlobby.key_problems.open_problems", lambda *_: []))


def test_a_key_that_fails_without_a_problem_on_record_does_not_read_as_well(computer, no_problem_on_record):
    computer.crew(check(dead()), at())
    data = computer.read()
    assert others(data) == [("LINEAR_API_KEY@fleet/crew", "fails", at().isoformat())] and data["checks"][0]["unsure"] == 1


def test_a_failure_by_another_setting_names_that_one_and_has_its_own_time(computer, no_problem_on_record):
    computer.crew(check(row(at_fault="LINEAR_TEAM"), row(bot="writer")), at())
    computer.crew(check(row(bot="writer"), whole=False), at(hours=1))
    one, = computer.read()["others"]
    assert (one["key"], one["state"], one["checked_at"]) == ("LINEAR_API_KEY", "fails", at().isoformat())
    assert one["help"] == {"code": "set_key", "command": "claudlobby --fleet crew connector keys set LINEAR_TEAM",
                           "window": {"fleet": "crew", "bot": None, "key": "LINEAR_TEAM"}}


def test_of_two_teams_answers_a_failure_counts_first_and_no_test_last(computer, no_problem_on_record):
    said = [("fails", {"result": "rejected"}), ("no_answer", {"result": "no_answer"}), ("works", {}),
            ("not_tested", {"result": "unknown", "checked": False})]
    pairs = [(first, last) for n, first in enumerate(said) for last in said[n + 1:]]
    for hour, ((state, first), (_, last)) in enumerate(pairs):
        for crew, shop in ((first, last), (last, first)):
            computer.crew(check(row(level="host", **crew)), at(hours=hour))
            computer.shop(check(row(level="host", **shop)), at(hours=hour))
            assert others(computer.read()) == [("LINEAR_API_KEY@host", state, at(hours=hour).isoformat())]


def test_a_part_of_another_key_has_no_row_of_its_own(computer):
    computer.crew(check(row(key="GITHUB_APP_PRIVATE_KEY_PATH", service="github-app"),
                        row(key="GITHUB_APP_ID", service="github-app", part_of="GITHUB_APP_PRIVATE_KEY_PATH")), at())
    assert [one["key"] for one in computer.read()["others"]] == ["GITHUB_APP_PRIVATE_KEY_PATH"]


@pytest.mark.parametrize("part", [{"key": "SOME KEY"}, {"service": "x\ny"}, {"level": "elsewhere"}, {"bot": "two words"}])
def test_nothing_of_an_answer_in_another_shape_is_passed_on(computer, part):
    computer.crew(check(row(**part), row(key="GOOD")), at())
    data = computer.read()
    assert ([one["key"] for one in data["others"]], data["unread"]) == (["GOOD"], ["crew"])


def test_a_record_that_does_not_say_enough_names_its_team_as_unread(computer):
    computer.crew(check(dead()), at())
    computer.shop(check(dead()), at())
    half_a_record(computer.root, "crew", at(hours=1).isoformat())
    data = computer.read()
    assert data["unread"] == ["crew"] and len(data["problems"]) == 2


WHOLE = {"problem": "SOME_KEY@fleet", "key": "SOME_KEY", "level": "fleet", "service": "linear", "result": "rejected",
         "at_fault": None, "bots": ["worker"]}


@pytest.mark.parametrize("part", [
    {}, {"key": "SOME KEY", "problem": "SOME KEY@fleet"}, {"key": "SOME_KEY\n", "problem": "SOME_KEY\n@fleet"},
    {"problem": "OTHER@fleet"}, {"key": 7}, {"level": "elsewhere", "problem": "SOME_KEY@elsewhere"},
    {"level": "bot", "problem": "SOME_KEY@bot:two words"}, {"result": "works"}, {"result": ["rejected"]},
    {"at_fault": "two words"}, {"at_fault": ""}, {"bots": "worker"}, {"bots": ["a\nb"]}, {"bots": [None]},
    {"service": "x\ny"}, {"service": None}])
def test_nothing_of_a_record_in_another_shape_is_passed_on(computer, part):
    half_a_record(computer.root, "crew", at().isoformat(), **{**WHOLE, **part})
    data = computer.read()
    assert (len(data["problems"]), data["unread"]) == ((0, ["crew"]) if part else (1, []))


def test_answers_that_cannot_be_read_name_their_team_as_unread(computer, monkeypatch):
    computer.crew(check(row()), at())
    monkeypatch.setattr(problems_read, "_answers", like("claudlobby.key_problems._answers", lambda *_: {}))
    data = computer.read()
    assert data["unread"] == ["crew"] and data["checks"][0]["checked_at"] is None


def test_a_long_list_says_there_is_more(computer, monkeypatch):
    monkeypatch.setattr(problems_read, "KEYS_LIMIT", 1)
    computer.crew(check(dead(key="FIRST")), at())
    computer.crew(check(dead(key="FIRST"), dead(key="SECOND")), at(hours=1))
    data = computer.read()
    assert ([one["key"] for one in data["problems"]], data["more"], data["more_others"]) == (["FIRST"], True, False)
    computer.shop(check(row(), row(key="SECOND")), at())
    data = computer.read("keys?fleet=shop")
    assert ([one["key"] for one in data["others"]], data["more"], data["more_others"]) == (["LINEAR_API_KEY"], False, True)


def test_the_teams_are_those_of_the_applied_configuration(computer, monkeypatch):
    computer.crew(check(dead()), at())
    computer.shop(check(dead()), at())
    del computer.teams["shop"]  # it was taken off this computer: nobody can put its key right any more
    assert [one["id"] for one in computer.read()["problems"]] == ["LINEAR_API_KEY@fleet/crew"]
    computer.read("keys?fleet=shop", state="unknown")
    monkeypatch.setattr(problems_read, "_teams", lambda *_: None)
    data = computer.read()
    assert [(each["fleet"], each["hourly"]) for each in data["checks"]] == [("crew", None), ("shop", None)]
    assert len(data["problems"]) == 2


def test_a_check_is_hourly_when_the_applied_configuration_runs_it(monkeypatch):
    def unit(name, fleet, enroll=True, scope="fleet"):
        return {"source": f"/units/{name}", "scope": scope, "fleet": fleet, "enroll": enroll}

    applied = {"fleets": {"crew": {}, "shop": {}, "desk": {}}, "units": [
        unit("com.c.creds-check.timer", "crew"), unit("com.s.creds-check.timer", "shop", enroll=False),
        unit("com.d.fleet-pulse.timer", "desk"), unit("claudlobby-disk-monitor.timer", None, scope="host")]}
    read = "claudlobby.active_config.read_current_config"
    monkeypatch.setattr(read, like(read, lambda *_, **__: applied))
    package = SimpleNamespace(installation=object())
    assert problems_read._teams(Path("/root"), package) == {"crew": True, "shop": False, "desk": False}
    del applied["units"]
    assert problems_read._teams(Path("/root"), package) is None
    assert problems_read._teams(Path("/root"), SimpleNamespace(installation=None)) is None


def failed(unit, scope="host", fleet=None, state="failed", surface="systemd", template=None,
           detail="ActiveState=failed SubState=failed Result=exit-code ExecMainStatus=1"):
    return {"unit": unit, "scope": scope, "fleet": fleet, "bot": None, "surface": surface, "state": state,
            "detail": detail, "template": template}


def between_starts(unit, result="exit-code", **more):
    """A service that its service manager starts again after it ended."""
    return failed(unit, state="running", detail=f"ActiveState=activating SubState=auto-restart Result={result} ExecMainStatus=1", **more)


def test_a_failed_job_is_named_as_its_configuration_names_it(computer, monkeypatch):
    units = [failed("claudlobby-disk-monitor.service"), failed("mine-disk-monitor.timer"), failed("mine-plane-prune", surface="launchd"),
             failed("com.example.crew.creds-check.service", "fleet", "crew"),
             failed("com.example.crew.fleet-pulse.service", "fleet", "crew", state="running",
                    detail="ActiveState=activating SubState=start Result=success ExecMainStatus=0"),
             between_starts("claudlobby-plane-daemon.service"), between_starts("claudlobby-plane-view.service", "success"),
             between_starts("claudlobby-disk-monitor.service"),
             failed("com.example.crew.lead.service", "bot", "crew"),
             failed("com.example.crew.job-failed@x.service.service", "fleet", "crew", template="com.example.crew.job-failed@.service")]
    read = "claudlobby.failed_units.read_failed_units"
    monkeypatch.setattr(read, like(read, lambda *_, **__: {"units": units}))
    data = computer.read("jobs")
    look = {"code": "show_failed", "command": "claudlobby host supervision failed"}
    assert data == {"jobs": [
        {"id": "disk-monitor", "job": "disk-monitor", "fleet": None, "state": "failed", "help": look},
        {"id": "plane-daemon", "job": "plane-daemon", "fleet": None, "state": "restarting", "help": look},
        {"id": "plane-prune", "job": "plane-prune", "fleet": None, "state": "failed", "help": look},
        {"id": "creds-check/crew", "job": "creds-check", "fleet": "crew", "state": "failed", "help": look}]}
    units.clear()
    assert computer.read("jobs") == {"jobs": []}


@pytest.mark.parametrize("why", [InventoryError("no manager"), OSError("gone"), subprocess.TimeoutExpired("systemctl", 1)])
def test_a_service_manager_that_does_not_answer_is_never_all_well(computer, monkeypatch, why):
    monkeypatch.setattr("claudlobby.failed_units.read_failed_units", refuses(why))
    assert computer.read("jobs", state="unavailable") is None
