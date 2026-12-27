"""Choose the Linux tests a pull request runs, and say what it left to main's next run.

A push runs every test that takes at most SLOW_SECONDS by .test_durations, and every one without
a recorded time. A slower test runs when

- its file is one the change touches, or a test file of a changed file: by name, or because it
  uses that file (tests/macos_choice.py: candidates), or
- it runs a shell suite, tests/test_*.sh, that the change touches or whose text names a changed file, or
- it is marked `every_push`, with the reason (tests/quarantine_policy.py), or `pin`: a pinned list
  holds what many changes must refresh.

Everything runs for a change to the test setup itself (SETUP), and for a changed file for which no
test is found. Two parts have a rule of their own:

- the harness runs only for a change to what it tests: a test file with harness tests, or
  a file of HARNESS below;
- a change to documents alone (DOCS) runs the pinned lists and the tests that read what it
  changes, in one job, and nothing else. A text in the library, the skills or the
  templates is no document, because the product reads it.

Main's Linux runs and release runs always hold everything.

    python3 tests/linux_choice.py choose            the job `choose` of test.yml
    python3 tests/linux_choice.py shards RESULTS N  the gate of the N shards, with `choose`'s answer in EVERYTHING
    python3 tests/linux_choice.py check RESULTS     the gate of a change to documents
    pytest -p tests.linux_choice                    leaves out the slow tests but those of SLOW_TESTS_OF, files and single tests

Standard library only: the three commands run with the runner's own python3.
"""

from __future__ import annotations

import ast
from fnmatch import fnmatchcase
import functools
import json
import math
import os
from pathlib import Path
import re
import sys

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from tests import ci_shards, macos_choice  # noqa: E402

DOCS = macos_choice.DOCS
# What the harness tests, besides the test files that hold its tests: those are found by
# their marker. A file that no other test names must be here (tests/test_linux_choice.py).
HARNESS = (
    "harness/**",
    "claudlobby/canary*.py",
    "claudlobby/commands/canary.py",
    "claudlobby/_runtime_scripts/heavy-slot-managed.py",
    "claudlobby/update_services.py",  # a harness test starts real timers through it
    "tests/conftest.py",  # its fixtures run around every harness test
    "tests/fixtures/channel-mcp-log/*",
    "tests/fixtures/input-box-stub.py",
    "tests/fixtures/menu-pane-stub.py",
    "tests/fixtures/pulse_channel.py",
    "tests/fixtures/pulse_clock.py",
    "tests/package_fixtures.py",
    "tests/test_pane_send_verified.sh",
    ".github/workflows/test.yml",  # its harness job
)
# A document as code names it: from the top of the repository, and not a folder's own README.
DOCUMENT = re.compile(r"(?<![\w./-])(?:(?:documentation|changelog\.d)(?:/[\w./-]*)?|README\.md|CHANGELOG\.md)(?![\w/-])")
# They read documents whose names stand elsewhere: in claudlobby/switches.py, and in tests/test_script_consumers.sh.
MORE_READERS = ("tests/test_switches.py", "tests/test_sh_suites.py")
SHELL_SUITES = "tests/test_sh_suites.py"  # it runs them, each as a case of its own
LANE = "Linux tests of these documents"
SUITE_LANE = "pull request tests (ubuntu-latest, py3.10)"

SLOW_SECONDS = 3  # The one limit. By .test_durations: about 1,000 of 23,000 tests, with three quarters of the time.
# What decides how tests run, or which: a change to one of these runs everything. So does one to a
# file that tests/conftest.py loads (_test_files_of).
SETUP = (
    ".github/workflows/test.yml", ".test_durations", "pyproject.toml", "setup.py", "requirements-runtime.lock",
    "bin/test-local.py", "tests/ci_shards.py", "tests/conftest.py", "tests/linux_choice.py", "tests/macos_choice.py",
    "tests/prepare_resources.py")
# What agents that work on this repository read. No program does.
INSTRUCTIONS = ("CLAUDE.md", "AGENTS.md", "*/CLAUDE.md", "*/AGENTS.md")
# One machine for each so many minutes of tests, four at a time as test.yml runs them, up to MACHINES.
# Another costs its two minutes of preparation again.
MACHINE_MINUTES, WORKERS, MACHINES = 9, 4, 6
LEFT_OUT = Path("left-out.txt")  # what a shard's listing left out, beside its collected.txt


