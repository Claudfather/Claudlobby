"""The notice of a restart during a host update is one of this computer's jobs.

It is on by default and switched off in this host's own settings, like the others. The end of an update puts its
unit in or takes it away, so off means that the unit is gone and stays gone."""
import json
import os
import plistlib
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import (composer, config_staging, git_update as updater, host_job_operations, nothing_to_do, update_entry,
                        update_operation)
from claudlobby.standalone import update_job
from claudlobby.standalone.supervisor import ExecStart, JobEffect, PropertyRead, SupervisorRefused, UnitState
from claudlobby.__main__ import main
from claudlobby.config import load_all_host_jobs, load_host_jobs
from claudlobby.config_plan import PlanError
from claudlobby.git_update import UpdateError
from claudlobby.paths import Paths
from claudlobby.supervision_inventory import Adapter
from tests.package_fixtures import git_package, source_package
from tests.test_package_resources import _source_installation
from tests.test_plane_owner_start import Consent, _computer, _start

JOB = "update-restart-notice"


@pytest.fixture
def settings(tmp_path, monkeypatch):
    """This host's own settings: write the fields of its jobs into them."""
    path = tmp_path / "host-override.yaml"
    monkeypatch.setenv("CLAUDLOBBY_HOST_SYSTEM_YAML", str(path))
    return lambda **jobs: path.write_text(json.dumps({"host": {"jobs": {
        name.replace("_", "-"): fields for name, fields in jobs.items()}}}))


# --- the setting ------------------------------------------------------------------------


def test_it_is_on_by_default_and_the_composer_makes_no_unit_of_it(tmp_path, settings):
    assert update_job.restart_notice_on(load_all_host_jobs())
    assert set(load_all_host_jobs()) - set(load_host_jobs()) == {JOB}
    (tmp_path / "root").mkdir()
    composed = composer.compose_host_timers(Paths(root=tmp_path / "root", package=git_package(tmp_path / "root")))
    names = [path.name for path in composed.iterdir()]
    assert names and not [name for name in names if "restart-notice" in name]


def test_one_field_switches_it_off_like_any_other_job(settings, capsys, tmp_path):
    def asked(*words):
        assert main(["--root", str(tmp_path), "host", "job", *words]) == 0
        return capsys.readouterr().out

    assert f"{JOB}\tenroll=true\n" in asked("list")
    settings(update_restart_notice={"enroll": False})
    assert not update_job.restart_notice_on(load_all_host_jobs())
    assert f"{JOB}\tenroll=false" in asked("list")
    assert f"host.jobs.{JOB}.enroll" in asked("show", JOB)


@pytest.mark.parametrize("jobs, said", [
    ({JOB: {"enroll": True, "script": "other.sh"}}, "has one setting, enroll"),
    ({JOB: {"unit": "service"}}, "has one setting, enroll"),
    ({"plane-daemon": {"unit": "updater"}}, "no other job can become one"),
    ({JOB: {"enroll": "false"}}, "must be true or false")])
def test_its_unit_has_no_other_setting_and_no_other_job_becomes_one(settings, jobs, said):
    settings(**jobs)
    with pytest.raises(RuntimeError, match=said):
        load_all_host_jobs()


def test_nobody_starts_it_by_hand(tmp_path):
    current = SimpleNamespace(installation=SimpleNamespace(data_root=tmp_path))
    with pytest.raises(host_job_operations.HostJobError, match="runs by itself when the computer starts"):
        host_job_operations._bind_git_job(current, JOB)


# --- its unit ---------------------------------------------------------------------------


