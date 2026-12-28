"""Enrollment evidence on private files and recorded manager observations only."""

from dataclasses import replace
import json
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys

import pytest

from claudlobby.standalone.supervisor import PropertyRead, UnitState
from claudlobby import supervision_inventory as inventory
from claudlobby.supervision_inventory import (
    Adapter, InventoryError, UnitDeclaration, _darwin_disabled, _darwin_source, collect_enrollment,
)
from tests.package_fixtures import source_package


FIXTURES = Path(__file__).parent / "fixtures"


def _apple_xml(*, duplicate=False):
    extra = b"<key>Label</key><string>shadow</string>" if duplicate else b""
    return (b"<?xml version=1.0 encoding=UTF-8?>\n"
            b"<!DOCTYPE plist PUBLIC -//Apple//DTD PLIST 1.0//EN "
            b"http://www.apple.com/DTDs/PropertyList-1.0.dtd>\n"
            b"<plist version=1.0><dict><key>Label</key><string>com.apple.foreign</string>"
            + extra + b"<key>Program</key><string>/System/Library/foreign</string></dict></plist>")


def _spawn_scheduled(target, source, installed, *, pid=False):
    """A print of a job launchd waits to relaunch: spawn scheduled, with no PID unless asked."""
    if pid:
        return observed_print(target, source, installed).replace("\tstate = running", "\tstate = spawn scheduled", 1)
    return observed_print(target, source, installed, active=False).replace(
        "\tstate = not running", "\tstate = spawn scheduled", 1)


def test_spawn_scheduled_without_a_pid_reads_activating_for_every_caller(tmp_path):
    source = {"Label": "fixture", "ProgramArguments": ["/bin/sleep", "60"],
              "WorkingDirectory": str(tmp_path), "EnvironmentVariables": {}}
    installed = tmp_path / "fixture.plist"
    # Grounded in the native failed resident restore and in a job relaunched on every
    # failed exit (#2713): no PID, spawn scheduled. systemd shows that wait as
    # activating (auto-restart), and every caller reads it so, not only a restore.
    assert inventory._darwin_print(_spawn_scheduled("gui/501/fixture", source, installed),
                                   "gui/501/fixture")["ActiveState"] == "activating"
    # With a PID it is no known projection, and neither is any other state.
    spawned = _spawn_scheduled("gui/501/fixture", source, installed, pid=True)
    assert "\tpid = " in spawned
    with pytest.raises(InventoryError, match="unknown or transitional"):
        inventory._darwin_print(spawned, "gui/501/fixture")
    exited = observed_print("gui/501/fixture", source, installed, active=False).replace(
        "\tstate = not running", "\tstate = exited", 1)
    with pytest.raises(InventoryError, match="unknown or transitional"):
        inventory._darwin_print(exited, "gui/501/fixture")


def test_the_parking_recheck_binds_a_waiting_job_only_for_an_explicit_restore(tmp_path):
    """The list shows the waiting job with no PID (inactive) and its print reads activating:
    the recheck takes that pair only as a restore's pending binding, as before."""
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    installed = obs.add("com.fixture.worker.plist", scope="bot")
    content = installed.read_bytes()
    source = plistlib.loads(content)
    observed = _spawn_scheduled("gui/501/com.fixture.worker", source, installed)
    native = type("Native", (), {"properties": lambda *_: PropertyRead(0, observed, ""),
                                  "disabled": lambda *_: _darwin_disabled(obs.disabled),
                                  "unit_state": lambda *_: UnitState("unchanged", "loaded", "inactive")})()
    binding = dict(source=content, installed_path=str(installed), working_directory=source["WorkingDirectory"],
                   environment=source["EnvironmentVariables"],
                   original={"DisabledOverride": "unset", "EnabledState": "enabled", "LoadState": "loaded"})
    with pytest.raises(InventoryError, match="disabling, binding or load state changed"):
        inventory.validate_darwin_unit(native, "gui/501/com.fixture.worker", **binding)
    restored = inventory.validate_darwin_unit(native, "gui/501/com.fixture.worker", restore_pending=True, **binding)
    assert restored["ActiveState"] == "activating"


def test_a_bot_job_launchd_waits_to_relaunch_reads_activating_in_the_inventory(tmp_path):
    """bot start and bot stop read the bot through this inventory. The list shows the
    waiting job with no PID and its print says spawn scheduled: that one pair reads
    activating, and the list/print check still refuses every other disagreement."""
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    name = "com.fixture.worker.plist"
    installed = obs.add(name, scope="bot")
    obs.launchd[name] = _spawn_scheduled("gui/501/com.fixture.worker", plistlib.loads(installed.read_bytes()),
                                         installed)

    def collect():
        return collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(), only_names=frozenset({name})).require_complete()
    obs.launchd_active[name] = False
    (unit,) = collect().units
    assert dict(unit.properties)["ActiveState"] == "activating"
    assert unit.installed[0].path == str(installed)
    # The list shows a PID while the print waits to spawn: the two reads disagree.
    obs.launchd_active[name] = True
    with pytest.raises(InventoryError, match="launchd list/print activity changed"):
        collect()


@pytest.mark.parametrize("fault", [None, "missing-service", "foreign-service", "wrong-trigger"])
def test_added_timer_restore_observes_its_real_service_binding(tmp_path, monkeypatch, fault):
    import base64
    import hashlib
    from types import SimpleNamespace
    from claudlobby import update_services as services

    obs = Observations(tmp_path)
    service = obs.add("alpha.watch.service", "fleet")
    timer = obs.add("alpha.watch.timer", "fleet", service=service.name)
    declaration = obs.declarations[-1]
    timer.chmod(declaration.source.stat().st_mode & 0o777)
    content = declaration.source.read_bytes()
    row = {"target": timer.name, "manager": "Linux", "scheduled": True,
           "bot_binding": None, "enroll": True, "enabled": True,
           "destination": str(timer), "declaration": {
               "source": str(declaration.source), "working_directory": str(declaration.working_directory),
               "environment": list(declaration.environment)},
           "candidate": {"sha256": hashlib.sha256(content).hexdigest(),
                         "mode": declaration.source.stat().st_mode & 0o777,
                         "content": {"base64": base64.b64encode(content).decode()}}}
    # Resume the native failure point: files published, service restored,
    # timer not yet started. Inventory and ownership are the real implementation.
    progress = {"restore": "files"}
    record = {"consumers": {service.name: {"restore": "done", "intent": {
        "manager": "Linux", "scheduled": True}}, timer.name: progress}}
    saved = []
    store = SimpleNamespace(save=lambda value: saved.append(value))
    monkeypatch.setattr(services, "current_git_declarations", lambda *_: tuple(obs.declarations))
    if fault == "missing-service":
        service.unlink()
    elif fault == "foreign-service":
        service.write_bytes(service.read_bytes().replace(str(obs.root).encode(), b"/foreign"))
    elif fault == "wrong-trigger":
        obs.properties[timer.name]["Triggers"] = "foreign.service"

    from claudlobby.standalone.supervisor import ActivationResult, ManagerReload

    def start(*args, timeout):
        obs.calls.append(("svc_activation_start", args))
        return ActivationResult(True, 0)

    adapter = obs.adapter()
    adapter.activation_start = start
    adapter.reload_manager = lambda: ManagerReload(True, 0, True)
    adapter.unit_state = lambda *_: UnitState("enabled", "loaded", "active")
    if fault:
        with pytest.raises(InventoryError):
            services._restore_added(store, record, progress, row, adapter, {"data_root": str(obs.root)})
        assert not any(name == "svc_activation_start" for name, _ in obs.calls)
    else:
        services._restore_added(store, record, progress, row, adapter, {"data_root": str(obs.root)})
        assert progress["restore"] == "done" and saved
        assert {args[0] for name, args in obs.calls if name == "svc_inventory_properties"} == {
            service.name, timer.name}


def test_nonstandard_apple_xml_remains_raw_and_classifies_foreign(tmp_path, monkeypatch):
    raw = _apple_xml()
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    foreign = obs.installed / "com.apple.foreign.plist"
    foreign.write_bytes(raw)
    if sys.platform != "darwin":
        normalized = plistlib.dumps({"Label": "com.apple.foreign", "Program": "/System/Library/foreign"})
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(inventory.subprocess, "run", lambda *_, **__: subprocess.CompletedProcess([], 0, normalized, b""))
    observed = collect_enrollment(obs.root, (), adapter=obs.adapter(),
                                  bootstrap_empty=True).require_complete()
    assert observed.foreign == (str(foreign),)
    assert observed.observed_files[0].content == raw
    assert foreign.read_bytes() == raw
    obs.add("com.fixture.owned.plist", scope="bot")
    assert obs.collect().require_complete().foreign == (str(foreign),)


def test_native_plist_conversion_uses_the_remaining_inspection_budget(tmp_path, monkeypatch):
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    (obs.installed / "com.apple.foreign.plist").write_bytes(_apple_xml())
    normalized = plistlib.dumps({"Label": "com.apple.foreign", "Program": "/System/Library/foreign"})
    timeouts = []

    def convert(command, *, timeout, **kwargs):
        assert command[0] == "/usr/bin/plutil"
        timeouts.append(timeout)
        return subprocess.CompletedProcess(command, 0, normalized, b"")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(inventory.subprocess, "run", convert)
    adapter = obs.adapter(remaining=lambda: 0.25)
    collect_enrollment(obs.root, (), adapter=adapter, bootstrap_empty=True).require_complete()
    assert timeouts == [0.25]


def test_native_plist_normalization_cannot_erase_duplicate_keys(monkeypatch):
    raw = _apple_xml(duplicate=True)
    if sys.platform != "darwin":
        normalized = plistlib.dumps({"Label": "shadow", "Program": "/System/Library/foreign"})
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(inventory.subprocess, "run", lambda *_, **__: subprocess.CompletedProcess([], 0, normalized, b""))
    with pytest.raises(InventoryError, match="lost keys"):
        _darwin_source(raw)


