"""Concrete update ordering and interruption contracts, without native effects."""
from copy import deepcopy
import json
import os
import shutil
import signal
import socket
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby.standalone.pane_process import SessionPane
from claudlobby import update_operation as operation
from claudlobby import bot_operations, env_tiers
from claudlobby.git_update import UpdateError
from tests.test_config_staging import FAKE_KEY, _env, _write
from tests.test_update_connectors import STAGE, _real_stage


class Store:
    root = Path("/data")
    installation = SimpleNamespace(data_root=root)

    def __init__(self, record):
        self.record = deepcopy(record)
        self.history = []

    def _assert_locked(self):
        pass

    def load(self):
        return deepcopy(self.record)

    def save(self, value):
        self.record = deepcopy(value)
        self.history.append(deepcopy(value))

    def verify_dependencies(self):
        return self.load()


def record():
    rows = {}
    for key, fields in {
        "timer": {"target": "job.timer", "scheduled": False, "phase": "producers"},
        "job": {"target": "job.service", "scheduled": True, "phase": "producers"},
        "bot": {"target": "bot", "scheduled": False, "phase": "bots",
                "bot_binding": ["/data/bot", "bot", "/tmp/private"], "disposition": "running"},
        "owner": {"target": "owner.service", "scheduled": False, "phase": "producers"},
        "recorder": {"target": "recorder.service", "scheduled": False, "phase": "ingest"},
    }.items():
        row = {"manager": "Linux", "bot_binding": None, "disposition": "resident", "installed": [], **fields}
        rows[key] = {"intent": row}
    return {"phase": "quiesce", "request_id": "original", "config_fingerprint": "render",
            "previous_config": "previous", "candidate_config": {"fingerprint": "candidate", "fleets": {}},
            "target": "target", "consumers": rows, "sql_schema": 14, "scope": _scope(rows)}


def _scope(rows):
    """A frozen scope binds each consumer's intent, keyed by its target."""
    return operation.consumer_scope([item["intent"] for item in rows.values()])


def test_quiesce_schedules_then_one_checkpoint_then_bot_then_recorder(tmp_path, monkeypatch):
    store = Store(record())
    events = []
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: {"fingerprint": "previous"})
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    def checkpoint(*_args, **kwargs):
        events.append(("checkpoint", kwargs["operation_id"]))
        return {"original": True}
    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", checkpoint, raising=False)
    def quiet(store, key, adapter):
        events.append(("stop", key))
        current = store.load()
        current["consumers"][key]["stop"] = "done"
        store.save(current)
    monkeypatch.setattr(operation, "quiesce_consumer", quiet)
    operation.quiesce_operation(store, SessionAdapter())
    assert events == [("stop", "timer"), ("stop", "job"), ("checkpoint", "original"),
                      ("stop", "bot"), ("stop", "owner"), ("stop", "recorder")]
    operation.quiesce_operation(store, SessionAdapter())
    assert sum(event[0] == "checkpoint" for event in events) == 1


def test_checkpoint_opens_and_clears_the_wait_in_the_checkpoint_saves(monkeypatch):
    from claudlobby import git_update as updater
    current = record()
    current["job_dispatch"] = {"state": "entered", "attempt": 3}
    updater._begin_progress(current, entering=True)
    store = Store(current)
    def checkpoint(*args, **kwargs):
        assert "wait" not in store.load()["runner_progress"]
        assert "checkpoint_state" not in store.load()["consumers"]["bot"]
        kwargs["on_busy"](100, 12.5, bot_operations._HANDOFF_CAPTURE_WAIT_S)
        wait = store.load()["runner_progress"]["wait"]
        assert wait["reason"] == "native_idle" and wait["unit"] == "bot"
        assert wait["limit_s"] == bot_operations._HANDOFF_CAPTURE_WAIT_S
        assert wait["started"] == {"at": 100, "monotonic": 12.5}
        assert store.load()["consumers"]["bot"]["checkpoint_state"] == "waiting_for_native_idle"
        return {"verified": True}
    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", checkpoint)
    operation._checkpoint(store, "bot", SessionAdapter())
    assert "wait" not in store.record["runner_progress"]
    assert store.record["consumers"]["bot"]["checkpoint_state"] == "native_session_verified"
    assert len(store.history) == 3


class SessionAdapter:
    """Answers the session observer with one fixed answer and leaves every other native call to the adapter it
    wraps, if any. Observer calls are recorded."""

    def __init__(self, answer="ready", inner=None):
        self.answer, self.inner, self.calls = answer, inner, []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def session_state(self, *args):
        self.calls.append(("session_state", args))
        return self.answer

    def native_session(self, *args, **kwargs):
        if self.inner is not None:
            return self.inner.native_session(*args, **kwargs)
        return SessionPane(11, 22, True) if self.answer == "ready" else None


class FailingObserver:
    """A native observer call that fails."""

    def __init__(self):
        self.calls = []

    def native_session(self, *args, **kwargs):
        self.calls.append(("native_session", args))
        return None

    def session_state(self, *args):
        from claudlobby.supervision_inventory import InventoryError
        self.calls.append(("session_state", args))
        raise InventoryError("observer refused")


@pytest.fixture
def private_dir():
    """A short bot tmpdir (an AF_UNIX path stays under 108 bytes) holding tmux-<uid>/."""
    path = Path(tempfile.mkdtemp(prefix="sg", dir="/tmp"))
    (path / f"tmux-{os.getuid()}").mkdir(mode=0o700)
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _bind(private_dir, listening):
    """Bind the bot's private tmux socket. A closed unlinked one is the file a dead server leaves."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(private_dir / f"tmux-{os.getuid()}" / "bot"))
    if listening:
        sock.listen(8)
        return sock
    sock.close()


def _bound_record(private_dir):
    """The bot's binding points at the test's private directory."""
    data = _gone_record()
    data["consumers"]["bot"]["intent"].update(bot_binding=["/data/bot", "bot", str(private_dir)],
                                              declaration={"scope": "bot", "fleet": "example", "bot": "lead"})
    data["scope"] = _scope(data["consumers"])
    return data


def _gone_record(disposition="running"):
    """The frozen scope binds the bot intent."""
    data = record()
    data["consumers"]["bot"]["intent"]["disposition"] = disposition
    data["scope"] = _scope(data["consumers"])
    return data


def _quiesce_with(monkeypatch, store, adapter, checkpoint):
    events = []
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: {"fingerprint": "previous"})
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", checkpoint, raising=False)
    def quiet(store, key, adapter):
        events.append(key)
        current = store.load()
        current["consumers"][key]["stop"] = "done"
        store.save(current)
    monkeypatch.setattr(operation, "quiesce_consumer", quiet)
    return events, lambda: operation.quiesce_operation(store, adapter)


def _no_checkpoint(*_args, **_kwargs):
    pytest.fail("a bot whose session is gone must not be checkpointed")


def _bot_binding(private_dir):
    return [("/data/bot", "bot", str(private_dir))]


def test_a_bot_whose_server_exited_leaving_a_refusing_socket_is_marked_and_stopped_without_a_checkpoint(
        monkeypatch, private_dir):
    _bind(private_dir, listening=False)
    store, adapter = Store(_bound_record(private_dir)), SessionAdapter("unknown")
    events, run = _quiesce_with(monkeypatch, store, adapter, _no_checkpoint)
    run()
    assert store.load()["consumers"]["bot"]["session_gone"] is True
    assert events == ["timer", "job", "bot", "owner", "recorder"]
    assert [call[1] for call in adapter.calls] == _bot_binding(private_dir) * 2  # before any stop, and before its own


def test_a_bot_whose_socket_is_missing_is_marked_and_stopped_without_a_checkpoint(monkeypatch, private_dir):
    store, adapter = Store(_bound_record(private_dir)), SessionAdapter("absent")
    events, run = _quiesce_with(monkeypatch, store, adapter, _no_checkpoint)
    run()
    assert store.load()["consumers"]["bot"]["session_gone"] is True
    assert events == ["timer", "job", "bot", "owner", "recorder"]
    assert [call[1] for call in adapter.calls] == _bot_binding(private_dir) * 2  # before any stop, and before its own


@pytest.mark.parametrize("redispatch", [True, False])
def test_new_entry_drops_an_old_wait_even_when_a_vanished_session_skips_checkpoint(
        private_dir, monkeypatch, redispatch):
    from claudlobby import git_update as updater
    current = _bound_record(private_dir)
    current["job_dispatch"] = {"state": "entered", "attempt": 1}
    updater._begin_progress(current, entering=True)
    current["consumers"]["bot"].update(checkpoint_operation="original", checkpoint={"proof": True},
                                       checkpoint_state="waiting_for_native_idle")
    updater.record_progress_wait(current, "native_idle", unit="bot", limit=900)
    if redispatch:
        current["job_dispatch"].update(state="pending", attempt=2)
        updater._begin_progress(current, entering=False)
        assert "checkpoint_state" not in current["consumers"]["bot"]
        current["job_dispatch"]["state"] = "entered"
    updater._begin_progress(current, entering=True)
    store = Store(current)
    _, run = _quiesce_with(monkeypatch, store, SessionAdapter("absent"), _no_checkpoint)
    run()
    done = store.load()
    done.update(phase="done", health_errors={})
    bot = done["consumers"]["bot"]
    assert bot["session_gone"] and "wait" not in done["runner_progress"]
    assert bot["checkpoint_operation"] == "original" and bot["checkpoint"] == {"proof": True}
    counts = updater.status_view(done)["omitted"]["consumers"]
    assert counts["session_gone"] == 1 and counts["checkpoint_state"] == {}


def test_a_frozen_running_bot_with_a_ready_session_is_checkpointed_not_marked(monkeypatch, private_dir):
    server = _bind(private_dir, listening=True)
    try:
        store, adapter, taken = Store(_bound_record(private_dir)), SessionAdapter("ready"), []
        events, run = _quiesce_with(monkeypatch, store, adapter, lambda *a, **k: taken.append(1) or {"original": True})
        run()
        assert taken == [1] and "session_gone" not in store.load()["consumers"]["bot"]
    finally:
        server.close()


def test_a_server_that_still_accepts_is_not_marked_and_refuses_before_any_stop(monkeypatch, private_dir):
    server = _bind(private_dir, listening=True)
    try:
        store, adapter = Store(_bound_record(private_dir)), SessionAdapter("unknown")
        events, run = _quiesce_with(monkeypatch, store, adapter, _no_checkpoint)
        with pytest.raises(UpdateError, match="could not be looked at: .* Nothing was stopped[.]"):
            run()
        assert "session_gone" not in store.load()["consumers"]["bot"]
        assert events == []
    finally:
        server.close()


def test_a_socket_path_that_is_a_regular_file_is_not_marked_and_refuses_before_any_stop(
        monkeypatch, private_dir):
    (private_dir / f"tmux-{os.getuid()}" / "bot").write_text("not a socket")
    store, adapter = Store(_bound_record(private_dir)), SessionAdapter("unknown")
    events, run = _quiesce_with(monkeypatch, store, adapter, _no_checkpoint)
    with pytest.raises(UpdateError, match="could not be looked at: .* Nothing was stopped[.]"):
        run()
    assert "session_gone" not in store.load()["consumers"]["bot"]
    assert events == []


def test_a_failing_session_observer_raises_and_marks_nothing(monkeypatch, private_dir):
    store, adapter = Store(_bound_record(private_dir)), FailingObserver()
    events, run = _quiesce_with(monkeypatch, store, adapter, _no_checkpoint)
    with pytest.raises(UpdateError, match="could not be looked at: .* Nothing was stopped[.]"):
        run()
    assert "session_gone" not in store.load()["consumers"]["bot"]
    # The look at the bot, and then the one that decides whether the update may close itself.
    assert [name for name, _ in adapter.calls] == ["native_session", *["session_state"] * 2]
    assert events == []  # it is found before the first stop


def test_a_bot_frozen_stopped_is_never_read_for_a_gone_session(monkeypatch):
    store, adapter = Store(_gone_record("stopped")), SessionAdapter("absent")
    events, run = _quiesce_with(monkeypatch, store, adapter, _no_checkpoint)
    run()
    assert adapter.calls == [] and "session_gone" not in store.load()["consumers"]["bot"]


def test_final_quiet_accepts_a_marked_bot_without_a_checkpoint_and_nothing_else(monkeypatch):
    def quiet_store(**fields):
        data = _gone_record()
        for item in data["consumers"].values():
            item["stop"] = "done"
        data["consumers"]["bot"].update(fields)
        return Store(data), data
    events = []
    monkeypatch.setattr(bot_operations, "verify_checkpoint_after_stop",
                        lambda directory, proof: events.append(("proof", proof)), raising=False)
    monkeypatch.setattr(operation, "observe_quiet", lambda store, key, adapter: events.append(("quiet", key)))
    monkeypatch.setattr(operation, "_schema", lambda *_: 14)
    store, data = quiet_store(session_gone=True)
    operation.assert_operation_quiet(store, None)
    assert {key for kind, key in events if kind == "quiet"} == set(data["consumers"])
    assert not [event for event in events if event[0] == "proof"]
    store, _ = quiet_store()
    with pytest.raises(UpdateError, match="running bot lacks its original checkpoint proof"):
        operation.assert_operation_quiet(store, None)
    events.clear()
    store, _ = quiet_store(session_gone=True, checkpoint={"original": True})
    operation.assert_operation_quiet(store, None)
    assert ("proof", {"original": True}) in events


def test_marking_a_gone_session_twice_reads_it_once(private_dir):
    _bind(private_dir, listening=False)
    store, adapter = Store(_bound_record(private_dir)), SessionAdapter("unknown")
    assert operation.mark_session_gone(store, "bot", adapter) is True
    assert operation.mark_session_gone(store, "bot", adapter) is True
    assert len(adapter.calls) == 1


def test_final_quiet_verifies_original_proof_and_reobserves_every_consumer(monkeypatch):
    data = record()
    for item in data["consumers"].values():
        item["stop"] = "done"
    data["consumers"]["bot"]["checkpoint"] = {"original": True}
    store, events = Store(data), []
    monkeypatch.setattr(bot_operations, "verify_checkpoint_after_stop",
                        lambda directory, proof: events.append(("proof", proof)), raising=False)
    monkeypatch.setattr(operation, "observe_quiet", lambda store, key, adapter: events.append(("quiet", key)))
    monkeypatch.setattr(operation, "_schema", lambda *_: 14)
    operation.assert_operation_quiet(store, None)
    assert ("proof", {"original": True}) in events
    assert {key for kind, key in events if kind == "quiet"} == set(data["consumers"])


def test_resume_before_stop_rechecks_original_native_identity_without_replaying(monkeypatch):
    data = record()
    for key in ("timer", "job"):
        data["consumers"][key]["stop"] = "done"
    data["consumers"]["bot"].update(checkpoint={"original": True}, checkpoint_operation="original")
    store, events = Store(data), []
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: {"fingerprint": "previous"})
    def recheck(*_args, **kwargs):
        events.append(kwargs["operation_id"])
        raise bot_operations.BotLifecycleError("native process differs from retained identity")
    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", recheck)
    monkeypatch.setattr(operation, "quiesce_consumer", lambda *_: pytest.fail("must not stop on changed native identity"))
    with pytest.raises(UpdateError, match="^bot did not stop: native process differs"):
        operation.quiesce_operation(store, SessionAdapter())
    assert events == ["original"]
    assert store.load()["consumers"]["bot"].get("stop") is None


@pytest.mark.parametrize("disposition", ["running", "stopped"])
def test_update_adopts_running_session_but_leaves_stopped_bot_and_optional_handoff_alone(tmp_path, monkeypatch, disposition):
    from claudlobby import native_session as native
    from claudlobby.isolation import transcript_slug
    from tests.test_native_session import Observation, SID, provider_record

    bot, account, tmpdir = (tmp_path / part for part in ("bot", "account", "tmux"))
    (bot / "data").mkdir(parents=True)
    (bot / "data/.spawn").touch()
    optional = bot / "data/.handoff-request"
    optional.write_bytes(b'{"request_id":"unknown-original","state":"pending"}\n')
    retained = optional.read_bytes(), optional.stat().st_ino
    adapter = Observation(tmp_path)
    provider_record(bot, account, adapter, SID)
    transcript = account / "projects" / transcript_slug(bot) / (SID + ".jsonl")
    transcript.parent.mkdir(parents=True); transcript.write_bytes(b"retained older interactive context\n")
    monkeypatch.setattr(native, "_context", lambda *_: (object(), account))
    monkeypatch.setattr(native, "require_provider", lambda _: None)
    data = record()
    data["consumers"] = {"bot": data["consumers"]["bot"]}
    data["consumers"]["bot"]["intent"].update(bot_binding=[str(bot), "example.worker", str(tmpdir)],
                                              disposition=disposition)
    data["scope"] = _scope(data["consumers"])
    store = Store(data)
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: {"fingerprint": "previous"})
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    stopped = []
    def quiet(store, key, adapter):
        current = store.load()
        if disposition == "running":
            proof = current["consumers"][key]["checkpoint"]
            assert proof["operation_id"] == "original" and proof["session"]["session_id"] == SID
            bot_operations.verify_checkpoint_after_stop(bot, proof)
        else:
            assert "checkpoint" not in current["consumers"][key] and native.read(bot) is None
        stopped.append(key)
        current["consumers"][key]["stop"] = "done"
        store.save(current)
    monkeypatch.setattr(operation, "quiesce_consumer", quiet)
    result = operation.quiesce_operation(store, SessionAdapter(inner=adapter))
    operation.quiesce_operation(store, SessionAdapter(inner=adapter))
    assert stopped == ["bot"] and result["request_id"] == "original"
    assert (optional.read_bytes(), optional.stat().st_ino) == retained
    assert bool(adapter.calls) == (disposition == "running")
    assert all(name == "native_session" for name, _ in adapter.calls)


@pytest.mark.parametrize("interrupt_second_entry", [False, True])
def test_publication_commits_config_before_restore(tmp_path, monkeypatch, interrupt_second_entry):
    import sys
    from claudlobby import git_update
    from claudlobby.standalone import installation as locations

    data = record()
    interpreter = Path(sys.executable).resolve()
    data.update(phase="environment", maintenance=True, git_complete=True,
                dependencies={"environment_complete": True}, host_interpreter=str(interpreter))
    operation.record_coverage(data, "fenced")
    data["job_dispatch"] = {"attempt": 1}
    data["runner_progress"] = {"request_id": data["request_id"], "attempt": 1, "entry_seq": 2, "entered": {}}
    store, events = Store(data), []
    store.installation = locations.Installation(tmp_path / "installation", tmp_path / "data")
    store.root = store.installation.data_root
    locations.write_installation(store.installation)
    store.installation.bin.mkdir()
    updater = store.installation.bin / "claudlobby-update"
    updater.write_bytes(b"previous updater")
    expected_launcher = (f"#!{interpreter}\n".encode()
                         + Path(locations.__file__).read_bytes())
    expected_updater = (f"#!{interpreter}\n".encode()
                        + Path(git_update.__file__).read_bytes())
    monkeypatch.setattr(operation, "_schema", lambda *_: 14)
    monkeypatch.setattr(operation, "_head", lambda *_: "target")
    monkeypatch.setattr(operation, "read_rendered", lambda *_: "render")
    monkeypatch.setattr(operation, "apply_publication", lambda *_: events.append("files"))
    attempts = []
    def install_second(*args, **kwargs):
        assert store.installation.cli.read_bytes() == expected_launcher
        attempts.append(True)
        if interrupt_second_entry and len(attempts) == 1:
            raise OSError("interrupted second entry refresh")
        locations.install_updater(*args, **kwargs)
    monkeypatch.setattr(operation, "install_updater", install_second)
    def commit(*_args, **_kwargs):
        assert store.load()["phase"] == "commit"
        assert store.load()["maintenance"]
        assert store.load()["coverage"]["committing"]["entry_seq"] == 2
        assert "committed" not in store.load()["coverage"]
        assert store.installation.cli.read_bytes() == expected_launcher
        assert updater.read_bytes() == expected_updater
        events.append("config")
    monkeypatch.setattr(operation, "publish_current_config", commit)
    if interrupt_second_entry:
        with pytest.raises(OSError, match="second entry"):
            operation.publish_operation(store)
        assert store.load()["phase"] == "commit" and store.load()["maintenance"]
        assert events == ["files"] and updater.read_bytes() == b"previous updater"
    result = operation.publish_operation(store)
    assert events == ["files", "config"]
    assert result["phase"] == "restore"
    assert result["config_committed"] and not result["maintenance"]
    assert result["coverage"]["committed"]["attempt"] == 1


def test_publication_takes_back_the_shared_access_an_older_job_gave_the_installed_tree(tmp_path, monkeypatch):
    """An older updater's job wrote its cutover under umask 002. Publication, the target's
    first code in the update, repairs it before the update is done: bits only go, none is
    added, and no symbolic link is followed."""
    import stat
    from claudlobby.standalone import installation as locations

    data = record()
    data.update(phase="environment", maintenance=True, git_complete=True,
                dependencies={"environment_complete": True}, host_interpreter="/python")
    store, events = Store(data), []
    store.installation = locations.Installation(tmp_path / "installation", tmp_path / "data")
    store.root = store.installation.data_root
    source, environment = store.installation.source, store.installation.environment
    outside = {"file": tmp_path / "outside.txt", "directory": tmp_path / "outside", "python": tmp_path / "python"}
    outside["file"].write_text("not the installation's\n")
    outside["directory"].mkdir()
    outside["python"].write_text("not the installation's interpreter\n")
    for path in outside.values():
        path.chmod(0o777 if path.is_dir() else 0o666)
    # Each path's mode as the older job left it, and as publication must leave it.
    modes = {
        source: (0o700, 0o700),
        source / ".git": (0o700, 0o700),
        source / ".git/config": (0o664, 0o644),
        source / ".git/objects": (0o775, 0o755),
        source / "claudlobby": (0o775, 0o755),
        source / "claudlobby/standalone": (0o775, 0o755),
        source / "claudlobby/standalone/installation.py": (0o664, 0o644),
        source / "claudlobby/unchanged.py": (0o600, 0o600),
        source / "claudlobby/group_read.py": (0o640, 0o640),
        source / "claudlobby/read_only.py": (0o444, 0o444),
        source / "claudlobby/other_write.py": (0o606, 0o604),
        source / "claudlobby/write_only.py": (0o266, 0o266),  # Its owner cannot read it: left alone.
        source / "claudlobby/added": (0o777, 0o755),
        source / "claudlobby/added/run.sh": (0o775, 0o755),
        environment: (0o700, 0o700),
        environment / "bin": (0o775, 0o700),
        environment / "bin/pip": (0o775, 0o700),
        environment / "pyvenv.cfg": (0o664, 0o600),
        environment / "lib": (0o755, 0o700),
        environment / "lib/module.py": (0o644, 0o600),
        environment / "share": (0o1775, 0o700),
    }
    files = {"config", "installation.py", "unchanged.py", "group_read.py", "read_only.py",
             "other_write.py", "write_only.py", "run.sh", "pip", "pyvenv.cfg", "module.py"}
    for path in modes:
        if path.name in files:
            path.write_text("fixture\n")
        else:
            path.mkdir(parents=True)
    (source / "claudlobby/link.py").symlink_to(outside["file"])
    (source / "claudlobby/linked").symlink_to(outside["directory"], target_is_directory=True)
    (environment / "bin/python").symlink_to(outside["python"])
    for path, (before, _) in modes.items():
        path.chmod(before)
    monkeypatch.setattr(operation, "_schema", lambda *_: 14)
    monkeypatch.setattr(operation, "_head", lambda *_: "target")
    monkeypatch.setattr(operation, "read_rendered", lambda *_: "render")
    monkeypatch.setattr(operation, "apply_publication", lambda *_: events.append("files"))
    def entry(*_args, **_kwargs):
        assert {path: stat.S_IMODE(path.lstat().st_mode) for path in modes} == {
            path: after for path, (_, after) in modes.items()}
        events.append("entry")
    monkeypatch.setattr(operation, "install_launcher", entry)
    monkeypatch.setattr(operation, "install_updater", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(operation, "publish_current_config", lambda *_args, **_kwargs: events.append("config"))
    result = operation.publish_operation(store)
    assert events == ["files", "entry", "config"] and result["phase"] == "restore"
    assert {name: stat.S_IMODE(path.stat().st_mode) for name, path in outside.items()} == {
        "file": 0o666, "directory": 0o777, "python": 0o666}
    # An absent tree has nothing to repair.
    shutil.rmtree(environment)
    operation.restore_private_modes(store.installation)
    assert stat.S_IMODE(source.stat().st_mode) == 0o700


@pytest.mark.parametrize("snapshot_committed", [False, True])
def test_mission_resume_preserves_a_new_edit_after_publication(tmp_path, monkeypatch, snapshot_committed):
    import sys
    from claudlobby import active_config, config_install
    from claudlobby.config_plan import ConfigPlanBuilder

    root = tmp_path.resolve()
    manifest = root / "fleet.yaml"
    original, reviewed = b"old authored mission\n", b"reviewed authored mission\n"
    later = b"another authored edit\n"
    manifest.write_bytes(original)
    builder = ConfigPlanBuilder(root, ("sample",), effects={"authored_edit": str(manifest)})
    before, _ = builder.input_snapshot(manifest)
    builder.edit_declaration(manifest, before, reviewed)
    plan = builder.freeze("a" * 40)

    previous, candidate = {"fingerprint": "previous"}, {"fingerprint": "candidate"}
    data = record()
    data.update(phase="environment", maintenance=True, git_complete=True,
                dependencies={"environment_complete": True}, host_interpreter=sys.executable,
                target=plan.revision, config_fingerprint=plan.fingerprint, candidate_config=candidate,
                mission_edit={"fleet": "sample"})
    store = Store(data)
    store.root = root
    store.installation = SimpleNamespace(data_root=root)
    store.work = root / "state/update-work"
    monkeypatch.setattr(active_config, "_validate_snapshot", lambda *_: {})
    monkeypatch.setattr(operation, "_schema", lambda *_: 14)
    monkeypatch.setattr(operation, "_head", lambda *_: plan.revision)
    monkeypatch.setattr(operation, "install_launcher", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(operation, "install_updater", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(operation, "restore_private_modes", lambda *_: None)  # No installed tree here.
    active_config.publish_current_config(previous, installation=store.installation, expected_previous=None)
    config_install.prepare_publication(plan, store)

    save = store.save

    def interrupt_after_commit(value):
        if value["phase"] == "restore":
            raise InterruptedError("after effective commit")
        save(value)

    def interrupt_before_commit(*_args, **_kwargs):
        raise InterruptedError("before effective commit")

    with monkeypatch.context() as patch:
        if snapshot_committed:
            patch.setattr(store, "save", interrupt_after_commit)
        else:
            patch.setattr(operation, "install_updater", interrupt_before_commit)
        with pytest.raises(InterruptedError, match="effective commit"):
            operation.publish_operation(store)

    pending = store.load()
    assert pending["phase"] == "commit" and pending["maintenance"]
    assert manifest.read_bytes() == reviewed
    manifest.write_bytes(later)

    if not snapshot_committed:
        with pytest.raises(config_install.ConfigInstallError, match="restore the reviewed publication"):
            operation.publish_operation(store)
        assert manifest.read_bytes() == later and store.load() == pending
        assert active_config.read_current_config(root, installation=store.installation) == previous
        manifest.write_bytes(reviewed)  # The operator restored the reviewed bytes.

    result = operation.publish_operation(store)
    assert result["phase"] == "restore" and result["request_id"] == pending["request_id"]
    assert result["config_committed"] and not result["maintenance"]
    assert active_config.read_current_config(root, installation=store.installation) == candidate
    assert manifest.read_bytes() == (later if snapshot_committed else reviewed)


@pytest.mark.parametrize("intent,cut", [("software", "before"), ("software", "after"), ("software", "restoring"),
                                       ("settings", "after"), ("settings", "restoring")])
def test_software_publication_keeps_later_edits_and_refuses_changed_access(initial_store, monkeypatch, intent, cut):
    """A lost commit reply skips before_replace. The saved journal must still match the live files."""
    import sys
    from claudlobby import active_config, config_install, config_evidence
    from claudlobby.standalone import installation
    from claudlobby.config_plan import ConfigPlanBuilder, _digest, _json

    store, root = initial_store, initial_store.root
    manifest, projects, access = root / "fleet.yaml", root / "projects.yaml", root / "access.json"
    manifest.write_text("pending model" if intent == "software" else "published model")
    access.write_bytes(b"approved access")
    access.chmod(0o600)
    builder = ConfigPlanBuilder(root, ("sample",), effects={})
    builder.input(access)
    builder.file(access, access.read_bytes(), mode=0o600)
    # An unrelated mount can have the same leaf name as the channel file.
    mount = root / "mounts/access.json"
    mount.parent.mkdir()
    mount.symlink_to(manifest)
    builder.symlink(mount, manifest)
    sources = {}
    for name, path, published in (("fleet", manifest, "published model"), ("projects", projects, None)):
        builder.input(path)
        sources[name] = {"path": str(path), "sha256": builder.published_input(path, published)[1]}
    proof = dict.fromkeys(config_evidence._CATEGORIES, "1" * 64)
    proof["declarations"] = _digest(_json({"sample": sources}))
    basis = {"publication": "previous", "revision": "a" * 40, "settings": proof, "restart_notice": False}
    if intent == "software":
        builder.effects["published_review"] = basis
    builder.effects.update(update_intent=intent, settings_proof=proof,
                           restart_notice=False, bot_paths={"sample/bot": ["bot", str(access)]},
                           fleet_sources={"sample": sources}, fleet_manifests={"sample": str(manifest)})
    rendered = builder.freeze("b" * 40 if intent == "software" else basis["revision"])
    monkeypatch.setattr(active_config, "_validate_snapshot", lambda *_: {})
    candidate = active_config.snapshot_from_plan(rendered, store.installation, rendered.revision, supervision={})
    previous = dict(candidate, revision=basis["revision"], fingerprint=basis["publication"])
    active_config.publish_current_config(previous, installation=store.installation, expected_previous=None)
    store.record.update(phase="environment", maintenance=True, git_complete=True, initialize=False,
                        update_intent=intent, publication_basis=basis, before=basis["revision"],
                        target=rendered.revision, candidate_config=candidate, previous_config=previous["fingerprint"],
                        config_fingerprint=rendered.fingerprint, host_interpreter=sys.executable,
                        dependencies={"environment_complete": True})
    monkeypatch.setattr(operation, "_schema", lambda *_: store.record["sql_schema"])
    monkeypatch.setattr(operation, "_head", lambda *_: rendered.revision)
    monkeypatch.setattr(operation, "_check_connectors", lambda *_: None)
    monkeypatch.setattr(operation, "install_launcher", lambda *_a, **_k: None)
    monkeypatch.setattr(operation, "install_updater", lambda *_a, **_k: None)
    monkeypatch.setattr(operation, "restore_private_modes", lambda *_: None)
    config_install.prepare_publication(rendered, store)
    if intent == "software":
        manifest.write_text("another edit")
        projects.write_text("another project")
    save = store.save

    def interrupt(value):
        if value["phase"] == "restore":
            if cut == "restoring":
                access.write_bytes(b"other")
            else:
                raise InterruptedError("lost reply")
        save(value)

    with monkeypatch.context() as patch:
        if cut == "before":
            patch.setattr(operation, "install_updater", lambda *_a, **_k: access.write_bytes(b"other"))
            with pytest.raises(config_install.ConfigInstallError, match="foreign configuration"):
                operation.publish_operation(store)
        elif cut == "after":
            patch.setattr(store, "save", interrupt)
            with pytest.raises(InterruptedError):
                operation.publish_operation(store)
        else:
            patch.setattr(store, "save", interrupt)
            operation.publish_operation(store)
    if intent == "settings":
        manifest.write_text("another edit")
        projects.write_text("another project")
    if cut != "restoring":
        access.write_bytes(b"other")
    pending = store.load()
    if cut == "restoring":
        (root / "state/update.json").write_text(json.dumps(dict(pending, schema=1)))
        with pytest.raises(installation.FencedError, match="channel access changed"):
            installation._check_maintenance(store.installation, native=True)
    with pytest.raises(config_install.ConfigInstallError, match="foreign configuration"):
        if cut == "restoring":
            operation.restore_operation(store, None)
        else:
            operation.publish_operation(store)
    assert access.read_bytes() == b"other" and store.load() == pending
    assert active_config.read_current_config(root, installation=store.installation) == (
        previous if cut == "before" else candidate)
    if cut == "restoring":
        access.unlink()
        with pytest.raises(installation.FencedError, match="cannot verify channel access"):
            installation._check_maintenance(store.installation, native=True)
    access.write_bytes(b"approved access")
    access.chmod(0o600)
    result = operation.publish_operation(store)
    assert result["phase"] == "restore" and not result["maintenance"]
    if cut == "restoring":
        assert installation._check_maintenance(store.installation, native=True)["request_id"] == pending["request_id"]
        assert mount.is_symlink()
        if intent == "settings":
            store.record.update(phase="done", health_errors={"bot": "readiness pending"})

        def competing_save(*_):
            access.write_bytes(b"competing save")
            (root / "state/update.json").write_text(json.dumps(dict(store.load(), schema=1)))
            with pytest.raises(installation.FencedError, match="channel access changed"):
                installation._check_maintenance(store.installation, native=True)

        monkeypatch.setattr(operation, "_ask_first_services", competing_save)
        monkeypatch.setattr(operation, "_record_changed_teams", lambda *_: None)
        monkeypatch.setattr(operation, "_resume_restarted", lambda *_: None)
        with pytest.raises(config_install.ConfigInstallError, match="foreign configuration"):
            operation.restore_operation(store, None)
        assert store.load()["phase"] == "restore" and store.load()["request_id"] == pending["request_id"]
        assert access.read_bytes() == b"competing save"
    assert result["request_id"] == pending["request_id"]
    assert result["candidate_config"]["fleets"]["sample"]["fleet"] == "published model"
    assert manifest.read_text() == "another edit" and projects.read_text() == "another project"


def test_failed_consumer_keeps_committed_configuration_and_other_consumers_restore(monkeypatch):
    data = record()
    data.update(phase="restore", config_committed=True)
    store, events = Store(data), []
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: data["candidate_config"])
    def restore(store, key, *_, **__):
        events.append(key)
        if key == "bot":
            raise UpdateError("bot readiness pending")
        current = store.load()
        current["consumers"][key]["restore"] = "done"
        store.save(current)
    monkeypatch.setattr(operation, "restore_consumer", restore)
    result = operation.restore_operation(store, None)
    assert events == ["recorder", "job", "owner", "bot", "timer"]
    assert result["config_committed"]
    assert result["health_errors"] == {"bot": "bot readiness pending"}
    assert result["phase"] == "done"


@pytest.fixture
def ended():
    """SIGTERM raises here, instead of ending the test run as it ends a stage."""
    class Ended(BaseException):
        pass

    def end(*_):
        raise Ended()
    previous = signal.signal(signal.SIGTERM, end)
    yield Ended
    signal.signal(signal.SIGTERM, previous)


@pytest.mark.parametrize("field, first", [("stop", "timer"), ("restore", "recorder")])
def test_an_ended_stage_first_finishes_the_unit_it_is_at(monkeypatch, ended, field, first):
    """#3529: a row saved as pending is only looked at again, so a stop or a start cut off would never be made."""
    data = record()
    if field == "restore":
        data.update(phase="restore", config_committed=True)
    store = Store(data)
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: (
        data["candidate_config"] if field == "restore" else {"fingerprint": "previous"}))
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))

    def unit(store, key, *_):
        for said in ("pending", "done"):
            current = store.load()
            current["consumers"][key][field] = said
            store.save(current)
            signal.raise_signal(signal.SIGTERM)
    monkeypatch.setattr(operation, {"stop": "quiesce_consumer", "restore": "restore_consumer"}[field], unit)
    with pytest.raises(ended):
        getattr(operation, {"stop": "quiesce_operation", "restore": "restore_operation"}[field])(store, SessionAdapter())
    assert {key: row[field] for key, row in store.record["consumers"].items() if field in row} == {first: "done"}


