"""An update waits until every bot that it restarts is idle, and only then stops the first one.

The first half runs the quiesce pass with a fake adapter and a clock of the test's. The second half runs whole updates
on the test computer of tests/no_team_start.py, up to what the next update finds when a wait has run out.
"""

from __future__ import annotations

from itertools import count
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from claudlobby.standalone.pane_process import SessionPane
from claudlobby import (
    bot_operations, git_update as updater, mission_edit, projects_edit, update_operation as operation, update_services,
)
from claudlobby.git_update import UpdateError, UpdateStore, read_update
from claudlobby.planned_restart import marker_path
from claudlobby.standalone.installation import FencedError, _check_maintenance
from claudlobby.standalone.supervision_inventory import Adapter
from claudlobby.standalone.supervisor import SupervisorRefused, UnitState
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import BOTS, _add, _bots, _in_use
from tests.test_git_update import _frame, _progress_record
from tests.test_projects_edit import LABEL, _host as _project_team, _origin
from tests.test_update_operation import Store, _scope, _two_bots

NEAR = ("An update is about to restart your team. Finish the step you are in, commit, start nothing new, and tell your "
        "busy bots.")
OFF = ("The update did not start, and nothing was restarted. Carry on with your work, and tell the bots that you asked "
       "to stop.")
HELP = "Look at its pane, or stop it with claudlobby bot stop NAME."
AGAIN = "Run claudlobby host update apply to start again."
GO_ON = "Run claudlobby host update continue to go on with it."
ASK_AGAIN = "Preview the change again to make it."
DOWN = "does not come up, look at it first: the next update takes a bot that is down as stopped."


class Clock:
    """Stands in for the time module of update_operation. `then` runs at a second of its own, once."""

    def __init__(self):
        self.now, self.then = 0, {}

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        for at in sorted(self.then):
            if at <= self.now:
                self.then.pop(at)()


UP = UnitState("enabled", "loaded", "active")


class Sessions:
    """The bots' sessions: one in `busy` is in a turn, one in `gone` is not there, one in `unreadable` can't be read."""

    def __init__(self):
        self.busy, self.gone, self.unreadable, self.looks = set(), set(), set(), []

    def activation_snapshot(self, file, target):
        return UP  # every unit is as the update found it

    def session_state(self, bot_dir, label, *args):
        return "absent" if label in self.gone else "ready"

    def native_session(self, bot_dir, label, tmpdir, **kwargs):
        self.looks.append(label)
        if label in self.gone | self.unreadable:
            return None
        return SessionPane(11, 22, label not in self.busy)


@pytest.fixture
def clock(monkeypatch):
    made = Clock()
    monkeypatch.setattr(operation, "time", made)
    return made


@pytest.fixture
def leads(monkeypatch):
    """What each team's lead is told, instead of a line in its pane."""
    told = []
    monkeypatch.setattr(operation, "_notify_lead", lambda context, _package, words, _request, event="team_restarted":
                        told.append((context.fleet.name, event, words)))
    return told


@pytest.fixture
def scene(tmp_path, monkeypatch, clock, leads):
    """A lead and a worker, running, in an ordinary update that was dispatched. `stops` has each unit stopped, with
    the second of its stop."""
    data = _two_bots(tmp_path)
    del data["mission_edit"]
    data.update(maintenance=False, git_complete=False, job_dispatch={"state": "entered", "attempt": 1},
                runner_progress={"entered": {}})
    for key in ("a-worker", "bot"):
        data["consumers"][key]["intent"].update(installed=[{"path": f"/units/{key}"}], saved_native=str(UP))
    data["scope"] = _scope(data["consumers"])
    store, sessions, stops = Store(data), Sessions(), []
    store.state = tmp_path / "state"
    store.state.mkdir()
    updater.replaced_record(store, "original").write_text("null")
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: {"fingerprint": "previous"})
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    monkeypatch.setattr(operation, "_fleets", lambda *_args: {
        "example": SimpleNamespace(fleet=SimpleNamespace(name="example", manager="lead"))})

    def save_planned_checkpoint(_directory, label, *_args, **_kwargs):
        """The wait at a bot's own stop. As the real one, it comes back only once the bot's turn is over."""
        sessions.busy.discard(label)
        return {"original": True}
    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", save_planned_checkpoint)

    def stop(store, key, _adapter):
        stops.append((key, clock.now))
        current = store.load()
        current["consumers"][key]["stop"] = "done"
        store.save(current)
    monkeypatch.setattr(operation, "quiesce_consumer", stop)
    return SimpleNamespace(store=store, sessions=sessions, stops=stops, clock=clock, leads=leads, folder=tmp_path,
                           quiesce=lambda: operation.quiesce_operation(store, sessions))


def _marked(scene):
    return [bot for bot in ("lead", "worker") if marker_path(scene.folder / bot).exists()]


def test_no_bot_stops_before_one_look_finds_every_bot_idle(scene):
    """The worker is at work for a minute. The lead takes up work meanwhile, and has it for another two."""
    scene.sessions.busy.add("worker")

    def lead_takes_over():
        scene.sessions.busy = {"lead"}
    waits = []

    def note():
        waits.append(scene.store.load()["runner_progress"]["wait"])
    scene.clock.then = {30: note, 60: lead_takes_over, 90: note, 180: lambda: scene.sessions.busy.clear()}
    scene.quiesce()
    assert {at for _, at in scene.stops} == {180} and len(scene.stops) == len(scene.store.record["consumers"])
    times = {key: scene.store.record["consumers"][key]["times"]["waited_s"] for key in ("a-worker", "bot")}
    assert times == {"a-worker": 60, "bot": 120}
    assert [(wait["reason"], wait["unit"], wait["limit_s"], wait["started"]["monotonic"]) for wait in waits] == [
        ("native_idle", "a-worker", 1800, 0), ("native_idle", "bot", 1800, 0)]
    assert "wait" not in scene.store.record["runner_progress"]
    assert scene.leads == [("example", "restart_near_original_1", NEAR)]


def test_a_watch_names_the_bot_that_the_update_waits_for(monkeypatch, clock):
    """The bot has not been asked for its checkpoint yet, unlike at the wait at its own stop."""
    record = _progress_record()
    bot = record["consumers"]["lead.service"]
    for row in record["consumers"].values():
        row.pop("stop", None)
    for key in ("checkpoint_state", "checkpoint_operation"):
        bot.pop(key)
    bot["intent"]["disposition"] = "running"
    record["scope"] = operation.consumer_scope([row["intent"] for row in record["consumers"].values()])
    store, sessions, frames, clock.now = Store(record), Sessions(), [], 10
    monkeypatch.setattr(operation, "_epoch", lambda: 90 + clock.now)
    monkeypatch.setattr(operation, "_fleets", lambda *_args: {})
    sessions.busy.add("lead")
    clock.then = {40: lambda: frames.append(_frame(store.load(), second=130)), 50: sessions.busy.clear}
    assert operation._wait_for_all(store, sessions)
    assert (frames[0]["state"], frames[0]["worker"], frames[0]["next"]) == ("waiting", "running", "wait")
    assert "Waiting 30s for studio/lead to finish its turn." in updater._progress_text(frames[0])


