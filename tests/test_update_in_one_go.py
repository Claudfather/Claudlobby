"""An update stops and restores a computer's timers, and the services that they start, in one go on Linux.

The Python supervisor runs here against a stand-in for systemd's user manager. It keeps what decides the outcome: a
file in the units folder hides a runtime mask, a definition counts once the manager has loaded it, every mask and
unmask loads all definitions again, a waiting timer that is masked by then has failed, a masked unit doesn't start, and
a held timer's one elapse runs its service's loaded ExecCondition=. A joint call can be cut off or fail before it did
anything, half way, or after all of it.

The preparation of an update also looks at all the units that its candidate adds at once, where it asked for each.
"""
import base64
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from claudlobby import update_services as services
from claudlobby.git_update import UpdateError, stops_begun
from claudlobby.standalone import supervisor, supervisor_caller
from claudlobby.standalone.supervision_inventory import Adapter
from claudlobby.standalone.supervision_runtime import RuntimeEvidenceError
from claudlobby.standalone.supervisor import Quiet, SupervisorRefused
from claudlobby.standalone.supervisor_systemd import Systemd
from tests.package_fixtures import source_package

SYSTEMCTL = r"""#!{python} -IS
import json, os, sys
base, runtime = os.environ["MANAGER"], os.environ["XDG_RUNTIME_DIR"] + "/systemd/user"
with open(base + "/state.json") as f:
    state = json.load(f)
words = sys.argv[2:]
verb, names = words[0], [word for word in words[1:] if not word.startswith("-")]
with open(base + "/calls", "a") as f:
    f.write(json.dumps([verb, *names]) + "\n")
loaded, active = state["loaded"], state["active"]


def on_disk(name):
    file, mask, folder = base + "/units/" + name, runtime + "/" + name, runtime + "/" + name + ".d"
    if os.path.lexists(file):
        load, fragment = "loaded", file
        enabled = "disabled" if name in state["disabled"] else "enabled" if name.endswith(".timer") else "static"
    elif os.path.lexists(mask):
        load, fragment, enabled = "masked", mask, "masked-runtime"
    else:
        load, fragment, enabled = "not-found", "", ""
    drop_ins = dict((folder + "/" + each, open(folder + "/" + each).read())
                    for each in (sorted(os.listdir(folder)) if os.path.isdir(folder) else ()) if each.endswith(".conf"))
    return dict(load=load, fragment=fragment, enabled=enabled, drop_ins=drop_ins)


def reload():
    for name in {*active, *(name for name in os.listdir(base + "/units") if not name.endswith(".wants"))}:
        loaded[name] = on_disk(name)
        if name.endswith(".timer") and active.get(name) == "active" and loaded[name]["load"] != "loaded":
            active[name] = "failed"  # "Unit to trigger vanished"


def elapse(name):
    service = name[:-len("timer")] + "service"
    lines = [line for text in loaded[service]["drop_ins"].values() for line in text.splitlines()]
    for line in lines:
        if line.startswith("ExecCondition=/bin/sh -c "):
            if os.waitstatus_to_exitcode(os.system(line.split("-c ", 1)[1].strip("'"))):
                return
    state["runs"].append(service)


def one(name):
    if verb == "mask":
        os.makedirs(runtime, exist_ok=True)
        if not os.path.lexists(runtime + "/" + name):
            os.symlink("/dev/null", runtime + "/" + name)
    elif verb == "unmask":
        if os.path.lexists(runtime + "/" + name):
            os.unlink(runtime + "/" + name)
    elif verb == "stop":
        if active[name] == "active":
            active[name] = "failed" if name in state["fails_at_stop"] else "inactive"
    elif verb == "reset-failed":
        active[name] = "inactive"
    elif verb == "start":
        if loaded[name]["load"] != "loaded" or name in state["does_not_start"]:
            return 1
        was, active[name] = active.get(name), "active"
        if was != "active" and name.endswith(".timer") and name not in state["late"] and (
                name in state["due"] or any("OnActiveSec=" in text for text in loaded[name]["drop_ins"].values())):
            elapse(name)
    return 0


def value(name, key):
    unit, now = loaded.get(name) or on_disk(name), active.get(name, "inactive")
    return dict(Id=name, LoadState=unit["load"], ActiveState=now, SubState="dead", FragmentPath=unit["fragment"],
                UnitFileState=on_disk(name)["enabled"], ControlGroup="/user.slice/" + name if now == "active" else "",
                MainPID="0", ControlPID="0", DropInPaths=" ".join(unit["drop_ins"]),
                NeedDaemonReload="no" if unit == on_disk(name) else "yes").get(key, "")


code = 0
if verb == "show":
    if "--value" in words:
        print(base + "/units " + runtime)
    else:
        keys = next(word for word in words if word.startswith("--property=")).split("=", 1)[1].split(",")
        print("\n\n".join("\n".join(key + "=" + value(name, key) for key in keys
                                    if name.endswith(".service") or key not in ("ControlGroup", "MainPID", "ControlPID"))
                          for name in names))
elif verb in ("list-unit-files", "list-units"):
    print("\n".join(name for name in loaded if loaded[name]["load"] != "not-found"))
else:
    trouble = state["trouble"].get(verb) if len(names) > 1 else None
    done = dict(before=0, half=1, unsaid=0).get(trouble, len(names))
    code = max([one(name) for name in names[:done]] + [trouble not in (None, "unsaid")])
    if verb in ("mask", "unmask", "daemon-reload"):
        reload()
    with open(base + "/state.json", "w") as f:
        json.dump(state, f)
sys.exit(code)
"""

