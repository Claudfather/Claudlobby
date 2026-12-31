#!/usr/bin/env python3
"""Turn one timed job of a throwaway team on, off and on again on this machine's real service manager.

The updater's own steps run: it freezes what is installed, stops the job, and carries out the switch in the team's
file, through the Python supervisor and the real systemd or launchd, with unit files from the real composer. The job
itself is a command that writes one line. No team is installed, and no bot, Claude, account or network is used.

    on        the job is installed, enabled and runs
    off       cut off halfway, with only its pause left. On Linux the user's service manager then starts again, as
              after a restart of the computer (this needs sudo): the job does not come back. The same update goes on,
              and no timer, service, link or file is left
    on, off   once more, without a cut, and with a job whose last run failed

On Linux, nine things more that only a real systemd can show:

    the timers of four jobs, and then the jobs, are turned on, stopped and brought back in one go, as an update does it:
    no unit needs a turn of its own, no job runs in between, and no mask or hold is left
    two daily jobs with Persistent=true whose time passed while an update had them down do not run at once as they come
    back in one go
    a job whose files were deleted by hand while the link that enabled it stayed: turning it on is refused with the
    link's name, systemd lists the job until the link is gone and a daemon-reload is done, and then it can be turned on
    a daily job with Persistent=true that is turned on again does not run at once for a time that passed
    the same timer, started with its old stamp, does run at once: so the check before this one can fail
    four units are stopped at the same time by the pass that stops an update's bots, and each comes to its end
    a unit whose file was moved away reads as not found once systemd reads the units again: so that pass has to wait for
    each unit's mask before it goes on to the next
    four units that wait a few seconds more each, as those of a team's bots do, come up one after the other, and then
    together, as after an update: both times are printed
    a person's stop that meets the eight units of a team on their way up takes each down, also those that still wait for
    their start, and none comes up afterwards: the time is printed

For a machine that is thrown away afterwards, and no other: it writes to this account's own unit folder and restarts
its service manager. It refuses anywhere but on a machine of GitHub's own. Linux runs it in
.github/workflows/service-manager.yml, and a Mac in tests/test_macos_supervision.py.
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

from claudlobby import update_operation as operation, update_services as services  # noqa: E402
from claudlobby.composer import _write_timer_units  # noqa: E402
from claudlobby.config_units import job_units  # noqa: E402
from claudlobby.standalone.installation import Installation  # noqa: E402
from claudlobby.paths import Paths  # noqa: E402
from claudlobby.standalone.resources import PackageResources  # noqa: E402
from claudlobby.supervision import SupervisionSpec, render_systemd_unit  # noqa: E402
from claudlobby.supervision_inventory import Adapter, _catalog  # noqa: E402

TEAM, REVISION = "switch-canary", "a" * 40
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
    """A data folder with one team and one timed job, and this account's real service manager. `beside` names more jobs
    with the same schedule."""

    def __init__(self, folder, job, schedule, beside=(), **options):
        self.stem = f"com.{TEAM}.{job}"
        self.stems = [self.stem, *(f"com.{TEAM}.{name}" for name in beside)]
        self.installation = Installation(folder / "install", folder / "data")
        source, self.root = self.installation.source, self.installation.data_root
        ignore = shutil.ignore_patterns("__pycache__")
        for part in ("claudlobby", "library", "templates"):
            shutil.copytree(REPO / part, source / part, symlinks=True, ignore=ignore)
        self.installation.bin.mkdir()
        self.installation.cli.write_text('#!/bin/sh\necho ran >> "$CLAUDLOBBY_ROOT/runs"\n'
                                              'if [ -e "$CLAUDLOBBY_ROOT/slow" ]; then\n'
                                              "    trap 'until [ -e \"$CLAUDLOBBY_ROOT/end\" ]; do sleep 1; done; "
                                              "exit 0' TERM\n    sleep 600 & wait\nfi\n"
                                              '[ ! -e "$CLAUDLOBBY_ROOT/fail" ]\n')
        self.installation.cli.chmod(0o755)
        package = PackageResources(
            library=source / "library", voices=source / "library/voices", templates=source / "templates", seeds=source,
            native=self.installation.native, system_yaml=source / "claudlobby/system.yaml", artifact_id="",
            source_revision=REVISION, content_sha256="", installation=self.installation)
        self.adapter = Adapter(package)
        self.units = self.root / "runtime/_fleet-timers"
        self.units.mkdir(parents=True)
        team = self.root / "local" / TEAM
        team.mkdir(parents=True)
        for stem, name in zip(self.stems, (job, *beside)):
            _write_timer_units(self.units, stem, name, schedule, "$CLAUDLOBBY_NATIVE_DIR/connector-copies.sh",
                               "oneshot", TEAM, Paths(root=self.root, fleet_dir=team, package=package), **options)
        self.directory = Path.home() / (".config/systemd/user" if LINUX else "Library/LaunchAgents")
        self.directory.mkdir(parents=True, exist_ok=True)
        manager, self.domain, folders, _, _ = _catalog(self.adapter.catalog())
        assert manager == platform.system() and self.directory in folders, (manager, folders)
        self.store, self.updates = Store(self.root, folder / "work"), 0
        self.store.work.mkdir(mode=0o700)

    def _snapshot(self, on):
        files = {path.name: (path.read_bytes(), path.stat().st_mode & 0o777) for path in self.units.iterdir()}
        if not on:
            files["DORMANT"] = ("".join(f"{stem}\n" for stem in self.stems).encode(), 0o644)
        return {"installation": str(self.installation.directory), "data_root": str(self.root), "revision": REVISION,
                "supervision": {"manager": platform.system(), "domain": self.domain, "directory": str(self.directory)},
                "units": job_units(files, destination=self.units, scope="fleet", fleet=TEAM)}

    def update(self, before, now, together=False, in_one_go=False):
        """Prepare an update that takes the jobs' switch from `before` to `now`, and stop the jobs: one unit after the
        other, `together` as an update stops its bots, or `in_one_go` as it stops its timers and their jobs."""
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
        switched = None if before == now else "on" if now else "off"
        assert rows and all(row.get("switch") == switched for row in rows), rows
        self.store.save({"request_id": request, "phase": "restore", "quiet": {}, "scope": services.consumer_scope(rows),
                         "consumers": {row["target"]: {"intent": row} for row in rows}})
        keys = sorted(self.store.record["consumers"], key=lambda key: key.endswith(".service"))  # a timer goes first
        if in_one_go:
            for kind in (".timer", ".service"):
                alone = services.quiesce_together(self.store, [key for key in keys if key.endswith(kind)], self.adapter)
                assert not alone, ("these need a turn of their own", alone, user("show", "--property=Id,LoadState,ActiveState", *keys))
            return
        if together:
            for kind in (".timer", ".service"):
                operation._stop_together(self.store, [key for key in keys if key.endswith(kind)], self.adapter)
            return
        for key in keys:
            services.quiesce_consumer(self.store, key, self.adapter)

    def finish(self):
        """Carry the switch out, or go on with it, as `host update continue` does."""
        off = any(item["intent"].get("switch") == "off" for item in self.store.record["consumers"].values())
        # Off, the timers go first; on, the services.
        for key in sorted(self.store.record["consumers"], key=lambda key: key.endswith(".timer"), reverse=off):
            if self.store.record["consumers"][key].get("restore") != "done":
                services.restore_consumer(self.store, key, self.adapter, self.config)
        done = self.store.load()
        done.update(phase="done", health_errors={}, maintenance=False, config_committed=True)
        services.retire_native_parking(self.store, done)
        assert not any((self.store.work / "native").glob("*")), "a parked definition is left"

    def cut_off(self):
        """Carry the switch out until the job's pause is about to end, and stop there."""
        def cut(*args, **options):
            raise Cut
        self.adapter.activation_retire = cut
        try:
            self.finish()
        except Cut:
            return
        finally:
            del self.adapter.activation_retire
        raise AssertionError("the switch was never cut off")

    def runs(self):
        path = self.root / "runs"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def files(self):
        return sorted(str(path.relative_to(self.directory)) for path in self.directory.rglob(f"{self.stem}*"))

    def states(self):
        names = [f"{self.stem}.timer", f"{self.stem}.service"] if LINUX else [f"{self.stem}.plist"]
        return [str(self.adapter.unit_state(self.directory / name, name if LINUX else f"{self.domain}/{self.stem}"))
                for name in names]

    def assert_runs(self):
        seen, end = self.runs(), time.monotonic() + 90
        while self.runs() == seen:
            assert time.monotonic() < end, ("the job never ran", self.states(), self.files())
            time.sleep(1)
        if LINUX:
            assert self.states()[0] == "enabled loaded active", self.states()
            assert self.files() == [f"{self.stem}.service", f"{self.stem}.timer", f"timers.target.wants/{self.stem}.timer"], self.files()
        else:
            assert self.states()[0].startswith("unchanged loaded "), self.states()
            assert self.files() == [f"{self.stem}.plist"], self.files()

    def assert_gone(self):
        gone = ["not-found not-found inactive"] * 2 if LINUX else ["unchanged unloaded inactive"]
        assert self.states() == gone, self.states()
        assert self.files() == [], self.files()
        self.assert_quiet()

    def assert_quiet(self):
        seen = self.runs()
        time.sleep(45)  # two of the job's turns or more: systemd may take 20 seconds for one
        assert self.runs() == seen, "a job that is off still runs"


