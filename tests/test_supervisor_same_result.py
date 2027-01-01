"""Record remaining shell operations with python -m tests.test_supervisor_same_result.

Records for retired operations are frozen at the last revision with those verbs.
"""

import json
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

from claudlobby.standalone.supervision_inventory import Adapter, _darwin_disabled
from claudlobby.standalone.supervisor import ExecStart, PropertyRead, SupervisorRefused, UnitObservation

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
    for name in ("systemctl", "launchctl", "busctl"):
        command = root / name
        command.write_text(f"#!{sys.executable}\n" + (FIXTURE / "manager.py").read_text())
        command.chmod(0o700)
    (root / "trace").write_text("")
    (root / "state.json").write_text(json.dumps(state))


def trace(root):
    return [json.loads(line) for line in (root / "trace").read_text().splitlines()]


def record_shell(root, manager, state, verb, *args):
    setup_manager(root, state)
    run = subprocess.run(["/bin/bash", "-c", '_OS=$1; . "$2" || exit 99; shift 2; "$@"',
                          "baseline", manager, str(SHELL), verb, *args], text=True, capture_output=True,
                         env={"PATH": str(root), "LC_ALL": "C", "HOME": "/fixture",
                              "CLAUDLOBBY_NATIVE_PYTHON": sys.executable,
                              "XDG_RUNTIME_DIR": str(root / "run")}, timeout=30)
    assert json.loads((root / "state.json").read_text()) == state
    return {"status": run.returncode, "stdout": run.stdout, "argv": trace(root)}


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


# The two shell reload callers had different acknowledgements for the same native call.
JOB_EFFECTS = json.loads((FIXTURE / "job-effects.json").read_text())
LIFECYCLE = json.loads((FIXTURE / "lifecycle.json").read_text())


def portable_trace(root):
    return [[word.replace(str(root), "{root}") for word in argv] for argv in trace(root)]


@pytest.mark.parametrize("manager,case,state", [
    ("Linux", "silent", {"daemon-reload": ""}),
    ("Linux", "output", {"daemon-reload": "unexpected reply\n"}),
    ("Linux", "error", {"fail": "daemon-reload"}),
    ("Darwin", "silent", {}),
])
def test_manager_reload(tmp_path, monkeypatch, manager, case, state):
    expected = JOB_EFFECTS[f"{manager}-reload-{case}"]
    activation = expected["svc_activation_reload"]
    job = expected["svc_job_reload"]
    setup_manager(tmp_path, state)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "platform", manager.lower())
    adapter = Adapter(package=tmp_path)
    if manager == "Darwin":
        with pytest.raises(SupervisorRefused):
            adapter.reload_manager()
        assert activation["status"] == job["status"] == 3
    else:
        result = adapter.reload_manager()
        assert result.attempted
        assert result.returncode == activation["status"] == job["status"]
        assert result.confirmed == (job["status"] == 0 and job["stdout"] == "reloaded\n")
    assert trace(tmp_path) == activation["argv"] == job["argv"]
    assert json.loads((tmp_path / "state.json").read_text()) == state


STATE_RECORD = FIXTURE / "unit-state.json"
SERVICE = ("/fixture/worker.service", "worker.service")
JOB = ("/fixture/worker.plist", "gui/501/worker")
SHOWN = ("Id=worker.service\nLoadState=loaded\nActiveState=active\nSubState=running\n"
         "UnitFileState=enabled\nFragmentPath=/fixture/worker.service\nControlGroup=\nMainPID=42\nControlPID=0\n")