def _matches(path, globs):
    return any(fnmatchcase(path, glob) for glob in globs)


def of_the_harness(path):
    """Whether the harness runs for a change to this path."""
    if _matches(path, HARNESS):
        return not path.endswith(".md")
    named = macos_choice._test_local()._is_test_file(path) and (REPO / path).is_file()
    return named and macos_choice.has_harness_tests(path)


def documents_named(source):
    """The documents and their folders that a file's code names. Comments and docstrings read nothing."""
    tree = ast.parse(source)
    texts = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return {found.rstrip("/.") for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in texts
            for found in DOCUMENT.findall(node.value.lstrip("/"))}  # as in f"{REPO}/README.md"


def _reads(named, paths):
    """Whether code that names these reads one of the changed documents. One that names a document
    of the repository reads that one. One that names a folder, or a README, may read anything."""
    return any(name in paths or not name.startswith(("documentation/", "changelog.d/")) or (REPO / name).is_dir()
               for name in named)


def readers(paths):
    """The test files that read these documents, by themselves or through a helper in tests/."""
    rule = macos_choice._test_local()
    found, helpers = set(), []
    for name in rule._git("ls-files", "tests").splitlines():
        if not name.endswith(".py") or not (REPO / name).is_file():
            continue
        if _reads(documents_named((REPO / name).read_text(encoding="utf-8")), paths):
            (found.add if rule._is_test_file(name) else helpers.append)(name)
    return sorted(found | set(rule.related_test_files(helpers)))


def _test_files_of(path):
    """The test files of a changed file and the tests of its shell suites, or None when they can't be told. Where macos_choice finds none, a
    module has those of the modules that import it, a command's parsers also those named after its first word, and a fixture or a text those that say its name
    without its ending. A helper of the tests also has those of the helpers that use it."""
    rule = macos_choice._test_local()
    found, seen, todo = set(), set(), [path]
    while todo:
        each = todo.pop()
        if each in seen:
            continue
        seen.add(each)
        if _matches(each, SETUP):
            return None
        mine = set(macos_choice.candidates([each], rule).get(each, ())) - {*macos_choice.SAMPLES}
        if rule._is_test_file(each):
            found |= mine | ({each} if (REPO / each).is_file() else set())
            continue
        if _matches(each, INSTRUCTIONS):
            mine = set(_saying("AGENTS.md", "tests"))  # a bot has a CLAUDE.md of its own, which many tests name
        elif each.startswith(".github/workflows/"):
            mine.add("tests/test_ci_lanes.py")  # it reads every workflow
        elif each.startswith("claudlobby/") and each.endswith(".py"):
            if not mine:
                todo += _importers(each)
                # `_task_write_parsers` says what the task commands take: test_task_*.py run them.
                if each.endswith("_parsers.py"):
                    first = macos_choice._word(each).split("_")[0]
                    mine = set(macos_choice.own_test_files(first, filter(rule._is_test_file, _texts("tests"))))
        elif each.startswith("tests/") or not mine:
            users = _saying(rule._called(each), "tests") or _saying(_called_without_ending(each), "tests")
            mine |= set(filter(rule._is_test_file, users))
            todo += [name for name in users if not rule._is_test_file(name)]
        found |= mine
    found |= _suites_of(path)
    told = found or rule._is_test_file(path) or of_the_harness(path)  # only harness tests use some files
    return found if told else None


@functools.cache
def _shell_suites():
    """The text of each shell suite, and what runs it: its case in SHELL_SUITES, or the test file that WRAPPED names there."""
    code = ast.parse((REPO / SHELL_SUITES).read_text(encoding="utf-8")).body
    wrapped = next(ast.literal_eval(node.value) for node in code if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "WRAPPED")
    names = [name for name in macos_choice._test_local()._git("ls-files", "tests/test_*.sh").splitlines() if (REPO / name).is_file()]
    return {name: ((REPO / name).read_text(encoding="utf-8"), f"tests/{wrapped[Path(name).name]}.py" if Path(name).name in wrapped
                   else f"{SHELL_SUITES}::test_hermetic_bash_suite[{Path(name).name}]") for name in names}


