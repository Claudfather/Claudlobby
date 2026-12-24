"""A team's timed job follows its switch in the team's file: off stops it, on starts it (Linux and Mac).

The updater, its records and the unit files are real; the user manager is a stand-in. That a job removed by hand stays
removed is in tests/test_update_services.py.
"""
import base64
from copy import deepcopy
import hashlib
import os
from pathlib import Path
import plistlib
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import git_update as updater, update_services as services
from tests.test_update_connectors import Computer
from tests.test_update_services import NATIVE, Store, UnitStates, _runtime_bash, intent

SHIPS_ON, SHIPS_OFF = "connector-copies", "weekly-worker-restart"
GONE = "not-found not-found inactive"


@pytest.fixture
def computer(tmp_path, monkeypatch):
    return Computer(tmp_path, monkeypatch, alpha=["good"])


def _switch(computer, job, on):
    manifest = computer.root / "local/alpha/fleet.yaml"
    team = yaml.safe_load(manifest.read_text())
    team["fleet"]["defaults"] = {"jobs": {job: {"enroll": on}}}
    manifest.write_text(yaml.safe_dump(team, sort_keys=False))


def _units(computer, job):
    """What the user manager says of the job's timer and service, and every file or link that names them."""
    folder, name = computer.case.directory, f"com.alpha.{job}"
    states = {unit: computer.case.native.state(folder / unit, unit) for unit in (f"{name}.timer", f"{name}.service")}
    return list(states.values()), sorted(str(path.relative_to(folder)) for path in folder.rglob(f"{name}.*"))


def _runs(computer, job):
    states, files = _units(computer, job)
    return states[0] == "enabled loaded active" and files == [
        f"com.alpha.{job}.service", f"com.alpha.{job}.timer", f"timers.target.wants/com.alpha.{job}.timer"]


def _said(computer):
    return updater.switched_words(updater.read_update(computer.case.installation))


def test_a_job_switched_off_is_gone_and_one_switched_on_runs(computer, capsys, monkeypatch):
    stamp = Path(os.environ["HOME"], f".local/share/systemd/timers/stamp-com.alpha.{SHIPS_ON}.timer")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert _runs(computer, SHIPS_ON)
    _switch(computer, SHIPS_ON, False)
    capsys.readouterr()
    computer.update()
    turns_off = ("This update turns off the timed job connector-copies of team alpha: it is off in the team's settings. "
                 "To have it on, set enroll: true for it in the team's file and update again.")
    assert f"update: {turns_off}" in capsys.readouterr().err and _runs(computer, SHIPS_ON)
    done = computer.case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert _units(computer, SHIPS_ON) == ([GONE, GONE], [])
    assert _said(computer) == turns_off.replace("turns off", "turned off")
    assert updater._status(computer.case.installation, "status")["jobs"] == {"message": _said(computer)}
    # The next update has nothing to do for it, and leaves it off.
    computer.update("One more")
    assert computer.case.run_job()["phase"] == "done"
    assert _units(computer, SHIPS_ON) == ([GONE, GONE], []) and _said(computer) == ""
    # On again: it counts from now, so what systemd kept of its last run must not make it run at once.
    stamp.parent.mkdir(parents=True)
    stamp.touch()
    _switch(computer, SHIPS_ON, True)
    computer.update("On again")
    assert _said(computer) == "This update turns on the timed job connector-copies of team alpha."
    done = computer.case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert _runs(computer, SHIPS_ON) and not stamp.exists()
    assert _said(computer) == "This update turned on the timed job connector-copies of team alpha."


def test_a_job_that_ships_off_and_is_switched_on_runs_after_the_update(computer):
    assert _units(computer, SHIPS_OFF) == ([GONE, GONE], [])
    _switch(computer, SHIPS_OFF, True)
    computer.update()
    done = computer.case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {} and _runs(computer, SHIPS_OFF)


def _own(computer, sweep=None, slots=None):
    """Give team alpha this `sweep:`, and its lead these briefing slots. None takes either out of the file."""
    manifest = computer.root / "local/alpha/fleet.yaml"
    fleet = yaml.safe_load(manifest.read_text())
    for holder, name, value in ((fleet["fleet"], "sweep", sweep),
                                (fleet["fleet"]["bots"]["lead"], "briefing", slots and {"slots": slots})):
        holder.pop(name, None)
        if value is not None:
            holder[name] = value
    manifest.write_text(yaml.safe_dump(fleet, sort_keys=False))


