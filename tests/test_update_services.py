"""Focused filesystem recovery and no-repeat native effect contracts."""
import base64
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import leave_alone
from claudlobby import update_services as services
from claudlobby.git_update import UpdateError


class Store:
    def __init__(self, tmp_path, intent):
        self.root, self.work = tmp_path, tmp_path / "update-work"
        self.record = {"consumers": {intent["target"]: {"intent": intent}},
                       "scope": services.consumer_scope([intent]), "quiet": {}}
        self.history = []

    def _assert_locked(self):
        pass

    def load(self):
        return deepcopy(self.record)

    def save(self, value):
        self.record = deepcopy(value)
        self.history.append(deepcopy(value))


class Native:
    def __init__(self):
        self.calls = []
        self.state = "disabled loaded inactive"
        self.fail_pause = False
        self.fail_resume = False
        self.session = "absent"

    def call(self, function, *args, timeout=30):
        self.calls.append((function, args))
        if function == "svc_activation_pause":
            if self.fail_pause:
                raise TimeoutError()
            # The real pause resets only a failed timer or a timer-owned or bot-owned service, so a plain
            # service still failed or activating after the stop does not settle.
            if (len(args) == 4 and not args[1].endswith(".timer")
                    and self.state.split()[-1] in {"failed", "activating"}):
                return SimpleNamespace(returncode=3, stdout="", stderr="did not settle after stop")
            self.state = "masked-runtime masked inactive"
        if function == "svc_activation_resume":
            if self.fail_resume:
                raise TimeoutError()
            self.state = args[2]
        output = self.state if function in {"svc_activation_snapshot", "svc_inventory_state"} else ""
        if function == "svc_activation_quiet":
            output = "inactive\tcgroup-empty" if self.state.endswith(" inactive") else "unknown"
        if function == "svc_bot_session_observe":
            output = self.session
        return SimpleNamespace(returncode=0, stdout=output, stderr="")


def intent(tmp_path):
    generated = tmp_path / "generated.service"
    installed = tmp_path / "example.service"
    generated.write_bytes(b"[Service]\nExecStart=/bin/true\n")
    installed.write_bytes(generated.read_bytes())
    def snapshot(path):
        return {"path": str(path), "resolved": str(path), "mode": path.stat().st_mode & 0o777,
                "link": None, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "content": {"base64": base64.b64encode(path.read_bytes()).decode()}}
    return {"target": installed.name, "manager": "Linux", "installed": [snapshot(installed)],
            "generated": snapshot(generated), "scheduled": False, "bot_binding": None,
            "disposition": "resident", "saved_native": "disabled loaded inactive",
            "restore_native": "disabled loaded inactive", "properties": [],
            "declaration": {"source": str(generated), "working_directory": str(tmp_path),
                            "scope": "host", "environment": []}}


def declarations(monkeypatch, row):
    monkeypatch.setattr(services, "current_git_declarations", lambda *_: [SimpleNamespace(
        source=Path(row["declaration"]["source"]), working_directory=Path(row["declaration"]["working_directory"]))])


def test_parks_exact_file_before_pause_and_restores_disabled_inactive(tmp_path, monkeypatch):
    row = intent(tmp_path)
    store, native = Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    services.quiesce_consumer(store, row["target"], native)
    assert not Path(services._file(row)).exists()
    assert services._park_path(store, row).read_bytes() == Path(row["generated"]["path"]).read_bytes()
    assert store.record["consumers"][row["target"]]["stop"] == "done"
    services.restore_consumer(store, row["target"], native, {})
    assert Path(services._file(row)).is_file()
    assert native.state == "disabled loaded inactive"
    assert store.record["consumers"][row["target"]]["restore"] == "done"


@pytest.mark.parametrize("legacy", [False, True])
def test_repeated_updates_park_the_same_regular_definition_independently(tmp_path, monkeypatch, legacy):
    row = intent(tmp_path)
    declarations(monkeypatch, row)
    key = row["target"]
    native = Native()
    previous_id = "00000000-0000-4000-8000-000000000001"
    previous_row, = services.bind_native_parking(
        [row], previous_id, frozen_scope=services.consumer_scope([row]) if legacy else None,
    )
    previous = Store(tmp_path, previous_row)
    services.quiesce_consumer(previous, key, native)
    services.restore_consumer(previous, key, native, {})
    assert previous.record["consumers"][key]["restore"] == "done"
    old_slot = services._park_path(previous, previous_row)

    current_id = "00000000-0000-4000-8000-000000000002"
    current_row, = services.bind_native_parking([row], current_id)
    current = Store(tmp_path, current_row)
    services.quiesce_consumer(current, key, native)
    services.restore_consumer(current, key, native, {})
    assert current.record["consumers"][key]["restore"] == "done"
    assert services._park_path(current, current_row) != old_slot
    assert old_slot.read_bytes() == Path(services._file(row)).read_bytes()


def test_binding_reconstructs_finalized_scope_before_consumers_are_saved(tmp_path):
    row = intent(tmp_path)
    request_id = "00000000-0000-4000-8000-000000000001"
    newly_bound = services.bind_native_parking([row], request_id)
    assert newly_bound[0]["parking_request"] == request_id
    frozen_scope = services.consumer_scope(newly_bound)
    assert services.bind_native_parking([row], request_id, frozen_scope=frozen_scope) == newly_bound
    legacy_scope = services.consumer_scope([row])
    assert services.bind_native_parking([row], request_id, frozen_scope=legacy_scope) == [row]


def test_retirement_preserves_pending_legacy_and_foreign_nodes(tmp_path, monkeypatch):
    request_id = "00000000-0000-4000-8000-000000000001"
    row = dict(intent(tmp_path), parking_request=request_id)
    declarations(monkeypatch, row)
    key = row["target"]
    store, native = Store(tmp_path, row), Native()
    store.record["request_id"] = request_id
    services.quiesce_consumer(store, key, native)
    parked = services._park_path(store, row)
    before = parked.read_bytes()
    services.retire_native_parking(store, store.record)
    assert parked.read_bytes() == before

    services.restore_consumer(store, key, native, {})
    store.record.update(phase="done", health_errors={}, maintenance=False, config_committed=True)
    legacy = services._park_path(store, {key: value for key, value in row.items() if key != "parking_request"})
    legacy.write_bytes(before)
    services.retire_native_parking(store, {key: value for key, value in store.record.items() if key != "consumers"})
    assert legacy.read_bytes() == before

    foreign = b"x" * len(before)
    parked.write_bytes(foreign)
    services.retire_native_parking(store, store.record)
    assert parked.read_bytes() == foreign

    parked.write_bytes(before)
    store.record["stage_error"] = {"stage": "retire-render", "detail": "interrupted"}
    services.retire_native_parking(store, store.record)
    services.retire_native_parking(store, store.record)
    assert not parked.exists()
    assert legacy.read_bytes() == before
    assert Path(services._file(row)).read_bytes() == before


@pytest.mark.parametrize("scoped", [False, True])
def test_unknown_stop_is_observed_without_resending(tmp_path, scoped):
    row = intent(tmp_path)
    if scoped:
        row["parking_request"] = "00000000-0000-4000-8000-000000000001"
    store, native = Store(tmp_path, row), Native()
    native.fail_pause = True
    with pytest.raises(Exception):
        services.quiesce_consumer(store, row["target"], native)
    native.state = "masked-runtime masked inactive"
    services.quiesce_consumer(store, row["target"], native)
    assert sum(call[0] == "svc_activation_pause" for call in native.calls) == 1


def test_recorder_pause_cut_records_only_observed_edges_across_entries(tmp_path, monkeypatch):
    row = intent(tmp_path)
    row.update(phase="ingest", saved_native="enabled loaded active", restore_native="enabled loaded active")
    store, native = Store(tmp_path, row), Native()
    native.state = row["saved_native"]
    declarations(monkeypatch, row)
    key = row["target"]
    store.record.update(request_id="request", job_dispatch={"attempt": 1},
                        runner_progress={"request_id": "request", "attempt": 1, "entry_seq": 1, "entered": {}})
    services.record_coverage(store.record, "fenced")
    native.fail_pause = True
    with pytest.raises(RuntimeError, match="native observation failed"):
        services.quiesce_consumer(store, key, native)
    assert set(store.record["coverage"]["units"][key]) == {"pausing"}
    native.state = "masked-runtime masked inactive"
    store.record["runner_progress"]["entry_seq"] += 1
    services.quiesce_consumer(store, key, native)
    services.restore_consumer(store, key, native, {})
    observations = store.record["coverage"]["units"][key]
    assert {name: value["entry_seq"] for name, value in observations.items()} == {
        "pausing": 1, "quiet": 2, "resuming": 2, "restored": 2}
    assert sum(name == "svc_activation_pause" for name, _ in native.calls) == 1
    assert store.record["scope"] == services.consumer_scope([row])


@pytest.mark.parametrize("frozen,observed", [("stopped", "ready"), ("running", "absent")])
def test_bot_session_drift_refuses_before_parking_or_stop(tmp_path, frozen, observed):
    row = intent(tmp_path)
    row.update(bot_binding=[str(tmp_path), "example", str(tmp_path)], disposition=frozen)
    store, native = Store(tmp_path, row), Native()
    native.session = observed
    with pytest.raises(UpdateError, match="session disposition drifted"):
        services.quiesce_consumer(store, row["target"], native)
    assert Path(services._file(row)).is_file()
    assert not services._park_path(store, row).exists()
    assert not any(call[0] == "svc_activation_pause" for call in native.calls)


class UnknownSessionNative(Native):
    """The session observer reads unknown, as it does for an active unit with no readable session."""

    def __init__(self):
        super().__init__()
        self.state = "enabled loaded active"

    def call(self, function, *args, timeout=30):
        result = super().call(function, *args, timeout=timeout)
        if function == "svc_bot_session_observe":
            result.stdout = "unknown"
        return result


def _gone_bot(tmp_path, monkeypatch, **progress):
    row = _drifted_row(tmp_path, "enabled loaded active", bot_binding=[str(tmp_path), "example", str(tmp_path)],
                       disposition="running")
    store, native = Store(tmp_path, row), UnknownSessionNative()
    store.record["consumers"][row["target"]].update(progress)
    declarations(monkeypatch, row)
    return row, store, native


def test_a_marked_bot_is_stopped_without_reading_its_session_again(tmp_path, monkeypatch):
    row, store, native = _gone_bot(tmp_path, monkeypatch, session_gone=True)
    services.quiesce_consumer(store, row["target"], native)
    assert not any(call[0] == "svc_bot_session_observe" for call in native.calls)
    pauses = [call for call in native.calls if call[0] == "svc_activation_pause"]
    assert len(pauses) == 1 and pauses[0][1][-4:] == ("bot-owned", *row["bot_binding"])
    assert store.record["consumers"][row["target"]]["stop"] == "done"


def test_an_unmarked_bot_whose_session_reads_unknown_still_refuses(tmp_path, monkeypatch):
    row, store, native = _gone_bot(tmp_path, monkeypatch)
    with pytest.raises(UpdateError, match="bot session disposition is unknown before stop"):
        services.quiesce_consumer(store, row["target"], native)
    assert not services._park_path(store, row).exists()
    assert not any(call[0] == "svc_activation_pause" for call in native.calls)


def test_a_marked_bot_with_a_native_session_proof_is_not_checked_live(tmp_path, monkeypatch):
    from claudlobby import native_session
    monkeypatch.setattr(native_session, "verify_live", lambda *_: pytest.fail("the process is gone"))
    row, store, native = _gone_bot(tmp_path, monkeypatch, session_gone=True, checkpoint={"kind": "native-session-v1"})
    services.quiesce_consumer(store, row["target"], native)
    assert store.record["consumers"][row["target"]]["stop"] == "done"


def _drifted_row(tmp_path, saved, **fields):
    row = intent(tmp_path)
    row.update(saved_native=saved, restore_native=saved, **fields)
    return row


def _refusal(tmp_path, saved, now, session=None, **fields):
    row = _drifted_row(tmp_path, saved, **fields)
    store, native = Store(tmp_path, row), Native()
    native.state = now
    if session is not None:
        native.session = session
    with pytest.raises(UpdateError) as caught:
        services.quiesce_consumer(store, row["target"], native)
    return str(caught.value), store, native, row


def _gone_down_stop(tmp_path, monkeypatch, key, observed):
    row = _drifted_row(tmp_path, "enabled loaded active", target=key)
    store, native = Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    native.state = observed
    services.quiesce_consumer(store, key, native)
    pauses = [call for call in native.calls if call[0] == "svc_activation_pause"]
    assert len(pauses) == 1 and pauses[0][1][2] == "enabled loaded active"
    assert store.record["consumers"][key]["stop"] == "done"
    return store, native


@pytest.mark.parametrize("observed", ["enabled loaded inactive"])
def test_a_service_that_only_gone_down_passes_the_stop_and_restores_as_frozen(tmp_path, monkeypatch, observed):
    key = "example.service"
    store, native = _gone_down_stop(tmp_path, monkeypatch, key, observed)
    services.restore_consumer(store, key, native, {})
    resumes = [call for call in native.calls if call[0] == "svc_activation_resume"]
    assert len(resumes) == 1 and resumes[0][1][2] == "enabled loaded active"
    # Not a bot: its start notes no start cause.
    assert resumes[0][1][3:] == ()
    assert native.state == "enabled loaded active"


def test_only_a_call_that_starts_a_bot_carries_the_updates_start_cause(tmp_path):
    bot = {"bot_binding": [str(tmp_path), "example", str(tmp_path / "tmux")]}
    assert services._start_cause(bot, True) == (str(tmp_path), "update")
    assert services._start_cause(bot, False) == ()
    assert services._start_cause({"bot_binding": None}, True) == ()


@pytest.mark.parametrize("observed", ["enabled loaded inactive", "enabled loaded failed"])
def test_a_timer_that_only_gone_down_passes_the_stop_and_keeps_its_frozen_restore(tmp_path, monkeypatch, observed):
    # restoring a timer to running needs the held-start fixture of test_update_timer_catch_up.py
    key = "example.timer"
    store, _ = _gone_down_stop(tmp_path, monkeypatch, key, observed)
    assert store.record["consumers"][key]["intent"]["restore_native"] == "enabled loaded active"


@pytest.mark.parametrize("key,declared", [("example.service", {"scope": "fleet"}), ("example.timer", {})])
def test_a_unit_still_activating_refuses_and_names_stop(tmp_path, key, declared):
    text, store, native, row = _refusal(
        tmp_path, "enabled loaded active", "enabled loaded activating", target=key,
        declaration={**intent(tmp_path)["declaration"], **declared})
    assert text.endswith(f"Run systemctl --user stop {key}, then run claudlobby host update continue")
    assert not services._park_path(store, row).exists()
    assert not any(call[0] == "svc_activation_pause" for call in native.calls)


def test_the_fake_pause_refuses_a_plain_service_the_real_pause_cannot_settle(tmp_path, monkeypatch):
    key = "example.service"
    row = _drifted_row(tmp_path, "enabled loaded failed", target=key)
    row["declaration"]["scope"] = "fleet"
    store, native = Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    native.state = "enabled loaded failed"
    with pytest.raises(Exception) as caught:
        services.quiesce_consumer(store, key, native)
    assert "native refusal (3)" in str(caught.value)
    assert sum(call[0] == "svc_activation_pause" for call in native.calls) == 1
    assert store.record["consumers"][key].get("stop") != "done"


@pytest.mark.parametrize("now", ["enabled loaded inactive", "enabled loaded failed",
                                 "masked-runtime masked inactive", "disabled loaded inactive"])
def test_a_bot_that_has_gone_down_still_refuses_and_names_no_command(tmp_path, now):
    text, store, native, row = _refusal(tmp_path, "enabled loaded active", now, session="ready",
                                        bot_binding=[str(tmp_path), "example", str(tmp_path)], disposition="running")
    assert row["target"] in text and services._NO_BOT_START in text
    assert "host update continue" not in text and "systemctl" not in text
    assert not services._park_path(store, row).exists()
    assert not any(call[0] == "svc_activation_pause" for call in native.calls)


class Launchd(Native):
    """Holds a job loaded until it is unloaded, and never looks at the file."""

    def call(self, function, *args, timeout=30):
        answer = super().call(function, *args, timeout=timeout)
        if function == "svc_activation_pause":
            self.state = "unchanged unloaded inactive"
        return answer


def _after_a_restart(tmp_path, monkeypatch, saved, now, **progress):
    """A bot that ran when the update was prepared, whose session went with the computer."""
    mac = saved.startswith("unchanged")
    row = _drifted_row(tmp_path, saved, bot_binding=[str(tmp_path), "example", str(tmp_path)], disposition="running",
                       **({"manager": "Darwin", "target": "gui/501/example"} if mac else {}))
    monkeypatch.setattr(services, "_darwin", lambda *_: None)
    store, native = Store(tmp_path, row), Launchd() if mac else Native()
    native.state = now
    store.record["consumers"][row["target"]].update(progress)
    return store, native, row


def _pauses(native):
    return [args for name, args in native.calls if name == "svc_activation_pause"]


@pytest.mark.parametrize("saved, now", [
    ("enabled loaded active", "enabled loaded activating"), ("enabled loaded active", "enabled loaded failed"),
    ("enabled loaded active", "enabled loaded inactive"), ("enabled loaded active", "enabled loaded active"),
    # launchd's job ends once it has launched the session, and is active for a moment whenever it tries again.
    ("unchanged loaded inactive", "unchanged loaded active"), ("unchanged loaded active", "unchanged loaded inactive")])
