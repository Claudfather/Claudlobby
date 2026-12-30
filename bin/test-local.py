#!/usr/bin/env python3
"""test-local: run a few core tests the way documentation/test-suite.md asks.

    python3 bin/test-local.py [PYTEST ARGS...]
    python3 bin/test-local.py --push [--base BRANCH] [--body FILE] [--limit SECONDS | --hook [--branch NAME]]
    python3 bin/test-local.py --pins
    python3 bin/test-local.py --on REF TESTS...

When ARGS name a test path or node id, runs `pytest ARGS`. Otherwise (no ARGS, or
flags only, such as -q or -x) it adds the test files (tests/**/test_*.py) changed
against origin/main as of your last fetch, committed or not, so it never runs the
whole suite by accident. Run it unsandboxed (documentation/test-suite.md). Steps:
export this working tree to a fresh directory (tests/fixtures/worktree_export.py),
index it, make a Python 3.11 venv with uv (from uv's cache), install '.[dev]'
editable, run tests/prepare_resources.py there, run pytest with a scratch
HOME/TMPDIR/XDG tree, the venv first on PATH and CLAUDLOBBY_TEST_TMPDIR outside the
export, then remove the export and venv, whatever happened. Kept ct-* roots of failed sessions stay in
the shared temp root, bounded by tests/conftest.py (#3102). CI runs the full suite.

--push is the check to run before every push. It finds in under two minutes most of what
GitHub would refuse: a missing or misnamed changelog note, an address or key in the added
lines, a test file that no longer loads (it loads them all), a list or count to refresh (every
`pin` test) and a broken quick test of a changed file. Your own changed test files go before
those that only name a changed file; the ones known to be slow run last, while there is
time. It says if the base branch fails the same test, or, with no time left for that, how to
ask. A test file that doesn't load there either, with the same error, is named and doesn't
refuse the push.
Commit first: the first two read the last commit. For a branch that sits on another
unmerged branch, name that one with --base, and open the pull request with the same base.
--body FILE also checks a pull request's description. Tests it leaves out are named or
counted, never passed over in silence. With little free disk it runs only the pinned ones.
A part that runs out of time is unfinished, not failed. On a slow computer --limit SECONDS
gives the tests longer; --hook takes none, as bin/push-hook.py stops it at its own time,
and --pins has no time limit.

--push --hook is what bin/push-hook.py runs by itself before a push. It tests the last commit
alone, stops when the text checks find something, and gives the base branch more time to be
compared. It exits with 10 only for something this branch does wrong; with 0 when it found
nothing, or only what the base branch fails too; with 11 when it found nothing certain and not
everything ran or could be compared; with any other number when it could not do its work.

--on REF runs the named tests on that commit instead of on this working tree. It needs a test path.

--pins runs only the tests marked `pin`: exact lists and counts that ordinary changes
have to refresh. It never refreshes one, and finding none is a failure. The files of
--push and --pins, kept test directories included, all go when they end or are stopped.

Exit codes: pytest's own code is passed through; 2 means uv is missing or an unknown option, 3 a setup
step failed, 5 there was nothing to run. Only 0 and 1 are test results.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from tests.fixtures.worktree_export import export_working_tree  # noqa: E402

_SCRATCH = (
    ("HOME", "home"),
    ("TMPDIR", "tmp"),
    ("XDG_CONFIG_HOME", "config"),
    ("XDG_CACHE_HOME", "cache"),
    ("XDG_STATE_HOME", "state"),
    ("XDG_DATA_HOME", "data"),
)

COMMITTED_ONLY = False  # --hook: what is pushed is the commit, whatever else lies in this checkout


def _git(*args):
    return subprocess.run(
        ["git", "-C", str(REPO), *args], check=True, stdout=subprocess.PIPE, text=True
    ).stdout


def changed_files(base="main", deleted=False):
    """Files changed since the merge base with origin/BASE, plus untracked ones (not for --hook)."""
    since = _git("merge-base", f"origin/{base}", "HEAD").strip()
    keep = [] if deleted else ["--diff-filter=d"]
    if COMMITTED_ONLY:
        return _git("diff", "--name-only", "--no-renames", *keep, since, "HEAD").splitlines()
    return sorted({
        *_git("diff", "--name-only", "--no-renames", *keep, since).splitlines(),
        *_git("ls-files", "--others", "--exclude-standard").splitlines(),
    })


def _is_test_file(name):
    return name.startswith("tests/") and Path(name).name.startswith("test_") and name.endswith(".py")


def changed_test_files(base="main"):
    """The test files among them that still exist."""
    return [n for n in changed_files(base) if _is_test_file(n) and (REPO / n).is_file()]


TEST = re.compile(r"^\s*(?:async )?def (test_\w+)", re.M)
ELSEWHERE = re.compile(r"\bmark\.(?:harness|quarantine)\b")
PIN = re.compile(r"^\s*@pytest\.mark\.pin\(", re.M)
PINS_LEFT_OUT = ("tests/test_front_end_contract.py", "the front-end samples, which take minutes")


def pinned_test_files():
    """Test files holding a test marked ``pin``: collecting only these is what keeps --pins quick."""
    pinned = set()
    for name in _git("ls-files", "--cached", "--others", "--exclude-standard", "tests").splitlines():
        if Path(name).name.startswith("test_") and name.endswith(".py"):
            # Tests running beside this one make and remove files of their own here.
            with contextlib.suppress(FileNotFoundError):
                if PIN.search((REPO / name).read_text(encoding="utf-8")):
                    pinned.add(name)
    return sorted(pinned)


# --push: how many seconds of tests, by the times in .test_durations, it adds to the pinned
# ones. Two at a time, so they take less than that.
PUSH_SECONDS = 80
# --push: the part of the time still left that changed test files with no known time may take,
# so that a slow one leaves some to the files that name a changed one.
NEW_SHARE = 2 / 3
# --push stops its tests when this many seconds, or --limit's, have passed.
PUSH_LIMIT = 105
# --hook: until when the base branch may be compared. bin/push-hook.py stops it all at 165.
HOOK_LIMIT = 145
# --hook: the exit code that refuses a push, and the one for a check that did not get through
# everything. A crash of Python is a 1, so it can't be mistaken for either.
REFUSED, UNFINISHED = 10, 11
# --push runs only the pinned tests with less free disk than this (MB): what a run took at its
# peak when measured, 637, and 1000 to spare.
PUSH_DISK = 1700
# --push: a passed test's files go at once, which keeps the disk it needs small.
KEEP_LESS = ("-o", "tmp_path_retention_policy=failed")
SKIP = re.compile(r"^\+.*\b(?:mark\.skip(?:if)?\b|(?:pytest\.skip|importorskip)\()")
# Names that say nothing about which tests belong to the file.
COMMON_NAMES = {"__init__", "conftest", "README.md", "CLAUDE.md", "AGENTS.md"}
# Notes each failed test the moment pytest reports it, and why a test file did not load. Pytest's
# own record is written at its end, so a run that is stopped or killed would lose a failure it
# had already shown.
NOTER = '''import json
from pathlib import Path


def pytest_runtest_logreport(report):
    if getattr(report, "when", None) == "call":  # a test ran to its end
        Path(__file__).with_suffix(".ran").touch()
    if report.failed:
        with Path(__file__).with_suffix(".failed").open("a", encoding="utf-8") as notes:
            notes.write(report.nodeid + "\\n")


def pytest_collectreport(report):
    pytest_runtest_logreport(report)
    if report.failed:
        with Path(__file__).with_suffix(".unloaded").open("a", encoding="utf-8") as notes:
            notes.write(json.dumps([report.nodeid, str(report.longrepr)]) + "\\n")
'''


def _load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def changelog_problems(base, body, branch=None):
    """What the `Changelog fragment` check would say of the last commit, by that check's own code."""
    branch = branch or _git("rev-parse", "--abbrev-ref", "HEAD").strip()
    if branch == "HEAD":
        return ["this checkout is on no branch, and the changelog note is named after the branch"]
    changelog = _load(REPO / "bin" / "changelog.py")
    event = {"pull_request": {"head": {"ref": branch, "sha": _git("rev-parse", "HEAD").strip()},
                              "base": {"ref": base, "sha": f"origin/{base}"}}}
    try:
        problems, _passed = changelog.check(REPO, event, body or "")
    except changelog.Refusal as refusal:
        if COMMITTED_ONLY:  # git failed it: no fault of the commit
            raise OSError(f"the changelog check could not do its work: {refusal}") from refusal
        return [str(refusal)]
    if any("is not this PR's fragment" in problem for problem in problems):
        problems.append("If that note belongs to an unmerged branch below this one, keep its name. Run this with "
                        "--base <that branch>, and open the pull request with it as the base.")
    elif problems and body is None:
        problems.append("If the description already has the `Changelog: none` line, pass it with --body FILE.")
    return problems


