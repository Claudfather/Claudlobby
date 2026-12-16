"""The operator gate's one-pass read asks the same native questions as the unit-by-unit read, in a few processes.

Each pair of runs below reads the same fixture twice: once unit by unit, as the gate read before, and once in one
pass (``Adapter.one_pass``, ``svc_activation_assert_external_each``). The answers must be identical; only the
number of processes may differ.
"""

import json
import os
import plistlib
import shutil
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from claudlobby import supervision_inventory as inventory
from claudlobby.command_result import CommandFailure
from claudlobby.commands.operator_context import require_operator_context
from claudlobby.supervision_inventory import Adapter, collect_enrollment
from tests.package_fixtures import source_package
from tests.settle_clock import settle_clock
from tests.test_supervision_inventory import Observations, _git_inventory_with_independent_updater

NATIVE = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts"
GHOST = {"LoadState": "not-found", "ActiveState": "inactive", "UnitFileState": "", "FragmentPath": "",
         "WorkingDirectory": "", "Environment": "", "DropInPaths": "", "NeedDaemonReload": "no",
         "Triggers": "", "TriggeredBy": ""}


def _launchd_batch(command, reader, **kwargs):
    domain, *labels = command[6:]
    replies = [reader([*command[:5], "svc_inventory_properties", domain + "/" + label], **kwargs)
               for label in labels]
    return subprocess.CompletedProcess(command, 0,
        "".join(f"{item.stdout}\0{item.returncode}\0" for item in replies),
        "".join(item.stderr + "\0" for item in replies))


class Manager(Observations):
    """``Observations`` whose user manager answers a property read of several units as ``systemctl show``
    does (one block per unit, a blank line between two) and answers the gate's ancestry questions from
    ``external``. ``arrive`` names a unit that the manager loads when the first property read comes, so the
    catalog moves during that inventory and then holds still."""

    def __init__(self, tmp_path):
        tmp_path.mkdir(parents=True, exist_ok=True)
        super().__init__(tmp_path)
        self.external = {}
        self.spawns = []
        self.arrive = None
        self.each = True  # False: a library without svc_activation_assert_external_each

    def runner(self, command, **kwargs):
        function, args = command[5], command[6:]
        self.spawns.append(function)
        if function == "svc_inventory_launchd_batch":
            return _launchd_batch(command, self.runner, **kwargs)
        if function == "svc_inventory_properties" and self.arrive:
            self.rows.append(f"loaded\t{self.arrive}")
            self.extra[self.arrive] = {"Id": self.arrive, **GHOST}
            self.arrive = None
        if function == "svc_inventory_properties" and len(args) > 1:
            self.calls.append((function, args))
            failed = [self.failures[name] for name in args if name in self.failures]
            if failed:
                return subprocess.CompletedProcess(command, failed[0][0], "", failed[0][1])
            values = {**self.extra, **self.properties}
            return subprocess.CompletedProcess(command, 0, "\n".join(
                "".join(f"{key}={value}\n" for key, value in values[name].items()) for name in args), "")
        if function == "svc_activation_assert_external":
            self.calls.append((function, args))
            return subprocess.CompletedProcess(command, self.external.get(args[1], 0), "", "")
        if function == "svc_activation_assert_external_each":
            self.calls.append((function, args))
            if not self.each:
                return subprocess.CompletedProcess(command, 127, "", "command not found\n")
            return subprocess.CompletedProcess(command, 0, "".join(
                f"{self.external.get(target, 0)}\n" for target in args[2::2]), "")
        return super().runner(command, **kwargs)


def _fixture(tmp_path, case, manager="Linux", bots=1):
    """Declared units, someone else's unit beside them, and the named defect."""
    obs = Manager(tmp_path)
    obs.manager = manager
    suffix = ".service" if manager == "Linux" else ".plist"
    for index in range(bots):
        obs.add(f"alpha.worker{index}{suffix}", "bot", working=obs.root / f"runtime/alpha/bots/worker{index}")
    obs.add("owner" + suffix)
    if manager == "Linux":
        service = obs.add("alpha.watch.service", "fleet")
        obs.add("alpha.watch.timer", "fleet", service=service.name)
        own = obs.env
        obs.env = {"CLAUDLOBBY_ROOT": str(tmp_path / "elsewhere")}
        other = obs.add("com.example.other.service", working=tmp_path / "elsewhere", declared=False)
        obs.env = own
    if case == "foreign-owner":
        # A declared unit whose reviewed bytes name another directory: the owner reader answers 1.
        name = "alpha.worker0" + suffix
        for path in (obs.root / "generated" / name, obs.installed / name):
            if manager == "Linux":
                text = path.read_text().replace(f"WorkingDirectory={obs.root}/runtime/alpha/bots/worker0",
                                                f"WorkingDirectory={tmp_path / 'elsewhere'}")
                path.write_text(text)
            else:
                source = plistlib.loads(path.read_bytes())
                source["WorkingDirectory"] = str(tmp_path / "elsewhere")
                path.write_bytes(plistlib.dumps(source))
        (tmp_path / "elsewhere").mkdir(exist_ok=True)
    elif case == "unknown-owner":
        other.write_text("[Service]\nWorkingDirectory=/a\n[Service]\nWorkingDirectory=/b\n")  # the reader answers 3
    elif case == "unreadable":
        obs.failures["owner.service"] = (1, "Failed to get properties: Access denied")
    elif case == "alias":
        obs.properties["owner.service"]["Id"] = "owner-renamed.service"
    elif case == "foreign-alias":
        obs.properties[other.name]["Id"] = "com.example.renamed.service"
    elif case == "churn":
        obs.arrive = "arrived.service"
    elif case == "duplicate-key":
        obs.properties["owner.service"]["Environment"] += "\nId=owner.service"
    elif case == "embedded-blank-line":
        obs.properties["owner.service"]["Environment"] += (
            "\n\nId=owner.service\nLoadState=loaded\nActiveState=active")
    return obs


