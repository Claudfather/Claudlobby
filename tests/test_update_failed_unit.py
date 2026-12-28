"""An update that ends with a bot, a service or a timed job down: what a person is told, and what runs meanwhile (#2737).

The rules are read from records made by hand. The last tests run whole updates on tests/no_team_start.py's computer.
"""

from __future__ import annotations

import errno
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from claudlobby import git_update as updater, planned_restart
from claudlobby import update_operation as operation, update_services as services
from claudlobby.standalone.installation import SweepRoster, bots_not_put_back
from claudlobby.standalone.supervision_runtime import RuntimeEvidenceError
from claudlobby.update_services import NoTelegramToken, service_is_back
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import _in_use, _second
from tests.test_git_update import _limit_starts_at
from tests.test_update_addition import _start
from tests.test_update_operation import Store

REQUEST = "00000000-0000-4000-8000-000000000001"
#: The run at work, and the mark of an earlier one.
RUN, BEFORE = [REQUEST, 2, 2], [REQUEST, 1, 1]
AT_WORK = dict(zip(("request_id", "attempt", "entry_seq"), RUN))
SECRET = "/home/user/.env says TOKEN=8888888:AAAAAAAAAAAAAAAAAAAA"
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
    ([bot("ada", first_use={"screen": "text-style", "own_account": False})],
     ["ada (team acme) could not start: its window waits at Claude's first-use screen (the text style). Open claude once "
      "in a terminal on this computer, keep the text style and press Enter past the security notes."]),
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
    # A first start's own services, which it asks once more at its end.
    ([unit(RECORDER, restore="done")],
     ["The recorder (plane-daemon) of this computer was started, but it does not answer and may keep stopping."]),
    ([unit(RECORDER, restore="done"), unit("claudlobby-plane-owner.service", restore="done")],
     ["The recorder (plane-daemon) and the service behind the workspace chat (plane-owner) of this computer were started, "
      "but they do not answer and may keep stopping."]),
    ([unit("com.example.acme.keepalive.timer", team="acme", restore="done")],
     ["The watchdog (keepalive) of team acme is off: the reason is in claudlobby host update status --full."]),
    # A timed job: on Linux a service and its timer, which is one job, and on a Mac one unit.
    ([unit("com.example.acme.keepalive.service", team="acme", scheduled=True, **FILES),
      unit("com.example.acme.keepalive.timer", team="acme", **FILES)],
     ["The watchdog (keepalive) of team acme is off: its service could not be put back."]),
    ([unit("com.example.birch.creds-check.timer", team="birch", restore="pending", service_back=False)],
     ["The timed job creds-check of team birch is off: its timer was not loaded again."]),
    # Nobody can tell whether its service is back, so nothing is claimed of it.
    ([bot("ada", service_back=None), unit("a.service", restore="pending", service_back=None)],
     ["ada (team acme) could not start: the reason is in claudlobby host update status --full.",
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


@pytest.mark.parametrize("stage, said", [
    ("restore", "The last run stopped too, during restore at 2027-01-15T08:00:00Z: the reason is in claudlobby host "
                "update status --full."),
    # The check of the operator comes before a new run, so the time on the record is an earlier run's.
    ("authorize", "The last run stopped too, during authorize: the reason is in claudlobby host update status --full."),
    (None, "The last run stopped too, during restore at 2027-01-15T08:00:00Z. It kept no reason.")])
def test_a_last_run_that_was_cut_off_is_told_after_what_is_down_and_never_quoted(tmp_path, stage, said):
    outcome = {"attempt": 2, "at": 1_800_000_000, "result": "unfinished"}
    record = finished(bot("ada"), job_outcome=outcome, **({"stage_error": {"stage": stage, "detail": SECRET}} if stage else {}))
    failure = updater.UpdateError(f"application stage {stage} refused: {SECRET}")
    for text in (updater.stopped_view(record)["message"], updater._unfinished_text(tmp_path, record, None),
                 updater._unfinished_text(tmp_path, record, failure)):
        assert text.removeprefix("FLEET ALERT: ").startswith(
            f"ada (team acme) could not start: it did not report ready after its start. {ALL_BACK} {said} {RETRY}")
        assert SECRET not in text and "TOKEN" not in text


def test_the_alert_says_that_the_run_stopped_when_its_reason_could_not_be_saved(tmp_path):
    record = finished(bot("ada"), job_dispatch={"state": "entered", "attempt": 2})
    del record["job_outcome"]
    said = "The last run stopped too, and its reason could not be saved."
    text = updater._unfinished_text(tmp_path, record, updater.UpdateError(f"application stage restore refused: {SECRET}"))
    assert f" {ALL_BACK} {said} {RETRY}" in text and SECRET not in text and "TOKEN" not in text
    # A run that came to its end, and could only not save that, did not stop.
    assert said not in updater._unfinished_text(tmp_path, record, None)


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
    # It is asked while another error is being saved: whatever goes wrong here, nobody can tell, and the restore goes on.
    ("pending", RuntimeEvidenceError("svc_inventory_state", "unit", "bad-setting"), None),
    ("pending", OSError("no more processes"), None), ("pending", "", None),
    ("files", "enabled loaded inactive", False), (None, "enabled loaded inactive", False)])
