"""CI's test lanes: which job runs which test, and how a flaky test leaves the
required lanes without disappearing.

A flaky test is quarantined with ``@pytest.mark.quarantine(issue=<number>)``.
The required lanes deselect it (test.yml's shards, ``harness`` jobs and
``pytest``, conformance.yml's ``vault-tests``), and the ``quarantine`` workflow,
which no ruleset should require, runs it on every PR and push to main. So it
still fails where people can see it, without turning a merge red. The
end-to-end harness is marked ``harness`` and runs in a job of its own on each
platform.

A pull request runs the rest of the suite on Linux with Python 3.10, in shards
that pytest-split divides it into. A change to documents alone runs only their tests, and the
harness runs only for a change to what it tests (tests/test_linux_choice.py). The macOS Python 3.11 lane runs on PRs with the
``macos-on-draft`` label, and on main in release runs, of which the nightly is one
(release-tests.yml, tests/test_release_runs.py). Any other
ready PR runs the macOS tests of what it changes (macos-changes.yml,
tests/test_macos_choice.py).
``pytest``, Linux with Python 3.11, runs in
release runs only: in shards, and at night also whole in one process (one-process.yml). Each platform's gate job carries the platform's check
name and passes only when its shards ran the suite they collected, each test
once (tests/ci_shards.py, tests/test_ci_shards.py).

Pinned here, by running pytest's own selection on each job's real ``-m``
expression rather than by reading the expressions:

- on each event and platform, every test lands in exactly one lane of the
  ``tests`` side, whatever its markers;
- a quarantine that names no tracking issue is refused, in the required lane
  too, before ``-m`` has deselected it;
- no required lane removes a test any other way. A ``--deselect`` node id that
  stops matching deselects nothing and says nothing, and ``-k`` is a substring
  match on names, so both drop tests without a trace;
- an empty quarantine is a green lane, not a red one;
- every shard lists the suite it collected in the step and environment it runs
  it in, and each gate waits for every shard and passes only when each passed;
- the macOS lane skips a PR without the label, marking a draft ready repeats
  none of its Linux jobs, and the gate a skipped lane leaves behind does not
  carry the gate's check name;
- main's Linux runs take turns.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests import ci_shards, linux_choice, main_runs

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
CONFIG = REPO / "pyproject.toml"
QUARANTINE_POLICY = REPO / "tests" / "quarantine_policy.py"

# (workflow file, job id) for each lane.
PYTEST = ("test.yml", "pytest-shard")
HARNESS = ("test.yml", "harness-shard")
HARNESS_MACOS = ("test.yml", "harness-macos")
UBUNTU_SHARDS = ("test.yml", "supported-ubuntu-shard")
MACOS_SHARDS = ("test.yml", "supported-macos-shard")
VAULT = ("conformance.yml", "vault-tests")
QUARANTINE = ("quarantine.yml", "quarantine")
ONE_PROCESS = ("one-process.yml", "pytest")
DOCUMENTS = ("test.yml", "documents")  # in place of the Linux shards, for a change to documents alone
MACOS_CHANGES = ("macos-changes.yml", "macos")  # one job: chosen tests, and no harness
REQUIRED = (PYTEST, HARNESS, HARNESS_MACOS, UBUNTU_SHARDS, MACOS_SHARDS, VAULT, MACOS_CHANGES, ONE_PROCESS, DOCUMENTS)

# A pull request's Linux check and its shards have a name of their own: they may leave slow tests out.
UBUNTU_NAME = "${{ github.event_name == 'pull_request' && 'pull request tests' || 'supported' }} (ubuntu-latest, py3.10)"
# Each sharded lane's gate: its job id, and the check name the merge gate reads.
GATES = {
    UBUNTU_SHARDS: ("supported-ubuntu", UBUNTU_NAME),
    MACOS_SHARDS: ("supported-macos", "supported (macos-latest, py3.11)"),
    HARNESS: ("harness", "harness"),
    PYTEST: ("pytest", "pytest"),
}
# The env var holding each lane's shard count: macOS has fewer shards than Linux.
SPLITS_ENV = {UBUNTU_SHARDS: "TEST_SPLITS", MACOS_SHARDS: "MACOS_TEST_SPLITS", HARNESS: "HARNESS_SPLITS",
              PYTEST: "PYTEST_SPLITS"}
# The tests side of each run: the full-suite lane, the harness lane and the
# quarantine lane that one event runs for one platform when the lane runs.
SIDES = {
    "release-linux-3.11": (PYTEST, HARNESS, QUARANTINE),
    "pull-request-and-main-linux": (UBUNTU_SHARDS, HARNESS, QUARANTINE),
    "pull-request-macos": (MACOS_SHARDS, HARNESS_MACOS, QUARANTINE),
}

# One probe test per marker combination a real test can carry.
PROBE = """
import pytest


def test_plain():
    pass


@pytest.mark.harness
def test_harness():
    pass


@pytest.mark.vault
def test_vault():
    pass


@pytest.mark.quarantine(issue=1)
def test_quarantined():
    pass


@pytest.mark.harness
@pytest.mark.quarantine(issue=1)
def test_quarantined_harness():
    pass


@pytest.mark.vault
@pytest.mark.quarantine(issue=1)
def test_quarantined_vault():
    pass
"""

SHELL_OPERATORS = {"||", "&&", "|", ";", "&", ">", ">>", "<", "2>&1"}


def _workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _steps(lane):
    workflow, job = lane
    doc = _workflow(workflow)
    # A job that calls a reusable workflow (`uses:` at job level, as
    # rollout-check.yml's does) has no steps of its own. The workflow it calls
    # is a file here, and the finder scans that file's jobs as themselves.
    return doc["jobs"][job].get("steps", [])


def _run_argvs(run):
    """The arguments of every pytest invocation in one shell script: after
    `pytest` or `python -m pytest`, cut at the first shell operator."""
    argvs = []
    for line in run.replace("\\\n", " ").splitlines():
        try:
            tokens = shlex.split(line, comments=True)
        except ValueError:
            continue
        for i, tok in enumerate(tokens):
            if i and tokens[i - 1] == "--lane":  # a gate's lane name, which may be `pytest`
                continue
            direct = tok == "pytest" or tok.endswith("/pytest")
            module = tok == "pytest" and i > 0 and tokens[i - 1] == "-m"
            if direct or module:
                rest = []
                for arg in tokens[i + 1 :]:
                    if arg in SHELL_OPERATORS or arg.startswith((">", "2>")):
                        break
                    rest.append(arg)
                argvs.append(rest)
                break
    return argvs


def _pytest_argvs(lane):
    """The arguments of every pytest invocation in a job's shell steps."""
    return [argv for step in _steps(lane) for argv in _run_argvs(step.get("run", ""))]


