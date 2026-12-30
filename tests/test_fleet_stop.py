"""`fleet stop` lets every bot finish its step, the lead last (fleet_stop.py).

A lead (``manager``) and two workers over the fake computer of tests/test_bot_operations.py.
What one bot's own stop does is tests/test_bot_stop.py's: here it is a few lines (``Team.stop``).
A start is the real one.
"""
import json
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace

import pytest

from claudlobby import bot_operations, bot_stop, fleet_stop, planned_restart, stop_request, update_operation
from claudlobby.bot_operations import BotLifecycleError, BotLifecycleResult
from claudlobby.stop_record import read_stop, write_stop
from tests.conftest import constructed_env
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_bot_operations import _worker_cli

BOTS = ("worker", "worker-b", "manager")
pytestmark = pytest.mark.parametrize("cold", [{"worker-b": "testing"}], indirect=True, ids=["team"])


class Team:
    def __init__(self, worker):
        self.root, self.call, self.installation = worker.root, worker.call, worker.installation
        self.looks, self.fails, self.stopped = {}, {}, []
        self.real = bot_operations.set_bot_running
        for bot in BOTS:
            (self.dir(bot) / "data").mkdir(exist_ok=True)
            (self.dir(bot) / "data/.observed").touch()

    def dir(self, bot):
        return self.root / "runtime/bots" / bot

    def request(self, bot):
        return stop_request.read_request(self.root, f"com.example.{bot}")

    def waits(self):
        return {bot: self.request(bot).waits_for for bot in BOTS if self.request(bot)}

    def down(self):
        return [bot for bot in BOTS if read_stop(self.dir(bot)) is not None]

    def stop(self, *, bot, running, _request_id=None, **how):
        """bot_operations.set_bot_running, as far as a stop goes."""
        if running:
            return self.real(bot=bot, running=True, **how)
        if bot in self.fails:
            raise self.fails[bot]
        label, look = f"com.example.{bot}", self.looks.get(bot)
        standing = self.request(bot)
        if look and not standing.begun and standing.mode == stop_request.AFTER_STEP:
            stop_request.looked(self.root, label, request_id=_request_id, waits_for=look)
            return BotLifecycleResult("example", bot, None, label, "stopping", False, "not_checked", waits_for=look)
        begun = stop_request.begin(self.root, label, request_id=_request_id, mode=standing.mode)
        write_stop(self.dir(bot), by=begun.by, reason=None, request_id=begun.request_id)
        stop_request.withdraw(self.root, label)
        self.stopped.append(bot)
        return BotLifecycleResult("example", bot, None, label, "stopped", True, "not_running")

    def minute(self):
        """keepalive-all's pass, which has no order of its own."""
        for bot in sorted(BOTS):
            if self.request(bot):
                self.call("bot", "stop", bot, "--carry-out")

    def as_lead(self, monkeypatch):
        for name, value in {"FLEET_NAME": "example", "BOT_ID": "manager", "FLEET_ROOT": self.root,
                            "BOT_DIR": self.dir("manager"), "CLAUDLOBBY_ROOT": self.root,
                            "CLAUDLOBBY_INSTALLATION": self.installation.directory}.items():
            monkeypatch.setenv(name, str(value))


@pytest.fixture
def team(cold, monkeypatch, capsys):  # noqa: F811
    team = Team(_worker_cli(cold, monkeypatch, capsys))
    monkeypatch.setattr(bot_operations, "set_bot_running", team.stop)
    return team


def _states(result):
    return {row["bot"]: (row["state"], row["waits_for"]) for row in result["data"]["completed"]}


def _outcomes(result):
    return {row["bot"]: row["outcome"] for row in result["data"]["bots"]}


def test_an_idle_team_stops_in_the_same_call_the_lead_last(team):
    assert _states(team.call("fleet", "stop")) == dict.fromkeys(BOTS, ("stopped", None))
    assert team.stopped == list(BOTS) and team.waits() == {}


def test_a_busy_bot_holds_up_only_the_lead_which_still_takes_messages(team):
    team.looks["worker"] = "step"
    asked = team.call("fleet", "stop")
    assert _states(asked) == {"worker": ("stopping", "step"), "worker-b": ("stopped", None),
                              "manager": ("stopping", "team")}
    assert not stop_request.takes_nothing_new(team.root, team.dir("manager"))
    assert stop_request.takes_nothing_new(team.root, team.dir("worker"))
    team.minute()
    assert team.stopped == ["worker-b"] and team.waits() == {"worker": "step", "manager": "team"}
    team.looks = {"manager": "step"}  # the last report has just reached it
    team.minute()
    team.minute()
    assert team.stopped == ["worker-b", "worker"] and team.waits() == {"manager": "step"}
    assert stop_request.takes_nothing_new(team.root, team.dir("manager"))
    team.looks = {}
    team.minute()
    assert team.stopped == ["worker-b", "worker", "manager"] and team.waits() == {}