def test_a_bot_that_went_down_with_the_computer_is_stopped_as_any_bot(tmp_path, monkeypatch, saved, now):
    """Its service still tries to start it, so the stop must take the service away and not only pass it (#3988)."""
    store, native, row = _after_a_restart(tmp_path, monkeypatch, saved, now)
    key, installed = row["target"], Path(services._file(row))
    assert services.mark_session_gone(store, key, native)
    services.quiesce_consumer(store, key, native)
    assert store.record["consumers"][key]["stop"] == "done"
    assert [args[4:] for args in _pauses(native)] == [("bot-owned", *row["bot_binding"])]
    if row["manager"] == "Linux":
        assert services._park_path(store, row).exists() and not installed.exists()
    else:
        assert native.state == "unchanged unloaded inactive" and installed.exists()


@pytest.mark.parametrize("parked_by", ["this stop", "a stop that was cut off", "an older version"])
def test_a_bot_that_went_down_with_the_computer_is_put_back_and_runs(tmp_path, monkeypatch, parked_by):
    """Its unit file has one place while it is away, whatever is known about its session: the stop, a second stop and
    the restore all look there, and so does the cleaning at the end."""
    request_id = "00000000-0000-4000-8000-000000000001"
    row = _drifted_row(tmp_path, "enabled loaded active", bot_binding=[str(tmp_path), "example", str(tmp_path)],
                       disposition="running", parking_request=request_id)
    declarations(monkeypatch, row)
    store, native, key = Store(tmp_path, row), Native(), row["target"]
    installed, parked = Path(services._file(row)), tmp_path / "update-work" / "native" / services._hash(row)
    store.record["request_id"], unit = request_id, installed.read_bytes()
    native.state = "enabled loaded activating"
    assert services.mark_session_gone(store, key, native)
    if parked_by == "a stop that was cut off":
        native.fail_pause = True
        with pytest.raises(RuntimeError):
            services.quiesce_consumer(store, key, native)
        native.state = "masked-runtime masked inactive"
    elif parked_by == "an older version":  # It did not hand the mark on.
        parked.parent.mkdir(parents=True)
        installed.rename(parked)
        store.record["consumers"][key].update(park="done", stop="pending")
        native.state = "masked-runtime masked inactive"
    services.quiesce_consumer(store, key, native)
    assert store.record["consumers"][key]["stop"] == "done" and not installed.exists() and parked.read_bytes() == unit

    monkeypatch.setattr(services, "_prepare_bot_readiness", lambda *_: None)
    monkeypatch.setattr(services, "_wait_bot_readiness", lambda *_: True)
    assert services.restore_consumer(store, key, native, {"data_root": str(tmp_path)})["restore"] == "done"
    assert installed.read_bytes() == unit and native.state == "enabled loaded active"
    store.record.update(phase="done", health_errors={}, maintenance=False, config_committed=True)
    services.retire_native_parking(store, store.record)
    assert list(parked.parent.iterdir()) == []


@pytest.mark.parametrize("disposition", ["running", "stopped"])
@pytest.mark.parametrize("cut_off", [False, True])
def test_a_note_to_leave_a_bot_alone_ends_when_the_update_has_stopped_it(tmp_path, disposition, cut_off):
    """If its start then fails before it has a session, keepalive has to bring it back, and does so only without a note.
    A bot that the update found without a session keeps its note: the update does not start it either."""
    row = _drifted_row(tmp_path, "enabled loaded active", bot_binding=[str(tmp_path), "example", str(tmp_path)],
                       disposition=disposition)
    store, native, key = Store(tmp_path, row), Native(), row["target"]
    native.state, native.session = "enabled loaded active", "ready" if disposition == "running" else "dead"
    (tmp_path / "data").mkdir()
    leave_alone.leave(tmp_path, by="human:alex", reason="looking at it", seconds=3600)
    if cut_off:
        native.fail_pause = True
        with pytest.raises(RuntimeError):
            services.quiesce_consumer(store, key, native)
        assert leave_alone.standing(tmp_path) is not None  # nothing says yet that its session is gone
        native.state = "masked-runtime masked inactive"
    services.quiesce_consumer(store, key, native)
    assert store.record["consumers"][key]["stop"] == "done"
    assert (leave_alone.standing(tmp_path) is None) == (disposition == "running")


def test_a_note_that_can_not_be_removed_holds_no_update_up(tmp_path):
    row = _drifted_row(tmp_path, "enabled loaded active", bot_binding=[str(tmp_path), "example", str(tmp_path)],
                       disposition="running")
    store, native = Store(tmp_path, row), Native()
    native.state, native.session = "enabled loaded active", "ready"
    (tmp_path / "data" / leave_alone.RECORD_NAME / "in-it").mkdir(parents=True)
    services.quiesce_consumer(store, row["target"], native)
    assert store.record["consumers"][row["target"]]["stop"] == "done"


@pytest.mark.parametrize("now, step", [
    ("disabled loaded activating", "Run systemctl --user enable {key}"),
    ("masked-runtime masked inactive", "Run systemctl --user unmask --runtime {key}"),
    ("masked masked failed", "Run systemctl --user unmask {key}"),
    ("not-found not-found inactive", 'Put {key} back to "enabled loaded"')])
def test_a_bot_that_went_down_still_refuses_when_its_unit_was_changed(tmp_path, monkeypatch, now, step):
    """Then a command does clear it: the bot does not have to run again for its stop to pass."""
    store, native, row = _after_a_restart(tmp_path, monkeypatch, "enabled loaded active", now)
    services.mark_session_gone(store, row["target"], native)
    with pytest.raises(UpdateError, match="native state drifted before stop") as caught:
        services.quiesce_consumer(store, row["target"], native)
    assert str(caught.value).endswith(step.format(key=row["target"]) + ", then run claudlobby host update continue")
    assert not _pauses(native) and not services._park_path(store, row).exists()


@pytest.mark.parametrize("stop", ["done", "pending"])
@pytest.mark.parametrize("now", ["active", "inactive"])
def test_a_job_that_launchd_loaded_again_is_unloaded_once_more(tmp_path, monkeypatch, now, stop):
    """macOS leaves the file of a stopped job in its place, so the next start of the computer loads it again."""
    store, native, row = _after_a_restart(tmp_path, monkeypatch, "unchanged loaded inactive",
                                          f"unchanged loaded {now}", stop=stop)
    services.unload_again(store, row["target"], native)
    assert [args[4:] for args in _pauses(native)] == [("bot-owned", *row["bot_binding"])]
    assert native.state == "unchanged unloaded inactive"
    services.unload_again(store, row["target"], native)
    assert len(_pauses(native)) == 1


@pytest.mark.parametrize("why", ["not stopped yet", "its session answers", "never loaded again"])
def test_what_is_not_unloaded_once_more(tmp_path, monkeypatch, why):
    store, native, row = _after_a_restart(
        tmp_path, monkeypatch, "unchanged loaded inactive",
        f"unchanged {'unloaded' if why == 'never loaded again' else 'loaded'} inactive",
        **{} if why == "not stopped yet" else {"stop": "done"})
    native.session = "ready" if why == "its session answers" else "absent"
    services.unload_again(store, row["target"], native)
    assert _pauses(native) == []


def test_a_bot_still_active_with_another_unit_file_state_gets_the_table(tmp_path):
    text, store, native, row = _refusal(tmp_path, "enabled loaded active", "disabled loaded active", session="ready",
                                        bot_binding=[str(tmp_path), "example", str(tmp_path)], disposition="running")
    assert f"Run systemctl --user enable {row['target']}, then run claudlobby host update continue" in text


@pytest.mark.parametrize("saved,now,step", [
    ("enabled loaded active", "disabled loaded inactive", "Run systemctl --user enable {key}"),
    ("disabled loaded inactive", "enabled loaded inactive", "Run systemctl --user disable {key}"),
    ("enabled loaded active", "masked masked inactive", "Run systemctl --user unmask {key}"),
    ("enabled loaded active", "masked-runtime masked inactive", "Run systemctl --user unmask --runtime {key}"),
    ("enabled loaded active", "enabled loaded failed", "Run systemctl --user reset-failed {key}"),
    ("enabled-runtime loaded active", "disabled loaded active", 'Put {key} back to "enabled-runtime loaded active"'),
    ("enabled loaded active", "not-found not-found inactive", 'Put {key} back to "enabled loaded active"'),
    ("enabled loaded active", "enabled loaded activating", "Run systemctl --user stop {key}"),
    ("disabled loaded inactive", "enabled-runtime loaded inactive", "Run systemctl --user disable --runtime {key}"),
    ("enabled loaded active", "enabled-runtime loaded active", 'Put {key} back to "enabled loaded active"')],
    ids=["enable", "disable", "unmask", "unmask-runtime", "failed-service-does-not-pass", "no-command-runtime-enable",
         "no-command-not-found", "activating-service-does-not-pass", "disable-runtime", "no-command-runtime-only"])
def test_a_service_drift_names_the_unit_the_states_and_what_clears_it(tmp_path, saved, now, step):
    text, store, native, row = _refusal(
        tmp_path, saved, now, declaration={**intent(tmp_path)["declaration"], "scope": "fleet"})
    key = row["target"]
    assert text == (f'native state drifted before stop: {key} was "{saved}" when this update was '
                                 f'prepared and reads "{now}" now. {step.format(key=key)}, '
                                 'then run claudlobby host update continue')
    assert not any(call[0] == "svc_activation_pause" for call in native.calls)


@pytest.mark.parametrize("now", ["active", "activating"])
def test_a_unit_started_by_hand_is_told_to_stop(tmp_path, now):
    text, store, native, row = _refusal(tmp_path, "enabled loaded inactive", f"enabled loaded {now}")
    assert f"Run systemctl --user stop {row['target']}, then run claudlobby host update continue" in text


@pytest.mark.parametrize("now", ["unchanged unloaded inactive", "unchanged loaded failed"])
def test_a_launchd_drift_names_no_systemctl(tmp_path, monkeypatch, now):
    key = "gui/501/example"
    monkeypatch.setattr(services, "_darwin", lambda *_: None)
    text, store, native, row = _refusal(tmp_path, "unchanged loaded active", now, manager="Darwin", target=key)
    assert f'Put {key} back to "unchanged loaded active", then run claudlobby host update continue' in text
    assert "systemctl" not in text


def test_native_state_matches_lets_only_scheduled_work_finish_between_observations(tmp_path):
    row = _drifted_row(tmp_path, "enabled loaded active")
    host = deepcopy(row)
    row["declaration"]["scope"] = "fleet"
    assert not services.native_state_matches(row, "enabled loaded inactive")
    assert services.native_state_matches(row, "enabled loaded active")
    assert services.native_state_matches({**row, "scheduled": True}, "enabled loaded inactive")
    assert services.native_state_matches(row, "enabled loaded inactive", stopping=True)
    assert not services.native_state_matches({**row, "bot_binding": ["a", "b", "c"]}, "enabled loaded inactive",
                                             stopping=True)
    timer = {**row, "target": "example.timer"}
    # A bot's unit may read anything once its session is proven gone, but only at the stop, and enrolled and loaded
    # as before.
    bot = {**row, "bot_binding": ["a", "b", "c"]}
    for state in ("activating", "failed", "inactive", "deactivating"):
        assert services.native_state_matches({**bot, "session_gone": True}, f"enabled loaded {state}", stopping=True)
        assert not services.native_state_matches(bot, f"enabled loaded {state}", stopping=True)
        assert not services.native_state_matches({**bot, "session_gone": True}, f"enabled loaded {state}")
        for other in ("disabled loaded", "masked-runtime masked", "not-found not-found"):
            assert not services.native_state_matches({**bot, "session_gone": True}, f"{other} {state}", stopping=True)
    assert not services.native_state_matches(row, "enabled loaded activating", stopping=True)
    assert not services.native_state_matches(timer, "enabled loaded activating", stopping=True)
    assert not services.native_state_matches(row, "enabled loaded failed", stopping=True)
    assert services.native_state_matches(timer, "enabled loaded failed", stopping=True)
    # One of the computer's own services is taken between two starts, but only when it was meant to run.
    for state in ("activating", "failed"):
        assert services.native_state_matches(host, f"enabled loaded {state}", stopping=True)
        assert not services.native_state_matches(host, f"enabled loaded {state}")
        assert not services.native_state_matches(host, f"disabled loaded {state}", stopping=True)
        assert not services.native_state_matches({**host, "saved_native": "enabled loaded inactive"},
                                                 f"enabled loaded {state}", stopping=True)


def _frozen(tmp_path, monkeypatch, state, declared=None, environment="", session="absent", beside=None,
            files=(), **fields):
    """What the update writes down for one unit that the service manager reads as *state*."""
    row = intent(tmp_path)
    row["properties"] = [*zip(("UnitFileState", "LoadState", "ActiveState"), state.split()),
                         ("Environment", environment)]
    row.update(fields)
    row["declaration"].update({"fleet": None, "bot": None, "service": None, **(declared or {})})
    units, native = [row], Native()
    native.session = session
    if beside:
        units.append({**deepcopy(row), "target": beside["target"], "properties": [
            ("UnitFileState", "enabled"), ("LoadState", "loaded"), ("ActiveState", "active")],
            "declaration": {**row["declaration"], **beside["declaration"]}})
    monkeypatch.setattr(services.platform, "system", lambda: "Linux")
    monkeypatch.setattr(services, "current_git_declarations", lambda *a: ())
    monkeypatch.setattr(services, "collect_enrollment", lambda *a, **k: SimpleNamespace(
        require_complete=lambda: SimpleNamespace(payload=lambda: {"units": deepcopy(units), "observed_files": list(files)})))
    return services.freeze_service_intent({"data_root": str(tmp_path)}, native, tmp_path)[0]


@pytest.mark.parametrize("at_the_stop", ["activating", "failed", "active", "inactive"])
def test_a_service_of_the_computer_that_keeps_stopping_is_replaced_and_started(tmp_path, monkeypatch, at_the_stop):
    row = _frozen(tmp_path, monkeypatch, "enabled loaded activating")
    assert row["saved_native"] == row["restore_native"] == "enabled loaded active"
    store, native = Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    native.state = f"enabled loaded {at_the_stop}"
    services.quiesce_consumer(store, row["target"], native)
    pause, = [args for name, args in native.calls if name == "svc_activation_pause"]
    assert (pause[2], *pause[4:]) == ("enabled loaded active", "timer-owned")
    services.restore_consumer(store, row["target"], native, {})
    assert native.state == "enabled loaded active"
    assert store.record["consumers"][row["target"]]["restore"] == "done"


@pytest.mark.parametrize("state", ["enabled loaded active", "enabled loaded inactive", "disabled loaded inactive"])
def test_a_service_that_runs_or_was_stopped_is_written_down_as_it_is(tmp_path, monkeypatch, state):
    row = _frozen(tmp_path, monkeypatch, state)
    assert row["saved_native"] == row["restore_native"] == state


FLEET = {"scope": "fleet", "fleet": "example-team"}
BOT = {**FLEET, "scope": "bot", "bot": "worker"}


OFF = " To leave it off instead, run {}. The update then leaves it off too."


@pytest.mark.parametrize("state,declared,words", [
    ("failed", {}, "example.service has failed and was given up. Look at why, and start it again with systemctl --user "
                   "restart example.service." + OFF.format("systemctl --user reset-failed example.service")),
    ("failed", BOT, "The bot worker has failed and was given up. Look at why, and start it again with claudlobby --fleet "
                    "example-team bot start worker."
                    + OFF.format("claudlobby --fleet example-team bot stop worker --now")),
    ("deactivating", {}, "example.service is stopping right now. Wait a moment."),
    ("deactivating", BOT, "The bot worker is stopping right now. Wait a moment."),
    ("activating", FLEET, "example.service is starting, or keeps failing to start. Wait a moment. If it stays that way, "
                          "look at why it stops." + OFF.format("systemctl --user stop example.service")),
    ("activating", BOT, "The bot worker is starting, or keeps failing to start. Wait a moment. If it stays that way, "
                        "look at why it stops." + OFF.format("claudlobby --fleet example-team bot stop worker --now"))])
@pytest.mark.parametrize("session", ["unknown", "absent"])
def test_an_update_does_not_begin_while_a_unit_cannot_be_paused(tmp_path, monkeypatch, state, declared, words, session):
    with pytest.raises(UpdateError) as refused:
        _frozen(tmp_path, monkeypatch, f"enabled loaded {state}", declared=declared,
                environment=f"TMUX_TMPDIR={tmp_path}", session=session)
    assert str(refused.value) == "Nothing was stopped or changed. " + words


UNCLEAR = ("Nothing was stopped or changed. The bot worker is not ready, and the update can't tell whether it runs. It may "
           "still be starting: wait a moment. If it stays that way, look at why."
           + OFF.format("claudlobby --fleet example-team bot stop worker --now"))


@pytest.mark.parametrize("state", ["active", "inactive"])
@pytest.mark.parametrize("session", ["ready", "absent", "dead", "unknown"])
def test_an_update_does_not_begin_while_nobody_can_tell_whether_a_bot_runs(tmp_path, monkeypatch, session, state):
    def freeze():
        return _frozen(tmp_path, monkeypatch, f"enabled loaded {state}", declared=BOT, session=session,
                       environment=f"TMUX_TMPDIR={tmp_path}")
    if session != "unknown":
        assert freeze()["disposition"] == ("running" if session == "ready" else "stopped")
        return
    with pytest.raises(UpdateError) as refused:
        freeze()
    assert str(refused.value) == UNCLEAR