def test_foreign_launchd_jobs_use_bounded_identity_and_ignore_pid_churn(tmp_path):
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    obs.add("com.fixture.owned.plist", scope="bot")
    foreign = obs.installed / "com.fixture.foreign.plist"
    foreign.write_bytes(plistlib.dumps({"Label": "com.fixture.foreign", "MachServices": {"foreign": True}}))
    external = obs.installed / "com.fixture.external.plist"
    external.write_bytes(plistlib.dumps({"Label": "com.fixture.external", "Program": "/Applications/Foreign",
                                        "WorkingDirectory": str(tmp_path / "external")}))
    obs.launchd["application.fixture.plist"] = (
        "gui/501/application.fixture = {\n\tpath = (submitted by runningboardd.1)\n"
        "\ttype = Submitted\n\tstate = running\n\tprogram = /Applications/Foreign\n"
        "\tdomain = gui/501 [1]\n\tpid = 123\n}\n")
    obs.launchd["com.fixture.xpc.plist"] = (
        "user/501/com.fixture.xpc = {\n\tpath = /Applications/Foreign/XPC\n"
        "\ttype = XPCService\n\tstate = running\n\tprogram = /Applications/Foreign/XPC\n"
        "\tdomain = user/501\n\tpid = 124\n}\n")
    obs.launchd["com.fixture.submitted.plist"] = (
        "gui/501/com.fixture.submitted = {\n\tpath = (submitted by runningboardd.1)\n"
        "\ttype = Submitted\n\tmanaged_by = runningboardd\n\tstate = not running\n"
        "\tprogram identifier = com.fixture.foreign\n\tdomain = gui/501 [1]\n}\n")
    catalog_reads = 0

    def runner(command, **kwargs):
        nonlocal catalog_reads
        if command[5] == "svc_inventory_properties" and command[6] == "gui/501/com.fixture.xpc":
            return subprocess.CompletedProcess(command, 113, "", 'Could not find service "com.fixture.xpc"')
        if command[5] == "svc_inventory_catalog":
            catalog_reads += 1
            text = obs.catalog()
            if catalog_reads == 2:
                text = text.replace("123\t0\tapplication.fixture", "999\t0\tapplication.fixture")
            return subprocess.CompletedProcess(command, 0, text, "")
        return obs.runner(command, **kwargs)

    from unittest.mock import Mock
    adapter = obs.adapter(runner)
    adapter.unit_owner = Mock(wraps=adapter.unit_owner)
    result = collect_enrollment(obs.root, tuple(obs.declarations), adapter=adapter).require_complete()
    assert str(foreign) in result.foreign
    assert str(external) in result.foreign
    reads = [Path(call.args[0]) for call in adapter.unit_owner.call_args_list]
    assert foreign not in reads and reads.count(external) == 1
    assert catalog_reads == 2
    assert any(function == "svc_inventory_properties" and args[0] == "user/501/com.fixture.xpc"
               for function, args in obs.calls)
    obs.launchd["application.fixture.plist"] = obs.launchd["application.fixture.plist"].replace(
        "/Applications/Foreign", str(obs.root / "private-program"))
    with pytest.raises(InventoryError, match="reviewed root or release"):
        collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner)).require_complete()


def test_exact_bot_inventory_ignores_unrelated_timer_activity_but_refuses_target_drift(tmp_path):
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    bot_name = "com.fixture.worker.plist"
    timer_name = "com.fixture.keepalive.plist"
    bot_installed = obs.add(bot_name, scope="bot")
    obs.add(timer_name, scope="host")
    timer_source = plistlib.loads((obs.installed / timer_name).read_bytes())
    obs.launchd[timer_name] = observed_print("gui/501/com.fixture.keepalive", timer_source,
                                             obs.installed / timer_name, active=False)
    # The catalog saw an active watchdog; its print saw the tick finish.
    with pytest.raises(InventoryError, match="launchd list/print activity changed"):
        obs.collect().require_complete()
    before = len(obs.calls)
    exact = frozenset({bot_name})
    observed = collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(), only_names=exact).require_complete()
    assert len(observed.units) == 1 and observed.units[0].installed[0].path == str(bot_installed)
    assert not any(function == "svc_inventory_properties" and "keepalive" in " ".join(args)
                   for function, args in obs.calls[before:])

    bot_source = plistlib.loads(bot_installed.read_bytes())
    obs.launchd[bot_name] = observed_print("gui/501/com.fixture.worker", bot_source,
                                           bot_installed, active=False)
    with pytest.raises(InventoryError, match="launchd list/print activity changed"):
        collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(), only_names=exact).require_complete()


def test_transient_foreign_names_need_fresh_absence_or_bounded_new_identity(tmp_path):
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    obs.add("com.fixture.owned.plist", scope="bot")
    for name in ("vanished", "arrived"):
        obs.launchd[f"com.fixture.{name}.plist"] = (
            f"user/501/com.fixture.{name} = {{\n\tpath = /Applications/Foreign/XPC\n"
            "\ttype = XPCService\n\tstate = running\n\tprogram = /Applications/Foreign/XPC\n"
            "\tdomain = user/501\n\tpid = 124\n}\n")
    reads = 0

    def runner(command, **kwargs):
        nonlocal reads
        function, target = command[5], command[6] if len(command) > 6 else ""
        if function == "svc_inventory_catalog":
            reads += 1
            removed = "arrived" if reads == 1 else "vanished"
            rows = [row for row in obs.catalog().splitlines() if f"com.fixture.{removed}" not in row]
            return subprocess.CompletedProcess(command, 0, "\n".join(rows) + "\n", "")
        if function == "svc_inventory_properties" and target.endswith("com.fixture.vanished"):
            return subprocess.CompletedProcess(command, 113, "", 'Could not find service "com.fixture.vanished"')
        if function == "svc_inventory_properties" and target.startswith("gui/501/com.fixture.arrived"):
            return subprocess.CompletedProcess(command, 113, "", 'Could not find service "com.fixture.arrived"')
        return obs.runner(command, **kwargs)

    collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner)).require_complete()
    obs.launchd["com.fixture.arrived.plist"] = obs.launchd["com.fixture.arrived.plist"].replace(
        "/Applications/Foreign/XPC", str(obs.root / "owned"))
    reads = 0
    with pytest.raises(InventoryError, match="new loaded ownership is unknown"):
        collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner)).require_complete()


@pytest.mark.parametrize("listed_first", [True, False], ids=["listed", "appears"])
@pytest.mark.parametrize("misses", [1, None], ids=["then_gone", "never_answers"])
def test_a_job_that_is_listed_but_gone_when_asked_is_read_again(tmp_path, monkeypatch, listed_first, misses):
    """As one of Apple's short-lived helpers is: launchd lists it, and finds no such service when asked. Only a
    later complete read passes; a job that stays like that is refused, after a bounded wait."""
    from claudlobby.supervision_inventory import UnobservableLoadedJobs, read_observed
    from tests.settle_clock import settle_clock
    waits, whole, lists = settle_clock(monkeypatch), [], []
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    obs.add("com.fixture.owned.plist", scope="bot")
    obs.launchd["com.fixture.helper.plist"] = "asked for below"

    def runner(command, **kwargs):
        function, target = command[5], command[6] if len(command) > 6 else ""
        if function == "svc_inventory_catalog":
            lists.append(1)
            if misses is not None and len(whole) > misses or not listed_first and len(lists) == 1:
                rows = [row for row in obs.catalog().splitlines() if "com.fixture.helper" not in row]
                return subprocess.CompletedProcess(command, 0, "\n".join(rows) + "\n", "")
        if function == "svc_inventory_properties" and target.endswith("com.fixture.helper"):
            return subprocess.CompletedProcess(command, 113, "", 'Could not find service "com.fixture.helper"')
        return obs.runner(command, **kwargs)

    def read():
        whole.append(1)
        lists.clear()
        return collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner)).require_complete()
    if misses is None:
        with pytest.raises(UnobservableLoadedJobs, match="com.fixture.helper.plist: .*unobservable"):
            read_observed(read)
        assert len(whole) == 4 and waits == [1.0, 2.0, 2.0]
    else:
        assert read_observed(read).issues == () and len(whole) == 2 and waits == [1.0]


def test_managed_launchd_allows_only_observed_semaphore_diagnostic(tmp_path):
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    obs.add("com.fixture.owned.plist", scope="bot")
    text = obs.launchd["com.fixture.owned.plist"]
    obs.launchd["com.fixture.owned.plist"] = text.replace(
        "\n}", "\n\tsemaphores = {\n\t\tsuccessful exit => 0\n\t}\n}")
    obs.collect().require_complete()
    obs.launchd["com.fixture.owned.plist"] = obs.launchd["com.fixture.owned.plist"].replace(
        "successful exit", "unknown signal")
    with pytest.raises(InventoryError, match="semaphore diagnostic"):
        obs.collect().require_complete()


def test_selected_adapter_ownership_uses_its_interpreter_not_path_python(tmp_path, monkeypatch):
    bot = tmp_path / "bot"
    bot.mkdir()
    unit = tmp_path / "private.plist"
    unit.write_bytes(plistlib.dumps({"Label": "private", "WorkingDirectory": str(bot)}))
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    invoked = tmp_path / "ambient-python-invoked"
    fake_python = fake_bin / "python3"
    fake_python.write_text(f"#!/bin/sh\ntouch '{invoked}'\nexit 88\n")
    fake_python.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:/usr/bin:/bin")
    adapter = Adapter(source_package())

    assert adapter.unit_owner(unit, bot) == 0
    other = tmp_path / "other"
    other.mkdir()
    assert adapter.unit_owner(unit, other) == 1
    assert not invoked.exists()

    with monkeypatch.context() as patch:
        patch.setattr(sys, "executable", str(tmp_path / "missing-selected-python"))
        result = adapter.unit_owner(unit, bot)
    assert result == 3
    assert not invoked.exists()


def observed_print(target, source, installed, *, active=True, calendar=False):
    """Actual macOS 26.1 captures, with private values replaced by test identity.

    Both captures came from read-only exact-domain queries on 2026-09-28. Argument
    and environment rows retain the observed raw/tab/arrow grammar. No native
    bootstrap, bootout or enable/disable was used to produce these fixtures.
    """
    fixture = "launchctl-print-26.1-calendar.txt" if calendar else "launchctl-print-26.1-active.txt" if active else "launchctl-print-26.1-idle.txt"
    text = (FIXTURES / fixture).read_text().replace("gui/501/com.fixture.observed", target)
    text = text.replace("\tpid = 658\n", "\tpid = 710\n")  # Match Observations.catalog's active PID.
    values = {"path": str(installed), "program": source["ProgramArguments"][0],
              "working directory": source["WorkingDirectory"], "domain": "gui/501 [100002]"}
    for key, value in values.items():
        text = text.replace(f"\t{key} = <redacted>", f"\t{key} = {value}")
    start = text.index("\targuments = {\n")
    end = text.index("\t}\n", start) + len("\t}\n")
    text = text[:start] + "\targuments = {\n" + "".join("\t\t" + arg + "\n" for arg in source["ProgramArguments"]) + "\t}\n" + text[end:]
    start = text.index("\tenvironment = {\n")
    end = text.index("\t}\n", start) + len("\t}\n")
    env = {**source["EnvironmentVariables"], "OSLogRateLimit": "64", "XPC_SERVICE_NAME": source["Label"]}
    return text[:start] + "\tenvironment = {\n" + "".join(f"\t\t{key} => {value}\n" for key, value in env.items()) + "\t}\n" + text[end:]


def _launchd_batch(command, reader, **kwargs):
    domain, *labels = command[6:]
    return {target: PropertyRead.from_process(reader([*command[:5], "svc_inventory_properties", target], **kwargs))
            for target in (domain + "/" + label for label in labels)}