def test_what_a_person_reads(team, capsys):
    from claudlobby.__main__ import main
    team.looks["worker"] = "step"
    assert main(["--root", str(team.root), "fleet", "stop"]) == 0
    said = capsys.readouterr().out
    assert "example/manager" in said and "stopping after its team" in said and "it goes last" in said
    assert "run fleet stop --now" in said and "run fleet stop --cancel" in said
    assert main(["--root", str(team.root), "fleet", "stop", "--cancel"]) == 0
    said = capsys.readouterr().out
    assert "example/worker: its stop is taken back; it keeps running." in said
    assert "example/worker-b: already stopped, and it stays so. fleet start brings it back." in said


def test_now_stops_everyone_at_once_also_over_a_stop_that_waits(team):
    team.looks = dict.fromkeys(BOTS, "step")
    team.call("fleet", "stop")
    assert team.stopped == []
    assert _states(team.call("fleet", "stop", "--now")) == dict.fromkeys(BOTS, ("stopped", None))
    assert team.stopped == list(BOTS) and team.waits() == {}
    with pytest.raises(SystemExit, match="2"):
        team.call("fleet", "stop", "--now", "--cancel")


def test_cancel_takes_back_every_stop_that_waits_and_names_each_bot(team):
    """Also the one that somebody pressed for one bot before the team's."""
    team.looks = {"worker": "step"}
    team.call("bot", "stop", "worker")
    team.call("fleet", "stop")
    assert _outcomes(team.call("fleet", "stop", "--cancel")) == {
        "worker": "kept", "worker-b": "stopped", "manager": "kept"}
    assert team.waits() == {} and team.stopped == ["worker-b"]
    assert _outcomes(team.call("fleet", "stop", "--cancel")) == {
        "worker": "running", "worker-b": "stopped", "manager": "running"}
    team.call("fleet", "stop")
    stop_request.begin(team.root, "com.example.worker", request_id=team.request("worker").request_id,
                       mode=stop_request.AFTER_STEP)
    assert _outcomes(team.call("fleet", "stop", "--cancel")) == {
        "worker": "begun", "worker-b": "stopped", "manager": "kept"}


@pytest.mark.parametrize("how, answer", [(("bot", "start", "worker"), "stop_withdrawn"),
                                         (("bot", "stop", "worker", "--cancel"), "outcome")])
def test_a_worker_that_runs_on_keeps_the_lead_and_the_answer_says_so(team, capsys, how, answer):
    from claudlobby.__main__ import main
    team.looks = {"worker": "step", "worker-b": "step"}
    team.call("fleet", "stop")
    data = team.call(*how)["data"]
    assert data["lead_kept"] == "manager" and data[answer]
    assert team.waits() == {"worker-b": "step"}, "the other worker still stops"
    team.call("fleet", "stop")
    assert main(["--root", str(team.root), *how]) == 0
    assert "manager was to stop after its team; it keeps running too, because worker does." in capsys.readouterr().out
    team.looks = {}
    team.minute()
    assert team.stopped == ["worker-b"]


def test_a_start_that_fails_leaves_the_leads_stop_alone(team, monkeypatch):
    team.looks = {"worker": "step", "worker-b": "step"}
    team.call("fleet", "stop")

    def broken(*_args, **_kwargs):
        raise BotLifecycleError("this bot cannot start")
    monkeypatch.setattr(bot_operations, "_current_bot_binding", broken)
    team.call("bot", "start", "worker", expected=4)
    assert team.request("manager").team


def test_a_team_stop_pressed_again_beats_what_was_older(team):
    """A start, a cancel or a look that began before it takes the lead's newer stop from nobody."""
    team.looks = dict.fromkeys(BOTS, "step")
    team.call("fleet", "stop")
    before = team.request("manager").asked_ns
    team.call("fleet", "stop")
    destination, _ = bot_operations.resolve_operation_scope(root=team.root, fleet="example")
    assert bot_operations.keep_lead(destination, "worker", by="operator", asked_ns=before) is None
    assert team.request("manager").team
    assert bot_operations.keep_lead(destination, "worker", by="operator", asked_ns=time.time_ns()) == "manager"


