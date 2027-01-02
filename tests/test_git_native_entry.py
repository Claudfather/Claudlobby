"""Stable native admission executes only committed commands, without services."""

import contextlib
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import sysconfig
import time

import pytest

from claudlobby.standalone.installation import install_launcher, native_start_fence
from claudlobby.runtime_admission import wrap_unit_argv
from tests.conftest import constructed_env
from tests.test_package_resources import REPO, _run, _source_installation


def test_launcher_setup_refuses_wrong_record_before_creating_coordination_state(tmp_path):
    from claudlobby.standalone.installation import Installation, InstallationError
    installation = _source_installation(tmp_path)
    other = Installation(installation.directory, tmp_path / "wrong-data")
    with pytest.raises(InstallationError, match="recorded paths"):
        install_launcher(other, interpreter=Path(sys.executable).resolve())
    assert not other.data_root.exists()
    assert installation.cli.read_text() == "# fixture launcher\n"


@pytest.fixture
def native(tmp_path):
    installation = _source_installation(tmp_path)
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    marker = installation.data_root / "executed"
    command = (str(Path(sys.executable).resolve()), "-I", "-B", "-c",
               "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('executed')", str(marker))
    environment = {"CLAUDLOBBY_INSTALLATION": str(installation.directory),
                   "CLAUDLOBBY_ROOT": str(installation.data_root), "CLAUDLOBBY_CLI": str(installation.cli),
                   "CLAUDLOBBY_NATIVE_DIR": str(installation.native),
                   "CLAUDLOBBY_LIBRARY_DIR": str(installation.source / "library")}
    argv = wrap_unit_argv(environment, unit="example-job", phase="producers", mode="oneshot", argv=command)
    unit = installation.data_root / "example-job.service"
    unit.write_text("approved native definition\n")
    unit.chmod(0o644)
    item = {"source": str(unit), "scope": "host", "phase": "producers",
            "working_directory": str(installation.data_root), "environment": environment,
            "fleet": None, "bot": None, "enroll": True, "service": None,
            "platform": "Darwin" if sys.platform == "darwin" else "Linux",
            "sha256": hashlib.sha256(unit.read_bytes()).hexdigest(), "mode": 0o644,
            "admission": {"kind": "git-native-v1", "unit": "example-job", "mode": "oneshot",
                          "argv": list(argv), "command": list(command)}}
    snapshot = {"schema": 1, "data_root": str(installation.data_root),
                "installation": str(installation.directory), "source": str(installation.source),
                "revision": installation.preflight(), "fleets": {"example": {}},
                "owned_outputs": [], "units": [item]}
    def save():
        body = {key: value for key, value in snapshot.items() if key != "fingerprint"}
        snapshot["fingerprint"] = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        (installation.data_root / "state/config.json").write_text(json.dumps(snapshot))
    save()
    def run(arguments=argv, **extra):
        return subprocess.run(arguments, env=constructed_env(**{**environment, **extra}),
                              cwd=installation.data_root, capture_output=True, text=True, timeout=10)
    return installation, marker, snapshot, save, run, argv


def test_native_entry_executes_exact_committed_command_without_runtime_environment(native):
    installation, marker, _, _, run, _ = native
    assert not installation.environment.exists()
    outcome = run()
    assert outcome.returncode == 0, outcome.stderr
    assert marker.read_text() == "executed"
    # Native entry releases its shared exclusion at exec, not service lifetime.
    with native_start_fence(installation):
        pass


def test_software_update_routes_only_exact_local_calls_to_the_updater(native):
    installation, _, _, _, run, _ = native
    cli, root = str(installation.cli), str(installation.data_root)
    updater = installation.bin / "claudlobby-update"
    updater.write_text(f"#!{Path(sys.executable).resolve()}\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n")
    updater.chmod(0o755)
    for arguments, expected in (
            (["update"], ["update"]),
            (["--host", "local", "update", "--json"], ["update", "--json"]),
            (["--json", f"--root={root}", "--host=local", "update"], ["--json", "update"]),
            (["--root", root, "update", "--help"], ["update", "--help"])):
        result = run([cli, *arguments])
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == ["--root", root, *expected]
    for invalid in (["upd"], ["--host", "remote", "update"], ["update", "--host=local"],
                    ["--host=local", "--host=remote", "update"], ["--hos=local", "update"],
                    ["--root", root + "/other", "update"], ["--roo", root, "update"],
                    ["--root", root, "--root", root, "update"], ["update", "--root", root],
                    ["--fleet", "example", "update"], ["--seed", "update"], ["update", "a" * 40],
                    ["--j", "update"], ["update", "--j"], ["--json", "update", "--json"]):
        result = run([cli, *invalid])
        assert result.returncode != 0 and not result.stdout and "Traceback" not in result.stderr, invalid