class Computer:
    """A Linux user manager using the systemd adapter and a simulated systemctl on either OS."""

    def __init__(self, root, monkeypatch, installation=None):
        from claudlobby.standalone.supervisor_systemd import Systemd
        monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd)
        self.installation, self.units = installation or _source_installation(root), root / "units"
        self.updater = self.installation.bin / "claudlobby-update"
        if installation is None:
            self.updater.write_text("#!/bin/sh\nexit 0\n")
            self.updater.chmod(0o755)
        self.units.mkdir()
        self.log, self.broken = root / "told", root / "broken"
        self.job = update_job.update_job_definition(
            self.installation, manager="Linux", domain="", install_directory=self.units,
            word=update_job.RESTART_NOTICE)
        self.wanted = self.units / "default.target.wants" / self.job.target
        self.adapter = Adapter(source_package(), runner=self._run)

    def _run(self, command, **kwargs):
        assert command[:2] == ["systemctl", "--user"]
        with self.log.open("a") as log:
            print(*command[1:], file=log)
        if self.broken.exists():
            return subprocess.CompletedProcess(command, 1, "", "")
        if command[2] == "enable":
            self.wanted.parent.mkdir(exist_ok=True)
            self.wanted.unlink(missing_ok=True)
            self.wanted.symlink_to(self.units / command[3])
        elif command[2] == "disable":
            (self.wanted.parent / command[4]).unlink(missing_ok=True)
        return subprocess.CompletedProcess(command, 0, "", "")

    def set_restart_notice(self, file, target, *, on):
        return self.adapter.set_restart_notice(file, target, on=on)

    def catalog(self):
        return f"manager\tLinux\ndirectory\t{self.units}\n"

    def update_job_exec(self, file, target):
        return ExecStart(str(self.updater), (str(self.updater), self.job.word), False)

    def unit_state(self, file, target):
        if not self.job.installed.exists():
            return UnitState("not-found", "not-found", "inactive")
        return UnitState("enabled" if self.wanted.is_symlink() else "disabled", "loaded", "inactive")

    def properties(self, target):
        assert target == self.job.target
        there = self.job.installed.is_file()
        enrollment = "enabled" if self.wanted.is_symlink() else "disabled"
        argv = [str(self.updater), self.job.word]
        props = "\n".join(f"{key}={value}" for key, value in {
            "Id": self.job.target, "LoadState": "loaded" if there else "not-found", "ActiveState": "inactive",
            "UnitFileState": enrollment if there else "", "FragmentPath": self.job.installed if there else "",
            "DropInPaths": "", "NeedDaemonReload": "no", "Triggers": "", "TriggeredBy": "",
            "WorkingDirectory": self.installation.directory if there else "", "Environment": "",
            "ExecStart": f"{{ path={argv[0]} ; argv[]={' '.join(argv)} ; }}" if there else ""}.items())

        return PropertyRead(0, props, "")

    def set(self, on):
        return update_job.set_restart_notice(self.installation, self, self.units, on=on)

    def observe(self):
        return update_job.observe_restart_notice(self.installation, self, self.units)

    def told(self):
        """What the service manager was told since the last look."""
        said = self.log.read_text().splitlines() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return said

    def files(self):
        """Every file of its name, in the service manager's folder and beside the installation's programs."""
        return [path for folder in (self.units, self.installation.bin) for path in folder.glob(self.job.target)]


@pytest.fixture
def computer(tmp_path, monkeypatch):
    return Computer(tmp_path, monkeypatch)


def test_on_puts_the_unit_in_for_the_next_start_of_the_computer(computer):
    assert computer.set(True) == "in place"
    assert computer.files() == [computer.job.installed], "installers know no such file beside the two programs"
    assert computer.job.installed.read_bytes() == computer.job.content
    assert computer.wanted.is_symlink()
    assert computer.told() == ["--user daemon-reload", f"--user enable {computer.job.target}"], "it starts nothing"
    before = [path.stat().st_ino for path in computer.files()]
    assert computer.set(True) == "in place"
    assert [path.stat().st_ino for path in computer.files()] == before, "a second update writes nothing anew"
    assert computer.told() == []


