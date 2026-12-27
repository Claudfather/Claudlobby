"""Black-box checks on the current runtime. A real user supervisor is required."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Barrier
import time
from uuid import uuid4

import pytest

from claudlobby.canary_agent import FAULT_EXIT_SECONDS
from claudlobby.canary_fixture import OUTAGE, PAIRED
from harness.cost_baseline import prime_recipient
from tests.conftest import ScratchPlaneEnv, constructed_env
from tests.fixtures.pulse_channel import LOG as ALERT_LOG, offline_channel
from tests.fixtures.pulse_clock import pulse_clock

pytestmark = pytest.mark.harness

REMINDER_INTERVAL = "FLEET_PULSE_RENOTIFY_AFTER_S"
RETRY_INTERVAL = "FLEET_PULSE_HELD_PUSH_FLOOR_S"


class ChangingInventory(RuntimeError):
    """A reconcile read straddled a launchd activity transition."""


def result(cli, env, *args, expected_error=None):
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
    if expected_error:
        status, code, *said = expected_error
        assert run.returncode == status, (run.stdout, run.stderr)
        response = json.loads(run.stdout)
        assert response["ok"] is False and response["error"]["code"] == code
        assert all(text in response["error"]["message"] for text in said), response["error"]
        return response["data"]
    assert run.returncode == 0, (run.stdout, run.stderr)
    response = json.loads(run.stdout)
    assert response["ok"] is True
    return response["data"]


@pytest.fixture
def fleet(test_cli, request):
    outer = constructed_env()
    options = getattr(request, "param", ())
    fixture = result(test_cli, outer, "canary", "up", *options)
    identifier = fixture["id"]
    try:
        listed = result(test_cli, outer, "canary", "list")["items"]
        assert any(item["id"] == identifier and item["root"] == fixture["root"] for item in listed)
        root = Path(fixture["root"])
        # The CLI allocated this single short-lived root for this fixture.
        scratch = ScratchPlaneEnv(root.parent, test_cli)
        recording = scratch(root, socket=Path(fixture["socket"]), cli=Path(fixture["cli"]))
        env = constructed_env(**recording, HOME=fixture["home"], TMPDIR=fixture["tmpdir"],
                              GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                              XDG_CONFIG_HOME=Path(fixture["home"]) / ".config")
        if sys.platform == "linux":
            env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"

        def call(*args, expected_error=None, scope=fixture["fleet"]):
            return result(fixture["cli"], env, "--root", root, "--fleet", scope, *args,
                          expected_error=expected_error)

        call.fixture_id = identifier
        call.removal = fixture["remove"]
        call.own_down = lambda **expected: result(fixture["cli"], env, "canary", "down", identifier, **expected)

        def exercise(action, *options):
            return result(test_cli, outer, "canary", action, identifier, *options)

        def wait_for_manager(launch):
            if "--slow-manager" in options:
                markers = ["listening", "delayed prompt drawn"]
                lines = wait_for_input_receipt(call, "manager", markers[-1], count=launch)
                assert [line for line in lines if line in markers] == markers * launch

        def channel_pulse(*, scope=fixture["fleet"]):
            with offline_channel(env, fixture) as child:
                return result(fixture["cli"], child, "--root", root, "--fleet", scope, "fleet", "pulse")

        def prime_manager():
            prime_recipient([fixture["cli"], "--json", "--root", root, "--fleet", fixture["fleet"]], env, root)

        @contextmanager
        def registered_units():
            # Retain the two real definitions for one pulse after a stop.
            # This home is private to the reader. No unit is re-enrolled.
            linux = sys.platform == "linux"
            relative = ".config/systemd/user" if linux else "Library/LaunchAgents"
            suffix = ".service" if linux else ".plist"
            with tempfile.TemporaryDirectory(dir=fixture["tmpdir"]) as directory:
                home = Path(directory)
                (home / relative).mkdir(parents=True)
                for bot in ("manager", "worker"):
                    name = fixture["prefix"] + "." + bot + suffix
                    shutil.copyfile(Path(fixture["home"]) / relative / name, home / relative / name)
                yield home

        def pulse(*, scope=fixture["fleet"], shorten=None, clock_epoch=None, registration_home=None):
            command_env = env.copy()
            if registration_home is not None:
                # Keep the CLI and the supervisor's registration lookup in the same home.
                command_env.update(HOME=str(registration_home),
                                   XDG_CONFIG_HOME=str(registration_home / ".config"))
            if shorten is not None:
                # Make this pulse overdue even on a whole-second clock.
                time.sleep(2.1)
                command_env[shorten] = "1"
            with pulse_clock(command_env, clock_epoch) as child_env:
                return result(fixture["cli"], child_env, "--root", root, "--fleet", scope, "fleet", "pulse")

        def worker_unit(action, *options):
            run = subprocess.run(["systemctl", "--user", action, *options, fixture["prefix"] + ".worker.service"],
                                 env=env, text=True, capture_output=True, timeout=30)
            return run.returncode, run.stdout + run.stderr

        call.registered_units = registered_units
        call.worker_unit = worker_unit
        call.pulse = pulse
        call.home = Path(fixture["home"])
        call.prime_manager = prime_manager
        call.exercise = exercise
        call.channel_pulse = channel_pulse
        call.wait_for_manager = wait_for_manager
        call.wait_for_manager(1)
        yield call
    finally:
        removed = result(test_cli, outer, "canary", "down", identifier)
        assert removed == {"removed": True, "id": identifier}
        assert all(item["id"] != identifier for item in result(test_cli, outer, "canary", "list")["items"])


def roster(fleet, tries=5):
    """Every bot's row. launchd can change a job's activity during one read, so that read alone is done again.
    A caller with a deadline of its own takes one try at a time."""
    while True:
        tries -= 1
        try:
            return {row["bot"]: row for row in fleet("fleet", "reconcile")["bots"]}
        except ChangingInventory:
            if tries <= 0:
                raise
            time.sleep(1)


def bot_log(fleet, bot, filename):
    # The public read groups several logs in one item. A line echoed in
    # another log must not stand in for the startup or watchdog record.
    # Each submission can arrive in several reads. Keep the first launch
    # visible even after two slow prompts, controls and repeated alerts.
    item, = fleet("bot", "logs", bot, "--lines", "200")["items"]
    assert item["bot"] == bot and item["status"] == "read"
    _, header, tail = item["text"].partition(f"=== [canary] {bot}/{filename} — ")
    assert header, (bot, filename)
    return tail.partition("\n")[2].partition("\n=== [")[0]


def subreaper_pair(bot, log):
    # The launcher reports adoption only after checking the server's parent.
    reports = re.findall(r" SUBREAPER (.*)", log)
    assert len(reports) == 1, (bot, "expected one SUBREAPER report", reports)
    report = reports[0]
    if sys.platform == "linux":
        pair = re.fullmatch(r"subreaper=([1-9][0-9]*) server=([1-9][0-9]*) adopted=yes", report)
        assert pair, (bot, report)
        return pair.groups()
    if sys.platform == "darwin":
        assert report == "not used: Darwin has no child subreaper"
    return ()


def test_full_fleet_boots_cold_ready(fleet, test_cli):
    bots = roster(fleet)
    assert bots.keys() == {"worker", "manager"}
    assert fleet("fleet", "uptime", "--window", "24h")["bots"].keys() == bots.keys()
    linux = sys.platform == "linux"
    processes = set()
    for row in bots.values():
        assert row["enrolled"] and row["state"] == "healthy" and row["session"] == "ready"
        log = bot_log(fleet, row["bot"], "startup.log")
        assert " READY — non-channel bot" in log
        processes.update(subreaper_pair(row["bot"], log))
    if linux:
        assert len(processes) == 2 * len(bots)
    assert not fleet("event", "list", "--type", "bot_subreaper_unavailable")["items"]
    assert not fleet("event", "list", "--type", "rc_timeout")["items"]
    # Its own CLI cannot remove it. It names the one that can, and has stopped nothing.
    servers = fleet.exercise("servers")["servers"]
    fleet.own_down(expected_error=(4, "conflict", "Nothing was stopped", f"Run: {fleet.removal}"))
    assert shlex.split(fleet.removal) == [str(test_cli), "canary", "down", fleet.fixture_id]
    assert fleet.exercise("servers")["servers"] == servers and roster(fleet).keys() == bots.keys()
    assert all(row["state"] == "healthy" and row["session"] == "ready" for row in roster(fleet).values())


def bot_events(fleet, bot, event):
    return fleet("event", "list", "--type", event, "--bot", bot)["items"]


def heartbeats(fleet, bot):
    rows = fleet("plane", "samples", "bot.heartbeat", "--kind", "bot_instance",
                 "--subject", f"bot:canary/{bot}", "--since", "1h")["samples"]
    return [row["value"] for row in rows]


@pytest.fixture
def tokenless_fleet(fleet):
    yield fleet
    # The failed readiness gate can leave an unconfirmed native session.
    # Have the offline agent exit before normal lifecycle teardown.
    if fleet("bot", "status", "worker")["bot"]["tmux_alive"]:
        fleet.exercise("crash")
        wait_for_session(fleet, "lost", time.monotonic() + 20)


@pytest.mark.parametrize("fleet", [("--tokenless-bridge",)], indirect=True)
def test_only_declared_tokenless_bot_is_exempt(tokenless_fleet):
    """#608. The same missing token is a bring-up and pulse fault only for the worker."""
    fleet = tokenless_fleet
    assert not roster(fleet)["worker"]["enrolled"]
    manager = fleet.exercise("servers")["servers"]["manager"]
    assert manager["pane"]
    assert fleet("event", "list", "--type", "bridge_down")["items"] == []
    failure = fleet("bot", "start", "worker", expected_error=(6, "unavailable", "worker has no Telegram token"))
    assert failure["native_outcome"] == "unknown"
    for bot, verdict in (("manager", "BRIDGE_SKIP — no token by design"),
                         ("worker", "BRIDGE_MISSING no_token — escalated tmux-first; keepalive CANNOT heal")):
        wait_for_log(fleet, bot, "startup.log", lambda lines: any(verdict in line for line in lines), verdict)
    timeout, = fleet("event", "list", "--type", "rc_timeout")["items"]
    assert timeout["bot"] == "worker" and timeout["data"]["last_state"] == "no_token"
    startup, = fleet("event", "list", "--type", "bridge_down")["items"]
    assert startup["source"] == "alert"
    assert startup["data"]["reason"].startswith("worker Telegram bridge no_token at bring-up")
    # Only live panes are checked. A lost manager would also stay quiet.
    pulse = fleet("fleet", "pulse")
    assert pulse["tick"] == "completed"
    assert any(line.split()[:2] == ["manager", "up"] for line in pulse["summary"].splitlines())
    assert fleet.exercise("servers")["servers"]["manager"] == manager
    down, = fleet("event", "list", "--type", "bridge_down", "--source", "pulse")["items"]
    assert down["bot"] == "worker" and down["data"]["state"] == "no_token"


