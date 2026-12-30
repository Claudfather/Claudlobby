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

def test_an_ordinary_change_runs_its_own_tests_and_the_mac_only_ones():
    choice = macos_choice.choose(["claudlobby/env_writer.py", "tests/test_env_writer.py", "changelog.d/x.md"])
    assert choice["run"] and choice["changed"] == ["tests/test_env_writer.py"] and choice["harness"] == []
    tests = macos_choice.selected(choice)
    assert {*choice["changed"], *choice["named"]} <= set(tests)
    # The rest of the tests only a Mac runs: none of a file that runs whole, nor the long one.
    assert set(macos_choice.MAC_ONLY) - set(tests) == {macos_choice.SWITCH_TEST} | {
        test for test in macos_choice.MAC_ONLY if test.split("::")[0] in tests and "::" in test}
    assert not {test for test in macos_choice.MAC_ONLY if "[" in test} & set(macos_choice.selected(
        {**choice, "changed": [], "parts": sorted({test.split("[")[0] for test in macos_choice.MAC_ONLY})}))


FILES = {
    "claudlobby/config.py": "", "claudlobby/plane/time.py": "", "claudlobby/lonely.py": "", "claudlobby/named.py": "",
    "claudlobby/_runtime_scripts/lib-x.sh": "", "examples/a/fleet.yaml": "", "examples/b/fleet.yaml": "",
    "tests/conftest.py": "", "tests/prepared.py": "",
    "tests/test_config.py": "", "tests/test_config_staging.py": "", "tests/test_configure.py": "",
    "tests/test_a.py": "from claudlobby import (\n    config,\n)\nfrom claudlobby.plane import status, time\n",
    "tests/test_b.py": "import claudlobby.plane.time\nfrom tests.test_config import helper\nimport tests.conftest\n",
    "tests/test_c.py": "import time\n# the time, and what is named here\n'examples/a/fleet.yaml'\n",
    "tests/test_d.py": "SCRIPTS / 'lib-x.sh', SCRIPTS / 'read-x.py'\nfrom tests import prepared\n", "tests/test_lib_x.py": "",
    "claudlobby/_runtime_scripts/read-x.py": "", "tests/test_read_x.py": "",
    "tests/test_harness_config.py": "from claudlobby import config\n@pytest.mark.harness\ndef test_it(): pass\n",
}


@pytest.fixture
def small(tmp_path, monkeypatch):
    """A repository of a few files, tracked, for the choice alone."""
    for name, text in FILES.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    for args in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, env=constructed_env(GIT_CONFIG_GLOBAL="/dev/null"))
    rule = macos_choice._test_local()
    for module in (rule, macos_choice):
        monkeypatch.setattr(module, "REPO", tmp_path)
    monkeypatch.setattr(macos_choice, "_test_local", lambda: rule)
    return rule


E, P, U, S = macos_choice.EXACT, macos_choice.PREFIX, macos_choice.USES, macos_choice.SPARE


@pytest.mark.parametrize("path,expected", [
    ("claudlobby/config.py", {"test_config": E, "test_config_staging": P, "test_a": S}),
    ("claudlobby/plane/time.py", {"test_a": U, "test_b": U}),  # and not test_c, which has the word
    ("claudlobby/_runtime_scripts/lib-x.sh", {"test_lib_x": E, "test_d": U}),
    ("claudlobby/_runtime_scripts/read-x.py", {"test_read_x": E, "test_d": U}),
    ("claudlobby/named.py", {"test_c": U}),  # nothing uses it, so its name must do
    ("examples/a/fleet.yaml", {"test_c": U}), ("examples/b/fleet.yaml", {"test_c": U}),
    ("tests/prepared.py", {"test_d": U}), ("tests/test_config.py", {"test_b": U}),
    ("claudlobby/lonely.py", {}), ("tests/conftest.py", {}),  # nearly every test uses conftest.py
])
def test_the_test_files_of_a_changed_file(small, path, expected):
    assert macos_choice.candidates([path], small) == {path: {f"tests/{name}.py": at for name, at in expected.items()}}