def test_keeping_only_the_workers_says_that_the_lead_stays_too(team, capsys):
    from claudlobby.__main__ import main
    team.looks = {"worker": "step"}
    team.call("fleet", "stop")
    kept = team.call("fleet", "stop", "--workers", "--cancel")
    assert _outcomes(kept) == {"worker": "kept", "worker-b": "stopped"} and kept["data"]["lead_kept"] == "manager"
    team.call("fleet", "stop")
    assert main(["--root", str(team.root), "fleet", "stop", "--workers", "--cancel"]) == 0
    assert "manager was to stop after its team; it keeps running too." in capsys.readouterr().out
    assert team.waits() == {}


def test_a_stop_pressed_for_the_lead_itself_is_not_taken_back_with_the_teams(team):
    team.looks = dict.fromkeys(BOTS, "step")
    team.call("fleet", "stop")
    assert team.call("bot", "stop", "manager")["data"]["waits_for"] == "step"
    assert "lead_kept" not in team.call("bot", "start", "worker")["data"]
    assert team.waits()["manager"] == "step"
    team.call("fleet", "stop")
    assert team.waits()["manager"] == "step", "the team's stop does not put it behind its team again"


def test_a_bot_new_in_the_team_keeps_the_lead_at_the_next_minute(team):
    team.looks = {"worker": "step"}
    team.call("fleet", "stop")
    (team.dir("worker-b") / "data/.stopped").unlink()  # as a bot added since: no stop made, none on record
    team.minute()
    assert team.waits() == {"worker": "step"} and "manager" not in team.stopped


def test_a_bot_that_cannot_stop_holds_up_no_other_and_the_answer_names_it(team):
    team.fails["worker"] = BotLifecycleError("private detail", unavailable=True)
    refused = team.call("fleet", "stop", expected=6)
    assert "a stop did not work for worker" in refused["error"]["message"]
    assert "private detail" not in json.dumps(refused)
    assert team.stopped == ["worker-b"] and refused["data"]["failed_bot"] == "worker"
    assert refused["data"]["failed_bots"] == ["worker"]
    assert _states(refused)["manager"] == ("stopping", "team")
    assert "every minute" in refused["error"]["message"]
    team.fails = {}
    team.minute()
    team.minute()
    assert team.stopped == ["worker-b", "worker", "manager"]


@pytest.mark.parametrize("breaks_at", ["worker-b", "manager"])
def test_a_stop_that_cannot_be_recorded_for_all_is_recorded_for_none(team, monkeypatch, breaks_at):
    team.looks = {"worker": "step"}
    team.call("bot", "stop", "worker")
    ask = stop_request.ask

    def full(root, label, **how):
        if how["bot"] == breaks_at:
            raise OSError(28, "No space left on device")
        return ask(root, label, **how)
    monkeypatch.setattr(stop_request, "ask", full)
    refused = team.call("fleet", "stop", expected=6)
    assert refused["error"]["message"].count("nothing was stopped") == 1
    assert team.waits() == {"worker": "step"} and team.stopped == [], "the stop pressed earlier stays"


def test_a_run_that_is_ended_while_it_records_leaves_no_half_team_to_stop(team, monkeypatch):
    ask = stop_request.ask

    def ended(root, label, **how):
        if how["bot"] == "manager":
            raise KeyboardInterrupt
        return ask(root, label, **how)
    monkeypatch.setattr(stop_request, "ask", ended)
    with pytest.raises(KeyboardInterrupt):
        fleet_stop.record_fleet_stop(root=team.root, fleet="example")
    assert team.waits() == {} and team.stopped == []


def test_the_lead_stops_its_workers_and_never_undoes_or_hurries_a_persons_stop(team, monkeypatch):
    team.looks = {"worker": "step"}
    team.call("fleet", "stop")
    team.as_lead(monkeypatch)
    call = lambda *how, expected=0: team.call(*how, expected=expected, use_root=False)  # noqa: E731
    assert "requires --workers" in call("fleet", "stop", expected=4)["error"]["message"]
    assert _outcomes(call("fleet", "stop", "--workers", "--cancel")) == {"worker": "refused", "worker-b": "stopped"}
    call("fleet", "stop", "--workers", "--now", expected=4)
    assert team.waits() == {"worker": "step", "manager": "team"} and team.request("worker").mode == "after_step"
    refused = call("bot", "start", "worker-b", expected=4)
    assert "a person asked for this team to stop" in refused["error"]["message"]
    assert team.request("manager").team and "worker-b" in team.down()


