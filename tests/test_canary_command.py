"""Boundary cases for the public native canary lifecycle."""
from tests.package_fixtures import RecordedQuiet
import json
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from claudlobby.standalone.supervisor import UnitState
from claudlobby import canary
from claudlobby.command_result import CommandFailure
from tests.conftest import constructed_env


@pytest.mark.parametrize("action", [
    ("up",), ("up", "--with-undeclared-dir"), ("up", "--worker-activity", "tool"),
    ("up", "--worker-activity", "limited"), ("up", "--slow-manager"),
    ("up", "--with-legacy-pulse"), ("up", "--manager-dialog"), ("down", "a" * 20),
    ("manager", "a" * 20, "ignore-input"), ("manager", "a" * 20, "accept-input"),
    ("manager", "a" * 20, "hide-prompt"),
    ("manager", "a" * 20, "hold-draft"), ("manager", "a" * 20, "discard-draft"),
    ("crash", "a" * 20, "--server"), ("servers", "a" * 20),
    ("clear", "a" * 20, "--activity"),
    ("up", "--with-projects"), ("up", "--with-env-tiers"), ("up", "--tokenless-bridge"),
])
def test_refuses_operator_root(test_cli, tmp_path, action):
    sentinel = tmp_path / "operator"
    sentinel.write_text("untouched")
    result = subprocess.run([test_cli, "--json", "--root", tmp_path, "canary", *action],
                            env=constructed_env(), capture_output=True, text=True)
    assert result.returncode != 0
    assert json.loads(result.stdout)["error"]["code"] == "invalid_argument"
    assert sentinel.read_text() == "untouched"


def test_tokenless_bridge_requires_a_dedicated_fixture(monkeypatch):
    monkeypatch.setattr(canary, "get_resources", lambda: pytest.fail("fixture setup started"))
    with pytest.raises(canary.CanaryError, match="tokenless bridge"):
        canary.up(tokenless_bridge=True, with_legacy_pulse=True)


@pytest.mark.parametrize("option", [{"worker_activity": "turn"}, {"with_undeclared_dir": True},
                                    {"with_projects": True}, {"manager_dialog": True},
                                    {"with_env_tiers": True}])
def test_legacy_pulse_requires_a_dedicated_fixture(monkeypatch, option):
    monkeypatch.setattr(canary, "get_resources", lambda: pytest.fail("fixture setup started"))
    with pytest.raises(canary.CanaryError, match="separate canary"):
        canary.up(with_legacy_pulse=True, **option)


def test_offline_channel_requires_one_target_and_never_records_free_text():
    from tests.fixtures.pulse_channel import CHAT, receipt

    target = f"chat_id={CHAT}"
    message = "text=FLEET ALERT (canary manager): manager pane_unknown — private details"
    post = ["-X", "POST", "-d", target, "--data-urlencode", message]
    assert receipt(post) == "manager pane_unknown"
    for args in (post[2:], [*post[:2], "-H", *post[3:]], [*post[:4], "-H", message],
                 [*post[:3], "chat_id=elsewhere", *post[4:]], [*post, "-d", target],
                 [*post, "--data-urlencode", message], [*post[:-1], "text=private details"]):
        assert receipt(args) == "other"


def test_offline_receipts_retain_only_fixed_phrases():
    from claudlobby.canary_agent import _receipt

    assert _receipt("private draft") == "other"
    assert _receipt("set +H; Canary startup for manager") == "authored startup"
    assert _receipt("Canary startup for manager") == "authored startup"
    assert _receipt("Canary startup for manager with extra text") == "other"
    assert _receipt("Canary startup for worker") == "other"
    assert _receipt("/reload-skills extra") == "other"
    for bot in ("worker", "absent"):
        for condition in ("session_missing", "unit_missing", "service_down"):
            missing = f"[FLEET-PULSE] {bot} {condition}"
            assert _receipt(missing + " — private details") == missing
            assert _receipt(missing + "_extra — private details") == "other"
    assert _receipt("[FLEET-PULSE] other unit_missing — private details") == "other"
    stopped = "[FLEET-PULSE] worker stopped — on purpose since private details"
    assert _receipt(stopped) == "other"
    assert _receipt(stopped + ". A reminder, not an outage.") == "worker stop reminder"
    alert = "[FLEET-PULSE] worker input_held"
    assert _receipt(alert + " — menu, Enter to confirm, press nothing") == alert
    assert _receipt(alert + " — an operator presses Enter in its pane, omit this, do not restart") == (
        alert + " operator presses Enter in its pane do not restart")