def _expressions(lane):
    """The -m expression of every pytest invocation in the job: each carries one."""
    argvs = _pytest_argvs(lane)
    assert argvs, f"{lane}: runs no pytest"
    expressions = set()
    for argv in argvs:
        assert "-m" in argv, (
            f"{lane} runs pytest with no -m, so it runs quarantined tests too: {argv}"
        )
        expressions.add(argv[argv.index("-m") + 1])
    return expressions


def _expression(lane):
    """The one -m expression a lane runs: a shard lists its suite with the selection it runs."""
    expressions = _expressions(lane)
    assert len(expressions) == 1, f"{lane} selects differently in one job: {expressions}"
    return expressions.pop()


def _probe_dir(tmp_path, source=PROBE):
    probe = tmp_path / "probe"
    probe.mkdir()
    # The real collection policy, without unrelated application-origin checks.
    shutil.copy(QUARANTINE_POLICY, probe / "conftest.py")
    (probe / "test_probe.py").write_text(source)
    return probe


def _collect(probe, expression):
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(CONFIG),
            "--rootdir",
            str(probe),
            "-p",
            "no:cacheprovider",
            "--collect-only",
            "-q",
            "-m",
            expression,
            str(probe),
        ],
        capture_output=True,
        text=True,
        cwd=probe,
    )
    selected = {
        line.split("::")[-1]
        for line in proc.stdout.splitlines()
        if "::" in line and not line.startswith(" ")
    }
    return proc, selected


@pytest.mark.parametrize("side", SIDES)
def test_every_test_lands_in_exactly_one_lane_of_the_tests_side(tmp_path, side):
    full, harness, quarantine = SIDES[side]
    probe = _probe_dir(tmp_path)
    lanes = {lane: _collect(probe, _expression(lane)) for lane in SIDES[side]}
    for lane, (proc, _) in lanes.items():
        assert proc.returncode in (0, 5), (lane, proc.stdout, proc.stderr)
    assert lanes[full][1] == {"test_plain", "test_vault"}
    assert lanes[harness][1] == {"test_harness"}
    assert lanes[quarantine][1] == {
        "test_quarantined",
        "test_quarantined_harness",
        "test_quarantined_vault",
    }
    every = set().union(*(sel for _, sel in lanes.values()))
    assert sum(len(sel) for _, sel in lanes.values()) == len(every) == 6


def _jobs_running_pytest():
    """Every (workflow, job) that invokes pytest, outside the quarantine lane."""
    for wf in sorted(WORKFLOWS.glob("*.yml")):
        if wf.name == QUARANTINE[0]:
            continue
        for job in yaml.safe_load(wf.read_text()).get("jobs", {}):
            if _pytest_argvs((wf.name, job)):
                yield (wf.name, job)


def test_every_other_job_that_runs_pytest_leaves_quarantine_out(tmp_path):
    """Not only the named lanes: a job added later (a platform matrix, say)
    must deselect quarantined tests too, or it runs them red on every PR."""
    jobs = list(_jobs_running_pytest())
    assert set(REQUIRED) <= set(jobs), jobs  # the finder sees the known lanes
    probe = _probe_dir(tmp_path)
    quarantined = {"test_quarantined", "test_quarantined_harness", "test_quarantined_vault"}
    for lane in jobs:
        for expression in _expressions(lane):
            proc, selected = _collect(probe, expression)
            assert proc.returncode in (0, 5), (lane, proc.stdout, proc.stderr)
            assert not selected & quarantined, (lane, selected)


def test_the_macos_job_of_a_change_selects_as_the_whole_macos_lane():
    """The chosen tests as its shards run them, and no harness test."""
    listing, run = _pytest_argvs(MACOS_CHANGES)
    assert [(argv[argv.index("-m") + 1], argv[argv.index("-m") + 2]) for argv in (listing, run)] == [
        (_expression(MACOS_SHARDS), "@suite.txt")] * 2
    assert listing[:2] == ["--collect-only", "--verbosity=-1"] and "--collect-only" not in run


def test_the_job_of_a_change_to_documents_selects_as_the_linux_shards():
    listing, run = _pytest_argvs(DOCUMENTS)
    assert _expression(DOCUMENTS) == _expression(UBUNTU_SHARDS)
    assert "@chosen.txt" in listing and "@chosen.txt" in run and "--collect-only" not in run
    assert "3.10" in str(_steps(DOCUMENTS)) and _job(DOCUMENTS)["needs"] == ["choose"]


def test_the_vault_lane_leaves_quarantine_out(tmp_path):
    proc, selected = _collect(_probe_dir(tmp_path), _expression(VAULT))
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert selected == {"test_vault"}


BAD_QUARANTINES = {
    "bare": "@pytest.mark.quarantine",
    "reason_only": '@pytest.mark.quarantine(reason="flaky")',
    "issue_as_text": '@pytest.mark.quarantine(issue="1947")',
    "issue_zero": "@pytest.mark.quarantine(issue=0)",
}


def test_a_quarantine_naming_no_tracking_issue_is_refused_in_the_required_lane(
    tmp_path,
):
    """Refused in the lane that deselects it, and every refusal is named, not
    just the first."""
    source = "import pytest\n" + "".join(
        f"\n\n{mark}\ndef test_{name}():\n    pass\n"
        for name, mark in BAD_QUARANTINES.items()
    )
    proc, _ = _collect(_probe_dir(tmp_path, source), _expression(PYTEST))
    out = proc.stdout + proc.stderr
    assert proc.returncode == 4, out
    assert "quarantine(issue=<number>)" in out, out
    for name in BAD_QUARANTINES:
        assert f"test_probe.py::test_{name}" in out, (name, out)