def test_the_lead_takes_back_its_own_stop_of_its_workers(team, monkeypatch):
    team.looks = {"worker": "step"}
    team.as_lead(monkeypatch)
    asked = team.call("fleet", "stop", "--workers", use_root=False)
    assert _states(asked) == {"worker": ("stopping", "step"), "worker-b": ("stopped", None)}
    assert team.request("manager") is None
    assert _outcomes(team.call("fleet", "stop", "--workers", "--cancel", use_root=False)) == {
        "worker": "kept", "worker-b": "stopped"}


def test_the_shell_reads_the_same_waiting_lead(team):
    team.looks = {"worker": "step"}
    team.call("fleet", "stop")
    library = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/lib-common.sh"

    def shell(command):
        return subprocess.run(["/bin/bash", "-c", f'. "{library}"; {command}'], timeout=30,
                              env=constructed_env(CLAUDLOBBY_ROOT=team.root, HOME=team.root)).returncode == 0

    def stopping(bot):
        return shell(f"stop_is_waiting com.example.{bot}")
    assert stopping("worker") and not stopping("manager") and not stopping("worker-b")
    # What would restart a bot leaves the waiting lead alone too.
    assert [shell(f'bot_is_stopping "{team.dir(bot)}"') for bot in BOTS] == [True, False, True]
    team.looks = {"manager": "step"}
    team.minute()
    team.minute()
    assert stopping("manager")


# ---- an update meets a stop that waits ----

def _update(team, phase="restore", **progress):
    """The update's own record, with every bot of the team taken down by it."""
    rows = {f"com.example.{bot}": {"stop": "done", **progress, "intent": {
        "bot_binding": [str(team.dir(bot)), f"com.example.{bot}", "/private"], "disposition": "running",
        "declaration": {"scope": "bot", "fleet": "example", "bot": bot}}} for bot in BOTS}
    record = {"schema": 1, "phase": phase, "maintenance": False, "request_id": "update", "consumers": rows}
    (team.root / "state/update.json").write_text(json.dumps(record))
    saved = []
    return SimpleNamespace(root=team.root, load=lambda: record, save=saved.append), record


def _restore(team, monkeypatch, store, order=BOTS):
    destination, _ = bot_operations.resolve_operation_scope(root=team.root, fleet="example")
    monkeypatch.setattr(update_operation, "_fleets", lambda *_: {"example": destination})
    for bot in order:
        update_operation._asked_to_stop(store, f"com.example.{bot}", None)
    return [bot for bot in BOTS if store.load()["consumers"][f"com.example.{bot}"].get("stop_asked")]


@pytest.mark.parametrize("hours", [0, 2])
def test_a_team_stop_waits_for_an_update_however_long_it_takes(team, hours):
    _update(team)
    for bot in BOTS:
        planned_restart.write_marker(team.dir(bot), request_id="update", reason="update",
                                     now=time.time() - hours * 3600)
    assert _states(team.call("fleet", "stop")) == {
        "worker": ("stopping", "update"), "worker-b": ("stopping", "update"), "manager": ("stopping", "team")}
    team.minute()
    assert team.stopped == []


@pytest.mark.parametrize("order", [BOTS, tuple(reversed(BOTS))])
def test_an_update_never_brings_back_a_team_that_was_asked_to_stop(team, monkeypatch, order):
    team.looks = dict.fromkeys(BOTS, "step")
    team.call("fleet", "stop")
    store, record = _update(team)
    assert _restore(team, monkeypatch, store, order) == list(BOTS)
    assert all(team.request(bot).begun for bot in BOTS)
    for row in record["consumers"].values():
        row["restore"] = "done"
    record["phase"] = "done"
    (team.root / "state/update.json").write_text(json.dumps(record))
    team.minute()
    assert sorted(team.down()) == sorted(BOTS) and team.waits() == {}


def test_a_lead_whose_team_cannot_be_read_stays_down_and_the_update_goes_on(team, monkeypatch):
    team.looks = dict.fromkeys(BOTS, "step")
    team.call("fleet", "stop")
    store, record = _update(team)
    monkeypatch.setattr(update_operation, "_fleets", lambda *_: {})
    update_operation._asked_to_stop(store, "com.example.manager", None)
    assert record["consumers"]["com.example.manager"]["stop_asked"] and team.request("manager").begun

    def broken(*_):
        raise RuntimeError("private")
    monkeypatch.setattr(stop_request, "read_request", broken)
    update_operation._asked_to_stop(store, "com.example.worker", None)
    assert "stop_asked" not in record["consumers"]["com.example.worker"]


def test_a_start_of_a_bot_the_update_leaves_down_says_when_to_start_it(team, monkeypatch):
    team.looks = dict.fromkeys(BOTS, "step")
    team.call("fleet", "stop")
    store, _ = _update(team)
    _restore(team, monkeypatch, store)
    refused = team.call("bot", "start", "worker", expected=4)
    assert "start it when the update is done" in refused["error"]["message"]
    assert team.request("worker").begun and team.request("manager").begun


