#!/usr/bin/env python3
"""Turn one timed job of a throwaway team on, off and on again on this machine's real service manager.

The updater's own steps run: it freezes what is installed, stops the job, and carries out the switch in the team's
file, through the real supervisor.sh and the real systemd or launchd, with unit files from the real composer. The job
itself is a command that writes one line. No team is installed, and no bot, Claude, account or network is used.

    on        the job is installed, enabled and runs
    off       cut off halfway, with only its pause left. On Linux the user's service manager then starts again, as
              after a restart of the computer (this needs sudo): the job does not come back. The same update goes on,
              and no timer, service, link or file is left
    on, off   once more, without a cut

For a machine that is thrown away afterwards, and no other: it writes to this account's own unit folder and restarts
its service manager. It refuses anywhere but on a machine of GitHub's own. Linux runs it by hand or from a workflow,
and a Mac in tests/test_macos_supervision.py.
"""
from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from claudlobby import update_services as services  # noqa: E402
from claudlobby.composer import _write_timer_units  # noqa: E402
from claudlobby.config_units import job_units  # noqa: E402
from claudlobby.installation import Installation  # noqa: E402
from claudlobby.paths import Paths  # noqa: E402
from claudlobby.resources import PackageResources  # noqa: E402
from claudlobby.supervision_inventory import Adapter, _catalog  # noqa: E402

TEAM, STEM, REVISION = "switch-canary", "com.switch-canary.tick", "a" * 40
LINUX = platform.system() == "Linux"


class Cut(BaseException):
    """The computer stops here."""


class Store:
    """The update's record, in memory."""

    def __init__(self, root, work):
        self.root, self.work, self.record = root, work, None

    def _assert_locked(self):
        pass

    def load(self):
        return deepcopy(self.record)

    def save(self, record):
        self.record = deepcopy(record)


class Computer:
    def __init__(self, folder):
        self.installation = Installation(folder / "install", folder / "data")
        source, self.root = self.installation.source, self.installation.data_root
        ignore = shutil.ignore_patterns("__pycache__")
        for part in ("claudlobby", "library", "templates"):
            shutil.copytree(REPO / part, source / part, symlinks=True, ignore=ignore)
        self.installation.bin.mkdir()
        self.installation.cli.write_text('#!/bin/sh\necho ran >> "$CLAUDLOBBY_ROOT/runs"\n')
        self.installation.cli.chmod(0o755)
        package = PackageResources(
            library=source / "library", voices=source / "library/voices", templates=source / "templates", seeds=source,
            native=self.installation.native, system_yaml=source / "claudlobby/system.yaml", artifact_id="",
            source_revision=REVISION, content_sha256="", installation=self.installation)
        self.adapter = Adapter(package)
        self.call = self.adapter.call
        self.units = self.root / "runtime/_fleet-timers"
        self.units.mkdir(parents=True)
        team = self.root / "local" / TEAM
        team.mkdir(parents=True)
        _write_timer_units(self.units, STEM, "tick", {"type": "interval", "seconds": 10, "startup": 1},
                           "$CLAUDLOBBY_NATIVE_DIR/connector-copies.sh", "oneshot", TEAM,
                           Paths(root=self.root, fleet_dir=team, package=package))
        self.directory = Path.home() / (".config/systemd/user" if LINUX else "Library/LaunchAgents")
        self.directory.mkdir(parents=True, exist_ok=True)
        manager, self.domain, folders, _, _ = _catalog(self.adapter.read("svc_inventory_catalog"))
        assert manager == platform.system() and self.directory in folders, (manager, folders)
        self.store, self.updates = Store(self.root, folder / "work"), 0
        self.store.work.mkdir(mode=0o700)

    def _snapshot(self, on):
        files = {path.name: (path.read_bytes(), path.stat().st_mode & 0o777) for path in self.units.iterdir()}
        if not on:
            files["DORMANT"] = (f"{STEM}\n".encode(), 0o644)
        return {"installation": str(self.installation.directory), "data_root": str(self.root), "revision": REVISION,
                "supervision": {"manager": platform.system(), "domain": self.domain, "directory": str(self.directory)},
                "units": job_units(files, destination=self.units, scope="fleet", fleet=TEAM)}

    def update(self, before, now):
        """Prepare an update that takes the job's switch from `before` to `now`, and stop the job."""
        old, new = self._snapshot(before), self._snapshot(now)
        blobs = {unit["sha256"]: Path(unit["source"]).read_bytes() for unit in new["units"]}
        rendered = SimpleNamespace(
            data_root=self.root, revision=REVISION, effects={"units": new["units"]}, blob=blobs.__getitem__,
            changes=[SimpleNamespace(target=unit["source"], after={"sha256": unit["sha256"], "mode": unit["mode"]})
                     for unit in new["units"]])
        self.updates, self.config = self.updates + 1, new
        request = f"{self.updates:064x}"
        rows = services.bind_native_parking(services.freeze_service_intent(
            old, self.adapter, self.directory, candidate_snapshot=new, rendered=rendered), request)
        assert rows and all(row.get("switch") == ("on" if now else "off") for row in rows), rows
        self.store.save({"request_id": request, "phase": "restore", "quiet": {}, "scope": services.consumer_scope(rows),
                         "consumers": {row["target"]: {"intent": row} for row in rows}})
        for key in sorted(self.store.record["consumers"], reverse=True):  # a timer before its service
            services.quiesce_consumer(self.store, key, self.adapter)

    def finish(self):
        """Carry the switch out, or go on with it, as `host update continue` does."""
        off = any(item["intent"]["switch"] == "off" for item in self.store.record["consumers"].values())
        for key in sorted(self.store.record["consumers"], reverse=off):  # off, the timer goes first; on, its service
            if self.store.record["consumers"][key].get("restore") != "done":
                services.restore_consumer(self.store, key, self.adapter, self.config)
        done = self.store.load()
        done.update(phase="done", health_errors={}, maintenance=False, config_committed=True)
        services.retire_native_parking(self.store, done)
        assert not any((self.store.work / "native").glob("*")), "a parked definition is left"

    def cut_off(self):
        """Carry the switch out until the job's pause is about to end, and stop there."""
        def call(function, *args, **options):
            if function == "svc_activation_retire":
                raise Cut
            return self.call(function, *args, **options)
        self.adapter.call = call
        try:
            self.finish()
        except Cut:
            return
        finally:
            del self.adapter.call
        raise AssertionError("the switch was never cut off")

    def runs(self):
        path = self.root / "runs"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def files(self):
        return sorted(str(path.relative_to(self.directory)) for path in self.directory.rglob(f"{STEM}*"))

    def states(self):
        names = [f"{STEM}.timer", f"{STEM}.service"] if LINUX else [f"{STEM}.plist"]
        return [self.adapter.read("svc_inventory_state", self.directory / name,
                                  name if LINUX else f"{self.domain}/{STEM}").strip() for name in names]

    def assert_runs(self):
        seen, end = self.runs(), time.monotonic() + 90
        while self.runs() == seen:
            assert time.monotonic() < end, ("the job never ran", self.states(), self.files())
            time.sleep(1)
        if LINUX:
            assert self.states()[0] == "enabled loaded active", self.states()
            assert self.files() == [f"{STEM}.service", f"{STEM}.timer", f"timers.target.wants/{STEM}.timer"], self.files()
        else:
            assert self.states()[0].startswith("unchanged loaded "), self.states()
            assert self.files() == [f"{STEM}.plist"], self.files()

    def assert_gone(self):
        gone = ["not-found not-found inactive"] * 2 if LINUX else ["unchanged unloaded inactive"]
        assert self.states() == gone, self.states()
        assert self.files() == [], self.files()
        self.assert_quiet()

    def assert_quiet(self):
        seen = self.runs()
        time.sleep(25)  # more than two of the job's turns
        assert self.runs() == seen, "a job that is off still runs"


