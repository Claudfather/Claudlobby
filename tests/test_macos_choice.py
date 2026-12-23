"""tests/macos_choice.py: which tests a pull request runs on macOS, and that they ran."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from xml.sax.saxutils import quoteattr

import pytest
import yaml

from tests import ci_shards, macos_choice
from tests.conftest import constructed_env

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((REPO / ".github/workflows/macos-changes.yml").read_text())
CHECK_NAME = "changed tests (macos-latest, py3.11)"
JOBS = WORKFLOW["jobs"]


# --- the choice, on this checkout's own files ----------------------------------------------------

def test_an_ordinary_change_runs_its_own_tests_and_those_that_name_it():
    choice = macos_choice.choose(["claudlobby/env_writer.py", "tests/test_env_writer.py", "changelog.d/x.md"])
    assert choice["run"] and choice["changed"] == ["tests/test_env_writer.py"] and choice["harness"] == []
    assert choice["named"] and "tests/test_env_writer.py" not in choice["named"]
    assert all(re.search(r"env_writer", (REPO / name).read_text()) for name in choice["named"])
    tests = macos_choice.selected(choice)
    assert {*choice["changed"], *choice["named"]} <= set(tests)
    # The rest of the tests only a Mac runs, and none of a file that runs whole.
    assert set(macos_choice.MAC_ONLY) - set(tests) == {
        test for test in macos_choice.MAC_ONLY if test.startswith("tests/test_env_writer.py::")}


def _timed(monkeypatch, minutes, named=()):
    """A rule and times of its own: each file with its minutes on one worker."""
    rule = macos_choice._test_local()
    monkeypatch.setattr(rule, "related_test_files", lambda _paths: list(named))
    monkeypatch.setattr(macos_choice, "_test_local", lambda: rule)
    monkeypatch.setattr(macos_choice, "expected_seconds", lambda names, _rule: {n: minutes[n] * 60 for n in names})


def test_past_the_limit_the_longest_files_that_only_name_a_changed_one_go_first(monkeypatch):
    own, a, b, c = "tests/test_ci_shards.py", "tests/test_a.py", "tests/test_b.py", "tests/test_c.py"
    _timed(monkeypatch, {own: 30, a: 5, b: 26, c: 10}, [a, b, c])  # 71 minutes, and 3 workers take 60 in 20
    choice = macos_choice.choose(["tests/ci_shards.py", own])
    assert (choice["changed"], choice["named"], choice["dropped"]) == ([own], [a, c], [b])
    assert choice["minutes"] == 15.0
    (line,) = [line for line in macos_choice.described(choice) if "Left to the nightly" in line]
    assert b in line and "1 that only name" in line
    _timed(monkeypatch, {own: 30, a: 5, b: 15, c: 10}, [a, b, c])  # 60: just fits
    choice = macos_choice.choose([own])
    assert (choice["dropped"], choice["stop_after"]) == ([], 40)


def test_a_changed_test_file_stays_however_long_it_is(monkeypatch):
    own, other = "tests/test_ci_shards.py", "tests/test_a.py"
    _timed(monkeypatch, {own: 200, other: 1}, [other])
    choice = macos_choice.choose([own])
    assert (choice["changed"], choice["named"], choice["dropped"]) == ([own], [], [other])
    assert choice["stop_after"] == macos_choice.STOP_AT_MOST  # its 67 minutes are no reason to be cut off at 40
    (harness,) = [step for step in JOBS["macos"]["steps"] if "harness.txt" in step.get("run", "")]
    assert macos_choice.STOP_AT_MOST + int(harness["env"]["STOP_AFTER"]) + 10 <= JOBS["macos"]["timeout-minutes"]


def test_a_change_to_the_updater_stays_under_the_limit(monkeypatch):
    """git_update.py is named by the slowest files of the suite."""
    paths = ["claudlobby/git_update.py"]
    assert macos_choice.choose(paths)["minutes"] <= macos_choice.LIMIT_MINUTES
    # Below what its files take today, whatever .test_durations says when it is refreshed.
    monkeypatch.setattr(macos_choice, "LIMIT_MINUTES", 10_000)
    every = macos_choice.choose(paths)
    monkeypatch.setattr(macos_choice, "LIMIT_MINUTES", every["minutes"] / 2)
    choice = macos_choice.choose(paths)
    assert choice["minutes"] <= every["minutes"] / 2 + 0.1 and choice["named"]
    assert sorted(choice["dropped"] + choice["named"]) == every["named"]
    seconds = macos_choice.expected_seconds(set(every["named"]), macos_choice._test_local())
    assert min(seconds[name] for name in choice["dropped"]) >= max(seconds[name] for name in choice["named"])


def test_a_file_never_timed_counts_as_so_many_average_tests(monkeypatch, tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / ".test_durations").write_text(json.dumps({"tests/test_old.py::test_a": 2.0, "tests/test_old.py::test_b": 4.0}))
    (tmp_path / "tests/test_old.py").write_text("def test_a(): pass\ndef test_b(): pass\n")
    (tmp_path / "tests/test_new.py").write_text("def test_c(): pass\ndef test_d(): pass\n")
    rule = macos_choice._test_local()
    for module in (rule, macos_choice):
        monkeypatch.setattr(module, "REPO", tmp_path)
    names = {"tests/test_old.py", "tests/test_new.py"}
    assert macos_choice.expected_seconds(names, rule) == {"tests/test_old.py": 6.0, "tests/test_new.py": 6.0}
    monkeypatch.setattr(macos_choice, "_test_local", lambda: rule)
    monkeypatch.setattr(rule, "related_test_files", lambda _paths: [])
    choice = macos_choice.choose(sorted(names))
    assert choice["untimed"] == ["tests/test_new.py"]
    assert macos_choice.described(choice)[-1].endswith("average tests: tests/test_new.py")


@pytest.mark.parametrize("paths", [
    ["documentation/guides/x.md", "documentation/nested/with\nnewline.md", "README.md", "CHANGELOG.md"],
    ["changelog.d/x.md"],
    ["CLAUDE.md", "AGENTS.md", "PROJECT_MISSION.md"],
])
def test_texts_alone_start_no_macos_job(paths):
    assert macos_choice.choose(paths) == {"run": False}


@pytest.mark.parametrize("path", [
    "library/skills/bootstrap/SKILL.md", "claudlobby/x.md", "claudlobby/x.py", "tests/README.md", ".github/workflows/test.yml"])
def test_a_text_beside_anything_else_still_runs(path):
    assert macos_choice.choose(["README.md", path])["run"]


def test_the_docs_paths_are_the_rollout_checks():
    rollout = yaml.safe_load((REPO / ".github/workflows/rollout-check.yml").read_text())["jobs"]["rollout-check"]
    assert list(macos_choice.DOCS) == rollout["with"]["docs-paths"].split()


def test_the_harness_runs_only_for_a_change_to_its_own_files():
    canary = "tests/scenarios/test_canary.py"
    assert macos_choice.choose([canary])["harness"] == [canary]
    # A file the canary names or imports is not the harness's own, nor is one with the marker in a text.
    assert macos_choice.choose(["claudlobby/canary_agent.py"])["harness"] == []
    assert not macos_choice.has_harness_tests("tests/test_ci_lanes.py")


# The three failures that only a pull request's macOS run found from 2026-12-16 to 23.
@pytest.mark.parametrize("paths,caught", [
    pytest.param(PATHS, test, id=number) for number, PATHS, test in (
        ("3461", ["tests/test_update_job.py"], "tests/test_update_job.py"),
        ("3491", ["tests/test_config_staging.py"], "tests/test_config_staging.py"),
        ("3562", ["tests/test_git_update.py"], "tests/test_git_update.py"),
    )
])
def test_what_caught_the_last_failures_on_macos_is_still_chosen(paths, caught):
    assert caught in macos_choice.selected(macos_choice.choose(paths))


def test_a_deleted_test_file_is_not_run_and_a_missing_one_is_refused_by_name():
    assert "tests/test_gone.py" not in macos_choice.selected(macos_choice.choose(["tests/test_gone.py"]))
    for test in macos_choice.MAC_ONLY:
        name, _, function = test.partition("::")
        assert function.split("[")[0] in (REPO / name).read_text(), test


# --- the changed paths, on a test merge of its own -----------------------------------------------

@pytest.fixture
def merge(tmp_path, monkeypatch):
    """GitHub's test merge of a pull request, and a base branch that has moved on."""
    repo = tmp_path / "checkout"; repo.mkdir()
    env = constructed_env(GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_NAME="CI", GIT_AUTHOR_EMAIL="ci@example.invalid",
                          GIT_COMMITTER_NAME="CI", GIT_COMMITTER_EMAIL="ci@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], env=env, text=True).strip()

    def write(files):
        for name, text in files.items():
            path = repo / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git("add", "-A")

    git("init", "-q")

    def make(changes, on_base=None, on_fork=None):
        write({"src.py": "old", "documentation/old.md": "old", **(on_fork or {})}); git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        write(changes); git("commit", "-qm", "head", "--allow-empty"); head = git("rev-parse", "HEAD")
        git("checkout", "-q", "--detach", base)
        write({"other.py": "moved on", **(on_base or {})}); git("commit", "-qm", "the base moves")
        git("merge", "-q", "--no-ff", "-m", "test merge", head)
        return git("rev-parse", "HEAD"), head

    rule = macos_choice._test_local()
    monkeypatch.setattr(macos_choice, "_test_local", lambda: rule)
    monkeypatch.setattr(macos_choice, "REPO", repo)
    return make


def test_every_changed_path_counts_and_the_bases_own_changes_do_not(merge):
    many = {f"documentation/{n:03}.md": "x" for n in range(301)}
    shas = merge({**many, "src.py": "new", "documentation/old.md": None, "moved.py": "old"}, on_base={"src.py": "new"})
    assert set(macos_choice.changed_paths(*shas)) == {*many, "src.py", "documentation/old.md", "moved.py"}


def test_changes_that_cannot_be_told_are_refused(merge):
    commit, head = merge({"src.py": "new"})
    for shas in (("0" * 40, head), (commit, "0" * 40)):
        with pytest.raises(macos_choice.ChoiceError, match="can't be told"):
            macos_choice.changed_paths(*shas)


def test_a_change_of_nothing_is_refused(merge):
    shas = merge({})
    with pytest.raises(macos_choice.ChoiceError, match="changes no file"):
        macos_choice.changed_paths(*shas)


# --- what ran ------------------------------------------------------------------------------------

ONLY = [test for test in macos_choice.MAC_ONLY if "::" in test]
DARWIN = "tests/test_darwin_runtime_entry.py::test_framing_accepts_one_record_without_claiming_eof"
OWN = "tests/test_own.py::test_own"


def _results(root, outcomes, rc=0, part="suite", listed=None):
    """What the macOS job uploads for one part: `outcomes` is what each test did."""
    folder = root / part / "part-shard-1"; folder.mkdir(parents=True, exist_ok=True)
    (folder / "pytest.rc").write_text(f"{rc}\n")
    (folder / "collected.txt").write_text("".join(f"{node}\n" for node in (listed or outcomes)))
    inside = {"passed": "", "failed": "<failure/>", "skipped": '<skipped type="pytest.skip" message="why"/>'}
    cases = []
    for node, outcome in outcomes.items():
        classname, name = map(quoteattr, ci_shards.junit_key(node))
        cases.append(f"<testcase classname={classname} name={name}>{inside[outcome]}</testcase>")
    (folder / "pytest-results.xml").write_text(f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>")
    return root


GREEN = dict.fromkeys([*ONLY, DARWIN, OWN], "passed")
CHOICE = {"run": True, "changed": ["tests/test_own.py"], "tests": ["tests/test_own.py"], "named": [], "dropped": [],
          "untimed": [], "minutes": 1, "stop_after": 40, "harness": []}


def test_a_run_of_every_chosen_test_passes(tmp_path, merge):
    merge({"tests/test_own.py": "def test_own(): pass\n"})
    lines = macos_choice.check(CHOICE, _results(tmp_path, GREEN), "HEAD")
    assert not any("::notice::" in line for line in lines), lines  # the ceiling is the whole suite's


@pytest.mark.parametrize("change,said", [
    ({"rc": 1}, "exited 1"),
    ({"outcomes": {**GREEN, OWN: "failed"}}, "failed"),
    ({"outcomes": {node: "passed" for node in GREEN if node != OWN}, "listed": list(GREEN)}, "ran in no shard"),
    ({"outcomes": {**GREEN, ONLY[0]: "skipped"}}, "must run once and pass"),
    ({"outcomes": {node: "passed" for node in GREEN if node != ONLY[-1]}}, "must run once and pass"),
    ({"outcomes": {**GREEN, DARWIN: "skipped"}}, "only a Mac can run did not pass"),
    ({"outcomes": {node: "passed" for node in GREEN if node != DARWIN}}, "only a Mac can run did not pass"),
], ids=["pytest-failed", "a-test-failed", "a-test-lost", "mac-test-skipped", "mac-test-missing", "mac-file-skipped", "mac-file-missing"])
def test_a_run_that_leaves_something_out_is_red(tmp_path, change, said):
    results = _results(tmp_path, change.pop("outcomes", GREEN), **change)
    with pytest.raises((macos_choice.ChoiceError, ci_shards.ShardError), match=said):
        macos_choice.check(CHOICE, results, "HEAD")


def test_a_chosen_harness_must_have_run_too(tmp_path, merge):
    merge({"tests/test_own.py": "def test_own(): pass\n"})
    choice = {**CHOICE, "harness": ["tests/scenarios/test_canary.py"]}
    results = _results(tmp_path, GREEN)
    with pytest.raises((FileNotFoundError, ci_shards.ShardError)):
        macos_choice.check(choice, results, "HEAD")
    _results(tmp_path, {"tests/scenarios/test_canary.py::test_a": "passed"}, part="harness")
    assert macos_choice.check(choice, results, "HEAD")


@pytest.mark.parametrize("raised,passes", [(0, False), (1, False), (2, True)])
def test_a_new_skip_on_macos_needs_its_ceiling_raised(tmp_path, merge, monkeypatch, raised, passes):
    """Only main counts the whole suite's skips there. A test that was in the file before is no new one."""
    lane, name = "supported (macos-latest, py3.11)", "tests/test_own.py"
    source = 'SKIP_CEILINGS = {"%s": %d}\n'
    before = "def test_own(): pass\n"
    merge({name: before + "def test_added(): pass\n", "tests/ci_shards.py": source % (lane, 209 + raised)},
          on_fork={name: before, "tests/ci_shards.py": source % (lane, 209)})
    monkeypatch.setitem(ci_shards.SKIP_CEILINGS, lane, 209 + raised)  # the checkout's own
    old = _results(tmp_path / "old", {**GREEN, OWN: "skipped"})
    assert macos_choice.check(CHOICE, old, "HEAD^1")
    new = _results(tmp_path / "new", {**GREEN, f"{name}::test_added[a]": "skipped", f"{name}::test_added[b]": "skipped"})
    if passes:
        assert macos_choice.check(CHOICE, new, "HEAD^1")
        return
    with pytest.raises(macos_choice.ChoiceError, match=r"SKIP_CEILINGS .* by 2 .*test_added\[a\]"):
        macos_choice.check(CHOICE, new, "HEAD^1")


SKIPS = '@pytest.mark.skipif(sys.platform == "darwin", reason="Linux only")\n'


@pytest.mark.parametrize("before,name,counts", [
    ("", "test_kept", False), (SKIPS, "test_renamed", False), ("@linux_only\n", "test_renamed", False),
    ("", "test_renamed", True), ("@pytest.mark.parametrize('a', [1])\n", "test_renamed", True),
], ids=["moved", "renamed", "renamed-own-mark", "an-ordinary-one-went", "a-parametrized-one-went"])
def test_only_a_moved_test_or_one_in_place_of_a_skipping_one_is_no_new_skip(tmp_path, merge, before, name, counts):
    ceiling = 'SKIP_CEILINGS = {"supported (macos-latest, py3.11)": %d}\n' % (
        ci_shards.SKIP_CEILINGS["supported (macos-latest, py3.11)"])
    merge({"tests/test_old.py": None, "tests/test_own.py": f"def {name}(): pass\n"},
          on_fork={"tests/test_old.py": f"{before}def test_kept(): pass\n", "tests/ci_shards.py": ceiling})
    choice = {**CHOICE, "tests": ["tests/test_old.py", "tests/test_own.py"]}
    results = _results(tmp_path, {**GREEN, f"tests/test_own.py::{name}": "skipped"})
    if counts:
        with pytest.raises(macos_choice.ChoiceError, match=name):
            macos_choice.check(choice, results, "HEAD^1")
    else:
        assert macos_choice.check(choice, results, "HEAD^1")


def test_a_new_file_skipped_whole_needs_the_ceiling_too(tmp_path, merge):
    ceiling = 'SKIP_CEILINGS = {"supported (macos-latest, py3.11)": %d}\n' % (
        ci_shards.SKIP_CEILINGS["supported (macos-latest, py3.11)"])
    merge({"tests/test_own.py": "def test_linux(): pass\n"}, on_fork={"tests/ci_shards.py": ceiling})
    results = _results(tmp_path, {node: "passed" for node in GREEN if node != OWN})
    report = results / "suite/part-shard-1/pytest-results.xml"
    report.write_text(report.read_text().replace("</testsuite>", '<testcase classname="" name="tests.test_own">'
                      '<skipped message="why"/></testcase></testsuite>', 1))
    with pytest.raises(macos_choice.ChoiceError, match=r"by 1 .*tests/test_own.py"):
        macos_choice.check(CHOICE, results, "HEAD^1")


def test_the_ceiling_is_read_from_the_file_as_it_is(merge):
    merge({"tests/ci_shards.py": (REPO / "tests/ci_shards.py").read_text()})
    assert macos_choice._skips_allowed("HEAD") == ci_shards.SKIP_CEILINGS["supported (macos-latest, py3.11)"]


# --- the commands and the workflow ----------------------------------------------------------------

def _command(*args, **env):
    return subprocess.run([sys.executable, str(REPO / "tests/macos_choice.py"), *map(str, args)],
                          env=constructed_env(**env), capture_output=True, text=True, cwd=env.get("HOME"))


def test_the_macos_job_gets_the_choice_as_pytest_reads_it(tmp_path):
    choice = {**CHOICE, "named": ["tests/test_env_writer.py"], "harness": ["tests/scenarios/test_canary.py"]}
    done = _command("lists", CHOICE=json.dumps(choice), HOME=str(tmp_path))
    assert done.returncode == 0, done.stderr
    lines = (tmp_path / "suite.txt").read_text().splitlines()
    assert lines == macos_choice.selected(choice) and not any("test_env_writer.py::" in line for line in lines)
    assert (tmp_path / "harness.txt").read_text() == "tests/scenarios/test_canary.py\n"


def test_a_choice_that_cannot_be_made_fails_its_job(tmp_path):
    output = tmp_path / "output"; output.touch()
    done = _command("choose", GITHUB_SHA="0" * 40, PR_HEAD="0" * 40, GITHUB_OUTPUT=str(output), HOME=str(tmp_path))
    assert done.returncode == 1 and "::error::" in done.stderr and output.read_text() == ""
    # Its output goes through a pipe, which must not hide the failure.
    (step,) = [step for step in JOBS["choose"]["steps"] if step.get("id") == "choice"]
    assert "| tee" in step["run"] and step["shell"] == "bash"


@pytest.mark.parametrize("choose,run,macos,passes", [
    ("success", "true", "success", True),
    ("success", "false", "skipped", True),   # only texts, or already green
    ("success", "true", "skipped", False),
    ("success", "true", "failure", False),
    ("success", "true", "cancelled", False),
    ("success", "", "skipped", False),
    ("failure", "", "skipped", False),
    ("failure", "false", "skipped", False),
    ("cancelled", "", "skipped", False),
])
def test_the_gate_is_green_only_for_a_run_or_a_reason(choose, run, macos, passes):
    first = JOBS["changed-tests"]["steps"][0]
    done = subprocess.run(["bash", "-e", "-c", first["run"]], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "CHOOSE": choose, "RUN": run, "MACOS": macos})
    assert (done.returncode == 0) is passes, done.stdout


WHOLE_SUITE, WHOLE_HARNESS = "supported (macos-latest, py3.11)", "harness (macos-latest, py3.11)"  # by the label


@pytest.mark.parametrize("green,starts", [
    ([CHECK_NAME], False), ([], True), ([WHOLE_SUITE, WHOLE_HARNESS], False), ([WHOLE_SUITE], True),
    ([WHOLE_HARNESS], True), ([f"{WHOLE_SUITE} shard 1"], True), (None, True),
], ids=["its-own", "none", "the-whole-suite", "no-harness", "only-the-harness", "a-part", "no-answer"])
def test_marking_ready_repeats_no_green_result(tmp_path, green, starts):
    (step,) = [step for step in JOBS["choose"]["steps"] if step.get("id") == "earlier"]
    assert step["if"] == "github.event.action == 'ready_for_review'"
    gh = tmp_path / "gh"
    known = "".join(f'*" check_name={name} "*) echo 1 ;; ' for name in green or [])
    gh.write_text("#!/bin/bash\n" + ("exit 1\n" if green is None else f'case " $* " in {known}*) echo 0 ;; esac\n'))
    gh.chmod(0o755)
    output = tmp_path / "output"; output.touch()
    subprocess.run(["bash", "-e", "-c", step["run"]], check=True, capture_output=True, env={
        "PATH": f"{tmp_path}:/usr/bin:/bin", "GH_REPO": "o/r", "PR_HEAD": "a" * 40, "GITHUB_OUTPUT": str(output)})
    assert output.read_text() == ("" if starts else "run=false\n")


def test_the_workflow_starts_one_macos_job_for_a_ready_pull_request():
    assert WORKFLOW[True] == {"pull_request": {"types": ["opened", "synchronize", "reopened", "ready_for_review"]}}
    assert [job for job, spec in JOBS.items() if spec["runs-on"].startswith("macos")] == ["macos"]
    assert "strategy" not in JOBS["macos"] and JOBS["macos"]["if"] == "needs.choose.outputs.run == 'true'"
    wanted = ("github.event.pull_request.draft != true && (github.event.action == 'ready_for_review' || "
              "!contains(github.event.pull_request.labels.*.name, 'macos-on-draft'))")
    assert JOBS["choose"]["if"] == wanted
    gate = JOBS["changed-tests"]
    assert gate["if"] == "${{ !cancelled() && needs.choose.result != 'skipped' }}" and gate["needs"] == ["choose", "macos"]
    # A skipped gate must not carry the check's name: a rule reads a skipped check as met.
    (key, names), = gate["strategy"]["matrix"].items()
    assert names == [CHECK_NAME] and gate["name"] == f"${{{{ matrix.{key} }}}}"


def test_the_results_go_into_a_folder_of_their_own():
    """The gate reads each folder as one part's results, so nothing tracked may lie in it."""
    text = (REPO / ".github/workflows/macos-changes.yml").read_text()
    assert set(re.findall(r'out="([^"]+)"', text)) == {f"macos-results/{part}/part-shard-1" for part in ("suite", "harness")}
    tracked = subprocess.run(["git", "-C", str(REPO), "ls-files", "macos-results"], check=True, capture_output=True)
    assert tracked.stdout == b""
    (upload,) = [step for step in JOBS["macos"]["steps"] if "upload-artifact" in step.get("uses", "")]
    # Two paths in the workspace, so the artifact keeps the folder's name.
    assert upload["with"]["path"].split() == ["suite.txt", "macos-results"]
    (download,) = [step for step in JOBS["changed-tests"]["steps"] if "download-artifact" in step.get("uses", "")]
    assert JOBS["changed-tests"]["steps"][-1]["run"] == (
        f"python3 tests/macos_choice.py check {download['with']['path']}/macos-results")


@pytest.mark.parametrize("name", ["Run the chosen tests", "Run the harness tests of the changed files"])
@pytest.mark.parametrize("rc,limit", [(0, False), (1, False), (124, True), (137, True)])
def test_a_run_stopped_at_its_limit_says_so(tmp_path, name, rc, limit):
    """The real step, with a stand-in Python and a stand-in gtimeout that ends as the real one does."""
    (step,) = [step for step in JOBS["macos"]["steps"] if step.get("name") == name]
    bin_ = tmp_path / ".venv/bin"; bin_.mkdir(parents=True)
    for path, body in ((bin_ / "python", "exit 0"), (tmp_path / "gtimeout", f'echo "$*" > "{tmp_path}/called"; exit {rc}')):
        path.write_text(f"#!/bin/bash\n{body}\n"); path.chmod(0o755)
    done = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, capture_output=True, text=True,
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin", "TMPDIR": str(tmp_path), "STOP_AFTER": "7"})
    assert done.returncode == rc, done.stderr
    assert ("::error::Stopped at the limit of 7 minutes. That is not a failed test." in done.stdout) is limit
    called = (tmp_path / "called").read_text()
    assert called.startswith("--signal=INT --kill-after=60 7m .venv/bin/python -m pytest ")
    for made in re.findall(r"--basetemp (/tmp/pt\.\w+)", called):
        os.rmdir(made)


def test_the_workflow_runs_the_workers_the_estimate_counts_on():
    (step,) = [step for step in JOBS["macos"]["steps"] if "-n 3 " in step.get("run", "")]
    assert f"-n {macos_choice.WORKERS} " in step["run"] and "@suite.txt" in step["run"]