def test_a_changed_file_whose_own_test_does_not_fit_gets_those_that_use_it(small, monkeypatch):
    path, minutes = "claudlobby/config.py", {"tests/test_config.py": 100, "tests/test_config_staging.py": 100, "tests/test_a.py": 1}
    monkeypatch.setattr(macos_choice, "MAC_ONLY", {})
    monkeypatch.setattr(macos_choice, "_average_test", lambda: 1)
    monkeypatch.setattr(small, "known_seconds", lambda names: {name: 60 * minutes.get(name, 1) for name in names})
    choice = macos_choice.choose([path, "claudlobby/lonely.py"])
    assert (choice["named"], choice["nothing"], choice["spared"]) == (["tests/test_a.py"], [], {})
    assert choice["dropped"] == ["tests/test_config.py", "tests/test_config_staging.py"]
    minutes["tests/test_a.py"] = 100
    choice = macos_choice.choose([path, "claudlobby/lonely.py"])
    assert (choice["named"], choice["nothing"], choice["untested"]) == ([], [path], ["claudlobby/lonely.py"])
    said = macos_choice.described(choice)
    assert f"No test runs here for these changed files, because theirs did not fit: {path}" in said
    assert "No test runs here for these changed files, because none was found: claudlobby/lonely.py" in said
    minutes.update({"tests/test_config.py": 1})  # its own fits, so the file that only uses it is counted and not named
    choice = macos_choice.choose([path])
    assert (choice["named"], choice["dropped"]) == (["tests/test_config.py"], ["tests/test_config_staging.py"])
    assert "Left to the nightly, 1 test file(s) that only use claudlobby/config.py, whose own tests run here" in macos_choice.described(choice)


def _timed(monkeypatch, minutes, step=(), changed_tests=()):
    """Times of its own: each file with its minutes on one worker. The ceiling holds 18 of them."""
    monkeypatch.setattr(macos_choice, "MAC_ONLY", {})
    monkeypatch.setattr(macos_choice, "candidates", lambda _paths, _rule: {name: {name: at} for name, at in dict(step).items()})
    monkeypatch.setattr(macos_choice, "expected_seconds", lambda names, _rule: {n: minutes[n] * 60 for n in names})
    monkeypatch.setattr(macos_choice, "changed_tests", lambda name, _base: {
        test: taken * 60 for test, taken in dict(changed_tests).items() if test.startswith(name)})


def test_the_files_go_in_by_their_step_and_then_the_shortest_first(monkeypatch):
    own, exact, prefix, uses, short = "tests/test_ci_shards.py", "tests/test_a.py", "tests/test_b.py", "tests/test_c.py", "tests/test_d.py"
    _timed(monkeypatch, {own: 5, exact: 9, prefix: 3, uses: 2, short: 1}, {exact: 0, prefix: 1, uses: 2, short: 2})
    choice = macos_choice.choose(["tests/ci_shards.py", own])
    assert (choice["changed"], choice["named"], choice["dropped"]) == ([own], [exact, prefix, short], [uses])
    assert choice["minutes"] == 6.0
    (line,) = [line for line in macos_choice.described(choice) if "test files of the other changed files that did not fit" in line]
    assert uses in line and short not in line


def test_a_changed_test_file_that_does_not_fit_runs_its_changed_tests(monkeypatch):
    own, other = "tests/test_ci_shards.py", "tests/test_a.py"
    tests = {f"{own}::test_slow": 20, f"{own}::test_a": 4, f"{own}::test_b": 5}
    _timed(monkeypatch, {own: 200, other: 9}, {other: 0}, tests)
    choice = macos_choice.choose([own])
    assert (choice["changed"], choice["cut"], choice["named"]) == ([], [own], [other])
    assert (choice["parts"], choice["parts_left"]) == ([f"{own}::test_a", f"{own}::test_b"], [f"{own}::test_slow"])
    assert macos_choice.selected(choice) == [other, f"{own}::test_a", f"{own}::test_b"]
    said = "\n".join(macos_choice.described(choice))
    assert f"which did not fit: {own}" in said and f"tests that did not fit: {own}::test_slow" in said
    assert choice["nothing"] == []
    _timed(monkeypatch, {own: 200, other: 9}, {other: 0})  # only a helper in it changed
    assert macos_choice.choose([own])["nothing"] == [own]


