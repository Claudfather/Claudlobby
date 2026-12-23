"""Choose the tests a pull request runs on macOS, and check that they ran.

GitHub runs at most five macOS jobs at once for this account, and the whole suite
takes three of them for an hour. So a pull request gets one short macOS job
(.github/workflows/macos-changes.yml), and the nightly and release runs do the rest. In this
order, until LIMIT_MINUTES are full:

1. MAC_ONLY, the tests no Linux job can run,
2. the test files the pull request changes; of one that does not fit, its changed tests,
3. the test files that belong to a changed file by name: test_config.py, then test_config_*.py,
4. for a changed file without a test file of exactly its name, and for a shell script, the test
   files that use it: they import it or give its file name. Failing that, those with its name anywhere.

Within each step the shortest go first, and one that does not fit is passed over. The log names what is left to the nightly. No harness test
runs here: none has a recorded time, and the canary's take 50 minutes.

    python3 tests/macos_choice.py choose          the job `choose`: what to run
    python3 tests/macos_choice.py lists           the macOS job: the choice as pytest reads it
    python3 tests/macos_choice.py check RESULTS   the gate: every chosen test ran

Standard library only: all three run with the runner's own python3.
"""

from __future__ import annotations

import ast
from collections import Counter
from fnmatch import fnmatchcase
import functools
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from tests import ci_shards  # noqa: E402

LIMIT_MINUTES = 6  # by the recorded times, which are Linux's: up to 10 on a Mac (2026-12-23)
STOP_MINUTES = 15  # macos-changes.yml stops the tests then: some took longer than their recorded times
EXACT, PREFIX, USES = range(3)  # why a test file runs for a changed file, in the order they go in
LANE = "supported (macos-latest, py3.11)"  # the whole macOS suite's gate, and its skip ceiling
WORKERS = 3  # one per core of GitHub's macOS runner, as macos-changes.yml starts them
# A change to these alone starts no macOS job, nor does one to a text at the top of the
# repository. The first four are rollout-check.yml's docs-paths (tests/test_macos_choice.py).
DOCS = ("documentation/**", "README.md", "CHANGELOG.md", "changelog.d/**")
# The tests that no Linux job runs: a new one goes here too.
MAC_ONLY = (
    "tests/test_darwin_runtime_entry.py",
    "tests/test_env_writer.py::test_a_saved_key_reaches_a_bot_through_every_level[zsh]",
    "tests/test_env_writer.py::test_only_the_keys_own_rows_change[zsh]",
    "tests/test_heavy_slot_render.py::test_refused_where_there_is_no_systemd",
    "tests/test_macos_supervision.py::test_launchctl_is_reachable",
    "tests/test_macos_supervision.py::test_native_launchd_scratch_lifecycle[assertion-failure]",
    "tests/test_macos_supervision.py::test_native_launchd_scratch_lifecycle[success]",
    "tests/test_macos_supervision.py::test_native_plutil_accepts_composed_plist",
    "tests/test_telegram_token_env_name.py::"
    "test_the_session_shell_reads_no_token_through_a_name_that_is_not_a_variable_name[zsh]",
)


class ChoiceError(Exception):
    """What a pull request needs on macOS can't be told, or did not run."""


def _git(*args):
    return subprocess.run(["git", "-C", str(REPO), *args], check=True, stdout=subprocess.PIPE).stdout


