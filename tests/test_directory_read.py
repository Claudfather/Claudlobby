"""Bounded session and heartbeat observations on disposable installations."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from claudlobby import directory_observations as directory, planned_restart, stop_record
from claudlobby.__main__ import main as cli
from claudlobby.active_config import load_active_context
from claudlobby.config import BotConfig
from claudlobby.paths import Paths
from claudlobby.plane.db import db_file
from claudlobby.supervision_inventory import Adapter, InventoryError
from tests.fixtures.current_runtime import current_runtime, tmp_path  # noqa: F401
from tests.fixtures.fake_provider import endpoints, fake, table  # noqa: F401 - one is a fixture
from tests.test_session_key import WAITS, claude, start  # noqa: F401 - the last two are fixtures
from tests.test_status import _land_heartbeats


@pytest.fixture
def published(current_runtime, monkeypatch):
    root, _, _, host = current_runtime
    from claudlobby.standalone.supervisor_systemd import Systemd
    monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd)
    ctx = load_active_context(root, "example", package=host.package)
    published = SimpleNamespace(contexts=(ctx,), snapshot=host.snapshot, check=Mock())
    native = SimpleNamespace(calls=[], scratch_by_bot={},
                             observations={"manager": "ready", "worker": "absent"})
    # This private installation has no enrolled units. Model a clean stop
    # and a session that remained alive after de-enrollment.
    def run(command, *, timeout, **kwargs):
        assert 0 < timeout <= directory.LOCAL_SECONDS
        if command[0] == "systemctl" and command[3].startswith("--property=Id,"):
            function = "svc_activation_quiet" if "ControlGroup" in command[3] else "svc_inventory_properties"
            args = command[4:]
        elif command[0] == "systemctl":
            operation = command[2]
            native.calls.append((operation, command[6:] if operation == "list-unit-files" else command[7:]))
            return subprocess.CompletedProcess(command, 0, str(host.directory).encode() if operation == "show" else b"", b"")
        else:
            function, *args = command[5:]
        native.calls.append((function, args))
        if function == "svc_inventory_properties":
            out = "\n".join(f"Id={name}\nLoadState=not-found\nActiveState=inactive\n"
                            "UnitFileState=\nFragmentPath=\nDropInPaths=\nNeedDaemonReload=no\n"
                            "Triggers=\nTriggeredBy=\nWorkingDirectory=\nEnvironment=\n" for name in args)
        elif function == "svc_bot_unit_owned_by":
            assert Path(args[0]).parent == Path(args[1])
            out = ""
        elif function == "svc_bot_bridge_ready":
            bot = Path(args[0]).name
            scratch = Path(kwargs["env"]["TMPDIR"])
            native.scratch_by_bot[bot] = scratch
            (scratch / "temporary").touch()
            return native.observations[bot](timeout)
        elif function == "svc_activation_quiet":
            out = (f"Id={args[0]}\nLoadState=not-found\nActiveState=inactive\nSubState=dead\n"
                   "UnitFileState=\nFragmentPath=\nControlGroup=\nMainPID=0\nControlPID=0\n")
        else:
            pytest.fail(f"unexpected native call {function}")
        return subprocess.CompletedProcess(command, 0, out, "")

    def session_state(self, bot_dir, label, tmpdir, installed, target):
        native.calls.append(("session_state", (bot_dir, label, tmpdir, installed, target)))
        assert label == f"com.example.{bot_dir.name}"
        assert Path(installed) == host.directory / target
        answer = native.observations[bot_dir.name]
        if callable(answer):
            return self._session_bridge(bot_dir, label, tmpdir, 123, 30)
        return answer

    monkeypatch.setattr(Adapter, "session_state", session_state)
    monkeypatch.setattr(Adapter, "_run", staticmethod(run))
    return root, published, native


def test_a_bot_claude_refused_reads_signed_out_while_its_session_is_up(published):
    root, selected, _ = published
    for bot in ("manager", "worker"):  # the worker's session is absent: down, whatever its record says
        data = selected.contexts[0].paths.bot_runtime(bot) / "data"
        data.mkdir(parents=True, exist_ok=True)
        (data / ".signed-out").write_text("1791578400\n")
    assert [row["activity"] for row in directory.observe_bots(selected)["items"]] == ["signed_out", "down"]


def test_a_bot_stopped_on_purpose_reads_stopped_not_down(published, monkeypatch):
    _, selected, _ = published
    monkeypatch.setattr(stop_record, "unit_installed", lambda label: label != "com.example.worker")
    bots = {bot: selected.contexts[0].paths.bot_runtime(bot) for bot in ("manager", "worker")}
    for bot_dir in bots.values():  # the manager's session is up, whatever its record says
        stop_record.write_stop(bot_dir, by="human:operator", reason=None, request_id="r1", now=1791578400)

    def activities():
        return [row["activity"] for row in directory.observe_bots(selected)["items"]]
    assert activities() == ["unknown", "stopped"]
    stop_record.record_path(bots["worker"]).write_text("damaged")
    assert activities() == ["unknown", "unknown"]
    stop_record.write_stop(bots["worker"], by="human:operator", reason=None, request_id="r1", now=1791578400)
    monkeypatch.setattr(stop_record, "unit_installed", lambda label: True)  # started since, and down
    assert activities() == ["unknown", "down"]
    monkeypatch.setattr(stop_record, "unit_installed", Mock(side_effect=PermissionError))
    assert activities() == ["unknown", "unknown"]


def test_a_bot_an_update_took_down_reads_restarting_not_down(published, monkeypatch):
    root, selected, _ = published
    bots = {bot: selected.contexts[0].paths.bot_runtime(bot) for bot in ("manager", "worker")}
    for bot_dir in bots.values():  # the manager's session is still up
        planned_restart.write_marker(bot_dir, request_id="r1", reason="update")

    def activities(phase):
        (root / "state/update.json").write_text(json.dumps({"request_id": "r1", "phase": phase}))
        return [row["activity"] for row in directory.observe_bots(selected)["items"]]
    assert activities("quiesce") == ["unknown", "restarting"]
    assert activities("done") == ["unknown", "down"], "the update is over and it is not back"
    monkeypatch.setattr(stop_record, "unit_installed", lambda label: False)
    stop_record.write_stop(bots["worker"], by="human:operator", reason=None, request_id="r2", now=1791578400)
    assert activities("quiesce") == ["unknown", "stopped"], "and nobody brings it back"


def test_direct_session_observations_survive_missing_plane_and_keep_orphans(published):
    root, selected, native = published
    db_file(root).unlink()
    result = directory.observe_bots(selected)
    assert result["coverage"] == dict(declared=2, ready=1, absent=1, unknown=0)
    assert result["warnings"] == ["example/manager has a ready session without enrollment"]
    assert [(row["bot_id"], row["role"], row["session"], row["activity"])
            for row in result["items"]] == [
        ("manager", "manager", "ready", "unknown"), ("worker", "worker", "absent", "down")]
    assert all(row["last_heartbeat"] is None for row in result["items"])
    assert not db_file(root).exists()
    # One stable catalog pair and one exact properties read for both bots.
    names = ["com.example.manager.service", "com.example.worker.service"]
    assert [sorted(a) for f, a in native.calls if f in {"list-units", "list-unit-files"}] == [names] * 4
    assert [sorted(a) for f, a in native.calls if f == "svc_inventory_properties"] == [names]
    assert not any(f == "svc_bot_unit_owned_by" for f, _ in native.calls)
    selected.check.assert_called_once_with()


def test_a_key_change_gets_every_teams_sessions_and_asks_for_their_processes_each_time(published, monkeypatch):
    from claudlobby import connector_changes

    root, selected, _ = published
    asked = []
    monkeypatch.setattr("claudlobby.directory.published_directory", lambda *_a: selected)
    monkeypatch.setattr(connector_changes, "_LOOK_S", directory.LOCAL_SECONDS)
    monkeypatch.setattr(Adapter, "session_process", lambda _self, *of: asked.append(of) or 100 + len(asked))
    contexts, sessions = connector_changes._sessions(root)
    assert contexts == selected.contexts
    assert {who: session for who, (session, _) in sessions.items()} == {
        ("example", "manager"): "ready", ("example", "worker"): "absent"}
    process = sessions["example", "manager"][1]
    assert process() + 1 == process()
    assert asked[-1][:2] == (selected.contexts[0].paths.bot_runtime("manager"), "com.example.manager")
    # Each of these questions has time of its own, however long the look before it took.
    with monkeypatch.context() as later:
        later.setattr(directory, "monotonic", lambda: monotonic() + 1000)
        later.setattr(Adapter, "_run", staticmethod(lambda _command, *, timeout, **_: asked.append(timeout) or 7))
        later.setattr(Adapter, "session_process", lambda self, *_of: self.runner(["tmux"], timeout=30))
        assert process() == 7 and 0 < asked[-1] <= directory._PROCESS_S
    # Who can't wait as long gives the look less, and each of these questions a quarter of that.
    of_a_screen = connector_changes._sessions(root, None, directory.LOCAL_SECONDS)[1]["example", "manager"][1]
    with monkeypatch.context() as later:
        later.setattr(Adapter, "_run", staticmethod(lambda _command, *, timeout, **_: asked.append(timeout) or 7))
        later.setattr(Adapter, "session_process", lambda self, *_of: self.runner(["tmux"], timeout=30))
        assert of_a_screen() == 7 and 0 < asked[-1] <= directory.LOCAL_SECONDS / 4 < directory._PROCESS_S
    # One that cannot be asked is not known, and what cannot be read at all has seen nothing.
    monkeypatch.setattr(Adapter, "session_process", Mock(side_effect=InventoryError("made up")))
    assert process() == 0
    selected.check.side_effect = ValueError("generation changed")
    assert connector_changes._sessions(root) == ((), {})


LINEAR, OLD_KEY, NEW_KEY = "LINEAR_API_KEY", "lin-made-up-old-key-0001", "lin-made-up-new-key-7q9z"


@pytest.fixture
def sessions(published, monkeypatch, claude, start):  # noqa: F811
    """A Claude for each bot, started with the variables given: real processes of this test's own, and nothing but the
    supervisor's adapter replaced, which is asked for each bot's session and the process in it."""
    from claudlobby import connector_changes

    root, _, native = published
    processes = {}

    def session_process(_self, bot_dir: Path, label: str, tmpdir: str) -> int | None:
        assert label == f"com.example.{bot_dir.name}" and Path(tmpdir).is_absolute()
        return processes.get(bot_dir.name)

    monkeypatch.setattr(Adapter, "session_process", session_process)
    monkeypatch.setattr(connector_changes, "_LOOK_S", directory.LOCAL_SECONDS)
    (root / ".env").write_text(f"{LINEAR}={NEW_KEY}\n")

    def begins(bot, **variables):
        native.observations[bot] = "ready"
        processes[bot] = start(claude, "-c", WAITS, **variables).pid
    return root, begins


NEEDS_A_KEY = pytest.mark.parametrize("current_runtime", [{"worker": "testing], mcp: [linear"}], indirect=True)


@NEEDS_A_KEY
def test_the_listed_keys_are_looked_for_in_the_sessions_of_an_installation(sessions, capsys):
    root, begins = sessions

    def worker() -> tuple:
        assert cli(["--root", str(root), "--fleet", "example", "connector", "keys", "list", "--json"]) == 0
        row, = [row for row in json.loads(capsys.readouterr().out)["data"]["keys"] if row["key"] == LINEAR]
        assert (row["level"], row["file"]) == ("fleet", str(root / ".env"))
        bot, = row["bots"]
        return bot["bot"], bot["runs_with"], bot["restart"]

    assert worker() == ("worker", "not_running", None)
    begins("worker", **{LINEAR: NEW_KEY})
    assert worker() == ("worker", "current", None)
    begins("worker", **{LINEAR: OLD_KEY})
    assert worker() == ("worker", "another", "claudlobby --fleet example bot restart worker")
    begins("worker")
    assert worker()[1] == "none"


@NEEDS_A_KEY
def test_a_key_change_looks_for_the_key_in_the_sessions_of_an_installation(sessions):
    from claudlobby.connector_changes import NEW, OLD, begin_set

    root, begins = sessions
    begins("worker", **{LINEAR: OLD_KEY})
    begins("manager", OTHER=OLD_KEY)
    (root / ".env").write_text(f"{LINEAR}={OLD_KEY}\n")
    changes = begin_set(root=root, fleet="example", names=[LINEAR])
    (change,) = changes.keys
    change.take(NEW_KEY)
    changes.look()
    assert (change.saw("worker").has, change.saw("worker").old_in, change.late("worker")) == (OLD, (LINEAR,), True)
    assert change.saw("manager").old_in == ("OTHER",)  # a bot that does not use it is looked at too
    begins("worker", **{LINEAR: NEW_KEY})
    changes.look()
    assert (change.saw("worker").has, change.late("worker")) == (NEW, False)


@NEEDS_A_KEY
def test_a_key_of_an_installation_is_tested_and_the_answer_recorded(sessions, fake, monkeypatch, capsys):  # noqa: F811
    """Only the address of the provider is another one."""
    from claudlobby import key_checks

    root, _ = sessions
    plan = key_checks.plan_fleet

    def asks_the_fake(paths, fleet, *, declared=None):
        return plan(paths, fleet, endpoints=endpoints(fake), table=table(fake), gh=None, declared=declared)

    monkeypatch.setattr(key_checks, "plan_fleet", asks_the_fake)
    fake.on("GET", "/linear/viewer", body={"ok": True})
    here = ["--root", str(root), "--fleet", "example", "connector", "keys"]
    assert cli([*here, "list", "--bot", "worker"]) == 0 and "never tested" in capsys.readouterr().out
    assert cli([*here, "test", LINEAR]) == 0
    assert capsys.readouterr().out == f"{LINEAR}\n  From       the team\n  Test       works\n  Used by    worker\n"
    assert [seen.headers["authorization"] for seen in fake.seen] == [NEW_KEY]
    assert cli([*here, "list", "--bot", "worker"]) == 0 and "  Last test  works (" in capsys.readouterr().out


def test_stopped_socket_needs_quiet_proof_and_changed_generation_refuses(published):
    _, selected, native = published
    native.observations["worker"] = "unknown"
    result = directory.observe_bots(selected)
    assert result["items"][1]["session"] == "absent"
    assert any(f == "svc_activation_quiet" for f, _ in native.calls)
    selected.check.side_effect = ValueError("generation changed")
    with pytest.raises(ValueError, match="generation changed"):
        directory.observe_bots(selected)


def test_changed_generated_unit_and_signal_failures_stay_local(published):
    root, selected, native = published
    native.observations["manager"] = lambda timeout: subprocess.CompletedProcess([], -9, "absent", "")
    assert directory.observe_bots(selected)["coverage"] == dict(declared=2, ready=0, absent=1, unknown=1)
    native.observations["manager"] = "ready"
    (root / "runtime/bots/worker/com.example.worker.service").unlink()
    native.calls.clear()
    result = directory.observe_bots(selected)
    assert result["coverage"] == dict(declared=2, ready=1, absent=0, unknown=1)
    assert [a[1] for f, a in native.calls if f == "session_state"] == ["com.example.manager"]


def test_unreadable_worker_unit_does_not_erase_manager(published, monkeypatch):
    from claudlobby.config_units import current_git_declarations
    root, selected, native = published
    denied = root / "runtime/bots/worker/com.example.worker.service"
    read_bytes = Path.read_bytes
    open_file = os.open

    def read(path):
        if path == denied:
            raise PermissionError
        return read_bytes(path)

    def open_checked(path, *args, **kwargs):
        if path == denied:
            raise PermissionError
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(os, "open", open_checked)
    with pytest.raises(PermissionError):
        current_git_declarations(selected.snapshot, "Linux")
    result = directory.observe_bots(selected)
    assert result["coverage"] == dict(declared=2, ready=1, absent=0, unknown=1)
    assert [a[1] for f, a in native.calls if f == "session_state"] == ["com.example.manager"]


def test_slow_stopped_unit_preserves_ready_peer(published, monkeypatch):
    _, selected, _ = published
    run = Adapter._run
    quiet = []

    def stalled(command, **kwargs):
        if command[0] == "systemctl" and "ControlGroup" in command[3]:
            quiet.append(command[4])
            return _run_child(["/bin/sleep", "30"], **kwargs)
        result = run(command, **kwargs)
        if command[2] == "list-units":
            result.stdout += b"com.example.worker.service loaded inactive dead\n"
        return result

    monkeypatch.setattr(Adapter, "_run", staticmethod(stalled))
    result = directory.observe_bots(selected, monotonic() + 1.5)
    assert quiet and set(quiet) == {"com.example.worker.service"}
    assert result["coverage"] == dict(declared=2, ready=1, absent=0, unknown=1)


def test_missing_owner_reader_keeps_recorded_activity(published, monkeypatch):
    from claudlobby.standalone.unit_owner import Ownership

    root, selected, _ = published
    _land_heartbeats(root, "example", "manager", ["IDLE"])
    monkeypatch.setattr(Adapter, "unit_owner", lambda *a, **kw: Ownership.UNKNOWN)
    result = directory.observe_bots(selected)
    assert result["coverage"]["unknown"] == 2
    assert result["items"][0]["activity"] == "idle"


def test_blocked_binding_does_not_serialize_peers(published, monkeypatch):
    from threading import Event

    _, selected, _ = published
    bound = Event()
    bind = directory._bind_committed_target

    def delay(root, snapshot, context, bot, *args, **kwargs):
        if bot == "manager":
            # GUI or legacy placement can wait for the native manager.
            if not bound.wait(timeout=2):
                raise TimeoutError
        else:
            bound.set()
        return bind(root, snapshot, context, bot, *args, **kwargs)

    monkeypatch.setattr(directory, "_bind_committed_target", delay)
    assert directory.observe_bots(selected)["coverage"]["unknown"] == 0


def test_hung_catalog_keeps_recorded_activity(published, monkeypatch):
    root, selected, _ = published
    _land_heartbeats(root, "example", "manager", ["IDLE"])

    def slow(command, **kwargs):
        assert command[2] == "show"
        return _run_child(["/bin/sleep", "30"], **kwargs)

    monkeypatch.setattr(Adapter, "_run", staticmethod(slow))
    result = directory.observe_bots(selected, monotonic() + 0.5)
    assert result["coverage"]["unknown"] == 2
    assert result["items"][0]["activity"] == "idle"


def test_hung_adapter_is_reaped_and_other_evidence_survives(published):
    root, selected, native = published
    _land_heartbeats(root, "example", "worker", ["BUSY"])

    def slow(timeout):
        return _run_child(["/bin/sleep", "30"], timeout=timeout, env={}, text=True, capture_output=True)
    native.observations["manager"] = slow
    start = monotonic()
    result = directory.observe_bots(selected, start + 0.5)
    assert 0.4 < monotonic() - start < 2
    assert not native.scratch_by_bot["manager"].exists()
    assert result["items"][1]["last_heartbeat"]
    assert result["coverage"] == dict(declared=2, ready=0, absent=1, unknown=1)
    native.calls.clear()
    result = directory.observe_bots(selected, start)
    assert result["coverage"]["unknown"] == 2
    assert not native.calls


_run_child = Adapter._run


def test_latest_activity_is_scoped_by_fleet_and_does_not_prove_a_session(tmp_path, monkeypatch):
    _land_heartbeats(tmp_path, "alpha", "lead", ["BUSY"])
    _land_heartbeats(tmp_path, "beta", "LEAD", ["IDLE"])
    selected = SimpleNamespace(contexts=tuple(SimpleNamespace(
        paths=Paths(root=tmp_path, package=None, fleet_dir=tmp_path / "local" / fleet),
        fleet=SimpleNamespace(name=fleet, manager="lead", bots={"lead": BotConfig("lead", "Lead", [])}))
        for fleet in ("alpha", "beta")), check=Mock())
    monkeypatch.setattr(directory, "_sessions", lambda *a: {
        ("alpha", "lead"): Mock(result=lambda: ("unknown", False)),
        ("beta", "lead"): Mock(result=lambda: ("ready", False))})
    reader = Mock(wraps=directory._newest_heartbeat_rows)
    monkeypatch.setattr(directory, "_newest_heartbeat_rows", reader)
    result = directory.observe_bots(selected)
    assert reader.call_count == 2
    assert [(r["fleet"], r["session"], r["activity"]) for r in result["items"]] == [
        ("alpha", "unknown", "working"), ("beta", "ready", "idle")]
    assert all(r["last_heartbeat"] for r in result["items"])
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    reader.return_value = {"lead": {"value": '{"state":"BUSY"}', "ingested_at": old,
                                    "occurred_at": old, "alias": "bot:alpha/lead"}}
    assert directory.observe_bots(selected)["items"][0]["activity"] == "stale"


@pytest.mark.parametrize("ready", [True, False])
def test_partial_inventory_survives_filter_and_matches_text(published, monkeypatch, capsys, ready):
    import json
    from claudlobby import context
    from claudlobby.__main__ import main
    root, snapshot, native = published
    monkeypatch.setattr(context, "get_resources", lambda: snapshot.contexts[0].paths.package)
    def failed_probe(timeout):
        return subprocess.CompletedProcess([], -9, "", "")

    native.observations["worker"] = failed_probe
    if not ready:
        native.observations["manager"] = failed_probe
    args = ["--root", str(root), "bot", "list", "--running"]
    assert main(args + ["--json"]) == 6
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["command"] == "bot.list" and result["error"]["code"] == "unavailable"
    data = result["data"]
    assert data["directory_version"] == 1 and data["source"] == "committed"
    assert data["coverage"] == dict(ready=int(ready), absent=0, unknown=2-int(ready), declared=2)
    assert [row["bot_id"] for row in data["items"]] == (["manager"] if ready else [])
    assert main(args) == 6
    captured = capsys.readouterr()
    rows = [line for line in captured.out.splitlines() if line.startswith("local  ")]
    assert len(rows) == int(ready)
    if ready:
        assert rows[0].startswith("local  example  manager  manager  ready  ")
    assert f"{2-int(ready)} of 2" in captured.err
    assert main(args[:-1] + ["--json"]) == 6
    assert len(json.loads(capsys.readouterr().out)["data"]["items"]) == 2


def test_unreadable_telemetry_does_not_erase_sessions(published, monkeypatch):
    def unreadable(*args):
        raise RecursionError

    monkeypatch.setattr(directory, "_latest_heartbeats", unreadable)
    result = directory.observe_bots(published[1])
    assert result["coverage"]["ready"]
    assert all(row["last_heartbeat"] is None for row in result["items"])


def test_noncanonical_unit_path_cannot_erase_peers(published):
    _, selected, _ = published
    for unit in selected.snapshot["units"]:
        if unit["platform"] == "Linux" and unit["bot"] == "worker":
            unit["source"] = unit["source"].replace("/worker/", "/worker/./")
    assert directory.observe_bots(selected)["coverage"] == dict(declared=2, ready=1, absent=0, unknown=1)


def test_unit_changed_after_publication_is_not_probed(published, monkeypatch):
    _, selected, native = published
    collect = directory.collect_enrollment

    def drift(root, declarations, **kwargs):
        for declaration in declarations:
            if declaration.bot == "manager":
                source = declaration.source
                source.write_bytes(source.read_bytes() + b"\n# changed\n")
        return collect(root, declarations, **kwargs)

    monkeypatch.setattr(directory, "collect_enrollment", drift)
    assert directory.observe_bots(selected)["coverage"] == dict(declared=2, ready=0, absent=1, unknown=1)
    assert [a[1] for f, a in native.calls if f == "session_state"] == ["com.example.worker"]


def test_unreadable_socket_is_not_absent(published, monkeypatch):
    _, selected, _ = published
    lstat = Path.lstat

    def denied(path, *args, **kwargs):
        if path.name == "com.example.worker" and path.parent.name.startswith("tmux-"):
            raise PermissionError
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", denied)
    assert directory.observe_bots(selected)["coverage"] == dict(declared=2, ready=1, absent=0, unknown=1)


def test_drifted_configuration_directory_is_not_walked(published, monkeypatch):
    root, selected, _ = published
    path = root / "runtime/bots/manager/bot.conf"
    path.unlink()
    path.mkdir()
    iterdir = Path.iterdir

    def guard(directory):
        if directory == path:
            pytest.fail("walked a drifted bot.conf")
        return iterdir(directory)

    monkeypatch.setattr(Path, "iterdir", guard)
    assert directory.observe_bots(selected)["coverage"] == dict(declared=2, ready=0, absent=1, unknown=1)


@pytest.mark.parametrize("location", ["generated", "installed", "configuration"])
def test_oversized_file_is_refused_without_reading_and_keeps_other_bots(
        published, monkeypatch, location):
    root, selected, native = published
    bot_dir = root / "runtime/bots/manager"
    unit_name = "com.example.manager.service"
    install_dir = Path(selected.snapshot["supervision"]["directory"])
    path = {"generated": bot_dir / unit_name,
            "installed": install_dir / unit_name,
            "configuration": bot_dir / "bot.conf"}[location]
    if location == "installed":
        install_dir.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        stream.truncate(directory.MAX_CONFIG_BYTES + 1)
    oversized = path.stat()
    fdopen = os.fdopen
    read_bytes = Path.read_bytes

    def open_checked(fd, *args, **kwargs):
        assert not os.path.samestat(os.fstat(fd), oversized), "opened oversized file for reading"
        return fdopen(fd, *args, **kwargs)

    def read_checked(candidate):
        assert candidate != path, "read oversized file through its path"
        return read_bytes(candidate)

    monkeypatch.setattr(os, "fdopen", open_checked)
    monkeypatch.setattr(Path, "read_bytes", read_checked)
    result = directory.observe_bots(selected)
    assert [(item["bot_id"], item["session"]) for item in result["items"]] == [
        ("manager", "unknown"), ("worker", "absent")]
    assert [a[1] for f, a in native.calls if f == "session_state"] == ["com.example.worker"]


def test_configuration_change_during_observation_invalidates_ready(published):
    root, selected, native = published

    def drift(timeout):
        (root / "runtime/bots/manager/bot.conf").write_text("changed")
        return subprocess.CompletedProcess([], 0, "ready", "")

    native.observations["manager"] = drift
    assert directory.observe_bots(selected)["coverage"] == dict(declared=2, ready=0, absent=1, unknown=1)


def test_replaced_snapshot_cannot_block_the_final_stamp(current_runtime, monkeypatch):
    from claudlobby import context
    from claudlobby.command_result import CommandFailure
    from claudlobby.directory import published_directory

    root, _, _, host = current_runtime
    monkeypatch.setattr(context, "get_resources", lambda: host.package)
    selected = published_directory(root)
    path = root / "state/config.json"
    path.unlink()
    os.mkfifo(path)
    # Regressions must fail instead of hanging the suite on a blocking open.
    original = os.open
    monkeypatch.setattr(Path, "read_bytes", lambda *_: pytest.fail("blocking FIFO read"))

    def checked(target, flags, *args, **kwargs):
        if target == path:
            assert flags & os.O_NONBLOCK
        return original(target, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", checked)
    with pytest.raises(CommandFailure) as changed:
        selected.check()
    assert changed.value.error.code == "conflict"


@pytest.mark.parametrize("failure", ["timeout", "alias", "partial", "duplicate"])
def test_bad_properties_batch_is_retried_individually(published, monkeypatch, failure):
    _, selected, native = published
    run = Adapter._run

    def mixed(command, **kwargs):
        if command[0] == "systemctl" and command[3].startswith("--property=Id,") and len(command) == 6:
            if failure == "timeout":
                assert kwargs["timeout"] <= 1.0
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            result = run(command, **kwargs)
            first, second = result.stdout.split("\n\n")
            result.stdout = {
                "alias": first.replace("com.example.", "com.foreign.") + "\n\n" + second,
                "partial": first,
                "duplicate": first + "\n\n" + first,
            }[failure]
            return result
        return run(command, **kwargs)

    monkeypatch.setattr(Adapter, "_run", staticmethod(mixed))
    result = directory.observe_bots(selected)
    assert result["coverage"] == dict(declared=2, ready=1, absent=1, unknown=0)
    assert sorted(a[0] for f, a in native.calls if f == "svc_inventory_properties" and len(a) == 1) == [
        "com.example.manager.service", "com.example.worker.service"]


def test_composed_session_uses_plain_mode(published):
    from dataclasses import replace
    from claudlobby.composer import compose_bot_conf
    from claudlobby.fleet_operations import _plain_session

    ctx, = published[1].contexts
    for bot in ctx.fleet.bots.values():
        config = compose_bot_conf(replace(bot, channels=[]), ctx.fleet, ctx.paths, cascade={}).encode()
        label = f"{ctx.fleet.service_prefix}.{bot.bot_id}"
        assert _plain_session(config, label, "/tmp")
        bridged = compose_bot_conf(bot, ctx.fleet, ctx.paths, cascade={}).encode()
        assert b"export TELEGRAM_BOT_HANDLE=" in bridged
        assert not _plain_session(bridged, label, "/tmp")
        assert not _plain_session(config + b"export TELEGRAM_BOT_HANDLE=example\n", label, "/tmp")
        assert not _plain_session(config.replace(f"TMUX_SOCKET={label}".encode(), b"TMUX_SOCKET=other"),
                                  label, "/tmp")


@pytest.mark.parametrize("platform, state, expected", [
    ("linux", "exited", "absent"), ("linux", "running", "unknown"),
    ("darwin", None, "unknown"), ("darwin", "inactive", "absent"),
    ("darwin", "active", "unknown"), ("darwin", "failed-read", "unknown"),
])
def test_missing_session_requires_native_evidence(tmp_path, monkeypatch, platform, state, expected):
    from claudlobby.standalone.supervisor import ServiceStatus, UnitState

    (tmp_path / "bot.conf").write_text("BOT_SERVICE=svc-worker\n")
    monkeypatch.setattr("sys.platform", platform)
    adapter = Adapter(SimpleNamespace())
    installed = tmp_path / "svc-worker.plist"
    target = f"gui/{os.getuid()}/svc-worker"
    adapter.service_status = Mock(return_value=ServiceStatus(True, state))
    adapter.unit_state = Mock(return_value=UnitState("unchanged", "loaded", state))
    if state == "failed-read":
        adapter.unit_state.side_effect = InventoryError("unavailable")
    unit = (installed, target) if platform == "darwin" and state else ()
    assert adapter.session_state(tmp_path, "svc-worker", str(tmp_path), *unit) == expected
    if unit:
        adapter.unit_state.assert_called_once_with(*unit)
    elif platform == "linux":
        adapter.service_status.assert_called_once_with("svc-worker")
    else:
        adapter.unit_state.assert_not_called()
        adapter.service_status.assert_not_called()


@pytest.mark.parametrize(("rc", "output", "expected"), [
    (0, "0:123:10:%0\n", "ready"), (1, "0:123:10:%0\n", "unknown"),
    (0, "1:123:10:%0\n", "unknown"), (0, "0:123:10:%0\n0:456:10:%1\n", "unknown"),
    (0, "0:0:10:%0\n", "unknown"), (0, "", "unknown"),
])
def test_direct_tmux_requires_one_exact_live_pane(tmp_path, monkeypatch, rc, output, expected):
    import socket
    from tempfile import TemporaryDirectory

    def run(argv, *, env, **kwargs):
        assert argv == ["tmux", "-L", "svc-xray", "list-panes", "-s", "-t", "=xray:",
                        "-F", "#{pane_dead}:#{pane_pid}:#{session_created}:#{pane_id}"]
        assert env["TMUX_TMPDIR"] == directory
        return subprocess.CompletedProcess(argv, rc, output, "")

    monkeypatch.setenv("TMUX_BIN", "tmux")
    adapter = Adapter(SimpleNamespace(), runner=run)
    with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as server:
        endpoint = Path(directory) / f"tmux-{os.getuid()}" / "svc-xray"
        endpoint.parent.mkdir()
        args = (tmp_path / "xray", "svc-xray", directory)
        assert adapter.plain_session(*args) is None
        server.bind(str(endpoint))
        assert adapter.plain_session(*args) == expected
        bot = args[0]
        bot.mkdir()
        conf = bot / "bot.conf"
        conf.write_text(f"BOT_SERVICE=svc-xray\nTMUX_TMPDIR={directory}\n")
        assert adapter.session_state(*args) == expected
        if expected == "ready":
            conf.write_text(conf.read_text() + "TELEGRAM_BOT_HANDLE=example\n")
            adapter.call = Mock(return_value=subprocess.CompletedProcess([], 1))
            assert adapter.session_state(*args) == "unknown"
            assert adapter.call.call_args.args == ("svc_bot_bridge_ready", *args, "123")
        # A link to an owned socket must still check every window of the exact session.
        target = endpoint.rename(endpoint.with_name("real"))
        endpoint.symlink_to(target)
        assert adapter.plain_session(*args) == expected


@pytest.mark.parametrize(("override", "on_path", "fallback"), [
    (None, None, None),
    (None, None, "/opt/homebrew/bin/tmux"),
    (None, "/example/path/tmux", "/opt/homebrew/bin/tmux"),
    ("/example/override/tmux", "/example/path/tmux", None),
])
@pytest.mark.parametrize("as_user", [False, True])
def test_probe_resolves_tmux_with_a_minimal_path(tmp_path, monkeypatch, override, on_path, fallback, as_user):
    import socket
    from tempfile import TemporaryDirectory

    monkeypatch.delenv("TMUX_BIN", raising=False)
    if override:
        monkeypatch.setenv("TMUX_BIN", override)

    def lookup(name, *, path=None):
        assert name == "tmux"
        if path is None:
            return on_path
        assert path == "/usr/bin:/usr/local/bin:/opt/homebrew/bin"
        return fallback

    monkeypatch.setattr("claudlobby.standalone.supervision_inventory.shutil.which", lookup)
    runner = Mock(return_value=subprocess.CompletedProcess([], 0, "0:123:10:%0\n", ""))
    adapter = Adapter(SimpleNamespace(), runner=runner)
    if as_user:
        adapter = adapter.in_selected_gui(f"gui/{os.getuid()}/svc-xray")
    with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as server:
        endpoint = Path(directory) / f"tmux-{os.getuid()}" / "svc-xray"
        endpoint.parent.mkdir()
        server.bind(str(endpoint))
        args = (tmp_path / "xray", "svc-xray", directory)
        binary = override or on_path or fallback
        if binary is None:
            assert adapter.plain_session(*args) is None
            runner.assert_not_called()
        else:
            assert adapter.plain_session(*args) == "ready"
            prefix = ["/bin/launchctl", "asuser", str(os.getuid())] if as_user else []
            assert runner.call_args.args[0][:len(prefix) + 1] == [*prefix, binary]


def test_plain_pane_requires_an_unambiguous_no_bridge_binding():
    from claudlobby.fleet_operations import _plain_session

    config = b"export BOT_SERVICE=example.lead\nexport TMUX_TMPDIR=/tmp\n"
    assert _plain_session(config, "example.lead", "/tmp")
    assert not _plain_session(config, "other.lead", "/tmp")
    assert not _plain_session(config, "example.lead", "/other")
    for extra in (b"TELEGRAM_BOT_HANDLE=test", b"export TMUX_SOCKET=custom",
                  b"BOT_SERVICE=other", b"export TMUX_TMPDIR='/tmp'", b"\0"):
        assert not _plain_session(config + extra, "example.lead", "/tmp")