class RecordedAdapter(Adapter):
    """Feed the in-memory enrollment observations through their existing call log."""

    def _query(self, function, *args, timeout=30):
        return self._invoke(["fixture", "read", "", "", str(self.package.native), function, *args], timeout)

    def caller_status(self, file, target, caller):
        from claudlobby.standalone.supervisor import Caller
        return Caller(self._query("svc_activation_assert_external", str(file), target, caller).returncode)

    def caller_statuses(self, caller, pairs, *, timeout=30):
        from claudlobby.standalone.supervisor import Caller
        result = self._query("svc_activation_assert_external_each", caller,
                             *(part for pair in pairs for part in pair), timeout=timeout)
        if result.returncode == 127:
            return tuple(self.caller_status(file, target, caller) for file, target in pairs)
        result.check_returncode()
        return tuple(Caller(int(rc)) for rc in result.stdout.splitlines())

    def observe_quiet(self, file, target, group, settle_s):
        from claudlobby.standalone.supervisor import Quiet
        return Quiet(self._observation("svc_activation_quiet", str(file), target, group).strip())

    def stopped_members(self, file, target):
        result = self._query("svc_activation_cgroup_members", file, target)
        text = result.stdout.strip()
        if result.returncode or not text.isdecimal() or str(int(text)) != text:
            return None
        return int(text)

    def properties(self, *names, timeout=30):
        return PropertyRead.from_process(self._query("svc_inventory_properties", *names, timeout=timeout))

    def launchd_batch(self, domain, *labels):
        return self._query("svc_inventory_launchd_batch", domain, *labels)

    def _observation(self, function, *args):
        result = self._query(function, *args)
        if result.returncode:
            raise InventoryError(f"{function} failed ({result.returncode}): {result.stderr.strip()}")
        return result.stdout

    def catalog(self, *names):
        return self._observation("svc_inventory_catalog", *names)

    def disabled(self, domain):
        return _darwin_disabled(self._observation("svc_inventory_disabled", domain))


class Observations:
    def adapter(self, runner=None, **options):
        return RecordedAdapter(self.package, runner=runner or self.runner, **options)

    def __init__(self, tmp_path):
        self.root = tmp_path / "data"
        self.root.mkdir()
        self.installed = tmp_path / "home/config/systemd/user"
        self.installed.mkdir(parents=True)
        self.search_dirs = [self.installed]
        self.package = source_package()
        self.declarations, self.properties, self.calls = [], {}, []
        # Catalog rows/properties outside add(): ghosts, templates, instances.
        self.rows, self.extra, self.failures = [], {}, {}
        # svc_activation_quiet's (rc, stdout) per unit; a unit with none set fails the test.
        self.quiet = {}
        self.manager, self.domain = "Linux", ""
        self.disabled = '\n\tdisabled services = {\n\t}\n'
        self.launchd = {}
        self.launchd_active = {}
        self.env = {
            "CLAUDLOBBY_ROOT": str(self.root), "FLEET_ROOT": str(self.root / "local/alpha"),
            "CLAUDLOBBY_NATIVE_DIR": str(self.package.native),
            "CLAUDLOBBY_LIBRARY_DIR": str(self.package.library),
            "CLAUDLOBBY_CLI": str(tmp_path / "release/bin/claudlobby"),
            "CLAUDLOBBY_ARTIFACT_ID": "old-artifact",
        }

    def add(self, name, scope="host", *, working=None, declared=True, service=None):
        working = working or (self.root / "runtime/alpha/bots/worker" if scope == "bot" else self.root)
        working.mkdir(parents=True, exist_ok=True)
        source = self.root / "generated" / name
        source.parent.mkdir(exist_ok=True)
        if name.endswith(".plist"):
            content = plistlib.dumps({"Label": name[:-6], "WorkingDirectory": str(working),
                                     "ProgramArguments": [str(self.package.native / "start-bot.sh"), str(working)],
                                     "EnvironmentVariables": self.env})
        elif service:
            content = f"[Timer]\nUnit={service}\n".encode()
        else:
            content = (f"[Service]\nWorkingDirectory={working}\nExecStart={self.package.native}/job.sh\n"
                       + "".join(f"Environment={key}={value}\n" for key, value in self.env.items())).encode()
        source.write_bytes(content)
        target = self.installed / name
        target.write_bytes(content)
        target.chmod(0o640)
        if name.endswith(".plist"):
            self.launchd[name] = observed_print("gui/501/" + name[:-6], plistlib.loads(content), target)
            self.launchd_active[name] = True
        self.properties[name] = {
            "Id": name, "LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled",
            "FragmentPath": str(target), "WorkingDirectory": str(working) if not service else "",
            "Environment": " ".join(shlex.quote(f"{key}={value}") for key, value in self.env.items()) if not service else "",
            "ExecStart": f"{{ path={self.package.native}/job.sh ; argv[]={self.package.native}/job.sh ; }}" if not service else "",
            "DropInPaths": "", "NeedDaemonReload": "no", "Triggers": service or "", "TriggeredBy": "",
        }
        declaration = UnitDeclaration(source, scope, working, "reviewed-release", tuple(self.env.items()),
                                      fleet="alpha" if scope != "host" else None,
                                      bot="worker" if scope == "bot" else None, service=service)
        if declared:
            self.declarations.append(declaration)
        return target

    def catalog(self):
        lines = [f"manager\t{self.manager}", *(f"directory\t{path}" for path in self.search_dirs)]
        if self.manager == "Darwin":
            lines += ["domain\tgui/501", "PID\tStatus\tLabel"]
            lines += [("710" if self.launchd_active.get(name, True) else "-") + "\t0\t" + name[:-6] for name in sorted(self.launchd)]
        else:
            lines += [f"{kind}\t{name}" for kind in ("installed", "loaded") for name in sorted(self.properties)]
            lines += self.rows
        return "\n".join(lines) + "\n"

    def runner(self, command, **kwargs):
        assert command[:2] in (["/bin/bash", "-c"], ["fixture", "read"])
        assert command[4] == str(self.package.native)
        function, args = command[5], command[6:]
        if function == "svc_inventory_launchd_batch":
            return _launchd_batch(command, self.runner, **kwargs)
        self.calls.append((function, args))
        assert function in {"svc_inventory_catalog", "svc_inventory_properties", "svc_inventory_disabled",
                            "svc_activation_quiet"}
        if function == "svc_activation_quiet":
            rc, output = self.quiet[args[1]]
        elif function == "svc_inventory_catalog":
            output, rc = self.catalog(), 0
        elif function == "svc_inventory_properties" and args[0] in self.failures:
            rc, stderr = self.failures[args[0]]
            return subprocess.CompletedProcess(command, rc, "", stderr)
        elif function == "svc_inventory_properties":
            output = (self.launchd[args[0].split("/")[-1] + ".plist"] if self.manager == "Darwin" else
                      "".join(f"{key}={value}\n" for key, value in
                              {**self.extra, **self.properties}[args[0]].items()))
            rc = 0
        elif function == "svc_inventory_disabled":
            assert args == ["gui/501"]
            output, rc = self.disabled, 0
        return subprocess.CompletedProcess(command, rc, output, "")

    def collect(self):
        return collect_enrollment(self.root, tuple(self.declarations), adapter=self.adapter())


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
def test_git_inventory_keeps_exact_native_ownership_without_sealed_identity(tmp_path, manager):
    from claudlobby.standalone.installation import Installation
    obs = Observations(tmp_path)
    installation = Installation(tmp_path / "installation", obs.root)
    obs.package = replace(obs.package, installation=installation)
    obs.manager = manager
    obs.env = {"CLAUDLOBBY_ROOT": str(obs.root), "FLEET_ROOT": str(obs.root / "local/alpha"),
               "CLAUDLOBBY_INSTALLATION": str(installation.directory),
               "CLAUDLOBBY_CLI": str(installation.cli),
               "CLAUDLOBBY_NATIVE_DIR": str(installation.native),
               "CLAUDLOBBY_LIBRARY_DIR": str(installation.source / "library")}
    name = "example.worker.service" if manager == "Linux" else "example.worker.plist"
    installed = obs.add(name, scope="bot")
    declaration = replace(obs.declarations[0], release_id="")
    obs.declarations = [declaration]
    result = obs.collect().require_complete()
    assert not result.legacy_source and result.units[0].installed[0].path == str(installed)
    for key in ("CLAUDLOBBY_INSTALLATION", "CLAUDLOBBY_NATIVE_DIR", "CLAUDLOBBY_CLI"):
        changed = {**obs.env, key: str(tmp_path / "wrong")}
        obs.declarations = [replace(declaration, environment=tuple(changed.items()))]
        with pytest.raises(InventoryError, match="incomplete declaration"):
            obs.collect()
    obs.declarations = [declaration]
    installed.write_bytes(installed.read_bytes() + b"\n")
    with pytest.raises(InventoryError, match="installed bytes differ"):
        obs.collect().require_complete()


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
@pytest.mark.parametrize("scope", ["host", "fleet", "bot"])
def test_only_host_services_may_omit_fleet_context(tmp_path, manager, scope):
    obs = Observations(tmp_path)
    obs.manager = manager
    del obs.env["FLEET_ROOT"]
    target = obs.add("owner.plist" if manager == "Darwin" else "owner.service", scope)
    if scope != "host":
        with pytest.raises(InventoryError, match="incomplete declaration"):
            obs.collect()
        return

    assert len(obs.collect().require_complete().units) == 1
    # A loaded service cannot acquire fleet context absent from its reviewed unit.
    if manager == "Darwin":
        source = plistlib.loads(target.read_bytes())
        source["EnvironmentVariables"]["FLEET_ROOT"] = str(obs.root)
        obs.launchd[target.name] = observed_print("gui/501/owner", source, target)
    else:
        obs.properties[target.name]["Environment"] += f" FLEET_ROOT={obs.root}"
    with pytest.raises(InventoryError):
        obs.collect().require_complete()


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
def test_explicit_empty_bootstrap_proves_full_catalog_with_foreign_units(tmp_path, manager):
    obs = Observations(tmp_path)
    obs.manager = manager
    obs.env = {"CLAUDLOBBY_ROOT": str(tmp_path / "foreign-root")}
    foreign = obs.add("foreign.service" if manager == "Linux" else "com.foreign.plist",
                      working=tmp_path / "foreign-root", declared=False)
    original = foreign.read_bytes()
    with pytest.raises(InventoryError, match="empty generated manifest"):
        obs.collect()
    inventory = collect_enrollment(obs.root, (), adapter=obs.adapter(),
                                   bootstrap_empty=True).require_complete()
    assert inventory.bootstrap_empty is True and inventory.units == ()
    assert inventory.foreign == (str(foreign),) and inventory.observed_files[0].content == original
    assert sum(function == "svc_inventory_catalog" for function, _ in obs.calls) == 2
    assert any(function == "svc_inventory_properties" for function, _ in obs.calls)
    assert foreign.read_bytes() == original
    if manager == "Darwin":
        obs.launchd.clear()  # installed but unloaded foreign jobs still coexist
        collect_enrollment(obs.root, (), adapter=obs.adapter(),
                           bootstrap_empty=True).require_complete()
    with pytest.raises(InventoryError, match="incomplete"):
        replace(inventory, bootstrap_empty=False).require_complete()
    # A changed/unknown managed observation is not another empty host.
    obs.env = {"CLAUDLOBBY_ROOT": str(obs.root)}
    obs.add("owned.service" if manager == "Linux" else "com.owned.plist", "bot", declared=False)
    if manager == "Darwin":
        obs.launchd.clear()  # no loaded definition to reveal this owned bot
    with pytest.raises(InventoryError, match="owned consumer"):
        collect_enrollment(obs.root, (), adapter=obs.adapter(),
                           bootstrap_empty=True).require_complete()


