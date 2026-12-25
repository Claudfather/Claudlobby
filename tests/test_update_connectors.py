"""A managed update installs the connector copies its new version needs before it stops any bot.

The computer is tests/no_team_start.py's, with two teams. The connectors stage runs as a computer
runs it, `update_entry.main` in a process of its own, with this checkout's code; `npm` is a stand-in
beside the installed command, first on the jobs' PATH, that lays out a package, fails, or never ends,
by the package's name.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import plistlib
import re
import signal
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from claudlobby import git_update as updater
from claudlobby.config_plan import read_rendered
from claudlobby.git_update import UpdateError, UpdateStore, read_update
from tests.no_team_start import Case, nobody_reads
from tests.test_update_addition import _start

REPO = Path(__file__).resolve().parents[1]
_real_stage = updater._application_stage

#: update_entry.main, told where the candidate checkout is and which interpreter it prepared.
STAGE = f"""
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, {str(REPO)!r})
from claudlobby import update_entry
from claudlobby.standalone import resources
from claudlobby.git_update import read_update
from tests.package_fixtures import source_package
update_entry.__file__ = sys.argv[1] + "/claudlobby/update_entry.py"
update_entry.sys = SimpleNamespace(executable=sys.argv[2] + "/env/bin/python", stderr=sys.stderr)
resources.get_resources = lambda *, installation, checkout, limit: replace(
    source_package(), installation=installation, artifact_id="", source_revision=read_update(installation)["target"])
""" + updater._STAGE_IMPORT[updater._STAGE_IMPORT.index("try:\n"):]
_RUNS = "    code=update_entry.main(sys.argv[2:])\n"


def _stage(before="", after=""):
    """Keep the stage's preflight and inject failures around its work."""
    assert STAGE.count(_RUNS) == 1
    stage = STAGE.replace("try:\n", before + "try:\n", 1)
    return stage.replace(_RUNS, _RUNS + f"    {after}\n") if after else stage


NPM = """#!/bin/bash
# npm install --prefix DIR ... SPEC
spec="${@: -1}"
echo "$spec ${npm_config_registry:-}" >> "@BASE@/calls"
echo "$PATH" > "@BASE@/path"
case "$spec" in
    bad@*) echo "npm error code E404" >&2; exit 1 ;;
    bytes@*) printf 'npm error caf\\351 closed\\n' >&2; exit 1 ;;
    says@*) echo "npm error 401 GET ${npm_config_registry}says" >&2
            echo "npm error //registry.example/:_authToken=made-up-1 //registry.example/:_password=made-up-2" >&2; exit 1 ;;
    stuck@*) [ -e "@BASE@/stuck" ] || { sleep 300 & echo "$$ $! $PPID" > "@BASE@/stuck"; wait; } ;;
    slow@*) sleep 1 ;;
    moves@*) mkdir -p "@HOME@/.claude" && echo "{}" > "@HOME@/.claude/settings.json" ;;
esac
mkdir -p "$3/node_modules/${spec%@*}"
printf '{"bin": "index.js"}' > "$3/node_modules/${spec%@*}/package.json"
printf '#!/usr/bin/env node\\n' > "$3/node_modules/${spec%@*}/index.js"
"""