def _back_in_one_go(computer):
    """The jobs' services, then their timers. The seconds it took, and how often the jobs had run by then."""
    run, began = Path(os.environ["XDG_RUNTIME_DIR"]), time.monotonic()
    for turn in ([f"{stem}.{kind}" for stem in computer.stems] for kind in ("service", "timer")):
        services.restore_together(computer.store, turn, computer.adapter, computer.config)
        back = {key: computer.store.record["consumers"][key].get("restore") for key in turn}
        assert set(back.values()) == {"done"}, (
            "some need a turn of their own", back, user("show", "--property=Id,LoadState,ActiveState", *turn))
    took, ran = time.monotonic() - began, computer.runs()
    computer.finish()
    left = [path for stem in computer.stems for folder in ("systemd/user", "claudlobby-update-held-start")
            for path in (run / folder).rglob(f"{stem}.*")]
    assert left == [], left
    return took, ran


def check_in_one_go(computer):
    """As an update takes a computer's timers and their jobs down and brings them back (update_operation.py)."""
    computer.update(False, True, in_one_go=True)
    _back_in_one_go(computer)
    computer.assert_runs()
    step("the timers of four jobs, and the jobs, turned on in one go")
    began = time.monotonic()
    computer.update(True, True, in_one_go=True)
    down = time.monotonic() - began
    units = [f"{stem}.{kind}" for kind in ("timer", "service") for stem in computer.stems]
    states = user("show", "--property=LoadState,ActiveState", "--value", *units).split()
    assert states == ["masked", "inactive"] * 8, states
    computer.assert_quiet()
    before = computer.runs()
    up, ran = _back_in_one_go(computer)
    assert ran == before, "a job ran before the timers were back"
    computer.assert_runs()
    step(f"they went down in one go in {down:.1f} s, what is installed read again included, and came back in {up:.1f} s")
    switch(computer, False)
    computer.assert_gone()