@pytest.mark.parametrize("change", ["argv", "environment", "phase", "unit", "working", "file", "fingerprint"])
def test_native_entry_refuses_unapproved_or_changed_native_binding(native, change):
    installation, marker, snapshot, save, run, original = native
    argv = list(original)
    extra = {}
    if change == "argv":
        argv[-1] += "-unapproved"
    elif change == "environment":
        extra["CLAUDLOBBY_NATIVE_DIR"] = str(installation.data_root)
    elif change == "phase":
        argv[7] = "ingest"
    elif change == "unit":
        argv[5] = "foreign-job"
    elif change == "working":
        snapshot["units"][0]["working_directory"] = str(installation.source)
        save()
    elif change == "file":
        Path(snapshot["units"][0]["source"]).write_text("foreign native change")
    else:
        snapshot["fingerprint"] = "0" * 64
        (installation.data_root / "state/config.json").write_text(json.dumps(snapshot))
    outcome = run(argv, **extra)
    assert outcome.returncode != 0 and not marker.exists()
    assert "Traceback" not in outcome.stderr


def test_keepalive_job_binds_the_admitted_roster(native, native_shell):
    installation, _, snapshot, save, run, _ = native
    _, directory, environment, _ = native_shell
    conf = directory / "bot.conf"
    conf.write_text("BOT_SERVICE=example.worker\n")
    snapshot["owned_outputs"][0]["state"]["sha256"] = hashlib.sha256(conf.read_bytes()).hexdigest()
    manifest = Path(environment["FLEET_ROOT"]) / "fleet.yaml"
    manifest.write_text("fleet:\n  bots:\n    pending:\n")
    snapshot["fleets"]["example"] = {"manifest": str(manifest)}
    bots = {"worker": "w"}
    snapshot["identities"] = {"fleets": {"example": {"manager": "worker", "manager_uid": "w", "bots": bots}}}
    job = installation.native / "keepalive-all.sh"
    job.write_text('#!/bin/bash\nprintf "%s\\n" "$CLAUDLOBBY_SWEEP_GENERATION" "$CLAUDLOBBY_SWEEP_BOTS"\n')
    job.chmod(0o755)
    row = snapshot["units"][0]
    command = (str(job), "example")
    argv = wrap_unit_argv(row["environment"], unit="example-job", phase="producers", mode="oneshot", argv=command)
    snapshot["units"].append(dict(row, scope="fleet", bot=None, phase="producers",
                                  working_directory=str(installation.data_root),
                                  admission=dict(row["admission"], unit="example-job", mode="oneshot",
                                                 argv=list(argv), command=list(command))))
    save()
    for _ in range(2):
        result = run(argv, CLAUDLOBBY_SWEEP_BOTS="pending", CLAUDLOBBY_SWEEP_GENERATION="old")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [snapshot["fingerprint"], "worker"]
        manifest.unlink(missing_ok=True)
    bots.clear()
    save()
    refused = run(argv)
    assert refused.returncode == 6 and "roster" in refused.stderr and not refused.stdout


@pytest.mark.parametrize("scheduled", [False, True])
def test_both_sweeps_admit_local_and_external_published_teams(native, tmp_path, scheduled):
    from claudlobby.standalone.installation import InstallationError, sweep_roster

    installation, _, snapshot, save, _, _ = native
    roots = {"example": installation.data_root / "local/example", "alpha": tmp_path / "external"}
    template = snapshot["units"].pop()
    snapshot["identities"] = {"fleets": {}}
    for fleet, root in roots.items():
        directory = root / "runtime/bots/worker"
        directory.mkdir(parents=True)
        (directory.parent / "pending").mkdir()
        (directory.parent / "pending/bot.conf").write_text("BOT_SERVICE=stale\n")
        snapshot["fleets"][fleet] = {"manifest": str(root / "fleet.yaml")}
        label = f"{fleet}.worker"
        snapshot["identities"]["fleets"][fleet] = {
            "manager": "worker", "manager_uid": label, "bots": {"worker": label}}
        conf = directory / "bot.conf"
        conf.write_text(f"BOT_SERVICE={label}\nBOT_ID=worker\nFLEET_NAME={fleet}\n")
        snapshot["owned_outputs"].append({"target": str(conf), "state": {
            "kind": "file", "mode": conf.stat().st_mode & 0o777, "sha256": hashlib.sha256(conf.read_bytes()).hexdigest()}})
        env = dict(template["environment"], FLEET_ROOT=str(root))
        command = [str(installation.native / "start-bot.sh"), str(directory)]
        argv = wrap_unit_argv(env, unit=label, phase="bots", mode="exec", argv=command)
        snapshot["units"].append(dict(template, scope="bot", phase="bots", fleet=fleet, bot="worker",
            working_directory=str(directory), environment=env,
            admission=dict(template["admission"], unit=label, mode="exec", argv=list(argv), command=command)))
        # A dormant external job and an enrollment on the other platform cannot report here.
        command = [str(installation.cli), "--root", str(installation.data_root), "--fleet", fleet, "fleet", "pulse"]
        label = f"{fleet}.fleet-pulse"
        argv = wrap_unit_argv(env, unit=label, phase="producers", mode="oneshot", argv=command)
        for platform in ("Darwin", "Linux"):
            snapshot["units"].append(dict(template, scope="fleet", fleet=fleet, platform=platform, environment=env,
                enroll=platform != template["platform"] or (scheduled and fleet == "example"),
                admission=dict(template["admission"], unit=label, argv=list(argv), command=command)))
    save()
    for fleet, root in roots.items():
        pulse = sweep_roster(installation, snapshot).environment(fleet, str(root))
        keepalive = sweep_roster(installation, snapshot, native_fleet=fleet).environment(fleet, str(root))
        assert pulse == keepalive
        assert pulse["CLAUDLOBBY_SWEEP_BOTS"] == "worker"
        assert pulse["CLAUDLOBBY_SWEEP_GENERATION"] == snapshot["fingerprint"]
        assert pulse["CLAUDLOBBY_SWEEP_FIRST"] == ("example" if scheduled else "alpha")
        assert "alpha.worker=alpha/worker" in pulse["CLAUDLOBBY_SWEEP_UNITS"].splitlines()
    external = roots["alpha"]
    external.rename(tmp_path / "moved")
    external.symlink_to(tmp_path / "moved", target_is_directory=True)
    with pytest.raises(InstallationError, match="roster"):
        sweep_roster(installation, snapshot)


