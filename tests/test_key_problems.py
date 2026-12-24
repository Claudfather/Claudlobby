"""The key check's record and its messages (#3400, part 2b).

``key_problems`` keeps each run's answers in a real Plane here (``plane_root``)
and turns them into problems: opened and ended only on a definite answer, one
message when one opens, reminders at 1, 3 and 7 days and then weekly, one when
it ends, and nothing more however often the check runs. The carriers are
replaced by recorders: what is sent, and to whom, is the contract.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
import sqlite3
from types import SimpleNamespace

import pytest

from claudlobby import key_problems as kp
from claudlobby.key_checks import ALERT_CHAT, DEFINITE, TOOL_FILE, Answer, AlertRoute, FleetCheck, KeyResult
from claudlobby.plane import db as plane_db
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.fleet_events import fleet_event_request
from tests.fixtures.key_crew import like
from tests.plane_fixtures import plane_root, ro

T0 = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
FLEET = "f"


def at(hours: float = 0, days: float = 0) -> datetime:
    return T0 + timedelta(hours=hours, days=days)


def row(bot="worker", key="LINEAR_API_KEY", level="fleet", result="works", detail="HTTP 200",
        at_fault=None, checked=True, part_of=None, service="linear"):
    return KeyResult(bot, key, service, level, result, detail, at_fault, checked, part_of)


def alert_row(result, detail):
    return KeyResult("manager", ALERT_CHAT, "telegram", "computer", result, detail)


def check(*rows, route=None, whole=True):
    return FleetCheck(tuple(rows), route, len(rows), 0.1, whole)


class Run:
    """One fleet's key-check runs against a real Plane, with the carriers
    recorded rather than sent."""

    def __init__(self, root):
        self.root = root
        bots = {name: None for name in ("manager", "worker", "writer", "tester", "other")}
        self.context = SimpleNamespace(fleet=SimpleNamespace(name=FLEET, manager="manager", bots=bots),
                                       paths=SimpleNamespace(root=root, package=None))
        self.sent: list[tuple[str, str]] = []
        self.delivered: list[tuple[str, str]] = []

    def notify(self, context, found, event, text):
        self.sent.append((event, text))
        return f"{event}: recorded"

    def deliver(self, context, bot, text):
        self.delivered.append((bot, text))
        return f"{bot}: recorded"

    def __call__(self, found, now, **kwargs):
        return kp.report(self.context, found, now=now, notify=self.notify, deliver=self.deliver,
                         **kwargs)

    def events(self):
        return [e for e, _ in self.sent]


@pytest.fixture
def run(tmp_path):
    return Run(plane_root(tmp_path, initialize=True))


def test_a_message_goes_to_the_carrier_in_a_call_that_it_takes(run, monkeypatch):
    """A call that it does not take would read as a message that did not arrive, and nothing more."""
    carrier, sent = "claudlobby.recording_alerts.send_fleet_notification", []

    def send(_context, _package, manager, *, message, event, trusted_tiers, **_rest):
        sent.append((manager, event, message, trusted_tiers))
        return SimpleNamespace(manager=SimpleNamespace(status="submitted"), telegram=SimpleNamespace(status="unconfigured"))

    transport = "claudlobby.message_context._transport"
    monkeypatch.setattr(transport, like(transport, lambda _context, bot: bot))
    monkeypatch.setattr(carrier, like(carrier, send))
    route = AlertRoute("-1001234567890", "manager", {"TELEGRAM_GROUP_CHAT_ID": "-1001234567890"})
    said = kp._notify(run.context, check(route=route), "key_problem_opened", "a key fails")
    assert said == "key_problem_opened: manager submitted, telegram unconfigured"
    assert sent == [("manager", "key_problem_opened", "a key fails", route.tiers)]


def test_the_reminder_ladder_is_1_3_7_days_then_weekly():
    assert [kp.reminder_due(n) for n in range(6)] == [1, 3, 7, 14, 21, 28]


def test_one_message_opens_a_problem_and_24_hourly_runs_send_no_more(run):
    dead = check(row(result="rejected", detail="HTTP 401: the provider refused the key"))
    for hour in range(24):
        run(dead, at(hours=hour))
    assert run.events() == ["key_problem_opened"]
    assert "Bots: worker" in run.sent[0][1] and "LINEAR_API_KEY (fleet)" in run.sent[0][1]
    assert "`claudlobby --fleet f connector keys set LINEAR_API_KEY`" in run.sent[0][1]
    # The worker that needs it is told to pause, once.
    assert [bot for bot, _ in run.delivered] == ["worker"]


def test_reminders_follow_the_age_of_the_problem_not_the_run_count(run):
    dead = check(row(result="rejected"))
    reminded_at = []
    for hour in range(0, 24 * 16, 6):
        before = len(run.sent)
        run(dead, at(hours=hour))
        if len(run.sent) > before and run.sent[-1][0] == "key_problem_reminded":
            reminded_at.append(hour // 24)
    assert reminded_at == [1, 3, 7, 14]
    assert "still open after 7 days" in [t for e, t in run.sent if e == "key_problem_reminded"][2]
    # A reminder goes to the manager and the chat, not again to the paused bot.
    assert len(run.delivered) == 1


def test_works_ends_the_problem_once_and_the_bots_take_the_work_up_again(run):
    run(check(row(result="missing", detail="no level sets LINEAR_API_KEY")), at())
    run(check(row(result="works")), at(hours=1))
    run(check(row(result="works")), at(hours=2))
    assert run.events() == ["key_problem_opened", "key_problem_recovered"]
    assert run.delivered[-1][0] == "worker" and "[key problem ended]" in run.delivered[-1][1]
    # A later refusal is a new problem, with a new opening message.
    run(check(row(result="rejected")), at(hours=3))
    assert run.events()[-1] == "key_problem_opened"


def test_a_key_that_works_for_one_bot_ends_its_problem_beside_a_use_that_has_no_check(run):
    """A second bot has it for a tool, and nothing checks that. Its row comes first, and is no answer about the key."""
    unchecked = row(bot="tester", result="unknown", checked=False, service="bank", detail="Not checked: no check is written")
    refused = row(result="rejected", detail="HTTP 401: the provider refused the key")
    (group,) = kp.group_results([unchecked, row()])
    assert (group.state, group.result, group.service, group.detail) == ("works", "works", "linear", "HTTP 200")
    assert kp.group_results([unchecked])[0].state == "unchecked"
    assert kp.group_results([unchecked, row(), row(bot="writer", result="no_answer")])[0].state == "unverified"
    run(check(unchecked, refused), at())
    run(check(unchecked, row()), at(hours=1))
    assert run.events() == ["key_problem_opened", "key_problem_recovered"]
    assert [bot for bot, text in run.delivered if "[key problem ended]" in text] == ["tester", "worker"]
    with ro(run.root) as conn:
        assert kp.open_problems(conn, FLEET) == []


def test_a_problem_stays_open_while_a_tool_that_may_use_the_key_cannot_be_read(run):
    """Only the tool uses it, so a run that cannot read the tool has no row for the key, and that ends nothing."""
    tool = row(key="tool bank", level=TOOL_FILE, result="unknown", service="bank", detail="which keys it reads is not known")
    run(check(row(level="", result="missing"), row(bot="writer", level="", result="missing")), at())
    for hour in (1, 2):
        run(check(tool, row(bot="writer", key="OTHER_KEY")), at(hours=hour))
    assert run.events() == ["key_problem_opened"] and [bot for bot, _ in run.delivered] == ["worker", "writer"]
    with ro(run.root) as conn:
        assert [problem["key"] for problem in kp.open_problems(conn, FLEET)] == ["LINEAR_API_KEY"]
    # The tool can be read again, and its key has a value by now, which nothing checks.
    run(check(row(result="unknown", checked=False), row(bot="writer", key="OTHER_KEY")), at(hours=3))
    assert run.events() == ["key_problem_opened", "key_problem_recovered"]


def test_a_tool_that_cannot_be_read_keeps_no_problem_open_that_its_bot_has_an_answer_for(run):
    """A bot gets a key from one place, so a row that works at another level ends the problem."""
    tool = row(key="tool bank", level=TOOL_FILE, result="unknown", service="bank", detail="which keys it reads is not known")
    run(check(row(level="", result="missing"), tool), at())
    run(check(row(), tool), at(hours=1))
    assert run.events() == ["key_problem_opened", "key_problem_recovered"]
    # The tool of a bot that the problem does not name keeps nothing open.
    run(check(row(bot="writer", result="rejected"), tool), at(hours=2))
    run(check(tool), at(hours=3))
    assert run.events()[2:] == ["key_problem_opened", "key_problem_recovered"]


def test_a_problem_no_bot_uses_any_more_is_closed_once_and_its_bots_are_told(run):
    """A key removed from the fleet, or moved to another level, never reads as
    open for good: its problem closes on the first run without it."""
    run(check(row(result="rejected"), row(bot="writer", result="rejected")), at())
    run(check(row(level="bot", result="works")), at(hours=1))
    run(check(row(level="bot", result="works")), at(hours=2))
    assert run.events() == ["key_problem_opened", "key_problem_recovered"]
    closed = run.sent[-1][1]
    assert closed.startswith("Key problem closed: LINEAR_API_KEY (fleet) is no longer used")
    assert "since 2026-12-01 09:30 UTC" in closed
    assert [bot for bot, _ in run.delivered] == ["worker", "writer", "worker", "writer"]
    assert "is no longer used at that level" in run.delivered[-1][1]
    with ro(run.root) as conn:
        assert kp.open_problems(conn, FLEET) == []


def test_a_bot_whose_next_value_does_not_work_either_is_not_told_to_take_up_the_work(run):
    """Its key was removed at one level, and it has none from another one."""
    run(check(row(result="rejected"), row(bot="writer", result="rejected")), at())
    run.delivered.clear()
    run(check(row(level="", result="missing"), row(bot="writer", level="bot")), at(hours=1))
    assert [bot for bot, text in run.delivered if "Take up the work" in text] == ["writer"]
    assert "worker" in [bot for bot, text in run.delivered if "Pause" in text] and run.events()[-1] == "key_problem_recovered"
    # Once it works, that bot is told, and only once.
    for hour in (2, 3):
        run(check(row(level="host"), row(bot="writer", level="bot")), at(hours=hour))
    assert [bot for bot, text in run.delivered if "Take up the work" in text] == ["writer", "worker"]
    assert run.events()[-1] == "key_problem_recovered"


@pytest.mark.parametrize("next_one", [dict(result="no_answer"), dict(result="unknown", checked=False)])
@pytest.mark.parametrize("stays", [False, True])
def test_a_bot_whose_next_value_got_no_answer_is_told_that_it_is_not_known_to_work(run, stays, next_one):
    """The problem ends all the same, and does not stay open for good where no answer ever comes. ``stays`` is whether
    another bot still has the key at the level that had the problem, where it works again."""
    run(check(row(result="rejected"), row(bot="writer", result="rejected")), at())
    run.delivered.clear()
    after = check(row(level="host", **next_one), row(bot="writer", level="fleet" if stays else "bot"))
    for hour in (1, 2):
        run(after, at(hours=hour))
    told = dict(run.delivered)
    assert len(run.delivered) == 2 and told.keys() == {"worker", "writer"} and run.events()[-1] == "key_problem_recovered"
    now = "works again" if stays else "is no longer used at that level"
    assert told["worker"].endswith(f" {now}. The one that you have instead could not be tested, so it is not known to work. "
                                   "Take up the work you paused, and say so if it still fails.")
    assert told["writer"].endswith(f" {now}. Take up the work you paused for it.")
    with ro(run.root) as conn:
        assert kp.open_problems(conn, FLEET) == []


def test_a_bot_with_neither_key_of_a_pair_is_not_told_to_take_up_the_work(run):
    """Its answer is under the other one, and the problem of this one ends since no level has it any more."""
    run(check(row(key="KEY_FILE", result="rejected")), at())
    run.delivered.clear()
    run(replace(check(row(key="KEY_ITSELF", level="", result="missing")), neither={("worker", "KEY_FILE"): "KEY_ITSELF"}),
        at(hours=1))
    assert "key_problem_recovered" in run.events() and not any("Take up the work" in text for _bot, text in run.delivered)


def test_a_bot_that_had_a_keys_problem_at_two_levels_is_told_once_to_take_up_the_work(run):
    run(check(row(result="rejected"), row(bot="writer", result="rejected")), at())
    run(check(row(level="bot", result="rejected"), row(bot="writer", result="rejected")), at(hours=1))
    run(check(row(level="bot"), row(bot="writer")), at(hours=2))
    assert run.events()[-2:] == ["key_problem_recovered"] * 2
    assert sorted(bot for bot, text in run.delivered if "Take up the work" in text) == ["worker", "writer"]


def test_a_bot_that_left_for_a_working_key_is_told_when_the_problem_ends_in_the_same_run(run):
    run(check(row(result="rejected"), row(bot="writer", result="rejected")), at())
    run(check(row(level="bot"), row(bot="writer")), at(hours=1))
    assert run.events() == ["key_problem_opened", "key_problem_recovered"]
    assert sorted(bot for bot, text in run.delivered if "Take up the work" in text) == ["worker", "writer"]


def test_a_bot_that_gets_a_working_key_elsewhere_leaves_the_problem_to_the_others(run):
    """It is told once, by a run that asked about it alone or about all. No answer, or one that fails too, is no such key."""
    dead, own = row(result="rejected"), partial(row, bot="writer", level="bot")
    run(check(dead, row(bot="writer", result="rejected"), row(bot="tester", result="rejected")), at())
    run.delivered.clear()
    run(check(dead, own(result="no_answer"), row(bot="tester", result="rejected")), at(hours=1))
    assert run.delivered == [] and run.events() == ["key_problem_opened"]
    run(check(own(), whole=False), at(hours=2))
    for hour in (3, 4):
        run(check(dead, own(), row(bot="tester", level="bot")), at(hours=hour))
    assert [bot for bot, text in run.delivered if "Take up the work" in text] == ["writer", "tester"]
    assert run.events() == ["key_problem_opened", "key_problem_reminded", "key_problem_reminded"]
    assert run.sent[1][1].startswith("Key problem, no longer for writer: ") and "Bots: tester, worker." in run.sent[1][1]
    # It comes back, leaves as another one joins, and comes back again: each is one message, and one record.
    writers, testers = row(bot="writer", result="rejected"), row(bot="tester", result="rejected")
    for hour, rows in enumerate([(writers,), (own(), testers), (writers, row(bot="tester", level="bot")), (writers,)], 5):
        run(check(dead, *rows), at(hours=hour))
    assert len(run.sent) == 6
    with ro(run.root) as conn:
        assert [p["bots"] for p in kp.open_problems(conn, FLEET)] == [["worker", "writer"]]
        assert conn.execute("SELECT count(*) FROM events WHERE event = 'key_problem_reminded'").fetchone()[0] == 5
    # What fails for it now is its own key, so the end of the other problem is none for it. That of its own is, once.
    run.delivered.clear()
    run(check(dead, own(result="rejected")), at(hours=10))
    run(check(row(), own(result="rejected")), at(hours=11))
    assert [bot for bot, text in run.delivered if "Take up the work" in text] == ["worker"]
    run(check(row(), own()), at(hours=12))
    assert [bot for bot, text in run.delivered if "Take up the work" in text] == ["worker", "writer"]


def test_a_bot_that_an_open_problem_reaches_later_is_told_once(run):
    """It moved to that key, or is new. The bots that have the problem already are not told again, and no reminder is
    used up. A run that asked about one bot alone keeps the others on record."""
    run(check(row(result="rejected")), at())
    run.delivered.clear()
    run(check(row(bot="writer", result="rejected"), whole=False), at(hours=1))
    run(check(row(result="rejected"), row(bot="writer", result="rejected"), row(bot="tester", result="rejected")), at(hours=2))
    run(check(row(result="rejected"), row(bot="writer", result="rejected"), row(bot="tester", result="rejected")), at(hours=3))
    assert [bot for bot, text in run.delivered if "Pause" in text] == ["writer", "tester"] == [bot for bot, _ in run.delivered]
    assert run.events() == ["key_problem_opened", "key_problem_reminded", "key_problem_reminded"]
    assert run.sent[1][1].startswith("Key problem, now for writer too: ") and "Bots: worker, writer." in run.sent[1][1]
    with ro(run.root) as conn:
        assert [(p["bots"], p["reminders"]) for p in kp.open_problems(conn, FLEET)] == [(["tester", "worker", "writer"], 0)]
    run(check(row(result="rejected"), row(bot="writer", result="rejected"), row(bot="tester", result="rejected")), at(days=1))
    assert run.sent[-1][1].startswith("Key problem, still open after 1 day: ")
    run.delivered.clear()
    run(check(row(), row(bot="writer"), row(bot="tester")), at(days=1, hours=1))
    assert [bot for bot, text in run.delivered if "Take up" in text] == ["tester", "worker", "writer"]


def test_a_closed_problem_is_not_told_to_a_bot_the_fleet_no_longer_has(run):
    run(check(row(bot="gone-bot", result="rejected")), at())
    run(check(), at(hours=1))
    assert run.events() == ["key_problem_opened", "key_problem_recovered"]
    assert run.delivered == []


def test_a_run_cut_to_one_key_leaves_every_other_problem_open(run):
    """Saving one key tests that key alone. What it did not ask about, another key or the same key
    as another bot has it, is not over because this run is silent about it."""
    run(check(row(result="rejected"), row(key="RAILWAY_TOKEN", service="railway", result="rejected"),
              row(bot="tester", level="bot", result="rejected")), at())
    run(check(row(result="works"), whole=False), at(hours=1))
    assert run.events()[3:] == ["key_problem_recovered"] and "LINEAR_API_KEY (fleet)" in run.sent[-1][1]
    with ro(run.root) as conn:
        assert {p["problem"] for p in kp.open_problems(conn, FLEET)} == {"RAILWAY_TOKEN@fleet", "LINEAR_API_KEY@bot:tester"}


def test_a_run_cut_to_one_key_ends_a_problem_only_for_all_its_bots(run):
    run(check(row(result="rejected"), row(bot="writer", result="rejected")), at())
    run(check(row(result="works"), whole=False), at(hours=1))
    assert run.events() == ["key_problem_opened"]
    run(check(row(result="works"), row(bot="writer"), whole=False), at(hours=2))
    assert run.events() == ["key_problem_opened", "key_problem_recovered"]


def test_a_whole_run_that_began_before_a_key_was_tested_alone_takes_the_newer_answer(run):
    """It read the old value of a key that was replaced while it asked: what it says of that one is over."""
    def longer(*rows):
        return FleetCheck(tuple(rows), None, len(rows), 600)

    other = row(bot="tester", key="RAILWAY_TOKEN", service="railway", result="rejected")
    run(check(row(result="rejected"), row(bot="writer", result="rejected")), at())
    run(check(row(), row(bot="writer"), whole=False), at(hours=1))
    run(longer(row(result="rejected"), row(bot="writer", result="rejected"), other), at(hours=1.1))
    assert run.events() == ["key_problem_opened", "key_problem_recovered", "key_problem_opened"]
    assert "RAILWAY_TOKEN" in run.sent[-1][1]  # the rest of that run counts as before
    found = {(r.bot, r.key): r.result for r in kp.last_run(run.root, FLEET).results}
    assert found["worker", "LINEAR_API_KEY"] == found["writer", "LINEAR_API_KEY"] == "works"
    # One that began after it is the newer one.
    run(longer(row(result="rejected"), row(bot="writer"), other), at(hours=2))
    assert run.events()[3:] == ["key_problem_opened"] and "LINEAR_API_KEY" in run.sent[-1][1]


def test_a_key_saved_where_none_was_ends_the_problem_that_it_was_missing(run):
    """Missing at every level is a problem of its own (``KEY@``), which the saved key ends."""
    run(check(row(level="", result="missing"), row(bot="writer", level="", result="missing")), at())
    run(check(row(), row(bot="writer"), whole=False), at(hours=1))
    assert run.events() == ["key_problem_opened", "key_problem_recovered"]


def test_no_answer_neither_opens_nor_ends_a_problem(run):
    run(check(row(result="no_answer", detail="HTTP 503")), at())
    assert run.sent == []
    run(check(row(result="rejected")), at(hours=1))
    for hour in range(2, 20):
        run(check(row(result="no_answer", detail="HTTP 503")), at(hours=hour))
    assert run.events() == ["key_problem_opened"]
    with ro(run.root) as conn:
        assert kp.open_problems(conn, FLEET)[0]["key"] == "LINEAR_API_KEY"


def test_a_key_with_no_answer_says_not_verified_since_on_the_same_days(run):
    run(check(row(result="works")), at())
    unverified_days = []
    for hour in range(1, 24 * 8, 6):
        before = len(run.sent)
        run(check(row(result="no_answer", detail="HTTP 503")), at(hours=hour))
        if len(run.sent) > before:
            assert run.sent[-1][0] == "key_unverified_reminded"
            assert "Not verified since 2026-12-01 09:30 UTC" in run.sent[-1][1]
            unverified_days.append(hour // 24)
    assert unverified_days == [1, 3, 7]
    assert run.delivered == []  # never a problem: no bot pauses for it


def test_a_problem_keeps_its_age_through_an_outage(run):
    run(check(row(result="rejected")), at())
    for day in range(1, 3):
        run(check(row(result="no_answer")), at(days=day, hours=0.5))
    run(check(row(result="rejected")), at(days=3, hours=1))
    reminders = [t for e, t in run.sent if e == "key_problem_reminded"]
    assert len(reminders) == 1 and "still open after 3 days" in reminders[0]


def test_a_key_with_no_check_is_left_out(run):
    unchecked = check(row(result="unknown", detail="Not checked: no check is written for this key",
                          checked=False))
    for day in range(10):
        run(unchecked, at(days=day))
    assert run.sent == []


def test_one_problem_per_key_and_level_names_every_bot_it_stops(run):
    run(check(row(bot="worker", result="rejected"), row(bot="writer", result="rejected"),
              row(bot="tester", key="SLACK_TOKEN", level="bot", result="missing"),
              row(bot="other", key="SLACK_TOKEN", level="bot", result="works")), at())
    opened = [t for e, t in run.sent if e == "key_problem_opened"]
    assert len(opened) == 2
    assert any("Bots: worker, writer" in t for t in opened)
    assert any("SLACK_TOKEN (bot tester)" in t and "Bots: tester" in t for t in opened)
    assert sorted(bot for bot, _ in run.delivered) == ["tester", "worker", "writer"]


def test_the_manager_is_not_delivered_to_twice(run):
    run(check(row(bot="manager", result="rejected"), row(bot="worker", result="rejected")), at())
    assert [bot for bot, _ in run.delivered] == ["worker"]


def test_a_key_another_keys_check_tests_opens_nothing_of_its_own(run):
    run(check(row(key="GITHUB_APP_PRIVATE_KEY_PATH", result="rejected", service="github-app"),
              row(key="GITHUB_APP_ID", result="rejected", service="github-app",
                  part_of="GITHUB_APP_PRIVATE_KEY_PATH")), at())
    opened = [t for e, t in run.sent if e == "key_problem_opened"]
    assert len(opened) == 1 and opened[0].startswith("Key problem since") and "PRIVATE_KEY_PATH" in opened[0]


def test_another_value_at_fault_opens_a_problem_naming_it(run):
    run(check(row(key="POSTHOG_API_KEY", result="works", at_fault="POSTHOG_PROJECT_ID",
                  detail="The key works. POSTHOG_PROJECT_ID was not found (HTTP 404)")), at())
    (event, text), = run.sent
    assert event == "key_problem_opened" and "connector keys set POSTHOG_PROJECT_ID`" in text


@pytest.mark.parametrize("level, where", [
    ("host", "host"), ("root", "root"), ("bot", None), ("fleet", None), ("", None)])
def test_the_fix_names_the_level_the_key_is_kept_at(run, level, where):
    """The command saves for one fleet, so it cannot mend a key that others read from a wider level."""
    run(check(row(level=level, result="missing" if level == "" else "rejected")), at())
    text = run.sent[0][1]
    if where:
        assert f"set LINEAR_API_KEY in the {where} .env" in text and "host credentials check`" in text
    command = "connector keys set LINEAR_API_KEY" + " --bot worker" * (level == "bot")
    assert (f"a person runs `claudlobby --fleet f {command}`" in text) == (where is None)


def test_another_value_at_fault_beside_a_bots_own_key_is_not_set_for_that_bot(run):
    """It may be the whole team's, which a new one for the bot would only hide."""
    run(check(row(level="bot", result="works", at_fault="LINEAR_TEAM")), at())
    assert "To fix: correct LINEAR_TEAM in the bot worker .env" in run.sent[0][1]


