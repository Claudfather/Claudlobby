"""Choose the tests a pull request runs on macOS, and check that they ran.

GitHub runs at most five macOS jobs at once for this account, and the whole suite
takes three of them for an hour. So a pull request gets one short macOS job
(.github/workflows/macos-changes.yml), and the nightly and release runs do the rest. In this
order, until LIMIT_MINUTES are full:

1. MAC_ONLY, the tests no Linux job can run; SWITCH_TEST only for a change to a file it uses,
2. the test files the pull request changes; of one that does not fit, its changed tests,
3. the test files that belong to a changed file by name: test_config.py, then test_config_*.py,
4. the test files that use a changed file: they import it or give its file name. Only for a file in
   `_runtime_scripts`, or one whose test file of exactly its name does not exist or fit. Failing
   that, those with its name anywhere.

Within each step the shortest go first, and one that does not fit is passed over. The log names what did not fit and is left to the nightly, and counts the test files that only
use a changed file. No harness test
runs here: none has a recorded time, and the canary's take 50 minutes.

    python3 tests/macos_choice.py choose          the job `choose`: what to run
    python3 tests/macos_choice.py lists           the macOS job: the choice as pytest reads it
    python3 tests/macos_choice.py check RESULTS   the gate: every chosen test ran
    python3 tests/macos_choice.py times OUT       the whole suite's macOS shards: the times to share it by

Standard library only: all four run with the runner's own python3.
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

LIMIT_MINUTES = 6  # by the recorded times, which are Linux's except MAC_ONLY's: up to 10 on a Mac (2026-12-24)
STOP_MINUTES = 15  # macos-changes.yml stops the tests then: some took longer than their recorded times
# Why a test file runs for a changed file, in the order they go in. SPARE: it uses a file that has a
# test file of exactly its name, so it runs only when that one does not fit.
EXACT, PREFIX, USES, SPARE = range(4)
SAMPLES = ("tests/test_linux_choice.py", "tests/test_macos_choice.py")  # they hold paths as examples
LANE = "supported (macos-latest, py3.11)"  # the whole macOS suite's gate, and its skip ceiling
WORKERS = 3  # one per core of GitHub's macOS runner, as macos-changes.yml starts them
# A change to these alone starts no macOS job, nor does one to a text at the top of the
# repository. The first four are rollout-check.yml's docs-paths (tests/test_macos_choice.py).
DOCS = ("documentation/**", "README.md", "CHANGELOG.md", "changelog.d/**")
SWITCH_TEST = "tests/test_macos_supervision.py::test_native_launchd_follows_the_switch_of_a_teams_job"
# The tests that no Linux job runs, each with its seconds on GitHub's Mac (the nightly and 3850's job of
# 2026-12-24; SWITCH_TEST: the slowest of that day's five with 026bf8bee, before which it took longer):
# .test_durations holds only what Linux timed. A new one goes here too, with its time.
MAC_ONLY = {
    "tests/test_connector_keys.py::test_a_bot_is_told_as_its_own_shell_read_the_files[zsh]": 0.3,
    "tests/test_connector_keys.py::test_an_old_key_written_in_a_form_that_only_a_shell_reads_is_known_from_the_bots"
    "[LINEAR_API_KEY=$OTHER_KEY-OTHER_KEY-zsh]": 0.7,
    "tests/test_connector_keys.py::test_an_old_key_written_in_a_form_that_only_a_shell_reads_is_known_from_the_bots"
    "[LINEAR_API_KEY=lin-made-'up-old'-key-0001-None-zsh]": 0.6,
    "tests/test_connector_keys.py::test_an_old_key_written_in_a_form_that_only_a_shell_reads_is_known_from_the_bots"
    r"[LINEAR_API_KEY=lin\\-made-up-old-key-0001-None-zsh]": 0.6,
    "tests/test_darwin_runtime_entry.py": 2.3,
    "tests/test_env_writer.py::test_a_line_that_stops_the_shell_leaves_a_key_below_it_to_a_less_specific_level[zsh]": 0.4,
    "tests/test_env_writer.py::test_a_saved_key_reaches_a_bot_through_every_level[zsh]": 0.3,
    "tests/test_env_writer.py::"
    "test_a_start_in_a_tmux_server_that_was_still_running_gives_what_a_fresh_start_gives[zsh]": 0.7,
    "tests/test_env_writer.py::test_only_the_keys_own_rows_change[zsh]": 0.1,
    "tests/test_heavy_slot_render.py::test_refused_where_there_is_no_systemd": 0.1,
    "tests/test_macos_supervision.py::test_launchctl_is_reachable": 0.1,
    SWITCH_TEST: 182,
    "tests/test_macos_supervision.py::test_native_launchd_scratch_lifecycle[assertion-failure]": 0.3,
    "tests/test_macos_supervision.py::test_native_launchd_scratch_lifecycle[success]": 0.2,
    "tests/test_macos_supervision.py::test_native_plutil_accepts_composed_plist": 0.1,
    "tests/test_telegram_token_env_name.py::"
    "test_the_session_shell_reads_no_token_through_a_name_that_is_not_a_variable_name[zsh]": 0.1,
}

# SWITCH_TEST takes minutes, so it runs only for a change to a file it uses. It starts SWITCH_SCRIPT,
# which uses the supervisor adapter. Its platform backend loads lazily, so include the Mac one explicitly.
# Keep the shell dependencies through parity. SWITCH_JOB runs it on a Mac. UNUSED holds modules
# that are no reason to: the first lists every command, and the script loads it for its error type
# alone, whose loss Linux shows too. With the second, composer.py writes the owner's service, and the
# script writes a timer.
SWITCH_SCRIPT = "harness/job-switch-canary.py"
SWITCH_LAUNCHD = "claudlobby/standalone/supervisor_launchd.py"
SWITCH_SHELL = "claudlobby/_runtime_scripts/supervisor.sh"
SWITCH_JOB = ".github/workflows/macos-changes.yml"
UNUSED = {"claudlobby/command_result.py", "claudlobby/plane/owner_service.py"}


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


def changed_paths(merge, head, branch):
    """Every path the pull request into `branch` changes, both names of a renamed file included."""
    try:
        checkout, base, tip = _git("show", "-s", "--format=%H %P", "HEAD").decode("ascii").split()
        if checkout != merge or tip != head:
            raise ValueError("the checkout is not the pull request's test merge")
        if _git("rev-parse", "--is-shallow-repository").strip() != b"false":
            raise ValueError("the checkout holds no full history")
        # From the merge base, so that an edit also made on the base branch counts. With the branch as it is now,
        # since GitHub may have merged into a base weeks old. The test merge's own base counts where that can't
        # tell: the branch is gone, the pull request has landed in it, or they have several merge bases.
        live = _git("for-each-ref", "--format=%(objectname)", f"refs/remotes/origin/{branch}").decode("ascii").split()
        forks = _git("merge-base", "--all", tip, *live).decode("ascii").split() if live else []
        if len(forks) != 1 or forks == [tip]:
            forks = _git("merge-base", "--all", tip, base).decode("ascii").split()
        fork, = forks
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
    """Each test in a file's source by its name for pytest, with its code. Not those that the
    suite leaves out, as marked `harness` or `quarantine`."""
    found = {}

    def left_out(marks):
        return any(re.search(r"\bmark\.(harness|quarantine)\b", ast.unparse(mark)) for mark in marks)

    def look(body, inside=""):
        if left_out(node.value for node in body if isinstance(node, ast.Assign) and "pytestmark" in map(ast.unparse, node.targets)):
            return
        for node in body:
            if left_out(getattr(node, "decorator_list", [])):
                continue
            if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                look(node.body, f"{inside}{node.name}::")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                found[inside + node.name] = ast.unparse(node)

    look(ast.parse(source).body)
    return found


def _is_harness_only(source):
    return "mark.harness" in source and not _tests_in(source)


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
    """What a test file holds that uses this one: its file name, or a Python module's import."""
    file = Path(path)
    ways = [re.escape("/".join(file.parts[-2:]))]
    if path.endswith(".py"):
        module = path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
        package, _, last = module.rpartition(".")
        ways += [rf"{re.escape(module)}(?!\w)"]
        if package:
            ways.append(rf"from {re.escape(package)} import (?:\([^)]*|[^\n(]*)\b{re.escape(last)}\b")
    if file.name not in _shared_names(REPO):  # a name that many folders have says nothing without its folder
        ways.append(re.escape(file.name))
    return re.compile(r"(?<![\w.-])(?:%s)(?!\w)" % "|".join(ways))