def test_tier_observations_never_include_unknown_values(monkeypatch):
    from claudlobby.canary_agent import _tier_labels

    monkeypatch.setenv("CANARY_TIER_HOST", "not a synthetic label")
    monkeypatch.setenv("CANARY_TIER_BLANK", "")
    monkeypatch.setenv("GITHUB_PAT", "not the offline placeholder")
    monkeypatch.delenv("CANARY_TIER_FLEET", raising=False)
    observed = _tier_labels()
    assert observed["HOST"] is None and observed["FLEET"] is None
    assert observed["BLANK"] == ""
    assert observed["host_placeholder"] is False


def test_hook_diagnostics_do_not_fill_the_offline_prompt(tmp_path, capfd):
    from claudlobby.canary_agent import _hooks

    event = "UserPromptSubmit"
    hooks = [{"type": "command", "command": command}
             for command in ("cat >&2", "exit 3", "true")]
    (tmp_path / "logs").mkdir()
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.local.json").write_text(
        json.dumps({"hooks": {event: [{"hooks": hooks}]}}))
    _hooks(tmp_path, "session", event, prompt="private prompt")
    assert capfd.readouterr() == ("", "")
    assert (tmp_path / "logs/canary-hooks.log").read_text().splitlines() == [
        "UserPromptSubmit exit=0 stderr=True", "UserPromptSubmit exit=3 stderr=False"]


@pytest.mark.parametrize("identifier", ["", ".", "../anything", "a" * 19, "0" * 21, "X" * 20])
def test_teardown_id_is_never_a_path(identifier):
    with pytest.raises(canary.CanaryError):
        canary.down(identifier)


@pytest.fixture
def private(tmp_path, monkeypatch):
    directory = tmp_path.resolve() / "private"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(canary.Canary, "base", property(lambda self: directory))
    return canary.Canary(secrets.token_hex(10))


@pytest.fixture
def run(private, monkeypatch):
    """The public canary commands, with stand-ins for all that touches the computer. The CLI that runs them is
    /opt/my tools/claudlobby."""
    from claudlobby import active_config
    from claudlobby.commands.canary import dispatch

    private.base.rmdir()  # `up` makes it
    monkeypatch.setattr(sys, "argv", ["/opt/my tools/claudlobby"])
    monkeypatch.setattr(canary, "Adapter", lambda *_: None)
    monkeypatch.setattr(canary.Native, "observe", lambda _: canary.Native("Darwin", "gui/1", private.base / "units", ()))
    monkeypatch.setattr(canary.Native, "absent", lambda *_args, **_options: None)
    monkeypatch.setattr(canary, "prepare", lambda *_args, **_options: {"fingerprint": "b" * 64})
    monkeypatch.setattr(active_config, "publish_current_config", lambda *_args, before_replace, **_options: before_replace())
    monkeypatch.setattr(canary, "_start", lambda *_args, **_options: {"manager": 1, "worker": 1})
    return lambda action, **options: dispatch(SimpleNamespace(**{**dict.fromkeys((
        "fleet", "seed", "root", "with_undeclared_dir", "worker_activity", "manager_dialog", "slow_manager",
        "with_env_tiers", "tokenless_bridge", "with_legacy_pulse", "with_projects")), "canary_action": action, **options}))


