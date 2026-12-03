"""Exercise fixed provisioning paths with disposable files and fixture identities."""

from dataclasses import asdict
import json
import os
from pathlib import Path
import socket
import stat
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby.preinstall import workspace_holder_provisioning as holder


@pytest.fixture
def install(tmp_path, monkeypatch):
    account = "holder-fixture"
    uid, gid = os.getuid() or 1100, os.getgid() or 1100
    manifest = tmp_path / "holder.json"
    state = tmp_path / "state"
    endpoint = tmp_path / "r" / "s"
    monkeypatch.setattr(holder, "HOLDER_MANIFEST", manifest)
    monkeypatch.setattr(holder, "CONNECTOR_STATE", state)
    monkeypatch.setattr(holder, "_HOLDER_SOCKET", endpoint)
    monkeypatch.setattr(holder, "_trusted_directory", lambda _path: None)
    monkeypatch.setattr(holder.pwd, "getpwnam", lambda name: SimpleNamespace(
        pw_uid=uid, pw_gid=gid, pw_shell="/usr/sbin/nologin", pw_dir="/nonexistent",
    ))
    config = holder._manifest_config({
        "issuer": "https://shell.fixture.example", "subject": str(uuid4()),
        "workspace_id": str(uuid4()), "operational_origin": "https://plane.fixture.example",
        "entry_origin": "https://holder.fixture.example",
    })
    # Exercise the same on-disk manifest bytes without impersonating root or
    # granting access to system paths in the test runner.
    real_read = holder._read

    def read_fixture(path):
        info = path.lstat()
        return json.loads(path.read_text()), SimpleNamespace(
            st_gid=gid, st_dev=info.st_dev, st_ino=info.st_ino,
        )

    def stage_fixture(path, value, _group):
        # The host temp parent can inherit another group on macOS.
        os.chown(state, uid, gid)
        path.write_text(json.dumps(value))
        path.chmod(0o440)

    monkeypatch.setattr(holder, "_read", read_fixture)
    monkeypatch.setattr(holder, "_stage", stage_fixture)
    return SimpleNamespace(account=account, uid=uid, gid=gid, manifest=manifest, state=state,
                           endpoint=endpoint, config=config, real_read=real_read)


def provision(install):
    holder._provision(install.config, install.account, install.uid, install.gid)


def test_restrictive_umask_interruption_never_exposes_untraversable_config_dir(install, monkeypatch):
    directory = install.manifest.with_name("etc-claudlobby")
    chmod = Path.chmod

    def interrupt(path, mode):
        if path.name.startswith(".holder-config-"):
            assert stat.S_IMODE(path.stat().st_mode) == 0o700
            raise OSError("interrupted before chmod")
        chmod(path, mode)

    def publish(source, target):
        assert target == directory and not target.exists()
        assert stat.S_IMODE(source.stat().st_mode) == 0o755
        source.rename(target)

    monkeypatch.setattr(holder, "_publish_unit", publish)
    previous = os.umask(0o077)
    try:
        with monkeypatch.context() as interrupted:
            interrupted.setattr(Path, "chmod", interrupt)
            with pytest.raises(OSError, match="interrupted before chmod"):
                holder._ensure_manifest_directory(directory)
        assert not directory.exists()
        holder._ensure_manifest_directory(directory)
        assert stat.S_IMODE(directory.stat().st_mode) == 0o755
    finally:
        os.umask(previous)