def _write_update(installation, phase, maintenance=False):
    (installation.data_root / "state/update.json").write_text(json.dumps({
        "schema": 1, "phase": phase, "maintenance": maintenance}))


def test_native_entry_is_refused_by_maintenance_before_source_or_environment_access(native):
    installation, marker, _, _, run, _ = native
    _write_update(installation, "git", True)
    import shutil
    shutil.rmtree(installation.source)
    outcome = run()
    assert outcome.returncode == 6 and not marker.exists()
    assert "maintenance" in outcome.stderr
    assert "Traceback" not in outcome.stderr


def test_fenced_oneshot_skips_its_tick_without_taking_the_lock(native):
    installation, marker, _, _, run, _ = native
    _write_update(installation, "quiesce")
    import shutil
    shutil.rmtree(installation.source)
    with native_start_fence(installation):
        outcome = run()
    assert outcome.returncode == 0, outcome.stderr
    assert not marker.exists()
    assert "skipped example-job" in outcome.stdout and "fenced" in outcome.stdout
    assert "Traceback" not in outcome.stdout + outcome.stderr


def test_fenced_exec_unit_exits_75_and_runs_nothing(native):
    installation, marker, snapshot, _, run, _ = native
    _write_update(installation, "quiesce")
    item = snapshot["units"][0]
    command = tuple(item["admission"]["command"])
    argv = wrap_unit_argv(item["environment"], unit="example-job", phase="producers", mode="exec", argv=command)
    outcome = run(argv)
    assert outcome.returncode == 75, outcome.stderr
    assert not marker.exists()
    assert "fenced" in outcome.stderr
    assert "Traceback" not in outcome.stderr


@pytest.mark.parametrize("mode,phase,maintenance,status", [
    ("oneshot", "quiesce", False, 0),
    ("oneshot", "git", True, 6),
    ("exec", "quiesce", False, 75),
])
def test_same_unit_exit_status_cannot_identify_an_update_interruption(native, mode, phase, maintenance, status):
    """A job result retained across the fence and a new blocked start look alike to a state reader."""
    installation, marker, snapshot, save, run, _ = native
    item = snapshot["units"][0]
    command = (str(Path(sys.executable).resolve()), "-I", "-B", "-c",
               f"import pathlib,sys; pathlib.Path(sys.argv[1]).touch(); sys.exit({status})", str(marker))
    argv = wrap_unit_argv(item["environment"], unit="example-job", phase="producers", mode=mode, argv=command)
    item["admission"].update(mode=mode, argv=list(argv), command=list(command))
    save()
    actual = run(argv)
    assert marker.exists(), actual.stderr
    marker.unlink()
    _write_update(installation, phase, maintenance)
    blocked = run(argv)
    assert not marker.exists()
    assert actual.returncode == blocked.returncode == status


@pytest.mark.parametrize("record, hold", [
    ('{"schema": 1, "phase": "git", "maintenance": true}', False),
    ('{"schema": 1, "phase": "prepare", "maintenance": false}', True),
    ("{", False)], ids=["maintenance", "busy-lock", "unreadable-record"])
def test_oneshot_refusals_other_than_the_fence_stay_failures(native, record, hold):
    installation, marker, _, _, run, _ = native
    (installation.data_root / "state/update.json").write_text(record)
    with native_start_fence(installation) if hold else contextlib.nullcontext():
        outcome = run()
    assert outcome.returncode == 6, outcome.stdout + outcome.stderr
    assert not marker.exists()
    assert "Traceback" not in outcome.stdout + outcome.stderr


@pytest.mark.parametrize("phase", ["prepare", "commit", "restore", "done"])
def test_oneshot_runs_in_every_phase_that_admits_native_starts(native, phase):
    installation, marker, _, _, run, _ = native
    _write_update(installation, phase)
    outcome = run()
    assert outcome.returncode == 0, outcome.stderr
    assert marker.read_text() == "executed"


def test_native_and_short_cli_cannot_enter_during_cutover_exclusion(native):
    installation, marker, _, _, run, _ = native
    with native_start_fence(installation):
        outcome = run()
        assert outcome.returncode != 0 and not marker.exists()
        assert "runtime" in outcome.stderr
        cli = subprocess.run([str(installation.cli), "--version"], env=constructed_env(),
                             cwd=installation.data_root, capture_output=True, text=True, timeout=10)
        assert cli.returncode != 0 and "runtime" in cli.stderr