def _inventory(obs, one_pass, *, batch_launchd=False):
    """The gate's native reads up to its ancestry questions: its catalog read, then the inventory."""
    adapter = Adapter(obs.package, runner=obs.runner, batch_launchd=batch_launchd)
    catalog = adapter.read("svc_inventory_catalog")
    if one_pass:
        adapter = adapter.one_pass(catalog)
    obs.spawns.clear()
    result = collect_enrollment(obs.root, tuple(obs.declarations), adapter=adapter)
    try:
        result.require_complete()
        refusal = None
    except inventory.InventoryError as exc:
        refusal = (type(exc), str(exc))
    return (result.units, result.issues, result.foreign, result.observed_files, result.catalog, refusal)


def _both(tmp_path, case, manager="Linux", bots=1):
    """The same fixture read unit by unit, then in one pass: (before, after, the one-pass read's processes)."""
    obs = _fixture(tmp_path, case, manager, bots)
    rows, extra, arrive = list(obs.rows), dict(obs.extra), obs.arrive
    before = _inventory(obs, one_pass=False)
    obs.rows, obs.extra, obs.arrive = rows, extra, arrive
    after = _inventory(obs, one_pass=True)
    return before, after, obs.spawns


LINUX_CASES = ["complete", "foreign-owner", "unknown-owner", "unreadable", "alias", "foreign-alias", "churn",
               "duplicate-key", "embedded-blank-line"]


@pytest.mark.parametrize("case", LINUX_CASES)
def test_one_pass_inventory_reads_exactly_what_the_unit_by_unit_inventory_reads(tmp_path, case):
    before, after, _ = _both(tmp_path, case)
    assert after == before and repr(after) == repr(before)
    refusal = after[-1]
    if case == "complete":
        assert refusal is None
    else:
        expected = {"foreign-owner": "generated ownership is foreign or unknown",
                    "unknown-owner": "com.example.other.service: installed ownership is unknown",
                    "unreadable": "owner.service: cannot observe effective definition",
                    "alias": "owner.service: cannot observe effective definition: native identity is an unproved alias",
                    "foreign-alias": None,
                    "churn": "catalog changed during inventory: appeared loaded arrived.service",
                    "duplicate-key": "owner.service: cannot observe effective definition: ambiguous native unit properties",
                    "embedded-blank-line":
                        "owner.service: cannot observe effective definition: ambiguous native unit properties"}[case]
        if expected is None:
            assert refusal is None
        else:
            assert refusal is not None and expected in refusal[1]
    if case == "churn":
        assert refusal[0] is inventory.CatalogChanged


@pytest.mark.parametrize("case", ["complete", "foreign-owner"])
def test_one_pass_inventory_on_launchd_reads_what_the_unit_by_unit_inventory_reads(tmp_path, case):
    obs = _fixture(tmp_path, case, "Darwin")
    before = _inventory(obs, one_pass=False)
    after = _inventory(obs, one_pass=True)
    forecast = _inventory(obs, one_pass=True, batch_launchd=True)
    assert "svc_inventory_launchd_batch" in obs.spawns and forecast == before
    assert after == before and repr(after) == repr(before)
    assert (after[-1] is None) is (case == "complete")


@pytest.mark.parametrize("change", ["arrival", "departure", "pid", "status"])
def test_forecast_rejects_transient_change_at_the_closing_catalog(tmp_path, monkeypatch, change):
    obs = _fixture(tmp_path, "complete", "Darwin")
    opening = obs.catalog()
    if change == "arrival":
        closing = opening + "-\t0\tcom.example.arrival\n"
    else:
        row = {"departure": "", "pid": "711\t0\talpha.worker0\n", "status": "710\t1\talpha.worker0\n"}
        closing = opening.replace("710\t0\talpha.worker0\n", row[change])
    assert closing != opening
    # The next observation would see the original labels again. The first
    # inventory must still be discarded before the expensive arrival reads.
    catalogs = iter((opening, closing, opening, opening))
    monkeypatch.setattr(obs, "catalog", lambda: next(catalogs))
    refusal = _inventory(obs, one_pass=True, batch_launchd=True)[-1]
    assert refusal and refusal[0] is inventory.CatalogChanged
    assert not any("com.example.arrival" in str(args) for _, args in obs.calls)
    assert _inventory(obs, one_pass=True, batch_launchd=True)[-1] is None
    # A settled retry has to query the entire original roster again.
    reads = [args[0] for function, args in obs.calls if function == "svc_inventory_properties"]
    assert sorted(reads) == sorted(["gui/501/alpha.worker0", "gui/501/owner"] * 2)