def check_static_panes(fleet, *, shorten=None):
    before = fleet.exercise("servers")["servers"]
    assert all(before.values())
    assert fleet("fleet", "pulse")["tick"] == "completed"
    assert not fleet("event", "list", "--type", "unit_missing")["items"]
    assert not fleet("event", "list", "--type", "pane_stuck")["items"]
    if shorten is None:  # a shortened pulse already waits longer than this
        time.sleep(1.1)  # fixture's configured unchanged interval
    pulse = fleet.pulse(shorten=shorten)
    assert pulse["tick"] == "completed"
    assert any(line.split()[:2] == ["worker", "up"] for line in pulse["summary"].splitlines())
    assert fleet.exercise("servers")["servers"] == before
    manager = bot_events(fleet, "manager", "pane_stuck")
    worker = bot_events(fleet, "worker", "pane_stuck")
    # The manager waits at its prompt, so no sweep calls it stuck, with or
    # without an idle marker (#3502).
    assert not manager
    for bot, rows in (("manager", manager), ("worker", worker)):
        for row in rows:
            assert row["fleet"] == "canary" and row["bot"] == bot and row["source"] == "pulse"
            assert row["type"] == "pane_stuck" and row["data"]["elapsed_seconds"] >= 1
    return manager, worker


def mark_for_reload(fleet):
    reload = fleet("fleet", "reload")
    assert not reload["plugins_refreshed"]
    assert sorted(reload["bots_marked"]) == ["manager", "worker"]


def request_reload(fleet):
    worker_input = bot_log(fleet, "worker", "canary-input.log")
    assert "listening" in worker_input
    mark_for_reload(fleet)
    return worker_input


def wait_for_log(fleet, bot, filename, ready, expected):
    deadline = time.monotonic() + 15
    while True:
        lines = bot_log(fleet, bot, filename).splitlines()
        if ready(lines):
            return lines
        assert time.monotonic() < deadline, (bot, filename, expected, lines)
        time.sleep(0.2)


def wait_for_input_receipt(fleet, bot, receipt, *, count=1):
    return wait_for_log(fleet, bot, "canary-input.log", lambda lines: lines.count(receipt) >= count,
                        (receipt, count))


def check_commands(bot, lines):
    assert [line for line in lines if line.startswith("/reload")] == [
        "/reload-plugins", "/reload-skills"], (bot, lines)


def check_manager_only_reload(fleet, worker_input):
    reloaded, = fleet("event", "list", "--type", "keepalive_reload")["items"]
    assert reloaded["bot"] == "manager"
    assert bot_log(fleet, "worker", "canary-input.log") == worker_input
    received = bot_log(fleet, "manager", "canary-input.log").splitlines()
    check_commands("manager", received)
    return received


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
    worker_input = request_reload(fleet)
    # Sample only after pulse so keepalive cannot supply an idle marker.
    fleet.exercise("tick")
    check_manager_only_reload(fleet, worker_input)
    sample, = heartbeats(fleet, "worker")
    assert sample["state"] == "BUSY"
    if activity == "tool":
        assert 0 <= sample["marker_age_s"] < 180
        # The BUSY tick left no idle marker, and the pane shows no turn and no
        # prompt, so the Read alone spares the worker. Age it for one pulse
        # (#7, #611), and that pulse names the same pane.
        assert fleet.pulse()["tick"] == "completed"
        assert not bot_events(fleet, "worker", "pane_stuck")
        assert fleet.pulse(shorten="KEEPALIVE_ACTIVE_WINDOW_S")["tick"] == "completed"
        stuck, = bot_events(fleet, "worker", "pane_stuck")
        assert stuck["source"] == "pulse"
        assert bot_log(fleet, "worker", "canary-input.log") == worker_input
    else:
        assert "marker_age_s" not in sample
        # Same watched turn and threshold as the stalled control, but
        # this turn has never called a tool (#934).
        time.sleep(1.1)
        assert fleet("fleet", "pulse")["tick"] == "completed"
        for event in ("activity_stuck", "boot_stranded"):
            assert not bot_events(fleet, "worker", event)