def test_up_names_the_cli_that_removes_a_canary_and_its_own_cli_stops_nothing(private, run, monkeypatch):
    """The canary's own CLI holds the runtime lock that the removal needs for itself, so it could only stop halfway."""
    started = run("up")
    command = f"'/opt/my tools/claudlobby' canary down {started.data['id']}"
    assert started.data["remove"] == command and started.lines[-1] == f"Remove with: {command}"

    removed = []
    monkeypatch.setattr(canary, "_teardown", lambda *_: removed.append(True))
    with monkeypatch.context() as own:
        own.setattr(canary, "__file__", str(private.install.source / "claudlobby/canary.py"))
        own.setattr(sys, "argv", [str(private.install.cli)])
        with pytest.raises(CommandFailure) as refused:
            run("down", id=started.data["id"])
    assert str(refused.value) == ("canary refused: a canary's own CLI cannot remove it. "
                                  f"Nothing was stopped. Run: {command}")
    assert removed == [] and private.marker.exists()
    run("down", id=started.data["id"])
    assert removed == [True]


def test_an_up_that_leaves_its_canary_behind_says_how_to_remove_it(private, run, monkeypatch):
    def fail(*_args, **_options):
        raise canary.CanaryError("no")
    monkeypatch.setattr(canary, "_start", fail)
    monkeypatch.setattr(canary, "_teardown", fail)
    with pytest.raises(CommandFailure) as left:
        run("up")
    assert str(left.value).endswith("teardown unproved: no. Remove with: " + private.removal.read_text())


@pytest.mark.parametrize("program, command", [
    ("bin/claudlobby", "{here}/bin/claudlobby"), ("/x/claudlobby/__main__.py", "{python} -m claudlobby")])
def test_the_command_that_removes_a_canary_runs_from_any_folder(tmp_path, monkeypatch, program, command):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [program])
    said = command.format(here=Path.cwd(), python=sys.executable)
    assert shlex.split(canary._removal_command("a" * 20)) == [*said.split(), "canary", "down", "a" * 20]


def test_no_marker_never_reaches_supervisor(private, monkeypatch):
    monkeypatch.setattr(canary, "Adapter", lambda *_: pytest.fail("supervisor called"))
    with pytest.raises(FileNotFoundError):
        canary.down(private.id)
    assert private.base.is_dir()


@pytest.mark.parametrize("damage", ["copied", "redirect", "public", "marker_link"])
def test_reject_unowned_fixture_before_any_effect(private, monkeypatch, damage):
    private.mark()
    other = private.base.parent / "other"
    other.mkdir()
    if damage == "copied":
        private.base.rename(other / "old")
        private.base.mkdir(mode=0o700)
        private.marker.write_bytes((other / "old/.canary").read_bytes())
    elif damage == "redirect":
        (private.base / "data").symlink_to(other)
    elif damage == "public":
        private.base.chmod(0o755)
    else:
        private.marker.rename(other / "marker")
        private.marker.symlink_to(other / "marker")
    monkeypatch.setattr(canary, "Adapter", lambda *_: pytest.fail("supervisor called"))
    with pytest.raises(canary.CanaryError):
        canary.down(private.id)
    assert other.is_dir() and private.base.is_dir()


def test_published_fixture_cannot_be_discarded_as_unprepared(private):
    private.mark()
    state = private.install.data_root / "state"
    state.mkdir(parents=True)
    config = state / "config.json"
    config.write_text("{}")
    with pytest.raises(canary.CanaryError, match="fingerprint"):
        canary.down(private.id)
    assert config.read_text() == "{}" and private.marker.exists()


def test_wrong_roster_retains_root_and_stops_nothing(private, monkeypatch):
    from claudlobby import active_config

    private.mark("b" * 64)
    state = private.install.data_root / "state"
    state.mkdir(parents=True)
    (state / "config.json").write_text("{}")
    native = canary.Native("Darwin", "gui/1", private.base, (private.base,))
    monkeypatch.setattr(canary.Native, "observe", lambda _: native)
    record = dict(fingerprint="b" * 64, supervision=native.placement(),
                  units=[dict(platform="Darwin", source="/foreign.plist", sha256="c" * 64)])
    monkeypatch.setattr(active_config, "read_current_config", lambda *a, **kw: record)
    monkeypatch.setattr(canary.Canary, "command", lambda *_: pytest.fail("stopped a foreign unit"))
    with pytest.raises(canary.CanaryError, match="roster"):
        canary._teardown(private, None)
    assert private.marker.is_file()


