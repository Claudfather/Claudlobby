"""Which Linux tests a pull request may leave out, and that nothing is left out by mistake."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

from tests import ci_shards, linux_choice, macos_choice, test_sh_suites

REPO = Path(__file__).resolve().parents[1]
RULE = macos_choice._test_local()


# --- the harness ----------------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "tests/scenarios/test_canary.py", "tests/test_validate_harness.py", "harness/validate-bot-change.sh",
    "harness/fleet-canary/fixture/expected.json", "harness/new/deep/file.py", "claudlobby/canary_agent.py",
    "claudlobby/commands/canary.py", "claudlobby/update_services.py", "tests/conftest.py",
    ".github/workflows/test.yml"])
def test_a_change_to_what_the_harness_tests_runs_it(path):
    choice = linux_choice.choose(["claudlobby/cli.py", path])
    assert choice["harness"] == [path] and choice["suite"]
    assert path in list(linux_choice.described(choice))[-1]


@pytest.mark.parametrize("path", [
    "claudlobby/cli.py", "tests/test_ci_lanes.py", "tests/test_gone.py", "harness/README.md", "README.md",
    "library/skills/bootstrap/SKILL.md"])
def test_any_other_change_does_not_and_the_log_says_why(path):
    choice = linux_choice.choose([path])
    assert choice["harness"] == []
    assert "touches nothing it tests" in list(linux_choice.described(choice))[-1]


def _code_of(name):
    """(the code its harness tests reach, the code its other tests reach), each with the
    fixtures and helpers of the same file that they use."""
    top, starts = {}, ([], [])
    tree = ast.parse((REPO / name).read_text(encoding="utf-8"))
    whole = any(isinstance(node, ast.Assign) and "pytestmark" in map(ast.unparse, node.targets)
                and "mark.harness" in ast.unparse(node.value) for node in tree.body)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
            if node.name.lower().startswith("test"):
                harness = whole or "mark.harness" in " ".join(map(ast.unparse, node.decorator_list))
                starts[not harness].append(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [(alias.asname or alias.name).split(".")[0] for alias in node.names]
        else:
            names = [each.id for each in ast.walk(node) if isinstance(each, ast.Name) and isinstance(each.ctx, ast.Store)]
        for each in names:
            top.setdefault(each, []).append(node)

    def reached(todo):
        seen = set()
        while todo:
            if (each := todo.pop()) not in seen:
                seen.add(each)
                for node in ast.walk(ast.Module(top.get(each, []), [])):
                    used = getattr(node, "id", None) or getattr(node, "arg", None) or getattr(node, "value", None)
                    if isinstance(used, str) and used in top:
                        todo.append(used)
        return "\n".join(ast.unparse(node) for each in sorted(seen) for node in top.get(each, []))

    return tuple(map(reached, starts))


@pytest.mark.every_push(reason="it reads the whole repository, and a forgotten file would leave the harness out")
def test_a_file_that_only_the_harness_tests_name_is_on_its_list():
    """So a new fixture or script of the harness can't be forgotten. A new test file needs no
    list: its marker says that it holds harness tests. The harness's own scripts count
    for the fixtures they name: the product files they name have tests that go through a command."""
    files = RULE._git("ls-files").splitlines()
    scripts = [(REPO / name).read_text(encoding="utf-8") for name in files if re.fullmatch(r"harness/.+\.(?:sh|py)", name)]
    harness, others = [], []
    for name in filter(RULE._is_test_file, files):
        if REPO / name == Path(__file__):  # it names some of them itself
            continue
        own, rest = _code_of(name) if macos_choice.has_harness_tests(name) else ("", (REPO / name).read_text(encoding="utf-8"))
        harness.append(own)
        others.append(rest)
    words = [set(re.findall(r"[\w.-]*\w", "\n".join(code))) for code in (harness, scripts, others)]
    # A module is named by its last part, as in `tests.fixtures.pulse_clock`.
    only, by_scripts, elsewhere = ({*found, *(part for word in found for part in word.split("."))} for found in words)
    called = {name: RULE._called(name) for name in files if not RULE._is_test_file(name) and not name.endswith(".md")}
    own = {name for name, word in called.items() if word not in elsewhere | RULE.COMMON_NAMES
           and (word in only or word in by_scripts and name.startswith("tests/fixtures/"))}
    assert "tests/fixtures/pulse_clock.py" in own  # what this finds today
    missing = sorted(name for name in own if not linux_choice.of_the_harness(name))
    assert not missing, f"Only harness tests name these. Add them to HARNESS in tests/linux_choice.py: {missing}"


def test_every_entry_of_the_harness_list_names_a_file():
    files = RULE._git("ls-files").splitlines()
    assert [glob for glob in linux_choice.HARNESS if not any(linux_choice._matches(name, [glob]) for name in files)] == []


# --- a change to documents alone -------------------------------------------------------------------

@pytest.mark.parametrize("paths", [
    ["documentation/test-suite.md"], ["README.md"], ["changelog.d/x.md", "CHANGELOG.md", "documentation/gone.md"]])
def test_documents_alone_run_the_pinned_lists_and_what_reads_documents(paths):
    choice = linux_choice.choose(paths)
    assert choice["suite"] is False and choice["harness"] == []
    assert set(RULE.pinned_test_files()) <= set(choice["tests"])
    assert {"tests/test_changelog_fragments.py", "tests/test_claudron_refs.py", "tests/test_readme_library_counts.py",
            "tests/test_no_dead_claudna_refs.py", *linux_choice.MORE_READERS} <= set(choice["tests"])
    assert all((REPO / name).is_file() and " " not in name for name in choice["tests"])
    assert "tests/test_host_install.py" not in choice["tests"]  # 25 minutes, and it reads another document
    assert "touches only documents" in list(linux_choice.described(choice))[0]


def test_the_tests_of_one_document_run_when_it_changes():
    assert "tests/test_host_install.py" in linux_choice.choose(["documentation/architecture/owner-ssh-carrier.md"])["tests"]


@pytest.mark.parametrize("path", [
    "library/skills/bootstrap/SKILL.md", "library/connectors/README.md", "templates/claude.md.j2", "CLAUDE.md", "claudlobby/cli.py"])
def test_a_text_the_product_reads_is_no_document(path):
    choice = linux_choice.choose(["README.md", path])
    assert choice["suite"] and choice["harness"] == [] and choice["tests"] == []


@pytest.mark.parametrize("code,named", [
    ('open("documentation/a/b.md")', {"documentation/a/b.md"}),
    ('ROOT / "documentation" / "b.md"', {"documentation"}),
    ('f"{root}/README.md"', {"README.md"}),
    ('ROOT / "README.md"', {"README.md"}),
    ('SAID = "see documentation/a.md."', {"documentation/a.md"}),
    ('"library/connectors/README.md", "shared-documentation", "documentation-x"', set()),
    ('"""documentation/a.md"""\n# documentation/b.md', set()),
])
def test_what_code_names_as_a_document(code, named):
    assert linux_choice.documents_named(code) == named


def test_a_test_that_reads_through_a_helper_counts(tmp_path, monkeypatch):
    for name, text in {"tests/helper.py": 'PATH = "documentation/a.md"', "tests/test_by_helper.py": "from tests import helper",
                       "tests/test_other.py": 'PATH = "documentation/b.md"', "tests/test_tree.py": 'PATH = "documentation"',
                       "documentation/a.md": "", "documentation/b.md": ""}.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    monkeypatch.setattr(linux_choice, "REPO", tmp_path)
    monkeypatch.setattr(RULE, "REPO", tmp_path)
    monkeypatch.setattr(RULE, "_git", lambda *_: "\n".join(sorted(f"tests/{p.name}" for p in (tmp_path / "tests").iterdir())))
    assert linux_choice.readers(["documentation/a.md"]) == ["tests/test_by_helper.py", "tests/test_tree.py"]
    assert linux_choice.readers(["documentation/b.md"]) == ["tests/test_other.py", "tests/test_tree.py"]


# --- the slow tests of a change --------------------------------------------------------------------

def _slow_of(*paths):
    choice = linux_choice.choose(list(paths))
    return choice["everything_for"] or set(choice["slow"])


@pytest.mark.parametrize("path,some", [
    ("claudlobby/team_choices.py", {"tests/test_team_choices.py"}),  # by name
    ("tests/test_team_choices.py", {"tests/test_team_choices.py"}),
    ("claudlobby/commands/_connector_parsers.py", {"tests/test_connector_keys.py", "tests/test_cli_loading.py"}),  # by its first word, by _parsers.py
    ("tests/fixtures/front_end_contract/reads/overview.json", {"tests/test_front_end_contract.py"}),  # by its folder
    ("tests/fixtures/project_folders.gitconfig", {"tests/test_project_look.py"}),  # by its name without the ending
    ("documentation/architecture/owner-ssh-carrier.md", {"tests/test_host_install.py"}),
])
def test_the_slow_tests_of_a_changed_file_run(path, some, monkeypatch):
    monkeypatch.setattr(linux_choice, "_recorded", lambda: dict.fromkeys((f"{name}::test_a" for name in some), 9))
    assert _slow_of("bin/changelog.py", path) == some


def test_another_files_slow_tests_stay_out(monkeypatch):
    monkeypatch.setattr(linux_choice, "_recorded", lambda: {"tests/test_team_run.py::test_a": 9, "tests/test_config.py::test_a": 1})
    choice = linux_choice.choose(["bin/changelog.py", "changelog.d/x.md"])
    assert choice["slow"] == [] == choice["everything_for"] and choice["machines"] == 1


def _case(suite):
    return f"tests/test_sh_suites.py::test_hermetic_bash_suite[{suite}]"


@pytest.fixture
def slow_suites(monkeypatch):
    """Every shell suite is slow, by its case or by the test file that runs it."""
    slow = [*map(_case, test_sh_suites.RUN_HERE), *(f"tests/{name}.py::test_a" for name in test_sh_suites.WRAPPED.values())]
    monkeypatch.setattr(linux_choice, "_recorded", lambda: dict.fromkeys(slow, 9))


@pytest.mark.parametrize("path,some,others", [
    ("claudlobby/_runtime_scripts/keepalive.sh", {_case("test_supervisor_lifecycle.sh")}, {_case("test_bot_conf_get.sh"), "tests/test_boot_capture.py"}),
    ("claudlobby/_runtime_scripts/tg-post.sh", {_case("test_tg_post.sh"), "tests/test_alert_recipient.py"}, {_case("test_alert_recipient.sh")}),
    ("tests/fixtures/pane-states/predraw-empty.txt", {_case("test_pane_send_verified.sh")}, {_case("test_supervisor_lifecycle.sh")}),
    ("tests/pane_send_setup.sh", {_case("test_pane_send_box.sh"), _case("test_pane_send_verified.sh")}, {_case("test_supervisor_lifecycle.sh")}),
])
def test_the_slow_shell_suites_that_name_a_changed_file_run(slow_suites, path, some, others):
    found = _slow_of("bin/changelog.py", path)
    assert some <= found and not others & found


@pytest.mark.parametrize("suite", ["test_supervisor_lifecycle.sh", "test_idle_markers.sh"])  # a Python test names the first
def test_a_changed_shell_suite_runs_itself_and_no_other(slow_suites, suite):
    assert _slow_of("bin/changelog.py", f"tests/{suite}") == {_case(suite)}
    assert _slow_of("bin/changelog.py", "tests/test_suite_that_is_gone.sh") == ["tests/test_suite_that_is_gone.sh"]  # everything runs


def test_a_case_is_not_named_beside_its_whole_file(slow_suites):
    found = _slow_of("tests/test_sh_suites.py", "claudlobby/_runtime_scripts/keepalive.sh")
    assert "tests/test_sh_suites.py" in found and not [name for name in found if "::" in name]


def test_a_change_that_no_shell_suite_names_takes_none(slow_suites):
    assert _slow_of("bin/changelog.py", "claudlobby/team_choices.py") == set()


def test_each_shell_suite_is_found_under_the_test_that_runs_it():
    """The name of its case, or its own test file: as tests/test_sh_suites.py has them, or the choice names a test that isn't there."""
    runs = {suite: f"tests/{test_sh_suites.WRAPPED[suite]}.py" if suite in test_sh_suites.WRAPPED else _case(suite)
            for suite in test_sh_suites.SH_SUITES}
    assert {suite: linux_choice._suites_of(f"tests/{suite}") & {runs[suite]} for suite in runs} == {suite: {name} for suite, name in runs.items()}
    assert callable(test_sh_suites.test_hermetic_bash_suite) and not any(re.search(r"\s", name) for name in runs.values())