@pytest.mark.parametrize("fleet,worker_state,expected,duration", [
    (("--worker-activity", "held"), "HELD", "input_held", "held_seconds"),
    (("--worker-activity", "stalled"), "BUSY", "activity_stuck", "elapsed_seconds"),
], indirect=["fleet"])
def test_reload_and_alert_follow_worker_activity(fleet, worker_state, expected, duration):
    before = fleet.exercise("servers")["servers"]
    worker_input = request_reload(fleet)
    time.sleep(2.1)  # let both real Read calls age past the one-second busy window
    prior = bot_log(fleet, "manager", "canary-input.log").splitlines()
    assert prior and prior[0] == "listening"
    fleet.exercise("tick")
    for bot, state in (("manager", "IDLE"), ("worker", worker_state)):
        sample, = heartbeats(fleet, bot)
        assert sample["state"] == state
        assert sample["marker_age_s"] > 1
        assert f" {state} " in bot_log(fleet, bot, "keepalive.log")
    time.sleep(1.1)  # held and observed intervals start at the tick
    assert fleet("fleet", "pulse")["tick"] == "completed"
    events = fleet("event", "list", "--source", "pulse")
    assert events["next_cursor"] is None
    alert, = [row for row in events["items"] if row["type"] in {"input_held", "activity_stuck"}]
    assert alert["bot"] == "worker" and alert["type"] == expected
    assert alert["data"][duration] >= 1
    received = check_manager_only_reload(fleet, worker_input)
    push, = [line for line in received if line.startswith("[FLEET-PULSE]")]
    assert push.startswith(f"[FLEET-PULSE] worker {expected}")
    # The alert follows the two clean submits. An extra Enter on the
    # fresh prompt is a third submission even if both reloads succeeded.
    assert received[:len(prior)] == prior
    assert [line for line in received[len(prior):] if line != "input"] == [
        "/reload-plugins", "/reload-skills", push]
    if worker_state == "HELD":
        assert alert["data"]["turn"] == "none"
        assert "operator presses Enter in its pane" in push and "do not restart" in push
    # No second reload request. The first one must still be pending for
    # the worker, and already consumed for the manager.
    fleet.exercise("clear", "--activity")
    wait_for_input_receipt(fleet, "worker", "prompt reset")
    fleet.exercise("tick")
    rows = fleet("event", "list", "--type", "keepalive_reload")["items"]
    assert sorted(row["bot"] for row in rows) == ["manager", "worker"]
    for bot in ("worker", "manager"):
        lines = bot_log(fleet, bot, "canary-input.log").splitlines()
        check_commands(bot, lines)
    assert [sample["state"] for sample in heartbeats(fleet, "worker")] == [worker_state, "IDLE"]
    assert [sample["state"] for sample in heartbeats(fleet, "manager")] == ["IDLE", "IDLE"]
    assert not fleet("event", "list", "--type", "keepalive_restart")["items"]
    assert fleet.exercise("servers")["servers"] == before


def manager_receipts_after_control(fleet):
    # A verified message drains earlier input, including any extra Enter.
    # One submission can span many input chunks.
    fleet.prime_manager()
    lines = bot_log(fleet, "manager", "canary-input.log").splitlines()
    assert lines and lines[0] == "listening", "incomplete receiver log"
    return [line for line in lines if line != "input"]


@pytest.mark.parametrize("fleet", [("--manager-dialog",)], indirect=True)
def test_authored_prompt_is_submitted_only_on_fresh_start(fleet):
    before = fleet.exercise("servers")["servers"]
    # READY precedes the launcher's decision to submit or skip the prompt.
    wait_for_input_receipt(fleet, "manager", "authored startup")
    fresh = ["listening", "authored startup", "other"]
    assert manager_receipts_after_control(fleet) == fresh
    resumed = " NATIVE RESUME "
    assert resumed not in bot_log(fleet, "manager", "startup.log")
    assert fleet("bot", "restart", "manager")["handoff"] == "native_session"
    wait_for_log(fleet, "manager", "startup.log", lambda lines: any(resumed in line for line in lines), resumed)
    after = fleet.exercise("servers")["servers"]
    assert after["manager"]["pane"] != before["manager"]["pane"]
    assert after["worker"] == before["worker"]
    assert manager_receipts_after_control(fleet) == fresh + ["listening", "resumed", "other"]


@pytest.mark.parametrize("fleet", [("--manager-dialog",)], indirect=True)
def test_unreadable_manager_after_idle_is_not_a_stalled_turn(fleet):
    before = fleet.exercise("servers")["servers"]
    mark_for_reload(fleet)
    time.sleep(2.1)  # the manager's Read must no longer imply a busy turn
    fleet.exercise("tick")
    idle, = heartbeats(fleet, "manager")
    assert idle["state"] == "IDLE" and idle["marker_age_s"] > 1
    check_commands("manager", wait_for_input_receipt(fleet, "manager", "dialog shown"))
    fleet.exercise("tick")
    history = heartbeats(fleet, "manager")
    assert [sample["state"] for sample in history] == ["IDLE", "UNKNOWN"]
    for count in (1, 2):
        time.sleep(1.1)  # cross both thresholds and keep the sweeps in distinct seconds
        assert fleet.channel_pulse()["tick"] == "completed"
        assert bot_log(fleet, "manager", ALERT_LOG).splitlines() == ["manager pane_unknown"]
        rows = bot_events(fleet, "manager", "pane_unknown")
        assert len(rows) == count
        for row in rows:
            assert row["fleet"] == "canary" and row["bot"] == "manager" and row["source"] == "pulse"
            assert row["data"]["unknown_seconds"] >= 1
        assert not bot_events(fleet, "manager", "activity_stuck")
    assert rows[0]["data"]["unknown_since_epoch"] == rows[1]["data"]["unknown_since_epoch"]
    assert fleet.exercise("servers")["servers"] == before
    calls = bot_events(fleet, "manager", "tool_call")
    assert len(calls) == 1 and calls[0]["data"]["tool"] == "Read"
    stop_start_before_tick(fleet, before, "manager", "worker", rows[0]["data"]["unknown_since_epoch"])
    assert bot_events(fleet, "manager", "pane_unknown") == rows
    assert bot_events(fleet, "manager", "tool_call") == calls


def stop_start_before_tick(fleet, before, bot, peer, since):
    # A planned restart requires an idle pane. Use an explicit stop here.
    assert fleet("bot", "stop", bot, "--now")["state"] == "stopped"
    stopped = roster(fleet)
    assert not stopped[bot]["enrolled"] and stopped[bot]["session"] == "absent"
    assert stopped[peer]["session"] == "ready"
    assert fleet("bot", "start", bot)["state"] == "running"
    after = fleet.exercise("servers")["servers"]
    assert after[bot]["pane"] != before[bot]["pane"]
    assert after[peer] == before[peer]
    # Pulse before a new watchdog observation. The old one must still
    # be within its five-minute freshness window, ruling out expiry.
    assert fleet("fleet", "pulse")["tick"] == "completed"
    assert 0 <= time.time() - since < 300
    return after


def observe_worker_alert(fleet, state, event, count=1):
    fleet.exercise("tick")
    assert [row["state"] for row in heartbeats(fleet, "worker")] == [state] * count
    time.sleep(1.1)  # both fixture thresholds run from the first watchdog observation
    assert fleet("fleet", "pulse")["tick"] == "completed"
    alerts = bot_events(fleet, "worker", event)
    assert len(alerts) == count
    return alerts


@pytest.mark.parametrize("fleet", [("--worker-activity", "held")], indirect=True)
def test_worker_hold_starts_over_after_stop_and_start(fleet):
    before = fleet.exercise("servers")["servers"]
    time.sleep(2.1)  # age the offline agent's Read beyond its busy window
    first, = observe_worker_alert(fleet, "HELD", "input_held")
    # Only this disposable provider recreates the same synthetic text.
    after = stop_start_before_tick(fleet, before, "worker", "manager", first["data"]["held_since_epoch"])
    assert bot_events(fleet, "worker", "input_held") == [first]
    time.sleep(2.1)  # the new worker also starts with a Read
    both = observe_worker_alert(fleet, "HELD", "input_held", count=2)
    assert first in both
    assert max(row["data"]["held_since_epoch"] for row in both) > first["data"]["held_since_epoch"]
    assert fleet.exercise("servers")["servers"] == after