def _suites_of(path):
    """What runs the shell suites of a changed file: the file itself when it is one, and each whose text names it. A script
    that a suite reaches only through another script is not seen: main has that run."""
    if macos_choice._test_local()._called(path) in macos_choice._test_local().COMMON_NAMES:
        return set()
    uses = macos_choice._uses(path)
    return {runs for name, (text, runs) in _shell_suites().items() if name == path or uses.search(text)}


def _called_without_ending(path):
    """`no-push-main` for library/guardrails/no-push-main.md. A sample below tests/fixtures/ is read by its folder there."""
    parts = Path(path).parts
    return parts[2] if parts[:2] == ("tests", "fixtures") and len(parts) > 3 else Path(path).stem


@functools.cache
def _texts(folder):
    names = macos_choice._test_local()._git("ls-files", folder).splitlines()
    return {name: (REPO / name).read_text(encoding="utf-8") for name in names if name.endswith(".py") and (REPO / name).is_file()}


def _saying(name, folder):
    """The Python files of this folder that hold this name, or none for a name that says nothing."""
    if name in macos_choice._test_local().COMMON_NAMES - {"AGENTS.md"}:
        return []
    word = re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])")
    return [each for each, text in _texts(folder).items() if each not in macos_choice.SAMPLES and word.search(text)]


def _importers(path):
    """The modules of the package that import this one, from anywhere in it."""
    name = re.escape(Path(path).stem)
    imports = re.compile(rf"from [\w.]*\b{name} import\b|from [\w.]+ import (?:\([^)]*|[^\n(]*)\b{name}\b|import [\w.]+\.{name}\b")
    return [each for each, text in _texts("claudlobby").items() if each != path and imports.search(text)]


def _recorded():
    return json.loads((REPO / ".test_durations").read_text(encoding="utf-8"))


def _among(test, chosen):
    """Whether a test's file is one of these, or the test itself."""
    return test in chosen or test.split("::")[0] in chosen


def choose(paths):
    """What a change to these paths runs. `suite` is false when `tests`, some whole files, stand in for it.
    Else `slow` holds the files whose slow tests run too, and single slow tests, unless `everything_for` names a reason to run
    everything, on so many `machines`. `harness` names why the harness runs."""
    harness = sorted(filter(of_the_harness, paths))
    documents = [path for path in paths if _matches(path, DOCS)]
    if len(documents) == len(paths):
        tests = {*macos_choice._test_local().pinned_test_files(), *readers(paths), *MORE_READERS}
        return {"suite": False, "harness": harness, "tests": sorted(tests), "everything_for": [], "slow": [], "machines": 1}
    found = {path: _test_files_of(path) for path in paths if path not in documents}
    everything_for = sorted(path for path, files in found.items() if files is None)
    # A note of the change log has fast tests only.
    documents = [path for path in documents if not path.startswith("changelog.d/")]
    slow = {*(readers(documents) if documents else ()), *(name for files in found.values() for name in files or ())}
    recorded = _recorded()
    long = {test for test, taken in recorded.items() if taken > SLOW_SECONDS}
    slow &= long | {test.split("::")[0] for test in long}
    slow -= {test for test in slow if "::" in test and test.split("::")[0] in slow}  # its whole file runs
    seconds = sum(taken for test, taken in recorded.items() if test not in long or _among(test, slow))
    machines = MACHINES if everything_for else min(MACHINES, math.ceil(seconds / 60 / WORKERS / MACHINE_MINUTES) or 1)
    return {"suite": True, "harness": harness, "tests": [], "everything_for": everything_for,
            "slow": [] if everything_for else sorted(slow), "machines": machines}