GUI = {"manageruid": "501\n", "managername": "Aqua\n", "list": "PID\tStatus\tLabel\n42\t0\tworker\n"}
STATE_CASES = {
    "active": ("Linux", {"show": SHOWN}, SERVICE),
    "masked": ("Linux", {"show": SHOWN.replace("loaded", "masked").replace("enabled", "masked-runtime")
                          .replace(SERVICE[0], "/dev/null").replace("=active", "=inactive")}, SERVICE),
    "absent": ("Linux", {"show": SHOWN.replace("loaded", "not-found").replace(SERVICE[0], "")
                          .replace("=active", "=inactive")}, SERVICE),
    "foreign": ("Linux", {"show": SHOWN.replace("/fixture", "/foreign")}, SERVICE),
    "duplicate-id": ("Linux", {"show": SHOWN + "Id=worker.service\n"}, SERVICE),
    "invalid-pid": ("Linux", {"show": SHOWN.replace("42", "unknown")}, SERVICE),
    "unknown-state": ("Linux", {"show": SHOWN.replace("=active", "=reloading")}, SERVICE),
    "unavailable": ("Linux", {"fail": "show"}, SERVICE),
    "wrong-path": ("Linux", {}, ("worker.service", SERVICE[1])),
    "running": ("Darwin", GUI, JOB),
    "waiting": ("Darwin", {**GUI, "list": "PID Status Label\n- -9 worker\n"}, JOB),
    "unloaded": ("Darwin", {**GUI, "list": "PID Status Label\n"}, JOB),
    "other-domain": ("Darwin", {**GUI, "managername": "Background"}, JOB),
    "duplicate": ("Darwin", {**GUI, "list": GUI["list"] + "- 0 worker\n"}, JOB),
    "truncated": ("Darwin", {**GUI, "list": GUI["list"] + "2 0\n"}, JOB),
    "invalid-row": ("Darwin", {**GUI, "list": GUI["list"] + "1 0 other\n"}, JOB),
    "list-refused": ("Darwin", {**GUI, "fail": "list"}, JOB),
    "unsupported": ("SunOS", {}, JOB),
}


@pytest.mark.parametrize("case", STATE_CASES)
def test_unit_state(tmp_path, monkeypatch, case):
    manager, state, unit = STATE_CASES[case]
    expected = json.loads(STATE_RECORD.read_text())[case]
    setup_manager(tmp_path, state)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "platform", manager.lower())
    adapter = Adapter(package=tmp_path)
    if expected["status"] == 3:
        with pytest.raises(SupervisorRefused):
            adapter.unit_state(*unit)
    else:
        assert expected["status"] == 0
        assert str(adapter.unit_state(*unit)) + "\n" == expected["stdout"]
    assert trace(tmp_path) == expected["argv"]
    assert json.loads((tmp_path / "state.json").read_text()) == state


@pytest.mark.parametrize("case", ["active", "masked", "running", "unloaded", "missing", "unrestorable"])
def test_activation_snapshot(tmp_path, monkeypatch, case):
    manager, state, (_, target) = STATE_CASES.get(case, STATE_CASES["active"])
    file = tmp_path / ("worker.plist" if manager == "Darwin" else target)
    if case != "missing":
        file.touch()
    if manager == "Linux":
        shown = state["show"].replace(SERVICE[0], str(file))
        if case == "unrestorable":
            shown = shown.replace("enabled", "indirect")
        state = {"show": shown}
    expected = LIFECYCLE["snapshot-" + case]
    setup_manager(tmp_path, state)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "platform", manager.lower())
    adapter = Adapter(tmp_path)
    if case in {"missing", "unrestorable"}:
        assert expected["status"] == 3
        with pytest.raises(SupervisorRefused):
            adapter.activation_snapshot(file, target)
    else:
        assert expected["status"] == 0
        assert str(adapter.activation_snapshot(file, target)) + "\n" == expected["stdout"]
    assert trace(tmp_path) == expected["argv"]
    assert json.loads((tmp_path / "state.json").read_text()) == state


INACTIVE = SHOWN.replace("=active", "=inactive").replace("PID=42", "PID=0")
STOPPED_CASES = {
    "inactive": ("Linux", {"show": INACTIVE}, SERVICE),
    "active": ("Linux", {"show": SHOWN}, SERVICE),
    "failed": ("Linux", {"show": INACTIVE.replace("=inactive", "=failed")}, SERVICE),
    "witness": ("Linux", {"show": SHOWN.replace("=active", "=failed")}, SERVICE),
    "darwin": ("Darwin", {**GUI, "list": "PID\tStatus\tLabel\n-\t0\tworker\n"}, JOB),
    "running": ("Darwin", GUI, JOB),
}

STOPPED_READS = {"cgroup_members": "stopped_members", "quiet": "observe_quiet"}


