"""Only the reviewed executable may reach an enrolled fleet's staged link."""

import hashlib
import json
import platform
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import host_update_operations as updates
from tests.conftest import _write_exec
from tests.fixtures.current_runtime import current_runtime, tmp_path  # noqa: F401
from tests.test_update_claude_code_staged import EXE_REL, StagedHost, healthy_big


SWITCH = "CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED"


@pytest.fixture
def binary(current_runtime, tmp_path, monkeypatch):  # noqa: F811
    root, _, _, host = current_runtime
    home = tmp_path / "home"
    tools = home / ".local/bin"
    tools.mkdir(parents=True, exist_ok=True)
    for name in ("npm", "sudo"):
        _write_exec(tools / name, '#!/bin/sh\ntouch "$HOME/installer"\nexit 1\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_UPDATE_FLEET_PATH", str(tools))
    monkeypatch.setenv("CLAUDE_MIN_BINARY_BYTES", "4096")
    monkeypatch.setenv("PLANE_EMIT_DISABLED", "1")
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.delenv("CLAUDE_BIN", raising=False)
    monkeypatch.delenv("CLAUDE_UPDATE_VERSION", raising=False)
    (root / ".env").write_text(f"{SWITCH}=1\n")
    monkeypatch.setattr(updates, "_bind_git_job", lambda release, name: (
        None, SimpleNamespace(environment={SWITCH: "1"}), None, None))

    directory = root / "state/canary-promotion"
    directory.mkdir(mode=0o700)
    source = directory / "claude"
    decision = directory / "claude.json"
    link = root / "state/bin/claude"
    versions = root / "state/claude/versions"

    def approve(version, *, content=None, **fields):
        source.unlink(missing_ok=True)
        source.write_text(content or healthy_big(version))
        source.chmod(0o555)
        proposal = dict(
            purpose="approve-claude-binary-v1", source_revision=host.snapshot["revision"],
            config_fingerprint=host.snapshot["fingerprint"], system=platform.system(), machine=platform.machine(),
            version=version, executable_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            canary_inputs_sha256="a" * 64, canary_evidence_sha256="b" * 64,
        )
        decision.write_text(json.dumps(proposal | fields))
        decision.chmod(0o600)
        return versions / version / EXE_REL

    yield SimpleNamespace(root=root, link=link, source=source, approve=approve, decision=decision,
                          previous=versions / ".previous")
    assert not (home / "installer").exists()


@pytest.mark.parametrize("scheduled", [False, True])
def test_enrolled_update_uses_exact_file_and_keeps_rollback(binary, scheduled):
    first = binary.approve("2.1.1")
    updates.run_host_update(binary.root, "runtime", scheduled=scheduled)
    assert binary.link.readlink() == first
    assert first.read_bytes() == binary.source.read_bytes()
    assert not first.samefile(binary.source)
    second = binary.approve("2.1.2")
    updates.run_host_update(binary.root, "runtime", scheduled=scheduled)
    assert binary.link.readlink() == second
    assert second.read_bytes() == binary.source.read_bytes()
    assert binary.previous.read_text().strip() == str(first)
    assert first.exists()


@pytest.mark.parametrize("failure", ["missing", "config", "evidence", "platform", "duplicate", "private", "off"])
def test_unapproved_update_never_runs_installer(binary, failure):
    if failure == "config":
        binary.approve("2.1.2", config_fingerprint="f" * 64)
    elif failure == "evidence":
        binary.approve("2.1.2", canary_evidence_sha256="")
    elif failure == "platform":
        binary.approve("2.1.2", machine="other")
    elif failure == "duplicate":
        binary.approve("2.1.2")
        binary.decision.write_text('{"version":"2.1.1",' + binary.decision.read_text()[1:])
    elif failure == "private":
        binary.approve("2.1.2")
        binary.decision.chmod(0o644)
    elif failure == "off":
        binary.approve("2.1.2")
        (binary.root / ".env").unlink()
    with pytest.raises(updates.HostUpdateError, match="review"):
        updates.run_host_update(binary.root, "runtime")
    assert not binary.link.is_symlink()


@pytest.mark.parametrize("failure", ["source", "version", "cached", "decision"])
def test_changed_candidate_never_moves_the_link(binary, failure):
    prior = binary.approve("2.1.1")
    updates.run_host_update(binary.root, "runtime")
    marker = binary.root / "unexpected"
    body = healthy_big("2.1.2")
    if failure == "version":
        body = healthy_big("2.1.3")
    if failure == "decision":
        body = body.replace("\n", f'\nrm "{binary.decision}"\n', 1)
    dest = binary.approve("2.1.2", content=body)
    if failure in {"source", "cached"}:
        path = binary.source if failure == "source" else dest
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        path.write_text(body.replace("\n", f'\ntouch "{marker}"\n', 1))
        path.chmod(0o555)
    with pytest.raises(updates.HostUpdateError):
        updates.run_host_update(binary.root, "runtime")
    assert binary.link.readlink() == prior
    assert not binary.previous.exists() and not marker.exists()


def test_review_survives_a_lost_directory(binary):
    binary.approve("2.1.1")
    updates.run_host_update(binary.root, "runtime")
    binary.decision.parent.rename(binary.root / "parked")
    with pytest.raises(updates.HostUpdateError, match="review"):
        updates.run_host_update(binary.root, "runtime")


def test_approval_can_reuse_a_previously_staged_package(binary):
    dest = binary.approve("2.1.1")
    dest.parent.mkdir(parents=True)
    dest.write_bytes(binary.source.read_bytes())
    dest.chmod(0o755)
    updates.run_host_update(binary.root, "runtime")
    assert binary.link.readlink() == dest
    updates.run_host_update(binary.root, "runtime")
    assert not binary.previous.exists()


@pytest.mark.parametrize("variable", ["CLAUDE_BIN", "CLAUDE_UPDATE_VERSION"])
def test_contradictory_local_pin_holds_a_reviewed_update(binary, monkeypatch, variable):
    binary.approve("2.1.1")
    monkeypatch.setenv(variable, "2.1.2")
    with pytest.raises(updates.HostUpdateError, match="review"):
        updates.run_host_update(binary.root, "runtime")
    assert not binary.link.is_symlink()


@pytest.mark.parametrize("relative", [".env", "runtime/bots/worker/.env"])
@pytest.mark.parametrize("variable", ["CLAUDE_BIN", "CLAUDE_UPDATE_VERSION"])
def test_persistent_pin_holds_scheduled_update(binary, relative, variable):
    binary.approve("2.1.1")
    (binary.root / relative).write_text(f"{SWITCH}=1\n{variable}=2.1.2\n")
    with pytest.raises(updates.HostUpdateError, match="review"):
        updates.run_host_update(binary.root, "runtime", scheduled=True)
    assert not binary.link.is_symlink()


def test_changed_linked_copy_is_never_probed(binary):
    dest = binary.approve("2.1.1")
    updates.run_host_update(binary.root, "runtime")
    marker = binary.root / "unexpected"
    dest.unlink()
    dest.write_text(healthy_big("2.1.1").replace("\n", f'\ntouch "{marker}"\n', 1))
    dest.chmod(0o555)
    with pytest.raises(updates.HostUpdateError):
        updates.run_host_update(binary.root, "runtime")
    assert not marker.exists()
    assert binary.link.readlink() == dest


def test_non_utf8_tier_cannot_hide_a_pin(binary):
    binary.approve("2.1.1")
    (binary.root / "runtime/bots/worker/.env").write_bytes(b"# \xff\nCLAUDE_BIN=/example/pin\n")
    with pytest.raises(updates.HostUpdateError, match="review"):
        updates.run_host_update(binary.root, "runtime")
    assert not binary.link.is_symlink()


@pytest.mark.parametrize("field", ["env", "secret_files"])
def test_frozen_bot_manifest_pin_holds_update(binary, current_runtime, field):  # noqa: F811
    from claudlobby.runtime_admission import GitCurrentRuntime
    _, installation, _, host = current_runtime
    binary.approve("2.1.1")
    item = host.snapshot["fleets"]["example"]
    manifest = yaml.safe_load(item["fleet"])
    manifest["fleet"]["bots"]["worker"][field] = {"CLAUDE_BIN": "bin/example"}
    frozen = item | {"fleet": yaml.safe_dump(manifest)}
    snapshot = host.snapshot | {"fleets": {"example": frozen}}
    release = GitCurrentRuntime(installation, snapshot["revision"], snapshot["fingerprint"], snapshot)
    with pytest.raises(updates.HostUpdateError, match="CLAUDE_BIN"):
        updates._runtime_review(release, host.package, {SWITCH: "1"})


@pytest.mark.parametrize("declaration", [
    "export\tCLAUDE_BIN=/example/pin",
    "CLAUDE_BIN=/example/pin\nCLAUDE_BIN =",
    "CLAUDE_BIN='' /example/pin",
])
def test_launch_pin_cannot_be_hidden_by_dotenv_formatting(binary, declaration):
    binary.approve("2.1.1")
    (binary.root / "runtime/bots/worker/.env").write_text(declaration + "\n")
    with pytest.raises(updates.HostUpdateError, match="CLAUDE_BIN"):
        updates.run_host_update(binary.root, "runtime")
    assert not binary.link.is_symlink()


def test_direct_invocation_on_enrolled_host_refuses_before_npm(tmp_path, scratch_plane_env):  # noqa: F811
    host = StagedHost(tmp_path, scratch_plane_env=scratch_plane_env)
    (host.root / "state").mkdir(exist_ok=True)
    (host.root / "state/claude-review-required").touch()
    assert host.run(latest="2.1.1").returncode == 1
    assert "UPDATE refused" in host.log()
    assert not host.link.is_symlink() and not host.calls.exists()


def test_enrollment_during_staging_blocks_a_pending_unreviewed_swap(tmp_path, scratch_plane_env):  # noqa: F811
    host = StagedHost(tmp_path, scratch_plane_env=scratch_plane_env)
    host.body("2.1.1", healthy_big("2.1.1"))
    assert host.run(latest="2.1.1").returncode == 0
    previous = host.link.readlink()
    marker = host.root / "state/claude-review-required"
    host.body("2.1.2", healthy_big("2.1.2"))
    result = host.run(latest="2.1.2", NPM_STARTED=marker)
    assert marker.exists()
    assert result.returncode == 1
    assert host.link.readlink() == previous
    assert not (host.versions / ".previous").exists()
