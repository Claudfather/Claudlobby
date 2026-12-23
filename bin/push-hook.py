#!/usr/bin/env python3
"""push-hook: run `test-local.py --push` by itself before each push to Claudfather/Claudlobby.

    python3 bin/push-hook.py install      for every worktree of this clone
    python3 bin/push-hook.py remove

Git then runs this file from the checkout that pushes. It refuses a push only for something the
pushed commit does wrong. When it can't do its work, it says so in one line and lets the push
through: no Python or uv, under 2 GB of free disk, a crash, or more than three minutes.
A fault the base branch has too is named and refuses nothing.

Not checked: a deleted branch, a tag, branches under measure/ and tmp/, a commit that already
passed, a commit that isn't checked out here, and pushes to another repository.

    git push --no-verify                              skips it once
    git config branch.NAME.pushBase LOWER-BRANCH      for a branch that sits on an unmerged one
    git config branch.NAME.pushBody FILE              the pull request's description, when it has
                                                      a `Changelog: none` line
"""

import contextlib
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
HOOK = f"""#!/bin/sh
{OURS}, which also removes it: python3 bin/push-hook.py remove
if [ ! -f bin/push-hook.py ]; then echo "push-hook: this branch has no bin/push-hook.py, so the push goes unchecked." >&2; exit 0; fi
if ! command -v python3 >/dev/null; then echo "push-hook: found no python3, so the push goes unchecked." >&2; exit 0; fi
python3 bin/push-hook.py run "$@"
code=$?
[ $code -eq 10 ] && exit 1
[ $code -eq 0 ] || echo "push-hook: the check broke (exit $code), so the push goes unchecked." >&2
exit 0
"""
REFUSED = 10  # the same as in test-local.py
LIMIT = 180  # seconds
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


def install():
    hook = hook_path()
    if not hook.is_relative_to(common_dir()):
        print(f"push-hook: git takes this clone's hooks from {hook.parent}, which other repositories may use too. Nothing installed.")
        return 1
    if os.path.lexists(hook) and OURS not in hook.read_text(errors="replace"):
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
    elif OURS not in hook.read_text(errors="replace"):
        print(f"push-hook: {hook} is another hook. It is left alone.")
        return 1
    else:
        hook.unlink()
        shutil.rmtree(passed_dir(), ignore_errors=True)
        print("push-hook: removed.")
    return 0


def passed_dir():
    return common_dir() / "claudlobby-pushes"


def remember(commit):
    """Note a commit that passed: a file each, so that pushes from two worktrees don't meet."""
    passed_dir().mkdir(exist_ok=True)
    (passed_dir() / commit).touch()
    for old in passed_dir().iterdir():
        with contextlib.suppress(FileNotFoundError):
            if time.time() - old.stat().st_mtime > REMEMBER:
                old.unlink()


def unchecked(why):
    print(f"push-hook: {why}, so the push goes unchecked.", file=sys.stderr)
    return 0


def check(command, env):
    """Run test-local.py for at most LIMIT seconds. Its exit code, or None when stopped."""
    with subprocess.Popen(command, cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=sys.stderr) as child:
        try:
            return child.wait(LIMIT)
        except BaseException as stopped:
            child.send_signal(signal.SIGTERM)  # it then stops its tests and removes its files
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(10)
            child.kill()
            if isinstance(stopped, subprocess.TimeoutExpired):
                return None
            raise


def run(url, pushed):
    """PUSHED: git's lines, each `local-ref local-commit remote-ref remote-commit`."""
    if not TARGET.search(url):
        return 0
    head, branch = git("rev-parse", "HEAD"), ""
    for _ref, commit, there, _old in map(str.split, pushed):
        name = there.removeprefix("refs/heads/")
        if name == there or not commit.strip("0") or name.startswith(UNCHECKED):
            continue
        if commit != head:
            unchecked(f"{name} is not what is checked out here")
        else:
            branch = name
    if not branch:
        return 0
    base = git("config", f"branch.{branch}.pushBase") or "main"
    if not git("rev-parse", "-q", "--verify", f"origin/{base}^{{commit}}"):
        base = "main"  # the lower branch is merged and gone
    key = f"{head}-{base.replace('/', '-')}"
    if (passed_dir() / key).exists():
        print("push-hook: this commit already passed.", file=sys.stderr)
        return 0
    free = shutil.disk_usage(os.environ.get("CLAUDLOBBY_TEST_TMPDIR") or "/tmp").free // 10**6
    if free < DISK:
        return unchecked(f"only {free} MB of disk is free")
    body = git("config", f"branch.{branch}.pushBody")
    command = [sys.executable, "bin/test-local.py", "--push", "--hook", "--base", base, "--branch", branch]
    if body and Path(REPO, body).is_file():
        command += ["--body", body]
    print("push-hook: checking this commit before the push, for one to three minutes. `git push --no-verify` skips it.",
          file=sys.stderr, flush=True)
    # Git tells a hook which repository it is in, and the check makes others.
    env = {name: value for name, value in os.environ.items() if name not in git("rev-parse", "--local-env-vars").split()}
    code = check(command, env)
    if code is None:
        return unchecked(f"the check took more than {LIMIT // 60} minutes")
    if code == 0:
        remember(key)
        return 0
    if code != REFUSED:
        return unchecked(f"the check could not do its work (exit {code})")
    print(f"""push-hook: NOT pushed. Fix what is named above, commit, and push again.
  A changelog note missing on purpose: git config branch.{branch}.pushBody FILE, the description with its `Changelog: none` line.
  This branch sits on an unmerged one: git config branch.{branch}.pushBase THAT-BRANCH
  To push all the same: git push --no-verify""", file=sys.stderr)
    return REFUSED


def main(argv):
    if argv == ["install"]:
        return install()
    if argv == ["remove"]:
        return remove()
    if argv[:1] == ["run"] and len(argv) == 3:
        return run(argv[2], sys.stdin.read().splitlines())
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