@pytest.mark.parametrize("entry", ["native-command", "native-cli", "short-cli"])
def test_lock_covers_cli_lifetime_but_not_native_service_lifetime(native, entry):
    from claudlobby.standalone.installation import InstallationError
    installation, marker, snapshot, save, _, _ = native
    released = installation.data_root / "finish"
    program = ("import pathlib,time; "
               f"pathlib.Path({str(marker)!r}).write_text('running'); "
               f"finish=pathlib.Path({str(released)!r})\n"
               "while not finish.exists(): time.sleep(0.02)\n")
    if entry in {"native-cli", "short-cli"}:
        python = installation.environment / "bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(Path(sys.executable).resolve())
        (installation.source / "claudlobby/__main__.py").write_text(
            "def main(argv):\n" + "\n".join("    " + line for line in program.splitlines()) + "\n")
        command = (str(installation.cli), "--root", str(installation.data_root), "--version")
    else:
        command = (str(Path(sys.executable).resolve()), "-I", "-B", "-c", program)
    item = snapshot["units"][0]
    argv = wrap_unit_argv(item["environment"], unit="example-job", phase="producers", mode="oneshot", argv=command)
    item["admission"].update(argv=list(argv), command=list(command))
    save()
    if entry == "short-cli":
        argv = command
    process = subprocess.Popen(argv, env=constructed_env(**item["environment"]),
                               cwd=installation.data_root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists(), process.communicate(timeout=2)
        assert process.poll() is None
        if entry == "short-cli":
            with pytest.raises(InstallationError, match="runtime"):
                with native_start_fence(installation):
                    pass
        else:
            with native_start_fence(installation):
                assert process.poll() is None
    finally:
        released.write_text("finish")
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
    assert process.returncode == 0, stdout + stderr


def test_a_scheduled_pulse_counts_its_cap_from_its_units_start(native):
    """A one-shot's command counts its time limit from its unit's start: the native
    entry stamps that start for the process it becomes, and the CLI it execs keeps
    its pid. Here the CLI reaches the fleet pulse's own sweep only after a slow
    start, as on a loaded host, with a cap that would outlast the run, so the run's
    ceiling, counted from the unit's start, is what stops the sweep."""
    installation, _, snapshot, save, _, _ = native
    startup, ceiling = 2, 5
    # The installation's environment, as the stable launcher's own test builds it: a venv
    # that reuses the installed test dependencies for the pulse's imports.
    _run([sys.executable, "-m", "venv", "--without-pip", installation.environment], installation.data_root)
    purelib = Path(_run([installation.environment / "bin/python", "-c",
                        "import sysconfig; print(sysconfig.get_path('purelib'))"], installation.data_root).strip())
    (purelib / "test-dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n")
    summary = installation.data_root / "pulse-summary.txt"
    (installation.source / "claudlobby/__main__.py").write_text(f"""import os, pathlib, time
import claudlobby
claudlobby.__path__.append({str(REPO / "claudlobby")!r})  # the pulse and its imports, from this checkout
from claudlobby import fleet_pulse


def main(argv):
    time.sleep({startup})
    fleet_pulse.sweep_cap = lambda configured, load1, cpus: (
        ({ceiling} if load1 == float("inf") else 60), "a test cap")
    try:
        fleet_pulse._sweep(["/bin/sh", "-c", "sleep 60"], dict(os.environ),
                           summary_path=pathlib.Path({str(summary)!r}))
    except fleet_pulse.FleetPulseError as exc:
        print(exc)
        return 8
    return 0
""")
    command = (str(installation.cli), "--root", str(installation.data_root), "--version")
    item = snapshot["units"][0]
    argv = wrap_unit_argv(item["environment"], unit="example-job", phase="producers", mode="oneshot", argv=command)
    item["admission"].update(argv=list(argv), command=list(command))
    save()
    outcome = subprocess.run(argv, env=constructed_env(**item["environment"]), cwd=installation.data_root,
                             capture_output=True, text=True, timeout=60)
    assert outcome.returncode == 8, outcome.stdout + outcome.stderr
    began = re.search(rf"the sweep began (\d+) s into a run capped at {ceiling} s", outcome.stdout)
    assert began and int(began.group(1)) >= startup, outcome.stdout + outcome.stderr


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="the stamp reads its start from /proc")
def test_the_stamp_names_when_its_process_started_not_when_it_stamped():
    """The native unit entry stamps its process's start, which the service manager set
    when it started the unit's command, not the moment the entry reached the stamp. A
    process that stamps 2 s after it started still names its start, to within the
    kernel's clock tick and a scheduling delay."""
    late = 2
    code = ("import sys, time; time.sleep(float(sys.argv[2])); sys.path.insert(0, sys.argv[1]); "
            "from claudlobby.standalone.installation import _unit_started; print(_unit_started())")
    before = time.monotonic()
    child = subprocess.Popen([sys.executable, "-I", "-c", code, str(REPO), str(late)],
                             stdout=subprocess.PIPE, text=True)
    spawned = time.monotonic()
    stdout, _ = child.communicate(timeout=60)
    pid, started = stdout.split()
    assert int(pid) == child.pid, stdout
    assert before - 0.5 < float(started) < spawned + 0.5, (before, stdout, spawned)