def test_the_time_of_the_stage_starts_when_the_wait_for_every_bot_is_over(monkeypatch, clock):
    """The wait is longer than a stage may take for one unit. A watch must not call it overdue, nor what follows it."""
    record, sessions, frames = _progress_record(), Sessions(), []
    bot = record["consumers"]["lead.service"]
    for row in record["consumers"].values():
        row.pop("stop", None)
    for key in ("checkpoint_state", "checkpoint_operation"):
        bot.pop(key)
    bot["intent"]["disposition"] = "running"
    record["scope"] = operation.consumer_scope([row["intent"] for row in record["consumers"].values()])
    store, clock.now = Store(record), 10
    monkeypatch.setattr(operation, "_epoch", lambda: 90 + clock.now)
    monkeypatch.setattr(updater, "_point", lambda: {"at": 90 + clock.now, "monotonic": clock.now})
    monkeypatch.setattr(operation, "_fleets", lambda *_args: {})
    sessions.busy.add("lead")
    clock.then = {1500: lambda: frames.append(_frame(store.load(), second=1590)), 1600: sessions.busy.clear}
    assert operation._wait_for_all(store, sessions)
    frames.append(_frame(store.load(), second=1700))
    waiting, after = frames
    assert waiting["state"] == "waiting" and waiting["automatic"]
    assert waiting["stage_inactive_s"] > updater._STAGE_TIMEOUT and waiting["wait"]["limit_s"] == 1800
    assert after["state"] == "running" and after["automatic"] and not after["sustained"]
    assert after["stage_inactive_s"] == 10


@pytest.mark.parametrize("limit, begun, ended", [(60, False, False), (1, False, True), (60, True, True)],
                         ids=["within-its-limit", "hangs-past-its-limit", "a-bots-own-wait"])
def test_a_stage_is_not_ended_while_it_waits_for_every_bot(monkeypatch, limit, begun, ended):
    """Past the wait's own limit the stage has its usual time, and is then ended."""
    record = _progress_record()
    for row in record["consumers"].values():
        row.pop("stop", None)
    if begun:
        record["consumers"]["sample.timer"]["stop"] = "done"
    record["runner_progress"]["wait"].update(started={"at": 115, "monotonic": time.monotonic()}, limit_s=limit)
    monkeypatch.setattr(updater, "_STAGE_POLL", 0.05)
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 0.5)
    command = [sys.executable, "-c", f"import time; time.sleep({30 if ended else 2})"]
    if ended:
        with pytest.raises(subprocess.TimeoutExpired):
            updater._run_stage(Store(record), "quiesce", command)
        assert time.monotonic() - record["runner_progress"]["wait"]["started"]["monotonic"] >= (0 if begun else limit)
    else:
        assert updater._run_stage(Store(record), "quiesce", command).returncode == 0


def test_a_lead_reads_a_projects_change_by_its_name(scene):
    scene.store.record["mission_edit"] = {"kind": "projects", "fleet": "example"}
    scene.sessions.busy.add("worker")
    scene.clock.then = {10: scene.sessions.busy.clear}
    scene.quiesce()
    assert [words for _, _, words in scene.leads] == [
        "A projects change is about to restart your team. Finish the step you are in, commit, start nothing new, and "
        "tell your busy bots."]


def test_with_nobody_at_work_nothing_waits_and_no_lead_hears_of_it(scene):
    scene.sessions.gone.add("worker")  # a bot without a session has no turn to end
    scene.quiesce()
    assert {at for _, at in scene.stops} == {0} and scene.leads == []
    assert "waited_s" not in scene.store.record["consumers"]["bot"]["times"]


UNREAD = ("example/worker could not be looked at: NativeSessionError: native process/session observation is "
          "unavailable. Nothing was stopped.")


@pytest.mark.parametrize("sure", [True, False])
def test_a_bot_that_cannot_be_looked_at_refuses_before_the_first_stop(scene, monkeypatch, sure):
    """And the update closes itself only when it is sure that no bot went down, which only this update brings back."""
    scene.sessions.unreadable.add("worker")
    if not sure:
        monkeypatch.setattr(operation, "bots_that_went_down", Mock(side_effect=OSError("too many open files")))
    with pytest.raises(UpdateError) as caught:
        scene.quiesce()
    assert str(caught.value) == f"{UNREAD} {f'{HELP} {AGAIN}' if sure else f'Look at its pane. {GO_ON}'}"
    assert updater._ran_out(scene.store.record) is sure
    assert (scene.stops, _marked(scene), scene.leads) == ([], [], [])


@pytest.mark.parametrize("comes_back", [True, False])
def test_a_look_that_fails_during_the_wait_does_not_end_it(scene, comes_back):
    """A slow computer fails one look among hundreds. Only the last one has to be sure."""
    scene.sessions.busy.add("worker")

    def back():
        scene.sessions.unreadable.clear()
        scene.sessions.busy.clear()
    scene.clock.then = {30: lambda: scene.sessions.unreadable.add("worker"), **({60: back} if comes_back else {})}
    if comes_back:
        scene.quiesce()
        assert {at for _, at in scene.stops} == {60}
        return
    with pytest.raises(UpdateError, match=f"^{UNREAD}"):
        scene.quiesce()
    assert scene.clock.now == 1800 and scene.stops == [] and [words for _, _, words in scene.leads] == [NEAR, OFF]


@pytest.mark.parametrize("begun", [False, True])
def test_the_leads_hear_of_an_update_that_ends_after_the_wait_and_before_the_first_stop(scene, monkeypatch, begun):
    scene.sessions.busy.add("worker")
    scene.clock.then = {30: scene.sessions.busy.clear}

    def refused(store, key, _adapter):
        if begun:
            current = store.load()
            current["consumers"][key]["stop"] = "pending"
            store.save(current)
        raise UpdateError("native state drifted before stop")
    monkeypatch.setattr(operation, "quiesce_consumer", refused)
    with pytest.raises(UpdateError, match="drifted before stop"):
        scene.quiesce()
    assert [words for _, _, words in scene.leads] == ([NEAR] if begun else [NEAR, OFF])


def test_everybody_at_work_at_the_end_is_named(scene):
    scene.sessions.busy.add("worker")
    scene.clock.then = {30: lambda: scene.sessions.busy.add("lead")}
    with pytest.raises(UpdateError, match="^example/worker and example/lead were still at work after 30 minutes[.]"):
        scene.quiesce()