SWEEP, BRIEFING = "code-audit-sweep", "briefing-lead-evening"
EVENING = {"morning": "*-*-* 08:30:00", "evening": "*-*-* 18:30:00"}


def test_the_sweep_and_a_briefing_slot_that_the_teams_file_turns_off_are_gone(computer):
    on = {"owner_bot": "lead", "repos": ["o/a"]}
    _own(computer, on, EVENING)
    computer.update("On")
    done = computer.case.run_job()
    assert done["health_errors"] == {} and _runs(computer, SWEEP) and _runs(computer, BRIEFING)
    assert "This update turned on the timed job code-audit-sweep of team alpha." in _said(computer)
    _own(computer, {**on, "enabled": False}, {"morning": EVENING["morning"]})
    computer.update("Off")
    done = computer.case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert _units(computer, SWEEP) == _units(computer, BRIEFING) == ([GONE, GONE], [])
    assert _runs(computer, "briefing-lead-morning") and _runs(computer, SHIPS_ON)
    assert _said(computer) == (
        "This update turned off the timed job briefing-lead-evening of team alpha: it is off in the team's settings. "
        "To have it on, add its slot to the bot's briefing in the team's file and update again. "
        "This update turned off the timed job code-audit-sweep of team alpha: it is off in the team's settings. "
        "To have it on, turn on sweep in the team's file and update again.")
    _own(computer, on)  # and the bot's last briefing slot goes
    link = computer.case.directory / f"timers.target.wants/com.alpha.{SWEEP}.timer"
    link.symlink_to(computer.case.directory / f"com.alpha.{SWEEP}.timer")  # of an install removed by hand
    with pytest.raises(updater.UpdateError, match=f"Remove {link}, run systemctl --user daemon-reload"):
        computer.update("On again")
    link.unlink()
    updater.apply_or_continue(computer.case.installation)
    assert computer.case.run_job()["health_errors"] == {} and _runs(computer, SWEEP)
    assert _units(computer, "briefing-lead-morning") == ([GONE, GONE], [])
    # What the update says goes by the same field as for the other jobs, a job that the computer keeps off included.
    record = updater.read_update(computer.case.installation)
    record["consumers"][f"com.alpha.{SWEEP}.timer"]["intent"]["enabled"] = False
    assert (f"Once the update is done, to have it run: systemctl --user enable --now com.alpha.{SWEEP}.timer."
            in updater.switched_words(record))


class _Cut(BaseException):
    """The computer stops here."""


def test_a_restart_in_the_middle_of_turning_a_job_off_does_not_bring_it_back(computer):
    """Cut off with nothing left but the pause of its timer, then again with nothing left but that of its service."""
    _switch(computer, SHIPS_ON, False)
    computer.update()
    native, call = computer.case.native, computer.case.native.call
    for kind in ("timer", "service"):
        def cut(function, *args, **options):
            if function == "svc_activation_retire" and args[1].endswith(kind):
                raise _Cut
            return call(function, *args, **options)
        native.call = cut
        with pytest.raises(_Cut):
            computer.case.run_job()
        # The restart takes every runtime mask. Only what is on disk could start the job now.
        native.states = {unit: state for unit, state in native.states.items() if "masked" not in state}
        assert _units(computer, SHIPS_ON) == ([GONE, GONE], [])
    native.call = call
    done = computer.case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert _units(computer, SHIPS_ON) == ([GONE, GONE], [])


