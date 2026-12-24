"""Record with python -m tests.test_supervisor_same_result in a prepared export."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

from claudlobby.standalone.supervision_inventory import Adapter
from claudlobby.standalone.supervisor import SupervisorRefused, UnitObservation

FIXTURE = Path(__file__).parent / "fixtures/fake_supervisor"
RECORD = FIXTURE / "failed.json"
SHELL = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/supervisor.sh"
LISTED = "a.service loaded failed failed A\nb.timer loaded activating start start B\n"
CASES = {
    "linux": ("Linux", {"list-units": LISTED, "show": "Id=a.service\nActiveState=failed\n\nId=b.timer\nActiveState=activating\n"}),
    "empty": ("Linux", {"list-units": ""}),
    "list-refused": ("Linux", {"fail": "list-units"}),
    "show-refused": ("Linux", {"list-units": LISTED, "fail": "show"}),
    "darwin": ("Darwin", {"list": "PID\tStatus\tLabel\n123\t0\tsvc-alpha\n-\t1\tsvc-beta\n"}),
    "launchd-refused": ("Darwin", {"fail": "list"}),
    "unsupported": ("SunOS", {}),
}


def setup_manager(root, state):
    for name in ("systemctl", "launchctl"):
        command = root / name
        command.write_text(f"#!{sys.executable}\n" + (FIXTURE / "manager.py").read_text())
        command.chmod(0o700)
    (root / "trace").write_text("")
    (root / "state.json").write_text(json.dumps(state))


def trace(root):
    return [json.loads(line) for line in (root / "trace").read_text().splitlines()]


def record_shell(root, manager, state):
    setup_manager(root, state)
    run = subprocess.run(["/bin/bash", "-c", '_OS=$1; . "$2" || exit 99; svc_inventory_failed',
                          "baseline", manager, str(SHELL)], text=True, capture_output=True,
                         env={"PATH": str(root), "LC_ALL": "C"}, timeout=30)
    assert json.loads((root / "state.json").read_text()) == state
    return {"status": run.returncode, "stdout": run.stdout, "argv": trace(root)}


@pytest.mark.parametrize("case", CASES)
def test_shell_record_is_current(tmp_path, case):
    assert record_shell(tmp_path, *CASES[case]) == json.loads(RECORD.read_text())[case]


@pytest.mark.parametrize("case", CASES)
def test_failed_unit_read(tmp_path, monkeypatch, case):
    manager, state = CASES[case]
    expected = json.loads(RECORD.read_text())[case]
    setup_manager(tmp_path, state)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "platform", manager.lower())
    adapter = Adapter(package=tmp_path)
    if expected["status"] == 3:
        with pytest.raises(SupervisorRefused):
            adapter.failed_units()
    else:
        assert expected["status"] == 0
        observed = adapter.failed_units()
        assert observed.manager == manager
        assert observed.units == {
            "linux": (UnitObservation("a.service", "failed", "ActiveState=failed"),
                      UnitObservation("b.timer", "running", "ActiveState=activating")),
            "empty": (),
            "darwin": (UnitObservation("svc-beta", "failed", "last exit status 1"),),
        }[case]
    assert trace(tmp_path) == expected["argv"]
    assert json.loads((tmp_path / "state.json").read_text()) == state


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        records = {case: record_shell(Path(directory), *args) for case, args in CASES.items()}
        RECORD.write_text(json.dumps(records, indent=2) + "\n")