class Computer:
    """Teams `alpha` and `beta`, whose servers start from the npm packages each names."""

    def __init__(self, tmp_path, monkeypatch, **teams):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        # The new teams' registry scan runs at publication, as a first install's does.
        monkeypatch.delenv("PLANE_EMIT_DISABLED", raising=False)
        monkeypatch.setattr(updater, "_STAGE_IMPORT", STAGE)
        self.case = Case(tmp_path, monkeypatch)
        self.root, self.base = self.case.root, tmp_path / "npm"
        self.base.mkdir()
        self.npm = self.case.installation.cli.parent / "npm"
        self.npm.write_text(NPM.replace("@BASE@", str(self.base)).replace("@HOME@", str(home)))
        self.npm.chmod(0o755)
        monkeypatch.setenv("PATH", f"{self.npm.parent}:{os.environ['PATH']}")  # never the real npm
        monkeypatch.setattr(updater, "_application_stage", self.stage)
        monkeypatch.setattr(updater, "_STAGE_POLL", 0.05)
        self.case.start()
        for name, packages in teams.items():
            self.declare(name, packages)
        _start(self.case, {str(self.root / f"local/{name}/fleet.yaml"): self.fleet(name, packages)
                           for name, packages in teams.items()})
        assert self.case.run_job()["phase"] == "done"
        self.case.trace.clear()
        (self.base / "calls").unlink(missing_ok=True)

    def stage(self, store, stage, **options):
        if stage != "connectors":
            return self.case.stage(store, stage, **options)
        self.case.trace.append(stage)
        return _real_stage(store, stage, source=options["source"], python=Path(sys.executable))

    @staticmethod
    def fleet(name, packages):
        return (f"fleet:\n  name: {name}\n  manager: lead\n  service_prefix: com.{name}\n  bots:\n    lead:\n"
                f"      expertise: [orchestration]\n      mcp: [{', '.join(packages)}]\n").encode()

    def declare(self, name, packages, version="1.0.0"):
        """The team's own fragments: one npm server for each package."""
        library = self.root / f"local/{name}/library/mcp"
        library.mkdir(parents=True, exist_ok=True)
        for package in packages:
            (library / f"{package}.json").write_text(json.dumps(
                {"_resolve_as_of": "2026-05-09",
                 package: {"command": "npx", "args": ["-y", f"{package}@{version}"]}}))

    def update(self, message="Later source"):
        return updater.apply_or_continue(self.case.installation, target=self.case.add_target(message))["update"]

    def calls(self):
        return (self.base / "calls").read_text().splitlines() if (self.base / "calls").exists() else []

    def copy(self, package, version="1.0.0"):
        return self.root / f"state/mcp/npm/2026-05-09/{package}@{version}"


def _label(package, version="1.0.0"):
    return f"{package}@{version} as of 2026-05-09"


def _doctor(computer, name="alpha"):
    from claudlobby.context import load_context
    from claudlobby.doctor import DoctorReport, check_mcp_launch
    from claudlobby.paths import Paths
    paths = Paths(computer.root, package=computer.case.package(computer.case.target),
                  fleet_dir=computer.root / f"local/{name}")
    report = DoctorReport()
    check_mcp_launch(load_context(paths).fleet, paths, report)
    return [check for check in report.checks if check.name == "mcp-launch"]


def _gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_a_copy_that_fails_is_named_and_the_rest_install_before_any_bot_stops(tmp_path, monkeypatch, capsys):
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    computer.declare("alpha", ["good", "bad", "later"], "2.0.0")
    manifest = computer.root / "local/alpha/fleet.yaml"
    manifest.write_bytes(computer.fleet("alpha", ["good", "bad", "later"]))
    record = computer.update()
    # Everything below was done before the job that stops the bots ran.
    assert record["phase"] == "quiesce" and record["consumers"]
    why = "npm install exited 1: npm error code E404"
    assert record["connectors"] == {_label("bad", "2.0.0"): why, _label("good", "2.0.0"): "installed",
                                    _label("later", "2.0.0"): "installed"}
    assert computer.copy("good", "2.0.0").is_dir() and computer.copy("later", "2.0.0").is_dir()
    assert "stage_error" not in record
    assert f"update: connector copy {_label('bad', '2.0.0')}: {why}" in capsys.readouterr().err
    # The render that is published was made after the downloads.
    assert computer.case.trace == ["authorize", "retire-render", "render", "connectors", "retire-render", "render",
                                   "prepare"]
    done = computer.case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert updater.status_view(done)["update"]["connectors"] == record["connectors"]
    [check] = _doctor(computer)
    assert check.status == "warn"
    assert f"{_label('bad', '2.0.0')}: the last update: {why}" in check.detail
    assert "good" not in check.detail and "connector-copies" in check.detail


def test_an_update_with_every_copy_there_downloads_and_renders_nothing_again(tmp_path, monkeypatch, capsys):
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    capsys.readouterr()  # the first team's own
    record = computer.update()
    assert record["connectors"] == {_label("good"): "present"} and computer.calls() == []
    assert computer.case.trace == ["authorize", "retire-render", "render", "connectors", "prepare"]
    assert "connector cop" not in capsys.readouterr().err
    computer.case.run_job()
    [check] = _doctor(computer)
    assert check.status == "pass"