@pytest.mark.parametrize("scope", ["mission_edit", "addition_scope"])
def test_a_change_whose_wait_ran_out_may_close_and_an_addition_may_not(scene, scope):
    scene.store.record[scope] = {"kind": "projects", "fleet": "example"}
    scene.sessions.busy.add("worker")
    way = (f"Nothing was stopped or changed. {HELP} {ASK_AGAIN}" if scope == "mission_edit"
           else f"Nothing was stopped. Look at its pane. {GO_ON}")
    with pytest.raises(UpdateError, match=way):
        scene.quiesce()
    assert not updater._ran_out(scene.store.record) and scene.stops == []  # its job has not ended yet
    scene.store.record["job_outcome"] = {"result": "unfinished"}
    assert updater._ran_out(scene.store.record) is (scope == "mission_edit")


def test_a_wait_that_ran_out_stops_nobody_and_a_later_try_tells_the_leads_again(scene):
    scene.sessions.busy.add("worker")
    said = f"example/worker was still at work after 30 minutes. Nothing was stopped. {HELP} {AGAIN}"
    with pytest.raises(UpdateError) as caught:
        scene.quiesce()
    assert str(caught.value) == said and scene.clock.now == 1800
    record = scene.store.record
    assert (scene.stops, _marked(scene)) == ([], []) and updater.untouched_update(record)
    assert record["consumers"]["a-worker"]["times"] == {"waited_s": 1800}
    assert "times" not in record["consumers"]["bot"]
    assert [words for _, _, words in scene.leads] == [NEAR, OFF]
    # The same update again, as after `continue`: the wait of both tries counts.
    scene.store.record["job_dispatch"]["attempt"] = 2
    updater._begin_progress(scene.store.record, entering=False)
    assert "waited_out" not in scene.store.record
    scene.clock.then = {1860: scene.sessions.busy.clear}
    scene.quiesce()
    assert {at for _, at in scene.stops} == {1860} and _marked(scene) == ["lead", "worker"]
    assert scene.store.record["consumers"]["a-worker"]["times"]["waited_s"] == 1860
    # Of the same words under the same name, a lead's session gets only the first within some hours.
    assert [(event, words) for _, event, words in scene.leads] == [
        ("restart_near_original_1", NEAR), ("restart_off_original_1", OFF), ("restart_near_original_2", NEAR)]


def test_a_failed_notice_does_not_hide_why_the_update_stopped(scene, monkeypatch, capsys):
    scene.sessions.busy.add("worker")

    tell = operation._tell_leads

    def full(store, adapter, *, off=False):
        if off:
            raise OSError("no space left on device")
        tell(store, adapter)
    monkeypatch.setattr(operation, "_tell_leads", full)
    with pytest.raises(UpdateError, match="was still at work after 30 minutes"):
        scene.quiesce()
    assert "the leads were not told that no restart comes: OSError" in capsys.readouterr().err


def test_an_update_that_has_stopped_something_waits_for_each_bot_only_at_its_own_stop(scene):
    """It has to go on: whatever is down comes back only with it. Each bot is looked at once, when its turn comes."""
    scene.store.record["consumers"]["timer"]["stop"] = "done"
    scene.sessions.busy.add("worker")
    scene.quiesce()
    assert scene.sessions.looks == ["lead", "worker"] and scene.leads == []
    assert {key for key, _ in scene.stops} == set(scene.store.record["consumers"]) - {"timer"}


@pytest.mark.parametrize("busy, down, words", [
    ("a/one", "", "a/one was still at work after 30 minutes. Nothing was stopped. Look at its pane."),
    ("a/one a/two", "",
     "a/one and a/two were still at work after 30 minutes. Nothing was stopped. Look at their panes."),
    ("a/one a/two b/one", "",
     "a/one, a/two and b/one were still at work after 30 minutes. Nothing was stopped. Look at their panes."),
    ("a/one a/two b/one b/two c/one", "", "a/one, a/two, b/one and 2 more were still at work after 30 minutes. Nothing "
                                          "was stopped. Look at their panes."),
    ("a/one", "ada", "a/one was still at work after 30 minutes. Nothing was stopped. Look at its pane. ada went down "
                     "since, and only this update starts it again."),
    ("a/one", "one two ada bo cy", "a/one was still at work after 30 minutes. Nothing was stopped. one, two, ada and 2 "
                                   "more went down since, and only this update starts them again."),
], ids=["one", "two", "three", "five", "one-down", "itself-down"])
def test_the_words_name_who_was_at_work_and_the_way_on(busy, down, words):
    out = {"busy": busy.split(), "limit_s": 1800, "down": down.split(), "can_close": False}
    assert updater.waited_words({"waited_out": out}) == f"{words} {GO_ON}"
    assert updater.waited_words({}) is None and updater.waited_words(None) is None


# Whole updates.

ENGINEER = "com.claudlobby.web-app.engineer"
RAN_OUT = "web-app/engineer was still at work after 30 minutes. Nothing was stopped"


@pytest.fixture
def computer(tmp_path, monkeypatch, clock, leads):
    """A computer whose first team runs, and whose sessions answer the look."""
    return _answering(_in_use(tmp_path, monkeypatch), monkeypatch, clock, leads)


def _answering(case, monkeypatch, clock, leads, fleet="web-app", lead="lead"):
    """The sessions of this computer's team answer the look. It has no tmux, so after the look every session reads as
    gone and no stop waits for a checkpoint; at the look a bot is up when its unit is."""
    case.busy, case.told, case.events, case.clock, case.leads = {ENGINEER}, [], [], clock, leads
    case.unreadable, case.gone = set(), set()
    answer, retained, went_down = case.native.call, updater._retained_job, operation.bots_that_went_down
    # Planning an addition can take seconds. Read the wall clock at the check,
    # alongside the predecessor's monotonic time, then separate consecutive events.
    seconds = count()

    # Use the real snapshot reader over the test unit table. The shell door no longer takes snapshots.
    monkeypatch.setattr(type(case.native), "activation_snapshot", Adapter.activation_snapshot)

    def call(function, *args, timeout=30):
        assert function != "svc_activation_snapshot"
        return answer(function, *args, timeout=timeout)

    def observe(bot_dir, label, tmpdir, **kwargs):
        unit = label + ".service"
        if not case.native.states[unit].endswith(" active") or label in case.unreadable or unit in case.gone:
            return None
        return SessionPane(2, 3, label not in case.busy)

    def job(store):
        jobs, *rest = retained(store)
        jobs.verify_update_job_runner = lambda *_args, **_kwargs: {"native_member": True}
        return jobs, *rest

    def gone(_row, key, native):
        return key in case.gone or not native.states[key].endswith(" active")

    def down(record, adapter):
        with monkeypatch.context() as patch:
            patch.setattr(update_services, "session_gone", gone)
            return went_down(record, adapter)
    monkeypatch.setattr(case.native, "call", call)
    monkeypatch.setattr(case.native, "native_session", observe, raising=False)
    monkeypatch.setattr(updater, "_retained_job", job)
    monkeypatch.setattr(operation, "session_gone", gone, raising=False)
    monkeypatch.setattr(operation, "bots_that_went_down", down)
    monkeypatch.setattr(operation, "_fleets", lambda *_args: {
        fleet: SimpleNamespace(fleet=SimpleNamespace(name=fleet, manager=lead))})
    monkeypatch.setattr(updater, "_epoch", lambda: int(time.time()) + next(seconds))
    monkeypatch.setattr(updater, "_send_notice", lambda _store, _door, text:
                        case.told.append(text) or ("carrier_accepted", "1"))
    monkeypatch.setattr(updater, "_record_event", lambda event, _store, _record, reason:
                        case.events.append((event, reason)))
    return case