def test_a_stop_pressed_after_a_restore_was_cut_off_still_leaves_the_bot_down(team, monkeypatch):
    team.looks = dict.fromkeys(BOTS, "step")
    store, _ = _update(team, restore="files")
    team.call("fleet", "stop")
    assert _restore(team, monkeypatch, store) == list(BOTS)


def test_an_update_brings_the_lead_back_when_one_of_its_bots_runs_on(team, monkeypatch):
    team.looks = dict.fromkeys(BOTS, "step")
    team.call("fleet", "stop")
    stop_request.request_path(team.root, "com.example.worker-b").unlink()  # added by this update
    store, _ = _update(team)
    assert _restore(team, monkeypatch, store) == ["worker"]
    assert set(team.waits()) == {"worker"}


def test_a_new_team_beside_a_stopping_one_starts_and_the_other_stays_down(team, monkeypatch):
    """`fleet add` runs as an update: every bot already here goes down for it, the new team's come up."""
    team.looks = dict.fromkeys(BOTS, "step")
    team.call("fleet", "stop")
    store, record = _update(team)
    record["consumers"]["com.second.lead"] = {"intent": {
        "bot_binding": [str(team.root / "second/lead"), "com.second.lead", "/private"], "disposition": "running",
        "kind": "added", "declaration": {"scope": "bot", "fleet": "second", "bot": "lead"}}}
    update_operation._asked_to_stop(store, "com.second.lead", None)
    assert "stop_asked" not in record["consumers"]["com.second.lead"]
    assert _restore(team, monkeypatch, store) == list(BOTS)


def test_an_update_starts_a_bot_without_a_stop_and_one_already_brought_back(team, monkeypatch):
    store, _ = _update(team)
    assert _restore(team, monkeypatch, store) == []
    team.looks = dict.fromkeys(BOTS, "step")
    team.call("fleet", "stop", expected=0)
    store, _ = _update(team, restore="done")
    assert _restore(team, monkeypatch, store) == [] and not team.request("worker").begun


def test_a_bot_the_update_has_not_touched_yet_or_has_brought_back_is_not_held(team):
    for progress, held in (({"stop": None}, False), ({}, True), ({"stop": None, "park": "x"}, True),
                           ({"restore": "files"}, True), ({"restore": "done"}, False)):
        _update(team, **progress)
        assert planned_restart.holding(team.dir("worker"), team.root) is held, progress
    _update(team, phase="done")
    assert not planned_restart.holding(team.dir("worker"), team.root)


def test_a_stop_folder_others_can_change_says_what_to_run(team):
    team.looks = dict.fromkeys(BOTS, "step")
    team.call("fleet", "stop")
    folder = stop_request.request_path(team.root, "com.example.worker").parent
    folder.chmod(0o775)
    for words in (("--cancel",), ()):
        refused = team.call("fleet", "stop", *words, expected=6)["error"]
        assert "run chmod 700 on it" in refused["message"]
    folder.chmod(0o700)
    assert set(team.waits()) == set(BOTS)


@pytest.mark.parametrize("error", [stop_request.StopRequestError("the stop request cannot be read"),
                                   PermissionError(13, "no")], ids=["unreadable", "refused by the system"])
def test_one_stop_nobody_can_take_back_does_not_hold_up_the_others(team, monkeypatch, error):
    team.looks = dict.fromkeys(BOTS, "step")
    team.call("fleet", "stop")
    real = stop_request.cancel

    def cancel(root, label, **how):
        if label == "com.example.worker":
            raise error
        return real(root, label, **how)
    monkeypatch.setattr(stop_request, "cancel", cancel)
    refused = team.call("fleet", "stop", "--workers", "--cancel", expected=6)
    said = refused["error"]["message"]
    assert "not taken back for worker: " in said and "taken back for worker-b; manager was to stop" in said
    assert _outcomes(refused) == {"worker": "failed", "worker-b": "kept"} and refused["data"]["lead_kept"] == "manager"
    assert set(team.waits()) == {"worker"}


@pytest.mark.parametrize("words", [(), ("--now",)])
def test_an_update_that_has_not_reached_the_bots_holds_no_stop(team, words):
    """It may prepare for long, or stay unfinished there; it accepts the stop when it gets to the bot."""
    _update(team, phase="prepare", stop=None)
    assert team.call("bot", "stop", "worker", *words)["data"]["state"] == "stopped"
    assert team.stopped == ["worker"]
