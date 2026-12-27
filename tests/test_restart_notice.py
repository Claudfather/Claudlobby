"""When the computer restarts in the middle of a host update, one message says so.

The updater's second job runs it when the computer starts. It only tells: it takes no lock of the update and never
goes on with it."""
import json
import os
from types import SimpleNamespace

import pytest

from claudlobby import git_update as updater
from claudlobby.standalone import installation
from tests.test_update_failed_unit import REQUEST, bot

BEFORE, NOW = "11111111-2222-4333-8444-555555555555", "99999999-2222-4333-8444-555555555555"
LATER = "77777777-2222-4333-8444-555555555555"


@pytest.fixture
def computer(tmp_path, monkeypatch):
    """A computer that has just started, with an update that a run had entered before. `posted` is what was sent."""
    (tmp_path / "state").mkdir()
    case = SimpleNamespace(installation=SimpleNamespace(data_root=tmp_path, native=tmp_path), posted=[], boot=NOW,
                           answers="carrier_accepted", network=[], slept=0, mark=tmp_path / "state/update-restart.json")
    case.record = {"phase": "quiesce", "maintenance": False, "request_id": REQUEST, "target": "a" * 40, "scope": {},
                   "health_errors": {},
                   "consumers": dict(bot(name, stop="done") for name in ("ada", "ben")),
                   "job_dispatch": {"state": "entered", "attempt": 1}, "runner_progress": {"boot": BEFORE}}

    def send(_store, _door, text):
        assert json.loads(case.mark.read_text())[0] == REQUEST, "the mark is there before the one try"
        case.posted.append(text)
        return case.answers, "made up"

    def sleep(seconds):
        case.slept += seconds

    monkeypatch.setattr(updater, "read_update", lambda _installation: case.record)
    monkeypatch.setattr(updater, "_send_notice", send)
    monkeypatch.setattr(updater, "_boot", lambda: case.boot)
    monkeypatch.setattr(updater, "_carrier_answers", lambda: case.network.pop(0) if case.network else True)
    monkeypatch.setattr(updater, "time", SimpleNamespace(**{**vars(updater.time), "sleep": sleep,
                                                            "monotonic": lambda: case.slept}))
    case.start = lambda: updater.tell_restart(case.installation)
    return case


SWITCHING = {"git", "environment", "publish", "migrate", "commit"}  # the phases under maintenance


@pytest.mark.parametrize("phase", ["quiesce", *sorted(SWITCHING)])
def test_one_message_says_that_no_bot_can_start_and_what_goes_on_with_it(computer, tmp_path, phase):
    computer.record.update(phase=phase, maintenance=phase in SWITCHING)
    assert computer.start() is True
    assert computer.posted == [
        f"FLEET ALERT: The computer restarted in the middle of a host update (root {tmp_path}, phase {phase}). No bot "
        "can start until the update ends. To go on with it and bring the bots back, run `claudlobby host update "
        f"continue --expected-request {REQUEST}` from a shell outside any bot session."]


def test_near_its_end_the_message_names_the_bots_that_are_still_down(computer):
    computer.record["phase"] = "restore"
    computer.record["consumers"] = {key: {**row, **({"restore": "done"} if n else {})}
                                    for n, (key, row) in enumerate(computer.record["consumers"].items())}
    computer.start()
    assert "phase restore). The update has not started 1 of 2 bots again yet. To go on with it" in computer.posted[0]
    assert "No bot can start" not in computer.posted[0]


@pytest.mark.parametrize("phase", updater.PHASES)
def test_what_it_says_of_the_bots_is_what_a_start_of_a_bot_asks(computer, phase):
    """The launcher reads the same record, and refuses a bot or lets it start."""
    computer.record.update(phase=phase, schema=1, maintenance=phase in SWITCHING)
    (computer.installation.data_root / "state/update.json").write_text(json.dumps(computer.record))
    try:
        installation._check_maintenance(computer.installation, native=True)
        starts = True
    except installation.InstallationError:
        starts = False
    computer.start()
    assert starts == (phase in {"prepare", "restore", "done"})
    assert len(computer.posted) == (phase not in {"prepare", "done"})
    assert ("No bot can start until the update ends." in "".join(computer.posted)) is not starts