def _with_owner_and_view():
    """The record with the host's owner and view services, declared as the composer writes them."""
    data = record()
    for key, stem in (("owner", "claudlobby-plane-owner"), ("view", "claudlobby-plane-view")):
        data["consumers"][key] = {"intent": {
            "target": stem + ".service", "scheduled": False, "phase": "producers", "manager": "Linux",
            "bot_binding": None, "disposition": "resident", "installed": [],
            "declaration": {"source": "/data/state/units/" + stem + ".service", "scope": "host",
                            "fleet": None, "bot": None, "service": None}}}
    data["scope"] = _scope(data["consumers"])
    return data


def test_the_owner_service_stops_last_before_the_recorder(monkeypatch):
    # The chat's server is away only while the update needs it away: every other service stops first.
    store, events = Store(_with_owner_and_view()), []
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: {"fingerprint": "previous"})
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", lambda *_a, **_k: {"original": True}, raising=False)
    def quiet(store, key, adapter):
        events.append(key)
        current = store.load()
        current["consumers"][key]["stop"] = "done"
        store.save(current)
    monkeypatch.setattr(operation, "quiesce_consumer", quiet)
    operation.quiesce_operation(store, SessionAdapter())
    assert events == ["timer", "job", "bot", "view", "owner", "recorder"]


def test_the_owner_service_starts_first_after_the_recorder(monkeypatch):
    data = _with_owner_and_view()
    data.update(phase="restore", config_committed=True)
    store, events = Store(data), []
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: data["candidate_config"])
    monkeypatch.setattr(operation, "_resume_restarted", lambda *_args: None)
    def restore(store, key, *_, **__):
        events.append(key)
        current = store.load()
        current["consumers"][key]["restore"] = "done"
        store.save(current)
    monkeypatch.setattr(operation, "restore_consumer", restore)
    operation.restore_operation(store, None)
    assert events == ["recorder", "owner", "job", "view", "bot", "timer"]


def test_only_the_timers_and_the_services_go_in_one_call(monkeypatch):
    """The bots, the owner service and the recorder keep a turn of their own, and what one call leaves gets one too."""
    data = _with_owner_and_view()
    data["consumers"]["team-timer"] = {"intent": {
        **data["consumers"]["timer"]["intent"], "target": "team.timer", "declaration": {"fleet": "team", "bot": None}}}
    data["scope"] = _scope(data["consumers"])
    store, events = Store(data), []
    monkeypatch.setattr(operation, "_fleets", lambda *_: {"team": SimpleNamespace(fleet=SimpleNamespace(manager="lead"))})
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: {"fingerprint": "previous"})
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    monkeypatch.setattr(operation, "_checkpoint", lambda *_args: None)
    monkeypatch.setattr(operation, "_resume_restarted", lambda *_args: None)
    def done(field):
        def act(store, key, *_, **__):
            events.append(key)
            current = store.load()
            current["consumers"][key][field] = "done"
            store.save(current)
        return act
    def stop_together(store, keys, adapter):
        events.append(keys)
        return keys if keys == ["job"] else [done("stop")(store, key) for key in keys] and []
    def restore_together(store, keys, adapter, snapshot):
        events.append(keys)
        for key in keys if "timer" in keys else ():
            done("restore")(store, key)
    monkeypatch.setattr(operation, "quiesce_together", stop_together)
    monkeypatch.setattr(operation, "quiesce_consumer", done("stop"))
    monkeypatch.setattr(operation, "restore_together", restore_together)
    monkeypatch.setattr(operation, "restore_consumer", done("restore"))
    operation.quiesce_operation(store, SessionAdapter())
    assert events == [["timer", "team-timer"], "timer", "team-timer", ["job"], "job", "bot", "view", "owner", "recorder"]
    events.clear()
    store.record.update(phase="restore", config_committed=True)
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: data["candidate_config"])
    operation.restore_operation(store, None)
    assert events == ["recorder", "owner", ["job", "view"], "job", "view", "bot",
                      ["team-timer", "timer"], "team-timer", "timer"]


@pytest.mark.parametrize("change", [
    {"phase": "ingest"}, {"bot_binding": ["/data/bot", "bot", "/tmp/private"]}, {"scheduled": True},
    {"declaration": {"source": "/data/state/units/claudlobby-plane-owner.service", "scope": "fleet",
                     "fleet": "web", "bot": None, "service": None}},
    {"declaration": {"source": "/data/state/units/claudlobby-plane-owner.timer", "scope": "host",
                     "fleet": None, "bot": None, "service": "claudlobby-plane-owner.service"}},
    {"declaration": {"source": "/data/state/units/claudlobby-plane-view.service", "scope": "host",
                     "fleet": None, "bot": None, "service": None}},
    {"declaration": None}])
def test_only_the_host_owner_service_is_ordered_as_the_owner(change):
    row = _with_owner_and_view()["consumers"]["owner"]["intent"]
    assert operation._owner(row)
    assert not operation._owner({**row, **change})


def test_schema_change_refuses_without_opening_or_initializing_db(monkeypatch):
    store = Store(record())
    monkeypatch.setattr(operation, "_git", lambda *_: SimpleNamespace(stdout=b"SQL_SCHEMA_VERSION = 15\n"))
    monkeypatch.setattr(operation, "db_file", lambda *_: SimpleNamespace(is_file=lambda: False))
    with pytest.raises(UpdateError, match="canonical migration"):
        operation._schema(store, "target")


@pytest.fixture
def initial_store(tmp_path):
    from claudlobby.standalone.installation import Installation
    data = record()
    data.update(initialize=True, previous_config=None, consumers={}, sql_schema=operation.SQL_SCHEMA_VERSION,
                candidate_config={"fingerprint": "initial", "identities": None,
                                  "supervision": {"manager": "Linux", "domain": "",
                                                  "directory": str(tmp_path / "units")}})
    store = Store(data)
    store.installation = Installation(tmp_path / "installation", tmp_path / "data")
    store.root = store.installation.data_root
    store.work = store.root / "state/update-work"
    store.work.mkdir(parents=True, mode=0o700)
    return store


@pytest.mark.parametrize("interrupted", [False, True])
def test_initialize_prepares_null_previous_without_creating_schema_or_identities(
    initial_store, monkeypatch, tmp_path, interrupted,
):
    store, events = initial_store, []
    home = tmp_path / "operator"
    home.mkdir(mode=0o700)
    units = home / ".config/systemd/user"
    native_scope = {"directory": str(units), "manifests": []}
    store.record = {"phase": "prepare", "target": "target", "request_id": "same-request",
                    "finalized": False, "initialization_scope": native_scope}
    original = store.load()
    rendered = SimpleNamespace(revision="target", fingerprint="render", fleets=("example",),
                               check_inputs=lambda: events.append("inputs"))
    context = SimpleNamespace(paths="frozen", fleet="example")
    package = SimpleNamespace()
    adapter = SimpleNamespace(package=package, catalog=lambda: "catalog")
    monkeypatch.setattr(operation.platform, "system", lambda: "Linux")
    shell_config = home / "shell-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(shell_config))
    monkeypatch.setattr("pwd.getpwuid", lambda _: SimpleNamespace(pw_dir=str(home)))
    monkeypatch.setattr(operation, "_catalog", lambda *_: ("Linux", "", (units,), set(), {}))
    monkeypatch.setattr(operation, "context_from_plan", lambda *_args, **_kwargs: context)
    def preflight(contexts, *, approved, adding):
        assert list(contexts) == [context] and approved is False and adding is None
        events.append("preflight")
    monkeypatch.setattr(operation, "preflight_registry_scan", preflight)
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: pytest.fail("active read"))
    monkeypatch.setattr(operation, "read_registry_identity_bindings", lambda *_args, **_kwargs: pytest.fail("identity read"))
    def snapshot(render, installation, revision, *, identities, supervision):
        assert render is rendered and identities is None
        return {"fingerprint": "initial", "identities": None, "units": [], "supervision": supervision}
    monkeypatch.setattr(operation, "snapshot_from_plan", snapshot)
    def validate(previous, *_, baseline, leaves):
        assert baseline is None and leaves is None
        events.append(("candidate", previous))
    monkeypatch.setattr(operation, "validate_candidate_consumers", validate)
    observed_placement = []
    def freeze(previous, _adapter, directory, *, candidate_snapshot, rendered, baseline, leaves):
        assert baseline is None and leaves is None
        assert previous is None and rendered.fingerprint == "render"
        assert candidate_snapshot["identities"] is None
        assert directory == units and directory.is_dir()
        observed_placement.append(directory.stat().st_ino)
        if interrupted and len(observed_placement) == 1:
            raise OSError("interrupted before consumer intent")
        return []
    monkeypatch.setattr(operation, "freeze_service_intent", freeze)
    monkeypatch.setattr(operation, "_git", lambda *_: SimpleNamespace(
        stdout=f"SQL_SCHEMA_VERSION = {operation.SQL_SCHEMA_VERSION}\n".encode()))
    def prepare(target, *, config_fingerprint, scope, request_id):
        store.record = {"phase": "prepare", "target": target, "config_fingerprint": config_fingerprint,
                        "request_id": request_id, "scope": scope, "initialization_scope": native_scope}
        return store.load()
    store.prepare = prepare
    store.prepare_dependencies = lambda **_: events.append("dependencies")
    monkeypatch.setattr(operation, "prepare_publication", lambda *_: events.append("publication prepared"))
    assert not units.exists()
    if interrupted:
        with pytest.raises(OSError, match="interrupted before consumer intent"):
            operation.prepare_operation(store, rendered, adapter, units, Path("/python"),
                                        original["request_id"], initialize=True)
        assert store.load() == original and units.is_dir()
        assert events == ["inputs", "preflight", ("candidate", None)]
        events.clear()
    result = operation.prepare_operation(store, rendered, adapter, units, Path("/python"),
                                         original["request_id"], initialize=True)
    assert observed_placement == [units.stat().st_ino] * (2 if interrupted else 1)
    assert list(units.iterdir()) == [] and units.stat().st_mode & 0o777 == 0o700
    assert not shell_config.exists()
    assert result["initialize"] is True and result["previous_config"] is None
    assert (result["request_id"], result["initialization_scope"]) == (original["request_id"], native_scope)
    assert result["candidate_config"]["identities"] is None and result["consumers"] == {}
    assert result["phase"] == "quiesce"
    assert result["coverage"]["request_id"] == original["request_id"]
    assert set(result["coverage"]["fenced"]) == {"at", "monotonic"}
    assert "job_dispatch" not in result
    assert events == ["inputs", "preflight", ("candidate", None), "publication prepared", "dependencies"]
    assert not operation.db_file(store.root).exists()
    assert not (store.root / "state/config.json").exists()