def test_error_before_enrollment_rolls_back_private_directory(private, monkeypatch):
    private.base.rmdir()
    def refuse(adapter):
        raise canary.CanaryError("no user manager")
    monkeypatch.setattr(canary.Native, "observe", refuse)
    before = dict(os.environ)
    with pytest.raises(canary.CanaryError, match="no user manager"):
        canary.up()
    assert not private.base.exists()
    assert dict(os.environ) == before


@pytest.mark.parametrize("collision", [False, True])
def test_publication_interruption_requires_native_absence(private, monkeypatch, collision):
    private.mark("b" * 64)
    native = canary.Native("Darwin", "gui/1", private.base, (private.base,))
    monkeypatch.setattr(canary.Native, "observe", lambda _: native)
    checked = []

    def check(*args, **kwargs):
        checked.append(kwargs["target"])
        assert kwargs["socket_path"] is not None
        if collision:
            raise canary.CanaryError("occupied")

    monkeypatch.setattr(canary, "assert_native_absent", check)
    monkeypatch.setattr(canary.Canary, "command", lambda *_: pytest.fail("unexpected stop"))
    if collision:
        with pytest.raises(canary.CanaryError, match="occupied"):
            canary._teardown(private, None)
        assert private.marker.exists()
    else:
        canary._teardown(private, None)
        assert len(checked) == 3 and not private.base.exists()


def test_initial_marker_failure_removes_only_the_new_empty_directory(private, monkeypatch):
    private.base.rmdir()

    def refuse(*args):
        raise OSError("disk full")

    monkeypatch.setattr(canary.os, "fsync", refuse)
    with pytest.raises(OSError, match="disk full"):
        canary.up()
    assert not private.base.exists()


def test_absent_definition_still_requires_session_drain(private, monkeypatch):
    from claudlobby import active_config

    private.mark("b" * 64)
    state = private.install.data_root / "state"
    state.mkdir(parents=True)
    (state / "config.json").write_text("{}")
    native = canary.Native("Linux", "", private.base, (private.base,))
    (state / "runtime-use.lock").touch()
    units = [dict(platform="Linux", source=str(path), sha256="c" * 64)
             for _, path, _, _ in native.files(private)]
    snapshot = dict(fingerprint="b" * 64, supervision=native.placement(), units=units)
    monkeypatch.setattr(canary.Native, "observe", lambda _: native)
    monkeypatch.setattr(active_config, "read_current_config", lambda *a, **kw: snapshot)
    monkeypatch.setattr(canary, "assert_native_absent", lambda *a, **kw: None)

    class Draining(RecordedQuiet):
        def call(self, verb, *args, **kwargs):
            assert verb == "svc_activation_quiet"
            return subprocess.CompletedProcess([], 1, "", "still exiting")

    with pytest.raises(RuntimeError, match="quiescence|svc_activation_quiet"):
        canary._teardown(private, Draining())
    assert private.marker.exists()


@pytest.mark.parametrize("manager,state,refusal", [
    ("Darwin", "unchanged unloaded inactive", None),
    ("Darwin", "unchanged loaded inactive", None),
    ("Linux", "enabled loaded failed", None),
    ("Linux", "disabled loaded inactive", None),
    ("Darwin", "unchanged unloaded inactive", "held"),
    ("Darwin", "unchanged loaded inactive", "changed"),
    ("Linux", "enabled loaded failed", "unproved"),
    ("Linux", "unknown", "unknown"),
])
def test_interrupted_recorder_enrollment(private, manager, state, refusal):
    import fcntl
    from claudlobby.plane.daemon import lock_path

    native = canary.Native(manager, "gui/1" if manager == "Darwin" else "", private.base, (private.base,))
    _, file, target, endpoint = tuple(native.files(private))[-1]
    source = private.install.data_root / "runtime/_host/timers" / file.name
    source.parent.mkdir(parents=True)
    endpoint.parent.mkdir(parents=True)
    source.write_text("expected")
    file.write_text("expected")
    calls = []

    class Manager(RecordedQuiet):
        def unit_state(self, path, unit):
            if state == "unknown":
                return UnitState("disabled", "loaded", "activating")
            return UnitState(*state.split())

        def stop_job(self, *args):
            from claudlobby.standalone.supervisor import JobStopResult
            calls.append("stop_job")
            assert args == (source, file, target, 0)
            return JobStopResult(True, 0)

        def reload_manager(self):
            from claudlobby.standalone.supervisor import ManagerReload
            calls.append("svc_job_reload")
            return ManagerReload(True, 0, True)

        def call(self, verb, *args, **kwargs):
            assert verb == "svc_activation_quiet"
            if refusal == "changed":
                file.write_text("replaced")
            return subprocess.CompletedProcess([], int(refusal == "unproved"), "inactive\tno-cgroup-witness", "")

    with lock_path(endpoint).open("x") as lease:
        os.chmod(lease.name, 0o600)
        if refusal == "held":
            fcntl.flock(lease, fcntl.LOCK_EX)
        if refusal:
            with pytest.raises((RuntimeError, BlockingIOError)):
                canary._stop_recorder(private, Manager(), native, file, target, endpoint)
            assert file.is_file() and "stop_job" not in calls
        else:
            canary._stop_recorder(private, Manager(), native, file, target, endpoint)
            assert not file.exists()
            assert calls.count("stop_job") == int("unloaded" not in state)
            assert calls.count("svc_job_reload") == int(manager == "Linux")