@pytest.fixture
def native_shell(native):
    import shutil
    installation, _, snapshot, save, _, _ = native
    script = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/runtime-admission.sh"
    shutil.copy2(script, installation.native / script.name)
    directory = installation.data_root / "local/example/runtime/bots/worker"
    directory.mkdir(parents=True)
    configuration = directory / "bot.conf"
    configuration.write_text("# approved generated bot configuration\n")
    configuration.chmod(0o600)
    python = installation.environment / "bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(Path(sys.executable).resolve())
    item = snapshot["units"][0]
    environment = item["environment"]
    environment["FLEET_ROOT"] = str(installation.data_root / "local/example")
    command = (str(installation.native / "start-bot.sh"), str(directory))
    argv = wrap_unit_argv(environment, unit="example.worker", phase="bots", mode="exec", argv=command)
    item.update(scope="bot", phase="bots", fleet="example", bot="worker", working_directory=str(directory),
                admission={"kind": "git-native-v1", "unit": "example.worker", "mode": "exec",
                           "argv": list(argv), "command": list(command)})
    snapshot["owned_outputs"] = [{"target": str(configuration), "state": {
        "kind": "file", "mode": 0o600, "sha256": hashlib.sha256(configuration.read_bytes()).hexdigest()}}]
    save()
    environment = {**environment, "BOT_DIR": str(directory), "BOT_SERVICE": "example.worker",
                   "FLEET_NAME": "example", "LIB_DIR": str(installation.native)}
    # Only the actual admission helper runs: no application, tmux or services.
    body = '''set -euo pipefail
_lc_cleanup() { :; }
. "$LIB_DIR/runtime-admission.sh"
native_admission "$1"
printf '%s\\n' "$_NATIVE_ADMISSION_PYTHON" > "$CLAUDLOBBY_ROOT/acquired.part"
mv "$CLAUDLOBBY_ROOT/acquired.part" "$CLAUDLOBBY_ROOT/acquired"
read -r finish
'''
    def start(operation="start-bot", body=body, **extra):
        return subprocess.Popen(["/bin/bash", "-c", body, "native-shell-test", operation],
                                env=constructed_env(**{**environment, **extra}), cwd=directory,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return installation, directory, environment, start


@pytest.mark.parametrize("cut", ["before", "during", "account", "verified", "absent", "linked", "leaf", "retarget",
                                 "pane", "other_account", "missing_env", "missing_conf", "missing_tier",
                                 "no_charter", "charter_added", "pane_charter",
                                 "charter", "skill", "link", "mount", "nested", "flags", "alias", "plugins", "lost_plugin"])
def test_restored_start_rechecks_bot_settings_before_spawn(native, native_shell, cut):
    from claudlobby.config_plan import ConfigPlanBuilder

    installation, directory, _, start = native_shell
    _, _, snapshot, save, _, _ = native
    account = installation.data_root.parent / "approved-account/settings.json"
    account.parent.mkdir()
    if cut != "absent":
        account.write_bytes(b"{}")
    if cut in {"linked", "retarget"}:
        link = account.parent.with_name("linked-account")
        link.symlink_to(account.parent)
        account = link / account.name
    if cut == "leaf":
        account.rename(account.with_suffix(".linked"))
        account.symlink_to("settings.linked")
    checkout = directory / "projects/example"
    (checkout / ".git").mkdir(parents=True)
    trust = checkout / ".claude/settings.local.json"
    trust.parent.mkdir()
    original = b'{"enabledMcpjsonServers":["prior"]}'
    trust.write_bytes(original)
    if cut == "alias":
        account.unlink()
        account.symlink_to(trust)
    default = Path.home() / ".claude/settings.json"
    selected = default if cut == "other_account" else account
    charter = account.parent / "charter.md"
    charter.write_text("Reviewed mission.")
    has_charter = cut not in {"no_charter", "charter_added", "pane_charter"}
    builder = ConfigPlanBuilder(installation.data_root, ("example",), effects={
        "restore_accounts": {str(directory): str(selected)},
        "restore_charters": {str(directory): str(charter)} if has_charter else {}})
    if has_charter:
        builder.input(charter)
    builder.input(account)
    if cut == "other_account":
        builder.input(default)
    if cut in {"mount", "nested"}:
        source = directory / "source"
        source.symlink_to(trust)
        mount = directory / "mounts" / ("shared/files" if cut == "nested" else "files")
        mount.parent.mkdir(parents=True)
        mount.symlink_to(source)
        builder.mount(mount, source)
        snapshot["owned_outputs"].append({"target": str(mount), "state": {"kind": "symlink", "target": str(source)}})
    rendered = builder.freeze(snapshot["revision"])
    settings = directory / ".claude/settings.local.json"
    settings.parent.mkdir()
    settings.write_bytes(b'{"enabledMcpjsonServers":["reviewed"]}')
    settings.chmod(0o600)
    snapshot["owned_outputs"].append({"target": str(settings), "state": {
        "kind": "file", "mode": 0o600, "sha256": hashlib.sha256(settings.read_bytes()).hexdigest()}})
    skill = settings.parent / "skills/example/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_bytes(b"approved")
    link_path = directory / "document"
    link_path.symlink_to(skill)
    snapshot["owned_outputs"].extend([
        {"target": str(skill.parent), "state": {"kind": "tree", "mode": skill.parent.stat().st_mode & 0o777,
         "files": {skill.name: {"sha256": hashlib.sha256(skill.read_bytes()).hexdigest(),
                                 "mode": skill.stat().st_mode & 0o777}}}},
        {"target": str(link_path), "state": {"kind": "symlink", "target": str(skill)}}])
    save()
    (installation.data_root / "state/update.json").write_text(json.dumps({
        "schema": 1, "maintenance": False, "phase": "restore", "update_intent": "software",
        "config_fingerprint": rendered.fingerprint, "config_committed": True,
        "candidate_config": snapshot, "publication": {"rows": []}}))
    other = b'{"enabledMcpjsonServers":["unreviewed"]}'
    if cut == "before":
        settings.write_bytes(other)
    # Use the real pane command, with a local shell in place of tmux and echo in place of Claude.
    scripts = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts"
    script = (scripts / "start-bot.sh").read_text()
    admission = script[script.index("native_admission start-bot"):script.index("install_error_trap")]
    tiers = script[script.index("\nsource_env_tiered\n"):script.index("# Resolve the Telegram token from")]
    pane = script[script.index("BOT_ENV_FILE="):script.index("\nTGTOKEOF") + len("\nTGTOKEOF")]
    plugins = script[script.index('_plugin_failures=""'):script.index("# The last look at Claude")]
    command = next(line for line in script.splitlines() if line.startswith("CLAUDE_CMD="))
    provider = script[script.index('case "${CLAUDLOBBY_AGENT_CLI-claude}"'):script.index('if [ "$_provider" = codex ]')]
    handoff = next(line for line in script.splitlines() if line.startswith('_session_command="$CLAUDE_CMD"'))
    launch = script[script.index("# Startup may have waited"):script.index("# Spawn marker")]
    if cut in {"missing_tier", "pane_charter"}:
        (directory / ".env").write_text("EXAMPLE=\n")
    if cut == "charter_added":
        (directory / ".env").write_text(f"FLEET_MISSION_FILE={charter}\n")
    if cut == "flags":
        (directory / ".env").write_text("CLAUDE_FLAGS=--unexpected\n")
    if cut in {"plugins", "lost_plugin"}:
        plugin = account.parent / "example/.claude-plugin/plugin.json"
        plugin.parent.mkdir(parents=True)
        plugin.write_text('{"name":"example"}')
        (account.parent / "plugins").mkdir()
        (account.parent / "plugins/installed_plugins.json").write_text(json.dumps({"plugins": {
            "example@test": [{"scope": "user", "installPath": str(plugin.parent.parent)}]}}))
    process = start(CLAUDE_CONFIG_DIR=str(account.parent), FLEET_MISSION_FILE=str(charter) if has_charter else "",
                    COMMON=str(scripts / "lib-common.sh"),
                    CUT=cut, body="\n".join(["""set -euo pipefail
. "$COMMON"
. "$LIB_DIR/runtime-admission.sh"
bot_session_spawn() {
    if [ "$CUT" = pane ]; then export CLAUDE_CONFIG_DIR="$BOT_DIR/other"; fi
    if [ "$CUT" = pane_charter ]; then echo FLEET_MISSION_FILE=other > "$BOT_DIR/.env"; fi
    if [ "$CUT" = missing_env ]; then rm "$BOT_ENV_FILE"; fi
    if [ "$CUT" = missing_tier ]; then rm "$BOT_DIR/.env"; fi
    if [ "$CUT" = missing_conf ]; then rm "$BOT_DIR/bot.conf"; fi
    /bin/bash -c "$3"
}
plugin_ensure() { touch "$BOT_DIR/plugin-call"; }
_sb_plugin_startup_policy=manage
if [ "$CUT" = plugins ] || [ "$CUT" = lost_plugin ]; then FLEET_PLUGINS_REQUIRED=example@test; fi
CLAUDE=/bin/echo SESSION_NAME=spawned TMUX_SOCKET=s TMUX_SESSION=example CLAUDE_FLAGS=--approved
""", admission, provider, tiers, 'seed_claude_profile "$BOT_DIR"', pane, command, handoff, plugins, """
touch "$CLAUDLOBBY_ROOT/acquired"
read -r proceed
seed_claude_profile "$BOT_DIR"
""", launch]))
    if cut not in {"before", "other_account", "flags"}:
        _await_native_shell(process, installation.data_root / "acquired")
        if cut == "retarget":
            replacement = link.with_name("other-account")
            replacement.mkdir()
            (replacement / account.name).write_bytes(b"{}")
            link.unlink()
            link.symlink_to(replacement)
        elif cut == "lost_plugin":
            plugin.unlink()
        elif cut == "charter":
            charter.write_text("Later mission.")
        elif cut == "skill":
            skill.write_bytes(b"changed")
        elif cut in {"mount", "nested"}:
            source.unlink()
            source.symlink_to(settings)
        elif cut == "link":
            link_path.unlink()
            link_path.symlink_to(settings)
        elif cut in {"account", "during"}:
            (account if cut == "account" else settings).write_bytes(other)
    output, errors = process.communicate("ready\n", timeout=10)
    assert not (directory / "plugin-call").exists()
    if cut in {"verified", "absent", "linked", "leaf", "alias", "plugins", "no_charter"}:
        assert process.returncode == 0 and "--approved --name spawned" in output, errors
    else:
        assert process.returncode and "spawned" not in output and errors, (output, errors)
    assert trust.read_bytes() == original
    if cut == "absent":
        assert not account.exists()
    elif cut != "alias":
        assert account.read_bytes() == (other if cut == "account" else b"{}")
    if cut == "retarget":
        assert link.resolve() == replacement
    if cut in {"before", "during"}:
        assert settings.read_bytes() == other


def _await_native_shell(process, marker):
    """Wait for `marker`, which its writer moves into place, so that it is whole once it exists."""
    for _ in range(500):
        if marker.exists():
            return
        if process.poll() is not None:
            _, errors = process.communicate(timeout=5)
            pytest.fail(f"native shell refused unexpectedly: {errors}")
        time.sleep(0.01)
    pytest.fail("native shell did not acquire its lock")


@pytest.mark.parametrize("operation", ["start-bot", "keepalive"])
def test_actual_shell_admission_holds_lock_and_resolves_recorded_python(native_shell, operation):
    from claudlobby.standalone.installation import InstallationError
    installation, _, _, start = native_shell
    process = start(operation)
    try:
        marker = installation.data_root / "acquired"
        _await_native_shell(process, marker)
        assert marker.read_text().strip() == str(installation.environment / "bin/python")
        assert not (installation.data_root / "state/activation.lock").exists()
        with pytest.raises(InstallationError):
            with native_start_fence(installation):
                pass
        # Cleanup must work after the coordinator fences new native entries.
        _write_update(installation, "quiesce")
        _, errors = process.communicate("finish\n", timeout=10)
        assert process.returncode == 0, errors
        with native_start_fence(installation):
            pass
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)