@pytest.mark.parametrize("fleet", [("--worker-activity", "limited")], indirect=True)
def test_account_limit_outlives_its_pane_until_a_new_tick(fleet):
    before = fleet.exercise("servers")["servers"]
    # Process identity can arrive before StopFailure finishes and the
    # display can precede a staged hook event. Retry only the reads.
    wait_for_input_receipt(fleet, "worker", "limit shown")
    deadline = time.monotonic() + 15
    while not (hits := bot_events(fleet, "worker", "usage_limit_hit")):
        assert time.monotonic() < deadline, "no recorded StopFailure"
        time.sleep(0.2)
    hit, = hits
    assert hit["source"] == "hook" and hit["data"]["limit_line"] == "You've hit your session limit"
    first, = observe_worker_alert(fleet, "LIMIT", "usage_limit_held")
    data = first["data"]
    assert data["reset_epoch"] is None and data["resume"] == "off"
    assert data["limit"] == "session limit"

    # The account observation must survive startup, unlike a pane hold.
    after = stop_start_before_tick(fleet, before, "worker", "manager", data["since_epoch"])
    both = bot_events(fleet, "worker", "usage_limit_held")
    assert len(both) == 2 and first in both
    assert all(row["data"] == data for row in both)
    # The resumed worker presents an empty prompt. Only now can the
    # watchdog retire the old observation.
    fleet.exercise("tick")
    assert [row["state"] for row in heartbeats(fleet, "worker")] == ["LIMIT", "IDLE"]
    assert fleet("fleet", "pulse")["tick"] == "completed"
    assert bot_events(fleet, "worker", "usage_limit_held") == both
    assert bot_events(fleet, "worker", "usage_limit_hit") == [hit]
    assert not bot_events(fleet, "worker", "keepalive_limit_resume")
    assert fleet.exercise("servers")["servers"] == after


def test_pane_stuck_fires_on_static_worker(fleet):
    check_idle_manager_and_static_worker(fleet)


@pytest.mark.parametrize("fleet", [("--manager-dialog",)], indirect=True)
def test_idle_manager_after_a_read_is_spared_while_the_worker_stays_stuck(fleet):
    wait_for_input_receipt(fleet, "manager", "authored startup")
    call, = bot_events(fleet, "manager", "tool_call")
    assert call["data"]["tool"] == "Read"
    # Pulse reads its own activity window, independently of the manager's tick.
    check_idle_manager_and_static_worker(fleet, shorten="KEEPALIVE_ACTIVE_WINDOW_S")
    sample, = heartbeats(fleet, "manager")
    assert sample["state"] == "IDLE" and sample["marker_age_s"] > 1


def check_idle_manager_and_static_worker(fleet, *, shorten=None):
    manager, worker = check_static_panes(fleet, shorten=shorten)
    assert len(worker) == 1

    # Only the manager waits at a prompt. After keepalive observes idle,
    # the same pulse must still report the static worker (#415).
    fleet.exercise("tick")
    assert fleet("bot", "status", "manager")["bot"]["pane_state"] == "IDLE"
    pulse = fleet.pulse(shorten=shorten)
    assert pulse["tick"] == "completed"
    assert any(line.split()[:2] == ["manager", "up"] for line in pulse["summary"].splitlines())
    assert bot_events(fleet, "manager", "pane_stuck") == manager
    assert len(bot_events(fleet, "worker", "pane_stuck")) == 2


@pytest.mark.parametrize("fleet", [("--with-env-tiers",)], indirect=True)
def test_environment_tiers_survive_worker_stop_and_start(fleet):
    # The worker reports only the fixed canary labels it received. The
    # operator command independently explains the sources without values.
    expected = {"HOST": "host", "ROOT": "root", "FLEET": "fleet", "BOT": "bot",
                "CONTEST": "bot", "GUARDED": "host", "BLANK": ""}

    def check_launch(count):
        records = bot_log(fleet, "worker", "canary-tiers.log").splitlines()
        assert [json.loads(row) for row in records] == [{**expected, "host_placeholder": True}] * count
        for key, value in expected.items():
            name = f"CANARY_TIER_{key}"
            blank = key == "BLANK"
            report = fleet("config", "explain", name, "--bot", "worker",
                           expected_error=(4, "conflict") if blank else None)
            item, = report["items"]
            assert item["name"] == name
            assert item["tier"] == ("fleet" if blank else value)
            assert item["state"] == ("BLANKED" if blank else "SET")
            assert item["blanked"] == (["host"] if blank else [])
            if key == "CONTEST":
                assert item["shadowed"] == ["host", "root", "fleet"]
                assert [(row["tier"], row["state"]) for row in report["tiers"]] == [
                    (tier, "present") for tier in ("host", "root", "fleet", "bot")
                ]
                assert Path(report["tiers"][0]["path"]) == fleet.home / ".env"

    before = fleet.exercise("servers")["servers"]
    check_launch(1)
    # The six fleet-visible test keys have no declared consumer. The
    # worker-only key is outside the fleet credential report.
    reconcile = fleet("host", "credentials", "reconcile", expected_error=(4, "conflict"))
    findings = reconcile["findings"]
    assert {row["subject"] for row in findings if row["verdict"] == "FAIL"} == {
        "CANARY_TIER_" + key for key in expected if key != "BOT"
    }
    finding, = [row for row in findings if row["subject"] == "GITHUB_PAT"]
    assert finding["shape"] == 1 and finding["verdict"] == "OK"
    assert "host tier" in finding["detail"]

    assert fleet("bot", "stop", "worker", "--now")["state"] == "stopped"
    assert fleet.exercise("servers")["servers"] == {"manager": before["manager"], "worker": None}
    assert fleet("bot", "start", "worker")["state"] == "running"
    after = fleet.exercise("servers")["servers"]
    assert after["worker"]["pane"] != before["worker"]["pane"]
    assert after["manager"] == before["manager"]
    check_launch(2)


@pytest.mark.parametrize("fleet", [("--with-legacy-pulse",)], indirect=True)
def test_stopped_worker_stays_down_through_pulse(fleet):
    def check_stop():
        bots = roster(fleet)
        assert bots["worker"]["state"] == "stopped"
        assert not bots["worker"]["enrolled"] and bots["worker"]["session"] == "absent"
        assert bots["manager"]["session"] == "ready"

    def stopped_pulse(epoch):
        pulse = fleet.pulse(clock_epoch=epoch)
        assert pulse["tick"] == "completed"
        assert any(line.split()[:3] == ["worker", "stopped", "stopped"]
                   for line in pulse["summary"].splitlines())

    # Bracket the whole-second stop record with the two simulated epochs.
    reminder = 3 * 24 * 3600
    early = int(time.time()) + reminder - 1
    stop = fleet("bot", "stop", "worker", "--now", "--reason", "offline maintenance")
    assert stop["state"] == "stopped" and stop["recording"] == "committed"
    due = int(time.time()) + reminder
    record, = bot_events(fleet, "worker", "bot_stopped")
    assert record["data"]["by"] == "operator"
    assert record["data"]["reason"] == "offline maintenance"
    check_stop()
    stopped = fleet.exercise("servers")["servers"]
    assert stopped["worker"] is None
    # Pulse the owner first in this fresh fixture. Both rosters send to one
    # manager's pane, so its log must hold no alert of the other one yet.
    before = manager_receipts_after_control(fleet)
    # Keep the simulated sweeps within a few minutes of one another.
    # A multi-day gap between sweeps would also page for a silent watchdog.
    stopped_pulse(early)
    check_stop()
    quiet = before + ["other"]
    assert manager_receipts_after_control(fleet) == quiet

    # Replay the same instant. The stop is at least three days old, but
    # the receipt written after the stop returned is still in its window.
    reminded = quiet + ["worker stop reminder"]
    for controls_sent in (1, 2):
        stopped_pulse(due)
        assert manager_receipts_after_control(fleet) == reminded + ["other"] * controls_sent
    check_stop()

    # Same absent session, same recipient. Only the owning roster
    # recorded a stop. The legacy roster must alert on its missing unit.
    pulse_two_alerts(fleet, 1)
    verify_manager_receipts(fleet, stopped, ["listening", UNIT_ALERT])
    missing, = fleet("event", "list", "--type", "unit_missing", scope="legacy")["items"]
    assert missing["data"]["session"] == "missing"
    worker = fleet("event", "list", "--bot", "worker")
    assert worker["next_cursor"] is None
    faults = {"unit_missing", "service_down", "session_missing", "crash_loop"}
    assert not [row for row in worker["items"] if row["type"] in faults]
    previous = {row["event_id"] for row in bot_events(fleet, "worker", "bot_started")}
    start = fleet("bot", "start", "worker")
    assert start["state"] == "running" and start["recording"] == "committed"
    resumed, = [row for row in bot_events(fleet, "worker", "bot_started") if row["event_id"] not in previous]
    assert resumed["data"]["by"] == "operator" and resumed["data"]["changed"] is True