def test_a_job_that_cannot_be_turned_off_is_named_and_everything_else_is_back(computer):
    _switch(computer, SHIPS_ON, False)
    computer.update()
    native, call = computer.case.native, computer.case.native.call

    def refuse(function, *args, **options):
        if function == "svc_activation_retire":
            return SimpleNamespace(returncode=3, stdout="", stderr="")
        return call(function, *args, **options)
    native.call = refuse
    done = computer.case.run_job()
    job = [f"com.alpha.{SHIPS_ON}.{kind}" for kind in ("service", "timer")]
    assert done["phase"] == "done" and sorted(done["health_errors"]) == job
    assert all(item["restore"] == "done" for key, item in done["consumers"].items() if key not in job)
    assert updater.unhealthy_words(done) == (
        "The timed job connector-copies of team alpha may still run until this computer restarts: turning it off "
        f"failed (its files are gone, but the system still holds {job[0]}). "
        "Everything else is back, with the other checks and alerts. "
        "Put that right, then run: claudlobby host update continue")
    assert _said(computer) == ""
    native.call = call
    updater.apply_or_continue(computer.case.installation)
    done = computer.case.run_job()
    assert done["health_errors"] == {} and _units(computer, SHIPS_ON) == ([GONE, GONE], [])


def _row(tmp_path, name, *, manager="Linux", state=GONE, **fields):
    folder = tmp_path / name
    folder.mkdir()
    row = intent(folder)
    installed = folder / name
    Path(row["installed"][0]["path"]).rename(installed)
    row["installed"][0].update(path=str(installed), resolved=str(installed))
    row.update(target=f"gui/501/{installed.stem}" if manager == "Darwin" else name, manager=manager, scheduled=True,
               saved_native=state, restore_native=state)
    row["declaration"].update(source=str(tmp_path / "generated" / name), scope="fleet", fleet="alpha", bot=None)
    row.update(fields)
    return row


@pytest.mark.parametrize("generated", [True, False], ids=["enroll", "sweep"])
def test_a_paused_job_that_is_switched_off_leaves_nothing_to_come_back(tmp_path, generated):
    name, masked = "com.alpha.job.timer", "masked-runtime masked inactive"
    row = _row(tmp_path, name, state=masked)
    installed = Path(row["installed"][0]["path"])
    installed.unlink()
    wants = installed.parent / "timers.target.wants"
    wants.mkdir()
    (wants / name).symlink_to(installed)
    row.update(installed=[], preserved_mask={"installed_path": str(installed)})
    unit = {"platform": "Linux", "source": row["declaration"]["source"]}
    rows = [row]
    services._follow_switches(rows, {"units": [{**unit, "enroll": True}]}, {"units": [{**unit, "enroll": False}] * generated},
                              None, installed.parent, {}, set(), "Linux")
    assert rows[0]["switch"] == "off"
    store, native = Store(tmp_path, rows[0]), UnitStates({name: masked})
    assert services.restore_consumer(store, name, native, {})["outcome"] == "turned off"
    assert not os.path.lexists(wants / name)
    assert [function for function, _ in native.calls] == ["svc_activation_retire"]


@pytest.mark.parametrize("paused", [True, False])
def test_a_switch_moves_a_whole_job_or_nothing(tmp_path, monkeypatch, paused):
    """Turned on while half of it is paused, no half of a job starts."""
    timer, service = (_row(tmp_path, f"com.alpha.job.{kind}", installed=[]) for kind in ("timer", "service"))
    if paused:
        timer["preserved_mask"] = {"installed_path": "of its pause"}
    rows = [timer, service]
    units = [{"platform": "Linux", "source": row["declaration"]["source"]} for row in rows]
    monkeypatch.setattr(services, "_freeze_added", lambda *args: {"kind": "added", "source": args[3]})
    before, now = ({"units": [{**unit, "enroll": on} for unit in units]} for on in (False, True))
    staged = {unit["source"]: (unit["source"], None, None) for unit in units}
    services._follow_switches(rows, before, now, None, tmp_path, staged, set(), "Linux")
    assert [(row.get("kind"), row.get("switch")) for row in rows] == (
        [(None, "paused"), (None, None)] if paused else [("added", "on")] * 2)