@pytest.mark.parametrize("verb", STOPPED_READS)
@pytest.mark.parametrize("case", STOPPED_CASES)
def test_stopped_unit(tmp_path, monkeypatch, verb, case):
    manager, state, unit = STOPPED_CASES[case]
    expected = json.loads((FIXTURE / f"{verb}.json").read_text())[case]
    setup_manager(tmp_path, state)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "platform", manager.lower())
    read = getattr(Adapter(package=tmp_path), STOPPED_READS[verb])
    if verb == "quiet":
        unit = (*unit, "", 0)
    if expected["status"] == 3:
        with pytest.raises(SupervisorRefused):
            read(*unit)
    else:
        assert expected["status"] == 0
        assert str(read(*unit)) + "\n" == expected["stdout"]
    assert trace(tmp_path) == expected["argv"]
    assert json.loads((tmp_path / "state.json").read_text()) == state


def test_stopped_service_counts_its_subtree(tmp_path, monkeypatch):
    from claudlobby.standalone import supervisor_systemd
    monkeypatch.setattr(supervisor_systemd, "_CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("PATH", str(tmp_path))
    setup_manager(tmp_path, {"show": INACTIVE.replace("ControlGroup=", "ControlGroup=/worker")})
    read = Adapter(package=tmp_path).stopped_members
    with pytest.raises(SupervisorRefused):
        read(*SERVICE)
    (tmp_path / "cgroup.controllers").touch()
    assert read(*SERVICE) == 0
    group = tmp_path / "worker"
    (group / "child").mkdir(parents=True)
    (group / "cgroup.procs").write_text("12\n")
    (group / "child/cgroup.procs").write_text("13\n14\n")
    assert read(*SERVICE) == 3
    # After removal systemd can still report the service's original group.
    removed = INACTIVE.replace("loaded", "not-found").replace(SERVICE[0], "")
    setup_manager(tmp_path, {"show": removed.replace("ControlGroup=", "ControlGroup=/worker")})
    (group / "child/cgroup.procs").write_text("")
    assert read(*SERVICE) == 1
    (group / "cgroup.procs").write_text("")
    assert read(*SERVICE) == 0
    setup_manager(tmp_path, {"fail": "show"})
    with pytest.raises(SupervisorRefused):
        read(*SERVICE)


def test_quiet_keeps_original_cgroup_when_systemd_collects_the_unit(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from claudlobby.standalone import supervisor_systemd
    from claudlobby.standalone.supervisor import Quiet
    monkeypatch.setattr(supervisor_systemd, "_CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "cgroup.controllers").touch()
    (tmp_path / "worker").mkdir()
    procs = tmp_path / "worker/cgroup.procs"
    procs.write_text("123\n")
    setup_manager(tmp_path, {"show": INACTIVE.replace("ControlGroup=", "ControlGroup=/worker")})
    read = Adapter(package=tmp_path).observe_quiet
    with pytest.raises(SupervisorRefused, match="remaining"):
        read(*SERVICE, "", 0)
    def drain(_seconds):
        (tmp_path / "state.json").write_text(json.dumps({"show": INACTIVE}))
        procs.write_text("")
    # Only the supervisor's settle wait drains the group. Popen.wait may also sleep.
    clock = SimpleNamespace(monotonic=supervisor_systemd.time.monotonic, sleep=drain)
    monkeypatch.setattr(supervisor_systemd, "time", clock)
    assert read(*SERVICE, "", 1) == Quiet.EMPTY
    assert procs.read_text() == ""
    procs.write_text("124\n")
    with pytest.raises(SupervisorRefused, match="remaining"):
        read(*SERVICE, "/worker", 0)


PATHS = {"show": "/units /other\n", "list-unit-files": "a.service enabled\nb.timer static\n",
         "list-units": "a.service loaded active\nc.service loaded failed\n"}
CATALOG_CASES = {
    "linux": ("Linux", PATHS, ()),
    "filtered": ("Linux", {**PATHS, "list-unit-files": "", "list-units": ""}, ("a.service", "b.service")),
    "pattern": ("Linux", PATHS, ("*.service",)),
    "path": ("Linux", {"show": "/units relative\n"}, ()),
    "incomplete": ("Linux", {**PATHS, "fail": "list-units"}, ()),
    "gui": ("Darwin", GUI, ()),
    "user": ("Darwin", {**GUI, "managername": "Background"}, ()),
    "unsupported": ("Darwin", {**GUI, "managername": "LoginWindow"}, ()),
    "ambiguous": ("Darwin", {**GUI, "list": GUI["list"] + "1 0 a\rb\n"}, ()),
}


OVERRIDES = {**GUI, "print-disabled": '\tdisabled services = {\n\t\t"worker" => disabled\n\t\t"other" => enabled\n\t}\n'}
DISABLED_CASES = {
    "gui": ("Darwin", OVERRIDES, ("gui/501",)),
    "same-user": ("Darwin", OVERRIDES, ("user/501",)),
    "background": ("Darwin", {**OVERRIDES, "managername": "Background"}, ("user/501",)),
    "other-user": ("Darwin", OVERRIDES, ("user/502",)),
    "unavailable": ("Darwin", {**OVERRIDES, "fail": "print-disabled"}, ("gui/501",)),
    "linux": ("Linux", {}, ("user/501",)),
}
PRINT = {**GUI, "print": "gui/501/worker = {\n}\n"}
INVENTORY = {
    "catalog": CATALOG_CASES, "disabled": DISABLED_CASES,
    "properties": {
        "systemd": ("Linux", {"show": SHOWN}, ("worker.service",)),
        "group": ("Linux", {"show": SHOWN + "\nId=b.timer\n"}, ("worker.service", "b.timer")),
        "option": ("Linux", {}, ("--help",)),
        "gui": ("Darwin", PRINT, ("gui/501/worker",)),
        "other-user": ("Darwin", PRINT, ("user/502/worker",)),
        "failed": ("Darwin", {**PRINT, "fail": "print"}, ("gui/501/worker",)),
    },
    "launchd_batch": {
        "success": ("Darwin", PRINT, ("gui/501", "worker", "helper")),
        "failed": ("Darwin", {**PRINT, "fail": "print"}, ("user/501", "worker", "helper")),
    },
}


@pytest.mark.parametrize("verb,case", [(verb, case) for verb, cases in INVENTORY.items() for case in cases])
def test_inventory(tmp_path, monkeypatch, verb, case):
    manager, state, args = INVENTORY[verb][case]
    expected = json.loads((FIXTURE / f"{verb}.json").read_text())[case]
    if verb == "catalog":  # spin-down-bot.sh still calls this one
        assert record_shell(tmp_path, manager, state, "svc_inventory_catalog", *args) == expected
    setup_manager(tmp_path, state)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", "/fixture")
    monkeypatch.setattr(sys, "platform", manager.lower())
    adapter = Adapter(package=tmp_path)
    read = getattr(adapter, verb)
    if verb == "properties" and expected["status"] != 3:
        assert read(*args) == PropertyRead(expected["status"], expected["stdout"], expected["stderr"])
    elif verb == "launchd_batch":
        assert expected["status"] == 0
        fields = expected["stdout"].split("\0")
        errors = expected["stderr"].split("\0")
        domain, *labels = args
        assert read(*args) == {f"{domain}/{label}": PropertyRead(int(fields[i*2+1]), fields[i*2], errors[i])
                               for i, label in enumerate(labels)}
    elif expected["status"]:
        with pytest.raises(SupervisorRefused):
            read(*args)
    else:
        output = expected["stdout"]
        assert read(*args) == (_darwin_disabled(output) if verb == "disabled" else output)
    assert trace(tmp_path) == expected["argv"]
    assert json.loads((tmp_path / "state.json").read_text()) == state


EXEC_RECORD = FIXTURE / "update-exec.json"
UPDATER = "com.claudlobby.update.0123456789abcdef.service"
EXECUTABLE = "/fixture/with spaces/claudlobby-update"
EXEC_STATE = {"ExecStart": json.dumps({"type": "a(sasbttttuii)", "data": [
    [EXECUTABLE, [EXECUTABLE, "_run"], False, 0, 0, 0, 0, 0, 0, 0]]}) + "\n"}
EXEC_CASES = ("loaded", "unavailable", "not-updater", "redirected", "launchd")


def updater_observation(root, case):
    manager = "Darwin" if case == "launchd" else "Linux"
    target = "worker.service" if case == "not-updater" else UPDATER
    file = root / target
    if case == "redirected":
        (root / "other").touch()
        file.symlink_to(root / "other")
    else:
        file.touch()
    state = {**EXEC_STATE, "fail": "ExecStart"} if case == "unavailable" else EXEC_STATE
    return manager, state, str(file), target


@pytest.mark.parametrize("case", EXEC_CASES)
def test_updater_exec(tmp_path, monkeypatch, case):
    expected = json.loads(EXEC_RECORD.read_text())[case]
    manager, state, file, target = updater_observation(tmp_path, case)
    setup_manager(tmp_path, state)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "platform", manager.lower())
    adapter = Adapter(tmp_path)
    if expected["status"]:
        with pytest.raises(SupervisorRefused):
            adapter.update_job_exec(file, target)
    else:
        assert expected["stdout"] == EXEC_STATE["ExecStart"]
        assert adapter.update_job_exec(file, target) == ExecStart(EXECUTABLE, (EXECUTABLE, "_run"), False)
    assert trace(tmp_path) == expected["argv"]
    assert json.loads((tmp_path / "state.json").read_text()) == state


@pytest.mark.parametrize("operation,active,fail", [
    ("host", "inactive", None), ("host", "active", None), ("host", "inactive", "start"),
    ("run", "inactive", None), ("run", "active", None), ("enroll", "inactive", None),
])
@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
def test_native_job_effect(tmp_path, monkeypatch, manager, operation, active, fail):
    _compare_job(tmp_path, monkeypatch, manager, operation, active, fail)


@pytest.mark.parametrize("operation,fail", [("host", None), ("host", "reset-failed"), ("run", None)])
def test_failed_linux_job(tmp_path, monkeypatch, operation, fail):
    _compare_job(tmp_path, monkeypatch, "Linux", operation, "failed", fail)


def _compare_job(root, monkeypatch, manager, operation, active, fail):
    label = "worker" if operation == "host" else UPDATER.removesuffix(".service")
    file = root / (label + (".service" if manager == "Linux" else ".plist"))
    file.write_text("owned fixture")
    if manager == "Linux":
        target = file.name
        shown = SHOWN.replace(SERVICE[0], str(file)).replace("Id=worker.service", "Id=" + target)
        state = {"show": shown.replace("=active", "=" + active), "start": "", "reset-failed": "",
                 "daemon-reload": "", "fail": fail}
    else:
        target = "gui/501/" + label
        header = "PID Status Label\n"
        listing = header + ("42" if active == "active" else "-") + " 0 " + label + "\n"
        state = {**GUI, "list": header if operation == "enroll" else listing, "after_bootstrap": listing,
                 "bootstrap": "", "kickstart": "", "fail": "kickstart" if fail else None}
    adapter = Adapter(root)
    run = {"host": adapter.run_host_job, "run": adapter.run_update_job, "enroll": adapter.enroll_update_job}[operation]
    expected = JOB_EFFECTS[f"{manager}-{operation}-{active}-{fail or 'ok'}"]
    setup_manager(root, state)
    monkeypatch.setenv("PATH", str(root))
    monkeypatch.setattr(sys, "platform", manager.lower())
    if operation == "host" and active == "active":
        assert expected["status"] == 3
        with pytest.raises(SupervisorRefused):
            run(file, target)
    else:
        result = run(file, target)
        assert expected["status"] == int(bool(fail))
        assert result.attempted == (active != "active")
        assert result.invoked == (operation != "enroll" and active != "active" and fail != "reset-failed")
        assert result.outcome == (None if fail else expected["stdout"].splitlines()[-1])
    commands = portable_trace(root)
    assert commands == expected["argv"]
    assert json.loads((root / "state.json").read_text()) == state
    assert file.read_text() == "owned fixture"


@pytest.mark.parametrize("manager,initial,saved", [
    ("Linux", "masked", None), ("Linux", "hidden", None), ("Linux", "active", None),
    ("Linux", "inactive", "enabled loaded active"), ("Linux", "inactive", "enabled loaded inactive"),
    ("Linux", "masked", "masked-runtime masked inactive"), ("Linux", "masked", "masked masked active"),
    ("Darwin", "unloaded", None), ("Darwin", "inactive", None), ("Darwin", "active", None),
    ("Darwin", "unloaded", "unchanged loaded active"), ("Darwin", "unloaded", "unchanged unloaded inactive"),
])
def test_activation(tmp_path, monkeypatch, manager, initial, saved):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    if manager == "Linux":
        target = "worker.service"
        file = tmp_path / target
        active = SHOWN.replace(SERVICE[0], str(file))
        inactive = active.replace("=active", "=inactive").replace("MainPID=42", "MainPID=0")
        masked = inactive.replace("loaded", "masked").replace("enabled", "masked-runtime").replace(str(file), "/dev/null")
        state = {"show": {"active": active, "masked": masked}.get(initial, inactive),
                 "daemon-reload": "", "unmask": "", "after_unmask": inactive, "start": "", "after_start": active}
        if initial == "hidden":
            link = tmp_path / "run/systemd/user" / target
            link.parent.mkdir(parents=True)
            link.symlink_to("/dev/null")
    else:
        file, target = tmp_path / "worker.plist", JOB[1]
        header = "PID Status Label\n"
        listing = {"active": GUI["list"], "inactive": header + "- 0 worker\n", "unloaded": header}
        state = {**GUI, "list": listing[initial], "kickstart": "", "bootstrap": "", "after_bootstrap": GUI["list"]}
    file.touch()
    adapter = Adapter(tmp_path)
    args = (str(file), target) if saved is None else (str(file), target, saved)
    run = adapter.activation_start if saved is None else adapter.activation_resume
    expected = LIFECYCLE[f"{manager}-{initial}-{saved}"]
    setup_manager(tmp_path, state)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "platform", manager.lower())
    try:
        result = run(*args)
    except SupervisorRefused:
        assert expected["status"] == 3
        attempted = False
    else:
        assert result.returncode == expected["status"]
        attempted = result.attempted
    assert portable_trace(tmp_path) == expected["argv"]
    assert attempted == any(arg in ("daemon-reload", "unmask", "start", "bootstrap", "kickstart")
                            for call in expected["argv"] for arg in call)


@pytest.mark.parametrize("manager,initial", [
    ("Linux", "inactive"), ("Linux", "failed"), ("Linux", "active"),
    ("Darwin", "unloaded"), ("Darwin", "inactive"), ("Darwin", "active"),
])
def test_bot_lifecycle(tmp_path, monkeypatch, manager, initial):
    file = tmp_path / ("worker.service" if manager == "Linux" else "worker.plist")
    source = tmp_path / "source" / file.name
    source.parent.mkdir()
    source.write_text("selected definition")
    bot = tmp_path / "worker"
    bot.mkdir()
    if manager == "Linux":
        target = file.name
        shown = SHOWN.replace(SERVICE[0], str(file))
        inactive = shown.replace("=active", "=inactive").replace("MainPID=42", "MainPID=0")
        state = {"daemon-reload": "", "enable": "", "restart": "", "reset-failed": "",
                 "show": shown if initial == "active" else inactive.replace("=inactive", "=" + initial)}
        stopped = {"show": inactive, "disable": "", "daemon-reload": ""}
    else:
        target = JOB[1]
        header = "PID Status Label\n"
        unloaded = {**GUI, "list": header}
        stopped = {**GUI, "list": header + "- 0 worker\n", "print": "", "bootout": "", "after_bootout": header}
        state = {**{"active": GUI, "inactive": stopped, "unloaded": unloaded}[initial],
                 "bootstrap": "", "kickstart": ""}
    enroll = (str(source), str(file), target)
    remove = (*enroll, str(bot), "worker", str(tmp_path))
    started = LIFECYCLE[f"enroll-{manager}-{initial}"]
    ended = LIFECYCLE[f"disenroll-{manager}"]
    assert started["status"] == ended["status"] == 0

    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "platform", manager.lower())
    adapter = Adapter(tmp_path)
    setup_manager(tmp_path, state)
    result = adapter.bot_enroll(*enroll)
    assert result.attempted and result.returncode == 0 and file.read_bytes() == source.read_bytes()
    assert portable_trace(tmp_path) == started["argv"]
    setup_manager(tmp_path, stopped)
    file.write_text("foreign")
    with pytest.raises(SupervisorRefused):
        adapter.bot_enroll(*enroll)
    with pytest.raises(SupervisorRefused):
        adapter.bot_disenroll(*remove)
    # launchd checks the caller's domain before accepting a file for enrollment.
    domain = [["launchctl", "manageruid"], ["launchctl", "managername"]]
    assert trace(tmp_path) == (domain if manager == "Darwin" else [])
    assert file.read_text() == "foreign"
    setup_manager(tmp_path, stopped)
    file.write_bytes(source.read_bytes())
    (bot / ".tmux-env").touch()
    result = adapter.bot_disenroll(*remove)
    assert result.attempted and result.returncode == 0
    assert not file.exists() and not (bot / ".tmux-env").exists()
    expected = ended["argv"]
    if manager == "Linux":
        # The direct adapter uses the initial observation for caller identity.
        assert expected[0] == expected[1] and "show" in expected[0]
        expected = expected[1:]
    assert trace(tmp_path) == expected


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
def test_pause_only_stops_an_external_callers_frozen_bot(tmp_path, monkeypatch, manager):
    bot = tmp_path / "worker"
    bot.mkdir()
    (bot / "bot.conf").write_text('export TMUX_SOCKET="worker"\n')
    binding = (bot, "worker", str(tmp_path))
    if manager == "Linux":
        file, target, saved = tmp_path / "worker.service", SERVICE[1], "enabled loaded active"
        active = SHOWN.replace(SERVICE[0], str(file)).replace("ControlGroup=", "ControlGroup=/worker")
        masked = active.replace("loaded", "masked").replace("enabled", "masked-runtime").replace(str(file), "/dev/null")
        state = {"show": active, "mask": "", "after_mask": masked, "stop": "",
                 "after_stop": masked.replace("=active", "=inactive").replace("MainPID=42", "MainPID=0")}
        expected = ["mask", "list-sessions", "kill-server", "stop"]
    else:
        file, target, saved = tmp_path / "worker.plist", JOB[1], "unchanged loaded active"
        state = {**GUI, "print": "", "bootout": "", "after_bootout": "PID Status Label\n"}
        expected = ["bootout", "list-sessions", "kill-server"]
    setup_manager(tmp_path, state)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("TMUX_BIN", "tmux")
    monkeypatch.setattr(sys, "platform", manager.lower())
    calls = []

    def run(argv, **kwargs):
        if argv[0] == "tmux":
            assert argv[1:3] == ["-L", "worker"] and kwargs["env"]["TMUX_TMPDIR"] == str(tmp_path)
            calls.append(argv[3])
            return subprocess.CompletedProcess(argv, 0, "worker\n", "")
        action = argv[2 if manager == "Linux" else 1]
        if action in expected:
            calls.append(action)
        return Adapter._run(argv, **kwargs)

    adapter = Adapter(tmp_path, runner=run)
    verdict = 1
    monkeypatch.setattr("claudlobby.standalone.supervisor_caller.each", lambda *a, **kw: [verdict])
    args = (file, target, saved, "88", "bot-owned", *binding)
    refused = adapter.activation_pause(*args)
    assert not refused.attempted and refused.returncode == 1 and not calls
    verdict = 0
    result = adapter.activation_pause(*args)
    assert result.attempted and result.returncode == 0 and calls == expected


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        catalog = {case: record_shell(Path(directory), manager, state, "svc_inventory_catalog", *args)
                   for case, (manager, state, args) in CATALOG_CASES.items()}
        (FIXTURE / "catalog.json").write_text(json.dumps(catalog, indent=2) + "\n")