@pytest.mark.parametrize("level, at_fault, fix", [
    ("env", None, "set LINEAR_API_KEY under env: of worker in fleet.yaml,"),
    ("env", "LINEAR_TEAM", "correct LINEAR_TEAM under env: of worker in fleet.yaml,"),
    ("secret_files", None, "replace the file that secret_files: of worker, or of defaults:, in fleet.yaml names for "
                           "LINEAR_API_KEY, or correct LINEAR_API_KEY under secret_files: of worker, or of defaults:, in "
                           "fleet.yaml,")])
def test_the_fix_of_a_key_in_fleet_yaml_is_made_there(run, level, at_fault, fix):
    run(check(row(level=level, result="rejected", at_fault=at_fault)), at())
    text = run.sent[0][1].split("To fix: ")[1]
    assert text.startswith(f"{fix} which a person applies with `claudlobby host update apply`, then run `claudlobby "
                           "--fleet f host credentials check`")
    assert "connector keys set" not in text and ".env" not in text


def test_the_fix_of_a_telegram_token_names_the_place_it_is_read_from(run):
    run(check(row(key="WRITER_TG", service="telegram", level="channel", result="rejected"),
              row(bot="tester", key="TELEGRAM_BOT_TOKEN", service="telegram", level="", result="missing"),
              row(bot="lead", key="LEAD_TG", service="telegram", level="bot", result="rejected")), at())
    said = {text.split(" (")[0].rsplit(" ", 1)[-1]: text.split("To fix: ")[1] for _event, text in run.sent}
    # The channel's folder is read for TELEGRAM_BOT_TOKEN alone, and after a token with a name of its own.
    assert "connector keys set WRITER_TG`" in said["WRITER_TG"]
    assert "set TELEGRAM_BOT_TOKEN in the channel .env" in said["TELEGRAM_BOT_TOKEN"]
    assert "connector keys set LEAD_TG --bot lead`" in said["LEAD_TG"]