def test_an_installer_that_never_ends_is_stopped_whole_and_the_copies_after_it_install(tmp_path, monkeypatch, capsys):
    """The stage limit is reached once, by the stuck copy alone; npm and the script it started are gone."""
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    computer.declare("alpha", ["good", "stuck", "z-last"], "2.0.0")
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", ["good", "stuck", "z-last"]))
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 4)
    record = computer.update()
    assert record["connectors"] == {
        _label("good", "2.0.0"): "installed", _label("z-last", "2.0.0"): "installed",
        _label("stuck", "2.0.0"): "interrupted: no result within 4 s; the stage process was stopped"}
    assert record["phase"] == "quiesce" and "stage_error" not in record
    assert computer.case.trace.count("connectors") == 2
    for pid in map(int, (computer.base / "stuck").read_text().split()):
        assert _gone(pid), "part of the stuck install outlived its stage"
    # The stuck copy and the last one, or all three when `good` was still installing.
    assert re.search("update: connector copies still to install: [23]; every bot keeps running", capsys.readouterr().err)
    assert computer.case.run_job()["phase"] == "done"


def test_an_update_whose_output_nobody_reads_goes_on(tmp_path, monkeypatch):
    """Both lines `apply` prints, how many copies are left and why one is missing, find a closed pipe."""
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    computer.declare("alpha", ["bad", "slow"], "2.0.0")
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", ["bad", "slow"]))
    with nobody_reads():
        record = computer.update()
    assert record["phase"] == "quiesce" and record["connectors"] == {
        _label("bad", "2.0.0"): "npm install exited 1: npm error code E404", _label("slow", "2.0.0"): "installed"}
    assert computer.case.run_job()["phase"] == "done"


def test_a_stage_killed_alone_leaves_nothing_running_and_the_copy_installs_next_time(tmp_path, monkeypatch):
    """Such as by the system when memory runs out: its installer is stopped with it, and the folder it was
    building in goes at the next install beside it."""
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    computer.declare("alpha", ["stuck", "z-last"], "2.0.0")
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", ["stuck", "z-last"]))
    stuck = computer.base / "stuck"

    def kill():
        deadline = time.monotonic() + 60
        while not (stuck.exists() and stuck.read_text().endswith("\n")) and time.monotonic() < deadline:
            time.sleep(0.05)
        os.kill(int(stuck.read_text().split()[2]), signal.SIGKILL)

    killer = threading.Thread(target=kill)
    killer.start()
    record = computer.update()
    killer.join()
    for pid in map(int, stuck.read_text().split()):
        assert _gone(pid), "part of the install outlived its stage"
    assert record["phase"] == "quiesce" and record["connectors"] == {
        _label("stuck", "2.0.0"): "application stage connectors refused (exit -9): no application error detail",
        _label("z-last", "2.0.0"): "installed"}
    copies = computer.copy("stuck", "2.0.0").parent
    assert sorted(path.name for path in copies.iterdir()) == ["good@1.0.0", "z-last@2.0.0"]
    assert computer.case.run_job()["phase"] == "done"
    assert computer.update("Latest source")["connectors"] == {
        _label("stuck", "2.0.0"): "installed", _label("z-last", "2.0.0"): "present"}


def test_a_copy_s_reason_is_redacted_wherever_it_goes_and_readable_in_any_encoding(tmp_path, monkeypatch, capsys):
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    names = ["bytes", "later", "says"]
    computer.declare("alpha", names, "2.0.0")
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", names))
    (computer.root / "local/alpha/.env").write_text(
        "npm_config_registry=https://team:made-up-0@registry.example.invalid/\n")
    record = computer.update()
    said = ("npm install exited 1: npm error 401 GET https://[redacted]@registry.example.invalid/says; npm error "
            "//registry.example/:_authToken=[redacted] //registry.example/:_password=[redacted]")
    assert record["connectors"] == {
        _label("bytes", "2.0.0"): "npm install exited 1: npm error caf\ufffd closed",
        _label("later", "2.0.0"): "installed", _label("says", "2.0.0"): said}
    assert "https://team:made-up-0@" in "".join(computer.calls()), "npm was not given the team's registry"
    printed = capsys.readouterr().err
    assert f"update: connector copy {_label('says', '2.0.0')}: {said}" in printed
    computer.case.run_job()
    [check] = _doctor(computer)
    assert said in check.detail
    for text in (printed, check.detail, (computer.root / "state/update.json").read_text(),
                 json.dumps(updater.status_view(read_update(computer.case.installation)))):
        assert "made-up" not in text