@pytest.mark.parametrize("selected", ["default-with-relative-xdg", "absolute-xdg"])
def test_initial_unit_directory_prepares_only_the_selected_persistent_placement(tmp_path, monkeypatch, selected):
    home = tmp_path / "operator"
    home.mkdir(mode=0o700)
    default = home / ".config/systemd/user"
    xdg = home / "xdg/systemd/user"
    monkeypatch.setattr("pwd.getpwuid", lambda _: SimpleNamespace(pw_dir=str(home)))
    use_xdg = selected == "absolute-xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg") if use_xdg else "xdg")
    requested, other = (xdg, default) if use_xdg else (default, xdg)

    operation._prepare_initial_unit_directory(requested, "Linux", (default, xdg))

    assert requested.is_dir() and not other.exists()


@pytest.mark.parametrize("placement", ["unobserved", "nonpersistent", "outside-home", "relative-xdg", "darwin",
                                       "symlink", "writable", "other-owner"])
def test_initial_unit_directory_leaves_unsafe_or_unrelated_placements_untouched(tmp_path, monkeypatch, placement):
    home = tmp_path / "operator"
    home.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    units = home / ".config/systemd/user"
    manager = "Darwin" if placement == "darwin" else "Linux"
    monkeypatch.setattr("pwd.getpwuid", lambda _: SimpleNamespace(pw_dir=str(home)))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    if placement == "outside-home":
        monkeypatch.setenv("XDG_CONFIG_HOME", str(outside))
        units = outside / "systemd/user"
    if placement == "relative-xdg":
        monkeypatch.setenv("XDG_CONFIG_HOME", "xdg")
        units = home / "xdg/systemd/user"
    if placement == "nonpersistent":
        units = home / "run/systemd/user"
    if placement == "symlink":
        (home / ".config").symlink_to(outside, target_is_directory=True)
    if placement == "writable":
        config = home / ".config"
        config.mkdir()
        config.chmod(0o777)
    if placement == "other-owner":
        uid = os.getuid()
        monkeypatch.setattr(operation.os, "getuid", lambda: uid + 1)

    directories = (outside,) if placement == "unobserved" else (units,)
    if placement in {"symlink", "writable", "other-owner"}:
        with pytest.raises(UpdateError, match="initial native directory"):
            operation._prepare_initial_unit_directory(units, manager, directories)
    else:
        operation._prepare_initial_unit_directory(units, manager, directories)
    assert not units.exists() and list(outside.iterdir()) == []
    if placement in {"unobserved", "nonpersistent", "outside-home", "relative-xdg", "darwin", "other-owner"}:
        assert list(home.iterdir()) == []


MACS_OWN = (Path("/Library/LaunchAgents"), Path("/System/Library/LaunchAgents"))


@pytest.mark.parametrize("missing", ["LaunchAgents", "Library"])
def test_a_new_mac_account_gets_its_folder_for_services(tmp_path, monkeypatch, missing):
    """Such an account has no LaunchAgents folder, though its service manager names one."""
    home = tmp_path / "operator"
    agents = home / "Library/LaunchAgents"
    home.mkdir(mode=0o700)
    if missing == "LaunchAgents":
        agents.parent.mkdir(mode=0o700)
    monkeypatch.setattr("pwd.getpwuid", lambda _: SimpleNamespace(pw_dir=str(home)))

    operation._prepare_initial_unit_directory(agents, "Darwin", (agents, *MACS_OWN))

    assert [path.relative_to(home).as_posix() for path in sorted(home.rglob("*"))] == ["Library", "Library/LaunchAgents"]
    assert agents.stat().st_mode & 0o777 == agents.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("unsafe", ["link to Library", "link to nowhere", "writable Library", "writable home", "other owner"])
def test_a_mac_folder_for_services_is_not_made_in_an_unsafe_place(tmp_path, monkeypatch, unsafe):
    home, outside = tmp_path / "operator", tmp_path / "outside"
    agents = home / "Library/LaunchAgents"
    for directory in (home, outside):
        directory.mkdir(mode=0o700)
    if unsafe == "link to Library":
        agents.parent.symlink_to(outside, target_is_directory=True)
    else:
        agents.parent.mkdir(mode=0o700)
    if unsafe == "link to nowhere":
        agents.symlink_to(outside / "gone", target_is_directory=True)
    if unsafe.startswith("writable"):
        (home if unsafe == "writable home" else agents.parent).chmod(0o770)
    if unsafe == "other owner":
        uid = os.getuid()
        monkeypatch.setattr(operation.os, "getuid", lambda: uid + 1)
    monkeypatch.setattr("pwd.getpwuid", lambda _: SimpleNamespace(pw_dir=str(home)))

    with pytest.raises(UpdateError, match="initial native directory"):
        operation._prepare_initial_unit_directory(agents, "Darwin", (agents, *MACS_OWN))

    assert not agents.exists() and list(outside.iterdir()) == []


@pytest.mark.parametrize("place", ["another home's", "not named by the catalog", "a Linux one", "another folder at home"])
def test_no_other_mac_folder_is_made(tmp_path, monkeypatch, place):
    home, other = tmp_path / "operator", tmp_path / "other"
    for directory in (home, other):
        directory.mkdir(mode=0o700)
    agents = home / "Library/LaunchAgents"
    asked = {"another home's": other / "Library/LaunchAgents", "not named by the catalog": agents,
             "a Linux one": home / ".config/systemd/user", "another folder at home": home / "LaunchAgents"}[place]
    named = MACS_OWN if place == "not named by the catalog" else (asked, *MACS_OWN)
    monkeypatch.setattr("pwd.getpwuid", lambda _: SimpleNamespace(pw_dir=str(home)))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    operation._prepare_initial_unit_directory(asked, "Darwin", named)

    assert list(home.iterdir()) == list(other.iterdir()) == []


def test_a_mac_folder_for_services_that_is_there_keeps_its_rights(tmp_path, monkeypatch):
    home = tmp_path / "operator"
    agents = home / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    agents.chmod(0o775)
    monkeypatch.setattr("pwd.getpwuid", lambda _: SimpleNamespace(pw_dir=str(home)))

    operation._prepare_initial_unit_directory(agents, "Darwin", (agents, *MACS_OWN))

    assert agents.stat().st_mode & 0o777 == 0o775


@pytest.mark.parametrize("writable", [".config", ".config/systemd/user"])
def test_existing_initial_unit_directory_still_checks_permissions(tmp_path, monkeypatch, writable):
    home = tmp_path / "operator"
    units = home / ".config/systemd/user"
    for directory in (home, home / ".config", units.parent, units):
        directory.mkdir(mode=0o700)
    unsafe = home / writable
    unsafe.chmod(0o770)
    marker = units / "retained.service"
    marker.write_bytes(b"retained")
    monkeypatch.setattr("pwd.getpwuid", lambda _: SimpleNamespace(pw_dir=str(home)))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    with pytest.raises(UpdateError, match="without group or world write access"):
        operation._prepare_initial_unit_directory(units, "Linux", (units,))

    assert marker.read_bytes() == b"retained"
    assert unsafe.stat().st_mode & 0o777 == 0o770


@pytest.mark.parametrize("evidence", ["config.json", "selected-release.json", "activations", "migrations",
                                      "restored-backup.json", "restored-backup", "plane/plane.db", "plane/spool"])
def test_initialize_refuses_existing_active_or_recovery_state_without_overwrite(initial_store, evidence):
    store = initial_store
    path = store.root / "state" / evidence
    path.parent.mkdir(parents=True, exist_ok=True)
    if evidence in {"activations", "migrations", "restored-backup", "plane/spool"}:
        path.mkdir()
    else:
        path.write_bytes(b"original evidence")
    with pytest.raises((UpdateError, RuntimeError)):
        operation._fresh_root(store)
    assert path.is_dir() or path.read_bytes() == b"original evidence"
    assert not (store.root / "state/config.json").exists() or evidence == "config.json"


@pytest.mark.parametrize("completed_legacy", [False, True])
def test_existing_update_includes_added_native_consumer_in_original_scope(initial_store, monkeypatch, completed_legacy):
    store = initial_store
    store.record = None
    placement = {"manager": "Linux", "domain": "", "directory": str(store.root / "units")}
    previous = {"fingerprint": "previous", "identities": {}, "units": [], "supervision": placement}
    candidate = {**previous, "fingerprint": "candidate", "units": [{"source": "new.service"}]}
    rendered = SimpleNamespace(revision="target", fingerprint="render", check_inputs=lambda: None)
    adapter = SimpleNamespace(package=None, catalog=lambda: "catalog")
    monkeypatch.setattr(operation.platform, "system", lambda: "Linux")
    monkeypatch.setattr(operation, "_catalog", lambda *_: ("Linux", "", (), set(), {}))
    monkeypatch.setattr(operation, "read_current_config", lambda *_a, **_k: previous)
    monkeypatch.setattr(operation, "read_registry_identity_bindings", lambda *_a, **_k: {})
    monkeypatch.setattr(operation, "snapshot_from_plan", lambda *_a, **_k: candidate)
    monkeypatch.setattr(operation, "validate_candidate_consumers", lambda *_, baseline, leaves: None if baseline is leaves is None else pytest.fail("unexpected conversion baseline"))
    monkeypatch.setattr(operation, "_schema", lambda *_: operation.SQL_SCHEMA_VERSION)
    # Unavailable stop evidence cannot block preparation or exempt a bot.
    bot = store.root / "worker"
    (bot / "data").mkdir(parents=True)
    (bot / "data/.stopped").symlink_to(".stopped")
    added = {"kind": "added", "target": "new.service", "phase": "producers",
             "bot_binding": [str(bot), "worker", str(store.root / "private")]}
    resident = {"target": "existing.service", "manager": "Linux", "bot_binding": None,
                "installed": [{"path": "/units/existing.service"}]}
    if completed_legacy:
        store.record = {"phase": "done", "request_id": "previous-request",
                        "scope": operation.consumer_scope([resident, added])}
    def freeze(current, native, directory, *, candidate_snapshot, rendered, baseline, leaves):
        assert baseline is None and leaves is None
        assert current == previous and candidate_snapshot == candidate
        assert rendered.fingerprint == "render"
        return [resident, added]
    monkeypatch.setattr(operation, "freeze_service_intent", freeze)
    def prepare(target, *, config_fingerprint, scope, request_id):
        store.record = {"phase": "prepare", "target": target, "config_fingerprint": config_fingerprint,
                        "request_id": request_id, "scope": scope}
        return store.load()
    store.prepare = prepare
    store.prepare_dependencies = lambda **_: None
    monkeypatch.setattr(operation, "prepare_publication", lambda *_: None)
    result = operation.prepare_operation(store, rendered, adapter, Path(placement["directory"]),
                                         Path("/python"), "same-request")
    assert result["previous_config"] == "previous"
    assert result["consumers"]["new.service"]["intent"] == added
    assert result["phase"] == "quiesce" and "stops" not in result["coverage"]
    bound = {**resident, "parking_request": "same-request"}
    assert result["consumers"]["existing.service"]["intent"] == bound
    assert result["scope"] == operation.consumer_scope([bound, added])


@pytest.mark.parametrize("drift", ["switch", "sibling", "publication", "enrollment", "order", "intent"])
def test_software_publication_checks_even_without_a_review_hold(initial_store, monkeypatch, drift):
    from claudlobby import config, config_evidence, git_update
    from claudlobby.standalone import update_job
    from claudlobby.config_plan import ConfigPlanBuilder

    store = initial_store
    placement = store.record["candidate_config"]["supervision"]
    proof = dict.fromkeys(config_evidence._CATEGORIES, "1" * 64)
    basis = {"publication": "previous", "revision": "a" * 40, "settings": proof, "restart_notice": False}
    rendered = ConfigPlanBuilder(store.root, effects={
        "update_intent": "software", "published_review": basis, "restart_notice": False, "settings_proof": proof,
        "fleet_manifests": {}, "fleet_sources": {}, "bot_paths": {},
        "host_policy_path": os.path.abspath(config.host_override_path())}).freeze("b" * 40)
    store.record = {"phase": "prepare", "target": rendered.revision, "request_id": "request", "finalized": False,
                    "before": basis["revision"], "publication_basis": basis, "update_intent": "software",
                    "source_receipt": "a" * 64}
    monkeypatch.setattr(git_update, "_source_receipt", lambda _, *, expected: "a" * 64)
    previous = {"fingerprint": "previous", "revision": basis["revision"], "units": [], "identities": None,
                "fleets": {}, "owned_outputs": [], "supervision": placement}
    candidate = dict(previous, revision=rendered.revision, fingerprint="candidate")
    adapter = SimpleNamespace(package=None, catalog=lambda: "catalog")
    monkeypatch.setattr(operation, "_schema", lambda *_: 14)
    monkeypatch.setattr(operation.platform, "system", lambda: "Linux")
    monkeypatch.setattr(operation, "_catalog", lambda *_: ("Linux", "", (), set(), {}))
    monkeypatch.setattr(operation, "read_current_config", lambda *_a, **_k: previous)
    monkeypatch.setattr(operation, "read_registry_identity_bindings", lambda *_a, **_k: None)
    monkeypatch.setattr(operation, "snapshot_from_plan", lambda *_a, **_k: candidate)
    monkeypatch.setattr(operation, "_check_connectors", lambda *_: None)
    monkeypatch.setattr(update_job, "observe_restart_notice", lambda *_: False)
    monkeypatch.setattr(git_update, "_held_switch_moved", lambda *_: drift == "switch")
    rows = [{"target": key, "manager": "Linux", "installed": [], "bot_binding": None}
            for key in ("b.service", "a.service")]
    if drift == "enrollment":
        rows[0]["switch"] = "off"

    def freeze(*_a, **_k):
        if drift == "sibling":
            _write(store.root / "local/new/fleet.yaml", "fleet: new")
        if drift == "publication":
            monkeypatch.setattr(operation, "read_current_config", lambda *_a, **_k: candidate)
        return rows

    def finalize(*, scope, config_fingerprint, check_review_inputs):
        check_review_inputs(final=True)
        return dict(store.record, scope=scope, config_fingerprint=config_fingerprint, finalized=True,
                    service_order=list(scope))

    monkeypatch.setattr(operation, "freeze_service_intent", freeze)
    store.finalize_prepare, store.prepare_dependencies = finalize, lambda **_: None
    if drift in {"order", "intent"}:
        result = operation.prepare_operation(store, rendered, adapter, Path(placement["directory"]), Path("/python"),
                                             "request")
        assert result["service_order"] == ["b.service", "a.service"]
        operation.verify_prepared_update(store, adapter)
        if drift == "order":
            rows.reverse()
        else:
            rows[0]["switch"] = "off"
        with pytest.raises(operation.ConfigInputChanged, match="native service intent"):
            operation.verify_prepared_update(store, adapter)
    else:
        reason = {"switch": "a switch changed", "sibling": "fleet declarations changed",
                  "publication": "selected publication changed",
                  "enrollment": "native enrollment"}[drift]
        with pytest.raises((UpdateError, operation.ConfigInputChanged), match=reason):
            operation.prepare_operation(store, rendered, adapter, Path(placement["directory"]), Path("/python"),
                                        "request")
        assert not store.record["finalized"] and "publication" not in store.record


def test_initialize_preserves_canonical_owner_preparation(initial_store):
    from claudlobby.plane.owner_access import OwnerAccess
    from claudlobby.plane.ids import ensure_host_uid
    store = initial_store
    host = ensure_host_uid(store.root / "state")
    OwnerAccess.initialize(store.root, before_first_fleet=True)
    owner = store.root / "state/plane/owner-access.db"
    before = owner.read_bytes()
    operation._fresh_root(store)
    assert owner.read_bytes() == before
    assert (store.root / "state/host-uid").read_text().strip() == host
    assert not operation.db_file(store.root).exists()


def test_initialize_database_recovers_interrupted_no_overwrite_publish(initial_store, monkeypatch):
    from claudlobby.plane import migrations
    store = initial_store
    monkeypatch.setattr(operation, "_git", lambda *_: SimpleNamespace(
        stdout=f"SQL_SCHEMA_VERSION = {operation.SQL_SCHEMA_VERSION}\n".encode()))
    calls, save = [], store.save
    real_migrate = migrations.migrate
    def migrate(conn):
        calls.append("migrate")
        return real_migrate(conn)
    monkeypatch.setattr(migrations, "migrate", migrate)
    def interrupt(record):
        if record.get("initialization", {}).get("database", {}).get("state") == "published":
            raise OSError("interrupted after link")
        save(record)
    store.save = interrupt
    with pytest.raises(OSError, match="after link"):
        operation._initialize_database(store)
    progress = store.load()["initialization"]["database"]
    assert progress["state"] == "ready"
    assert Path(progress["path"]).samefile(operation.db_file(store.root))
    store.save = save
    operation._initialize_database(store)
    assert calls == ["migrate"]
    assert store.load()["initialization"]["database"]["state"] == "published"
    assert not Path(progress["path"]).exists()
    conn = operation.connect_ro(operation.db_file(store.root))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == operation.SQL_SCHEMA_VERSION
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_initialize_database_does_not_adopt_foreign_final_file(initial_store, monkeypatch):
    store = initial_store
    monkeypatch.setattr(operation, "_git", lambda *_: SimpleNamespace(
        stdout=f"SQL_SCHEMA_VERSION = {operation.SQL_SCHEMA_VERSION}\n".encode()))
    save = store.save
    def interrupt(record):
        save(record)
        if record.get("initialization", {}).get("database", {}).get("state") == "ready":
            raise OSError("before link")
    store.save = interrupt
    with pytest.raises(OSError, match="before link"):
        operation._initialize_database(store)
    foreign = operation.db_file(store.root)
    foreign.parent.mkdir(mode=0o700)
    foreign.write_bytes(b"foreign database")
    foreign.chmod(0o600)
    store.save = save
    with pytest.raises(UpdateError, match="owned staged file"):
        operation._initialize_database(store)
    assert foreign.read_bytes() == b"foreign database"


def test_an_unfinished_registry_scan_is_sent_whole_again(initial_store, monkeypatch):
    """Even when the names read back: they alone don't prove that the scan finished."""
    from claudlobby.standalone import resources
    from claudlobby.plane.registry_emit import RegistryScanError
    store = initial_store
    store.record["initialization"] = {}
    rendered = SimpleNamespace()
    package, calls = object(), []
    monkeypatch.setattr(resources, "get_resources", lambda **_: package)
    failure = RegistryScanError("unknown scan", {"scan_id": "original", "recording": "unknown"})
    failing = [True, True]

    def scan(*_args, **_kwargs):
        assert store.load()["initialization"]["registry"] == {"state": "pending"}
        calls.append("scan")
        if failing:
            failing.pop()
            raise failure
        return ["rows"]
    monkeypatch.setattr(operation, "scan_registry", scan)
    monkeypatch.setattr(operation, "read_registry_identity_bindings",
                        lambda *_args, **_kwargs: pytest.fail("the names were taken as proof of a whole scan"))
    monkeypatch.setattr(operation, "identity_bindings_from_registry",
                        lambda _plan, rows, **_kwargs: {"existing": "canonical IDs"} if rows == ["rows"] else None)

    def snapshot(*_args, identities, **_kwargs):
        return {**store.record["candidate_config"], "identities": identities, "fingerprint": "bound"}
    monkeypatch.setattr(operation, "snapshot_from_plan", snapshot)
    for _ in range(2):  # Still failing: its own reason is raised again, and the next continue tries again.
        with pytest.raises(RegistryScanError) as raised:
            operation._initialize_identities(store, rendered)
        assert raised.value is failure
        assert store.load()["initialization"]["registry"] == {"state": "pending", "summary": failure.summary}
    operation._initialize_identities(store, rendered)
    assert store.load()["candidate_config"]["identities"] == {"existing": "canonical IDs"}
    assert store.load()["initialization"]["registry"]["state"] == "complete"
    operation._initialize_identities(store, rendered)
    assert calls == ["scan", "scan", "scan"]


def test_an_ended_first_registry_scan_is_finished_first(initial_store, monkeypatch, ended):
    """#3529: a run asked to end lets the scan finish, so the next one has nothing to send again."""
    from claudlobby.standalone import resources
    store, sent = initial_store, []
    store.record["initialization"] = {}
    monkeypatch.setattr(resources, "get_resources", lambda **_: object())

    def scan(*_args, **_kwargs):
        signal.raise_signal(signal.SIGTERM)
        sent.append(store.load()["initialization"]["registry"])
    monkeypatch.setattr(operation, "scan_registry", scan)
    with pytest.raises(ended):
        operation._initialize_identities(store, SimpleNamespace())
    assert sent == [{"state": "pending"}]


def test_initialize_quiet_has_no_current_snapshot_or_database(initial_store, monkeypatch):
    store = initial_store
    monkeypatch.setattr(operation, "_git", lambda *_: SimpleNamespace(
        stdout=f"SQL_SCHEMA_VERSION = {operation.SQL_SCHEMA_VERSION}\n".encode()))
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: pytest.fail("active read"))
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    assert operation.quiesce_operation(store, None)["consumers"] == {}
    assert operation.assert_operation_quiet(store, None)["previous_config"] is None
    assert not operation.db_file(store.root).exists()


def test_initialize_publication_finishes_files_schema_ids_before_current_commit(initial_store, monkeypatch):
    store, events = initial_store, []
    store.record.update(phase="environment", maintenance=True, git_complete=True,
                        dependencies={"environment_complete": True}, host_interpreter="/python")
    monkeypatch.setattr(operation, "_head", lambda *_: "target")
    monkeypatch.setattr(operation, "_schema", lambda *_args, **_kwargs: operation.SQL_SCHEMA_VERSION)
    monkeypatch.setattr(operation, "read_rendered", lambda *_: "render")
    monkeypatch.setattr(operation, "apply_publication", lambda *_: events.append("files"))
    monkeypatch.setattr(operation, "_initialize_database", lambda *_: events.append("schema"))
    from claudlobby.plane import owner_source
    monkeypatch.setattr(owner_source, "complete_first_fleet_source", lambda *_: events.append("owner"))
    def identities(store, rendered):
        assert store.load()["maintenance"] is True and events == ["files", "schema", "owner"]
        events.append("identities")
        data = store.load()
        data["candidate_config"]["identities"] = {"actual": "registry IDs"}
        store.save(data)
    monkeypatch.setattr(operation, "_initialize_identities", identities)
    monkeypatch.setattr(operation, "install_launcher", lambda *_args, **_kwargs: events.append("launcher"))
    monkeypatch.setattr(operation, "install_updater", lambda *_args, **_kwargs: events.append("updater"))
    def commit(snapshot, *, installation, expected_previous, before_replace):
        assert before_replace is None
        assert expected_previous is None and snapshot["identities"] == {"actual": "registry IDs"}
        assert store.load()["maintenance"] is True
        events.append("config")
    monkeypatch.setattr(operation, "publish_current_config", commit)
    result = operation.publish_operation(store)
    assert events == ["files", "schema", "owner", "identities", "launcher", "updater", "config"]
    assert result["phase"] == "restore" and result["config_committed"] and not result["maintenance"]