def test_a_service_is_back_once_the_service_manager_has_it_loaded(restore, state, back):
    from claudlobby.standalone.supervisor import UnitState

    def answer(*_args, **_kwargs):
        if isinstance(state, Exception):
            raise state
        return UnitState(*state.split())

    assert service_is_back(SimpleNamespace(unit_state=answer), bot("ada", restore=restore)[1]) is back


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
def test_a_schedule_starts_once_this_run_tried_every_service(key, timer):
    """Tried is enough, done or failed. A failure that an earlier run left on the record is no try of this one."""
    rows = [bot("ada", tried=RUN), bot("bea", "birch", restore="done"), unit("job.service", team="birch", scheduled=True)]
    record = finished(rows[0], back=rows[1:], runner_progress=AT_WORK)
    record["consumers"][key] = timer
    services._assert_after_services(record, timer["intent"])
    ada = record["consumers"][ADA]
    for tried in ({"tried": BEFORE}, {}):
        ada.pop("tried")
        ada.update(tried)
        with pytest.raises(updater.UpdateError, match="restore services before schedules"):
            services._assert_after_services(record, timer["intent"])
    # The record of an older coordinator names no run, and its schedules wait for no more than that.
    del record["runner_progress"]
    with pytest.raises(updater.UpdateError, match="restore services before schedules"):
        services._assert_after_services(record, timer["intent"])
    ada["tried"] = updater.this_run(record)
    services._assert_after_services(record, timer["intent"])


def test_a_linux_timer_waits_for_the_service_that_it_starts_and_no_other_does():
    record = finished(unit("job.service", team="birch", scheduled=True, tried=RUN, **FILES), runner_progress=AT_WORK)
    (key, own), (_, mac) = _timers()
    other = {**own["intent"], "declaration": {**own["intent"]["declaration"], "service": "other.service"}}
    with pytest.raises(updater.UpdateError, match="the service this timer starts is not back: job.service"):
        services._assert_after_services(record, own["intent"])
    for row in (other, mac["intent"]):
        services._assert_after_services(record, row)


def test_a_unit_counts_once_a_run_for_the_stages_watch_and_never_as_done():
    """What keeps a restore going: a unit that this run is through with, back or not (`_units_through`)."""
    record = finished(bot("ada"), bot("bea", tried=BEFORE), back=[bot("cleo")], runner_progress=AT_WORK)
    ada = record["consumers"][ADA]

    def counts():
        return updater._units_through(record, "restore"), updater._unit_progress(record, "restore")["done"]
    assert counts() == (1, 1)  # cleo. What an earlier run tried is nothing that this one did.
    for _again in range(3):
        ada["tried"] = updater.this_run(record)
        assert counts() == (2, 1)
    ada.pop("restore_error")
    ada["restore"] = "done"
    assert counts() == (2, 2)
    assert updater._units_through(record, "quiesce") == 0