def test_every_answer_is_a_sample_with_names_and_never_a_value(run):
    run(check(row(result="rejected"), row(bot="writer", result="works")), at())
    import json

    with ro(run.root) as conn:
        rows = conn.execute("SELECT value, status FROM metric_samples"
                            " WHERE metric = 'env.key_state'").fetchall()
    assert sorted(status for _, status in rows) == ["alert", "ok"]
    values = [json.loads(value) for value, _ in rows]
    assert {tuple(sorted(v)) for v in values} == {("at_fault", "checked", "detail", "key", "level",
                                                   "part_of", "problem", "result", "service")}
    assert {v["key"] for v in values} == {"LINEAR_API_KEY"}


class TestTheLastRun:
    """``last_run`` gives back what the newest run recorded, so ``host doctor``
    shows the job's own answers (#3400, part 2c)."""

    def test_no_run_is_none(self, run):
        assert kp.last_run(run.root, FLEET) is None

    def test_an_unopenable_plane_is_unusable_never_no_run(self, tmp_path):
        with pytest.raises(kp.RecordUnusable):
            kp.last_run(tmp_path / "no-plane", FLEET)

    def test_the_newest_run_comes_back_whole_and_groups_as_the_job_did(self, run):
        run(check(row(result="works"), row(bot="writer", result="works")), at())
        newest = check(
            row(result="rejected", detail="HTTP 401: the provider refused the key"),
            row(bot="writer", result="rejected", detail="HTTP 401: the provider refused the key"),
            row(bot="tester", key="GITHUB_APP_ID", level="bot", service="github-app",
                part_of="GITHUB_APP_PRIVATE_KEY", detail="HTTP 200"),
            row(bot="tester", key="SHOP_ID", service="shopify", result="unknown",
                detail="Not checked: no check is written for this key", checked=False),
            row(bot="manager", key="APP_KEY", level="bot", service="github-app",
                result="rejected", at_fault="GITHUB_APP_ID", detail="HTTP 401"))
        job = run(newest, at(hours=1))
        found = kp.last_run(run.root, FLEET)
        assert found.at == at(hours=1)
        assert set(found.results) == set(newest.results) and len(found.results) == 5
        assert kp.group_results(found.results) == list(job.groups)

    def test_a_key_tested_alone_since_has_its_newer_answer_and_the_others_keep_theirs(self, run):
        run(check(row(result="rejected"), row(bot="writer", key="RAILWAY_TOKEN", service="railway")), at())
        run(check(row(result="works"), whole=False), at(hours=1))
        found = kp.last_run(run.root, FLEET)
        assert found.at == at()  # the last time every key was asked about
        assert {(r.bot, r.key): r.result for r in found.results} == {
            ("worker", "LINEAR_API_KEY"): "works", ("writer", "RAILWAY_TOKEN"): "works"}
        run(check(row(result="rejected")), at(hours=2))
        assert [r.result for r in kp.last_run(run.root, FLEET).results] == ["rejected"]

    def test_before_a_whole_run_it_is_the_newest_answer_of_each_key_tested_alone(self, run):
        """The first hour of an installation: a key that is saved is tested, and the hourly job has not run."""
        railway = row(bot="writer", key="RAILWAY_TOKEN", service="railway")
        run(check(row(result="rejected"), whole=False), at())
        run(check(railway, whole=False), at(hours=1))
        run(check(row(), whole=False), at(hours=2))
        found = kp.last_run(run.root, FLEET)
        assert {(r.bot, r.key): r.result for r in found.results} == {
            ("worker", "LINEAR_API_KEY"): "works", ("writer", "RAILWAY_TOKEN"): "works"}
        assert found.at == at(hours=1)  # the oldest answer that still counts
        assert found.times == {("worker", "LINEAR_API_KEY"): at(hours=2), ("writer", "RAILWAY_TOKEN"): at(hours=1)}
        # The first whole run takes its place, with what it asked about and no more.
        run(check(row()), at(hours=3))
        found = kp.last_run(run.root, FLEET)
        assert (found.at, found.times) == (at(hours=3), {("worker", "LINEAR_API_KEY"): at(hours=3)})
        run(check(row(), whole=False), at(hours=4))
        assert kp.last_run(run.root, FLEET).at == at(hours=3)  # still when every key was asked about

    @staticmethod
    def _break_the_newest(root) -> None:
        with sqlite3.connect(root / "state/plane/plane.db") as conn:
            changed = conn.execute("UPDATE metric_samples SET value = 'not json' WHERE ingest_seq ="
                                   " (SELECT max(ingest_seq) FROM metric_samples WHERE metric = 'env.key_state')").rowcount
        conn.close()
        assert changed == 1

    def test_a_broken_sample_of_a_key_tested_alone_hides_no_whole_run(self, run):
        """What run it was of cannot be read, so it is not taken for a newer whole one, of that key alone."""
        run(check(row(result="rejected"), row(bot="writer", key="RAILWAY_TOKEN", service="railway")), at())
        run(check(row(), row(bot="tester"), whole=False), at(hours=1))
        self._break_the_newest(run.root)
        found = kp.last_run(run.root, FLEET)
        assert found.at == at() and {(r.bot, r.key): r.result for r in found.results} == {
            ("worker", "LINEAR_API_KEY"): "works", ("writer", "RAILWAY_TOKEN"): "works"}
        # Nor does it keep the next run from its record.
        assert run(check(row(result="no_answer")), at(hours=2)).record_unusable is None

    def test_a_broken_sample_and_nothing_else_is_unusable_never_no_run(self, run):
        run(check(row(), whole=False), at())
        self._break_the_newest(run.root)
        with pytest.raises(kp.RecordUnusable, match="none of the 1 newest key answer"):
            kp.last_run(run.root, FLEET)

    @staticmethod
    def _write(root, *values, now):
        """Samples written as an older or a foreign writer left them."""
        from claudlobby.plane.emit_api import emit_batch

        bots = ("worker", "writer")[:len(values)]
        raws = kp.samples(FLEET, check(*(row(bot=bot) for bot in bots)).results, now)
        for raw, value in zip(raws, values):
            raw["payload"]["value"] = value
        emit_batch(root, raws, require_commit=True)

    def test_a_sample_from_before_checked_was_recorded_reads_unknown_as_not_checked(self, run):
        """Samples written before this change carry no `checked`, `service`
        or `detail`; their "Not checked" rows are the ones that read
        `unknown`, so they do not read as checks that gave no answer."""
        old = {"level": "fleet", "at_fault": None, "problem": None}
        self._write(run.root, {"key": "SHOP_ID", "result": "unknown", **old},
                    {"key": "LINEAR_API_KEY", "result": "works", **old}, now=at())
        found = kp.last_run(run.root, FLEET)
        assert [(r.bot, r.key, r.checked, r.service, r.detail) for r in found.results] == [
            ("worker", "SHOP_ID", False, "", ""), ("writer", "LINEAR_API_KEY", True, "", "")]
        assert [g.state for g in kp.group_results(found.results)] == ["works", "unchecked"]
        # A sample that records `checked` is read as it says.
        run(check(row(result="unknown", detail="the check failed (OSError)")), at(hours=1))
        (newest,) = kp.last_run(run.root, FLEET).results
        assert newest.checked

    def test_a_sample_that_is_no_json_is_left_out_and_the_others_are_read(self, run):
        run(check(row(), row(bot="writer"), row(bot="tester")), at())
        run(check(row(result="rejected"), row(bot="writer"), row(bot="tester", key="X")), at(hours=1))
        with sqlite3.connect(run.root / "state/plane/plane.db") as conn:
            changed = conn.execute(
                "UPDATE metric_samples SET value = 'not json' WHERE metric = 'env.key_state' AND ingest_seq IN"
                " (SELECT min(ingest_seq) FROM metric_samples UNION SELECT max(ingest_seq) FROM metric_samples)").rowcount
        conn.close()
        run(check(row(result="works"), whole=False), at(hours=2))
        found = kp.last_run(run.root, FLEET)
        assert changed == 2 and found.at == at(hours=1)
        assert {(r.bot, r.key): r.result for r in found.results} == {
            ("worker", "LINEAR_API_KEY"): "works", ("writer", "LINEAR_API_KEY"): "works"}

    def test_a_run_none_of_whose_samples_can_be_read_is_unusable_never_empty(self, run):
        """Read as a run with no answers, it would pass as "0 work"."""
        self._write(run.root, {"name": "LINEAR_API_KEY"}, {"key": "X"}, now=at())
        with pytest.raises(kp.RecordUnusable, match="none of the 2 newest key answer"):
            kp.last_run(run.root, FLEET)

    def test_another_fleets_run_is_not_read(self, run, tmp_path):
        run(check(row(result="rejected")), at())
        other = Run(run.root)
        other.context.fleet.name = "g"
        other(check(row(bot="writer", result="works")), at(hours=1))
        found = kp.last_run(run.root, FLEET)
        assert (found.at, [r.bot for r in found.results]) == (at(), ["worker"])


