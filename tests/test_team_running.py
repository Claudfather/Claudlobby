"""A team stopped from the workspace, its stop taken back, or started again (plane/team_running.py).

The team is tests/test_fleet_stop.py's: a lead (``manager``) and two workers on a real configuration, with
real stops on record. What a stop itself does is tested there; here it is what a person is asked and told.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from types import SimpleNamespace
import time

import pytest

from claudlobby import fleet_stop, stop_request
from claudlobby.standalone import installation
from claudlobby.__main__ import main
from claudlobby.bot_operations import BotLifecycleError
from claudlobby.commands import host_owner_setup as guide, operator_context
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.config_plan import PlanError
from claudlobby.plane import sampler, team_answer, team_running
from claudlobby.plane.owner_access import AccessDenied, AccessUnavailable
from tests import test_team_run as team_run
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_fleet_stop import BOTS, team  # noqa: F401

pytestmark = pytest.mark.parametrize("cold", [{"worker-b": "testing"}], indirect=True, ids=["team"])
IDLE = dict.fromkeys(BOTS, "none")


class Pressed:
    """The website's presses on one team: the run of each, with what the person says to its card."""

    def __init__(self, team, package, monkeypatch):  # noqa: F811
        self.team, self.package, self.owner, self.steps = team, package, ("owner", "binding"), dict(IDLE)
        self.up = set()  # the bots whose session answers a look; the others' looks say nothing
        self.access = SimpleNamespace(root=team.root, _now=time.time)
        monkeypatch.setattr(team_answer, "_owner", lambda access: self.owner)
        monkeypatch.setattr(team_running, "step", lambda marks, pane, now: self.steps[pane["bot"]])
        monkeypatch.setattr(sampler, "look_once", lambda root, panes: [
            {**pane, "status": "up" if pane["bot"] in self.up else "sampling"} for pane in panes])
        self.gate = []  # this test process has no unit of its own to prove
        monkeypatch.setattr(operator_context, "require_operator_context", self.gate.append)
        team_run._linux(monkeypatch)

    def run(self, do, *, now=False, fleet="example", state="started", ssh=None, **channel):
        self.channel = team_run.Channel(answer=now, **channel)
        return self.over({"fleet": fleet, "do": do}, self.channel, state=state, ssh=ssh)

    def over(self, asked, consent, *, state="started", ssh=None):
        return guide._team_running_run(SimpleNamespace(root=self.team.root), self.access, self.package, state,
                                       asked, consent=consent, ssh=ssh).data

    def refuses(self, code, do="stop", **how):
        with pytest.raises(StdioRefused) as refused:
            self.run(do, **how)
        assert refused.value.code == code

    @property
    def card(self):
        assert self.channel.cards == ["start_again" if "now" not in self.channel.scopes[0] else "stop_team"]
        return self.channel.scopes[0]


@pytest.fixture
def press(cold, team, monkeypatch):  # noqa: F811
    return Pressed(team, cold[3].package, monkeypatch)


def _said(answer):
    return answer["state"], {row["bot"]: (row["state"], row["waits_for"]) for row in answer["bots"]}


ALL_DOWN = "team_stopped", dict.fromkeys(BOTS, ("stopped", None))


def test_the_card_names_every_bot_and_a_no_writes_nothing(press):
    press.steps["worker"], press.steps["worker-b"] = "running", "cant_tell"
    press.refuses("declined", decline=True)
    assert tuple(sorted(press.card)) == team_running.CARD_KEYS
    assert all(tuple(sorted(bot)) == team_running.BOT_KEYS for bot in press.card["bots"])
    assert press.card["fleet"] == "example" and press.card["now"] is False
    assert press.channel.expiries == [press.card["expires_at"]]
    assert press.card["bots"] == [
        {"bot": "worker", "lead": False, "state": "running", "step": "running"},
        {"bot": "worker-b", "lead": False, "state": "running", "step": "cant_tell"},
        {"bot": "manager", "lead": True, "state": "running", "step": "none"}]
    assert press.team.waits() == {} and press.team.stopped == []