@pytest.mark.parametrize("on", [True, False])
def test_a_cut_after_writing_the_file_leaves_a_disabled_unit_to_reconcile(computer, on):
    assert computer.observe() is False
    update_job._publish_missing(computer.job.installed, computer.job.content)
    assert computer.observe() is None and not computer.wanted.is_symlink() and computer.told() == []
    computer.set(on)
    assert computer.observe() is on and computer.job.installed.exists() is on
    assert computer.wanted.is_symlink() is on


@pytest.mark.parametrize("on", [True, False])
def test_lost_reply_after_the_native_change_never_repeats_it(computer, monkeypatch, on):
    computer.set(not on)
    computer.told()
    change = computer.set_restart_notice

    def lose_reply(*args, **kwargs):
        assert change(*args, **kwargs).outcome == ("enabled" if on else "removed")
        return JobEffect(True, None)

    with monkeypatch.context() as patch:
        patch.setattr(computer, "set_restart_notice", lose_reply)
        with pytest.raises(UpdateError, match="outcome unknown"):
            computer.set(on)
    assert computer.told() and computer.observe() is on
    assert computer.set(on) == ("in place" if on else "off")
    assert computer.told() == []


@pytest.mark.parametrize("on", [True, False])
def test_an_acknowledgement_without_the_effect_is_incomplete(computer, monkeypatch, on):
    computer.set(not on)
    acknowledged = JobEffect(True, "enabled" if on else "removed")
    monkeypatch.setattr(computer, "set_restart_notice", lambda *_args, **_kwargs: acknowledged)
    with pytest.raises(UpdateError, match="did not reach"):
        computer.set(on)
    assert computer.observe() is (None if on else True)


@pytest.mark.parametrize("on", [True, False])
def test_software_never_repairs_late_notice_drift(computer, on):
    computer.set(not on)
    computer.told()
    with pytest.raises(UpdateError, match="enrollment changed"):
        update_job.set_restart_notice(computer.installation, computer, computer.units, on=on, preserve=True)
    assert computer.told() == [] and computer.observe() is not on


@pytest.mark.parametrize("state", ["enabled-runtime", "enabled"])
def test_unproved_or_changing_enablement_never_licenses_removal(computer, monkeypatch, state):
    update_job._publish_missing(computer.job.installed, computer.job.content)
    properties = computer.properties

    def conflicting(target):
        answer = properties(target)
        return answer._replace(stdout=answer.stdout.replace("disabled", state))

    monkeypatch.setattr(computer, "properties", conflicting)
    if state == "enabled-runtime":
        monkeypatch.setattr(computer, "unit_state", lambda *_: UnitState(state, "loaded", "inactive"))
    with pytest.raises(UpdateError, match="enablement"):
        computer.set(False)
    assert computer.files() and computer.told() == []


def test_a_missing_file_does_not_prove_the_job_is_gone(computer, monkeypatch):
    monkeypatch.setattr(computer, "unit_state", lambda *_: UnitState("enabled", "loaded", "inactive"))
    with pytest.raises(UpdateError, match="absence"):
        computer.set(False)
    assert computer.told() == []


def test_launchd_needs_the_right_loaded_registration_and_no_disabled_override(computer, monkeypatch):
    from tests.test_supervision_inventory import observed_print

    domain = f"gui/{os.getuid()}"
    job = update_job.update_job_definition(computer.installation, manager="Darwin", domain=domain,
                                           install_directory=computer.units, word=update_job.RESTART_NOTICE)
    update_job._publish_missing(job.installed, job.content)
    source = {**plistlib.loads(job.content), "EnvironmentVariables": {}}
    listing = f"manager\tDarwin\ndomain\t{domain}\ndirectory\t{computer.units}\nPID\tStatus\tLabel\n"
    disabled = {}
    state = UnitState("unchanged", "unloaded", "inactive")
    monkeypatch.setattr(computer, "catalog", lambda: listing)
    monkeypatch.setattr(computer, "disabled", lambda _: disabled, raising=False)
    monkeypatch.setattr(computer, "unit_state", lambda *_: state)
    assert computer.observe() is None
    listing += f"-\t0\t{job.installed.stem}\n"
    state = UnitState("unchanged", "loaded", "inactive")
    printed = observed_print(job.target, source, job.installed, active=False).replace("gui/501 [", domain + " [")
    monkeypatch.setattr(computer, "properties", lambda _: PropertyRead(0, printed, ""))
    assert computer.observe() is True
    printed = printed.replace(job.word, "_run")
    with pytest.raises(UpdateError, match="verified"):
        computer.set(False)
    disabled[job.installed.stem] = "disabled"
    with pytest.raises(UpdateError, match="disabled native override"):
        computer.set(True)
    assert job.installed.read_bytes() == job.content and computer.told() == []