def test_initialize_added_bot_restore_intent_does_not_request_absent_session_checkpoint(initial_store, monkeypatch):
    store = initial_store
    added = record()["consumers"]["bot"]
    added["intent"].update(kind="added", destination="/units/bot")
    store.record["consumers"] = {"bot": added}
    monkeypatch.setattr(operation, "_git", lambda *_: SimpleNamespace(
        stdout=f"SQL_SCHEMA_VERSION = {operation.SQL_SCHEMA_VERSION}\n".encode()))
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    monkeypatch.setattr(bot_operations, "save_planned_checkpoint", lambda *_args, **_kwargs:
                        pytest.fail("added bot has no previous session"))
    monkeypatch.setattr(bot_operations, "verify_checkpoint_after_stop", lambda *_args, **_kwargs:
                        pytest.fail("added bot has no previous checkpoint"))
    def quiet(store, key, adapter):
        data = store.load()
        data["consumers"][key]["stop"] = "done"
        store.save(data)
    monkeypatch.setattr(operation, "quiesce_consumer", quiet)
    observed = []
    monkeypatch.setattr(operation, "observe_quiet", lambda store, key, adapter: observed.append(key))
    operation.quiesce_operation(store, None)
    result = operation.assert_operation_quiet(store, None)
    assert observed == ["bot"]
    assert result["consumers"]["bot"]["stop"] == "done"
    assert "checkpoint" not in result["consumers"]["bot"]


def test_owned_initialized_database_completes_existing_first_owner_before_registry(initial_store, monkeypatch):
    from claudlobby.plane import owner_source
    from claudlobby.plane.ids import ensure_host_uid, read_host_uid
    from claudlobby.plane.owner_access import OwnerAccess
    store = initial_store
    host = ensure_host_uid(store.root / 'state')
    access = OwnerAccess.initialize(store.root, before_first_fleet=True)
    monkeypatch.setattr(operation, '_git', lambda *_: SimpleNamespace(
        stdout=f'SQL_SCHEMA_VERSION = {operation.SQL_SCHEMA_VERSION}\n'.encode()))
    operation._initialize_database(store)
    before = operation._initial_database(store, store.load())
    owner_source.complete_first_fleet_source(store.root)
    assert operation._initial_database(store, store.load()) == before
    assert owner_source.inspect_source(store.root) == host
    assert read_host_uid(store.root / 'state') == host and not access.first_fleet_pending()
    assert store.load()['candidate_config']['identities'] is None
    assert not (store.root / 'state/config.json').exists()


def test_publication_resumes_after_first_owner_retirement_without_rebinding(initial_store, monkeypatch):
    from claudlobby.plane import owner_source
    from claudlobby.plane.ids import ensure_host_uid
    from claudlobby.plane.owner_access import OwnerAccess, AccessUnavailable
    store = initial_store
    host = ensure_host_uid(store.root / 'state')
    access = OwnerAccess.initialize(store.root, before_first_fleet=True)
    store.record.update(phase='environment', maintenance=True, git_complete=True,
                        dependencies={'environment_complete': True}, host_interpreter='/python')
    monkeypatch.setattr(operation, '_git', lambda *_: SimpleNamespace(
        stdout=f'SQL_SCHEMA_VERSION = {operation.SQL_SCHEMA_VERSION}\n'.encode()))
    monkeypatch.setattr(operation, '_head', lambda *_: 'target')
    monkeypatch.setattr(operation, 'read_rendered', lambda *_: 'render')
    monkeypatch.setattr(operation, 'apply_publication', lambda *_: None)
    monkeypatch.setattr(operation, 'install_launcher', lambda *_a, **_k: None)
    monkeypatch.setattr(operation, 'install_updater', lambda *_a, **_k: None)
    def identities(store, rendered):
        assert not access.first_fleet_pending() and owner_source.inspect_source(store.root) == host
        data = store.load()
        data['candidate_config']['identities'] = {'existing': 'ids'}
        store.save(data)
    monkeypatch.setattr(operation, '_initialize_identities', identities)
    def interrupted(*_a, **_k):
        raise OSError('interrupted before config commit')
    monkeypatch.setattr(operation, 'publish_current_config', interrupted)
    with pytest.raises(OSError, match='before config commit'):
        operation.publish_operation(store)
    assert store.load()['phase'] == 'commit' and not access.first_fleet_pending()
    assert not (store.root / 'state/config.json').exists()
    # The default fresh preparation validation stays strict.
    with pytest.raises(AccessUnavailable):
        access.validate_storage()
    monkeypatch.setattr(owner_source, 'bind_source', lambda *_: pytest.fail('must inspect retired binding'))
    commits = []
    monkeypatch.setattr(operation, 'publish_current_config', lambda snapshot, **_: commits.append(snapshot))
    result = operation.publish_operation(store)
    assert result['phase'] == 'restore' and result['config_committed']
    assert len(commits) == 1 and owner_source.inspect_source(store.root) == host


@pytest.mark.parametrize('defect', ['unbound', 'foreign'])
def test_committing_owned_database_refuses_retired_changed_source(initial_store, monkeypatch, defect):
    import sqlite3
    from claudlobby.plane import owner_source
    from claudlobby.plane.ids import ensure_host_uid
    from claudlobby.plane.owner_access import OwnerAccess
    store = initial_store
    ensure_host_uid(store.root / 'state')
    OwnerAccess.initialize(store.root, before_first_fleet=True)
    monkeypatch.setattr(operation, '_git', lambda *_: SimpleNamespace(
        stdout=f'SQL_SCHEMA_VERSION = {operation.SQL_SCHEMA_VERSION}\n'.encode()))
    operation._initialize_database(store)
    owner_source.complete_first_fleet_source(store.root)
    store.record['phase'] = 'commit'
    with sqlite3.connect(operation.db_file(store.root)) as conn:
        if defect == 'unbound':
            conn.execute('DROP TABLE owner_source_binding')
        else:
            conn.execute('UPDATE owner_source_binding SET host_uid=?', ('host_' + 'f' * 32,))
    monkeypatch.setattr(owner_source, 'bind_source', lambda *_: pytest.fail('must not re-attest'))
    with pytest.raises((owner_source.SourceNeedsBinding, owner_source.SourceDenied)):
        operation._fresh_root(store, store.load(), committed=True)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("changed", [False, True])
def test_conversion_last_check_reuses_original_evidence_and_native_scope(monkeypatch, changed, legacy):
    from claudlobby.update_services import consumer_scope
    data = record()
    original = [{"target": "original.timer", "saved_native": "enabled loaded inactive",
                 "manager": "Linux", "installed": [{"path": "/units/original.timer"}]}]
    frozen = original if legacy else [{**original[0], "parking_request": data["request_id"]}]
    data["scope"] = consumer_scope(frozen)
    data["native_install_directory"] = "/units"
    store = Store(data)
    baseline = object()
    calls = []
    monkeypatch.setattr(operation, "conversion_baseline", lambda s, package: calls.append("baseline") or baseline)
    rendered = SimpleNamespace(check_inputs=lambda: calls.append("inputs"))
    monkeypatch.setattr(operation, "read_rendered", lambda *_: rendered)
    def freeze(current, adapter, directory, **kwargs):
        assert current is None and directory == Path("/units")
        assert kwargs == {"candidate_snapshot": data["candidate_config"], "rendered": rendered, "baseline": baseline}
        calls.append("native")
        return [{**original[0], "saved_native": "disabled loaded inactive"}] if changed else original
    monkeypatch.setattr(operation, "freeze_service_intent", freeze)
    if changed:
        with pytest.raises(UpdateError, match="native intent changed"):
            operation.check_conversion_before_retirement(store, SimpleNamespace(package=object()))
    else:
        operation.check_conversion_before_retirement(store, SimpleNamespace(package=object()))
    assert calls == ["baseline", "inputs", "native"]
    assert store.history == []  # Inspection cannot replace the original operation.


@pytest.mark.parametrize("change", [None, "argument", "ignore_errors", "extra"])
def test_scheduled_linux_command_survives_a_tick_between_approval_and_stop(change):
    prefix = "{ path=/bin/job ; argv[]=/bin/job pulse ; ignore_errors=no"
    before = prefix + " ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }"
    after = prefix + " ; start_time=[Mon 09:00 UTC] ; stop_time=[Mon 09:01 UTC] ; pid=23 ; code=exited ; status=0 }"
    if change == "argument":
        after = after.replace("pulse", "other")
    elif change == "ignore_errors":
        after = after.replace("errors=no", "errors=yes")
    elif change == "extra":
        after += " " + before
    original = {"target": "pulse.service", "manager": "Linux", "scheduled": True,
                "saved_native": "static loaded inactive", "restore_native": "static loaded inactive",
                "properties": [["ExecStart", before]]}
    frozen = dict(request_id="same", scope=operation.consumer_scope([original]), update_intent="software",
                  consumers={"pulse.service": {"intent": original}}, service_order=["pulse.service"])
    rows = [dict(original, properties=(("ExecStart", after),))]
    if change:
        with pytest.raises(operation.ConfigInputChanged, match="changed"):
            operation._verify_native_scope(frozen, rows, "changed")
    else:
        operation._verify_native_scope(frozen, rows, "changed")
    assert rows[0]["properties"][0][1] == after


@pytest.mark.parametrize("state", ["enabled loaded inactive", "disabled loaded inactive"])
def test_conversion_last_check_allows_scheduled_finish_but_preserves_enrollment(monkeypatch, state):
    from claudlobby.update_services import consumer_scope
    original = {"target": "job.service", "scheduled": True, "saved_native": "enabled loaded active",
                "restore_native": "enabled loaded inactive", "properties": [["UnitFileState", "enabled"],
                ["LoadState", "loaded"], ["ActiveState", "active"]]}
    data = record()
    data.update(scope=consumer_scope([original]), consumers={"job.service": {"intent": original}},
                native_install_directory="/units")
    store = Store(data)
    observed = deepcopy(original)
    observed["saved_native"] = state
    observed["properties"][-1][1] = "inactive"
    if state.startswith("disabled"):
        observed["properties"][0][1] = "disabled"
    monkeypatch.setattr(operation, "conversion_baseline", lambda *_: object())
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    monkeypatch.setattr(operation, "freeze_service_intent", lambda *args, **kwargs: [observed])
    if state.startswith("disabled"):
        with pytest.raises(UpdateError, match="native intent changed"):
            operation.check_conversion_before_retirement(store, SimpleNamespace(package=object()))
    else:
        operation.check_conversion_before_retirement(store, SimpleNamespace(package=object()))
    assert store.history == []
    assert store.load()["consumers"]["job.service"]["intent"] == original


@pytest.mark.parametrize("owner", [None, "on", "off"])
def test_a_computer_starts_with_no_team(tmp_path, monkeypatch, owner):
    """Phase 1's proof: the first activation, without a team, dispatched by a run that holds a lease.

    The run that asks for the start holds the runtime reader lease, as every guide
    run does. The updater drains it before its cutover: nothing is committed
    while that run lives, and the start finishes once it has exited.
    """
    import sqlite3
    from claudlobby import git_update as updater
    from claudlobby.active_config import read_current_config
    from claudlobby.git_update import read_update
    from claudlobby.standalone.installation import _runtime_lock
    from claudlobby.plane.owner_source import inspect_source
    from claudlobby.standalone.update_job import RESTART_NOTICE, update_job_label
    from tests.no_team_start import Case, default_on_jobs, job_name
    case = Case(tmp_path, monkeypatch, owner=owner)
    lease = _runtime_lock(case.installation)  # the guide's reader lease
    dispatched = updater.apply_or_continue(case.installation, target=case.target, initialization=case.scope)
    assert dispatched["job"] == {"dispatch": "started"}
    assert case.dispatches == [dispatched["update"]["request_id"]]
    assert dispatched["update"]["phase"] == "quiesce" and dispatched["update"]["initialization_scope"] == case.scope
    assert not operation.db_file(case.root).exists() and not (case.root / "state/config.json").exists()
    seen = []

    def guide_exits():
        record = read_update(case.installation)
        seen.append((record["phase"], record.get("runtime_waits", []), "quiesce" in case.trace,
                     operation.db_file(case.root).exists(), (case.root / "state/config.json").exists()))
        os.close(lease)
    result = case.run_job(at={3: guide_exits})
    # While the run that dispatched it lived, the updater polled at its drain and changed
    # nothing: at the third poll no gate had been taken and nothing was quiesced or written.
    assert seen == [("quiesce", [], False, False, False)]
    assert result["phase"] == "done" and result["health_errors"] == {}
    # It took the drain only after the lease closed at that poll, and the cutover found
    # the lock free. Counted in polls, not seconds: a fast runner records a 0.0 s wait.
    drain, cutover = result["runtime_waits"]
    assert drain["gate"] == "drain" and drain["outcome"] == "taken" and case.polls == 3
    assert cutover["gate"] == "cutover" and cutover["outcome"] == "taken"
    assert case.installation.preflight() == case.target
    # A bound plane.db that holds no team.
    assert inspect_source(case.root) == case.host_uid and not case.access.first_fleet_pending()
    connection = sqlite3.connect(operation.db_file(case.root))
    try:
        assert connection.execute("SELECT count(*) FROM identity_registry WHERE kind != 'host'").fetchone() == (0,)
    finally:
        connection.close()
    # A committed configuration that lists no team, and no identities.
    config = read_current_config(case.root, installation=case.installation, revision=case.target)
    assert config["fleets"] == {} and config["identities"] is None
    # Exactly the default-on jobs, and the lasting service only where the settings switch it on.
    expected = default_on_jobs() | ({"plane-owner"} if owner == "on" else set())
    assert {job_name(key) for key in result["consumers"]} == expected
    assert all(item["restore"] == "done" for item in result["consumers"].values())
    # The notice of a restart is no consumer: the end of the start puts it in beside them.
    notice = update_job_label(case.installation, RESTART_NOTICE) + ".service"
    assert {path.name for path in case.directory.iterdir() if path.is_file()} == {*result["consumers"], notice}


OWNER, RECORDER = "claudlobby-plane-owner.service", "claudlobby-plane-daemon.service"


class _Clock:
    """The time of the look alone, which costs no test any."""

    def __init__(self, monkeypatch):
        self.now, self.at = 0, {}
        monkeypatch.setattr(operation, "time", self)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.at.pop(self.now, lambda: None)()


def _first_start(tmp_path, monkeypatch, *, named=True, state=None, **answers):
    """A computer whose owner service reads as *state* once every service was started."""
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch, owner="on")
    if not named:
        case.settings.write_text("".join(line for line in case.settings.read_text().splitlines(True) if "origin: https://host" not in line))
    vars(case).update(answers)
    call = case.native.call

    def crashes(name, *args, **kwargs):
        result = call(name, *args, **kwargs)
        if state and name == "svc_activation_start" and args[1].endswith(".timer"):
            case.native.states[OWNER] = f"enabled loaded {state}"
        return result
    monkeypatch.setattr(case.native, "call", crashes)
    return case, _Clock(monkeypatch)


def _try_again(case):
    from claudlobby import git_update as updater
    updater.apply_or_continue(case.installation)
    return case.run_job()


SILENT_RECORDER, SILENT_OWNER = {"recorder_answers": False}, {"owner_answers": False}


@pytest.mark.parametrize("silent, named, state, down, seconds", [
    ({}, True, "active", set(), 0),
    (SILENT_RECORDER, True, "active", {RECORDER}, 15),
    (SILENT_OWNER, True, "activating", {OWNER}, 15),
    # With its address in the settings it has nothing to wait for.
    (SILENT_OWNER, True, "active", {OWNER}, 15),
    # Without one it runs all the time and only waits for this computer's name on Tailscale.
    (SILENT_OWNER, False, "active", set(), 15),
    (SILENT_OWNER, False, "activating", {OWNER}, 15),
    (SILENT_OWNER, False, "failed", {OWNER}, 15),
    ({**SILENT_RECORDER, **SILENT_OWNER}, True, "activating", {RECORDER, OWNER}, 15),
])
def test_a_first_start_asks_its_own_services_once_more(tmp_path, monkeypatch, silent, named, state, down, seconds):
    case, clock = _first_start(tmp_path, monkeypatch, named=named, state=state, **silent)
    result = case.start()
    assert result["phase"] == "done" and set(result["health_errors"]) == down and clock.now == seconds
    assert all(item["restore"] == "done" for item in result["consumers"].values())
    if not down:
        return
    # "Try again" asks both again, and starts nothing.
    started = [args for name, args in case.native.calls if name == "svc_activation_start"]
    assert set(_try_again(case)["health_errors"]) == down
    vars(case).update(recorder_answers=True, owner_answers=True)
    well = _try_again(case)
    assert well["phase"] == "done" and well["health_errors"] == {}
    assert [args for name, args in case.native.calls if name == "svc_activation_start"] == started


def test_a_service_that_answers_late_answers(tmp_path, monkeypatch):
    case, clock = _first_start(tmp_path, monkeypatch, **SILENT_RECORDER, **SILENT_OWNER)
    clock.at = {3: lambda: vars(case).update(owner_answers=True), 9: lambda: vars(case).update(recorder_answers=True)}
    assert case.start()["health_errors"] == {} and clock.now == 9


@pytest.mark.parametrize("first, then, last, down", [
    ("activating", "active", "active", set()),     # one end before it began to wait
    ("active", "activating", "active", {OWNER}),   # it ran, stopped and was started again
    ("active", "active", "activating", {OWNER}),
])
def test_a_service_that_keeps_stopping_is_told_from_one_that_waits(tmp_path, monkeypatch, first, then, last, down):
    case, clock = _first_start(tmp_path, monkeypatch, named=False, state=first, **SILENT_OWNER)

    def reads(state):
        return lambda: case.native.states.update({OWNER: f"enabled loaded {state}"})
    clock.at = {5: reads(then), 10: reads(last)}
    assert set(case.start()["health_errors"]) == down


@pytest.mark.parametrize("change, asked", [
    ({}, True), ({"enroll": False}, False), ({"enabled": False}, False), ({"kind": "installed"}, False),
    ({"phase": "health"}, False), ({"manager": "Darwin"}, False), ({"initialization_scope": None}, False),
    ({"initialization_scope": {"manifests": ["local/a-team/fleet.yaml"]}}, False),
])
def test_only_a_service_that_a_first_start_without_a_team_started_is_asked(change, asked):
    row = {"kind": "added", "enroll": True, "enabled": True, "phase": "ingest", "bot_binding": None, "scheduled": False,
           "manager": "Linux"}
    record = {"initialization_scope": {"manifests": []}, **change}
    assert operation._is_asked(record, {**row, **{key: change[key] for key in change if key in row}}) is asked


@pytest.mark.parametrize("other", [None, OWNER, "another"])
def test_a_try_again_that_is_cut_off_never_reads_as_finished(tmp_path, monkeypatch, other):
    """Also when the only error was that of a unit which this try brought back."""
    from claudlobby.git_update import UpdateStore, read_update
    case, _ = _first_start(tmp_path, monkeypatch, **SILENT_RECORDER)
    assert set(case.start()["health_errors"]) == {RECORDER}
    if other:
        with UpdateStore(case.installation) as store:
            record = store.load()
            key = OWNER if other == OWNER else next(key for key in record["consumers"] if "plane-view" in key)
            record["consumers"][RECORDER].pop("restore_error")
            record["consumers"][key].update(restore="pending", restore_error="it did not start")
            record["health_errors"] = {key: "it did not start"}
            store.save(record)
    case.recorder_answers = True
    with monkeypatch.context() as patch:
        def cut(*_args):
            assert read_update(case.installation)["health_errors"]
            raise InterruptedError("cut off before the look")
        patch.setattr(operation, "_ask_first_services", cut)
        with pytest.raises(InterruptedError):
            _try_again(case)
    assert {RECORDER, OWNER} <= set(read_update(case.installation)["health_errors"])
    assert _try_again(case)["health_errors"] == {}


def test_an_owner_service_whose_settings_cannot_be_read_is_named(tmp_path, monkeypatch):
    from claudlobby.plane import owner_service

    def drifted(*_args):
        raise ValueError("a generated file was edited")
    case, clock = _first_start(tmp_path, monkeypatch)
    monkeypatch.setattr(owner_service, "enrolled", drifted)
    assert case.start()["health_errors"] == {
        OWNER: "it was started, but its settings can't be read: a generated file was edited"} and clock.now == 0


@pytest.mark.parametrize("step", ["_ask_first_services", "_record_changed_teams"])
def test_a_first_start_that_is_cut_off_before_its_end_asks_again(tmp_path, monkeypatch, step):
    from claudlobby.git_update import read_update
    case, _ = _first_start(tmp_path, monkeypatch, **SILENT_RECORDER)
    with monkeypatch.context() as patch:
        def cut(*_args):
            if step == "_ask_first_services":  # nothing is wrong so far, so nothing says so
                assert not any("restore_error" in item for item in read_update(case.installation)["consumers"].values())
            raise InterruptedError("cut off")
        patch.setattr(operation, step, cut)
        with pytest.raises(InterruptedError):
            case.start()
    assert read_update(case.installation)["phase"] == "restore"
    assert set(case.run_job()["health_errors"]) == {RECORDER}


@pytest.mark.parametrize("owner", [None, "off"])
def test_a_first_start_asks_no_owner_service_that_is_off(tmp_path, monkeypatch, owner):
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch, owner=owner)
    case.owner_answers = False
    assert case.start()["health_errors"] == {}


def test_an_ordinary_update_asks_no_service_again(tmp_path, monkeypatch):
    case, _ = _first_start(tmp_path, monkeypatch)
    assert case.start()["health_errors"] == {}
    vars(case).update(**SILENT_RECORDER, **SILENT_OWNER)
    assert case.update(case.add_target())["health_errors"] == {}


@pytest.mark.parametrize("origin", [None, "https://computer.example.ts.net"])
def test_an_owner_service_answers_on_its_own_socket(monkeypatch, origin):
    import socket
    import tempfile
    from claudlobby.commands import host_owner_setup
    asked = []
    monkeypatch.setattr(host_owner_setup, "_ready", lambda *args: asked.append(args) or True)
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:  # a socket's path has to be short
        path, settings = Path(folder) / "owner.sock", {"origin": origin} if origin else {}
        if origin:
            assert operation._owner_answers((settings, path)) and asked == [(path, origin)]
            return
        assert not operation._owner_answers((settings, path))
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(path))
            assert not operation._owner_answers((settings, path))
            listener.listen()
            assert operation._owner_answers((settings, path)) and asked == []