@functools.cache
def _shared_names(_repo):
    names = Counter(Path(name).name for name in os.fsdecode(_git("ls-files", "-z")).split("\0") if name)
    return {name for name, count in names.items() if count > 1}


def _imports(path, inside):
    """Where the package's modules are that a Python file imports as it loads, or also `inside` its
    functions. A change may have deleted one, and that counts, so no place is checked."""
    if not (REPO / path).is_file():
        return set()
    tree, found = ast.parse(_text(path)), set()
    todo = list(tree.body)
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            above = path.split("/")[:-node.level] if node.level else []
            module = ".".join([*above, *([node.module] if node.module else [])])
            found.update([module, *(f"{module}.{alias.name}" for alias in node.names)])
        elif inside or not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            todo.extend(ast.iter_child_nodes(node))
    return {f"{name.replace('.', '/')}{end}" for name in found if name.split(".")[0] == "claudlobby"
            for end in (".py", "/__init__.py")}


def _reached(start, step):
    """These files and all that `step` leads to from them."""
    found, todo = set(start), list(start)
    while todo:
        new = step(todo.pop()) - found
        found |= new
        todo += new
    return found


def _scripts_named(path):
    """The scripts beside it that a shell script names by path, outside its comments, deleted ones too."""
    if not path.endswith(".sh") or not (REPO / path).is_file():
        return set()
    code = "\n".join(line for line in _text(path).splitlines() if not line.lstrip().startswith("#"))
    return {str(Path(path).with_name(name)) for name in re.findall(r"(?<=/)[\w.-]+\.(?:sh|py)\b", code)}