def _files(case):
    """Everything that the bots and the service manager read, by its bytes."""
    folders = [case.root / "local", case.root / "runtime", case.native.directory]
    return {path: path.read_bytes() for folder in folders for path in sorted(folder.rglob("*"))
            if path.is_file() and not path.is_symlink()}


def _changes(case):
    """What this computer's service manager was asked to change."""
    return [name for name, _ in case.native.calls
            if name.startswith("svc_activation_") and name not in ("svc_activation_snapshot", "svc_activation_quiet")]


def _run(case):
    """The job as the service manager starts it; returns what stopped it, or None."""
    try:
        updater._run_native_update(case.installation)
    except UpdateError as exc:
        return str(exc)


def test_first_upgrade_timeout_closes_the_request_and_leaves_the_unit_idle(tmp_path, monkeypatch, clock, leads):
    from tests.test_update_addition import _boots_again, _computer
    from tests.test_update_operation import _reads_the_levels, _recorded_source

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _answering(case, monkeypatch, clock, leads)
    _recorded_source(case, tmp_path)
    before = read_update(case.installation)
    target = case.add_target()
    updater.apply_or_continue(case.installation, target=target, update_intent="software")
    first = read_update(case.installation)
    monkeypatch.setattr(updater, "_FIRST_UPGRADE_PREDECESSOR", first["before"])
    restored = updater._run_native_update(case.installation)
    assert restored["request_id"] == before["request_id"] and updater.healthy_done(restored)
    assert case.told and updater._read_closed(case.root / "state", first["request_id"])["by_itself"]
    assert case.installation.preflight() == first["before"]
    case.busy.clear()
    with UpdateStore(case.installation) as store:
        updater._require_previous_worker(store, store.load())
    updater.apply_or_continue(case.installation, target=target, update_intent="software")
    assert read_update(case.installation)["request_id"] != first["request_id"]


def test_losing_setup_during_the_wait_leaves_timers_and_sessions_up(computer):
    from pathlib import Path

    case, before = computer, read_update(computer.installation)
    updater.apply_or_continue(case.installation, target=case.add_target())
    record = read_update(case.installation)
    states, asked = dict(case.native.states), len(_changes(case))

    def lose_setup():
        (Path.home() / "account/.claude.json").write_text("{}")
        case.busy.clear()

    case.clock.then = {60: lose_setup}
    _run(case)
    assert case.native.states == states and len(_changes(case)) == asked
    assert all(not marker_path(bot).exists() for bot in operation._restarting(record))
    assert read_update(case.installation)["request_id"] == before["request_id"]
    _check_maintenance(case.installation, native=True)
    alert, = case.told
    closed = updater._closed_words(updater._read_closed(case.root / "state", record["request_id"]))
    for message in (alert, closed):
        assert "Claude setup" in message and "Open claude" in message
        assert "bot stop" not in message and "pane" not in message


@pytest.mark.parametrize("route", ["settings", "continue", "software", "override"])
def test_follower_reports_lost_setup_even_if_the_alert_failed(tmp_path, monkeypatch, capsys, clock, leads, route):
    from pathlib import Path
    import yaml
    from tests.test_update_addition import _boots_again, _computer
    from tests.test_update_operation import _reads_the_levels, _recorded_source
    from tests.test_update_promotion import _settings_command

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _answering(case, monkeypatch, clock, leads)
    later, _ = _recorded_source(case, tmp_path)
    manifest = case.root / "local/web-app/fleet.yaml"
    pending = yaml.safe_load(manifest.read_text())
    pending["fleet"]["bots"]["engineer"]["model"] = "haiku"
    manifest.write_text(yaml.safe_dump(pending))
    before = read_update(case.installation)
    follow = updater._follow_progress

    def lose_setup():
        if route == "override":
            (manifest.parent / ".env").write_text("export HOME=private-example\n")
        else:
            (Path.home() / "account/.claude.json").write_text("{}")
        case.busy.clear()

    def finish(*args, **kwargs):
        if route == "continue":
            def interrupted(*_):
                raise OSError("cut after the closing receipt")

            with monkeypatch.context() as cut:
                cut.setattr(updater, "_put_back_replaced", interrupted)
                _run(case)
            raise KeyboardInterrupt
        _run(case)
        return follow(*args, **kwargs)

    case.clock.then = {60: lose_setup}
    monkeypatch.setattr(updater, "_send_notice", lambda _store, _door, text:
                        case.told.append(text) or ("failed", "unavailable"))
    monkeypatch.setattr(updater, "_follow_progress", finish)
    if route in {"software", "override"}:
        assert updater._fetch_prepared_target(case.installation, later) == later
        monkeypatch.setattr(updater, "_fetch_prepared_target", lambda *a, **k: later)
        code, result = _settings_command(case, monkeypatch, capsys, "update")
        assert result["next"] == "retry_after_resolution", result
    else:
        code, review = _settings_command(case, monkeypatch, capsys, "config", "apply")
        assert code == 6 and review["outcome"] == "review_needed"
        command = ("host", "update", "continue", "--expected-request", review["request_id"])
        code, result = _settings_command(case, monkeypatch, capsys, *command, "--approve", review["review"])
        if route == "continue":
            assert code == 130 and result["outcome"] == "interrupted"
            assert updater._read_closed(case.root / "state", review["request_id"])
            code, result = _settings_command(case, monkeypatch, capsys, *command)
        assert result["request_id"] == review["request_id"] and result["next"] == "review"
    assert code == 6 and result["outcome"] == "refused" and result["reason"] == "claude_startup"
    reason = "HOME" if route == "override" else "Claude setup"
    assert len(case.told) == 1 and reason in case.told[0] and "private-example" not in case.told[0]
    assert read_update(case.installation)["request_id"] == before["request_id"]
    assert yaml.safe_load(manifest.read_text()) == pending


