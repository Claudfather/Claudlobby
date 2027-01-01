"""The computer goes down in the middle of an update and comes up again (#3988): `host update continue` ends the update.

Whole updates on the test computer of tests/no_team_start.py. It shows what the updater decides, not what systemd does.
"""

from __future__ import annotations

import pytest

from claudlobby import git_update as updater, update_operation as operation
from claudlobby.git_update import read_update
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_update_common_wait import _run, clock, computer, leads, scene  # noqa: F401


class PowerCut(BaseException):
    """Holds the update's record as the disk has it at that moment. Whatever the updater still writes never happened."""


def _bots(case):
    return sorted(map(str, operation._restarting_units(read_update(case.installation))))


def _power_cut(case):
    raise PowerCut((case.root / "state/update.json").read_bytes())


def _starts_again(case, cut, up, bots):
    """The computer is up again. A unit whose file the update has moved away is unknown, as its mask went with /run.
    All that ran is started: the timers run, and a service is turned away, so a bot's unit reads as `bots` says."""
    (case.root / "state/update.json").write_bytes(cut.value.args[0])
    case.job_state = "inactive"
    case.busy.clear()
    case.native.calls.clear()
    for unit, was in up.items():
        if not (case.native.directory / unit).exists():
            case.native.states.pop(unit, None)
        elif unit.endswith(".service") and was.endswith(" active"):
            case.native.states[unit] = f"{was.rsplit(' ', 1)[0]} {bots.get(unit, 'activating')}"
        else:
            case.native.states[unit] = was


def _continue_ends_it(case, up, bots):
    updater.apply_or_continue(case.installation)
    assert _run(case) is None
    done = read_update(case.installation)
    assert (done["phase"], done["health_errors"]) == ("done", {})
    assert {bot: case.native.states[bot] for bot in bots} == {bot: up[bot] for bot in bots}


def _stopped(case, bots):
    return sorted(args[1] for name, args in case.native.calls if name == "svc_activation_pause" and args[1] in bots)


def test_continue_ends_an_update_that_was_cut_off_while_it_waited_for_the_bots(computer):  # noqa: F811
    """Nothing was stopped yet. Each bot's unit reads one of the states that a start which is turned away can leave."""
    case = computer
    updater.apply_or_continue(case.installation, target=case.add_target())
    up, bots = dict(case.native.states), _bots(case)
    case.clock.then = {60: lambda: _power_cut(case)}
    with pytest.raises(PowerCut) as cut:
        updater._run_native_update(case.installation)
    _starts_again(case, cut, up, dict(zip(bots, ("activating", "failed", "inactive"), strict=True)))
    assert updater.untouched_update(read_update(case.installation))
    _continue_ends_it(case, up, bots)
    assert _stopped(case, bots) == bots


@pytest.mark.parametrize("turn, states", [(1, ("activating", "failed")), (2, ("inactive",))],
                         ids=["at-the-first", "at-the-second"])
def test_continue_ends_an_update_that_was_cut_off_while_it_stopped_the_bots(
        computer, monkeypatch, turn, states):  # noqa: F811
    """The bots before this one are down, and it is halfway: its unit's file is moved away. The others still run."""
    case, asked = computer, []
    updater.apply_or_continue(case.installation, target=case.add_target())
    up, bots, answer = dict(case.native.states), _bots(case), case.native.call
    case.busy.clear()

    def call(name, *args, timeout=30):
        if name == "svc_activation_pause" and args[1] in bots:
            asked.append(args[1])
            if len(asked) == turn:
                _power_cut(case)
        return answer(name, *args, timeout=timeout)
    with monkeypatch.context() as patch:
        patch.setattr(operation, "_STOPS_AT_ONCE", 1)
        patch.setattr(case.native, "call", call)
        with pytest.raises(PowerCut) as cut:
            updater._run_native_update(case.installation)
    left = [bot for bot in bots if bot not in asked]
    _starts_again(case, cut, up, dict(zip(left, states, strict=True)))
    stops = {bot: read_update(case.installation)["consumers"][bot].get("stop") for bot in bots}
    assert stops == {**dict.fromkeys(asked, "done"), asked[-1]: "pending", **dict.fromkeys(left)}
    _continue_ends_it(case, up, bots)
    assert _stopped(case, bots) == left


@pytest.mark.parametrize("manager, again", [("Darwin", ["job", "timer"]), ("Linux", [])])
def test_only_on_a_mac_is_a_stop_that_was_done_looked_at_again(scene, monkeypatch, manager, again):  # noqa: F811
    """launchd loads the file of a stopped job when the computer starts. That is undone before the next bot stops."""
    seen = []
    monkeypatch.setattr(operation, "unload_again", lambda _store, key, _adapter: seen.append((key, len(scene.stops))))
    for key, item in scene.store.record["consumers"].items():
        item["intent"]["manager"] = manager
        if key in ("job", "timer"):
            item["stop"] = "done"
    scene.store.record["scope"] = operation.consumer_scope(
        [item["intent"] for item in scene.store.record["consumers"].values()])
    scene.quiesce()
    assert sorted(key for key, _ in seen) == again and {stops for _, stops in seen} <= {0}
    assert {key for key, _ in scene.stops} == set(scene.store.record["consumers"]) - {"job", "timer"}