def test_rendered_bot_units_override_manager_plane_routing(scratch_plane_env, monkeypatch):
    import socket
    import threading
    import time
    from claudlobby.plane.daemon import PlaneDaemon
    from tests.test_plane_dispatch_in import _arrival, _received_row
    from pathlib import Path

    base = scratch_plane_env.socket_dir().resolve()
    monkeypatch.setattr(canary.Canary, "base", property(lambda self: base))
    fixture = canary.Canary(secrets.token_hex(10))
    resources = canary.get_resources()
    (base / "tmp").mkdir()
    (base / "home").mkdir()
    foreign = base / "other.sock"
    with socket.socket(socket.AF_UNIX) as sentinel, canary._isolated(fixture):
        sentinel.bind(str(foreign))
        sentinel.listen()
        sentinel.setblocking(False)
        config = base / "home/.config/claudlobby"
        config.mkdir(parents=True)
        (config / "system.yaml").write_text(f"host:\n  unit_prefix: {fixture.prefix}\n")
        directory = base / "home/Library/LaunchAgents"
        directory.mkdir(parents=True)
        native = canary.Native("Darwin", f"gui/{os.getuid()}", directory, (directory,))
        snapshot = canary.prepare(base, fixture.prefix, resources, native.placement())
        bots = [unit for unit in snapshot["units"] if unit["scope"] == "bot"]
        assert len(bots) == 4
        manager = {"PLANE_SOCKET": str(foreign), "PLANE_EMIT_DISABLED": "1"}
        root = fixture.install.data_root
        sock = Path(fixture.describe()["socket"])
        daemon = PlaneDaemon(root, socket_override=sock)
        thread = threading.Thread(target=lambda: daemon.serve(install_signals=False), daemon=True)
        thread.start()
        probes = ["msg_" + secrets.token_hex(16) for _ in bots]
        try:
            deadline = time.monotonic() + 10
            while not sock.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert sock.is_socket()
            for unit, msgid in zip(bots, probes):
                env = constructed_env(**{**manager, **unit["environment"]})
                assert env["PLANE_EMIT_DISABLED"] == "0"
                assert env["PLANE_SOCKET"] == fixture.describe()["socket"]
                assert Path(env["HOME"]) == base / "home"
                # Replay the provider's real submit hooks with manager defaults.
                cwd = Path(unit["working_directory"])
                # A native manager's environment must not opt a default fixture into the dialog.
                config_lines = (cwd / "bot.conf").read_text().splitlines()
                assert "export CANARY_MANAGER_DIALOG=0" in config_lines
                if unit["bot"] == "manager":
                    assert "export CANARY_SLOW_MANAGER=0" in config_lines
                if unit["bot"] == "worker":
                    assert "export CANARY_RECORD_TIERS=0" in config_lines
                settings = json.loads((cwd / ".claude/settings.local.json").read_text())
                # A hook's record gets one second, and a miss holds back the next bots' records too. A busy
                # computer can take longer, and this is about where a record goes.
                env.update(BOT_ID=unit["bot"], FLEET_NAME=unit["fleet"], PLANE_SOCKET_DEADLINE_HOOK_S="10")
                payload = json.dumps(dict(hook_event_name="UserPromptSubmit", session_id="canary",
                                          cwd=str(cwd), prompt=_arrival("fixture input", msgid)))
                for group in settings["hooks"]["UserPromptSubmit"]:
                    for hook in group["hooks"]:
                        subprocess.run(["/bin/bash", "-c", hook["command"]], input=payload,
                                       env=env, cwd=cwd, text=True, timeout=15, check=True)
            assert {row["msg_id"] for row in _received_row(root)} == set(probes)
        finally:
            daemon.stop()
            thread.join(timeout=10)
        with pytest.raises(BlockingIOError):
            sentinel.accept()


