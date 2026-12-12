"""Calibrate the operator's canary checks with private Plane records and explicit role boundaries."""

import json
from pathlib import Path
import shlex
from types import SimpleNamespace

import pytest

from claudlobby.__main__ import main
from tests.fixtures.current_runtime import current_runtime  # noqa: F401


@pytest.fixture
def instrument(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "harness/fleet-canary"))
    import assignment
    return assignment


@pytest.mark.parametrize(("carrier", "value"), [
    ("BOT_ID", "manager"), ("BOT_DIR", "worker"), ("FLEET_ROOT", "fleet"),
    ("CLAUDLOBBY_TIMER_CONTEXT", ""), ("CLAUDLOBBY_NATIVE_ADMITTED", "1"),
])
def test_operator_refuses_generated_roles(instrument, monkeypatch, tmp_path, carrier, value):
    monkeypatch.setenv(carrier, value)
    with pytest.raises(ValueError, match="operator shell required"):
        instrument.operator_processes(tmp_path, tmp_path, "a" * 40, "b" * 64, "c" * 64, "d" * 64)


@pytest.mark.parametrize(("code", "reason"), [(1, "operator ancestry"), (5, "both running providers"), (None, "timed out verifying")])
def test_operator_reports_native_probe_refusal(instrument, monkeypatch, tmp_path, code, reason):
    for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE", "FLEET_ROOT",
                 "CLAUDLOBBY_TIMER_CONTEXT", "CLAUDLOBBY_NATIVE_ADMITTED"):
        monkeypatch.delenv(name, raising=False)
    def refused(argv, **kwargs):
        assert argv[-1] == "d" * 64
        if code is None:
            raise instrument.subprocess.TimeoutExpired(argv, timeout=90)
        return SimpleNamespace(returncode=code)

    monkeypatch.setattr(instrument.subprocess, "run", refused)
    with pytest.raises(ValueError, match=reason):
        instrument.operator_processes(tmp_path, tmp_path, "a" * 40, "b" * 64, "c" * 64, "d" * 64)


def test_manager_commands_read_back_from_real_plane(instrument, current_runtime, monkeypatch, capsys):  # noqa: F811
    """The shared fixture names its private fleet 'example' and gives both roles real registry UIDs."""
    root, install, _, host = current_runtime
    challenge = "f" * 32
    subject = SimpleNamespace(root=root, challenge=challenge, assignment=None,
                              revision=host.snapshot["revision"], fingerprint=host.snapshot["fingerprint"])

    def run(*args):
        assert main(["--root", str(root), "--fleet", "example", "--json", *args]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    # The retained request reader uses the same public JSON command against this private fixture.
    monkeypatch.setattr(instrument, "command", lambda cli, root, *args: run(*args))
    for key in ("CLAUDLOBBY_FLEET", "BOT_NAME", "BOT_DIR", "FLEET_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FLEET_NAME", "example")
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(root))
    monkeypatch.setenv("BOT_ID", "manager")
    admit_args = shlex.split(instrument.manager_commands("TASK_ID", challenge)["admit_command"])[2:]
    admission = run(*admit_args)
    task_id = admission["task_id"]
    assign_args = shlex.split(instrument.manager_commands(task_id, challenge)["assign_command"])[2:]
    assigned = run(*assign_args)
    subject.assignment = assigned["assignment_id"]
    assert admission["replayed"] is False and assigned["replayed"] is False
    assert run(*assign_args)["replayed"] is True
    monkeypatch.delenv("BOT_ID")
    monkeypatch.delenv("FLEET_NAME")
    identities = host.snapshot["identities"]["fleets"]["example"]["bots"]
    for verb in ("admit", "assign"):
        proof = instrument.retained_request(install.cli, subject, verb, identities, task_id)
        assert proof["stages"][0]["proof"]["status"] == "committed"
        assert proof["caller_uid"] == identities["manager"]
    with pytest.raises(ValueError, match="wrong retained assign proof"):
        instrument.retained_request(install.cli, subject, "assign", identities | {"manager": identities["worker"]}, task_id)


def test_empty_retained_stage_has_no_proof(instrument, monkeypatch):
    args = SimpleNamespace(challenge="c" * 32, assignment="assignment")
    rid = instrument.request_id(args.challenge, "assign")
    result = {"request": {"request_id": rid, "operation": "task.assign", "task_id": "task",
                          "assignment_id": "assignment", "caller_uid": "manager", "stages": []}}
    monkeypatch.setattr(instrument, "selected", lambda *args: result)
    with pytest.raises(ValueError, match="wrong retained assign proof"):
        instrument.retained_request(None, args, "assign", {"manager": "manager"}, "task")


