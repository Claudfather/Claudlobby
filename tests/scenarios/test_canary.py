"""Black-box checks on the current runtime. A real user supervisor is required."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier
import time
from uuid import uuid4

import pytest

from claudlobby.canary_agent import FAULT_EXIT_SECONDS
from harness.cost_baseline import prime_recipient
from tests.conftest import ScratchPlaneEnv, constructed_env

pytestmark = pytest.mark.harness


class ChangingInventory(RuntimeError):
    """A reconcile read straddled a launchd activity transition."""


def result(cli, env, *args, delivery_failure=False):
    run = subprocess.run([cli, "--json", *args], env=env, text=True, capture_output=True)
    if run.returncode and args[-2:] == ("fleet", "reconcile"):
        # Read the actual CLI error. Pytest can truncate its rendering of
        # subprocess stdout in an assertion, including the distinguishing cause.
        try:
            cause = json.loads(run.stdout)["data"]["cause"]
        except (json.JSONDecodeError, KeyError, TypeError):
            cause = None  # keep exit status and stderr for a launcher failure
        if isinstance(cause, str) and "declared launchd activity changed during inventory" in cause:
            raise ChangingInventory(cause)
    if delivery_failure:
        assert run.returncode == 5, (run.stdout, run.stderr)
        response = json.loads(run.stdout)
        assert response["ok"] is False and response["error"]["code"] == "delivery_failed"
        return response["data"]
    assert run.returncode == 0, (run.stdout, run.stderr)
    response = json.loads(run.stdout)
    assert response["ok"] is True
    return response["data"]


@pytest.fixture
def fleet(test_cli, request):
    outer = constructed_env()
    fixture = result(test_cli, outer, "canary", "up", *getattr(request, "param", ()))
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

        def call(*args, delivery_failure=False, scope=fixture["fleet"]):
            return result(fixture["cli"], env, "--root", root, "--fleet", scope, *args,
                          delivery_failure=delivery_failure)

        call.fixture_id = identifier

        def exercise(action, *options):
            return result(test_cli, outer, "canary", action, identifier, *options)

        def prime_manager():
            prime_recipient([fixture["cli"], "--json", "--root", root, "--fleet", fixture["fleet"]], env, root)

        call.prime_manager = prime_manager
        call.exercise = exercise
        yield call
    finally:
        removed = result(test_cli, outer, "canary", "down", identifier)
        assert removed == {"removed": True, "id": identifier}
        assert all(item["id"] != identifier for item in result(test_cli, outer, "canary", "list")["items"])


def roster(fleet):
    return {row["bot"]: row for row in fleet("fleet", "reconcile")["bots"]}


def bot_log(fleet, bot, filename):
    # The public read groups several logs in one item. A line echoed in
    # another log must not stand in for the startup or watchdog record.
    item, = fleet("bot", "logs", bot)["items"]
    assert item["bot"] == bot and item["status"] == "read"
    _, header, tail = item["text"].partition(f"=== [canary] {bot}/{filename} — ")
    assert header, (bot, filename)
    return tail.partition("\n")[2].partition("\n=== [")[0]


def test_full_fleet_boots_cold_ready(fleet):
    bots = roster(fleet)
    assert bots.keys() == {"worker", "manager"}
    assert fleet("fleet", "uptime", "--window", "24h")["bots"].keys() == bots.keys()
    for row in bots.values():
        assert row["enrolled"] and row["state"] == "healthy" and row["session"] == "ready"
        assert " READY — non-channel bot" in bot_log(fleet, row["bot"], "startup.log")
    assert not fleet("event", "list", "--type", "rc_timeout")["items"]


def bot_events(fleet, bot, event):
    return fleet("event", "list", "--type", event, "--bot", bot)["items"]


def check_static_panes(fleet):
    before = fleet.exercise("servers")["servers"]
    assert all(before.values())
    assert fleet("fleet", "pulse")["tick"] == "completed"
    assert not fleet("event", "list", "--type", "unit_missing")["items"]
    assert not fleet("event", "list", "--type", "pane_stuck")["items"]
    time.sleep(1.1)  # fixture's configured unchanged interval
    pulse = fleet("fleet", "pulse")
    assert pulse["tick"] == "completed"
    assert any(line.split()[:2] == ["worker", "up"] for line in pulse["summary"].splitlines())
    assert fleet.exercise("servers")["servers"] == before
    manager = bot_events(fleet, "manager", "pane_stuck")
    worker = bot_events(fleet, "worker", "pane_stuck")
    # The same sweep must always report the static manager, even when
    # the worker's independent sign of life suppresses its own alert.
    assert len(manager) == 1
    for bot, rows in (("manager", manager), ("worker", worker)):
        for row in rows:
            assert row["fleet"] == "canary" and row["bot"] == bot and row["source"] == "pulse"
            assert row["type"] == "pane_stuck" and row["data"]["elapsed_seconds"] >= 1
    return manager, worker


@pytest.mark.parametrize("fleet,activity", [
    (("--worker-activity", signal), signal) for signal in ("turn", "tool")
], indirect=["fleet"])
def test_pane_stuck_spares_busy_worker(fleet, activity):
    calls = bot_events(fleet, "worker", "tool_call")
    if activity == "tool":
        call, = calls
        assert call["source"] == "vitals"
        assert call["data"]["tool"] == "Read" and call["data"]["event"] == "PreToolUse"
    else:
        assert not calls
    _, worker = check_static_panes(fleet)
    assert not worker
    # Sample only after pulse so keepalive cannot supply an idle marker.
    fleet.exercise("tick")
    heartbeat, = fleet("plane", "samples", "bot.heartbeat", "--kind", "bot_instance",
                       "--subject", "bot:canary/worker", "--since", "1h")["samples"]
    assert heartbeat["value"]["state"] == "BUSY"
    assert ("marker_age_s" in heartbeat["value"]) == (activity == "tool")


def test_pane_stuck_fires_on_static_worker(fleet):
    manager, worker = check_static_panes(fleet)
    assert len(worker) == 1

    # Only the manager waits at a prompt. After keepalive observes idle,
    # the same pulse must still report the static worker (#415).
    fleet.exercise("tick")
    assert fleet("bot", "status", "manager")["bot"]["pane_state"] == "IDLE"
    pulse = fleet("fleet", "pulse")
    assert pulse["tick"] == "completed"
    assert any(line.split()[:2] == ["manager", "up"] for line in pulse["summary"].splitlines())
    assert bot_events(fleet, "manager", "pane_stuck") == manager
    assert len(bot_events(fleet, "worker", "pane_stuck")) == 2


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


def assert_watchdog_samples(fleet, ticks, restarts):
    # Presence and restart events commit independently. Repeat only the
    # read, never the sweep, and require exact counts even after a delay.
    deadline = time.monotonic() + 20
    while True:
        bots = fleet("fleet", "uptime", "--window", "24h")["bots"]
        if ((bots["manager"]["24h"]["entries_in_window"] >= ticks
             and bots["worker"]["24h"]["restart_events"] >= restarts)
                or time.monotonic() >= deadline):
            break
        time.sleep(1)
    assert bots["manager"]["24h"]["entries_in_window"] == ticks
    assert bots["manager"]["24h"]["restart_events"] == 0
    assert bots["worker"]["24h"]["restart_events"] == restarts
    if restarts == 0:
        assert bots["worker"]["24h"]["entries_in_window"] == 0


def wait_for_session(fleet, state, deadline):
    # Loss is a setup condition. Allow an in-flight observation to finish,
    # but never start another poll past its budget. Readiness is a timed
    # recovery claim and must be confirmed before its deadline.
    worker = None
    while time.monotonic() < deadline:
        try:
            worker = roster(fleet)["worker"]
        except ChangingInventory:
            # Retry only this read, never the crash or sweep.
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)
            continue
        if state == "ready" and worker["session"] == state:
            assert time.monotonic() < deadline, worker
            return worker
        # Linux keeps the oneshot active/exited after tmux dies. An
        # indeterminate observation alone is never proof of loss. The
        # upcoming tick must also attest to a closed socket before acting.
        if (state == "lost" and (worker["session"] == "absent" or
                (sys.platform == "linux" and worker["native_active"] == "active"
                 and worker["session"] == "unknown" and worker["state"] == "indeterminate"))):
            return worker
        time.sleep(1)
    raise AssertionError(f"worker did not reach {state} before polling ended. Last read {worker}")


def sweep_after_loss(fleet):
    result = fleet.exercise("tick")
    assert result["worker_socket_before"] in {"absent", "refused"}


def recover_worker(fleet, before):
    # Leaving the worker crashed can leave its Linux oneshot active/exited
    # with no live group for stop to verify. Let the real watchdog recover
    # the session before asking for normal teardown.
    sweep_after_loss(fleet)
    assert wait_for_session(fleet, "ready", time.monotonic() + 120)["state"] == "healthy"
    after = fleet.exercise("servers")["servers"]
    assert after["manager"] == before["manager"]
    assert after["worker"]["pane"] != before["worker"]["pane"]


@pytest.mark.parametrize("fleet", [("--with-legacy-pulse",)], indirect=True)
def test_pulse_resolves_socket_independently_of_service(fleet):
    before = fleet.exercise("servers")["servers"]
    for column, sessions in (("up", ["up"]), ("DOWN", ["missing", "up"])):
        if column == "DOWN":
            fleet.exercise("crash")
            assert wait_for_session(fleet, "lost", time.monotonic() + 45)["enrolled"]
        pulse = fleet("fleet", "pulse", scope="legacy")
        assert pulse["tick"] == "completed"
        rows = [line.split()[:3] for line in pulse["summary"].splitlines()]
        assert ["manager", "up", "ok"] in rows  # no service to check
        assert ["worker", column, "unit-missing"] in rows  # socket differs from service
        events = fleet("event", "list", "--source", "pulse", scope="legacy")
        assert events["next_cursor"] is None
        assert not any(row["type"] in {"session_missing", "service_down"} for row in events["items"])
        missing = [row for row in events["items"] if row["type"] == "unit_missing"]
        assert all(row["fleet"] == "legacy" and row["bot"] == "worker" for row in missing)
        assert sorted(row["data"]["session"] for row in missing) == sessions
    assert fleet.exercise("servers")["servers"] == {"manager": before["manager"], "worker": None}
    assert not fleet("event", "list", "--type", "unit_missing")["items"]
    recover_worker(fleet, before)
    assert_watchdog_samples(fleet, 1, 1)


@pytest.mark.parametrize("fleet", [("--with-undeclared-dir",)], indirect=True)
def test_pulse_checks_declared_worker_and_ignores_leftover(fleet):
    # Uptime sees directories with bot.conf, reconcile sees declarations.
    # An empty event list alone would also pass if the fixture were missing.
    assert roster(fleet).keys() == {"manager", "worker"}
    before = fleet.exercise("servers")["servers"]
    fleet.exercise("crash")
    assert wait_for_session(fleet, "lost", time.monotonic() + 45)["enrolled"]
    assert fleet.exercise("servers")["servers"] == {"manager": before["manager"], "worker": None}
    assert fleet("fleet", "uptime", "--window", "24h")["bots"].keys() == {"manager", "worker", "retired"}
    pulse = fleet("fleet", "pulse")
    assert pulse["tick"] == "completed"
    assert "retired" not in pulse["summary"]
    assert any(line.split()[:2] == ["worker", "DOWN"] for line in pulse["summary"].splitlines())
    events = fleet("event", "list", "--source", "pulse")
    assert events["next_cursor"] is None
    assert not any(row["bot"] == "retired" for row in events["items"])
    assert [row["type"] for row in events["items"] if row["bot"] == "worker"] == ["session_missing"]
    recover_worker(fleet, before)
    assert_watchdog_samples(fleet, 1, 1)


def test_killed_session_returns_on_watchdog_tick(fleet):
    assert roster(fleet)["worker"]["session"] == "ready"
    deadline = time.monotonic() + 120
    fleet.exercise("crash")
    assert wait_for_session(fleet, "lost", deadline)["enrolled"]
    sweep_after_loss(fleet)
    assert wait_for_session(fleet, "ready", deadline)["state"] == "healthy"
    assert_watchdog_samples(fleet, 1, 1)
    assert " RESTART — session dead" in bot_log(fleet, "worker", "keepalive.log")
    events = fleet("event", "list", "--bot", "worker", "--type", "keepalive_restart")["items"]
    assert len(events) == 1 and "session dead" in events[0]["data"]["detail"]


def test_losing_one_private_server_spares_its_peer(fleet):
    before = fleet.exercise("servers")["servers"]
    assert before["manager"]["socket"] != before["worker"]["socket"]
    fleet.exercise("crash", "--server")
    assert wait_for_session(fleet, "lost", time.monotonic() + 45)["enrolled"]
    assert fleet.exercise("servers")["servers"] == {"manager": before["manager"], "worker": None}
    # The shipped operator command persists a failed delivery. This does
    # not test the separate caller-side send_miss event in the old harness.
    send = ("message", "send", "--to", "worker", "--text", "Offline canary", "--request-id", str(uuid4()))
    missed = fleet(*send, delivery_failure=True)
    assert missed["delivery"] == "failed" and missed["recording"] == "committed"
    assert missed["request_persisted"] and not missed["replayed"]
    recover_worker(fleet, before)
    replay = fleet(*send, delivery_failure=True)
    assert replay["replayed"] and replay["message_id"] == missed["message_id"]
    assert_watchdog_samples(fleet, 1, 1)


def test_forecast_reads_the_installed_offline_fleet_without_disruption(fleet):
    from claudlobby.canary import Canary
    from claudlobby.git_update import UpdateStore
    from claudlobby.installation import install_updater

    fixture = Canary(fleet.fixture_id)
    fixture.check()
    install = fixture.install
    install_updater(install, interpreter=Path(sys.executable).resolve())
    with UpdateStore(install) as store:
        assert store.load() is None
    root = install.data_root
    manifest = root / "local/canary/fleet.yaml"
    revision = install.preflight()

    def observe():
        git = install.source / ".git"
        tracked = (manifest, root / "state/config.json", root / "state/update.lock",
                   root / "state/runtime-use.lock", root / "state/update.json",
                   manifest.parent / "runtime/bots/worker/data/.stopped",
                   git / "HEAD", git / "index", git / "FETCH_HEAD", git / "packed-refs",
                   *sorted(p for p in (git / "refs").rglob("*") if p.is_file()))
        return {f: (f.stat().st_ino, f.stat().st_mtime_ns, f.read_bytes()) if f.exists() else None
                for f in tracked}

    def forecast(*, stopped):
        before = observe()
        started = time.monotonic()
        read = subprocess.run([install.cli, "--root", root, "host", "update", "plan", revision,
                               "--inputs", "published", "--json"], cwd=fixture.base, env=fixture.environment(),
                              capture_output=True, text=True, timeout=10)
        print(f"installed forecast stopped={stopped}: {time.monotonic() - started:.3f} s")
        assert read.returncode == 6 and not read.stderr
        frame = json.loads(read.stdout)
        assert frame["read_only"] and "plan_id" not in frame
        assert observe() == before
        # This fixture has no preparation receipt. Neither target admission nor
        # inherited settings are knowable, even with complete current evidence.
        assert {"effective_settings_unknown", "preparation_unverified"} <= set(frame["blockers"])
        assert frame["current"] == revision and frame["scope"] == "current_only"
        row, = frame["fleets"]
        assert row["name"] == "canary"
        assert row["fleet"] == ("changed" if stopped else "unchanged")
        assert ("pending_edits" in frame["blockers"]) == stopped
        services = frame["services"]
        assert services["resume_candidates"] == (1 if stopped else 2)
        assert services["verified_stops"] == int(stopped)
        assert services["unknown_bots"] == 0

    bots = roster(fleet)
    assert bots.keys() == {"manager", "worker"}
    assert all(bot["session"] == "ready" for bot in bots.values())
    before = fleet.exercise("servers")["servers"]
    assert before["manager"] and before["worker"]
    forecast(stopped=False)
    assert fleet.exercise("servers")["servers"] == before
    assert fleet("bot", "stop", "worker")["state"] == "stopped"
    with manifest.open("a") as f:
        f.write("\n# pending author edit\n")
    forecast(stopped=True)
    assert fleet.exercise("servers")["servers"] == {"manager": before["manager"], "worker": None}


def test_explicit_stop_survives_watchdog_tick(fleet):
    assert fleet("bot", "stop", "worker")["state"] == "stopped"
    time.sleep(60)  # allow one full production interval before the due sweep
    fleet.exercise("tick")
    assert_watchdog_samples(fleet, 1, 0)
    worker = roster(fleet)["worker"]
    assert not worker["enrolled"] and worker["state"] == "stopped" and worker["session"] == "absent"


def test_repeated_worker_loss_recovers_once_per_sweep(fleet):
    """Today's control is one real supervisor kick per due watchdog sweep."""
    fleet.exercise("crash", "--repeat")
    for attempt in (1, 2):
        assert wait_for_session(fleet, "lost", time.monotonic() + 45)["enrolled"]
        started = time.monotonic()
        sweep_after_loss(fleet)
        time.sleep(max(0, 60 - (time.monotonic() - started)))
        events = fleet("event", "list", "--bot", "worker", "--type", "keepalive_restart")["items"]
        assert len(events) == attempt
        assert_watchdog_samples(fleet, attempt, attempt)
    assert wait_for_session(fleet, "lost", time.monotonic() + 45)["enrolled"]
    assert fleet.exercise("clear")["recurring_exits"] == 2
    deadline = time.monotonic() + 120
    sweep_after_loss(fleet)
    assert wait_for_session(fleet, "ready", deadline)["state"] == "healthy"
    # Stay up past the prior failure interval.
    time.sleep(FAULT_EXIT_SECONDS + 1)
    assert roster(fleet)["worker"]["session"] == "ready"
    assert len(fleet("event", "list", "--bot", "worker", "--type", "keepalive_restart")["items"]) == 3
    assert_watchdog_samples(fleet, 3, 3)


def test_concurrent_sends_to_one_pane_have_distinct_intact_receipts(fleet):
    """Two overlapping public sends of the numbered payloads from #2036."""
    fleet.prime_manager()
    ready = Barrier(2, timeout=30)

    def send(letter):
        text = "".join(f"{letter}{i:04d} " for i in range(1, 301))
        request = str(uuid4())
        ready.wait()
        started = time.monotonic()
        sent = fleet("message", "send", "--to", "manager", "--text", text, "--request-id", request)
        finished = time.monotonic()
        assert sent["recording"] == "committed" and sent["delivery"] == "received"
        receipt = fleet("message", "receipt", sent["message_id"])
        assert receipt["message_id"] == sent["message_id"]
        assert receipt["receipt_observation"] == "received"
        assert receipt["integrity_verdict"] == "delivered"
        return started, finished, sent["message_id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(send, ("A", "B"))
    a_start, a_end, a_id = first
    b_start, b_end, b_id = second
    assert max(a_start, b_start) < min(a_end, b_end)
    assert a_id != b_id