@functools.cache
def switch_test_uses():
    """The files SWITCH_TEST depends on: its own, its job's, the script it starts, the modules this
    imports, what those import anywhere, all that these load with them, and the shell scripts."""
    direct = _imports(SWITCH_SCRIPT, inside=True)
    second = set().union(*(_imports(path, inside=True) for path in direct))
    modules = _reached(direct | second | {SWITCH_LAUNCHD}, lambda path: _imports(path, inside=False))
    return {SWITCH_TEST.split("::")[0], SWITCH_JOB, SWITCH_SCRIPT, *modules, *_reached({SWITCH_SHELL}, _scripts_named)} - UNUSED


def candidates(paths, rule):
    """For each changed file its test files, and why each runs. A changed test file's are those that
    import helpers from it. `conftest.py` and the like get none: nearly every test uses them."""
    texts = {name: _text(name) for name in _git("ls-files", "tests").decode().splitlines()
             if rule._is_test_file(name) and (REPO / name).is_file()}
    texts = {name: text for name, text in texts.items() if not _is_harness_only(text)}
    found = {}
    for path in paths:
        if docs_only([path]):
            continue
        is_test = rule._is_test_file(path)
        mine = {} if is_test else own_test_files(path, texts)
        if rule._called(path) not in rule.COMMON_NAMES:
            pattern = _uses(path)
            # The scripts are where macOS differs most, and other scripts run them too.
            at = SPARE if EXACT in mine.values() and "/_runtime_scripts/" not in path else USES
            mine = {name: at for name, text in texts.items() if name not in SAMPLES and pattern.search(text)} | mine
        if not mine and not is_test:
            mine = dict.fromkeys(set(rule.related_test_files([path])) & texts.keys(), USES)
        found[path] = mine
    return found


def choose(paths, base="HEAD^1"):
    """What to run for a change to these paths, as the job log and the other two commands read it."""
    if docs_only(paths):
        return {"run": False}
    rule = _test_local()
    tests = [path for path in paths if rule._is_test_file(path)]
    changed = [path for path in tests if (REPO / path).is_file()]
    here = [name for name in changed if not _is_harness_only(_text(name))]
    found, step = candidates(paths, rule), {}
    for mine in found.values():
        for name in mine.keys() - set(changed):
            step[name] = min(mine[name], step.get(name, SPARE))
    seconds = expected_seconds({*here, *step}, rule)
    switch_for = sorted(switch_test_uses() & set(paths)) if SWITCH_TEST in MAC_ONLY else []
    mac_only = [test for test in MAC_ONLY if test != SWITCH_TEST or switch_for]
    left = LIMIT_MINUTES * 60 * WORKERS - sum(MAC_ONLY[test] for test in mac_only)

    def fitting(names, times):
        """(those of them that fit into what is left, those that do not)"""
        nonlocal left
        fit, not_fit = [], []
        for name in sorted(names, key=lambda n: (step.get(n, EXACT), times[n], n)):
            (fit if times[name] <= left else not_fit).append(name)
            left -= times[name] if times[name] <= left else 0
        return sorted(fit), sorted(not_fit)

    def without_a_test():
        """The changed files that have test files, of which none runs."""
        run = {*whole, *named, *(test.split("::")[0] for test in parts)}
        return [path for path, mine in found.items() if path not in tests and mine and not run & mine.keys()]

    whole, cut = fitting(here, seconds)
    times = {test: taken for name in cut for test, taken in changed_tests(name, base).items()}
    parts, parts_left = fitting(times, times)
    named, dropped = fitting([name for name, at in step.items() if at != SPARE], seconds)
    # A changed file whose own test file did not fit gets those that use it instead.
    spare = {name for path in without_a_test() for name, at in found[path].items() if at == SPARE and name in step}
    more, more_dropped = fitting(spare - set(named) - set(dropped), seconds)
    named, dropped = sorted(named + more), sorted(dropped + more_dropped)
    considered = {*here, *named, *dropped}
    unsaid = {path: sum(at == SPARE and name not in considered for name, at in mine.items()) for path, mine in found.items()}
    return {"run": True, "mac_only": mac_only, "switch_for": switch_for, "changed": whole,
            "cut": cut, "parts": parts, "parts_left": parts_left, "named": named,
            "dropped": dropped, "spared": {path: count for path, count in unsaid.items() if count}, "tests": tests, "harness": [name for name in changed if has_harness_tests(name)],
            "untested": [path for path, mine in found.items() if path not in tests and not mine],
            "nothing": without_a_test() + [name for name in cut if not any(test.startswith(f"{name}::") for test in parts)],
            "untimed": sorted(considered - rule.known_seconds(considered).keys()),
            "minutes": round(LIMIT_MINUTES - left / 60 / WORKERS, 1)}