def test_retrying_a_run_records_nothing_twice(run):
    found = check(row(result="rejected"))
    notices = kp.decide(kp.group_results(found.results), kp.Record({}, {}, {}, {}), at(), FLEET)
    first = kp.events(FLEET, notices, at())
    assert [r["event_id"] for r in first] == [r["event_id"] for r in kp.events(FLEET, notices, at())]


class TestThePlaneCannotBeUsed:
    def test_an_unreadable_record_sends_one_message_listing_the_failing_keys(self, run):
        def unreadable(root, fleet, **kwargs):
            raise kp.RecordUnusable("the Plane cannot be read: disk I/O error")

        result = run(check(row(result="rejected", detail="HTTP 401"), row(bot="writer", key="X",
                                                                          result="works")),
                     at(), read=unreadable)
        (event, text), = run.sent
        assert event == "key_record_unusable"
        assert "LINEAR_API_KEY (fleet): HTTP 401" in text and "disk I/O error" in text
        assert result.notices == () and result.record_unusable
        assert run.delivered == []
        # One that asked about one key alone cannot say which keys fail: its caller tells the person who asked.
        result = run(check(row(result="rejected"), whole=False), at(hours=1), read=unreadable)
        assert result.record_unusable and len(run.sent) == 1

    def test_a_record_that_cannot_be_written_says_so_and_opens_nothing(self, run):
        def refuses(root, raws, require_commit=False):
            if require_commit:
                raise OSError("read-only database")
            return []

        result = run(check(row(result="rejected")), at(), emit=refuses)
        assert [e for e, _ in run.sent] == ["key_record_unusable"]
        assert "could not record this run" in result.record_unusable

    def test_samples_that_fail_do_not_stop_the_problems(self, run):
        from claudlobby.plane.emit_api import emit_batch

        def samples_fail(root, raws, require_commit=False):
            if not require_commit:
                raise OSError("spool full")
            return emit_batch(root, raws, require_commit=True)

        result = run(check(row(result="rejected")), at(), emit=samples_fail)
        assert run.events() == ["key_problem_opened"]
        assert result.unrecorded == "this run's answers were not recorded (OSError)"