def test_an_ordinary_update_of_a_computer_started_with_no_team_reaches_done(tmp_path, monkeypatch):
    """The ground phase 2 stands on: a started computer with no team is updated from one revision to the next."""
    from claudlobby.active_config import read_current_config
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch)
    started = case.start()
    assert started["phase"] == "done" and started["health_errors"] == {}
    first = read_current_config(case.root, installation=case.installation, revision=case.target)
    later = case.add_target()
    calls = len(case.native.calls)
    seen = []
    real = operation.prepare_operation

    def prepare(store, rendered, *args, **kwargs):
        seen.append((rendered.fleets, kwargs["initialize"]))
        return real(store, rendered, *args, **kwargs)
    monkeypatch.setattr(operation, "prepare_operation", prepare)
    updated = case.update(later)
    assert updated["phase"] == "done" and updated["health_errors"] == {}
    assert updated["previous_config"] == first["fingerprint"] and not updated.get("initialize")
    assert seen == [((), False)]
    assert case.installation.preflight() == later
    second = read_current_config(case.root, installation=case.installation, revision=later)
    # A start and the ordinary update after it hold the same identities: None.
    assert first["identities"] is None and second["identities"] is None
    assert second["fleets"] == {} and second["units"] == first["units"]
    assert set(updated["consumers"]) == set(started["consumers"])
    assert all(item["restore"] == "done" for item in updated["consumers"].values())
    # Every unit the start installed was stopped for the cutover and brought back as it was.
    paused = {args[1] for name, args in case.native.calls[calls:] if name == "svc_activation_pause"}
    resumed = {args[1] for name, args in case.native.calls[calls:] if name == "svc_activation_resume"}
    assert paused == resumed == {key for key in updated["consumers"] if "@." not in key}
    assert all(case.native.states[key] == updated["consumers"][key]["intent"]["restore_native"] for key in resumed)
    assert operation.db_file(case.root).exists()


def test_a_bot_lost_after_render_is_frozen_stopped_and_the_legacy_update_dispatches(tmp_path, monkeypatch):
    """Negative control for #3448. Stable render inputs alone cannot preserve a running session."""
    from claudlobby import git_update as updater
    from claudlobby.config_plan import read_rendered
    from tests.test_update_addition import _computer, _boots_again
    case = _computer(tmp_path, monkeypatch)
    _boots_again(case)
    later = case.add_target()
    bot = "com.claudlobby.web-app.engineer.service"
    case.dispatches.clear()
    case.trace.clear()
    observations = []
    call = case.native.call

    def observe(name, *args, **kwargs):
        result = call(name, *args, **kwargs)
        if name == "session_state" and args[-1] == bot:
            observations.append(result.stdout)
        return result

    monkeypatch.setattr(case.native, "call", observe)
    current = operation.read_current_config(case.root, installation=case.installation)
    initial = operation.freeze_service_intent(current, case.native, case.directory)
    assert next(row for row in initial if row["target"] == bot)["disposition"] == "running"
    renders = []

    def stage(store, name, **kwargs):
        result = case.stage(store, name, **kwargs)
        if name == "render":
            renders.append(result["candidate_render"])
            case.native.states[bot] = "enabled loaded inactive"
        return result

    monkeypatch.setattr(updater, "_application_stage", stage)
    record = updater.apply_or_continue(case.installation, target=later)["update"]
    assert case.trace == ["authorize", "retire-render", "render", "connectors", "prepare"]
    assert observations == ["ready", "absent"]
    assert renders == [record["config_fingerprint"]]
    read_rendered(case.root, renders[0]).check_inputs()
    assert record["finalized"] and record["phase"] == "quiesce" and not record["maintenance"]
    assert record["consumers"][bot]["intent"]["disposition"] == "stopped"
    assert record["scope"] == _scope(record["consumers"])
    intent = record["consumers"][bot]["intent"]
    running = operation.consumer_scope([dict(intent, disposition="running")])
    assert record["scope"][bot] != running[bot]
    assert case.dispatches == [record["request_id"]] and case.installation.preflight() == case.target


@pytest.mark.parametrize("finished", [False, True], ids=["unchanged", "oneshot-finished"])
def test_retry_after_finalization_before_consumer_save_keeps_the_frozen_scope(tmp_path, monkeypatch, finished):
    """This in-process check freezes intent. A failed child can also record a stage error. One whose consent
    no longer fits what is there is refused, and closed: it never takes the new state as consented."""
    from claudlobby import git_update as updater
    from tests.no_team_start import Case
    from tests.test_git_update import _saves
    case = Case(tmp_path, monkeypatch)
    started = case.start()
    later = case.add_target()
    service = next(key for key, row in started["consumers"].items()
                   if key.endswith(".service") and row["intent"]["scheduled"] and (case.directory / key).is_file())
    case.native.states[service] = "static loaded active"
    case.dispatches.clear()
    observed, scope = [], operation.consumer_scope

    def capture(rows):
        observed.append(next(row for row in rows if row["target"] == service))
        return scope(rows)

    monkeypatch.setattr(operation, "consumer_scope", capture)
    finalize = updater.UpdateStore.finalize_prepare

    def cut(store, **kwargs):
        finalize(store, **kwargs)
        raise InterruptedError("after finalization")

    with monkeypatch.context() as patch:
        patch.setattr(updater.UpdateStore, "finalize_prepare", cut)
        with pytest.raises(InterruptedError, match="after finalization"):
            updater.apply_or_continue(case.installation, target=later)
    frozen = updater.read_update(case.installation)
    assert frozen["phase"] == "prepare" and frozen["finalized"] and "consumers" not in frozen
    assert frozen["target"] == later and frozen["scope"][service] == scope(observed)[service]
    assert "job_dispatch" not in frozen and not case.dispatches
    case.trace.clear()
    saves = _saves(monkeypatch)
    if finished:
        case.native.states[service] = "static loaded inactive"
        with pytest.raises(UpdateError, match="current frozen update consent differs.* the update was closed"):
            updater.apply_or_continue(case.installation)
        assert updater.read_update(case.installation)["request_id"] == started["request_id"] and not case.dispatches
        assert saves and all(row["scope"] == frozen["scope"] and "consumers" not in row for row in saves
                             if row["request_id"] == frozen["request_id"])
    else:
        retried = updater.apply_or_continue(case.installation)["update"]
        assert retried["phase"] == "quiesce" and retried["scope"] == frozen["scope"]
        assert retried["request_id"] == frozen["request_id"] and case.dispatches == [frozen["request_id"]]
        assert retried["consumers"][service]["intent"] == observed[-1]
    assert case.trace == ["authorize", "prepare", *["retire-render"] * finished]
    first, second = observed
    assert first["scheduled"] and first["saved_native"] == "static loaded active"
    assert first["restore_native"] == second["restore_native"] == "static loaded inactive"
    assert (scope([first]) != scope([second])) is finished
    assert case.installation.preflight() == case.target


def test_a_computer_started_with_no_team_is_admitted_and_checked_like_any_other(tmp_path, monkeypatch):
    """Runtime admission and the operator check each read the empty configuration.

    Update authorization (`update_entry.main`'s authorize stage) is not run here: it
    checks its own process's source and interpreter. This checks what it reads after
    the operator check: the committed configuration's native placement.
    """
    from claudlobby import context, supervision_inventory
    from claudlobby.commands.operator_context import require_operator_context
    from claudlobby.command_result import CommandFailure
    from claudlobby.runtime_admission import RuntimeIdentity, mutation_admission
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch)
    case.start()
    package = case.package(case.target)
    identity = RuntimeIdentity(case.installation.cli, case.installation.native, "", case.installation, case.target)
    monkeypatch.setattr(RuntimeIdentity, "current", classmethod(lambda cls: identity))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(case.installation.directory))
    with mutation_admission(case.root, identity=identity) as current:
        assert current.snapshot["fleets"] == {} and current.revision == case.target
    # The operator check finds the started computer's own units and asks each about its caller.
    monkeypatch.setattr(context, "resolve_paths", lambda root=None, **_: SimpleNamespace(package=package))
    installed = sorted(path for path in case.directory.iterdir() if path.is_file())
    monkeypatch.setattr(supervision_inventory, "collect_enrollment", lambda *_args, **_kwargs: SimpleNamespace(
        require_complete=lambda: SimpleNamespace(units=tuple(
            SimpleNamespace(target=path.name, installed=(SimpleNamespace(path=path),)) for path in installed))))
    before = len(case.native.calls)
    require_operator_context(case.root)
    asked = [args[1] for name, args in case.native.calls[before:] if name == "svc_activation_assert_external"]
    assert asked == [path.name for path in installed if "@." not in path.name] and asked
    monkeypatch.setenv("BOT_ID", "worker")
    with pytest.raises(CommandFailure, match="operator shell"):
        require_operator_context(case.root)
    monkeypatch.delenv("BOT_ID")
    # The native placement update authorization reads after that operator check.
    from claudlobby.active_config import read_current_config
    snapshot = read_current_config(case.root, installation=case.installation, revision=package.source_revision)
    assert snapshot["supervision"] == {"manager": "Linux", "domain": "", "directory": str(case.directory)}


import subprocess  # noqa: E402
import sys  # noqa: E402


# Phase 2, step 7: the proofs for the update actions of the preparation script.
#
# The computer is tests/no_team_start.py's, laid out where the preparation script
# lays one out (`Case(home=...)`), with a receipt at the revision it was started at
# and the source that receipt recorded holding a later commit. Every `host update`
# command runs with the update actions' own environment, built by the script's own
# `update_environment`, through the launcher's update route into the updater's
# `main`. The stand-ins are the fixture's: the native layer, the operator gate and
# the updater's job, whose stages run in this process.

#: The maintenance phases the updater enters. `migrate` is in its list of phases
#: but no stage sets it (publication goes from `publish` to `commit`), so the
#: fourth phase a job can stop in with maintenance on is `commit`.
MAINTENANCE = ("git", "environment", "publish", "commit")


def _script():
    from tests.test_host_install import payload
    return payload()


def _recorded_source(case, tmp_path, *, at=None):
    """The preparation's receipt at `at` (the installed revision), its source holding a later commit."""
    import json as _json
    from claudlobby import git_update as updater
    from tests.no_team_start import LOCK
    from tests.test_package_resources import _run
    at = at or updater._head(case.installation)
    remote = tmp_path / "recorded-source"
    _run(["git", "clone", "--quiet", "--no-hardlinks", case.installation.source, remote], tmp_path)
    _run(["git", "-C", remote, "config", "maintenance.auto", "false"], tmp_path)
    _run(["git", "-C", remote, "checkout", "--quiet", "-B", "later", case.target], tmp_path)
    (remote / "templates/candidate.txt").write_text("later bytes\n")
    _run(["git", "-C", remote, "add", "."], tmp_path)
    _run(["git", "-C", remote, "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
          "commit", "--quiet", "-m", "Later source"], tmp_path)
    later = _run(["git", "-C", remote, "rev-parse", "HEAD"], tmp_path).strip()
    python = Path(sys.executable).resolve()
    receipt = {"schema": 1, "purpose": "installation-preparation-only",
               "installation": str(case.installation.directory), "data_root": str(case.root),
               "remote": str(remote), "ref": at, "interpreter": str(python),
               "interpreter_sha256": updater._digest(python.read_bytes()), "revision": at,
               "lock_sha256": updater._digest(LOCK), "environment_owned": True, "complete": True}
    path = case.installation.directory / "preparation.json"
    path.write_text(_json.dumps(receipt, sort_keys=True))
    path.chmod(0o600)
    return later, path.read_bytes()


def _as_the_script_runs(case, monkeypatch, *argv, without=(), launched=False):
    """`host update <argv>` in the update actions' environment, through the launcher's update route.

    `launched`: the environment the stable launcher hands the updater, built from that one.
    """
    import contextlib
    import io
    import json as _json
    from claudlobby import git_update as updater
    from claudlobby.standalone import installation as launcher
    environment = _script().update_environment(case.home)
    for key in without:
        environment.pop(key)
    if launched:
        environment = launcher._launch_environment(case.installation, environment)
    arguments = ["--root", str(case.root), "host", "update", *argv]
    output = io.StringIO()
    with monkeypatch.context() as patch:
        for key in list(os.environ):
            patch.delenv(key)
        for key, value in environment.items():
            patch.setenv(key, value)
        assert launcher._update_route(arguments)
        assert launcher._bound_arguments(case.installation, arguments) == arguments
        patch.setattr(updater, "__file__", str(case.installation.bin / "claudlobby-update"))
        with contextlib.redirect_stdout(output):
            code = updater.main(arguments)
    return code, _json.loads(output.getvalue())


def _launcher(case, *argv):
    """An ordinary command through the real stable launcher, in the update actions' environment."""
    return subprocess.run([sys.executable, "-I", "-S", "-B", str(case.installation.cli), "--root", str(case.root),
                           *argv], env=_script().update_environment(case.home), capture_output=True, text=True,
                          timeout=120)


def _fail_once(monkeypatch, phase):
    """The updater's job stops once in `phase`, with maintenance on."""
    from claudlobby.git_update import UpdateStore
    owner, name = {"git": (UpdateStore, "cutover_git"), "environment": (UpdateStore, "cutover_environment"),
                   "publish": (operation, "apply_publication"),
                   "commit": (operation, "publish_current_config")}[phase]
    real, failed = getattr(owner, name), []

    def once(*args, **kwargs):
        if not failed:
            failed.append(phase)
            raise RuntimeError(f"fixture job failure in {phase}")
        return real(*args, **kwargs)
    monkeypatch.setattr(owner, name, once)
    return failed


def _measured(label, seconds):
    print(f"\nMEASURED {label}: {seconds:.3f} s")


def _owner_computer(tmp_path, monkeypatch, home):
    """tests/test_owner_computer_run.py's computer, laid out as the preparation script lays one out."""
    import functools
    from tests import test_owner_computer_run as computer_run
    from tests.no_team_start import Case
    monkeypatch.setattr(computer_run, "Case", functools.partial(Case, home=home))
    return computer_run.Computer(tmp_path, monkeypatch)


LASTING = "claudlobby-plane-owner.service"


@pytest.mark.parametrize("owner", ["on", "off"])
def test_a_started_computer_moves_to_a_named_revision(tmp_path, monkeypatch, owner):
    """`host update apply Y` from the update actions' process moves a started computer with no team to Y.

    The process that asks holds no lease and, in the real world, is outside every
    managed unit (the operator gate is the fixture's; the gate's own dependence on
    the environment is the next test's). With the settings switching the lasting
    service on, the computer is started by the computer run; with them saying
    `enroll: false`, by phase 1's start.
    """
    import time as _time
    from claudlobby.git_update import read_update
    from claudlobby.plane.owner_source import start_state
    from tests.no_team_start import Case
    home = tmp_path / "account"
    if owner == "on":
        computer = _owner_computer(tmp_path, monkeypatch, home)
        case = computer.case
        started = _time.monotonic()
        assert computer.run().data["state"] == "computer_starting"
        case.run_job()
        _measured("start (computer run to done)", _time.monotonic() - started)
    else:
        case = Case(tmp_path, monkeypatch, owner="off", home=home)
        case.start()
    assert start_state(case.root, case.installation) == "started"
    later, receipt = _recorded_source(case, tmp_path)
    database = operation.db_file(case.root).stat()
    calls = len(case.native.calls)
    started = _time.monotonic()
    code, dispatched = _as_the_script_runs(case, monkeypatch, "apply", later)
    before_dispatch = _time.monotonic() - started
    assert code == 0 and dispatched["job"] == {"dispatch": "started"}
    record = dispatched["update"]
    assert (record["target"], record["phase"], record["maintenance"]) == (later, "quiesce", False)
    assert case.dispatches[-1] == record["request_id"] and not record.get("initialization_scope")
    finished = case.run_job()
    whole = _time.monotonic() - started
    assert finished["phase"] == "done" and finished["health_errors"] == {}
    assert finished["request_id"] == record["request_id"]
    # The process that asked held no lease: the job took both gates at its first try.
    assert case.polls == 0 and [row["outcome"] for row in finished["runtime_waits"]] == ["taken", "taken"]
    assert case.installation.preflight() == later
    assert (case.installation.directory / "preparation.json").read_bytes() == receipt
    assert start_state(case.root, case.installation) == "started"
    after = operation.db_file(case.root).stat()
    assert (after.st_dev, after.st_ino) == (database.st_dev, database.st_ino)
    paused = {args[1] for name, args in case.native.calls[calls:] if name == "svc_activation_pause"}
    resumed = {args[1] for name, args in case.native.calls[calls:] if name == "svc_activation_resume"}
    if owner == "on":
        # The settings file reached the render: the lasting service was stopped and restored.
        assert LASTING in finished["consumers"] and LASTING in paused and LASTING in resumed
    else:
        assert LASTING not in finished["consumers"] and not (case.directory / LASTING).exists()
    _measured(f"update, the part of apply before dispatch (owner {owner})", before_dispatch)
    _measured(f"update, apply to done (owner {owner})", whole)
    if owner == "on":
        # A computer run at Y that names the finished record is admitted and asks nothing.
        from tests.test_owner_computer_run import HOST, lasting_service
        computer.revision = later
        computer.profile.receipt_revision = _json_loads(receipt)["ref"]
        with lasting_service(computer):
            again = computer.run(update_record=[record["request_id"], later])
        assert again.data == {"state": "computer_ready", "origin": HOST}
        assert computer.channel.cards == [] and read_update(case.installation)["request_id"] == record["request_id"]


def _json_loads(raw):
    import json as _json
    return _json.loads(raw)


def test_the_update_renders_this_computers_settings_through_the_built_environment(tmp_path, monkeypatch):
    """Without the settings variable the render takes the packaged default and drops the lasting service.

    The updater then refuses the update before maintenance (it never removes a
    consumer), and closes it. With the variable, the same
    computer's update renders the service and reaches `done`
    (`test_a_started_computer_moves_to_a_named_revision`).
    """
    from claudlobby.git_update import read_update
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch, owner="on", home=tmp_path / "account")
    started = case.start()
    assert LASTING in started["consumers"]
    later, _ = _recorded_source(case, tmp_path)
    with pytest.raises(UpdateError, match="candidate removes native consumers"):
        _as_the_script_runs(case, monkeypatch, "apply", later, without=("CLAUDLOBBY_HOST_SYSTEM_YAML",))
    record = read_update(case.installation)
    assert (record["request_id"], record["phase"]) == (started["request_id"], "done")
    assert case.installation.preflight() == case.target


SETTINGS = ("CLAUDLOBBY_HOST_SYSTEM_YAML",)


def _refused_without_settings(tmp_path, monkeypatch):
    """A started computer whose update to a later revision was refused at prepare, its settings unnamed, by an
    updater from before such an update closed itself: its record is still there."""
    from claudlobby import git_update as updater
    from claudlobby.git_update import read_update
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch, owner="on", home=tmp_path / "account")
    case.start()
    later, _ = _recorded_source(case, tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(updater, "close_refused_update", lambda *_args: None)
        with pytest.raises(UpdateError, match=f"removal is unsupported in this update: {LASTING}; "
                                              ".*check that CLAUDLOBBY_HOST_SYSTEM_YAML names that file"):
            _as_the_script_runs(case, monkeypatch, "apply", later, without=SETTINGS)
    refused = read_update(case.installation)
    assert (refused["target"], refused["phase"], refused["finalized"]) == (later, "prepare", False)
    assert refused["candidate_render"] and refused.get("job_dispatch") is None
    return case, later, refused


@pytest.mark.parametrize("fixed", [True, False], ids=["cause fixed", "cause still there"])
def test_a_refused_candidate_renders_again_once_its_cause_is_fixed(tmp_path, monkeypatch, fixed):
    """A prepare refusal before consent does not replay its stale render for good (2026-12-10).

    Continuing with the settings named renders afresh and finishes the same request. With the cause unfixed it
    renders again, refuses the same way and is closed, so the same command to update starts anew.
    """
    from claudlobby.git_update import read_update
    case, later, refused = _refused_without_settings(tmp_path, monkeypatch)
    case.trace.clear()
    command = ["continue"]
    if not fixed:
        with pytest.raises(UpdateError, match=f"removal is unsupported in this update: {LASTING};.*"
                                              " Nothing was stopped, and the update was closed"):
            _as_the_script_runs(case, monkeypatch, "continue", without=SETTINGS)
        assert case.trace == ["authorize", "retire-render", "render", "connectors", "prepare", "retire-render"]
        stands = read_update(case.installation)
        assert stands["phase"] == "done" and stands["request_id"] != refused["request_id"]
        case.trace.clear()
        command = ["apply", later]
    code, continued = _as_the_script_runs(case, monkeypatch, *command)
    assert code == 0 and continued["job"] == {"dispatch": "started"}
    assert case.trace[:5] == ["authorize", "retire-render", "render", "connectors", "prepare"]
    record = continued["update"]
    assert (record["request_id"] == refused["request_id"]) is fixed
    assert (record["target"], record["phase"]) == (later, "quiesce")
    assert record["config_fingerprint"] != refused["candidate_render"] and LASTING in record["consumers"]
    finished = case.run_job()
    assert finished["phase"] == "done" and finished["health_errors"] == {} and LASTING in finished["consumers"]
    assert case.installation.preflight() == later


@pytest.mark.parametrize("held", [pytest.param("finalized", id="finalized-closes-and-its-render-goes"),
                                  "dispatched", "bound", "job support"])
def test_a_refused_candidate_with_consent_or_a_job_is_never_rendered_again(tmp_path, monkeypatch, held):
    """Once finalized, dispatched or bound to its job, a refused operation never re-renders. One that nothing
    dispatched closes, its render included."""
    from claudlobby import update_entry
    from claudlobby.git_update import UpdateStore, read_update, unconsented_candidate
    case, _, refused = _refused_without_settings(tmp_path, monkeypatch)
    with UpdateStore(case.installation) as store:
        record = store.load()
        if held == "finalized":
            store.finalize_prepare(config_fingerprint=record["candidate_render"], scope={})
        else:
            record.update({"dispatched": {"job_dispatch": {"state": "pending", "attempt": 1}},
                           "bound": {"updater_job": {}}, "job support": {"job_support": {}}}[held])
            store.save(record)
        assert not unconsented_candidate(store.load())
        with pytest.raises(UpdateError, match="candidate render has consent or effects; retained"):
            update_entry._retire_unconsented_render(store)
    render = case.root / "state/update-work/render"
    manifest = (render / "render.json").read_bytes()
    case.trace.clear()
    # The cause is fixed, but this render is the operation's: it is never replaced.
    with pytest.raises(UpdateError, match="removal is unsupported"):
        _as_the_script_runs(case, monkeypatch, "continue")
    assert "render" not in case.trace
    if held == "finalized":
        assert case.trace[-2:] == ["prepare", "retire-render"] and not render.exists()
        assert read_update(case.installation)["request_id"] != refused["request_id"]
        return
    assert "retire-render" not in case.trace and (render / "render.json").read_bytes() == manifest
    assert read_update(case.installation)["candidate_render"] == refused["candidate_render"]


@pytest.mark.parametrize("saved", [False, True], ids=["renamed", "fingerprint-saved"])
def test_a_render_interrupted_around_its_fingerprint_save_is_rebuilt_on_plain_continue(tmp_path, monkeypatch, saved):
    from claudlobby import git_update as updater
    from claudlobby.config_plan import read_rendered
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch, owner="on", home=tmp_path / "account")
    case.start()
    later, _ = _recorded_source(case, tmp_path)
    case.dispatches.clear()
    rendered, save = [], updater.UpdateStore.save

    def interrupt(store, row):
        if row["phase"] != "prepare" or not row.get("candidate_render"):
            return save(store, row)
        rendered.append(row["candidate_render"])
        if saved:
            save(store, row)
        raise InterruptedError("candidate fingerprint")

    with monkeypatch.context() as patch:
        patch.setattr(updater.UpdateStore, "save", interrupt)
        with pytest.raises(InterruptedError, match="candidate fingerprint"):
            _as_the_script_runs(case, monkeypatch, "apply", later, without=SETTINGS)
    stalled = updater.read_update(case.installation)
    fingerprint, = rendered
    assert read_rendered(case.root, fingerprint).revision == later
    assert stalled.get("candidate_render") == (fingerprint if saved else None)
    assert updater.unconsented_candidate(stalled) and not case.dispatches
    case.trace.clear()
    # The original host policy is now visible. Replaying the unapproved render would remove the owner.
    code, continued = _as_the_script_runs(case, monkeypatch, "continue")
    record = continued["update"]
    assert code == 0 and case.trace == ["authorize", "retire-render", "render", "connectors", "prepare"]
    assert record["request_id"] == stalled["request_id"] and record["target"] == later
    assert record["config_fingerprint"] != fingerprint and LASTING in record["consumers"]
    assert record["phase"] == "quiesce" and case.dispatches == [stalled["request_id"]]