def described(choice):
    if not choice["run"]:
        return ["This change touches only texts, so no macOS job starts."]
    lines = [f"macOS runs {len(choice['changed'])} changed test file(s) whole, {len(choice['parts'])} changed test(s) of longer "
             f"files, {len(choice['named'])} test file(s) of the other changed files, and the tests only a Mac can run: "
             f"{choice['minutes']} of at most {LIMIT_MINUTES} minutes by the recorded times."]
    if choice["switch_for"]:
        lines.append(f"{SWITCH_TEST} runs, because it uses {', '.join(choice['switch_for'])}")
    else:
        lines.append(f"Left to the nightly, because this change touches no file it uses: {SWITCH_TEST}")
    for said, names in (
        ("Left to the nightly, except the tests in them that changed: these changed test files, which did not fit", choice["cut"]),
        ("Left to the nightly, changed tests that did not fit", choice["parts_left"]),
        ("Left to the nightly, test files of the other changed files that did not fit", choice["dropped"]),
        ("Left to the nightly, the harness tests of", choice["harness"]),
        ("No test runs here for these changed files, because theirs did not fit", choice["nothing"]),
        ("No test runs here for these changed files, because none was found", choice["untested"]),
        ("No recorded time, so counted as average tests", choice["untimed"]),
    ):
        if names:
            lines.append(f"{said}: {', '.join(names)}")
    for path, count in choice["spared"].items():
        lines.append(f"Left to the nightly, {count} test file(s) that only use {path}, whose own tests run here")
    return lines


def selected(choice):
    """The choice as pytest takes it, without a test that another entry holds. What holds SWITCH_TEST comes
    first: as the last to start, it ran for minutes while the other workers had nothing left to do."""
    whole = [*choice["changed"], *choice["named"], *choice["parts"]]
    left_out = [f"--deselect={test}" for test in MAC_ONLY if test not in choice["mac_only"] and test.split("::")[0] in whole]
    tests = sorted(whole) + left_out + [
        test for test in choice["mac_only"] if not {test.split("::")[0], test.split("[")[0]} & set(whole)]
    return sorted(tests, key=lambda test: test not in (SWITCH_TEST, SWITCH_TEST.split("::")[0]))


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
    must = [ci_shards.junit_key(test)[1] for test in choice["mac_only"] if "::" in test]
    lines = ci_shards.check(results / "suite", "macOS tests of this change", 1, must, whole=False)
    suite = results / "suite/part-shard-1"
    collected = (suite / "collected.txt").read_text(encoding="utf-8").splitlines()
    whole = [test for test in choice["mac_only"] if "::" not in test]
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


def mac_times():
    """The recorded times, with a Mac's own for the tests that no Linux job times. In .test_durations itself they
    would count in Linux's shards too, which list some of these tests and skip them."""
    times = json.loads((REPO / ".test_durations").read_text(encoding="utf-8"))
    return times | {test: taken for test, taken in MAC_ONLY.items() if "::" in test}


def main(argv):
    try:
        if argv == ["choose"]:
            event = (os.environ[name] for name in ("GITHUB_SHA", "PR_HEAD", "GITHUB_BASE_REF"))
            choice = choose(changed_paths(*event))
            print("\n".join(described(choice)))
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write(f"run={json.dumps(choice['run'])}\nchoice={json.dumps(choice)}\n")
        elif argv == ["lists"]:
            choice = json.loads(os.environ["CHOICE"])
            Path("suite.txt").write_text("\n".join(selected(choice)) + "\n", encoding="utf-8")
        elif len(argv) == 2 and argv[0] == "times":
            Path(argv[1]).write_text(json.dumps(mac_times()), encoding="utf-8")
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