def test_a_conversion_says_only_what_it_did_itself(tmp_path, monkeypatch):
    """An older update that was cut off can have paused units before it, and "bot start" is not the way there."""
    rows = [{**_drifted_row(tmp_path, "enabled loaded failed", target=f"{name}.service"),
             "declaration": {"bot": bot, "fleet": "example-team"}} for name, bot in (("one", None), ("two", "worker"))]
    said = ("This older installation can't be converted while it is not clear whether these run or are stopped: one.service, "
            "the bot worker. The conversion itself has stopped nothing.")
    assert str(services._pause_refusal(rows, converts=True)) == said


def test_the_refusal_of_a_conversion_is_the_one_of_its_own(tmp_path, monkeypatch):
    freeze, source = services.freeze_service_intent, intent(tmp_path)["declaration"]["source"]
    baseline = SimpleNamespace(
        manager="Linux", domain="", root=tmp_path, release=None, parked={}, install_directory=tmp_path,
        declarations=[SimpleNamespace(source=Path(source))], placements=[{"source": source, "target": "example.service"}])
    monkeypatch.setattr(services, "_catalog", lambda _: ("Linux", "", None, None, None))
    monkeypatch.setattr(Native, "read", lambda *_: "", raising=False)
    monkeypatch.setattr(services, "freeze_service_intent",
                        lambda *a, **k: freeze(None, *a[1:], **k, baseline=baseline))
    with pytest.raises(UpdateError, match="^This older installation can't be converted .* example.service"):
        _frozen(tmp_path, monkeypatch, "enabled loaded failed")


def test_an_update_names_every_unit_that_it_cannot_pause(tmp_path):
    rows = [{**_drifted_row(tmp_path, "enabled loaded deactivating", target=f"{name}.service"),
             "declaration": {"bot": None}} for name in ("one", "two")]
    assert str(services._pause_refusal(rows)) == (
        "Nothing was stopped or changed. one.service is stopping right now. Wait a moment. "
        "two.service is stopping right now. Wait a moment.")


@pytest.mark.parametrize("state", ["activating", "failed", "deactivating", "active"])
@pytest.mark.parametrize("scope", [{}, FLEET], ids=["the computer's", "a team's"])
def test_a_timed_job_at_work_or_failed_stops_no_update_and_is_not_started(tmp_path, monkeypatch, state, scope):
    timer = {"target": "example.timer", "declaration": {"service": "example.service"}}
    row = _frozen(tmp_path, monkeypatch, f"static loaded {state}", declared=scope, beside=timer)
    assert row["scheduled"] and not services._host_service(row)
    assert (row["saved_native"], row["restore_native"]) == (f"static loaded {state}", "static loaded inactive")


@pytest.mark.parametrize("state", ["inactive", "failed"])
def test_a_masked_service_stops_no_update_and_stays_masked(tmp_path, monkeypatch, state):
    mask = {"path": f"{tmp_path}/run/example.service", "link": "/dev/null"}
    row = _frozen(tmp_path, monkeypatch, f"masked-runtime masked {state}", installed=[], files=[mask])
    assert row["preserved_mask"]["snapshot"] == mask