@functools.cache
def _test_local():
    """bin/test-local.py, whose rule for the tests of a change this is."""
    spec = importlib.util.spec_from_file_location("test_local", REPO / "bin/test-local.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def changed_paths(merge, head):
    """Every path the pull request changes, both names of a renamed file included."""
    try:
        # The test merge's first parent pins the tested base. The event's own base can
        # lag when the base branch moves.
        checkout, base, tip = _git("show", "-s", "--format=%H %P", "HEAD").decode("ascii").split()
        if checkout != merge or tip != head:
            raise ValueError("the checkout is not the pull request's test merge")
        if _git("rev-parse", "--is-shallow-repository").strip() != b"false":
            raise ValueError("the checkout holds no full history")
        # From the merge base, so that an edit also made on the base branch counts.
        fork, = _git("merge-base", "--all", base, tip).decode("ascii").split()
        paths = os.fsdecode(_git("diff", "--name-only", "--no-renames", "-z", fork, tip)).split("\0")[:-1]
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise ChoiceError(f"The changed files can't be told: {error}") from error
    if not paths:
        raise ChoiceError("The pull request changes no file.")
    return paths


def docs_only(paths):
    return all(any(fnmatchcase(path, glob) for glob in DOCS) or re.fullmatch(r"[^/]+\.md", path) for path in paths)


def has_harness_tests(name):
    """Whether the file marks a test `harness`: in the code, not in a text it holds."""
    for node in ast.walk(ast.parse((REPO / name).read_text(encoding="utf-8"))):
        marks = getattr(node, "decorator_list", [])
        if isinstance(node, ast.Assign) and "pytestmark" in map(ast.unparse, node.targets):
            marks = [node.value]
        if any("mark.harness" in ast.unparse(mark) for mark in marks):
            return True
    return False


def expected_seconds(names, rule):
    """How long these test files take. One never timed counts as long as an average test for each it holds."""
    seconds = rule.known_seconds(names)
    for name in names - seconds.keys():
        seconds[name] = len(rule.TEST.findall(_text(name))) * _average_test()
    return seconds


def _text(name):
    return (REPO / name).read_text(encoding="utf-8")


@functools.cache
def _times(repo):
    """The recorded seconds of each test, its cases together, and those of an average case."""
    cases, tests = json.loads((repo / ".test_durations").read_text(encoding="utf-8")), Counter()
    for node, taken in cases.items():
        tests[node.split("[")[0]] += taken
    return tests, sum(cases.values()) / len(cases)


def _average_test():
    return _times(REPO)[1]


def _tests_in(source):
    """Each test in a file's source by its name for pytest, with its code."""
    found = {}

    def look(body, inside=""):
        for node in body:
            if isinstance(node, ast.ClassDef):
                look(node.body, f"{inside}{node.name}::")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                found[inside + node.name] = ast.unparse(node)

    look(ast.parse(source).body)
    return found


def _before(name, base):
    """A file as the base has it, or nothing."""
    shown = subprocess.run(["git", "-C", str(REPO), "show", f"{base}:{name}"], capture_output=True, text=True)
    return shown.stdout if shown.returncode == 0 else ""


def changed_tests(name, base):
    """The tests of this file whose own code the change touched, each with its seconds."""
    old, (seconds, average) = _tests_in(_before(name, base)), _times(REPO)
    changed = [f"{name}::{test}" for test, code in _tests_in(_text(name)).items() if old.get(test) != code]
    return {test: seconds.get(test, average) for test in changed}


def _word(name):
    """What the name of a file's own test files holds: `lib_common` for lib-common.sh, `bootstrap` for its SKILL.md."""
    path = Path(name)
    return re.sub(r"\W", "_", path.parent.name if path.name in ("SKILL.md", "__init__.py") else path.stem).strip("_").lower()


def own_test_files(path, names):
    """The test files that belong to a file by their name: EXACT or PREFIX for each."""
    stem = f"test_{_word(path)}"
    return {name: EXACT if Path(name).stem == stem else PREFIX
            for name in names if f"{Path(name).stem}_".startswith(f"{stem}_")}


def _uses(path):
    """What a test file holds that uses this one: a Python module's import or path, any other's file name."""
    file = Path(path)
    if path.endswith(".py"):
        module = path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
        package, _, last = module.rpartition(".")
        ways = [rf"{re.escape(module)}(?!\w)", re.escape("/".join(file.parts[-2:]))]
        if package:
            ways.append(rf"from {re.escape(package)} import (?:\([^)]*|[^\n(]*)\b{re.escape(last)}\b")
    else:
        # A name that many folders have says nothing without its folder.
        ways = [re.escape("/".join(file.parts[-2:]) if file.name in _shared_names(REPO) else file.name)]
    return re.compile(r"(?<![\w.-])(?:%s)(?!\w)" % "|".join(ways))


@functools.cache
def _shared_names(_repo):
    names = Counter(Path(name).name for name in os.fsdecode(_git("ls-files", "-z")).split("\0") if name)
    return {name for name, count in names.items() if count > 1}


def candidates(paths, rule):
    """(the test files to run besides the changed ones, in their order: each with its step; the
    changed files that get none, `conftest.py` and the like among them, which nearly every test uses)."""
    texts = {name: _text(name) for name in _git("ls-files", "tests").decode().splitlines()
             if rule._is_test_file(name) and (REPO / name).is_file()}
    step, untested = {}, []
    for path in paths:
        if docs_only([path]):
            continue
        is_test, common = rule._is_test_file(path), rule._called(path) in rule.COMMON_NAMES
        found = {} if is_test else own_test_files(path, texts)
        if not common and (EXACT not in found.values() or path.endswith(".sh")):
            pattern = _uses(path)  # of a test file too: others import helpers from it
            found = {name: USES for name, text in texts.items() if pattern.search(text)} | found
        if not is_test:
            found = found or dict.fromkeys(rule.related_test_files([path]), USES)
            if not found:
                untested.append(path)
        for name, at in found.items():
            step[name] = min(at, step.get(name, at))
    return step, untested


def choose(paths, base="HEAD^1"):
    """What to run for a change to these paths, as the job log and the other two commands read it."""
    if docs_only(paths):
        return {"run": False}
    rule = _test_local()
    tests = [path for path in paths if rule._is_test_file(path)]
    changed = [path for path in tests if (REPO / path).is_file()]
    step, untested = candidates(paths, rule)
    named = step.keys() - set(changed)
    seconds = expected_seconds({*changed, *named}, rule)
    untimed = sorted(seconds.keys() - rule.known_seconds(seconds.keys()).keys())
    alone = expected_seconds({test for test in MAC_ONLY if "::" not in test}, rule)
    left = LIMIT_MINUTES * 60 * WORKERS - sum(alone.get(test, _average_test()) for test in MAC_ONLY)

    def fitting(names, times):
        """(those of them that fit into what is left, those that do not)"""
        nonlocal left
        fit, not_fit = [], []
        for name in sorted(names, key=lambda n: (step.get(n, EXACT), times[n], n)):
            (fit if times[name] <= left else not_fit).append(name)
            left -= times[name] if times[name] <= left else 0
        return sorted(fit), sorted(not_fit)

    step = {name: at for name, at in step.items() if name in named}
    whole, cut = fitting(changed, seconds)
    times = {test: taken for name in cut for test, taken in changed_tests(name, base).items()}
    parts, parts_left = fitting(times, times)
    others, dropped = fitting(named, seconds)
    return {"run": True, "changed": whole, "cut": cut, "parts": parts, "parts_left": parts_left, "named": others,
            "dropped": dropped, "tests": tests, "untested": untested, "untimed": untimed,
            "harness": [name for name in changed if has_harness_tests(name)],
            "minutes": round(LIMIT_MINUTES - left / 60 / WORKERS, 1)}


def described(choice):
    if not choice["run"]:
        return ["This change touches only texts, so no macOS job starts."]
    lines = [f"macOS runs {len(choice['changed'])} changed test file(s) whole, {len(choice['parts'])} changed test(s) of longer "
             f"files, {len(choice['named'])} test file(s) of the other changed files, and the tests only a Mac can run: "
             f"{choice['minutes']} of at most {LIMIT_MINUTES} minutes by the recorded times."]
    for said, names in (
        ("Left to the nightly, except the tests in them that changed: these changed test files, too long for this job", choice["cut"]),
        ("Left to the nightly, changed tests that did not fit", choice["parts_left"]),
        ("Left to the nightly, test files of the other changed files that did not fit", choice["dropped"]),
        ("Left to the nightly, the harness tests of", choice["harness"]),
        ("No test file was found for these changed files, so no test here was chosen for them", choice["untested"]),
        ("No recorded time, so counted as average tests", choice["untimed"]),
    ):
        if names:
            lines.append(f"{said}: {', '.join(names)}")
    return lines


def selected(choice):
    """The choice as pytest takes it, without a test that another entry holds."""
    whole = [*choice["changed"], *choice["named"], *choice["parts"]]
    return sorted(whole) + [test for test in MAC_ONLY if not {test.split("::")[0], test.split("[")[0]} & set(whole)]


def _skips_allowed(commit):
    """The macOS ceiling in tests/ci_shards.py as of that commit."""
    module = {"__name__": "ci_shards"}
    exec(_git("show", f"{commit}:tests/ci_shards.py"), module)
    return module["SKIP_CEILINGS"][LANE]


def _may_skip(source):
    """The test functions of a file that skip somewhere, as far as its code shows."""
    tree = ast.parse(source)
    whole = any(isinstance(node, ast.Assign) and "pytestmark" in map(ast.unparse, node.targets)
                and "skip" in ast.unparse(node.value) for node in tree.body)
    # A decorator of the file's own, such as `linux_only`, may hold the skip.
    return {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and (whole or "skip" in ast.unparse(node)
                 or any(not ast.unparse(mark).startswith("pytest.") for mark in node.decorator_list))}


def uncounted_skips(choice, results, base):
    """Tests this change adds that skip on a Mac, unless the change raises the ceiling for them. Only the
    nightly and release runs hold the whole suite there, so without this a forgotten one would turn them red. A test that moved is
    not new, and one that took the place of a skipping one may skip as that one did."""
    names = _test_local().TEST.findall
    old, now, skipping = set(), set(), set()
    for path in choice["tests"]:
        before = _before(path, base)
        old.update(names(before))
        skipping |= _may_skip(before) & old
        if (REPO / path).is_file():
            now.update(names(_text(path)))
    collected = (results / "collected.txt").read_text(encoding="utf-8").splitlines()
    nodes = {ci_shards.junit_key(node): node for node in collected}
    modules = {path.removesuffix(".py").replace("/", "."): path for path in choice["changed"]}
    new = {}  # each new skip and the test functions it stands for
    for key, outcome, _why in ci_shards.read_report(results / "pytest-results.xml"):
        name, _, test = nodes.get(key, "").partition("::")
        function = test.split("[")[0].split("::")[-1]
        if outcome == "skipped" and name in choice["tests"] and function not in old:
            new[nodes[key]] = {function}
        elif outcome == "collection-skipped" and key[1] in modules:  # a whole file, which counts once
            functions = set(names((REPO / modules[key[1]]).read_text(encoding="utf-8")))
            if functions and functions.isdisjoint(old):
                new[modules[key[1]]] = functions
    if len(set().union(*new.values())) <= len(skipping - now):
        return []
    return [] if len(new) <= ci_shards.SKIP_CEILINGS[LANE] - _skips_allowed(base) else sorted(new)


def check(choice, results, base):
    """What the macOS job ran, as lines for the log. ChoiceError or ShardError names what is missing."""
    must = [ci_shards.junit_key(test)[1] for test in MAC_ONLY if "::" in test]
    lines = ci_shards.check(results / "suite", "macOS tests of this change", 1, must, whole=False)
    suite = results / "suite/part-shard-1"
    collected = (suite / "collected.txt").read_text(encoding="utf-8").splitlines()
    whole = [test for test in MAC_ONLY if "::" not in test]
    keys = {ci_shards.junit_key(node) for node in collected if node.split("::")[0] in whole}
    idle = sorted(key[1] for key, outcome, _why in ci_shards.read_report(suite / "pytest-results.xml")
                  if key in keys and outcome != "passed")
    if idle or {node.split("::")[0] for node in collected}.isdisjoint(whole):
        raise ChoiceError(f"Tests that only a Mac can run did not pass here: {', '.join(idle) or ', '.join(whole)}")
    if new := uncounted_skips(choice, suite, base):
        raise ChoiceError(f"{len(new)} new test(s) skip on macOS, so the nightly would go over its ceiling. If they are "
                          f"meant to, raise the macOS number in SKIP_CEILINGS (tests/ci_shards.py) by {len(new)} and say why "
                          "there: " + ", ".join(new))
    return lines


def main(argv):
    try:
        if argv == ["choose"]:
            choice = choose(changed_paths(os.environ["GITHUB_SHA"], os.environ["PR_HEAD"]))
            print("\n".join(described(choice)))
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write(f"run={json.dumps(choice['run'])}\nchoice={json.dumps(choice)}\n")
        elif argv == ["lists"]:
            choice = json.loads(os.environ["CHOICE"])
            Path("suite.txt").write_text("\n".join(selected(choice)) + "\n", encoding="utf-8")
        elif len(argv) == 2 and argv[0] == "check":
            choice = json.loads(os.environ["CHOICE"])
            print("\n".join(described(choice) + check(choice, Path(argv[1]), "HEAD^1")))
        else:
            sys.exit(__doc__)
    except (ChoiceError, ci_shards.ShardError) as error:
        print(error, file=sys.stderr)
        print(f"::error::{str(error).splitlines()[0]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