def test_a_browser_set_up_mac_s_stage_finds_npm_on_the_daily_job_s_path(tmp_path, monkeypatch):
    """That computer's updater gives its stages the managed tools' own PATH, which holds no npm. The daily
    job's units, launchd's and systemd's, carry the PATH the stage takes, and doctor's cache check looks there."""
    from claudlobby import composer, doctor
    from claudlobby.standalone import installation as policy
    from claudlobby.paths import Paths
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    computer.declare("alpha", ["later"])
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", ["later"]))
    home = Path(os.environ["HOME"])
    tools = home / ".local/share/claudlobby-browser/runtime/profile"
    profile = SimpleNamespace(home=home, root=tools, bin=tools / "bin", python=Path(sys.executable).resolve(),
                              tmux=tools / "tmux", git_exec_path=tools / "git", ca_bundle=tools / "ca.pem")
    fixed = policy._darwin_runtime()
    fixed._verify_profile = lambda _profile: None  # its files are not there; the values are the code's own
    managed = fixed.environment(profile)
    assert managed["PATH"] == f"{tools}/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    asked = []
    with monkeypatch.context() as patch:
        patch.setattr(platform, "system", lambda: "Darwin")
        patch.setattr(policy, "managed_browser_environment", lambda _installation: managed)
        paths = Paths(computer.root, package=computer.case.package(computer.case.target))
        expected = composer._scheduler_tool_path(paths)
        composer._write_timer_units(tmp_path, "alpha.connector-copies", "connector-copies",
                                    {"type": "interval", "seconds": 60, "startup": 10},
                                    "$CLAUDLOBBY_CLI _connector-copies-tick", "oneshot", "alpha", paths)
        patch.setattr(doctor.subprocess, "run", lambda _argv, **options: asked.append(options["env"]["PATH"])
                      or SimpleNamespace(returncode=0))
        doctor.check_npx_cache(paths, doctor.DoctorReport())
    assert asked == [expected]
    unit = plistlib.loads((tmp_path / "alpha.connector-copies.plist").read_bytes())
    assert unit["EnvironmentVariables"]["PATH"] == expected
    assert f"PATH={expected}" in (tmp_path / "alpha.connector-copies.service").read_text()

    def stage(store, name, **options):
        with monkeypatch.context() as patch:
            if name == "connectors":
                patch.setattr(policy, "managed_browser_runtime", lambda _installation: profile)
                patch.setattr(policy, "managed_browser_environment", lambda _installation: managed)
            return computer.stage(store, name, **options)

    monkeypatch.setattr(updater, "_application_stage", stage)
    monkeypatch.setattr(updater, "_STAGE_IMPORT", _stage(before=(
        "import os, platform\nfrom claudlobby.standalone import installation\n"
        f"assert os.environ['PATH'] == {managed['PATH']!r}\n"
        "platform.system = lambda: 'Darwin'\n"
        f"installation.managed_browser_environment = lambda _installation: {managed!r}\n")))
    assert computer.update()["connectors"] == {_label("later"): "installed"}
    assert (computer.base / "path").read_text().strip() == expected


@pytest.mark.parametrize("ending", ["hangs", "crashes"])
def test_a_stage_that_did_its_work_and_lost_its_reply_reads_as_done(tmp_path, monkeypatch, capsys, ending):
    """Its rows say what it did. Nothing of the lost reply stays, in this update's record or after it."""
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    computer.declare("alpha", ["good", "later"], "2.0.0")
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", ["good", "later"]))
    lost = {"hangs": "import time; time.sleep(300)", "crashes": "import os; os._exit(9)"}[ending]
    monkeypatch.setattr(updater, "_STAGE_IMPORT", _stage(after=lost))
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 4)
    record = computer.update()
    assert record["connectors"] == {_label("good", "2.0.0"): "installed", _label("later", "2.0.0"): "installed"}
    assert computer.case.trace.count("connectors") == 1 and "stage_error" not in record
    assert "connector copy" not in capsys.readouterr().err
    done = computer.case.run_job()
    assert done["phase"] == "done" and "stage_error" not in done
    assert updater.apply_or_continue(computer.case.installation)["dispatch"] == "nothing_pending"


