"""The bots that an update starts come up together.

On Linux the update asks systemd for the start of each bot, and only then watches one after the other come up. The
whole update runs here, on a computer with the first team and, where a test adds it, a second one. Only systemd is a
stand-in: a bot that was asked for reads as activating until the watch of its start has answered.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import git_update as updater, update_operation as operation, update_services as services
from claudlobby.stop_request import any_on_record, ask
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import _in_use, _second
from tests.test_update_addition import _start


class Cut(BaseException):
    """The computer, or the job, was gone at this moment."""


@pytest.fixture
def computer(tmp_path, monkeypatch):
    """`did` is what systemd was asked about the bots and the timers of this pass, in turn. `never`: bots that don't
    come up. `at`: what happens right before one step, by (what, how many of them it makes)."""
    case = _in_use(tmp_path, monkeypatch)
    did, never, at, units, call = [], set(), {}, {}, case.native.call
    team = next(iter((case.root / "local").glob("*/fleet.yaml"))).parent.name

    def note(what, where):
        name = Path(where).name if "/" in where else where.removesuffix(".service").rsplit(".", 1)[-1]
        at.pop((what, sum(it == what for it, _ in did) + 1), lambda: None)()
        did.append((what, name))
        return name

    def answers(function, *args, **options):
        if function == "svc_activation_bot_fence":
            note("fence", args[1])
        elif function in {"svc_activation_resume", "svc_activation_start"}:
            cause = args[3:] if function == "svc_activation_resume" else args[2:]
            if args[1].endswith(".timer"):
                did.append(("timer", args[1]))
            elif cause:
                assert cause[1] == "update"
                note({(): "start", ("ask",): "ask"}[cause[2:]], cause[0])
                units[cause[0]] = args[1]
                result = call(function, *args, **options)
                if cause[2:]:
                    case.native.states[args[1]] = "enabled loaded activating"
                return result
        elif function == "svc_activation_bot_ready":
            name = note("ready", args[1])
            unit = units[args[1]]
            if name in never:
                case.native.states[unit] = "enabled loaded inactive"
                return SimpleNamespace(returncode=3, stdout="", stderr="it did not report ready")
            case.native.states[unit] = "enabled loaded active"
        return call(function, *args, **options)
    monkeypatch.setattr(case.native, "call", answers)
    record = updater.UpdateStore(case.installation).load
    bots = sorted(path.name for path in (case.root / f"local/{team}/runtime/bots").iterdir() if path.is_dir())
    return SimpleNamespace(
        case=case, did=did, never=never, at=at, team=team, bots=bots, record=record,
        update=lambda: case.update(case.add_target()),
        go_on=lambda: (did.clear(), updater.apply_or_continue(case.installation), case.run_job())[-1],
        only=lambda *what: [name for did_what, name in did if did_what in what],
        unit=lambda bot: f"com.claudlobby.{team}.{bot}.service")


def test_all_are_asked_before_the_first_is_watched(computer):
    """Each keeps a fence of its own from before its own start, and the timed jobs come once every bot was seen."""
    done = computer.update()
    assert done["phase"] == "done" and done["health_errors"] == {}
    asked = computer.only("ask")
    assert sorted(asked) == computer.bots and len(asked) > 2 and computer.only("start") == []
    steps = [step for step in computer.did if step[0] != "timer"]
    assert steps == [(what, bot) for bot in asked for what in ("fence", "ask")] + [("ready", bot) for bot in asked]
    timers = [n for n, (what, _) in enumerate(computer.did) if what == "timer"]
    assert timers and min(timers) > max(n for n, (what, _) in enumerate(computer.did) if what == "ready")


def test_they_stand_in_line_by_how_long_each_unit_waits(computer, monkeypatch):
    waits = {bot: 2 * n for n, bot in enumerate(reversed(computer.bots))}
    monkeypatch.setattr(operation, "boot_delay", lambda unit, _content: waits[unit.split(".")[-2]])
    computer.update()
    assert computer.only("ask") == computer.only("ready") == sorted(computer.bots, key=waits.get)


def test_a_second_team_comes_up_the_same_way(computer):
    _start(computer.case, _second(computer.case))
    computer.did.clear()
    done = computer.case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {}
    asked = computer.only("ask")
    assert len(asked) > 2 and computer.only("start") == []
    assert [step for step in computer.did if step[0] in {"ask", "ready"}] == [
        (what, bot) for what in ("ask", "ready") for bot in asked]


def test_one_that_never_comes_up_holds_up_no_other(computer):
    """The first in line stays down. The others are watched and done, and `continue` looks at that one alone."""
    computer.never.add("lead")
    done = computer.update()
    down = computer.unit("lead")
    assert computer.only("ready")[0] == "lead" and sorted(computer.only("ready")) == computer.bots
    assert done["phase"] == "done" and set(done["health_errors"]) == {down}
    assert {bot for bot in computer.bots if done["consumers"][computer.unit(bot)]["restore"] == "done"} == (
        set(computer.bots) - {"lead"})
    assert computer.case.native.states[down] == "enabled loaded inactive"

    computer.never.clear()
    done = computer.go_on()
    assert done["health_errors"] == {}
    assert computer.only("ask", "start") == [], "its own start stands, and nothing is started again"
    assert computer.only("ready") == ["lead"]


@pytest.mark.parametrize("where", ["before the third was asked", "before the first was watched"])
def test_an_update_cut_off_among_them_asks_only_for_the_rest(computer, where):
    def cut():
        raise Cut()
    computer.at[("fence", 3) if where == "before the third was asked" else ("ready", 1)] = cut
    with pytest.raises(Cut):
        computer.update()
    asked = computer.only("ask")
    record = computer.record()
    assert record["phase"] == "restore" and not record.get("health_errors")
    assert {bot for bot in computer.bots if record["consumers"][computer.unit(bot)].get("restore") == "pending"} == set(asked)
    assert (len(asked) == 2) == (where == "before the third was asked")
    # Those that were asked for may be up by now, and nobody has looked: neither stopped nor passed over.
    bots, left = len(computer.bots), len(computer.bots) - len(asked)
    assert updater._bots_down(record) == (f"{left} of {bots} bots are stopped" if left else "")
    assert updater._bots_told_to_start(record).startswith(f"{len(asked)} of {bots} bots were told to start, and nobody")

    done = computer.go_on()
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert sorted(asked + computer.only("ask")) == computer.bots, "none is asked for twice"
    assert sorted(computer.only("ready")) == computer.bots, "and each one is watched"


def test_one_whose_start_was_lost_with_the_computer_is_asked_for_again(computer):
    """The update was cut off once all were asked for, and one of them is neither up nor on its way after that."""
    def cut():
        raise Cut()
    computer.at["ready", 1] = cut
    with pytest.raises(Cut):
        computer.update()
    bot = next(bot for bot in computer.bots if bot != "lead")
    computer.case.native.states[computer.unit(bot)] = "enabled loaded inactive"
    done = computer.go_on()
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert computer.only("ask") == computer.only("fence") == [bot], "with a fence from right before its new start"
    assert sorted(computer.only("ready")) == computer.bots


def test_one_that_was_down_when_it_was_watched_is_told_and_not_called_on_its_way(computer):
    def cut():
        raise Cut()
    computer.never.add("lead")
    computer.at["ready", 2] = cut
    with pytest.raises(Cut):
        computer.update()
    assert updater._bots_down(computer.record()) == f"1 of {len(computer.bots)} bots are stopped"


@pytest.mark.parametrize("when", ["before it was asked for", "after"])
def test_a_stop_that_a_person_asks_for_meanwhile(computer, when):
    """One that is on record before the bot's start is asked for keeps it down. A later one waits for the update's end,
    as every stop during an update does. Neither is a failure of the update."""
    root, bot = computer.case.root, computer.bots[-1] if computer.bots[-1] != "lead" else computer.bots[0]
    computer.at[("fence", 1) if when != "after" else ("ready", 1)] = lambda: ask(
        root, computer.unit(bot).removesuffix(".service"), request_id="a-stop", fleet=computer.team, bot=bot,
        mode="after_step", by="operator")
    done = computer.update()
    assert done["phase"] == "done" and done["health_errors"] == {}
    row = done["consumers"][computer.unit(bot)]
    if when == "after":
        assert bot in computer.only("ask") and bot in computer.only("ready") and not row.get("stop_asked")
    else:
        assert bot not in computer.only("ask", "ready") and row["stop_asked"]
    assert any_on_record(root), "the job that runs every minute carries it out now"


def test_the_watch_allows_for_the_wait_that_a_unit_still_has_ahead(tmp_path, monkeypatch):
    unit = tmp_path / "example.service"
    unit.write_text("[Service]\nExecStartPre=/bin/sleep 14\nExecStart=/bin/true\n")
    seen = {}

    def native(_adapter, _row, function, *args, timeout=None):
        if function == "svc_bot_session_observe":
            return "ready"
        seen.update(function=function, limit=args[2], timeout=timeout)
        return "session-ready"
    monkeypatch.setattr(services, "_native", native)
    row = {"bot_binding": [str(tmp_path), "example", str(tmp_path)], "target": unit.name}
    assert services._wait_bot_readiness({"readiness": {"ceiling": 210, "token": "fence"}}, row, None, tmp_path, unit)
    assert seen == {"function": "svc_activation_bot_ready", "limit": "224", "timeout": 254}


def test_only_a_bot_on_linux_that_still_has_to_start_is_asked_first():
    row = {"manager": "Linux", "bot_binding": ["/data/bot", "bot", "/tmp/private"], "disposition": "running"}
    assert services.asks_first({"intent": row}) and services.asks_first({"intent": row, "restore": "files"})
    for change in ({"restore": "pending"}, {"restore": "done"}, {"stop_asked": True}):
        assert not services.asks_first({"intent": row, **change})
    for change in ({"manager": "Darwin"}, {"bot_binding": None}, {"disposition": "stopped"}, {"preserved_mask": True}):
        assert not services.asks_first({"intent": {**row, **change}})
