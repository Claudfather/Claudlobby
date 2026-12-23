#!/usr/bin/env python3
"""test-local: run a few core tests the way documentation/test-suite.md asks.

    python3 bin/test-local.py [PYTEST ARGS...]
    python3 bin/test-local.py --push [--base BRANCH] [--body FILE]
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
lines, a list or count to refresh (every `pin` test) and a broken quick test of a changed
file. Changed test files that are new or slow run for as long as its time allows. When a test
fails, it runs that test on the base branch too, and says if it fails there.
Commit first: the first two read the last commit. For a branch that sits on another
unmerged branch, name that one with --base, and open the pull request with the same base.
--body FILE also checks a pull request's description. Tests it leaves out are named or
counted, never passed over in silence.

--on REF runs the named tests on that commit instead of on this working tree.

--pins runs only the tests marked `pin`: exact lists and counts that ordinary changes
have to refresh. It never refreshes one, and finding none is a failure. The files of
--push and --pins, kept test directories included, all go when they end or are stopped.

Exit codes: pytest's own code is passed through; 2 means uv is missing, 3 a setup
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


def _git(*args):
    return subprocess.run(
        ["git", "-C", str(REPO), *args], check=True, stdout=subprocess.PIPE, text=True
    ).stdout


def changed_files(base="main", deleted=False):
    """Files changed since the merge base with origin/BASE, plus untracked ones."""
    since = _git("merge-base", f"origin/{base}", "HEAD").strip()
    keep = [] if deleted else ["--diff-filter=d"]
    return sorted({
        *_git("diff", "--name-only", "--no-renames", *keep, since).splitlines(),
        *_git("ls-files", "--others", "--exclude-standard").splitlines(),
    })


def _is_test_file(name):
    return name.startswith("tests/") and Path(name).name.startswith("test_") and name.endswith(".py")


def changed_test_files(base="main"):
    """The test files among them that still exist."""
    return [n for n in changed_files(base) if _is_test_file(n) and (REPO / n).is_file()]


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
# ones. Two at a time, so they take about half of that.
PUSH_SECONDS = 80
# --push starts nothing it can leave out once this many seconds have passed, and stops it then.
PUSH_LIMIT = 105
SKIP = re.compile(r"^\+.*\b(?:mark\.skip(?:if)?|pytest\.skip|importorskip)\(")


def _load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def changelog_problems(base, body):
    """What the `Changelog fragment` check would say of the last commit, by that check's own code."""
    branch = _git("rev-parse", "--abbrev-ref", "HEAD").strip()
    if branch == "HEAD":
        return ["this checkout is on no branch, and the changelog note is named after the branch"]
    changelog = _load(REPO / "bin" / "changelog.py")
    event = {"pull_request": {"head": {"ref": branch, "sha": _git("rev-parse", "HEAD").strip()},
                              "base": {"ref": base, "sha": f"origin/{base}"}}}
    try:
        problems, _passed = changelog.check(REPO, event, body or "")
    except changelog.Refusal as refusal:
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
    return rules["judge_harness"](body) + rules["judge"](body, changed_files(base, deleted=True))


def new_skips(base):
    """Test files that gain a skip, unless the change also moves the limits."""
    if "tests/ci_shards.py" in changed_files(base):
        return []
    found, name = set(), ""
    for line in _git("diff", "--unified=0", f"origin/{base}...HEAD", "--", "tests").splitlines():
        if line.startswith("+++ "):
            name = line[6:]
        elif SKIP.match(line):
            found.add(name)
    return sorted(found)


def related_test_files(changed):
    """Test files that name a changed file: a Python module by its name, any other by its file
    name. A changed test file counts too, since others import helpers from it."""
    names = {Path(n).stem if n.endswith(".py") else Path(n).name for n in changed
             if not n.startswith(("changelog.d/", "documentation/"))}
    names -= {"__init__", "conftest", "README.md", "CLAUDE.md", "AGENTS.md"}
    if not names:
        return []
    named = re.compile(r"(?<!\w)(?:%s)(?!\w)" % "|".join(map(re.escape, sorted(names))))
    return [n for n in _git("ls-files", "tests").splitlines()
            if _is_test_file(n) and (REPO / n).is_file() and named.search((REPO / n).read_text(encoding="utf-8"))]


