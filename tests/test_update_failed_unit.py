"""An update that ends with a bot, a service or a timed job down: what a person is told, and what runs meanwhile (#2737).

The rules are read from records made by hand. The last tests run whole updates on tests/no_team_start.py's computer.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import git_update as updater, planned_restart
from claudlobby import update_operation as operation, update_services as services
from claudlobby.installation import bots_not_put_back
from claudlobby.supervision_runtime import RuntimeEvidenceError
from claudlobby.update_services import NoTelegramToken, service_is_back
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import _in_use, _second
from tests.test_update_addition import _start
from tests.test_update_operation import Store

REQUEST = "0b6c1d52-3f0e-4c51-9d7e-2f8f4f1f7a10"
SECRET = "/home/someone/.env says TOKEN=8888888:AAAAAAAAAAAAAAAAAAAA"
READY = {"restore": "pending", "service_back": True}
RETRY = "Put that right, then run: claudlobby host update continue"
ALL_BACK = "Everything else is back, with its checks and alerts."


def unit(target, *, team=None, bot=None, manager="Linux", scheduled=False, disposition=None, intent=None, **progress):
    """One row of an update's record, as the restore leaves it: (key, row)."""
    source = f"/data/{target}" if manager == "Linux" else f"/data/{target}.plist"
    row = {"target": target, "manager": manager, "scheduled": scheduled, "restore_native": "enabled loaded active",
           "disposition": disposition or ("running" if bot else "resident"), "installed": [{"path": source}],
           "bot_binding": [f"/data/{bot}", bot, "/tmp/private"] if bot else None,
           "declaration": {"source": source, "scope": "bot" if bot else "fleet" if team else "host",
                           "fleet": team, "bot": bot, "service": None}, **(intent or {})}
    return target, {"intent": row, "restore": None, **progress}


def bot(name, team="acme", **progress):
    return unit(f"com.example.{team}.{name}.service", team=team, bot=name, **{**READY, **progress})


def finished(*failed, back=(), **fields):
    """A finished update whose `failed` units are down, each with an error text nobody but `--full` may show."""
    rows = {key: {**row, "restore_error": SECRET} for key, row in failed}
    rows.update((key, {**row, "restore": "done"}) for key, row in back)
    return {"phase": "done", "request_id": REQUEST, "target": "a" * 40, "consumers": rows,
            "health_errors": {key: SECRET for key, _ in failed}, "scope": {},
            "job_dispatch": {"state": "finished", "attempt": 1},
            "job_outcome": {"attempt": 1, "at": 1_800_000_000, "result": "finished"}, **fields}


RECORDER = "claudlobby-plane-daemon.service"
FILES = {"restore": "files"}