def test_retiring_an_unconsented_render_keeps_unknown_scratch_and_finds_an_unnamed_render(tmp_path, monkeypatch):
    """Only the operation's own render files go; one the record never named is still its own target's."""
    from claudlobby import update_entry
    from claudlobby.git_update import UpdateStore, read_update
    case, _, refused = _refused_without_settings(tmp_path, monkeypatch)
    render = case.root / "state/update-work/render"
    (render / "scratch").write_text("not the render's\n")
    with UpdateStore(case.installation) as store:
        with pytest.raises(UpdateError, match="candidate render includes unknown scratch; retained"):
            update_entry._retire_unconsented_render(store)
        assert (render / "render.json").is_file() and store.load()["candidate_render"]
        (render / "scratch").unlink()
        # The render stage stopped after writing the render, before the record named it.
        record = store.load()
        record.pop("candidate_render")
        store.save(record)
        update_entry._retire_unconsented_render(store)
        assert not render.exists()
    retired = read_update(case.installation)
    assert retired["request_id"] == refused["request_id"] and retired["finalized"] is False
    assert "candidate_render" not in retired and "render_retirement" not in retired


def test_a_render_of_another_target_is_never_retired(tmp_path, monkeypatch):
    """A render the record never named must be this operation's target, or it stays."""
    import json as _json
    from claudlobby import update_entry
    from claudlobby.config_plan import _json as canonical
    from claudlobby.git_update import UpdateStore
    case, _, _ = _refused_without_settings(tmp_path, monkeypatch)
    manifest = case.root / "state/update-work/render/render.json"
    payload = _json.loads(manifest.read_bytes())
    payload["revision"] = case.before
    manifest.write_bytes(canonical(payload))
    with UpdateStore(case.installation) as store:
        record = store.load()
        record.pop("candidate_render")
        store.save(record)
        with pytest.raises(UpdateError, match="candidate render belongs to another target"):
            update_entry._retire_unconsented_render(store)
        assert manifest.read_bytes() == canonical(payload) and "render_retirement" not in store.load()


def test_an_interrupted_retirement_is_finished_before_the_next_render(tmp_path, monkeypatch):
    """Files gone, record not yet saved: continuing finishes the retirement, so the done
    record carries no stale cleanup intent into the next update's retirement."""
    from claudlobby import update_entry
    from claudlobby.git_update import UpdateStore, read_update
    case, later, refused = _refused_without_settings(tmp_path, monkeypatch)
    render = case.root / "state/update-work/render"
    with UpdateStore(case.installation) as store:
        record = store.load()
        record.pop("candidate_render")
        store.save(record)
        # The unnamed-render retirement, stopped after its rmdir and before its last save.
        update_entry._retire_render(store, store.load(), refused["candidate_render"], "candidate")
    stalled = read_update(case.installation)
    assert not render.exists() and "candidate_render" not in stalled
    assert stalled["render_retirement"]["fingerprint"] == refused["candidate_render"]
    case.trace.clear()
    code, continued = _as_the_script_runs(case, monkeypatch, "continue")
    assert code == 0 and case.trace[:5] == ["authorize", "retire-render", "render", "connectors", "prepare"]
    assert "render_retirement" not in continued["update"]
    finished = case.run_job()
    assert finished["phase"] == "done" and finished["health_errors"] == {} and "render_retirement" not in finished
    with UpdateStore(case.installation) as store:
        # What the next apply runs first: it retires this render, not a stale intent.
        update_entry._retire_completed_render(store)
        assert not render.exists()
        assert store.load()["render_retirement"]["fingerprint"] == finished["config_fingerprint"]


def test_forecast_ignores_foreign_launchd_pid_and_exit_columns_only(tmp_path):
    from dataclasses import replace
    from claudlobby.supervision_inventory import EnrollmentInventory
    from claudlobby.update_plan import _same_native

    header = f"manager\tDarwin\ndomain\tgui/501\ndirectory\t{tmp_path}\nPID\tStatus\tLabel\n"
    before = EnrollmentInventory(tmp_path, "Darwin", header + "501\t0\tother\n", (), (), (), ())
    after = replace(before, catalog=header + "502\t1\tother\n")
    assert _same_native(before, after)
    assert not _same_native(before, replace(after, catalog=header + "501\t0\tdifferent\n"))
    assert not _same_native(before, replace(after, catalog=after.catalog.replace("gui/501", "user/501")))
    assert not _same_native(before, replace(after, foreign=("new-file",)))
    managed = (SimpleNamespace(target="gui/501/other"),)
    for row in ("502\t0\tother", "501\t1\tother"):
        assert not _same_native(replace(before, units=managed),
                                replace(after, units=managed, catalog=header + row + "\n"))


def test_forecast_preserves_uncertainty_about_edits_stops_and_timer_holds(tmp_path):
    import json
    from claudlobby import update_plan
    from claudlobby.stop_record import write_stop

    root = tmp_path / "data"
    manifest = root / "local/studio/fleet.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("private model change")
    extra = root / "local/group/new/fleet.yaml"
    extra.parent.mkdir(parents=True)
    extra.write_text("private additional declaration")
    current = {"data_root": str(root), "supervision": {"manager": "Linux", "domain": "",
        "directory": str(tmp_path)}, "fleets": {"studio": {
            "manifest": str(manifest), "fleet": "old", "projects": "private project"}}}
    rows, more, _, blockers = update_plan.observe_inputs(current)
    assert rows == [{"name": "studio", "fleet": "changed", "projects": "missing"}]
    assert list(more) == [extra] and "additional_declarations" in blockers
    assert "private" not in json.dumps(rows)
    manifest.unlink()
    manifest.with_name("projects.yaml").write_text("an edit")
    assert "missing_declaration" in update_plan.observe_inputs(current)[3]

    def unit(name, *, state="enabled", scope="bot"):
        bot = root / name
        bot.mkdir()
        declaration = SimpleNamespace(scope=scope, working_directory=bot)
        properties = {"ActiveState": "active" if state == "enabled" else "inactive",
                      "LoadState": "not-found" if state == "absent" else "loaded",
                      "UnitFileState": state}
        installed = () if state in {"absent", "masked-runtime"} else (SimpleNamespace(path=tmp_path / name),)
        return SimpleNamespace(target=name, installed=installed, properties=properties, declaration=declaration)

    units = [unit("worker"), unit("missing", state="absent"), unit("stopped", state="absent"),
             unit("paused", state="masked-runtime"), unit("off", scope="host", state="disabled"),
             unit("check.timer", scope="fleet")]
    write_stop(root / "stopped", by="operator", reason="private reason", request_id="example")
    inventory = SimpleNamespace(units=units, catalog=f"manager\tLinux\ndirectory\t{tmp_path}\n")
    effects, evidence = update_plan.forecast(current, inventory)
    assert effects == {
        "total": 6, "verified_stops": 1, "unknown_bots": 2, "resume_candidates": 1, "paused": 1,
        "disabled": 1, "timer_holds": 1}
    record = root / "stopped/data/.stopped"
    write_stop(root / "stopped", by="operator", reason="replacement", request_id="other")
    new_effects, replacement = update_plan.forecast(current, inventory)
    assert new_effects == effects and replacement != evidence
    original = record.read_text()
    alias = record.with_name("alias")
    alias.hardlink_to(record)
    assert update_plan.forecast(current, inventory)[0]["verified_stops"] == 0
    alias.unlink()
    record.chmod(0o622)
    assert update_plan.forecast(current, inventory)[0]["verified_stops"] == 0
    record.chmod(0o600)
    for malformed in ('{"request_id":"conflict",' + original[1:], "{}"):
        record.write_text(malformed)
        assert update_plan.forecast(current, inventory)[0]["verified_stops"] == 0

    current["supervision"].update(manager="Darwin", domain="gui/42")
    inventory.catalog = f"manager\tDarwin\ndomain\tgui/42\ndirectory\t{tmp_path}\nPID\tStatus\tLabel\n"
    inventory.units = [unit("mac"), unit("disabled"), unit("uncertain")]
    for item, state in zip(inventory.units, ("enabled", "disabled", "unknown")):
        item.properties = dict(ActiveState="inactive", LoadState="loaded", EnabledState=state)
    effects, _ = update_plan.forecast(current, inventory)
    assert effects["resume_candidates"] == 1 and effects["unknown_bots"] == 2


@pytest.mark.parametrize("case", ["denied", "moved", "edited", "stale", "changed_unit", "expired"])
def test_plan_rechecks_catalog_and_never_retries_stable_denial(tmp_path, monkeypatch, case):
    from time import monotonic
    from claudlobby import active_config, config_units, supervision_inventory, update_plan
    from claudlobby.standalone.installation import Installation
    from tests.settle_clock import settle_clock

    root = tmp_path / "data"
    root.mkdir()
    manifest = root / "fleet.yaml"
    manifest.write_text("private edit")
    installation = Installation(tmp_path / "install", root)
    head = "a" * 40
    current = {"supervision": {"manager": "Linux", "domain": "", "directory": str(tmp_path)},
               "data_root": str(root), "identities": None, "fleets": {
                   "studio": {"manifest": str(manifest), "fleet": "published", "projects": None}}}
    package = SimpleNamespace(installation=installation, source_revision=head)
    monkeypatch.setattr(update_plan, "get_resources", lambda **_: package)
    monkeypatch.setattr(active_config, "read_current_config", lambda *a, **k: current)
    monkeypatch.setattr(config_units, "current_git_declarations", lambda *_: ())
    monkeypatch.setattr(update_plan, "inspect_target", lambda *_: ("local", "unchanged", []))
    waits = settle_clock(monkeypatch)
    reads = []
    catalog = f"manager\tLinux\ndirectory\t{tmp_path}\n"

    class Native:
        def __init__(self, package, *, runner, batch_launchd, remaining):
            assert batch_launchd and 0 < remaining() <= 5
            self.package = package

        def catalog(self):
            reads.append(catalog)
            return catalog

        def caller_statuses(self, caller, pairs, *, timeout):
            assert len(pairs) == 1
            return (1 if case == "denied" else 0,)

    def inventory(*_args, **_kwargs):
        if case == "moved" or case == "denied" and len(reads) == 1:
            raise supervision_inventory.CatalogChanged("moving")
        if len(reads) == 2:
            if case == "edited":
                manifest.write_text("another private edit")
            elif case == "stale":
                (root / "state").mkdir()
                (root / "state/config.json").touch()
        props = {"ActiveState": "inactive" if case == "changed_unit" and len(reads) == 2 else "active",
                 "LoadState": "loaded"}
        unit = SimpleNamespace(installed=(SimpleNamespace(path=tmp_path / "check.timer"),),
                               target="check.timer", properties=props, declaration=SimpleNamespace(scope="host"))
        return SimpleNamespace(require_complete=lambda: SimpleNamespace(units=(unit,), catalog=catalog))

    monkeypatch.setattr(update_plan, "Adapter", Native)
    monkeypatch.setattr(supervision_inventory, "collect_enrollment", inventory)
    if case == "expired":
        with pytest.raises(TimeoutError):
            update_plan.summarize(installation, head, head, None, monotonic() - 1)
        assert not reads
        return
    result = update_plan.summarize(installation, head, head, None, monotonic() + 5)
    assert "plan_id" not in result and "fleets" not in result
    if case == "denied":
        assert result["blockers"] == ["operator_required"] and waits == [1] and len(reads) == 2
    elif case == "moved":
        assert result["blockers"] == ["observation_changed"] and waits == [1] and len(reads) == 2
    else:
        assert result["blockers"] == ["observation_changed"] and not waits


@pytest.mark.parametrize("first, retry, expected", [
    (0.945, 0.96, "open_request"),   # 55 ms of sleep leaves a complete second for the retry.
    (1.394, 0.55, "open_request"),   # Already past the first retry start.
    (1.394, 0.62, "observation_changed"),  # A late answer is never admitted.
    (0.945, "unavailable", "operator_evidence_unavailable"),
    (0.945, "wrapped_timeout", "observation_changed"),
    (0.945, "native_timeout", "observation_changed"),
    (2.01, None, "observation_changed"),  # Never start a retry after the deadline.
])
def test_plan_retry_counts_work_toward_backoff_without_extending_settle_window(
        tmp_path, monkeypatch, first, retry, expected):
    from claudlobby import git_update, supervision_inventory, update_plan
    from claudlobby.command_result import CommandFailure
    from claudlobby.standalone.installation import Installation

    now, starts = [0.0], []
    clock = SimpleNamespace(monotonic=lambda: now[0])

    def sleep(seconds):
        assert seconds > 0
        now[0] += seconds

    def gate(root, *, adapter):
        starts.append(now[0])
        if len(starts) == 1:
            now[0] += first
            raise CommandFailure("unavailable", "moving") from supervision_inventory.CatalogChanged("moved")
        assert retry is not None and adapter.remaining() == pytest.approx(2.0 - now[0])
        if retry == "unavailable":
            raise CommandFailure("unavailable", "missing ancestry evidence")
        if retry == "wrapped_timeout":
            now[0] = 2.01
            raise CommandFailure("unavailable", "native evidence unavailable") from TimeoutError()
        if retry == "native_timeout":
            import subprocess
            now[0] = 2.01
            raise subprocess.TimeoutExpired("probe", 1)
        now[0] += retry
        return {}, None

    head = "a" * 40
    installation = Installation(tmp_path / "install", tmp_path / "root")
    monkeypatch.setattr(supervision_inventory, "clock", clock.monotonic)
    monkeypatch.setattr(supervision_inventory, "sleep", sleep)
    monkeypatch.setattr(update_plan, "time", clock)
    monkeypatch.setattr(git_update, "time", clock)
    monkeypatch.setattr(update_plan, "get_resources", lambda **_: SimpleNamespace(source_revision=head))
    monkeypatch.setattr(update_plan, "_read_operator_context", gate)
    monkeypatch.setattr(update_plan, "read_update", lambda *_: {"request_id": "current"})
    monkeypatch.setattr(update_plan, "_pending", lambda *_: True)
    result = update_plan.summarize(installation, head, head, None, 5)
    assert result["blockers"] == [expected]
    assert starts == ([0.0] if retry is None else [0.0, max(1.0, first)])
    assert "fleets" not in result and "plan_id" not in result


@pytest.mark.parametrize("case", ["first_read_out_of_time", "repeat_out_of_time", "real_change"])
def test_plan_reports_running_out_of_time_as_a_time_out_never_a_change(tmp_path, monkeypatch, case):
    from claudlobby import git_update, supervision_inventory, update_plan
    from claudlobby.command_result import CommandFailure
    from claudlobby.standalone.installation import Installation

    now, reads = [0.0], []
    clock = SimpleNamespace(monotonic=lambda: now[0])

    def sleep(seconds):
        assert seconds > 0
        now[0] += seconds

    def gate(root, *, adapter):
        reads.append(now[0])
        if case == "first_read_out_of_time" and len(reads) == 1:
            raise CommandFailure("unavailable", "moving") from supervision_inventory.CatalogChanged("moved")
        if case != "real_change" and len(reads) == 2:
            now[0] = 1.6
            # The operator gate wraps the deadline's TimeoutError in a refusal.
            raise CommandFailure("unavailable", "native evidence unavailable") from TimeoutError()
        now[0] += 0.1
        return {"read": len(reads) if case == "real_change" else 1}, ()

    head = "a" * 40
    installation = Installation(tmp_path / "install", tmp_path / "root")
    monkeypatch.setattr(supervision_inventory, "clock", clock.monotonic)
    monkeypatch.setattr(supervision_inventory, "sleep", sleep)
    monkeypatch.setattr(update_plan, "time", clock)
    monkeypatch.setattr(git_update, "time", clock)
    monkeypatch.setattr(update_plan, "get_resources", lambda **_: SimpleNamespace(source_revision=head))
    monkeypatch.setattr(update_plan, "_read_operator_context", gate)
    monkeypatch.setattr(update_plan, "read_update", lambda *_: None)
    monkeypatch.setattr(update_plan, "_pending", lambda *_: False)
    monkeypatch.setattr(update_plan, "observe_inputs", lambda current: ([], [], None, []))
    monkeypatch.setattr(update_plan, "forecast", lambda current, inventory: ({"unknown_bots": 0}, ()))
    monkeypatch.setattr(update_plan, "inspect_target", lambda *_: ("local", "unchanged", []))
    if case == "real_change":
        assert update_plan.summarize(installation, head, head, None, 1.5) == {
            "plan_version": 1, "read_only": True, "blockers": ["observation_changed"]}
    else:
        # A time-out ends the inspection, which the parent reports as unavailable.
        with pytest.raises(TimeoutError):
            update_plan.summarize(installation, head, head, None, 1.5)
    assert len(reads) == 2


def test_the_launcher_copies_the_host_policy_variable_name():
    from claudlobby import config
    from claudlobby.standalone import installation
    assert installation._HOST_POLICY_ENV == config.HOST_OVERRIDE_ENV


def test_the_launcher_says_where_the_accounts_service_manager_answers(tmp_path, monkeypatch):
    """`sudo -iu ACCOUNT` names no XDG_RUNTIME_DIR. What the caller names stays."""
    import os
    from claudlobby.standalone import installation as launcher
    place = launcher.Installation(directory=tmp_path / "install", data_root=tmp_path / "data")
    with monkeypatch.context() as linux:
        linux.setattr(launcher.sys, "platform", "linux")
        assert launcher._services_folder(tmp_path) is None, "no such folder"
        (tmp_path / "elsewhere").mkdir()
        mine = tmp_path / str(os.getuid())
        mine.symlink_to(tmp_path / "elsewhere")
        assert launcher._services_folder(tmp_path) is None, "a link"
        mine.unlink()
        mine.mkdir()
        assert launcher._services_folder(tmp_path) == str(mine)
        with monkeypatch.context() as another:
            another.setattr(launcher.os, "getuid", lambda: os.stat(tmp_path).st_uid + 1)
            (tmp_path / str(launcher.os.getuid())).mkdir()
            assert launcher._services_folder(tmp_path) is None, "another account's"
    if launcher.sys.platform == "darwin":
        assert launcher._services_folder(tmp_path) is None
    monkeypatch.setattr(launcher, "_services_folder", lambda: "/run/user/7")
    for named, told in (({}, "/run/user/7"), ({"XDG_RUNTIME_DIR": ""}, "/run/user/7"), ({"XDG_RUNTIME_DIR": "/run/mine"}, "/run/mine")):
        assert launcher._launch_environment(place, named)["XDG_RUNTIME_DIR"] == told
    monkeypatch.setattr(launcher, "_services_folder", lambda: None)
    assert "XDG_RUNTIME_DIR" not in launcher._launch_environment(place, {})


def test_the_launcher_names_its_browser_familys_host_policy(tmp_path, monkeypatch):
    """An operator shell names no host policy; a browser-set-up installation's launcher does (2026-12-10).

    The family is this account's, derived as the preparation script derives it.
    An explicit variable wins, and any other layout gets nothing. Through it, the
    update the shell asks for keeps the lasting service its policy arms.
    """
    from claudlobby.standalone import installation as launcher
    from tests.no_team_start import Case
    home = tmp_path / "account"
    case = Case(tmp_path, monkeypatch, owner="on", home=home)
    policy = home / ".local/share/claudlobby-browser/host-policy/system.yaml"
    monkeypatch.setattr(launcher, "_account_home", lambda: home)
    assert launcher._launch_environment(case.installation, {})[SETTINGS[0]] == str(policy)
    explicit = {SETTINGS[0]: str(tmp_path / "elsewhere.yaml")}
    assert launcher._launch_environment(case.installation, explicit)[SETTINGS[0]] == explicit[SETTINGS[0]]
    monkeypatch.setattr(launcher, "_account_home", lambda: tmp_path / "another-account")
    assert SETTINGS[0] not in launcher._launch_environment(case.installation, {})
    monkeypatch.setattr(launcher, "_account_home", lambda: home)
    case.start()
    later, _ = _recorded_source(case, tmp_path)
    code, dispatched = _as_the_script_runs(case, monkeypatch, "apply", later, without=SETTINGS, launched=True)
    assert code == 0 and dispatched["job"] == {"dispatch": "started"}
    assert LASTING in dispatched["update"]["consumers"]