def test_a_slow_shell_suite_counts_for_the_machines(monkeypatch):
    monkeypatch.setattr(linux_choice, "_recorded", lambda: {_case("test_supervisor_lifecycle.sh"): 3600})
    choice = linux_choice.choose(["bin/changelog.py", "claudlobby/_runtime_scripts/keepalive.sh"])
    assert choice["machines"] == 2 and linux_choice.choose(["bin/changelog.py"])["machines"] == 1
    said = " ".join(linux_choice.described(choice))
    assert "the slower ones of 0 test files and 1 shell suite(s) that belong to this change" in said and _case("test_supervisor_lifecycle.sh") in said


@pytest.mark.every_push(reason="it reads every test file, and a new one that forgets the name would be left out unseen")
def test_a_test_file_that_starts_the_health_check_belongs_to_it():
    """One that starts it through harness/compose.py, or with a function of another test file, has no need of the
    script's name. Without that name the choice can't find the file, and its slow tests first run after the merge."""
    starts = re.compile(r'"--pulse"|\bimport (?:\([^)]*|[^\n(]*)\b_pulse\b')
    found = {name for name, text in linux_choice._texts("tests").items()
             if RULE._is_test_file(name) and name not in macos_choice.SAMPLES and starts.search(text)}
    assert {"tests/test_compactions.py", "tests/test_pane_unknown.py"} <= found  # what this finds today, one each way
    missing = sorted(found - linux_choice._test_files_of("claudlobby/_runtime_scripts/fleet-pulse.sh"))
    assert not missing, f"These start the health check. Say fleet-pulse.sh in the first lines of each: {missing}"