def test_the_changed_tests_of_a_file_are_those_whose_own_code_changed(tmp_path, monkeypatch):
    name = "tests/test_long.py"
    before = "import a\ndef helper(): return 1\ndef test_same(): helper()\ndef test_other(): pass\nclass TestIt:\n    def test_in(self): pass\n"
    now = ("import b\ndef helper(): return 2\n# a comment\ndef test_same():\n    helper()\n@pytest.mark.parametrize('n', [1, 2])\n"
           "def test_other(n): pass\nclass TestIt:\n    def test_in(self): return\nasync def test_new(): pass\n"
           "class Base:\n    def test_inherited(self): pass\n@pytest.mark.harness\ndef test_canary(): pass\n"
           "@pytest.mark.quarantine(issue=1)\ndef test_flaky(): pass\n")
    (tmp_path / "tests").mkdir(); (tmp_path / name).write_text(now)
    (tmp_path / ".test_durations").write_text(json.dumps({f"{name}::test_other[1]": 2, f"{name}::test_other[2]": 4, f"{name}::TestIt::test_in": 3}))
    monkeypatch.setattr(macos_choice, "REPO", tmp_path)
    monkeypatch.setattr(macos_choice, "_before", lambda _name, _base: before)
    assert macos_choice.changed_tests(name, "b") == {f"{name}::test_other": 6, f"{name}::TestIt::test_in": 3, f"{name}::test_new": 3}


@pytest.mark.parametrize("paths", [
    ["claudlobby/git_update.py"], ["claudlobby/commands/host.py"], ["claudlobby/_runtime_scripts/lib-common.sh"],
    ["tests/conftest.py"], ["tests/test_add_team_or_bot.py", "tests/test_host_install.py", "tests/scenarios/test_canary.py"],
    ["tests/test_macos_supervision.py"], ["tests/package_fixtures.py"],
])
def test_no_change_goes_over_the_ceiling(paths):
    choice = macos_choice.choose(paths)
    assert 0 < choice["minutes"] <= macos_choice.LIMIT_MINUTES
    # Counted anew from what pytest is given: nothing runs outside the ceiling.
    tests = macos_choice.selected(choice)
    files = macos_choice.expected_seconds({test for test in tests if "::" not in test}, macos_choice._test_local())
    for test in choice["mac_only"]:  # one of a file that runs whole is not listed by itself
        name = test.split("::")[0]
        if name in files:
            files[name] = macos_choice.MAC_ONLY[test] + (files[name] if "::" in test else 0)
    parts = {test: taken for name in choice["cut"] for test, taken in macos_choice.changed_tests(name, "HEAD^1").items()}
    alone = sum(({**parts, **macos_choice.MAC_ONLY})[test] for test in tests if "::" in test and not test.startswith("--deselect="))
    assert (sum(files.values()) + alone) / 60 / macos_choice.WORKERS <= macos_choice.LIMIT_MINUTES + 0.1


def test_the_tests_only_a_mac_can_run_count_with_their_own_times(monkeypatch):
    """One of them takes minutes, and Linux times none of them."""
    own = "tests/test_ci_shards.py"
    _timed(monkeypatch, {own: 5})
    monkeypatch.setattr(macos_choice, "MAC_ONLY", {"tests/test_long.py::test_mac": 13 * 60})
    choice = macos_choice.choose([own])
    assert (choice["changed"], choice["minutes"]) == ([own], 6.0)
    monkeypatch.setattr(macos_choice, "MAC_ONLY", {"tests/test_long.py::test_mac": 14 * 60})
    choice = macos_choice.choose([own])
    assert (choice["changed"], choice["cut"]) == ([], [own])


SWITCH = macos_choice.SWITCH_TEST