class TestTheAlertChat:
    def test_a_sender_that_cannot_see_the_chat_opens_its_own_problem(self, run):
        detail = "getChat: error_code 400 (Bad Request: chat not found)"
        route = AlertRoute("-1001234567890", "manager", {}, Answer("rejected", detail))
        run(check(row(), alert_row("rejected", f"sent as manager: {detail}"), route=route), at())
        (event, text), = run.sent
        assert event == "key_problem_opened" and "The fleet's Telegram alert chat" in text
        with ro(run.root) as conn:
            types = [r[0] for r in conn.execute("SELECT event FROM events WHERE kind='system'")]
        assert "alert_pair_unreachable" in types and "key_problem_opened" in types

    def test_a_chat_declared_without_a_sender_is_recorded_as_refused(self, run):
        detail = ("the escalation chat is declared without its sender "
                  "(fleet_pulse.escalation_state_dir)")
        route = AlertRoute("-1001234567890", None, {}, Answer("rejected", detail), "escalation",
                           refused=True)
        run(check(row(), alert_row("rejected", detail), route=route), at())
        with ro(run.root) as conn:
            types = [r[0] for r in conn.execute("SELECT event FROM events WHERE kind='system'")]
        assert "alert_target_refused" in types


def test_open_problems_returns_only_open_ones_oldest_first(run):
    run(check(row(key="A", result="rejected")), at())
    run(check(row(key="A", result="rejected"), row(key="B", result="missing")), at(hours=1))
    run(check(row(key="A", result="works"), row(key="B", result="missing")), at(hours=2))
    with ro(run.root) as conn:
        problems = kp.open_problems(conn, FLEET)
    assert [p["key"] for p in problems] == ["B"]
    assert "connector keys set B`" in problems[0]["fix"]
    assert problems[0]["bots"] == ["worker"]