def _killed(when):
    """A stage whose process is killed once, at `when`: after a copy landed and before that was saved,
    or after it was saved and before the next one began."""
    patch = {"landed": """
install = mcp_direct.install_copy
def killed(*args):
    result = install(*args)
    if not flag.exists():
        flag.touch(); os.kill(os.getpid(), 9)
    return result
mcp_direct.install_copy = killed
""", "between": """
from claudlobby.git_update import UpdateStore
save = UpdateStore.save
def killed(store, record):
    save(store, record)
    if "installed" in (record.get("connectors") or {}).values():
        os.kill(os.getpid(), 9)
UpdateStore.save = killed
"""}[when]
    return _stage(before="import os\nfrom claudlobby import mcp_direct\n"
                         "from claudlobby.standalone.installation import read_installation\n"
                         "flag = read_installation(Path(sys.argv[2])).data_root / 'killed'\n" + patch)


def test_a_copy_that_landed_just_before_its_stage_died_is_not_called_missing(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    computer.declare("alpha", ["good", "later"], "2.0.0")
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", ["good", "later"]))
    monkeypatch.setattr(updater, "_STAGE_IMPORT", _killed("landed"))
    record = computer.update()
    assert record["connectors"] == {_label("good", "2.0.0"): "installed", _label("later", "2.0.0"): "installed"}
    assert len(computer.calls()) == 2, "a finished copy was installed again"


def test_a_stage_that_dies_between_copies_names_the_ones_it_never_reached(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    computer.declare("alpha", ["good", "later"], "2.0.0")
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", ["good", "later"]))
    monkeypatch.setattr(updater, "_STAGE_IMPORT", _killed("between"))
    record = computer.update()
    assert record["phase"] == "quiesce" and record["connectors"] == {
        _label("good", "2.0.0"): "installed",
        _label("later", "2.0.0"): "application stage connectors refused (exit -9): no application error detail"}


def test_finished_copies_count_as_progress(tmp_path, monkeypatch):
    """Four copies that take longer than the limit together, and less than it each, all install."""
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    names = ["a", "b", "c", "d"]
    computer.declare("alpha", names, "2.0.0")
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", names))
    npm = computer.npm
    npm.write_text(npm.read_text().replace('case "$spec" in', 'sleep 1.5\ncase "$spec" in', 1))
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 5)
    assert set(computer.update()["connectors"].values()) == {"installed"}
    assert computer.case.trace.count("connectors") == 1


def test_an_input_that_changes_during_a_download_is_rendered_again(tmp_path, monkeypatch):
    """A download can outlast a file the render read, here the bot's account settings; prepare refuses a render
    whose inputs changed."""
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    computer.declare("alpha", ["moves"])
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", ["moves"]))
    settings = Path.home() / ".claude/settings.json"
    assert not settings.exists()
    record = computer.update()
    assert settings.read_text() == "{}\n"
    assert record["phase"] == "quiesce" and record["connectors"] == {_label("moves"): "installed"}
    assert str(settings) in read_rendered(computer.root, record["config_fingerprint"]).inputs


def test_a_target_without_the_stage_updates_and_says_so(tmp_path, monkeypatch):
    """Going back to a release older than the stage: its entry refuses the name, as argparse does."""
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    monkeypatch.setattr(updater, "_STAGE_IMPORT", (
        "import argparse, sys\nparser = argparse.ArgumentParser(prog='update_entry token=made-up')\n"
        "parser.add_argument('installation'); parser.add_argument('stage', choices=['render', 'prepare'])\n"
        "parser.parse_args(sys.argv[2:4])\n"))
    record = computer.update()
    assert record["phase"] == "quiesce" and "stage_error" not in record
    assert list(record["connectors"]) == ["step"]
    assert record["connectors"]["step"].startswith("application stage connectors refused (exit 2): ")
    assert "invalid choice: 'connectors'" in record["connectors"]["step"]
    assert "token=[redacted]" in record["connectors"]["step"]
    assert "no update operation" not in record["connectors"]["step"]
    assert computer.case.run_job()["phase"] == "done"


def test_a_stage_s_last_words_are_redacted_before_they_are_cut(tmp_path, monkeypatch):
    """The 500 characters kept end inside the address, just before what marks its password."""
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    monkeypatch.setattr(updater, "_STAGE_IMPORT",
                        f"raise SystemExit({'x ' * 240 + 'https://team:made-up-0@registry.example.invalid/'!r})")
    record = computer.update()
    assert record["phase"] == "quiesce"
    assert record["connectors"]["step"].endswith("x https://[redacted]@r")


def test_continuing_an_interrupted_update_installs_no_copy_twice(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    computer.declare("alpha", ["good", "later"], "2.0.0")
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", ["good", "later"]))
    target = computer.case.add_target()
    with monkeypatch.context() as patch:
        def stopped(*_args, **_kwargs):
            raise InterruptedError("the terminal closed")
        patch.setattr(updater, "prepare_application_operation", stopped)
        with pytest.raises(InterruptedError):
            updater.apply_or_continue(computer.case.installation, target=target)
    assert len(computer.calls()) == 2
    record = updater.apply_or_continue(computer.case.installation)["update"]
    assert record["phase"] == "quiesce" and len(computer.calls()) == 2
    assert record["connectors"] == {_label("good", "2.0.0"): "present", _label("later", "2.0.0"): "present"}


def test_two_teams_share_a_copy_and_neither_reads_the_other_s_settings(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch, alpha=["good"], beta=["good"])
    for name in ("alpha", "beta"):
        computer.declare(name, ["shared", f"{name}-own"])
        (computer.root / f"local/{name}/fleet.yaml").write_bytes(computer.fleet(name, ["shared", f"{name}-own"]))
    (computer.root / "local/alpha/.env").write_text("npm_config_registry=https://alpha.example.invalid/\n")
    record = computer.update()
    assert set(record["connectors"].values()) == {"installed"} and len(record["connectors"]) == 3
    assert sorted(computer.calls()) == ["alpha-own@1.0.0 https://alpha.example.invalid/", "beta-own@1.0.0 ",
                                        "shared@1.0.0 https://alpha.example.invalid/"]


@pytest.mark.parametrize("ending", [signal.SIGKILL, signal.SIGTERM, signal.SIGHUP], ids=lambda ending: ending.name)
def test_a_stuck_install_ends_with_the_updater_and_continue_finishes(tmp_path, monkeypatch, ending):
    """A signal, such as a closed terminal's, ends the updater alone: its stage leads a group of its own.
    The stage holds the update lock for as long as it outlives the updater, so no other update runs beside it."""
    computer = Computer(tmp_path, monkeypatch, alpha=["good"])
    computer.declare("alpha", ["stuck"])
    (computer.root / "local/alpha/fleet.yaml").write_bytes(computer.fleet("alpha", ["stuck"]))
    target = computer.case.add_target()
    child = os.fork()
    if child == 0:
        try:
            if ending != signal.SIGKILL:
                signal.signal(ending, signal.SIG_DFL)  # whatever the test's own runner set
            updater.apply_or_continue(computer.case.installation, target=target)
        finally:
            os._exit(1)
    stuck, deadline = computer.base / "stuck", time.monotonic() + 60
    while not (stuck.exists() and stuck.read_text().endswith("\n")) and time.monotonic() < deadline:
        time.sleep(0.05)
    pids = [int(pid) for pid in stuck.read_text().split()]
    os.kill(pids[2], signal.SIGSTOP)  # hold the stage still, to look while it outlives the updater
    os.kill(child, ending)
    assert os.WTERMSIG(os.waitpid(child, 0)[1]) == ending
    with pytest.raises(UpdateError, match="another"), UpdateStore(computer.case.installation):
        pass
    os.kill(pids[2], signal.SIGCONT)
    deadline = time.monotonic() + 15
    while not all(map(_gone, pids)) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert all(map(_gone, pids))
    assert read_update(computer.case.installation)["connectors"] == {_label("stuck"): "installing"}
    record = updater.apply_or_continue(computer.case.installation)["update"]
    assert record["phase"] == "quiesce" and record["connectors"] == {_label("stuck"): "installed"}
    assert computer.case.run_job()["phase"] == "done"
