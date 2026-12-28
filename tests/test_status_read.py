"""Public status routes retain native observations and Plane uncertainty."""

from types import SimpleNamespace

import pytest

from claudlobby.command_result import CommandFailure
from claudlobby.commands import status_read
from claudlobby.status import BotStatus


def test_fleet_and_bot_status_keep_native_and_plane_facts_separate(active, monkeypatch):
    from claudlobby.commands import orientation
    from claudlobby import activation_state, status, switches

    root, host = active
    monkeypatch.setattr(orientation, "_context", lambda args: pytest.fail("pending authored context read"))
    monkeypatch.setattr(activation_state, "read_selection", lambda root: pytest.fail("historical selection read"))
    resolved, scopes = [], []
    monkeypatch.setattr(switches, "resolve", lambda paths, fleet: resolved.append(1) or [])

    def _collect(fleet, paths, only=None):
        scopes.append(only)
        return [BotStatus(name="worker", service_active=True, service_sub="running",
                          tmux_alive=True, plane_unreachable="Plane unavailable")]
    monkeypatch.setattr(status, "collect_fleet_status", _collect)

    fleet = status_read.dispatch(SimpleNamespace(root=root, fleet=None, seed=False, public_command="fleet.status"))
    assert scopes == [None] and len(resolved) == 1
    bot = status_read.dispatch(SimpleNamespace(root=root, fleet=None, seed=False, public_command="bot.status", bot_id="worker"))
    # one bot: only its own probes, and no fleet switch header it never renders
    assert scopes == [None, "worker"] and len(resolved) == 1
    for row in (fleet.data["bots"][0], bot.data["bot"]):
        assert row["service_active"] is True and row["tmux_alive"] is True
        assert row["plane_unreachable"] == "Plane unavailable"
        assert row["pane_state"] is None and row["state"] == "unknown"
    assert fleet.release_id is None

    def unreadable(*args):
        raise RuntimeError("private diagnostic must not be echoed")
    monkeypatch.setattr(switches, "resolve", unreadable)
    failed = status_read.dispatch(SimpleNamespace(root=root, fleet=None, seed=False, public_command="fleet.status"))
    assert failed.data["switches_state"] == "unavailable"
    assert "switches_off" not in failed.data
    assert "switch states unavailable" in "\n".join(failed.lines).lower()
    assert "host doctor --switches" in "\n".join(failed.lines)
    assert "private diagnostic" not in str(failed)

    unknown = switches.SwitchState(switches.by_key("task-recheck"), True, "?",
                                   unknown=True, unknown_reason="resolver",
                                   detail=switches.RESOLVER_DETAIL)
    monkeypatch.setattr(switches, "resolve", lambda *args: [unknown])
    unobserved = status_read.dispatch(SimpleNamespace(root=root, fleet=None, seed=False, public_command="fleet.status"))
    assert unobserved.data["switches_state"] == "unknown"
    assert unobserved.data["switches_off"] == []
    assert unobserved.data["switches_unknown"] == [{"key": "task-recheck", "reason": "resolver"}]
    assert "task-recheck" in "\n".join(unobserved.lines)
    assert "unknown" in "\n".join(unobserved.lines)