@pytest.mark.parametrize("fleet", [("--with-legacy-pulse",)], indirect=True)
def test_stale_stop_cannot_hide_a_later_unit_loss(fleet):
    """#2243. Observe stop cleanup through the next public loss verdict."""
    before = manager_receipts_after_control(fleet)
    with fleet.registered_units() as home:
        stop = fleet("bot", "stop", "worker", "--now")
        assert stop["state"] == "stopped" and stop["recording"] == "committed"
        assert fleet.exercise("servers")["servers"]["worker"] is None
        # The registered files still exist in this view. The native service
        # and session are both gone. Advance past the 15-minute grace period.
        epoch = int(time.time()) + 15 * 60 + 1
        assert fleet.pulse(clock_epoch=epoch, registration_home=home)["tick"] == "completed"
        down, = bot_events(fleet, "worker", "service_down")
        assert down["data"]["session"] == "missing"
        assert down["data"]["state"] == ("inactive" if sys.platform == "linux" else "not-loaded")
        assert not bot_events(fleet, "worker", "unit_missing")
        # Each drain submits one control, recorded as "other".
        delivered = before + ["[FLEET-PULSE] worker service_down", "other"]
        assert manager_receipts_after_control(fleet) == delivered

    # Same stop and manager, with the original registration view restored.
    assert fleet.pulse(clock_epoch=epoch)["tick"] == "completed"
    lost, = bot_events(fleet, "worker", "unit_missing")
    assert lost["data"]["session"] == "missing"
    assert lost["data"]["unit"] == down["data"]["unit"]
    assert not bot_events(fleet, "worker", "session_missing")
    assert manager_receipts_after_control(fleet) == delivered + [UNIT_ALERT, "other"]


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
            worker = roster(fleet, tries=1)["worker"]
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


def legacy_pulse_events(fleet):
    events = fleet("event", "list", "--source", "pulse", scope="legacy")
    assert events["next_cursor"] is None
    return events["items"]


def pulse_two_alerts(fleet, count, **window):
    assert fleet.pulse(scope="legacy", **window)["tick"] == "completed"
    events = legacy_pulse_events(fleet)
    for bot, event in (("worker", "unit_missing"), ("absent", "session_missing")):
        assert [row["bot"] for row in events if row["type"] == event] == [bot] * count
    return {row["event_id"] for row in events}


@pytest.mark.parametrize("fleet", [("--with-legacy-pulse",)], indirect=True)
def test_held_manager_defers_both_alerts_without_typing(fleet):
    before = fleet.exercise("servers")["servers"]
    fleet.prime_manager()
    fleet.exercise("manager", "hold-draft")
    held = wait_for_input_receipt(fleet, "manager", "draft held")
    fleet.exercise("tick")
    sample, = heartbeats(fleet, "manager")
    assert sample["state"] == "HELD"
    pulse_two_alerts(fleet, 1)
    assert bot_log(fleet, "manager", "canary-input.log").splitlines() == held

    # Only the fixture can discard its own untouched input. The next pulse
    # must still deliver both alerts to this manager inside the quiet window.
    fleet.exercise("manager", "discard-draft")
    assert wait_for_input_receipt(fleet, "manager", "draft discarded") == held + ["draft discarded"]
    for count in (2, 3):
        pulse_two_alerts(fleet, count)
        verify_manager_receipts(fleet, before, ["listening", UNIT_ALERT])


def failed_pushes(fleet):
    return fleet("event", "list", "--type", "send_unsubmitted", scope="legacy")["items"]


def wait_for_next_fault(fleet, previous, sweep):
    deadline = time.monotonic() + 30
    while True:
        events = legacy_pulse_events(fleet)
        if any(row["type"] in {"unit_missing", "session_missing"} and row["event_id"] not in previous
               for row in events):
            return
        if sweep.done():
            sweep.result()
            pytest.fail("pulse ended before the prompt was drawn")
        assert time.monotonic() < deadline, events
        time.sleep(0.5)


@pytest.mark.parametrize("fleet", [("--with-legacy-pulse",)], indirect=True)
def test_replacement_prompt_drawn_mid_pulse_receives_both_alerts(fleet):
    before = fleet.exercise("servers")["servers"]
    first = pulse_two_alerts(fleet, 1)
    delivered = ["listening", UNIT_ALERT]
    manager = restart_alert_recipient(fleet, before, delivered)
    fleet.exercise("manager", "hide-prompt")
    blank = wait_for_input_receipt(fleet, "manager", "prompt hidden")
    assert blank[-1] == "prompt hidden"

    # A fresh fault proves this sweep has begun. It does not tell us when
    # the sender first inspected the pane.
    with ThreadPoolExecutor(max_workers=1) as pool:
        sweep = pool.submit(pulse_two_alerts, fleet, 2)
        wait_for_next_fault(fleet, first, sweep)
        assert bot_log(fleet, "manager", "canary-input.log").splitlines() == blank
        assert not sweep.done()
        fleet.exercise("manager", "accept-input")
        ready = wait_for_input_receipt(fleet, "manager", "prompt drawn")
        assert ready[:len(blank) + 1] == blank + ["prompt drawn"]
        sweep.result()
    verify_manager_receipts(fleet, {**before, "manager": manager}, delivered * 2)
    assert not failed_pushes(fleet)


def check_unresponsive_manager(fleet, *, previous_pulses=0):
    before = fleet.exercise("servers")["servers"]
    fleet.prime_manager()
    fleet.exercise("manager", "ignore-input")
    start = wait_for_input_receipt(fleet, "manager", "ignoring input")
    pulse_two_alerts(fleet, previous_pulses + 1)
    ignored = wait_for_input_receipt(fleet, "manager", "ignored input")
    # A single payload may arrive in multiple reads. Count waits in the Plane.
    assert ignored[:len(start)] == start
    assert set(ignored[len(start):]) == {"ignored input"}
    failed, = failed_pushes(fleet)
    assert failed["bot"] in {"absent", "worker"}
    assert failed["data"]["reason"] == "payload-not-shown"
    assert failed["data"]["session"] == "manager"
    assert failed["data"]["box"] == "drawn"

    pulse_two_alerts(fleet, previous_pulses + 2)
    assert bot_log(fleet, "manager", "canary-input.log").splitlines() == ignored
    fleet.exercise("manager", "accept-input")
    ready = wait_for_input_receipt(fleet, "manager", "accepting input")
    assert ready == ignored + ["accepting input"]
    # The same instance must still be quiet even when it accepts input again.
    pulse_two_alerts(fleet, previous_pulses + 3)
    assert bot_log(fleet, "manager", "canary-input.log").splitlines() == ready
    return before, failed


