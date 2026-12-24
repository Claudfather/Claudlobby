"""Giving a team its folder's latest: what the team did stays, what the person removed goes, and nothing is guessed."""

from __future__ import annotations

import json
import subprocess

import pytest

from claudlobby import git_projects, project_folder as pf, project_latest as pl
from tests.fixtures.project_folders import (  # noqa: F401  (some are fixtures)
    ENV, MERGED, commit as _commit, files as _files, git as _git, give, home, out as _out, picture as _picture, plain, repo,
    team as _team)


def _latest(home):
    """Look, say yes, and answer both."""
    before = pl.take_latest(home / "data", "shop")
    return before, pl.take_latest(home / "data", "shop", expect=before["fingerprint"])


def _names(found):
    return {key: found["team"][key]["names"] for key in ("added", "changed", "removed") if found["team"][key]["names"]}


def _files_of(shared, commit="main"):
    return set(_out(shared, "ls-tree", "-r", "--name-only", commit).splitlines())


def _taken(home):
    return json.loads((home / "data/state/project-folders/shop.json").read_text())["taken"]


@pytest.mark.parametrize("kind", ("repo", "plain", "without_history"))
def test_both_sides_work_comes_together(kind, plain, home, give, tmp_path):
    if kind != "plain":
        _git(plain, "init", "-q", "-b", "main")
        _commit(plain)
    _files(plain, {"old.txt": "old", "keep.txt": "keep"})
    if kind != "plain":
        _commit(plain, "Old")
    shared = give(plain, **({"history": False} if kind == "without_history" else {}))
    _team(shared, tmp_path, {"team.txt": "team"}, gone=["keep.txt"])
    _files(plain, {"mine.txt": "mine", "index.html": "<h1>New</h1>"})
    (plain / "old.txt").unlink()
    if kind != "plain":
        _commit(plain, "Mine")
    mine, team = _picture(plain), _out(shared, "rev-parse", "main")

    before = pl.take_latest(home / "data", "shop")
    assert before["state"] == "fits" and _out(shared, "rev-parse", "main") == team  # looking changes nothing
    assert _names(before) == {"added": ["mine.txt"], "changed": ["index.html"], "removed": ["old.txt"]}
    after = pl.take_latest(home / "data", "shop", expect=before["fingerprint"])
    assert after["state"] == "given" and _names(after) == _names(before) and _picture(plain) == mine
    # What the team removed stays removed, and what it made stays.
    assert _files_of(shared) == {"index.html", "src/app.js", "mine.txt", "team.txt"}
    assert _out(shared, "show", "main:index.html") == "<h1>New</h1>"
    assert _out(shared, "for-each-ref", "--format=%(refname)") == "refs/heads/main\nrefs/heads/work"
    assert _out(shared, "rev-parse", "main^1") == team
    if kind == "without_history":
        assert "Old" not in _out(shared, "log", "--format=%s", "main")
    assert pl.take_latest(home / "data", "shop")["state"] == "nothing_new"
    # And again: a file that comes back came back.
    _files(plain, {"old.txt": "again"})
    if kind != "plain":
        _commit(plain, "Again")
    assert _names(_latest(home)[1]) == {"added": ["old.txt"]}


@pytest.mark.parametrize("kind", ("repo", "plain"))
def test_the_same_lines_changed_on_both_sides_wait_for_the_lead(kind, plain, home, give, tmp_path):
    def save():
        if kind == "repo":
            _commit(plain, "Mine")
    if kind == "repo":
        _git(plain, "init", "-q", "-b", "main")
        save()
    shared = give(plain)
    _team(shared, tmp_path, {"index.html": "team"})
    team = _out(shared, "rev-parse", "main")
    _files(plain, {"index.html": "mine", "mine.txt": "mine"})
    save()
    before, after = _latest(home)
    assert before["state"] == "conflict" and before["team"]["conflicts"] == {"names": ["index.html"], "count": 1}
    assert after["state"] == "waits" and _out(shared, "rev-parse", "main") == team
    assert _out(shared, "show", f"{after['waits_as']}:index.html") == "mine"
    # The next one brings what waited too, once the lines agree again.
    _files(plain, {"index.html": "team"})
    save()
    before, after = _latest(home)
    assert after["state"] == "given" and _names(after) == {"added": ["mine.txt"]}
    assert _out(shared, "show", "main:index.html") == "team"