def test_uptime_refuses_unavailable_plane_before_reporting_zero(active, monkeypatch):
    from claudlobby.commands import orientation
    from claudlobby import activation_state, brief, source_state

    root, host = active
    monkeypatch.setattr(orientation, "_context", lambda args: pytest.fail("pending authored context read"))
    monkeypatch.setattr(activation_state, "read_selection", lambda root: pytest.fail("historical selection read"))
    monkeypatch.setattr(source_state, "scan_dir", lambda path: (SimpleNamespace(reachable=True), []))
    monkeypatch.setattr(brief, "plane_session", lambda paths, fleet: (None, "database unavailable"))
    with pytest.raises(CommandFailure) as raised:
        status_read.dispatch(SimpleNamespace(root=root, fleet=None, seed=False, public_command="fleet.uptime", bot=None, window="24h"))
    assert raised.value.error.code == "unavailable"


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
def test_uptime_joins_only_the_current_fleet_monitors(active, monkeypatch, manager):
    """Real composed commands and committed configuration, synthetic native observations."""
    from datetime import datetime, timezone
    import json
    import os
    from pathlib import Path
    from claudlobby import active_config, brief, composer, config_units, git_update, uptime
    from tests.test_git_update import _completed_coverage

    root, host = active
    context = active_config.load_active_context(root, "example", package=host.package)
    timers = context.paths.runtime_fleet / "timers"
    recorder = root / "runtime/_host/timers"
    for directory in (timers, recorder):
        directory.mkdir(parents=True, exist_ok=True)
    composer._write_timer_units(timers, "com.example.keepalive", "keepalive",
                                {"type": "interval", "seconds": 60, "startup": 60},
                                "$CLAUDLOBBY_NATIVE_DIR/keepalive-all.sh", "oneshot", "example", context.paths)
    composer._write_service_units(recorder, "private-recorder", "plane-daemon",
                                  "$CLAUDLOBBY_NATIVE_DIR/plane-daemon.sh", context.paths)
    snapshot = host.snapshot
    previous = snapshot["fingerprint"]
    domain = "" if manager == "Linux" else f"user/{os.getuid()}"
    snapshot["supervision"].update(manager=manager, domain=domain)
    consumers = {}
    for directory, scope, phase, fleet in ((timers, "fleet", "producers", "example"),
                                           (recorder, "host", "ingest", None)):
        files = {p.name: (p.read_bytes(), p.stat().st_mode & 0o777) for p in directory.iterdir()}
        units = config_units.unit_family(files, destination=directory, scope=scope, phase=phase, fleet=fleet)
        snapshot["units"].extend(units)
        for unit in units:
            digest = unit["sha256"]
            snapshot["owned_outputs"].append(dict(target=unit["source"],
                state=dict(kind="file", mode=unit["mode"], sha256=digest)))
            if unit["platform"] != manager:
                continue
            source = Path(unit["source"])
            key = source.name if not domain else domain + "/" + source.stem
            intent = dict(target=key, phase=phase, manager=manager, bot_binding=None,
                          scheduled=bool(fleet and source.suffix != ".timer"), restore_native="enabled loaded active",
                          generated=dict(sha256=digest),
                          installed=[dict(path=str(host.directory / source.name), sha256=digest)],
                          declaration={k: unit[k] for k in
                                       ("scope", "source", "fleet", "bot", "service", "working_directory")})
            consumers[key] = dict(intent=intent, publication=digest, publication_complete=True)
    snapshot["fingerprint"] = active_config._fingerprint(snapshot)
    active_config.publish_current_config(snapshot, installation=host.installation, expected_previous=previous)
    record = _completed_coverage(git_update.read_update(host.installation), consumers)
    record["candidate_config"] = snapshot
    path = root / "state/update.json"
    path.write_text(json.dumps(record))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(150, timezone.utc)

    monkeypatch.setattr(uptime, "datetime", Clock)
    monkeypatch.setattr(git_update, "_point", lambda: dict(at=150, monotonic=60))
    readers = SimpleNamespace(keepalive_entries=lambda *_: [], keepalive_restarts=lambda *_: {}, PlaneUnreachable=ValueError)
    plane = SimpleNamespace(pr=readers, conn=None, fleet="example", close=lambda: None)
    monkeypatch.setattr(brief, "plane_session", lambda *_: (plane, None))
    args = SimpleNamespace(root=root, fleet="example", seed=False, public_command="fleet.uptime",
                           bot="worker", window="24h")

    def overlap():
        result = status_read.dispatch(args)
        assert "private-recorder" not in str(result) and record["request_id"] not in str(result)
        metrics = result.data["bots"]["worker"]["24h"]
        assert metrics["observed_seconds"] == 0 and metrics["uptime_pct"] is None
        return metrics["update_overlap_seconds"]

    assert overlap() == 19  # The recorder pause lies inside the schedule pause.
    schedule = next(key for key in record["coverage"]["units"] if "keepalive" in key)
    with monkeypatch.context() as generated:
        generated.setenv("BOT_ID", "worker")
        generated.setenv("CLAUDLOBBY_ROOT", str(root))
        generated.setenv("FLEET_NAME", "example")
        assert overlap() == 19
        generated.setenv("FLEET_NAME", "another")
        assert overlap() is None
        generated.setenv("FLEET_NAME", "example")
        del record["coverage"]["units"][schedule]["restored"]
        path.write_text(json.dumps(record))
        assert overlap() is None  # No host-wide recorder evidence for a generated reader.
    assert overlap() == 10
    original = snapshot["fleets"]["example"]["fleet"]
    record["candidate_config"]["fleets"]["example"]["fleet"] += "\n"
    path.write_text(json.dumps(record))
    assert overlap() is None  # Retained digest alone is insufficient.
    record["candidate_config"]["fleets"]["example"]["fleet"] = original
    path.write_text(json.dumps(record))
    assert overlap() == 10
    readers.keepalive_entries = lambda *_: path.write_text("private-recorder") and []
    assert overlap() is None  # Record turnover during the Plane read.
    assert overlap() is None  # An unreadable next record leaves the Plane metrics available.


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
@pytest.mark.parametrize("evidence", ["complete", "unknown", "wrong_placement", "unloaded"])
def test_git_native_status_uses_exact_inventory_placement_and_preserves_unknown(tmp_path, monkeypatch, manager, evidence):
    from dataclasses import replace
    import os
    from claudlobby import active_config, config_units, status, supervision_inventory
    from claudlobby.installation import Installation
    from tests.package_fixtures import source_package
    installation = Installation(tmp_path / "installation", tmp_path / "data")
    package = replace(source_package(), installation=installation, source_revision="a" * 40)
    paths = SimpleNamespace(root=installation.data_root, package=package)
    directory = tmp_path / "native"
    source = tmp_path / ("bot.service" if manager == "Linux" else "bot.plist")
    declaration = SimpleNamespace(fleet="test", bot="worker", scope="bot", source=source)
    domain = f"user/{os.getuid()}" if manager == "Darwin" else ""
    snapshot = {"supervision": {"manager": manager, "directory": str(directory), "domain": domain}}
    monkeypatch.setattr(active_config, "read_current_config", lambda *args, **kwargs: snapshot)
    monkeypatch.setattr(config_units, "current_git_declarations", lambda *args: (declaration,))
    unit = SimpleNamespace(declaration=declaration, installed=(SimpleNamespace(path=str(directory / source.name)),),
                           target=domain + "/bot" if domain else source.name,
                           properties=(("LoadState", "loaded"), ("ActiveState", "active")))
    if evidence == "unloaded":  # only launchd's reading has the word, and always beside inactive
        unit.properties = (("LoadState", "unloaded"), ("ActiveState", "inactive"))
    if evidence == "wrong_placement":
        if manager == "Darwin":
            unit.target = f"gui/{os.getuid()}/bot"
        else:
            unit.installed = (SimpleNamespace(path=str(tmp_path / "other" / source.name)),)
    inventory = SimpleNamespace(manager=manager, units=(unit,))
    def collect(*args, **kwargs):
        assert kwargs["only_names"] == frozenset({source.name})
        if evidence == "unknown":
            raise supervision_inventory.InventoryError("native binding unverified")
        return SimpleNamespace(require_complete=lambda: inventory)
    monkeypatch.setattr(supervision_inventory, "collect_enrollment", collect)
    observed = status._current_service_observations(SimpleNamespace(name="test"), paths, ["worker"])
    assert observed["worker"] == {"complete": (True, "active", True), "unloaded": (False, "unloaded", True)}.get(
        evidence, (False, status._SVC_UNDETERMINED, None))

