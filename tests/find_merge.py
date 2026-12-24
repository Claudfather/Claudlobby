"""Find the merge that turned a Linux run of main red: main's runs are an hour apart, so one can hold many.

Runs only the tests that failed there, on the last commit with a green run and then on each merge
after it, oldest first, until each has failed once. `.github/workflows/find-merge.yml` starts it:

    gh workflow run find-merge.yml --ref main -f run=<id of the red run>
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from tests import ci_shards  # noqa: E402


def failed_in(shard):
    """The ids of the tests that failed in one shard. None when it ended before its tests did."""
    if not (shard / "collected.txt").is_file() or not (shard / "pytest-results.xml").is_file():
        return set()
    nodes = {ci_shards.junit_key(node): node for node in (shard / "collected.txt").read_text(encoding="utf-8").splitlines()}
    return {nodes[key] for key, outcome, _why in ci_shards.read_report(shard / "pytest-results.xml")
            if outcome == "failed" and key in nodes}


def find(tests, commits, run):
    """For each test the first of these commits it fails on, or none. `run(tests, commit)` gives those that fail there."""
    first = {}
    for commit in commits:
        if left := [test for test in tests if test not in first]:
            first |= dict.fromkeys(run(left, commit), commit)
    return first


def said(tests, first, commits, name):
    for test in tests:
        if test not in first:
            yield f"- `{test}` failed on none of these merges this time, so it does not always fail."
        elif first[test] == commits[0]:
            yield f"- `{test}` fails on {name(commits[0])} too, whose run was green: it does not always fail, or something outside changed."
        else:
            yield f"- `{test}` fails since {name(first[test])}"


def run_on(tests, commit):
    """Those of these tests that fail on this commit, in a checkout and a venv of its own. One that is not there does not fail."""
    print(f"Running {len(tests)} test(s) on {commit}.", flush=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as made:
        root, python = Path(made) / "repo", ".venv/bin/python"

        def step(*command, **options):
            return subprocess.run(command, cwd=root, env=env, **options)

        env = {**os.environ, "PLANE_EMIT_DISABLED": "1", "PATH": f"{root}/.venv/bin:{os.environ['PATH']}"}
        for key, folder in (("HOME", "home"), ("TMPDIR", "tmp"), ("XDG_CONFIG_HOME", "config"), ("XDG_CACHE_HOME", "cache"),
                            ("XDG_STATE_HOME", "state"), ("XDG_DATA_HOME", "data")):
            env[key] = str(Path(made) / folder)
            Path(env[key]).mkdir()
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(REPO), str(root)], check=True)
        step("git", "checkout", "-q", commit, check=True)
        step(sys.executable, "-m", "venv", ".venv", check=True)
        step(python, "-m", "pip", "install", "-q", "-e", ".[dev]", check=True)
        step(python, "tests/prepare_resources.py", "--disposable-checkout", str(root), check=True)
        files = [name for name in sorted({test.split("::")[0] for test in tests}) if (root / name).is_file()]
        if not files:
            return []
        listed = step(python, "-m", "pytest", "--collect-only", "--verbosity=-1", *files, stdout=subprocess.PIPE, text=True).stdout
        here = [test for test in tests if test in listed.splitlines()]
        if not here:
            return []
        (root / "collected.txt").write_text("".join(f"{test}\n" for test in here), encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="pt.", dir="/tmp", ignore_cleanup_errors=True) as base:
            step(python, "-m", "pytest", "-v", "--basetemp", f"{base}/t", "--junitxml=pytest-results.xml", *here)
        return sorted(failed_in(root))


def main(run_id):
    def ask(*command):
        return subprocess.run(command, cwd=REPO, check=True, stdout=subprocess.PIPE, text=True).stdout

    def api(path):
        return json.loads(ask("gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}"))

    red = api(f"runs/{int(run_id)}")["head_sha"]
    with tempfile.TemporaryDirectory() as results:
        ask("gh", "run", "download", str(int(run_id)), "-p", "pytest-*-shard-*", "-D", results)
        tests = sorted(set().union(*map(failed_in, Path(results).iterdir())))
    if not tests:
        sys.exit("No failed test is recorded in this run: read its log.")
    before = ask("git", "rev-list", "--first-parent", red).split()
    green = {run["head_sha"] for run in api("workflows/test.yml/runs?branch=main&event=workflow_dispatch&status=success&per_page=100")["workflow_runs"]}
    last = next((at for at, commit in enumerate(before) if commit in green), None)
    if not last:
        sys.exit("No commit before this run's has a green run.")
    commits = before[last::-1]
    first = find(tests, commits, run_on)
    lines = [f"{len(tests)} failed test(s) on {len(commits)} commits, from the last green run's on:",
             *said(tests, first, commits, lambda commit: ask("git", "show", "-s", "--format=%h %s (%b)", commit).strip().replace("\n", " "))]
    print("\n".join(lines))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        summary.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main(sys.argv[1])