def test_a_branch_that_waits_keeps_what_a_bot_added(repo, home, give, tmp_path):
    shared = give(repo)
    _team(shared, tmp_path, {"index.html": "team"})
    _files(repo, {"index.html": "mine"})
    _commit(repo)
    waits = _latest(home)[1]["waits_as"]
    clone = tmp_path / "clone"
    _git(clone, "fetch", "-q", "origin", waits)
    _git(clone, "checkout", "-q", "FETCH_HEAD")
    _files(clone, {"bot.txt": "bot"})
    _commit(clone)
    _git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{waits}")
    assert _latest(home)[1]["waits_as"] == waits
    assert "bot.txt" in _files_of(shared, waits)


def test_names_a_mac_takes_for_one_file_wait_too(plain, home, give, tmp_path):
    shared = give(plain)
    # Written as git's own records: a Mac can't hold both files in one folder.
    blob = _out(shared, "rev-parse", "main:index.html")
    rows = _out(shared, "ls-tree", "main") + f"\n100644 blob {blob}\tREADME\n"
    tree = subprocess.run(["git", "mktree"], cwd=shared, env=ENV, input=rows, check=True, capture_output=True, text=True).stdout.strip()
    old = _out(shared, "rev-parse", "main")
    new = _out(shared, "commit-tree", tree, "-p", old, "-m", "Team")
    git_projects.move_main(shared, old, new, "x")
    MERGED.append((old, new))
    _files(plain, {"readme": "mine"})
    before, after = _latest(home)
    assert set(before["team"]["conflicts"]["names"]) == {"README", "readme"} and after["state"] == "waits"


def _asked(home, reason, **looked):
    with pytest.raises(pf.FolderRefused) as refused:
        pl.take_latest(home / "data", "shop", **looked)
    assert refused.value.reason == reason
    return str(refused.value)


def test_another_branch_and_a_rewritten_history_are_refused(repo, home, give):
    _files(repo, {"secret.txt": "secret"})
    _commit(repo, "Secret")
    shared = give(repo)
    main, taken = _out(shared, "rev-parse", "main"), _taken(home)
    _git(repo, "checkout", "-q", "-b", "other")
    assert "main" in _asked(home, "other_branch")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    _files(repo, {"new.txt": "new"})
    _commit(repo, "New")
    assert "start the team's copy again" in _asked(home, "rewritten")
    assert (_out(shared, "rev-parse", "main"), _taken(home)) == (main, taken)