@pytest.mark.parametrize("manager,case", [
    ("Linux", "service"), ("Linux", "timer"), ("Linux", "abandoned"), ("Linux", "pid-changed"),
    ("Darwin", "idle"), ("Darwin", "pid-changed"), ("Darwin", "unknown-after-bootout"),
])
def test_exact_job_stop(tmp_path, monkeypatch, manager, case):
    from tests.test_supervision_inventory import observed_print

    if manager == "Linux":
        target = "worker.timer" if case == "timer" else SERVICE[1]
        file = tmp_path / target
        shown = SHOWN.replace(SERVICE[0], str(file)).replace(SERVICE[1], target)
        mode = "process" if case == "abandoned" else "control-group"
        state = {"show": shown.replace("=active", "=inactive").replace("MainPID=42", "MainPID=0"),
                 "child_policy": f"KillMode={mode}\nKillSignal=15\nSendSIGKILL=yes\n", "disable": ""}
    else:
        file, target = tmp_path / "worker.plist", JOB[1]
        spec = {"Label": "worker", "ProgramArguments": ["/bin/true"],
                "WorkingDirectory": str(tmp_path), "EnvironmentVariables": {}}
        printed = observed_print(target, spec, file, active=False)
        header = "PID Status Label\n"
        state = {**GUI, "list": header + "- 0 worker\n", "bootout": "",
                 "print": printed.replace("properties = <redacted>", "properties = inferred program"),
                 "after_bootout": "unknown\n" if case == "unknown-after-bootout" else header}
    source = tmp_path / "generated" / file.name
    source.parent.mkdir()
    source.write_text("owned")
    file.write_bytes(source.read_bytes())
    expected = 600 if case == "pid-changed" else 0
    recorded = json.loads((FIXTURE / "job-stop.json").read_text())[f"{manager}-{case}"]
    before, stop = recorded["svc_job_witness"], recorded["svc_job_stop_exact"]
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "platform", manager.lower())
    adapter = Adapter(tmp_path)
    setup_manager(tmp_path, state)
    if case == "abandoned":
        assert before["status"] == 3
        with pytest.raises(SupervisorRefused):
            adapter.job_witness(file, target)
    else:
        assert before["status"] == 0 and before["stdout"] == "pid\t0\ngroup\t\n"
        assert adapter.job_witness(file, target) == (0, "")
    assert trace(tmp_path) == before["argv"]
    setup_manager(tmp_path, state)
    source.write_text("foreign")
    with pytest.raises(SupervisorRefused):
        adapter.stop_job(source, file, target, expected)
    assert trace(tmp_path) == []
    source.write_text("owned")
    if manager == "Linux" and case == "service":
        from claudlobby.standalone.supervisor import Caller
        from claudlobby.standalone.supervisor_systemd import Systemd

        with monkeypatch.context() as patch:
            patch.setattr(Systemd, "callers", lambda *_: (Caller.MEMBER,))
            with pytest.raises(SupervisorRefused, match="external caller"):
                adapter.stop_job(source, file, target, expected)
        assert trace(tmp_path) == before["argv"]
        setup_manager(tmp_path, state)
    if manager == "Linux" and case == "pid-changed":
        # The shell ignored the expected PID on Linux. Keep the captured process
        # binding on both platforms so a stale observation cannot stop a successor.
        assert stop["status"] == 0 and stop["stdout"] == "effect-attempted\nstopped\n"
        assert stop["argv"][-1] == ["systemctl", "--user", "disable", "--now", target]
        with pytest.raises(SupervisorRefused, match="PID changed"):
            adapter.stop_job(source, file, target, expected)
        assert trace(tmp_path) == before["argv"] and file.read_bytes() == source.read_bytes()
        return
    if case in {"abandoned", "pid-changed"}:
        assert stop["status"] == 3 and not stop["stdout"]
        with pytest.raises(SupervisorRefused):
            adapter.stop_job(source, file, target, expected)
    else:
        result = adapter.stop_job(source, file, target, expected)
        assert result.returncode == stop["status"] and result.attempted
        assert result.confirmed == (case != "unknown-after-bootout")
        assert stop["stdout"] == "effect-attempted\n" + ("stopped\n" if result.confirmed else "")
    assert trace(tmp_path) == stop["argv"]
    assert file.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("unloads", [True, False])