def test_an_idle_team_is_down_in_the_answer_and_asked_again_it_says_so_without_a_card(press):
    assert _said(press.run("stop")) == ALL_DOWN
    assert press.team.stopped == list(BOTS)
    for do in ("stop", "stop_now"):
        assert _said(press.run(do)) == ALL_DOWN and press.channel.cards == []
    press.refuses("none_waiting", "keep")


def test_a_bot_in_the_middle_of_a_step_finishes_it_and_the_team_is_stopping_until_then(press):
    press.team.looks["worker"] = "step"
    stopping = "team_stopping", {"worker": ("stopping", "step"), "worker-b": ("stopped", None),
                                 "manager": ("stopping", "team")}
    assert _said(press.run("stop")) == stopping
    # Pressed again, also from another browser: nothing is left to approve.
    assert _said(press.run("stop")) == stopping and press.channel.cards == []
    # Stop now is something else to approve: its card offers only that, and says who is down already.
    press.steps["worker"] = "running"
    assert _said(press.run("stop_now", now=True)) == ALL_DOWN
    assert press.card["now"] is True
    assert [(bot["bot"], bot["state"], bot["step"]) for bot in press.card["bots"]] == [
        ("worker", "stopping", "running"), ("worker-b", "stopped", "none"), ("manager", "stopping", "none")]


def test_the_one_card_can_cut_off_the_bots_at_once(press):
    press.team.looks = dict.fromkeys(BOTS, "step")
    assert _said(press.run("stop", now=True)) == ALL_DOWN
    assert press.card["now"] is False


@pytest.mark.parametrize("at", BOTS)
def test_a_stop_now_that_dies_at_any_bot_leaves_nobody_running_on(press, at):
    press.team.looks = dict.fromkeys(BOTS, "step")
    down, left = BOTS[:BOTS.index(at)], BOTS[BOTS.index(at):]
    press.team.fails[at] = KeyboardInterrupt()  # the line broke, or the run was ended
    with pytest.raises(KeyboardInterrupt):
        press.run("stop", now=True)
    assert press.team.stopped == list(down)
    assert {bot: press.team.request(bot).mode for bot in left} == {
        bot: stop_request.NOW if bot == at else stop_request.AFTER_STEP for bot in left}
    # Asked again it says who is down and who isn't, and the every-minute job ends it without anybody.
    answer = press.run("stop")
    assert answer["state"] == "team_stopping" and press.channel.cards == []
    assert {row["bot"]: row["state"] for row in answer["bots"]} == {
        bot: "stopped" if bot in down else "stopping" for bot in BOTS}
    press.team.fails, press.team.looks = {}, {}
    for _ in BOTS:
        press.team.minute()
    assert sorted(press.team.stopped) == sorted(BOTS) and press.team.waits() == {}


def test_a_stop_now_stops_each_bot_once_and_a_cut_after_its_record_is_no_refusal(press, monkeypatch):
    press.run("stop", now=True)
    assert press.team.stopped == list(BOTS)
    for bot in BOTS:
        (press.team.dir(bot) / "data/.stopped").unlink()  # started again

    def unread(**how):
        raise fleet_stop.FleetLifecycleError("private detail")
    monkeypatch.setattr(fleet_stop, "stop_fleet", unread)
    with pytest.raises(AccessUnavailable):
        press.run("stop", now=True)
    assert set(press.team.waits()) == set(BOTS)


def test_a_bot_whose_session_answers_runs_whatever_its_stop_on_record_says(press):
    press.run("stop")
    press.up, press.steps["worker"] = {"worker"}, "running"
    for do in ("stop", "stop_now"):
        press.refuses("declined", do, decline=True)
        assert [(bot["bot"], bot["state"], bot["step"]) for bot in press.card["bots"]] == [
            ("worker", "running", "running"), ("worker-b", "stopped", "none"), ("manager", "stopped", "none")]


def test_a_bot_that_cannot_stop_is_named_and_the_others_go_on(press):
    press.team.fails["worker"] = BotLifecycleError("private detail", unavailable=True)
    assert _said(press.run("stop")) == ("team_stopping", {"worker": ("failed", None), "worker-b": ("stopped", None),
                                                          "manager": ("stopping", "team")})