@pytest.mark.parametrize("path", [
    "claudlobby/update_services.py", "claudlobby/supervision_inventory.py", "claudlobby/composer.py",
    "claudlobby/stop_record.py", "claudlobby/config_plan.py",  # by way of another module
    "claudlobby/_runtime_scripts/supervisor.sh", "claudlobby/_runtime_scripts/lib-common.sh",
    "claudlobby/standalone/supervision_inventory.py", "claudlobby/standalone/supervisor_launchd.py",
    "claudlobby/standalone/supervisor_caller.py", macos_choice.SWITCH_SCRIPT, macos_choice.SWITCH_JOB,
    "tests/test_macos_supervision.py",
])
def test_the_long_switch_test_runs_for_what_it_uses(path):
    choice = macos_choice.choose([path, "claudlobby/env_writer.py"])
    tests = macos_choice.selected(choice)
    assert tests[0] in (SWITCH, SWITCH.split("::")[0])  # the longest starts first
    assert f"--deselect={SWITCH}" not in tests
    assert f"{SWITCH} runs, because it uses {path}" in macos_choice.described(choice)


@pytest.mark.parametrize("path", [
    "claudlobby/env_writer.py", "claudlobby/plane/owner_actions.py", "tests/macos_choice.py", *sorted(macos_choice.UNUSED),
    "tests/package_fixtures.py",  # its file runs whole for this helper, which the test itself does not use
])
def test_the_long_switch_test_is_left_out_of_other_changes(path):
    choice = macos_choice.choose([path])
    tests = macos_choice.selected(choice)
    assert SWITCH not in tests
    assert (SWITCH.split("::")[0] in tests) == (f"--deselect={SWITCH}" in tests) == (path == "tests/package_fixtures.py")
    assert f"Left to the nightly, because this change touches no file it uses: {SWITCH}" in macos_choice.described(choice)


def test_a_deleted_file_that_the_switch_test_used_still_counts(tmp_path, monkeypatch):
    """Whoever names it may have been forgotten, and then the test must show it."""
    for name, text in {macos_choice.SWITCH_SCRIPT: "from claudlobby import gone, there\n",
                       "claudlobby/there.py": "def a():\n    from .lost import b\n",
                       macos_choice.SWITCH_SHELL: '"$DIR/lost.py"\n# "$DIR/remark.py"\n'}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    monkeypatch.setattr(macos_choice, "REPO", tmp_path)
    uses = macos_choice.switch_test_uses.__wrapped__()
    assert {"claudlobby/gone.py", "claudlobby/there.py", "claudlobby/lost.py", "claudlobby/_runtime_scripts/lost.py"} <= uses
    assert "claudlobby/_runtime_scripts/remark.py" not in uses


def test_what_the_switch_script_loads_and_starts_is_known():
    """The modules as Python loads them, and each runtime script the service code starts by itself."""
    load = ("import runpy, sys; runpy.run_path(sys.argv[1], run_name='loaded')\n"
            "print(*(m.__file__ for n, m in sys.modules.items() if n.split('.')[0] == 'claudlobby'), sep='\\n')")
    done = subprocess.run([sys.executable, "-c", load, str(REPO / macos_choice.SWITCH_SCRIPT)],
                          capture_output=True, text=True, check=True)
    known = macos_choice.switch_test_uses() | macos_choice.UNUSED
    loaded = {str(Path(line).resolve().relative_to(REPO)) for line in done.stdout.split()}
    assert "claudlobby/update_services.py" in loaded and loaded <= known, loaded - known
    source = (REPO / "claudlobby/standalone/supervision_inventory.py").read_text()
    started = set(re.findall(r'(?:native / "|\$_SUPERVISOR_LIB_DIR/)([\w.-]+)', source))
    assert "supervisor.sh" in started and {f"claudlobby/_runtime_scripts/{name}" for name in started} <= known


def test_a_test_left_out_of_a_whole_file_is_not_run(tmp_path):
    """As the macOS job gives the list to pytest."""
    (tmp_path / "test_x.py").write_text("def test_a(): pass\ndef test_b(): pass\n")
    (tmp_path / "test_y.py").write_text("def test_c(): pass\n")
    (tmp_path / "suite.txt").write_text("test_x.py\n--deselect=test_x.py::test_b\ntest_y.py::test_c\n")
    done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "@suite.txt"],
                          cwd=tmp_path, env=constructed_env(HOME=str(tmp_path)), capture_output=True, text=True)
    assert "test_x.py::test_a" in done.stdout and "test_y.py::test_c" in done.stdout, done.stdout + done.stderr
    assert "test_x.py::test_b" not in done.stdout