@pytest.mark.parametrize("failed, words", [
    ([bot("ada")], ["ada (team acme) could not start: it did not report ready after its start."]),
    ([bot("ada", no_token=True)], ["ada (team acme) could not start: no Telegram bot token is set."]),
    ([bot("ada", restore="files")], ["ada (team acme) could not start: its service could not be put back."]),
    ([bot("ada", restore=None)], ["ada (team acme) could not start: its service could not be put back."]),
    ([bot("ada", service_back=False)], ["ada (team acme) could not start: its service was not loaded again."]),
    # Several, by team and by reason, and each of them named.
    ([bot("ada"), bot("bea"), bot("cleo"), bot("dora"), bot("eve", "birch"), bot("finn", restore="files")],
     ["ada, bea, cleo and dora (team acme) could not start: they did not report ready after their start.",
      "finn (team acme) could not start: its service could not be put back.",
      "eve (team birch) could not start: it did not report ready after its start."]),
    # A bot that nobody wants to run is not said to have failed its start.
    ([bot("ada", disposition="stopped", restore="files")],
     ["ada (team acme) stays stopped, but its service could not be put back."]),
    ([bot("ada", stop_asked=True, restore="files")],
     ["ada (team acme) stays stopped, but its service could not be put back."]),
    ([bot("ada", intent={"preserved_mask": True}, restore="done")],
     ["ada (team acme) is still paused: the update found it paused, and nobody has started or stopped it since."]),
    ([bot("ada", restore="done")],
     ["ada (team acme) is back, but it is not confirmed that it went on with its earlier session."]),
    # What is no bot, in plain words with its name beside them.
    ([unit(RECORDER, **FILES)],
     ["The recorder (plane-daemon) of this computer could not start: its service could not be put back."]),
    ([unit("other-prefix-plane-view.service", **READY)],
     ["The page that shows the teams' work (plane-view) of this computer could not start: its service does not run."]),
    ([unit("claudlobby-example.service", **READY)],
     ["The service example of this computer could not start: its service does not run."]),
    # A timed job: on Linux a service and its timer, which is one job, and on a Mac one unit.
    ([unit("com.example.acme.keepalive.service", team="acme", scheduled=True, **FILES),
      unit("com.example.acme.keepalive.timer", team="acme", **FILES)],
     ["The watchdog (keepalive) of team acme is off: its service could not be put back."]),
    ([unit("com.example.birch.creds-check.timer", team="birch", restore="pending", service_back=False)],
     ["The timed job creds-check of team birch is off: its timer was not loaded again."]),
    # The service manager gave no answer, so nothing is claimed of it.
    ([bot("ada", service_back=None), unit("a.service", restore="pending", service_back=None)],
     ["ada (team acme) could not start: it did not report ready after its start.",
      "The service a of this computer could not start: the reason is in claudlobby host update status --full."]),
    ([unit("com.example.acme.fleet-pulse", team="acme", manager="Darwin", scheduled=True, **READY)],
     ["The health check (fleet-pulse) of team acme is off: its timer does not run."]),
    ([unit("com.example.acme.nightly-keepalive.timer", team="acme", restore="pending", service_back=False)],  # a job of the team's own
     ["The timed job nightly-keepalive of team acme is off: its timer was not loaded again."]),
    # Bots first, whatever their names.
    ([unit("a.service", **READY), bot("zoe")],
     ["zoe (team acme) could not start: it did not report ready after its start.",
      "The service a of this computer could not start: its service does not run."]),
])
def test_each_unit_that_is_not_back_is_named_with_a_reason_from_the_record(failed, words):
    record = finished(*failed)
    assert updater.failed_words(record) == words
    assert updater.unhealthy_words(record).startswith(" ".join(words)) and SECRET not in " ".join(words)


def test_an_error_whose_unit_the_record_does_not_hold_is_named_too():
    record = {**finished(), "health_errors": {"example.service": SECRET}}
    assert updater.failed_words(record) == ["The service example of this computer could not start: "
                                            "the reason is in claudlobby host update status --full."]


def test_nothing_is_said_of_an_update_that_left_nothing_down():
    assert updater.unhealthy_words(None) == updater.unhealthy_words(finished()) == ""
    assert updater.unhealthy_words({**finished(bot("ada")), "phase": "restore"}) == ""
    assert updater.stopped_view(finished()) is None


def test_every_report_opens_with_the_same_sentence(monkeypatch, tmp_path):
    """Plain status and its JSON, the progress line, the alert, the event and the updater's closing line."""
    record = finished(bot("ada"), unit(RECORDER, **FILES))
    said = ("ada (team acme) could not start: it did not report ready after its start. "
            "The recorder (plane-daemon) of this computer could not start: its service could not be put back. ")
    sentence = updater.unhealthy_words(record)
    assert sentence.startswith(said) and sentence.endswith(RETRY)
    view = updater.status_view(record)
    assert next(iter(view)) == "stopped"
    assert view["stopped"] == {"message": sentence, "next": "claudlobby host update continue"}
    assert view["update"]["health_errors"] == record["health_errors"], "programs read it as before"
    alert = updater._unfinished_text(tmp_path, record, None)
    assert alert.startswith(f"FLEET ALERT: {said}")
    assert f"{RETRY} --expected-request {REQUEST} from a shell outside any bot session." in alert
    events, printed = [], []
    monkeypatch.setattr(updater, "_record_event", lambda subject, store, record, reason: events.append(reason))
    monkeypatch.setattr(updater, "_say", printed.append)
    monkeypatch.setattr(updater, "_drop_replaced", lambda store: None)
    monkeypatch.setattr(updater, "cleanup_candidate", lambda store: store.load())
    updater._record_stopped_run(Store(record), None)
    updater._finish(Store(record))
    assert events == [sentence] and printed == [f"claudlobby update: {sentence}"]
    for text in (json.dumps(view["stopped"]), alert, *events, *printed):
        assert SECRET not in text and "TOKEN" not in text