@pytest.mark.parametrize("answer", ["carrier_accepted", "failed", "unavailable", "unconfigured"])
def test_there_is_one_try_for_each_run_that_was_cut_whatever_came_of_it(computer, answer):
    computer.answers = answer
    assert bool(computer.start()) is (answer == "carrier_accepted")
    assert not computer.start() and len(computer.posted) == 1
    computer.boot, computer.network = LATER, [False]
    assert not computer.start() and len(computer.posted) == 1, "a later restart cut no run"
    assert computer.slept == 0, "and it waits for no network"
    computer.record["runner_progress"], computer.boot = {"boot": LATER}, BEFORE.replace("1", "3")
    computer.start()
    assert len(computer.posted) == 2, "the restart that cut the next run is told of"


def test_a_job_that_is_cut_off_while_it_sends_is_not_repeated(computer, monkeypatch):
    def cut_off(*_args):
        raise SystemExit
    with monkeypatch.context() as patch, pytest.raises(SystemExit):
        patch.setattr(updater, "_send_notice", cut_off)
        computer.start()
    assert not computer.start() and computer.posted == []


def test_it_waits_for_the_network_an_hour_at_most(computer, capsys):
    computer.network = [False] * 10_000
    assert not computer.start() and computer.posted == []
    assert computer.slept == updater._RESTART_WAIT == 3600
    assert "nobody was told that the computer restarted" in capsys.readouterr().err
    computer.boot, computer.network, computer.slept = LATER, [False] * 5, 0
    assert computer.start() is True and len(computer.posted) == 1, "without a try, the next restart tells of it"
    assert computer.slept == 5 * updater._RESTART_LOOK


def test_an_update_that_somebody_went_on_with_while_it_waited_is_not_told_of(computer, monkeypatch):
    def went_on():
        computer.record = {**computer.record, "runner_progress": {"boot": NOW}}
        return True
    monkeypatch.setattr(updater, "_carrier_answers", went_on)
    assert not computer.start() and computer.posted == []


@pytest.mark.parametrize("change", [
    {"phase": "done"}, {"phase": "done", "health_errors": {"acme/ada": "down"}},
    {"runner_progress": {"boot": NOW}}, {"runner_progress": {}}, {"runner_progress": {"boot": None}}])
def test_nothing_is_told_without_an_unfinished_update_from_before_this_start(computer, change):
    computer.record.update(change)
    assert not computer.start() and computer.posted == [] and not computer.mark.exists()


@pytest.mark.parametrize("change", [
    pytest.param({"phase": "prepare", "awaiting_review": "a" * 64, "outcome": "finished"}, id="waits-for-approval"),
    pytest.param({"phase": "done", "declined_render": "a" * 64, "outcome": "finished"}, id="declined"),
    pytest.param({"phase": "prepare", "outcome": "refused"}, id="refused-preparation"),
    pytest.param({"phase": "prepare", "outcome": "unfinished"}, id="failed-preparation"),
    pytest.param({"phase": "quiesce", "outcome": "unfinished"}, id="failed-with-the-bots-held"),
    pytest.param({"phase": "restore", "outcome": "unfinished"}, id="failed-while-the-bots-came-back")])
def test_a_run_that_had_ended_before_the_restart_was_not_cut_by_it(computer, change):
    outcome = {"attempt": 1, "at": 1_800_000_000, "result": change["outcome"]}
    computer.record.update({key: value for key, value in change.items() if key != "outcome"}, job_outcome=outcome)
    assert not computer.start() and computer.posted == [] and not computer.mark.exists()


@pytest.mark.parametrize("failure, told", [(updater._Ended(143), 1), (RuntimeError("made up"), 0)],
                         ids=["ended-by-the-shutdown", "stopped-by-itself"])
def test_a_run_that_the_shutdown_ended_in_order_is_told_of(computer, failure, told):
    """Such a run still saves how it ended, so its record tells it from one that stopped by itself."""
    store = SimpleNamespace(root=computer.installation.data_root, load=lambda: computer.record,
                            save=lambda _record: None)
    updater._record_outcome(store, returned=False, entered=True, proven=True, failure=failure)
    assert computer.record["job_outcome"]["result"] == "unfinished"
    computer.start()
    assert len(computer.posted) == told
    updater._begin_progress(computer.record, entering=False)
    assert "ended" not in computer.record["runner_progress"], "the next run starts without it"


def test_nothing_is_told_where_this_start_cannot_be_told_or_no_update_ever_ran(computer):
    computer.boot = None
    assert not computer.start()
    computer.boot, computer.record = NOW, None
    assert not computer.start() and computer.posted == []


def test_a_second_run_beside_the_first_sends_nothing(computer):
    with open(computer.mark, "w") as held:
        updater.fcntl.flock(held, updater.fcntl.LOCK_EX)
        assert not computer.start() and computer.posted == []


