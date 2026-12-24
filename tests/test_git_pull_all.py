"""The scheduled pull names a local-commit/upstream blocker without pulling."""

import os
from pathlib import Path
import subprocess
import time

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts" / "git-pull-all.sh"


def test_local_only_checkout_is_reported_as_blocked(tmp_path):
    projects = tmp_path / "projects"
    repo = projects / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    (repo / "work.txt").write_text("local\n")
    subprocess.run(["git", "-C", str(repo), "add", "work.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "local"], check=True)
    env = {**os.environ, "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
           "CLAUDLOBBY_ROOT": str(tmp_path), "PLANE_EMIT_DISABLED": "1"}
    result = subprocess.run(["bash", str(SCRIPT), str(projects), "--status-nul"],
                            env=env, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout == b"git-pull-all-v1\0repo\0skipped_blocked\0"
    assert "no upstream" in (tmp_path / "git-pull.log").read_text()


@pytest.mark.parametrize(
    ("edit_tracked", "expected"),
    [(True, b"skipped_dirty"), (False, b"skipped_blocked")],
    ids=["tracked-edit", "local-only-checkout"],
)
def test_the_pull_READS_the_repo_without_writing_in_it(tmp_path, edit_tracked, expected):
    """#3276: a plain `git status` creates `.git/index.lock` on every run, even
    when the index is current, so every scheduled pull wrote in every repo it
    checked, and a bot's own `git add` or `commit` there at that moment failed
    on the lock. The dirty check and `repo_pull_blocker` now read with
    `--no-optional-locks`. The `.git` mtime is set back an hour so a coarse
    clock cannot hide a write."""
    projects = tmp_path / "projects"
    repo = projects / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    (repo / "work.txt").write_text("local\n")
    subprocess.run(["git", "-C", str(repo), "add", "work.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "local"], check=True)
    if edit_tracked:
        (repo / "work.txt").write_text("edited\n")
    git_dir = repo / ".git"
    an_hour_ago = time.time() - 3600
    os.utime(git_dir, (an_hour_ago, an_hour_ago))
    before = git_dir.stat().st_mtime_ns
    env = {**os.environ, "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
           "CLAUDLOBBY_ROOT": str(tmp_path), "PLANE_EMIT_DISABLED": "1"}
    result = subprocess.run(["bash", str(SCRIPT), str(projects), "--status-nul"],
                            env=env, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout == b"git-pull-all-v1\0repo\0" + expected + b"\0"
    assert not (git_dir / "index.lock").exists()
    assert git_dir.stat().st_mtime_ns == before, (
        "the pull wrote in the repo's .git folder: an index.lock came and went")