@pytest.mark.every_push(reason="it reads every test file, so no changed file names it")
def test_the_tests_that_exist_only_where_zsh_does_are_on_the_list(tmp_path):
    """Linux has no zsh, so such a case is never listed there, not even as skipped, and nothing else would
    notice it. It is found in files that ask `which` for "zsh". A test that Linux lists and skips asks for a
    higher ceiling in tests/ci_shards.py, which names the list."""
    (tmp_path / "pretend.py").write_text(
        "import os, shutil\nreal = shutil.which\n"
        "shutil.which = lambda name, *a, **k: (os.environ['ZSH'] or None) if name == 'zsh' else real(name, *a, **k)\n")
    files = [name for name in macos_choice._git("ls-files", "tests/test_*.py").decode().splitlines()
             if re.search(r'"zsh"', text := (REPO / name).read_text(encoding="utf-8")) and "which(" in text]
    listed = []
    for zsh in ("/bin/zsh", ""):
        done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "pretend", "-p", "no:cacheprovider", *files],
                              cwd=REPO, capture_output=True, text=True,
                              env=constructed_env(HOME=str(tmp_path), PYTHONPATH=str(tmp_path), ZSH=zsh))
        assert done.returncode == 0, done.stdout + done.stderr
        listed.append({line for line in done.stdout.splitlines() if "::" in line})
    alone = listed[0] - listed[1]
    assert alone and alone <= set(macos_choice.MAC_ONLY), alone - set(macos_choice.MAC_ONLY)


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
    monkeypatch.setattr(macos_choice, "candidates", lambda _paths, _rule: {})
    monkeypatch.setattr(macos_choice, "MAC_ONLY", {})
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


def test_no_harness_test_runs_here_and_the_log_names_the_files_of_changed_ones():
    canary = "tests/scenarios/test_canary.py"
    choice = macos_choice.choose([canary])
    assert choice["harness"] == [canary] and choice["changed"] == choice["cut"] == []
    assert f"Left to the nightly, the harness tests of: {canary}" in macos_choice.described(choice)
    text = (REPO / ".github/workflows/macos-changes.yml").read_text()
    assert text.count('-m "not quarantine and not harness"') == 2 and "harness.txt" not in text
    # A file the canary names or imports is not the harness's own, nor is one with the marker in a text.
    assert macos_choice.choose(["claudlobby/canary_agent.py"])["harness"] == []
    assert not macos_choice.has_harness_tests("tests/test_ci_lanes.py")


# Two of the three failures that only a pull request's macOS run found from 2026-12-16 to 23. The third,
# #3461's in tests/test_update_job.py, was a harness test, which the nightly runs.
@pytest.mark.parametrize("name", ["tests/test_config_staging.py", "tests/test_git_update.py"], ids=["3491", "3562"])
def test_what_caught_the_last_failures_on_macos_is_still_chosen(name):
    choice = macos_choice.choose([name])
    assert name in choice["changed"] + choice["cut"]  # whole, or its changed tests once it takes too long


def test_a_deleted_test_file_is_not_run_and_a_missing_one_is_refused_by_name():
    assert "tests/test_gone.py" not in macos_choice.selected(macos_choice.choose(["tests/test_gone.py"]))
    for test in macos_choice.MAC_ONLY:
        name, _, function = test.partition("::")
        assert function.split("[")[0] in (REPO / name).read_text(), test


# --- the changed paths, on a test merge of its own -----------------------------------------------

@pytest.fixture
def merge(tmp_path, monkeypatch):
    """GitHub's test merge of a pull request into main, which has moved on. With `stale`, the pull request has
    main's newest commit, and GitHub merged it into an older one."""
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

    def make(changes, on_base=None, on_fork=None, stale=False):
        write({"src.py": "old", "documentation/old.md": "old", **(on_fork or {})}); git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        write(changes); git("commit", "-qm", "head", "--allow-empty"); head = git("rev-parse", "HEAD")
        git("checkout", "-q", "--detach", base)
        write({"other.py": "moved on", **(on_base or {})}); git("commit", "-qm", "the base moves")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        if stale:
            git("checkout", "-q", "--detach", head); git("merge", "-q", "-m", "take main in", "origin/main")
            head = git("rev-parse", "HEAD")
            git("checkout", "-q", "--detach", base)
        git("merge", "-q", "--no-ff", "-m", "test merge", head)
        return git("rev-parse", "HEAD"), head, "main"

    rule = macos_choice._test_local()
    monkeypatch.setattr(macos_choice, "_test_local", lambda: rule)
    monkeypatch.setattr(macos_choice, "REPO", repo)
    make.git = git
    return make