def test_a_switch_to_on_says_what_on_this_computer_holds_the_job_back(tmp_path):
    row = _row(tmp_path, "com.alpha.job.timer", state="disabled loaded inactive")
    unit = {"platform": "Linux", "source": row["declaration"]["source"]}
    before, now = ({"units": [{**unit, "enroll": on}]} for on in (False, True))
    folder = Path(row["installed"][0]["path"]).parent
    services._follow_switches([row], before, now, None, folder, {}, set(), "Linux")
    assert updater.switched_words(Store(tmp_path, row).record) == (
        "The team's file now turns on the timed job job of team alpha, but it is switched off on this computer, and "
        "the update leaves it that way. Once the update is done, to have it run: systemctl --user enable --now com.alpha.job.timer.")
    # Its files were deleted by hand, and the link that enabled it was not: said before anything stops.
    link = folder / "timers.target.wants/com.alpha.job.timer"
    link.parent.mkdir()
    link.symlink_to(folder / "com.alpha.job.timer")
    row["installed"] = []
    with pytest.raises(services.UpdateError, match=f"Remove {link}, run systemctl --user "
                       "daemon-reload, then run claudlobby host update continue"):
        services._follow_switches([row], before, now, None, folder, {}, set(), "Linux")


@pytest.mark.parametrize("restarted", [True, False])
def test_a_mac_unloads_and_removes_a_job_switched_off(tmp_path, restarted):
    row = _row(tmp_path, "com.alpha.job.plist", manager="Darwin", state="unchanged loaded inactive", switch="off")
    installed, target = Path(row["installed"][0]["path"]), row["target"]
    native = UnitStates({target: "unchanged loaded inactive" if restarted else "unchanged unloaded inactive"})
    store = Store(tmp_path, row)
    assert services.restore_consumer(store, target, native, {})["restore"] == "done"
    assert not installed.exists()
    changes = [function for function, _ in native.calls if function != "svc_inventory_state"]
    assert changes == ["svc_activation_pause"] * restarted + ["svc_activation_retire"]


def test_a_job_whose_file_changed_meanwhile_keeps_it_and_the_update_says_that_it_may_start_again(tmp_path):
    row = _row(tmp_path, "com.alpha.job.timer", switch="off")
    installed = Path(row["installed"][0]["path"])
    installed.write_text("somebody's own")
    store = Store(tmp_path, row)
    with pytest.raises(services.UpdateError, match="changed"):
        services.restore_consumer(store, row["target"], UnitStates({}), {})
    assert installed.read_text() == "somebody's own"
    assert updater.failed_words({**store.record, "health_errors": {row["target"]: "it changed"}}) == [
        "The timed job job of team alpha may start again: turning it off failed (its file com.alpha.job.timer, or the "
        "link that turns it on, is not the one that the update knows)."]


@pytest.mark.parametrize("disabled", [True, False])
def test_a_mac_loads_a_job_switched_on_unless_the_mac_keeps_it_off(tmp_path, monkeypatch, disabled):
    generated, folder, target = tmp_path / "generated", tmp_path / "agents", "gui/501/com.alpha.job"
    generated.mkdir()
    folder.mkdir()
    source = generated / "com.alpha.job.plist"
    content = plistlib.dumps({"Label": "com.alpha.job", "ProgramArguments": ["/bin/true"], "StartInterval": 60})
    source.write_bytes(content)
    row = _row(tmp_path, source.name, manager="Darwin", installed=[], state="unchanged unloaded inactive")
    declaration = SimpleNamespace(source=source, working_directory=tmp_path, environment=())
    unit = {"platform": "Darwin", "source": str(source), "phase": "producers", "scope": "fleet", "fleet": "alpha",
            "bot": None, "service": None, "working_directory": str(tmp_path), "mode": source.stat().st_mode & 0o777,
            "sha256": hashlib.sha256(content).hexdigest()}

    class Mac(UnitStates):
        def catalog(self):
            return f"manager\tDarwin\ndomain\tgui/501\ndirectory\t{folder}\nPID\tStatus\tLabel\n"

        def disabled(self, domain):
            assert domain == "gui/501"
            return {"com.alpha.job": "disabled" if disabled else "enabled"}

    native = Mac({target: "unchanged unloaded inactive"})
    monkeypatch.setattr(services, "observe_added_absence", lambda *_: {"absent": True})
    monkeypatch.setattr(services, "current_git_declarations", lambda *_: [declaration])
    monkeypatch.setattr(services, "collect_enrollment", lambda *a, **k: SimpleNamespace(require_complete=lambda: None))
    after = {"supervision": {"manager": "Darwin", "domain": "gui/501", "directory": str(folder)},
             "units": [{**unit, "enroll": True}]}
    rows = [row]
    services._follow_switches(rows, {"units": [{**unit, "enroll": False}]}, after, native, folder,
                              {str(source): (declaration, after["units"][0], content)}, set(), "Darwin")
    store = Store(tmp_path, rows[0])
    services.restore_consumer(store, target, native, {"data_root": str(tmp_path)})
    assert (folder / source.name).read_bytes() == content
    assert native.states[target] == f"unchanged {'unloaded' if disabled else 'loaded'} inactive"
    assert updater.switched_words({**store.record, "phase": "done"}) == (
        "The team's file now turns on the timed job job of team alpha, but it is switched off on this "
        "computer, and the update leaves it that way. Once the update is done, to have it run from "
        f"the next login: launchctl enable {target}." if disabled else
        "This update turned on the timed job job of team alpha.")