def test_a_configuration_nobody_can_read_is_not_a_team_that_is_gone(press):
    (press.team.root / "state/config.json").write_bytes(b"{")
    with pytest.raises(PlanError):
        press.run("stop")


def test_a_stop_that_cannot_be_written_down_stops_nobody(press, monkeypatch):
    def full(*_args, **_how):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(stop_request, "ask", full)
    for now in (False, True):
        press.refuses("not_recorded", now=now)
        assert press.team.stopped == []


def test_a_stop_on_record_that_nobody_can_read_is_asked_for_again(press):
    press.team.looks["worker"] = "step"
    press.run("stop")
    path = next(path for path in (press.team.root / "state").rglob("*") if path.is_file()
                and "com.example.worker" in path.name and "worker-b" not in path.name and b"after_step" in path.read_bytes())
    path.write_bytes(b"{")
    assert _said(press.run("stop"))[1]["worker"] == ("stopping", "step")
    assert [bot["state"] for bot in press.card["bots"]] == ["running", "stopped", "stopping"]


def test_keep_takes_back_what_waits_with_no_card_and_names_who_is_down(press):
    press.team.looks["worker"] = "step"
    press.run("stop")
    assert _said(press.run("keep")) == ("team_kept", {"worker": ("kept", None), "worker-b": ("stopped", None),
                                                      "manager": ("kept", None)})
    assert press.channel.cards == [] and press.team.waits() == {}
    press.refuses("none_waiting", "keep")
    # What still runs can be stopped again, and only that is left to approve.
    press.refuses("declined", decline=True)
    assert [bot["state"] for bot in press.card["bots"]] == ["running", "stopped", "running"]


def test_keep_says_which_stop_it_could_not_take_back(press, monkeypatch):
    from claudlobby import bot_stop
    press.team.looks = dict.fromkeys(BOTS, "step")
    press.run("stop")
    real = bot_stop.cancel_stop

    def broken(*, bot, **how):
        if bot == "worker":
            raise OSError(5, "private detail")
        return real(bot=bot, **how)
    monkeypatch.setattr(bot_stop, "cancel_stop", broken)
    assert _said(press.run("keep"))[1] == {"worker": ("failed", None), "worker-b": ("kept", None),
                                           "manager": ("kept", None)}
    monkeypatch.setattr(fleet_stop, "cancel_fleet_stop", lambda **_: (_ for _ in ()).throw(
        fleet_stop.FleetLifecycleError("private detail")))
    with pytest.raises(AccessUnavailable) as unknown:
        press.run("keep")
    assert "private detail" not in str(unknown.value)


@pytest.mark.parametrize("change", ["owner", "binding", "signed-out", "configuration"])
def test_a_yes_to_what_has_changed_meanwhile_stops_nothing(press, monkeypatch, change):
    def during():
        if change == "configuration":
            path = press.team.root / "state/config.json"
            path.write_bytes(path.read_bytes().replace(b'"worker-b"', b'"worker-c"'))
        elif change == "signed-out":
            def denied(access):
                raise AccessDenied("setup_denied")
            team_answer._owner = denied  # the fixture's own patch is undone after the test
        else:
            press.owner = ("another", "binding") if change == "owner" else ("owner", "another")
    press.refuses("preview_lapsed", during=during)
    assert press.team.waits() == {} and press.team.stopped == []


def test_refusals_before_any_card_and_their_order(press, monkeypatch):
    from claudlobby import git_update
    monkeypatch.setattr(git_update, "read_update", lambda installation: {"phase": "quiesce"})
    press.refuses("not_here", ssh=object(), state="ready", fleet="other")
    press.refuses("not_started", state="ready", fleet="other")
    assert press.gate == []
    for do in team_running.DO:
        press.refuses("no_team", do, fleet="other")
    assert press.gate == [press.team.root] * 4
    press.refuses("busy")
    press.refuses("none_waiting", "keep")
    monkeypatch.setattr(git_update, "read_update", lambda installation: (_ for _ in ()).throw(git_update.UpdateError("x")))
    press.refuses("busy")
    press.refuses("busy", "start")
    monkeypatch.setattr(git_update, "read_update", lambda installation: {"phase": "done"})
    press.refuses("declined", decline=True)
    for do in ("restart", None):
        press.refuses("invalid_request", do)

    def denied(access):
        raise AccessDenied("setup_denied")
    monkeypatch.setattr(team_answer, "_owner", denied)
    press.refuses("setup_denied", fleet="other")
    assert press.team.waits() == {} and press.team.stopped == []