TIMERS = ("a.timer", "b.timer")
JOBS = ("a.service", "b.service")
NEW_TIMERS, NEW_JOBS = ("n.timer", "o.timer"), ("n.service", "o.service")
SNAPSHOT = {"data_root": "/home/example/claudlobby"}


class CutOff(BaseException):
    """The update's own process ends here."""


def _tracked(method):
    def call(self, *args, **options):
        name = method.__name__
        self.asked.append(name)
        if self.cut == ("before", name):
            raise CutOff
        answer = method(self, *args, **options)
        if self.cut == ("after", name):
            raise CutOff
        return answer
    return call


class Native(Adapter):
    """Interrupt the real adapter just before or after a named manager operation."""

    def __init__(self):
        super().__init__(source_package())
        self.asked, self.cut = [], None

    activation_pause_each = _tracked(Adapter.activation_pause_each)
    activation_resume_each = _tracked(Adapter.activation_resume_each)
    activation_resume = _tracked(Adapter.activation_resume)
    reload_manager = _tracked(Adapter.reload_manager)


class Computer:
    def __init__(self, tmp_path, monkeypatch, *, due=()):
        self.base, self.runtime = tmp_path / "manager", tmp_path / "run"
        self.units, self.generated = self.base / "units", tmp_path / "generated"
        for folder in (self.units, self.generated):
            folder.mkdir(parents=True)
        self.runtime.mkdir(mode=0o700)
        tools = tmp_path / "tools"
        tools.mkdir()
        systemctl = tools / "systemctl"
        systemctl.write_text(SYSTEMCTL.replace("{python}", os.path.realpath(sys.executable)))
        systemctl.chmod(0o755)
        monkeypatch.setattr(supervisor, "select", Systemd)
        self.hosts = set()

        def each(caller, checks, *, run=None):
            return [int(name.rsplit("/", 1)[-1] in self.hosts) for name in checks[1::2]]

        monkeypatch.setattr(supervisor_caller, "each", each)
        monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
        monkeypatch.setenv("MANAGER", str(self.base))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(self.runtime))
        for name in (*TIMERS, *JOBS, *NEW_TIMERS, *NEW_JOBS):
            text = "[Timer]\nOnCalendar=hourly\n" if name.endswith(".timer") else "[Service]\nExecStart=/bin/true\n"
            if name in (*TIMERS, *JOBS):
                (self.units / name).write_text(text)
            (self.generated / name).write_text(text + "# new\n")
            (self.generated / name).chmod(0o644)  # the mode approved in new_row, even under umask 077
        # The second job is at work when the update begins.
        self.state(loaded={}, runs=[], due=list(due), trouble={}, fails_at_stop=[], does_not_start=[], late=[], disabled=[],
                   active={**dict.fromkeys(TIMERS, "active"), **dict.fromkeys(JOBS, "inactive"), "b.service": "active"})
        self.adapter = Native()
        subprocess.run([systemctl, "--user", "daemon-reload"], check=True)
        monkeypatch.setattr(services, "current_git_declarations", lambda *_: [
            SimpleNamespace(source=self.generated / name, working_directory=tmp_path, environment=(),
                            service=name.replace(".timer", ".service") if name.endswith(".timer") else None)
            for name in (*TIMERS, *JOBS, *NEW_TIMERS, *NEW_JOBS)])
        self.work = tmp_path / "work"
        self.has([self._row(name) for name in (*TIMERS, *JOBS)], TIMERS, JOBS)
        self.calls()

    def has(self, rows, timers, jobs):
        """The units of this update."""
        self.timers, self.jobs = timers, jobs
        self.record = {"consumers": {row["target"]: {"intent": row} for row in rows},
                       "scope": services.consumer_scope(rows), "quiet": {}}

    def _row(self, name):
        def snapshot(path):
            content = path.read_bytes()
            return {"path": str(path), "resolved": str(path), "mode": path.stat().st_mode & 0o777, "link": None,
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "content": {"base64": base64.b64encode(content).decode()}}
        job = name.endswith(".service")
        now = f"{'static' if job else 'enabled'} loaded {self.state()['active'][name]}"
        return {"target": name, "manager": "Linux", "installed": [snapshot(self.units / name)],
                "generated": snapshot(self.generated / name), "scheduled": job, "bot_binding": None,
                "disposition": "resident", "saved_native": now,
                "restore_native": " ".join([*now.split()[:2], "inactive"]) if job else now, "properties": [],
                "declaration": {"source": str(self.generated / name), "working_directory": str(self.generated.parent),
                                "scope": "host", "environment": [], "service": name.replace(".timer", ".service")}}

    def new_row(self, name):
        content = (self.generated / name).read_bytes()
        timer = name.endswith(".timer")
        return {"kind": "added", "target": name, "manager": "Linux", "domain": "", "installed": [], "phase": "producers",
                "scheduled": True, "bot_binding": None, "disposition": "resident", "enroll": True, "enabled": True,
                "declaration": {"source": str(self.generated / name), "working_directory": str(self.generated.parent),
                                "environment": [], "service": name.replace(".timer", ".service") if timer else None},
                "destination": str(self.units / name),
                "search_directories": [str(self.units), str(self.runtime / "systemd" / "user")],
                "candidate": {"sha256": hashlib.sha256(content).hexdigest(), "content": {
                    "base64": base64.b64encode(content).decode()}, "mode": 0o644},
                "enablement": {"path": str(self.units / "timers.target.wants" / name)} if timer else None}

    def state(self, **changes):
        path = self.base / "state.json"
        state = {**(json.loads(path.read_text()) if path.exists() else {}), **changes}
        path.write_text(json.dumps(state))
        return state

    def calls(self, *verbs):
        """What systemctl was asked for since the last look: the calls with one of these verbs."""
        path = self.base / "calls"
        lines = path.read_text().splitlines() if path.exists() else []
        path.write_text("")
        return [call for call in map(json.loads, lines) if call[0] in verbs]

    # The store of the update's record.
    def _assert_locked(self):
        pass

    def load(self):
        return deepcopy(self.record)

    def save(self, record):
        self.record = deepcopy(record)

    # As update_operation.py goes through the units.
    def stop(self):
        for turn in (self.timers, self.jobs):
            for key in services.quiesce_together(self, list(turn), self.adapter):
                services.quiesce_consumer(self, key, self.adapter)

    def restore(self):
        for turn in (self.jobs, self.timers):
            services.restore_together(self, list(turn), self.adapter, SNAPSHOT)
            for key in turn:
                if self.record["consumers"][key].get("restore") != "done":
                    services.restore_consumer(self, key, self.adapter, SNAPSHOT)

    def cut_off(self, act):
        with pytest.raises(CutOff):
            act()
        self.adapter.cut = None
        self.state(trouble={})

    # What has to be true.
    def stands_still(self):
        state = self.state()
        assert set(state["active"].values()) == {"inactive"}
        assert {unit["load"] for unit in state["loaded"].values()} == {"masked"}
        assert not list(self.units.iterdir()), "each definition is parked"
        assert {item["stop"] for item in self.record["consumers"].values()} == {"done"}
        assert set(self.record["quiet"]) == {*TIMERS, *JOBS}
        assert not any(services._ASKED_TOGETHER in item for item in self.record["consumers"].values())

    def is_back(self):
        state = self.state()
        assert state["active"] == {**dict.fromkeys(TIMERS, "active"), **dict.fromkeys(JOBS, "inactive")}
        assert all(unit["load"] == "loaded" and not unit["drop_ins"] for unit in state["loaded"].values())
        assert state["runs"] == [], "no job runs as catch-up"
        assert not [path for path in self.runtime.rglob("*") if path.is_symlink() or path.is_file()], "no mask or hold"
        assert all((self.units / name).read_bytes() == (self.generated / name).read_bytes() for name in (*TIMERS, *JOBS))
        assert {item["restore"] for item in self.record["consumers"].values()} == {"done"}
        assert not any(services._ASKED_TOGETHER in item for item in self.record["consumers"].values())