class TestTheReadsStartAtTheirOwnRows:
    """A key problem is recorded about the fleet, and a key's answer about a bot. The reads start there, so what
    the bots did and what else was measured costs them nothing, however long the record is."""

    # The statements that went through every event of the fleet, and through every sample on record.
    EVERY_EVENT = (
        "SELECT e.event, e.detail FROM events e WHERE e.kind = 'system' AND e.fleet_uid = ?"
        " AND e.source_ref LIKE 'fleet-events:%' AND e.event IN (?, ?, ?, ?)"
        " ORDER BY julianday(e.occurred_at), e.ingest_seq")
    EVERY_SAMPLE = (
        "SELECT json_extract(value, '$.problem') AS problem,"
        " MAX(CASE WHEN json_extract(value, '$.result') IN (%s) THEN julianday(occurred_at) END),"
        " MIN(julianday(occurred_at))"
        " FROM metric_samples WHERE fleet_uid = ? AND metric = 'env.key_state' AND json_valid(value) GROUP BY problem"
        % ", ".join(f"'{result}'" for result in sorted(DEFINITE)))

    @staticmethod
    def _counted(root, monkeypatch):
        """The fleet's record, and how many steps SQLite took for it."""
        steps, real = [], plane_db.open_ro

        def counting(*args, **kwargs):
            conn, why = real(*args, **kwargs)
            conn.set_progress_handler(lambda: steps.append(None), 1)
            return conn, why

        with monkeypatch.context() as patched:
            patched.setattr(plane_db, "open_ro", counting)
            return kp.read_record(root, FLEET), len(steps)

    @staticmethod
    def _a_day_of(bot):
        """What a bot leaves on record all day: events and measurements, none of them about a key."""
        subject = f"bot:{FLEET}/{bot}"
        for minute in range(0, 24 * 60, 10):
            when = at(hours=minute / 60).isoformat()
            yield fleet_event_request("tool_call", fleet=FLEET, subject_kind="actor", subject=subject, source="hook",
                                      data={"minute": minute}, occurred_at=when, legacy_ts=when)
            yield {"event_type": "metric_sample", "emitter": "keepalive", "fleet": FLEET, "occurred_at": when,
                   "payload": {"subject_kind": "bot_instance", "subject": subject, "metric": "bot.session_up",
                               "value": True}}

    def test_the_record_costs_the_same_however_much_the_bots_did(self, run, monkeypatch):
        run(check(row(result="rejected"), row(bot="writer", key="X", result="no_answer")), at())
        found, short = self._counted(run.root, monkeypatch)
        assert set(found.problems) == {"LINEAR_API_KEY@fleet"} and set(found.first_seen) == {"LINEAR_API_KEY@fleet", "X@fleet"}
        rest = emit_batch(run.root, list(self._a_day_of("worker")), require_commit=True)
        assert len(rest) == 288 and {r.status for r in rest} == {"committed"}
        assert self._counted(run.root, monkeypatch) == (found, short)

    def test_they_find_what_the_reads_of_everything_found(self, run):
        other = Run(run.root)
        other.context.fleet.name = "g"
        for fleet in (run, other):
            quiet = row(bot="writer", key="X", result="no_answer")
            for found, when in ((row(result="rejected"), at()), (row(result="rejected"), at(days=1, hours=1)),
                                (row(), at(days=2))):
                fleet(check(found, quiet), when)
        with ro(run.root) as conn:
            for name in (FLEET, "g"):
                uid = kp._fleet_uid(conn, name)
                events = [tuple(r) for r in conn.execute(kp._EVENTS_SQL, (uid, *kp.EVENTS))]
                assert {event for event, _detail in events} == set(kp.EVENTS)
                assert events == [tuple(r) for r in conn.execute(self.EVERY_EVENT, (uid, *kp.EVENTS))]
                samples = sorted(tuple(r) for r in conn.execute(kp._SAMPLES_SQL, (uid, uid)))
                assert len(samples) == 2 and samples == sorted(tuple(r) for r in conn.execute(self.EVERY_SAMPLE, (uid,)))


