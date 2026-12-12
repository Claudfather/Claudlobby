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
    run = subprocess.run([cli, "--json", *args], env=env, text=True, capture_output=True)
    assert run.returncode == 0, (run.stdout, run.stderr)
    response = json.loads(run.stdout)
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