def check_missed_times_in_one_go(computer):
    """Two daily jobs whose time passed while an update had them down. What an old stamp does without the hold is in
    `check_missed_time`."""
    long_ago = time.time() - 3 * 24 * 3600
    computer.update(False, True, in_one_go=True)
    _back_in_one_go(computer)
    computer.update(True, True, in_one_go=True)
    for stem in computer.stems:
        stamp = Path.home() / ".local/share/systemd/timers" / f"stamp-{stem}.timer"
        assert stamp.exists(), "systemd kept no stamp of the timer, so this check shows nothing"
        os.utime(stamp, (long_ago, long_ago))
    before = computer.runs()
    _back_in_one_go(computer)
    computer.assert_quiet()
    assert computer.runs() == before, "a daily job ran as catch-up"
    step("two daily jobs whose time passed while an update had them down did not run as they came back in one go")
    switch(computer, False)
    computer.assert_gone()


def restart_service_manager():
    """End this account's service manager and all that it keeps in memory, then start it, as a restart does."""
    units = [f"user@{os.getuid()}.service", f"user-runtime-dir@{os.getuid()}.service"]
    subprocess.run(["sudo", "systemctl", "stop", *units], check=True)
    subprocess.run(["sudo", "systemctl", "start", *reversed(units)], check=True)
    end = time.monotonic() + 60
    while subprocess.run(["systemctl", "--user", "is-active", "--quiet", "timers.target"]).returncode:
        assert time.monotonic() < end, "the service manager did not come back"
        time.sleep(1)