def test_off_takes_the_unit_away_and_a_later_update_leaves_it_away(computer):
    computer.set(True)
    computer.told()
    assert computer.set(False) == "off"
    assert not computer.files() and not computer.wanted.is_symlink()
    assert computer.told() == [f"--user disable --now {computer.job.target}", "--user daemon-reload"]
    assert computer.set(False) == "off"
    assert not computer.files() and computer.told() == []
    assert computer.set(True) == "in place", "and it can be switched on again"


@pytest.mark.parametrize("on", [True, False])
def test_another_file_under_its_name_is_refused_and_stays(computer, on):
    path = computer.job.installed
    path.write_bytes(computer.job.content.replace(b"_restart-notice", b"_run"))
    path.chmod(0o644)
    with pytest.raises(UpdateError, match="differs from the fixed installation job"):
        computer.set(on)
    assert b"_run" in path.read_bytes() and computer.told() == []


def test_what_the_service_manager_refused_is_done_by_the_next_update(computer):
    computer.broken.touch()
    with pytest.raises(UpdateError, match="refused or outcome unknown"):
        computer.set(True)
    computer.broken.unlink()
    assert computer.set(True) == "in place" and computer.wanted.is_symlink()
    computer.broken.touch()
    with pytest.raises(UpdateError, match="refused or outcome unknown"):
        computer.set(False)
    assert computer.files(), "a unit that may still be known keeps its file"
    computer.broken.unlink()
    assert computer.set(False) == "off" and not computer.files()


@pytest.mark.parametrize("on", [False, True])
def test_its_verbs_touch_no_other_unit(computer, tmp_path, on):
    own = update_job.update_job_definition(computer.installation, manager="Linux", domain="",
                                           install_directory=computer.units)
    own.installed.write_bytes(own.content)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_bytes(computer.job.content)
    computer.job.installed.symlink_to(elsewhere)
    for job in (own, computer.job):
        with pytest.raises(SupervisorRefused):
            computer.set_restart_notice(job.installed, job.target, on=on)
        assert job.installed.exists()
    assert computer.told() == []


@pytest.mark.parametrize("manager,loaded", [("Linux", False), ("Darwin", False), ("Darwin", True)])
def test_restart_notice_matches_the_recorded_manager_calls(tmp_path, monkeypatch, manager, loaded):
    import sys
    from tests.test_supervisor_same_result import FIXTURE, GUI, setup_manager, trace

    records = json.loads((FIXTURE / "restart-notice.json").read_text())
    label = "com.claudlobby.update.restart.0123456789abcdef"
    file = tmp_path / (label + (".service" if manager == "Linux" else ".plist"))
    file.write_text("fixture")
    if manager == "Linux":
        target = file.name
        state = {"daemon-reload": "", "enable": "", "disable": ""}
    else:
        target = f"gui/501/{label}"
        listing = "PID Status Label\n" + (f"- 0 {label}\n" if loaded else "")
        state = {**GUI, "list": listing, "bootstrap": "", "bootout": ""}
    monkeypatch.setattr(sys, "platform", manager.lower())
    monkeypatch.setenv("PATH", str(tmp_path))
    adapter = Adapter(source_package())
    for on in (True, False):
        setup_manager(tmp_path, state)
        expected = records[f"{manager}-{loaded}-{on}"]
        result = adapter.set_restart_notice(file, target, on=on)
        assert expected["status"] == 0 and result.outcome == expected["stdout"].strip()
        assert file.exists() == expected["file_present"] == on
        assert [[word.replace(str(tmp_path), "{root}") for word in cmd] for cmd in trace(tmp_path)] == expected["argv"]