def test_an_update_whose_wait_ran_out_has_changed_nothing_at_all(computer):
    """No stop, no timer, no mark on a bot, and no record that holds the timed jobs or the next update back."""
    case, before = computer, read_update(computer.installation)
    later, states = case.add_target(), dict(case.native.states)
    source = case.installation.preflight()  # the library's files, which the bots' composed texts name
    updater.apply_or_continue(case.installation, target=later)
    record, files, asked = read_update(case.installation), _files(case), len(_changes(case))
    stood, bots = record["request_id"], operation._restarting(record)
    with pytest.raises(FencedError):  # until this one has ended, no timer fires and no bot starts
        _check_maintenance(case.installation, native=True)
    said = _run(case)
    assert said == f"{RAN_OUT}. {HELP} {AGAIN}"
    assert case.native.states == states and len(_changes(case)) == asked and _files(case) == files
    assert case.installation.preflight() == source != later
    assert len(bots) == 3 and not any(marker_path(bot).exists() for bot in bots)
    # The update before this one stands again, so timers fire, bots start, and nothing waits to be continued.
    record = read_update(case.installation)
    assert (record["request_id"], record["phase"]) == (before["request_id"], "done")
    assert _check_maintenance(case.installation, native=True)["phase"] == "done"
    assert updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending"
    # Everybody hears of it: the leads, the person's phone, the Plane, and whoever asks later.
    assert case.leads == [("web-app", f"restart_near_{stood.replace('-', '_')}_1", NEAR),
                          ("web-app", f"restart_off_{stood.replace('-', '_')}_1", OFF)]
    assert len(case.told) == 1 and case.told[0].endswith(f"phase quiesce): {said}")
    assert [event for event, _ in case.events] == ["host_update_stopped"] and RAN_OUT in case.events[0][1]
    view = updater._status(case.installation, "status")
    closed = f"{RAN_OUT}, and the update was closed. {HELP} Run host update apply to start again."
    assert view["closed"]["message"].startswith("A later update was closed at ")
    assert view["closed"]["message"].endswith(": " + closed) and "stopped" not in view
    with pytest.raises(UpdateError, match=f"^Update {stood} was closed at .*: ") as caught:
        updater.apply_or_continue(case.installation, expected_request_id=stood)
    assert str(caught.value).endswith(closed)
    # And the next one runs to its end.
    case.busy.clear()
    updater.apply_or_continue(case.installation, target=later)
    assert _run(case) is None
    done = read_update(case.installation)
    assert (done["phase"], done["target"], done["health_errors"]) == ("done", later, {}) and done["request_id"] != stood
    assert "closed" not in updater._status(case.installation, "status") and len(case.told) == 1
    del done["job_outcome"]  # as while its job still cleans up
    assert updater._closed_since(UpdateStore(case.installation), done) is None


@pytest.mark.parametrize("way", ["apply", "continue"])
def test_an_update_whose_job_was_cut_off_before_it_closed_it_is_closed_by_the_next_entry(computer, monkeypatch, way):
    """The computer went down while the notice was on its way, say."""
    case, before = computer, read_update(computer.installation)
    later = case.add_target()
    updater.apply_or_continue(case.installation, target=later)
    stood = read_update(case.installation)["request_id"]
    with monkeypatch.context() as cut:
        cut.setattr(updater, "_close_waited_out", lambda _store: None)
        _run(case)
    assert read_update(case.installation)["request_id"] == stood
    stopped = updater._status(case.installation, "status")["stopped"]
    assert RAN_OUT in stopped["message"] and stopped["next"] == "claudlobby host update apply"
    if way == "continue":
        answer = updater.apply_or_continue(case.installation)
        assert answer["dispatch"] == "closed" and RAN_OUT in answer["message"]
        assert read_update(case.installation)["request_id"] == before["request_id"]
    else:
        newest = case.add_target("Newer source")
        updater.apply_or_continue(case.installation, target=newest)
        assert read_update(case.installation)["target"] == newest != later
    assert RAN_OUT in updater._read_closed(case.root / "state", stood)["reason"]


@pytest.mark.parametrize("way", ["continue", "apply"])
def test_an_update_that_was_cut_off_with_the_computer_lets_the_bots_start(computer, monkeypatch, way):
    """They went down with it, and none starts while the update stands. It can't finish either, as their units are down.
    So it is closed, and nothing is prepared before they are up, because a new update takes a bot that is down as
    stopped."""
    case, before = computer, read_update(computer.installation)
    first, later = case.add_target("Newer source"), case.add_target()
    updater.apply_or_continue(case.installation, target=first)
    stood, up = read_update(case.installation)["request_id"], dict(case.native.states)
    with monkeypatch.context() as cut:
        cut.setattr(updater, "_close_waited_out", lambda _store: None)
        _run(case)
    case.busy.clear()
    bots = {str(key) for key in operation._restarting_units(read_update(case.installation))}
    case.native.states.update({key: up[key].replace(" active", " activating") for key in bots})  # tried every 5 s
    with pytest.raises(FencedError):
        _check_maintenance(case.installation, native=True)
    said = (f"{RAN_OUT}, and the update was closed. engineer, lead and reviewer went down since and can start again. "
            f"Run host update apply once they are up. If one {DOWN}")
    if way == "continue":
        answer = updater.apply_or_continue(case.installation)
        assert (answer["dispatch"], answer["message"]) == ("closed", said)
    else:
        with pytest.raises(UpdateError) as caught:
            updater.apply_or_continue(case.installation, target=later)
        assert str(caught.value) == said
    _check_maintenance(case.installation, native=True)
    assert read_update(case.installation)["request_id"] == before["request_id"]
    assert said in updater._status(case.installation, "status")["closed"]["message"]
    case.native.states.update({key: up[key] for key in bots})
    updater.apply_or_continue(case.installation, target=later)
    prepared = read_update(case.installation)
    assert prepared["request_id"] != stood and set(map(str, operation._restarting_units(prepared))) == bots
    assert len(bots) == 3


@pytest.mark.parametrize("kind", ["update", "bot"])
def test_a_bot_that_cannot_be_looked_at_leaves_no_ordinary_update_open(computer, kind):
    """It touched nothing, so it must not hold the timed jobs back. The alert says one thing, and what to do."""
    case, before = computer, read_update(computer.installation)
    if kind == "update":
        updater.apply_or_continue(case.installation, target=case.add_target())
    else:
        _add(case, kind)
    stood, states = read_update(case.installation)["request_id"], dict(case.native.states)
    case.busy.clear()
    case.unreadable.add(ENGINEER)
    said = _run(case)
    way = f"{HELP} {AGAIN}" if kind == "update" else f"Look at its pane. {GO_ON}"
    assert said == ("web-app/engineer could not be looked at: NativeSessionError: native process/session observation "
                    f"is unavailable. Nothing was stopped. {way}")
    assert case.told[0].endswith(f"phase quiesce): {said}") and "stays down" not in case.told[0]
    assert case.native.states == states and case.leads == []
    stands = before["request_id"] if kind == "update" else stood
    assert read_update(case.installation)["request_id"] == stands


def test_a_watch_of_an_update_that_closed_itself_says_why(computer, capsys):
    case = computer
    updater.apply_or_continue(case.installation, target=case.add_target())
    stood = read_update(case.installation)["request_id"]
    _run(case)
    capsys.readouterr()
    updater._follow_progress(case.installation, SimpleNamespace(expected_request=stood, watch=True, json=False))
    said = " ".join(capsys.readouterr().out.split())
    assert f"{RAN_OUT}, and the update was closed. {HELP} Run host update apply to start again." in said