def test_linux_bootstrap_classifies_stock_alias_mask_and_shadowed_vendor_units(tmp_path):
    obs = Observations(tmp_path)
    stock = obs.add("systemd-exit.service", declared=False)
    stock.write_text("[Unit]\nDescription=stock\n[Service]\nType=oneshot\nExecStart=/usr/bin/true\n")
    obs.properties[stock.name].update(WorkingDirectory="", Environment="", ExecStart="/usr/bin/true")

    alias = obs.add("exit-alias.service", declared=False)
    alias.unlink()
    alias.symlink_to(stock)
    obs.properties[alias.name].update(Id=stock.name, FragmentPath=str(stock),
                                      WorkingDirectory="", Environment="", ExecStart="/usr/bin/true")

    masked = obs.add("pulseaudio.service", declared=False)
    masked.unlink()
    masked.symlink_to("/dev/null")
    obs.properties[masked.name].update(LoadState="masked", UnitFileState="masked",
                                        FragmentPath="/dev/null", WorkingDirectory="",
                                        Environment="", ExecStart="")

    override = obs.add("desktop.service", declared=False)
    override.write_text(stock.read_text())
    vendor = tmp_path / "usr/lib/systemd/user"
    vendor.mkdir(parents=True)
    (vendor / override.name).write_text(stock.read_text())
    obs.search_dirs.append(vendor)
    obs.properties[override.name].update(WorkingDirectory="", Environment="", ExecStart="/usr/bin/true",
                                          DropInPaths=str(tmp_path / "override.conf"))

    inventory = collect_enrollment(obs.root, (), adapter=obs.adapter(),
                                   bootstrap_empty=True).require_complete()
    assert set(inventory.foreign) == {str(stock), str(alias), str(masked), str(override),
                                      str(vendor / override.name)}
    assert any(item.path == str(masked) and item.link == "/dev/null"
               for item in inventory.observed_files)
    inventory.check_files()
    # A foreign definition that actually names this root still refuses.
    stock.write_text(stock.read_text().replace("ExecStart=/usr/bin/true",
                                               f"ExecStart={obs.root}/owned"))
    with pytest.raises(InventoryError, match="owned consumer"):
        collect_enrollment(obs.root, (), adapter=obs.adapter(),
                           bootstrap_empty=True).require_complete()


def test_linux_runtime_mask_reporting_its_own_link_is_exact_owned_only(tmp_path, monkeypatch):
    # `mask --runtime` reports its link as FragmentPath (measured on the Pi).
    obs = Observations(tmp_path)
    runtime = tmp_path / "xdg-runtime"
    (runtime / "systemd/user").mkdir(parents=True)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    obs.search_dirs.append(runtime / "systemd/user")
    unit = obs.add("paused.service", declared=False)
    unit.unlink()
    link = runtime / "systemd/user/paused.service"
    link.symlink_to("/dev/null")
    obs.properties[unit.name].update(LoadState="masked", UnitFileState="masked-runtime",
                                     FragmentPath=str(link), WorkingDirectory="",
                                     Environment="", ExecStart="")
    inventory = collect_enrollment(obs.root, (), adapter=obs.adapter(),
                                   bootstrap_empty=True).require_complete()
    assert str(link) in inventory.foreign
    # The same link outside this user's runtime directory is not an owned mask.
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "other-runtime"))
    with pytest.raises(InventoryError, match="masked installed ownership is unknown"):
        collect_enrollment(obs.root, (), adapter=obs.adapter(),
                           bootstrap_empty=True).require_complete()


def test_linux_bootstrap_classifies_pi_ghost_special_template_and_continued_units(tmp_path):
    """Classes observed read-only on a Raspberry Pi user manager (2026-09-30)."""
    obs = Observations(tmp_path)
    blank = {"WorkingDirectory": "", "Environment": "", "ActiveState": "inactive"}
    # A dependency names a unit that exists nowhere; systemctl omits ExecStart.
    ghost = "pipewire-media-session.service"
    obs.rows.append(f"loaded\t{ghost}")
    obs.extra[ghost] = {"Id": ghost, "LoadState": "not-found", "ActiveState": "inactive",
                        "UnitFileState": "", "FragmentPath": "", "WorkingDirectory": "",
                        "Environment": "", "DropInPaths": "", "NeedDaemonReload": "no",
                        "Triggers": "", "TriggeredBy": ""}
    # A valid special unit with [Service] but no ExecStart.
    special = obs.add("systemd-exit.service", declared=False)
    special.write_text("[Unit]\nDescription=Exit the Session\n[Service]\nType=oneshot\n")
    obs.properties[special.name].update(blank)
    del obs.properties[special.name]["ExecStart"]
    # An uninstantiated template: show refuses the name, the file is still read.
    template = obs.installed / "wireplumber@.service"
    template.write_text("[Service]\nExecStart=/usr/bin/wireplumber\n")
    obs.rows.append(f"installed\t{template.name}")
    obs.failures[template.name] = (1, f"Failed to get properties: Unit name {template.name} "
                                      "is neither a valid invocation ID nor unit name.")
    instance = "wireplumber@main.service"
    obs.rows.append(f"loaded\t{instance}")
    obs.extra[instance] = {**obs.extra[ghost], "Id": instance, "LoadState": "loaded",
                           "UnitFileState": "static", "FragmentPath": str(template),
                           "ExecStart": "{ path=/usr/bin/wireplumber ; argv[]=/usr/bin/wireplumber ; }"}
    # An unrelated oneshot whose ExecStart continues across lines.
    story = obs.add("storydump-scheduling-monitor.service", declared=False)
    continued = ("[Unit]\nDescription=monitor\n[Service]\nType=oneshot\n"
                 "ExecStart=/usr/bin/python3 %h/ops/storydump/scripts/scheduling_monitor.py \\\n"
                 "    --once \\\n    --quiet\n")
    story.write_text(continued)
    obs.properties[story.name].update(blank, ExecStart="{ path=/usr/bin/python3 ; }")

    def bootstrap():
        return collect_enrollment(obs.root, (), adapter=obs.adapter(),
                                  bootstrap_empty=True).require_complete()

    inventory = bootstrap()
    assert set(inventory.foreign) == {str(special), str(template), str(story)}
    assert any(item.path == str(template) for item in inventory.observed_files)
    assert ("svc_inventory_properties", [template.name]) not in obs.calls
    assert ("svc_inventory_properties", [instance]) in obs.calls

    # Negative controls: each class still refuses when it could hide ownership.
    obs.extra[instance]["ExecStart"] = f"{{ path={obs.root}/owned ; }}"
    with pytest.raises(InventoryError, match=f"{instance}: owned consumer"):
        bootstrap()
    obs.extra[instance]["ExecStart"] = "{ path=/usr/bin/wireplumber ; }"
    template.write_text(f"[Service]\nExecStart={obs.root}/owned\n")
    with pytest.raises(InventoryError, match="wireplumber@.service: owned consumer"):
        bootstrap()
    template.write_text("[Service]\nExecStart=/usr/bin/wireplumber\n")
    obs.extra[ghost]["ActiveState"] = "active"  # a running unit is never an absent reference
    with pytest.raises(InventoryError, match=f"{ghost}: "):
        bootstrap()
    obs.extra[ghost]["ActiveState"] = "inactive"
    for hidden in (continued + f"WorkingDirectory={obs.root} \\\n    /bots\n",
                   continued.replace("    --once \\\n", "    --once \\\n# note\n")):
        story.write_text(hidden)
        with pytest.raises(InventoryError, match=f"{story.name}: installed ownership is unknown"):
            bootstrap()
    story.write_text(continued)
    bootstrap()

    # A declared unit never gets the empty-ExecStart reading.
    (tmp_path / "declared").mkdir()
    owned = Observations(tmp_path / "declared")
    owned.add("owned.service")
    owned.collect().require_complete()
    del owned.properties["owned.service"]["ExecStart"]
    with pytest.raises(InventoryError, match="missing/unknown native unit properties"):
        owned.collect().require_complete()


def test_declared_bot_deenrolled_by_stop_reads_absent_without_execstart(tmp_path):
    """Actual Pi f68 output after bot stop: systemd omits ExecStart entirely."""
    obs = Observations(tmp_path)
    name = "can1747.1745.c1747w.service"
    obs.add(name, "bot").unlink()  # de-enrolled: no installed file, no catalogue rows
    del obs.properties[name]
    absent = {"Environment": "", "WorkingDirectory": "", "Id": name, "Triggers": "",
              "TriggeredBy": "", "LoadState": "not-found", "ActiveState": "inactive",
              "FragmentPath": "", "DropInPaths": "", "UnitFileState": "", "NeedDaemonReload": "no"}
    obs.extra[name] = dict(absent)
    inventory = obs.collect().require_complete()
    (unit,) = inventory.units
    assert unit.installed == () and dict(unit.properties)["ExecStart"] == ""
    only = collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(), only_names=frozenset({name})).require_complete()
    assert only.units[0].installed == ()

    # Missing execution identity is never normalized for a present or bound unit.
    unread = (f"incomplete enrollment inventory: {name}: cannot observe effective definition: "
              "missing/unknown native unit properties")
    missing = f"{name}: missing effective native properties"
    for changed in ({"LoadState": "loaded"}, {"ActiveState": "active"},
                    {"FragmentPath": str(obs.installed / name)},
                    {"Environment": f"CLAUDLOBBY_ROOT={obs.root}"},
                    {"WorkingDirectory": str(obs.root)}):
        obs.extra[name] = {**absent, **changed}
        with pytest.raises(InventoryError) as refused:
            obs.collect().require_complete()
        assert str(refused.value) == f"{unread}; {missing}"
    # A failed one stays in systemd's memory until it is reset: the refusal names the command.
    obs.extra[name] = {**absent, "ActiveState": "failed"}
    with pytest.raises(InventoryError) as failed:
        obs.collect().require_complete()
    assert str(failed.value) == (f"{unread}; it failed and its unit file is gone: "
                                 f"run systemctl --user reset-failed {name}; {missing}")
    # Listed by the catalogue, the absent form still refuses while processes are
    # left in its cgroup (the quiet proof refuses); one that is quiet is #2700's case.
    obs.extra[name] = dict(absent)
    obs.rows.append(f"loaded\t{name}")
    obs.quiet[name] = (3, "")
    with pytest.raises(InventoryError, match="loaded consumer lacks installed source bytes"):
        obs.collect().require_complete()