def test_running_job_waits_for_launchd_without_repeating_bootout(tmp_path, monkeypatch, unloads):
    from types import SimpleNamespace
    from claudlobby.standalone import supervisor_launchd
    from claudlobby.standalone.supervisor import Caller
    from tests.test_supervision_inventory import observed_print

    file, target = tmp_path / "worker.plist", JOB[1]
    source = tmp_path / "generated" / file.name
    source.parent.mkdir()
    for path in (source, file):
        path.write_text("owned")
    spec = {"Label": "worker", "ProgramArguments": ["/bin/true"],
            "WorkingDirectory": str(tmp_path), "EnvironmentVariables": {}}
    printed = observed_print(target, spec, file).replace("properties = <redacted>", "properties = inferred program")
    header = "PID Status Label\n"
    loaded = header + "710 0 worker\n"
    listings = iter([loaded, loaded, loaded, header] if unloads else [])
    calls = []

    def run(argv, **kwargs):
        assert argv[0] == "launchctl"
        calls.append(argv[1:])
        text = next(listings, loaded) if argv[1] == "list" else {**GUI, "print": printed, "bootout": ""}[argv[1]]
        return subprocess.CompletedProcess(argv, 0, text, "")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(supervisor_launchd, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(supervisor_launchd.Launchd, "callers", lambda *_: (Caller.EXTERNAL,))
    result = Adapter(tmp_path, runner=run).stop_job(source, file, target, 710)
    assert result.attempted and result.confirmed is unloads
    assert calls.count(["bootout", target]) == 1 and calls.count(["list"]) >= 4
    if not unloads:
        assert result.returncode == 3 and "did not unload" in result.stderr
    assert file.read_bytes() == source.read_bytes()