@pytest.mark.parametrize("kind", ["update", "start"])
@pytest.mark.parametrize("phase", MAINTENANCE)
def test_a_failure_in_maintenance_is_continued(tmp_path, monkeypatch, kind, phase):
    """A job that stops in maintenance: every ordinary command and a guide run refused; continue finishes it."""
    from claudlobby import git_update as updater
    from claudlobby.git_update import read_update
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch, home=tmp_path / "account")
    if kind == "update":
        case.start()
        later, _ = _recorded_source(case, tmp_path)
        _code, dispatched = _as_the_script_runs(case, monkeypatch, "apply", later)
        request = dispatched["update"]["request_id"]
    else:
        request = updater.apply_or_continue(case.installation, target=case.target,
                                            initialization=case.scope)["update"]["request_id"]
    failed = _fail_once(monkeypatch, phase)
    with pytest.raises(RuntimeError, match=f"failure in {phase}"):
        case.run_job()
    record = read_update(case.installation)
    assert failed == [phase]
    assert (record["request_id"], record["phase"], record["maintenance"]) == (request, phase, True)
    for argv in (["host", "status"], ["host", "owner", "setup", "--stdio-computer"]):
        refused = _launcher(case, *argv)
        assert refused.returncode == 6 and "maintenance is active" in refused.stderr, refused.stderr
    dispatches = len(case.dispatches)
    code, continued = _as_the_script_runs(case, monkeypatch, "continue", "--expected-request", request)
    assert code == 0 and continued["update"]["request_id"] == request
    assert case.dispatches[dispatches:] == [request]
    finished = case.run_job()
    assert (finished["request_id"], finished["phase"], finished["health_errors"]) == (request, "done", {})
    assert case.installation.preflight() == (later if kind == "update" else case.target)


@pytest.mark.parametrize("ending, phase", [("SIGTERM", "git"), ("SIGKILL", "git"), ("SIGTERM", "commit"),
                                           ("SIGTERM", "restore")])
def test_a_first_installation_that_stops_early_goes_on_later(tmp_path, monkeypatch, ended, ending, phase):
    """#3529: it has no Plane before its restore, and its next run refuses a queue folder there. So it records no
    event until then, through the real door. At `commit` its database is published already."""
    import json
    from claudlobby import git_update as updater
    from claudlobby.git_update import UpdateStore, read_update
    from tests.no_team_start import REPO, Case
    case, told, over = Case(tmp_path, monkeypatch), [], []
    monkeypatch.setenv("PLANE_EMIT_DISABLED", "0")
    retained, record_event = updater._retained_job, updater._record_event

    def runner(store):
        jobs, *rest = retained(store)
        jobs.verify_update_job_runner = lambda *_args, **_kwargs: {"native_member": True}
        return jobs, *rest

    def door(event, store, record, reason):
        # The fixture's checkout has no scripts of its own: the event goes through this one's.
        native = SimpleNamespace(root=store.root, installation=SimpleNamespace(native=REPO / "claudlobby/_runtime_scripts"))
        record_event(event, native, record, reason)
    monkeypatch.setattr(updater, "_retained_job", runner)
    monkeypatch.setattr(updater, "_record_event", door)
    monkeypatch.setattr(updater, "_send_notice", lambda _store, _door, text: told.append(text) or ("carrier_accepted", "1"))
    owner, name = {"git": (UpdateStore, "cutover_git"), "commit": (operation, "publish_current_config"),
                   "restore": (operation, "restore_operation")}[phase]
    real = getattr(owner, name)

    def once(*args, **kwargs):
        if not over:
            over.append(phase)
            os.kill(os.getpid(), getattr(signal, ending))
        return real(*args, **kwargs)
    monkeypatch.setattr(owner, name, once)
    updater.apply_or_continue(case.installation, target=case.target, initialization=case.scope)
    if ending == "SIGKILL":
        job = os.fork()
        if not job:
            try:
                updater._run_native_update(case.installation)
            finally:
                os._exit(1)
        over.append(phase)  # the child's own list goes with it
        assert os.waitstatus_to_exitcode(os.waitpid(job, 0)[1]) == -signal.SIGKILL
    else:
        with pytest.raises(SystemExit):
            updater._run_native_update(case.installation)
    record = read_update(case.installation)
    assert (over, record["phase"]) == ([phase], phase)
    assert operation.db_file(case.root).exists() is (phase != "git")
    said = updater._status_now(case.installation, record) if ending == "SIGKILL" else updater.status_view(record)
    if ending == "SIGKILL":
        assert "its process ended before it could save one" in said["stopped"]["message"] and told == []
    else:
        why = "the run was ended from outside (SIGTERM)"
        assert why in record["stage_error"]["detail"] and why in said["stopped"]["message"] and why in told[0]
    updater.apply_or_continue(case.installation)  # after a kill, this is what records the event
    plane = operation.db_file(case.root).parent
    names = {path.name for path in plane.iterdir()} if plane.exists() else set()
    if phase == "restore":
        batch, = (plane / "staged").glob("*.batch")
        assert why in json.loads(batch.read_text())["events"][0]["payload"]["data"]["data"]["reason"]
    else:
        assert names <= {f"{base}.db{end}" for base in ("plane", "owner-access") for end in ("", "-wal", "-shm")}
    assert updater.healthy_done(updater._run_native_update(case.installation))


def _team_preparation(case, kind, bound, monkeypatch):
    """A team preparation left undispatched: a Preview, or (`bound`) a prepared team whose Launch never dispatched.

    A first team's render is a no-team render, made the way a start makes one; only its scope names a team
    file. What `continue` decides reads that scope and the dispatch. An addition is a real one, whose start
    ended just before its dispatch.
    """
    import json
    from claudlobby import git_update as updater
    from claudlobby.git_update import UpdateStore, read_update
    # Outside `local/`: a team file there that the no-team render does not name
    # is refused by every later render ("host plan omits local fleet declarations").
    team = case.root.parent / "authored-team/fleet.yaml"
    if kind == "first_team":
        team.parent.mkdir(parents=True)
        team.write_text("# a fixture team file\n")
        with UpdateStore(case.installation) as store:
            record = updater._prepare_update_locked(store, target=case.target, initialization=case.scope,
                                                    prepare_only=True)
            # The store refuses to change a frozen scope, so the record is written as the store writes it.
            record["initialization_scope"] = {**record["initialization_scope"], "manifests": [str(team)]}
            updater._write(store.state / "update.json",
                           json.dumps(record, sort_keys=True, separators=(",", ":")).encode())
    else:
        from tests.test_update_addition import _start
        home = case.root.parent / "home"
        (home / "project").mkdir(parents=True)
        (home / "account").mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("PLANE_EMIT_DISABLED", raising=False)
        case.start()

        def ended(*_args):
            raise updater.UpdateError("the start ended here")
        with monkeypatch.context() as patch:
            patch.setattr(updater, "_dispatch_locked", ended)
            with pytest.raises(updater.UpdateError, match="the start ended here"):
                _start(case)
    if bound:
        with UpdateStore(case.installation) as store:
            case._job_support(store)
    record = read_update(case.installation)
    assert record["phase"] == "quiesce" and record.get("job_dispatch") is None
    assert (record.get("updater_job") is not None) is bound
    return record


@pytest.mark.parametrize("bound", [False, True], ids=["preview", "prepared"])
@pytest.mark.parametrize("kind", ["first_team", "addition"])
def test_continue_never_dispatches_a_team_nobody_approved(tmp_path, monkeypatch, kind, bound):
    """`host update continue --expected-request` refuses an undispatched team preparation and changes nothing.

    Only its Launch card dispatches it. Once dispatched, a stage that fails is
    continued by the same command to `done`.
    """
    from claudlobby import git_update as updater
    from claudlobby.git_update import NotContinuable, read_update
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch, home=tmp_path / "account")
    record = _team_preparation(case, kind, bound, monkeypatch)
    path = case.root / "state/update.json"
    raw, dispatches = path.read_bytes(), list(case.dispatches)
    for _ in range(2):
        with pytest.raises(NotContinuable):
            _as_the_script_runs(case, monkeypatch, "continue", "--expected-request", record["request_id"])
        assert path.read_bytes() == raw and case.dispatches == dispatches
    # The Launch card: after its grant is reserved, the Launch dispatches the same record.
    launched = updater.apply_or_continue(case.installation, expected_request_id=record["request_id"])
    assert launched["job"] == {"dispatch": "started"} and case.dispatches[len(dispatches):] == [record["request_id"]]
    _fail_once(monkeypatch, "git")
    with pytest.raises(RuntimeError, match="failure in git"):
        case.run_job()
    assert read_update(case.installation)["phase"] == "git"
    code, continued = _as_the_script_runs(case, monkeypatch, "continue", "--expected-request", record["request_id"])
    assert code == 0 and continued["update"]["request_id"] == record["request_id"]
    finished = case.run_job()
    assert (finished["request_id"], finished["phase"], finished["health_errors"]) == (record["request_id"], "done", {})


def test_continue_serves_a_start_nothing_dispatched(tmp_path, monkeypatch):
    from claudlobby import git_update as updater
    from claudlobby.git_update import UpdateStore
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch, home=tmp_path / "account")
    with UpdateStore(case.installation) as store:
        record = updater._prepare_update_locked(store, target=case.target, initialization=case.scope,
                                                prepare_only=True)
    assert record["phase"] == "quiesce" and record.get("job_dispatch") is None
    code, continued = _as_the_script_runs(case, monkeypatch, "continue", "--expected-request", record["request_id"])
    assert code == 0 and case.dispatches == [record["request_id"]]
    finished = case.run_job()
    assert (finished["request_id"], finished["phase"], finished["health_errors"]) == (record["request_id"], "done", {})


def test_a_done_record_with_health_errors_is_continued(tmp_path, monkeypatch):
    """A start whose restore fails for the lasting service is `done` with health errors: unfinished."""
    from claudlobby.git_update import UpdateError
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch, owner="on", home=tmp_path / "account")
    real, failed = operation.restore_consumer, []

    def restore(store, key, *args, **kwargs):
        if key == LASTING and not failed:
            failed.append(key)
            raise RuntimeError("fixture: the lasting service did not start")
        return real(store, key, *args, **kwargs)
    monkeypatch.setattr(operation, "restore_consumer", restore)
    finished = case.start()
    request = finished["request_id"]
    # Every other service was tried, so the schedules started all the same (#2737).
    assert finished["phase"] == "done" and list(finished["health_errors"]) == [LASTING]
    assert finished["health_errors"][LASTING].startswith("fixture:")
    timers = [key for key in finished["consumers"] if key.endswith(".timer")]
    assert timers and all(case.native.states[key].endswith(" active") for key in timers)
    later, _ = _recorded_source(case, tmp_path)
    script = _script()
    code, status = _as_the_script_runs(case, monkeypatch, "status", "--full", "--json")
    shown = case.installation.preflight()
    update = script.summary(status["update"])
    assert (update["kind"], update["phase"], update["failed"]) == ("start", "done", True)
    assert script.update_refusal(update, shown, shown, later, True) == "update_in_progress"
    assert script.continue_refusal(update, request) is None
    # The updater's own refusal, which a client could not read.
    with pytest.raises(UpdateError, match="continue the existing frozen target"):
        _as_the_script_runs(case, monkeypatch, "apply", later)
    code, continued = _as_the_script_runs(case, monkeypatch, "continue", "--expected-request", request)
    assert code == 0 and continued["update"]["request_id"] == request
    again = case.run_job()
    assert (again["request_id"], again["phase"], again["health_errors"]) == (request, "done", {})
    _code, status = _as_the_script_runs(case, monkeypatch, "status", "--full", "--json")
    assert script.continue_refusal(script.summary(status["update"]), request) == "nothing_to_continue"


@pytest.mark.parametrize("stage", ["untouched", "mid-cards"])
def test_a_prepared_computer_that_is_not_started_refuses(tmp_path, monkeypatch, stage):
    """No committed configuration: `host update apply Y` is refused at authorization, before any fetch.

    Known from code (update_entry.py authorizes against the committed
    configuration). Fork S2-R's lean decides what the product says: `needs_reset`.
    The fixture's authorization reads the same committed configuration.
    """
    from claudlobby.config_plan import PlanError
    from claudlobby.git_update import read_update
    from tests.no_team_start import Case
    case = Case(tmp_path, monkeypatch, home=tmp_path / "account")
    if stage == "untouched":
        for path in case.access.path.parent.glob(case.access.path.name + "*"):
            path.unlink()
        (case.root / "state/host-uid").unlink()
    later, receipt = _recorded_source(case, tmp_path)
    with pytest.raises(PlanError, match="effective configuration is missing"):
        _as_the_script_runs(case, monkeypatch, "apply", later)
    assert read_update(case.installation) is None and case.installation.preflight() == case.before
    assert (case.installation.directory / "preparation.json").read_bytes() == receipt
    assert not (case.installation.source / ".git/FETCH_HEAD").exists()
    assert _script().update_refusal(None, case.before, case.before, later, False) == "needs_reset"


def _two_bots(tmp_path):
    """A lead and a worker, both running; the worker's key sorts first."""
    data = record()
    for key, bot in (("a-worker", "worker"), ("bot", "lead")):
        (tmp_path / bot).mkdir()
        data["consumers"][key] = {"intent": {
            "manager": "Linux", "target": key, "scheduled": False, "phase": "bots",
            "installed": [{"path": str(tmp_path / (bot + ".service"))}],
            "bot_binding": [str(tmp_path / bot), bot, "/tmp/private"], "disposition": "running",
            "declaration": {"scope": "bot", "fleet": "example", "bot": bot}}}
    data["scope"] = _scope(data["consumers"])
    data["mission_edit"] = {"kind": "projects", "fleet": "example"}
    return data


def test_quiesce_tells_every_running_bot_first_and_stops_the_lead_before_its_team(tmp_path, monkeypatch):
    from claudlobby import planned_restart
    store = Store(_two_bots(tmp_path))
    events = []
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: {"fingerprint": "previous"})
    monkeypatch.setattr(operation, "read_rendered", lambda *_: SimpleNamespace(check_inputs=lambda: None))
    monkeypatch.setattr(operation, "_checkpoint", lambda *_args: None)
    monkeypatch.setattr(operation, "mark_session_gone", lambda *_args: True)
    monkeypatch.setattr(operation, "_fleets", lambda *_args: {
        "example": SimpleNamespace(fleet=SimpleNamespace(name="example", manager="lead"))})
    def quiet(store, key, adapter):
        # Both bots already carry the marker when the first one stops.
        markers = {bot: planned_restart.read_line(planned_restart.marker_path(tmp_path / bot))
                   for bot in ("lead", "worker")}
        events.append((key, sorted(bot for bot, marker in markers.items() if marker)))
        current = store.load()
        current["consumers"][key]["stop"] = "done"
        store.save(current)
    monkeypatch.setattr(operation, "quiesce_consumer", quiet)
    operation.quiesce_operation(store, SessionAdapter())
    order = [key for key, _ in events]
    assert order.index("bot") < order.index("a-worker"), "the lead stops before its team"
    assert all(marked == ["lead", "worker"] for _, marked in events)
    marker = planned_restart.read_line(planned_restart.marker_path(tmp_path / "worker"))
    assert (marker["by"], marker["reason"], marker["request_id"]) == ("update", "projects change", "original")


@pytest.mark.parametrize("failed_bot", [None, "a-worker", "bot", "lost-during-restore", "stopped-after-loss"])
def test_restore_clears_markers_delivers_held_and_tells_the_lead_once(tmp_path, monkeypatch, failed_bot):
    from claudlobby import planned_restart
    data = _two_bots(tmp_path)
    data.update(phase="restore", config_committed=True)
    for bot in ("lead", "worker"):
        planned_restart.write_marker(tmp_path / bot, request_id="original", reason="projects change")
    store = Store(data)
    store.root = tmp_path
    queue = tmp_path / planned_restart.HELD
    queue.mkdir(parents=True, mode=0o700)
    (queue / "held.json").write_text("{}")
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: data["candidate_config"])
    stopped = failed_bot == "stopped-after-loss"
    lost = stopped or failed_bot == "lost-during-restore"
    blocked = {failed_bot, "timer"} if failed_bot and not lost else set()
    def restore(store, key, *_, **__):
        if key in blocked:
            raise UpdateError("restore pending")
        current = store.load()
        current["consumers"][key]["restore"] = "done"
        store.save(current)
    monkeypatch.setattr(operation, "restore_consumer", restore)
    monkeypatch.setattr(operation, "_fleets", lambda *_args: {
        "example": SimpleNamespace(fleet=SimpleNamespace(name="example", manager="lead"))})
    seen, notices = [], []
    def deliver(root, package, consumed=None, checkpoint=None):
        seen.append([planned_restart.marker_path(tmp_path / bot).exists() for bot in ("lead", "worker")])
        recipient = "lead" if stopped else "worker"
        return {"example": {"delivered": [recipient, recipient], "undelivered": []}}
    monkeypatch.setattr(planned_restart, "deliver_held", deliver)
    monkeypatch.setattr(operation, "_notify_lead",
                        lambda context, package, notice, request_id: notices.append(
                            (context.fleet.name, context.fleet.manager, notice)))
    class Sessions(SessionAdapter):
        absent = None

        def unit_state(self, file, target):
            assert stopped and target == "a-worker"
            return ("not-found", "not-found", "inactive")

        def session_state(self, *args):
            self.answer = "absent" if args[-1] == self.absent else "ready"
            return super().session_state(*args)

    sessions = Sessions()
    if lost:
        sessions.absent = "a-worker"
    result = operation.restore_operation(store, sessions)
    if lost:
        assert set(result["health_errors"]) == {"a-worker"}
        assert not seen and not notices and not result.get("restarted_notified")
        if stopped:
            from claudlobby.stop_record import write_stop
            write_stop(tmp_path / "worker", by="operator", reason=None, request_id="stop")
            # A written stop alone is not proof that the unit has gone.
            unit = tmp_path / "worker.service"
            unit.touch()
            assert set(operation.restore_operation(store, sessions)["health_errors"]) == {"a-worker"}
            assert not seen and not notices
            unit.unlink()
        else:
            sessions.absent = None
        result = operation.restore_operation(store, sessions)
        if stopped:
            assert result["consumers"]["a-worker"]["stop_asked"] and not result["health_errors"]
    elif failed_bot:
        assert result["phase"] == "done" and set(result["health_errors"]) == blocked
        assert not result.get("restarted_notified") and not seen and not notices
        assert all(planned_restart.marker_path(tmp_path / bot).exists() for bot in ("lead", "worker"))
        # The other bot lost its session after its successful restore was saved.
        blocked.remove(failed_bot)
        sessions.absent = "bot" if failed_bot == "a-worker" else "a-worker"
        result = operation.restore_operation(store, sessions)
        assert set(result["health_errors"]) == {sessions.absent, "timer"}
        assert not result.get("restarted_notified") and not seen and not notices
        assert all(planned_restart.marker_path(tmp_path / bot).exists() for bot in ("lead", "worker"))
        # The same update continues. A timer still pending must not keep the team waiting.
        sessions.absent = None
        sessions.calls.clear()
        result = operation.restore_operation(store, sessions)
        assert sorted(args[-1] for _, args in sessions.calls) == ["a-worker", "bot"]
        assert set(result["health_errors"]) == {"timer"}
    assert result["phase"] == "done" and result["restarted_notified"]
    assert seen == [[False, False]], "markers are cleared before anything held is sent again"
    assert notices == [("example", "lead", "Your team restarted for the projects change and is back. "
                        "2 messages sent during the restart reached their teammates. Carry on with your work.")]
    # A later pass, including timer recovery, neither redelivers nor notifies again.
    blocked.clear()
    done = operation.restore_operation(store, None)
    assert done["request_id"] == "original" and not done["health_errors"]
    assert len(seen) == 1 and len(notices) == 1


@pytest.mark.parametrize("active", [False, True])
def test_marker_cleanup_failure_holds_only_an_active_restart(tmp_path, monkeypatch, active):
    from claudlobby import planned_restart
    data = _two_bots(tmp_path)
    data.update(phase="restore", config_committed=True)
    for item in data["consumers"].values():
        item["restore"] = "done"
    data["consumers"]["a-worker"]["restore"] = "files"
    store = Store(data)
    store.root = tmp_path
    notices = []
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: data["candidate_config"])
    monkeypatch.setattr(operation, "_fleets", lambda *_: {
        "example": SimpleNamespace(fleet=SimpleNamespace(name="example", manager="lead"))})
    monkeypatch.setattr(operation, "_notify_lead", lambda context, package, body, request: notices.append(body))
    def fail(*args, **kwargs):
        raise UpdateError("start failed")
    def denied(*args):
        raise PermissionError("marker could not be removed")
    monkeypatch.setattr(operation, "restore_consumer", fail)
    monkeypatch.setattr(planned_restart, "clear_marker", denied)
    if active:
        (tmp_path / "state").mkdir()
        (tmp_path / "state/update.json").write_text(json.dumps(data))
        planned_restart.write_marker(tmp_path / "worker", request_id="original", reason="projects change")
        with pytest.raises(PermissionError):
            operation.restore_operation(store, SessionAdapter())
        assert not notices and store.record["phase"] == "restore"
    else:
        done = operation.restore_operation(store, SessionAdapter())
        assert done["phase"] == "done" and set(done["health_errors"]) == {"a-worker"}
        assert len(notices) == 1 and "worker" in notices[0]


@pytest.mark.parametrize("missing", [False, True, "stays"])
def test_interrupted_notice_keeps_original_counts_and_reserves_only_its_fleet(tmp_path, monkeypatch, missing):
    from claudlobby import planned_restart
    data = _two_bots(tmp_path)
    data.update(phase="done", config_committed=True, health_errors={"bot": "not ready"})
    data["consumers"]["a-worker"]["intent"]["declaration"]["fleet"] = "first"
    data["consumers"]["bot"]["intent"]["declaration"]["fleet"] = "second"
    if missing == "stays":
        data["stays"] = {"sender": deepcopy(data["consumers"]["bot"])}
        data["consumers"]["bot"]["intent"]["declaration"]["fleet"] = "first"
    data["scope"] = _scope(data["consumers"])
    for key, item in data["consumers"].items():
        item["restore"] = "pending" if key == "bot" else "done"
    data["consumers"]["bot"]["restore_error"] = data["health_errors"]["bot"]
    store = Store(data)
    store.root = tmp_path
    queue = tmp_path / planned_restart.HELD
    queue.mkdir(parents=True, mode=0o700)
    (queue / "held.json").write_text("{}")
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: data["candidate_config"])
    def team(name):
        return SimpleNamespace(fleet=SimpleNamespace(name=name, manager="lead"))

    resolved = {"first": team("first")}
    if not missing:
        resolved["second"] = team("second")
    monkeypatch.setattr(operation, "_fleets", lambda *_: resolved)
    drains, notices = [], []

    def restore(store, key, *_, **__):
        assert key == "bot"
        current = store.load()
        current["consumers"][key]["restore"] = "done"
        store.save(current)

    def deliver(*_):
        drains.append(True)
        report = {fleet: {"delivered": ["worker"], "undelivered": []} for fleet in ("first", "second")}
        if missing == "stays":
            report["second"] = {"delivered": [], "undelivered": ["worker"]}
        return report

    class Cut(BaseException):
        pass

    def notify(fleet, package, body, request_id):
        notices.append((fleet.fleet.name, body, request_id))
        if fleet.fleet.name == "first":
            raise Cut()
        return "submitted"

    monkeypatch.setattr(operation, "restore_consumer", restore)
    monkeypatch.setattr(planned_restart, "deliver_held", deliver)
    monkeypatch.setattr(operation, "_notify_lead", notify)
    with pytest.raises(Cut):
        operation.restore_operation(store, SessionAdapter())
    interrupted = store.load()
    assert interrupted["phase"] != "done" or interrupted["health_errors"]
    resolved["second"] = team("second")
    done = operation.restore_operation(store, SessionAdapter())
    body = planned_restart.lead_notice(1, 0, reason="projects change")
    second = planned_restart.lead_notice(0, 1, reason="projects change", bots=[]) if missing == "stays" else body
    assert notices == [("first", body, "original"), ("second", second, "original")]
    assert drains == [True]
    assert done["restarted_notified"] and not done["health_errors"]
    expected = {"message": body, "delivered": 1, "undelivered": 0}
    sender = {"message": second, "delivered": 0, "undelivered": 1} if missing == "stays" else expected
    assert done["restart_notices"] == {"first": dict(expected, status="unknown"),
                                       "second": dict(sender, status="submitted")}