@pytest.fixture
def computer(tmp_path, monkeypatch):
    return Computer(tmp_path.resolve(), monkeypatch, due=["a.timer"])


def test_many_units_go_down_and_come_back_with_one_call_for_all_of_them(computer):
    computer.stop()
    computer.stands_still()
    assert computer.calls("mask", "stop", "reset-failed", "daemon-reload") == [
        ["mask", *TIMERS], ["stop", *TIMERS], ["reset-failed", *TIMERS], ["mask", *JOBS], ["stop", *JOBS]]
    computer.adapter.asked.clear()
    computer.restore()
    computer.is_back()
    assert computer.calls("unmask", "start", "daemon-reload") == [
        ["daemon-reload"], ["unmask", *JOBS],                             # the services run only when a timer starts them
        ["daemon-reload"], ["unmask", *TIMERS], ["start", *TIMERS], ["daemon-reload"]]  # held, started, released
    assert "activation_resume" not in computer.adapter.asked, "no unit needed a turn of its own"


def test_a_unit_whose_published_file_was_missing_has_a_turn_of_its_own(computer):
    """`config apply` stops it, puts the file back and starts it again. No joint call names it, going down or coming back."""
    rows = [item["intent"] for item in computer.record["consumers"].values()]
    rows[0]["puts_back"] = True
    computer.has(rows, TIMERS, JOBS)
    published = computer.generated / "a.timer"
    content = published.read_bytes()
    published.unlink()
    computer.stop()
    computer.stands_still()
    assert computer.calls("mask") == [["mask", "a.timer"], ["mask", "b.timer"], ["mask", *JOBS]]
    published.write_bytes(content)
    computer.restore()
    computer.is_back()
    assert computer.calls("unmask") == [["unmask", *JOBS], ["unmask", "a.timer"], ["unmask", "b.timer"]]