def test_a_last_run_that_was_cut_off_is_told_after_what_is_down(tmp_path):
    outcome = {"attempt": 2, "at": 1_800_000_000, "result": "refused"}
    record = finished(bot("ada"), job_outcome=outcome, stage_error={"stage": "restore", "detail": "the lock was held"})
    for text in (updater.stopped_view(record)["message"], updater._unfinished_text(tmp_path, record, None)):
        down, last = text.index("ada (team acme) could not start"), text.index("The last run stopped too")
        assert down < last < text.index("the lock was held") < text.index("Put that right")


def test_nothing_is_said_to_be_down_while_a_run_is_at_work():
    """A `continue` tries the unit again: the sentence of the run before it is no longer known to be true."""
    record = finished(bot("ada"), job_dispatch={"state": "entered", "attempt": 2})
    del record["job_outcome"]
    assert updater.stopped_view(record) is None
    assert next(iter(updater.status_view(record))) == "update"


@pytest.mark.parametrize("failure, said", [(NoTelegramToken("no token"), {"no_token": True, "service_back": True}),
                                           (updater.UpdateError("late"), {"no_token": False, "service_back": True})])
def test_the_restore_keeps_what_the_sentence_is_made_from(monkeypatch, failure, said):
    key, row = bot("ada", service_back=None)
    store = Store(finished((key, row)))
    adapter = SimpleNamespace(call=None)

    def restore(*_args):
        raise failure
    monkeypatch.setattr(operation, "restore_consumer", restore)
    monkeypatch.setattr(operation, "service_is_back", lambda *_: True)
    operation._restore_one(store, key, adapter, None, row)
    kept = store.record["consumers"][key]
    assert {name: kept[name] for name in said} == said and kept["restore_error"] == str(failure)
    # The next pass brings it back, and nothing of the failure is left.
    monkeypatch.setattr(operation, "restore_consumer", lambda *_args: None)
    operation._restore_one(store, key, adapter, None, row)
    assert not {"no_token", "service_back", "restore_error"} & set(store.record["consumers"][key])


@pytest.mark.parametrize("restore, state, back", [
    ("pending", "enabled loaded failed", True), ("pending", "enabled loaded activating", True),
    ("pending", "masked-runtime masked inactive", False), ("pending", "not-found not-found inactive", False),
    ("pending", None, None), ("files", "enabled loaded inactive", False), (None, "enabled loaded inactive", False)])
def test_a_service_is_back_once_the_service_manager_has_it_loaded(monkeypatch, restore, state, back):
    from claudlobby import update_services

    def answer(*_args, **_kwargs):
        if state is None:
            raise RuntimeEvidenceError("svc_inventory_state", "unit", "no answer")
        return state
    monkeypatch.setattr(update_services, "_native", answer)
    assert service_is_back(None, bot("ada", restore=restore)[1]) is back


def test_a_lead_is_told_of_its_own_team_only():
    record = finished(bot("ada"), bot("bea", "birch"), unit(RECORDER, **FILES))
    down = " ".join(updater.failed_words(record, team="acme"))
    assert down == "ada (team acme) could not start: it did not report ready after its start."
    text = planned_restart.lead_notice(1, 0, reason="update", down=down)
    assert text == (f"Your team restarted for an update. {down} The rest of the team is back. The operator puts that "
                    "right, then runs: claudlobby host update continue. 1 message sent during the restart reached its "
                    "teammate. Carry on with your work.")
    assert updater.failed_words(record, team="cedar") == []


