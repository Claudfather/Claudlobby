"""An update waits until every bot that it restarts is idle, and only then stops the first one.

The first half runs the quiesce pass with a fake adapter and a clock of the test's. The second half runs whole updates
on the test computer of tests/no_team_start.py, up to what the next update finds when a wait has run out.
"""

from __future__ import annotations

from itertools import count
import time
from types import SimpleNamespace

import pytest

from claudlobby import bot_operations, git_update as updater, update_operation as operation, update_services
from claudlobby.git_update import UpdateError, UpdateStore, read_update
from claudlobby.installation import FencedError, _check_maintenance
from claudlobby.planned_restart import marker_path
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import BOTS, _add, _bots, _in_use
from tests.test_git_update import _frame, _progress_record
from tests.test_update_operation import Store, _two_bots

NEAR = ("An update is about to restart your team. Finish the step you are in, commit, start nothing new, and tell your "
        "busy bots.")
OFF = ("The update did not start, and nothing was restarted. Carry on with your work, and tell the bots that you asked "
       "to stop.")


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


class Sessions:
    """The bots' sessions: one in `busy` is in a turn, one in `gone` is not there, one in `unreadable` can't be read."""

    def __init__(self):
        self.busy, self.gone, self.unreadable, self.looks = set(), set(), set(), []

    def call(self, function, *args, timeout=30):
        label = args[1]
        if function == "svc_bot_session_observe":
            return SimpleNamespace(returncode=0, stdout="absent" if label in self.gone else "ready", stderr="")
        assert function == "svc_bot_native_session", function
        self.looks.append(label)
        if label in self.gone | self.unreadable:
            return SimpleNamespace(returncode=3, stdout="", stderr="no session")
        return SimpleNamespace(returncode=0, stdout=f"11\t22\t{'unready' if label in self.busy else 'idle'}", stderr="")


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
    store, sessions, stops = Store(data), Sessions(), []
    store.state = tmp_path / "state"
    store.state.mkdir()
    updater.replaced_record(store, "original").write_text("null")
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: {"fingerprint": "previous"})
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    monkeypatch.setattr(operation, "_fleets", lambda *_args: {
        "example": SimpleNamespace(fleet=SimpleNamespace(name="example", manager="lead"))})
    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", lambda *_args, **_kwargs: {"original": True})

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
        ("native_idle", "a-worker", 900, 0), ("native_idle", "bot", 900, 0)]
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


def test_a_bot_that_cannot_be_looked_at_refuses_before_the_first_stop(scene):
    scene.sessions.unreadable.add("worker")
    with pytest.raises(UpdateError, match="^example/worker could not be looked at, and nothing was stopped: "):
        scene.quiesce()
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
    with pytest.raises(UpdateError, match="^example/worker could not be looked at, and nothing was stopped: "):
        scene.quiesce()
    assert scene.clock.now == 900 and scene.stops == [] and [words for _, _, words in scene.leads] == [NEAR, OFF]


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
    with pytest.raises(UpdateError, match="^example/worker and example/lead were still at work after 15 minutes[.]"):
        scene.quiesce()


def test_a_projects_change_whose_wait_ran_out_stays_open_for_continue(scene):
    """A person approved it, as they do an addition."""
    scene.store.record["mission_edit"] = {"kind": "projects", "fleet": "example"}
    scene.sessions.busy.add("worker")
    with pytest.raises(UpdateError, match="Nothing was stopped. Run claudlobby host update continue to go on with it"):
        scene.quiesce()
    assert not updater._ran_out(scene.store.record) and scene.stops == []