@pytest.mark.parametrize("kind", ["team", "bot"])
def test_an_addition_whose_wait_ran_out_stays_open_for_continue(computer, kind):
    """A person approved it, so it doesn't go away by itself."""
    case = computer
    _add(case, kind)
    stood, states = read_update(case.installation)["request_id"], dict(case.native.states)
    said = f"{RAN_OUT}. Look at its pane. {GO_ON}"
    assert _run(case) == said and case.native.states == states
    assert read_update(case.installation)["request_id"] == stood and case.told[0].endswith(said)
    stopped = updater._status(case.installation, "status")["stopped"]
    assert said in stopped["message"] and stopped["next"] == "claudlobby host update continue"
    case.busy.clear()
    updater.apply_or_continue(case.installation)
    assert _run(case) is None
    assert read_update(case.installation)["phase"] == "done" and len(_bots(case)) == BOTS[kind]


def test_a_bot_whose_session_goes_during_the_wait_keeps_the_update_open(computer):
    """Its unit still reads active. This update starts it again, and a new one would take it as stopped."""
    case, unit = computer, "com.claudlobby.web-app.reviewer.service"
    updater.apply_or_continue(case.installation, target=case.add_target())
    stood, up = read_update(case.installation)["request_id"], case.native.states[unit]
    case.clock.then = {60: lambda: case.gone.add(unit)}
    said = f"{RAN_OUT}. Look at its pane. reviewer went down since, and only this update starts it again. {GO_ON}"
    assert _run(case) == said and read_update(case.installation)["request_id"] == stood
    with pytest.raises(UpdateError) as caught:
        updater.apply_or_continue(case.installation, target=case.add_target("Newer source"))
    assert str(caught.value) == said
    case.busy.clear()
    updater.apply_or_continue(case.installation)
    assert _run(case) is None
    done = read_update(case.installation)
    assert (done["request_id"], done["phase"], done["health_errors"]) == (stood, "done", {})
    assert case.native.states[unit] == up


@pytest.mark.parametrize("session_gone", [False, True], ids=["one", "and-another-ones-session"])
def test_a_bot_whose_unit_goes_down_during_the_wait_lets_the_update_close(computer, session_gone):
    """No update can stop it as it was, and it can't start while this one stands. A bot whose session alone is gone is
    then no reason to stay: the watchdog starts it again, which no update holds back any more."""
    case, before = computer, read_update(computer.installation)
    unit, other = (f"com.claudlobby.web-app.{bot}.service" for bot in ("reviewer", "lead"))
    updater.apply_or_continue(case.installation, target=case.add_target())
    down = case.native.states[unit].replace(" active", " failed")

    def goes():
        case.native.states[unit] = down
        case.gone.update({other} if session_gone else ())
    case.clock.then = {60: goes}
    said = _run(case)
    who, up, one = ("lead and reviewer", "they are", "one") if session_gone else ("reviewer", "it is", "it")
    assert said == (f"{RAN_OUT}. {HELP} {who} went down since and can start again. Run claudlobby host update apply "
                    f"once {up} up. If {one} {DOWN}")
    assert case.told[0].endswith(f"phase quiesce): {said}")
    assert read_update(case.installation)["request_id"] == before["request_id"]
    _check_maintenance(case.installation, native=True)  # nothing keeps either of them from starting


def test_a_file_changed_during_the_wait_is_found_before_the_first_stop(computer):
    case, path = computer, computer.root / "local/web-app/fleet.yaml"
    updater.apply_or_continue(case.installation, target=case.add_target())
    states = dict(case.native.states)

    def changed():
        path.write_bytes(path.read_bytes() + b"# a note\n")
        case.busy.clear()
    case.clock.then = {60: changed}
    assert "local/web-app/fleet.yaml changed after this update started. No bot was stopped." in (_run(case) or "")
    assert case.native.states == states and [words for _, _, words in case.leads] == [NEAR, OFF]


# A mission or project change that stopped nobody.

MISSION = "Keep the shop open."


@pytest.fixture(params=["mission", "projects"])
def change(request, tmp_path, monkeypatch, clock, leads, scratch_plane_env):
    """A computer whose team runs, with one change to ask for: of its mission, or of its projects."""
    if request.param == "mission":
        case = _answering(_in_use(tmp_path, monkeypatch), monkeypatch, clock, leads)
        package, fleet, who = case.package(updater._head(case.installation)), "web-app", "engineer"
    else:
        case, _, package = _project_team(tmp_path, monkeypatch, scratch_plane_env)
        _answering(case, monkeypatch, clock, leads, "sample", "sample-manager")
        fleet, who = "sample", "sample-worker"
        case.busy = {unit.removesuffix(".service") for unit in case.native.states if unit.endswith(f"{who}.service")}
    assert len(case.busy) == 1

    def ask():
        """Preview and approve it: what a person sees of it at once."""
        if request.param == "mission":
            shown = mission_edit.preview_mission(package, fleet, MISSION, target="team")
            return mission_edit.recompose_mission(package, fleet, MISSION, shown["request_id"], shown["review"],
                                                  target="team")
        shown = projects_edit.preview_projects(package, fleet, "add", "second-project",
                                               origin={"local": _origin("second-project")}, authority=LABEL)
        return projects_edit.apply_projects(package, fleet, shown["change"], shown["request_id"], shown["review"],
                                            authorize=lambda: LABEL)

    def stands(request_id):
        read = mission_edit.mission_status if request.param == "mission" else projects_edit.projects_status
        return read(package, fleet, request_id)
    case.ask, case.stands, case.who = ask, stands, f"{fleet}/{who}"
    case.team_file = case.root / f"local/{fleet}/fleet.yaml"
    case.wanted = MISSION if request.param == "mission" else "second-project"
    return case


def _is_refused(case, request_id):
    """The change stands on record as refused, and holds nothing back."""
    record = read_update(case.installation)
    assert (record["request_id"], record["phase"], record["mission_refused"]) == (request_id, "done", True)
    assert record["config_committed"] is False and record["stage_error"]["stage"] in ("quiesce", "prepare")
    assert updater.settled_update(record) and case.wanted not in case.team_file.read_text()
    assert _check_maintenance(case.installation, native=True)["phase"] == "done"
    assert case.stands(request_id)["phase"] == "refused"
    assert not (case.root / "state/update-work/render").exists()
    return True


def _goes_through(case):
    """The same change again, with nobody at work."""
    case.busy.clear()
    asked = case.ask()["request_id"]
    assert _run(case) is None
    done = case.stands(asked)
    assert (done["phase"], done["config_committed"], done["health_errors"]) == ("done", True, 0)
    return case.wanted in case.team_file.read_text()


