"""An update stops up to four bots at the same time: the teams' leads first, then their bots.

A stop is a stand-in that the test holds as long as it wants, in a real thread. The record is the real one's stand-in,
so what one stop saves can only be there at the end when no other save has written over it.
"""

from __future__ import annotations

import signal
import threading
import time
from types import SimpleNamespace

import pytest

from claudlobby import bot_operations, update_operation as operation
from claudlobby.git_update import UpdateError
from tests.test_update_operation import Store, _scope, record

SOON = 10  # seconds that a stand-in waits for what must come. It ends a test that would hang, and decides nothing.
WORKERS = [f"w{number}" for number in range(1, 7)]
OTHERS = ["timer", "job", "owner", "recorder"]


class Units:
    """The bots' units, as the service manager shows them. `slow` ones are not masked until the test says so."""

    def __init__(self):
        self.masked, self.slow, self.asked = set(), set(), []

    def call(self, function, *args, timeout=30):
        if function == "svc_bot_native_session":  # nobody is at work
            return SimpleNamespace(returncode=0, stdout="11\t22\tidle", stderr="")
        if function == "svc_bot_session_observe":
            return SimpleNamespace(returncode=0, stdout="ready", stderr="")
        assert function == "svc_inventory_state", function
        self.asked.append(args[-1])
        state = "masked-runtime masked" if args[-1] in self.masked - self.slow else "enabled loaded"
        return SimpleNamespace(returncode=0, stdout=f"{state} active", stderr="")


@pytest.fixture
def scene(tmp_path, monkeypatch):
    """Two teams: one lead with six bots, one with none. Every stop goes through `stop`, which a test can replace."""
    data = record()
    del data["consumers"]["bot"]
    for team, bots in (("one", ["lead-one", *WORKERS]), ("two", ["lead-two"])):
        for bot in bots:
            (tmp_path / bot).mkdir()
            data["consumers"][bot] = {"intent": {
                "manager": "Linux", "target": bot, "scheduled": False, "phase": "bots",
                "installed": [{"path": f"/{bot}"}], "bot_binding": [str(tmp_path / bot), bot, "/tmp/private"], "disposition": "running",
                "declaration": {"scope": "bot", "fleet": team, "bot": bot}}}
    data["scope"] = _scope(data["consumers"])
    data["mission_edit"] = {"kind": "projects", "fleet": "one"}
    data.update(quiet={}, runner_progress={"entered": {}})
    store, units, guard = Store(data), Units(), threading.Lock()
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: {"fingerprint": "previous"})
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    monkeypatch.setattr(operation, "_fleets", lambda *_args: {
        team: SimpleNamespace(fleet=SimpleNamespace(name=team, manager=f"lead-{team}")) for team in ("one", "two")})
    monkeypatch.setattr(operation, "_LOOK_AGAIN_S", 0.01, raising=False)
    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", lambda *_args, **_kwargs: {"original": True})
    made = SimpleNamespace(store=store, units=units, running=set(), began=[], ended=[], most=0, stop=lambda _key: None,
                           quiesce=lambda: operation.quiesce_operation(store, units))

    def quiesce_consumer(view, key, _adapter):
        """Load, stop, save: as the real one does, with what the others saved meanwhile not in this copy."""
        mine = view.load()
        with guard:
            made.running.add(key)
            made.began.append(key)
            made.most = max(made.most, len(made.running))
            units.masked.add(key)
        try:
            made.stop(key)
        finally:
            with guard:
                made.running.discard(key)
                made.ended.append(key)
        mine["consumers"][key]["stop"] = "done"
        mine["quiet"][key] = {"evidence_sha256": key}
        view.save(mine)
    monkeypatch.setattr(operation, "quiesce_consumer", quiesce_consumer)
    return made


def _until(true):
    end = time.monotonic() + SOON
    while not true():
        assert time.monotonic() < end, "what the test waits for never came"
        time.sleep(0.005)


def test_four_bots_stop_at_a_time_and_the_next_begins_as_soon_as_one_is_down(scene):
    down = {key: threading.Event() for key in WORKERS}
    scene.stop = lambda key: key in down and (down[key].wait(SOON) or pytest.fail("never let go"))
    seen = []

    def hands():
        _until(lambda: len(scene.running) == 4)
        time.sleep(0.2)  # a fifth would have come by now
        seen.append(set(scene.running))
        down["w3"].set()
        _until(lambda: "w5" in scene.running)
        seen.append(set(scene.running))
        for event in down.values():
            event.set()
    helper = threading.Thread(target=hands)
    helper.start()
    record = scene.quiesce()
    helper.join()
    assert seen == [{"w1", "w2", "w3", "w4"}, {"w1", "w2", "w4", "w5"}]
    assert scene.most == 4
    assert all(item["stop"] == "done" for item in record["consumers"].values())


def test_the_leads_are_down_before_the_first_of_their_bots_stops_and_services_come_last(scene):
    scene.stop = lambda key: time.sleep(0.05)
    scene.quiesce()
    assert scene.began[:2] == ["timer", "job"] and scene.began[-2:] == ["owner", "recorder"]
    assert set(scene.began[2:4]) == {"lead-one", "lead-two"}
    first_bot = scene.began[4]
    assert first_bot in WORKERS[:4]
    assert set(scene.ended[:4]) == {"timer", "job", "lead-one", "lead-two"}
    assert set(scene.ended[4:-2]) == set(WORKERS)