def test_existing_private_config_directory_is_never_widened(install):
    directory = install.manifest.with_name("etc-claudlobby")
    directory.mkdir(mode=0o700)
    with pytest.raises(ValueError):
        holder._ensure_manifest_directory(directory)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_lock_creation_sets_private_mode_under_restrictive_umask(install, monkeypatch):
    path = install.manifest.with_name(".workspace-holder.lock")

    def publish(source, target):
        assert target == path and not target.exists()
        assert stat.S_IMODE(source.stat().st_mode) == 0o600
        source.rename(target)

    monkeypatch.setattr(holder, "_publish_unit", publish)
    previous = os.umask(0o277)
    try:
        holder._ensure_lock(path)
    finally:
        os.umask(previous)
    identity = path.stat().st_ino
    holder._ensure_lock(path)
    assert path.stat().st_ino == identity
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_competing_lock_inode_is_not_replaced_or_chmodded(install, monkeypatch):
    path = install.manifest.with_name(".workspace-holder.lock")

    def competing_publish(_source, target):
        target.write_text("foreign lock bytes")
        target.chmod(0o400)
        raise FileExistsError

    monkeypatch.setattr(holder, "_publish_unit", competing_publish)
    holder._ensure_lock(path)
    assert path.read_text() == "foreign lock bytes"
    assert stat.S_IMODE(path.stat().st_mode) == 0o400
    assert not list(path.parent.glob(".holder-lock-*"))


def test_exact_replay_keeps_original_state_and_refuses_workspace_change(install):
    provision(install)
    original = install.manifest.read_bytes()
    identity = install.state.stat().st_ino
    (install.state / "tailscaled.state").write_text("opaque fixture state")
    provision(install)
    assert install.state.stat().st_ino == identity
    assert install.manifest.read_bytes() == original

    changed = holder._manifest_config({**asdict(install.config), "workspace_id": str(uuid4())})
    with pytest.raises(ValueError):
        holder._provision(changed, install.account, install.uid, install.gid)
    assert install.manifest.read_bytes() == original


@pytest.mark.parametrize("existing", ["state", "runtime"])
def test_does_not_adopt_legacy_directories(install, existing):
    claimed = install.state if existing == "state" else install.endpoint.parent
    claimed.mkdir(mode=0o700)
    os.chown(claimed, install.uid, install.gid)
    with pytest.raises((ValueError, FileExistsError)):
        provision(install)
    assert claimed.is_dir()
    assert not install.manifest.exists()


def test_interruption_before_pending_manifest_recovers_only_empty_root_state(install, monkeypatch):
    with monkeypatch.context() as interrupted:
        def fail_stage(*_args):
            raise OSError("interrupted before staging")

        interrupted.setattr(holder, "_stage", fail_stage)
        with pytest.raises(OSError, match="interrupted"):
            provision(install)
    assert install.state.is_dir()
    assert not install.manifest.exists()

    def root_state(path, uid, gid, _kind, mode):
        assert (path, uid, gid, mode) == (install.state, 0, 0, 0o700)
        return install.state.stat()

    monkeypatch.setattr(holder, "_private_stat", root_state)
    (install.state / "unrelated-state").touch()
    with pytest.raises(ValueError):
        provision(install)
    assert (install.state / "unrelated-state").exists()
    (install.state / "unrelated-state").unlink()
    provision(install)
    assert install.manifest.exists()