def test_a_fleet_the_plane_has_never_seen_has_an_empty_record(run):
    record = kp.read_record(run.root, "never-seen")
    assert record == kp.Record({}, {}, {}, {})


def test_a_key_notice_is_recorded_before_it_is_typed_and_its_bot_can_verify_it(run, monkeypatch):
    import hashlib

    from claudlobby import message_context, message_queries, message_transport
    from claudlobby.plane.emit_api import emit_batch
    from claudlobby.task_operations import TaskActor, TaskOperationContext

    def wire(body):
        return "sha256:" + hashlib.sha256(body.encode()).hexdigest()

    seen = []  # _deliver swallows an assert raised inside send, so keep what it saw

    def send(package, destination, *, message_id, body, **kwargs):
        with ro(run.root) as conn:  # the row as the Plane held it when the text was typed
            found = conn.execute("SELECT sender_alias, message_class, recipient_alias, body"
                                 " FROM communications WHERE msg_id=?", (message_id,)).fetchone()
        seen.append((message_id, found and tuple(found), body))
        return message_transport.TransportOutcome("submitted", wire(body), len(body.encode()), 0)

    monkeypatch.setattr(message_context, "_transport", lambda context, bot: SimpleNamespace(session=bot))
    monkeypatch.setattr(message_transport, "send", send)
    kp.report(run.context, check(row(result="rejected")), now=at(), notify=run.notify)
    kp.report(run.context, check(row(result="works")), now=at(hours=1), notify=run.notify)

    assert len(seen) == 2 and seen[0][0] != seen[1][0]
    assert "[key problem]" in seen[0][2] and "[key problem ended]" in seen[1][2]
    for message_id, found, body in seen:
        assert found == ("system:key-check", "notice", f"bot:{FLEET}/worker", body)
    with ro(run.root) as conn:
        host, fleet = conn.execute("SELECT host_uid, fleet_uid FROM communications WHERE msg_id=?",
                                   (seen[0][0],)).fetchone()
        uid, = conn.execute("SELECT uid FROM identity_registry WHERE kind='actor' AND alias=?",
                            (f"bot:{FLEET}/worker",)).fetchone()
    ctx = TaskOperationContext(run.context, host, fleet, TaskActor(uid, f"bot:{FLEET}/worker"), {})
    for message_id, _, body in seen:
        emit_batch(run.root, [{"event_type": "transmission", "emitter": "dispatch-in-hook", "fleet": FLEET,
                               "payload": {"msg_id": message_id, "attempt_no": 1, "carrier": "tmux",
                                           "destination": "worker", "state": "received",
                                           "received_bytes": len(body.encode()),
                                           "received_sha256": wire(body)}}])
        receipt = message_queries.receipt(ctx, message_id)
        assert (receipt.receipt_observation, receipt.integrity_verdict) == ("received", "delivered")
        assert receipt.sender.alias == "system:key-check"