# --- the update that carries it out -----------------------------------------------------


@pytest.mark.parametrize("on", [True, False])
def test_an_update_reads_the_setting_when_it_prepares_and_acts_on_it_at_its_end(computer, settings, monkeypatch, on):
    monkeypatch.setattr(update_entry, "_render_paths", lambda *args: [])
    render = config_staging.render_git_configuration
    package = git_package(computer.installation.data_root)

    def change_after_render(*args, **options):
        rendered = render(*args, **options)
        settings(update_restart_notice={"enroll": not on})
        return rendered

    monkeypatch.setattr(config_staging, "render_git_configuration", change_after_render)
    computer.set(not on)
    settings(update_restart_notice={"enroll": on})
    record, saved = {"before": package.source_revision, "target": package.source_revision,
                     "native_install_directory": str(computer.units), "health_errors": {}}, []
    store = SimpleNamespace(root=computer.installation.data_root, installation=computer.installation,
                            save=lambda kept: saved.append(json.loads(json.dumps(kept))))
    update_entry._render_candidate(store, record, package)
    assert saved[-1]["restart_notice"] == {"on": on}
    update_operation._finish(store, record, computer)
    assert saved[-1]["restart_notice"] == {"on": on, "job": "in place" if on else "off"}
    assert len(computer.files()) == on


def test_a_failure_at_the_end_is_on_the_record_and_the_update_goes_on(computer):
    computer.broken.touch()
    record, saved = {"native_install_directory": str(computer.units), "health_errors": {},
                     "restart_notice": {"on": True}}, []
    store = SimpleNamespace(installation=computer.installation, save=lambda kept: saved.append(json.dumps(kept)))
    update_operation._finish(store, record, computer)
    assert record["phase"] == "done"
    assert record["restart_notice"]["on"] is True
    assert record["restart_notice"]["job"].startswith("failed: ") and saved


def test_an_update_prepared_before_there_was_such_a_job_leaves_it_alone(computer):
    record, saved = {"native_install_directory": str(computer.units), "health_errors": {}}, []
    update_operation._finish(SimpleNamespace(installation=computer.installation, save=saved.append), record, computer)
    assert saved == [record] and record["phase"] == "done" and "restart_notice" not in record
    assert not computer.files() and computer.told() == []


@pytest.fixture
def down(monkeypatch):
    """The units that do not come back at the end of an update, as long as they are in here."""
    restore, names = update_operation.restore_consumer, set()

    def some(store, key, *args, **options):
        if key in names:
            raise RuntimeError("synthetic")
        return restore(store, key, *args, **options)
    monkeypatch.setattr(update_operation, "restore_consumer", some)
    return names


MONITOR = "claudlobby-disk-monitor.timer"


def _set_up(tmp_path, monkeypatch):
    """A computer whose first start was approved, the unit of the notice that its card names, and that start's ID."""
    case, paths = _computer(tmp_path, monkeypatch, owner="off", real_job=True)
    consent = Consent()
    _state, ids = _start(case, paths, consent)
    return case, Path(consent.calls[0][1]["restart_notice_job"]), ids["request_id"]


def _go_on(case, request):
    updater.apply_or_continue(case.installation, expected_request_id=request)
    return case.run_job()


def test_a_first_start_that_left_something_down_gets_the_notice_only_once_it_is_up(tmp_path, monkeypatch, down):
    """Such a start can be started over, which knows only the units that its record names."""
    case, notice, request = _set_up(tmp_path, monkeypatch)
    down.add(MONITOR)
    record = case.run_job()
    assert record["phase"] == "done" and list(record["health_errors"]) == [MONITOR]
    assert not notice.exists() and record["restart_notice"] == {"on": True}
    down.clear()
    record = _go_on(case, request)
    assert record["health_errors"] == {} and record["restart_notice"] == {"on": True, "job": "in place"}
    assert notice.is_file()