@pytest.mark.parametrize("operation", ["start-bot", "keepalive"])
def test_the_launcher_starts_once_for_a_whole_admission(native_shell, operation):
    """#907. The watchdog runs every minute for every bot. One start checks everything and locks; the shell
    then knows the runtime's Python and unlocks with it."""
    installation, _, _, start = native_shell
    starts = installation.data_root / "starts"
    head, entry, tail = installation.cli.read_text().rpartition('if __name__ == "__main__":\n')  # the last is its own
    installation.cli.write_text(f"{head}{entry}    open({str(starts)!r}, 'a').write(sys.argv[4] + '\\n')\n{tail}")
    process = start(operation)
    _, errors = process.communicate("finish\n", timeout=10)
    assert process.returncode == 0 and "lock cleanup failed" not in errors, errors
    assert starts.read_text().split() == ["acquire"]
    with native_start_fence(installation):
        pass


@pytest.mark.parametrize("change", ["configuration", "directory", "label", "fleet", "native", "installation", "operation", "python", "generation", "quiesce", "maintenance"])
def test_actual_shell_refuses_stale_binding_and_update_fence(native_shell, change):
    installation, directory, _, start = native_shell
    extra = {}
    operation = "start-bot"
    if change == "configuration":
        (directory / "bot.conf").write_text("# unapproved generated change\n")
    elif change == "directory":
        extra["BOT_DIR"] = str(installation.data_root)
    elif change == "label":
        extra["BOT_SERVICE"] = "foreign.worker"
    elif change == "fleet":
        extra["FLEET_NAME"] = "foreign"
    elif change == "native":
        extra["CLAUDLOBBY_NATIVE_DIR"] = str(directory)
    elif change == "installation":
        extra["CLAUDLOBBY_INSTALLATION"] = str(directory)
    elif change == "generation":
        operation = "keepalive"
        extra["CLAUDLOBBY_SWEEP_GENERATION"] = "0" * 64
    elif change == "operation":
        operation = "unrecognized-start"
    elif change == "python":
        (installation.environment / "bin/python").unlink()
        operation = "keepalive"
    else:
        _write_update(installation, "quiesce" if change == "quiesce" else "git", change == "maintenance")
    process = start(operation, **extra)
    _, errors = process.communicate("finish\n", timeout=10)
    assert process.returncode == (75 if change == "quiesce" else 6), errors
    assert ("recorded runtime Python is unavailable" in errors) is (change == "python")
    assert not (installation.data_root / "acquired").exists()
    assert "Traceback" not in errors
    with native_start_fence(installation):
        pass