def test_forecast_rejects_another_running_pid_in_a_declared_print(tmp_path):
    obs = _fixture(tmp_path, "complete", "Darwin")
    name = "alpha.worker0.plist"
    obs.launchd[name] = obs.launchd[name].replace("\tpid = 710\n", "\tpid = 711\n")
    assert "\tpid = 711\n" in obs.launchd[name]
    assert _inventory(obs, one_pass=True)[-1] is None  # Other reads still compare activity.
    refusal = _inventory(obs, one_pass=True, batch_launchd=True)[-1]
    assert refusal and refusal[0] is inventory.CatalogChanged


@pytest.mark.parametrize("manager, read, change", [
    ("Darwin", 2, "arrival"), ("Darwin", 3, "departure"),
    ("Darwin", 2, "pid"), ("Darwin", 3, "status"), ("Linux", 2, "arrival"),
])
def test_forecast_rejects_movement_seen_only_by_the_independent_updater(tmp_path, monkeypatch, manager, read, change):
    obs, job, _, fixture = _git_inventory_with_independent_updater(tmp_path, manager)
    opening = obs.catalog()
    if change == "arrival":
        moved = opening + ("loaded\tnew.service\n" if manager == "Linux" else "-\t0\tnew\n")
    else:
        row = {"departure": "", "pid": "711\t0\texample.worker\n", "status": "710\t1\texample.worker\n"}
        moved = opening.replace("710\t0\texample.worker\n", row[change])
    assert moved != opening

    def runner(command, **kwargs):
        if command[5] == "svc_inventory_launchd_batch":
            return _launchd_batch(command, fixture, **kwargs)
        return fixture(command, **kwargs)

    def observe():
        adapter = Adapter(obs.package, runner=runner, batch_launchd=True)
        gate = adapter.one_pass(adapter.read("svc_inventory_catalog"))
        return collect_enrollment(obs.root, tuple(obs.declarations), adapter=gate).require_complete()

    # The installed updater's definition reads the catalog between the normal
    # opening and closing reads. Subsequent observations see the original list.
    catalogs = iter([opening] * (read - 1) + [moved])
    monkeypatch.setattr(obs, "catalog", lambda: next(catalogs, opening))
    with pytest.raises(inventory.CatalogChanged):
        observe()
    assert str(job.installed) in observe().foreign


def test_forecast_rejects_duplicate_header_in_the_closing_catalog(tmp_path, monkeypatch):
    obs = _fixture(tmp_path, "complete", "Darwin")
    opening = obs.catalog()
    catalogs = iter((opening, opening + "PID\tStatus\tLabel\n"))
    monkeypatch.setattr(obs, "catalog", lambda: next(catalogs))
    refusal = _inventory(obs, one_pass=True, batch_launchd=True)[-1]
    assert refusal and "unknown launchctl list row" in refusal[1]


def test_one_pass_inventory_asks_one_property_read_and_runs_no_owner_process(tmp_path):
    obs = _fixture(tmp_path, "complete", bots=8)
    _inventory(obs, one_pass=False)
    assert obs.spawns.count("svc_bot_unit_owned_by") > 8 and obs.spawns.count("svc_inventory_properties") > 8
    _inventory(obs, one_pass=True)
    assert obs.spawns == ["svc_inventory_properties", "svc_inventory_catalog"]


def test_one_pass_answers_each_unit_property_read_once_and_then_asks_again(tmp_path):
    obs = _fixture(tmp_path, "complete")
    adapter = Adapter(obs.package, runner=obs.runner).one_pass("opening catalog")
    adapter.prefetch_properties(["owner.service", "alpha.watch.service"])
    assert adapter.read("svc_inventory_catalog") == "opening catalog"
    assert adapter.read("svc_inventory_catalog") == obs.catalog()  # the closing read is fresh
    obs.properties["owner.service"]["ActiveState"] = "inactive"
    assert "ActiveState=active\n" in adapter.read("svc_inventory_properties", "owner.service")
    assert "ActiveState=inactive\n" in adapter.read("svc_inventory_properties", "owner.service")
    assert obs.spawns == ["svc_inventory_properties", "svc_inventory_catalog", "svc_inventory_properties"]