def _frozen_on_a_mac(tmp_path, monkeypatch, *looks, declared=None, sessions=(), **plist):
    """What the update writes down on a Mac for one job, whose activity each look at the computer reads anew, with
    the waits between them."""
    import plistlib
    definition = tmp_path / "example.plist"
    definition.write_bytes(plistlib.dumps({"Label": "example", "ProgramArguments": ["/bin/true"],
                                           "EnvironmentVariables": {"TMUX_TMPDIR": str(tmp_path)}, **plist}))
    snapshot = {**intent(tmp_path)["generated"], "path": str(definition), "resolved": str(definition),
                "content": {"base64": base64.b64encode(definition.read_bytes()).decode()}}
    row = {**intent(tmp_path), "target": "gui/501/example", "manager": "Darwin", "generated": snapshot,
           "installed": [snapshot]}
    row["declaration"].update({"fleet": None, "bot": None, "service": None, **(declared or {})})
    looks, waits, native, sessions = list(looks), [], Native(), list(sessions)

    def look(*_args, **_options):
        properties = list(zip(("UnitFileState", "LoadState", "ActiveState"), ("unchanged", "loaded", looks.pop(0))))
        native.session = sessions.pop(0) if sessions else native.session
        return SimpleNamespace(require_complete=lambda: SimpleNamespace(
            payload=lambda: {"units": [{**deepcopy(row), "properties": properties}]}))
    monkeypatch.setattr(services.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(services, "current_git_declarations", lambda *a: ())
    monkeypatch.setattr(services, "collect_enrollment", look)
    monkeypatch.setattr(services.time, "sleep", waits.append)
    return lambda: services.freeze_service_intent({"data_root": str(tmp_path)}, native, tmp_path)[0], waits


@pytest.mark.parametrize("activity,plist", [
    ("active", {"KeepAlive": True}), ("inactive", {"KeepAlive": True}), ("inactive", {"StartInterval": 600}),
    ("active", {"StartInterval": 600}), ("inactive", {"StartCalendarInterval": {"Hour": 3}})],
    ids=["runs", "stopped", "waits for its next time", "a timed job at work", "waits for its hour"])
def test_on_a_mac_a_job_that_runs_or_waits_for_its_time_stops_no_update(tmp_path, monkeypatch, activity, plist):
    freeze, waits = _frozen_on_a_mac(tmp_path, monkeypatch, activity, **plist)
    assert freeze()["restore_native"] == f"unchanged loaded {activity}" and waits == []


@pytest.mark.parametrize("plist,wait", [({}, 10), ({"ThrottleInterval": 3}, 3), ({"ThrottleInterval": 3600}, 60)])
@pytest.mark.parametrize("then", ["active", "inactive"])
def test_on_a_mac_a_job_that_is_started_again_after_a_normal_end_stops_no_update(tmp_path, monkeypatch, then, plist, wait):
    freeze, waits = _frozen_on_a_mac(tmp_path, monkeypatch, "activating", then, KeepAlive=True, **plist)
    row = freeze()
    assert row["saved_native"] == row["restore_native"] == f"unchanged loaded {then}" and waits == [wait]


@pytest.mark.parametrize("then", ["ready", "unknown"])
def test_on_a_mac_the_second_look_asks_the_session_of_a_bot_again(tmp_path, monkeypatch, then):
    freeze, waits = _frozen_on_a_mac(tmp_path, monkeypatch, "inactive", "inactive", declared=BOT, KeepAlive=True,
                                     sessions=["unknown", then])
    if then == "ready":
        assert freeze()["disposition"] == "running"
    else:
        with pytest.raises(UpdateError) as refused:
            freeze()
        assert str(refused.value) == UNCLEAR
    assert waits == [10]


@pytest.mark.parametrize("declared,words", [
    ({}, "example keeps stopping and being started again. Look at why it stops."),
    (BOT, "The bot worker keeps stopping and being started again. Look at why it stops." + OFF.format("claudlobby --fleet example-team bot stop worker --now"))])
def test_on_a_mac_a_job_that_keeps_stopping_ends_the_update_before_it_begins(tmp_path, monkeypatch, declared, words):
    freeze, waits = _frozen_on_a_mac(tmp_path, monkeypatch, "activating", "activating", declared=declared, KeepAlive=True)
    with pytest.raises(UpdateError) as refused:
        freeze()
    assert waits == [10]
    assert str(refused.value) == f"Nothing was stopped or changed. {words}"


@pytest.mark.parametrize("scheduled", [False, True], ids=["a service", "a timed job"])
@pytest.mark.parametrize("now", ["active", "inactive"])
def test_on_a_mac_the_stop_would_refuse_what_the_update_refuses_at_its_beginning(tmp_path, monkeypatch, now, scheduled):
    """So the refusal at the beginning ends no update that would have gone through."""
    row = _drifted_row(tmp_path, "unchanged loaded activating", manager="Darwin", target="gui/501/example",
                       scheduled=scheduled)
    assert services._cannot_pause(row)
    store, native = Store(tmp_path, row), Native()
    monkeypatch.setattr(services, "_darwin", lambda *_: None)
    native.state = f"unchanged loaded {now}"
    if not scheduled:
        with pytest.raises(UpdateError, match="native state drifted before stop"):
            services.quiesce_consumer(store, row["target"], native)
        return
    # A timed job passes the comparison, and then the pause itself takes no such state.
    script = Path(services.__file__).parent / "_runtime_scripts/supervisor.sh"
    asked = subprocess.run(["bash", "-c", '. "$0"; _OS=Darwin; _svc_activation_saved "$1"', str(script),
                            row["restore_native"]], capture_output=True, text=True)
    assert asked.returncode == 3, asked.stderr


@pytest.mark.parametrize("frozen,observed,remedy", [
    ("stopped", "ready", "Stop its session without stopping its unit, then run claudlobby host update continue"),
    ("running", "absent", services._NO_BOT_START)])
def test_bot_session_drift_names_both_states_and_what_clears_it(tmp_path, frozen, observed, remedy):
    row = intent(tmp_path)
    row.update(bot_binding=[str(tmp_path), "example", str(tmp_path)], disposition=frozen)
    store, native = Store(tmp_path, row), Native()
    native.session = observed
    with pytest.raises(UpdateError) as caught:
        services.quiesce_consumer(store, row["target"], native)
    now = "running" if observed == "ready" else "stopped"
    assert str(caught.value) == (f'bot session disposition drifted before stop: {row["target"]} was "{frozen}" '
                                 f'when this update was prepared and reads "{now}" now. {remedy}')


def test_adopted_clear_after_checkpoint_refuses_before_native_stop(tmp_path, monkeypatch):
    from claudlobby import native_session
    from claudlobby.isolation import transcript_slug
    from tests.test_native_session import Observation, SID, OTHER, provider_record

    bot, account, tmpdir = (tmp_path / part for part in ("bot", "account", "tmux"))
    (bot / "data").mkdir(parents=True)
    observation = Observation(tmp_path)
    provider = provider_record(bot, account, observation, SID)
    transcript = account / "projects" / transcript_slug(bot) / (SID + ".jsonl")
    transcript.parent.mkdir(parents=True); transcript.write_bytes(b"original legacy session\n")
    proof = native_session.checkpoint(bot, "example", tmpdir, observation,
                                      operation_id="original", account=account)
    row = intent(tmp_path)
    row.update(manager="Darwin", target="user/123/example", disposition="running",
               saved_native="unchanged loaded active", restore_native="unchanged loaded active",
               bot_binding=[str(bot), "example", str(tmpdir)])
    store, native = Store(tmp_path, row), Native()
    store.record["consumers"][row["target"]]["checkpoint"] = proof
    native.state, native.session = row["saved_native"], "ready"
    def call(function, *args, **kwargs):
        return (observation if function == "svc_bot_native_session" else native).call(function, *args, **kwargs)
    adapter = SimpleNamespace(package=observation.package, call=call)
    # The existing native ownership boundary is independent of session metadata.
    monkeypatch.setattr(services, "_darwin", lambda *_: None)
    provider_record(bot, account, observation, OTHER)
    original_receipt = (bot / "data" / native_session.NAME).read_bytes()
    with pytest.raises(native_session.NativeSessionError, match="session changed before stop"):
        services.quiesce_consumer(store, row["target"], adapter)
    progress = store.load()["consumers"][row["target"]]
    assert "stop" not in progress and "park" not in progress
    assert progress["checkpoint"] == proof
    assert (bot / "data" / native_session.NAME).read_bytes() == original_receipt
    assert Path(services._file(row)).read_bytes() == services._content(row["installed"][0])
    assert not any(name == "svc_activation_pause" for name, _ in native.calls)
    assert json.loads(provider.read_bytes())["sessionId"] == OTHER


def test_unknown_start_never_replays_resume(tmp_path, monkeypatch):
    row = intent(tmp_path)
    row["saved_native"] = row["restore_native"] = "enabled loaded active"
    store, native = Store(tmp_path, row), Native()
    native.state = row["saved_native"]
    declarations(monkeypatch, row)
    services.quiesce_consumer(store, row["target"], native)
    native.fail_resume = True
    with pytest.raises(Exception):
        services.restore_consumer(store, row["target"], native, {})
    with pytest.raises(UpdateError, match="pending"):
        services.restore_consumer(store, row["target"], native, {})
    assert sum(call[0] == "svc_activation_resume" for call in native.calls) == 1
    native.state = row["restore_native"]
    services.restore_consumer(store, row["target"], native, {})


def test_parked_bytes_drift_refuses(tmp_path):
    row = intent(tmp_path)
    store, native = Store(tmp_path, row), Native()
    services.quiesce_consumer(store, row["target"], native)
    services._park_path(store, row).write_bytes(b"foreign")
    with pytest.raises(UpdateError, match="parked"):
        services.quiesce_consumer(store, row["target"], native)


def test_schedules_restore_after_residents(tmp_path, monkeypatch):
    row = intent(tmp_path)
    row["target"] = "example.timer"
    store, native = Store(tmp_path, row), Native()
    store.record["consumers"]["other.service"] = {"intent": {"manager": "Linux", "scheduled": False}}
    with pytest.raises(UpdateError, match="before schedules"):
        services.restore_consumer(store, row["target"], native, {})


def test_publishes_changed_committed_native_definition(tmp_path, monkeypatch):
    row = intent(tmp_path)
    store, native = Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    services.quiesce_consumer(store, row["target"], native)
    new_content = b"[Service]\nExecStart=/bin/false\n"
    Path(row["generated"]["path"]).write_bytes(new_content)
    services.restore_consumer(store, row["target"], native, {})
    assert Path(services._file(row)).read_bytes() == new_content
    assert services._park_path(store, row).read_bytes() == services._content(row["installed"][0])


def test_literal_relative_link_survives_parking(tmp_path, monkeypatch):
    row = intent(tmp_path)
    installed = Path(services._file(row))
    installed.unlink()
    installed.symlink_to(Path(row["generated"]["path"]).name)
    row["installed"][0]["link"] = os.readlink(installed)
    row["installed"][0]["resolved"] = str(installed.resolve())
    row["installed"][0]["mode"] = installed.lstat().st_mode & 0o777
    store, native = Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    services.quiesce_consumer(store, row["target"], native)
    services.restore_consumer(store, row["target"], native, {})
    assert installed.is_symlink()
    assert os.readlink(installed) == Path(row["generated"]["path"]).name


def test_stopped_launchd_publishes_but_defers_native_load(tmp_path, monkeypatch):
    row = intent(tmp_path)
    row.update(manager="Darwin", defer_native_load=True,
               saved_native="unchanged loaded inactive", restore_native="unchanged loaded inactive")
    store, native = Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    monkeypatch.setattr(services, "_darwin", lambda *_: None)
    native.state = "unchanged unloaded inactive"
    import plistlib
    candidate = plistlib.dumps({"RunAtLoad": True, "ProgramArguments": ["/bin/true"]})
    Path(row["generated"]["path"]).write_bytes(candidate)
    result = services.restore_consumer(store, row["target"], native, {})
    assert Path(services._file(row)).read_bytes() == candidate
    assert result["outcome"] == "stopped, deferred native load"
    assert not any(call[0] in {"svc_activation_resume", "svc_activation_start"} for call in native.calls)


def test_candidate_consumer_placement_change_refuses_before_effects():
    old = {"installation": "/installation", "data_root": "/data", "units": [
        {"platform": "Linux", "source": "/data/a.service", "working_directory": "/data",
         "scope": "host", "fleet": None, "bot": None, "service": None}]}
    services.validate_candidate_consumers(old, deepcopy(old), "Linux")
    changed = deepcopy(old)
    changed["units"][0]["working_directory"] = "/foreign"
    with pytest.raises(UpdateError, match="relocates"):
        services.validate_candidate_consumers(old, changed, "Linux")


class AddedNative(Native):
    def __init__(self, directory, *others):
        super().__init__()
        self.directory = directory
        self.others = others
        self.state = "not-found not-found inactive"
        self.fail_start = False

    def read(self, function, *args):
        assert function == "svc_inventory_catalog"
        return "".join(["manager\tLinux\n", *(f"directory\t{item}\n" for item in (self.directory, *self.others))])

    def call(self, function, *args, timeout=30):
        if function == "svc_inventory_catalog":
            return SimpleNamespace(returncode=0, stdout=self.read(function), stderr="")
        if function == "svc_activation_start":
            self.calls.append((function, args))
            if self.fail_start:
                raise TimeoutError()
            self.state = "enabled loaded active"
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if function == "svc_activation_reload":
            self.state = "disabled loaded inactive"
        return super().call(function, *args, timeout=timeout)


def added_intent(tmp_path, monkeypatch, *, timer_owned=False):
    source = tmp_path / "generated" / "example.service"
    source.parent.mkdir()
    source.write_bytes(b"[Service]\nExecStart=/bin/true\n")
    directory = tmp_path / "native"
    directory.mkdir()
    row = {"kind": "added", "target": source.name, "manager": "Linux", "domain": "", "installed": [],
           "phase": "required", "scheduled": timer_owned, "bot_binding": None,
           "disposition": "resident", "destination": str(directory / source.name),
           "search_directories": [str(directory)],
           "declaration": {"source": str(source), "working_directory": str(tmp_path),
                           "environment": [], "scope": "host"},
           "candidate": {"sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                         "mode": source.stat().st_mode & 0o777,
                         "content": {"base64": base64.b64encode(source.read_bytes()).decode()}},
           "enabled": True, "enroll": True, "run_at_load": False}
    monkeypatch.setattr(services, "current_git_declarations", lambda *_: [SimpleNamespace(
        source=source, working_directory=tmp_path, environment=())])
    monkeypatch.setattr(services, "collect_enrollment", lambda *a, **kw: SimpleNamespace(require_complete=lambda: None))
    return row, AddedNative(directory)


def test_added_timer_owned_service_is_published_without_off_schedule_start(tmp_path, monkeypatch):
    row, native = added_intent(tmp_path, monkeypatch, timer_owned=True)
    store = Store(tmp_path, row)
    services.quiesce_consumer(store, row["target"], native)
    services.observe_quiet(store, row["target"], native)
    services.restore_consumer(store, row["target"], native, {"data_root": str(tmp_path)})
    assert Path(row["destination"]).read_bytes() == Path(row["declaration"]["source"]).read_bytes()
    assert store.record["consumers"][row["target"]]["restore"] == "done"
    assert not any(name in {"svc_activation_start", "svc_activation_resume", "svc_activation_pause"}
                   for name, _ in native.calls)


def test_added_unknown_start_observes_without_repeating_or_recreating(tmp_path, monkeypatch):
    row, native = added_intent(tmp_path, monkeypatch)
    store = Store(tmp_path, row)
    native.fail_start = True
    with pytest.raises(Exception):
        services.restore_consumer(store, row["target"], native, {"data_root": str(tmp_path)})
    with pytest.raises(UpdateError, match="pending"):
        services.restore_consumer(store, row["target"], native, {"data_root": str(tmp_path)})
    assert sum(name == "svc_activation_start" for name, _ in native.calls) == 1
    Path(row["destination"]).unlink()
    with pytest.raises(UpdateError, match="disappeared"):
        services.restore_consumer(store, row["target"], native, {"data_root": str(tmp_path)})
    assert not Path(row["destination"]).exists()


def test_added_collision_refuses_without_replacing_foreign_file(tmp_path, monkeypatch):
    row, native = added_intent(tmp_path, monkeypatch)
    installed = Path(row["destination"])
    installed.write_bytes(b"foreign")
    with pytest.raises(UpdateError, match="service example.service is already there"):
        services.quiesce_consumer(Store(tmp_path, row), row["target"], native)
    assert installed.read_bytes() == b"foreign"
    assert native.calls == []


def test_candidate_initial_and_added_bindings_allow_but_removal_refuses():
    item = {"platform": "Linux", "source": "/generated/example.service",
            "working_directory": "/root", "scope": "host"}
    candidate = {"installation": "/install", "data_root": "/root", "units": [item]}
    services.validate_candidate_consumers(None, candidate, "Linux")
    services.validate_candidate_consumers({**candidate, "units": []}, candidate, "Linux")
    # The refusal names each removed unit and the likeliest cause (2026-12-10).
    with pytest.raises(UpdateError, match="removal is unsupported in this update: example.service; if a listed "
                                          "unit is a host job.*check that CLAUDLOBBY_HOST_SYSTEM_YAML names that file"):
        services.validate_candidate_consumers(candidate, {**candidate, "units": []}, "Linux")


def test_a_change_that_takes_a_bot_off_lets_only_that_bots_service_go():
    def unit(name, fleet=None, bot=None):
        return {"platform": "Linux", "source": f"/generated/{name}.service", "working_directory": "/root",
                "scope": "bot" if bot else "host", "fleet": fleet, "bot": bot}
    lead, scout, other, job = unit("a", "web-app", "lead"), unit("b", "web-app", "scout"), unit("c", "docs-site", "scout"), unit("nightly")
    old = {"installation": "/install", "data_root": "/root", "units": [lead, scout, other, job],
           "fleets": {name: {"manifest": f"/root/local/{name}/fleet.yaml"} for name in ("web-app", "docs-site")}}

    def without(*gone):
        services.validate_candidate_consumers(old, {**old, "units": [row for row in old["units"] if row not in gone]}, "Linux",
                                              leaves=("web-app", "scout"))
    without(scout)
    without()
    for also in (lead, other, job):  # another bot of its team, one of the same name in another team, a job of the computer
        for gone in ((also,), (scout, also)):
            with pytest.raises(UpdateError):
                without(*gone)


def test_a_bot_taken_out_of_its_teams_file_is_named_with_the_way_back():
    def unit(name, fleet=None, bot=None):
        return {"platform": "Linux", "source": f"/generated/{name}.service", "working_directory": "/root",
                "scope": "bot" if bot else "host", "fleet": fleet, "bot": bot}

    def snapshot(*units, fleets=("web-app", "docs-site")):
        return {"installation": "/install", "data_root": "/root", "units": list(units),
                "fleets": {name: {"manifest": f"/root/local/{name}/fleet.yaml"} for name in fleets}}
    lead, scout, briefing, job = (unit("a", "web-app", "lead"), unit("b", "web-app", "scout"),
                                  {**unit("x.briefing-scout-morning", "web-app"), "scope": "fleet"}, unit("nightly"))
    writer = unit("d", "docs-site", "writer")
    old = snapshot(lead, scout, briefing, writer, job)

    def refusal(*units, **kinds):
        with pytest.raises(UpdateError) as caught:
            services.validate_candidate_consumers(old, snapshot(*units, **kinds), "Linux")
        return str(caught.value)
    assert refusal(lead, writer, job) == (
        "scout was taken out of /root/local/web-app/fleet.yaml. Taking a bot out isn't supported yet. "
        "Put it back. To leave it down, use bot stop.")
    assert refusal(lead, job).startswith("writer was taken out of /root/local/docs-site/fleet.yaml. "
                                         "scout was taken out of /root/local/web-app/fleet.yaml. ")
    # A briefing slot and the code audit sweep can leave a team that stays. Anything else keeps the units' names:
    # a host job, another job of the team, the sweep of a team that is gone, a whole team.
    services.validate_candidate_consumers(old, snapshot(lead, scout, writer, job), "Linux")
    assert "native consumers; removal is unsupported in this update: nightly.service;" in refusal(lead, scout, writer)
    sweep = {**unit("x.code-audit-sweep", "web-app"), "scope": "fleet"}
    old["units"].append(sweep)
    services.validate_candidate_consumers(old, snapshot(lead, scout, briefing, writer, job), "Linux")
    assert "x.code-audit-sweep.service" in refusal(writer, job, fleets=("docs-site",))
    old["units"].remove(sweep)
    other = {**unit("x.pulse", "web-app"), "scope": "fleet"}
    old["units"].append(other)
    assert "x.pulse.service" in refusal(lead, scout, briefing, writer, job)
    old["units"].remove(other)
    assert "candidate removes native consumers" in refusal(lead, scout, briefing, job, fleets=("web-app",))


def test_new_darwin_schedule_loads_without_kickstart(tmp_path, monkeypatch):
    import plistlib
    row, native = added_intent(tmp_path, monkeypatch)
    source = Path(row["declaration"]["source"])
    content = plistlib.dumps({"Label": "example", "ProgramArguments": ["/bin/true"],
                             "StartInterval": 60})
    source.write_bytes(content)
    row.update(manager="Darwin", target="user/123/example", scheduled=True,
               candidate={"sha256": hashlib.sha256(content).hexdigest(),
                          "mode": source.stat().st_mode & 0o777,
                          "content": {"base64": base64.b64encode(content).decode()}})
    native.state = "unchanged unloaded inactive"
    monkeypatch.setattr(services, "observe_added_absence", lambda *_: {"absent": True})
    store = Store(tmp_path, row)
    services.restore_consumer(store, row["target"], native, {"data_root": str(tmp_path)})
    assert native.state == "unchanged loaded inactive"
    assert sum(name == "svc_activation_resume" for name, _ in native.calls) == 1
    assert not any(name == "svc_activation_start" for name, _ in native.calls)


@pytest.mark.parametrize("manager, state", [("Linux", "not-found not-found inactive"),
                                            ("Darwin", "unchanged unloaded inactive")])
@pytest.mark.parametrize("disposition", ["running", "stopped"])
@pytest.mark.parametrize("recorded", [True, False])
def test_the_stop_accepts_a_bot_only_when_a_recorded_stop_took_its_unit_away(tmp_path, monkeypatch, manager, state,
                                                                             recorded, disposition):
    """`bot stop` came after the update noted the bot, running or with only its session down, and before its turn."""
    from claudlobby.stop_record import write_stop
    row = intent(tmp_path)
    row.update(manager=manager, bot_binding=[str(tmp_path), "example", str(tmp_path / "tmux")], disposition=disposition,
               saved_native="enabled loaded active", restore_native="enabled loaded active")
    key, store, native = row["target"], Store(tmp_path, row), Native()
    monkeypatch.setattr(services, "_darwin", lambda *_: None)
    monkeypatch.setattr(services, "assert_quiescent", lambda *_, **__: SimpleNamespace(details={}))
    (tmp_path / "data").mkdir()
    if recorded:
        write_stop(tmp_path, by="operator", reason=None, request_id="one")
    Path(services._file(row)).unlink()
    native.state = state
    if not recorded:
        with pytest.raises((UpdateError, OSError, RuntimeError)):
            services.quiesce_consumer(store, key, native)
        assert "stop" not in store.record["consumers"][key]
        return
    services.quiesce_consumer(store, key, native)
    now = store.record["consumers"][key]
    assert (now["stop"], now["stop_asked"], now["session_gone"]) == ("done", True, True) and "park" not in now
    assert services.restore_consumer(store, key, native, {"data_root": str(tmp_path)})["restore"] == "done"
    assert not Path(services._file(row)).exists() and native.state == state


@pytest.mark.parametrize("cut_off", [False, True])
@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
def test_a_bot_that_was_asked_to_stop_is_published_and_left_down(tmp_path, monkeypatch, manager, cut_off):
    """It ran when the update began; the stop came since (update_operation._asked_to_stop)."""
    import plistlib
    row = intent(tmp_path)
    states = {"Linux": ("enabled loaded active", "enabled loaded inactive"),
              "Darwin": ("unchanged loaded active", "unchanged unloaded inactive")}[manager]
    row.update(manager=manager, bot_binding=[str(tmp_path), "example", str(tmp_path / "tmux")], disposition="running",
               saved_native=states[0], restore_native=states[0])
    if manager == "Darwin":
        Path(row["generated"]["path"]).write_bytes(
            plistlib.dumps({"RunAtLoad": True, "ProgramArguments": ["/bin/true"]}))
        monkeypatch.setattr(services, "_darwin", lambda *_: None)
    store, native = Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    native.state = "unchanged unloaded inactive" if manager == "Darwin" else "masked-runtime masked inactive"
    store.record["consumers"][row["target"]]["stop_asked"] = True
    if cut_off:
        store.record["consumers"][row["target"]]["restore"] = "files"
    assert services.restore_consumer(store, row["target"], native, {"data_root": str(tmp_path)})["restore"] == "done"
    assert native.state == states[1] and Path(services._file(row)).is_file()
    assert store.record["consumers"][row["target"]]["intent"]["disposition"] == "running"
    called = [name for name, _ in native.calls]
    assert not {"svc_activation_start", "svc_activation_bot_fence", "svc_activation_bot_ready"} & set(called)
    assert all(args[3:] == () for name, args in native.calls if name == "svc_activation_resume")
    before = len(called)
    services.restore_consumer(store, row["target"], native, {"data_root": str(tmp_path)})  # a second pass
    assert not {"svc_activation_start", "svc_activation_resume"} & {name for name, _ in native.calls[before:]}


@pytest.mark.parametrize("retry", [False, True])
def test_a_bot_this_update_parked_and_that_was_asked_to_stop_is_put_back_and_left_down(tmp_path, monkeypatch, retry):
    """The unit is parked under the intent as it was frozen, when the bot ran."""
    row = intent(tmp_path)
    row.update(bot_binding=[str(tmp_path), "example", str(tmp_path / "tmux")], disposition="running",
               saved_native="enabled loaded active", restore_native="enabled loaded active")
    key, store, native = row["target"], Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    monkeypatch.setattr(services, "assert_quiescent", lambda *_, **__: SimpleNamespace(details={}))
    native.state, native.session = "enabled loaded active", "ready"
    services.quiesce_consumer(store, key, native)
    assert not Path(services._file(row)).exists()
    store.record["consumers"][key].update(stop_asked=True, **({"restore": "files"} if retry else {}))
    assert services.restore_consumer(store, key, native, {"data_root": str(tmp_path)})["restore"] == "done"
    assert Path(services._file(row)).is_file() and native.state == "enabled loaded inactive"


def test_a_retry_does_not_publish_a_bot_whose_stop_was_carried_out_since(tmp_path, monkeypatch):
    from claudlobby.stop_record import write_stop
    row = intent(tmp_path)
    row.update(bot_binding=[str(tmp_path), "example", str(tmp_path / "tmux")], disposition="running")
    store, native = Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    store.record["consumers"][row["target"]].update(stop_asked=True, restore="files")
    Path(services._file(row)).unlink()
    (tmp_path / "data").mkdir()
    write_stop(tmp_path, by="operator", reason=None, request_id="one")
    native.state = "not-found not-found inactive"
    assert services.restore_consumer(store, row["target"], native, {"data_root": str(tmp_path)})["restore"] == "done"
    assert not Path(services._file(row)).exists()
    assert [name for name, _ in native.calls] == ["svc_inventory_state"]


@pytest.mark.parametrize("retry", [False, True])
def test_a_stop_record_alone_does_not_leave_a_bots_unit_parked(tmp_path, monkeypatch, retry):
    """A stop writes its record first, so one that was cut off leaves it beside a unit still to be put back."""
    from claudlobby.stop_record import write_stop
    row = intent(tmp_path)
    row.update(bot_binding=[str(tmp_path), "example", str(tmp_path / "tmux")], disposition="running")
    store, native = Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    parked = services._park_path(store, row)
    parked.parent.mkdir(parents=True, exist_ok=True)
    Path(services._file(row)).rename(parked)
    native.state = "masked-runtime masked inactive"
    store.record["consumers"][row["target"]].update(stop_asked=True, **({"restore": "files"} if retry else {}))
    (tmp_path / "data").mkdir(exist_ok=True)
    write_stop(tmp_path, by="operator", reason=None, request_id="one")
    assert services.restore_consumer(store, row["target"], native, {"data_root": str(tmp_path)})["restore"] == "done"
    assert Path(services._file(row)).is_file() and native.state == "disabled loaded inactive"
    assert "svc_activation_start" not in [name for name, _ in native.calls]


@pytest.mark.parametrize("phase", ["files", "pending"])
@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
def test_a_retry_accepts_a_bot_that_somebody_started_after_its_stop(tmp_path, monkeypatch, phase, manager):
    """Else the update would report it for good, and refuse every later update."""
    from claudlobby import update_operation
    row = intent(tmp_path)
    # launchd's job is over once the session runs.
    up = {"Linux": "enabled loaded active", "Darwin": "unchanged loaded inactive"}[manager]
    row.update(manager=manager, bot_binding=[str(tmp_path), "example", str(tmp_path / "tmux")], disposition="running",
               saved_native=up, restore_native=up)
    key, store, native = row["target"], Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    # The new session is not the one the update saved.
    store.record["consumers"][key].update(stop_asked=True, restore=phase, restore_error="failed before", checkpoint={
        "kind": "native-session-v1", "session": {"session_id": "old"}})

    def retry():
        update_operation._restore_one(store, key, native, {"data_root": str(tmp_path)}, store.load()["consumers"][key])
        return store.record["consumers"][key]
    native.state, native.session = up, "absent"
    if phase == "pending" and manager == "Linux":
        assert "restore_error" in retry()  # it is up, and its session is not ready yet
    native.session = "ready"
    now = retry()
    assert now["restore"] == "done" and now["outcome"] == services.STARTED_SINCE and "restore_error" not in now
    assert not {"svc_activation_resume", "svc_activation_start"} & {name for name, _ in native.calls}


@pytest.mark.parametrize("manager, added, tried", [("Linux", False, None), ("Linux", False, "files"),
                                                  ("Darwin", False, "files"), ("Darwin", True, "files")])
def test_a_retry_takes_a_bot_that_somebody_started_as_it_runs(tmp_path, monkeypatch, manager, added, tried):
    """#2737: the update never came to start it, and `bot start` did. A readiness mark set after that start is never
    answered, so every `continue` would say that the bot did not report ready."""
    import plistlib
    from claudlobby import update_operation
    row = added_intent(tmp_path, monkeypatch)[0] if added else intent(tmp_path)
    source = Path(row["declaration"]["source"])
    if manager == "Darwin":
        source.write_bytes(plistlib.dumps({"RunAtLoad": True, "ProgramArguments": ["/bin/true"]}))
        monkeypatch.setattr(services, "_darwin", lambda *_: None)
    content, up = source.read_bytes(), {"Linux": "enabled loaded active", "Darwin": "unchanged loaded inactive"}[manager]
    row.update(manager=manager, bot_binding=[str(tmp_path), "example", str(tmp_path / "tmux")], disposition="running",
               saved_native=up, restore_native=up)
    if added:
        row.update(run_at_load=True, candidate={"sha256": hashlib.sha256(content).hexdigest(),
            "mode": source.stat().st_mode & 0o777, "content": {"base64": base64.b64encode(content).decode()}})
        Path(row["destination"]).write_bytes(content)
        Path(row["destination"]).chmod(source.stat().st_mode & 0o777)
    else:
        declarations(monkeypatch, row)
    key, store, native = row["target"], Store(tmp_path, row), Native()
    # The session that `bot start` brought up is not the one the update saved.
    store.record["consumers"][key].update(restore=tried, restore_error="failed before", service_back=False, checkpoint={
        "kind": "native-session-v1", "session": {"session_id": "old"}})
    native.state, native.session = up, "ready"
    update_operation._restore_one(store, key, native, {"data_root": str(tmp_path)}, store.load()["consumers"][key])
    now = store.record["consumers"][key]
    assert (now["restore"], now.get("outcome"), now.get("restore_error")) == ("done", services.STARTED_SINCE, None)
    assert not {"svc_activation_bot_fence", "svc_activation_start"} & {name for name, _ in native.calls}
    # The pause's mask is taken away, and the call names no start of the update's own.
    assert [args[3:] for name, args in native.calls if name == "svc_activation_resume"] == [()]


def test_a_start_that_is_cut_off_leaves_nothing_of_what_the_try_before_it_read(tmp_path, monkeypatch):
    """#2737: the unit is loaded and starting by then, so it is no longer true that its service is not back."""
    from claudlobby import git_update, update_operation
    from claudlobby.installation import bots_not_put_back

    class Cut(BaseException):
        pass

    def cut(*_args):
        raise Cut()
    row = intent(tmp_path)
    row.update(bot_binding=[str(tmp_path), "example", str(tmp_path / "tmux")], disposition="running",
               saved_native="enabled loaded active", restore_native="enabled loaded active")
    key, store, native = row["target"], Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    store.record["consumers"][key].update(restore="files", restore_error="failed before", service_back=False)
    store.record.update(phase="done", health_errors={key: "failed before"})
    assert bots_not_put_back(store.record) == {str(tmp_path)}
    monkeypatch.setattr(services, "_prepare_bot_readiness", lambda *_: None)
    monkeypatch.setattr(services, "_wait_bot_readiness", cut)
    with pytest.raises(Cut):
        update_operation._restore_one(store, key, native, {"data_root": str(tmp_path)}, store.load()["consumers"][key])
    assert native.state == "enabled loaded active" and bots_not_put_back(store.record) == frozenset()
    assert "the reason is in claudlobby host update status --full" in git_update.unhealthy_words(store.record)


@pytest.mark.parametrize("asked", [False, True])
def test_a_retry_accepts_a_bot_that_somebody_stopped_after_it_did_not_come_back(tmp_path, monkeypatch, asked):
    from claudlobby import update_operation
    from claudlobby.stop_record import write_stop
    row = intent(tmp_path)
    row.update(bot_binding=[str(tmp_path), "example", str(tmp_path / "tmux")], disposition="running",
               saved_native="enabled loaded active", restore_native="enabled loaded active")
    key, store, native = row["target"], Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    store.record["consumers"][key].update(
        restore="pending", publication_complete=True, restore_error="not ready",
        checkpoint={"kind": "native-session-v1", "session": {"session_id": "old"}},
        **({"stop_asked": True} if asked else {}))
    (tmp_path / "data").mkdir()
    write_stop(tmp_path, by="operator", reason=None, request_id="one")
    Path(services._file(row)).unlink()
    native.state = "not-found not-found inactive"
    update_operation._restore_one(store, key, native, {"data_root": str(tmp_path)}, store.load()["consumers"][key])
    now = store.record["consumers"][key]
    assert now["restore"] == "done" and "restore_error" not in now and not Path(services._file(row)).exists()


def test_an_old_stop_record_and_a_reboot_do_not_leave_a_bot_down(tmp_path, monkeypatch):
    """Nobody asked for a stop: the unit is missing because the update parked it, and the reboot took its mask."""
    from claudlobby.stop_record import write_stop
    row = intent(tmp_path)
    row.update(bot_binding=[str(tmp_path), "example", str(tmp_path / "tmux")], disposition="running")
    store, native = Store(tmp_path, row), Native()
    declarations(monkeypatch, row)
    (tmp_path / "data").mkdir()
    write_stop(tmp_path, by="operator", reason=None, request_id="one")
    parked = services._park_path(store, row)
    parked.parent.mkdir(parents=True)
    Path(services._file(row)).rename(parked)
    store.record["consumers"][row["target"]]["restore"] = "files"
    native.state = "not-found not-found inactive"
    monkeypatch.setattr(services, "_prepare_bot_readiness", lambda *_: None)
    monkeypatch.setattr(services, "_wait_bot_readiness", lambda *_: True)
    services.restore_consumer(store, row["target"], native, {"data_root": str(tmp_path)})
    assert Path(services._file(row)).is_file() and "svc_activation_resume" in [name for name, _ in native.calls]


class StartingBotNative(Native):
    """launchd acknowledges bootstrap before the private bot session is ready."""
    def __init__(self, store, target, *, fail_ready=False):
        super().__init__()
        self.store, self.target, self.fail_ready = store, target, fail_ready
        self.state, self.session = "unchanged unloaded inactive", "unknown"
        self.ready_timeouts = []

    def call(self, function, *args, timeout=30):
        if function == "svc_activation_bot_fence":
            self.calls.append((function, args))
            return SimpleNamespace(returncode=0, stdout="210\tRR_FENCE_original", stderr="")
        if function == "svc_activation_resume":
            progress = self.store.load()["consumers"][self.target]
            assert progress["restore"] == "pending"
            assert progress["readiness"] == {"ceiling": 210, "token": "RR_FENCE_original"}
            self.calls.append((function, args))
            self.state = "unchanged loaded inactive"
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if function == "svc_activation_bot_ready":
            self.calls.append((function, args))
            self.ready_timeouts.append(timeout)
            assert self.session == "unknown"
            if self.fail_ready:
                return SimpleNamespace(returncode=3, stdout="", stderr="readiness unverified")
            self.session = "ready"
            return SimpleNamespace(returncode=0, stdout="session-ready", stderr="")
        return super().call(function, *args, timeout=timeout)


@pytest.mark.parametrize("gone", [False, True])
@pytest.mark.parametrize("added", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
def test_launchd_bot_waits_for_original_readiness_without_replaying_start(tmp_path, monkeypatch, added, interrupted, gone):
    import plistlib
    row = added_intent(tmp_path, monkeypatch)[0] if added else intent(tmp_path)
    content = plistlib.dumps({"RunAtLoad": True, "ProgramArguments": ["/bin/true"]})
    source = Path(row["declaration"]["source"])
    source.write_bytes(content)
    row.update(manager="Darwin", target="user/123/example", scheduled=False,
               bot_binding=[str(tmp_path), "example", str(tmp_path / "tmux")], disposition="running")
    if added:
        row.update(run_at_load=True, candidate={"sha256": hashlib.sha256(content).hexdigest(),
            "mode": source.stat().st_mode & 0o777, "content": {"base64": base64.b64encode(content).decode()}})
        monkeypatch.setattr(services, "observe_added_absence", lambda *_: {"absent": True})
    else:
        row["saved_native"] = row["restore_native"] = "unchanged loaded active"
        declarations(monkeypatch, row)
        monkeypatch.setattr(services, "_darwin", lambda *_: None)
    store = Store(tmp_path, row)
    if gone:
        # A bot marked session-gone is restored as frozen, exactly as a bot that was running.
        store.record["consumers"][row["target"]]["session_gone"] = True
    native = StartingBotNative(store, row["target"], fail_ready=interrupted)
    snapshot = {"data_root": str(tmp_path)}
    if interrupted:
        with pytest.raises(RuntimeError):
            services.restore_consumer(store, row["target"], native, snapshot)
        assert store.load()["consumers"][row["target"]]["restore"] == "pending"
        native.fail_ready = False
    result = services.restore_consumer(store, row["target"], native, snapshot)
    assert result["restore"] == "done"
    assert sum(name == "svc_activation_resume" for name, _ in native.calls) == 1
    assert sum(name == "svc_activation_bot_fence" for name, _ in native.calls) == 1
    # The fence keeps the bot's own ceiling and notes nothing. The bootstrap that
    # starts the bot (it launches at load) carries the bot and the start's cause
    # for the unit's start-bot.sh.
    assert [args[2:] for name, args in native.calls if name == "svc_activation_bot_fence"] == [()]
    assert [args[3:] for name, args in native.calls if name == "svc_activation_resume"] == [
        (str(tmp_path), "update")]
    assert not any(name == "svc_activation_start" for name, _ in native.calls)
    ready = [args for name, args in native.calls if name == "svc_activation_bot_ready"]
    assert ready == [(str(tmp_path), str(tmp_path), "210", "RR_FENCE_original", str(tmp_path / "tmux"))] * (2 if interrupted else 1)
    assert native.ready_timeouts == [240] * len(ready)


@pytest.mark.parametrize("linked", [False, True])
def test_freeze_new_consumer_binds_absence_and_persistent_enablement(tmp_path, linked):
    from claudlobby.supervision_inventory import UnitDeclaration
    directory, shared, link = _linked_search_list(tmp_path)
    others = (link, shared) if linked else ()
    source = tmp_path / "generated.service"
    content = b"[Service]\nExecStart=/bin/true\n[Install]\nWantedBy=default.target\n"
    item = {"sha256": hashlib.sha256(content).hexdigest(), "mode": 0o644,
            "phase": "required", "scope": "host", "working_directory": str(tmp_path),
            "fleet": None, "bot": None, "service": None, "enroll": True}
    snapshot = {"supervision": {"manager": "Linux", "domain": "", "directory": str(directory)}}
    declaration = UnitDeclaration(source, "host", tmp_path, "", (), None, None, None)
    native = AddedNative(directory, *others)
    row = services._freeze_added(snapshot, native, directory, declaration, item, content, set())
    assert row["kind"] == "added" and row["absence"]["absent"]
    assert row["search_directories"] == [str(path) for path in (directory, *others)]
    assert "saved_native" not in row and row["installed"] == []
    assert row["enablement"]["path"] == str(directory / "default.target.wants" / source.name)
    assert not Path(row["destination"]).exists()


@pytest.mark.parametrize("found", ["definition", "loaded"])
@pytest.mark.parametrize("manager, domain, target, name", [
    ("Linux", "", "example-pulse.timer", "example-pulse.timer"),
    ("Darwin", "gui/501", "gui/501/example-pulse", "example-pulse.plist"),
])
def test_a_new_service_whose_name_is_taken_is_named_in_the_refusal(tmp_path, monkeypatch, manager, domain, target, name, found):
    if found == "definition":
        (tmp_path / name).write_text("of another installation\n")
    monkeypatch.setattr(services, "_catalog", lambda _: (
        manager, domain, [tmp_path], set(), {name: "active"} if found == "loaded" else {}))
    row = {"declaration": {"source": f"/generated/{name}"}, "destination": str(tmp_path / name), "manager": manager,
           "domain": domain, "target": target, "search_directories": [str(tmp_path)], "bot_binding": None}
    with pytest.raises(UpdateError) as refused:
        services.observe_added_absence(row, SimpleNamespace(read=lambda _: "catalog"))
    assert str(refused.value) == (f"the service {target.rsplit('/', 1)[-1]} is already there on this account: another "
                                  "installation has it, or left it behind")


@pytest.mark.parametrize("drift", ["domain", "directory", "template"])
def test_independent_absence_rejects_changed_native_witnesses(tmp_path, drift):
    from claudlobby.supervision_runtime import assert_native_absent, RuntimeEvidenceError
    directory = tmp_path / "native"
    directory.mkdir()
    target = "example@.service" if drift == "template" else "example.service"
    lines = f"manager\tLinux\ndirectory\t{directory}\n"
    if drift == "directory":
        lines += f"directory\t{tmp_path / 'other'}\n"
    if drift == "template":
        lines += "loaded\texample@worker.service\n"
    native = SimpleNamespace(call=lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=lines, stderr=""))
    with pytest.raises(RuntimeEvidenceError):
        assert_native_absent(native, manager="Linux", domain="user/123" if drift == "domain" else "",
                             target=target, installed_file=directory / target, search_directories=[directory])


def _linked_search_list(tmp_path):
    """A plain install directory, a directory outside it, and a link to that directory."""
    directory, shared, link = tmp_path / "native", tmp_path / "shared", tmp_path / "linked"
    directory.mkdir()
    shared.mkdir()
    link.symlink_to(shared)
    return directory, shared, link


def _absence_witnesses(directories, state, *, manager="Linux", domain=""):
    """What the manager answers to one absence check: its catalog, then the unit's state."""
    catalog = "".join([f"manager\t{manager}\n", f"domain\t{domain}\n" if domain else "",
                       *(f"directory\t{item}\n" for item in directories)])

    def call(function, *_args, **_kwargs):
        stdout = catalog if function == "svc_inventory_catalog" else state
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
    return SimpleNamespace(call=call)


@pytest.mark.parametrize("manager,domain,target,name,state", [
    ("Linux", "", "example.service", "example.service", "not-found not-found inactive"),
    ("Darwin", "gui/501", "gui/501/example", "example.plist", "unchanged unloaded inactive"),
])
def test_independent_absence_accepts_a_link_on_the_search_list(tmp_path, manager, domain, target, name, state):
    from claudlobby.supervision_runtime import assert_native_absent
    directory, shared, link = _linked_search_list(tmp_path)
    directories = [directory, link, shared]
    evidence = assert_native_absent(_absence_witnesses(directories, state, manager=manager, domain=domain),
                                    manager=manager, domain=domain, target=target,
                                    installed_file=directory / name, search_directories=directories)
    assert evidence.details["absent"] is True


@pytest.mark.parametrize("unit,state,refusal", [
    ("file", "not-found not-found inactive", "already exists"),
    ("dangling link", "not-found not-found inactive", "already exists"),
    ("only the manager sees it", "disabled loaded inactive", "absence is unproved"),
])
def test_independent_absence_sees_a_unit_behind_a_linked_directory(tmp_path, unit, state, refusal):
    from claudlobby.supervision_runtime import assert_native_absent, RuntimeEvidenceError
    directory, shared, link = _linked_search_list(tmp_path)
    if unit == "file":
        (shared / "example.service").write_text("[Service]\nExecStart=/bin/true\n")
    elif unit == "dangling link":
        (shared / "example.service").symlink_to(tmp_path / "gone")
    directories = [directory, link]
    with pytest.raises(RuntimeEvidenceError, match=refusal):
        assert_native_absent(_absence_witnesses(directories, state), manager="Linux", domain="",
                             target="example.service", installed_file=directory / "example.service",
                             search_directories=directories)


@pytest.mark.parametrize("placement", ["link", "under a link", "relative entry"])
def test_independent_absence_refuses_a_bad_placement(tmp_path, placement):
    from claudlobby.supervision_runtime import assert_native_absent, RuntimeEvidenceError
    directory, shared, link = _linked_search_list(tmp_path)
    (shared / "user").mkdir()
    directories = {"link": [link], "under a link": [link / "user"],
                   "relative entry": [directory, Path("relative")]}[placement]
    native = _absence_witnesses(directories, "not-found not-found inactive")
    with pytest.raises(RuntimeEvidenceError, match="invalid frozen native placement"):
        assert_native_absent(native, manager="Linux", domain="", target="example.service",
                             installed_file=directories[0] / "example.service", search_directories=directories)


# Shared native contracts survive removal of the activation coordinator.
import signal
import socket
import subprocess
from claudlobby import supervision_runtime as runtime
from claudlobby.supervision_inventory import Adapter as NativeAdapter

NATIVE = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts"

def test_high_linux_boot_rung_extends_only_its_exact_start_budget():
    assert runtime.unit_start_budget(Path("worker.service"),
            b"[Service]\nExecStartPre=/bin/sleep 33\n") == 63
    assert runtime.unit_start_budget(Path("worker.service"), b"[Service]\n") == 30
    with pytest.raises(runtime.RuntimeEvidenceError, match="unsupported published boot delay"):
        runtime.unit_start_budget(Path("worker.service"), b"ExecStartPre=/bin/sh -c 'sleep 33'\n")



def test_a_unit_start_budget_counts_only_a_linux_units_boot_delay():
    """bot start and restart size their enroll call with it too (#2087)."""
    assert runtime.unit_start_budget(Path("worker.service"),
            b"[Service]\nExecStartPre=/bin/sleep 30\n") == 60
    assert runtime.unit_start_budget(Path("worker.plist"), b"ExecStartPre=/bin/sleep 30\n") == 30



def _runtime_bash(script, *args, env=None):
    process = subprocess.Popen(["/bin/bash", "-c", script, "activation-fixture", *map(str, args)],
                               text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               start_new_session=True, env=env)
    try:
        stdout, stderr = process.communicate(timeout=8)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=3)
        raise
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)