def test_a_unit_listed_only_through_a_dangling_wants_link_reads_absent_when_quiet(tmp_path):
    """#2700: a unit file removed while its default.target.wants link stayed behind.

    systemd keeps listing a unit that has no file while anything still names it, in
    the same absent shape a bot stop leaves, so the catalogue reported it loaded and
    the inventory refused it as a consumer: bot start refused the bot with exit 6.
    """
    obs = Observations(tmp_path)
    name = "com.example.worker.service"
    installed = obs.add(name, "bot")
    wants = obs.installed / "default.target.wants"
    wants.mkdir()
    (wants / name).symlink_to(installed)
    installed.unlink()  # The file is gone and its link dangles, as on the host in #2700.
    del obs.properties[name]
    absent = {"Environment": "", "WorkingDirectory": "", "Id": name, "Triggers": "",
              "TriggeredBy": "", "LoadState": "not-found", "ActiveState": "inactive",
              "FragmentPath": "", "DropInPaths": "", "UnitFileState": "", "NeedDaemonReload": "no"}
    obs.extra[name] = dict(absent)
    obs.rows.append(f"loaded\t{name}")  # systemd lists it: list-units --all names it
    for witness in ("inactive\tno-cgroup-witness\n", "inactive\tcgroup-empty\n"):
        obs.quiet[name] = (0, witness)
        # Every read and bot start's own (only_names) read it as a bot that is down.
        for only_names in (None, frozenset({name})):
            obs.calls.clear()
            inventory = collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(), only_names=only_names).require_complete()
            (unit,) = inventory.units
            assert unit.installed == () and dict(unit.properties)["LoadState"] == "not-found"
            (asked,) = [args for function, args in obs.calls if function == "svc_activation_quiet"]
            assert asked[1] == name and Path(asked[0]).name == name and not Path(asked[0]).exists()

    # A process left in its cgroup is a consumer: the refusal stands.
    obs.quiet[name] = (3, "")
    with pytest.raises(InventoryError, match=f"{name}: loaded consumer lacks installed source bytes"):
        obs.collect().require_complete()

    # Outside the absent shape nothing runs the quiet proof: it refuses as before. Nor does
    # a LoadState other than not-found, which refuses by itself, whatever the shape. The
    # error and bad-setting units print an empty ExecStart= (systemctl omits an empty one) so
    # that the property parser passes them on to that guard instead of refusing them first.
    obs.quiet[name] = (0, "inactive\tno-cgroup-witness\n")
    for changed in ({"ExecStart": "{ path=/bin/true ; argv[]=/bin/true ; }"},
                    {"ExecStart": "{ path=/bin/true ; argv[]=/bin/true ; }", "WorkingDirectory": str(obs.root)},
                    {"LoadState": "error", "ExecStart": ""}, {"LoadState": "bad-setting", "ExecStart": ""}):
        obs.extra[name] = {**absent, **changed}
        obs.calls.clear()
        with pytest.raises(InventoryError, match=f"{name}: loaded consumer lacks installed source bytes"):
            obs.collect().require_complete()
        assert "svc_activation_quiet" not in [function for function, _ in obs.calls]

    # A unit systemd shows loaded, with its definition, that the catalogue does not list (the
    # two reads disagree) never reaches the shape check: only the LoadState guard refuses it here.
    obs.rows.remove(f"loaded\t{name}")
    obs.extra[name] = {**absent, "LoadState": "loaded", "FragmentPath": str(installed),
                       "ExecStart": "{ path=/bin/true ; argv[]=/bin/true ; }"}
    obs.calls.clear()
    with pytest.raises(InventoryError, match=f"{name}: loaded consumer lacks installed source bytes"):
        obs.collect().require_complete()
    assert "svc_activation_quiet" not in [function for function, _ in obs.calls]


def test_empty_bootstrap_refuses_unknown_catalog_and_prior_selection(tmp_path):
    obs = Observations(tmp_path)
    foreign = obs.add("foreign.service", working=tmp_path / "foreign-root", declared=False)
    obs.properties[foreign.name]["Environment"] = ""
    del obs.properties[foreign.name]["Id"]
    with pytest.raises(InventoryError, match="cannot observe"):
        collect_enrollment(obs.root, (), adapter=obs.adapter(),
                           bootstrap_empty=True).require_complete()
    obs.root.joinpath("state").mkdir()
    obs.root.joinpath("state/selected-release.json").write_text(json.dumps(
        {"schema": 1, "activation_id": "prior", "release_id": "prior", "plan_id": "prior"}))
    with pytest.raises(InventoryError, match="prior release selection"):
        collect_enrollment(obs.root, (), adapter=obs.adapter(), bootstrap_empty=True)


def test_unsealed_darwin_source_keeps_exact_unit_ownership_without_release_claim(tmp_path):
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    obs.env = {"CLAUDLOBBY_ROOT": str(obs.root)}
    installed = obs.add("com.legacy.owned.plist")
    obs.declarations[0] = replace(obs.declarations[0], release_id="")
    with pytest.raises(InventoryError, match="incomplete declaration"):
        obs.collect()
    inventory = collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(), legacy_source=True).require_complete()
    assert inventory.legacy_source is True
    assert inventory.units[0].installed[0].content == installed.read_bytes()
    installed_source = plistlib.loads(installed.read_bytes())
    installed_source["EnvironmentVariables"]["PATH"] = "/reviewed/legacy/bin"
    installed.write_bytes(plistlib.dumps(installed_source))
    obs.launchd[installed.name] = observed_print("gui/501/com.legacy.owned", installed_source, installed)
    sealed_env = {**obs.env, "CLAUDLOBBY_NATIVE_DIR": str(obs.package.native),
                  "CLAUDLOBBY_LIBRARY_DIR": str(obs.package.library),
                  "CLAUDLOBBY_CLI": str(tmp_path / "release/bin/claudlobby"),
                  "CLAUDLOBBY_ARTIFACT_ID": "reviewed", "FLEET_ROOT": str(obs.root / "local/alpha")}
    with pytest.raises(InventoryError, match="installed bytes differ"):
        collect_enrollment(obs.root, (replace(obs.declarations[0], release_id="reviewed-release",
                                              environment=tuple(sealed_env.items())),),
                           adapter=obs.adapter()).require_complete()
    inventory = collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(), legacy_source=True).require_complete()
    assert inventory.units[0].generated.content != inventory.units[0].installed[0].content
    obs.launchd[installed.name] = obs.launchd[installed.name].replace("/reviewed/legacy/bin", "/other/bin")
    with pytest.raises(InventoryError, match="loaded launchd definition differs"):
        collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(), legacy_source=True).require_complete()
    installed.write_bytes(installed.read_bytes() + b"\n")
    with pytest.raises(InventoryError, match="enrollment file changed"):
        inventory.check_files()






def test_all_scopes_bytes_links_and_exact_candidate_cleanup(tmp_path):
    obs = Observations(tmp_path)
    obs.add("host.service")
    obs.add("alpha.watch.service", "fleet")
    obs.add("alpha.watch.timer", "fleet", service="alpha.watch.service")
    bot = obs.add("alpha.worker.service", "bot")
    foreign = obs.add("foreign.worker.service", working=tmp_path / "unrelated", declared=False)
    obs.properties[foreign.name]["Environment"] = f"CLAUDLOBBY_ROOT={tmp_path / 'unrelated'}"
    foreign.write_bytes(foreign.read_bytes().replace(
        f"Environment=CLAUDLOBBY_ROOT={obs.root}\n".encode(),
        f"Environment=CLAUDLOBBY_ROOT={tmp_path / 'unrelated'}\n".encode()))
    # Native timer interfaces omit Service-only properties rather than emitting
    # empty values. Do not certify a contract native systemd never supplies.
    for key in ("Environment", "WorkingDirectory", "ExecStart"):
        del obs.properties["alpha.watch.timer"][key]
    # An installed symlink is part of the saved source, not a copied file.
    bot.unlink()
    bot.symlink_to(obs.declarations[-1].source)
    inventory = obs.collect().require_complete()
    assert {unit.declaration.scope for unit in inventory.units} == {"host", "fleet", "bot"}
    assert inventory.foreign == (str(foreign),)
    worker = next(unit for unit in inventory.units if unit.target == bot.name)
    assert worker.installed[0].link == str(obs.declarations[-1].source)
    assert worker.installed[0].content == worker.generated.content
    assert inventory.units[0].installed[0].mode == 0o640
    assert inventory.digest == obs.collect().digest
    assert inventory.payload()["units"][0]["generated"]["content"]["base64"]
    recovery = replace(inventory, units=inventory.units[:1])
    assert {unit.target for unit in inventory.candidate_only(recovery)} == {
        "alpha.watch.service", "alpha.watch.timer", "alpha.worker.service"}
    assert foreign.read_bytes()  # inventory never writes or removes
    bot.unlink()
    bot.write_text("changed")
    with pytest.raises(InventoryError, match="changed"):
        inventory.check_files()


@pytest.mark.parametrize("fault, expected", [
    ("torn", "installed bytes differ"), ("reload", "stale"),
    ("dropin", "overridden"), ("release", "release identity differs"),
    ("missing", "lacks installed source"), ("extra", "absent from generated manifest"),
    ("timer", "different service"), ("empty", "empty generated manifest"),
    ("unbound", "absent from generated manifest"), ("query", "missing/unknown native unit properties"),
])
def test_incomplete_or_foreign_evidence_never_becomes_cleanup_authority(tmp_path, fault, expected):
    obs = Observations(tmp_path)
    unit = obs.add("worker.service", "bot")
    if fault == "torn":
        unit.write_text(f"[Service]\nWorkingDirectory={tmp_path / 'foreign'}\n")
    elif fault == "reload":
        obs.properties[unit.name]["NeedDaemonReload"] = "yes"
    elif fault == "dropin":
        obs.properties[unit.name]["DropInPaths"] = "/override.conf"
    elif fault == "release":
        obs.properties[unit.name]["Environment"] = obs.properties[unit.name]["Environment"].replace("old-artifact", "new-artifact")
    elif fault == "missing":
        unit.unlink()  # still loaded: never read absence as no consumer
    elif fault == "extra":
        obs.add("renamed-old-prefix.service", "bot", declared=False)
    elif fault == "timer":
        timer = obs.add("worker.timer", "bot", service=unit.name)
        obs.properties[timer.name]["Triggers"] = "foreign.service"
    elif fault == "unbound":
        extra = obs.add("unbound.service", working=tmp_path / "unknown", declared=False)
        obs.properties[extra.name]["Environment"] = ""
    elif fault == "query":
        del obs.properties[unit.name]["Id"]
    else:
        obs.declarations.clear()
    with pytest.raises(InventoryError, match=expected):
        obs.collect().require_complete()


@pytest.mark.parametrize("override", ["enabled", "disabled", "unset"])
def test_launchd_proves_reviewed_effective_identity_and_disabled_override(tmp_path, override):
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    target = obs.add("alpha.worker.plist", "bot")
    if override != "unset":
        obs.disabled = f'\n\tdisabled services = {{\n\t\t"alpha.worker" => {override}\n\t}}\n'
    inventory = obs.collect().require_complete()
    props = dict(inventory.units[0].properties)
    assert props["ActiveState"] == "active"
    assert props["DisabledOverride"] == override
    assert props["EnabledState"] == (override if override != "unset" else "enabled")
    assert props["UnitFileState"] == "unchanged"  # shared pause token preserves overrides
    assert inventory.units[0].target == "gui/501/alpha.worker"
    assert props["FragmentPath"] == str(target)
    source = plistlib.loads(target.read_bytes())
    obs.launchd[target.name] = observed_print("gui/501/alpha.worker", source, target, active=False)
    obs.launchd_active[target.name] = False
    assert dict(obs.collect().require_complete().units[0].properties)["ActiveState"] == "inactive"
    obs.launchd[target.name] = observed_print("gui/501/alpha.worker", source, target, active=False, calendar=True)
    assert dict(obs.collect().require_complete().units[0].properties)["ActiveState"] == "inactive"
    # A genuinely unloaded installed job has a known override/default without
    # inventing an effective running definition or interpreting print failure.
    obs.launchd.clear()
    props = dict(obs.collect().require_complete().units[0].properties)
    assert props["LoadState"] == "unloaded" and props["ActiveState"] == "inactive"
    if override == "unset":
        source["Disabled"] = True
        target.write_bytes(plistlib.dumps(source))
        obs.declarations[0].source.write_bytes(target.read_bytes())
        assert dict(obs.collect().require_complete().units[0].properties)["EnabledState"] == "disabled"