from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — private selected root
from tests.test_releases import installed  # noqa: F401 — cold dependency
from tests.test_task_read_cli import active as active  # real current fleet identities


def test_git_status_and_doctor_use_committed_fleet_not_authored_or_historical_selection(active, monkeypatch):
    from claudlobby import doctor, status, supervision_inventory
    from claudlobby.commands import host_doctor, orientation
    from tests.test_task_read_cli import _use_git_current
    root, package, snapshot = _use_git_current(active, monkeypatch)
    # Pending authoring and a broken historical selection cannot define this read.
    (root / "fleet.yaml").write_text("not valid fleet YAML: [\n")
    monkeypatch.setattr(orientation, "_context", lambda *args: pytest.fail("authored status context used"))
    monkeypatch.setattr(status, "_check_tmux_sessions", lambda *args: {"worker"})
    monkeypatch.setattr(status, "_check_systemd_service", lambda *args: pytest.fail("legacy native target used"))
    monkeypatch.setattr(status, "_check_launchd_service", lambda *args: pytest.fail("guessed launchd domain used"))
    monkeypatch.setattr(status, "_live_context", lambda *args: None)
    # Native availability is an external fact, independent of whether status
    # resolves the committed fleet. Do not let the runner's user manager decide it.
    def unavailable_native(actual_root, declarations, **kwargs):
        assert actual_root == root
        assert {row.bot for row in declarations if row.scope == "bot"} == {"manager", "worker"}
        assert kwargs["only_names"] == frozenset({"com.example.manager.service", "com.example.worker.service"})
        raise supervision_inventory.InventoryError("native manager unavailable in this case")
    monkeypatch.setattr(supervision_inventory, "collect_enrollment", unavailable_native)
    args = SimpleNamespace(root=root, fleet=None, seed=False, public_command="fleet.status")
    result = status_read.dispatch(args)
    assert {row["name"] for row in result.data["bots"]} == {"manager", "worker"}
    assert all(row["service_undetermined"] for row in result.data["bots"])
    assert result.release_id is None and result.data["source_revision"] == snapshot["revision"]
    assert result.data["running_source_revision"] is None
    checked = []
    monkeypatch.setattr(doctor, "run_doctor", lambda fleet, paths, **kwargs:
                        checked.append(set(fleet.bots)) or doctor.DoctorReport())
    monkeypatch.setattr("claudlobby.commands._helpers._load_env", lambda *args: None)
    diagnosed = host_doctor.dispatch(SimpleNamespace(root=root, fleet=None, seed=False,
                                      markdown=False, switches=False, delivery=False,
                                      live=False))
    assert checked == [{"manager", "worker"}]
    assert diagnosed.release_id is None and diagnosed.data["config_fingerprint"] == snapshot["fingerprint"]
    assert diagnosed.data["running_source_revision"] is None
    from claudlobby.active_config import load_active_context
    from claudlobby import activation_state
    monkeypatch.setattr(activation_state, "read_selection", lambda *args: pytest.fail("historical selection used"))
    provenance = orientation._release(load_active_context(root, "example", package=package))
    assert provenance["source_revision"] == snapshot["revision"]
    assert provenance["selected_release_id"] is None and provenance["running_source_revision"] is None
    assert provenance["running_release"] == "unknown"