def test_an_update_that_runs_hides_no_stop_that_is_on_its_way(press, monkeypatch):
    from claudlobby import git_update
    press.team.looks["worker"] = "step"
    press.run("stop")
    monkeypatch.setattr(git_update, "read_update", lambda installation: {"phase": "quiesce"})
    assert _said(press.run("stop"))[0] == "team_stopping" and press.channel.cards == []
    press.refuses("busy", "stop_now")
    assert _said(press.run("keep"))[0] == "team_kept"


@pytest.fixture
def starts(press, monkeypatch, tmp_path):  # noqa: F811
    """The start's own process: a stand-in that says how it was started, and runs until it is told to end."""
    stand_in, end = tmp_path / "stand-in", tmp_path / "end"

    def does(*lines):
        """What it does once it has said that, instead of only running on."""
        stand_in.write_text(says + "\n".join(lines) + "\n" + runs_on)
    says = "\n".join([
        f"#!{sys.executable}", "import json, os, signal, sys, time", "fds = []",
        "for fd in range(256):",
        "    try:",
        "        info = os.fstat(fd)",
        "    except OSError:",
        "        continue",
        "    fds.append([info.st_dev, info.st_ino])",
        "print(json.dumps({'argv': sys.argv[1:], 'fds': fds, 'cwd': os.getcwd(), 'umask': os.umask(0),",
        "                  'leader': os.getsid(0) == os.getpid()}), flush=True)", ""])
    runs_on = f"while not os.path.exists({str(end)!r}):\n    time.sleep(0.02)\n"
    does()
    stand_in.chmod(0o700)
    monkeypatch.setattr(installation, "_entry_python", lambda _installation: (stand_in, b""))
    log = press.team.root / "state/team-start-example.log"

    def waits(true):
        deadline = time.monotonic() + 30
        while not true():
            assert time.monotonic() < deadline
            time.sleep(0.02)

    def ends():
        end.touch()
        waits(lambda: team_running._starting(press.team.root) is None)
        end.unlink()
    yield SimpleNamespace(ends=ends, log=log, does=does, waits=waits, process=lambda: int(
        (press.team.root / "state" / team_running.ALIVE).read_text().split("\n")[1]), says=lambda: (
            waits(lambda: log.read_text().endswith("\n")), json.loads(log.read_text()))[1])
    end.touch()


def _another_team_starts(root):
    """As if a start of another team were under way here."""
    alive = team_running._private(root, team_running.ALIVE, os.O_RDWR | os.O_CREAT)
    assert not team_running._held(alive, team_running.fcntl.LOCK_EX)
    os.pwrite(alive, b"other", 0)
    return alive


STARTING = {"state": "team_starting", "fleet": "example"}


def test_a_start_runs_the_command_in_a_process_that_holds_nothing_of_the_page(press, starts, monkeypatch):
    press.run("stop")
    channel, other = os.pipe()  # the page's line
    os.set_inheritable(channel, True)
    try:
        assert press.run("start") == STARTING
        said = starts.says()
    finally:
        os.close(channel)
        os.close(other)
    assert tuple(sorted(press.card)) == team_running.START_KEYS
    assert press.card["bots"] == [{"bot": bot, "lead": bot == "manager", "state": "stopped"} for bot in BOTS]
    assert all(tuple(sorted(bot)) == team_running.START_BOT_KEYS for bot in press.card["bots"])
    assert press.channel.expiries == [press.card["expires_at"]]
    cli = press.package.installation.cli
    assert said["argv"] == ["-I", "-S", "-B", str(cli), "--root", str(press.team.root), "--fleet", "example",
                            "fleet", "start"]
    alive = press.team.root / "state/team-start.alive"
    null, log, held = (os.stat(path) for path in (os.devnull, starts.log, alive))
    assert said["fds"] == [[file.st_dev, file.st_ino] for file in (null, log, log, held)]
    assert log.st_mode & 0o777 == held.st_mode & 0o777 == 0o600
    assert said["cwd"] == "/" and said["umask"] == 0o077 and said["leader"] is True
    # What the launcher then runs is the ordinary command.
    asked = []

    def ordinary(**how):
        asked.append(how)
        raise fleet_stop.FleetLifecycleError("far enough")
    monkeypatch.setattr("claudlobby.fleet_operations.set_fleet_running", ordinary)
    assert main(said["argv"][4:]) != 0
    assert asked == [{"root": press.team.root, "fleet": "example", "action": "start", "workers_only": False}]