@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
def test_native_exact_start_refuses_active_or_foreign_before_effect(tmp_path, manager):
    file = tmp_path / ("worker.service" if manager == "Linux" else "worker.plist")
    file.write_text("candidate bytes\n")
    target = "worker.service" if manager == "Linux" else "gui/501/worker"
    script = r'''
. "$1/supervisor.sh"
_OS="$2"; file="$3"; target="$4"; mode="$5"; trace="$6"; native_state="$7"
printf '%s' initial > "$native_state"
systemctl() {
    printf '%s\n' "$*" >> "$trace"
    case "$2" in
        show)
            phase=$(cat "$native_state"); load=loaded; active=inactive; enabled=disabled; fragment="$file"
            if [ "$mode" = refuse ]; then fragment=/foreign.service
            elif [ "$phase" = initial ]; then load=masked; enabled=masked-runtime; fragment=/dev/null
            elif [ "$phase" = started ]; then active=active; fi
            printf 'Id=%s\nLoadState=%s\nActiveState=%s\nSubState=dead\nUnitFileState=%s\nFragmentPath=%s\nControlGroup=\nMainPID=0\nControlPID=0\n' \
                "$target" "$load" "$active" "$enabled" "$fragment" ;;
        unmask) printf '%s' unmasked > "$native_state" ;;
        start) printf '%s' started > "$native_state" ;;
    esac
}
launchctl() {
    printf '%s\n' "$*" >> "$trace"
    case "$1" in
        manageruid) echo 501 ;; managername) echo Aqua ;;
        list)
            printf 'PID Status Label\n'
            if [ "$mode" = refuse ] || [ "$(cat "$native_state")" = started ]; then
                printf '123 0 worker\n'
            fi ;;
        bootstrap) printf '%s' started > "$native_state" ;;
    esac
}
svc_activation_start "$file" "$target"
'''
    trace, native_state = tmp_path / "calls", tmp_path / "state"
    refused = _runtime_bash(script, NATIVE, manager, file, target, "refuse", trace, native_state)
    assert refused.returncode == 3
    assert "start " not in trace.read_text() and "bootstrap " not in trace.read_text()
    trace.write_text("")
    started = _runtime_bash(script, NATIVE, manager, file, target, "allow", trace, native_state)
    assert started.returncode == 0, started.stderr
    assert started.stdout.strip() == "start-requested"
    calls = trace.read_text()
    if manager == "Linux":
        assert "--user unmask --runtime worker.service" in calls
        assert calls.index("unmask") < calls.index("--user start worker.service")
    else:
        assert f"bootstrap gui/501 {file}" in calls
    assert "enable" not in calls and "restart" not in calls and "install" not in calls
    assert file.read_text() == "candidate bytes\n"



