#!/usr/bin/env python3
"""test-local: run a few core tests the way documentation/test-suite.md asks.

    python3 bin/test-local.py [PYTEST ARGS...]

When ARGS name a test path or node id, runs `pytest ARGS`. Otherwise (no ARGS, or
flags only, such as -q or -x) it adds the test files (tests/**/test_*.py) changed
against origin/main as of your last fetch, committed or not, so it never runs the
whole suite by accident. Run it
unsandboxed (documentation/test-suite.md). Steps: export this working tree to a
fresh directory (tests/fixtures/worktree_export.py), index it, make a Python 3.11
venv with uv (from uv's cache), install '.[dev]' editable, run
tests/prepare_resources.py there, run pytest with a scratch HOME/TMPDIR/XDG tree,
the venv first on PATH and CLAUDLOBBY_TEST_TMPDIR outside the export, then remove
the export and venv, whatever happened. Kept ct-* roots of failed sessions stay in
the shared temp root, bounded by tests/conftest.py (#3102). CI runs the full suite.

Exit codes: pytest's own code is passed through; 2 means uv is missing, 3 a setup
step failed, 5 there was nothing to run. Only 0 and 1 are test results.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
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


def changed_test_files():
    """Test files changed since origin/main's merge base, plus untracked ones."""
    base = _git("merge-base", "origin/main", "HEAD").strip()
    names = (
        _git("diff", "--name-only", "--diff-filter=d", base).splitlines()
        + _git("ls-files", "--others", "--exclude-standard").splitlines()
    )
    return sorted(
        {
            n
            for n in names
            if n.startswith("tests/")
            and Path(n).name.startswith("test_")
            and n.endswith(".py")
            and (REPO / n).is_file()
        }
    )


def _terminate(signum, _frame):
    raise SystemExit(128 + signum)  # so the finally below still removes the export


def _names_tests(arg):
    """True for a test path or node id (tests/test_x.py, tests/test_x.py::test_y)."""
    return not arg.startswith("-") and (REPO / arg.split("::")[0]).exists()


def main(argv):
    named = any(_names_tests(a) for a in argv)
    changed = [] if named else changed_test_files()
    if not named and not changed:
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
        export = export_working_tree(REPO, run / "export")

        def step(*cmd):
            subprocess.run(cmd, cwd=export, check=True)

        step("git", "init", "--quiet")
        step("git", "add", "--all")
        step(uv, "venv", "--quiet", "--python", "3.11", ".venv")
        step(uv, "pip", "install", "--quiet", "--python", ".venv/bin/python", "-e", ".[dev]")
        step(".venv/bin/python", "tests/prepare_resources.py", "--disposable-checkout", str(export))
        env = dict(
            os.environ,
            PLANE_EMIT_DISABLED="1",
            CLAUDLOBBY_TEST_TMPDIR=shared,
            PATH=f"{export / '.venv' / 'bin'}{os.pathsep}{os.environ['PATH']}",
        )
        for key, name in _SCRATCH:
            (run / "scratch" / name).mkdir(parents=True)
            env[key] = str(run / "scratch" / name)
        rc = subprocess.run(
            [".venv/bin/python", "-m", "pytest", *args], cwd=export, env=env
        ).returncode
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
        shutil.rmtree(run, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