def user(*command):
    return subprocess.run(["systemctl", "--user", *command], check=True, capture_output=True, text=True).stdout


def step(name):
    print(f"ok: {name}", flush=True)


def switch(computer, on):
    computer.update(not on, on)
    computer.finish()


def check_switch(computer):
    switch(computer, True)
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
    (computer.root / "fail").touch()
    switch(computer, True)
    computer.assert_runs()
    if LINUX:
        end = time.monotonic() + 30
        while not computer.states()[1].endswith(" failed"):
            assert time.monotonic() < end, computer.states()
            time.sleep(0.2)
    step("turned on again: installed, enabled and running, and its run fails")
    switch(computer, False)
    computer.assert_gone()
    (computer.root / "fail").unlink()
    step("a job whose last run failed is turned off: nothing of it is left")


def check_leftover_link(computer):
    timer = f"{computer.stem}.timer"
    link = computer.directory / "timers.target.wants" / timer

    def listed():
        return timer in user("list-units", "--all", "--plain", "--no-legend", "--no-pager", timer)
    switch(computer, True)
    user("stop", timer)
    for kind in ("timer", "service"):
        (computer.directory / f"{computer.stem}.{kind}").unlink()
    user("daemon-reload")
    try:
        computer.update(False, True)
    except services.UpdateError as exc:
        assert f"Remove {link}, then run systemctl --user daemon-reload" in str(exc), exc
    else:
        raise AssertionError("a job with a link from its earlier install was turned on")
    link.unlink()
    assert listed(), "systemd forgot the job as soon as its link was gone, so the reload is not needed"
    user("daemon-reload")
    assert not listed(), "systemd still lists the job after the reload"
    switch(computer, True)
    computer.assert_runs()
    step("a link left from an earlier install is refused by name, and removing it and a reload clear it")
    switch(computer, False)
    computer.assert_gone()


def check_missed_time(computer):
    timer = f"{computer.stem}.timer"
    stamp = Path.home() / ".local/share/systemd/timers" / f"stamp-{timer}"
    long_ago = time.time() - 3 * 24 * 3600
    switch(computer, True)
    switch(computer, False)
    assert stamp.exists(), "systemd kept no stamp of the timer, so this check shows nothing"
    os.utime(stamp, (long_ago, long_ago))
    switch(computer, True)
    computer.assert_quiet()
    step("a daily job turned on again does not run at once for a time that passed")
    seen = computer.runs()
    user("stop", timer)
    os.utime(stamp, (long_ago, long_ago))
    user("start", timer)
    end = time.monotonic() + 90
    while computer.runs() == seen:
        assert time.monotonic() < end, "the old stamp did not make the job run, so the check before shows nothing"
        time.sleep(1)
    step("with its old stamp it would have")
    switch(computer, False)
    assert computer.files() == [], computer.files()


