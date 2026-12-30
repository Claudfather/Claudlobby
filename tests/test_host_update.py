"""Git host update routing over current config; child effects remain synthetic."""
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import patch
import pytest

from tests.conftest import constructed_env, _write_exec
from tests.fixtures.current_runtime import current_runtime, tmp_path  # noqa: F401

REPO = Path(__file__).resolve().parents[1]


def test_operator_update_uses_current_native_and_host_switch(current_runtime, monkeypatch):
    from claudlobby import host_update_operations as updates
    root, installation, _, host = current_runtime
    monkeypatch.setattr(updates, "resolve_env_tiers", lambda paths: {
        "CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED": SimpleNamespace(value="0")})
    monkeypatch.setenv("CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED", "1")
    calls = []
    original = subprocess.run
    def run(argv, **kwargs):
        if argv[0] == "git": return original(argv, **kwargs)
        assert argv[0] in {str(installation.native / "update-claude-code.sh"),
                           str(installation.native / "update-siblings.sh")}
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(updates.subprocess, "run", run)
    result = updates.run_host_update(root, "runtime")
    assert result.outcome == "tick_completed" and result.release_id is None
    assert result.source_revision == host.snapshot["revision"]
    assert result.config_fingerprint == host.snapshot["fingerprint"]
    argv, kwargs = calls.pop()
    assert argv == [str(installation.native / "update-claude-code.sh"), "--admitted-runtime"]
    assert kwargs["env"]["CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED"] == "0"
    assert kwargs["env"]["CLAUDLOBBY_CLI"] == str(installation.cli)
    assert kwargs["env"]["CLAUDLOBBY_INSTALLATION"] == str(installation.directory)
    assert "CLAUDLOBBY_RELEASE_ID" not in kwargs["env"] and kwargs["timeout"] == 3600
    updates.run_host_update(root, "siblings", dry_run=True)
    argv, kwargs = calls.pop()
    assert argv == [str(installation.native / "update-siblings.sh"), "--admitted-runtime", "--dry-run"]
    assert "CLAUDLOBBY_FLEET" not in kwargs["env"]


def test_repo_pull_requires_declared_bot_and_current_native(current_runtime, monkeypatch):
    from claudlobby import repo_pull_operations as repos
    from claudlobby.context import BotNotFoundError
    root, installation, _, host = current_runtime
    bot_dir = root / "runtime/bots/manager"
    calls = []
    original = subprocess.run
    def run(argv, **kwargs):
        if argv[0] == "git": return original(argv, **kwargs)
        assert argv[0] == str(installation.native / "git-pull-all.sh")
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0,
            b"git-pull-all-v1\0one\0updated\0two\0unchanged\0", b"")
    monkeypatch.setattr(repos.subprocess, "run", run)
    result = repos.pull_repositories(root, "example", "manager")
    assert result.repositories == (("one", "updated"), ("two", "unchanged"))
    assert result.release_id is None and result.source_revision == host.snapshot["revision"]
    argv, kwargs = calls.pop()
    assert argv == [str(installation.native / "git-pull-all.sh"), str(bot_dir / "projects"), "--status-nul"]
    assert kwargs["env"]["CLAUDLOBBY_NATIVE_DIR"] == str(installation.native)
    assert kwargs["env"]["FLEET_NAME"] == "example"
    with pytest.raises(BotNotFoundError, match="not in the active fleet"):
        repos.pull_repositories(root, "example", "departed")
    assert calls == []


def test_repo_pull_public_gate_rejects_bot_origin_before_native_effect(monkeypatch, tmp_path):
    from claudlobby.commands import host_repos
    from claudlobby.command_result import CommandFailure
    monkeypatch.setenv("BOT_ID", "alex")
    args = SimpleNamespace(root=str(tmp_path), fleet="demo", bot="alex", seed=False)
    with pytest.raises(CommandFailure) as raised: host_repos.dispatch(args)
    assert raised.value.error.code == "conflict"


def test_repo_pull_discloses_partial_outcomes_without_claiming_all_updated(monkeypatch, tmp_path):
    from claudlobby import repo_pull_operations as repos
    from claudlobby.commands import host_repos
    from claudlobby.command_result import CommandFailure
    for key in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(repos, "pull_repositories", lambda *args: repos.RepositoryPullResult(
        "demo", "alex", None, (("one", "updated"), ("two", "skipped_dirty")),
        source_revision="a" * 40, config_fingerprint="b" * 64))
    args = SimpleNamespace(root=str(tmp_path), fleet="demo", bot="alex", seed=False)
    with pytest.raises(CommandFailure) as raised: host_repos.dispatch(args)
    assert raised.value.error.code == "conflict" and raised.value.data["native_outcome"] == "partial"
    assert raised.value.data["repositories"] == [
        {"repository": "one", "status": "updated"}, {"repository": "two", "status": "skipped_dirty"}]