@pytest.mark.parametrize("observation", ["missing", "foreign", "unavailable", "bound", "malformed"])
def test_linux_recorder_copy_before_reload_reobserves_pinned_unit(private, monkeypatch, observation):
    """Exercise the real adapter's refusal when not-found still has a file."""
    from tests.conftest import _write_exec

    native = canary.Native("Linux", "", private.base, (private.base,))
    _, file, target, endpoint = tuple(native.files(private))[-1]
    source = private.install.data_root / "runtime/_host/timers" / file.name
    source.parent.mkdir(parents=True)
    endpoint.parent.mkdir(parents=True)
    source.write_text("expected")
    file.write_text("expected")
    _write_exec(private.base / "uname", "#!/bin/bash\necho Linux\n")
    _write_exec(private.base / "systemctl", """#!/bin/bash
set -eu
case "$2" in
    daemon-reload) echo reload >> "$TEST_BASE/calls" ;;
    show)
        if [ "$OBSERVATION" = unavailable ]; then exit 1; fi
        case "$3" in
            *FragmentPath,WorkingDirectory*)
                load=not-found
                path=
                env=
                case "$OBSERVATION" in
                    foreign) load=loaded; path=/other/unit.service ;;
                    bound) env=OTHER=1 ;;
                    malformed) echo Id=duplicate ;;
                esac
                printf 'Id=%s\nLoadState=%s\nActiveState=inactive\nUnitFileState=\nFragmentPath=%s\n' "$4" "$load" "$path"
                printf 'WorkingDirectory=\nEnvironment=%s\nDropInPaths=\nNeedDaemonReload=no\nTriggers=\nTriggeredBy=\n' "$env"
                exit 0 ;;
        esac
        if [ ! -e "$TEST_BASE/calls" ]; then
            load=not-found
            path=
            if [ "$OBSERVATION" = foreign ]; then load=loaded; path=/other/unit.service; fi
        else
            load=loaded
            path="$TEST_BASE/$4"
        fi
        printf 'Id=%s\\nLoadState=%s\\nActiveState=inactive\\nSubState=dead\\n' "$4" "$load"
        printf 'UnitFileState=disabled\\nFragmentPath=%s\\nControlGroup=\\nMainPID=0\\nControlPID=0\\n' "$path"
        ;;
    *) exit 1 ;;
esac
""")
    monkeypatch.setenv("OBSERVATION", observation)
    monkeypatch.setenv("TEST_BASE", str(private.base))
    monkeypatch.setenv("PATH", str(private.base) + ":/usr/bin:/bin")
    from claudlobby.standalone.supervisor_systemd import Systemd
    monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd)
    adapter = canary.Adapter()
    with pytest.raises(canary.InventoryError):
        adapter.unit_state(file, target)
    if observation != "missing":
        with pytest.raises(canary.InventoryError):
            canary._stop_recorder(private, adapter, native, file, target, endpoint)
        assert not (private.base / "calls").exists()
        assert file.read_text() == "expected"
        return
    # The reloaded unit has an unsupported child policy. Retain it.
    with pytest.raises(canary.InventoryError, match="child policy"):
        canary._stop_recorder(private, adapter, native, file, target, endpoint)
    assert (private.base / "calls").read_text() == "reload\n"
    assert file.read_text() == "expected"