def test_what_each_stop_saves_is_kept_when_all_save_at_the_same_moment(scene):
    together = threading.Barrier(4, timeout=SOON)
    scene.stop = lambda key: key in WORKERS[:4] and together.wait()  # all four have read the record, and none has saved
    record = scene.quiesce()
    for key in ["lead-one", "lead-two", *WORKERS]:
        row = record["consumers"][key]
        assert row["stop"] == "done" and row["checkpoint"] == {"original": True}
        assert row["times"]["stopping"] <= row["times"]["stopped"]
        assert record["quiet"][key] == {"evidence_sha256": key}
    assert "wait" not in record["runner_progress"]


def test_a_stop_that_fails_lets_the_others_end_and_begins_no_more(scene):
    failed = threading.Event()

    def stop(key):
        if key == "w2":
            _until(lambda: len(scene.running) == 4)
            failed.set()
            raise UpdateError("w2 did not settle")
        if key in WORKERS:
            assert failed.wait(SOON)
            time.sleep(0.2)
    scene.stop = stop
    with pytest.raises(UpdateError, match="w2 did not settle"):
        scene.quiesce()
    rows = scene.store.record["consumers"]
    assert [key for key in WORKERS if rows[key].get("stop") == "done"] == ["w1", "w3", "w4"]
    assert set(scene.began[-4:]) == set(WORKERS[:4]), "w5, w6 and the services were never asked to stop"

    scene.stop = lambda key: None
    scene.began.clear()
    assert all(item["stop"] == "done" for item in scene.quiesce()["consumers"].values())
    assert set(scene.began[:3]) == {"w2", "w5", "w6"} and scene.began[3:] == ["owner", "recorder"]


def test_two_stops_that_fail_are_both_told(scene, capsys):
    together = threading.Barrier(2, timeout=SOON)

    def stop(key):
        if key in ("w1", "w2"):
            together.wait()
            raise UpdateError(f"{key} did not settle")
    scene.stop = stop
    with pytest.raises(UpdateError) as raised:
        scene.quiesce()
    said = f"{raised.value}\n{capsys.readouterr().err}"
    assert "w1 did not settle" in said and "w2 did not settle" in said


@pytest.fixture
def ended():
    """A SIGTERM raises here, where it would end the stage's process."""
    class Ended(BaseException):
        pass

    def end(*_):
        raise Ended
    previous = signal.signal(signal.SIGTERM, end)
    yield Ended
    signal.signal(signal.SIGTERM, previous)


def test_an_ended_stage_finishes_the_stops_it_is_at_and_begins_no_other(scene, ended):
    def stop(key):
        if key in WORKERS:
            _until(lambda: len(scene.began) >= 8)  # the timer, the job, two leads and four bots
            if key == "w1":
                signal.raise_signal(signal.SIGTERM)
            time.sleep(0.2)
    scene.stop = stop
    with pytest.raises(ended):
        scene.quiesce()
    rows = scene.store.record["consumers"]
    assert [key for key in WORKERS if rows[key].get("stop") == "done"] == WORKERS[:4]
    assert not any(rows[key].get("stop") for key in ("w5", "w6", "owner", "recorder"))


@pytest.mark.parametrize("why", ["ended", "failed"])
def test_a_bot_that_is_still_at_work_is_let_go_when_the_pass_ends(scene, monkeypatch, ended, why):
    """w1 took up work after the last look. Its wait may last 15 minutes: nobody waits for that when the pass is over."""
    def save(_directory, label, *_args, give_way=None, on_busy=None, **_kwargs):
        if label == "w1":
            on_busy(int(time.time()), time.monotonic(), 900)
            end = time.monotonic() + SOON
            while time.monotonic() < end:
                give_way()
                time.sleep(0.01)
            pytest.fail("the wait was never let go")
        return {"original": True}
    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", save)

    def stop(key):
        if key == "w2":
            _until(lambda: scene.store.record["runner_progress"].get("wait"))
            if why == "failed":
                raise UpdateError("w2 did not settle")
            signal.raise_signal(signal.SIGTERM)
    scene.stop = stop
    with pytest.raises(ended if why == "ended" else UpdateError) as raised:
        scene.quiesce()
    assert why == "ended" or str(raised.value) == "w2 did not settle"
    row = scene.store.record["consumers"]["w1"]
    assert "stop" not in row and "waited_s" in row["times"]


def test_a_bot_at_work_holds_up_no_other_and_a_watch_names_it(scene, monkeypatch):
    others = [key for key in WORKERS if key != "w1"]
    shown = []

    def save(_directory, label, *_args, on_busy=None, **_kwargs):
        if label == "w1":
            on_busy(int(time.time()), time.monotonic(), 900)
            _until(lambda: all(scene.store.record["consumers"][key].get("stop") for key in others))
            shown.append(scene.store.record["runner_progress"]["wait"]["unit"])
        return {"original": True}
    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", save)
    record = scene.quiesce()
    assert shown == ["w1"]
    assert record["consumers"]["w1"]["stop"] == "done" and "wait" not in record["runner_progress"]


def test_the_next_stop_begins_once_the_unit_of_the_last_is_masked(scene):
    """systemd reads all units again when it masks one. A bot whose file was moved away and is not masked yet would
    then read as not found, in the middle of its own stop."""
    scene.units.slow = {"w1"}
    let_go, seen = threading.Event(), []
    scene.stop = lambda key: key == "w1" and let_go.wait(SOON)

    def hands():
        _until(lambda: scene.units.asked.count("w1") > 3)
        seen.append(set(scene.running))
        scene.units.slow = set()
        _until(lambda: len(scene.running | set(scene.ended)) > 5)
        let_go.set()
    helper = threading.Thread(target=hands)
    helper.start()
    scene.quiesce()
    helper.join()
    assert seen == [{"w1"}]