def restart_service_manager():
    """End this account's service manager and all that it keeps in memory, then start it, as a restart does."""
    units = [f"user@{os.getuid()}.service", f"user-runtime-dir@{os.getuid()}.service"]
    subprocess.run(["sudo", "systemctl", "stop", *units], check=True)
    subprocess.run(["sudo", "systemctl", "start", *reversed(units)], check=True)
    end = time.monotonic() + 60
    while subprocess.run(["systemctl", "--user", "is-active", "--quiet", "timers.target"]).returncode:
        assert time.monotonic() < end, "the service manager did not come back"
        time.sleep(1)


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("job-switch-canary: only for a machine of GitHub's own, which is thrown away afterwards")
    computer = Computer(Path(tempfile.mkdtemp(prefix="job-switch-")).resolve())
    try:
        check(computer)
    finally:
        if not LINUX:  # other tests of this Mac still run
            subprocess.run(["launchctl", "bootout", f"{computer.domain}/{STEM}"], capture_output=True)
            (computer.directory / f"{STEM}.plist").unlink(missing_ok=True)


def step(name):
    print(f"ok: {name}", flush=True)


def check(computer):
    computer.update(False, True)
    computer.finish()
    computer.assert_runs()
    step("turned on: installed, enabled and running")
    computer.update(True, False)
    computer.cut_off()
    assert computer.files() == [], computer.files()
    if LINUX:
        restart_service_manager()
    computer.assert_quiet()
    step("cut off while it was turned off" + (", and the service manager started again" if LINUX else "")
         + ": it does not come back")
    computer.finish()
    computer.assert_gone()
    step("the same update went on: nothing of the job is left")
    computer.update(False, True)
    computer.finish()
    computer.assert_runs()
    step("turned on again: installed, enabled and running")
    computer.update(True, False)
    computer.finish()
    computer.assert_gone()
    step("turned off without a cut: nothing of the job is left")


if __name__ == "__main__":
    main()