@pytest.mark.parametrize("which", [0, 1], ids=["timers", "services"])
@pytest.mark.parametrize("cut, trouble", [
    (("before", "activation_pause_each"), {}),
    (("after", "activation_pause_each"), {"mask": "half"}),
    (("after", "activation_pause_each"), {"stop": "before"}),
    (("after", "activation_pause_each"), {"stop": "half"}),
    (("after", "activation_pause_each"), {}),
], ids=["before", "some-masked", "masked-only", "some-stopped", "after"])
def test_a_stop_that_was_cut_off_is_made_once_more_for_each_unit(computer, which, cut, trouble):
    if which:
        for key in services.quiesce_together(computer, list(TIMERS), computer.adapter):
            services.quiesce_consumer(computer, key, computer.adapter)
    computer.state(trouble=trouble)
    computer.adapter.cut = cut
    computer.cut_off(computer.stop)
    computer.calls()
    computer.stop()
    computer.stands_still()
    assert [call for call in computer.calls("stop") if call[1] in (TIMERS, JOBS)[which]] == [
        ["stop", key] for key in (TIMERS, JOBS)[which]]
    computer.restore()
    computer.is_back()


def test_a_stop_counts_as_begun_before_the_first_file_moves(computer, monkeypatch):
    """A run after a cut-off compares the inventory with the reviewed one as long as no stop has begun."""
    move = services._move_to_parking

    def cut_at_the_second(row, parked):
        if row["target"] == TIMERS[1]:
            raise CutOff
        move(row, parked)
    with monkeypatch.context() as patch:
        patch.setattr(services, "_move_to_parking", cut_at_the_second)
        computer.cut_off(computer.stop)
    assert sorted(path.name for path in computer.units.iterdir()) == sorted([TIMERS[1], *JOBS]) and stops_begun(computer.record)
    computer.stop()
    computer.stands_still()
    computer.restore()
    computer.is_back()


@pytest.mark.parametrize("which", [0, 1], ids=["services", "timers"])
@pytest.mark.parametrize("cut, trouble", [
    (("before", "activation_resume_each"), {}),
    (("after", "activation_resume_each"), {"unmask": "half"}),
    (("after", "activation_resume_each"), {"start": "before"}),
    (("after", "activation_resume_each"), {"start": "half"}),
    (("after", "activation_resume_each"), {}),
], ids=["before", "some-unmasked", "unmasked-only", "some-started", "after"])
def test_a_start_that_was_cut_off_is_made_once_more_for_each_unit(computer, which, cut, trouble):
    computer.stop()
    if which:
        services.restore_together(computer, list(JOBS), computer.adapter, SNAPSHOT)
    computer.state(trouble=trouble)
    computer.adapter.cut = cut
    computer.cut_off(computer.restore)
    computer.restore()
    computer.is_back()