@pytest.mark.parametrize("reply", ["fragment", "duplicate-key", "unknown-key"])
def test_a_batch_block_that_is_no_whole_unit_read_leaves_that_unit_to_be_read_alone(tmp_path, reply):
    obs = _fixture(tmp_path, "complete")
    whole = "".join(f"{key}={value}\n" for key, value in obs.properties["owner.service"].items())
    forged = {"fragment": "Id=alpha.watch.service\nLoadState=loaded\n",
              "duplicate-key": "".join(f"{key}={value}\n" for key, value in obs.properties["alpha.watch.service"].items())
              + "Id=alpha.watch.service\n",
              "unknown-key": "".join(f"{key}={value}\n" for key, value in obs.properties["alpha.watch.service"].items())
              + "Extra=1\n"}[reply]

    def runner(command, **kwargs):
        if command[5] == "svc_inventory_properties" and len(command) > 7:
            obs.spawns.append("batch")
            return subprocess.CompletedProcess(command, 0, whole + "\n" + forged, "")
        return obs.runner(command, **kwargs)
    adapter = Adapter(obs.package, runner=runner).one_pass("catalog")
    adapter.prefetch_properties(["owner.service", "alpha.watch.service"])
    assert adapter.read("svc_inventory_properties", "owner.service") == whole
    assert adapter.read("svc_inventory_properties", "alpha.watch.service") == "".join(
        f"{key}={value}\n" for key, value in obs.properties["alpha.watch.service"].items())
    assert obs.spawns == ["batch", "svc_inventory_properties"]  # the second unit was read alone


def test_one_pass_owner_reader_is_the_release_reader_with_the_shell_statuses(tmp_path):
    """In this process, the selected release's bot-unit-owner.py answers as the shell function answers."""
    unit = tmp_path / "worker.service"
    owner = tmp_path / "bot"
    owner.mkdir()
    shell = Adapter(source_package())
    one_pass = shell.one_pass("")
    contents = {"owned": f"[Service]\nWorkingDirectory={owner}\n", "other": "[Service]\nWorkingDirectory=/elsewhere\n",
                "none": "[Service]\nExecStart=/bin/true\n", "ambiguous": "[Service]\n[Service]\n", "missing": None}
    for label, content in contents.items():
        unit.unlink(missing_ok=True)
        if content is not None:
            unit.write_text(content)
        native = shell.call("svc_bot_unit_owned_by", unit, owner)
        local = one_pass.call("svc_bot_unit_owned_by", unit, owner)
        assert (local.returncode, local.stderr) == (native.returncode, native.stderr), label
        assert local.returncode == {"owned": 0, "other": 1, "none": 2}.get(label, 3)


# The shell layer: svc_activation_assert_external_each against svc_activation_assert_external, through the real
# supervisor.sh, with a stand-in manager and a stand-in kernel ancestry check.

SYSTEMCTL = """#!/bin/bash
printf 'systemctl %s\\n' "$*" >> "$UNITS/calls"
[ "$1 $2" = "--user show" ] || exit 99
shift 3
[ "$#" -le 1 ] || [ ! -e "$UNITS/refuse-batch" ] || exit 1
first=1
for name in "$@"; do
    [ -f "$UNITS/$name.show" ] || exit 1
    [ "$first" = 1 ] || printf '\\n'
    first=0
    cat "$UNITS/$name.show"
done
"""

LAUNCHCTL = """#!/bin/bash
printf 'launchctl %s\\n' "$*" >> "$UNITS/calls"
case "$1" in
    manageruid) printf '501\\n' ;;
    managername) printf 'Aqua\\n' ;;
    list) printf 'PID\\tStatus\\tLabel\\n600\\t0\\tcom.example.a\\n-\\t0\\tcom.example.b\\n700\\t0\\tcom.example.other\\n' ;;
    *) exit 99 ;;
esac
"""

# Answers the kernel ancestry predicates from $CALLER_ANSWERS; a missing answer is unknown (3).
CALLER = """import json, os, sys
answers = json.load(open(os.environ["CALLER_ANSWERS"]))
with open(os.environ["UNITS"] + "/calls", "a") as log:
    log.write("caller " + " ".join(sys.argv[1:]) + "\\n")
if answers.get("broken"):
    sys.exit(1)
if sys.argv[1] == "each":
    sys.stdout.write("".join(f"{answers.get(m + ' ' + t, 3)}\\n" for m, t in zip(sys.argv[3::2], sys.argv[4::2])))
    sys.exit(0)
sys.exit(answers.get(sys.argv[1] + " " + sys.argv[3], 3))
"""


def _show(target, fragment, *, load="loaded", active="active", sub="running", state="enabled",
          group="", main=0, control=0, ident=None):
    lines = [f"Id={ident or target}", f"LoadState={load}", f"ActiveState={active}", f"SubState={sub}",
             f"UnitFileState={state}", f"FragmentPath={fragment}"]
    if target.endswith(".service"):
        lines += [f"ControlGroup={group}", f"MainPID={main}", f"ControlPID={control}"]
    return "\n".join(lines) + "\n"


def _native(tmp_path, monkeypatch, system):
    native = tmp_path / "native"
    native.mkdir()
    for name in ("supervisor.sh", "bot-unit-owner.py"):
        shutil.copy2(NATIVE / name, native / name)
    (native / "supervisor-caller.py").write_text(CALLER)
    tools = tmp_path / "tools"
    tools.mkdir()
    for name, text in (("systemctl", SYSTEMCTL), ("launchctl", LAUNCHCTL), ("uname", f"#!/bin/sh\necho {system}\n")):
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    units = tmp_path / "units"
    units.mkdir()
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("UNITS", str(units))
    monkeypatch.setenv("CALLER_ANSWERS", str(tmp_path / "answers.json"))
    return Adapter(replace(source_package(), native=native)), units