def test_fixture_dependencies_survive_export_removal(scratch_plane_env):
    from pathlib import Path
    from claudlobby.canary_fixture import install_fixture
    from claudlobby.standalone.installation import Installation

    base = scratch_plane_env.socket_dir().resolve()
    install = Installation(base / "install", base / "data")
    resources = canary.get_resources()
    package = Path(canary.__file__).parent
    install_fixture(install, resources, package, package.parent / "requirements-runtime.lock")
    # Check the allowlist against every installed core requirement,
    # including applicable transitive dependencies but no optional extras.
    from importlib.metadata import distribution
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    sites, = install.environment.glob("lib/python*/site-packages")
    assert not list(sites.glob("*.pth"))
    pending = ["claudlobby"]
    seen = set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        dist = distribution(name)
        if name != "claudlobby":
            assert any(f.suffix == ".py" and ".." not in f.parts and not f.is_absolute()
                       and (sites / f).is_file() for f in dist.files), name
        for spec in dist.requires or ():
            dep = Requirement(spec)
            if not dep.marker or dep.marker.evaluate({"extra": ""}):
                pending.append(canonicalize_name(dep.name))

    # Import the actual teardown owner using only this private environment.
    subprocess.run([install.environment / "bin/python", "-I", "-c", """
from pathlib import Path
import jinja2, pydantic, sys, yaml
sys.path.insert(0, sys.argv[1])
from claudlobby.job_operations import stop_job
from pydantic import BaseModel
for module in (yaml, jinja2, pydantic):
    assert Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
""", install.source], check=True, env=constructed_env(), cwd=base)


STOP_INVENTORY_RACES = (
    "settled", "unresolved", "changed", "vanished", "other-unit", "untyped", "partial",
    "paired", "mixed", "print-only",
)


@pytest.mark.parametrize("case", [
    "gone", "wrong-target", "still-loaded", "still-running", "refused", *STOP_INVENTORY_RACES,
])
def test_unverified_bot_stop_needs_positive_absence_and_drain(private, monkeypatch, case):
    """Only a confirmed pre-stop race can be retried. A late failure requires proof."""
    import hashlib
    from types import SimpleNamespace
    from claudlobby import active_config

    private.mark("b" * 64)
    state = private.install.data_root / "state"
    state.mkdir(parents=True)
    (state / "config.json").write_text("{}")
    (state / "runtime-use.lock").touch()
    native = canary.Native("Darwin", "gui/42", private.base, (private.base,))
    files = list(native.files(private))
    _, file, target, endpoint = files[0]
    file.write_bytes(b"owned")
    if case in {"still-loaded", "still-running"}:
        # The next consumer must not be stopped before the first is proved quiet.
        files[1][1].write_bytes(b"owned")
    units = [dict(platform=native.manager, source=str(path), sha256=hashlib.sha256(b"owned").hexdigest())
             for _, path, _, _ in files]
    snapshot = dict(fingerprint="b" * 64, supervision=native.placement(), units=units)
    monkeypatch.setattr(canary.Native, "observe", lambda _: native)
    calls = []

    def current(*args, **kwargs):
        if case == "vanished" and calls:
            file.unlink()  # disappears during the second publication read
        return snapshot

    monkeypatch.setattr(active_config, "read_current_config", current)
    settles = case in {"settled", "paired"}

    def stop(args, **kw):
        calls.append(args[-4:])
        if settles and len(calls) == 2:
            file.unlink()
            return subprocess.CompletedProcess(args, 0, json.dumps({"ok": True, "data": {}}), "")
        if case in STOP_INVENTORY_RACES:
            if case == "changed":
                file.write_bytes(b"foreign")
            name = "other.plist" if case == "other-unit" else file.name
            changed = f"{name}: declared launchd activity changed during inventory"
            printed = "cannot observe effective definition: launchd list/print activity changed"
            issues = {
                "paired": f"{name}: {printed}; {changed}",
                "mixed": f"other.plist: {printed}; {changed}",
                "print-only": f"{name}: {printed}",
            }
            cause = "incomplete enrollment inventory: " + issues.get(case, changed)
            data = dict(fleet="canary", bot="manager", requested="stop", native_outcome="unattempted",
                        runtime_state="unknown", cause=cause)
            if case == "untyped":
                del data["native_outcome"]
            if case == "partial":
                data["native_outcome"] = "unknown"
            response = {"ok": False, "command": "bot.stop", "data": data,
                        "error": {"code": "unavailable", "message": f"bot native state cannot be established: {cause}"}}
            return subprocess.CompletedProcess(args, 6, json.dumps(response), "")
        file.unlink()
        response = {"ok": False, "command": "bot.stop",
                    "data": {"native_outcome": "unknown", "target": "other" if case == "wrong-target" else target},
                    "error": {"code": "conflict" if case == "refused" else "unavailable",
                              "message": "unknown stop result"}}
        return subprocess.CompletedProcess(args, 4, json.dumps(response), "")

    def absent(adapter, **kwargs):
        if case == "still-loaded" and kwargs["target"] == target:
            raise RuntimeError("loaded")

    def quiet(adapter, **kwargs):
        if kwargs["target"] == target:
            assert kwargs["socket_path"] == endpoint
            if case == "still-running":
                raise RuntimeError("not drained")
        return SimpleNamespace(details={"socket_state": "absent"})

    monkeypatch.setattr(canary.subprocess, "run", stop)
    monkeypatch.setattr(canary.time, "sleep", lambda _: None)
    monkeypatch.setattr(canary, "assert_native_absent", absent)
    monkeypatch.setattr(canary, "assert_quiescent", quiet)
    if case == "gone" or settles:
        canary._teardown(private, object())
        assert not private.base.exists()
    else:
        with pytest.raises(RuntimeError, match="unknown stop result|loaded|not drained|changed|cannot be established"):
            canary._teardown(private, object())
        assert private.marker.exists()
    assert calls == [["bot", "stop", "manager", "--now"]] * (2 if settles or case == "unresolved" else 1)