# The `.env` levels during an update (#3401): their on/off switches are what a render was made with, and
# nothing else in them is part of an update. The real levels are read, and the comparison runs as on a
# computer: `update_entry.main` of the checkout that rendered, in a process of its own.

_REAL_LEVELS = env_tiers.read_tiers


def _reads_the_levels(monkeypatch):
    from claudlobby import git_update as updater
    changed = updater._changed_switches

    def compared(installation, fingerprint, *, source, python, timeout=None):
        return changed(installation, fingerprint, source=source, python=Path(sys.executable), timeout=timeout)
    monkeypatch.setattr(updater, "_changed_switches", compared)
    monkeypatch.setattr(updater, "_STAGE_IMPORT", STAGE)
    monkeypatch.setattr(env_tiers, "read_tiers", _REAL_LEVELS)


def _switched_team(tmp_path, monkeypatch, *said):
    """A computer whose team `web-app` runs with these switches beside a made-up key, and its team level."""
    from tests.test_update_addition import _boots_again, _computer
    case = _computer(tmp_path, monkeypatch)
    _reads_the_levels(monkeypatch)
    level = _env(case.root / "local/web-app/.env", *said)
    _boots_again(case)
    case.trace.clear()
    return case, level


def _after(case, monkeypatch, **acts):
    """Run `acts[stage]` once that stage has run, each time it runs; `retire_render` for `retire-render`."""
    from claudlobby import git_update as updater

    def stage(store, name, **kwargs):
        result = case.stage(store, name, **kwargs)
        acts.get(name.replace("-", "_"), lambda: None)()
        return result
    monkeypatch.setattr(updater, "_application_stage", stage)


def _recorded_switches(case, record):
    from claudlobby.config_plan import read_rendered
    return read_rendered(case.root, record["config_fingerprint"]).effects["switches"]


def _said(case):
    """What `host update status` says of the switches, or None."""
    from claudlobby import git_update as updater
    view = updater._status(case.installation, "status")
    assert view["update"]["phase"] and view["read_only"] is True
    return view.get("switches", {}).get("message")


def _holding_the_key(case):
    """Every file of this computer that holds the made-up key, the `.env` levels aside."""
    return [path for top in (case.root, case.installation.directory, case.directory) for path in top.rglob("*")
            if path.is_file() and not path.is_symlink() and path.name != ".env" and FAKE_KEY.encode() in path.read_bytes()]


def test_a_switch_changed_before_approval_is_rendered_again_by_the_same_run(tmp_path, monkeypatch, capsys):
    """However often it changes: the run goes on once its render says what the levels say."""
    from claudlobby import git_update as updater
    case, level = _switched_team(tmp_path, monkeypatch, "SESSION_EXPORT_ENABLED=0")
    later, renders = case.add_target(), []

    def rendered():
        renders.append(updater.read_update(case.installation)["candidate_render"])
        if len(renders) <= 3:
            _env(level, f"SESSION_EXPORT_ENABLED={len(renders) % 2}")
    _after(case, monkeypatch, render=rendered)
    capsys.readouterr()
    record = updater.apply_or_continue(case.installation, target=later)["update"]
    assert (record["phase"], record["finalized"]) == ("quiesce", True) and "stage_error" not in record
    assert len(renders) == 4 and record["config_fingerprint"] == renders[-1]
    assert _recorded_switches(case, record)["fleets"]["web-app"]["SESSION_EXPORT_ENABLED"] == "1"
    told = capsys.readouterr().err
    assert told.count(": rendering again") == 3 and FAKE_KEY not in told
    assert f"update: SESSION_EXPORT_ENABLED for team web-app was 0 and is now 1 in {level}: rendering again" in told
    assert case.run_job()["phase"] == "done" and _said(case) is None


def test_a_switch_changed_while_the_team_is_stopped_is_left_to_the_next_update(tmp_path, monkeypatch):
    """The approved contents are published, the team is up again, and status names the switch. It changes right after
    the stop, so every later stage runs with it changed; none of them compares it."""
    from claudlobby import git_update as updater
    case, level = _switched_team(tmp_path, monkeypatch, "SESSION_EXPORT_ENABLED=1")
    bot = next(key for key in case.native.states if key.endswith(".engineer.service"))
    unit = next(case.directory.glob("*session-export.service"))
    later, seen = case.add_target(), []

    def changed():
        seen.append(case.native.states[bot])
        _env(level, "SESSION_EXPORT_ENABLED=0")
    _after(case, monkeypatch, quiesce=changed)
    done = case.update(later)
    assert len(seen) == 1 and seen[0].endswith(" inactive")
    assert (done["phase"], done["health_errors"], case.trace.count("render")) == ("done", {}, 1)
    assert case.native.states[bot].endswith(" active")
    assert all(item["restore"] == "done" for item in done["consumers"].values())
    assert "SESSION_EXPORT_ENABLED=1" in unit.read_text()
    assert _said(case) == (f"SESSION_EXPORT_ENABLED for team web-app was 1 and is now 0 in {level}. This configuration "
                           "keeps what it was approved with. The next update uses the change.")
    monkeypatch.setattr(updater, "_application_stage", case.stage)
    assert case.update(case.add_target("The one after"))["phase"] == "done"
    assert "SESSION_EXPORT_ENABLED=0" in unit.read_text() and _said(case) is None


def test_an_env_file_that_changes_between_the_start_and_the_first_stop_is_no_changed_file(tmp_path, monkeypatch):
    """A key saved, a key removed, a new file and a switch. Any other file the update was prepared from is named there,
    and `apply` closes the update for it (tests/test_update_changed_file.py). Each change alone, and a file that cannot
    be opened: tests/test_config_staging.py, `test_a_key_or_a_level_file_that_changes_after_the_render_is_no_input`."""
    from claudlobby import git_update as updater
    case, level = _switched_team(tmp_path, monkeypatch, "SESSION_EXPORT_ENABLED=1")
    started = updater.apply_or_continue(case.installation, target=case.add_target())["update"]
    level.write_text("export SESSION_EXPORT_ENABLED=0\nexport ANOTHER_KEY=made-up\n")
    _env(case.root / "local/web-app/runtime/bots/engineer/.env")
    noted = []
    _after(case, monkeypatch, check_inputs=lambda: noted.append(updater.read_update(case.installation).get("changed_input")))
    with updater.UpdateStore(case.installation) as store:  # as `continue` looks, and then the job itself
        updater._application_stage(store, "check-inputs")
    done = case.run_job()
    assert noted == [None] and done.get("changed_input") is None
    assert (done["request_id"], done["phase"], done["health_errors"]) == (started["request_id"], "done", {})
    assert not (case.root / "state/closed-updates").exists()
    assert _said(case) == (f"SESSION_EXPORT_ENABLED for team web-app was 1 and is now 0 in {level}. This configuration "
                           "keeps what it was approved with. The next update uses the change.")


def test_a_key_changed_at_any_moment_of_an_update_is_no_part_of_it(tmp_path, monkeypatch, capsys):
    """Saved, replaced, removed, in a new level file or an unreadable one, the stop and the start of the
    team included: one render, no refusal, and the key is in nothing the update keeps or says."""
    case, level = _switched_team(tmp_path, monkeypatch)
    root, bot = case.root / ".env", next((case.root / "local/web-app/runtime/bots").iterdir()) / ".env"
    seen = []

    def act(name, change):
        return lambda: (seen.append(name), change())
    _after(case, monkeypatch, **{name: act(name, change) for name, change in {
        "authorize": lambda: _env(root),
        "retire_render": lambda: _write(level, "export EXAMPLE_API_KEY=another-one\n"),
        "render": lambda: (_env(level), root.unlink()),
        "connectors": lambda: _env(bot),
        "prepare": lambda: (level.unlink(), _env(root), root.chmod(0)),
        "quiesce": lambda: (root.unlink(), bot.unlink()),
        "quiet": lambda: _env(level),
        "publish": lambda: level.chmod(0),
        "restore": lambda: _env(bot)}.items()})
    capsys.readouterr()
    done = case.update(case.add_target())
    assert (done["phase"], done["health_errors"]) == ("done", {})
    assert set(seen) == {"authorize", "retire_render", "render", "connectors", "prepare", "quiesce", "quiet",
                         "publish", "restore"}
    assert case.trace.count("render") == 1 and all(item["restore"] == "done" for item in done["consumers"].values())
    assert _holding_the_key(case) == []
    told = capsys.readouterr()
    assert FAKE_KEY not in told.err + told.out + json.dumps(done)


@pytest.mark.parametrize("reason", ["not text", "not text from the start"])
def test_switches_that_cannot_be_compared_stop_no_update_and_no_status(tmp_path, monkeypatch, capsys, reason):
    """The run says why once and goes on with the render it has, and status shows the rest. A checkout from before the
    comparison: tests/test_git_update.py, `test_a_checkout_that_cannot_compare_the_switches_stops_nothing`."""
    case, level = _switched_team(tmp_path, monkeypatch, "SESSION_EXPORT_ENABLED=1")
    why = f"{level} is not text (line 3)"
    if reason == "not text":
        _after(case, monkeypatch, connectors=lambda: level.write_bytes(level.read_bytes() + b"\xff\n"))
    else:  # a team's own, which the render's checks read too
        level.write_bytes(level.read_bytes() + b"\xff\n")
    capsys.readouterr()
    assert case.update(case.add_target())["phase"] == "done"
    # Each is the whole line: nothing of what the file holds.
    [told] = [line for line in capsys.readouterr().err.splitlines() if "could not be compared" in line]
    assert told == ("update: the switches in the .env files could not be compared with this render, so the update goes "
                    f"on with it as it is: {why}")
    assert case.trace.count("render") == 1
    assert _said(case) == f"The switches in the .env files could not be compared with this configuration: {why}"


def _command(case, monkeypatch, capsys, *argv):
    """`claudlobby host update <argv>` as its entry runs it: (exit code, what it printed to a person)."""
    from claudlobby import git_update as updater
    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(updater, "__file__", str(case.installation.bin / "claudlobby-update"))
        code = updater._entry(["--root", str(case.root), "host", "update", *argv])
    return code, capsys.readouterr().err


def _unopened(level):
    return (f"{level} cannot be opened (Permission denied), and a bot that reads it cannot start until it can: "
            "make it readable again")


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any file")
@pytest.mark.parametrize("whose", ["team", "bot"])
def test_a_level_that_cannot_be_opened_stops_an_update_while_every_bot_runs(tmp_path, monkeypatch, capsys, whose):
    """The bots it would stop could not start again. `apply` and `status` each name the file and what to do, and
    `apply` goes in once that is done."""
    from claudlobby import git_update as updater
    case, level = _switched_team(tmp_path, monkeypatch)
    if whose == "bot":
        level = _env(case.root / "local/web-app/runtime/bots/engineer/.env")
    closes, before = [level], dict(case.native.states)
    assert sum(state.endswith(" active") for state in before.values()) > 2

    def stage(store, name, **options):
        if name == "render" and not os.access(level, os.R_OK):  # as on a computer: in a process of its own
            case.trace.append(name)
            return _real_stage(store, name, source=options["source"], python=Path(sys.executable))
        result = case.stage(store, name, **options)
        if name == "connectors" and closes:
            closes.pop().chmod(0)  # after the first render, before the comparison
        return result
    monkeypatch.setattr(updater, "_application_stage", stage)
    later, _ = _recorded_source(case, tmp_path)
    earlier = updater.read_update(case.installation)["request_id"]
    said = (f"The update to {later} was refused while it was being prepared: {_unopened(level)}. Nothing was stopped, "
            "and the update was closed. Once that is put right, run host update apply."
            ).replace(str(case.root), "<data root>")
    for renders in (2, 1):
        case.trace.clear()
        code, told = _command(case, monkeypatch, capsys, "apply", later)
        assert (code, case.trace.count("render")) == (6, renders)
        assert told == ("update: a .env file cannot be opened: rendering again\n" * (renders - 1)
                        + f"claudlobby update: {said}\n")
        record = updater.read_update(case.installation)
        assert (record["phase"], record["request_id"]) == ("done", earlier)
        assert "quiesce" not in case.trace and case.native.states == before
        assert updater._status(case.installation, "status")["closed"]["message"].endswith(f": {said}")
    level.chmod(0o600)
    assert _command(case, monkeypatch, capsys, "apply", later) == (
        0, "update: the check of the configuration has 1 warning, and it is not new since the last update. "
           "To read it: claudlobby --fleet web-app config validate\n")
    done = case.run_job()
    assert (done["phase"], done["health_errors"], done["target"]) == ("done", {}, later)
    assert _said(case) is None


def _starts_as_a_computer_does(case, monkeypatch, level):
    """The unit manager of a computer whose bots read `level`: start-bot.sh exits 1 while it cannot open it, and
    the manager starts it again and again, as each bot's own unit says. Returns the bots' units."""
    bots = {next(folder.glob("*.service")).name: folder
            for folder in (case.root / "local/web-app/runtime/bots").iterdir()}
    for unit, folder in bots.items():
        assert "\nRestart=on-failure\n" in (folder / unit).read_text()
    asked, call = set(), case.native.call

    def answers(function, *args, **options):
        unit = next((unit for unit, folder in bots.items() if unit in args or str(folder) in args), None)
        if unit is None:
            return call(function, *args, **options)
        if function in {"svc_activation_resume", "svc_activation_start"}:
            asked.add(unit)
        if not os.access(level, os.R_OK):
            if function in {"svc_activation_resume", "svc_activation_start", "svc_activation_bot_ready"}:
                if case.native.states[unit].startswith("masked"):
                    case.native.states[unit] = "enabled loaded inactive"
                return SimpleNamespace(returncode=1, stdout="", stderr="start-bot.sh exited 1")
        elif unit in asked and not case.native.states[unit].startswith("not-found"):  # a stop took that one away
            case.native.states[unit] = "enabled loaded active"
        return call(function, *args, **options)
    monkeypatch.setattr(case.native, "call", answers)
    return sorted(bots)


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any file")
@pytest.mark.parametrize("ended", ["done", "restore"])
def test_a_bot_that_an_unopened_level_keeps_down_starts_with_the_command_status_names(tmp_path, monkeypatch, capsys,
                                                                                    ended):
    """After its approval an update never refuses for such a file. It ends with the team down, or a run stops in
    `restore` before it came to any bot; either way `status` names the file and what brings the team back."""
    from claudlobby import git_update as updater
    case, level = _switched_team(tmp_path, monkeypatch)
    bots, cut = _starts_as_a_computer_does(case, monkeypatch, level), [ended == "restore"]

    def stage(store, name, **options):
        if name == "restore" and cut[0]:
            cut[0] = False
            store.save({**store.load(), "stage_error": {"stage": name, "detail": "the run was cut"}})
            raise UpdateError("the run was cut")
        result = case.stage(store, name, **options)
        if name == "publish":
            level.chmod(0)
        return result
    monkeypatch.setattr(updater, "_application_stage", stage)

    def up():
        return [unit for unit in bots if case.native.states[unit].endswith(" active")]
    assert up() == bots
    if ended == "restore":
        with pytest.raises(UpdateError, match="the run was cut"):
            case.update(case.add_target())
    else:
        done = case.update(case.add_target())
        assert done["phase"] == "done" and set(bots) <= set(done["health_errors"])
    assert up() == [] and case.trace.count("render") == 1
    assert _said(case) == f"{_unopened(level)}, then: claudlobby host update continue"
    if ended == "done":  # not while the file is still shut
        assert _command(case, monkeypatch, capsys, "continue")[0] == 0
        assert set(bots) <= set(case.run_job()["health_errors"]) and up() == []
    named = _said(case).rpartition("then: claudlobby host update ")[2]
    level.chmod(0o600)
    assert _command(case, monkeypatch, capsys, *named.split())[0] == 0
    done = case.run_job()
    assert (done["phase"], done["health_errors"], up()) == ("done", {}, bots)
    assert all(item["restore"] == "done" for item in done["consumers"].values()) and _said(case) is None
    # A finished update has nothing to continue: the file alone is what is left to mend.
    level.chmod(0)
    assert _said(case) == f"{_unopened(level)}."


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any file")
@pytest.mark.parametrize("stopped", ["while the update prepared", "after it did not come back"])
def test_a_stopped_bot_is_no_failure_of_an_unopened_level_and_stays_down(tmp_path, monkeypatch, capsys, stopped):
    """`status` names the file and what brings the others back, never a start of the one that somebody stopped."""
    from claudlobby import git_update as updater
    from claudlobby.stop_record import read_stop, write_stop
    case, level = _switched_team(tmp_path, monkeypatch)
    bots = _starts_as_a_computer_does(case, monkeypatch, level)
    gone, *others = bots
    folder = next((case.root / "local/web-app/runtime/bots").glob(f"*/{gone}")).parent

    def stop():  # what `bot stop` leaves
        (case.directory / gone).unlink()
        case.native.states[gone] = "not-found not-found inactive"
        write_stop(folder, by="operator", reason=None, request_id="one")

    def stage(store, name, **options):
        result = case.stage(store, name, **options)
        if name == "prepare" and stopped == "while the update prepared":
            stop()
        if name == "publish":
            level.chmod(0)
        return result
    monkeypatch.setattr(updater, "_application_stage", stage)

    def failed(record):
        return sorted(set(bots) & set(record["health_errors"]))
    done = case.update(case.add_target())
    assert done["phase"] == "done" and failed(done) == (others if read_stop(folder) else bots)
    if read_stop(folder) is None:
        stop()
    assert _said(case) == f"{_unopened(level)}, then: claudlobby host update continue"
    assert _command(case, monkeypatch, capsys, "continue")[0] == 0 and failed(case.run_job()) == others
    level.chmod(0o600)
    assert _command(case, monkeypatch, capsys, "continue")[0] == 0
    done = case.run_job()
    assert (done["phase"], done["health_errors"], _said(case)) == ("done", {}, None)
    assert [unit for unit in bots if case.native.states[unit].endswith(" active")] == others
    assert read_stop(folder) is not None and not (case.directory / gone).exists()


def _as_the_older_version(patch, *levels):
    """Render as the version before this one did: each `.env` level an input, and no switches recorded."""
    from claudlobby import git_update as updater
    from claudlobby.config_plan import ConfigPlanBuilder
    freeze = ConfigPlanBuilder.freeze

    def older(builder, revision):
        del builder.effects["switches"]
        for level in levels:
            builder.input(level)
        return freeze(builder, revision)
    patch.setattr(ConfigPlanBuilder, "freeze", older)
    patch.setattr(updater, "_switch_moved", lambda *_args, **_kwargs: False)


def test_an_approved_update_of_the_older_version_goes_on_past_a_changed_env_file(tmp_path, monkeypatch):
    """Its plan lists the `.env` files; nothing after its approval refuses because of them. They change right after it,
    when the run is cut off: both places that look at the inputs from there on, the prepare stage of `continue` and the
    stop, see them changed. They change again while the team is stopped, and once more before it starts."""
    from claudlobby import git_update as updater
    from claudlobby.config_plan import RenderedConfiguration, path_state
    case, level = _switched_team(tmp_path, monkeypatch, "SESSION_EXPORT_ENABLED=1")
    root, later = case.root / ".env", case.add_target()
    finalize, check, looked = updater.UpdateStore.finalize_prepare, RenderedConfiguration.check_inputs, []

    def cut(*args, **kwargs):
        finalize(*args, **kwargs)
        raise InterruptedError("cut")
    with monkeypatch.context() as patch:
        _as_the_older_version(patch, level, root)
        patch.setattr(updater.UpdateStore, "finalize_prepare", cut)
        with pytest.raises(InterruptedError, match="cut"):
            updater.apply_or_continue(case.installation, target=later)
    record = updater.read_update(case.installation)
    assert (record["phase"], record["finalized"]) == ("prepare", True)

    def looks(rendered):
        looked.append((case.trace[-1], [key for key, was in rendered.inputs.items()
                                        if path_state(Path(key), source=was["follow_links"]) != was["state"]]))
        return check(rendered)
    _env(level, "SESSION_EXPORT_ENABLED=0")
    _env(root)
    _after(case, monkeypatch, quiesce=level.unlink, publish=lambda: _env(level, "SESSION_EXPORT_ENABLED=0"))
    with monkeypatch.context() as patch:
        patch.setattr(RenderedConfiguration, "check_inputs", looks)
        assert updater.apply_or_continue(case.installation)["job"] == {"dispatch": "started"}
        done = case.run_job()
    assert {stage for stage, _ in looked} == {"prepare", "quiesce"}
    assert all(sorted(changed) == sorted(map(str, (level, root))) for _, changed in looked)
    assert (done["phase"], done["health_errors"]) == ("done", {})
    assert (done["request_id"], done["config_fingerprint"]) == (record["request_id"], record["config_fingerprint"])
    assert _said(case) is None  # it recorded no switches to compare
    monkeypatch.setattr(updater, "_application_stage", case.stage)
    after = case.update(case.add_target("The one after"))
    assert after["phase"] == "done"
    assert _recorded_switches(case, after)["fleets"]["web-app"]["SESSION_EXPORT_ENABLED"] == "0"


def test_a_preparation_of_the_older_version_that_stopped_is_retired_and_rendered_afresh(tmp_path, monkeypatch):
    """Nothing consented to it, so its own checks are not needed: the levels are read again as they are."""
    from claudlobby import git_update as updater
    case, level = _switched_team(tmp_path, monkeypatch, "SESSION_EXPORT_ENABLED=1")
    later = case.add_target()
    with monkeypatch.context() as patch:
        _as_the_older_version(patch, level)
        patch.setattr(updater, "prepare_application_operation",
                      lambda *_args, **_kwargs: (_ for _ in ()).throw(InterruptedError("cut")))
        with pytest.raises(InterruptedError, match="cut"):
            updater.apply_or_continue(case.installation, target=later)
    older = updater.read_update(case.installation)
    assert updater.unconsented_candidate(older) and older["candidate_render"]
    _env(level, "SESSION_EXPORT_ENABLED=0")
    case.trace.clear()
    record = updater.apply_or_continue(case.installation)["update"]
    assert case.trace == ["authorize", "retire-render", "render", "connectors", "prepare"]
    assert record["request_id"] == older["request_id"] and record["config_fingerprint"] != older["candidate_render"]
    assert _recorded_switches(case, record)["fleets"]["web-app"]["SESSION_EXPORT_ENABLED"] == "0"
    assert case.run_job()["phase"] == "done"