def _linux_units(units):
    """(file, target) pairs, their stand-in states, and the kernel answers: every shape the verb reads."""
    other = units.parent / "other"
    pairs, answers = [], {"cgroup /user.slice/a.service": 0, "cgroup /user.slice/b.service": 1, "unit e.service": 0}
    shapes = {
        "a.service": dict(group="/user.slice/a.service", main=10),       # external, by its control group
        "b.service": dict(group="/user.slice/b.service", main=11),       # hosts the caller
        "c.service": dict(main=12),                                      # running without a control group
        "d.timer": dict(active="inactive", sub="dead"),                  # a timer runs nothing
        "e.service": dict(active="failed", sub="failed"),                # failed: asked by unit name
        "f.service": dict(fragment=str(other / "f.service")),            # another definition is effective
        "g.service": dict(ident="g-renamed.service"),                    # an alias
        "h.service": dict(active="inactive", sub="dead"),                # stopped
        "i.service": dict(group="/user.slice/i.service", main=13),       # the kernel cannot say
    }
    for target, shape in shapes.items():
        installed = units / target
        installed.write_text("[Unit]\n")
        shape.setdefault("fragment", str(installed))
        (units / f"{target}.show").write_text(_show(target, **shape))
        pairs.append((str(installed), target))
    return pairs, answers


def _compare(adapter, units, pairs, caller="4242"):
    (units / "calls").write_text("")
    alone = [adapter.call("svc_activation_assert_external", file, target, caller).returncode for file, target in pairs]
    alone_calls = (units / "calls").read_text().splitlines()
    (units / "calls").write_text("")
    batch = adapter.call("svc_activation_assert_external_each", caller, *(part for pair in pairs for part in pair))
    batch_calls = (units / "calls").read_text().splitlines()
    assert batch.returncode == 0, batch.stderr
    assert batch.stdout == "".join(f"{status}\n" for status in alone)
    return alone, alone_calls, batch_calls


@pytest.mark.parametrize("variant", ["one-show", "show-refuses-a-batch", "a-target-the-read-refuses", "no-kernel-answer",
                                     "embedded-blank-line", "empty-block"])
def test_each_unit_gets_the_status_svc_activation_assert_external_gives_it(tmp_path, monkeypatch, variant):
    adapter, units = _native(tmp_path, monkeypatch, "Linux")
    pairs, answers = _linux_units(units)
    if variant == "show-refuses-a-batch":
        (units / "refuse-batch").write_text("")
    if variant == "a-target-the-read-refuses":
        pairs.append((str(units / "other-name.service"), "j.service"))
    if variant == "no-kernel-answer":
        answers["broken"] = True
    if variant == "embedded-blank-line":
        # A value holding a blank line: the batch splits into one block too many.
        show = units / "d.timer.show"
        show.write_text(show.read_text() + "\nId=h.service\nLoadState=loaded\n")
    if variant == "empty-block":
        (units / "h.service.show").write_text("")  # one block per unit, but this one is empty
    (tmp_path / "answers.json").write_text(json.dumps(answers))
    alone, alone_calls, batch_calls = _compare(adapter, units, pairs)
    if variant == "no-kernel-answer":
        # A failing check exits 1, which the verb reads as its answer, for every unit that asks it.
        assert alone == [1, 1, 3, 0, 1, 3, 3, 0, 1]
    else:
        expected = [0, 1, 3, 0, 0, 3, 3, 0, 3]
        if variant == "embedded-blank-line":
            expected[3] = 3  # the read of that unit alone refuses its blank line
        if variant == "empty-block":
            expected[7] = 3  # and an empty read
        assert alone[:9] == expected
        assert alone[9:] == ([3] if variant == "a-target-the-read-refuses" else [])
    shows = [call for call in batch_calls if call.startswith("systemctl ")]
    kernel = [call for call in batch_calls if call.startswith("caller ")]
    assert len(kernel) == 1 and kernel[0].startswith("caller each 4242 ")
    if variant in ("one-show", "no-kernel-answer"):
        assert len(shows) == 1 and shows[0].endswith(" ".join(target for _, target in pairs))
    elif variant in ("show-refuses-a-batch", "embedded-blank-line", "empty-block"):
        assert len(shows) == 1 + len(pairs)  # the batch is set aside: every unit is read alone
    else:
        assert len(shows) == len(pairs) - 1  # no batch; the refused name is never asked about
    alone_shows = [call for call in alone_calls if call.startswith("systemctl ")]
    assert len(alone_shows) == len(pairs) - (variant == "a-target-the-read-refuses")


def test_incomplete_later_launchd_batch_refuses_the_entire_enrollment(tmp_path):
    obs = _fixture(tmp_path, "complete", "Darwin")
    original = obs.runner

    def runner(command, **kwargs):
        if command[5] == "svc_inventory_launchd_batch" and "owner" in command[7:]:
            return subprocess.CompletedProcess(command, 0, "truncated", "")
        return original(command, **kwargs)

    obs.runner = runner
    with pytest.raises(inventory.InventoryError, match="incomplete launchd"):
        _inventory(obs, one_pass=True, batch_launchd=True)