@pytest.mark.parametrize("held", [False, True], ids=["free", "held"])
@pytest.mark.parametrize("operation", ["start-bot", "keepalive"])
def test_actual_shell_exits_75_under_the_fence_and_leaves_no_lock(native_shell, operation, held):
    installation, directory, _, start = native_shell
    _write_update(installation, "quiesce")
    with native_start_fence(installation) if held else contextlib.nullcontext():
        process = start(operation)
        _, errors = process.communicate("finish\n", timeout=10)
    assert process.returncode == 75, errors
    assert not (installation.data_root / "acquired").exists()
    assert "Traceback" not in errors
    with native_start_fence(installation):
        pass


@pytest.mark.parametrize("phase", ["quiesce", "git", "environment", "publish"])
def test_the_launcher_is_turned_away_while_the_files_are_switched(native_shell, phase):
    """From the first stop until every file is in place, also when the updater is gone, as after a restart of the
    computer: then nothing holds the runtime lock, and only the record is left."""
    installation, _directory, _, start = native_shell
    _write_update(installation, phase)
    process = start("start-bot")
    _, errors = process.communicate("finish\n", timeout=10)
    assert process.returncode == 75 and "fenced" in errors, errors
    assert not (installation.data_root / "acquired").exists()


@pytest.mark.parametrize("phase, restore, back, operation, held", [
    ("done", "files", False, "keepalive", True), ("done", "pending", False, "keepalive", True),
    # The updater's own start of the bot arrives here while the record still says that its restore is pending.
    ("restore", "pending", False, "start-bot", False), ("done", "files", False, "start-bot", False),
    ("done", "pending", True, "keepalive", False), ("done", "done", False, "keepalive", False)])