def test_a_full_disk_sends_nothing_because_it_could_not_be_noted(computer, monkeypatch, capsys):
    def full(*_args):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(updater, "os", SimpleNamespace(**{**vars(os), "pwrite": full}))
    assert not computer.start() and computer.posted == []
    assert "cannot be written" in capsys.readouterr().err


def test_the_jobs_word_runs_the_notice_and_never_the_update(monkeypatch, tmp_path):
    asked = []
    monkeypatch.setattr(updater.runpy, "run_path", lambda *_args, **_options: {
        "read_installation": lambda directory: "this installation"})
    monkeypatch.setattr(updater, "_run_native_update", lambda _installation: pytest.fail("the update went on"))
    monkeypatch.setattr(updater, "tell_restart", asked.append)
    monkeypatch.setattr(updater.os, "umask", lambda mask: asked.append(mask))
    assert updater.main(["_restart-notice"]) == 0
    assert asked == [0o077, "this installation"]


def test_each_dispatch_and_each_run_note_the_start_of_the_computer(monkeypatch):
    monkeypatch.setattr(updater, "_boot", lambda: NOW)
    record = {"phase": "quiesce", "request_id": REQUEST, "consumers": {}, "job_dispatch": {"attempt": 1}}
    updater._begin_progress(record, entering=False)
    assert record["runner_progress"]["boot"] == NOW


def test_this_computers_start_has_an_id_that_stays():
    assert updater._boot() == updater._boot() != ""


@pytest.mark.parametrize("boot, also", [(NOW, ", and the computer has restarted since."), (BEFORE, ".")])
def test_status_says_that_the_computer_restarted_since(monkeypatch, boot, also):
    monkeypatch.setattr(updater, "_boot", lambda: boot)
    record = {"phase": "quiesce", "request_id": REQUEST, "consumers": {}, "scope": {}, "health_errors": {},
              "runner_progress": {"boot": BEFORE, "entered": {"at": 1_800_000_000, "monotonic": 1}}}
    said = updater._ended_silently(record)["message"]
    assert f"its process ended before it could save one{also}" in said


@pytest.mark.parametrize("phase, stopped, boot, said", [
    ("quiesce", 0, NOW, "No bot can start until the update ends"),
    ("quiesce", 1, NOW, "No bot can start until the update ends"),
    ("quiesce", 0, BEFORE, ""), ("quiesce", 1, BEFORE, "1 of 2 bots are stopped"),
    ("prepare", 0, NOW, ""), ("restore", 1, NOW, "1 of 2 bots are stopped")])
@pytest.mark.parametrize("ended", ["cut off", "in order"])
def test_status_says_that_the_bots_are_down_though_the_update_had_stopped_none(
        computer, phase, stopped, boot, said, ended):
    """The restart ended the bots that the update still waited for, and nothing lets them start."""
    computer.boot = boot
    rows = dict(map(bot, ("ada", "ben")))
    for n, row in enumerate(rows.values()):  # no start was asked for yet, and only the first ones were stopped
        del row["restore"]
        row["stop"] = "done" if n < stopped else "pending"
    computer.record.update(phase=phase, consumers=rows)
    computer.record["runner_progress"]["entered"] = {"at": 1_800_000_000, "monotonic": 1}
    if ended == "in order":
        computer.record.update(job_outcome={"attempt": 1, "at": 1_800_000_000, "result": "unfinished"},
                               stage_error={"stage": phase, "detail": str(updater._Ended(143))})
    view = updater.stopped_view(computer.record) or updater._ended_silently(computer.record)
    goes_on = ": claudlobby host update continue finishes the update and starts what it stopped."
    assert view["message"].endswith(said + goes_on) if said else goes_on not in view["message"]


@pytest.mark.parametrize("on, done", [(True, "put in"), (False, "taken away")])
def test_status_of_a_finished_update_says_that_the_job_could_not_be_changed(on, done):
    record = {"phase": "done", "request_id": REQUEST, "consumers": {}, "scope": {}, "health_errors": {},
              "maintenance": False, "config_committed": True, "restart_notice": {"on": on, "job": "failed: made up"}}
    assert updater._restart_notice_failed(record) == (
        "The update is done and its bots are back, but the job update-restart-notice, which tells the alert chat when "
        f"the computer restarts in the middle of an update, could not be {done}: made up. The next update tries again.")
    record["restart_notice"]["job"] = "in place" if on else "off"
    assert updater._restart_notice_failed(record) is None