def test_user_job_lookup_can_finish_before_a_slow_unrelated_gui_batch():
    user_read = threading.Event()

    def runner(command, **kwargs):
        assert command[5] == "svc_inventory_launchd_batch"
        domain, label = command[6:]
        if label == "slow":
            assert domain == "gui/501" and user_read.wait(2)
        elif domain == "gui/501":
            return subprocess.CompletedProcess(command, 0, "\0" "113\0", "Could not find service\0")
        else:
            assert (domain, label) == ("user/501", "helper")
            user_read.set()
        return subprocess.CompletedProcess(command, 0, label + "\0" "0\0", "\0")

    gate = Adapter(source_package(), runner=runner, batch_launchd=True).one_pass("")
    gate.prefetch_launchd("gui/501", ["slow.plist", "helper.plist"], set())
    assert gate.call("svc_inventory_properties", "gui/501/slow").stdout == "slow"
    assert inventory._launchd_missing(gate.call("svc_inventory_properties", "gui/501/helper"))
    assert gate.call("svc_inventory_properties", "user/501/helper").stdout == "helper"
    assert not gate._launchd


def test_forecast_consumes_launchd_batches_before_the_next_window():
    def runner(command, **kwargs):
        assert command[5] == "svc_inventory_launchd_batch"
        labels = command[7:]
        assert 1 <= len(labels) <= 96
        return subprocess.CompletedProcess(command, 0, "".join(f"{label}\0" "0\0" for label in labels),
                                           "\0" * len(labels))

    gate = Adapter(source_package(), runner=runner, batch_launchd=True).one_pass("")
    jobs = {f"job{i}.plist" for i in range(800)}
    seen = set()
    for name in inventory._launchd_jobs(gate, "gui/501", jobs, set()):
        assert 1 <= len(gate._launchd) <= 768
        label = name.removesuffix(".plist")
        assert gate.call("svc_inventory_properties", "gui/501/" + label).stdout == label
        seen.add(name)
    assert seen == jobs and not gate._launchd


def test_launchd_forecast_reads_each_label_once_in_the_proved_domain(tmp_path, monkeypatch):
    adapter, units = _native(tmp_path, monkeypatch, "Darwin")
    tool = tmp_path / "tools/launchctl"
    tool.write_text(LAUNCHCTL.replace("    *) exit 99", r"""
    print)
        case "$2" in
            gui/501/owned|gui/501/helper) echo "Could not find service" >&2; exit 113 ;;
            gui/501/denied) echo "permission denied" >&2; exit 113 ;;
        esac
        printf '%s\n' "$2" ;;
    *) exit 99"""))
    gate = Adapter(adapter.package, batch_launchd=True).one_pass("")
    labels = ["owned", "helper", "denied", *(f"other.{i}" for i in range(36))]
    gate.prefetch_launchd("gui/501", [label + ".plist" for label in labels], {"owned.plist"})
    before = (units / "calls").read_text().splitlines()
    assert sorted(row for row in before if row.startswith("launchctl print ")) == sorted(
        [f"launchctl print gui/501/{label}" for label in labels] + ["launchctl print user/501/helper"])
    assert before.count("launchctl manageruid") < len(labels)
    for label in labels:
        result = gate.call("svc_inventory_properties", "gui/501/" + label)
        if label in ("owned", "helper", "denied"):
            assert result.returncode == 113
            assert inventory._launchd_missing(result) == (label != "denied")
        else:
            assert result.returncode == 0 and result.stdout == "gui/501/" + label + "\n"
    assert gate.call("svc_inventory_properties", "user/501/helper").stdout == "user/501/helper\n"
    assert (units / "calls").read_text().splitlines() == before
    gate.call("svc_inventory_properties", "gui/501/owned")
    assert (units / "calls").read_text().count("launchctl print gui/501/owned\n") == 2
    assert adapter.call("svc_inventory_launchd_batch", "gui/999", "owned").returncode == 3
    assert adapter.call("svc_inventory_launchd_batch", "gui/501", "bad/name").returncode == 3


@pytest.mark.parametrize("status,output,error", [
    (3, "", ""), (0, "truncated", "\0"), (0, "job\0x\0", "\0"),
    (0, "job\0" "0\0", ""), (0, "job\0" "0\0extra", "\0")])
def test_partial_launchd_batch_does_not_satisfy_a_gate(tmp_path, status, output, error):
    def runner(command, **options):
        return subprocess.CompletedProcess(command, status, output, error)

    gate = Adapter(source_package(), runner=runner, batch_launchd=True).one_pass("")
    with pytest.raises(inventory.InventoryError, match="incomplete launchd"):
        gate.prefetch_launchd("gui/501", {"one.plist"}, set())


def test_each_launchd_job_gets_the_status_svc_activation_assert_external_gives_it(tmp_path, monkeypatch):
    adapter, units = _native(tmp_path, monkeypatch, "Darwin")
    pairs = []
    for label in ("com.example.a", "com.example.b", "com.example.c"):
        installed = units / f"{label}.plist"
        installed.write_text("<plist/>\n")
        pairs.append((str(installed), f"gui/501/{label}"))
    pairs.append((str(units / "wrong.plist"), "gui/501/com.example.d"))  # the read refuses it
    (tmp_path / "answers.json").write_text(json.dumps({
        "launchd 600: 600 700": 1, "launchd -: 600 700": 0}))
    alone, _, batch_calls = _compare(adapter, units, pairs)
    assert alone == [1, 0, 0, 3]
    assert len([call for call in batch_calls if call.startswith("caller ")]) == 1