def test_the_restore_gives_each_lead_the_sentence_of_its_team(monkeypatch):
    record = finished(bot("ada"), bot("bea", "birch", restore="done"))
    del record["health_errors"]["com.example.birch.bea.service"]
    teams = {name: SimpleNamespace(fleet=SimpleNamespace(name=name, manager="lead")) for name in ("acme", "birch")}
    told = {}
    monkeypatch.setattr(operation, "_restarting", lambda record: [])
    monkeypatch.setattr(operation, "_fleets", lambda *_args: teams)
    monkeypatch.setattr(planned_restart, "deliver_held", lambda root, package: {})
    monkeypatch.setattr(operation, "_notify_lead",
                        lambda context, package, notice, request: told.update({context.fleet.name: notice}))
    operation._resume_restarted(Store(record), record, None)
    assert "ada (team acme) could not start" in told["acme"] and "and is back" not in told["acme"]
    assert told["birch"] == "Your team restarted for an update and is back. Carry on with your work."


# What runs while something is down.

ADA, BEA = "com.example.acme.ada.service", "com.example.birch.bea.service"


def _timers():
    """The timed job of each team, as Linux and as a Mac keep it."""
    job = {"declaration": {"source": "/data/job.timer", "fleet": "birch", "service": "job.service"}}
    return [unit("job.timer", team="birch", intent=job),
            unit("com.example.birch.job", team="birch", manager="Darwin", scheduled=True)]


@pytest.mark.parametrize("key, timer", _timers(), ids=["Linux", "Mac"])
def test_a_schedule_starts_once_this_pass_tried_every_service(key, timer):
    """Tried is enough, done or failed. A failure an earlier pass left on the record is no try of this one."""
    rows = [bot("ada"), bot("bea", "birch", restore="done"), unit("job.service", team="birch", scheduled=True)]
    record = finished(rows[0], back=rows[1:])
    record["consumers"][key] = timer
    services._assert_after_services(record, timer["intent"], {ADA})
    for tried in (frozenset(), {BEA}):
        with pytest.raises(updater.UpdateError, match="restore services before schedules"):
            services._assert_after_services(record, timer["intent"], tried)


def test_a_linux_timer_waits_for_the_service_that_it_starts_and_no_other_does():
    record = finished(unit("job.service", team="birch", scheduled=True, **FILES))
    (key, own), (_, mac) = _timers()
    other = {**own["intent"], "declaration": {**own["intent"]["declaration"], "service": "other.service"}}
    with pytest.raises(updater.UpdateError, match="the service this timer starts is not back: job.service"):
        services._assert_after_services(record, own["intent"], {"job.service"})
    for row in (other, mac["intent"]):
        services._assert_after_services(record, row, {"job.service"})


def test_only_a_bot_whose_service_is_not_back_is_left_alone():
    record = finished(bot("ada", restore="files"), bot("bea", service_back=False), bot("cleo"),
                      bot("dora", restore="done", intent={"preserved_mask": True}), unit(RECORDER, **FILES),
                      bot("finn", service_back=None),
                      back=[bot("eve")])
    assert bots_not_put_back(record) == {"/data/ada", "/data/bea"}
    assert bots_not_put_back({**record, "phase": "restore"}) == {"/data/ada", "/data/bea"}
    # Before the restore the update's own fence speaks. A record that cannot be read this way holds nobody.
    for unread in (None, {}, [], {**record, "phase": "quiesce"}, {**record, "consumers": None},
                   {**record, "consumers": {"a": {"intent": None}}}, {**record, "consumers": {"a": {}}}):
        assert bots_not_put_back(unread) == frozenset()


# The daily reminder.

DAY = 24 * 3600
ENDED = 1_800_000_000