def test_every_check_of_the_look_runs_again(repo, home, give):
    shared = give(repo)
    main = _out(shared, "rev-parse", "main")
    _files(repo, {".env": "KEY=1"})
    _commit(repo)
    said = _asked(home, "key_in_git")
    assert ".env" in said and "out of those commits" in said and "without the history" not in said
    # And that way out works.
    _git(repo, "rm", "-q", "--cached", ".env")
    _files(repo, {".gitignore": ".env\n", "new.txt": "n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--amend", "-m", "Work")
    assert pl.take_latest(home / "data", "shop")["state"] == "fits"
    _files(repo, {"index.html": "not saved"})
    _asked(home, "changed")
    assert _out(shared, "rev-parse", "main") == main


@pytest.mark.parametrize("who", ("folder", "team"))
def test_a_yes_covers_only_what_was_shown(who, plain, home, give, tmp_path):
    shared = give(plain)
    _files(plain, {"mine.txt": "mine"})
    shown, taken = pl.take_latest(home / "data", "shop"), _taken(home)
    if who == "folder":
        (plain / "src/app.js").unlink()
    else:
        _team(shared, tmp_path, {"team.txt": "team"})
    main = _out(shared, "rev-parse", "main")
    _asked(home, "moved_on", expect=shown["fingerprint"])
    assert (_out(shared, "rev-parse", "main"), _taken(home)) == (main, taken)


def test_the_teams_version_that_moves_at_the_last_moment_stays(plain, home, give, tmp_path, monkeypatch):
    shared = give(plain)
    _files(plain, {"mine.txt": "mine"})
    shown, real = pl.take_latest(home / "data", "shop"), git_projects.move_main

    def late(*args):
        monkeypatch.setattr(git_projects, "move_main", real)
        _team(shared, tmp_path, {"team.txt": "team"})
        real(*args)
    monkeypatch.setattr(git_projects, "move_main", late)
    with pytest.raises(git_projects.ProjectGitError) as refused:
        pl.take_latest(home / "data", "shop", expect=shown["fingerprint"])
    assert refused.value.reason == "main_moved" and "mine.txt" not in _files_of(shared)
    # Cut off between remembering and moving: nothing is lost, and what was undone since stays undone.
    (plain / "mine.txt").unlink()
    _files(plain, {"other.txt": "other"})
    assert _names(_latest(home)[1]) == {"added": ["other.txt"]}
    assert _files_of(shared) == {"index.html", "src/app.js", "team.txt", "other.txt"}


def test_a_result_the_person_took_over_comes_back_as_it_is(repo, home, give, tmp_path):
    shared = give(repo)
    _team(shared, tmp_path, {"team.txt": "team"})
    _git(repo, "pull", "-q", "--no-rebase", str(shared), "main")
    assert pl.take_latest(home / "data", "shop")["state"] == "nothing_new"
    _files(repo, {"mine.txt": "mine"})
    _commit(repo)
    assert _names(_latest(home)[1]) == {"added": ["mine.txt"]}
    assert _out(shared, "rev-parse", "main") == _out(repo, "rev-parse", "HEAD")


def test_nothing_the_shared_repository_names_decides_what_is_shown(repo, home, give, tmp_path):
    shared = give(repo)
    _team(shared, tmp_path, {"team.txt": "team"})
    main, ran = _out(shared, "rev-parse", "main"), tmp_path / "ran"
    _git(shared, "replace", main, f"{main}~1")
    _git(shared, "config", "merge.default", "planted")
    _git(shared, "config", "merge.planted.driver", f"touch {ran}")
    _files(repo, {"mine.txt": "mine"})
    _commit(repo)
    found = pl.take_latest(home / "data", "shop")
    assert found["team"]["added"]["names"] == ["mine.txt"] and not found["team"]["removed"]["count"] and not ran.exists()
    (shared / "objects/info").mkdir(exist_ok=True)
    (shared / "objects/info/alternates").write_text(f"{repo}/.git/objects\n")
    _asked(home, "team_unreadable")


def test_a_project_that_came_from_no_folder_says_so(home):
    with pytest.raises(git_projects.ProjectGitError) as refused:
        pl.take_latest(home / "data", "shop")
    assert refused.value.reason == "not_from_folder"


def test_one_copy_at_a_time(plain, home, give):
    give(plain)
    with pl.alone(home / "data", "shop"), pytest.raises(git_projects.ProjectGitError) as refused:
        pl.take_latest(home / "data", "shop")
    assert refused.value.reason == "busy"


def test_a_version_nobody_approved_is_not_built_on(plain, home, give, tmp_path):
    shared = give(plain)
    _team(shared, tmp_path, {"team.txt": "team"}, approved=False)
    main = _out(shared, "rev-parse", "main")
    _files(plain, {"mine.txt": "mine"})
    assert "merge you approved" in _asked(home, "team_moved")
    assert _out(shared, "rev-parse", "main") == main


@pytest.mark.parametrize("ends", ("given", "waits"))
def test_no_hook_runs_when_a_version_is_put_in(repo, home, give, tmp_path, monkeypatch, ends):
    _files(repo, {"hooks/reference-transaction": f"#!/bin/sh\ntouch {tmp_path}/ran\n"})
    (repo / "hooks/reference-transaction").chmod(0o755)
    _commit(repo)
    shared = give(repo)
    if ends == "waits":
        _team(shared, tmp_path, {"index.html": "team"})
    _files(repo, {"index.html": "mine"})
    _commit(repo)
    planted = shared / "hooks/reference-transaction"
    planted.write_text((repo / "hooks/reference-transaction").read_text())
    planted.chmod(0o755)
    monkeypatch.chdir(repo)
    before = pl.take_latest(home / "data", "shop")
    assert pl.take_latest(home / "data", "shop", expect=before["fingerprint"])["state"] == ends
    assert not (tmp_path / "ran").exists()


def test_a_waiting_branch_that_holds_something_else_is_left_alone(repo, home, give, tmp_path):
    shared = give(repo)
    _team(shared, tmp_path, {"index.html": "team"})
    _files(repo, {"index.html": "mine"})
    _commit(repo)
    name = f"latest-from-folder-{_out(repo, 'rev-parse', 'HEAD')[:12]}"
    _git(shared, "branch", name, "main")
    waits = _latest(home)[1]["waits_as"]
    assert waits == f"{name}-2" and _out(shared, "show", f"{waits}:index.html") == "mine"
    assert _out(shared, "show", f"{name}:index.html") == "team"


def test_a_folder_that_is_gone(plain, home, give, tmp_path):
    give(plain)
    plain.rename(home / "elsewhere")
    assert "Put it back" in _asked(home, "gone")


@pytest.mark.parametrize("ends", ("given", "waits"))
@pytest.mark.parametrize("cut", ("copying", "remembering", "moving", "moved"))
def test_a_stop_leaves_the_old_version_or_the_whole_new_one(plain, home, give, tmp_path, monkeypatch, ends, cut):
    shared = give(plain)
    if ends == "waits":
        _team(shared, tmp_path, {"index.html": "team"})
    _files(plain, {"index.html": "mine", "mine.txt": "mine"})
    shown, refs = pl.take_latest(home / "data", "shop"), _out(shared, "show-ref")

    class Cut(BaseException):
        pass

    def stop(real=None):
        def cut_off(*args, **more):
            if real:
                real(*args, **more)
            raise Cut
        return cut_off
    with monkeypatch.context() as patch:
        moves = "move_main" if ends == "given" else "keep_branch"
        if cut == "copying":  # everything is in the shared folder of objects, and nobody hears of it
            patch.setattr(pf, "_ask", stop(pf._ask))
        elif cut == "remembering":
            patch.setattr(pl.Record, "write", stop())
        else:
            patch.setattr(git_projects, moves, stop(getattr(git_projects, moves) if cut == "moved" else None))
        with pytest.raises(Cut):
            pl.take_latest(home / "data", "shop", expect=shown["fingerprint"])
    if cut != "moved":
        assert _out(shared, "show-ref") == refs
    _git(shared, "fsck", "--full")
    before, after = _latest(home)
    assert before["state"] == ("conflict" if ends == "waits" else "nothing_new" if cut == "moved" else "fits")
    version = after["waits_as"] if ends == "waits" else "main"
    assert (_out(shared, "show", f"{version}:index.html"), _out(shared, "show", f"{version}:mine.txt")) == ("mine", "mine")


def test_a_waiting_branch_that_cannot_be_read_is_left_alone(repo, home, give, tmp_path):
    shared = give(repo)
    _team(shared, tmp_path, {"index.html": "team"})
    _files(repo, {"index.html": "mine"})
    _commit(repo)
    name = f"latest-from-folder-{_out(repo, 'rev-parse', 'HEAD')[:12]}"
    (shared / "refs/heads" / name).write_text("1" * 40 + "\n")
    ran = tmp_path / "ran"
    for key, value in (("extensions.partialClone", "x"), ("remote.x.promisor", "true"), ("remote.x.url", f"ext::touch {ran}"),
                       ("protocol.ext.allow", "always")):
        _git(shared, "config", key, value)
    assert _latest(home)[1]["waits_as"] == f"{name}-2" and not ran.exists()


def test_the_same_folder_given_again_starts_afresh(repo, home, give, tmp_path, monkeypatch):
    shared = give(repo)
    _team(shared, tmp_path, {"team.txt": "t"})
    shared.rename(home / "data/old.git")
    before = list(MERGED)
    monkeypatch.setattr(pl, "last_recorded", lambda root: 7)
    give(repo)
    MERGED.extend(before)
    monkeypatch.setattr(pl, "_merges", lambda root, name, after: MERGED if after < 7 else [])
    assert pl.take_latest(home / "data", "shop")["state"] == "nothing_new"