def test_a_wait_that_ran_out_stops_nobody_and_a_later_try_tells_the_leads_again(scene):
    scene.sessions.busy.add("worker")
    said = ("example/worker was still at work after 15 minutes. Nothing was stopped. Run claudlobby host update apply "
            "to start again.")
    with pytest.raises(UpdateError) as caught:
        scene.quiesce()
    assert str(caught.value) == said and scene.clock.now == 900
    record = scene.store.record
    assert (scene.stops, _marked(scene)) == ([], []) and updater.untouched_update(record)
    assert record["consumers"]["a-worker"]["times"] == {"waited_s": 900} and "times" not in record["consumers"]["bot"]
    assert [words for _, _, words in scene.leads] == [NEAR, OFF]
    # The same update again, as after `continue`: the wait of both tries counts.
    scene.store.record["job_dispatch"]["attempt"] = 2
    updater._begin_progress(scene.store.record, entering=False)
    assert "waited_out" not in scene.store.record
    scene.clock.then = {960: scene.sessions.busy.clear}
    scene.quiesce()
    assert {at for _, at in scene.stops} == {960} and _marked(scene) == ["lead", "worker"]
    assert scene.store.record["consumers"]["a-worker"]["times"]["waited_s"] == 960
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
    with pytest.raises(UpdateError, match="was still at work after 15 minutes"):
        scene.quiesce()
    assert "the leads were not told that no restart comes: OSError" in capsys.readouterr().err


def test_an_update_that_has_stopped_something_looks_at_nobody(scene):
    """It has to go on: whatever is down comes back only with it."""
    scene.store.record["consumers"]["timer"]["stop"] = "done"
    scene.sessions.busy.add("worker")
    scene.quiesce()
    assert scene.sessions.looks == [] and scene.leads == []
    assert {key for key, _ in scene.stops} == set(scene.store.record["consumers"]) - {"timer"}


@pytest.mark.parametrize("busy, down, words", [
    ("a/one", "", "a/one was still at work after 15 minutes. Nothing was stopped."),
    ("a/one a/two", "", "a/one and a/two were still at work after 15 minutes. Nothing was stopped."),
    ("a/one a/two b/one", "", "a/one, a/two and b/one were still at work after 15 minutes. Nothing was stopped."),
    ("a/one a/two b/one b/two c/one", "",
     "a/one, a/two, b/one and 2 more were still at work after 15 minutes. Nothing was stopped."),
    ("a/one", "ada", "a/one was still at work after 15 minutes. Nothing was stopped. ada went down since, and only "
                     "this update starts it again."),
    ("a/one", "ada bo", "a/one was still at work after 15 minutes. Nothing was stopped. ada, bo went down since, and "
                        "only this update starts them again."),
], ids=["one", "two", "three", "five", "one-down", "two-down"])
def test_the_words_name_who_was_at_work_and_the_way_on(busy, down, words):
    out = {"busy": busy.split(), "limit_s": 900, "down": down.split(), "can_close": False}
    assert updater.waited_words({"waited_out": out}) == words + " Run claudlobby host update continue to go on with it."
    assert updater.waited_words({}) is None and updater.waited_words(None) is None


# Whole updates.

ENGINEER = "com.claudlobby.web-app.engineer"
RAN_OUT = "web-app/engineer was still at work after 15 minutes. Nothing was stopped"


@pytest.fixture
def computer(tmp_path, monkeypatch, clock, leads):
    """A computer whose first team runs, and whose sessions answer the look. It has no tmux, so after the look every
    session reads as gone and no stop waits for a checkpoint; at the look a bot is up when its unit is."""
    case = _in_use(tmp_path, monkeypatch)
    case.busy, case.told, case.events, case.clock, case.leads = {ENGINEER}, [], [], clock, leads
    answer, retained, went_down = case.native.call, updater._retained_job, operation.bots_that_went_down
    seconds = count(int(time.time()))

    def call(function, *args, timeout=30):
        if function == "svc_bot_native_session":
            up = case.native.states[args[1] + ".service"].endswith(" active")
            turn = "unready" if args[1] in case.busy else "idle"
            return SimpleNamespace(returncode=0 if up else 3, stdout=f"2\t3\t{turn}", stderr="")
        return answer(function, *args, timeout=timeout)

    def job(store):
        jobs, *rest = retained(store)
        jobs.verify_update_job_runner = lambda *_args, **_kwargs: {"native_member": True}
        return jobs, *rest

    def gone(_row, key, native):
        return not native.states[key].endswith(" active")

    def down(record, adapter):
        with monkeypatch.context() as patch:
            patch.setattr(update_services, "session_gone", gone)
            return went_down(record, adapter)
    monkeypatch.setattr(case.native, "call", call)
    monkeypatch.setattr(updater, "_retained_job", job)
    monkeypatch.setattr(operation, "session_gone", gone, raising=False)
    monkeypatch.setattr(operation, "bots_that_went_down", down)
    monkeypatch.setattr(operation, "_fleets", lambda *_args: {
        "web-app": SimpleNamespace(fleet=SimpleNamespace(name="web-app", manager="lead"))})
    monkeypatch.setattr(updater, "_epoch", lambda: next(seconds))  # no two moments fall into the same second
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