@pytest.mark.parametrize("first, then", [(True, False), (False, True)], ids=["switched off", "switched on"])
def test_an_update_that_left_a_unit_down_leaves_the_notice_as_it_was(tmp_path, monkeypatch, down, first, then):
    case, notice, _request = _set_up(tmp_path, monkeypatch)
    switched = "host:\n  jobs:\n    plane-owner:\n      enroll: false\n    update-restart-notice:\n      enroll: {}\n".format

    def update(**asked):
        updater.apply_or_continue(case.installation, **asked)
        return case.run_job()
    case.run_job()
    case.settings.write_text(switched(str(first).lower()))
    update(target=case.add_target("One"))
    assert notice.exists() is first
    case.settings.write_text(switched(str(then).lower()))
    down.add(MONITOR)
    record = update(target=case.add_target("Two"))
    assert record["phase"] == "done" and record["health_errors"] and record["restart_notice"] == {"on": then}
    assert notice.exists() is first
    down.clear()
    record = _go_on(case, record["request_id"])
    assert record["health_errors"] == {} and notice.exists() is then


@pytest.mark.parametrize("marked", [False, True], ids=["as written now", "marked for its own recovery"])
@pytest.mark.parametrize("how, said", [("cut", "the update was cut off before that"), ("failed", "the system gave no answer")])
def test_a_failed_notice_needs_only_the_original_request_before_a_new_update(tmp_path, monkeypatch, capsys, how, said, marked):
    """Restoration stands. Reconcile just the notice before replacing either form of the old record."""
    from tests.test_update_promotion import _settings_command
    case, notice, _request = _set_up(tmp_path, monkeypatch)
    if marked:
        path = case.root / "state/update.json"
        path.write_text(json.dumps({**json.loads(path.read_bytes()), "notice_recovery": True}))
    else:
        assert "notice_recovery" not in updater.read_update(case.installation)

    class Cut(BaseException):
        pass

    def fails(*_args, **_options):
        raise Cut if how == "cut" else UpdateError(said)
    with monkeypatch.context() as patch:
        patch.setattr(update_job, "set_restart_notice", fails)
        with pytest.raises(Cut) if how == "cut" else nullcontext():
            case.run_job()
    record = updater.read_update(case.installation)
    assert updater.healthy_done(record) and not notice.exists()
    remark = updater._restart_notice_failed(record)
    assert f"could not be put in: {said}" in remark
    assert f"host update continue --expected-request {_request}" in remark
    assert _left_to_do(case.installation) == f"The last update could not put {JOB} in."
    assert updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending"
    dispatches = list(case.dispatches)
    target = case.add_target()
    with pytest.raises(UpdateError, match="previous update outcome unverified"):
        updater.apply_or_continue(case.installation, target=target)
    assert updater.read_update(case.installation) == record and not notice.exists()
    code, recovered = _settings_command(case, monkeypatch, capsys, "host", "update", "continue", "--expected-request", _request)
    assert code == 0 and recovered["dispatch"] == "notice_completed"
    assert updater.read_update(case.installation)["request_id"] == _request
    assert case.dispatches == dispatches and notice.is_file()
    assert _left_to_do(case.installation) is None
    updater.apply_or_continue(case.installation, target=target)
    assert case.run_job()["restart_notice"]["job"] == "in place" and notice.is_file()
    assert _left_to_do(case.installation) is None


def _unreadable_once(monkeypatch):
    """The next look at the notice's job fails. The one after it answers."""
    observe, left = update_job._observe, ["updater native state changed during observation"]

    def once(job, *args, **options):
        if job.word == update_job.RESTART_NOTICE and left:
            raise UpdateError(left.pop())
        return observe(job, *args, **options)
    monkeypatch.setattr(update_job, "_observe", once)