def _doctor_stubs(root):
    """An installed team of one bot, as far as the service check reads it."""
    (root / "bot").mkdir()
    (root / "bot" / "bot.conf").write_text("")
    (root / "fleet.yaml").write_text("fleet:\n  name: example\n  manager: worker\n  service_prefix: com.test\n"
                                     "  bots:\n    worker:\n      expertise: [eng]\n")
    paths = SimpleNamespace(package=SimpleNamespace(installation=object()), root=root,
                            bot_runtime=lambda bot: root / "bot", fleet_yaml=root / "fleet.yaml")
    return paths, SimpleNamespace(name="example", service_prefix="com.test", bots={"worker": object()})


def test_git_doctor_unknown_native_evidence_never_passes_services(tmp_path, monkeypatch):
    from claudlobby import doctor, status
    paths, fleet = _doctor_stubs(tmp_path)
    monkeypatch.setattr(status, "_current_service_observations", lambda *args:
                        {"worker": (False, status._SVC_UNDETERMINED, None)})
    monkeypatch.setattr(status, "_check_tmux_sessions", lambda *args: {"worker"})
    report = doctor.DoctorReport()
    doctor.check_services(fleet, paths, report)
    assert not report.passed and len(report.warnings) == 1
    assert "unverified" in report.warnings[0].detail