def content_problems(base):
    """What `content-check` would say of the last commit, without the operator's private list."""
    script = REPO / ".github/actions/content-check/content_check.py"
    done = subprocess.run(
        [sys.executable, str(script), "--git", f"origin/{base}", "HEAD", "--terms-optional", "--private-layer", "off"],
        cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if COMMITTED_ONLY and (done.returncode not in (0, 1) or "Traceback (most recent call last)" in done.stdout):
        raise OSError(f"content-check could not do its work: {done.stdout.strip()[-300:]}")
    return [done.stdout.strip()] if done.returncode else []


def body_problems(base, body):
    """What `Rollout check` would say of a description. Its rules are in the workflow, so they
    are run from there, with this checkout in place of the calls to GitHub."""
    text = (REPO / ".github/workflows/verify-rollout.yml").read_text(encoding="utf-8")
    code = textwrap.dedent(text.split("python3 - <<'PY'\n", 1)[1].split("\n          PY\n", 1)[0])
    rules = {"__name__": "verify_rollout"}
    exec(compile(code.replace("sys.exit(main())", ""), "verify-rollout.yml", "exec"), rules)
    caller = _git("show", f"origin/main:{rules['CALLER']}")
    rules["gh"] = lambda *_args: caller
    committed = _git("diff", "--name-only", "--no-renames", f"origin/{base}...HEAD").splitlines()
    return rules["judge_harness"](body) + rules["judge"](body, committed)


def new_skips(base):
    """Test files that gain a skip, unless the change also moves the limits."""
    if "tests/ci_shards.py" in changed_files(base):
        return []
    found, name = set(), ""
    for line in _git("diff", "--unified=0", f"origin/{base}...HEAD", "--", "tests").splitlines():
        if line.startswith("+++ "):
            name = line[6:].rstrip("\t")  # git ends a name that has a space with a tab
        elif SKIP.match(line):
            found.add(name)
    return sorted(found)


def _called(name):
    """What a test calls a file: a Python module by its name, any other by its file name."""
    return Path(name).stem if name.endswith(".py") else Path(name).name


def related_test_files(changed):
    """Test files that name a changed file. A changed test file counts too, since others import
    helpers from it."""
    names = {_called(n) for n in changed if not n.startswith("changelog.d/")} - COMMON_NAMES
    if not names:
        return []
    named = re.compile(r"(?<!\w)(?:%s)(?!\w)" % "|".join(map(re.escape, sorted(names))))
    return [n for n in _git("ls-files", "tests").splitlines()
            if _is_test_file(n) and (REPO / n).is_file() and named.search((REPO / n).read_text(encoding="utf-8"))]


def known_seconds(names):
    """How long each of these test files took in .test_durations. One never timed has no entry."""
    seconds, timed = {}, {}
    for node, taken in json.loads((REPO / ".test_durations").read_text(encoding="utf-8")).items():
        name = node.split("::")[0]
        if name in names:
            seconds[name] = seconds.get(name, 0) + taken
            timed.setdefault(name, set()).add(node.split("[")[0].split("::")[-1])
    for name in seconds:
        # A test with no known time counts as long as the others in its file.
        tests = set(TEST.findall((REPO / name).read_text(encoding="utf-8")))
        seconds[name] *= 1 + len(tests - timed[name]) / len(timed[name])
    return seconds


def quick_test_files(base):
    """(the changed test files that fit in PUSH_SECONDS; those that were never timed; those that
    do not fit; the related ones that fit in what is left of PUSH_SECONDS, each with its seconds;
    how many related ones do not or were never timed). The cheapest come first."""
    changed = changed_test_files(base)
    related = sorted(set(related_test_files(changed_files(base, deleted=True))) - set(changed))
    seconds = known_seconds({*changed, *related})
    quick, left, slow = [], PUSH_SECONDS, []
    for name in sorted(seconds.keys() & set(changed), key=lambda n: (seconds[n], n)):
        (quick if seconds[name] <= left else slow).append(name)
        left -= seconds[name]
    left, fits = PUSH_SECONDS - sum(seconds[name] for name in quick), {}
    for name in sorted(seconds.keys() & set(related), key=lambda n: (seconds[n], n)):
        left -= seconds[name]
        if left >= 0:
            fits[name] = seconds[name]
    return quick, [name for name in changed if name not in seconds], slow, fits, len(related) - len(fits)


def _prepare(uv, export, execute, env):
    """Make an exported tree ready to test: indexed, installed in its own venv, resources built."""
    for cmd in (
        ("git", "init", "--quiet"),
        ("git", "add", "--all"),
        (uv, "venv", "--quiet", "--python", "3.11", ".venv"),
        (uv, "pip", "install", "--quiet", "--python", ".venv/bin/python", "-e", ".[dev]"),
        (".venv/bin/python", "tests/prepare_resources.py", "--disposable-checkout", str(export)),
    ):
        execute(cmd, cwd=export, check=True, env=env)


def _noter(export):
    """Where NOTER goes: in the export's own Python, so no test sees another file in the tree."""
    return export / ".venv/lib/python3.11/site-packages/claudlobby_noter.py"


def failed_tests(export):
    """The node ids seen to fail in this export; a file that could not be read has its name alone."""
    try:
        return sorted(set(_noter(export).with_suffix(".failed").read_text(encoding="utf-8").splitlines()))
    except FileNotFoundError:
        return []


def unloaded(export):
    """The test files (or classes) seen not to load in this export, each with all pytest said of
    it, without what differs from one tree or run to the next: the tree's path and addresses."""
    try:
        lines = _noter(export).with_suffix(".unloaded").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    here = re.compile("(?:%s|%s)/|(?<= at )0x[0-9a-f]+" % (re.escape(str(export.resolve())), re.escape(str(export))))
    return dict(sorted((name, here.sub("", said)) for name, said in map(json.loads, lines)))


def _in_a_line(said):
    """The line of a load error that names what is wrong."""
    lines = [line.strip() for line in said.splitlines() if line.strip()]
    errors = [line[1:].strip() for line in lines if line.startswith("E ")]
    named = [line for line in errors if re.match(r"[\w.]+(?:Error|Exception|Exit)\b", line)]
    return (named[-1:] or errors[:1] or lines[:1] or ["no reason given"])[0]


def run_tests(export, args, limit, execute, env, **options):
    """Run pytest for at most LIMIT seconds. Its exit code, never negative (a killed pytest),
    or None when it ran out of time. failed_tests has what it saw fail, however it ended."""
    noter = _noter(export)
    noter.parent.mkdir(parents=True, exist_ok=True)
    noter.write_text(NOTER, encoding="utf-8")
    try:
        code = execute([".venv/bin/python", "-m", "pytest", "-p", noter.stem, *args], cwd=export, env=env, limit=max(1, limit),
                       **options).returncode
    except subprocess.TimeoutExpired:
        return None
    return code if code >= 0 else 128 - code


def _export_commit(ref, dest, execute):
    """Write the files of a commit of this repository to a new directory."""
    dest.mkdir(parents=True)
    execute(["bash", "-c", 'set -o pipefail; git -C "$1" archive "$2" | tar -x -C "$3"', "_", str(REPO), ref, str(dest)],
            cwd=dest, check=True)


def _on_the_base(ref, node):
    """Whether REF has this test, by its function's and class's names; one this branch adds can't fail there."""
    name, *names = node.split("[")[0].split("::")
    shown = subprocess.run(["git", "-C", str(REPO), "show", f"{ref}:{name}"], capture_output=True, text=True, encoding="utf-8")
    return shown.returncode == 0 and all(re.search(rf"\b(?:def|class) {test}\b", shown.stdout) for test in names)


class Base:
    """The base branch's own tree, made when a failure first asks for it."""

    def __init__(self, ref, uv, run, env, execute, build_env):
        self.ref, self.uv, self.run, self.execute, self.build_env = ref, uv, run, execute, build_env
        self.export, self.made = run / "base", None
        self.unknown = []  # what was asked of it and not answered
        self.env = dict(env, PATH=env["PATH"].replace(str(run / "export"), str(self.export)))

    def pytest(self, args, seconds, **options):
        """run_tests on this tree; None also when the tree can't be made in that time."""
        ends = time.monotonic() + seconds

        def step(cmd, **how):
            return self.execute(cmd, limit=max(1, ends - time.monotonic()), **how)

        if self.made is None:
            self.made = False  # tried once
            with contextlib.suppress(subprocess.CalledProcessError, subprocess.TimeoutExpired):
                _export_commit(self.ref, self.export, step)
                _prepare(self.uv, self.export, step, self.build_env)
                self.made = True
        if not self.made:
            return None
        return run_tests(self.export, ["-q", "--no-header", "-r", "N", "--continue-on-collection-errors", *KEEP_LESS, *args],
                         ends - time.monotonic(), self.execute, self.env, **options)

    def ask(self, nodes):
        names = nodes if len(nodes) <= 20 else sorted({node.split("::")[0] for node in nodes})
        return f"To see if {self.ref} fails them too: python3 bin/test-local.py --on {self.ref} {shlex.join(names)}"


def not_loading_there_either(base, broken, seconds):
    """Of the test files that do not load, those that do not load on the base branch either, with
    the very same error: they are not this branch's doing."""
    there = [name for name in broken if _on_the_base(base.ref, name)]
    if not there:
        return []
    if seconds < 20:
        print(f"test-local: {base.ask(there)}")
        base.unknown += there
        return []
    # Its output would repeat errors already shown.
    if base.pytest(["--collect-only", *there], seconds, stdout=subprocess.DEVNULL) not in (0, 1, 2):
        print(f"  Nothing is known about {base.ref}. {base.ask(there)}")
        base.unknown += there
        return []
    theirs = unloaded(base.export)
    same = [name for name in there if theirs.get(name) == broken[name]]
    for name in there:
        print(f"  {name} " + (f"does not load on {base.ref} either, with the same error. "
                              f"No test of {name.split('::')[0]} ran, apart from its pins." if name in same else
                              f"does not load on {base.ref} either, but the error is another one: look at this branch." if name in theirs else
                              f"loads on {base.ref}: look at this branch."))
    return same


def say_what_the_base_fails(base, failed, seconds):
    """Run the failed tests on the base branch and say which fail there too: those are not this
    branch's doing, and are returned. With too little time left, say how to ask instead."""
    there = [node for node in failed if _on_the_base(base.ref, node)]
    if not there:
        return []
    if seconds < 20 or len(there) > 20 and not COMMITTED_ONLY:
        print(f"test-local: {base.ask(there)}")
        base.unknown += there
        return []
    if there[20:]:  # one certain finding is enough, and too many would leave no answer in time
        print(f"  {len(there) - 20} more failed. {base.ask(there[20:])}")
        base.unknown += there[20:]
        there = there[:20]
    print(f"test-local: running {len(there)} failed test(s) on {base.ref} too", flush=True)
    # Whole tests: for a case it doesn't have, pytest would run nothing at all.
    rc = base.pytest(["--tb=no", *dict.fromkeys(node.split("[")[0] for node in there)], seconds)
    seen = failed_tests(base.export)
    both = [node for node in there if node in seen or node.split("::")[0] in seen]
    for node in both:
        print(f"  fails on {base.ref} too: {node}")
    rest = [node for node in there if node not in both]
    if rest and rc in (0, 1):  # it ran them all
        print(f"  {len(rest)} of them passed there: look at this branch first.")
    elif rest:
        base.unknown += rest
        print(f"  Nothing is known about {base.ref} for the other {len(rest)}: they did not all run there. {base.ask(rest)}")
    return both


def push_text(base, body, branch=None):
    """The part of --push that runs no test: says what it found, True when nothing is wrong."""
    if subprocess.run(["git", "-C", str(REPO), "rev-parse", "-q", "--verify", f"origin/{base}^{{commit}}"],
                      stdout=subprocess.DEVNULL).returncode:
        raise FileNotFoundError(f"there is no origin/{base} here. Fetch it: git fetch origin {base}:refs/remotes/origin/{base}")
    print(f"test-local: comparing the last commit with origin/{base}, as of your last fetch", flush=True)
    if _git("status", "--porcelain"):
        print("  note: there are uncommitted changes. " + ("They are not part of this check." if COMMITTED_ONLY else
              "The tests below include them; the changelog, content and description checks don't."))
    if subprocess.run(["git", "-C", str(REPO), "merge-base", "--is-ancestor", f"origin/{base}", "HEAD"]).returncode:
        print(f"  note: origin/{base} has commits this branch lacks. GitHub tests the two together, so merge it in first.")
    found = {"Changelog fragment": changelog_problems(base, body, branch), "content-check": content_problems(base)}
    if body is not None:
        found["Rollout check"] = body_problems(base, body)
    for check, problems in found.items():
        print(f"  {check}: {'would fail' if problems else 'would pass'}")
        for problem in problems:
            print(textwrap.indent(problem, "    "))
    for name in new_skips(base):
        print(f"  note: {name} gains a skip. GitHub counts skips on Linux and on macOS: see SKIP_CEILINGS in tests/ci_shards.py.")
    unsought = [name for name in changed_files(base, deleted=True) if _called(name) in COMMON_NAMES]
    if unsought:
        print(f"  note: too many tests could belong to these, so none was looked up: {', '.join(unsought)}")
    for name in changed_test_files(base):
        if ELSEWHERE.search((REPO / name).read_text(encoding="utf-8")):
            print(f"  note: {name} holds harness or quarantine tests. Those are not run here.")
    sys.stdout.flush()
    return not any(found.values())


def _terminate(signum, _frame):
    raise SystemExit(128 + signum)  # so the finally below still removes the export


def _end_group(group, limit=5):
    """Kill what is left of a group whose leader has ended, until nothing is. What the leader
    started can end after it, and on macOS one signal can miss a process that is just being
    started. A process that ended and is not collected yet is a PermissionError on macOS and
    still takes the signal on Linux, until the system collects it. One that cannot end must not
    hold this command for ever."""
    deadline = time.monotonic() + limit
    with contextlib.suppress(ProcessLookupError, PermissionError):
        while time.monotonic() < deadline:
            os.killpg(group, signal.SIGKILL)
            time.sleep(0.01)


def _run_whole_group(cmd, check=False, limit=None, **options):
    """subprocess.run for --pins. Stopped, it also stops what the command started, which
    would otherwise go on writing into the directory being removed. After `limit` seconds it
    does the same and raises TimeoutExpired."""
    with subprocess.Popen(cmd, start_new_session=True, **options) as child:
        try:
            code = child.wait(limit)
        except BaseException:
            with contextlib.suppress(ProcessLookupError, PermissionError):  # already gone
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            _end_group(child.pid)
            raise
    if check and code:
        raise subprocess.CalledProcessError(code, cmd)
    return subprocess.CompletedProcess(cmd, code)


def _names_tests(arg):
    """True for a test path or node id (tests/test_x.py, tests/test_x.py::test_y)."""
    return not arg.startswith("-") and (REPO / arg.split("::")[0]).exists()


def main(argv):
    ref = None
    if argv[:1] == ["--on"]:
        if {"--push", "--pins"} & set(argv) or not any(a.startswith("tests/") for a in argv[2:]):
            print("test-local: --on needs a commit and the path of a test, and no --push or --pins", file=sys.stderr)
            return 4
        ref, argv = argv[1], argv[2:]
    started = time.monotonic()
    push = "--push" in argv
    if push and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)  # so that its lines stay between pytest's
    pins = push or "--pins" in argv
    text_holds, quick, new, slow, related, more = True, [], [], [], {}, 0
    if push:
        options = argparse.ArgumentParser(prog="test-local.py")
        options.add_argument("--push", action="store_true")
        options.add_argument("--base", default="main")
        options.add_argument("--body", type=Path)
        how_long = options.add_mutually_exclusive_group()
        how_long.add_argument("--hook", action="store_true")
        how_long.add_argument("--limit", type=int, metavar="SECONDS",
                              help=f"stop the tests SECONDS after the start, not {PUSH_LIMIT}; not with --hook")
        options.add_argument("--branch", help="its name on GitHub, when this checkout calls it otherwise")
        asked = options.parse_args(argv)
        if asked.limit is not None and asked.limit < 1:
            options.error("--limit takes 1 second or more")
        push_limit = PUSH_LIMIT if asked.limit is None else asked.limit
        global COMMITTED_ONLY
        COMMITTED_ONLY = asked.hook
        try:
            text_holds = push_text(asked.base, asked.body and asked.body.read_text(encoding="utf-8"), asked.branch)
            if asked.hook and not text_holds:  # it is refused anyway: say so at once
                print("test-local: not ready to push: see above.")
                return REFUSED
            quick, new, slow, related, more = quick_test_files(asked.base)
        except (OSError, subprocess.CalledProcessError) as error:
            print(f"test-local: {error}", file=sys.stderr)
            return 3
    elif pins and argv != ["--pins"]:
        print("test-local: --pins takes no other argument", file=sys.stderr)
        return 4  # pytest's usage error
    named = ref is not None or any(_names_tests(a) for a in argv) and not push
    changed = [] if named or pins else changed_test_files()
    if pins:
        argv = ["-q", "-m", "pin", *pinned_test_files()]
        if len(argv) == 3:
            print("test-local: found no test marked `pin`, so nothing was checked.", file=sys.stderr)
            return 5
        if push:  # load every test file, not only those with a pin: one that no longer loads then shows
            argv = ["-q", "-rEf", "-m", "pin", "--continue-on-collection-errors", "tests"]
    elif not named and not changed:
        print("test-local: no changed test files; name the tests to run. CI runs the full suite.")
        return 5  # pytest's "nothing collected": not evidence (test-suite.md)
    args = [*argv, *changed]
    uv = shutil.which("uv")
    if uv is None:
        print("test-local: needs uv (https://docs.astral.sh/uv/)", file=sys.stderr)
        return 2
    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGHUP, _terminate)
    shared = os.environ.get("CLAUDLOBBY_TEST_TMPDIR") or "/tmp"
    run = Path(tempfile.mkdtemp(prefix="tl-", dir=shared))
    print(f"test-local: working in {run} (removed when done)", flush=True)
    try:
        for _key, name in _SCRATCH:
            (run / "scratch" / name).mkdir(parents=True)
        execute, step_env = subprocess.run, None
        if pins:  # the build writes to TMPDIR too, and a stopped build leaves its files
            execute, step_env = _run_whole_group, dict(os.environ, TMPDIR=str(run / "scratch" / "tmp"))
        export = run / "export"
        if ref or COMMITTED_ONLY and push:
            _export_commit(ref or "HEAD", export, execute)
        else:
            export = export_working_tree(REPO, export)

        _prepare(uv, export, execute, step_env)
        env = dict(
            os.environ,
            PLANE_EMIT_DISABLED="1",
            CLAUDLOBBY_TEST_TMPDIR=str(run) if pins else shared,
            PATH=f"{export / '.venv' / 'bin'}{os.pathsep}{os.environ['PATH']}",
        )
        # Agents' shells often set this and GitHub doesn't: a test can depend on the files it keeps away.
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        def left():
            return push_limit - (time.monotonic() - started)

        def left_to_compare():
            if free < PUSH_DISK:
                return 0  # a second tree would take disk too
            return left() + (HOOK_LIMIT - PUSH_LIMIT if asked.hook else 0)

        for key, name in _SCRATCH:
            env[key] = str(run / "scratch" / name)

        def part_of_push(*tests, limit=None):
            before = failed_tests(export)
            code = run_tests(export, [*tests, *KEEP_LESS], left() if limit is None else limit, execute, env)
            failed = [node for node in failed_tests(export) if node not in before]
            if code is None:  # pytest had no time to name them, or to end its line
                print(flush=True)
                for node in failed:
                    print(f"  failed: {node}", flush=True)
            # Stopped at its first failure, pytest says 2 when it runs several at a time.
            return 1 if failed and (code is None or code == 2 and "-x" in tests) else code, code is None

        cut = False  # stopped at the time limit
        if push:
            rc, cut = part_of_push(*args)
        else:
            rc = execute([".venv/bin/python", "-m", "pytest", *args], cwd=export, env=env).returncode
        if pins:
            result = {
                0: "every pinned list that ran holds",
                1: "a pinned list did not hold, or a test file did not load; the failed-test files named above are removed",
                None: "the pinned lists did NOT finish in time",
            }.get(None if cut else rc, f"the check did not finish (exit {rc})")
            print(
                f"test-local: {result}. Not covered: {PINS_LEFT_OUT[0]} ({PINS_LEFT_OUT[1]}). CI runs the full suite."
                + (" To run the pinned lists alone: python3 bin/test-local.py --pins" if cut else ""),
                flush=True,
            )
            if not push:
                return rc
            rc = 0 if rc is None else rc  # cut with no failure seen: unfinished, not failed
            free = shutil.disk_usage(shared).free // 10**6
            base = Base(f"origin/{asked.base}", uv, run, env, execute, step_env)
            broken = unloaded(export)
            if broken:
                print(f"test-local: {len(broken)} test file(s) do NOT load:")
                for node, said in broken.items():
                    print(f"  {node}: {_in_a_line(said)}")
                # They would only fail again below.
                files = {node.split("::")[0] for node in broken}
                quick, new, slow = ([name for name in names if name not in files] for names in (quick, new, slow))
                related = {name: seconds for name, seconds in related.items() if name not in files}
            only_loading = rc == 1 and not cut and failed_tests(export) == list(broken)  # and it ran all the others
            options = ["-q", "-n", "2", "--no-header", "-rfE", "-m", "not pin and not quarantine and not harness"]
            unfinished, codes, theirs = cut, [0], []
            if free < PUSH_DISK:
                print(f"test-local: only {free} MB of disk is free, less than {PUSH_DISK}, so past loading, only the pinned lists ran.")
                unfinished = cut or bool(quick or new)
                if quick or new:
                    print(f"  Changed and NOT run. Run them: python3 bin/test-local.py {shlex.join([*quick, *new])}")
                quick = new = []
            if quick:
                code, cut = part_of_push(*options, *quick)
                if cut:
                    print(f"  Quick tests NOT finished. Run them: python3 bin/test-local.py {shlex.join(quick)}")
                    unfinished = True
                codes.append(code or 0)
                print(f"test-local: started {len(quick)} changed test file(s) known to be quick.", flush=True)
            if new:
                code, limit = None, left() * (NEW_SHARE if related else 1)
                if limit >= 5:
                    print(f"test-local: running {len(new)} changed test file(s) that were never timed, for up to {limit:.0f} s, "
                          "to the first failure", flush=True)
                    code, _ = part_of_push(*options, "-x", *new, limit=limit)
                    codes.append(code or 0)
                if code not in (0, 5):  # cut off, or stopped at a failure
                    unfinished = True
                    print(f"  New and NOT finished. Run them: python3 bin/test-local.py {shlex.join(new)}")
            if related:
                # Two workers, less what starting pytest takes.
                fits, room = [], (left() - 8) * 1.5 if free >= PUSH_DISK else 0
                for name, seconds in related.items():
                    room -= seconds + 0.1  # and loading the file
                    if room >= 0:
                        fits.append(name)
                if fits:
                    code, cut = part_of_push(*options, *fits)
                    codes.append(code or 0)
                    print(f"test-local: started {len(fits)} quick test file(s) that name a changed file.", flush=True)
                    if cut:
                        unfinished = True
                        print(f"  NOT finished. Run them: python3 bin/test-local.py {shlex.join(fits)}")
                if len(fits) < len(related):
                    unfinished = True
                    print(f"  {len(related) - len(fits)} more quick one(s) were NOT run, for want of time or disk. "
                          f"Run them: python3 bin/test-local.py {shlex.join(name for name in related if name not in fits)}")
            # After the quick tests, so that a fault of the base branch takes none of their time.
            if broken:
                theirs = not_loading_there_either(base, broken, left_to_compare())
                unfinished = True
                if set(theirs) == set(broken) and only_loading:
                    rc = 0
            codes.append(rc)
            rc = max(rc, *(0 if code == 5 else code for code in codes))  # 5: every test there is a pin, or runs elsewhere
            if slow:
                code = None
                if rc == 0 and left() >= 5 and free >= PUSH_DISK:
                    print(f"test-local: running {len(slow)} changed test file(s) known to be slow, for up to {left():.0f} s, "
                          "to the first failure", flush=True)
                    code, _ = part_of_push(*options, "-x", *slow)
                    rc = 0 if code in (None, 5) else code
                    codes.append(rc)
                if code not in (0, 5):
                    unfinished = True
                    print(f"  Changed and NOT finished. Run them: python3 bin/test-local.py {shlex.join(slow)}")
            if more:
                print(f"  {more} other test file(s) that name a changed file were not run: "
                      f"they don't fit in {PUSH_SECONDS} s of quick tests, or were never timed.")
            failed = [node for node in failed_tests(export) if node not in broken]
            if rc and failed:
                theirs = theirs + say_what_the_base_fails(base, failed, left_to_compare())
            if unfinished and not _noter(export).with_suffix(".ran").exists():
                print("test-local: no test ran to its end, so no test has checked this change.")
            if asked.hook:
                if {*failed, *broken} - {*theirs, *base.unknown}:
                    print("test-local: not ready to push: see above.")
                    return REFUSED
                crashed = [code for code in codes if code not in (0, 1, 5)]
                if crashed or 1 in codes and not (failed or broken or unfinished):
                    print(f"test-local: a part of the check broke off (exit {(crashed or [1])[0]}), and what ran found nothing.")
                    return 3
                if base.unknown:
                    print(f"test-local: some tests failed, and it is not known whether {base.ref} fails them too. They are named above.")
                    return UNFINISHED
                if unfinished:
                    print("test-local: nothing found in what ran. The tests named above did not all run.")
                    return UNFINISHED
                rc = 0  # what fails does on the base branch too: named above
            if rc == 0 and not text_holds:
                rc = 1
            print("test-local: " + ("not ready to push: see above." if rc else
                                    "nothing found in what ran. The tests named above did not all run." if unfinished else
                                    f"nothing new found: origin/{asked.base} fails the tests named above too." if theirs else
                                    "nothing found. Push it."))
            return rc
        ran = f"{len(changed)} changed file(s)" if changed else f"{len(argv)} argument(s)"
        print(
            f"test-local: ran {ran}: {' '.join(args)}; exit {rc}. "
            "CI runs the full suite."
        )
        return rc
    except subprocess.CalledProcessError as exc:
        print(f"test-local: setup step failed (exit {exc.returncode}): {exc.cmd}", file=sys.stderr)
        return 3
    finally:
        for stop in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(stop, signal.SIG_IGN)  # a second Ctrl-C must not stop the removal
        shutil.rmtree(run, ignore_errors=True)
        if run.exists():
            print(f"test-local: could not remove all of {run}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