#: The restore stage in a process of its own. The bots never report ready, and take their time over it.
RESTORE = """
import json, os, sys, time
from pathlib import Path
from claudlobby import update_operation as operation, update_services as services
path, hangs = Path(sys.argv[1]), sys.argv[3:]

class Store:
    root, installation = path.parent, None
    def _assert_locked(self): pass
    def load(self): return json.loads(path.read_text())
    def save(self, record):
        path.with_suffix(".new").write_text(json.dumps(record))
        os.replace(path.with_suffix(".new"), path)

def restore(store, key, *_, **__):
    record = store.load()
    row = record["consumers"][key]
    if row["intent"]["bot_binding"]:
        time.sleep(90 if key in hangs else 0.3)
        raise services.UpdateError("it did not report ready")
    services._assert_after_services(record, row["intent"])
    row["restore"] = "done"
    store.save(record)
operation.restore_consumer = restore
operation.service_is_back = lambda *_: True
operation.read_current_config = lambda *_args, **_options: {"fleets": {}}
operation._resume_restarted = lambda *_: None
Path(sys.argv[2]).touch()
operation.restore_operation(Store(), None)
"""
NAMES = [f"bot-{number:02}" for number in range(12)]
TWELVE = [f"com.example.acme.{name}.service" for name in NAMES]
JOBS = ["com.example.acme.keepalive.timer", "com.example.birch.fleet-pulse.timer"]


@pytest.fixture
def watched(tmp_path, monkeypatch):
    """Run the restore of a record under a watch that is shorter than the twelve bots take together (3.6 s). Each takes
    0.3 s of it, so a busy computer may stand still for 3 s and no bot is taken for a hanging one."""
    path, began = tmp_path / "update.json", tmp_path / "began"
    monkeypatch.setattr(updater, "_STAGE_POLL", 0.05)
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 3.3)
    _limit_starts_at(monkeypatch, began)

    def run(row, *hangs):
        rows = [bot(name, **row) for name in NAMES]
        rows += [unit(key, team=key.split(".")[2]) for key in JOBS]
        path.write_text(json.dumps({"phase": "restore", "config_committed": True, "candidate_config": {"fleets": {}},
                                    "target": "a" * 40,
                                    "request_id": REQUEST, "consumers": dict(rows), "runner_progress": AT_WORK}))
        store = SimpleNamespace(load=lambda: json.loads(path.read_text()))
        try:
            ended = updater._run_stage(store, "restore", [sys.executable, "-c", RESTORE, str(path), str(began), *hangs],
                                       cwd=Path(__file__).parents[1])
            assert ended.returncode == 0, ended.stderr
        except subprocess.TimeoutExpired:
            ended = None
        return ended, store.load()
    return run


@pytest.mark.parametrize("row", [{"restore": None}, {"restore_error": "not ready", "tried": BEFORE}],
                         ids=["the first run", "continue"])
def test_bots_that_never_report_ready_end_no_restore_and_every_timed_job_is_on(watched, row):
    ended, record = watched(row)
    assert ended, "each bot's own wait is over in time, so the restore goes on to its end"
    assert record["phase"] == "done" and sorted(record["health_errors"]) == TWELVE
    assert [record["consumers"][key]["restore"] for key in JOBS] == ["done", "done"]
    assert updater._unit_progress(record, "restore") == {"done": 2, "total": 14}


def test_a_restore_that_hangs_in_one_bot_is_ended(watched):
    ended, record = watched({"restore": None}, TWELVE[1])
    assert ended is None and record["phase"] == "restore"
    assert [key for key, row in record["consumers"].items() if row.get("tried") == RUN] == TWELVE[:1]


def test_a_continue_that_is_cut_off_leaves_a_true_list_of_what_is_down(monkeypatch):
    """The names come from the list and the reasons from the rows, so both are saved at once."""
    class Cut(BaseException):
        pass

    def restore(store, key, *_, **__):
        if key == ADA:
            raise Cut()
        record = store.load()
        record["consumers"][key]["restore"] = "done"
        store.save(record)
    recorder = unit(RECORDER, intent={"phase": "ingest"}, **FILES)
    store = Store(finished(bot("ada"), recorder, config_committed=True, candidate_config={}, runner_progress=AT_WORK))
    monkeypatch.setattr(operation, "restore_consumer", restore)
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_options: {})
    with pytest.raises(Cut):
        operation.restore_operation(store, None)
    assert set(store.record["health_errors"]) == {ADA}
    assert updater.failed_words(store.record) == ["ada (team acme) could not start: it did not report ready after its start."]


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