def test_one_unit_whose_record_changed_does_not_hold_up_the_others(computer):
    computer.stop()
    computer.calls()
    wrong, *others = JOBS
    computer.record["scope"][wrong] = "0" * 64
    services.restore_together(computer, list(JOBS), computer.adapter, SNAPSHOT)
    assert not computer.calls("unmask", "start") and not any(computer.record["consumers"][key].get("restore") for key in JOBS)
    for key in others:
        services.restore_consumer(computer, key, computer.adapter, SNAPSHOT)
    assert {computer.record["consumers"][key]["restore"] for key in others} == {"done"}
    with pytest.raises(services.UpdateError, match="differs from frozen scope"):
        services.restore_consumer(computer, wrong, computer.adapter, SNAPSHOT)


@pytest.mark.parametrize("cut", ["before", "after"])
def test_a_release_that_was_cut_off_leaves_no_hold(computer, cut):
    computer.stop()
    services.restore_together(computer, list(JOBS), computer.adapter, SNAPSHOT)
    reload = computer.adapter.reload_manager
    computer.adapter.asked.clear()

    def second_reload():
        if "reload_manager" in computer.adapter.asked:
            computer.adapter.cut = (cut, "reload_manager")
        return reload()
    computer.adapter.reload_manager = second_reload
    computer.cut_off(computer.restore)
    del computer.adapter.reload_manager
    assert "active" in computer.state()["active"].values()
    computer.restore()
    computer.is_back()


@pytest.mark.parametrize("cut, trouble", [
    (None, {}), (None, {"start": "before"}), (None, {"start": "half"}),
    (("before", "activation_resume_each"), {}),
    (("after", "activation_resume_each"), {"start": "half"}),
    (("after", "activation_resume_each"), {}),
], ids=["whole", "none-started", "some-started", "cut-before", "cut-between", "cut-after"])
def test_new_timers_and_their_services_go_up_together(computer, monkeypatch, cut, trouble):
    proved = []
    monkeypatch.setattr(services, "collect_enrollment", lambda *_args, only_names, **_: SimpleNamespace(
        require_complete=lambda: proved.append(sorted(only_names))))
    computer.has([computer.new_row(name) for name in (*NEW_TIMERS, *NEW_JOBS)], NEW_TIMERS, NEW_JOBS)
    computer.stop()
    assert not computer.calls("mask", "stop"), "there is nothing to stop yet"
    computer.state(trouble=trouble)
    computer.adapter.cut = cut
    if cut:
        computer.cut_off(computer.restore)
    computer.restore()
    state = computer.state()
    assert [state["active"].get(name, "inactive") for name in (*NEW_TIMERS, *NEW_JOBS)] == ["active"] * 2 + ["inactive"] * 2
    assert state["runs"] == []
    assert all((computer.units / name).read_bytes() == (computer.generated / name).read_bytes()
               for name in (*NEW_TIMERS, *NEW_JOBS))
    assert {item["restore"] for item in computer.record["consumers"].values()} == {"done"}
    assert proved[:2] == [sorted(NEW_JOBS), sorted((*NEW_TIMERS, *NEW_JOBS))]
    if not cut and not trouble:
        assert len(proved) == 2 and computer.calls("start") == [["start", *NEW_TIMERS]]


@pytest.fixture
def new_units(computer, monkeypatch):
    monkeypatch.setattr(services, "collect_enrollment",
                        lambda *_args, **_options: SimpleNamespace(require_complete=lambda: None))
    computer.has([{**computer.new_row(name), "switch": "on"} for name in (*NEW_TIMERS, *NEW_JOBS)], NEW_TIMERS, NEW_JOBS)
    computer.stop()
    return computer


def test_new_timers_that_a_restart_of_the_computer_started_are_taken_as_they_run(new_units):
    services.restore_together(new_units, list(NEW_JOBS), new_units.adapter, SNAPSHOT)
    new_units.adapter.cut = ("before", "reload_manager")
    new_units.cut_off(new_units.restore)
    assert {new_units.record["consumers"][key]["restore"] for key in NEW_TIMERS} == {"files"}
    new_units.state(active=dict.fromkeys(NEW_TIMERS, "active"))
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    new_units.calls()
    new_units.restore()
    assert {item["restore"] for item in new_units.record["consumers"].values()} == {"done"}
    assert not new_units.calls("start")