def test_dedicated_account_extra_equipment_holds_trial(instrument, tmp_path, monkeypatch):
    bot, account = tmp_path / "bot", tmp_path / "account"
    bot.mkdir()
    account.mkdir()
    policy = {"skipAutoPermissionPrompt": True, "skipDangerousModePermissionPrompt": True}
    config = account / ".claude.json"
    config.write_text(json.dumps({"projects": {str(bot): {"hasTrustDialogAccepted": True}}}))
    instrument.check_dedicated_account(bot, account, policy)
    settings = account / "settings.json"
    settings.write_text(json.dumps(policy | {"enabledPlugins": {}}))
    instrument.check_dedicated_account(bot, account, policy)
    settings.write_text(json.dumps(policy | {"permissions": {"allow": ["Read"]}}))
    with pytest.raises(ValueError, match="account settings"):
        instrument.check_dedicated_account(bot, account, policy)
    settings.unlink()
    (account / "skills").mkdir()
    (account / "skills/extra").mkdir()
    with pytest.raises(ValueError, match="account equipment"):
        instrument.check_dedicated_account(bot, account, policy)
    monkeypatch.setattr(instrument.os, "geteuid", lambda: account.stat().st_uid + 1)
    with pytest.raises(ValueError, match="supervising canary user"):
        instrument.check_dedicated_account(bot, account, policy)


@pytest.mark.parametrize("scope", ["account", "project", "legacy", "malformed", "untrusted"])
def test_account_registry_holds_unexpected_native_mcp(instrument, tmp_path, scope):
    bot, account = tmp_path / "bot", tmp_path / "account"
    bot.mkdir()
    account.mkdir()
    entry = {"hasTrustDialogAccepted": True}
    config = {"projects": {str(bot): entry, str(tmp_path / "other"): {"mcpServers": {"other": {}}}}}
    current = account / ".claude.json"
    current.write_text(json.dumps(config))
    instrument.check_dedicated_account(bot, account, {})
    if scope == "untrusted":
        entry["hasTrustDialogAccepted"] = False
    elif scope == "project":
        entry["mcpServers"] = {"extra": {}}
    else:
        config["mcpServers"] = [] if scope == "malformed" else {"extra": {}}
    active = account / ".config.json" if scope == "legacy" else current
    active.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="trust for this bot|account MCP"):
        instrument.check_dedicated_account(bot, account, {})


def test_legacy_account_registry_requires_exact_spelling(instrument, tmp_path):
    bot, account = tmp_path / "bot", tmp_path / "account"
    bot.mkdir()
    account.mkdir()
    trusted = {"projects": {str(bot): {"hasTrustDialogAccepted": True}}}
    (account / ".claude.json").write_text(json.dumps(trusted))
    (account / ".CONFIG.JSON").write_text(json.dumps(trusted | {"mcpServers": {"extra": {}}}))
    if (account / ".config.json").exists():
        with pytest.raises(ValueError, match="ambiguous legacy registry filename"):
            instrument.check_dedicated_account(bot, account, {})
    else:
        instrument.check_dedicated_account(bot, account, {})


@pytest.mark.parametrize("changed", ["manager", "worker", "generation", "unreadable", "pending", "old-receipt", "old-start", None])
def test_supervised_provider_identity(instrument, monkeypatch, tmp_path, changed):
    from claudlobby import native_session, supervision_inventory

    pids = {"manager": 21, "worker": 22}
    readings = []

    def receipt(directory):
        return {"pending": changed == "pending", "process": "0:21" if changed == "old-receipt" else f"1:{pids[directory.name]}",
                "provider_start": "Linux:0" if changed == "old-start" else "Linux:1", "tmpdir": str(tmp_path)}

    def observe(adapter, directory, label, tmpdir, *, process_start):
        name = directory.name
        assert process_start and label == "org.example.claudlobby-canary." + name
        start = "Linux:2" if changed == "generation" and name == "worker" and pids[name] in readings else "Linux:1"
        return {"process": f"1:{pids[name]}", "process_start": start}

    def image(pid):
        readings.append(pid)
        if changed == "unreadable":
            raise OSError()
        return "a" * 64 if pids.get(changed) != pid else "b" * 64

    monkeypatch.setattr(supervision_inventory, "Adapter", lambda package: object())
    monkeypatch.setattr(native_session, "read", receipt)
    monkeypatch.setattr(native_session, "observe", observe)
    monkeypatch.setattr(instrument, "provider_sha256", image)
    if changed is None:
        sessions = instrument.supervised_providers(None, tmp_path, "a" * 64)
        assert readings == [21, 22]
        assert {name: row["provider_sha256"] for name, row in sessions.items()} == dict.fromkeys(pids, "a" * 64)
    elif changed == "generation":
        with pytest.raises(ValueError, match="generation changed"):
            instrument.supervised_providers(None, tmp_path, "a" * 64)
    elif changed in ("pending", "old-receipt", "old-start"):
        with pytest.raises(ValueError, match="native process changed"):
            instrument.supervised_providers(None, tmp_path, "a" * 64)
        assert not readings
    else:
        reason = "cannot measure" if changed == "unreadable" else changed + " provider differs"
        with pytest.raises(instrument.ProviderImageError, match=reason):
            instrument.supervised_providers(None, tmp_path, "a" * 64)