def _native_confirm_cli(bot, tmpdir, *, observations=None):
    """Isolate bridge/tmux readiness while executing the real receipt verifier."""
    import sys
    from claudlobby import native_session
    from tests.test_native_session import Observation, retain_native_session
    (bot / "data").mkdir(exist_ok=True)
    adapter = Observation(bot.parent)
    retain_native_session(bot, "fixture-worker", Path(tmpdir), bot / "account", adapter)
    cli = bot / "fixture-cli"
    cli.write_text("#!" + sys.executable + "\n"
        "import sys\nfrom pathlib import Path\nfrom claudlobby.native_session import confirm, NativeSessionPending\n"
        "assert sys.argv[1] == '--root' and sys.argv[3:5] == ['_native-session','confirm']\n"
        "trace = " + repr(str(observations) if observations else None) + "\n"
        "def record(value):\n"
        "    if trace:\n"
        "        with Path(trace).open('a') as stream: stream.write(value + '\\n')\n"
        "record('attempt')\n"
        "try:\n    value = confirm(Path(sys.argv[5]))\n"
        "except NativeSessionPending:\n    record('pending')\n    raise SystemExit(75)\n"
        "assert value['label'] == sys.argv[6] and value['tmpdir'] == sys.argv[7]\n"
        "record('confirmed')\n")
    cli.chmod(0o700)
    with (bot / "bot.conf").open("a") as stream:
        stream.write("CLAUDLOBBY_CLI=" + str(cli) + "\n")
    return bot / "data" / native_session.NAME


def test_real_restart_policy_fence_is_verified_and_ready_uses_same_marker(tmp_path):
    bot = tmp_path / "bots/worker"
    bot_tmpdir = tmp_path / "private-tmux"
    bot.mkdir(parents=True)
    (bot / "bot.conf").write_text('RC_READY_TIMEOUT_S="001"\nBOT_SERVICE="fixture-worker"\n'
                                  f'TELEGRAM_BOT_HANDLE="fixture_handle"\nTMUX_TMPDIR="{bot_tmpdir}"\n')
    _native_confirm_cli(bot, bot_tmpdir)
    prefix = '''fixture_tmux() { [ "$*" = '-L fixture-worker has-session -t worker' ]; }
TMUX_BIN=fixture_tmux; export TMUX_BIN
. "$1/supervisor.sh"; shift; "$@"'''
    fence = _runtime_bash(prefix, NATIVE, "svc_activation_bot_fence", tmp_path, bot)
    assert fence.returncode == 0, fence.stderr
    ceiling, token = fence.stdout.strip().split("\t")
    assert ceiling == "121"  # actual rr_bot_ceiling, including zero-padded config
    override = _runtime_bash(prefix, NATIVE, "svc_activation_bot_fence", tmp_path, bot, "37")
    assert override.returncode == 0 and override.stdout.split("\t", 1)[0] == "37"
    assert _runtime_bash(prefix, NATIVE, "svc_activation_bot_fence", tmp_path, bot, "0").returncode != 0
    log = bot / "logs/startup.log"
    assert token in log.read_text()
    with log.open("a") as out:
        out.write("BRIDGE_READY fixture\n")
    ready = _runtime_bash(prefix, NATIVE, "svc_activation_bot_ready", tmp_path, bot, "0", token, bot_tmpdir)
    assert ready.returncode == 0 and ready.stdout.strip() == "bridge-ready"
    missing = _runtime_bash(prefix, NATIVE, "svc_activation_bot_ready", tmp_path, bot, "0", "absent-marker", bot_tmpdir)
    assert missing.returncode != 0
    log.unlink()
    log.mkdir()  # bridge_fence_write is best-effort; the new boundary must refuse
    failed = _runtime_bash(prefix, NATIVE, "svc_activation_bot_fence", tmp_path, bot)
    assert failed.returncode != 0



@pytest.mark.parametrize(("extra_conf", "accepted", "rejected", "readiness"), [
    ("", "READY — non-channel bot, no poller to await",
     "BRIDGE_READY — Telegram poller up", "session-ready"),
    ('TELEGRAM_BOT_HANDLE="fixture_handle"\nEXPECT_NO_TOKEN=1\n',
     "BRIDGE_SKIP — no token by design (EXPECT_NO_TOKEN); canary/throwaway, no alert",
     "READY — non-channel bot, no poller to await", "session-ready"),
    ('TELEGRAM_BOT_HANDLE="fixture_handle"\nEXPECT_NO_TOKEN=1\n',
     "BRIDGE_READY — Telegram poller up",
     "READY — non-channel bot, no poller to await", "bridge-ready"),
    ('TELEGRAM_BOT_HANDLE="fixture_handle"\n',
     "BRIDGE_READY — Telegram poller up",
     "BRIDGE_SKIP — no token by design (EXPECT_NO_TOKEN); canary/throwaway, no alert",
     "bridge-ready"),
])
def test_native_bot_readiness_accepts_only_configured_post_fence_outcome(
    tmp_path, extra_conf, accepted, rejected, readiness
):
    bot = tmp_path / "bots/worker"
    bot_tmpdir = tmp_path / "private-tmux"
    bot.mkdir(parents=True)
    (bot / "bot.conf").write_text(f'BOT_SERVICE="fixture-worker"\nTMUX_TMPDIR="{bot_tmpdir}"\n' + extra_conf)
    log = bot / "logs/startup.log"
    log.parent.mkdir()
    log.write_text(accepted + "\n")  # an old boot cannot satisfy the new fence
    _native_confirm_cli(bot, bot_tmpdir)
    prefix = '''fixture_tmux() { [ "$*" = '-L fixture-worker has-session -t worker' ]; }
TMUX_BIN=fixture_tmux; export TMUX_BIN
. "$1/supervisor.sh"; shift; "$@"'''
    fence = _runtime_bash(prefix, NATIVE, "svc_activation_bot_fence", tmp_path, bot, "1")
    assert fence.returncode == 0, fence.stderr
    _, token = fence.stdout.strip().split("\t")
    assert _runtime_bash(prefix, NATIVE, "svc_activation_bot_ready", tmp_path, bot, "0", token, bot_tmpdir).returncode != 0
    with log.open("a") as out:
        out.write(rejected + "\n")
    assert _runtime_bash(prefix, NATIVE, "svc_activation_bot_ready", tmp_path, bot, "0", token, bot_tmpdir).returncode != 0
    with log.open("a") as out:
        out.write(accepted + "\n")
    ready = _runtime_bash(prefix, NATIVE, "svc_activation_bot_ready", tmp_path, bot, "0", token, bot_tmpdir)
    assert ready.returncode == 0 and ready.stdout.strip() == readiness
    no_session = _runtime_bash(prefix.replace(
        "fixture_tmux() { [ \"$*\" = '-L fixture-worker has-session -t worker' ]; }",
        "fixture_tmux() { return 1; }",
    ), NATIVE, "svc_activation_bot_ready", tmp_path, bot, "0", token, bot_tmpdir)
    assert no_session.returncode != 0



def test_native_bot_readiness_uses_frozen_tmpdir_instead_of_operator_socket(tmp_path):
    import shutil
    import tempfile
    from tests.conftest import constructed_env

    tmux = shutil.which("tmux")
    if tmux is None:
        pytest.skip("tmux is required for the real private-session contract")
    # Keep the Unix socket short even when pytest's private checkout path is long.
    with tempfile.TemporaryDirectory(prefix="cf-ready-", dir="/tmp") as scratch:
        bot_tmpdir, operator_tmpdir = Path(scratch) / "bot", Path(scratch) / "operator"
        bot_tmpdir.mkdir(mode=0o700)
        operator_tmpdir.mkdir(mode=0o700)
        bot = tmp_path / "bots/worker"
        bot.mkdir(parents=True)
        (bot / "bot.conf").write_text(f'BOT_SERVICE="fixture-worker"\nTMUX_TMPDIR="{bot_tmpdir}"\n')
        _native_confirm_cli(bot, bot_tmpdir)
        env = constructed_env(HOME=tmp_path, TMUX_BIN=tmux, TMUX_TMPDIR=operator_tmpdir)
        bot_env = {**env, "TMUX_TMPDIR": str(bot_tmpdir)}
        prefix = '. "$1/supervisor.sh"; shift; "$@"'
        try:
            subprocess.run([tmux, "-f", "/dev/null", "-L", "fixture-worker", "new-session", "-d", "-s", "worker"],
                           env=bot_env, check=True, capture_output=True, timeout=5)
            fence = _runtime_bash(prefix, NATIVE, "svc_activation_bot_fence", tmp_path, bot, "1", env=env)
            assert fence.returncode == 0, fence.stderr
            _, token = fence.stdout.strip().split("\t")
            with (bot / "logs/startup.log").open("a") as out:
                out.write("READY — non-channel bot, no poller to await\n")
            ready = _runtime_bash(prefix, NATIVE, "svc_activation_bot_ready", tmp_path, bot, "0", token, bot_tmpdir, env=env)
            assert ready.returncode == 0, ready.stderr
            assert ready.stdout.strip() == "session-ready"
            wrong = _runtime_bash(prefix, NATIVE, "svc_activation_bot_ready", tmp_path, bot, "0", token, operator_tmpdir, env=env)
            assert wrong.returncode != 0
            assert not (operator_tmpdir / f"tmux-{os.getuid()}" / "fixture-worker").exists()
        finally:
            subprocess.run([tmux, "-L", "fixture-worker", "kill-server"], env=bot_env,
                           capture_output=True, timeout=5)


def test_adapter_timeout_reaps_its_poll_group_without_delayed_effect(tmp_path, monkeypatch, request):
    """#2493: the outcome never rests on a clock. The timeout starts only once the
    grandchild runs, its late write waits for a gate that opens only at the drain
    after the kill, and that drain returns only after every process holding the
    output pipes has exited, so a stalled parent or child cannot reorder them.
    #2507: a failing run stops at its own line and leaves no poller behind."""
    late, gate = tmp_path / "late", tmp_path / "gate"
    request.addfinalizer(gate.touch)  # a survivor of a failed run writes late and exits

    class Gated(subprocess.Popen):
        started = False

        def communicate(self, input=None, timeout=None):
            if timeout is None:
                gate.touch()  # the drain: a survivor of the kill writes late before it exits
            elif not self.started:  # once: a bounded drain must not wait on a survivor's pipe
                assert self.stdout.readline() == "ready\n"  # the grandchild is in the group
                self.started = True
            return super().communicate(input, timeout)

    monkeypatch.setattr(subprocess, "Popen", Gated)
    with pytest.raises(subprocess.TimeoutExpired):
        NativeAdapter._run(["/bin/bash", "-c", '( echo ready; until [ -e "$2" ]; do /bin/sleep 0.01; done; '
                            'echo late > "$1" ) & wait', "private-timeout", str(late), str(gate)],
                           timeout=0.05, env=dict(os.environ), capture_output=True, text=True)
    assert not late.exists()
    assert gate.exists()  # the drain ran, else no survivor could have written late



def test_quiet_settle_is_the_native_wait_and_widens_the_call_budget(tmp_path):
    """#2227: settle_s reaches svc_activation_quiet as its wait, inside a call
    budget that covers it; without it the native argv and budget are unchanged."""
    calls = []

    class Adapter:
        def call(self, function, *args, timeout=30):
            calls.append((function, args, timeout))
            return subprocess.CompletedProcess(args, 0, "inactive\tcgroup-empty\n", "")

    installed_file = tmp_path / "worker.service"
    args = dict(installed_file=installed_file, target="worker.service")
    runtime.assert_quiescent(Adapter(), **args)
    runtime.assert_quiescent(Adapter(), **args, settle_s=30)
    assert calls == [("svc_activation_quiet", (installed_file, "worker.service", ""), 30),
                     ("svc_activation_quiet", (installed_file, "worker.service", "", "30"), 60)]
    for bad in (-1, True, 2.5, "30"):
        with pytest.raises(runtime.RuntimeEvidenceError, match="settle"):
            runtime.assert_quiescent(Adapter(), **args, settle_s=bad)
    assert len(calls) == 2  # a refused settle reaches no native call



