"""Installed command admission for the application-owned workspace member."""

import json
import sys
from types import SimpleNamespace

import pytest

from claudlobby.command_result import CommandFailure
from claudlobby.commands import owner_read_entry
from claudlobby.preinstall import workspace_holder_provisioning as provisioning
from claudlobby.preinstall.workspace_trial_units import ENTRY_SOCKET
from tests.test_package_resources import _stable_launcher


def test_provisioned_holder_uses_its_fixed_socket_and_preserves_installed_launcher_checks(tmp_path, monkeypatch):
    installation = _stable_launcher(tmp_path / "installed")
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(installation.directory))
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(installation.data_root))
    monkeypatch.setattr(sys, "argv", [str(installation.cli)])

    admitted = object()
    loaded = []
    served = []

    def load_holder():
        loaded.append(admitted)
        return admitted

    monkeypatch.setattr(provisioning, "load_installed_holder", load_holder)
    monkeypatch.setattr(owner_read_entry, "serve", lambda config, socket: served.append((config, socket)))
    args = SimpleNamespace(root=installation.data_root, config=provisioning.HOLDER_MANIFEST, socket=ENTRY_SOCKET)
    owner_read_entry.dispatch(args)
    # The application unit can use the packaged CLI directly or its installed launcher.
    owner_read_entry.dispatch(SimpleNamespace(**(vars(args) | {"root": None})))
    assert served == [(admitted, ENTRY_SOCKET)] * 2

    private_config = installation.data_root / "state/owner/workspace-read-entry.json"
    private_config.parent.mkdir(mode=0o700, parents=True)
    private_config.write_text(json.dumps({"managed_consent": True, "workspace_id": "untrusted"}))
    private_config.chmod(0o600)
    for changes in (
        {"root": tmp_path / "other-installation"},
        {"socket": tmp_path / "other.sock"},
        {"config": private_config},
    ):
        with pytest.raises(CommandFailure, match="exact owner-only configuration"):
            owner_read_entry.dispatch(SimpleNamespace(**(vars(args) | changes)))

    monkeypatch.setattr(sys, "argv", [str(tmp_path / "other-cli")])
    with pytest.raises(CommandFailure, match="exact owner-only configuration"):
        owner_read_entry.dispatch(args)
    assert loaded == [admitted, admitted]
    assert served == [(admitted, ENTRY_SOCKET)] * 2
