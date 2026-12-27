"""`assignment deliver` tells the manager when the bot's checkout was not fetched for days (#1571).

The checkouts here are real ones: git makes them from a repository beside them, under an address that
is never reached."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import application_messages, assignment_delivery, checkout_age, message_queries, task_operations
from claudlobby.__main__ import main
from claudlobby.message_queries import MessageIdentity, ReceiptObservation
from claudlobby.message_transport import TransportOutcome
from claudlobby.operation_context import bind_task_context, resolve_operation_scope
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — short private committed runtime root
from tests.test_message_write_cli import _generated
from tests.test_task_read_cli import active  # noqa: F401 — active private Plane fixture

REPO, ADDRESS, DAY = "example/widgets", "https://github.com/example/widgets.git", 86400


def _git(folder, *args, ok=True, when=None):
    dated = {} if when is None else {"GIT_COMMITTER_DATE": f"{int(when)} +0000"}
    ran = subprocess.run(["git", "-c", "user.name=Example", "-c", "user.email=example@example.com", *args],
                         cwd=folder, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, **dated},
                         capture_output=True, text=True, timeout=60)
    assert (ran.returncode == 0) is ok, ran.stderr
    return ran.stdout.strip()


class Desk:
    """One bot's `projects/` folder, and the repository its checkouts come from."""

    def __init__(self, base: Path, projects: Path | None = None):
        self.source, self.projects = base / "source", projects or base / "worker/projects"
        self.source.mkdir(parents=True)
        self.projects.mkdir(parents=True, exist_ok=True)
        _git(self.source, "init", "-q", "-b", "main")
        self.commit()

    def commit(self):
        _git(self.source, "commit", "-q", "--allow-empty", "-m", "Work")

    def clone(self, name="widgets", *, cloned=30, into=None):
        folder = (into or self.projects) / name
        _git(self.source, "clone", "-q", str(self.source), str(folder), when=time.time() - cloned * DAY - 60)
        _git(folder, "remote", "set-url", "origin", ADDRESS)
        return folder

    def fetch(self, folder, days, *what, source=None, ok=True):
        """A fetch in *folder* that ran *days* ago."""
        there = f"url.{source or self.source}.insteadOf={ADDRESS}"
        _git(folder, "-c", there, "fetch", "-q", "origin", *what, ok=ok)
        left = Path(_git(folder, "rev-parse", "--absolute-git-dir")) / "FETCH_HEAD"
        os.utime(left, (time.time() - days * DAY - 60,) * 2)
        return left

    def look(self, repo=REPO):
        paths = SimpleNamespace(bot_runtime=lambda bot: self.projects.parent)
        return checkout_age.old_checkout(paths, "worker", repo)

    def note(self):
        return (self.look() or {}).get("note")


@pytest.fixture
def desk(tmp_path):  # noqa: F811
    return Desk(tmp_path)


def _words(days, where="projects/widgets on branch main", whose="worker's checkout"):
    return f"{whose} of example/widgets, {where}, has not been fetched for {days} days, so it may lack newer commits"