def check_stops_together(computer):
    names = [f"{stem}.service" for stem in computer.stems]
    (computer.root / "slow").touch()
    switch(computer, True)
    end = time.monotonic() + 90
    while user("show", "--property=ActiveState", "--value", *names).split() != ["activating"] * len(names):
        assert time.monotonic() < end, ("the jobs never ran side by side", computer.states())
        time.sleep(0.5)
    under_way, most = set(), 0

    pause = computer.adapter.activation_pause

    def track_pause(file, target, *args, **options):
        """No job ends before all of them were asked to stop: so this does not depend on how fast the machine is."""
        nonlocal most
        if target not in names:
            return pause(file, target, *args, **options)
        under_way.add(target)
        most = max(most, len(under_way))
        if most == len(names):
            (computer.root / "end").touch()
        try:
            return pause(file, target, *args, **options)
        finally:
            under_way.remove(target)

    computer.adapter.activation_pause = track_pause
    try:
        computer.update(True, False, together=True)
    finally:
        del computer.adapter.activation_pause
    assert most == len(names), f"no more than {most} of {len(names)} stops ever ran at the same time"
    computer.finish()
    (computer.root / "slow").unlink()
    left = [path.name for path in computer.directory.rglob(f"com.{TEAM}.*")]
    assert left == [], left
    states = user("show", "--property=LoadState,ActiveState", "--value", *names).split()
    assert states == ["not-found", "inactive"] * len(names), states
    step(f"{most} units stopped at the same time, and nothing of them is left")

    switch(computer, True)
    timer = computer.directory / f"{computer.stem}.timer"
    aside = computer.root / timer.name
    timer.rename(aside)
    before = computer.states()[0]
    user("daemon-reload")
    after = computer.states()[0]
    aside.rename(timer)
    user("daemon-reload")
    back = computer.states()[0]
    # A timer that waits for its next run has no unit to start while its file is away: systemd marks it as failed, also
    # after the file is back. An update does not pause a timer that had failed before.
    user("reset-failed", timer.name)
    assert before.split()[1] == "loaded" and after.split()[1] == "not-found", (before, after, back)
    step(f"a unit whose file was moved away reads as not found once systemd reads the units again (then: {back})")
    switch(computer, False)


def check_starts_together(computer):
    waits = {f"com.{TEAM}.bot{wait}.service": wait for wait in (0, 3, 6, 9)}  # as the composer sets them for four bots
    names = list(waits)
    for name, wait in waits.items():
        (computer.root / "bots" / name / "data").mkdir(parents=True)
        (computer.directory / name).write_text(
            f"[Service]\nExecStartPre=/bin/sleep {wait}\nExecStart=/bin/sleep 600\n[Install]\nWantedBy=default.target\n")
    user("daemon-reload")

    def states():
        return user("show", "--property=ActiveState", "--value", *names).split()

    def start(ask=False):
        """Start all as an update does. The seconds until the last one runs, and how each was after the last call."""
        user("enable", *names)
        user("stop", *names)
        began = time.monotonic()
        for name in names:
            folder = computer.root / "bots" / name
            outcome = computer.adapter.activation_resume(computer.directory / name, name, "enabled loaded active",
                                                         folder, "update", ask)
            assert outcome.returncode == 0, outcome
            assert "update" in (folder / "data/.start-cause").read_text(), name
        called = states()
        while states() != ["active"] * len(names):
            assert time.monotonic() - began < 60, states()
            time.sleep(0.2)
        return time.monotonic() - began, called
    try:
        one_by_one, called = start()
        assert called == ["active"] * len(names) and one_by_one >= sum(waits.values()), (called, one_by_one)
        together, called = start(True)
        assert "activating" in called and max(waits.values()) <= together < sum(waits.values()), (called, together)
        step(f"four units came up one after the other in {one_by_one:.1f} s, and together in {together:.1f} s")
    finally:
        user("disable", "--now", *names)
        for name in names:
            (computer.directory / name).unlink()
        user("daemon-reload")