def test_launchd_preserves_unrelated_plist_without_working_directory(tmp_path):
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    obs.add("alpha.worker.plist", "bot")
    other = obs.add("com.fixture.unrelated.plist", working=tmp_path / "other", declared=False)
    source = {"Label": other.stem, "ProgramArguments": ["/usr/bin/true"], "EnvironmentVariables": {}}
    other.write_bytes(plistlib.dumps(source))
    printed = observed_print("gui/501/" + other.stem, {**source, "WorkingDirectory": str(tmp_path / "other")}, other)
    obs.launchd[other.name] = printed.replace(f"\tworking directory = {tmp_path / 'other'}\n", "")
    assert obs.collect().require_complete().foreign == (str(other),)


@pytest.mark.parametrize("field", ["path", "program", "arguments", "environment", "domain", "unknown", "duplicate"])
def test_launchd_loaded_drift_or_unknown_shape_never_matches_installed_plist(tmp_path, field):
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    target = obs.add("alpha.worker.plist", "bot")
    value = obs.launchd[target.name]
    if field in ("path", "program"):
        value = value.replace(f"\t{field} = ", f"\t{field} = /foreign", 1)
    elif field == "arguments":
        value = value.replace("\targuments = {\n", "\targuments = {\n\t\tunexpected-arg\n")
    elif field == "environment":
        value = value.replace("CLAUDLOBBY_ARTIFACT_ID => old-artifact", "CLAUDLOBBY_ARTIFACT_ID => stale-artifact")
    elif field == "domain":
        value = value.replace("domain = gui/501", "domain = user/501")
    elif field == "unknown":
        value = value.replace("\tprogram = ", "\tnew launch override = unrecognized\n\tprogram = ")
    else:
        value = value.replace("\tstate = running", "\tstate = running\n\tstate = not running")
    obs.launchd[target.name] = value
    with pytest.raises(InventoryError, match="incomplete enrollment"):
        obs.collect().require_complete()


def test_disabled_capture_uses_observed_enums_and_refuses_duplicate_or_unknown_rows():
    captured = (FIXTURES / "launchctl-disabled-26.1.txt").read_text()
    assert set(_darwin_disabled(captured).values()) == {"enabled", "disabled"}
    with pytest.raises(InventoryError, match="unknown"):
        _darwin_disabled(captured.replace("=> enabled", "=> false"))
    with pytest.raises(InventoryError, match="duplicate"):
        _darwin_disabled('\tdisabled services = {\n\t\t"duplicate" => enabled\n\t\t"duplicate" => disabled\n\t}\n')


def test_selected_adapter_catalog_uses_recording_native_functions(tmp_path, monkeypatch):
    from claudlobby.standalone.supervisor_systemd import Systemd
    monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd)
    trace = []

    def recording(command, **kwargs):
        trace.append(command)
        assert kwargs["text"] is False
        output = {"show": str(tmp_path), "list-unit-files": "worker.service enabled enabled",
                  "list-units": "worker.service loaded active running Fixture"}
        return subprocess.CompletedProcess(command, 0, output[command[2]].encode(), b"")

    adapter = Adapter(source_package(), runner=recording)
    assert adapter.catalog() == (
        f"manager\tLinux\ndirectory\t{tmp_path}\ninstalled\tworker.service\nloaded\tworker.service\n")
    assert [cmd[2] for cmd in trace] == ["show", "list-unit-files", "list-units"]
    with pytest.raises(InventoryError, match="unsupported"):
        adapter.call("svc_inventory_catalog")


@pytest.mark.parametrize("xdg", [None, "/usr/share:/var/lib/snapd/desktop"])
def test_linux_catalog_uses_running_manager_paths_not_caller_xdg(tmp_path, monkeypatch, xdg):
    from claudlobby.standalone.supervisor_systemd import Systemd
    monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd)
    if xdg is None:
        monkeypatch.delenv("XDG_DATA_DIRS", raising=False)
    else:
        monkeypatch.setenv("XDG_DATA_DIRS", xdg)

    def recording(command, **kwargs):
        assert command[:2] == ["systemctl", "--user"]
        text = {"show": b"/manager/config /manager/data\n", "list-unit-files": b"", "list-units": b""}
        return subprocess.CompletedProcess(command, 0, text[command[2]], b"")

    assert Adapter(source_package(), runner=recording).catalog() == (
        "manager\tLinux\ndirectory\t/manager/config\ndirectory\t/manager/data\n")


@pytest.mark.parametrize("value,rc", [
    ("", 0), ("relative", 0), ("/valid relative", 0),
    ("/valid\n/other", 0), ("/valid\t/other", 0),
    (r"/escaped\x20path", 0), ("/valid", 1),
])
def test_linux_catalog_refuses_unavailable_or_malformed_manager_paths(tmp_path, monkeypatch, value, rc):
    from claudlobby.standalone.supervisor_systemd import Systemd
    monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd)
    def recording(command, **kwargs):
        assert command[2] == "show"
        return subprocess.CompletedProcess(command, rc, value.encode(), b"")

    with pytest.raises(InventoryError, match="svc_inventory_catalog failed"):
        Adapter(source_package(), runner=recording).catalog()


def test_linux_catalog_keeps_escaped_services_but_skips_non_consumers(tmp_path):
    text = (f"manager\tLinux\ndirectory\t{tmp_path}\n"
            "loaded\tdev-disk-by\\x2dpartuuid-02.device\n"
            "loaded\tapp-browser\\x2dworker.scope\n"
            "installed\tdesktop-foo\\x2dbar.service\n"
            "loaded\tdesktop-foo\\x2dbar.service\n")
    manager, _, _, names, loaded = inventory._catalog(text)
    assert manager == "Linux"
    assert names == {r"desktop-foo\x2dbar.service"}
    assert set(loaded) == names
    with pytest.raises(InventoryError, match="unknown adapter catalog row"):
        inventory._catalog(text.replace(r"foo\x2dbar", r"foo\x2gbar"))


def _second_catalog(obs, change):
    """``obs.runner`` with ``change(text)`` applied to every catalog read after the first."""
    reads = []

    def runner(command, **kwargs):
        if command[5] == "svc_inventory_catalog":
            reads.append(command)
            text = obs.catalog()
            return subprocess.CompletedProcess(command, 0, change(text) if len(reads) > 1 else text, "")
        return obs.runner(command, **kwargs)
    return runner, reads


def test_linux_reread_ignores_units_the_inventory_never_reads(tmp_path):
    """A user manager also lists scope, slice, mount, device and target units, which come and go with
    sessions, panes, mounts and devices. `_catalog` skips them, so their coming and going between the
    two reads changes nothing the inventory read, and is no catalog change."""
    obs = Observations(tmp_path)
    obs.add("alpha.watch.service", "fleet")
    runner, reads = _second_catalog(obs, lambda text: text + "".join(
        f"loaded\t{name}\n" for name in ("tmux-spawn-0a1b.scope", "run-credentials-x.mount", "app.slice",
                                        r"sys-devices-virtual-net-x\x2d1.device", "timers.target"))
                                      + "installed\tbackground.target\n")
    collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner)).require_complete()
    assert len(reads) == 2


def test_linux_catalog_change_names_the_units_that_appeared_and_went(tmp_path):
    """The refusal names what changed between the two reads: unit names only, at most five of each
    kind each way, the rest counted."""
    obs = Observations(tmp_path)
    obs.add("alpha.watch.service", "fleet")
    added = sorted(f"extra-{index}.service" for index in range(7))
    runner, _ = _second_catalog(obs, lambda text: text.replace("loaded\talpha.watch.service\n", "")
                                + "".join(f"loaded\t{name}\n" for name in added) + "installed\tnew.timer\n")
    with pytest.raises(inventory.CatalogChanged) as changed:
        collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner)).require_complete()
    assert str(changed.value) == (
        "incomplete enrollment inventory: installed/loaded catalog changed during inventory: "
        "appeared installed new.timer; appeared loaded " + ", ".join(added[:5]) + ", 2 more; "
        "went loaded alpha.watch.service")
    assert str(tmp_path) not in str(changed.value)


def test_linux_catalog_change_of_search_paths_names_no_path(tmp_path):
    obs = Observations(tmp_path)
    obs.add("alpha.watch.service", "fleet")
    runner, _ = _second_catalog(obs, lambda text: text.replace(
        f"directory\t{obs.installed}\n", f"directory\t{tmp_path / 'other'}\ndirectory\t{obs.installed}\n"))
    with pytest.raises(inventory.CatalogChanged, match="catalog changed during inventory: search paths changed$"):
        collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner)).require_complete()


def test_linux_native_properties_accepts_only_complete_systemd_escapes(monkeypatch):
    from claudlobby.standalone.supervisor_systemd import Systemd
    monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd)

    def recording(command, **kwargs):
        assert command[:3] == ["systemctl", "--user", "show"]
        return subprocess.CompletedProcess(command, 0, f"Id={command[4]}\n", "")

    adapter = Adapter(source_package(), runner=recording)
    assert adapter.properties(r"desktop-foo\x2dbar.service").require() == "Id=desktop-foo\\x2dbar.service\n"
    with pytest.raises(InventoryError, match="invalid systemd"):
        adapter.properties(r"desktop-foo\x2gbar.service")


def test_selected_adapter_queries_only_same_uid_launchd_domains(tmp_path, monkeypatch):
    from claudlobby.standalone.supervisor_launchd import Launchd
    monkeypatch.setattr("claudlobby.standalone.supervisor.select", Launchd)
    trace = tmp_path / "native-reads"
    captured = (FIXTURES / "launchctl-print-26.1-active.txt").read_text()
    disabled = (FIXTURES / "launchctl-disabled-26.1.txt").read_text()
    def recording(command, **kwargs):
        assert command[0] == "launchctl"
        with trace.open("a") as stream:
            print(*command[1:], file=stream)
        output = {"manageruid": "501", "managername": "Aqua", "print-disabled": disabled, "print": captured}
        return subprocess.CompletedProcess(command, 0, output[command[1]], "")

    adapter = Adapter(source_package(), runner=recording)
    assert adapter.properties("gui/501/com.fixture.observed").require() == captured
    assert adapter.disabled("gui/501") == _darwin_disabled(disabled)
    assert adapter.properties("user/501/com.fixture.observed").require() == captured
    with pytest.raises(InventoryError):
        adapter.properties("user/502/com.fixture.observed")
    assert adapter.disabled("user/501") == _darwin_disabled(disabled)
    with pytest.raises(InventoryError):
        adapter.disabled("user/502")
    # Read-only cross-domain support must not loosen the mutation proof.
    job = tmp_path / "com.claudlobby.update.0123456789abcdef.plist"
    job.write_text("fixture")
    with pytest.raises(InventoryError, match="domain"):
        adapter.run_update_job(job, "user/501/com.claudlobby.update.0123456789abcdef")
    assert trace.read_text().splitlines() == [
        "manageruid", "managername", "print gui/501/com.fixture.observed",
        "manageruid", "managername", "print-disabled gui/501", "manageruid", "managername",
        "manageruid", "managername", "print user/501/com.fixture.observed",
        "manageruid", "managername", "manageruid", "managername",
        "manageruid", "managername", "manageruid", "managername", "print-disabled user/501",
        "manageruid", "managername", "manageruid", "managername", "manageruid", "managername"]


