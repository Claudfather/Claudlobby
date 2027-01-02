"""fleet-pulse starts its Python parts with the `python3` it finds, and on a Mac that can be Apple's own, 3.9, also
with Homebrew's beside it: /usr/bin stands before Homebrew's folder in the path its job gets.

These load with that one what the sweep starts, and read a team's questions with it. Where the system has no
Python they are skipped, and where it has a newer one they show less: a part that only 3.9 refuses is caught
on a Mac.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from uuid import uuid4

import pytest

from claudlobby import task_operations as tasks
from tests.plane_fixtures import REPO
from tests.test_task_operations import estate  # noqa: F401
from tests.test_task_questions import Asked

SYSTEM = Path("/usr/bin/python3")
SCRIPTS = REPO / "claudlobby/_runtime_scripts"


def _works():
    """On a Mac without Apple's developer tools this file is a stand-in that only offers to install them."""
    try:
        return subprocess.run([str(SYSTEM), "-I", "-S", "-c", ""], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


pytestmark = pytest.mark.skipif(not _works(), reason="no system python3")

#: Named in those files too, and started only with the installation's own Python.
OWN_PYTHON = {"bot-subreaper.py", "claudlobby.runtime_admission"}

LOAD = """
import importlib, importlib.util, json, sys
sys.dont_write_bytecode = True
root, modules, files = json.loads(sys.argv[1])
sys.path.insert(0, root)
failed = {}
for name in modules + files:
    try:
        if name in modules:
            importlib.import_module(name)
        else:
            spec = importlib.util.spec_from_file_location("part_%d" % files.index(name), name)
            part = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(part)
    except BaseException as exc:
        failed[name] = repr(exc)
print(json.dumps(failed))
"""


def _parts():
    """What the sweep starts or loads, modules and script files, as its own files name it: a new one named there is here by itself."""
    # These two are loaded inside a function of plane-socket-client.py, which sends each of the sweep's events.
    modules, files = {"claudlobby.plane.capture_policy", "claudlobby.plane.queue_names"}, {"plane-readers.py"}
    for script in ("fleet-pulse.sh", "lib-common.sh", "plane-emit.sh"):
        text = "\n".join(line for line in (SCRIPTS / script).read_text().splitlines() if not line.lstrip().startswith("#"))
        files |= set(re.findall(r'/([a-z_-]+\.py)"', text))
        modules |= {f"claudlobby.standalone.{name}" for name in re.findall(r'/\.\./standalone/([a-z_]+)\.py"', text)}
        modules |= {f"claudlobby.{name}" for name in re.findall(r"^from claudlobby\.(\w+) import", text, re.M)}
    files = {name for name in files if (SCRIPTS / name).exists()}  # the others are standalone ones, above
    readers = (SCRIPTS / "plane-readers.py").read_text()
    modules |= {f"claudlobby.{name}" for name in re.findall(r'_selected_package_module\("(\w+)"\)', readers)}
    return modules - OWN_PYTHON, files - OWN_PYTHON


def test_everything_the_sweep_starts_loads_with_the_system_python():
    modules, files = _parts()
    assert {"claudlobby.task_questions", "claudlobby.turn_marks", "claudlobby.standalone.pane_send"} <= modules, modules
    assert {"plane-lookup.py", "dispatch-overdue.py", "browser-scan.py", "plane-socket-client.py"} <= files, files
    asked = [str(REPO), sorted(modules), [str(SCRIPTS / name) for name in sorted(files)]]
    r = subprocess.run([str(SYSTEM), "-S", "-E", "-c", LOAD, json.dumps(asked)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    assert json.loads(r.stdout) == {}


def test_the_system_python_reads_which_questions_wait(estate):  # noqa: F811
    asked = Asked(*estate)
    asked.answer()
    tasks.escalate(asked.worker, str(uuid4()), asked.task.task_id, question="Open on Mondays?")
    r = subprocess.run([str(SYSTEM), "-S", "-E", str(SCRIPTS / "plane-lookup.py"), "--root", str(asked.lead.root),
                        "--escalated", "--fleet", "example"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    rows = [line.split("\t") for line in r.stdout.splitlines()]
    assert [(row[4], row[-1]) for row in rows] == [("0", "Open on Sundays?"), ("1", "Open on Mondays?")]