def test_every_changed_path_counts_and_the_bases_own_changes_do_not(merge):
    many = {f"documentation/{n:03}.md": "x" for n in range(301)}
    shas = merge({**many, "src.py": "new", "documentation/old.md": None, "moved.py": "old"}, on_base={"src.py": "new"})
    assert set(macos_choice.changed_paths(*shas)) == {*many, "src.py", "documentation/old.md", "moved.py"}


def test_a_test_merge_into_an_old_base_adds_none_of_mains_changes(merge):
    """GitHub merged #3160 into a main 24 days old, and 1,677 files counted as its change, not 17."""
    assert macos_choice.changed_paths(*merge({"src.py": "new"}, stale=True)) == ["src.py"]


@pytest.mark.parametrize("state", ["landed", "gone"])
def test_the_test_merges_own_base_counts_when_the_branch_cannot_tell(merge, state):
    shas = merge({"src.py": "new"})
    merge.git("update-ref", *(["refs/remotes/origin/main", "HEAD"] if state == "landed" else ["-d", "refs/remotes/origin/main"]))
    assert macos_choice.changed_paths(*shas) == ["src.py"]


def test_two_merge_bases_with_the_branch_leave_the_test_merges_own(merge):
    """The pull request has main's newest commit, and its own first commit has landed by itself."""
    commit, head, branch = merge({"src.py": "new"}, stale=True)
    landed = merge.git("commit-tree", f"{head}^{{tree}}", "-p", f"{head}^2", "-p", f"{head}^1", "-m", "the first lands")
    merge.git("update-ref", "refs/remotes/origin/main", landed)
    assert len(merge.git("merge-base", "--all", head, landed).split()) == 2
    assert macos_choice.changed_paths(commit, head, branch) == ["other.py", "src.py"]


def test_changes_that_cannot_be_told_are_refused(merge):
    commit, head, branch = merge({"src.py": "new"})
    for shas in (("0" * 40, head, branch), (commit, "0" * 40, branch)):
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
CHOICE = {"run": True, "mac_only": list(macos_choice.MAC_ONLY), "switch_for": [macos_choice.SWITCH_SCRIPT],
          "changed": ["tests/test_own.py"], "tests": ["tests/test_own.py"], "named": [], "parts": [], "cut": [],
          "parts_left": [], "dropped": [], "untested": [], "nothing": [], "spared": {}, "untimed": [], "minutes": 1, "harness": []}


def test_a_run_of_every_chosen_test_passes(tmp_path, merge):
    merge({"tests/test_own.py": "def test_own(): pass\n"})
    lines = macos_choice.check(CHOICE, _results(tmp_path, GREEN), "HEAD")
    assert not any("::notice::" in line for line in lines), lines  # the ceiling is the whole suite's


def test_the_gate_asks_for_the_switch_test_only_when_it_was_chosen(tmp_path, merge):
    merge({"tests/test_own.py": "def test_own(): pass\n"})
    results = _results(tmp_path, {node: "passed" for node in GREEN if node != SWITCH})
    without = [test for test in macos_choice.MAC_ONLY if test != SWITCH]
    assert macos_choice.check({**CHOICE, "mac_only": without, "switch_for": []}, results, "HEAD")
    with pytest.raises(ci_shards.ShardError, match="must run once and pass"):
        macos_choice.check(CHOICE, results, "HEAD")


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


