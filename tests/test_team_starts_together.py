"""On Linux `fleet start` asks for every bot's start first and then waits for them (fleet_operations.py).

The first half is the sweep over stand-ins for a bot's two halves. The second is one real bot of the fake
computer of tests/test_bot_operations.py. tests/test_activation_supervisor.sh has the systemd calls, and
harness/job-switch-canary.py a stop that meets real units on their way up.
"""
import json
from dataclasses import replace
import time
from types import SimpleNamespace

import pytest

from claudlobby import bot_operations, bot_stop, context, stop_request
from claudlobby import fleet_operations as fleet
from claudlobby.bot_operations import AskedStart, BotLifecycleError, BotLifecycleResult
from claudlobby.stop_record import deliberate_stop, read_stop, write_stop
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_bot_operations import _plane_rows, _worker_cli
from tests.test_fleet_operations import _scope

LABEL = "com.example.worker"


class Sweep:
    """``refuses[bot]`` ends its first half, ``fails[bot]`` its second; ``runs`` names the bots that run already,
    ``kept`` those whose own stop the start took back. A bot has ``time`` seconds."""

    def __init__(self, tmp_path, monkeypatch):  # noqa: F811
        self.root, self.told, self.refuses, self.fails = tmp_path, [], {}, {}
        self.runs, self.kept, self.time = (), (), 60
        destination, origin, selected = _scope(tmp_path)
        monkeypatch.setattr(fleet, "_scope", lambda *_a, **_k: (destination, origin, selected))
        monkeypatch.setattr(fleet, "_TOGETHER", True)
        monkeypatch.setattr(fleet, "set_bot_running", self.ask)
        monkeypatch.setattr(fleet, "watch_start", self.watch)

    def row(self, bot, readiness="session_ready"):
        return BotLifecycleResult("example", bot, None, bot + "-unit", "running", True, readiness)

    def ask(self, *, bot, _ask, **how):
        self.told.append(("ask" if _ask else "start", bot))
        if bot in self.refuses:
            raise self.refuses[bot]
        if bot in self.runs or not _ask:
            return self.row(bot, "current_session_ready")
        return AskedStart(bot, time.monotonic() + self.time, "fence", "request", bot in self.kept, None)

    def watch(self, *, asked, **how):
        self.told.append(("watch", asked.bot))
        if asked.bot in self.fails:
            raise self.fails[asked.bot]
        return self.row(asked.bot)

    def start(self, action="start"):
        return fleet.set_fleet_running(root=self.root, fleet="example", action=action)


@pytest.fixture
def sweep(tmp_path, monkeypatch):  # noqa: F811
    return Sweep(tmp_path, monkeypatch)


def test_every_start_is_asked_for_before_anyone_waits(sweep):
    sweep.runs = ("worker-a",)
    done = sweep.start()
    assert sweep.told == [("ask", "worker-a"), ("ask", "worker-b"), ("ask", "manager"),
                          ("watch", "worker-b"), ("watch", "manager")]
    assert [(row.bot, row.readiness) for row in done.completed] == [
        ("worker-a", "current_session_ready"), ("worker-b", "session_ready"), ("manager", "session_ready")]