@pytest.mark.parametrize("path", [
    *linux_choice.SETUP, "tests/quarantine_policy.py",  # tests/conftest.py loads it
    "claudlobby/__init__.py", "claudlobby/commands/config_never_named.py", "library/never_named_anywhere.xyz"])
def test_a_change_to_the_test_setup_or_one_no_test_names_runs_everything(path):
    choice = linux_choice.choose(["bin/changelog.py", path])
    assert choice["everything_for"] == [path] and choice["machines"] == linux_choice.MACHINES and choice["slow"] == []
    assert f"Every Linux test runs, because these decide how tests run, or no test was found for them: {path}." in linux_choice.described(choice)


def test_the_setup_list_and_the_marker_read_files_that_exist():
    assert [path for path in linux_choice.SETUP if not (REPO / path).is_file()] == []


def test_more_to_run_takes_more_machines(monkeypatch):
    hour = {f"tests/test_config.py::test_{n}": 3 for n in range(1200)}
    monkeypatch.setattr(linux_choice, "_recorded", lambda: hour)
    assert linux_choice.choose(["bin/changelog.py"])["machines"] == 2  # 60 minutes, four at a time, nine each
    monkeypatch.setattr(linux_choice, "_recorded", lambda: {f"{node}{more}": 3 for node in hour for more in range(9)})
    assert linux_choice.choose(["bin/changelog.py"])["machines"] == linux_choice.MACHINES