@pytest.mark.parametrize("manager, node, rc", [
    ("Linux", "mask", 0), ("Linux", "none", 0), ("Linux", "foreign", 3), ("Linux", "file", 3),
    ("Linux", "failed", 0), ("Linux", "running", 3),
    ("Darwin", "loaded", 3)])
def test_the_end_of_a_pause_takes_only_this_units_own_mask(tmp_path, monkeypatch, manager, node, rc):
    name = "job.timer" if manager == "Linux" else "job.plist"
    target, file, runtime, trace = "job.timer" if manager == "Linux" else "gui/501/job", tmp_path / name, tmp_path / "run", tmp_path / "calls"
    link = runtime / "systemd/user" / name
    link.parent.mkdir(parents=True)
    trace.touch()
    if node in ("mask", "foreign"):
        link.symlink_to("/dev/null" if node == "mask" else "/elsewhere")
    if node == "file":
        file.touch()
    done = _runtime_bash(r'''
. "$1/supervisor.sh"
_OS="$2"; target="$4"; node="$5"; trace="$6"; export XDG_RUNTIME_DIR="$7"
systemctl() {
    printf '%s\n' "$*" >> "$trace"
    case "$2" in
        reset-failed) node=none ;;
        unmask) rm "$XDG_RUNTIME_DIR/systemd/user/$target" ;;
        show)
            local active=inactive group=
            case "$node" in failed) active=failed ;; running) active=failed; group=/left ;; esac
            printf 'Id=%s\nLoadState=not-found\nActiveState=%s\nSubState=dead\nUnitFileState=\nFragmentPath=\nControlGroup=%s\n' \
                "$target" "$active" "$group" ;;
    esac
}
launchctl() {
    case "$1" in
        manageruid) echo 501 ;; managername) echo Aqua ;;
        list) printf 'PID Status Label\n'; [ "$node" != loaded ] || printf -- '- 0 job\n' ;;
    esac
}
svc_activation_retire "$3" "$target"
''', NATIVE, manager, file, target, node, trace, runtime)
    assert done.returncode == rc, done.stderr
    assert ("unmask" in trace.read_text()) == (node == "mask")
    assert os.path.lexists(link) == (node == "foreign")

    from claudlobby.standalone.supervision_inventory import Adapter
    from claudlobby.standalone.supervisor import SupervisorRefused
    from tests.test_supervisor_same_result import GUI, setup_manager, trace as commands
    import sys

    if node == "mask":
        link.symlink_to("/dev/null")
    gone = f"Id={target}\nLoadState=not-found\nActiveState=inactive\nSubState=dead\nUnitFileState=\nFragmentPath=\n"
    state = gone.replace("=inactive", "=failed") if node in ("running", "failed") else gone
    setup_manager(tmp_path, {**GUI, "list": "PID Status Label\n- 0 job\n",
                             "show": state + ("ControlGroup=/left\n" if node == "running" else "ControlGroup=\n"),
                             "unmask": "", "daemon-reload": "", "reset-failed": "", "after_reset-failed": gone})
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "platform", manager.lower())
    try:
        result = Adapter(tmp_path).activation_retire(file, target)
    except SupervisorRefused:
        assert rc == 3 and node in ("foreign", "file", "loaded")
    else:
        assert result.attempted and result.returncode == rc
    assert [" ".join(argv[1:]) for argv in commands(tmp_path) if argv[0] == "systemctl"] == trace.read_text().splitlines()