def test_a_bot_that_does_not_come_up_holds_up_no_other_and_every_one_is_named(sweep, monkeypatch, capsys):
    from claudlobby.__main__ import main
    sweep.refuses = {"worker-b": BotLifecycleError("bot native state is activating")}
    sweep.fails = {"worker-a": BotLifecycleError("not ready", effect_attempted=True)}
    with pytest.raises(fleet.FleetLifecycleError) as failed:
        sweep.start()
    assert ("watch", "manager") in sweep.told
    assert (failed.value.bot, failed.value.failed) == ("worker-a", ("worker-a", "worker-b"))
    assert [row.bot for row in failed.value.completed] == ["manager"]

    monkeypatch.setattr(context, "resolve_paths", lambda root=None: SimpleNamespace(root=sweep.root))
    assert main(["--root", str(sweep.root), "--json", "--fleet", "example", "fleet", "start"]) == 6
    said = json.loads(capsys.readouterr().out)
    assert said["error"]["message"] == "worker-a, worker-b did not come up"
    assert "run fleet start again" in said["error"]["hint"]
    assert (said["data"]["failed_bot"], said["data"]["failed_bots"]) == ("worker-a", ["worker-a", "worker-b"])
    assert said["data"]["native_outcome"] == "unknown"

    # The words that a lock's holder is named by belong to the first of them.
    sweep.refuses = {bot: BotLifecycleError("another command runs", busy=True) for bot in ("worker-a", "worker-b")}
    assert main(["--root", str(sweep.root), "--json", "--fleet", "example", "fleet", "start"]) == 4
    said = json.loads(capsys.readouterr().out)["error"]
    assert said["message"] == "worker-a, worker-b did not come up; worker-a: another command runs"


def test_a_lock_that_is_busy_for_a_moment_fails_no_bot_that_is_coming_up(sweep, monkeypatch):
    busy, waits = BotLifecycleError("another command runs", busy=True), []

    def sleep(seconds):
        waits.append(seconds)
        sweep.fails.clear()
    monkeypatch.setattr(fleet.time, "sleep", sleep)
    sweep.fails = {"worker-a": busy}
    assert [row.state for row in sweep.start().completed] == ["running"] * 3
    assert waits == [1] and sweep.told.count(("watch", "worker-a")) == 2

    # Only as long as the bot has: then it is named, as one whose start was asked for.
    sweep.time, sweep.fails = 0, {"worker-a": busy}
    with pytest.raises(fleet.FleetLifecycleError) as failed:
        sweep.start()
    assert waits == [1] and failed.value.failed == ("worker-a",) and failed.value.effect_attempted


def test_the_answer_says_whose_stop_was_taken_back(sweep):
    sweep.kept = ("worker-a", "worker-b")
    assert [row.stop_withdrawn for row in sweep.start().completed] == [True, True, None]
    sweep.fails = {"worker-b": BotLifecycleError("not ready", effect_attempted=True)}
    with pytest.raises(fleet.FleetLifecycleError) as failed:
        sweep.start()
    assert failed.value.stops_withdrawn == ("worker-b",)


@pytest.mark.parametrize("half", ["refuses", "fails"])
def test_a_bot_that_is_to_stop_meanwhile_is_left_alone(sweep, half):
    getattr(sweep, half)["worker-a"] = BotLifecycleError("is stopping", skip_reason="stopping")
    assert [(row.bot, row.state, row.reason) for row in sweep.start().completed] == [
        ("worker-a", "skipped", "stopping"), ("worker-b", "running", None), ("manager", "running", None)]


def test_a_restart_and_a_mac_still_take_one_bot_after_the_other(sweep, monkeypatch):
    sweep.start("restart")
    assert sweep.told == [("start", "worker-a"), ("start", "worker-b"), ("start", "manager")]
    monkeypatch.setattr(fleet, "_TOGETHER", False)
    sweep.told, sweep.refuses = [], {"worker-b": BotLifecycleError("cannot start")}
    with pytest.raises(fleet.FleetLifecycleError) as failed:
        sweep.start()
    assert sweep.told == [("start", "worker-a"), ("start", "worker-b")] and failed.value.failed == ("worker-b",)


# ---- one bot, on the fake computer ----