@pytest.mark.parametrize("fleet", [("--with-legacy-pulse",)], indirect=True)
@pytest.mark.parametrize("rollback", [False, True], ids=["short-floor", "clock-back"])
def test_retry_interval_expiry_delivers_both_to_same_manager(fleet, rollback):
    before, failed = check_unresponsive_manager(fleet)
    verify_manager_receipts(fleet, before, ["listening"])
    # A one-day rollback makes the real failure appear to be in the future.
    # Both paths must retry on this same manager without touching its state.
    if rollback:
        pulse_two_alerts(fleet, 4, clock_epoch=int(time.time()) - 24 * 3600)
    else:
        pulse_two_alerts(fleet, 4, shorten=RETRY_INTERVAL)
    verify_manager_receipts(fleet, before, ["listening", UNIT_ALERT])
    pulse_two_alerts(fleet, 5)
    verify_manager_receipts(fleet, before, ["listening", UNIT_ALERT])
    # A successful push clears the retry floor (#2120). Make only the
    # reminders due. A stale floor would still block both on this manager.
    pulse_two_alerts(fleet, 6, shorten=REMINDER_INTERVAL)
    verify_manager_receipts(fleet, before, ["listening", UNIT_ALERT, UNIT_ALERT])
    assert failed_pushes(fleet) == [failed]


@pytest.mark.parametrize("fleet", [("--with-legacy-pulse",)], indirect=True)
def test_unresponsive_manager_waits_once_until_replacement(fleet):
    # Close both alert windows first. Only the next manager rejects input.
    first = fleet.exercise("servers")["servers"]
    pulse_two_alerts(fleet, 1)
    delivered = ["listening", UNIT_ALERT]
    unresponsive = restart_alert_recipient(fleet, first, delivered)
    before, failed = check_unresponsive_manager(fleet, previous_pulses=1)
    assert before["manager"] == unresponsive
    manager = restart_alert_recipient(fleet, before, delivered + ["listening"])
    pulse_two_alerts(fleet, 5)
    lines = verify_manager_receipts(fleet, {**before, "manager": manager},
                                    delivered + ["listening"] + delivered)
    # The rejecting manager and its replacement really reused a session ID.
    sessions = [line for line in lines if line.startswith("tmux session ")]
    assert len(sessions) == 3 and sessions[-2] == sessions[-1]
    assert failed_pushes(fleet) == [failed]


def manager_starts(*options):
    return pytest.mark.parametrize("fleet", [options, (*options, "--slow-manager")],
                                   ids=["prompt", "slow"], indirect=True)


@manager_starts("--with-legacy-pulse")
def test_pulse_resolves_socket_independently_of_service(fleet):
    def check_pulse(column, count, *, shorten=None):
        pulse = fleet.pulse(scope="legacy", shorten=shorten)
        assert pulse["tick"] == "completed"
        rows = [line.split()[:3] for line in pulse["summary"].splitlines()]
        assert ["manager", "up", "ok"] in rows  # no service to check
        assert ["worker", column, "unit-missing"] in rows  # socket differs from service
        assert ["absent", "DOWN", "ok"] in rows  # no service, no session
        events = legacy_pulse_events(fleet)
        assert not any(row["type"] == "service_down" for row in events)
        lost = [row for row in events if row["type"] == "session_missing"]
        assert len(lost) == count
        assert all(row["fleet"] == "legacy" and row["bot"] == "absent" for row in lost)
        missing = [row for row in events if row["type"] == "unit_missing"]
        assert all(row["fleet"] == "legacy" and row["bot"] == "worker" for row in missing)
        # Only the second pulse sees a lost session. The unit never returns.
        sessions = ["up"] if count == 1 else ["missing"] + ["up"] * (count - 1)
        assert sorted(row["data"]["session"] for row in missing) == sessions

    # Only the session recovers. The legacy service stays missing through
    # the quiet window, its reminder and a change of recipient.
    delivered = ["listening", UNIT_ALERT]
    initial = fleet.exercise("servers")["servers"]
    check_pulse("up", 1)
    verify_manager_receipts(fleet, initial, delivered)
    with lost_worker(fleet) as original:
        assert original == initial["manager"]
        check_pulse("DOWN", 2)
        assert fleet.exercise("servers")["servers"] == {"manager": original, "worker": None}
    assert_watchdog_samples(fleet, 1, 1)
    check_pulse("up", 3)
    before = fleet.exercise("servers")["servers"]
    assert before["manager"] == original
    verify_manager_receipts(fleet, before, delivered)
    check_pulse("up", 4, shorten=REMINDER_INTERVAL)
    reminded = delivered + [UNIT_ALERT]
    verify_manager_receipts(fleet, before, reminded)
    check_pulse("up", 5)
    manager = restart_alert_recipient(fleet, before, reminded)
    check_pulse("up", 6)
    verify_manager_receipts(fleet, {"manager": manager, "worker": before["worker"]}, reminded + delivered)
    assert not fleet("event", "list", "--type", "unit_missing")["items"]
    assert not fleet("event", "list", "--type", "session_missing")["items"]


@pytest.mark.parametrize("fleet", [("--with-projects",)], indirect=True)
def test_pulse_reports_dirty_projects_and_age(fleet):
    expected = {
        "mixed": (1, [" M tracked.md", "?? .venv/"]),
        "untracked": (0, ["?? node_modules/"]),
        "capped": (0, [f"?? draft-{i:02}.md" for i in range(11)]),
    }
    seen = set()
    for sweep in (1, 2):
        if sweep == 2:
            time.sleep(1.1)  # pulse records elapsed whole seconds
        assert fleet("fleet", "pulse")["tick"] == "completed"
        events = fleet("event", "list", "--type", "wip_uncommitted")
        assert events["next_cursor"] is None
        assert len(events["items"]) == sweep * len(expected)
        fresh = [row for row in events["items"] if row["event_id"] not in seen]
        assert len(fresh) == len(expected)
        assert {row["data"]["repo"] for row in fresh} == expected.keys()
        for row in fresh:
            seen.add(row["event_id"])
            assert row["source"] == "pulse" and row["bot"] == "worker"
            data = row["data"]
            tracked, paths = expected[data["repo"]]
            assert data["dirty_tracked"] == tracked
            assert data["dirty_untracked"] == len(paths) - tracked
            assert data["dirty_files"] == data["paths_total"] == len(paths)
            assert data["paths"] == paths[:10]
            assert data["paths_shown"] == len(paths[:10])
            age = data["unchanged_for_s"]
            assert age == 0 if sweep == 1 else age >= 1


UNIT_ALERT = "[FLEET-PULSE] worker unit_missing"
ABSENT_ALERT = "[FLEET-PULSE] absent session_missing"
SESSION_ALERT = "[FLEET-PULSE] worker session_missing"
PEER_ALERT = "[FLEET-PULSE] absent unit_missing"
MANAGER_START_AND_ALERT = ["listening", SESSION_ALERT]
SESSION_REMINDER = MANAGER_START_AND_ALERT + [SESSION_ALERT]
SESSION_RECEIPTS = SESSION_REMINDER + MANAGER_START_AND_ALERT


@pytest.mark.parametrize("fleet", [("--with-legacy-pulse",)], indirect=True)
def test_two_missing_units_reach_the_channel_in_one_alert(fleet):
    """#2243. Two independent manager submissions and one fleet escalation."""
    before = manager_receipts_after_control(fleet)
    for sweep in (1, 2, 3):
        assert fleet.channel_pulse(scope=OUTAGE)["tick"] == "completed"
        events = fleet("event", "list", "--type", "unit_missing", scope=OUTAGE)["items"]
        assert sorted(row["bot"] for row in events) == ["absent"] * sweep + ["worker"] * sweep
        # Plane ingest may finish after the first window read. The log
        # accumulates from sweep one, so any extra post still fails here.
        if sweep >= 2:
            assert bot_log(fleet, "manager", ALERT_LOG).splitlines() == ["unit_missing on worker and absent"]
    received = manager_receipts_after_control(fleet)
    assert received[:len(before)] == before and received[-1] == "other"
    assert sorted(received[len(before):-1]) == [PEER_ALERT, UNIT_ALERT]