@pytest.mark.parametrize("failure", ["timeout", "publication", "switch"])
def test_a_refused_reviewed_change_keeps_enrollment(change, monkeypatch, failure):
    from tests.test_update_operation import _reads_the_levels
    from tests.test_update_promotion import _review

    # The projects fixture publishes with only host and root levels. Keep the real
    # comparison on those same inputs by dropping its unused sample switch.
    if change.wanted == "second-project":
        sample = change.team_file.with_name(".env")
        assert sample.read_text() == "export PLANE_EMIT_DISABLED=1\n"
        sample.unlink()
    _reads_the_levels(monkeypatch)
    directory = change.root / "state/canary-promotion"
    directory.mkdir(mode=0o700)
    with pytest.raises(UpdateError, match="canary approval"):
        change.ask()
    held = read_update(change.installation)
    _review(directory, held)
    if failure == "switch":
        level = change.team_file.with_name(".env")
        assert not level.exists()
        level.write_text("export SESSION_EXPORT_ENABLED=1\n")
        with pytest.raises(updater.MissionConflict):
            updater.apply_or_continue(change.installation, expected_request_id=held["request_id"])
        level.unlink()
        assert held["request_id"] not in change.dispatches
    elif failure == "publication":
        def full(*args, **kwargs):
            raise UpdateError("the disk is full")

        with monkeypatch.context() as patch:
            patch.setattr(operation, "prepare_publication", full)
            with pytest.raises(UpdateError, match="disk is full"):
                updater.apply_or_continue(change.installation, expected_request_id=held["request_id"])
        assert held["request_id"] not in change.dispatches
    else:
        updater.apply_or_continue(change.installation, expected_request_id=held["request_id"])
    directory.rename(directory.with_name("aside"))
    if failure == "timeout":
        _run(change)
    assert _is_refused(change, held["request_id"])
    with pytest.raises(UpdateError, match="canary approval"):
        change.ask()


def test_a_change_whose_wait_ran_out_is_refused_and_the_next_one_may_follow(change):
    case, states = change, dict(change.native.states)
    first = case.ask()["request_id"]
    asked, files = len(_changes(case)), _files(case)
    said = _run(case)
    held = f"{case.who} was still at work after 30 minutes. Nothing was stopped or changed. {HELP}"
    assert said == f"{held} {ASK_AGAIN}"
    assert case.native.states == states and len(_changes(case)) == asked and _files(case) == files
    assert _is_refused(case, first)
    assert [event.split("_")[1] for _, event, _ in case.leads] == ["near", "off"]
    assert case.leads[1][2].endswith(OFF.removeprefix("The update"))
    # Once on the person's phone, and for whoever asks later.
    assert len(case.told) == 1 and case.told[0].endswith(f"phase quiesce): {said}")
    closed = updater._status(case.installation, "status")["closed"]["message"]
    assert closed.startswith("The last change was refused at ") and closed.endswith(f": {said}")
    answer = updater.apply_or_continue(case.installation)
    assert (answer["dispatch"], answer["message"]) == ("nothing_pending", closed)
    assert _goes_through(case)
    assert case.stands(first)["phase"] == "refused"  # its receipt stays
    assert "closed" not in updater._status(case.installation, "status")


@pytest.mark.parametrize("stay", [True, False])
def test_a_watch_of_a_refused_change_says_why(change, capsys, stay):
    asked = change.ask()["request_id"]
    _run(change)
    capsys.readouterr()
    code = updater._follow_progress(change.installation, SimpleNamespace(expected_request=asked, watch=True, json=False),
                                    stay=stay)
    said = " ".join(capsys.readouterr().out.split())
    assert code == 6 and "Nothing was stopped or changed." in said and ASK_AGAIN in said


def test_a_change_that_stopped_a_bot_stays_open_and_continue_goes_on_with_it(change, monkeypatch):
    """Whatever is down comes back only with it."""
    case, stop = change, operation._stop
    case.busy.clear()
    asked = case.ask()["request_id"]
    stopped = []

    def fails_at_the_second(store, key, adapter, **how):
        if stopped:
            raise UpdateError("the service manager did not answer")
        stopped.append(key)
        stop(store, key, adapter, **how)
    with monkeypatch.context() as patch:
        patch.setattr(operation, "_stop", fails_at_the_second)
        assert "did not answer" in _run(case)
    record = read_update(case.installation)
    assert (record["request_id"], record["phase"], record.get("mission_refused")) == (asked, "quiesce", None)
    assert updater.stops_begun(record) and "stays down" in case.told[0]
    assert updater._status(case.installation, "status")["stopped"]["next"] == "claudlobby host update continue"
    updater.apply_or_continue(case.installation)
    assert _run(case) is None
    assert case.stands(asked)["phase"] == "done" and case.wanted in case.team_file.read_text()


def test_a_change_stays_open_for_a_bot_that_only_it_can_start_again(change):
    case = change
    unit = next(unit for unit in case.native.states if unit.endswith(("reviewer.service", "sample-manager.service")))
    asked = case.ask()["request_id"]
    case.clock.then = {60: lambda: case.gone.add(unit)}
    assert _run(case).endswith(f"went down since, and only this update starts it again. {GO_ON}")
    assert read_update(case.installation)["request_id"] == asked and case.stands(asked)["phase"] == "quiesce"
    case.busy.clear()
    updater.apply_or_continue(case.installation)
    assert _run(case) is None and case.stands(asked)["phase"] == "done"


@pytest.mark.parametrize("ended", ["wait", "run"])
def test_a_change_stays_open_while_the_service_manager_cannot_tell_of_a_bot(change, monkeypatch, ended):
    """The record says that nobody was stopped. The service manager has to say so too, of every bot."""
    case, lock, answer, states = change, _index_lock(change), change.native.activation_snapshot, dict(change.native.states)
    unit = next(unit for unit in states if unit.endswith(("reviewer.service", "sample-manager.service")))
    asked = case.ask()["request_id"]

    def silent(file, target):
        if target == unit:
            raise SupervisorRefused("unknown")
        return answer(file, target)

    if ended == "run":
        lock.touch()
    with monkeypatch.context() as patch:
        patch.setattr(case.native, "activation_snapshot", silent)
        said = _run(case)
        lock.unlink(missing_ok=True)
    assert ended == "run" or said.endswith(GO_ON)
    assert read_update(case.installation)["request_id"] == asked and case.stands(asked)["phase"] == "quiesce"
    assert case.native.states == states and "refused" not in case.told[0]
    assert updater._status(case.installation, "status")["stopped"]["next"] == "claudlobby host update continue"
    case.busy.clear()
    updater.apply_or_continue(case.installation)
    assert _run(case) is None and case.stands(asked)["phase"] == "done"


@pytest.mark.parametrize("cut", ["before", "within"])
@pytest.mark.parametrize("way", ["continue", "apply"])
def test_a_change_whose_closing_was_cut_off_is_closed_by_the_next_command(change, monkeypatch, cut, way):
    case, later = change, change.add_target()
    asked = case.ask()["request_id"]

    def dies(*_args):
        raise OSError("cut")
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_close_waited_out" if cut == "before" else "_stand_refused",
                      (lambda _store: None) if cut == "before" else dies)
        _run(case)
    record = read_update(case.installation)
    assert (record["request_id"], record["phase"]) == (asked, "quiesce")
    stopped = updater._status(case.installation, "status")["stopped"]
    assert "Nothing was stopped or changed." in stopped["message"]
    assert stopped["next"] == "claudlobby host update continue"
    if way == "continue":
        answer = updater.apply_or_continue(case.installation)
        assert answer["dispatch"] == "nothing_pending" and answer["message"].endswith(ASK_AGAIN)
        assert _is_refused(case, asked) and _goes_through(case)
    else:
        case.busy.clear()
        updater.apply_or_continue(case.installation, target=later)
        assert _run(case) is None
        done = read_update(case.installation)
        assert (done["phase"], done["target"], done["health_errors"]) == ("done", later, {})
        assert case.stands(asked)["phase"] == "refused"


