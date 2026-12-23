"""Screen an old installation without invoking it, staging inputs or fetching."""

import json
import logging
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

import pytest

from claudlobby import git_update, update_eligibility as checker, update_plan
from claudlobby.installation import install_updater
from tests.test_git_update import update, prepare, _prepared_update_remote, _installation_files
from tests.test_package_resources import _run


@pytest.fixture
def predecessor(update, tmp_path, monkeypatch):
    installation, _, _, receipt = _prepared_update_remote(update, tmp_path)
    commit = update[3]
    install_updater(installation, interpreter=Path(sys.executable).resolve())
    shutil.copy2(git_update.__file__, installation.source / "claudlobby/git_update.py")
    old = commit("Installed generation")
    example = installation.source / "templates/candidate.txt"
    example.write_text("bridge")
    bridge = commit("Bridge")
    example.write_text("writer")
    writer = commit("Writer")
    _run(["git", "-C", installation.source, "checkout", "--quiet", old], tmp_path)
    monkeypatch.setattr(checker, "_STUDIED", {old})
    monkeypatch.setattr(checker, "_ORIGIN", receipt["remote"])
    (installation.directory / "preparation.json").write_text(json.dumps({**receipt, "ref": "main"}))
    root = installation.data_root
    (root / "fleet.yaml").write_text("published")
    with git_update.UpdateStore(installation) as store:
        record = prepare(store, old)
        record.update(phase="done", maintenance=False, config_committed=True, health_errors={})
        store.save(record)

    def gate(path, *, adapter, legacy_supervisor):
        assert legacy_supervisor
        assert path == root and adapter.package.installation == installation
        # Exercise the adapter's actual legacy prefetch path. The synthetic
        # supervisor has no batch verb and must never be asked for one.
        adapter.one_pass("unused").prefetch_launchd("gui/501", {"example": "1"}, {})
        snapshot = {"data_root": str(root), "identities": {}, "supervision": {
            "directory": str(root.parent / "units"), "manager": "Linux", "domain": ""},
            "fleets": {"studio": {"manifest": str(root / "fleet.yaml"), "fleet": "published", "projects": None}}}
        catalog = f"manager\tLinux\ndirectory\t{root.parent / 'units'}\n"
        return snapshot, SimpleNamespace(units=(), catalog=catalog)

    monkeypatch.setattr(update_plan, "_read_operator_context", gate)
    return installation, bridge, writer


@pytest.mark.parametrize("condition,reason", [
    ("changed", "observation_changed"),
    ("unstudied", "unreviewed_predecessor"),
    ("health", "open_request"),
    ("same_target", "writer_path_unverified"),
    ("clean", "native_intent_unverified"),
    ("edited", "pending_edits"),
    ("mixed", "entry_mismatch"),
    ("missing_lock", "inspection_unavailable"),
    ("dirty", "inspection_unavailable"),
    ("origin", "unreviewed_source"),
    ("backward", "writer_path_unverified"),
    ("pending", "open_request"),
])
def test_screen_never_invokes_the_predecessor(predecessor, monkeypatch, capsys, condition, reason):
    installation, bridge, writer = predecessor
    if condition == "unstudied":
        monkeypatch.setattr(checker, "_STUDIED", set())
    elif condition == "changed":
        stamps = update_plan._stamps
        observations = 0

        def moving(subject):
            nonlocal observations
            observations += 1
            return stamps(subject) + (observations > 1,)

        monkeypatch.setattr(update_plan, "_stamps", moving)
    elif condition == "health":
        with git_update.UpdateStore(installation) as store:
            record = store.load()
            record["health_errors"] = {"example.service": "restore failed"}
            store.save(record)
    elif condition == "edited":
        (installation.data_root / "fleet.yaml").write_text("private content")
    elif condition == "mixed":
        (installation.bin / "claudlobby-update").write_text("another entry")
    elif condition == "missing_lock":
        (installation.data_root / "state/update.lock").unlink()
    elif condition == "dirty":
        (installation.source / "private.txt").touch()
    elif condition == "origin":
        monkeypatch.setattr(checker, "_ORIGIN", "another origin")
    elif condition == "same_target":
        writer = bridge
    elif condition == "backward":
        writer = installation.preflight()
    elif condition == "pending":
        with git_update.UpdateStore(installation) as store:
            store.prepare_target(bridge, request_id="00000000-0000-4000-8000-000000000002")

    original = _installation_files(installation)
    run = git_update.subprocess.run

    def observe(command, **kwargs):
        assert command[0] == "git" and "fetch" not in command
        assert kwargs["env"]["GIT_NO_LAZY_FETCH"] == "1"
        return run(command, **kwargs)

    monkeypatch.setattr(git_update.subprocess, "run", observe)
    assert checker.main([str(installation.directory), bridge, writer]) == 1
    out, err = capsys.readouterr()
    assert not err
    assert json.loads(out) == {"schema": "transition-check/v1", "decision": "hold",
        "next": "inspect_original_request" if condition in {"pending", "health"} else "leave_unchanged",
        "reason": reason, "invoked": False}
    assert _installation_files(installation) == original


def test_screen_requires_explicit_local_inputs_and_an_operator(tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit) as invalid:
        checker.main([str(tmp_path), "main", "1" * 40])
    assert invalid.value.code == 2 and not capsys.readouterr().out
    monkeypatch.setenv("BOT_NAME", "example")
    assert checker.main([str(tmp_path), "a" * 40, "b" * 40]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "operator_required"
    assert not list(tmp_path.iterdir())


def test_legacy_caller_check_uses_only_supported_verbs_and_silences_private_warnings(
        predecessor, monkeypatch, capsys, caplog):
    from claudlobby import active_config, config, config_units, supervision_inventory as native
    from claudlobby.commands import operator_context

    installation, bridge, writer = predecessor
    calls = []

    def snapshot(*args, **kwargs):
        config._coerce_bot("private-name", {"persona": "example"}, {})
        return {}

    def call(self, verb, *args, **kwargs):
        calls.append(verb)
        assert verb == "svc_activation_assert_external"
        return SimpleNamespace(returncode=1)

    unit = SimpleNamespace(installed=[SimpleNamespace(path="/example.service")], target="example.service")
    inventory = SimpleNamespace(require_complete=lambda: SimpleNamespace(units=[unit]))
    monkeypatch.setattr(update_plan, "_read_operator_context", operator_context._read_operator_context)
    monkeypatch.setattr(active_config, "read_current_config", snapshot)
    monkeypatch.setattr(config_units, "current_git_declarations", lambda *args: {})
    monkeypatch.setattr(native, "collect_enrollment", lambda *args, **kwargs: inventory)
    monkeypatch.setattr(native.Adapter, "read", lambda *args: "manager\tLinux\ndirectory\t/units\n")
    monkeypatch.setattr(native.Adapter, "call", call)
    monkeypatch.setattr(native.Adapter, "one_pass", lambda *args: pytest.fail("legacy inventory batching"))
    previous = logging.root.manager.disable
    assert checker.main([str(installation.directory), bridge, writer]) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)["reason"] == "operator_required"
    assert calls == ["svc_activation_assert_external"]
    assert not err and "private-name" not in out + caplog.text
    assert logging.root.manager.disable == previous