def check_stop_meets_starts(computer):
    folder = computer.root / "up"
    units, marks, pids, tmpdir = (folder / name for name in ("units", "marks", "pids", "tmux"))
    for made in (units, marks, pids, tmpdir):
        made.mkdir(parents=True)
    # In place of start-bot.sh: it says that it ran and, as that does, ends with a process left running in its unit.
    # A unit that is active without any process has no answer to whether it hosts the caller, so no stop takes it.
    launcher = folder / "start"
    launcher.write_text('#!/bin/sh\ntouch "$1"\nsleep 600 &\necho $! > "$2"\n')
    launcher.chmod(0o755)
    bots = {}
    for number in range(8):  # each waits 3 seconds more than the one before, as the composer sets them
        label = f"com.{TEAM}.up{number}"
        bot = folder / label
        (bot / "data").mkdir(parents=True)
        source = units / f"{label}.service"
        source.write_text(render_systemd_unit(SupervisionSpec(
            label=label, description=label, bot_dir=bot, launcher=launcher,
            launcher_args=(str(marks / label), str(pids / label)), working_dir=bot, environment={}, launchd_environment_extra={},
            stop_command=f"xargs kill < {pids / label}", stop_post_command="",
            stdout_log=bot / "out.log", stderr_log=bot / "err.log"), boot_delay_s=3 * number))
        bots[label] = (source, computer.directory / source.name, source.name, bot)
    names = [target for _, _, target, _ in bots.values()]

    def states():
        return user("show", "--property=LoadState,ActiveState", "--value", *names).split()
    for unit in bots.values():
        outcome = computer.adapter.bot_enroll(*unit, "operator", True)
        assert outcome.returncode == 0, outcome
    began = time.monotonic()
    waiting = states().count("activating")
    assert waiting >= 4, ("too few units still waited for their start, so this check shows nothing", states())
    ran, stops = set(), []
    for label, unit in bots.items():
        pressed = time.monotonic()
        outcome = computer.adapter.bot_disenroll(*unit, label, tmpdir)
        assert outcome.returncode == 0, outcome
        stops.append(time.monotonic() - pressed)
        ran |= {label} if (marks / label).exists() else set()
    down = ["not-found", "inactive"] * len(bots)
    assert states() == down, states()
    while time.monotonic() < began + 3 * len(bots) + 5:  # past the moment at which the last would have started
        time.sleep(1)
    came = {path.name for path in marks.iterdir()} - ran
    assert not came and states() == down, (came, states())
    assert not [target for target in names if list(computer.directory.rglob(target))]
    step(f"a stop that met eight units on their way up, {waiting} still waiting for their start, had them all down in "
         f"{sum(stops):.1f} s, the slowest in {max(stops):.1f} s, and none came up afterwards")


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("job-switch-canary: only for a machine of GitHub's own, which is thrown away afterwards")
    folder = Path(tempfile.mkdtemp(prefix="job-switch-")).resolve()
    computer = Computer(folder / "often", "often", {"type": "interval", "seconds": 10, "startup": 1})
    try:
        check_switch(computer)
        if LINUX:
            check_leftover_link(computer)
            check_in_one_go(Computer(folder / "one-go", "one", {
                "type": "interval", "seconds": 10, "startup": 1}, beside=("two", "three", "four")))
            hour = (time.localtime().tm_hour + 12) % 24
            daily = {"type": "calendar", "expression": f"*-*-* {hour:02}:00:00"}
            check_missed_time(Computer(folder / "daily", "daily", daily, persistent=True))
            check_missed_times_in_one_go(Computer(folder / "dailies", "morning", daily, beside=("evening",), persistent=True))
            check_stops_together(Computer(folder / "several", "first", {
                "type": "interval", "seconds": 10, "startup": 1}, beside=("second", "third", "fourth")))
            check_starts_together(computer)
            check_stop_meets_starts(computer)
    finally:
        if not LINUX:  # other tests of this Mac still run
            subprocess.run(["launchctl", "bootout", f"{computer.domain}/{computer.stem}"], capture_output=True)
            (computer.directory / f"{computer.stem}.plist").unlink(missing_ok=True)


if __name__ == "__main__":
    main()