@pytest.mark.parametrize("mark,rc", [("every_push", 4), ('every_push(reason=" ")', 4), ('every_push("text")', 4),
                                     ('every_push(reason="it guards who may approve")', 0)])
def test_a_test_that_runs_on_every_push_says_why(tmp_path, mark, rc):
    source = f"import pytest\n\n\n@pytest.mark.{mark}\ndef test_slow():\n    pass\n"
    proc, _ = _collect(_probe_dir(tmp_path, source), _expression(PYTEST))
    out = proc.stdout + proc.stderr
    assert proc.returncode == rc and ("must say why" in out) is (rc != 0), out


def test_a_quarantine_naming_its_issue_is_accepted(tmp_path):
    source = "import pytest\n\n\n@pytest.mark.quarantine(issue=1947)\ndef test_flaky():\n    pass\n"
    proc, selected = _collect(_probe_dir(tmp_path, source), _expression(QUARANTINE))
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert selected == {"test_flaky"}


@pytest.mark.parametrize("lane", REQUIRED, ids=lambda lane: lane[1])
def test_no_required_lane_removes_a_test_but_by_marker(lane):
    # A shard's --splits and --group take the rest of the suite away from it;
    # its gate proves the shards' shares add up to the suite.
    for argv in _pytest_argvs(lane):
        for arg in argv:
            assert not arg.startswith(("--deselect", "--ignore", "-k")), (lane, argv)


@pytest.mark.parametrize(
    "fake_rc,step_ok", [(0, True), (5, True), (1, False), (4, False)]
)
def test_the_quarantine_lane_is_green_when_empty_and_red_when_a_test_fails(
    tmp_path, fake_rc, step_ok
):
    """Run the lane's real step with a stand-in pytest that exits fake_rc,
    under the shell Actions uses for a run step (bash -e)."""
    run = [s["run"] for s in _steps(QUARANTINE) if "pytest" in s.get("run", "")]
    assert len(run) == 1, run
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "pytest"
    fake.write_text(f"#!/bin/sh\nexit {fake_rc}\n")
    fake.chmod(0o755)
    proc = subprocess.run(
        ["bash", "-e", "-c", run[0]],
        env={"PATH": f"{bindir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert (proc.returncode == 0) is step_ok, (fake_rc, proc.returncode, proc.stderr)


@pytest.mark.parametrize(
    "lane,installer",
    [(HARNESS, "apt-get install"), (HARNESS_MACOS, "brew install")],
    ids=["linux", "macos"],
)
def test_the_harness_job_installs_tmux_so_the_harness_cannot_skip_silently(lane, installer):
    installs = " ".join(s.get("run", "") for s in _steps(lane))
    assert installer in installs and "tmux" in installs, installs


def test_the_harness_is_marked_for_its_own_lane():
    from tests import test_validate_harness

    marks = {
        m.name
        for m in getattr(
            test_validate_harness.test_validate_bot_change_harness, "pytestmark", []
        )
    }
    assert "harness" in marks, marks


def test_the_lane_markers_are_registered(pytestconfig):
    names = {
        line.split(":")[0].split("(")[0].strip()
        for line in pytestconfig.getini("markers")
    }
    assert {"vault", "harness", "quarantine", "every_push"} <= names, names


# --- the shards and their gates (#1945) ---------------------------------------------------------

def _job(lane):
    workflow, job = lane
    return _workflow(workflow)["jobs"][job]


def _shard_step(lane):
    steps = [s for s in _job(lane)["steps"] if _run_argvs(s.get("run", ""))]
    assert len(steps) == 1, [s.get("name") for s in steps]  # one step, one environment
    return steps[0]


MACOS_LABEL = "contains(github.event.pull_request.labels.*.name, 'macos-on-draft')"
MACOS_RUNS = f"inputs.commit || {MACOS_LABEL}"  # a release run has a commit, a Linux run of main has none
# The `if` of each job of the macOS lane: its shards, its harness and its gate.
MACOS_LANE = {
    MACOS_SHARDS[1]: MACOS_RUNS,
    HARNESS_MACOS[1]: MACOS_RUNS,
    GATES[MACOS_SHARDS][0]: f"${{{{ !cancelled() && ({MACOS_RUNS}) }}}}",
}
# The matrix key that gives the macOS gate job its name. GitHub shows a job its
# `if` skips under its unexpanded name, so this is what a skipped gate is called,
# and one whose run is cancelled before its shards finish.
MACOS_GATE_NAME_KEY = "macos-ci-not-selected"


def test_the_linux_311_lane_runs_in_release_runs_only():
    """A pull request and main's run after a merge have the Linux suite once, on 3.10, the
    floor version. 3.11 runs on Linux only where a run has a commit to test: every night and
    before a release. The other Linux test jobs run on every event."""
    jobs = _workflow("test.yml")["jobs"]
    assert jobs[PYTEST[1]]["if"] == "inputs.commit"
    assert jobs[GATES[PYTEST][0]]["if"] == "${{ !cancelled() && inputs.commit }}"
    others = {
        job: spec.get("if") for job, spec in jobs.items()
        if job not in {PYTEST[1], GATES[PYTEST][0], "complete", "next", *MACOS_LANE}
    }
    # On a pull request `choose` may leave some out. On main it is skipped and says nothing.
    chosen = {
        "choose": "github.event_name == 'pull_request'",
        DOCUMENTS[1]: "needs.choose.outputs.suite == 'false'",
        UBUNTU_SHARDS[1]: "${{ !cancelled() && needs.choose.outputs.suite != 'false' }}",
        HARNESS[1]: "${{ !cancelled() && needs.choose.outputs.harness != 'false' }}",
    }
    assert others == {**dict.fromkeys(others, "${{ !cancelled() }}"), **chosen}


def test_each_run_of_main_is_green_only_with_every_part_it_should_have(tmp_path):
    """A skipped job leaves a workflow green, and `linux tests on main` is the run's result. So the
    last job counts the parts: Linux 3.11 and macOS are left out after a merge and nowhere else."""
    last = _workflow("test.yml")["jobs"]["complete"]
    assert last["needs"] == [GATES[PYTEST][0], GATES[UBUNTU_SHARDS][0], GATES[MACOS_SHARDS][0], GATES[HARNESS][0],
                             HARNESS_MACOS[1]]
    assert last["if"] == "${{ !cancelled() && github.event_name != 'pull_request' }}"
    (step,) = last["steps"]
    # Each part by name, in the order the step compares: GitHub promises no order for `needs.*`.
    assert step["env"] == {"COMMIT": "${{ inputs.commit }}",
                           "RESULTS": " ".join("${{ needs.%s.result }}" % part for part in last["needs"])}
    after_a_merge, release = "skipped success skipped success skipped", " ".join(["success"] * 5)
    broken = ["skipped skipped skipped success skipped", "skipped success skipped skipped skipped",
              "skipped failure skipped success skipped", "skipped success skipped cancelled skipped",
              "skipped success success success success", "success success skipped success skipped", ""]
    for commit, green in (("", after_a_merge), ("a" * 40, release)):
        for results in (after_a_merge, release, *broken):
            output = tmp_path / "output"; output.write_text("")
            done = subprocess.run(["bash", "-e", "-c", step["run"]], capture_output=True, text=True, env={
                "PATH": "/usr/bin:/bin", "COMMIT": commit, "RESULTS": results, "GITHUB_OUTPUT": str(output)})
            assert (done.returncode == 0) is (results == green), (commit, results, done.stdout)
            assert output.read_text() == ("passed=true\n" if commit and results == green else "")


def _remove_base(base):
    """Remove a real step's --basetemp, and nothing that only might be one."""
    if base.parent == Path("/tmp") and base.name.startswith("pt."):
        shutil.rmtree(base, ignore_errors=True)


def _remove_scratch(scratch, tmp_path):
    """Remove a real step's scratch tree, which macOS's mktemp makes outside tmp_path."""
    made = ["cache", "config", "data", "home", "state", "tmp"]
    if (scratch.is_dir() and not scratch.is_relative_to(tmp_path)
            and scratch.name.startswith("tmp.")
            and sorted(child.name for child in scratch.iterdir()) == made):
        shutil.rmtree(scratch)


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes from a read-only directory")
@pytest.mark.parametrize("fake_rc,locks,step_rc", [(0, False, 0), (0, True, 1), (3, True, 3)])
def test_the_linux_311_lane_fails_on_files_it_cannot_delete(tmp_path, fake_rc, locks, step_rc):
    """A test's own files are the conftest's to delete (test_conftest_kept_directory.py); its
    tmp_path is in the --basetemp, which the step deletes. Runs the real step with a stand-in
    Python that can leave a directory there nobody can delete."""
    assert _job(PYTEST)["env"]["CLAUDLOBBY_TEST_DISPOSABLE_HOST"] == "0"
    run, = [s["run"] for s in _steps(PYTEST) if "-m pytest" in s.get("run", "")]
    fake = tmp_path / ".venv/bin/python"
    fake.parent.mkdir(parents=True)
    fake.write_text(
        "#!/bin/bash\n"
        'case " $* " in *" --collect-only "*|*tests/ci_shards.py*) exit 0; esac\n'
        'while [ "$1" != --basetemp ]; do [ $# -gt 0 ] || exit 9; shift; done\n'
        f'printf "%s\\n" "$2" "$HOME" > "{tmp_path}/made"; mkdir -p "$2/popen-gw0/left"; touch "$2/popen-gw0/left/file"\n'
        + ('chmod 500 "$2/popen-gw0/left"\n' if locks else "") + f"exit {fake_rc}\n")
    fake.chmod(0o755)
    try:
        proc = subprocess.run(["bash", "-e", "-c", run], cwd=tmp_path, capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path), "TEST_WORKERS": "4",
                                   "PYTEST_SPLITS": "4", "TEST_GROUP": "1"}, timeout=60)
    finally:
        left = False
        if (tmp_path / "made").exists():  # the stand-in ran
            base, home = map(Path, (tmp_path / "made").read_text().splitlines())
            left = (base / "popen-gw0/left").is_dir()
            if left:
                (base / "popen-gw0/left").chmod(0o700)
            _remove_base(base)
            _remove_scratch(home.parent, tmp_path)
    assert proc.returncode == step_rc, proc.stdout + proc.stderr
    assert (tmp_path / "pytest.rc").read_text().strip() == str(step_rc)
    assert left is (step_rc != 0)