def test_while_a_start_is_under_way_another_has_nothing_to_approve(press, starts):
    press.run("stop")
    press.run("start")
    assert press.run("start") == STARTING and press.channel.cards == []
    press.refuses("none_waiting", "keep")
    starts.ends()
    # It ended at the second bot, as the command does: who is up and who isn't is on the next card.
    (press.team.dir("worker") / "data/.stopped").unlink()
    (press.team.dir("worker-b") / "data/.stopped").unlink()
    press.up = {"worker"}
    press.refuses("declined", "start", decline=True)
    assert {bot["bot"]: bot["state"] for bot in press.card["bots"]} == {
        "worker": "running", "worker-b": "down", "manager": "stopped"}
    (press.team.dir("manager") / "data/.stopped").unlink()
    press.up = set(BOTS)
    assert press.run("start") == {"state": "team_running", "fleet": "example"} and press.channel.cards == []


def _half_up(press):
    """The team as a start leaves it that ends now: one bot is up, the next one is coming up, the lead is down."""
    (press.team.dir("worker") / "data/.stopped").unlink()
    press.up = {"worker", "worker-b"}


@pytest.mark.parametrize("do, now", [("stop", False), ("stop", True), ("stop_now", True)])
def test_a_stop_ends_the_start_that_is_under_way_and_leaves_every_bot_down(press, starts, monkeypatch, tmp_path,  # noqa: F811
                                                                           do, now):
    native = tmp_path / "native"  # what the start runs for the bot that is coming up, as it runs it
    starts.does(f"sys.path.insert(0, {str(Path(team_running.__file__).parents[2])!r})",
                "from claudlobby.supervision_inventory import Adapter",
                f"Adapter._run(['/bin/bash', '-c', 'echo $$ >{native}; exec sleep 600'], timeout=600, env=dict(os.environ),",
                "             capture_output=True, text=True)")
    press.run("stop")
    press.run("start")
    starts.waits(lambda: native.exists() and native.read_text().endswith("\n"))
    _half_up(press)
    press.team.stopped.clear()
    stop, seen = press.team.stop, []

    def stops(**how):
        with pytest.raises(ProcessLookupError):  # the native call has ended too, before any bot is touched
            os.kill(int(native.read_text()), 0)
        seen.append((how["bot"], team_running._starting(press.team.root)))
        return stop(**how)
    monkeypatch.setattr("claudlobby.bot_operations.set_bot_running", stops)
    assert _said(press.run(do, now=now)) == ALL_DOWN
    assert press.card["starting"] is True
    assert [(bot["bot"], bot["state"]) for bot in press.card["bots"]] == [
        ("worker", "running"), ("worker-b", "running"), ("manager", "stopped")]
    assert seen == [(bot, None) for bot in BOTS]
    assert press.team.stopped == list(BOTS) == press.team.down() and press.team.waits() == {}
    # Nothing goes on by itself, and the team can be started again.
    press.up = set()
    assert press.run("stop")["state"] == "team_stopped" and press.channel.cards == []
    starts.does()
    assert press.run("start") == STARTING and press.channel.cards == ["start_again"]


def test_a_stop_also_wins_over_a_start_that_began_while_its_card_was_open(press, starts):
    def begins():
        assert press.run("start") == STARTING and team_running._starting(press.team.root) == "example"
    assert _said(press.run("stop", during=begins)) == ALL_DOWN
    assert team_running._starting(press.team.root) is None and press.team.down() == list(BOTS)