def test_a_new_timer_that_went_down_again_forgets_the_run_of_its_joint_start(new_units, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    stamps = tmp_path / "share/systemd/timers"
    stamps.mkdir(parents=True)
    new_units.adapter.cut = ("after", "activation_resume_each")
    new_units.cut_off(new_units.restore)
    for name in NEW_TIMERS:
        (stamps / f"stamp-{name}").touch()
    new_units.state(active=dict.fromkeys(NEW_TIMERS, "inactive"))  # somebody stopped them meanwhile
    new_units.restore()
    assert [new_units.state()["active"][name] for name in NEW_TIMERS] == ["active"] * 2
    assert not list(stamps.iterdir())


@pytest.mark.parametrize("many", [True, False], ids=["together", "one"])
def test_a_job_that_is_turned_on_forgets_its_last_run_before_its_file_is_there(new_units, tmp_path, monkeypatch, many):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    stamps, publish = tmp_path / "share/systemd/timers", services._publish_added
    stamps.mkdir(parents=True)
    for name in NEW_TIMERS:
        (stamps / f"stamp-{name}").touch()
    left = []

    def published(progress, row, content):
        left.append((stamps / f"stamp-{row['target']}").exists())
        return publish(progress, row, content)
    monkeypatch.setattr(services, "_publish_added", published)
    if many:
        new_units.restore()
    else:
        for key in (*NEW_JOBS, *NEW_TIMERS):
            services.restore_consumer(new_units, key, new_units.adapter, SNAPSHOT)
    assert left and not any(left)


@pytest.mark.parametrize("trouble", [{"mask": "before"}, {"mask": "half"}, {"mask": "after"},
                                     {"stop": "before"}, {"stop": "half"}, {"stop": "after"},
                                     {"reset-failed": "before"}, {"reset-failed": "half"}], ids=str)
def test_a_joint_stop_that_fails_leaves_each_unit_to_its_own_turn(computer, trouble):
    computer.state(trouble=trouble)
    computer.stop()
    computer.stands_still()
    computer.state(trouble={})
    computer.restore()
    computer.is_back()


@pytest.mark.parametrize("trouble", [{"unmask": "before"}, {"unmask": "half"}, {"unmask": "after"},
                                     {"start": "before"}, {"start": "half"}, {"start": "after"}], ids=str)
def test_a_joint_start_that_fails_leaves_each_unit_to_its_own_turn(computer, trouble):
    computer.stop()
    computer.state(trouble=trouble)
    computer.restore()
    computer.is_back()


def test_nothing_stops_together_when_a_mask_is_not_seen_to_hold(computer):
    computer.state(trouble={"mask": "unsaid"})  # systemctl says that all is well
    computer.stop()
    assert all(len(call) == 2 for call in computer.calls("stop")), "each unit had a turn of its own"
    computer.stands_still()


def test_a_timer_that_is_no_longer_enabled_is_not_started(computer):
    computer.stop()
    computer.state(disabled=["b.timer"])
    with pytest.raises(RuntimeEvidenceError, match="svc_activation_resume b.timer: native refusal"):
        computer.restore()
    assert [computer.state()["active"][key] for key in TIMERS] == ["active", "inactive"]
    assert [computer.record["consumers"][key]["restore"] for key in TIMERS] == ["done", "pending"]


def test_a_timer_whose_held_start_comes_late_stays_held_until_then(computer, monkeypatch):
    monkeypatch.setattr(services, "_HELD_START_WAIT_S", 0)
    computer.stop()
    computer.state(late=["b.timer"])
    with pytest.raises(UpdateError, match="has not taken its held start; its service stays held"):
        computer.restore()
    assert [computer.record["consumers"][key]["restore"] for key in TIMERS] == ["done", "pending"]
    held = computer.state()["loaded"]
    assert held["b.service"]["drop_ins"] and not held["a.service"]["drop_ins"]
    (computer.runtime / "claudlobby-update-held-start" / "b.service").touch()  # its one elapse, skipped by the hold
    computer.restore()
    computer.is_back()


def test_a_unit_that_fails_as_it_stops_is_cleared_by_its_own_turn(computer):
    computer.state(fails_at_stop=["b.service"])
    computer.stop()
    computer.stands_still()
    assert computer.calls("reset-failed") == [["reset-failed", *TIMERS], ["reset-failed", "b.service"]]
    computer.restore()
    computer.is_back()


def test_a_unit_that_does_not_start_keeps_its_own_words_and_holds_back_no_other(computer):
    computer.stop()
    computer.state(does_not_start=["b.timer"])
    with pytest.raises(RuntimeEvidenceError, match="svc_activation_resume b.timer: native refusal"):
        computer.restore()
    assert [computer.record["consumers"][key]["restore"] for key in TIMERS] == ["done", "pending"]
    assert computer.state()["active"]["a.timer"] == "active"


def test_nothing_stops_together_while_one_of_the_units_runs_this_update(computer):
    services.quiesce_together(computer, list(TIMERS), computer.adapter)
    computer.hosts.add("b.service")
    computer.calls()
    assert services.quiesce_together(computer, list(JOBS), computer.adapter) == list(JOBS)
    assert not computer.calls("mask", "stop")
    assert all((computer.units / name).exists() for name in JOBS)


def test_a_unit_changed_since_the_update_was_prepared_is_named_as_before(computer):
    computer.state(active={**computer.state()["active"], "b.timer": "activating"})
    assert services.quiesce_together(computer, list(TIMERS), computer.adapter) == list(TIMERS)
    assert not computer.calls("mask", "stop")
    with pytest.raises(UpdateError, match='native state drifted before stop: b.timer was "enabled loaded active"'):
        computer.stop()


def test_a_definition_changed_since_the_update_was_prepared_stops_nothing(computer):
    (computer.units / "b.timer").write_text("[Timer]\nOnCalendar=daily\n")
    with pytest.raises(UpdateError, match="native definition changed"):
        computer.stop()
    assert not computer.calls("mask", "stop")


def test_a_look_at_many_units_answers_as_the_look_at_each(computer):
    adapter = computer.adapter
    asks = [(kind, str(computer.units / name), name) for name in (*TIMERS, *JOBS)
            for kind in ("state", "snapshot", "quiet")]
    answers = adapter.observe_units(asks)
    assert computer.calls("show") == [["show", *(name for _, _, name in asks)]]

    def single(kind, file, name):
        if kind == "state":
            return adapter.unit_state(file, name)
        if kind == "snapshot":
            return adapter.activation_snapshot(file, name)
        try:
            return adapter.observe_quiet(file, name, "", 0)
        except SupervisorRefused:
            return None

    assert answers == tuple(single(*ask) for ask in asks)
    assert None in answers and Quiet.NO_GROUP in answers, "both a quiet unit and one at work were looked at"


@pytest.mark.parametrize("method, args", [
    ("observe_units", ([("stop", "/units/a.timer", "a.timer")],)),
    ("observe_units", ([("state", "/units/a.timer", "--all")],)),
    ("activation_pause_each", ("1", [("/units/a.timer", "b.timer")])),
    ("activation_pause_each", ("1", [("/units/a.timer",)])),
    ("activation_resume_each", ([("/units/a.timer", "a.timer", "enabled loaded active")],)),  # not in its place
], ids=["another-call", "an-option", "another-file", "half-a-pair", "no-file"])
def test_a_joint_call_refuses_what_it_does_not_take_before_it_asks_systemd(computer, method, args):
    with pytest.raises(SupervisorRefused):
        getattr(computer.adapter, method)(*args)
    assert not (computer.base / "calls").read_text()


# The preparation of an update looks at all units that its candidate adds at once.

NEW = (*NEW_TIMERS, *NEW_JOBS)
READS = ("show", "list-unit-files", "list-units")
CHANGES = ("mask", "unmask", "stop", "start", "reset-failed", "daemon-reload")
#: What systemd is asked for one read of its folders and of the names of its units.
CATALOG = [["show"], ["list-unit-files"], ["list-units"]]


class Addition:
    """An update whose candidate adds the four new units of team alpha, at its preparation."""

    def __init__(self, computer, monkeypatch):
        self.computer, self.staged = computer, {}
        for name in NEW:
            timer = name.endswith(".timer")
            content = (b"[Timer]\nOnCalendar=hourly\n[Install]\nWantedBy=timers.target\n" if timer
                       else b"[Service]\nExecStart=/bin/true\n")
            source = computer.generated / name
            item = {"platform": "Linux", "source": str(source), "sha256": hashlib.sha256(content).hexdigest(),
                    "mode": 0o644, "phase": "producers", "scope": "fleet", "fleet": "alpha", "bot": None,
                    "working_directory": str(computer.generated.parent), "enroll": True,
                    "service": name.replace(".timer", ".service") if timer else None}
            self.staged[name] = (SimpleNamespace(source=source, environment=()), item, content)
        self.candidate = {"supervision": {"manager": "Linux", "domain": "", "directory": str(computer.units)},
                          "units": [item for _, item, _ in self.staged.values()]}
        monkeypatch.setattr(services.platform, "system", lambda: "Linux")
        monkeypatch.setattr(services, "staged_git_declarations", lambda *_: tuple(self.staged.values()))

    def freeze(self):
        """As the preparation of a first start freezes them: every unit is new."""
        return services.freeze_service_intent(None, self.computer.adapter, self.computer.units,
                                              candidate_snapshot=self.candidate, rendered=object())

    def alone(self, name):
        """As one of them is frozen when systemd is asked for it by itself."""
        return services._freeze_added(self.candidate, self.computer.adapter, self.computer.units, *self.staged[name],
                                      set(NEW_JOBS))


def test_new_units_are_frozen_after_one_look_at_all_of_them(computer, monkeypatch):
    """The preparation asks systemd once for all units that a candidate adds, and reads its folders and names once.
    Before, it asked for each unit by itself, after three such reads. What it writes down of each unit is the same."""
    addition = Addition(computer, monkeypatch)
    rows = addition.freeze()
    assert computer.calls(*READS, *CHANGES) == [["show", *NEW], *CATALOG]
    assert [row["absence"] for row in rows] == [
        {"manager": "Linux", "target": name, "destination": str(computer.units / name), "absent": True,
         "native": "not-found not-found inactive"} for name in NEW]
    assert rows == [addition.alone(name) for name in NEW]
    assert [call for call in computer.calls(*READS) if call[1:]] == [["show", name] for name in NEW]


def test_the_units_of_a_job_that_is_switched_on_are_frozen_after_one_look_at_both(computer, monkeypatch):
    addition = Addition(computer, monkeypatch)
    job = ("n.timer", "n.service")
    rows = [{"target": name, "installed": [], "declaration": {"scope": "fleet", "bot": None,
                                                              "source": str(computer.generated / name)}} for name in job]
    off = {"units": [{**item, "enroll": False} for _, item, _ in addition.staged.values()]}
    staged = {str(entry[0].source): entry for entry in addition.staged.values()}
    services._follow_switches(rows, off, addition.candidate, computer.adapter, computer.units, staged, set(NEW_JOBS), "Linux")
    assert computer.calls(*READS, *CHANGES) == [["show", *job], *CATALOG]
    assert rows == [{**addition.alone(name), "switch": "on"} for name in job]


@pytest.mark.parametrize("how", ["runs", "file"])
@pytest.mark.parametrize("name", [NEW[0], NEW[1], NEW[-1]], ids=["first", "middle", "last"])
def test_a_new_unit_that_is_there_already_refuses_the_preparation_as_it_did(computer, monkeypatch, name, how):
    addition = Addition(computer, monkeypatch)
    if how == "runs":  # systemd has it and no file says so: only its answer tells
        computer.state(active={**computer.state()["active"], name: "active"})
    else:
        (computer.units / name).write_text("of another installation\n")
    folder = sorted(path.name for path in computer.units.iterdir())
    with pytest.raises((UpdateError, RuntimeEvidenceError)) as refused:
        addition.freeze()
    assert computer.calls(*READS, *CHANGES) == [["show", *NEW], *CATALOG], "the look's own answer refuses, and nothing changed"
    assert str(refused.value) == (
        f"absence {name}: added native target absence is unproved" if how == "runs" else
        f"the service {name} is already there on this account: another installation has it, or left it behind")
    with pytest.raises(type(refused.value)) as alone:
        addition.alone(name)
    assert str(alone.value) == str(refused.value)
    assert sorted(path.name for path in computer.units.iterdir()) == folder


@pytest.mark.parametrize("answer", ["refuses", "times out", "another number", "none for one"])
def test_new_units_that_the_look_at_all_has_no_answer_for_are_asked_for_alone(computer, monkeypatch, answer):
    addition = Addition(computer, monkeypatch)
    look = computer.adapter.observe_units

    def without(asks):
        if answer == "refuses":
            raise SupervisorRefused("incomplete systemd batch")
        if answer == "times out":
            raise subprocess.TimeoutExpired("systemctl", 30)
        answers = look(asks)
        return answers[:-1] if answer == "another number" else (answers[0], None, *answers[2:])
    computer.adapter.observe_units = without
    rows = addition.freeze()
    del computer.adapter.observe_units
    asked = [["show", *NEW]] if answer in ("another number", "none for one") else []
    alone = [NEW[1]] if answer == "none for one" else NEW
    assert computer.calls(*READS, *CHANGES) == [*asked, *CATALOG, *(["show", name] for name in alone)]
    assert rows == [addition.alone(name) for name in NEW]


def test_a_mac_a_lone_new_unit_and_a_template_get_no_look_at_many():
    """A Mac has no such look (``Launchd.observe_units``), one unit gains nothing by it, and a template has no state."""
    adapter, folder = object(), Path("/units")  # a look at many would ask this adapter, which can't answer
    assert services._new_look([folder / "a.plist", folder / "b.plist"], "Darwin", adapter) is adapter
    assert services._new_look([folder / "a.service", folder / "job-failed@.service"], "Linux", adapter) is adapter
    assert services._new_look([], "Linux", adapter) is adapter