def test_a_new_skip_in_a_file_that_did_not_fit_counts_too(tmp_path, merge):
    name = "tests/test_own.py"
    ceiling = 'SKIP_CEILINGS = {"supported (macos-latest, py3.11)": %d}\n' % (
        ci_shards.SKIP_CEILINGS["supported (macos-latest, py3.11)"])
    before = "def test_own(): pass\n"
    merge({name: before + "def test_added(): pass\n"}, on_fork={name: before, "tests/ci_shards.py": ceiling})
    choice = {**CHOICE, "changed": [], "cut": [name], "parts": [f"{name}::test_added"]}
    results = _results(tmp_path, {**GREEN, f"{name}::test_added": "skipped"})
    with pytest.raises(macos_choice.ChoiceError, match="by 1 .*test_added"):
        macos_choice.check(choice, results, "HEAD^1")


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
    choice = {**CHOICE, "named": ["tests/test_env_writer.py"], "parts": ["tests/test_long.py::test_a"]}
    done = _command("lists", CHOICE=json.dumps(choice), HOME=str(tmp_path))
    assert done.returncode == 0, done.stderr
    lines = (tmp_path / "suite.txt").read_text().splitlines()
    assert lines == macos_choice.selected(choice) and not any("test_env_writer.py::" in line for line in lines)


def test_a_choice_that_cannot_be_made_fails_its_job(tmp_path):
    output = tmp_path / "output"; output.touch()
    done = _command("choose", GITHUB_SHA="0" * 40, PR_HEAD="0" * 40, GITHUB_BASE_REF="main", GITHUB_OUTPUT=str(output), HOME=str(tmp_path))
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
    assert set(re.findall(r'out="([^"]+)"', text)) == {"macos-results/suite/part-shard-1"}
    tracked = subprocess.run(["git", "-C", str(REPO), "ls-files", "macos-results"], check=True, capture_output=True)
    assert tracked.stdout == b""
    (upload,) = [step for step in JOBS["macos"]["steps"] if "upload-artifact" in step.get("uses", "")]
    # Two paths in the workspace, so the artifact keeps the folder's name.
    assert upload["with"]["path"].split() == ["suite.txt", "macos-results"]
    (download,) = [step for step in JOBS["changed-tests"]["steps"] if "download-artifact" in step.get("uses", "")]
    assert JOBS["changed-tests"]["steps"][-1]["run"] == (
        f"python3 tests/macos_choice.py check {download['with']['path']}/macos-results")


def test_the_whole_suites_macos_shards_count_a_macs_own_times(tmp_path):
    done = _command("times", tmp_path / "times.json", HOME=str(tmp_path))
    assert done.returncode == 0, done.stderr
    times = json.loads((tmp_path / "times.json").read_text())
    recorded = json.loads((REPO / ".test_durations").read_text())
    alone = {test: taken for test, taken in macos_choice.MAC_ONLY.items() if "::" in test}
    assert times == {**recorded, **alone} and times[SWITCH] == 182  # Linux recorded its skip
    steps = yaml.safe_load((REPO / ".github/workflows/test.yml").read_text())["jobs"]["supported-macos-shard"]["steps"]
    runs = [step.get("run", "") for step in steps]
    made, = [n for n, run in enumerate(runs) if "tests/macos_choice.py times mac-durations.json" in run]
    used, = [n for n, run in enumerate(runs) if "--durations-path mac-durations.json" in run]
    assert made < used
    # A release run takes this workflow from main and the tests from its commit, which may not know `times`.
    script = tmp_path / ".venv/bin/python"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\nexit 1\n")
    script.chmod(0o755)
    (tmp_path / ".test_durations").write_text("{}\n")
    subprocess.run(["bash", "-e", "-c", runs[made]], cwd=tmp_path, env=constructed_env(), check=True)
    assert (tmp_path / "mac-durations.json").read_text() == "{}\n"


@pytest.mark.parametrize("rc,limit", [(0, False), (1, False), (124, True), (137, True)])
def test_a_run_stopped_at_its_limit_says_so(tmp_path, rc, limit):
    """The real step, with a stand-in Python and a stand-in gtimeout that ends as the real one does."""
    (step,) = [step for step in JOBS["macos"]["steps"] if step.get("name") == "Run the chosen tests"]
    assert step["env"]["STOP_AFTER"] == str(macos_choice.STOP_MINUTES) and macos_choice.STOP_MINUTES < JOBS["macos"]["timeout-minutes"]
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
