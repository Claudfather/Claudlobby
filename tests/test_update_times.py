"""How long an update kept each bot away.

Its two passes note the times in the bot's row of the record. The status, the watch and the updater's job say them
at the end. No native effects: the passes run with a fake adapter and a clock of the test's.
"""
import json
import time
from types import SimpleNamespace

import pytest

from claudlobby import bot_operations, git_update as updater, update_operation as operation
from claudlobby.git_update import UpdateError
from tests.test_git_update import REQUEST, _completed_coverage, _frame, _progress_record
from tests.test_update_operation import SessionAdapter, Store, _two_bots

MIN = 60


class Clock:
    """Every step that a test runs takes the time that the test gives it."""

    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def scene(tmp_path, monkeypatch):
    """A lead and a worker whose unit steps the test names: each takes its seconds, then ends or raises.

    A start has a readiness fence of its own, as from update_services.py. Without one, a step started nothing."""
    data = _two_bots(tmp_path)
    clock, store = Clock(1000), Store(data)
    monkeypatch.setattr(operation, "_epoch", clock, raising=False)  # so that each case fails for its own reason without it
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: (
        {"fingerprint": "previous"} if store.record["phase"] == "quiesce" else data["candidate_config"]))
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    monkeypatch.setattr(operation, "_fleets", lambda *_args: {
        "example": SimpleNamespace(fleet=SimpleNamespace(name="example", manager="lead"))})
    monkeypatch.setattr(operation, "_resume_restarted", lambda *_args: None)
    busy, stops, starts = {}, {}, {}

    def checkpoint(_directory, label, *_args, on_busy=None, **_kwargs):
        seconds, error = busy.get(label, []).pop(0) if busy.get(label) else (0, None)
        if seconds:
            on_busy(clock.now, time.monotonic() - seconds, 600)
            clock.now += seconds
        if error:
            raise error
        return {"original": True}

    def step(field, steps):
        def run(store, key, *_args):
            seconds, error, says = steps.get(key, []).pop(0) if steps.get(key) else (30, None, {"readiness": "fence"})
            clock.now += seconds
            current = store.load()
            current["consumers"][key].update({field: "pending" if error else "done"}, **says)
            store.save(current)
            if error:
                raise error
        return run

    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", checkpoint)
    monkeypatch.setattr(operation, "quiesce_consumer", step("stop", stops))
    monkeypatch.setattr(operation, "restore_consumer", step("restore", starts))
    monkeypatch.setattr(bot_operations, "retire_planned_checkpoint", lambda *_args: None)

    def restore():
        store.save({**store.record, "phase": "restore", "config_committed": True})
        return operation.restore_operation(store, None)

    return SimpleNamespace(
        store=store, clock=clock, busy=busy, stops=stops, starts=starts, restore=restore,
        quiesce=lambda: operation.quiesce_operation(store, SessionAdapter()),
        times=lambda key: store.load()["consumers"][key].get("times"))  # a copy, which a test may change


def test_a_row_keeps_the_whole_wait_the_first_stop_and_the_last_start(scene):
    """The worker is at work until one wait has run out and for three minutes of the next. Its stop is cut off
    once, and it is started twice. Nobody waits for the lead, and all that it does ends at the first try."""
    scene.busy["worker"] = [(600, bot_operations.BotLifecycleError("still waiting")), (180, None)]
    scene.stops["a-worker"] = [(30, UpdateError("not quiet yet"), {}), (30, None, {})]
    with pytest.raises(bot_operations.BotLifecycleError):
        scene.quiesce()
    lead_stops = scene.times("bot")["stopping"]
    with pytest.raises(UpdateError, match="not quiet yet"):
        scene.quiesce()
    worker_stops = scene.clock.now - 30
    scene.quiesce()
    assert scene.times("bot") == {"stopping": lead_stops, "stopped": lead_stops + 30}
    worker = scene.times("a-worker")
    assert worker.pop("waited_s") == pytest.approx(780, abs=5)
    assert worker == {"stopping": worker_stops, "stopped": worker_stops + 60}

    scene.starts["a-worker"] = [(20, UpdateError("waits at a first-use screen"), {"readiness": "one"}),
                                (40, None, {"readiness": "two"})]
    assert set(scene.restore()["health_errors"]) == {"a-worker"}
    assert scene.times("a-worker")["ready"] is None
    again = scene.clock.now = scene.clock.now + 5 * MIN
    assert operation.restore_operation(scene.store, None)["health_errors"] == {}
    worker = scene.times("a-worker")
    assert (worker["stopping"], worker["starting"], worker["ready"]) == (worker_stops, again, again + 40)
    lead = scene.times("bot")
    assert lead["stopping"] == lead_stops and lead["ready"] == lead["starting"] + 30
    assert not any(scene.times(key) for key in ("timer", "job", "owner", "recorder"))
    assert updater.away_words(scene.store.record).endswith(
        "The longest wait was 13 minutes, for example/worker to finish its turn.")


