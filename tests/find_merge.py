"""Find the merge that turned a Linux run of main red: main's runs are an hour apart, so one can hold many.

Runs only the tests that failed there, on the last commit with a green run and then on each merge
after it, oldest first, until each has failed once. Then it runs them on that merge and the one before
it again, so that a test that fails now and then blames nobody. `.github/workflows/find-merge.yml` starts it:

    gh workflow run find-merge.yml --ref main -f run=<id of the red run>
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from tests import ci_shards, main_runs  # noqa: E402


def failed_in(shard):
    """The ids of the tests that failed in one shard, or None when it ended before its tests did."""
    if not (shard / "collected.txt").is_file() or not (shard / "pytest-results.xml").is_file():
        return None
    nodes = {ci_shards.junit_key(node): node for node in (shard / "collected.txt").read_text(encoding="utf-8").splitlines()}
    return {nodes[key] for key, outcome, _why in ci_shards.read_report(shard / "pytest-results.xml")
            if outcome == "failed" and key in nodes}


def find(tests, commits, run, name):
    """What to say of each test, as soon as it is known. `commits` begins with the last green one. `run(tests, commit)`
    gives those that fail there, or None when they could not run there."""
    left, before, unknown = list(tests), None, False
    for commit in commits:
        failed = run(left, commit) if left else ()
        if failed is None:
            unknown = True
            yield f"- The tests could not run on {name(commit)}, so a merge blamed below may stand for this one."
            continue
        if found := [test for test in left if test in failed]:
            left = [test for test in left if test not in failed]
            if commit == commits[0]:
                yield from (f"- `{test}` fails on {name(commit)} too, whose run was green: it does not always fail, or "
                            "something outside changed." for test in found)
            elif before is None:
                yield from (f"- `{test}` fails on {name(commit)}, and on no commit before it could it run." for test in found)
            else:
                again, earlier = run(found, commit), run(found, before)
                for test in found:
                    if again is None or earlier is None:
                        yield f"- `{test}` failed on {name(commit)} first. The second look at it could not run."
                    elif test in again and test not in earlier:
                        yield f"- `{test}` fails since {name(commit)}"
                    else:
                        yield f"- `{test}` failed on {name(commit)}, but not every time: it does not always fail."
        before = commit
    yield from (f"- `{test}` failed on none of these commits this time, " + (
        "where it could run." if unknown else "so it does not always fail.") for test in left)


def run_on(tests, commit):
    """Those of these tests that fail on this commit, in a checkout and a venv of its own, or None when they could
    not run. A test that is not there yet does not fail."""
    print(f"Running {len(tests)} test(s) on {commit}.", flush=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as made:
        root, python = Path(made) / "repo", ".venv/bin/python"
        env = {**os.environ, "PLANE_EMIT_DISABLED": "1", "PATH": f"{root}/.venv/bin:{os.environ['PATH']}"}
        env.pop("GH_TOKEN", None)  # no test has one in test.yml either
        for key, folder in (("HOME", "home"), ("TMPDIR", "tmp"), ("XDG_CONFIG_HOME", "config"), ("XDG_CACHE_HOME", "cache"),
                            ("XDG_STATE_HOME", "state"), ("XDG_DATA_HOME", "data")):
            env[key] = str(Path(made) / folder)
            Path(env[key]).mkdir()

        def step(*command, **options):
            return subprocess.run(command, cwd=root, env=env, **options)

        subprocess.run(["git", "clone", "-q", "--no-checkout", str(REPO), str(root)], check=True)
        step("git", "checkout", "-q", commit, check=True)
        try:
            step(sys.executable, "-m", "venv", ".venv", check=True)
            step(python, "-m", "pip", "install", "-q", "-e", ".[dev]", check=True)
            step(python, "tests/prepare_resources.py", "--disposable-checkout", str(root), check=True)
        except subprocess.CalledProcessError:
            return None
        files = [name for name in sorted({test.split("::")[0] for test in tests}) if (root / name).is_file()]
        if not files:
            return set()
        listed = step(python, "-m", "pytest", "--collect-only", "--verbosity=-1", *files, stdout=subprocess.PIPE, text=True)
        if listed.returncode not in (0, 5):  # 5: these files hold no test
            return None
        here = [test for test in tests if test in listed.stdout.splitlines()]
        if not here:
            return set()
        (root / "collected.txt").write_text("".join(f"{test}\n" for test in here), encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="pt.", dir="/tmp", ignore_cleanup_errors=True) as base:
            done = step(python, "-m", "pytest", "-v", "--basetemp", f"{base}/t", "--junitxml=pytest-results.xml", *here)
        return failed_in(root) if done.returncode in (0, 1) else None


def main(run_id):
    hub = main_runs.GitHub(os.environ["GITHUB_REPOSITORY"])

    def git(*command):
        return subprocess.run(["git", *command], cwd=REPO, check=True, stdout=subprocess.PIPE, text=True).stdout

    def tell(line):
        print(line, flush=True)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(line + "\n")

    red = hub.run(run_id)["head_sha"]
    with tempfile.TemporaryDirectory() as results:
        subprocess.run(["gh", "run", "download", str(run_id), "-p", "pytest-*-shard-*", "-D", results], check=True)
        tests = sorted(set().union(*(failed_in(shard) or () for shard in Path(results).iterdir())))
    if not tests:
        sys.exit("No failed test is recorded in this run: read its log.")
    main_line = git("rev-list", "--first-parent", red).split()
    green = {run["head_sha"] for run in hub.runs() if run["event"] != "push" and run["conclusion"] == "success"}
    last = next((at for at, commit in enumerate(main_line) if commit in green), None)
    if last is None:
        sys.exit("No commit before this run's has a green run.")
    commits = main_line[last::-1]
    tell(f"{len(tests)} failed test(s) on {len(commits)} commit(s), from the last one with a green run on:")
    for line in find(tests, commits, run_on, lambda commit: " ".join(git("show", "-s", "--format=%h %s (%b)", commit).split())):
        tell(line)


if __name__ == "__main__":
    main(int(sys.argv[1]))