def test_scheduled_siblings_require_committed_job_before_effects(current_runtime, monkeypatch):
    from claudlobby import host_update_operations as updates, host_job_operations as jobs
    root, _, _, host = current_runtime
    # The committed fixture has bots but no host timer. Pending authoring cannot enroll one.
    (root / "host-system.yaml").write_text("host: {jobs: {update-siblings: {enroll: true}}}\n")
    class Native:
        package = host.package
        def read(self, function):
            assert function == "svc_inventory_catalog"
            return f"manager\tLinux\ndirectory\t{host.directory}\n"
    monkeypatch.setattr(jobs, "Adapter", Native)
    original = subprocess.run
    def refuse_child(argv, **kwargs):
        if argv[0] == "git": return original(argv, **kwargs)
        pytest.fail("updater ran without committed enrollment")
    monkeypatch.setattr(updates.subprocess, "run", refuse_child)
    with pytest.raises(updates.HostUpdateError, match="no verified committed job") as raised:
        updates.run_host_update(root, "siblings", scheduled=True)
    assert not raised.value.effect_attempted


@pytest.mark.parametrize("committed_switch", ["1", "0", ""])
def test_scheduled_host_update_uses_shared_binding_and_exact_committed_switch(
        current_runtime, monkeypatch, committed_switch):
    from claudlobby import host_update_operations as updates
    root, installation, _, host = current_runtime
    flag = "CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED"
    bindings, calls = [], []
    def bind(current, name):
        assert current.installation == installation and current.snapshot == host.snapshot
        bindings.append(name)
        return None, SimpleNamespace(environment=((flag, committed_switch),)), "exact-target", "exact-file"
    monkeypatch.setattr(updates, "_bind_git_job", bind)
    original = subprocess.run
    def run(argv, **kwargs):
        if argv[0] == "git": return original(argv, **kwargs)
        assert argv[0] in {str(installation.native / "update-claude-code.sh"),
                           str(installation.native / "update-siblings.sh")}
        calls.append((argv, kwargs["env"]))
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(updates.subprocess, "run", run)
    monkeypatch.setenv(flag, "wrong")
    with pytest.raises(updates.HostUpdateError, match="switch differs"):
        updates.run_host_update(root, "runtime", scheduled=True)
    assert not calls
    monkeypatch.setenv(flag, committed_switch)
    result = updates.run_host_update(root, "runtime", scheduled=True)
    assert result.release_id is None and result.source_revision == host.snapshot["revision"]
    assert result.config_fingerprint == host.snapshot["fingerprint"]
    assert calls[0][0] == [str(installation.native / "update-claude-code.sh"), "--admitted-runtime"]
    assert calls[0][1][flag] == committed_switch and calls[0][1]["CLAUDLOBBY_NATIVE_ADMITTED"] == "1"
    assert "CLAUDLOBBY_RELEASE_ID" not in calls[0][1]
    assert bindings == ["claude-update", "claude-update"]
    updates.run_host_update(root, "siblings", dry_run=True, scheduled=True)
    assert bindings[-1] == "update-siblings"
    assert calls[-1][0] == [str(installation.native / "update-siblings.sh"), "--admitted-runtime", "--dry-run"]


@pytest.mark.parametrize(("script", "command"), [
    ("update-claude-code.sh", "runtime"), ("update-siblings.sh", "siblings")])