@pytest.mark.parametrize("enrolled, live, stopped", [
    (False, False, True), (None, False, False), (True, False, False), (False, True, False),
])
def test_git_status_stop_record_requires_observed_deenrollment_and_no_live_session(active, monkeypatch,
                                                                                enrolled, live, stopped):
    from claudlobby import active_config, brief, status
    from claudlobby.stop_record import write_stop
    from tests.test_task_read_cli import _use_git_current
    root, package, _ = _use_git_current(active, monkeypatch)
    context = active_config.load_active_context(root, "example", package=package)
    bot_dir = context.paths.bot_runtime("worker")
    bot_dir.mkdir(parents=True, exist_ok=True)
    record = write_stop(bot_dir, by="operator", request_id="retained-stop",
                        reason="Keep this bot stopped")
    monkeypatch.setattr(status, "_current_service_observations", lambda *args:
                        {"worker": (False, status._SVC_UNDETERMINED if enrolled is None else "inactive", enrolled)})
    monkeypatch.setattr(status, "_check_tmux_sessions", lambda *args: {"worker"} if live else set())
    monkeypatch.setattr(status, "_read_service_label", lambda *args: pytest.fail("mutable bot.conf read"))
    monkeypatch.setattr(status, "unit_installed", lambda *args, **kwargs: pytest.fail("legacy unit inference"))
    monkeypatch.setattr(status, "_live_context", lambda *args: None)
    monkeypatch.setattr(brief, "plane_session", lambda *args: (None, "not observed in this test"))
    row, = status.collect_fleet_status(context.fleet, context.paths, only="worker")
    assert (row.state == "stopped") is stopped
    if stopped:
        assert (row.stopped_since, row.stopped_by, row.stop_reason) == (
            record["stopped_at"], record["by"], record["reason"])
    else:
        assert (row.stopped_since, row.stopped_by, row.stop_reason) == (None, None, None)


@pytest.mark.parametrize("manager, state, enrolled, live, runs", [
    ("Linux", "active", True, True, True), ("Linux", "inactive", True, True, False),
    ("Darwin", "active", True, True, True), ("Darwin", "inactive", True, True, True),
    ("Darwin", "inactive", True, False, False), ("Darwin", "inactive", False, True, False),
    ("Darwin", "activating", True, True, False), ("Darwin", "unloaded", True, True, False),
])
def test_git_doctor_accepts_only_live_darwin_exited_launcher(tmp_path, monkeypatch, manager, state, enrolled,
                                                             live, runs):
    import platform
    from claudlobby import doctor, status
    paths, fleet = _doctor_stubs(tmp_path)
    monkeypatch.setattr(platform, "system", lambda: manager)
    observed = (state == "active", state, enrolled)
    monkeypatch.setattr(status, "_current_service_observations", lambda *args: {"worker": observed})
    monkeypatch.setattr(status, "_check_tmux_sessions", lambda *args: {"worker"} if live else set())
    assert status.service_running(observed, live) is runs  # the rule of both, which status shows as it is
    report = doctor.DoctorReport()
    doctor.check_services(fleet, paths, report)
    assert bool(report.passed) is runs
    assert report.has_failures is (enrolled and not runs)
    assert bool(report.warnings) is not enrolled