def test_only_the_macos_lane_depends_on_the_label():
    jobs = _workflow("test.yml")["jobs"]
    assert {job: jobs[job].get("if") for job in MACOS_LANE} == MACOS_LANE
    on_macos = {
        job for job, spec in jobs.items()
        if str(spec.get("runs-on", "")).startswith("macos")
    }
    assert on_macos | {GATES[MACOS_SHARDS][0]} == set(MACOS_LANE), on_macos
    elsewhere = [
        job for job, spec in jobs.items()
        if job not in MACOS_LANE and "draft" in str(spec.get("if", ""))
    ]
    assert not elsewhere, elsewhere


def test_a_skipped_macos_gate_does_not_carry_the_gates_check_name():
    """A pull request without the label skips this lane, and a required check reads
    a skipped job as met: it would say the whole suite passed on macOS. So the gate's name is not
    written on the job: it is the one value of a matrix, which GitHub expands
    only for a job that runs. A skipped gate shows as the matrix key, and
    nothing called by the gate's check name exists on a commit until a run that
    ran the lane has judged it."""
    gate_id, check_name = GATES[MACOS_SHARDS]
    gate = _workflow("test.yml")["jobs"][gate_id]
    assert gate["name"] == f"${{{{ matrix.{MACOS_GATE_NAME_KEY} }}}}"
    assert gate["strategy"] == {"matrix": {MACOS_GATE_NAME_KEY: [check_name]}}
    # The check name is nowhere else on the job that a skipped run could show.
    assert check_name not in gate["name"]
    # The Linux gate never skips, so its name needs no matrix.
    linux_id, linux_name = GATES[UBUNTU_SHARDS]
    assert _workflow("test.yml")["jobs"][linux_id]["name"] == linux_name