def described(choice):
    if not choice["suite"]:
        yield (f"This change touches only documents, so {len(choice['tests'])} test files stand in for the suite: the pinned "
               "lists and those that read documents.")
    elif choice["everything_for"]:
        yield ("Every Linux test runs, because these decide how tests run, or no test was found for them: "
               + ", ".join(choice["everything_for"]) + ".")
    else:
        cases = sum("::" in name for name in choice["slow"])
        yield (f"The tests of at most {SLOW_SECONDS} seconds run, those without a recorded time, and the slower ones of "
               f"{len(choice['slow']) - cases} test files and {cases} shell suite(s) that belong to this change, on {choice['machines']} machine(s). "
               "The check's log says how many were left out.")
        yield "Their slower tests run: " + (", ".join(choice["slow"]) or "none") + "."
    yield ("The harness runs, for " + ", ".join(choice["harness"]) + "." if choice["harness"] else
           "The harness does not run: this change touches nothing it tests (HARNESS in tests/linux_choice.py). "
           "Main's next Linux run has it.")


def pytest_collection_modifyitems(config, items):
    """In a pull request's shards: leave out each slow test, unless it or its file is one of SLOW_TESTS_OF or it
    must run on every push. By its exact id, so that a test whose id has changed runs."""
    recorded, chosen = _recorded(), set(os.environ["SLOW_TESTS_OF"].split())
    left_out, kept = [], []
    for item in items:
        slow = recorded.get(item.nodeid, 0) > SLOW_SECONDS and not _among(item.nodeid, chosen)
        always = item.get_closest_marker("every_push") or item.get_closest_marker("pin")
        (left_out if slow and not always else kept).append(item)
    items[:] = kept
    config.hook.pytest_deselected(items=left_out)
    if config.option.collectonly:
        said = [item.nodeid for item in left_out if not item.get_closest_marker("quarantine")]
        LEFT_OUT.write_text("".join(f"{node}\n" for node in said), encoding="utf-8")


def check_shards(results, machines, everything):
    """What a pull request's shards ran and what they left out, as lines for the log."""
    lines = ci_shards.check(results, SUITE_LANE, machines, [])
    listing = next(results.iterdir()) / LEFT_OUT  # the same in each: they collected the same tests
    if not everything and not listing.exists():
        raise ci_shards.ShardError("The shards were to leave slow tests out, and don't say which they left out")
    left = 0 if everything else len(listing.read_text(encoding="utf-8").splitlines())
    lines.append(f"{left} slow tests not run (over {SLOW_SECONDS} seconds, and none belongs to this change). Main runs them "
                 "within about an hour of the merge." if left else "No test was left out for being slow.")
    recorded = _recorded()
    slow = {test: taken for test, taken in ci_shards.measured_times(results).items()
            if taken > SLOW_SECONDS and test not in recorded}
    if slow:
        lines.append(f"::notice::{len(slow)} test(s) without a recorded time took more than {SLOW_SECONDS} seconds. They run on every "
                     "push until .test_durations has their time (documentation/test-suite.md): "
                     + ", ".join(f"{test} ({taken:.0f} s)" for test, taken in sorted(slow.items(), key=lambda t: -t[1])))
    return lines


def main(argv):
    try:
        if argv == ["choose"]:
            event = (os.environ[name] for name in ("GITHUB_SHA", "PR_HEAD", "GITHUB_BASE_REF"))
            choice = choose(macos_choice.changed_paths(*event))
            print("\n".join(described(choice)))
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write(f"suite={json.dumps(choice['suite'])}\nharness={json.dumps(bool(choice['harness']))}\n"
                             f"tests={' '.join(choice['tests'])}\neverything={json.dumps(bool(choice['everything_for']))}\n"
                             f"slow={' '.join(choice['slow'])}\nmachines={choice['machines']}\n"
                             f"groups={json.dumps(list(range(1, choice['machines'] + 1)))}\n")
        elif len(argv) == 3 and argv[0] == "shards":
            print("\n".join(check_shards(Path(argv[1]), int(argv[2]), os.environ["EVERYTHING"] != "false")))
        elif len(argv) == 2 and argv[0] == "check":
            print("\n".join(ci_shards.check(Path(argv[1]), LANE, 1, [], whole=False)))
        else:
            sys.exit(__doc__)
    except (macos_choice.ChoiceError, ci_shards.ShardError) as error:
        print(error, file=sys.stderr)
        print(f"::error::{str(error).splitlines()[0]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