def check_session_pulse(fleet, state, count=None, *, shorten=None):
    pulse = fleet.pulse(shorten=shorten)
    assert pulse["tick"] == "completed"
    assert any(line.split()[:2] == ["worker", state] for line in pulse["summary"].splitlines())
    if count is not None:
        assert len(bot_events(fleet, "worker", "session_missing")) == count
    return pulse


@manager_starts("--with-legacy-pulse")
def test_only_reopened_session_alert_repeats_while_unit_stays_missing(fleet):
    """#831, #888. Each manager must receive both faults, then only the new loss."""
    def sweep(sessions, peers, *, epoch=None):
        pulse = fleet.pulse(scope=PAIRED, clock_epoch=epoch)
        assert pulse["tick"] == "completed"
        events = fleet("event", "list", "--source", "pulse", scope=PAIRED)
        assert events["next_cursor"] is None
        for event, bot, count in (("session_missing", "worker", sessions), ("unit_missing", "absent", peers)):
            assert [r["bot"] for r in events["items"] if r["type"] == event] == [bot] * count

    def receipts(expected, peer_lines=None):
        # Drain outstanding input, then check by launch that the second
        # fault reaches the same manager once per session alert.
        fleet.prime_manager()
        lines = check_alert_receipts(fleet, expected)
        peer = [PEER_ALERT if s == SESSION_ALERT else s for s in peer_lines or expected]
        assert [s for s in lines if s in ("listening", PEER_ALERT)] == peer

    with lost_worker(fleet) as original:
        # The two real submissions fall between these readings. Probe
        # either side without depending on how long a sweep takes.
        six_hours = 6 * 3600
        early = int(time.time()) + six_hours - 1
        sweep(1, 1)
        receipts(MANAGER_START_AND_ALERT)
        due = int(time.time()) + six_hours + 1
        sweep(2, 2)
        # Keep the shipped reminder enabled at its default. An interval
        # override would also pass if the default were disabled (#888).
        sweep(3, 3, epoch=early)
        receipts(MANAGER_START_AND_ALERT)
        sweep(4, 4, epoch=due)
        receipts(SESSION_REMINDER)
        sweep(5, 5)
        before = {"manager": original, "worker": None}
        manager = restart_alert_recipient(fleet, before, SESSION_REMINDER)
        sweep(6, 6)
        receipts(SESSION_RECEIPTS)

    sweep(6, 7)
    receipts(SESSION_RECEIPTS)
    with lost_worker(fleet) as current:
        assert current == manager
        sweep(7, 8)
        # The unit never recovered, so its alert must stay quiet.
        receipts(SESSION_RECEIPTS + [SESSION_ALERT], peer_lines=SESSION_RECEIPTS)
    assert_watchdog_samples(fleet, 2, 2)


@contextmanager
def lost_worker(fleet):
    before = fleet.exercise("servers")["servers"]
    fleet.exercise("crash")
    try:
        assert wait_for_session(fleet, "lost", time.monotonic() + 45)["enrolled"]
        assert fleet.exercise("servers")["servers"] == {"manager": before["manager"], "worker": None}
        yield before["manager"]
    finally:
        # The manager may have changed. Rebind to a live canary manager
        # before recovering the worker, even on a missed alert (#831).
        down = fleet.exercise("servers")["servers"]
        assert down["worker"] is None
        recover_worker(fleet, {"manager": down["manager"], "worker": before["worker"]})


@manager_starts("--with-undeclared-dir", "--worker-activity", "turn")
def test_pulse_checks_declared_worker_and_ignores_leftover(fleet):
    # Uptime sees directories with bot.conf, reconcile sees declarations.
    # An empty event list alone would also pass if the fixture were missing.
    assert roster(fleet).keys() == {"manager", "worker"}
    with lost_worker(fleet) as original:
        assert fleet("fleet", "uptime", "--window", "24h")["bots"].keys() == {"manager", "worker", "retired"}
        pulse = check_session_pulse(fleet, "DOWN")
        assert "retired" not in pulse["summary"]
        events = fleet("event", "list", "--source", "pulse")
        assert events["next_cursor"] is None
        assert not any(row["bot"] == "retired" for row in events["items"])
        assert [row["type"] for row in events["items"] if row["bot"] == "worker"] == ["session_missing"]
        manager = check_session_alert_recipient(fleet, original)
    assert_watchdog_samples(fleet, 1, 1)

    # A healthy pulse closes the episode. The same manager must then
    # receive a new submission on a second loss inside the quiet window.
    check_session_pulse(fleet, "up", 6)
    fleet.prime_manager()
    check_alert_receipts(fleet, SESSION_RECEIPTS)
    with lost_worker(fleet) as current:
        assert current == manager
        check_session_pulse(fleet, "DOWN", 7)
        fleet.prime_manager()
        check_alert_receipts(fleet, SESSION_RECEIPTS + [SESSION_ALERT])
        assert fleet.exercise("servers")["servers"]["manager"] == manager
    assert_watchdog_samples(fleet, 2, 2)


def check_alert_receipts(fleet, expected):
    # Only the read can repeat. A receipt from the previous manager
    # cannot satisfy the wait for its replacement.
    last = expected[-1]
    lines = wait_for_input_receipt(fleet, "manager", last, count=expected.count(last))
    assert [line for line in lines if line in {"listening", SESSION_ALERT, UNIT_ALERT}] == expected
    if UNIT_ALERT in expected:
        # Each legacy push must reach the same manager as its companion.
        # The order of the two workers within a sweep is immaterial.
        paired = [ABSENT_ALERT if line == UNIT_ALERT else line for line in expected]
        assert [line for line in lines if line in {"listening", ABSENT_ALERT}] == paired
    else:
        assert ABSENT_ALERT not in lines
    return lines


def check_session_alert_recipient(fleet, original):
    """An overdue reminder must not consume the restarted manager's alert (#831)."""
    check_alert_receipts(fleet, MANAGER_START_AND_ALERT)
    for count in (2, 3):
        check_session_pulse(fleet, "DOWN", count)
    before = {"manager": original, "worker": None}
    verify_manager_receipts(fleet, before, MANAGER_START_AND_ALERT)
    check_session_pulse(fleet, "DOWN", 4, shorten=REMINDER_INTERVAL)
    verify_manager_receipts(fleet, before, SESSION_REMINDER)
    check_session_pulse(fleet, "DOWN", 5)
    manager = restart_alert_recipient(fleet, before, SESSION_REMINDER)
    check_session_pulse(fleet, "DOWN", 6)
    fleet.prime_manager()
    check_alert_receipts(fleet, SESSION_RECEIPTS)
    return manager


def verify_manager_receipts(fleet, before, delivered):
    # Drain the receiver with a verified control so a queued duplicate
    # cannot hide behind a previously recorded submission.
    fleet.prime_manager()
    lines = check_alert_receipts(fleet, delivered)
    assert fleet.exercise("servers")["servers"] == before
    return lines


def restart_alert_recipient(fleet, before, delivered):
    # After the reminder a default pulse must still be quiet. Otherwise
    # the replacement could get a first alert from a forgotten episode.
    verify_manager_receipts(fleet, before, delivered)
    restarted = fleet("bot", "restart", "manager")
    assert restarted["handoff"] == "native_session"
    expected = delivered + ["listening"]
    fleet.wait_for_manager(expected.count("listening"))
    check_alert_receipts(fleet, expected)
    current = fleet.exercise("servers")["servers"]
    assert current["manager"]["pane"] != before["manager"]["pane"]
    assert current["worker"] == before["worker"]
    return current["manager"]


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