@pytest.mark.parametrize("says", [{"stop_asked": True}, {"outcome": operation.STARTED_SINCE}],
                         ids=["asked-to-stop", "started-by-somebody"])
def test_a_bot_that_the_update_did_not_start_is_not_counted(scene, says):
    """One was asked to stop meanwhile and stays down; the other was started again by somebody else."""
    scene.quiesce()
    scene.starts["a-worker"] = [(30, None, says)]
    scene.restore()
    assert set(scene.times("a-worker")) == {"stopping", "stopped"}
    assert updater.away_words(scene.store.record).startswith("1 bot was away about ")


def test_a_bot_that_came_up_after_the_update_had_given_up_on_it_is_not_counted(scene):
    """The next try starts nothing: it only looks at that start again, hours later. Nobody saw when the bot was back."""
    scene.quiesce()
    scene.starts["a-worker"] = [(20, UpdateError("not ready yet"), {"readiness": "one"}), (0, None, {})]
    scene.restore()
    first = scene.times("a-worker")
    scene.clock.now += 180 * MIN
    assert operation.restore_operation(scene.store, None)["health_errors"] == {}
    assert scene.times("a-worker") == first and first["ready"] is None
    assert updater.away_words(scene.store.record).startswith("1 bot was away about ")


def _record(*bots, phase="done"):
    """A finished update of these bots: (seconds away, seconds that the update waited for it)."""
    record = _progress_record()
    row = record["consumers"].pop("lead.service")
    for index, (away, waited) in enumerate(bots):
        times = {"stopping": 5000, "stopped": 5010, "starting": 5020, "ready": 5000 + away}
        record["consumers"][f"b{index}.service"] = {
            "intent": {**row["intent"], "declaration": {"fleet": "studio", "bot": f"b{index}"}},
            "stop": "done", "restore": "done", "times": {**times, **({"waited_s": waited} if waited else {})}}
    return {**record, "phase": phase, "health_errors": {}}


@pytest.mark.parametrize("bots, words", [
    ([(5 * MIN, 40), (8 * MIN, 3 * MIN), (6 * MIN, 0)],
     "3 bots were away 5 to 8 minutes. The longest wait was 3 minutes, for studio/b1 to finish its turn."),
    ([(MIN, 0)], "1 bot was away about 1 minute."),
    ([(290, 0), (310, 20)],
     "2 bots were away about 5 minutes. The longest wait was less than a minute, for studio/b1 to finish its turn."),
    ([(20, 0), (50, 0)], "2 bots were away less than a minute."),
    ([(20, 0), (3 * MIN, 0)], "2 bots were away up to 3 minutes."),
    # A clock that was set back in between says nothing of that bot.
    ([(-5, 0), (4 * MIN, 0)], "1 bot was away about 4 minutes."),
], ids=["range", "one", "rounded", "seconds", "from-seconds", "clock-back"])
def test_the_words_give_the_range_and_the_longest_wait(bots, words):
    assert updater.away_words(_record(*bots)) == words


def test_an_update_that_is_not_done_or_knows_no_times_says_nothing():
    assert updater.away_words(_record((300, 0), phase="restore")) is None
    record = _record((300, 0))
    del record["consumers"]["b0.service"]["times"]["stopping"]  # stopped by an older version, which noted no times
    assert updater.away_words(record) is None
    del record["consumers"]["b0.service"]["times"]
    assert updater.away_words(record) is None
    assert "bots_away" not in updater.status_view(record)


def test_the_status_and_the_last_line_say_it(monkeypatch, capsys):
    record = _record((300, 0), (480, 180))
    words = updater.away_words(record)
    view = updater.status_view(record)
    assert view["bots_away"] == {"message": words} and "bots_away" not in view["update"]
    monkeypatch.setattr(updater, "_drop_replaced", lambda _store: None)
    monkeypatch.setattr(updater, "cleanup_candidate", lambda store: store.load())
    updater._finish(Store(record))
    assert f"claudlobby update: {words}" in capsys.readouterr().err.splitlines()


@pytest.mark.parametrize("as_json", [False, True])
def test_the_watch_says_it_and_its_json_keeps_its_fields(monkeypatch, capsys, as_json):
    """Installers accept a progress frame only with exactly the fields that they know."""
    record = _progress_record()
    record = _completed_coverage(record, record["consumers"])
    record["consumers"]["lead.service"]["times"] = {"stopping": 5000, "stopped": 5010, "starting": 5020, "ready": 5300}
    monkeypatch.setattr(updater, "_read_progress", lambda *_args: _frame(record, "inactive"))
    monkeypatch.setattr(updater, "read_update", lambda _installation: record)
    monkeypatch.setattr(updater, "_status_now", lambda *_args: {})
    args = SimpleNamespace(expected_request=REQUEST, watch=True, json=as_json)
    assert updater._follow_progress(None, args) == 0
    said = capsys.readouterr().out
    if as_json:
        assert set(json.loads(said)) == set(updater.progress_view(None, None, updater._point()))
    else:
        assert "1 bot was away about 5 minutes." in said
