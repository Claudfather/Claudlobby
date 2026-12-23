"""Choose the tests a pull request runs on macOS, and check that they ran.

GitHub runs at most five macOS jobs at once for this account, and the whole suite
takes three of them for an hour. So a pull request gets one macOS job
(.github/workflows/macos-changes.yml), and the nightly and release runs do the rest. It runs:

- the test files the pull request changes, with their harness tests,
- the test files that name a changed file, by the rule of `bin/test-local.py --push`,
- MAC_ONLY, the tests no Linux job can run.

When these add up to more than LIMIT_MINUTES, the files that only name a changed file
go, the longest first, until the rest fits. The log names them. The job stops the tests at
`stop_after` minutes, for an estimate that was far too low.

    python3 tests/macos_choice.py choose          the job `choose`: what to run
    python3 tests/macos_choice.py lists           the macOS job: the choice as pytest reads it
    python3 tests/macos_choice.py check RESULTS   the gate: every chosen test ran

Standard library only: all three run with the runner's own python3.
"""

from __future__ import annotations

import ast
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

LIMIT_MINUTES = 20
STOP_MINUTES = 40  # the slowest runners took half as long again as the recorded times
STOP_AT_MOST = 95  # with the harness's 75 this fits in the job's own limit, which says nothing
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
    if names - seconds.keys():
        times = json.loads((REPO / ".test_durations").read_text(encoding="utf-8")).values()
        for name in names - seconds.keys():
            tests = rule.TEST.findall((REPO / name).read_text(encoding="utf-8"))
            seconds[name] = len(tests) * sum(times) / len(times)
    return seconds


def choose(paths):
    """What to run for a change to these paths, as the job log and the other two commands read it."""
    if docs_only(paths):
        return {"run": False}
    rule = _test_local()
    tests = [path for path in paths if rule._is_test_file(path)]
    changed = [path for path in tests if (REPO / path).is_file()]
    named = sorted(set(rule.related_test_files(paths)) - set(changed))
    seconds = expected_seconds({*changed, *named}, rule)
    untimed = seconds.keys() - rule.known_seconds(seconds.keys()).keys()
    left = LIMIT_MINUTES * 60 * WORKERS - sum(seconds.values())
    dropped = []
    for name in sorted(named, key=lambda n: (-seconds[n], n)):
        if left >= 0:
            break
        dropped.append(name)
        left += seconds[name]
    named = [name for name in named if name not in dropped]
    minutes = round(LIMIT_MINUTES - left / 60 / WORKERS, 1)
    return {"run": True, "changed": changed, "named": named, "dropped": dropped, "tests": tests,
            "untimed": sorted(untimed), "minutes": minutes, "stop_after": min(max(STOP_MINUTES, round(2 * minutes)), STOP_AT_MOST),
            "harness": [name for name in changed if has_harness_tests(name)]}


def described(choice):
    if not choice["run"]:
        return ["This change touches only texts, so no macOS job starts."]
    lines = [f"macOS runs {len(choice['changed'])} changed test file(s), {len(choice['named'])} that name a changed file, "
             f"and the tests only a Mac can run: about {choice['minutes']} minutes of tests, stopped after "
             f"{choice['stop_after']}."]
    if choice["harness"]:
        lines.append("Then the harness tests of " + ", ".join(choice["harness"]) + ", one at a time.")
    if choice["dropped"]:
        lines.append(f"Left to the nightly, to stay under {LIMIT_MINUTES} minutes ({len(choice['dropped'])} that only name "
                     "a changed file): " + ", ".join(choice["dropped"]))
    if choice["untimed"]:
        lines.append("No recorded time, so counted as average tests: " + ", ".join(choice["untimed"]))
    return lines


def selected(choice):
    """The choice as pytest takes it, without a test whose whole file is in it."""
    files = {*choice["changed"], *choice["named"]}
    return sorted(files) + [test for test in MAC_ONLY if test.split("::")[0] not in files]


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
        shown = subprocess.run(["git", "-C", str(REPO), "show", f"{base}:{path}"], capture_output=True, text=True)
        old.update(names(shown.stdout))
        skipping |= _may_skip(shown.stdout) & old
        if path in choice["changed"]:
            now.update(names((REPO / path).read_text(encoding="utf-8")))
    collected = (results / "collected.txt").read_text(encoding="utf-8").splitlines()
    nodes = {ci_shards.junit_key(node): node for node in collected}
    modules = {path.removesuffix(".py").replace("/", "."): path for path in choice["changed"]}
    new = {}  # each new skip and the test functions it stands for
    for key, outcome, _why in ci_shards.read_report(results / "pytest-results.xml"):
        name, _, test = nodes.get(key, "").partition("::")
        function = test.split("[")[0].split("::")[-1]
        if outcome == "skipped" and name in choice["changed"] and function not in old:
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
    if choice["harness"]:
        lines += ci_shards.check(results / "harness", "macOS harness tests of this change", 1, [], whole=False)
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
                output.write(f"run={json.dumps(choice['run'])}\nharness={json.dumps(bool(choice.get('harness')))}\n"
                             f"choice={json.dumps(choice)}\n")
        elif argv == ["lists"]:
            choice = json.loads(os.environ["CHOICE"])
            Path("suite.txt").write_text("\n".join(selected(choice)) + "\n", encoding="utf-8")
            Path("harness.txt").write_text("\n".join(choice["harness"]) + "\n", encoding="utf-8")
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