@pytest.fixture
def worker(cold, monkeypatch, capsys):  # noqa: F811
    """A bot that a person stopped, whose unit waits 70 seconds before it starts."""
    worker = _worker_cli(cold, monkeypatch, capsys, exec_start_pre="/bin/sleep 70")
    monkeypatch.setattr(fleet, "_TOGETHER", True)
    worker.rows = _plane_rows(monkeypatch)
    worker.dir = worker.root / "runtime/bots/worker"
    (worker.dir / "data").mkdir(exist_ok=True)
    (worker.dir / "data/.observed").touch()
    worker.call("bot", "stop", "worker", "--now")
    assert read_stop(worker.dir)["by"] == "operator"
    worker.native.session = "absent"
    worker.native.actions.clear()
    worker.rows.clear()
    call, worker.asked, worker.ready = worker.native.call, lambda: None, []

    def native(function, *args, **how):
        if function == "svc_activation_bot_ready":
            worker.ready.append((int(args[2]), args[3], how["timeout"] - int(args[2]), read_stop(worker.dir)))
        done = call(function, *args, **how)
        if function == "svc_bot_enroll_exact":
            worker.asked()  # whatever comes between the asked start and the record's removal
        return done
    monkeypatch.setattr(worker.native, "call", native)
    worker.start = lambda expected=0: worker.call("fleet", "start", "--workers", expected=expected)
    return worker


def test_a_start_is_asked_for_and_then_watched_for_its_own_delay_too(worker):
    row = worker.start()["data"]["completed"][0]
    assert (row["bot"], row["state"], row["changed"], row["readiness"]) == ("worker", "running", True, "bridge_ready")
    assert [args[5:] for args in worker.native.enroll_args] == [("ask",)]
    # The stop record is gone before anyone waits, and the time runs from the asking.
    (ceiling, *rest), = worker.ready
    assert 40 < ceiling <= 70 and rest == ["private-fence", 30, None] and read_stop(worker.dir) is None
    assert [event["payload"]["event"] for event in worker.rows] == ["bot_started"]


def test_a_single_bots_start_is_as_ever(worker):
    assert worker.call("bot", "start", "worker")["data"]["state"] == "running"
    assert [args[5:] for args in worker.native.enroll_args] == [()]
    assert worker.ready[0][3] is not None and read_stop(worker.dir) is None


def test_a_bot_that_never_comes_up_is_one_that_should_run(worker):
    worker.native.readiness = "nothing"
    refused = worker.start(expected=6)
    assert refused["data"]["failed_bots"] == ["worker"] and worker.rows == []
    assert deliberate_stop(worker.dir, LABEL) is None and read_stop(worker.dir) is None


@pytest.mark.parametrize("mode", [stop_request.AFTER_STEP, stop_request.NOW])
def test_a_stop_pressed_right_after_the_start_was_asked_for_wins(worker, mode):
    """The start began earlier, so it takes nothing of this stop away, and the bot ends up stopped."""
    worker.asked = lambda: stop_request.ask(worker.root, LABEL, request_id="later", fleet="example", bot="worker",
                                            mode=mode, by="operator")
    assert worker.start()["data"]["completed"][0]["state"] == "skipped"
    assert worker.ready == [] and stop_request.read_request(worker.root, LABEL).request_id == "later"
    bot_stop.carry_out(root=worker.root, fleet="example", bot="worker")
    assert read_stop(worker.dir)["request_id"] == "later" and worker.native.actions == ["start", "stop"]
    assert worker.host.states[worker.native.target] == "not-found not-found inactive"


def test_a_start_takes_away_only_the_stop_record_that_it_undoes(worker):
    worker.asked = lambda: write_stop(worker.dir, by="operator", reason=None, request_id="later")
    worker.native.readiness = "nothing"
    worker.start(expected=6)
    assert read_stop(worker.dir)["request_id"] == "later"


def test_a_bot_whose_time_is_over_gets_one_more_look(worker, monkeypatch):
    watch = bot_operations.watch_start
    monkeypatch.setattr(fleet, "watch_start", lambda *, asked, **how: watch(asked=replace(asked, until=0), **how))
    worker.start()
    assert worker.ready[0][0] == 10


