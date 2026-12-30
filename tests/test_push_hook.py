"""bin/push-hook.py, with real git: throwaway repositories, and a stand-in for the check itself."""

import importlib.util
import io
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
# Notes how it was asked, then does what the test says.
CHECK = """import os, pathlib, sys, time
here = pathlib.Path(__file__).resolve().parent.parent
with (here.parent / "asked").open("a") as notes:
    notes.write(" ".join(sys.argv[1:]) + f" GIT_DIR={os.environ.get('GIT_DIR')}\\n")
does = (here.parent / "does").read_text()
if does == "crash":
    raise RuntimeError("its own fault")
sys.exit(int(does))
"""


def _run(*cmd, cwd, **env):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env={**os.environ, **env})


@pytest.fixture
def clone(tmp_path, monkeypatch):
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    (tmp_path / "gitconfig").write_text("[user]\n name = A\n email = a@example.invalid\n[init]\n defaultBranch = main\n")
    there, here = tmp_path / "Claudfather" / "Claudlobby.git", tmp_path / "clone"

    def git(*args, cwd=here, **env):
        return _run("git", *args, cwd=cwd, **env)

    git("init", "--bare", str(there), cwd=tmp_path)
    git("init", str(here), cwd=tmp_path)
    (here / "bin").mkdir()
    shutil.copy(REPO / "bin/push-hook.py", here / "bin/push-hook.py")
    (here / "bin/test-local.py").write_text(CHECK)
    git("remote", "add", "origin", str(there))
    git("add", ".")
    git("commit", "-m", "first")
    git("push", "origin", "main")
    git("switch", "-c", "ours")
    git("commit", "--allow-empty", "-m", "second")

    def does(what):
        (tmp_path / "does").write_text(str(what))

    def asked():
        notes = tmp_path / "asked"
        return notes.read_text().splitlines() if notes.exists() else []

    def pushed(name="ours"):
        return git("rev-parse", "-q", "--verify", name, cwd=there).returncode == 0

    def hook(*args):
        return _run(sys.executable, "bin/push-hook.py", *args, cwd=here)

    does(0)
    return SimpleNamespace(path=here, there=there, git=git, does=does, asked=asked, pushed=pushed, hook=hook)


@pytest.mark.parametrize("does, goes, says", [
    (0, True, "checking this commit"), (11, True, "checking this commit"), (10, False, "git push --no-verify"), (3, True, "could not do its work (exit 3), so the push goes unchecked"),
    ("crash", True, "could not do its work (exit 1), so the push goes unchecked"),
])
def test_only_a_finding_refuses_a_push(clone, does, goes, says):
    assert clone.hook("install").returncode == 0
    clone.does(does)
    push = clone.git("push", "origin", "ours")
    assert says in push.stderr
    assert (push.returncode == 0) is goes is clone.pushed()
    assert clone.asked() == ["--push --hook --base main --branch ours GIT_DIR=None"]
    if not goes:
        assert push.stderr.index("Fix what is named above") < push.stderr.index("git push --no-verify", push.stderr.index("NOT pushed"))
        assert clone.git("push", "--no-verify", "origin", "ours").returncode == 0 and clone.pushed()


def test_a_commit_that_passed_is_not_checked_again(clone):
    clone.hook("install")
    clone.git("push", "origin", "ours")
    clone.git("push", "origin", "--delete", "ours")
    assert "already passed" in clone.git("push", "origin", "ours").stderr
    assert len(clone.asked()) == 1 and clone.pushed()
    clone.git("push", "origin", "ours:again")  # its changelog note would need another name
    (clone.path / "body.md").write_text("one\n")
    clone.git("config", "branch.again.pushBody", "body.md")
    for _ in "ab":  # another description, then the same one
        clone.git("push", "origin", "--delete", "again")
        clone.git("push", "origin", "ours:again")
    assert len(clone.asked()) == 3


@pytest.mark.parametrize("does", [3, 11])
def test_a_check_that_did_not_finish_is_no_pass(clone, does):
    clone.hook("install")
    clone.does(does)
    for _ in "ab":
        assert clone.git("push", "origin", "ours").returncode == 0
        clone.git("push", "origin", "--delete", "ours")
    assert len(clone.asked()) == 2


def test_a_closed_pipe_does_not_refuse_a_push(clone):
    clone.hook("install")
    clone.does("crash")
    _run("sh", "-c", "git push origin ours 2>&1 | head -1", cwd=clone.path)
    assert clone.asked() and clone.pushed()