def test_quiet_known_socket_and_pid_are_required_not_inferred_from_inactive(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("qr")
    class Adapter:
        def call(self, *args, **kwargs):
            return subprocess.CompletedProcess(args, 0, "inactive\tno-cgroup-witness\n", "")

    path = tmp_path / "tmux.sock"
    args = dict(installed_file=tmp_path / "worker.service", target="worker.service", socket_path=path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        server.listen(1)
        with pytest.raises(runtime.RuntimeEvidenceError, match="still accepts"):
            runtime.assert_quiescent(Adapter(), **args)
    with pytest.raises(runtime.RuntimeEvidenceError, match="known process"):
        runtime.assert_quiescent(Adapter(), **args, known_pids=(os.getpid(),))
    observed = runtime.assert_quiescent(Adapter(), **args)
    assert observed.details["socket_state"] == "refused"
    assert observed.details["coverage"] == "named-unit-and-supplied-witnesses-only"
    assert path.exists()  # observation never unlinks a socket


@pytest.mark.parametrize("enroll", [False, True])
def test_conversion_preserves_dormant_rows_and_refuses_enrollment_toggle(enroll):
    row = {"platform": "Linux", "source": "/generated/example.timer", "enroll": enroll,
           "working_directory": "/root", "scope": "fleet", "fleet": "example", "bot": None}
    baseline = SimpleNamespace(manager="Linux", units=(row,))
    candidate = {"units": [deepcopy(row)]}
    services.validate_candidate_consumers(None, candidate, "Linux", baseline=baseline)
    candidate["units"][0]["enroll"] = not enroll
    with pytest.raises(UpdateError, match="preserve native enrollment policy"):
        services.validate_candidate_consumers(None, candidate, "Linux", baseline=baseline)


@pytest.mark.parametrize("defect", ["domain", "target"])
def test_conversion_refuses_cross_domain_or_retargeted_inventory_before_freezing(tmp_path, monkeypatch, defect):
    baseline = SimpleNamespace(root=tmp_path, manager="Darwin", domain="gui/123", install_directory=tmp_path,
                               declarations=(), release=object(),
                               placements=({"source": "/generated/example.plist", "target": "gui/123/example"},))
    monkeypatch.setattr(services.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(services, "_catalog", lambda _: ("Darwin", "user/123" if defect == "domain" else "gui/123", [], [], []))
    adapter = SimpleNamespace(read=lambda _: "catalog")
    calls = []
    def collect(*args, **kwargs):
        calls.append("inventory")
        return SimpleNamespace(require_complete=lambda: SimpleNamespace(payload=lambda: {"units": [
            {"declaration": {"source": "/generated/example.plist"}, "target": "user/123/example"}]}))
    monkeypatch.setattr(services, "collect_enrollment", collect)
    with pytest.raises(UpdateError, match="original native manager domain|historical native targets"):
        services.freeze_service_intent(None, adapter, tmp_path, baseline=baseline)
    assert calls == ([] if defect == "domain" else ["inventory"])


@pytest.mark.parametrize("interrupted", [False, True])
def test_darwin_bot_pause_binds_private_server_and_pending_retry_never_resends(tmp_path, monkeypatch, interrupted):
    row = intent(tmp_path)
    row.update(manager="Darwin", bot_binding=[str(tmp_path), "example", str(tmp_path)],
               disposition="running", saved_native="unchanged loaded inactive",
               restore_native="unchanged loaded inactive")
    store, native = Store(tmp_path, row), Native()
    native.state, native.session = "unchanged loaded inactive", "ready"
    monkeypatch.setattr(services, "_darwin", lambda *_: None)
    original = native.call
    def call(function, *args, **kwargs):
        if function == "svc_activation_pause":
            native.calls.append((function, args))
            assert store.load()["consumers"][row["target"]]["stop"] == "pending"
            assert args[4:] == ("bot-owned", *row["bot_binding"])
            native.state = "unchanged unloaded inactive"
            if interrupted:
                raise TimeoutError("private stop outcome unknown")
            native.session = "absent"
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return original(function, *args, **kwargs)
    native.call = call
    def quiet(*_):
        if native.session != "absent":
            raise UpdateError("private socket still accepts")
    monkeypatch.setattr(services, "observe_quiet", quiet)
    if interrupted:
        from claudlobby.supervision_runtime import RuntimeEvidenceError
        with pytest.raises(RuntimeEvidenceError, match="native observation failed or timed out"):
            services.quiesce_consumer(store, row["target"], native)
        with pytest.raises(UpdateError, match="private socket"):
            services.quiesce_consumer(store, row["target"], native)
        native.session = "absent"  # Original effect subsequently observed complete.
    services.quiesce_consumer(store, row["target"], native)
    assert sum(name == "svc_activation_pause" for name, _ in native.calls) == 1
    assert store.load()["consumers"][row["target"]]["stop"] == "done"


@pytest.mark.parametrize("defect", [None, "label", "file", "private-stop-failure"])
def test_darwin_pause_shell_unloads_before_exact_private_stop(tmp_path, defect):
    import subprocess
    script = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/supervisor.sh"
    trace = tmp_path / "trace"
    body = r'''
set -euo pipefail
. "$1"
_OS=Darwin
loaded=loaded
_svc_activation_saved() { :; }
svc_activation_assert_external() {
    printf 'external\n' >> "$TRACE"
    SVC_ACT_LOAD="$loaded"
    SVC_ACT_ACTIVE=inactive
    SVC_ACT_GROUP=""
}
_svc_activation_read() { SVC_ACT_LOAD="$loaded"; SVC_ACT_ACTIVE=inactive; }
launchctl() {
    [ "$1" = bootout ] && [ "$2" = gui/123/example ] || return 99
    printf 'bootout\n' >> "$TRACE"
    loaded=unloaded
}
svc_activation_stop_private_server() {
    [ "$loaded" = unloaded ] || return 98
    [ "$1" = /owned/bot ] && [ "$2" = example ] && [ "$3" = /owned/tmp ] && [ "$4" = retired ] || return 97
    printf 'private-stop\n' >> "$TRACE"
    [ "$DEFECT" != private-stop-failure ] || return 3
}
file=/owned/example.plist
label=example
[ "$DEFECT" != file ] || file=/owned/foreign.plist
[ "$DEFECT" != label ] || label=foreign
svc_activation_pause "$file" gui/123/example 'unchanged loaded inactive' 123 bot-owned /owned/bot "$label" /owned/tmp
'''
    outcome = subprocess.run(["/bin/bash", "-c", body, "pause-contract", str(script)],
                             env={"PATH": "/usr/bin:/bin", "TRACE": str(trace), "DEFECT": defect or ""},
                             capture_output=True, text=True, timeout=10)
    observed = trace.read_text().splitlines() if trace.exists() else []
    if defect in {"label", "file"}:
        assert outcome.returncode == 3 and observed == []
    else:
        assert observed == ["external", "bootout", "private-stop"], outcome.stderr
        assert outcome.returncode == (3 if defect else 0), outcome.stderr



@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
@pytest.mark.parametrize("endpoint", ["absent", "refused", "live", "regular", "symlink", "foreign", "permission"])
def test_deenrolled_bot_freeze_requires_positive_private_endpoint_quiet(tmp_path_factory, monkeypatch, endpoint, manager):
    import plistlib
    from types import SimpleNamespace
    directory = tmp_path_factory.mktemp("sq")
    socket_dir = directory / ("tmux-" + str(os.getuid()))
    socket_dir.mkdir()
    path = socket_dir / "b"
    content = plistlib.dumps({"Label": "b", "ProgramArguments": ["/bin/true"],
                             "EnvironmentVariables": {"TMUX_TMPDIR": str(directory)}})
    if manager == "Linux":
        content = ("[Service]\nEnvironment=TMUX_TMPDIR=" + str(directory) + "\n").encode()
    generated = directory / ("b.service" if manager == "Linux" else "b.plist")
    generated.write_bytes(content)
    absent_installed = directory / "native" / generated.name
    assert generated.exists() and not absent_installed.exists()
    row = {"target": "b.service" if manager == "Linux" else "gui/123/b", "installed": [], "properties": [
           ["UnitFileState", "not-found" if manager == "Linux" else "unchanged"],
           ["LoadState", "not-found" if manager == "Linux" else "unloaded"], ["ActiveState", "inactive"]],
           "generated": {"path": str(generated), "content": {"base64": base64.b64encode(content).decode()}},
           "declaration": {"source": str(generated), "scope": "bot", "service": None,
                           "working_directory": str(directory)}}
    monkeypatch.setattr(services.platform, "system", lambda: manager)
    monkeypatch.setattr(services, "current_git_declarations", lambda *_: ())
    inventory = SimpleNamespace(payload=lambda: {"units": [deepcopy(row)]})
    monkeypatch.setattr(services, "collect_enrollment", lambda *args, **kwargs: SimpleNamespace(require_complete=lambda: inventory))
    class Adapter:
        def call(self, function, *args, **kwargs):
            pytest.fail("inventory already proves native absence; generated files are not installed native targets")
    server = None
    if endpoint in {"refused", "live", "foreign"}:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        if endpoint == "live":
            server.listen(1)
        else:
            server.close()
    elif endpoint == "regular":
        path.write_text("foreign file")
    elif endpoint == "symlink":
        path.symlink_to(directory / "absent")
    if endpoint in {"foreign", "permission"}:
        original = Path.lstat
        def lstat(actual, *args, **kwargs):
            if actual == path:
                if endpoint == "permission":
                    raise PermissionError("unreadable endpoint")
                info = original(actual, *args, **kwargs)
                return SimpleNamespace(st_mode=info.st_mode, st_uid=os.getuid() + 1)
            return original(actual, *args, **kwargs)
        monkeypatch.setattr(Path, "lstat", lstat)
    try:
        if endpoint in {"absent", "refused"}:
            rows = services.freeze_service_intent({"data_root": str(directory)}, Adapter(), directory)
            assert rows[0]["disposition"] == "uninstalled" and rows[0]["installed"] == []
        else:
            with pytest.raises(runtime.RuntimeEvidenceError, match="socket"):
                services.freeze_service_intent({"data_root": str(directory)}, Adapter(), directory)
        if endpoint != "absent" and endpoint != "permission":
            assert path.is_symlink() or path.exists()  # Proof never unlinks retained endpoints.
    finally:
        if server is not None:
            server.close()


@pytest.mark.parametrize("state", ["masked-runtime", "masked"])
def test_conversion_resume_preserves_observed_mask_without_start_or_unmask(tmp_path, state):
    """Pi's parked quiet bots stay down; the old restart intent grants no start."""
    unit = tmp_path / "worker.service"
    unit.write_text("[Service]\nExecStart=/bin/true\n")
    trace = tmp_path / "calls"
    script = r'''
. "$1/supervisor.sh"
_OS=Linux; file="$2"; target=worker.service; saved="$3 masked inactive"; trace="$4"
mask="$3"
systemctl() {
    printf '%s\n' "$*" >> "$trace"
    [ "$2" = show ] || return 3
    printf 'Id=worker.service\nLoadState=masked\nActiveState=inactive\nSubState=dead\nUnitFileState=%s\nFragmentPath=/dev/null\nControlGroup=\nMainPID=0\nControlPID=0\n' "$mask"
}
svc_activation_resume "$file" "$target" "$saved"
'''
    result = _runtime_bash(script, NATIVE, unit, state, trace)
    assert result.returncode == 0, result.stderr
    calls = trace.read_text().splitlines()
    assert calls and all(call.startswith("--user show ") for call in calls)
    assert unit.read_text() == "[Service]\nExecStart=/bin/true\n"


def _paused_bot(tmp_path, monkeypatch, active="inactive"):
    """Pi quiet/masked bot row, frozen by conversion: no unit file, its runtime mask kept."""
    row = intent(tmp_path)
    generated = tmp_path / "generated" / row["target"]
    generated.parent.mkdir()
    row["generated"].update(path=str(generated), resolved=str(generated))
    content = ("[Service]\nEnvironment=TMUX_TMPDIR=" + str(tmp_path / "tmux") + "\nExecStart=/bin/true\n").encode()
    generated.write_bytes(content)
    row["generated"].update(sha256=hashlib.sha256(content).hexdigest(), content={"base64": base64.b64encode(content).decode()})
    installed = Path(row["installed"][0]["path"])
    installed.unlink()
    mask = tmp_path / "runtime" / row["target"]
    mask.parent.mkdir()
    mask.symlink_to("/dev/null")
    mask_snapshot = {"path": str(mask), "resolved": "/dev/null", "link": "/dev/null", "mode": mask.lstat().st_mode & 0o777,
                     "sha256": hashlib.sha256(b"").hexdigest(), "content": {"base64": ""}}
    declaration = {**row["declaration"], "source": str(generated), "scope": "bot", "service": None,
                   "fleet": "example", "bot": "worker"}
    observed = {"target": row["target"], "installed": [], "generated": row["generated"], "declaration": declaration,
                "properties": [["UnitFileState", "masked-runtime"], ["LoadState", "masked"], ["ActiveState", active]]}
    parked = {str(installed): {"target": row["target"], "snapshot": row["installed"][0], "phase": "bots",
                              "properties": [["UnitFileState", "enabled"], ["LoadState", "loaded"], ["ActiveState", "active"]]}}
    baseline = SimpleNamespace(root=tmp_path, manager="Linux", domain="", install_directory=tmp_path,
        declarations=(SimpleNamespace(source=generated),), release=object(), parked=parked,
        placements=({"source": str(generated), "target": row["target"]},))
    inventory = SimpleNamespace(payload=lambda: {"units": [deepcopy(observed)], "observed_files": [deepcopy(mask_snapshot)]})
    calls = []
    def collect(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(require_complete=lambda: inventory)
    monkeypatch.setattr(services, "collect_enrollment", collect)
    monkeypatch.setattr(services.platform, "system", lambda: "Linux")
    monkeypatch.setattr(services, "_catalog", lambda _: ("Linux", "", [], [], []))
    class QuietMask(Native):
        def call(self, function, *args, timeout=30):
            if function == "svc_activation_quiet":
                self.calls.append((function, args))
                return SimpleNamespace(returncode=0, stdout="inactive\tno-cgroup-witness", stderr="")
            return super().call(function, *args, timeout=timeout)
    adapter = QuietMask()
    adapter.read = lambda *_: "catalog"
    adapter.state = "masked-runtime masked " + active
    frozen, = services.freeze_service_intent(None, adapter, tmp_path, baseline=baseline)
    return SimpleNamespace(frozen=frozen, adapter=adapter, calls=calls, parked=parked, installed=installed,
                           mask=mask, mask_snapshot=mask_snapshot, generated=generated, content=content)


@pytest.mark.parametrize("active", ["inactive", "failed"])
def test_pending_conversion_freezes_actual_mask_and_never_publishes_or_starts_it(tmp_path, monkeypatch, active):
    """Pi quiet/masked rows retain physical absence despite old enabled intent."""
    case = _paused_bot(tmp_path, monkeypatch, active)
    frozen, adapter = case.frozen, case.adapter
    assert case.calls[0]["historical_parked"] == case.parked
    assert frozen["installed"] == [] and frozen["disposition"] == "stopped"
    assert frozen["saved_native"] == frozen["restore_native"] == adapter.state
    assert frozen["preserved_mask"]["snapshot"] == case.mask_snapshot and "legacy_parked" not in frozen
    store = Store(tmp_path, frozen)
    services.quiesce_consumer(store, frozen["target"], adapter)
    # It stays paused, and the restore names it rather than reporting it done (#2699).
    with pytest.raises(UpdateError, match=f"left bot example/worker paused: {frozen['target']} keeps its runtime mask"):
        services.restore_consumer(store, frozen["target"], adapter, {})
    assert store.record["consumers"][frozen["target"]]["restore"] == "done"
    assert {name for name, _ in adapter.calls} == {"svc_inventory_state", "svc_activation_quiet"}
    assert not case.installed.exists() and case.mask.is_symlink() and os.readlink(case.mask) == "/dev/null"
    assert case.generated.read_bytes() == case.content


class UnitStates(Native):
    """Native state per unit, so a paused bot and a timer restore side by side."""

    def __init__(self, states):
        super().__init__()
        self.states = dict(states)

    def call(self, function, *args, timeout=30):
        self.calls.append((function, args))
        output = ""
        if function == "svc_bot_session_observe":
            output = self.session
        elif function == "svc_activation_pause":
            self.states[args[1]] = "masked-runtime masked inactive"
        elif function == "svc_activation_resume":
            self.states[args[1]] = args[2]
        elif function in {"svc_activation_snapshot", "svc_inventory_state"}:
            output = self.states[args[1]]
        elif function == "svc_activation_quiet":
            output = "inactive\tno-cgroup-witness" if self.states[args[1]].endswith(" inactive") else "unknown"
        return SimpleNamespace(returncode=0, stdout=output, stderr="")


def _at_restore(store, tmp_path, monkeypatch):
    """The update's configuration is committed, and its restore stage runs next."""
    from claudlobby import update_operation
    store.root, store.installation = tmp_path, None
    store.record.update(phase="restore", config_committed=True, target="target",
                        candidate_config={"fingerprint": "candidate", "fleets": {}})
    monkeypatch.setattr(update_operation, "read_current_config", lambda *_args, **_kwargs: store.record["candidate_config"])


def _paused_update(tmp_path, monkeypatch):
    """An update at its restore stage over the paused bot and a parked timer, which restores after it."""
    case = _paused_bot(tmp_path, monkeypatch)
    bot = case.frozen
    (tmp_path / "timer").mkdir()
    timer = intent(tmp_path / "timer")
    unit = Path(timer["installed"][0]["path"])
    unit.rename(unit.with_name("job.timer"))
    timer["target"] = "job.timer"
    timer["installed"][0].update(path=str(unit.with_name("job.timer")), resolved=str(unit.with_name("job.timer")))
    declarations(monkeypatch, timer)
    store = Store(tmp_path, bot)
    store.record["consumers"][timer["target"]] = {"intent": timer}
    store.record["scope"] = services.consumer_scope([bot, timer])
    adapter = UnitStates({bot["target"]: "masked-runtime masked inactive", timer["target"]: "disabled loaded inactive"})
    for key in (bot["target"], timer["target"]):
        services.quiesce_consumer(store, key, adapter)
    _at_restore(store, tmp_path, monkeypatch)
    return case, bot, timer, store, adapter


@pytest.mark.parametrize("decision", ["stop", "start"])
def test_a_bot_left_paused_keeps_the_update_pending_until_it_runs_or_its_stop_is_recorded(tmp_path, monkeypatch, decision):
    """#2699: the update reported done with four bots down. It names each one until someone decides."""
    from claudlobby import update_operation
    from claudlobby.stop_record import write_stop
    case, bot, timer, store, adapter = _paused_update(tmp_path, monkeypatch)

    first = update_operation.restore_operation(store, adapter)
    error = first["health_errors"][bot["target"]]
    assert set(first["health_errors"]) == {bot["target"]}
    assert error.startswith(f"this update left bot example/worker paused: {bot['target']} keeps its runtime mask")
    assert f"systemctl --user unmask --runtime {bot['target']}" in error
    assert "claudlobby --fleet example bot start worker" in error and "claudlobby --fleet example bot stop worker --now" in error
    # The decision does not hold the schedules back: the timer restores after the bot as before.
    assert first["consumers"][timer["target"]]["restore"] == "done" and adapter.states[timer["target"]] == "disabled loaded inactive"

    # Continuing without a decision changes nothing; a reboot that drops the mask leaves the bot down all the same.
    assert update_operation.restore_operation(store, adapter)["health_errors"] == first["health_errors"]
    case.mask.unlink()
    adapter.states[bot["target"]] = "not-found not-found inactive"
    rebooted = update_operation.restore_operation(store, adapter)["health_errors"]
    assert set(rebooted) == {bot["target"]}
    assert rebooted[bot["target"]].startswith(f"this update left bot example/worker down: {bot['target']} does not read as running")

    if decision == "stop":
        write_stop(tmp_path, by="operator", reason=None, request_id="00000000-0000-4000-8000-000000000001")
    else:
        # An active unit is not yet a running bot: its session must answer ready.
        case.installed.write_bytes(case.content)
        adapter.states[bot["target"]] = "enabled loaded active"
        starting = update_operation.restore_operation(store, adapter)["health_errors"]
        assert set(starting) == {bot["target"]} and "(native state: enabled loaded active, session absent)" in starting[bot["target"]]
        # The real observer answers unknown while the unit is active and its session not yet up: still down.
        adapter.session = "unknown"
        starting = update_operation.restore_operation(store, adapter)["health_errors"]
        assert set(starting) == {bot["target"]} and "(native state: enabled loaded active, session unknown)" in starting[bot["target"]]
        adapter.session = "ready"
    done = update_operation.restore_operation(store, adapter)
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert done["consumers"][bot["target"]]["outcome"] == services._PAUSED + (
        "; the bot's stop is recorded" if decision == "stop" else "; the bot runs again")
    effects = {"svc_activation_pause", "svc_activation_resume", "svc_activation_start", "svc_activation_clear_runtime_mask"}
    assert not [name for name, args in adapter.calls if name in effects and args[1] == bot["target"]]


def test_a_restore_pass_cut_off_before_the_paused_bot_is_read_names_it_on_the_next_pass(tmp_path, monkeypatch):
    """A kill, a power cut or the restore child's time limit can stop a pass mid-read; the next pass reads the bot."""
    from claudlobby import update_operation
    _, bot, timer, store, adapter = _paused_update(tmp_path, monkeypatch)

    class Cut(BaseException):
        pass

    def call(function, *args, timeout=30, read=adapter.call):
        if store.record["consumers"][bot["target"]].get("restore") == "done":
            raise Cut(function)
        return read(function, *args, timeout=timeout)
    adapter.call = call
    with pytest.raises(Cut, match="svc_inventory_state"):
        update_operation.restore_operation(store, adapter)
    del adapter.call
    assert store.record["phase"] == "restore" and store.record["consumers"][bot["target"]]["restore"] == "done"
    resumed = update_operation.restore_operation(store, adapter)
    assert set(resumed["health_errors"]) == {bot["target"]}
    assert resumed["health_errors"][bot["target"]].startswith(f"this update left bot example/worker paused: {bot['target']}")
    assert resumed["consumers"][timer["target"]]["restore"] == "done"


@pytest.mark.parametrize("kind,previous,desired", [
    ("resident", "enabled loaded active", "enabled loaded active"),
    ("stopped", "disabled loaded inactive", "disabled loaded inactive"),
    ("timer", "enabled loaded active", "enabled loaded active"),
    ("oneshot", "enabled loaded active", "enabled loaded inactive"),
    ("preexisting_mask", "masked-runtime masked inactive", "masked-runtime masked inactive"),
])
def test_completed_old_producer_pause_restores_original_intent(tmp_path, monkeypatch, kind, previous, desired):
    """The completed producer pause created this mask; it did not change intent."""
    row = intent(tmp_path)
    if kind == "timer":
        original = Path(row["installed"][0]["path"])
        original.rename(original.with_suffix(".timer"))
        row["target"] = original.with_suffix(".timer").name
        row["installed"][0].update(path=str(original.with_suffix(".timer")), resolved=str(original.with_suffix(".timer")))
        # The restored intent only: the held start of a timer restored to
        # running has its own tests in test_update_timer_catch_up.py.
        monkeypatch.setattr(services, "_held_start", lambda *_: None)
    installed = Path(row["installed"][0]["path"])
    generated = tmp_path / "generated" / row["target"]
    generated.parent.mkdir()
    generated.write_bytes(services._content(row["generated"]))
    row["generated"].update(path=str(generated), resolved=str(generated))
    installed.unlink()
    mask = tmp_path / "runtime" / row["target"]
    mask.parent.mkdir(); mask.symlink_to("/dev/null")
    mask_snapshot = {"path": str(mask), "resolved": "/dev/null", "link": "/dev/null", "mode": mask.lstat().st_mode & 0o777,
                     "sha256": hashlib.sha256(b"").hexdigest(), "content": {"base64": ""}}
    journal = tmp_path / "old-parking" / "journal.json"
    blobs = journal.parent / "blobs"; blobs.mkdir(parents=True)
    (blobs / row["installed"][0]["sha256"]).write_bytes(services._content(row["installed"][0]))
    journal.write_text("retained old journal placeholder\n")
    declaration = {**row["declaration"], "source": str(generated), "service": None}
    properties = [[key, value] for key, value in zip(("UnitFileState", "LoadState", "ActiveState"), previous.split())]
    parked = {str(installed): {"target": row["target"], "snapshot": row["installed"][0], "phase": "producers",
                              "paused_native": previous, "properties": properties, "journal": str(journal)}}
    observed = {"target": row["target"], "installed": [], "generated": row["generated"], "declaration": declaration,
                "properties": [["UnitFileState", "masked-runtime"], ["LoadState", "masked"], ["ActiveState", "inactive"]]}
    rows = [observed]
    if kind == "oneshot":
        timer = generated.with_suffix(".timer")
        timer.write_text("[Timer]\n")
        rows.append({"target": timer.name, "installed": [], "generated": {},
                     "declaration": {**declaration, "source": str(timer), "service": row["target"]},
                     "properties": [["UnitFileState", "not-found"], ["LoadState", "not-found"], ["ActiveState", "inactive"]]})
    baseline = SimpleNamespace(root=tmp_path, manager="Linux", domain="", install_directory=tmp_path,
        declarations=tuple(SimpleNamespace(source=Path(item["declaration"]["source"])) for item in rows),
        release=object(), parked=parked, placements=())
    inventory = SimpleNamespace(payload=lambda: {"units": deepcopy(rows), "observed_files": [deepcopy(mask_snapshot)]})
    monkeypatch.setattr(services, "collect_enrollment", lambda *a, **k: SimpleNamespace(require_complete=lambda: inventory))
    monkeypatch.setattr(services.platform, "system", lambda: "Linux")
    monkeypatch.setattr(services, "_catalog", lambda _: ("Linux", "", [], [], []))
    class Paused(Native):
        def call(self, function, *args, timeout=30):
            if function == "svc_activation_quiet":
                self.calls.append((function, args))
                return SimpleNamespace(returncode=0, stdout="inactive\tno-cgroup-witness", stderr="")
            return super().call(function, *args, timeout=timeout)
    adapter = Paused(); adapter.read = lambda *_: "catalog"; adapter.state = "masked-runtime masked inactive"
    frozen = next(item for item in services.freeze_service_intent(None, adapter, tmp_path, baseline=baseline)
                  if item["target"] == row["target"])
    if kind == "preexisting_mask":
        assert frozen["preserved_mask"]["snapshot"] == mask_snapshot and frozen["installed"] == []
        assert frozen["restore_native"] == desired and not installed.exists()
        # Not a bot, so the restore keeps the mask as before: paused, and no health error (#2699).
        from claudlobby import update_operation
        frozen["phase"] = "producers"  # a real row's phase, from its candidate; the restore loop orders by it
        store = Store(tmp_path, frozen)
        _at_restore(store, tmp_path, monkeypatch)
        adapter.calls.clear()
        done = update_operation.restore_operation(store, adapter)
        assert done["phase"] == "done" and done["health_errors"] == {}
        assert done["consumers"][frozen["target"]]["restore"] == "done" and done["consumers"][frozen["target"]]["outcome"] == services._PAUSED
        assert {name for name, _ in adapter.calls} == {"svc_inventory_state", "svc_activation_quiet"}
        assert not installed.exists() and mask.is_symlink()
        return
    assert "preserved_mask" not in frozen and frozen["legacy_parked"] == parked[str(installed)]
    assert frozen["saved_native"] == "masked-runtime masked inactive" and frozen["restore_native"] == desired
    declarations(monkeypatch, frozen)
    store = Store(tmp_path, frozen)
    services.quiesce_consumer(store, frozen["target"], adapter)
    assert not installed.exists() and mask.is_symlink()
    assert not any(name == "svc_activation_pause" for name, _ in adapter.calls)
    services.restore_consumer(store, frozen["target"], adapter, {})
    assert installed.read_bytes() == generated.read_bytes()
    assert adapter.state == desired
    resumes = [args for name, args in adapter.calls if name == "svc_activation_resume"]
    assert len(resumes) == 1 and resumes[0][2] == desired


def test_native_readiness_waits_for_matching_sessionstart_without_second_start(tmp_path):
    import concurrent.futures
    import time
    from claudlobby import native_session
    from tests.test_native_session import Observation, session_start

    bot, tmpdir, observations = tmp_path / "bots/worker", tmp_path / "private-tmux", tmp_path / "confirmations"
    bot.mkdir(parents=True)
    (bot / "bot.conf").write_text(f'BOT_SERVICE="fixture-worker"\nTMUX_TMPDIR="{tmpdir}"\n')
    receipt_path = _native_confirm_cli(bot, tmpdir, observations=observations)
    original = native_session.read(bot)
    assert native_session.launch(bot, "fixture-worker", tmpdir, bot / "account") == ("resume", original["session_id"])
    prefix = '''fixture_tmux() { [ "$*" = '-L fixture-worker has-session -t worker' ]; }
TMUX_BIN=fixture_tmux; export TMUX_BIN
. "$1/supervisor.sh"; shift; "$@"'''
    fence = _runtime_bash(prefix, NATIVE, "svc_activation_bot_fence", tmp_path, bot, "5")
    assert fence.returncode == 0, fence.stderr
    _, token = fence.stdout.strip().split("\t")
    with (bot / "logs/startup.log").open("a") as log:
        log.write("READY — non-channel bot, no poller to await\n")

    def delayed_hook():
        deadline = time.monotonic() + 5
        while not observations.exists() or "pending" not in observations.read_text():
            assert time.monotonic() < deadline, "readiness never observed the original pending hook"
            time.sleep(0.01)
        native = Observation(tmp_path)
        native.pid += 1
        native_session.capture(bot, "fixture-worker", tmpdir, bot / "account", native,
            session_start(bot, bot / "account", original["session_id"], source="resume"), caller=123)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        hook = pool.submit(delayed_hook)
        ready = _runtime_bash(prefix, NATIVE, "svc_activation_bot_ready", tmp_path, bot, "5", token, tmpdir)
        hook.result(timeout=6)
    assert ready.returncode == 0, ready.stderr
    assert ready.stdout.strip() == "session-ready"
    attempts = observations.read_text().splitlines()
    assert "pending" in attempts and attempts[-1] == "confirmed" and attempts.count("attempt") >= 2
    confirmed = native_session.confirm(bot, expected=original)
    assert confirmed["session_id"] == original["session_id"] and confirmed["process"] != original["process"]
    assert json.loads(receipt_path.read_text()) == confirmed


@pytest.mark.parametrize("state", ["pending-no-budget", "pending-spent-budget", "malformed"])
def test_native_readiness_never_retries_fatal_receipt_or_extends_original_ceiling(tmp_path, state):
    from claudlobby import native_session
    bot, tmpdir, observations = tmp_path / "bots/worker", tmp_path / "private-tmux", tmp_path / "confirmations"
    bot.mkdir(parents=True)
    (bot / "bot.conf").write_text(f'BOT_SERVICE="fixture-worker"\nTMUX_TMPDIR="{tmpdir}"\n')
    receipt = _native_confirm_cli(bot, tmpdir, observations=observations)
    if state == "malformed":
        receipt.write_bytes(b"invalid original receipt")
    else:
        native_session.launch(bot, "fixture-worker", tmpdir, bot / "account")
    original = receipt.read_bytes()
    prefix = '''fixture_tmux() {
    [ "$*" = '-L fixture-worker has-session -t worker' ] || return 1
    [ "${SPEND_BUDGET:-0}" = 0 ] || SECONDS=$((SECONDS + 5))
}
sleep() { printf unexpected-poll > "$POLL_TRACE"; return 99; }
TMUX_BIN=fixture_tmux; export TMUX_BIN
. "$1/supervisor.sh"; shift; "$@"'''
    from tests.conftest import constructed_env
    poll = tmp_path / "poll"
    env = constructed_env(HOME=tmp_path, POLL_TRACE=poll,
                          SPEND_BUDGET="1" if state == "pending-spent-budget" else "0")
    fence = _runtime_bash(prefix, NATIVE, "svc_activation_bot_fence", tmp_path, bot, "5", env=env)
    assert fence.returncode == 0, fence.stderr
    _, token = fence.stdout.strip().split("\t")
    with (bot / "logs/startup.log").open("a") as log:
        log.write("READY — non-channel bot, no poller to await\n")
    ceiling = "0" if state == "pending-no-budget" else "5"
    refused = _runtime_bash(prefix, NATIVE, "svc_activation_bot_ready", tmp_path, bot, ceiling, token, tmpdir, env=env)
    assert refused.returncode != 0
    assert observations.read_text().splitlines().count("attempt") == 1
    assert not poll.exists(), "fatal/past-ceiling confirmation was polled again"
    assert receipt.read_bytes() == original


@pytest.mark.parametrize("manager,name,scope", [
    ("Darwin", "private-plane-daemon.plist", "host"),
    ("Darwin", "com.private.keepalive.plist", "fleet"),
    ("Linux", "com.private.keepalive.timer", "fleet"),
    ("Linux", "com.private.keepalive.service", "fleet"),
])
def test_ordinary_update_preserves_existing_job_absence_with_enroll_true(tmp_path, monkeypatch, manager, name, scope):
    row = intent(tmp_path)
    Path(row["installed"][0]["path"]).unlink()
    row.update(target=name, manager=manager, installed=[], saved_native=(
        "unchanged unloaded inactive" if manager == "Darwin" else "not-found not-found inactive"))
    row["declaration"].update(scope=scope, fleet="private" if scope == "fleet" else None,
                              service=name.removesuffix(".timer") + ".service" if name.endswith(".timer") else None)
    # Freeze the current inventory as absent before supplying an enroll:true
    # candidate. This is the same ordinary update path, not added consumers.
    row["properties"] = list({"UnitFileState": "unchanged" if manager == "Darwin" else "not-found",
                              "LoadState": "unloaded" if manager == "Darwin" else "not-found",
                              "ActiveState": "inactive"}.items())
    if manager == "Darwin":
        import plistlib
        row["generated"]["content"] = {"base64": base64.b64encode(plistlib.dumps({
            "Label": name.removesuffix(".plist"), "ProgramArguments": ["/bin/true"]})).decode()}
    monkeypatch.setattr(services.platform, "system", lambda: manager)
    monkeypatch.setattr(services, "current_git_declarations", lambda *a: ())
    monkeypatch.setattr(services, "collect_enrollment", lambda *a, **k: SimpleNamespace(
        require_complete=lambda: SimpleNamespace(payload=lambda: {"units": [deepcopy(row)]})))
    row = services.freeze_service_intent({"data_root": str(tmp_path)}, Native(), tmp_path)[0]
    assert row["installed"] == []
    # A normal source update retains declared enrollment policy; installed
    # absence, not a config-removal/intent marker, prevents re-enrollment.
    candidate = {"revision": "b" * 40, "units": [{"enroll": True, **row["declaration"]}]}
    store, native = Store(tmp_path, row), Native()
    def no_reenrollment(*args):
        pytest.fail("absent retained job must not seek a definition for native restore")
    monkeypatch.setattr(services, "current_git_declarations", no_reenrollment)
    result = services.restore_consumer(store, name, native, candidate)
    assert result["restore"] == "done"
    assert native.calls == []
    assert Path(row["generated"]["path"]).exists()


@pytest.mark.parametrize("before_conversion", [False, True], ids=["update", "conversion"])
@pytest.mark.parametrize("misses", [1, None], ids=["then_complete", "never_complete"])
def test_an_update_reads_again_while_another_programs_job_cannot_be_asked(tmp_path, monkeypatch, misses,
                                                                          before_conversion):
    """One of a Mac's own short-lived jobs refuses a whole read: it is read again, a few times within a few
    seconds; then the update refuses and says to try again."""
    from claudlobby.supervision_inventory import UnobservableLoadedJobs
    from tests.settle_clock import settle_clock
    waits, reads = settle_clock(monkeypatch), []
    monkeypatch.setattr(services.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(services, "current_git_declarations", lambda *a: ())
    monkeypatch.setattr(services, "_catalog", lambda *_: ("Darwin", "gui/501", (), (), {}))

    def complete():
        reads.append(1)
        if misses is None or len(reads) <= misses:
            raise UnobservableLoadedJobs("incomplete enrollment inventory: com.fixture.helper.plist: "
                                         "loaded ownership remained unobservable")
        return SimpleNamespace(payload=lambda: {"units": []})
    monkeypatch.setattr(services, "collect_enrollment", lambda *_a, **_k: SimpleNamespace(require_complete=complete))
    baseline = SimpleNamespace(root=tmp_path, declarations=(), release=None, placements=(), manager="Darwin",
                               domain="gui/501", install_directory=tmp_path)
    adapter = SimpleNamespace(read=lambda *_: "")

    def freeze():
        return (services.freeze_service_intent(None, adapter, tmp_path, baseline=baseline) if before_conversion
                else services.freeze_service_intent({"data_root": str(tmp_path)}, adapter, tmp_path))
    asked = []
    adapter.batch_launchd, adapter.one_pass = False, lambda catalog: asked.append(catalog)
    if misses is None:
        with pytest.raises(services.UpdateError) as refused:
            freeze()
        assert str(refused.value).startswith("4 checks met a job that is listed") and "try again" in str(refused.value)
        assert "com.fixture.helper.plist" in str(refused.value) and waits == [1.0, 2.0, 2.0]
    else:
        assert freeze() == [] and len(reads) == 2 and waits == [1.0]
        # Each read of the current jobs asks in groups, on a catalog of its own; the caller's adapter stays as it is.
        assert len(asked) == (0 if before_conversion else 2) and adapter.batch_launchd is False


def test_an_update_says_so_when_the_service_manager_gives_no_answer():
    def read():
        raise subprocess.TimeoutExpired("launchctl", 30)
    with pytest.raises(services.UpdateError, match="gave no answer within 30 seconds; .* try again"):
        services.read_whole_inventory(read)


@pytest.mark.parametrize("changes", [1, None], ids=["settles", "never_settles"])
def test_the_prepare_inventory_is_read_again_while_only_the_catalog_moves(tmp_path, monkeypatch, changes):
    """The prepare stage's inventory of the current units meets the same moving catalog as the update's
    gate: read again, whole, on the same schedule, for at most 120 s; then the refusal stands."""
    from claudlobby.supervision_inventory import CatalogChanged
    from tests.settle_clock import settle_clock
    waits, reads = settle_clock(monkeypatch), []
    monkeypatch.setattr(services.platform, "system", lambda: "Linux")
    monkeypatch.setattr(services, "current_git_declarations", lambda *a: ())

    def collect(*_args, **_kwargs):
        reads.append(1)

        def complete():
            if changes is None or len(reads) <= changes:
                raise CatalogChanged("incomplete enrollment inventory: installed/loaded catalog changed "
                                     "during inventory: appeared loaded example.service")
            return SimpleNamespace(payload=lambda: {"units": []})
        return SimpleNamespace(require_complete=complete)
    monkeypatch.setattr(services, "collect_enrollment", collect)
    if changes is None:
        with pytest.raises(CatalogChanged, match="appeared loaded example.service"):
            services.freeze_service_intent({"data_root": str(tmp_path)}, Native(), tmp_path)
        assert sum(waits) == 120 and len(reads) == len(waits) + 1
    else:
        assert services.freeze_service_intent({"data_root": str(tmp_path)}, Native(), tmp_path) == []
        assert len(reads) == 2 and waits == [1.0]