def quick_test_files(base):
    """(the changed test files and then the related ones, cheapest first, that fit in
    PUSH_SECONDS; changed ones that do not fit or have no known time; how many related ones do not)."""
    seconds = {}
    for node, taken in json.loads((REPO / ".test_durations").read_text(encoding="utf-8")).items():
        name = node.split("::")[0]
        seconds[name] = seconds.get(name, 0) + taken
    changed = changed_test_files(base)
    related = sorted(set(related_test_files(changed_files(base, deleted=True))) - set(changed))
    fits, left, slow, more = [], PUSH_SECONDS, [], 0
    for name in [*sorted(changed, key=lambda n: seconds.get(n, 0)), *sorted(related, key=lambda n: seconds.get(n, 0))]:
        if name in seconds and seconds[name] <= left:
            fits.append(name)
            left -= seconds[name]
        elif name in changed:
            slow.append(name)
        else:
            more += 1
    return fits, slow, more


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


def failed_tests(export):
    """The node ids pytest kept as failed in this export; a file that could not be read has its name alone."""
    try:
        return sorted(json.loads((export / ".pytest_cache/v/cache/lastfailed").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return []


def _export_commit(ref, dest):
    """Write the files of a commit of this repository to a new directory."""
    dest.mkdir(parents=True)
    subprocess.run(["bash", "-c", 'set -o pipefail; git -C "$1" archive "$2" | tar -x -C "$3"', "_", str(REPO), ref, str(dest)],
                   check=True)


def say_what_the_base_fails(ref, failed, seconds, uv, run, env, execute, build_env):
    """Run the failed tests on the base branch and say which fail there too: those are not this
    branch's doing. With too little time left, say how to ask instead."""
    there = [node for node in failed if subprocess.run(
        ["git", "-C", str(REPO), "cat-file", "-e", f"{ref}:{node.split('::')[0]}"], stderr=subprocess.DEVNULL
    ).returncode == 0]
    if not there:
        return
    ask = f"To see if {ref} fails them too: python3 bin/test-local.py --on {ref} {shlex.join(there[:20])}"
    if seconds < 20 or len(there) > 20:
        print(f"test-local: {ask}")
        return
    print(f"test-local: running {len(there)} failed test(s) on {ref} too", flush=True)
    export, ends = run / "base", time.monotonic() + seconds
    try:
        _export_commit(ref, export)
        _prepare(uv, export, execute, build_env)
        rc = execute([".venv/bin/python", "-m", "pytest", "-q", "--tb=no", "--no-header", "-r", "N", *there], cwd=export,
                     env=dict(env, PATH=env["PATH"].replace(str(run / "export"), str(export))),
                     limit=max(1, ends - time.monotonic())).returncode
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        rc = None
    if rc not in (0, 1):  # 4: one that the base does not have stops them all
        print(f"  that did not finish, so nothing is known about {ref}. {ask}")
        return
    both = failed_tests(export)
    for node in both:
        print(f"  fails on {ref} too: {node}")
    if len(both) < len(there):
        print(f"  {len(there) - len(both)} of them passed there: look at this branch first.")


def push_text(base, body):
    """The part of --push that runs no test: says what it found, True when nothing is wrong."""
    print(f"test-local: comparing the last commit with origin/{base}, as of your last fetch", flush=True)
    if _git("status", "--porcelain"):
        print("  note: there are uncommitted changes. The tests below include them; the changelog and content checks don't.")
    found = {"Changelog fragment": changelog_problems(base, body), "content-check": content_problems(base)}
    if body is not None:
        found["Rollout check"] = body_problems(base, body)
    for check, problems in found.items():
        print(f"  {check}: {'would fail' if problems else 'would pass'}")
        for problem in problems:
            print(textwrap.indent(problem, "    "))
    for name in new_skips(base):
        print(f"  note: {name} gains a skip. GitHub counts skips on Linux and on macOS: see SKIP_CEILINGS in tests/ci_shards.py.")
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
        if len(argv) < 3:
            print("test-local: --on needs a commit and the tests to run", file=sys.stderr)
            return 4
        ref, argv = argv[1], argv[2:]
    started = time.monotonic()
    push = "--push" in argv
    pins = push or "--pins" in argv
    text_holds, quick, slow, more = True, [], [], 0
    if push:
        options = argparse.ArgumentParser(prog="test-local.py")
        options.add_argument("--push", action="store_true")
        options.add_argument("--base", default="main")
        options.add_argument("--body", type=Path)
        asked = options.parse_args(argv)
        try:
            text_holds = push_text(asked.base, asked.body and asked.body.read_text(encoding="utf-8"))
            quick, slow, more = quick_test_files(asked.base)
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
        if ref:
            _export_commit(ref, export)
        else:
            export = export_working_tree(REPO, export)

        _prepare(uv, export, execute, step_env)
        env = dict(
            os.environ,
            PLANE_EMIT_DISABLED="1",
            CLAUDLOBBY_TEST_TMPDIR=str(run) if pins else shared,
            PATH=f"{export / '.venv' / 'bin'}{os.pathsep}{os.environ['PATH']}",
        )
        # A passed test's files go at once, which keeps the disk it needs small.
        keep_less = ["-o", "tmp_path_retention_policy=failed"] if push else []
        for key, name in _SCRATCH:
            env[key] = str(run / "scratch" / name)
        rc = execute(
            [".venv/bin/python", "-m", "pytest", *args, *keep_less], cwd=export, env=env
        ).returncode
        if pins:
            result = {
                0: "every pinned list that ran holds",
                1: "a pinned list did not hold; the failed-test files named above are removed",
            }.get(rc, f"the check did not finish (exit {rc})")
            print(
                f"test-local: {result}. Not covered: {PINS_LEFT_OUT[0]} ({PINS_LEFT_OUT[1]}). CI runs the full suite.",
                flush=True,
            )
            if not push:
                return rc
            pytest = [".venv/bin/python", "-m", "pytest", "-q", "-n", "2", "--no-header", "-rfE",
                      "-m", "not pin and not quarantine and not harness", *keep_less]
            if quick:
                quick_rc = execute([*pytest, *quick], cwd=export, env=env).returncode
                rc = max(rc, 0 if quick_rc == 5 else quick_rc)  # 5: every test there is a pin
            print(f"test-local: ran the pinned lists and {len(quick)} quick test file(s) of what changed.", flush=True)
            if slow:
                left, slow_rc = PUSH_LIMIT - (time.monotonic() - started), None
                if rc == 0 and left >= 5:
                    print(f"test-local: running {len(slow)} changed test file(s) that are new or slow, for up to {left:.0f} s, "
                          "to the first failure", flush=True)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        slow_rc = execute([*pytest, "-x", *slow], cwd=export, env=env, limit=left).returncode
                        # Stopped at its first failure, pytest says 2 when it runs several at a time.
                        rc = {5: 0, 2: 1 if failed_tests(export) else 2}.get(slow_rc, slow_rc)
                if slow_rc is None:
                    print(f"  Changed and NOT finished. Run them: python3 bin/test-local.py {' '.join(slow)}")
            if more:
                print(f"  {more} slower test file(s) that name a changed file were not run.")
            failed = failed_tests(export)
            if rc == 1 and failed:
                say_what_the_base_fails(f"origin/{asked.base}", failed, PUSH_LIMIT - (time.monotonic() - started),
                                        uv, run, env, execute, step_env)
            if rc == 0 and not text_holds:
                rc = 1
            print("test-local: " + ("nothing found. Push it." if rc == 0 else "not ready to push: see above."))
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