SUITE = """
import pytest

def test_fast(): pass
def test_limit(): pass
def test_slow(): pass
@pytest.mark.parametrize("n", [1, 2])
def test_cases(n): pass
def test_untimed(): pass
@pytest.mark.every_push(reason="a guard")
def test_guard(): pass
@pytest.mark.quarantine(issue=1)
def test_flaky(): pass
""" + '@pytest.mark.pin("a list", steps="here")\ndef test_pinned(): pass\n'  # bin/test-local.py reads a line that begins with it


def _shard(tmp_path, *args, slow_of=""):
    env = {**os.environ, "SLOW_TESTS_OF": slow_of, "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1"}
    code = ("import json, sys; from pathlib import Path; from tests import linux_choice; import pytest;"
            "linux_choice.REPO = Path.cwd(); sys.exit(pytest.main(sys.argv[1:], plugins=[linux_choice]))")
    return subprocess.run([sys.executable, "-c", code, "-c", str(REPO / "pyproject.toml"), "--rootdir", str(tmp_path), "-p",
                           "no:cacheprovider", "-m", "not quarantine", *args, "suite"], cwd=tmp_path, env=env, capture_output=True, text=True)


@pytest.fixture
def suite(tmp_path):
    (tmp_path / "suite").mkdir()
    for name in ("test_x.py", "test_y.py"):
        (tmp_path / "suite" / name).write_text(SUITE)
    times = {"test_fast": 0.1, "test_limit": 3, "test_slow": 3.1, "test_cases[1]": 9, "test_cases[2]": 1, "test_guard": 60, "test_pinned": 60, "test_flaky": 60}
    (tmp_path / ".test_durations").write_text(json.dumps(
        {f"suite/{name}::{test}": taken for name in ("test_x.py", "test_y.py") for test, taken in times.items()}))
    return tmp_path


