#!/usr/bin/env python3
"""push-hook: run `test-local.py --push` by itself before each push to Claudfather/Claudlobby.

    python3 bin/push-hook.py install      for every worktree of this clone
    python3 bin/push-hook.py remove

Git then runs this file from the checkout that pushes. It refuses a push only for something the
pushed commit does wrong. When it can't do its work, it says so in one line and lets the push
through: no Python or uv, under 2 GB of free disk, a crash, or too little time (it takes three
minutes at most). A fault the base branch has too, or may have, is named and refuses nothing.

Not checked: main, a deleted branch, a tag, branches under measure/ and tmp/, a commit that
already passed, one the base branch has, one that isn't checked out here, and pushes to another
repository. Git runs this for `git push --dry-run` too.

    git push --no-verify                              skips it once
    git config branch.NAME.pushBase LOWER-BRANCH      for a branch that sits on an unmerged one
    git config branch.NAME.pushBody FILE              the pull request's description, when it has
                                                      a `Changelog: none` line
"""

import contextlib
import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OURS = "# Made by Claudlobby's bin/push-hook.py"
# In shell, so that it also works where there is no Python, or a branch from before this file.
# Without the trap, `git push | head` could end it with a signal, which git takes for a refusal.
HOOK = f"""#!/bin/sh
{OURS}, which also removes it: python3 bin/push-hook.py remove
trap '' PIPE
if [ ! -f bin/push-hook.py ]; then echo "push-hook: this branch has no bin/push-hook.py, so the push goes unchecked." >&2; exit 0; fi
if ! command -v python3 >/dev/null; then echo "push-hook: found no python3, so the push goes unchecked." >&2; exit 0; fi
python3 bin/push-hook.py run "$@"
code=$?
[ $code -eq 10 ] && exit 1
[ $code -eq 0 ] || echo "push-hook: the check broke (exit $code), so the push goes unchecked." >&2
exit 0
"""
REFUSED, UNFINISHED = 10, 11  # the same as in test-local.py
LIMIT, GRACE = 165, 15  # seconds: for the check, and then for it to remove its files
DISK = 2000  # MB
TARGET = re.compile(r"[:/]Claudfather/Claudlobby(?:\.git)?/?$", re.I)
UNCHECKED = ("measure/", "tmp/")
REMEMBER = 30 * 86400  # seconds


def git(*args):
    done = subprocess.run(["git", "-C", str(REPO), *args], stdout=subprocess.PIPE, text=True)
    return done.stdout.strip() if done.returncode == 0 else ""


def common_dir():
    return Path(REPO, git("rev-parse", "--git-common-dir")).resolve()


def hook_path():
    return Path(REPO, git("rev-parse", "--git-path", "hooks")).resolve() / "pre-push"


def is_other(hook):
    """Whether a hook is there that this file did not make."""
    try:
        return OURS not in hook.read_text(errors="replace")
    except OSError:  # nothing there, or a link that leads nowhere
        return os.path.lexists(hook)


def install():
    hook = hook_path()
    if not git("rev-parse", "--git-dir"):
        print(f"push-hook: {REPO} is no git checkout. Nothing installed.")
        return 1
    if not hook.is_relative_to(common_dir()):
        print(f"push-hook: git takes this clone's hooks from {hook.parent}, which other repositories may use too. Nothing installed.")
        return 1
    if is_other(hook):
        print(f"push-hook: {hook} is another hook. It is left alone, and nothing is installed.")
        return 1
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(HOOK)
    hook.chmod(0o755)
    print(f"push-hook: installed for every worktree of this clone, in {hook}. To remove it: python3 bin/push-hook.py remove")
    return 0


def remove():
    hook = hook_path()
    if not os.path.lexists(hook):
        print("push-hook: there is none here.")
    elif is_other(hook):
        print(f"push-hook: {hook} is another hook. It is left alone.")
        return 1
    else:
        hook.unlink()
        shutil.rmtree(passed_dir(), ignore_errors=True)
        print("push-hook: removed.")
    return 0


def passed_dir():
    return common_dir() / "claudlobby-pushes"


def remember(key):
    """Note a commit that passed: a file each, so that pushes from two worktrees don't meet."""
    passed_dir().mkdir(exist_ok=True)
    (passed_dir() / key).touch()
    for old in passed_dir().iterdir():
        with contextlib.suppress(FileNotFoundError):
            if time.time() - old.stat().st_mtime > REMEMBER:
                old.unlink()