#: The private word of each fixed job of the installation: the updater, and the notice of a restart.
RUN, NOTICE = "_run", "_restart-notice"


def _git_inventory_with_independent_updater(tmp_path, manager, monkeypatch, *, job_domain=None, words=(RUN,)):
    """Existing native capture grammar plus the fixed job owner's definition of each of ``words``.

    Returns the first job and the argv its service manager reports."""
    import os
    from claudlobby.standalone.installation import Installation, write_installation
    from claudlobby.standalone.update_job import update_job_definition
    obs = Observations(tmp_path)
    installation = Installation(tmp_path / "installation", obs.root)
    write_installation(installation)
    installation.bin.mkdir()
    updater = installation.bin / "claudlobby-update"
    updater.write_text("#!/bin/sh\nexit 0\n")
    updater.chmod(0o755)
    obs.package = replace(obs.package, installation=installation)
    obs.manager = manager
    obs.env = {"CLAUDLOBBY_ROOT": str(obs.root), "FLEET_ROOT": str(obs.root / "local/alpha"),
               "CLAUDLOBBY_INSTALLATION": str(installation.directory),
               "CLAUDLOBBY_CLI": str(installation.cli), "CLAUDLOBBY_NATIVE_DIR": str(installation.native),
               "CLAUDLOBBY_LIBRARY_DIR": str(installation.source / "library")}
    obs.add("example.worker.service" if manager == "Linux" else "example.worker.plist", scope="bot")
    obs.declarations = [replace(value, release_id="") for value in obs.declarations]
    domain = f"gui/{os.getuid()}" if manager == "Darwin" else ""
    executable = str(updater)
    from claudlobby.standalone.supervisor_systemd import Systemd
    from claudlobby.standalone.supervisor_launchd import Launchd
    monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd if manager == "Linux" else Launchd)
    jobs, argv = {}, {}
    for word in words:
        # The updater's own keeps the call that copied recovery support makes.
        job = update_job_definition(installation, manager=manager, domain=job_domain or domain,
                                    install_directory=obs.installed, **({} if word == RUN else {"word": word}))
        for path in filter(None, (job.source, job.installed)):
            path.write_bytes(job.content)
            path.chmod(0o644)
        if manager == "Linux":
            obs.properties[job.installed.name] = {"Id": job.target, "LoadState": "loaded", "ActiveState": "inactive",
                "UnitFileState": "enabled" if word == NOTICE else "static", "FragmentPath": str(job.installed),
                "WorkingDirectory": str(installation.directory),
                "Environment": "", "ExecStart": f"{{ path={executable} ; argv[]={executable} {word} ; }}",
                "DropInPaths": "", "NeedDaemonReload": "no", "Triggers": "", "TriggeredBy": ""}
        else:
            obs.launchd[job.installed.name] = observed_print(job.target,
                {**plistlib.loads(job.content), "EnvironmentVariables": {}}, job.installed, active=False)
            obs.launchd_active[job.installed.name] = False
        jobs[job.target] = job
        argv[job.target] = [executable, [executable, word], False, 0, 0, 0, 0, 0, 0, 0]
    names = {job.installed.name for job in jobs.values()}
    def runner(command, **kwargs):
        if command[0] == "busctl":
            assert manager == "Linux"
            target = command[-3].rsplit("/", 1)[-1].replace("_2e", ".")
            return subprocess.CompletedProcess(command, 0,
                json.dumps({"type": "a(sasbttttuii)", "data": [argv[target]]}), "")
        if command[0] == "systemctl":
            assert manager == "Linux"
            job = jobs[command[-1]]
            file_state = obs.properties[job.target]["UnitFileState"]
            return subprocess.CompletedProcess(command, 0,
                f"Id={job.target}\nLoadState=loaded\nActiveState=inactive\nSubState=dead\n"
                f"UnitFileState={file_state}\nFragmentPath={job.installed}\nControlGroup=\nMainPID=0\nControlPID=0\n", "")
        if command[0] == "launchctl":
            assert manager == "Darwin"
            return subprocess.CompletedProcess(command, 0, {"manageruid": domain.split("/")[1],
                "managername": "Aqua", "list": "PID\tStatus\tLabel\n" + "".join(f"-\t0\t{target.split('/')[-1]}\n" for target in jobs)}[command[1]], "")
        function, args = command[5], command[6:]
        if function == "svc_inventory_catalog":
            return subprocess.CompletedProcess(command, 0, obs.catalog().replace("gui/501", domain), "")
        if function == "svc_inventory_disabled":
            return subprocess.CompletedProcess(command, 0, obs.disabled, "")
        if function == "svc_inventory_properties" and manager == "Darwin":
            name = args[0].split("/")[-1] + ".plist"
            observed_domain = domain
            if name in names:
                if args[0] not in jobs:
                    return subprocess.CompletedProcess(command, 113, "", "Could not find service")
                observed_domain = args[0].rsplit("/", 1)[0]
            return subprocess.CompletedProcess(command, 0, obs.launchd[name].replace("gui/501", observed_domain), "")
        return obs.runner(command, **kwargs)
    first = next(iter(jobs))
    return obs, jobs[first], argv[first], runner


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
def test_exact_independent_updater_is_foreign_never_a_fleet_consumer(tmp_path, monkeypatch, manager):
    obs, job, _, runner = _git_inventory_with_independent_updater(tmp_path, manager, monkeypatch)
    result = collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner)).require_complete()
    assert str(job.installed) in result.foreign
    assert job.target not in {unit.target for unit in result.units}
    assert len(result.units) == 1


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
def test_the_notice_of_a_restart_is_the_one_other_exact_job(tmp_path, monkeypatch, manager):
    """The installation has two fixed jobs, and the inventory knows each by its own name, files and command."""
    obs, notice, _, runner = _git_inventory_with_independent_updater(tmp_path, manager, monkeypatch, words=(NOTICE, RUN))
    result = collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner)).require_complete()
    ours = sorted(path for path in result.foreign if "com.claudlobby.update." in path)
    assert len(ours) == 2 and str(notice.installed) in ours
    assert len(result.units) == 1 and notice.target not in {unit.target for unit in result.units}


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
@pytest.mark.parametrize("word", [RUN, NOTICE])
@pytest.mark.parametrize("defect", ["another command", "another command on file", "one more argument", "another place",
                                    "another file of its name", "another working directory"])
def test_a_fixed_jobs_name_with_anything_else_is_refused(tmp_path, monkeypatch, manager, word, defect):
    obs, job, native_argv, runner = _git_inventory_with_independent_updater(tmp_path, manager, monkeypatch, words=(word,))
    name, other = job.installed.name, NOTICE if word == RUN else RUN
    if defect == "another command":  # the other fixed job's: each name goes with its own word alone
        native_argv[1][1] = other
        if manager == "Darwin":
            obs.launchd[name] = obs.launchd[name].replace(word, other)
    elif defect == "another command on file":
        for path in filter(None, (job.source, job.installed)):
            path.write_bytes(job.content.replace(word.encode(), other.encode()))
    elif defect == "one more argument":
        native_argv[1].append("--force")
        if manager == "Darwin":
            obs.launchd[name] = obs.launchd[name].replace(word, f"{word}\n\t\t--force")
    elif defect == "another place":
        elsewhere = str(tmp_path / "elsewhere" / name)
        if manager == "Linux":
            obs.properties[name]["FragmentPath"] = elsewhere
        else:
            obs.launchd[name] = obs.launchd[name].replace(str(job.installed), elsewhere)
    elif defect == "another file of its name":
        job.installed.rename(tmp_path / name)
        job.installed.symlink_to(tmp_path / name)
    elif manager == "Linux":
        obs.properties[name]["WorkingDirectory"] = str(tmp_path)
    else:
        obs.launchd[name] = obs.launchd[name].replace(f"working directory = {obs.package.installation.directory}",
                                                      f"working directory = {tmp_path}")
    result = collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner))
    assert [issue for issue in result.issues if name in str(issue)], result.issues
    with pytest.raises(InventoryError):
        result.require_complete()
    assert job.target not in {unit.target for unit in result.units}


@pytest.mark.parametrize("target, answer", [
    ("com.claudlobby.update.0123456789abcdef.service", 0),
    ("com.claudlobby.update.restart.0123456789abcdef.service", 0),
    ("com.claudlobby.update.restart.0123456789abcde.service", 3),
    ("com.claudlobby.update.restarts.0123456789abcdef.service", 3),
    ("com.claudlobby.update.restart.0123456789abcdef.timer", 3),
])
def test_only_the_two_fixed_names_have_a_command_to_read(tmp_path, monkeypatch, target, answer):
    from claudlobby.standalone.supervisor import SupervisorRefused
    from claudlobby.standalone.supervisor_systemd import Systemd
    monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd)
    job = tmp_path / target
    job.write_text("fixture")
    calls = []

    def recording(command, **kwargs):
        calls.append(command)
        data = [["/bin/example", ["/bin/example", "_run"], False, 0, 0, 0, 0, 0, 0, 0]]
        return subprocess.CompletedProcess(command, 0, json.dumps({"type": "a(sasbttttuii)", "data": data}), "")

    adapter = Adapter(source_package(), runner=recording)
    if answer == 0:
        adapter.update_job_exec(job, target)
        assert calls[0][0] == "busctl" and calls[0][-3].endswith("/unit/" + target.replace(".", "_2e"))
    else:
        with pytest.raises(SupervisorRefused):
            adapter.update_job_exec(job, target)
        assert not calls
    if "restart" in target:
        for operation in (adapter.run_update_job, adapter.enroll_update_job):
            with pytest.raises(SupervisorRefused):
                operation(job, target)


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
@pytest.mark.parametrize("defect", ["installed", "source", "native_argv"])
def test_independent_updater_mismatch_remains_an_issue(tmp_path, monkeypatch, manager, defect):
    obs, job, native_argv, runner = _git_inventory_with_independent_updater(tmp_path, manager, monkeypatch)
    if defect == "installed":
        job.installed.write_bytes(job.content + b"\nchanged")
    elif defect == "source":
        job.source.unlink()
    elif manager == "Linux":
        native_argv[1].append("--foreign")
    else:
        obs.launchd[job.installed.name] = obs.launchd[job.installed.name].replace("_run", "_foreign")
    result = collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner))
    assert result.issues
    with pytest.raises(InventoryError):
        result.require_complete()
    assert job.target not in {unit.target for unit in result.units}