@pytest.mark.parametrize("live", [True, False])
def test_git_status_shows_a_mac_service_whose_launcher_has_ended_as_its_session_is(active, monkeypatch, live):
    import json
    import platform
    from claudlobby import active_config, brief, status
    from tests.test_task_read_cli import _use_git_current
    root, package, _ = _use_git_current(active, monkeypatch)
    context = active_config.load_active_context(root, "example", package=package)
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(status, "_current_service_observations", lambda *args: {"worker": (False, "inactive", True)})
    monkeypatch.setattr(status, "_check_tmux_sessions", lambda *args: {"worker"} if live else set())
    monkeypatch.setattr(status, "_live_context", lambda *args: None)
    monkeypatch.setattr(brief, "plane_session", lambda *args: (None, "not observed in this test"))
    rows = status.collect_fleet_status(context.fleet, context.paths, only="worker")
    data = json.loads(status.format_json(rows, "example"))["bots"][0]
    assert (data["service_active"], data["service_sub"], data["service_undetermined"]) == (live, "inactive", False)
    assert f"{int(live)}/1 up" in status.format_table(rows, "example")
    shown = "up (its launcher has ended, the session goes on)" if live else "down (inactive)"
    assert f"  Service:    {shown}\n" in status.format_bot_detail(rows[0])


def test_a_mac_service_whose_launcher_has_ended_is_unknown_when_its_session_did_not_answer(active, monkeypatch):
    """Whether such a service runs is its session's to say, and nobody got an answer from that."""
    import platform
    from claudlobby import active_config, brief, status
    from tests.test_task_read_cli import _use_git_current
    root, package, _ = _use_git_current(active, monkeypatch)
    context = active_config.load_active_context(root, "example", package=package)
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(status, "_current_service_observations", lambda *args: {"worker": (False, "inactive", True)})
    monkeypatch.setattr(status, "_check_tmux_sessions",
                        lambda fleet, paths, bots, unanswered, pids: unanswered.add("worker") or set())
    monkeypatch.setattr(status, "_live_context", lambda *args: None)
    monkeypatch.setattr(brief, "plane_session", lambda *args: (None, "not observed in this test"))
    rows = status.collect_fleet_status(context.fleet, context.paths, only="worker")
    assert (rows[0].service_active, rows[0].service_undetermined) == (False, True)
    assert "0/1 up, 1 undetermined" in status.format_table(rows, "example")
    assert "down" not in status.format_bot_detail(rows[0])


def test_git_status_refuses_current_config_change_during_native_read(active, monkeypatch):
    from copy import deepcopy
    from claudlobby import active_config, status
    from tests.test_task_read_cli import _use_git_current
    root, package, snapshot = _use_git_current(active, monkeypatch)
    def raced(*args, **kwargs):
        changed = deepcopy(snapshot)
        changed["fleets"]["example"]["fleet"] += "\n# Next committed configuration\n"
        changed["fingerprint"] = active_config._fingerprint(changed)
        active_config.publish_current_config(changed, installation=package.installation,
                                             expected_previous=snapshot["fingerprint"])
        return [BotStatus(name="worker")]
    monkeypatch.setattr(status, "collect_fleet_status", raced)
    monkeypatch.setattr("claudlobby.switches.resolve", lambda *args: [])
    with pytest.raises(CommandFailure) as failure:
        status_read.dispatch(SimpleNamespace(root=root, fleet=None, seed=False, public_command="fleet.status"))
    assert failure.value.error.retryable
    assert failure.value.data["config_fingerprint"] == snapshot["fingerprint"]