def test_of_two_names_for_one_commit_it_says_which_is_checked(clone):
    clone.hook("install")
    push = clone.git("push", "origin", "ours:one", "ours:two")
    assert "two is a second name for the commit checked as one, so the push goes unchecked" in push.stderr
    assert len(clone.asked()) == 1


@pytest.mark.parametrize("args", [
    ["ours:measure/one"], ["ours:tmp/one"], ["v1"], ["--delete", "old"], ["main:other"], ["elsewhere", "ours"], ["ours:main"],
], ids=["measuring", "throwaway", "tag", "deletion", "not-checked-out", "another-repository", "main"])
def test_what_is_not_checked_goes_through(clone, tmp_path, args):
    clone.git("tag", "v1")
    clone.git("push", "origin", "main:old")
    clone.git("init", "--bare", str(tmp_path / "website.git"), cwd=tmp_path)
    clone.git("remote", "add", "elsewhere", str(tmp_path / "website.git"))
    clone.hook("install")
    clone.does(10)
    push = clone.git("push", *([] if args[0] == "elsewhere" else ["origin"]), *args)
    assert push.returncode == 0, push.stderr
    assert clone.asked() == []
    assert ("is not what is checked out here" in push.stderr) is (args == ["main:other"])


def test_a_branch_keeps_its_base_and_description(clone):
    clone.git("push", "origin", "main:lower")
    clone.hook("install")
    clone.git("config", "branch.ours.pushBase", "origin/lower")
    clone.git("config", "branch.ours.pushBody", "body.md")
    (clone.path / "body.md").write_text("Changelog: none, a test\n")
    clone.git("fetch", "origin")
    clone.git("push", "origin", "HEAD:refs/heads/ours")
    clone.git("commit", "--allow-empty", "-m", "third")
    clone.git("update-ref", "-d", "refs/remotes/origin/lower")  # merged and gone
    (clone.path / "body.md").unlink()
    push = clone.git("push", "origin", "HEAD:refs/heads/ours")
    assert "no origin/lower here" in push.stderr and "can't read body.md" in push.stderr
    assert [line.split(" GIT_DIR")[0] for line in clone.asked()] == [
        "--push --hook --base lower --branch ours --body body.md", "--push --hook --base main --branch ours"]


def test_it_works_from_every_worktree_and_without_its_files(clone, tmp_path):
    clone.hook("install")
    clone.does(10)
    clone.git("worktree", "add", "-b", "second", str(tmp_path / "second"))
    push = clone.git("push", "origin", "second", cwd=tmp_path / "second")
    assert push.returncode and "GIT_DIR=None" in clone.asked()[0]
    clone.git("rm", "-q", "bin/push-hook.py")  # a branch from before it
    clone.git("commit", "-m", "older")
    push = clone.git("push", "origin", "ours")
    assert push.returncode == 0 and "has no bin/push-hook.py, so the push goes unchecked" in push.stderr


def test_without_python_the_push_goes_through(clone, tmp_path):
    clone.hook("install")
    clone.does(10)
    tools = tmp_path / "tools"
    tools.mkdir()
    for tool in ("sh", "git"):
        (tools / tool).symlink_to(shutil.which(tool))
    done = _run("sh", ".git/hooks/pre-push", "origin", str(clone.there), cwd=clone.path, PATH=str(tools))
    assert done.returncode == 0 and "found no python3" in done.stderr


def test_it_leaves_another_hook_alone(clone):
    hook = clone.path / ".git/hooks/pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 0\n")
    for what in ("install", "remove"):
        done = clone.hook(what)
        assert done.returncode == 1 and "another hook. It is left alone" in done.stdout
    assert hook.read_text() == "#!/bin/sh\nexit 0\n"


def test_it_installs_only_in_a_git_checkout_and_over_no_link(clone, tmp_path):
    hook = clone.path / ".git/hooks/pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.symlink_to(tmp_path / "nowhere")
    assert "another hook. It is left alone" in clone.hook("install").stdout and hook.is_symlink()
    (tmp_path / "plain/bin").mkdir(parents=True)
    shutil.copy(REPO / "bin/push-hook.py", tmp_path / "plain/bin")
    done = _run(sys.executable, "bin/push-hook.py", "install", cwd=tmp_path / "plain", GIT_CEILING_DIRECTORIES=str(tmp_path))
    assert done.returncode == 1 and "no git checkout" in done.stdout