def test_an_old_checkout_is_named_with_its_branch_and_its_days(desk):
    folder = desk.clone()
    left = desk.fetch(folder, 9)
    _git(folder, "switch", "-q", "-c", "feat/gears")
    since = datetime.fromtimestamp(int(left.stat().st_mtime), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert desk.look() == {"folder": "projects/widgets", "branch": "feat/gears", "detached": False, "checkouts": 1,
                           "not_fetched_since": since, "days": 9,
                           "note": _words(9, "projects/widgets on branch feat/gears")}


def test_the_line_begins_with_the_third_day(desk):
    folder = desk.clone()
    desk.fetch(folder, 2.9)
    assert desk.look() is None
    desk.fetch(folder, 3)
    assert desk.note() == _words(3)
    desk.fetch(folder, -1)  # a time still to come says nothing
    assert desk.look() is None


def test_a_checkout_that_was_never_fetched_goes_by_the_time_it_was_cloned(desk):
    folder = desk.clone(cloned=20)
    assert not (folder / ".git/FETCH_HEAD").exists()
    assert desk.note() == _words(20)
    (folder / ".git/logs/HEAD").unlink()
    assert desk.look() is None, "no file says when it was cloned"


def test_a_checkout_on_no_branch_is_said_to_be(desk):
    folder = desk.clone()
    _git(folder, "switch", "-q", "--detach")
    said = desk.look()
    assert said["note"] == _words(30, "projects/widgets on no branch (detached HEAD)")
    assert said["branch"] is None and said["detached"] is True


@pytest.mark.parametrize("head", ["ref: refs/heads/.invalid\n", "ref: refs/heads/a b\n", "ref: refs/heads/x\x1b[31m\n", ""],
                         ids=["reserved", "space", "control", "empty"])
def test_a_branch_that_does_not_read_plainly_is_left_out(desk, head):
    (desk.clone() / ".git/HEAD").write_text(head)
    said = desk.look()
    assert said["note"] == _words(30, "projects/widgets")
    assert said["branch"] is None and said["detached"] is False


def test_the_newest_of_several_checkouts_counts(desk):
    desk.fetch(desk.clone("a-first"), 12)
    second = desk.clone("b-second")
    desk.fetch(second, 5)
    desk.fetch(desk.clone("c-third"), 40)
    assert desk.note() == _words(5, "projects/b-second on branch main", "The newest of worker's 3 checkouts")
    desk.fetch(second, 0)
    assert desk.look() is None
    desk.fetch(second, 5)
    unknown = desk.clone("d-fourth")
    (unknown / ".git/logs/HEAD").unlink()
    assert desk.look() is None, "the one whose age nobody can tell may be the newest"


def test_a_worktree_goes_by_the_git_folder_it_shares(desk, tmp_path):  # noqa: F811
    home = desk.clone("home", into=tmp_path)
    desk.fetch(home, 9)
    _git(home, "worktree", "add", "-q", "-b", "feat/gears", str(desk.projects / "gears"))
    assert desk.note() == _words(9, "projects/gears on branch feat/gears")
    desk.fetch(desk.projects / "gears", 7)
    assert desk.note() == _words(7, "projects/gears on branch feat/gears"), "its own fetch"
    _git(home, "worktree", "add", "-q", "-b", "feat/cogs", str(tmp_path / "cogs"))
    desk.fetch(tmp_path / "cogs", 4)
    assert desk.note() == _words(4, "projects/gears on branch feat/gears"), "a fetch in any of them brings it to all"


def test_the_main_folder_is_named_before_its_worktrees(desk):
    folder = desk.clone("widgets", cloned=8)
    _git(folder, "worktree", "add", "-q", "-b", "feat/cogs", str(desk.projects / "cogs"))
    assert desk.note() == _words(8, whose="The newest of worker's 2 checkouts")


def test_a_fetch_whose_worktree_is_gone_still_counts(desk, tmp_path):  # noqa: F811
    folder = desk.clone()
    desk.fetch(folder, 9)
    desk.commit()
    _git(folder, "worktree", "add", "-q", "--detach", str(tmp_path / "gone"))
    desk.fetch(tmp_path / "gone", 0)
    _git(folder, "worktree", "remove", str(tmp_path / "gone"))
    assert desk.look() is None


def test_after_a_fetch_that_failed_or_brought_one_branch_nothing_is_claimed(desk, tmp_path):  # noqa: F811
    _git(desk.source, "branch", "side")
    folder = desk.clone()
    desk.fetch(folder, 9)
    left = desk.fetch(folder, 0, source=tmp_path / "not-there", ok=False)
    assert left.read_bytes() == b"" and desk.look() is None
    desk.fetch(folder, 0, "side")
    assert desk.look() is None
    desk.fetch(folder, 6, source=tmp_path / "not-there", ok=False)
    assert desk.note() == _words(6), "six days without any fetch, whatever the last one did"


@pytest.mark.parametrize("address,same", [
    ("https://github.com/example/widgets", True), ("https://github.com/Example/Widgets.git/", True),
    ("https://someone:test@github.com/example/widgets.git", True), ("git@github.com:example/widgets.git", True),
    ("ssh://git@github.com/example/widgets.git", True), ("ssh://user@ssh.github.com:443/example/widgets.git", True),
    ("https://github.com/example/widgets-old.git", False), ("https://github.com/other/widgets.git", False),
    ("https://github.com.example.com/example/widgets.git", False), ("https://notgithub.com/example/widgets", False),
    ("/srv/example/widgets", False)])
def test_only_checkouts_of_the_task_s_repository_count(desk, address, same):
    _git(desk.clone(), "remote", "set-url", "origin", address)
    assert (desk.look() is not None) is same


def test_nothing_is_said_where_there_is_no_checkout(desk, tmp_path):  # noqa: F811
    assert desk.look() is None
    (desk.projects / "notes").mkdir()
    (desk.projects / "notes.txt").write_text("notes")
    (desk.projects / "linked").symlink_to(desk.clone("elsewhere", into=tmp_path))
    (desk.projects / "lost").mkdir()
    (desk.projects / "lost/.git").write_text("gitdir: ../not-there\n")
    (desk.projects / "pipe").mkdir()
    os.mkfifo(desk.projects / "pipe/.git")
    _git(desk.clone("own"), "remote", "remove", "origin")
    assert desk.look() is None
    desk.clone()
    assert desk.note() == _words(30), "none of them is in the way of a real one"
    assert desk.look(None) is None
    (desk.projects / "widgets").rename(desk.projects / "wid\ngets")
    assert desk.look() is None, "a name that would not stand in one line"


def test_the_look_is_small_and_ends(desk, monkeypatch):
    folder = desk.clone()
    _git(folder, "worktree", "add", "-q", "--detach", str(desk.projects / "gears"))
    assert desk.look()["checkouts"] == 2
    for name, value in (("FOLDER_LIMIT", 2), ("SECONDS", -1.0)):
        with monkeypatch.context() as small:
            small.setattr(checkout_age, name, value)
            assert desk.look() is None, "a folder that was not opened may be the newest"


def test_the_look_runs_no_program_and_writes_nothing(desk, monkeypatch):
    folder = desk.clone()
    desk.fetch(folder, 9)

    def state():
        return {path: (path.lstat().st_mtime_ns, path.lstat().st_size) for path in desk.projects.rglob("*")}

    before = state()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("a program was started"))
    assert desk.note() == _words(9)
    assert state() == before