def test_a_shard_leaves_out_the_slow_tests_of_other_files_by_their_exact_ids(suite):
    listed = _shard(suite, "--collect-only", "--verbosity=-1", slow_of="suite/test_y.py")
    assert listed.returncode == 0, listed.stdout + listed.stderr
    ids = ci_shards.collected_ids(listed.stdout)
    x = ["test_fast", "test_limit", "test_cases[2]", "test_untimed", "test_guard", "test_pinned"]
    assert [node.split("::")[1] for node in ids if "test_x" in node] == x
    assert len([node for node in ids if "test_y" in node]) == 8  # its slow ones too
    assert (suite / "left-out.txt").read_text().splitlines() == ["suite/test_x.py::test_slow", "suite/test_x.py::test_cases[1]"]


def test_a_shard_keeps_a_single_slow_case_that_the_change_names(suite):
    listed = _shard(suite, "--collect-only", "--verbosity=-1", slow_of="suite/test_y.py suite/test_x.py::test_cases[1]")
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert "suite/test_x.py::test_cases[1]" in ci_shards.collected_ids(listed.stdout)
    assert (suite / "left-out.txt").read_text().splitlines() == ["suite/test_x.py::test_slow"]


def test_the_shards_of_a_change_share_exactly_what_they_listed(suite):
    """pytest-split shares out after the slow tests are gone, so the shards still add up."""
    ran = []
    for group in "12":
        done = _shard(suite, "-v", "--splits", "2", "--group", group, "--splitting-algorithm", "least_duration", "--durations-path",
                      str(suite / ".test_durations"))
        assert done.returncode == 0, done.stdout + done.stderr
        ran += re.findall(r"^(suite/\S+) PASSED", done.stdout, re.M)
    listed = ci_shards.collected_ids(_shard(suite, "--collect-only", "--verbosity=-1").stdout)
    assert sorted(ran) == sorted(listed) and len(listed) == 12


def _uploaded(tmp_path, times, left_out=None):
    shard = tmp_path / "pytest-ubuntu-latest-py3.10-shard-1"; shard.mkdir()
    (shard / "collected.txt").write_text("".join(f"{node}\n" for node in times))
    (shard / "pytest.rc").write_text("0")
    if left_out is not None:
        (shard / "left-out.txt").write_text("".join(f"{node}\n" for node in left_out))
    cases = "".join(f'<testcase classname="{c}" name="{n}" time="{taken}"/>'
                    for (c, n), taken in zip(map(ci_shards.junit_key, times), times.values()))
    (shard / "pytest-results.xml").write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>")