@pytest.mark.parametrize("how", ["one look at its job fails", "its unit was changed by hand"])
def test_an_update_starts_although_the_last_ones_notice_cannot_be_verified(tmp_path, monkeypatch, how):
    """An ordinary update doesn't need the proof of what the last one published."""
    case, notice, _request = _set_up(tmp_path, monkeypatch)
    last = case.run_job()
    assert updater.healthy_done(last) and last["restart_notice"]["job"] == "in place"
    target = case.add_target()
    changed = how == "its unit was changed by hand"
    if changed:
        notice.write_bytes(notice.read_bytes() + b"# by hand\n")
    else:
        _unreadable_once(monkeypatch)
    updater.apply_or_continue(case.installation, target=target)
    request = updater.read_update(case.installation)["request_id"]
    replaced = json.loads(updater.replaced_record(updater.UpdateStore(case.installation), request).read_bytes())
    assert replaced["request_id"] == last["request_id"] and updater.healthy_done(replaced)
    assert "stage_error" not in replaced and "retired_basis" not in replaced
    done = case.run_job()
    assert done["request_id"] == request and done["target"] == target and updater.healthy_done(done)
    assert (done["restart_notice"]["job"] == "in place") is not changed
    if changed:
        assert "differs from the fixed installation job" in updater._restart_notice_failed(done)
        assert notice.read_bytes().endswith(b"# by hand\n"), "it is left as it is"


def test_a_request_that_needs_the_proof_is_refused_without_it(tmp_path, monkeypatch):
    case, _notice, _request = _set_up(tmp_path, monkeypatch)
    last = case.run_job()
    _unreadable_once(monkeypatch)
    with updater.UpdateStore(case.installation) as store:
        with pytest.raises(UpdateError, match="changed during observation"):
            update_entry._retire_completed_render(store, case.native, require_basis="software")
        assert store.load() == last and (store.work / "render").is_dir()
        update_entry._retire_completed_render(store, case.native, require_basis="software")
        assert store.load()["retired_basis"]["request_id"] == last["request_id"]


def test_a_render_that_cannot_be_retired_still_stops_the_next_update(tmp_path, monkeypatch):
    case, _notice, _request = _set_up(tmp_path, monkeypatch)
    last = case.run_job()
    with updater.UpdateStore(case.installation) as store:
        (store.work / "render/render.json").write_text("{}")
        with pytest.raises(PlanError, match="pending render"):
            update_entry._retire_completed_render(store, case.native)
        assert store.load() == last and (store.work / "render").is_dir()


def _left_to_do(installation):
    return nothing_to_do._restart_notice(SimpleNamespace(package=SimpleNamespace(installation=installation)))


CHANGED = f"The setting of {JOB} changed since the last update."


@pytest.mark.parametrize("on, last, said", [
    (True, {"on": True, "job": "in place"}, None), (False, {"on": False, "job": "off"}, None),
    (True, {"on": False, "job": "off"}, CHANGED), (False, {"on": True, "job": "in place"}, CHANGED),
    (True, {"on": True, "job": "failed: made up"}, f"The last update could not put {JOB} in."),
    (False, {"on": False, "job": "failed: made up"}, f"The last update could not take {JOB} away."),
    (True, {"on": True}, f"The last update could not put {JOB} in."), (True, None, None)])
def test_only_a_job_that_is_as_it_should_be_is_nothing_to_do(settings, monkeypatch, on, last, said):
    settings(update_restart_notice={"enroll": on})
    record = {} if last is None else {"restart_notice": last}
    monkeypatch.setattr(nothing_to_do, "read_update", lambda _installation: record)
    assert _left_to_do(None) == said


def test_a_refused_change_does_not_make_an_update_for_the_notice(settings, monkeypatch):
    """It came to no end that could act on the job, and its record tells only what the setting was then."""
    settings()
    monkeypatch.setattr(nothing_to_do, "read_update",
                        lambda _installation: {"mission_refused": True, "restart_notice": {"on": True}})
    assert _left_to_do(None) is None
