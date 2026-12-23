"""Which Linux tests a pull request may leave out, and that nothing is left out by mistake."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import re

import pytest

from tests import ci_shards, linux_choice, macos_choice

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
    assert path in list(linux_choice.described(choice))[1]


@pytest.mark.parametrize("path", [
    "claudlobby/cli.py", "tests/test_ci_lanes.py", "tests/test_gone.py", "harness/README.md", "README.md",
    "library/skills/bootstrap/SKILL.md"])
def test_any_other_change_does_not_and_the_log_says_why(path):
    choice = linux_choice.choose([path])
    assert choice["harness"] == []
    assert "touches nothing it tests" in list(linux_choice.described(choice))[1]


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
    "library/skills/bootstrap/SKILL.md", "library/mcp/README.md", "templates/claude.md.j2", "CLAUDE.md", "claudlobby/cli.py"])
def test_a_text_the_product_reads_gets_everything(path):
    assert linux_choice.choose(["README.md", path]) == {"suite": True, "harness": [], "tests": []}


@pytest.mark.parametrize("code,named", [
    ('open("documentation/a/b.md")', {"documentation/a/b.md"}),
    ('ROOT / "documentation" / "b.md"', {"documentation"}),
    ('f"{root}/README.md"', {"README.md"}),
    ('ROOT / "README.md"', {"README.md"}),
    ('SAID = "see documentation/a.md."', {"documentation/a.md"}),
    ('"library/mcp/README.md", "shared-documentation", "documentation-x"', set()),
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


# --- the commands -----------------------------------------------------------------------------------

@pytest.mark.parametrize("paths,suite,harness", [
    (["README.md"], "false", "false"), (["claudlobby/cli.py"], "true", "false"), (["harness/compose.py"], "true", "true")])
def test_the_choice_is_written_as_the_workflow_reads_it(monkeypatch, tmp_path, paths, suite, harness):
    monkeypatch.setattr(macos_choice, "changed_paths", lambda merge, head: paths if (merge, head) == ("m", "h") else None)
    for name, value in {"GITHUB_SHA": "m", "PR_HEAD": "h", "GITHUB_OUTPUT": str(tmp_path / "output")}.items():
        monkeypatch.setenv(name, value)
    assert linux_choice.main(["choose"]) == 0
    said = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    assert (said["suite"], said["harness"], bool(said["tests"])) == (suite, harness, suite == "false")


def test_a_change_that_cannot_be_told_is_red_and_leaves_nothing_out(monkeypatch, tmp_path, capsys):
    def untold(*_):
        raise macos_choice.ChoiceError("The changed files can't be told")

    monkeypatch.setattr(macos_choice, "changed_paths", untold)
    for name in ("GITHUB_SHA", "PR_HEAD"):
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