def test_the_gate_says_what_was_left_out_and_which_new_tests_are_slow(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(linux_choice, "_recorded", lambda: {"tests/test_x.py::test_known": 1})
    monkeypatch.setenv("EVERYTHING", "false")
    _uploaded(tmp_path, {"tests/test_x.py::test_known": 9, "tests/test_x.py::test_new": 12.4, "tests/test_x.py::test_small": 1}, ["a", "b"])
    assert linux_choice.main(["shards", str(tmp_path), "1"]) == 0
    said = capsys.readouterr().out
    assert "2 slow tests not run" in said and "Main runs them within about an hour" in said
    assert "::notice::1 test(s) without a recorded time took more than 3 seconds" in said and "tests/test_x.py::test_new (12 s)" in said
    assert "supported (" not in said


def test_the_gate_of_a_change_that_ran_everything_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(linux_choice, "_recorded", lambda: {})
    _uploaded(tmp_path, {"tests/test_x.py::test_a": 1})
    monkeypatch.setenv("EVERYTHING", "")  # `choose` failed
    assert linux_choice.main(["shards", str(tmp_path), "1"]) == 0
    assert "No test was left out for being slow." in capsys.readouterr().out
    assert linux_choice.main(["shards", str(tmp_path), "2"]) == 1  # a shard is missing
    monkeypatch.setenv("EVERYTHING", "false")
    assert linux_choice.main(["shards", str(tmp_path), "1"]) == 1  # and here the list of what was left out


# --- the commands -----------------------------------------------------------------------------------

def _choose_outputs():
    return yaml.safe_load((REPO / ".github/workflows/test.yml").read_text())["jobs"]["choose"]["outputs"]


@pytest.mark.parametrize("paths,suite,harness", [
    (["README.md"], "false", "false"), (["claudlobby/cli.py"], "true", "false"), (["harness/compose.py"], "true", "true")])
def test_the_choice_is_written_as_the_workflow_reads_it(monkeypatch, tmp_path, paths, suite, harness):
    monkeypatch.setattr(macos_choice, "changed_paths", lambda *shas: paths if shas == ("m", "h", "b") else None)
    for name, value in {"GITHUB_SHA": "m", "PR_HEAD": "h", "GITHUB_BASE_REF": "b", "GITHUB_OUTPUT": str(tmp_path / "output")}.items():
        monkeypatch.setenv(name, value)
    assert linux_choice.main(["choose"]) == 0
    said = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    assert set(said) == set(_choose_outputs())
    assert said["everything"] == "false" and json.loads(said["groups"]) == list(range(1, int(said["machines"]) + 1))
    assert (said["suite"], said["harness"], bool(said["tests"])) == (suite, harness, suite == "false")


def test_a_change_that_cannot_be_told_is_red_and_leaves_nothing_out(monkeypatch, tmp_path, capsys):
    def untold(*_):
        raise macos_choice.ChoiceError("The changed files can't be told")

    monkeypatch.setattr(macos_choice, "changed_paths", untold)
    for name in ("GITHUB_SHA", "PR_HEAD", "GITHUB_BASE_REF"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    assert linux_choice.main(["choose"]) == 1
    assert not (tmp_path / "output").exists() and "::error::The changed files can't be told" in capsys.readouterr().err


@pytest.mark.parametrize("rc,ran,code", [("0", 2, 0), ("1", 2, 1), ("0", 1, 1)])
def test_the_gate_is_red_when_a_chosen_test_failed_or_did_not_run(tmp_path, rc, ran, code):
    shard = tmp_path / "pytest-documents-shard-1"; shard.mkdir()
    nodes = ["tests/test_x.py::test_a", "tests/test_x.py::test_b"]
    (shard / "collected.txt").write_text("\n".join(nodes) + "\n")
    (shard / "pytest.rc").write_text(rc)
    cases = "".join(f'<testcase classname="{c}" name="{n}" time="0.1"/>' for c, n in map(ci_shards.junit_key, nodes[:ran]))
    (shard / "pytest-results.xml").write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>")
    assert linux_choice.main(["check", str(tmp_path)]) == code
