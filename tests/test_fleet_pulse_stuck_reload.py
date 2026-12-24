"""fleet-pulse reports a daily reload, or a daily connector download, that never
ends: the real sweep, on the rig of `test_fleet_pulse_escalated.py`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from tests.conftest import read_fleet_events
from tests.plane_fixtures import F
from tests.test_fleet_pulse_escalated import _pulse, _pulse_lib, _scene, needs_tmux

# the test runs the real sweep, which needs tmux
pytestmark = needs_tmux

DAY = 24 * 3600


def _reports(root, event="reload_failed"):
    rows = [json.loads(line) for line in read_fleet_events(root).splitlines() if line]
    return [r for r in rows if r["type"] == event]


@pytest.fixture
def reload_run(tmp_path):
    """A live process whose command line names reload-fleet, as a run's does."""
    script = tmp_path / "reload-fleet.sh"
    script.write_text("#!/bin/bash\nwhile :; do sleep 0.2; done\n")
    run = subprocess.Popen(["bash", str(script)])
    yield run
    run.kill()
    run.wait()


def _record(root, name, pid, age):
    record = root / "state/reload-fleet.inflight" / f"{name}.{pid}"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("started=2026-12-01T03:30:00\nstep=claude plugin update demo\n")
    os.utime(record, (time.time() - age,) * 2)
    return record


def test_a_reload_a_day_in_one_step_is_reported_once(tmp_path, reload_run, *, scratch_plane_env):
    root, *_ = _scene(tmp_path)
    libdir = _pulse_lib(tmp_path, tmp_path / "tg.log")

    def sweep():
        r = _pulse(root, libdir, FLEET_EVENT_EMIT_TIMEOUT_S="120", scratch_plane_env=scratch_plane_env)
        assert r.returncode == 0, r.stderr[-2000:]

    _record(root, F, reload_run.pid, 2 * 3600)          # still inside its day
    _record(root, f"{F}.other", reload_run.pid, 2 * DAY)  # a fleet whose name extends this one
    _record(root, F, 999999, 2 * DAY)                   # its run is gone: the next reload says so
    sweep()
    assert _reports(root) == []

    _record(root, F, reload_run.pid, 2 * DAY)
    sweep()
    sweep()
    [report] = _reports(root)
    assert f"(pid {reload_run.pid}) has been at one step for over a day" in json.dumps(report)
    assert "claude plugin update demo" in json.dumps(report)


def test_a_daily_download_a_day_at_one_package_is_reported_once_and_then_cleared(tmp_path, *, scratch_plane_env):
    """The job is `claudlobby ... _connector-copies-tick FLEET`; its record names its own pid."""
    from claudlobby.commands.host_env_cache import daily_download

    root, *_ = _scene(tmp_path)
    libdir = _pulse_lib(tmp_path, tmp_path / "tg.log")
    record = daily_download(root, F)
    record.parent.mkdir(parents=True)

    def sweep(pid, age):
        record.write_text(f"pid={pid}\nstarted=2026-12-01T03:45:00Z\nstep=demo-mcp@1.0.0 as of 2026-05-09\n")
        os.utime(record, (time.time() - age,) * 2)
        r = _pulse(root, libdir, FLEET_EVENT_EMIT_TIMEOUT_S="120", scratch_plane_env=scratch_plane_env)
        assert r.returncode == 0, r.stderr[-2000:]
        return _reports(root, "connector_copies_stuck")

    # As the admitted unit's command line reads: the interpreter, a program text, then the job's arguments.
    run = subprocess.Popen([sys.executable, "-c", "import time\n" + "# padding\n" * 40 + "time.sleep(300)",
                            "--root", str(root), "_connector-copies-tick", F])
    try:
        assert sweep(run.pid, 2 * 3600) == []      # still inside its day
        assert sweep(os.getpid(), 2 * DAY) == []   # its pid is another program's now
        [report] = sweep(run.pid, 2 * DAY)
        assert f"(pid {run.pid}) has been installing one package for over a day" in json.dumps(report)
        assert "demo-mcp@1.0.0 as of 2026-05-09" in json.dumps(report)
        assert len(sweep(run.pid, 2 * DAY)) == 1
        assert _reports(root) == []
        assert (root / f"state/pulse/{F}.copies_stuck").exists()
    finally:
        run.kill()
        run.wait()
    sweep(run.pid, 2 * DAY)
    assert not (root / f"state/pulse/{F}.copies_stuck").exists()