def test_a_pull_request_may_leave_slow_tests_out_and_main_never_does():
    """`choose` runs on a pull request alone, so its outputs are empty anywhere else, and then every
    shard, every test and the whole suite's check are there."""
    job, gate = _job(UBUNTU_SHARDS), _workflow("test.yml")["jobs"][GATES[UBUNTU_SHARDS][0]]
    assert job["name"] == f"{UBUNTU_NAME} shard ${{{{ matrix.group }}}}"
    assert job["strategy"]["matrix"]["group"] == "${{ fromJSON(needs.choose.outputs.groups || '[1, 2, 3, 4, 5, 6]') }}"
    assert job["env"]["TEST_SPLITS"] == "${{ needs.choose.outputs.machines || '6' }}"
    assert job["env"]["LEAVE_OUT"] == "${{ needs.choose.outputs.everything == 'false' && '-p tests.linux_choice' || '' }}"
    assert job["env"]["SLOW_TESTS_OF"] == "${{ needs.choose.outputs.slow }}"
    listing, run = _run_argvs(_shard_step(UBUNTU_SHARDS)["run"])
    assert "$LEAVE_OUT" in listing and "$LEAVE_OUT" in run
    assert all("LEAVE_OUT" not in str(_job(lane)) for lane in (*REQUIRED, QUARANTINE) if lane != UBUNTU_SHARDS)
    checks = {step["if"]: step["run"] for step in gate["steps"] if "shards shards" in step.get("run", "") or "check --lane" in step.get("run", "")}
    assert set(checks) == {"github.event_name != 'pull_request'",
                           "github.event_name == 'pull_request' && needs.choose.outputs.suite != 'false'"}
    assert "--lane 'supported (ubuntu-latest, py3.10)'" in checks["github.event_name != 'pull_request'"]
    # Times of a part of the suite must not look like a new .test_durations.
    kept = [step["if"] for step in gate["steps"] if "durations" in str(step.get("run", "")) + str(step.get("with", ""))]
    assert kept == ["needs.choose.outputs.everything != 'false'"] * 2

