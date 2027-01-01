"""Public GitHub App doors delegate to the existing packaged native owners."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from claudlobby.__main__ import main
from claudlobby.caller_markers import BOT_OR_TIMER
from tests.test_operator_context import _gate_stand_ins

COMMANDS = {
    "setup": ["setup", "--app-id", "123", "--installation-id", "456", "--private-key", "key.pem",
              "--slug", "fleet-app"],
    "token": ["token"],
}


@pytest.fixture(autouse=True)
def operator_shell(monkeypatch):
    for name in BOT_OR_TIMER:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def invoked(monkeypatch):
    """The packaged scripts a command ran, by file name; each one succeeds."""
    from claudlobby.commands import host_github_app

    scripts = []

    def invoke(script, argv, root, *, timeout):
        scripts.append(script.name)
        return subprocess.CompletedProcess(argv, 0, "ghs_private-test-token", "")

    monkeypatch.setattr(host_github_app, "_invoke", invoke)
    return scripts


def test_setup_uses_packaged_native_owner_and_does_not_echo_secret(tmp_path, monkeypatch, capsys):
    from claudlobby import context
    from claudlobby.commands import host_github_app

    root = tmp_path / "root"
    root.mkdir()
    native = tmp_path / "packaged" / "lib"
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: SimpleNamespace(root=root, lib=native))
    calls = []

    def invoke(script, argv, selected_root, *, timeout):
        calls.append((script, argv, selected_root, timeout))
        return subprocess.CompletedProcess(argv, 0, "6/6 done. Wire the fleet:\n", "")

    monkeypatch.setattr(host_github_app, "_invoke", invoke)
    assert main(["--root", str(root), "host", "github-app", "setup", "--json",
                 "--app-id", "123", "--installation-id", "456",
                 "--private-key", str(tmp_path / "private.pem"), "--slug", "fleet-app",
                 "--no-write-config"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == "host.github-app.setup"
    assert result["data"]["configured"] is False
    assert calls == [(native / "setup-github-app.sh",
                      ["--app-id", "123", "--installation-id", "456",
                       "--private-key", str(tmp_path / "private.pem"),
                       "--slug", "fleet-app", "--no-write-config"], root, 180)]


def test_token_is_explicit_and_failed_mint_does_not_disclose_native_output(
    tmp_path, monkeypatch, capsys
):
    from claudlobby import context
    from claudlobby.commands import host_github_app

    root = tmp_path / "root"
    root.mkdir()
    native = tmp_path / "packaged" / "lib"
    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: SimpleNamespace(root=root, lib=native))
    calls = []

    def mint(script, argv, selected_root, *, timeout):
        calls.append((script, argv, selected_root, timeout))
        return subprocess.CompletedProcess(argv, 0, "ghs_private-test-token", "")

    monkeypatch.setattr(host_github_app, "_invoke", mint)
    assert main(["--root", str(root), "host", "github-app", "token"]) == 0
    assert capsys.readouterr().out == "ghs_private-test-token\n"
    assert calls == [(native / "mint-github-token.sh", [], root, 60)]

    monkeypatch.setattr(host_github_app, "_invoke", lambda *a, **k:
                        subprocess.CompletedProcess([], 1, "ghs_private-test-token", "key path or provider secret"))
    assert main(["--root", str(root), "host", "github-app", "token", "--json"]) == 6
    output = capsys.readouterr()
    assert "ghs_private-test-token" not in output.out + output.err
    assert "provider secret" not in output.out + output.err
    assert json.loads(output.out)["data"] == {}


@pytest.mark.parametrize("value", ["", "worker"])
@pytest.mark.parametrize("name", BOT_OR_TIMER)
@pytest.mark.parametrize("command", COMMANDS)
def test_a_bot_or_a_scheduled_job_is_refused_before_any_native_effect(
    tmp_path, monkeypatch, capsys, invoked, command, name, value
):
    monkeypatch.setenv(name, value)
    assert main(["--root", str(tmp_path), "host", "github-app", *COMMANDS[command]]) == 4
    assert "GitHub App host commands require an operator shell" in capsys.readouterr().err
    assert invoked == []


@pytest.mark.parametrize("status, code, message", [
    ("0", 0, ""),
    ("1", 4, "operation requires an operator shell outside a managed unit"),
    ("3", 6, "operator ancestry could not be verified"),
])
@pytest.mark.parametrize("command", COMMANDS)
def test_a_launched_computer_asks_which_unit_runs_the_caller(
    tmp_path, monkeypatch, capsys, invoked, command, status, code, message
):
    """0: no unit does, an operator shell. 1: a bot's or a job's unit does. 3: nobody can say."""
    from claudlobby import context, supervision_inventory
    from claudlobby.standalone.supervisor import Caller

    _gate_stand_ins(monkeypatch, tmp_path, [None])
    package = context.resolve_paths().package
    monkeypatch.setattr(context, "resolve_paths", lambda **_: SimpleNamespace(
        root=tmp_path, lib=tmp_path / "lib", package=package))
    def statuses(self, pid, pairs, *, timeout):
        assert pairs == [(str(tmp_path / "worker.service"), "worker.service")]
        return (Caller(int(status)),)

    monkeypatch.setattr(supervision_inventory.Adapter, "caller_statuses", statuses)
    (tmp_path / "state").mkdir()
    (tmp_path / "state/config.json").write_text("{}")
    assert main(["--root", str(tmp_path), "host", "github-app", *COMMANDS[command]]) == code
    assert message in capsys.readouterr().err
    assert len(invoked) == (1 if code == 0 else 0)


@pytest.mark.parametrize("command", COMMANDS)
def test_a_computer_with_earlier_state_and_no_configuration_is_refused(tmp_path, capsys, invoked, command):
    (tmp_path / "state/migrations").mkdir(parents=True)
    assert main(["--root", str(tmp_path), "host", "github-app", *COMMANDS[command]]) == 6
    refusal = capsys.readouterr().err
    assert "operator ancestry could not be verified" in refusal and "holds earlier state" in refusal
    assert invoked == []


@pytest.mark.parametrize("command", COMMANDS)
def test_a_missing_data_root_is_named(tmp_path, capsys, invoked, command):
    missing = tmp_path / "missing"
    assert main(["--root", str(missing), "host", "github-app", *COMMANDS[command]]) == 6
    refusal = capsys.readouterr().err
    assert f"data root not found: {missing}" in refusal and "earlier state" not in refusal
    assert invoked == [] and not missing.exists()


def test_a_failed_run_before_the_first_launch_leaves_the_computer_fresh(
    tmp_path, monkeypatch, capsys, scratch_plane_env
):
    """The packaged script runs for real, with no key: it stops before the network. Its failure event
    would otherwise wait in state/plane, and setup and the first launch both refuse that."""
    from claudlobby.plane.owner_source import fresh_owner_setup

    root = tmp_path / "root"
    (root / "state").mkdir(parents=True)
    for name, value in scratch_plane_env(root).items():
        monkeypatch.setenv(name, value)
    for name in ("GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY_PATH",
                 "CLAUDLOBBY_GITHUB_APP_CONF"):
        monkeypatch.delenv(name, raising=False)
    assert main(["--root", str(root), "host", "github-app", "token"]) == 6
    failure = capsys.readouterr().err
    assert "no diagnostics are recorded before the first launch" in failure
    assert "run claudlobby host github-app setup" in failure
    fresh_owner_setup(root, allow_absent=True)


def test_a_failed_mint_on_a_launched_computer_points_to_its_diagnostics(tmp_path, monkeypatch):
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands import host_github_app

    (tmp_path / "state").mkdir()
    (tmp_path / "state/config.json").write_text("{}")
    monkeypatch.setattr(host_github_app, "_invoke", lambda *_a, **_k: subprocess.CompletedProcess(
        [], 1, "", "key path or provider secret"))
    with pytest.raises(CommandFailure) as failed:
        host_github_app._token(tmp_path, tmp_path)
    assert failed.value.error.message == "GitHub App mint failed; inspect native diagnostics"
    assert failed.value.error.hint is None


def test_a_launched_computer_keeps_recording(tmp_path, monkeypatch):
    from claudlobby.commands import host_github_app

    monkeypatch.setenv("PLANE_EMIT_DISABLED", "0")
    seen = []
    monkeypatch.setattr(host_github_app.subprocess, "run", lambda _argv, *, env, **_: seen.append(
        env["PLANE_EMIT_DISABLED"]))
    host_github_app._invoke(tmp_path / "script", [], tmp_path, timeout=1)
    (tmp_path / "state").mkdir()
    (tmp_path / "state/config.json").write_text("{}")
    host_github_app._invoke(tmp_path / "script", [], tmp_path, timeout=1)
    assert seen == ["1", "0"]


def test_setup_redacts_provider_body_but_keeps_jwt_diagnostic(tmp_path, monkeypatch, capsys):
    from claudlobby import context
    from claudlobby.commands import host_github_app

    monkeypatch.setattr(context, "resolve_paths", lambda **kwargs: SimpleNamespace(
        root=tmp_path, lib=tmp_path / "packaged" / "lib"))
    monkeypatch.setattr(host_github_app, "_invoke", lambda *a, **k:
                        subprocess.CompletedProcess([], 1, "", "Most likely causes: private-provider-body"))
    assert main(["--root", str(tmp_path), "host", "github-app", "setup", "--json",
                 "--app-id", "123", "--installation-id", "456",
                 "--private-key", "key.pem", "--slug", "fleet-app"]) == 4
    output = capsys.readouterr()
    assert "private-provider-body" not in output.out + output.err
    assert "JWT" in json.loads(output.out)["error"]["message"]


def test_setup_syntax_error_does_not_echo_key_argument(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--json", "host", "github-app", "setup",
              "--private-key", "private-key-location",
              "--unsupported", "private-value"])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "private-key-location" not in output.out + output.err
    assert "private-value" not in output.out + output.err
    assert json.loads(output.out)["command"] == "host.github-app.setup"