def test_an_ordinary_update_follows_a_refused_change(change):
    case, later = change, change.add_target()
    asked = case.ask()["request_id"]
    _run(case)
    assert _is_refused(case, asked)
    case.busy.clear()
    updater.apply_or_continue(case.installation, target=later)
    assert _run(case) is None
    done = read_update(case.installation)
    assert (done["phase"], done["target"], done["health_errors"]) == ("done", later, {})
    assert case.stands(asked)["phase"] == "refused" and case.wanted not in case.team_file.read_text()


def test_a_change_whose_files_changed_while_it_waited_is_refused(change):
    case = change
    asked = case.ask()["request_id"]

    def changed():
        case.team_file.write_bytes(case.team_file.read_bytes() + b"# a note\n")
        case.busy.clear()
    case.clock.then = {60: changed}
    said = _run(case)
    assert "fleet.yaml changed after you started this. No bot was stopped. Nothing was changed." in said
    assert said.endswith(ASK_AGAIN) and _is_refused(case, asked)


def _index_lock(case):
    return updater._index(case.installation, case.installation.source)[1]


def test_a_change_whose_job_failed_before_its_first_stop_is_refused(change):
    """Its reason names a way on that holds for an update. A refused change has its own."""
    case, lock = change, _index_lock(change)
    asked = case.ask()["request_id"]
    lock.touch()
    _run(case)
    lock.unlink()
    why, nothing = "no Git is at work: remove the file", "Nothing was stopped or changed."
    assert "Git's index is locked by " in case.told[0]  # a long reason is cut there
    assert "stays down" not in case.told[0] and "host update continue" not in case.told[0]
    assert case.told[0].endswith(f"{nothing} To go on, read claudlobby host update status.")
    closed = updater._status(case.installation, "status")["closed"]["message"]
    assert why in closed and closed.endswith(f"{nothing} {ASK_AGAIN}") and "host update continue" not in closed
    assert _is_refused(case, asked) and _goes_through(case)


@pytest.mark.parametrize("way", ["continue", "apply"])
def test_a_change_that_ended_with_the_computer_names_the_bots_that_went_down(change, monkeypatch, way):
    """Whatever ended its run, the bots are looked at before it is closed: they went down with the computer, and an
    update that is prepared before they are up takes them as stopped."""
    case, lock, up = change, _index_lock(change), dict(change.native.states)
    later, asked = case.add_target(), case.ask()["request_id"]
    lock.touch()
    with monkeypatch.context() as cut:
        cut.setattr(updater, "_close_waited_out", lambda _store: None)
        _run(case)
    lock.unlink()
    bots = {str(key) for key in operation._restarting_units(read_update(case.installation))}
    case.native.states.update({key: up[key].replace(" active", " activating") for key in bots})
    if way == "continue":
        said = updater.apply_or_continue(case.installation)["message"]
    else:
        with pytest.raises(UpdateError) as caught:
            updater.apply_or_continue(case.installation, target=later)
        said = str(caught.value)
    assert "Nothing was stopped or changed." in said and "went down since and can start again." in said
    assert said.endswith(f"Preview the change again once they are up. If one {DOWN}") and len(bots) > 1
    assert _is_refused(case, asked)


def test_a_change_whose_run_was_ended_stays_open_for_a_bot_that_only_it_can_start_again(change):
    """Its run did not wait for a bot, so nothing on record tells of the session that went down."""
    case, lock = change, _index_lock(change)
    unit = next(unit for unit in case.native.states if unit.endswith(("reviewer.service", "sample-manager.service")))
    asked = case.ask()["request_id"]
    lock.touch()
    case.gone.add(unit)
    _run(case)
    lock.unlink()
    assert read_update(case.installation)["request_id"] == asked and case.stands(asked)["phase"] == "quiesce"
    assert updater._status(case.installation, "status")["stopped"]["next"] == "claudlobby host update continue"
    case.busy.clear()
    updater.apply_or_continue(case.installation)
    assert _run(case) is None and case.stands(asked)["phase"] == "done"


@pytest.mark.parametrize("at", ["render", "end"])
def test_a_change_that_could_not_be_prepared_is_refused(change, monkeypatch, at):
    """The person who asked hears why, and the computer is free for the next change. At the end of its preparation
    the change is on record with everything that it would do."""
    case, before = change, read_update(change.installation)["request_id"]

    def full(*_args, **_kwargs):
        raise UpdateError("the disk is full")
    with monkeypatch.context() as patch:
        patch.setattr(*((updater, "prepare_candidate_render") if at == "render" else (operation, "prepare_publication")),
                      full)
        with pytest.raises(mission_edit.MissionError) as caught:
            case.ask()
    record = read_update(case.installation)
    assert record["request_id"] != before and _is_refused(case, record["request_id"])
    said = f"the disk is full. Nothing was stopped or changed. {ASK_AGAIN}"
    if case.wanted == MISSION:
        assert str(caught.value).endswith(said)
    else:
        assert (caught.value.code, caught.value.cause) == ("preview_lapsed", "conflict")
    assert updater._status(case.installation, "status")["closed"]["message"].endswith(said)
    assert _goes_through(case)


def test_a_change_cut_off_in_its_preparation_gives_way_to_another_update(change, monkeypatch):
    case, later = change, change.add_target()

    def dies(*_args, **_kwargs):
        raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setattr(updater, "prepare_application_operation", dies)
        with pytest.raises(KeyboardInterrupt):
            case.ask()
    record = read_update(case.installation)
    assert record["phase"] == "prepare" and record["mission_edit"]
    case.busy.clear()
    updater.apply_or_continue(case.installation, target=later)
    assert _run(case) is None
    done = read_update(case.installation)
    assert (done["phase"], done["target"], done["health_errors"]) == ("done", later, {})
    assert case.stands(record["request_id"])["phase"] == "refused" and case.wanted not in case.team_file.read_text()


def test_an_update_that_closes_over_a_refused_change_is_the_one_that_is_told(change):
    """The refused change stands again after it, and its own reason is the older one."""
    case, later = change, change.add_target()
    asked = case.ask()["request_id"]
    _run(case)
    assert _is_refused(case, asked)
    updater.apply_or_continue(case.installation, target=later)
    assert _run(case).endswith(AGAIN)
    assert _is_refused(case, asked)
    closed = updater._status(case.installation, "status")["closed"]["message"]
    assert closed.startswith("A later update was closed at ") and "and the update was closed." in closed