@pytest.fixture
def reminded(tmp_path, monkeypatch):
    """An unfinished update, a clock to turn, and an alert door that notes what it posts, and when."""
    (tmp_path / "state").mkdir()
    case = SimpleNamespace(installation=SimpleNamespace(data_root=tmp_path, native=tmp_path), posted=[], now=ENDED,
                           record=finished(bot("ada")), answers="carrier_accepted")

    def send(store, door, text):
        if case.answers == "carrier_accepted":
            case.posted.append((case.now, text))
        return case.answers, "scan:bot:worker"
    monkeypatch.setattr(updater, "read_update", lambda installation: case.record)
    monkeypatch.setattr(updater, "_send_notice", send)
    monkeypatch.setattr(updater, "_epoch", lambda: case.now)

    def pulses(until):
        """Two teams' pulses, five minutes apart each."""
        while case.now < until:
            case.now += 300
            for _team in ("acme", "birch"):
                updater.remind_unfinished(case.installation)
    case.pulses = pulses
    return case


def test_a_bot_that_stays_down_is_told_once_a_day_until_continue_brings_it_back(reminded):
    reminded.pulses(ENDED + DAY - 300)
    assert reminded.posted == [], "the update's own alert went out at its end"
    reminded.pulses(ENDED + 3 * DAY + 600)
    assert [at - ENDED for at, _ in reminded.posted] == [DAY, 2 * DAY, 3 * DAY]
    for _, text in reminded.posted:
        assert text.startswith("FLEET ALERT: Daily reminder of an unfinished update. "
                               "ada (team acme) could not start: it did not report ready after its start.")
        assert text.count("FLEET ALERT") == 1 and SECRET not in text
    # A `continue` that fails again sends an alert of its own, and the day counts from that one.
    again = reminded.now
    reminded.record = finished(bot("ada"), job_outcome={"attempt": 2, "at": again, "result": "finished"})
    reminded.pulses(again + DAY)
    assert [at - again for at, _ in reminded.posted[3:]] == [DAY]
    reminded.record = finished(back=[bot("ada")])
    reminded.pulses(again + 4 * DAY)
    assert len(reminded.posted) == 4


def test_two_pulses_in_one_minute_send_one_reminder(reminded, monkeypatch):
    reminded.now += DAY
    send, others = updater._send_notice, []

    def slow(*args):
        if not others:  # the other team's pulse comes while this one is still sending
            others.append(updater.remind_unfinished(reminded.installation))
        return send(*args)
    monkeypatch.setattr(updater, "_send_notice", slow)
    assert updater.remind_unfinished(reminded.installation) is True
    assert others == [False] and len(reminded.posted) == 1


@pytest.mark.parametrize("answer", ["failed", "unconfigured"])
def test_a_reminder_that_did_not_go_out_is_tried_again(reminded, answer):
    reminded.now, reminded.answers = ENDED + DAY, answer
    assert updater.remind_unfinished(reminded.installation) is False
    assert (reminded.installation.data_root / "state/update-reminder.json").read_text() == ""
    reminded.answers, reminded.now = "carrier_accepted", reminded.now + 300
    assert updater.remind_unfinished(reminded.installation) is True and len(reminded.posted) == 1


def test_a_clock_set_back_costs_one_reminder_and_never_silences_them(reminded):
    reminded.pulses(ENDED + DAY)
    reminded.now = ENDED - 30 * DAY
    reminded.pulses(reminded.now + 2 * DAY)
    assert len(reminded.posted) == 1 + 2  # at once, and then a day after that one


@pytest.mark.parametrize("left", ["job", "service", "stopped"])
def test_whatever_leaves_an_update_unfinished_is_reminded_of(reminded, left):
    reminded.record, said = {
        "job": (finished(unit("claudlobby-disk-monitor.timer", restore="pending")), "job disk-monitor of this computer"),
        "service": (finished(unit(RECORDER, **FILES)), "The recorder (plane-daemon)"),
        "stopped": ({**finished(), "phase": "git", "stage_error": {"stage": "git", "detail": "the merge refused"}},
                    "the merge refused")}[left]
    reminded.now += DAY
    assert updater.remind_unfinished(reminded.installation) and said in reminded.posted[0][1]


