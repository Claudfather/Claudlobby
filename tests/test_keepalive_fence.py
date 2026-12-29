"""The real keepalive sweep pauses quietly under an update's fence and still fails loudly on any other refusal."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from tests.conftest import constructed_env
from tests.test_git_native_entry import _write_update, native, native_shell  # noqa: F401

SCRIPTS = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts"


@pytest.fixture
def sweep(native, native_shell, tmp_path):  # noqa: F811
    installation, _, snapshot, save, _, _ = native
    _, directory, environment, _ = native_shell
    shutil.copytree(SCRIPTS, installation.native, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    configuration = directory / "bot.conf"
    configuration.write_text("export BOT_SERVICE=example.worker\nexport FLEET_NAME=example\n"
                             f"export BOT_DIR={directory}\n")
    configuration.chmod(0o600)
    snapshot["owned_outputs"][0]["state"]["sha256"] = hashlib.sha256(configuration.read_bytes()).hexdigest()
    snapshot["identities"] = {"fleets": {"example": {"bots": {"worker": "w"}}}}
    save()
    fleet = Path(environment["FLEET_ROOT"])
    (fleet / "fleet.yaml").write_text("fleet:\n  bots:\n    pending:\n")
    home = tmp_path / "private-home"
    for unit in (home / ".config/systemd/user/example.worker.service",
                 home / "Library/LaunchAgents/example.worker.plist"):
        unit.parent.mkdir(parents=True)
        unit.write_text("stub\n")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    calls = tmp_path / "stub-calls.log"
    for name in ("tmux", "curl", "claude", "systemctl"):
        stub = stubs / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\nexit 1\n')
        stub.chmod(0o755)
    env = constructed_env(**{**environment, "HOME": home, "PATH": f"{stubs}:/usr/bin:/bin"})
    for key in ("BOT_DIR", "BOT_SERVICE", "FLEET_NAME", "LIB_DIR"):
        env.pop(key, None)
    stale = directory.parent / "alpha"
    stale.mkdir()
    (stale / "bot.conf").write_text("BOT_SERVICE=example.worker\n")
    env.update(CLAUDLOBBY_NATIVE_PYTHON=sys.executable, CLAUDLOBBY_FLEET="example", CLAUDLOBBY_SWEEP_BOTS="worker",
               CLAUDLOBBY_SWEEP_FIRST="example", CLAUDLOBBY_SWEEP_UNITS="example.worker=example/worker",
               CLAUDLOBBY_SWEEP_GENERATION=snapshot["fingerprint"])

    def run(**changes):
        return subprocess.run(["/bin/bash", str(installation.native / "keepalive-all.sh"),
                               str(directory.parent)], env={**env, **changes}, cwd=installation.data_root,
                              capture_output=True, text=True, timeout=60)
    log = installation.data_root / "state/logs/keepalive-all.log"
    return installation, run, log, calls


def test_sweep_caught_by_the_fence_pauses_without_a_failure_or_alert(sweep):
    installation, run, log, calls = sweep
    _write_update(installation, "quiesce")
    outcome = run()
    assert outcome.returncode == 0, outcome.stderr
    text = log.read_text()
    assert "PAUSED" in text and "worker" in text and "ERROR" not in text
    assert "keepalive admission/runtime failed" not in outcome.stderr
    assert not list((installation.data_root / "state").glob("keepalive-admission-*"))
    assert not calls.exists()


def test_sweep_refused_by_maintenance_fails_and_alerts(sweep):
    installation, run, log, calls = sweep
    _write_update(installation, "git", True)
    outcome = run()
    assert outcome.returncode != 0
    text = log.read_text()
    assert "ERROR — keepalive.sh failed for worker (exit 6)" in text and "PAUSED" not in text
    assert "keepalive admission/runtime failed for worker" in outcome.stderr
    assert list((installation.data_root / "state").glob("keepalive-admission-*"))
    assert not calls.exists()  # the alert path reached no tmux, curl, claude or systemctl


def test_managed_keepalive_refuses_unknown_membership_before_a_probe(sweep):
    installation, run, log, calls = sweep
    for key in ("CLAUDLOBBY_SWEEP_BOTS", "CLAUDLOBBY_SWEEP_GENERATION"):
        outcome = run(**{key: ""})
        assert outcome.returncode != 0 and "roster" in outcome.stderr
    assert not calls.exists()


def test_changed_publication_stops_the_remaining_probes_even_when_the_old_digest_is_in_the_file(sweep):
    installation, run, log, calls = sweep
    config = installation.data_root / "state/config.json"
    old = json.loads(config.read_bytes())["fingerprint"]
    (installation.native / "keepalive.sh").write_text(
        f'#!/bin/bash\necho "$1" >> "{calls}"\necho \'{{"other":"{old}"}}\' > "{config}"\n')
    result = run(CLAUDLOBBY_SWEEP_BOTS="worker\nalpha")
    assert result.returncode != 0 and "roster changed" in result.stderr
    assert [Path(path).name for path in calls.read_text().splitlines()] == ["worker"]
    assert not list((installation.data_root / "state").glob("keepalive-admission-*"))


def test_published_empty_team_never_scans_an_existing_directory(sweep):
    installation, run, log, calls = sweep
    outcome = run(CLAUDLOBBY_SWEEP_BOTS="-", CLAUDLOBBY_SWEEP_UNITS="")
    assert outcome.returncode == 0 and "nothing to supervise" in outcome.stderr
    assert not calls.exists() and not log.exists()