def test_a_stop_that_is_on_record_for_every_bot_still_has_a_start_to_end(press, starts):
    # The engineer still finishes its step when the team is started, and stopped again before that has begun.
    press.up, press.team.looks = set(BOTS), {"worker": "step"}
    press.run("stop")
    assert set(press.team.waits()) >= {"worker", "manager"}
    assert press.run("start") == STARTING
    assert press.run("stop")["state"] == "team_stopping"
    assert press.channel.cards == ["stop_team"] and press.card["starting"] is True
    assert team_running._starting(press.team.root) is None


def test_a_run_that_is_cut_as_it_ends_the_start_has_every_bots_stop_on_record(press, starts, monkeypatch):
    press.run("stop")
    press.run("start")
    _half_up(press)

    def cut(root, fleet):
        raise KeyboardInterrupt
    monkeypatch.setattr(team_running, "_end_start", cut)
    with pytest.raises(KeyboardInterrupt):
        press.run("stop")
    assert set(press.team.waits()) == set(BOTS)


def test_a_start_that_does_not_end_at_once_has_the_whole_teams_stop_after_it(press, starts, monkeypatch):
    monkeypatch.setattr(team_running, "END_SECONDS", 0.2)
    starts.does("signal.signal(signal.SIGINT, signal.SIG_IGN)", "print(flush=True)")
    press.run("stop")
    press.run("start")
    starts.waits(lambda: starts.log.read_text().endswith("\n\n"))
    _half_up(press)
    press.team.fails = dict.fromkeys(BOTS, BotLifecycleError("private detail", busy=True))  # it holds the bots' lock
    stopping = "team_stopping", {"worker": ("stopping", "other_command"), "worker-b": ("stopping", "other_command"),
                                 "manager": ("stopping", "team")}
    assert _said(press.run("stop")) == stopping
    assert set(press.team.waits()) == set(BOTS)
    press.refuses("declined", decline=True)  # all of it is on record, and there is still the start to end
    assert press.channel.cards == ["stop_team"] and press.card["starting"] is True
    press.team.fails = {}
    assert press.run("stop_now", now=True)["state"] == "team_stopping"  # every bot is down, and still one could come up
    assert press.team.down() == list(BOTS)
    press.up = set()
    press.refuses("declined", decline=True)  # so a bot that is down is no reason to ask nothing
    assert press.card["starting"] is True
    starts.ends()
    assert press.run("stop")["state"] == "team_stopped" and press.channel.cards == []


@pytest.fixture
def ignored():
    """This process as a program that a script began in the background: Ctrl-C does nothing to it."""
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    yield lambda: signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    signal.signal(signal.SIGINT, before)


def test_a_stop_ends_a_start_that_was_begun_where_ctrl_c_is_ignored(press, starts, ignored):
    press.run("stop")
    assert press.run("start") == STARTING and ignored()
    starts.says()
    _half_up(press)
    assert _said(press.run("stop")) == ALL_DOWN
    assert team_running._starting(press.team.root) is None and ignored()


def test_ctrl_c_is_ignored_again_when_the_start_could_not_be_begun(press, starts, monkeypatch, ignored):
    seen = []

    def fails(*_args, **_how):
        seen.append(ignored())
        raise OSError("private detail")
    press.run("stop")
    monkeypatch.setattr(team_running, "subprocess", SimpleNamespace(DEVNULL=subprocess.DEVNULL, Popen=fails))
    press.refuses("not_handed_over", "start")
    assert seen == [False] and ignored()


def test_a_start_that_was_killed_is_over(press, starts):
    press.run("stop")
    press.run("start")
    starts.says()
    os.kill(starts.process(), signal.SIGKILL)
    starts.waits(lambda: team_running._starting(press.team.root) is None)
    _half_up(press)
    press.refuses("declined", decline=True)
    assert press.card["starting"] is False
    assert press.run("start") == STARTING and press.channel.cards == ["start_again"]


