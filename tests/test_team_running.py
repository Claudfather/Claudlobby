"""A running team stopped from the workspace, or its stop taken back (plane/team_running.py).

The team is tests/test_fleet_stop.py's: a lead (``manager``) and two workers on a real configuration, with
real stops on record. What a stop itself does is tested there; here it is what a person is asked and told.
"""
from types import SimpleNamespace
import time

import pytest

from claudlobby import fleet_stop, stop_request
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
        assert self.channel.cards == ["stop_team"]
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
def test_a_yes_to_what_has_changed_meanwhile_stops_nothing(press, change):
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
    for do in ("stop", "stop_now", "keep"):
        press.refuses("no_team", do, fleet="other")
    assert press.gate == [press.team.root] * 3
    press.refuses("busy")
    press.refuses("none_waiting", "keep")
    monkeypatch.setattr(git_update, "read_update", lambda installation: (_ for _ in ()).throw(git_update.UpdateError("x")))
    press.refuses("busy")
    monkeypatch.setattr(git_update, "read_update", lambda installation: {"phase": "done"})
    press.refuses("declined", decline=True)
    for do in ("start", None):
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