@pytest.mark.parametrize("route", ["published", "refused", "missing", "moving", "explicit", "retained", "old",
                                   "explicit-missing-sender", "next-fleet", "next-fleet-refuses", "other-chat"])
def test_only_a_published_host_sender_can_advance_the_reminder(tmp_path, monkeypatch, route):
    from tests.test_git_update import CHAT, TELEGRAM_STUB, _alert_bot, _attempts

    state = tmp_path / "state"
    state.mkdir()
    installation = SimpleNamespace(data_root=tmp_path, native=tmp_path / "native")
    record = finished(bot("ada"))
    monkeypatch.setattr(updater, "read_update", lambda installation: record)
    monkeypatch.setattr(updater, "_epoch", lambda: ENDED + DAY)
    bots = tmp_path / "local/acme/runtime/bots"
    first = _alert_bot(bots, "alpha", CHAT)
    (first / "refuses").touch()
    _alert_bot(bots, "middle", CHAT)
    last = _alert_bot(bots, "zeta", CHAT)
    retained = state / "update-work" / ("quiet-" + REQUEST) / "_runtime_scripts"
    door = retained if route in ("retained", "old") else installation.native
    door.mkdir(parents=True)
    for script in ("lib-common.sh", "supervisor.sh", "cli-context.sh"):
        shutil.copy2(Path(__file__).parents[1] / "claudlobby/_runtime_scripts" / script, door)
    (door / "tg-post.sh").write_text(TELEGRAM_STUB)
    if route.startswith("explicit"):
        with (door / "lib-common.sh").open("a") as helper:
            helper.write(f'\nFLEET_PULSE_ESCALATION_CHAT_ID={CHAT}\n')
            if route == "explicit":
                helper.write(f'FLEET_PULSE_ESCALATION_STATE_DIR="{last}"\n')
    if route == "moving":
        (door / "tg-post.sh").write_text(TELEGRAM_STUB.replace(
            "|| exit 3", '|| { echo "{}" > "$CLAUDLOBBY_ROOT/state/config.json"; exit 3; }'))
    if route == "old":
        (door / "cli-context.sh").write_text("# previous alert door\n")
    if door != installation.native:
        record["notice_support"] = {name: updater._digest((door / name).read_bytes()) for name in updater._NOTICE_SUPPORT}
        record["quiet_support"] = {"supervisor.sh": updater._digest((door / "supervisor.sh").read_bytes())}
    generation = hashlib.sha256(b"{}").hexdigest()
    (state / "config.json").write_text(json.dumps({"fingerprint": generation}))
    names = ("alpha",) if route == "refused" else ("alpha", "zeta")
    teams = {"acme": (bots.parent.parent, names)}
    if route in ("next-fleet", "next-fleet-refuses", "other-chat"):
        # A bot can inherit the fleet chat without having a channel of its own.
        (bots / "alpha/bot.conf").write_text(f'TELEGRAM_GROUP_CHAT_ID="-10042"\nTELEGRAM_STATE_DIR="{first}"\n')
        if route != "other-chat":
            later = tmp_path / "local/birch"
            last = _alert_bot(later / "runtime/bots", "sender", CHAT)
            teams = {"acme": (bots.parent.parent, ("alpha",)), "birch": (later, ("sender",))}
            if route == "next-fleet-refuses":
                (last / "refuses").touch()
    roster = None if route == "missing" else SweepRoster(generation, teams, {})
    accepted = route in ("published", "retained", "explicit", "next-fleet", "other-chat")
    assert updater.remind_unfinished(installation, roster=roster) == accepted
    expected = [(CHAT, str(first))] if route in ("published", "refused", "moving", "retained") else []
    if accepted or route == "next-fleet-refuses":
        expected.append((CHAT, str(last)))
    assert _attempts(installation) == expected
    assert json.loads((state / "update-reminder.json").read_bytes())["at"] == ENDED + (DAY if accepted else 0)