def test_forecast_asks_one_fresh_launchd_list_for_all_caller_predicates(tmp_path, monkeypatch):
    adapter, units = _native(tmp_path, monkeypatch, "Darwin")
    (tmp_path / "answers.json").write_text(json.dumps({
        "launchd 600: 600 700": 1, "launchd -: 600 700": 0}))
    gate = Adapter(adapter.package, batch_launchd=True).one_pass(adapter.read("svc_inventory_catalog"))
    gate.read("svc_inventory_catalog")
    pairs = [(str(units / f"com.example.{name}.plist"), f"gui/501/com.example.{name}") for name in "abc"]
    actual, _, calls = _compare(gate, units, pairs)
    assert actual == [1, 0, 0] and calls.count("launchctl list") == 1
    for file, target in (("relative.plist", "gui/501/relative"), (pairs[0][0], "gui/501/wrong"),
                         (pairs[0][0], "user/501/com.example.a")):
        with pytest.raises(inventory.InventoryError, match="binding"):
            gate.call("svc_activation_assert_external_each", "4242", file, target)
    tool = tmp_path / "tools/launchctl"
    for changed in (LAUNCHCTL.replace("600", "601"), LAUNCHCTL.replace("com.example.other", "com.example.c")):
        tool.write_text(changed)
        with pytest.raises(inventory.CatalogChanged):
            gate.call("svc_activation_assert_external_each", "4242", *pairs[0])
    for malformed in (LAUNCHCTL.replace("600", "1"), LAUNCHCTL.replace("com.example.b", "com.example.a")):
        tool.write_text(malformed)
        with pytest.raises(inventory.InventoryError):
            gate.call("svc_activation_assert_external_each", "4242", *pairs[0])


@pytest.mark.parametrize("code, output", [(1, ""), (2, ""), (0, "0\n"), (0, "0\n9\n")])
def test_forecast_never_retries_bad_kernel_answers_as_successful_singles(tmp_path, monkeypatch, code, output):
    from claudlobby.commands.operator_context import _external_statuses

    adapter, directory = _native(tmp_path, monkeypatch, "Darwin")
    (adapter.package.native / "supervisor-caller.py").write_text(
        f"import sys\nif sys.argv[1] == 'each':\n    sys.stdout.write({output!r})\n    sys.exit({code})\n")
    gate = Adapter(adapter.package, batch_launchd=True).one_pass(adapter.read("svc_inventory_catalog"))
    gate.read("svc_inventory_catalog")
    units = [SimpleNamespace(installed=[SimpleNamespace(path=directory / (label + ".plist"))],
                             target="gui/501/" + label) for label in ("com.example.a", "com.example.b")]
    (directory / "calls").write_text("")
    statuses = _external_statuses(gate, units, "4242")
    if code == 1:
        assert list(statuses) == [1, 1]
    else:
        with pytest.raises(inventory.InventoryError, match="caller evidence"):
            list(statuses)
    assert (directory / "calls").read_text().splitlines().count("launchctl list") == 1


# The kernel layer: supervisor-caller.py's each answers each predicate as main does.

def _caller_module():
    """supervisor-caller.py's functions, sharing one namespace a test can patch."""
    namespace = {"__name__": "supervisor_caller"}
    path = NATIVE / "supervisor-caller.py"
    exec(compile(path.read_bytes(), str(path), "exec"), namespace)
    return namespace


CGROUPS = {
    "worker": "0::/user.slice/worker.service/child\n",
    "escaped": "0::/user.slice/worker\\x2dother.service\n",
    "v1": "12:cpu:/x\n1:name=systemd:/user.slice/worker.service\n",
    "none": "12:cpu:/x\n",
    "broken": "garbage\n",
}
PREDICATES = [("launchd", "600:600 799"), ("launchd", "799:600 799"), ("launchd", "-:799"), ("launchd", "bad"),
              ("cgroup", "/user.slice/worker.service"), ("cgroup", "/user.slice/work"), ("cgroup", "/"),
              ("unit", "worker.service"), ("unit", "other.service"), ("unit", "../worker.service"),
              ("unit", "worker-other.service"), ("other", "x")]


@pytest.mark.parametrize("cgroup", sorted(CGROUPS) + ["unreadable"])
def test_each_kernel_predicate_answers_as_main_answers_it(cgroup):
    module = _caller_module()

    def read_text(self):
        if cgroup == "unreadable":
            raise OSError("unreadable")
        return CGROUPS[cgroup]
    with patch.object(Path, "read_text", read_text):
        module["ancestry"] = lambda pid: [100, 600]
        alone = [module["main"](mode, "100", target) for mode, target in PREDICATES]
        together = module["each"]("100", [part for pair in PREDICATES for part in pair])
    assert together == alone
    assert set(alone) <= {0, 1, 3} and 3 in alone


