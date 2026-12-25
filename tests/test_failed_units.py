"""The failed-units read (#2532): which owned units are failed, or running, now.

The selected plan's unit manifest is played by planned_units returning
declarations, and the native state by a fake adapter using the native readers. The systemd blocks keep the shape `systemctl --user show` printed on a
systemd 252 host (Result and ExecMainStatus first); the launchd rows are a test
double in launchctl list's grammar, since no Mac ran this.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import activation_state, active_config, config_plan, config_units
from claudlobby.standalone.installation import Installation
import os
from claudlobby.failed_units import read_failed_units
from claudlobby.standalone import supervisor_systemd, supervisor_launchd
from claudlobby.supervision_inventory import InventoryError, UnitDeclaration

RELEASE = ""


def _declared(name, scope, fleet=None, bot=None):
    return UnitDeclaration(Path("/generated") / name, scope, Path("/work"), RELEASE, (), fleet, bot)


LINUX = (_declared("com.t.creds-check.service", "fleet", "F"), _declared("com.t.creds-check.timer", "fleet", "F"),
         _declared("com.t.job-failed@.service", "fleet", "F"), _declared("claudlobby-disk-monitor.service", "host"),
         _declared("com.t.b1.service", "bot", "F", "b1"))
DARWIN = (_declared("com.t.creds-check.plist", "fleet", "F"), _declared("claudlobby-disk-monitor.plist", "host"),
          _declared("com.t.b1.plist", "bot", "F", "b1"))


class FakeAdapter:
    def catalog(self):
        return self.read("svc_inventory_catalog")

    def __init__(self, text="", error=None):
        self.text, self.error, self.calls = text, error, []

    def failed_units(self):
        self.calls.append(("failed_units",))
        if self.error:
            raise self.error
        manager, _, body = self.text.partition("\n")
        reader = supervisor_launchd if manager == "manager\tDarwin" else supervisor_systemd
        return reader.parse_failed_units(body)


@pytest.fixture
def selected(monkeypatch):
    installation = Installation(Path("/installation"),Path("/root"))
    scene = {"platforms": [],"managed":True,"drift":False}
    def read_current(root,**_):
        if scene["drift"]:raise InventoryError("committed installation differs")
        return scene["snapshot"]
    monkeypatch.setattr(active_config,"read_current_config",read_current)
    original=FakeAdapter.__init__
    def initialize(self,text="",error=None):
        original(self,text,error)
        manager = "Darwin" if text.startswith("manager\tDarwin") else "Linux"
        domain=f"user/{os.getuid()}" if manager=="Darwin" else ""
        self.package=SimpleNamespace(installation=installation if scene["managed"] else None,
            native=installation.native,source_revision="a"*40)
        scene["snapshot"]={"revision":"a"*40,"fingerprint":"b"*64,
            "supervision":{"manager":manager,"domain":domain,"directory":"/units"},
            "units":[{"source":str(d.source),"scope":d.scope,"working_directory":str(d.working_directory),
                "environment":dict(d.environment),"fleet":d.fleet,"bot":d.bot,"service":d.service,"platform":manager}
                for d in (DARWIN if manager=="Darwin" else LINUX)]}
    monkeypatch.setattr(FakeAdapter,"__init__",initialize)
    def read(self,function,*args):
        if function=="svc_inventory_catalog":
            self.calls.append((function,*args))
            manager=scene["snapshot"]["supervision"]["manager"]
            scene["platforms"].append(manager)
            domain=scene["snapshot"]["supervision"]["domain"]
            return (f"manager\t{manager}\n" + (f"domain\t{domain}\n" if domain else "")
                    + "directory\t/units\n" + ("PID\tStatus\tLabel\n" if manager == "Darwin" else ""))
        pytest.fail(function)
    monkeypatch.setattr(FakeAdapter,"read",read,raising=False)
    return scene


def _unit(name, active, sub, result="success", status=None):
    block = {"Result": result} | ({"ExecMainStatus": status} if status is not None else {})
    return block | {"Id": name, "ActiveState": active, "SubState": sub}


def _systemd(*blocks):
    return "manager\tLinux\n" + "".join(
        "".join(f"{key}={value}\n" for key, value in block.items()) + "\n" for block in blocks)


def _read(text):
    return read_failed_units(Path("/root"), adapter=FakeAdapter(text))


def test_owned_host_and_fleet_units_failed_now_are_listed_with_what_decided_it(selected):
    data = _read(_systemd(_unit("com.t.creds-check.service", "failed", "failed", "exit-code", 4),
                          _unit("claudlobby-disk-monitor.service", "failed", "failed", "exit-code", 1)))
    assert data == {"release_id": None, "source_revision":"a"*40,"config_fingerprint":"b"*64,"platform": "Linux", "declared": 5, "units": [
        {"unit": "com.t.creds-check.service", "scope": "fleet", "fleet": "F", "bot": None, "surface": "systemd",
         "state": "failed", "detail": "ActiveState=failed SubState=failed Result=exit-code ExecMainStatus=4",
         "template": None},
        {"unit": "claudlobby-disk-monitor.service", "scope": "host", "fleet": None, "bot": None,
         "surface": "systemd", "state": "failed",
         "detail": "ActiveState=failed SubState=failed Result=exit-code ExecMainStatus=1", "template": None}]}
    assert selected["platforms"] == ["Linux"]


def test_ownership_is_the_plans_declaration_never_a_units_spelling(selected):
    # Each of these is failed, and each is spelt like something the plan owns:
    # the fleet's own prefix, an instance of a template it never declared, an
    # operator's own unit. None is owned, so none is listed.
    data = _read(_systemd(_unit("com.t.other.service", "failed", "failed", "exit-code", 1),
                          _unit("unit-failed@operator-monitor.service", "failed", "failed", "exit-code", 1),
                          _unit("operator-monitor.service", "failed", "failed", "exit-code", 1)))
    assert data["units"] == []


def test_a_bot_unit_is_listed_with_its_scope_for_the_reader_to_choose(selected):
    data = _read(_systemd(_unit("com.t.b1.service", "failed", "failed", "exit-code", 1)))
    assert [(unit["unit"], unit["scope"], unit["fleet"], unit["bot"]) for unit in data["units"]] == [
        ("com.t.b1.service", "bot", "F", "b1")]


def test_an_instance_of_a_declared_template_is_listed_with_its_template(selected):
    data = _read(_systemd(_unit("com.t.job-failed@com.t.creds-check.service.service", "failed", "failed",
                                "exit-code", 3)))
    assert [(unit["unit"], unit["scope"], unit["fleet"], unit["template"]) for unit in data["units"]] == [
        ("com.t.job-failed@com.t.creds-check.service.service", "fleet", "F", "com.t.job-failed@.service")]


def test_a_unit_between_states_is_running_and_a_settled_one_is_not_listed(selected):
    data = _read(_systemd(_unit("com.t.creds-check.service", "activating", "start"),
                          _unit("com.t.creds-check.timer", "deactivating", "stop"),
                          _unit("claudlobby-disk-monitor.service", "reloading", "reload"),
                          _unit("com.t.job-failed@x.service", "inactive", "dead", status=0),
                          _unit("com.t.job-failed@y.service", "active", "running", status=0)))
    assert [(unit["unit"], unit["state"]) for unit in data["units"]] == [
        ("com.t.creds-check.service", "running"), ("com.t.creds-check.timer", "running"),
        ("claudlobby-disk-monitor.service", "running")]


def test_launchd_lists_a_job_not_running_after_a_non_zero_exit(selected):
    data = _read("manager\tDarwin\nPID\tStatus\tLabel\n-\t1\tcom.t.creds-check\n"
                 "123\t78\tclaudlobby-disk-monitor\n-\t-9\tcom.t.b1\n-\t2\tforeign.job\n")
    assert selected["platforms"] == ["Darwin"]
    assert data["platform"] == "Darwin" and data["declared"] == 3
    assert data["units"] == [
        {"unit": "com.t.b1", "scope": "bot", "fleet": "F", "bot": "b1", "surface": "launchd", "state": "failed",
         "detail": "last exit status -9", "template": None},
        {"unit": "com.t.creds-check", "scope": "fleet", "fleet": "F", "bot": None, "surface": "launchd",
         "state": "failed", "detail": "last exit status 1", "template": None},
        {"unit": "claudlobby-disk-monitor", "scope": "host", "fleet": None, "bot": None, "surface": "launchd",
         "state": "running", "detail": "last exit status 78, running as pid 123", "template": None}]


def test_a_launchd_job_whose_last_exit_was_zero_is_not_listed(selected):
    data = _read("manager\tDarwin\nPID\tStatus\tLabel\n-\t0\tcom.t.creds-check\n"
                 "456\t0\tclaudlobby-disk-monitor\n")
    assert data["units"] == []


@pytest.mark.parametrize("text, message", [
    ("manager\tLinux\nId=a.service\nActiveState\n", "ambiguous native unit properties"),
    ("manager\tLinux\nId=a.service\nId=b.service\nActiveState=failed\n", "ambiguous native unit properties"),
    ("manager\tLinux\nResult=exit-code\nId=a.service\n", "no Id or ActiveState"),
    (_systemd(_unit("com.t.creds-check.service ", "failed", "dead")), "invalid systemd"),
    (_systemd(_unit("com.t.creds-check.service", "failed", "dead")).rstrip(), "incomplete"),
    ("manager\tDarwin\nPID\tStatus\tLabel", "incomplete"),
    ("manager\tDarwin\nPID\tStatus\tLabel\n-\t1\tcom.t.creds-chec", "incomplete"),
    (_systemd(_unit("com.t.creds-check.service", "unknown", "dead")), "unknown.*ActiveState"),
    ("manager\tDarwin\n-\t1\tcom.t.creds-check\nPID\tStatus\tLabel\n", "header"),
    ("manager\tDarwin\n-\t1\tcom.t.creds-check\n", "printed no header"),
    ("manager\tDarwin\nPID\tStatus\tLabel\n-\tx\tcom.t.creds-check\n", "unknown launchctl list row"),
])
def test_output_it_cannot_read_refuses_rather_than_reading_as_nothing_failed(selected, text, message):
    with pytest.raises(InventoryError, match=message):
        _read(text)


def test_failed_job_and_failed_notification_remain_distinct_during_quiesce(selected, tmp_path):
    # The failed-unit adapter names neither the invocation nor the update.
    # Even a 75 and a 6 on the same job family cannot prove an expected pause.
    (tmp_path / "state").mkdir()
    (tmp_path / "state/update.json").write_text('{"schema":1,"phase":"quiesce","maintenance":false}')
    service = "com.t.creds-check.service"
    alert = f"com.t.job-failed@{service}.service"
    adapter = FakeAdapter(_systemd(
        _unit(service, "failed", "failed", "exit-code", 75),
        _unit(alert, "failed", "failed", "exit-code", 6),
        _unit("unowned.service", "unknown", "dead")))
    adapter.package.installation = Installation(Path("/installation"), tmp_path)
    rows = read_failed_units(tmp_path, adapter=adapter)["units"]
    assert [(row["unit"], row["state"], row["template"]) for row in rows] == [
        (service, "failed", None), (alert, "failed", "com.t.job-failed@.service")]


def test_an_unmanaged_host_has_no_current_unit_authority(selected):
    selected["managed"] = False
    adapter = FakeAdapter(_systemd())
    with pytest.raises(InventoryError, match="managed Git installation"):
        read_failed_units(Path("/root"), adapter=adapter)
    assert adapter.calls == []


def test_a_changed_committed_installation_refuses(selected):
    selected["drift"] = True
    with pytest.raises(InventoryError, match="installation differs"):
        _read(_systemd())


def test_manager_must_still_agree_with_the_catalog(selected):
    adapter = FakeAdapter(_systemd())
    adapter.text = "manager\tDarwin\nPID\tStatus\tLabel\n"
    with pytest.raises(InventoryError, match="manager changed"):
        read_failed_units(Path("/root"), adapter=adapter)


def test_an_adapter_that_cannot_read_refuses(selected):
    adapter = FakeAdapter(error=InventoryError("failed_units failed (3): no user manager"))
    with pytest.raises(InventoryError, match="no user manager"):
        read_failed_units(Path("/root"), adapter=adapter)
    assert adapter.calls == [("svc_inventory_catalog",),("failed_units",)]


from tests.test_git_composition import candidate  # noqa: F401
from tests.test_bot_operations import git_bot_binding  # noqa: F401


class _GitFailedNative(FakeAdapter):
    def __init__(self, case, text):
        super().__init__(text)
        self.package, self.directory = case.adapter.package, case.directory

    def read(self, function, *args):
        self.calls.append((function, *args))
        if function == 'svc_inventory_catalog':
            return f'manager\tLinux\ndirectory\t{self.directory}\n'
        pytest.fail(function)


def test_git_failed_units_use_committed_ownership_and_do_not_silence_alerts_for_drift(git_bot_binding, monkeypatch):
    case = git_bot_binding
    (case.root / 'state/selected-release.json').write_text('malformed obsolete selection\n')
    monkeypatch.setattr(activation_state, 'read_selection', lambda *_: pytest.fail('historical selection read'))
    monkeypatch.setattr(config_plan, 'read_plan', lambda *_: pytest.fail('historical plan read'))
    monkeypatch.setattr(config_units, 'current_git_declarations', lambda *_: pytest.fail('global generated drift veto'))
    source = next(Path(item['source']) for item in case.snapshot['units'] if item['platform'] == 'Linux')
    source.write_text('drift must not suppress another failed-unit alert\n')
    native = _GitFailedNative(case, _systemd(_unit('com.example.lead.service', 'failed', 'failed', 'exit-code', 2),
                                            _unit('com.example.foreign.service', 'failed', 'failed', 'exit-code', 1)))
    result = read_failed_units(case.root, adapter=native)
    assert result['release_id'] is None and result['source_revision'] == case.current.revision
    assert result['config_fingerprint'] == case.current.config_fingerprint
    assert [(row['unit'], row['scope'], row['fleet'], row['bot']) for row in result['units']] == [
        ('com.example.lead.service', 'bot', 'example', 'lead')]
    assert result['declared'] == 1
    assert native.calls == [('svc_inventory_catalog',), ('failed_units',)]


@pytest.mark.parametrize('drift', ['native', 'directory', 'manager'])
def test_git_failed_unit_observation_refuses_wrong_adapter_or_placement(git_bot_binding, monkeypatch, drift):
    from dataclasses import replace
    case = git_bot_binding
    monkeypatch.setattr(activation_state, 'read_selection', lambda *_: pytest.fail('historical selection read'))
    native = _GitFailedNative(case, _systemd())
    if drift == 'native':
        native.package = replace(native.package, native=case.directory)
    elif drift == 'directory':
        case.snapshot['supervision']['directory'] = str(case.directory.parent / 'other-native')
    else:
        case.snapshot['supervision']['manager'] = 'Darwin'
    with pytest.raises(InventoryError, match='differs'):
        read_failed_units(case.root, adapter=native)
    assert ('failed_units',) not in native.calls
