"""Black-box checks on the current runtime. A real user supervisor is required."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from tests.conftest import ScratchPlaneEnv, constructed_env

pytestmark = pytest.mark.harness


def result(cli, env, *args):
    # A changing launchd inventory can straddle the worker's exit. Only
    # repeat that read, never the fault, sweep or any other failed operation.
    for attempt in range(3):
        run = subprocess.run([cli, "--json", *args], env=env, text=True, capture_output=True)
        response = json.loads(run.stdout)
        if (not run.returncode or args[-2:] != ("fleet", "reconcile")
                or "declared launchd activity changed during inventory"
                not in str(response.get("data", {})) or attempt == 2):
            break
        time.sleep(1)
    assert run.returncode == 0, run.stdout + run.stderr
    assert response["ok"] is True
    return response["data"]


@pytest.fixture
def fleet(test_cli):
    outer = constructed_env()
    fixture = result(test_cli, outer, "canary", "up")
    identifier = fixture["id"]
    try:
        listed = result(test_cli, outer, "canary", "list")["items"]
        assert any(item["id"] == identifier and item["root"] == fixture["root"] for item in listed)
        root = Path(fixture["root"])
        # The CLI allocated this single short-lived root for this fixture.
        scratch = ScratchPlaneEnv(root.parent, test_cli)
        recording = scratch(root, socket=Path(fixture["socket"]), cli=Path(fixture["cli"]))
        env = constructed_env(**recording, HOME=fixture["home"], TMPDIR=fixture["tmpdir"],
                              XDG_CONFIG_HOME=Path(fixture["home"]) / ".config")
        if sys.platform == "linux":
            env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"

        def call(*args):
            return result(fixture["cli"], env, "--root", root, "--fleet", fixture["fleet"], *args)

        def exercise(action, *options):
            return result(test_cli, outer, "canary", action, identifier, *options)

        call.exercise = exercise
        yield call
    finally:
        removed = result(test_cli, outer, "canary", "down", identifier)
        assert removed == {"removed": True, "id": identifier}
        assert all(item["id"] != identifier for item in result(test_cli, outer, "canary", "list")["items"])


def roster(fleet):
    return {row["bot"]: row for row in fleet("fleet", "reconcile")["bots"]}


def test_full_fleet_boots_cold_ready(fleet):
    bots = roster(fleet)
    assert bots.keys() == {"worker", "manager"}
    for row in bots.values():
        assert row["enrolled"] and row["state"] == "healthy" and row["session"] == "ready"


def test_pane_stuck_fires_on_static_worker(fleet):
    def events():
        return fleet("event", "list", "--type", "pane_stuck", "--bot", "worker")["items"]

    assert fleet("fleet", "pulse")["tick"] == "completed"
    assert not events()
    time.sleep(1.1)  # fixture's configured unchanged interval
    assert fleet("fleet", "pulse")["tick"] == "completed"
    assert any(row["fleet"] == "canary" and row["bot"] == "worker" and row["source"] == "pulse"
               and row["type"] == "pane_stuck" and row["data"]["elapsed_seconds"] >= 1
               for row in events())


def test_stopped_worker_stays_down_through_pulse(fleet):
    assert fleet("bot", "stop", "worker")["state"] == "stopped"
    for sweep in range(2):
        if sweep:
            pulse = fleet("fleet", "pulse")
            assert pulse["tick"] == "completed"
            assert any(line.split()[:3] == ["worker", "stopped", "stopped"]
                       for line in pulse["summary"].splitlines())
            for event in ("unit_missing", "service_down", "session_missing", "crash_loop"):
                assert not fleet("event", "list", "--bot", "worker", "--type", event)["items"]
        bots = roster(fleet)
        assert bots["worker"]["state"] == "stopped"
        assert not bots["worker"]["enrolled"] and bots["worker"]["session"] == "absent"
        assert bots["manager"]["session"] == "ready"


def watchdog_count(fleet, bot):
    return fleet("fleet", "uptime", "--window", "24h")["bots"][bot]["24h"]["entries_in_window"]


def wait_for_session(fleet, state, deadline):
    while True:
        worker = roster(fleet)["worker"]
        if worker["session"] == state:
            return worker
        assert time.monotonic() < deadline, worker
        time.sleep(1)


def test_killed_session_returns_on_watchdog_tick(fleet):
    assert roster(fleet)["worker"]["session"] == "ready"
    deadline = time.monotonic() + 120
    fleet.exercise("crash")
    assert wait_for_session(fleet, "absent", deadline)["enrolled"]
    fleet.exercise("tick")
    assert wait_for_session(fleet, "ready", deadline)["state"] == "healthy"
    events = fleet("event", "list", "--bot", "worker", "--type", "keepalive_restart")["items"]
    assert len(events) == 1 and "session dead" in events[0]["data"]["detail"]
    assert watchdog_count(fleet, "manager") == 1


def test_explicit_stop_survives_watchdog_tick(fleet):
    assert fleet("bot", "stop", "worker")["state"] == "stopped"
    time.sleep(60)  # allow one full production interval before the due sweep
    fleet.exercise("tick")
    assert watchdog_count(fleet, "manager") == 1
    assert watchdog_count(fleet, "worker") == 0
    worker = roster(fleet)["worker"]
    assert not worker["enrolled"] and worker["state"] == "stopped" and worker["session"] == "absent"


def test_crash_loop_is_bounded_and_recovers_after_clear(fleet):
    """Today's control is one real supervisor kick per due watchdog sweep."""
    fleet.exercise("crash", "--repeat")
    for attempt in (1, 2):
        assert wait_for_session(fleet, "absent", time.monotonic() + 45)["enrolled"]
        started = time.monotonic()
        fleet.exercise("tick")
        time.sleep(max(0, 60 - (time.monotonic() - started)))
        events = fleet("event", "list", "--bot", "worker", "--type", "keepalive_restart")["items"]
        assert len(events) == attempt
        assert watchdog_count(fleet, "manager") == attempt
    assert wait_for_session(fleet, "absent", time.monotonic() + 45)["enrolled"]
    assert fleet.exercise("clear")["recurring_exits"] == 2
    deadline = time.monotonic() + 120
    fleet.exercise("tick")
    assert wait_for_session(fleet, "ready", deadline)["state"] == "healthy"
    # Stay up past the prior failure interval.
    time.sleep(16)
    assert roster(fleet)["worker"]["session"] == "ready"
    assert len(fleet("event", "list", "--bot", "worker", "--type", "keepalive_restart")["items"]) == 3