def test_a_key_notice_the_plane_cannot_record_is_typed_without_a_receipt_id(run, monkeypatch):
    import sqlite3

    from claudlobby import message_context, message_transport
    from claudlobby.plane import emit_api

    real_emit, sent = emit_api.emit_batch, []

    def emit(root, raws, **kwargs):
        if any(r["event_type"] == "communication" for r in raws):
            raise sqlite3.OperationalError("database is locked")
        return real_emit(root, raws, **kwargs)

    def send(package, destination, *, message_id, body, **kwargs):
        sent.append(message_id)
        return message_transport.TransportOutcome("submitted")

    monkeypatch.setattr(message_context, "_transport", lambda context, bot: SimpleNamespace(session=bot))
    monkeypatch.setattr(message_transport, "send", send)
    monkeypatch.setattr(emit_api, "emit_batch", emit)
    result = kp.report(run.context, check(row(result="rejected")), now=at(), notify=run.notify)
    assert sent == [None]
    assert "worker: submitted, not recorded (OperationalError)" in result.sent


@pytest.mark.parametrize("status, proof", [
    ("failed", (None, None)),
    ("unknown", ("sha256:" + "0" * 64, 7)),
], ids=["failed", "unknown"])
def test_a_key_notice_that_did_not_go_out_is_recorded_as_what_happened(run, monkeypatch, status, proof):
    from claudlobby import message_context, message_transport

    seen = []

    def send(package, destination, *, message_id, body, **kwargs):
        seen.append(message_id)
        if status == "failed":
            return message_transport.TransportOutcome("failed", reason="the session could not be reached")
        return message_transport.TransportOutcome("unknown", wire_sha256=proof[0], wire_bytes=proof[1])

    monkeypatch.setattr(message_context, "_transport", lambda context, bot: SimpleNamespace(session=bot))
    monkeypatch.setattr(message_transport, "send", send)
    result = kp.report(run.context, check(row(result="rejected")), now=at(), notify=run.notify)

    assert f"worker: {status}" in result.sent
    assert len(seen) == 1
    with ro(run.root) as conn:
        found = conn.execute("SELECT event, json_extract(detail, '$.wire_sha256'),"
                             " json_extract(detail, '$.wire_bytes') FROM events"
                             " WHERE kind='transmission' AND msg_id=?", (seen[0],)).fetchall()
    assert [tuple(r) for r in found] == [(status, *proof)]