@pytest.mark.parametrize("together", [True, False])
@pytest.mark.parametrize("older", [True, False])
def test_a_stop_carried_out_since_the_press_stands_unless_it_was_asked_for_before(worker, monkeypatch, older, together):
    monkeypatch.setattr(fleet, "_TOGETHER", together)
    turn = bot_operations.set_bot_running

    def later(**how):
        """Another command has the lock first, and carries a stop out."""
        if older:
            bot_stop.carry_out(root=worker.root, fleet="example", bot="worker")
        else:
            turn(root=worker.root, fleet="example", bot="worker", running=False)
        return turn(**how)
    if older:
        stop_request.ask(worker.root, LABEL, request_id="older", fleet="example", bot="worker",
                         mode=stop_request.NOW, by="operator")
        stop_request.begin(worker.root, LABEL, request_id="older", mode=stop_request.NOW)
    monkeypatch.setattr(fleet, "set_bot_running", later)
    assert worker.start()["data"]["completed"][0]["state"] == ("running" if older else "skipped")
    assert (read_stop(worker.dir) is None) is older and len(worker.ready) == older


def test_an_update_that_has_the_bot_meanwhile_is_named(worker, monkeypatch):
    worker.asked = lambda: monkeypatch.setattr(bot_operations.planned_restart, "active", lambda *_a: {"by": "update"})
    with pytest.raises(fleet.FleetLifecycleError) as failed:
        fleet.set_fleet_running(root=worker.root, fleet="example", action="start", workers_only=True)
    assert "restarting for an update" in str(failed.value.__cause__) and worker.ready == []


def test_a_stop_carried_out_before_the_bots_turn_to_be_watched_leaves_it_down(worker, monkeypatch):
    watch = bot_operations.watch_start

    def later(**how):
        monkeypatch.setattr(fleet, "watch_start", watch)
        worker.native.session = "ready"
        bot_operations.set_bot_running(root=worker.root, fleet="example", bot="worker", running=False)
        return watch(**how)
    monkeypatch.setattr(fleet, "watch_start", later)
    assert worker.start()["data"]["completed"][0]["state"] == "skipped"
    assert worker.ready == [] and read_stop(worker.dir) is not None


@pytest.mark.parametrize("cold", [{"worker-b": "testing"}], indirect=True, ids=["team"])
def test_a_stop_that_meets_a_whole_team_on_its_way_up_stops_every_bot(worker, monkeypatch):
    """As from the page: the team's stop is written down, the start's process ends, and then every bot is stopped."""
    from claudlobby import fleet_stop
    bots, native, states, call = ("worker", "worker-b", "manager"), worker.native, worker.host.states, worker.native.call

    def observed(_root, _declarations, _adapter, target, installed):
        return SimpleNamespace(installed=(SimpleNamespace(path=str(installed)),) if installed.exists() else (),
                               properties=(("ActiveState", states[target].split()[-1]),))

    def several(function, *args, **how):
        if function in {"svc_bot_enroll_exact", "svc_bot_disenroll_exact"}:
            native.target = args[2]
        elif function == "svc_activation_bot_ready":
            fleet_stop.record_fleet_stop(root=worker.root, fleet="example")
            raise KeyboardInterrupt
        done = call(function, *args, **how)
        if function == "svc_bot_enroll_exact":
            states[args[2]] = "enabled loaded activating"
        return done
    monkeypatch.setattr(bot_operations, "_observed", observed)
    monkeypatch.setattr(native, "call", several)
    for bot in bots:
        (worker.root / "runtime/bots" / bot / "data").mkdir(exist_ok=True)
        worker.call("bot", "stop", bot, "--now")
    native.actions.clear()
    with pytest.raises(KeyboardInterrupt):
        fleet.set_fleet_running(root=worker.root, fleet="example", action="start")
    units = [f"com.example.{bot}.service" for bot in bots]
    assert [states[unit].split()[-1] for unit in units] == ["activating"] * 3

    done = fleet_stop.stop_fleet(root=worker.root, fleet="example", now=True)
    assert [(row.bot, row.state) for row in done.completed] == [(bot, "stopped") for bot in bots]
    assert native.actions == ["start"] * 3 + ["stop"] * 3
    assert [states[unit] for unit in units] == ["not-found not-found inactive"] * 3
    assert all(read_stop(worker.root / "runtime/bots" / bot) for bot in bots)
    assert not stop_request.any_on_record(worker.root)