def test_current_timer_enters_public_owner_before_any_update(tmp_path, script, command):
    called, cli, root = tmp_path / "called", tmp_path / "claudlobby", tmp_path / "root"
    _write_exec(cli, f'#!/bin/bash\nprintf "%s\\n" "$@" > "{called}"\n')
    root.mkdir()
    env = constructed_env(HOME=str(tmp_path), CLAUDLOBBY_ROOT=str(root),
        CLAUDLOBBY_INSTALLATION=str(tmp_path / "installation"), CLAUDLOBBY_CLI=str(cli),
        CLAUDLOBBY_NATIVE_DIR=str(REPO / "claudlobby/_runtime_scripts"), PLANE_EMIT_DISABLED="1")
    result = subprocess.run(["bash", str(REPO / "claudlobby/_runtime_scripts" / script)], env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert called.read_text().splitlines() == ["--root", str(root), "host", "update", command]
    called.unlink()
    env.pop("CLAUDLOBBY_CLI")
    result = subprocess.run(["bash", str(REPO / "claudlobby/_runtime_scripts" / script)], env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 2 and not called.exists()
    result = subprocess.run(["bash", str(REPO / "claudlobby/_runtime_scripts" / script),
        "--selected-release", "wrong-release"], env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 2 and not called.exists()


def _npm_stub(tmp_path):
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    marker = tmp_path / "npm-called"
    _write_exec(bin_dir / "npm", f"#!/bin/sh\necho \"$@\" >> {marker}\n")
    return bin_dir, marker


@pytest.mark.parametrize("npm", ["stub", "absent"])
@pytest.mark.parametrize("scheduled", [False, True])
def test_a_computer_with_no_team_updates_no_claude(tmp_path, monkeypatch, npm, scheduled, sysbin_excluding):
    """claude-update, through `host update runtime`, calls no installer when there is no team."""
    from claudlobby import host_update_operations as updates
    from claudlobby.commands import host_update
    from tests.no_team_start import Case

    case = Case(tmp_path, monkeypatch)
    case.start()
    case.admit()
    bin_dir, marker = _npm_stub(tmp_path)
    bound = []
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin" if npm == "stub" else str(sysbin_excluding("npm")))
    if scheduled:
        # The timer's own call still binds its committed unit first; that
        # binding has its own tests above, so here it answers for the unit.
        monkeypatch.setattr(updates, "_bind_git_job", lambda release, name: bound.append(name) or (
            None, SimpleNamespace(environment=()), None, None))
        monkeypatch.delenv("CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED", raising=False)
        monkeypatch.setenv("CLAUDLOBBY_UPDATE_SCHEDULED", "1")
    calls = []
    original = subprocess.run
    def run(argv, **kwargs):
        if argv[0] == "git": return original(argv, **kwargs)
        calls.append(argv)
        return original(argv, **kwargs)
    monkeypatch.setattr(updates.subprocess, "run", run)
    result = host_update.dispatch(SimpleNamespace(
        public_command="host.update.runtime", fleet=None, seed=None, root=str(case.root), dry_run=False))
    assert calls == [] and not marker.exists()
    assert bound == (["claude-update"] if scheduled else [])
    assert result.data["outcome"] == "no_fleet" and result.data["source_revision"] == case.target
    assert result.lines == ("runtime update: no fleet on this computer — nothing to update.",)


def test_a_computer_with_a_team_still_reaches_the_claude_updater(current_runtime, monkeypatch):
    from claudlobby import host_update_operations as updates
    root, installation, _, host = current_runtime
    assert host.snapshot["fleets"]
    monkeypatch.setattr(updates, "resolve_env_tiers", lambda paths: {})
    calls = []
    original = subprocess.run
    def run(argv, **kwargs):
        if argv[0] == "git": return original(argv, **kwargs)
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(updates.subprocess, "run", run)
    result = updates.run_host_update(root, "runtime")
    assert calls == [[str(installation.native / "update-claude-code.sh"), "--admitted-runtime"]]
    assert result.outcome == "tick_completed"


def test_operator_runtime_stages_two_versions_then_rejects_a_successful_stub_install(
    current_runtime, tmp_path,
):
    """Exercise #1768's A → B → broken C through the admitted operator command."""
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands import host_update
    from tests.test_update_claude_code_staged import EXE_REL, FLOOR, NPM_STUB, healthy_big
    from tests.test_update_claude_code_verify import SUDO_STUB, _path_without, broken_stub

    root, installation, _, host = current_runtime
    flag = "CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED"
    (root / ".env").write_text(f"{flag}=1\n")
    home = tmp_path / "operator"
    tools = home / ".local/bin"
    tools.mkdir(parents=True)
    for name, body in (("npm", NPM_STUB), ("sudo", SUDO_STUB)):
        _write_exec(tools / name, body)
    bodies = tmp_path / "bodies"
    bodies.mkdir()
    a, b, c = "2.1.280", "2.1.281", "2.1.282"
    for version, body in ((a, healthy_big(a)), (b, healthy_big(b)), (c, broken_stub("stderr"))):
        _write_exec(bodies / version, body)

    # No real installer, provider, alert credentials or operator environment.
    # PATH holds no real npm or sudo, so only the stubs are reachable.
    env = constructed_env(
        PATH=_path_without(tmp_path / "hostbin"), TG_CAPTURE=tmp_path / "tg-capture",
        HOME=home, CLAUDLOBBY_INSTALLATION=installation.directory,
        CLAUDE_UPDATE_FLEET_PATH=tools, CLAUDE_MIN_BINARY_BYTES=FLOOR,
        NPM_BODIES=bodies, NPM_CALLS=tmp_path / "npm.calls",
        SUDO_CALLS=tmp_path / "sudo.calls",
    )
    env[flag] = "0"  # The root setting must win over the caller.
    args = SimpleNamespace(public_command="host.update.runtime", root=str(root), fleet=None, seed=None,
                           dry_run=False)
    versions = root / "state/claude/versions"
    link = root / "state/bin/claude"
    with patch.dict(os.environ, env, clear=True):
        for version in (a, b):
            os.environ["NPM_LATEST"] = version
            result = host_update.dispatch(args)
            assert result.data["outcome"] == "tick_completed"
            assert result.data["source_revision"] == host.snapshot["revision"]
            assert link.resolve(strict=True) == versions / version / EXE_REL
            assert link.read_bytes() == (bodies / version).read_bytes()

        os.environ["NPM_LATEST"] = c
        with pytest.raises(CommandFailure) as failure:
            host_update.dispatch(args)
    assert failure.value.error.code == "unavailable"
    assert failure.value.data["native_outcome"] == "unknown"
    assert link.resolve(strict=True) == versions / b / EXE_REL
    assert link.read_bytes() == (bodies / b).read_bytes()
    rollback = versions / a / EXE_REL
    assert rollback.read_bytes() == (bodies / a).read_bytes()
    assert (versions / ".previous").read_text().strip() == str(rollback)
    assert not (versions / c).exists()
    assert not list(versions.glob(".staging-*"))
    assert not (tmp_path / "sudo.calls").exists()
    assert "claude native binary not installed" in (root / "state/claude-update.log").read_text()