def test_gui_inventory_verifies_exact_user_domain_updater_without_quieting_it(tmp_path, monkeypatch):
    import os
    obs, job, _, runner = _git_inventory_with_independent_updater(
        tmp_path, "Darwin", monkeypatch, job_domain=f"user/{os.getuid()}")
    result = collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner)).require_complete()
    assert str(job.installed) in result.foreign
    assert job.target not in {unit.target for unit in result.units}
    assert len(result.units) == 1
    from claudlobby.standalone.update_job import observe_update_job
    with pytest.raises(InventoryError, match="launchd domain differs"):
        observe_update_job(obs.package.installation, obs.adapter(runner),
                           obs.installed, native_target=job.target)


@pytest.mark.parametrize("load,active,file_state,fragment", [
    ("not-found", "active", "", ""),
    ("masked", "inactive", "masked", "/dev/null"),
])
def test_foreign_pi_missing_execstart_is_only_parser_shape(load, active, file_state, fragment):
    """Read-only Pi capture: parked foreign active units omit an empty ExecStart."""
    observed = {"Id": "com.example.foreign.service", "LoadState": load, "ActiveState": active,
                "UnitFileState": file_state, "FragmentPath": fragment, "DropInPaths": "",
                "NeedDaemonReload": "no", "WorkingDirectory": "", "Environment": "",
                "Triggers": "", "TriggeredBy": ""}
    text = "\n".join(key + "=" + value for key, value in observed.items())
    assert inventory._properties(text, foreign=True) == {**observed, "ExecStart": ""}
    with pytest.raises(InventoryError, match="missing/unknown native unit properties"):
        inventory._properties(text)


def test_a_failed_unit_that_an_update_parked_gets_no_reset_command():
    shown = {"Id": "com.example.worker.service", "LoadState": "not-found", "ActiveState": "failed",
             "UnitFileState": "", "FragmentPath": "", "DropInPaths": "/example/worker.conf",
             "NeedDaemonReload": "no", "WorkingDirectory": "", "Environment": "", "Triggers": "", "TriggeredBy": ""}
    text = "\n".join(key + "=" + value for key, value in shown.items())
    with pytest.raises(InventoryError, match="run systemctl --user reset-failed com.example.worker.service$"):
        inventory._properties(text)
    with pytest.raises(InventoryError, match="missing/unknown native unit properties$"):
        inventory._properties(text, parked=True)


@pytest.mark.parametrize("directory", ["foreign", "owned", "relative"])
def test_native_ignore_missing_working_directory_never_uses_callers_cwd(tmp_path, monkeypatch, directory):
    """Pi gpg capture: native WorkingDirectory='!/home/example', unit owner rc2."""
    obs = Observations(tmp_path)
    obs.add("owned.service")  # Keep declared root/native anchors nonempty.
    foreign = obs.add("gpg-agent.service", declared=False)
    foreign.write_text("[Service]\nExecStart=/usr/bin/gpg-agent\n")
    assert obs.adapter().unit_owner(foreign, obs.root) == 2
    native = "!/home/example" if directory == "foreign" else "!" + str(obs.root) if directory == "owned" else "relative/path"
    obs.properties[foreign.name].update(WorkingDirectory=native, Environment="",
                                        ExecStart="{ path=/usr/bin/gpg-agent ; argv[]=/usr/bin/gpg-agent ; }")
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(obs.root))
    for cwd in (outside, obs.root):
        monkeypatch.chdir(cwd)
        if directory == "foreign":
            inventory_result = obs.collect().require_complete()
            assert inventory_result.foreign == (str(foreign),)
            assert len(inventory_result.units) == 1
        else:
            with pytest.raises(InventoryError, match="owned consumer|working directory"):
                obs.collect().require_complete()


@pytest.mark.parametrize("policy", ["false-gui-0", "false-gui-1", "true-system", "missing", "duplicate", "nested", "malformed", "unknown",
                                    "keepalive-gui", "keepalive-abandon", "keepalive-unknown", "keepalive-duplicate",
                                    "keepalive-no-program", "keepalive-missing"])
def test_job_stop_effective_launchd_child_policy_uses_captured_properties_only(tmp_path, policy):
    from claudlobby.job_operations import darwin_native_children_owned
    capture = json.loads((FIXTURES / "launchctl-job-child-policy-native.json").read_text())
    target = "gui/501/fixture"
    source = {"Label": "fixture", "ProgramArguments": ["/bin/true"],
              "WorkingDirectory": str(tmp_path), "EnvironmentVariables": {}}
    if policy.startswith("keepalive"):
        source["KeepAlive"] = True
    observed = observed_print(target, source, tmp_path / "fixture.plist", active=policy.startswith("keepalive"))
    value = capture["false_gui"][int(policy[-1])] if policy.startswith("false-gui") else capture["true_system"]
    if policy.startswith("keepalive"):
        # Exact top-level properties from the native recorder capture, 2026-11-13.
        # Keep only its grammar; native labels, paths and process IDs stay private.
        value = "keepalive | runatload | inferred program"
        if policy == "keepalive-abandon":
            value += " | abandon process group"
        elif policy == "keepalive-unknown":
            value += " | unfamiliar child policy"
        elif policy == "keepalive-duplicate":
            value += " | keepalive"
        elif policy == "keepalive-no-program":
            value = "keepalive | runatload"
    observed = observed.replace("\tproperties = <redacted>", "\tproperties = " + value)
    if policy in {"missing", "keepalive-missing"}:
        observed = observed.replace("\tproperties = " + value + "\n", "")
    if policy == "duplicate":
        observed = observed.replace("\tproperties = " + value, ("\tproperties = " + value + "\n") * 2)
    if policy == "nested":
        observed = observed.replace("\tproperties = " + value, "\tproperties = {\n\t\tproperties = inferred program\n\t}")
    if policy == "malformed":
        observed = observed.replace(value, "runatload||inferred program")
    if policy == "unknown":
        observed = observed.replace(value, "inferred program | unfamiliar child policy")
    if policy == "duplicate":
        with pytest.raises(InventoryError):
            darwin_native_children_owned(observed, target)
    else:
        assert darwin_native_children_owned(observed, target) is (policy.startswith("false-gui") or policy == "keepalive-gui")


@pytest.mark.parametrize("case", [
    "captured", "other-job", "system-domain", "missing-service", "missing-tle",
    "extra", "duplicate", "abandon", "no-keepalive",
])
def test_hosted_recorder_requires_the_exact_native_policy(tmp_path, case):
    from claudlobby.job_operations import darwin_native_children_owned

    capture = json.loads((FIXTURES / "launchctl-job-child-policy-native.json").read_text())
    flags = capture["recorder_hosted"]
    if case == "missing-service":
        flags = flags.replace(" | system service", "")
    elif case == "missing-tle":
        flags = flags.removesuffix(" | tle system")
    elif case == "no-keepalive":
        flags = flags.removeprefix("keepalive | ")
    elif case in {"extra", "duplicate", "abandon"}:
        flags += " | " + {"extra": "unknown", "duplicate": "tle system", "abandon": "abandon process group"}[case]
    label = "other" if case == "other-job" else "fixture-plane-daemon"
    target = ("system" if case == "system-domain" else "gui/501") + "/" + label
    source = {"Label": label, "ProgramArguments": ["/bin/true"], "KeepAlive": True,
              "WorkingDirectory": str(tmp_path), "EnvironmentVariables": {}}
    frame = observed_print(target, source, tmp_path / (label + ".plist"), active=True)
    if case == "system-domain":
        frame = frame.replace("\tdomain = gui/501 [", "\tdomain = system [")
    frame = frame.replace("\tproperties = <redacted>", "\tproperties = " + flags)
    assert darwin_native_children_owned(frame, target) is (case == "captured")


@pytest.mark.parametrize("policy", ["oneshot", "keepalive", "abandon", "keepalive-abandon"])
def test_darwin_job_child_policy_imports_exact_source_in_isolated_child(tmp_path, policy):
    """A managed dependency-only interpreter has no editable core .pth file."""
    import sysconfig
    import venv
    from tests.conftest import constructed_env

    environment = tmp_path / "dependencies"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
    python = environment / "bin/python"
    site = Path(subprocess.check_output([str(python), "-I", "-c",
        "import sysconfig;print(sysconfig.get_path('purelib'))"], text=True).strip())
    for entry in Path(sysconfig.get_path("purelib")).iterdir():
        if entry.suffix == ".pth" or entry.name.startswith(("claudlobby", "__editable__")):
            continue
        (site / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    absent = subprocess.run([str(python), "-I", "-c", "import claudlobby"], capture_output=True)
    assert absent.returncode != 0 and b"No module named 'claudlobby'" in absent.stderr
    target = "gui/501/fixture"
    source = {"Label": "fixture", "ProgramArguments": ["/bin/true"],
              "WorkingDirectory": str(tmp_path), "EnvironmentVariables": {}}
    observed = observed_print(target, source, tmp_path / "fixture.plist", active=False)
    capture = json.loads((FIXTURES / "launchctl-job-child-policy-native.json").read_text())
    properties = capture["true_system"] if policy == "abandon" else capture["false_gui"][0]
    if policy.startswith("keepalive"):
        # Live recorder property grammar, retained 2026-11-13; no native identifiers.
        properties = "keepalive | runatload | inferred program"
        if policy == "keepalive-abandon":
            properties += " | abandon process group"
    observed = observed.replace("\tproperties = <redacted>", "\tproperties = " + properties)
    frame = tmp_path / "native-frame"; frame.write_text(observed)
    native = source_package().native
    result = subprocess.run(["/bin/bash", "-c",
        'set -euo pipefail; . "$1/supervisor.sh"; _OS=Darwin; '
        'frame="$2"; launchctl() { cat "$frame"; }; '
        '_svc_job_child_policy "$3"',
        "policy-test", str(native), str(frame), target],
        env=constructed_env(CLAUDLOBBY_NATIVE_PYTHON=str(python)), capture_output=True, text=True)
    assert result.returncode == (3 if "abandon" in policy else 0), result.stderr
    assert "ModuleNotFoundError" not in result.stderr


@pytest.mark.parametrize("seen", ["second-list", "print", "both"])
def test_a_declared_launchd_job_that_moves_during_the_read_is_a_catalog_change(tmp_path, seen):
    """#3646: a declared job that starts or exits between the reads proves nothing either way, so a
    caller may read again, as on Linux. The refusal keeps its words."""
    obs = Observations(tmp_path)
    obs.manager = "Darwin"
    name = "com.fixture.worker.plist"
    installed = obs.add(name, scope="bot")
    if seen != "second-list":
        obs.launchd[name] = observed_print("gui/501/com.fixture.worker", plistlib.loads(installed.read_bytes()),
                                           installed, active=False)
    runner, _ = _second_catalog(obs, lambda text: text if seen == "print" else text.replace("710\t", "-\t"))
    printed = f"{name}: cannot observe effective definition: launchd list/print activity changed"
    changed = f"{name}: declared launchd activity changed during inventory"
    with pytest.raises(inventory.CatalogChanged) as moved:
        collect_enrollment(obs.root, tuple(obs.declarations), adapter=obs.adapter(runner),
                           only_names=frozenset({name})).require_complete()
    assert changed in str(moved.value) if seen == "second-list" else printed in str(moved.value)
    if seen == "both":
        assert str(moved.value).endswith(f"{printed}; {changed}")