def test_the_watchdog_alone_leaves_a_bot_whose_service_is_not_back(native_shell, phase, restore, back, operation, held):
    installation, directory, _, start = native_shell
    row = {"intent": {"bot_binding": [str(directory), "example.worker", "/tmp/private"]}, "restore": restore,
           "service_back": back}
    (installation.data_root / "state/update.json").write_text(json.dumps({
        "schema": 1, "phase": phase, "maintenance": False, "consumers": {"example.worker.service": row}}))
    process = start(operation)
    _, errors = process.communicate("finish\n", timeout=10)
    assert process.returncode == (75 if held else 0), errors
    assert (installation.data_root / "acquired").exists() is not held
    assert ("has not put this bot's service back" in errors) is held and "Traceback" not in errors
    with native_start_fence(installation):
        pass


def test_actual_shell_explicit_unlock_releases_inherited_child_descriptor(native_shell):
    installation, _, _, start = native_shell
    body = '''set -euo pipefail
_lc_cleanup() { :; }
. "$LIB_DIR/runtime-admission.sh"
native_admission start-bot
"$_NATIVE_ADMISSION_PYTHON" -I -B -c 'import os,pathlib,sys,time
os.fstat(9)
root=pathlib.Path(sys.argv[1]); part=root/"child.part"; part.write_text(str(os.getpid())); part.rename(root/"child")
# Nobody waits for this child: it also ends without its folder, or after two minutes.
until=time.monotonic()+120
while root.exists() and not (root/"finish-child").exists() and time.monotonic()<until: time.sleep(.01)
' "$CLAUDLOBBY_ROOT" >/dev/null 2>&1 &
printf '%s\\n' "$_NATIVE_ADMISSION_PYTHON" > "$CLAUDLOBBY_ROOT/acquired.part"
mv "$CLAUDLOBBY_ROOT/acquired.part" "$CLAUDLOBBY_ROOT/acquired"
read -r finish
'''
    process = start(body=body)
    try:
        _await_native_shell(process, installation.data_root / "acquired")
        _await_native_shell(process, installation.data_root / "child")
        _, errors = process.communicate("finish\n", timeout=10)
        assert process.returncode == 0, errors
        # The child still owns fd 9, but explicit unlock releases its flock.
        import os
        os.kill(int((installation.data_root / "child").read_text()), 0)
        with native_start_fence(installation):
            pass
    finally:
        (installation.data_root / "finish-child").touch()
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)



@pytest.mark.parametrize("binding", ["canonical", "foreign-installation", "foreign-root", "maintenance"])
def test_generated_bot_cli_symlink_uses_stable_installation_and_preserves_fences(native, binding):
    installation, _, _, _, _, _ = native
    python = installation.environment / "bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(Path(sys.executable).resolve())
    (installation.source / "claudlobby/__main__.py").write_text(
        "import json,os\n"
        "def main(argv):\n"
        "    print(json.dumps({'installation':os.environ['CLAUDLOBBY_INSTALLATION'],"
        "'root':os.environ['CLAUDLOBBY_ROOT'],'arguments':argv}))\n"
        "    return 0\n")
    bot = installation.data_root / "local/example/runtime/bots/worker"
    cli_dir = bot / ".cli/bin"
    cli_dir.mkdir(parents=True)
    alias = cli_dir / "claudlobby"
    alias.symlink_to(installation.cli)
    environment = {"CLAUDLOBBY_ROOT": str(installation.data_root),
                   "CLAUDLOBBY_INSTALLATION": str(installation.directory)}
    if binding == "foreign-installation":
        # Even a real alternative record cannot retarget this launcher alias.
        from claudlobby.standalone.installation import Installation, write_installation
        other = Installation(installation.directory.parent / "other-installation",
                             installation.data_root.parent / "other-data")
        other.directory.mkdir()
        write_installation(other)
        environment["CLAUDLOBBY_INSTALLATION"] = str(other.directory)
    elif binding == "foreign-root":
        environment["CLAUDLOBBY_ROOT"] = str(installation.data_root.parent / "other-data")
    elif binding == "maintenance":
        (installation.data_root / "state/update.json").write_text(json.dumps(
            {"schema": 1, "phase": "publish", "maintenance": True}))
    result = subprocess.run([str(alias), "--json", "message", "receipt", "example"],
                            cwd=bot, env=constructed_env(**environment),
                            capture_output=True, text=True, timeout=10)
    if binding in {"foreign-root", "maintenance"}:
        assert result.returncode != 0
        expected_error = "root" if binding == "foreign-root" else "maintenance"
        assert expected_error in result.stderr
        assert not result.stdout and "Traceback" not in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)
        assert output == {"installation": str(installation.directory), "root": str(installation.data_root),
                          "arguments": ["--root", str(installation.data_root), "--json", "message", "receipt", "example"]}