def _given(root, repo):
    """An assignment of the worker's, whose task names *repo*."""
    selected, origin = resolve_operation_scope(root=root)
    ctx = bind_task_context(selected, origin=origin)
    task = task_operations.admit(ctx, str(uuid4()), title="Oil the gears", repo=repo)
    return task_operations.assign(ctx, str(uuid4()), task.task_id, bot_id="worker").assignment_id


def test_the_manager_reads_it_after_the_delivery(active, monkeypatch, capsys, tmp_path):  # noqa: F811
    root, host = active
    _generated(monkeypatch, root, host.installation)
    monkeypatch.setattr(application_messages, "_RECEIPT_WAIT_S", 0)
    desk = Desk(tmp_path / "kit", root / "runtime/bots/worker/projects")
    desk.fetch(desk.clone(), 9)
    typed, looks, real, look = [], [], assignment_delivery.deliver, checkout_age.old_checkout

    def transport(*_, **native):
        typed.append(native["body"])
        return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)

    def seen(ctx, message_id, *, destination, wait):
        peer = ctx.bots["worker"]
        return ReceiptObservation(message_id, str(root), MessageIdentity(ctx.caller.uid, ctx.caller.alias, ctx.caller_fleet_uid),
                                  MessageIdentity(peer.uid, peer.alias, ctx.fleet_uid), "received", "delivered", 0, None, None)

    monkeypatch.setattr(assignment_delivery, "deliver", lambda *a, **k: real(*a, transport=transport, **k))
    monkeypatch.setattr(message_queries, "receipt", seen)
    monkeypatch.setattr(checkout_age, "old_checkout", lambda *a: looks.append(len(typed)) or look(*a))

    def deliver(repo, *as_json):
        assert main(["--root", str(root), *as_json, "assignment", "deliver", _given(root, repo), "--text", "Oil them",
                     "--request-id", str(uuid4())]) == 0
        return capsys.readouterr().out

    first, second = deliver(REPO).splitlines()
    assert first.endswith("\trecording=committed\tdelivery=received") and second == _words(9) + "."
    assert looks == [1], "the look comes after the instructions went in"
    assert "fetched" not in typed[0], "the bot itself is told nothing new"
    data = json.loads(deliver(REPO, "--json"))["data"]
    assert data["checkout"]["note"] == _words(9) and data["delivery"] == "received"
    assert "checkout" not in json.loads(deliver("example/gears", "--json"))["data"]
    assert "checkout" not in json.loads(deliver(None, "--json"))["data"]

    monkeypatch.setattr(checkout_age, "plain_origin_url", lambda git: 1 / 0)
    data = json.loads(deliver(REPO, "--json"))["data"]
    assert data["delivery"] == "received" and "checkout" not in data, "a look that breaks changes nothing"
    assert len(typed) == 5


def test_the_manager_reads_it_too_when_the_instructions_wait(active, monkeypatch, capsys, tmp_path):  # noqa: F811
    root, host = active
    _generated(monkeypatch, root, host.installation)
    Desk(tmp_path / "kit", root / "runtime/bots/worker/projects").clone(cloned=9)
    data = root / "runtime/bots/worker/data"
    data.mkdir(parents=True, exist_ok=True)
    (data / ".observed").touch()
    (data / ".turn-open").touch()
    assert main(["--root", str(root), "assignment", "deliver", _given(root, REPO), "--text", "Oil them", "--when-idle",
                 "--request-id", str(uuid4())]) == 0
    first, waits, checkout = capsys.readouterr().out.splitlines()
    assert first.endswith("\tdelivery=held") and "worker is free" in waits and checkout == _words(9) + "."