def test_only_the_process_that_holds_the_lock_is_ever_told(press, monkeypatch):
    root, bystander = press.team.root, subprocess.Popen(["/bin/sleep", "600"])
    try:
        # The number in the file is somebody else's by now: that start is over, or another team's has the lock.
        assert team_running._interrupt(bystander.pid, lambda: False) is False
        alive = _another_team_starts(root)
        os.pwrite(alive, f"other\n{bystander.pid}".encode(), 0)
        assert team_running._end_start(root, "example") is True
        os.pwrite(alive, f"example\n{bystander.pid}".encode(), 0)
        os.close(alive)
        assert team_running._starting(root) is None and team_running._end_start(root, "example") is True
        assert press.run("stop")["state"] == "team_stopped" and press.card["starting"] is False
        # A start that has only just taken the lock: the file still names an earlier one.
        alive = _another_team_starts(root)
        os.pwrite(alive, f"example\n{bystander.pid}".encode(), 0)

        def clears(_seconds):
            os.ftruncate(alive, 0)
            os.close(alive)
        with monkeypatch.context() as meanwhile:
            meanwhile.setattr(team_running.time, "sleep", clears)
            assert team_running._end_start(root, "example") is True
        with pytest.raises(subprocess.TimeoutExpired):
            bystander.wait(0.2)
    finally:
        bystander.kill()
        bystander.wait()


def test_a_team_that_is_stopping_can_be_started(press, starts):
    press.team.looks, press.up = {"worker": "step"}, {"worker", "manager"}
    press.run("stop")
    assert press.run("start") == STARTING
    assert {bot["bot"]: bot["state"] for bot in press.card["bots"]} == {
        "worker": "stopping", "worker-b": "stopped", "manager": "stopping"}


@pytest.mark.parametrize("how, code", [
    ({"decline": True}, "declined"), ({"during": "owner"}, "preview_lapsed"), ({"fails": True}, "not_handed_over"),
    ({"linked": os.symlink}, "not_handed_over"), ({"linked": os.link}, "not_handed_over")])
def test_a_start_not_approved_or_not_handed_over_starts_nothing(press, starts, monkeypatch, tmp_path,  # noqa: F811
                                                                how, code):
    press.run("stop")
    if how.pop("fails", None):
        def refuses(_installation):
            raise installation.InstallationError("private detail")
        monkeypatch.setattr(installation, "_entry_python", refuses)
    if link := how.pop("linked", None):
        (tmp_path / "elsewhere").write_text("kept")
        link(tmp_path / "elsewhere", starts.log)
    if "during" in how:
        how["during"] = lambda: setattr(press, "owner", ("another", "binding"))
    press.refuses(code, "start", **how)
    assert team_running._starting(press.team.root) is None
    assert not starts.log.exists() or starts.log.read_text() == "kept"
    assert press.team.down() == list(BOTS)


@pytest.mark.parametrize("change", ["a-stop", "an-update", "another-team"])
def test_a_start_undoes_no_later_stop_and_does_not_run_into_what_began_meanwhile(press, starts, monkeypatch, change):
    from claudlobby import git_update
    press.up, alive = {"worker"}, []
    (press.team.dir("worker") / "data/.stopped").unlink(missing_ok=True)

    def during():
        if change == "a-stop":
            press.team.looks["worker"] = "step"
            fleet_stop.stop_fleet(root=press.team.root, fleet="example")
        elif change == "an-update":
            monkeypatch.setattr(git_update, "read_update", lambda installation: {"phase": "quiesce"})
        else:
            alive.append(_another_team_starts(press.team.root))
    press.refuses("preview_lapsed", "start", during=during)
    assert not starts.log.exists()
    for fd in alive:
        # Asked again, it says why before any card; that team can still be stopped.
        press.refuses("starting", "start")
        assert press.channel.cards == []
        press.refuses("declined", decline=True)
        os.close(fd)
    if change == "a-stop":  # the new card has the stop on it, and its yes takes it back
        assert press.run("start") == STARTING
        assert press.card["bots"][0] == {"bot": "worker", "lead": False, "state": "stopping"}


def test_two_cards_and_two_yeses_are_one_start(press, starts):
    press.run("stop")
    assert press.run("start", during=lambda: press.run("start") == STARTING) == STARTING
    assert starts.says()["argv"][-1] == "start"
    with pytest.raises(AccessUnavailable):  # and another team's yes in that same moment starts nothing
        team_running._start_alone(press.team.root, press.package.installation, "other")
    assert not (press.team.root / "state/team-start-other.log").exists()