def test_matching_pending_manifest_recovers_interrupted_publish(install, monkeypatch):
    replace = os.replace

    def interrupt(source, target):
        if target == install.manifest:
            raise OSError("interrupted before publishing")
        replace(source, target)

    with monkeypatch.context() as interposition:
        interposition.setattr(holder.os, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            provision(install)
    pending = install.manifest.with_name(".workspace-holder.pending")
    pending_bytes = pending.read_bytes()
    assert not install.manifest.exists()

    (install.state / "unexpected-state").touch()
    with pytest.raises(ValueError):
        provision(install)
    (install.state / "unexpected-state").unlink()

    provision(install)
    assert install.manifest.read_bytes() == pending_bytes
    assert not pending.exists()


def test_other_scope_cannot_take_over_a_pending_install(install, monkeypatch):
    replace = os.replace

    def interrupt(source, target):
        if target == install.manifest:
            raise OSError("interrupted before publishing")
        replace(source, target)

    with monkeypatch.context() as interposition:
        interposition.setattr(holder.os, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            provision(install)
    pending = install.manifest.with_name(".workspace-holder.pending")
    def custody(path):
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode

    pending_identity = custody(pending)
    state_identity = custody(install.state)
    contents = pending.read_bytes()
    changed = holder._manifest_config({**asdict(install.config), "workspace_id": str(uuid4())})
    with pytest.raises(ValueError, match="pending for another scope"):
        holder._provision(changed, install.account, install.uid, install.gid)
    assert pending.read_bytes() == contents
    assert custody(pending) == pending_identity
    assert custody(install.state) == state_identity
    assert not install.manifest.exists()
    provision(install)
    assert install.manifest.read_bytes() == contents


def test_live_holder_requires_same_process_identity_manifest_state_and_socket(install, monkeypatch):
    provision(install)
    for method in ("getuid", "geteuid"):
        monkeypatch.setattr(holder.os, method, lambda: install.uid)
    for method in ("getgid", "getegid"):
        monkeypatch.setattr(holder.os, method, lambda: install.gid)
    admitted = holder.load_installed_holder()
    assert admitted.config == install.config
    with pytest.raises(FileNotFoundError):
        admitted.require_current()

    install.endpoint.parent.mkdir(mode=0o700)
    os.chown(install.endpoint.parent, install.uid, install.gid)
    monkeypatch.chdir(install.manifest.parent)
    with socket.socket(socket.AF_UNIX) as local:
        local.bind(str(install.endpoint.relative_to(install.manifest.parent)))
        os.chown(install.endpoint, install.uid, install.gid)
        admitted.require_current()
        with monkeypatch.context() as wrong_process:
            wrong_process.setattr(holder.os, "getuid", lambda: install.uid + 1)
            with pytest.raises(ValueError):
                admitted.require_current()

        moved = install.state.with_name("replaced-state")
        install.state.rename(moved)
        install.state.mkdir(mode=0o700)
        os.chown(install.state, install.uid, install.gid)
        with pytest.raises(ValueError):
            admitted.require_current()


def test_user_owned_or_writable_configuration_cannot_supply_installation_authority(install):
    install.manifest.write_text("{}")
    install.manifest.chmod(0o600)
    with pytest.raises(ValueError):
        install.real_read(install.manifest)
    install.manifest.unlink()
    ordinary_config = install.manifest.with_name("legacy.json")
    ordinary_config.write_text("{}")
    install.manifest.symlink_to(ordinary_config)
    with pytest.raises(OSError):
        install.real_read(install.manifest)


def test_shell_account_is_not_admitted(install, monkeypatch):
    monkeypatch.setattr(holder.pwd, "getpwnam", lambda _name: SimpleNamespace(
        pw_uid=install.uid, pw_gid=install.gid, pw_shell="/bin/sh",
    ))
    with pytest.raises(ValueError):
        holder._account(install.account)


def test_same_two_units_use_fixed_managed_manifest_and_shared_uid(install, monkeypatch):
    provision(install)
    monkeypatch.setattr(holder.os, "geteuid", lambda: 0)
    if os.stat("/bin/sh").st_uid != 0:
        pytest.skip("requires a root-owned system test executable")
    # Caller renders unit bytes only; this test never starts a service.
    executable = Path("/bin/sh").resolve()
    units = holder.installed_holder_unit_plan(executable)
    connector, entry = f"{holder.CONNECTOR}.service", f"{holder.ENTRY}.service"
    override = f"{entry}.d/10-managed-holder.conf"
    assert set(units) == {connector, entry, override}
    for name in (connector, entry):
        assert f"User={install.uid}\nGroup={install.gid}\n".encode() in units[name]
    assert f"ConditionPathExists=\nConditionPathExists={install.manifest}\n".encode() in units[override]
    assert f"ExecStart=\nExecStart={executable} ".encode() in units[override]
    assert f"--config {install.manifest}".encode() in units[override]
    assert b"StateDirectoryMode=0700" in units[connector]
    for unsafe in ("/bin/other command", "/bin/%i", "/bin/line\nbreak", "/bin/../sh"):
        with pytest.raises(ValueError):
            holder.installed_holder_unit_plan(unsafe)