@pytest.mark.parametrize("case", [
    "settled", "several", "unresolved", "ownership", "effect", "changed", "linux", "partial", "untyped",
])
def test_recorder_rechecks_only_pre_effect_inventory(private, monkeypatch, case):
    manager = "Linux" if case == "linux" else "Darwin"
    native = canary.Native(manager, "gui/1" if manager == "Darwin" else "", private.base, (private.base,))
    _, file, target, endpoint = tuple(native.files(private))[-1]
    source = private.install.data_root / "runtime/_host/timers" / file.name
    source.parent.mkdir(parents=True)
    source.write_text("expected")
    file.write_text("expected")
    calls = []

    class Manager:
        def unit_state(self, path, unit):
            return UnitState("unchanged", "loaded", "active")

    def request(args, **kw):
        assert args[-5:] == ["host", "supervision", "stop", "--host-job", "plane-daemon"]
        calls.append(args)
        cause = "incomplete enrollment inventory: transient.plist: loaded ownership remained unobservable"
        if case in {"several", "unresolved", "ownership"}:
            from claudlobby.commands.bot_runtime import failure_cause
            cause = failure_cause(ValueError(cause + "; another.plist: loaded ownership remained unobservable" * 12))
        data = {"cause": cause}
        if case not in {"ownership", "untyped"}:
            data["loaded_ownership_unobservable"] = True
        if case == "effect":
            data["members"] = [{"outcome": "unknown"}]
        if case == "changed":
            file.write_text("changed")
        ok = case in {"settled", "several"} and len(calls) == 2
        response = {"command": "host.supervision.stop", "ok": ok, "data": data,
                    "error": {"code": "unavailable", "message": "operator ancestry could not be verified: " + cause}}
        if case == "partial":
            response.pop("command")
            response["data"] = None
        return subprocess.CompletedProcess(args, 0 if ok else 4, json.dumps(response), "")

    monkeypatch.setattr(canary.subprocess, "run", request)
    monkeypatch.setattr(canary.time, "sleep", lambda _: None)
    if case in {"settled", "several"}:
        canary._stop_recorder(private, Manager(), native, file, target, endpoint)
    else:
        with pytest.raises(RuntimeError, match="refused|changed"):
            canary._stop_recorder(private, Manager(), native, file, target, endpoint)
        assert file.exists()
    assert len(calls) == {"settled": 2, "several": 2, "unresolved": 3}.get(case, 1)