def observe_worker_subreaper(fleet, cleanup):
    """Watch the original Linux unit's process across private server loss."""
    unit = roster(fleet)["worker"]["target"]
    reaper, server = subreaper_pair("worker", bot_log(fleet, "worker", "startup.log"))
    # Bind the startup report to both live members of this worker's service.
    # A pidfd follows the original process even if its number is reused.
    fd = os.pidfd_open(int(reaper))
    cleanup.callback(os.close, fd)
    for pid in (reaper, server):
        groups = Path(f"/proc/{pid}/cgroup").read_text().splitlines()
        assert any(line.endswith("/" + unit) for line in groups), (pid, unit)
    assert Path(f"/proc/{reaper}/comm").read_text().strip() == "bot-subreaper"
    assert Path(f"/proc/{server}/stat").read_text().rsplit(")", 1)[1].split()[1] == reaper
    exits = select.poll()
    exits.register(fd, select.POLLIN)
    assert not exits.poll(0), "worker subreaper exited before server loss"
    return exits


def test_losing_one_private_server_spares_its_peer(fleet):
    before = fleet.exercise("servers")["servers"]
    assert before["manager"]["socket"] != before["worker"]["socket"]
    with ExitStack() as cleanup:
        exits = observe_worker_subreaper(fleet, cleanup) if sys.platform == "linux" else None
        fleet.exercise("crash", "--server")
        assert wait_for_session(fleet, "lost", time.monotonic() + 45)["enrolled"]
        lost = fleet.exercise("servers")["servers"]
        assert lost["worker"] is None, lost
        # Only a confirmed loss permits recovery. Run it even on assertion
        # failure, after observing the original process without a watchdog tick.
        cleanup.callback(recover_worker, fleet, before)
        assert lost == {"manager": before["manager"], "worker": None}
        if exits is not None:
            events = exits.poll(10_000)
            assert events and events[0][1] & select.POLLIN, ("worker subreaper still alive", events)
        # The operator command persists a failed delivery. The nested fleet
        # test in test_fleet_pulse_manager_page.py checks caller-side send_miss.
        send = ("message", "send", "--to", "worker", "--text", "Offline canary", "--request-id", str(uuid4()))
        failure = (5, "delivery_failed")
        missed = fleet(*send, expected_error=failure)
        assert missed["delivery"] == "failed" and missed["recording"] == "committed"
        assert missed["request_persisted"] and not missed["replayed"]
    replay = fleet(*send, expected_error=failure)
    assert replay["replayed"] and replay["message_id"] == missed["message_id"]
    assert_watchdog_samples(fleet, 1, 1)


def test_forecast_reads_the_installed_offline_fleet_without_disruption(fleet):
    from claudlobby.canary import Canary
    from claudlobby.git_update import _PLAN_SECONDS, UpdateStore
    from claudlobby.standalone.installation import install_updater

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
                              capture_output=True, text=True, timeout=_PLAN_SECONDS + 7)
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
    assert fleet("bot", "stop", "worker", "--now")["state"] == "stopped"
    with manifest.open("a") as f:
        f.write("\n# pending author edit\n")
    forecast(stopped=True)
    assert fleet.exercise("servers")["servers"] == {"manager": before["manager"], "worker": None}


def test_explicit_stop_survives_watchdog_tick(fleet):
    assert fleet("bot", "stop", "worker", "--now")["state"] == "stopped"
    time.sleep(60)  # allow one full production interval before the due sweep
    fleet.exercise("tick")
    assert_watchdog_samples(fleet, 1, 0)
    worker = roster(fleet)["worker"]
    assert not worker["enrolled"] and worker["state"] == "stopped" and worker["session"] == "absent"

    # Reuse this proven stop and its first sweep instead of booting a second fleet.
    check_running_only_reload(fleet)


@contextmanager
def time_limit(seconds):
    def expired(*_):
        raise TimeoutError(f"not done after {seconds} s")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def worker_unit_state(fleet, *names):
    status, text = fleet.worker_unit("show", "--property=" + ",".join(names))
    assert status == 0, text
    return dict(line.split("=", 1) for line in text.splitlines())


@contextmanager
def held_in_start_delay(fleet):
    """Let systemd start the worker's unit, and pause the delay's own process, so
    that the delay cannot end before the caller's command. Only a time limit
    around it ends its waits."""
    status, text = fleet.worker_unit("restart", "--no-block")
    assert status == 0, text
    delay = None
    try:
        while True:
            unit = worker_unit_state(fleet, "SubState", "ControlPID", "ControlGroup")
            if unit["SubState"] == "start-pre" and int(unit["ControlPID"]) > 1:
                break
            time.sleep(0.1)
        delay = int(unit["ControlPID"])
        os.kill(delay, signal.SIGSTOP)
        # The session that the restart stopped can still be exiting in this
        # cgroup, and a stop that leaves processes is refused.
        processes = Path("/sys/fs/cgroup" + unit["ControlGroup"], "cgroup.procs")
        while processes.read_text().split() != [str(delay)]:
            time.sleep(0.1)
        # That wait takes time: the caller's command must still meet the delay.
        assert worker_unit_state(fleet, "SubState", "ControlPID") == {"SubState": "start-pre", "ControlPID": str(delay)}
        yield
    finally:
        if delay:
            with suppress(ProcessLookupError):
                os.kill(delay, signal.SIGCONT)
        # A unit left failed without its file would block the fleet's removal.
        fleet.worker_unit("reset-failed")


@pytest.mark.skipif(sys.platform != "linux" or not os.environ.get("GITHUB_ACTIONS"),
                    reason="acts on a real systemd unit: only on a Linux CI runner (GITHUB_ACTIONS set)")
def test_stop_and_fresh_start_in_the_start_delay_leave_no_failed_unit(fleet):
    with time_limit(240):
        with held_in_start_delay(fleet):
            assert fleet("bot", "stop", "worker", "--now")["state"] == "stopped"
            assert worker_unit_state(fleet, "LoadState", "ActiveState") == {
                "LoadState": "not-found", "ActiveState": "inactive"}
            assert fleet("bot", "start", "worker")["state"] == "running"
        with held_in_start_delay(fleet):
            assert fleet("bot", "start", "worker", "--fresh")["state"] == "running"
        assert roster(fleet)["worker"]["session"] == "ready"


def check_running_only_reload(fleet):
    before = fleet.exercise("servers")["servers"]
    assert before["manager"] and before["worker"] is None
    assert not fleet("event", "list", "--type", "keepalive_reload")["items"]
    result = fleet("fleet", "reload")
    assert not result["plugins_refreshed"] and result["bots_marked"] == ["manager"]

    def idle_sweep(ticks):
        fleet.exercise("tick")
        assert_watchdog_samples(fleet, ticks, 0)
        assert fleet("bot", "status", "manager")["bot"]["pane_state"] == "IDLE"
        assert fleet.exercise("servers")["servers"] == before
        return fleet("event", "list", "--type", "keepalive_reload")["items"]

    recorded, = idle_sweep(2)
    assert recorded["bot"] == "manager" and recorded["source"] == "keepalive"
    assert idle_sweep(3) == [recorded]
    worker = roster(fleet)["worker"]
    assert worker["state"] == "stopped" and not worker["enrolled"] and worker["session"] == "absent"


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


@pytest.mark.parametrize("fleet", [("--worker-activity", "turn")], indirect=True)
def test_concurrent_sends_to_one_pane_have_distinct_intact_receipts(fleet):
    """Two overlapping public sends of the numbered payloads from #2036."""
    before = manager_receipts_after_control(fleet)
    assert before[-1] == "other"  # control reached the receiver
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
    # A fresh receipt must follow any extra Enter queued while submit hooks ran.
    assert manager_receipts_after_control(fleet) == [*before, "other", "other", "other"]