@pytest.mark.parametrize("quiet", ["at work", "never sent off", "finished", "no update"])
def test_no_reminder_of_an_update_that_nobody_was_told_of(reminded, quiet):
    reminded.now += 5 * DAY
    if quiet == "at work":
        reminded.record["job_dispatch"] = {"state": "pending", "attempt": 2}
        del reminded.record["job_outcome"]
    elif quiet == "never sent off":
        reminded.record = {**finished(), "phase": "quiesce", "job_dispatch": None, "job_outcome": None}
    else:
        reminded.record = finished() if quiet == "finished" else None
    assert updater.remind_unfinished(reminded.installation) is False and reminded.posted == []


def test_a_run_that_was_killed_is_reminded_of_from_its_last_sign(reminded, monkeypatch):
    del reminded.record["job_outcome"]
    reminded.record["runner_progress"] = {"entered": {"at": ENDED - 60, "monotonic": 1}, "stage_started": {
        "at": ENDED, "monotonic": 61}}
    monkeypatch.setattr(updater, "job_now", lambda installation, record: {"stopped": updater._ended_silently(record)})
    reminded.pulses(ENDED + DAY)
    assert [at - ENDED for at, _ in reminded.posted] == [DAY]


# One whole update, on a computer with two teams.

LEAD, LAST = "com.claudlobby.web-app.lead.service", "com.claudlobby.web-app.reviewer.service"


def test_a_bot_that_cannot_start_keeps_no_schedule_off_and_continue_tries_it_alone(tmp_path, monkeypatch):
    """The first run is cut off before it came to the last bot, the second ends with web-app/lead down, whose token is
    missing, and the third, once it is there, brings that one back."""
    case = _in_use(tmp_path, monkeypatch)
    _start(case, _second(case))
    assert case.run_job()["health_errors"] == {}
    running = {key: state for key, state in case.native.states.items() if state.endswith(" active")}
    timers = {key for key in running if key.endswith(".timer")}
    assert {f"com.claudlobby.{team}.{job}.timer" for team in ("web-app", "docs-site")
            for job in ("keepalive", "fleet-pulse")} < timers
    token, tried, restore, call = [], [], operation.restore_consumer, case.native.call

    class Cut(BaseException):
        pass

    def cut(store, key, *args):
        if key == LAST:
            raise Cut()
        tried.append(key)
        return restore(store, key, *args)

    def answers(function, *args, **options):
        result = call(function, *args, **options)
        if function == "svc_activation_bot_ready" and "/web-app/runtime/bots/lead" in " ".join(args) and not token:
            result.stdout = "no-token"
        return result
    monkeypatch.setattr(case.native, "call", answers)
    monkeypatch.setattr(operation, "restore_consumer", cut)
    with pytest.raises(Cut):
        case.update(case.add_target())
    assert LEAD in tried and not [key for key in timers if case.native.states[key].endswith(" active")]

    monkeypatch.setattr(operation, "restore_consumer", restore)
    updater.apply_or_continue(case.installation)
    done = case.run_job()
    assert done["phase"] == "done" and set(done["health_errors"]) == {LEAD}
    assert {key: case.native.states[key] for key in running} == running, "each timed job of both teams is back"
    assert updater.unhealthy_words(done) == (
        f"lead (team web-app) could not start: no Telegram bot token is set. {ALL_BACK} {RETRY}")
    assert bots_not_put_back(done) == frozenset(), "its service is back, so it is watched as ever"

    case.native.calls.clear()
    token.append("there")
    updater.apply_or_continue(case.installation)
    done = case.run_job()
    assert (done["phase"], done["health_errors"], updater.unhealthy_words(done)) == ("done", {}, "")
    # It looked at that bot alone, whose own start still stood: nothing was started again.
    assert not [args for function, args in case.native.calls
                if function in ("svc_activation_resume", "svc_activation_start") and set(running) & set(args)]