def test_marking_a_draft_ready_repeats_no_linux_job():
    """The draft's last push already ran them; macos-changes.yml, which does start then, runs the
    macOS tests (test_macos_choice.py). These are the event's defaults, and no push
    starts a run: main-tests.yml starts main's. `labeled` is not among them: the label is read
    when a run starts, and a run started by any label would put a skipped
    result over a green one."""
    doc = _workflow("test.yml")
    triggers = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on` as true
    assert set(triggers["pull_request"]["types"]) == {
        "opened", "synchronize", "reopened",
    }
    assert set(triggers) == {"workflow_dispatch", "pull_request", "workflow_call"}


@pytest.mark.parametrize("lane", [UBUNTU_SHARDS, PYTEST], ids=lambda lane: lane[1])
def test_the_git_installation_rehearsal_runs_once_in_each_linux_lane(lane):
    """The real prepare-only proof: in the required Python 3.10 shards on every pull
    request, and with Python 3.11 in release runs."""
    steps = [s for s in _steps(lane) if "git_installation_smoke.py" in s.get("run", "")]
    assert len(steps) == 1 and steps[0]["if"] == "matrix.group == 1", steps
    assert "--disposable-root" in steps[0]["run"]
    assert "--wheel" not in steps[0]["run"]
    assert not any("release_assembly_smoke.py" in s.get("run", "") for s in _steps(lane))


def test_a_run_needs_no_more_macos_jobs_than_the_account_runs_at_once():
    """GitHub runs five macOS jobs at once on this account's plan: a sixth
    would wait for one of the run's own first five to finish."""
    jobs = _workflow("test.yml")["jobs"].values()
    macos = sum(
        len(spec.get("strategy", {}).get("matrix", {}).get("group", [None]))
        for spec in jobs
        if str(spec.get("runs-on", "")).startswith("macos")
    )
    assert macos <= 5, macos


MAIN = "refs/heads/main"


def _concurrency_group(name, event, number, run_id, ref=MAIN, commit=None):
    """The group GitHub gives a run of workflow ``name``: ``number`` is its pull
    request's, or None for a run of main, and ``commit`` a release run's."""
    doc = _workflow(name)
    context = {
        "github.workflow": doc["name"],
        "github.event.pull_request.number": number,
        f"(github.event_name == 'workflow_dispatch' && github.ref == '{MAIN}' && !inputs.commit && 'main')":
            "main" if (event, ref, commit) == ("workflow_dispatch", MAIN, None) else False,
        "github.run_id": run_id,
    }

    def value(match):
        # A key this does not know fails here, so a new expression is read, not guessed.
        choices = [context[key.strip()] for key in match[1].split("||")]
        return str(next((choice for choice in choices if choice), ""))

    return re.sub(r"\$\{\{(.*?)\}\}", value, doc["concurrency"]["group"])


def test_mains_linux_runs_wait_for_one_another_and_cancel_nothing():
    """One group for main's Linux runs, and no cancelling, so the run going now
    finishes. A release run, a pull request and a run started by hand on another
    branch neither wait for them nor take a waiting one's place."""
    full = "workflow_dispatch"
    assert _concurrency_group("test.yml", full, None, 1) == _concurrency_group("test.yml", full, None, 2)
    others = [_concurrency_group("test.yml", *run) for run in (
        (full, None, 1), (full, None, 6, "refs/heads/topic"), (full, None, 2, MAIN, "a"), (full, None, 3, MAIN, "a"),
        ("pull_request", 7, 4), ("pull_request", 8, 5))]
    assert len(set(others)) == len(others), others
    assert _workflow("test.yml")["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


ON_MAIN = f"github.ref == '{MAIN}'"


def test_the_linux_311_suite_is_split_as_a_pull_requests():
    job = _job(PYTEST)
    assert job["timeout-minutes"] == 60 and job["strategy"]["matrix"]["group"] == [1, 2, 3, 4, 5, 6]
    assert _workflow("test.yml")["env"]["PYTEST_SPLITS"] == "6" and "PYTEST_SPLITS" not in job["env"]


def test_the_end_of_a_linux_run_looks_for_the_next_one():
    """After a failure and a time limit too, on main only, and without a say in the result.
    It waits for every other job, so that a re-run of any of them runs it again."""
    jobs = _workflow("test.yml")["jobs"]
    last = jobs["next"]
    assert last["if"] == f"always() && github.event_name == 'workflow_dispatch' && {ON_MAIN} && !inputs.commit"
    assert last["continue-on-error"] is True and last["permissions"] == {"actions": "write"}
    needed, reach = set(), list(last["needs"])
    while reach:
        job = reach.pop()
        needed.add(job)
        reach += jobs[job].get("needs", [])
    assert needed == set(jobs) - {"next"}
    (step,) = last["steps"]
    assert 'gh workflow run main-tests.yml --ref main -f after="$RUN_ID" && exit 0' in step["run"]
    assert step["run"].startswith("for pause in ") and step["run"].endswith("exit 1\n")  # tried again


def test_no_job_with_a_right_to_start_runs_or_write_statuses_serves_a_pull_request():
    """Only these jobs in the workflows of main's runs hold either right. `tests` passes one on
    to `next`, and `tested` only reads (test_release_runs.py)."""
    workflows = ("test.yml", "main-tests.yml", "release-tests.yml")
    holders = {
        (name, job) for name in workflows for job, spec in _workflow(name)["jobs"].items()
        if {"actions", "statuses"} & set(spec.get("permissions", {}))
    }
    assert holders == {("test.yml", "next"), ("main-tests.yml", "look"),
                       *(("release-tests.yml", job) for job in ("check", "tests", "result", "tested"))}
    assert [_workflow(name)["permissions"] for name in workflows] == [{"contents": "read"}, {}, {}]
    assert all("pull_request" not in _workflow(name)[True] for name in workflows[1:])


def test_looks_for_the_next_run_take_turns_and_none_is_dropped():
    """Two looks at once could each start a run, and a dropped one could be the newest merge's."""
    doc = _workflow("main-tests.yml")
    assert doc["concurrency"] == {"group": "main-tests", "queue": "max"}
    triggers = doc[True]  # YAML reads `on` as true
    assert set(triggers) == {"push", "schedule", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main"]} and set(triggers["workflow_dispatch"]["inputs"]) == {"after"}
    (job,) = doc["jobs"].values()
    assert job["if"] == ON_MAIN
    assert job["permissions"] == {"actions": "write", "contents": "read", "statuses": "write"}
    checkout, look = job["steps"]
    assert checkout["with"]["ref"] == "main"  # main's own code, never a pull request's
    assert checkout["with"]["fetch-depth"] == main_runs.COMMITS
    assert look["run"] == 'python3 tests/main_runs.py "$AFTER"'


def test_closing_a_pull_request_stops_its_test_runs_and_no_other():
    """The stop works only while it names the groups of the two workflows: were one
    renamed alone, nothing would be cancelled and nothing would say so."""
    doc = _workflow("stop-tests-on-close.yml")
    (job,) = doc["jobs"].values()
    assert job["concurrency"]["cancel-in-progress"] is True and "concurrency" not in doc
    stopped = {
        job["concurrency"]["group"].replace("${{ matrix.workflow }}", name)
        .replace("${{ github.event.pull_request.number }}", "7") for name in job["strategy"]["matrix"]["workflow"]}
    # And no other run has a pull request's group (the test above).
    assert stopped == {_concurrency_group(name, "pull_request", 7, 200) for name in ("test.yml", "macos-changes.yml")}
    assert _workflow("macos-changes.yml")["concurrency"]["cancel-in-progress"] is True
    assert doc[True] == {"pull_request": {"types": ["closed"]}}  # YAML reads `on` as true
    # It holds no permission and runs nothing from the pull request.
    assert doc["permissions"] == {}
    assert "permissions" not in job and "if" not in job
    (step,) = job["steps"]
    assert set(step) == {"run"} and step["run"].startswith("echo ") and "${{" not in step["run"]


@pytest.mark.parametrize("lane", GATES, ids=lambda lane: lane[1])
def test_each_shard_job_runs_every_group_once(lane):
    doc = _workflow(lane[0])
    job = doc["jobs"][lane[1]]
    splits_env = SPLITS_ENV[lane]
    splits = int(doc["env"][splits_env])
    assert job["strategy"]["fail-fast"] is False and set(job["strategy"]) == {"fail-fast", "matrix"}
    assert set(job["strategy"]["matrix"]) == {"group"}
    group = job["strategy"]["matrix"]["group"]
    if lane == UBUNTU_SHARDS:  # a pull request may need fewer
        group = json.loads(re.search(r"\|\| '(.+)'\)", group)[1])
    assert group == list(range(1, splits + 1))
    assert job["env"]["TEST_GROUP"] == "${{ matrix.group }}"
    # The first step refuses a matrix that does not match the lane's shard count.
    check = job["steps"][0]["run"]
    for total, ok in ((splits, True), (splits - 1, False), (splits + 1, False)):
        proc = subprocess.run(
            ["bash", "-e", "-c", check.replace("${{ strategy.job-total }}", str(total))],
            env={"PATH": "/usr/bin:/bin", splits_env: str(splits)},
            capture_output=True,
        )
        assert (proc.returncode == 0) is ok, (total, proc.returncode)


@pytest.mark.parametrize("lane", GATES, ids=lambda lane: lane[1])
def test_each_shard_lists_its_suite_with_the_selection_it_runs(lane):
    step = _shard_step(lane)
    listing, run = _run_argvs(step["run"])
    assert listing[:2] == ["--collect-only", "--verbosity=-1"], listing
    assert run[run.index("--splits") + 1] == f"${SPLITS_ENV[lane]}", run
    assert run[run.index("--group") + 1] == "$TEST_GROUP", run
    assert run[run.index("--splitting-algorithm") + 1] == "least_duration", run
    assert "--junitxml=pytest-results.xml" in run, run
    assert "tests/ci_shards.py ids collection.txt collected.txt" in step["run"]
    assert _job(lane)["env"]["PYTHONHASHSEED"] == "0"  # one collection order in every shard
    _expression(lane)  # the listing and the run select the same tests


# Stands in for .venv/bin/python in a shard's step: records each pytest
# invocation's arguments and environment, and passes ci_shards.py to Python.
STAND_IN = '''#!{python}
import json, os, subprocess, sys

args = sys.argv[1:]
if args[:1] == ["tests/ci_shards.py"]:
    sys.exit(subprocess.call([{python!r}, {script!r}, *args[1:]]))
with open(os.environ["STAND_IN_LOG"], "a") as log:
    log.write(json.dumps({{"argv": args, "env": dict(os.environ)}}) + "\\n")
if "--collect-only" in args:
    print(os.environ["STAND_IN_LISTING"], end="")
    sys.exit(int(os.environ["STAND_IN_LISTING_RC"]))
sys.exit(int(os.environ["STAND_IN_RC"]))
'''
LISTING = "tests/test_x.py::test_a\ntests/test_x.py::test_b\n\n2 tests collected in 0.01s\n"


@pytest.mark.parametrize("lane", GATES, ids=lambda lane: lane[1])
@pytest.mark.parametrize(
    "listing,listing_rc,run_rc,step_rc",
    [
        (LISTING, 0, 0, 0),
        (LISTING, 0, 1, 1),
        (LISTING, 2, None, 2),
        (LISTING.replace("2 tests", "3 tests"), 0, None, 1),
    ],
    ids=["passes", "a-test-fails", "collection-fails", "listing-miscounted"],
)
def test_a_shard_step_lists_and_runs_its_suite_in_one_environment(
    tmp_path, lane, listing, listing_rc, run_rc, step_rc
):
    """The step as Actions runs it (bash -e), with a stand-in interpreter: the
    listing and the run see one environment, the run gets this shard's group,
    and a listing that fails or that pytest does not count runs nothing."""
    venv = tmp_path / ".venv" / "bin"
    venv.mkdir(parents=True)
    stand_in = venv / "python"
    script = str(REPO / "tests" / "ci_shards.py")
    stand_in.write_text(STAND_IN.format(python=sys.executable, script=script))
    stand_in.chmod(0o755)
    (tmp_path / ".test_durations").write_text("{}\n")
    log = tmp_path / "invocations.jsonl"
    env = {
        "PATH": os.environ["PATH"], "TMPDIR": str(tmp_path), "TEST_SPLITS": "4", "MACOS_TEST_SPLITS": "4",
        "HARNESS_SPLITS": "4", "PYTEST_SPLITS": "4", "TEST_GROUP": "2", "TEST_WORKERS": "4",
        "STAND_IN_LOG": str(log), "STAND_IN_LISTING": listing,
        "STAND_IN_LISTING_RC": str(listing_rc), "STAND_IN_RC": str(run_rc or 0),
    }
    proc = subprocess.run(
        ["bash", "-e", "-c", _shard_step(lane)["run"]],
        cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert calls, proc.stdout + proc.stderr  # the listing always runs
    # HOME, TMPDIR and the XDG dirs are one fresh scratch tree, wherever mktemp
    # made it: macOS's ignores TMPDIR and uses its own temp dir, so the step's
    # tree is removed below when it lies outside tmp_path.
    scratch = Path(calls[0]["env"]["HOME"]).parent
    listed = ran = None  # bound before any assertion, so the cleanup below never hides one that fails
    try:
        assert proc.returncode == step_rc, proc.stdout + proc.stderr
        assert (tmp_path / "pytest.rc").read_text() == f"{step_rc}\n"
        assert len(calls) == (1 if run_rc is None else 2), [c["argv"] for c in calls]
        for key, sub in (("HOME", "home"), ("TMPDIR", "tmp"), ("XDG_CONFIG_HOME", "config"),
                         ("XDG_CACHE_HOME", "cache"), ("XDG_STATE_HOME", "state"),
                         ("XDG_DATA_HOME", "data")):
            assert calls[0]["env"][key] == str(scratch / sub), (key, calls[0]["env"][key])
        assert calls[0]["env"]["PLANE_EMIT_DISABLED"] == "1"
        if run_rc is not None:
            listed, ran = calls
            assert "--collect-only" in listed["argv"] and "--collect-only" not in ran["argv"]
            assert ran["argv"][ran["argv"].index("--splits") + 1] == "4"
            assert ran["argv"][ran["argv"].index("--group") + 1] == "2"
            assert listed["env"] == ran["env"]
            assert (tmp_path / "collected.txt").read_text() == listing.split("\n\n")[0] + "\n"
    finally:
        if ran is not None and "--basetemp" in ran["argv"]:
            _remove_base(Path(ran["argv"][ran["argv"].index("--basetemp") + 1]))
        _remove_scratch(scratch, tmp_path)


def test_only_the_full_suite_lanes_run_tests_in_parallel_under_a_short_base():
    """A shard runs one test per core of its runner (pytest-xdist): four on
    Linux, three on macOS. Its worker temp dirs nest one level deeper, past the
    Unix socket path limit (104 bytes on macOS, 108 on Linux) unless --basetemp
    is short. pytest-split cannot store durations then, so the Linux gate reads
    the times that refresh .test_durations from its shards' JUnit reports. `pytest`
    runs four in a release run and one process at night, the only run of the whole suite in
    one process. Every other job is serial: the harness's canaries share one service
    manager."""
    for run, workers in ((_pytest_argvs(MACOS_SHARDS)[1], "3"), (_pytest_argvs(UBUNTU_SHARDS)[1], "4"), (_pytest_argvs(MACOS_CHANGES)[1], "3"),
                         (_pytest_argvs(DOCUMENTS)[1], "4")):
        assert run[run.index("-n") + 1] == workers, run
        assert "/tmp/pt." in run[run.index("--basetemp") + 1], run
        assert "--store-durations" not in run, run
    _, whole = _pytest_argvs(PYTEST)
    assert whole[whole.index("-n") + 1] == "4", whole
    assert "--maxschedchunk=1" in whole, whole
    assert whole[whole.index("--basetemp") + 1] == "$base", whole
    assert any('base="$(mktemp -d /tmp/pt.XXXX)"\n' in s.get("run", "") for s in _steps(PYTEST))
    alone = _pytest_argvs(ONE_PROCESS)[1]  # and by the loop below it passes no -n
    assert "--splits" not in alone and _job(ONE_PROCESS)["env"]["PYTHONHASHSEED"] == "random"
    addopts = [line for line in CONFIG.read_text().splitlines() if line.startswith("addopts")]
    assert not any(" -n" in line for line in addopts), addopts  # local runs stay serial
    parallel = {MACOS_SHARDS, UBUNTU_SHARDS, PYTEST, MACOS_CHANGES, DOCUMENTS}
    for lane in set(_jobs_running_pytest()) - parallel:
        for argv in _pytest_argvs(lane):
            assert not any(arg.startswith(("-n", "--numprocesses")) for arg in argv), (lane, argv)
    for lane, gate in ((MACOS_SHARDS, "supported-macos"), (UBUNTU_SHARDS, "supported-ubuntu")):
        runs = " ".join(s.get("run", "") for s in _workflow("test.yml")["jobs"][gate]["steps"])
        assert ("ci_shards.py durations" in runs) is (lane == UBUNTU_SHARDS), gate


@pytest.mark.parametrize("lane", GATES, ids=lambda lane: lane[1])
def test_each_gate_carries_its_check_name_and_waits_for_every_shard(lane):
    gate_id, check_name = GATES[lane]
    gate = _workflow(lane[0])["jobs"][gate_id]
    # The macOS gate takes its check name from a matrix of one value
    # (test_a_skipped_macos_gate_does_not_carry_the_gates_check_name).
    if gate_id in MACOS_LANE:
        assert gate["strategy"]["matrix"][MACOS_GATE_NAME_KEY] == [check_name]
    else:
        assert gate["name"] == check_name
    assert gate["needs"] == {UBUNTU_SHARDS: ["choose", lane[1], DOCUMENTS[1]], HARNESS: ["choose", lane[1]]}.get(lane, [lane[1]])
    # !cancelled(), so a failed or timed-out shard never skips it: a skipped job
    # reports success. GitHub marks a cancelled run's gate cancelled; under
    # always() it ran and read as a failure. The macOS gate skips with its shards
    # where the lane does not run, and only then (MACOS_LANE), under another name.
    expected = MACOS_LANE.get(gate_id, "${{ !cancelled() }}")
    if lane == PYTEST:  # release runs only, like its shards
        expected = "${{ !cancelled() && inputs.commit }}"
    assert gate["if"] == expected


@pytest.mark.parametrize("lane", GATES, ids=lambda lane: lane[1])
@pytest.mark.parametrize(
    "results,passes",
    [("success", True), ("failure", False), ("cancelled", False), ("skipped", False),
     ("", False), ("success failure", False)],
)
def test_a_gate_passes_only_when_every_shard_passed(lane, results, passes):
    first = _workflow(lane[0])["jobs"][GATES[lane][0]]["steps"][0]
    if lane == PYTEST:
        assert first["env"]["RESULTS"] == "${{ join(needs.*.result, ' ') }}"
    else:
        # The job that stands in for the shards counts only when `choose` said that it does.
        instead = "needs.choose.outputs.suite == 'false' && needs.documents.result || " if lane == UBUNTU_SHARDS else ""
        assert first["env"]["RESULTS"] == f"${{{{ {instead}needs.{lane[1]}.result }}}}"
    proc = subprocess.run(
        ["bash", "-e", "-c", first["run"]],
        env={"PATH": "/usr/bin:/bin", "RESULTS": results}, capture_output=True, text=True,
    )
    assert (proc.returncode == 0) is passes, (results, proc.stdout, proc.stderr)


@pytest.mark.parametrize("lane", GATES, ids=lambda lane: lane[1])
def test_each_gate_checks_its_own_shards_against_its_own_ceiling(lane):
    gate_id, check_name = GATES[lane]
    jobs = _workflow(lane[0])["jobs"]
    upload = next(
        s for s in jobs[lane[1]]["steps"]
        if s.get("uses", "").startswith("actions/upload-artifact")
        and "matrix.group" in s["with"]["name"]
    )
    download = next(
        s for s in jobs[gate_id]["steps"]
        if s.get("uses", "").startswith("actions/download-artifact")
    )
    assert download["with"]["pattern"] == upload["with"]["name"].replace("${{ matrix.group }}", "*")
    # The files the gate reads sit at the artifact's root only while every path
    # is in the workspace: one in the runner's temp directory would root the
    # artifact at the two directories' common parent.
    paths = upload["with"]["path"].split()
    assert {"collected.txt", "pytest-results.xml", "pytest.rc"} <= set(paths)
    assert all("/" not in path and "$" not in path for path in paths), paths
    runs = " ".join(s.get("run", "") for s in jobs[gate_id]["steps"])
    check = shlex.split(runs.replace("\\\n", " "))
    assert check[check.index("tests/ci_shards.py") + 1] == "check"
    assert check[check.index("--lane") + 1] == ("supported (ubuntu-latest, py3.10)" if lane == UBUNTU_SHARDS else check_name)
    assert check[check.index("--splits") + 1] == f"${SPLITS_ENV[lane]}"


def test_a_linux_gate_leaves_a_step_out_only_when_the_choice_says_so():
    """`choose` says 'false' or nothing at all, as on main and when it fails. Then everything runs."""
    jobs = _workflow("test.yml")["jobs"]
    for lane, part in ((UBUNTU_SHARDS, "suite"), (HARNESS, "harness")):
        steps = jobs[GATES[lane][0]]["steps"]
        said = f"needs.choose.outputs.{part} == 'false'"
        whole = [step for step in steps if step.get("if") != said]
        shards_ran = said.replace("==", "!=")
        assert {step.get("if") for step in whole} <= {None, shards_ran, *((
            # The whole suite's check and times, or a pull request's check.
            "github.event_name != 'pull_request'", f"github.event_name == 'pull_request' && {shards_ran}",
            "needs.choose.outputs.everything != 'false'") if lane == UBUNTU_SHARDS else ())}
        assert any("ci_shards.py check" in step.get("run", "") for step in whole)
        instead = [step["run"] for step in steps if step.get("if") == said and "run" in step]
        assert len(instead) == 1 and ("linux_choice.py check documents" in instead[0]) is (lane == UBUNTU_SHARDS)
    # Without a choice of its own the suite's first step always judges a result.
    assert "if" not in jobs["supported-ubuntu"]["steps"][0]


def test_every_skip_ceiling_belongs_to_a_gate():
    assert set(ci_shards.SKIP_CEILINGS) == {name for _, name in GATES.values() if name != UBUNTU_NAME} | {
        "supported (ubuntu-latest, py3.10)", linux_choice.SUITE_LANE}
    assert UBUNTU_NAME.endswith(linux_choice.SUITE_LANE.removeprefix("pull request tests"))