def test_an_update_whose_wait_ran_out_has_changed_nothing_at_all(computer):
    """No stop, no timer, no mark on a bot, and no record that holds the timed jobs or the next update back."""
    case, before = computer, read_update(computer.installation)
    later, states = case.add_target(), dict(case.native.states)
    updater.apply_or_continue(case.installation, target=later)
    record, files, asked = read_update(case.installation), _files(case), len(_changes(case))
    stood, bots = record["request_id"], operation._restarting(record)
    with pytest.raises(FencedError):  # until this one has ended, no timer fires and no bot starts
        _check_maintenance(case.installation, native=True)
    said = _run(case)
    assert said == f"{RAN_OUT}. Run claudlobby host update apply to start again."
    assert case.native.states == states and len(_changes(case)) == asked and _files(case) == files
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
    closed = f"{RAN_OUT}, and the update was closed. Run host update apply to start again."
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


def test_a_watch_of_an_update_that_closed_itself_says_why(computer, capsys):
    case = computer
    updater.apply_or_continue(case.installation, target=case.add_target())
    stood = read_update(case.installation)["request_id"]
    _run(case)
    capsys.readouterr()
    updater._follow_progress(case.installation, SimpleNamespace(expected_request=stood, watch=True, json=False))
    said = " ".join(capsys.readouterr().out.split())
    assert f"{RAN_OUT}, and the update was closed. Run host update apply to start again." in said


@pytest.mark.parametrize("kind", ["team", "bot"])
def test_an_addition_whose_wait_ran_out_stays_open_for_continue(computer, kind):
    """A person approved it, so it doesn't go away by itself."""
    case = computer
    _add(case, kind)
    stood, states = read_update(case.installation)["request_id"], dict(case.native.states)
    said = f"{RAN_OUT}. Run claudlobby host update continue to go on with it."
    assert _run(case) == said and case.native.states == states
    assert read_update(case.installation)["request_id"] == stood and case.told[0].endswith(said)
    stopped = updater._status(case.installation, "status")["stopped"]
    assert said in stopped["message"] and stopped["next"] == "claudlobby host update continue"
    case.busy.clear()
    updater.apply_or_continue(case.installation)
    assert _run(case) is None
    assert read_update(case.installation)["phase"] == "done" and len(_bots(case)) == BOTS[kind]


def test_a_bot_that_went_down_during_the_wait_keeps_the_update_open(computer):
    """Only this update starts it again, so it must not close."""
    case, unit = computer, "com.claudlobby.web-app.reviewer.service"
    assert unit in case.native.states
    updater.apply_or_continue(case.installation, target=case.add_target())
    stood = read_update(case.installation)["request_id"]
    down = case.native.states[unit].replace(" active", " inactive")
    case.clock.then = {60: lambda: case.native.states.update({unit: down})}
    said = _run(case)
    assert said == (f"{RAN_OUT}. reviewer went down since, and only this update starts it again. Run claudlobby host "
                    "update continue to go on with it.")
    assert read_update(case.installation)["request_id"] == stood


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