def unchecked(why):
    print(f"push-hook: {why}, so the push goes unchecked.", file=sys.stderr)
    return 0


def check(command, env):
    """Run test-local.py for at most LIMIT seconds. Its exit code, or None when stopped."""
    with subprocess.Popen(command, cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=2) as child:
        try:
            return child.wait(LIMIT)
        except BaseException as stopped:
            child.send_signal(signal.SIGTERM)  # it then stops its tests and removes its files
            code = None
            with contextlib.suppress(subprocess.TimeoutExpired):
                code = child.wait(GRACE)
            child.kill()
            if isinstance(stopped, subprocess.TimeoutExpired):
                return code if code == REFUSED else None  # it had its answer, and was already removing them
            raise


def run(url, pushed):
    """PUSHED: git's lines, each `local-ref local-commit remote-ref remote-commit`."""
    if not TARGET.search(url):
        return 0
    head, branch = git("rev-parse", "HEAD"), ""
    for _ref, commit, there, _old in map(str.split, pushed):
        name = there.removeprefix("refs/heads/")
        if name == there or name == "main" or not commit.strip("0") or name.startswith(UNCHECKED):
            continue
        if commit != head:
            unchecked(f"{name} is not what is checked out here")
        elif branch:
            unchecked(f"{name} is a second name for the commit checked as {branch}")
        else:
            branch = name
    if not branch:
        return 0
    base = git("config", f"branch.{branch}.pushBase").removeprefix("origin/") or "main"
    if not git("rev-parse", "-q", "--verify", f"origin/{base}^{{commit}}"):
        if base != "main":
            print(f"push-hook: there is no origin/{base} here (branch.{branch}.pushBase), so this compares with main.", file=sys.stderr)
        base = "main"
    if subprocess.run(["git", "-C", str(REPO), "merge-base", "--is-ancestor", head, f"origin/{base}"], stderr=subprocess.DEVNULL).returncode == 0:
        return 0  # nothing of its own yet
    body = git("config", f"branch.{branch}.pushBody")
    text = ""
    if body:
        try:
            text = Path(REPO, body).read_text(encoding="utf-8")
        except (OSError, ValueError):
            print(f"push-hook: can't read {body} (branch.{branch}.pushBody), so no description is checked.", file=sys.stderr)
            body = ""
    # What the check would be told: with another name, base or description it can find something else.
    key = hashlib.sha256("\0".join((head, branch, base, text)).encode()).hexdigest()
    if (passed_dir() / key).exists():
        print("push-hook: this commit already passed.", file=sys.stderr)
        return 0
    free = shutil.disk_usage(os.environ.get("CLAUDLOBBY_TEST_TMPDIR") or "/tmp").free // 10**6
    if free < DISK:
        return unchecked(f"only {free} MB of disk is free")
    command = [sys.executable, "bin/test-local.py", "--push", "--hook", "--base", base, "--branch", branch]
    if body:
        command += ["--body", body]
    print("push-hook: checking this commit before the push, for one to three minutes. `git push --no-verify` skips it.",
          file=sys.stderr, flush=True)
    # Git tells a hook which repository it is in, and the check makes others.
    theirs = git("rev-parse", "--local-env-vars").split()
    code = check(command, {name: value for name, value in os.environ.items() if name not in theirs})
    if code is None:
        return unchecked(f"the check was not done after {LIMIT} seconds")
    if code == 0:
        remember(key)
        return 0
    if code == UNFINISHED:  # it said so itself
        return 0
    if code != REFUSED:
        return unchecked(f"the check could not do its work (exit {code})")
    print(f"""push-hook: NOT pushed. Fix what is named above, commit, and push again.
  A changelog note missing on purpose: git config branch.{branch}.pushBody FILE, the description with its `Changelog: none` line.
  This branch sits on an unmerged one: git config branch.{branch}.pushBase THAT-BRANCH
  To push all the same: git push --no-verify""", file=sys.stderr)
    return REFUSED


def _stopped(signum, _frame):
    raise SystemExit(128 + signum)  # so that check() stops the tests too


def main(argv):
    if argv == ["install"]:
        return install()
    if argv == ["remove"]:
        return remove()
    if argv[:1] == ["run"] and len(argv) == 3:
        for stop in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(stop, _stopped)
        try:
            return run(argv[2], sys.stdin.read().splitlines())
        except Exception as error:
            return unchecked(f"the hook itself failed ({type(error).__name__}: {error})")
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