@pytest.fixture
def reminded(tmp_path, monkeypatch):
    """An unfinished update, a clock to turn, and an alert door that notes what it posts, and when."""
    (tmp_path / "state").mkdir()
    case = SimpleNamespace(installation=SimpleNamespace(data_root=tmp_path, native=tmp_path), posted=[], now=ENDED,
                           record=finished(bot("ada")), answers="carrier_accepted")

    def send(store, door, text, roster):
        if case.answers == "carrier_accepted":
            case.posted.append((case.now, text))
        return case.answers, "scan:bot:worker"
    monkeypatch.setattr(updater, "read_update", lambda installation: case.record)
    monkeypatch.setattr(updater, "_send_notice", send)
    monkeypatch.setattr(updater, "_epoch", lambda: case.now)

    case.remind = lambda: updater.remind_unfinished(case.installation, roster=object())

    def pulses(until):
        """Two teams' pulses, five minutes apart each."""
        while case.now < until:
            case.now += 300
            for _team in ("acme", "birch"):
                case.remind()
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
            others.append(reminded.remind())
        return send(*args)
    monkeypatch.setattr(updater, "_send_notice", slow)
    assert reminded.remind() is True
    assert others == [False] and len(reminded.posted) == 1


@pytest.mark.parametrize("answer", ["failed", "unconfigured"])
def test_a_reminder_that_did_not_go_out_is_tried_again(reminded, answer):
    reminded.now, reminded.answers = ENDED + DAY, answer
    assert reminded.remind() is False
    mark = json.loads((reminded.installation.data_root / "state/update-reminder.json").read_text())
    assert mark["at"] == ENDED, "it never says that one was sent which was not"
    reminded.answers, reminded.now = "carrier_accepted", reminded.now + 300
    assert reminded.remind() is True and len(reminded.posted) == 1


def test_a_full_disk_sends_no_reminder_at_every_pulse(reminded, monkeypatch, capsys):
    """One whose mark cannot be written would go out again five minutes later."""
    reminded.now = ENDED + DAY

    def full(*_args):
        raise OSError(errno.ENOSPC, "No space left on device")
    with monkeypatch.context() as patch:
        patch.setattr(updater.os, "pwrite", full)
        assert not any(reminded.remind() for _pulse in range(3))
    assert reminded.posted == []
    assert "no reminder was sent, because its mark cannot be written: OSError" in capsys.readouterr().err
    reminded.pulses(reminded.now + 600)
    assert len(reminded.posted) == 1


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
    assert reminded.remind() and said in reminded.posted[0][1]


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
    assert reminded.remind() is False and reminded.posted == []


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
    missing. The third, once it is there, brings that one back, and is cut off right after that."""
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

    def cut(store, key, *args, **options):
        if key == LAST:
            raise Cut()
        tried.append(key)
        return restore(store, key, *args, **options)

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
    restore_one = operation._restore_one

    def last(*args, **options):
        restore_one(*args, **options)
        raise Cut()
    monkeypatch.setattr(operation, "_restore_one", last)
    updater.apply_or_continue(case.installation)
    with pytest.raises(Cut):
        case.run_job()
    # It looked at that bot alone, whose own start still stood: nothing was started again.
    assert not [args for function, args in case.native.calls
                if function in ("svc_activation_resume", "svc_activation_start") and set(running) & set(args)]
    # The bot is back. The cut preceded the separate restart notice, so finish only that effect.
    done = updater.read_update(case.installation)
    assert (done["phase"], done["health_errors"], updater.unhealthy_words(done)) == ("done", {}, "")
    assert not updater.healthy_done(done) and "notice is incomplete" in updater._restart_notice_failed(done)
    request, runs = done["request_id"], list(case.dispatches)
    result = updater.apply_or_continue(case.installation, expected_request_id=request)
    assert result["dispatch"] == "notice_completed" and case.dispatches == runs
    done = updater.read_update(case.installation)
    assert done["request_id"] == request and updater.healthy_done(done) and "stopped" not in updater.status_view(done)
    assert updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending"
    # Its temporary checkout goes as after any run that ended before its clean-up: first thing in the next update.
    assert Path(done["candidate_source"]).exists()
    with updater.UpdateStore(case.installation) as store:
        assert updater.cleanup_candidate(store)["candidate_cleaned"]
    assert not Path(done["candidate_source"]).exists()