def test_each_kernel_predicate_is_unknown_when_the_ancestry_moves_or_cannot_be_read():
    module = _caller_module()
    chains = iter([[100, 600], [100, 600]])
    module["ancestry"] = lambda pid: next(chains)
    checks = ["launchd", "600:600", "launchd", "799:600 799"]
    assert module["each"]("100", checks) == [1, 0]
    chains = iter([[100, 600], [100, 1]])
    assert module["each"]("100", checks) == [3, 3]
    chains = iter([[100, 600], [100, 1]])
    assert module["main"]("launchd", "100", "600:600") == 3

    def unreadable(pid):
        raise ValueError("incomplete process ancestry")
    module["ancestry"] = unreadable
    assert module["each"]("100", checks) == [3, 3]


def test_the_kernel_check_prints_one_status_per_predicate():
    script = str(NATIVE / "supervisor-caller.py")
    result = subprocess.run([sys.executable, script, "each", "1", "launchd", "600:600", "unit", "x.service"],
                            capture_output=True, text=True, check=False)
    assert (result.returncode, result.stdout) == (0, "3\n3\n")  # pid 1 is no ordinary caller
    result = subprocess.run([sys.executable, script, "each", "1", "launchd"], capture_output=True, text=True)
    assert (result.returncode, result.stdout) == (3, "")


# The gate: the same outcome, read unit by unit or in one pass, and a bounded number of processes per read.

def _gate(monkeypatch, obs, *, one_pass):
    from claudlobby import active_config, config_units, context
    package = SimpleNamespace(installation=object(), source_revision="a" * 40)
    monkeypatch.setattr(context, "resolve_paths", lambda **_: SimpleNamespace(package=package))
    monkeypatch.setattr(active_config, "read_current_config", lambda *_a, **_k: {})
    monkeypatch.setattr(config_units, "current_git_declarations", lambda *_: tuple(obs.declarations))
    monkeypatch.setattr(inventory, "Adapter", lambda _package: Adapter(obs.package, runner=obs.runner))
    if not one_pass:
        monkeypatch.delattr(Adapter, "one_pass")
    for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE"):
        monkeypatch.delenv(name, raising=False)


def _outcome(tmp_path, monkeypatch, case, *, one_pass, bots=1):
    obs = _fixture(tmp_path, "churn" if case == "churn" else "foreign-owner" if case == "refused" else "complete",
                   bots=bots)
    if case == "conflict":
        obs.external["alpha.worker0.service"] = 1
    elif case == "unknown":
        obs.external["owner.service"] = 3
    elif case == "conflict-after-unknown":
        obs.external["owner.service"] = 3
        obs.external["alpha.watch.service"] = 1
    obs.each = one_pass
    with monkeypatch.context() as scope:
        _gate(scope, obs, one_pass=one_pass)
        waits = settle_clock(scope)
        try:
            require_operator_context(obs.root, settle_s=10)
            outcome = "admitted"
        except CommandFailure as exc:
            outcome = (exc.error.code, exc.error.message.replace(str(tmp_path), "<tmp>"),
                       json.dumps(exc.data, sort_keys=True).replace(str(tmp_path), "<tmp>"))
    return outcome, waits, obs


@pytest.mark.parametrize("case", ["admitted", "conflict", "unknown", "conflict-after-unknown", "refused", "churn"])
def test_the_gate_answers_the_same_read_unit_by_unit_or_in_one_pass(tmp_path, monkeypatch, case):
    before = _outcome(tmp_path / "before", monkeypatch, case, one_pass=False)
    after = _outcome(tmp_path / "after", monkeypatch, case, one_pass=True)
    assert after[:2] == before[:2]
    expected = {"admitted": "admitted", "churn": "admitted",
                "conflict": ("conflict", "operation requires an operator shell outside a managed unit"),
                "unknown": ("unavailable", "operator ancestry could not be verified"),
                "conflict-after-unknown": ("unavailable", "operator ancestry could not be verified")}
    if case == "refused":
        assert after[0][0] == "unavailable" and "generated ownership is foreign or unknown" in after[0][1]
    else:
        assert after[0] == expected[case] or after[0][:2] == expected[case]
    assert after[1] == ([1.0] if case == "churn" else [])


def test_a_gate_read_starts_a_fixed_number_of_native_processes_whatever_the_unit_count(tmp_path, monkeypatch):
    spawns = {}
    for bots in (1, 12):
        for one_pass in (False, True):
            _, _, obs = _outcome(tmp_path / f"{bots}-{one_pass}", monkeypatch, "admitted", one_pass=one_pass, bots=bots)
            spawns[bots, one_pass] = list(obs.spawns)
    # The gate's catalog, one property read, the closing catalog, one ancestry question for every unit.
    assert spawns[1, True] == spawns[12, True] == [
        "svc_inventory_catalog", "svc_inventory_properties", "svc_inventory_catalog",
        "svc_activation_assert_external_each"]
    # Unit by unit: a property read, owner reads and an ancestry question for each unit.
    for bots in (1, 12):
        assert len(spawns[bots, False]) > 3 * (bots + 3)
