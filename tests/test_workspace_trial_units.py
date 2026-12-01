"""Fixture checks for the root SYSTEM unit lifecycle, with no live manager."""

from pathlib import Path

import pytest

from claudlobby.plane.owner_connector_observation import CONNECTOR_SOCKET
from claudlobby.preinstall import workspace_trial_units as trial


ACCOUNT = {"uid": 1001, "gid": 1002, "home": str(Path("/home") / "fixture")}
CONNECTOR = trial.CONNECTOR + ".service"
ENTRY = trial.ENTRY + ".service"


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(trial, "UNIT_DIR", tmp_path)
    monkeypatch.setattr(trial, "CONNECTOR_STATE", tmp_path / "state")
    # Simulate the Linux rename primitive on the fixture filesystem.
    monkeypatch.setattr(trial, "_publish_unit", lambda source, target: Path(source).rename(target))
    observed = {}
    calls = []

    def inspect(name):
        fragment = tmp_path / name
        return {"LoadState": "loaded" if fragment.exists() else "not-found",
                "FragmentPath": str(fragment) if fragment.exists() else "",
                "DropInPaths": "", "ActiveState": "inactive", **observed.get(name, {})}

    def control(*operation):
        calls.append(operation)
        if operation[0] in ("enable", "disable"):
            observed.setdefault(operation[-1], {})["ActiveState"] = (
                "active" if operation[0] == "enable" else "inactive"
            )

    def read_file(path, *, mode):
        assert path.parent == tmp_path and mode == 0o644
        payload = path.read_bytes()
        assert path.stat().st_mode & 0o777 == mode
        return payload

    def parents(path):
        assert path.parent == tmp_path

    def apply(phase):
        trial.apply_units(ACCOUNT, phase, trusted_parents=parents, read_file=read_file,
                          inspect_unit=inspect, control_units=control)

    return apply, calls, observed


def test_plan_uses_installed_owner_launcher_and_dedicated_paths():
    plan = trial.unit_plan(ACCOUNT)
    assert set(plan) == {CONNECTOR, ENTRY}
    for payload in plan.values():
        assert b"User=1001\nGroup=1002\nNoNewPrivileges=yes\nCapabilityBoundingSet=\n" in payload
        assert b"RuntimeDirectoryMode=0700\n" in payload
        assert b"ExecStartPre=" not in payload and b"ExecStartPost=" not in payload
    assert f"--socket={CONNECTOR_SOCKET}".encode() in plan[CONNECTOR]
    assert b"--tun=userspace-networking --port=0" in plan[CONNECTOR]
    assert b"StateDirectoryMode=0700" in plan[CONNECTOR]
    home = Path(ACCOUNT["home"])
    expected = f"ExecStart={home / trial.CLI_RELATIVE} host owner serve-workspace-read-entry "
    assert (expected + f"--config {home / trial.CONFIG_RELATIVE} --socket {trial.ENTRY_SOCKET}\n").encode() in plan[ENTRY]
    assert b"funnel" not in b"".join(plan.values()).lower()


@pytest.mark.parametrize("fields", [{"uid": 0}, {"gid": True}, {"home": "/tmp/%N"}, {"home": "/tmp/../test"}])
def test_rejects_untrusted_unit_interpolation(fields):
    with pytest.raises(trial.TrialUnitsRefused, match="invalid_trial_account"):
        trial.unit_plan({**ACCOUNT, **fields})


def test_lifecycle_targets_only_the_trial_units(manager, tmp_path):
    apply, calls, _ = manager
    unrelated = tmp_path / "tailscaled.service"
    unrelated.write_bytes(b"unchanged")
    with pytest.raises(trial.TrialUnitsRefused, match="trial_connector_not_running"):
        apply("entry")
    assert not calls
    apply("connector")
    assert not (tmp_path / ENTRY).exists()
    apply("entry")
    assert (tmp_path / ENTRY).read_bytes() == trial.unit_plan(ACCOUNT)[ENTRY]
    apply("remove")
    apply("remove")
    assert calls == [
        ("daemon-reload",), ("enable", "--now", CONNECTOR),
        ("daemon-reload",), ("enable", "--now", ENTRY),
        ("disable", "--now", ENTRY), ("disable", "--now", CONNECTOR), ("daemon-reload",),
    ]
    assert list(tmp_path.iterdir()) == [unrelated]
    assert unrelated.read_bytes() == b"unchanged"


def test_conflicting_unit_or_dropin_refuses_before_effect(manager, tmp_path):
    apply, calls, observed = manager
    entry = tmp_path / ENTRY
    entry.write_bytes(b"foreign unit")
    entry.chmod(0o644)
    with pytest.raises(trial.TrialUnitsRefused, match="trial_unit_conflict"):
        apply("connector")
    assert entry.read_bytes() == b"foreign unit"
    entry.unlink()
    observed[ENTRY] = {"DropInPaths": "/run/systemd/system/foreign.conf"}
    with pytest.raises(trial.TrialUnitsRefused, match="trial_unit_conflict"):
        apply("connector")
    assert not (tmp_path / CONNECTOR).exists()
    assert not calls


def test_retained_connector_state_is_never_transferred_to_another_account(manager, tmp_path):
    apply, calls, _ = manager
    (tmp_path / "state").mkdir(mode=0o700)
    with pytest.raises(trial.TrialUnitsRefused, match="trial_connector_state_conflict"):
        apply("connector")
    assert not calls