def test_a_branch_with_nothing_of_its_own_is_not_checked(clone):
    clone.hook("install")
    clone.does(10)
    clone.git("switch", "-c", "fresh", "main")
    assert clone.git("push", "origin", "fresh").returncode == 0 and clone.asked() == []


def test_a_fault_of_the_hook_itself_lets_the_push_through(clone, ph, monkeypatch, capsys):
    monkeypatch.setattr(ph, "run", lambda *_args: {}["x"])
    monkeypatch.setattr(ph.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(ph.sys, "stdin", io.StringIO(""))
    assert ph.main(["run", "origin", "url"]) == 0
    assert "the hook itself failed (KeyError: 'x'), so the push goes unchecked" in capsys.readouterr().err


def test_install_twice_and_remove(clone):
    hook = clone.path / ".git/hooks/pre-push"
    assert clone.hook("install").returncode == clone.hook("install").returncode == 0
    clone.git("push", "origin", "ours")
    assert os.access(hook, os.X_OK) and (clone.path / ".git/claudlobby-pushes").is_dir()
    assert clone.hook("remove").returncode == clone.hook("remove").returncode == 0
    assert not hook.exists() and not (clone.path / ".git/claudlobby-pushes").exists()


def test_a_hooks_folder_shared_with_other_repositories_is_not_used(clone, tmp_path):
    clone.git("config", "--global", "core.hooksPath", str(tmp_path / "everyone"))
    assert clone.hook("install").returncode == 1 and not (tmp_path / "everyone").exists()


@pytest.fixture
def ph(clone):
    spec = importlib.util.spec_from_file_location("push_hook", clone.path / "bin/push-hook.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _lines(clone):
    head = clone.git("rev-parse", "HEAD").stdout.strip()
    return [f"refs/heads/ours {head} refs/heads/ours {'0' * 40}"]


def test_little_disk_lets_the_push_through(clone, ph, monkeypatch, capsys):
    monkeypatch.setattr(ph.shutil, "disk_usage", lambda _path: SimpleNamespace(free=(ph.DISK - 1) * 10**6))
    assert ph.run(str(clone.there), _lines(clone)) == 0
    assert "only 1999 MB of disk is free, so the push goes unchecked" in capsys.readouterr().err and clone.asked() == []


@pytest.mark.parametrize("answer, result", [(143, 0), (10, 10)], ids=["still-testing", "had-its-answer"])
def test_a_check_that_takes_too_long_is_stopped(clone, ph, monkeypatch, capsys, tmp_path, answer, result):
    monkeypatch.setattr(ph, "LIMIT", 2)
    (clone.path / "bin/test-local.py").write_text(
        "import pathlib, signal, sys, time\n"
        f"signal.signal(signal.SIGTERM, lambda *_: (pathlib.Path({str(tmp_path / 'cleaned')!r}).touch(), sys.exit({answer})))\n"
        "time.sleep(60)\n")
    began = time.monotonic()
    assert ph.run(str(clone.there), _lines(clone)) == result
    assert time.monotonic() - began < 30 and (tmp_path / "cleaned").exists()  # it had time to remove its files
    assert ("the check was not done after 2 seconds, so the push goes unchecked" if result == 0 else "NOT pushed") in capsys.readouterr().err
    assert not ph.passed_dir().exists()


def test_old_notes_of_passed_commits_are_dropped(clone, ph):
    ph.remember("old")
    os.utime(ph.passed_dir() / "old", (0, 0))
    ph.remember("new")
    assert [note.name for note in ph.passed_dir().iterdir()] == ["new"]


@pytest.mark.parametrize("url, ours", [
    ("https://github.com/Claudfather/Claudlobby.git", True), ("git@github.com:Claudfather/Claudlobby.git", True),
    ("https://github.com/claudfather/claudlobby", True), ("https://github.com/Claudfather/claudfather.ai.git", False),
    ("https://github.com/someone/Claudlobby.git", False), ("https://github.com/Claudfather/Claudlobby-site", False),
])
def test_it_knows_its_repository(ph, url, ours):
    assert bool(ph.TARGET.search(url)) is ours


def test_both_files_mean_the_same_by_refused(ph):
    both = f"\nREFUSED, UNFINISHED = {ph.REFUSED}, {ph.UNFINISHED}"
    assert both in (REPO / "bin/push-hook.py").read_text() and both in (REPO / "bin/test-local.py").read_text()
