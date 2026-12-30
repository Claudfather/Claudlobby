"""Looking at a folder a person wants to give a team: what is refused, what stays behind, and that nothing changes."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import pytest

from claudlobby import project_folder as pf
from claudlobby import project_folder_scan as scan
from tests.fixtures.project_folders import (  # noqa: F401  (home, plain and repo are fixtures)
    ENV, commit as _commit, files as _files, git as _git, home, picture as _picture, plain, repo)

def _refused(folder, **kwargs):
    with pytest.raises(pf.FolderRefused) as refused:
        pf.look(str(folder), **kwargs)
    assert set(refused.value.answer) <= {"state", "reason", "names", "message", "choice", "command"}
    return refused.value.answer


def _behind(found):
    return {row["name"]: row["why"] for row in found["stays_behind"]}


# --- What a folder is -----------------------------------------------------------------------------

def test_a_plain_folder_and_what_stays_behind(plain):
    _files(plain, {".env": "KEY=1", "claude/.credentials.json": "{}", "node_modules/x/a.js": "", ".gitignore": "*.log\n!node_modules\n", "a.log": "",
                   "dist/page.html": "real work", "certs/site.pem": "", ".env.example": "KEY="})
    before = _picture(plain)
    found = pf.look(str(plain), bots=4)
    assert _picture(plain) == before
    assert (found["state"], found["kind"], found["files"]) == ("ready", "folder", 6)
    # The folder's own .gitignore can't bring node_modules back, and dist can be real work.
    assert _behind(found) == {".env": "key", "claude/.credentials.json": "key", "a.log": "ignored", "node_modules/": "cache"}
    assert found["maybe_keys"] == [".env.example", "certs/site.pem"]
    assert found["bytes_for_all"] == found["bytes"] * 5


def test_a_git_folder_with_its_history(repo):
    _files(repo, {".gitignore": ".env\nnode_modules/\n"})
    _commit(repo)
    _files(repo, {".env": "KEY=1", "node_modules/x/a.js": "", "notes.txt": "mine"})
    before = _picture(repo)
    found = pf.look(str(repo))
    assert _picture(repo) == before
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, env=ENV, capture_output=True, text=True).stdout.strip()
    assert (found["kind"], found["branch"], found["commit"], found["history"], found["files"]) == (
        "git", "main", head, True, 3)
    assert _behind(found) == {".env": "key", "node_modules/": "ignored", "notes.txt": "not_in_git"}


def test_names_that_may_hold_a_key_are_listed_and_still_come_along(repo):
    _files(repo, {"google_credentials.json": "{}"})
    _commit(repo)
    (repo / "google_credentials.json").unlink()
    _files(repo, {"secrets.txt": "made up", ".secrets/token": "made up", ".secrets/.gitignore": ""})
    _commit(repo)
    found = pf.look(str(repo))
    # Listed, also the one that only the history holds; nothing is refused or left behind.
    assert (found["state"], _behind(found)) == ("ready", {})
    assert sorted(found["maybe_keys"]) == [".secrets/token", "google_credentials.json", "secrets.txt"]


def test_packed_and_sha256_projects_are_read_too(repo, home):
    _git(repo, "gc", "-q")
    _git(repo, "pack-refs", "--all")
    assert pf.look(str(repo))["files"] == 2
    other = home / "new"
    _files(other, {"a.txt": "a"})
    _git(other, "init", "-q", "-b", "main", "--object-format=sha256")
    _commit(other)
    assert len(pf.look(str(other))["commit"]) == 64


def test_line_endings_git_changes_do_not_look_like_unsaved_work(repo):
    _files(repo, {".gitattributes": "* text\n", "win.txt": "one\r\ntwo\r\n"})
    _commit(repo)
    assert pf.look(str(repo))["files"] == 4


# --- A folder's own settings run nothing ---------------------------------------------------------

def test_no_program_the_folder_names_is_run(repo, tmp_path):
    ran = tmp_path / "ran"
    trap = tmp_path / "trap.sh"
    trap.write_text(f"#!/bin/sh\ntouch '{ran}'\ncat\n")
    trap.chmod(0o755)
    _git(repo, "branch", "other")
    for key in ("core.fsmonitor", "core.pager", "core.editor", "core.sshCommand", "core.askPass", "diff.external",
                "filter.evil.clean", "filter.evil.process", "diff.evil.textconv", "diff.evil.command",
                "gpg.program", "credential.helper", "alias.status", "alias.log"):
        _git(repo, "config", key, str(trap))
    (tmp_path / "more").write_text(f"[core]\n\tfsmonitor = {trap}\n")
    _git(repo, "config", "include.path", str(tmp_path / "more"))
    _git(repo, "config", "log.showSignature", "true")
    for hook in ("post-index-change", "pre-commit", "reference-transaction", "post-checkout"):
        (repo / ".git/hooks").mkdir(exist_ok=True)
        (repo / ".git/hooks" / hook).write_text(trap.read_text())
        (repo / ".git/hooks" / hook).chmod(0o755)
    (repo / ".git/info").mkdir(exist_ok=True)
    os.utime(repo / "index.html", (1, 1))  # git has to read this file again
    (repo / ".git/info/attributes").write_text("*.html diff=evil\n")
    assert pf.look(str(repo))["files"] == 2
    assert not ran.exists()
    (repo / ".git/info/attributes").write_text("*.html filter=evil\n")
    assert _refused(repo)["reason"] == "filter"
    assert not ran.exists()


# --- What is refused ------------------------------------------------------------------------------

@pytest.mark.parametrize(("folder", "reason"), [
    ("~", "home"), ("/", "outside_home"), ("..", "not_found"), ("shop", "not_found"), ("/etc", "outside_home"),
    ("~/../other", "outside_home"), ("~/.ssh", "settings"), ("~/.ssh/nothing-here", "settings"),
    ("~/code/../.config/x", "settings"), ("~/Library/Mobile Documents/x", "settings"), ("~/lIBRARY", "settings"),
    ("~/code/.hidden", "settings"), ("~/lobby/teams", "settings"), ("~/outer", "settings"),
    ("~/none", "not_found"), ("~/file.txt", "not_found"), ("~/a\nb", "not_found"), ("~/a\u202eb", "not_found"), ("~/a\u2028b", "not_found"), ("~root", "not_found"),
])
def test_places_no_folder_is_given_from(home, folder, reason):
    (home / "file.txt").write_text("x")
    answer = _refused(folder, private=[str(home / "lobby"), str(home / "outer/install")])
    assert answer == {"state": "refused", "reason": reason, "names": [], "message": pf.SENTENCES[reason]}


def test_a_private_place_is_refused_without_looking(home):
    never = [sys.executable, "-c", "raise SystemExit('looked')"]
    for folder in ("~/.ssh", "~/.ssh/id_rsa", "/etc/passwd", "~/Library/Keychains"):
        assert _refused(folder, helper=never)["reason"] in ("settings", "outside_home")


def test_a_link_to_a_private_place_is_refused_and_does_not_say_where_it_leads(home, tmp_path):
    (home / ".ssh").mkdir()
    (tmp_path / "elsewhere").mkdir()
    (home / "one").symlink_to(home / ".ssh")
    (home / "two").symlink_to(tmp_path / "elsewhere")
    one, two = _refused(home / "one"), _refused(home / "two")
    assert one == two and one["reason"] == "leads_away" and str(tmp_path) not in json.dumps(one)


def test_a_folder_a_team_has_or_one_around_or_inside_it(plain):
    for team_folder in (plain, plain / "src", plain.parent):
        answer = _refused(plain, taken=[("engineering", str(team_folder))])
        assert (answer["reason"], answer["message"]) == (
            "taken", "engineering already works on this folder, or on one inside or around it.")
    assert pf.look(str(plain), taken=[("engineering", str(plain.parent / "shop-2"))])["state"] == "ready"


def test_unsaved_work_in_every_form(repo):
    _files(repo, {"new.txt": "new"})
    _git(repo, "add", "new.txt")
    assert _refused(repo)["names"] == ["new.txt"]
    _commit(repo)
    (repo / "index.html").write_text("<h1>Shoe</h1>")  # the same length
    assert _refused(repo)["reason"] == "changed"
    _git(repo, "update-index", "--assume-unchanged", "index.html")
    assert _refused(repo)["names"] == ["index.html"]
    _git(repo, "update-index", "--no-assume-unchanged", "index.html")
    _git(repo, "checkout", "-q", "index.html")
    (repo / "src/app.js").unlink()
    assert _refused(repo)["names"] == ["src/app.js"]


def test_a_key_file_in_git_now_or_earlier(repo):
    _files(repo, {"conf/.env": "KEY=secret-value"})
    _commit(repo)
    answer = _refused(repo)
    assert (answer["reason"], answer["names"], answer["choice"]) == ("key_in_git", ["conf/.env"], "without_history")
    assert "secret-value" not in json.dumps(answer)
    today = pf.look(str(repo), history=False)
    assert (_behind(today), today["files"], today["history"]) == ({"conf/.env": "key"}, 2, False)
    _git(repo, "rm", "-q", "conf/.env")
    _git(repo, "commit", "-q", "-m", "Remove it")
    assert _refused(repo)["names"] == ["conf/.env"]
    assert _behind(pf.look(str(repo), history=False)) == {}


def test_a_key_file_that_only_a_merge_added(repo):
    _git(repo, "checkout", "-q", "-b", "side")
    _files(repo, {"side.txt": "s"})
    _commit(repo)
    _git(repo, "checkout", "-q", "main")
    _files(repo, {"main.txt": "m"})
    _commit(repo)
    _git(repo, "merge", "-q", "--no-commit", "side")
    _files(repo, {"id_rsa": "x"})
    _commit(repo, "Merge")
    _git(repo, "rm", "-q", "id_rsa")
    _git(repo, "commit", "-q", "-m", "Gone")
    assert _refused(repo)["names"] == ["id_rsa"]


def test_git_shapes_that_are_not_supported(repo, home):
    git = repo / ".git"
    assert _refused(repo / "src")["names"] == ["shop"]
    _git(repo, "worktree", "add", "-q", str(home / "tree"))
    assert _refused(home / "tree")["reason"] == "git_unsupported"
    _git(home, "clone", "-q", "--bare", str(repo), "bare")
    assert _refused(home / "bare")["reason"] == "git_unsupported"
    _git(home, "clone", "-q", "--shared", str(repo), "shared")
    assert _refused(home / "shared")["reason"] == "git_unsupported"
    _git(home, "clone", "-q", "--depth=1", f"file://{repo}", "shallow")
    assert _refused(home / "shallow")["reason"] == "partial"
    for name, reason in (("MERGE_HEAD", "busy"), ("shallow", "partial")):
        (git / name).write_text("")
        assert _refused(repo)["reason"] == reason
        (git / name).unlink()
    for key, value, reason in (("extensions.partialClone", "origin", "partial"), ("remote.o.promisor", "true", "partial"),
                               ("core.sparseCheckout", "true", "partial"), ("core.worktree", "/", "git_unsupported")):
        kept = (git / "config").read_text()
        _git(repo, "config", key, value)
        assert _refused(repo)["reason"] == reason
        (git / "config").write_text(kept)
    for name in ("objects/pack/x", "objects/info/commit-graph", "objects/zz"):
        (git / name).parent.mkdir(parents=True, exist_ok=True)
        (git / name).symlink_to(home)
        assert _refused(repo)["reason"] == "git_unsupported"
        (git / name).unlink()
    _git(repo, "checkout", "-q", "--detach")
    assert _refused(repo)["reason"] == "no_branch"
    (git / "HEAD").write_text("ref: refs/heads/../../../../.ssh/id_rsa\n")
    assert _refused(repo)["reason"] == "git_unsupported"
    (git / "HEAD").write_text("ref: refs/heads/empty\n")
    assert _refused(repo)["reason"] == "nothing_saved"


def _forged_tree(repo, name):
    """A commit that names *name* as a file, which git itself would never make."""
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, env=ENV, input=b"x", capture_output=True).stdout
    tree = b"100644 " + name.encode() + b"\0" + bytes.fromhex(blob.decode().strip())
    done = subprocess.run(["git", "hash-object", "-w", "-t", "tree", "--literally", "--stdin"], cwd=repo, env=ENV,
                          input=tree, capture_output=True, check=True)
    commit = subprocess.run(["git", "commit-tree", done.stdout.decode().strip(), "-m", "x"], cwd=repo, env=ENV,
                            capture_output=True, check=True).stdout.decode().strip()
    (repo / ".git/refs/heads/main").write_text(commit + "\n")


def test_a_name_in_gits_records_never_leads_outside(repo, home):
    (home / ".ssh").mkdir()
    (home / ".ssh/there").write_text("x")
    answers = []
    for name in ("../.ssh/there", "../.ssh/nothere", str(home / ".ssh/there"), ".GIT/config", "."):
        _forged_tree(repo, name)
        answers.append(_refused(repo))
    assert all(answer == answers[0] for answer in answers)
    assert (answers[0]["reason"], answers[0]["names"]) == ("git_unsupported", [])


def test_a_tracked_folder_that_became_a_link_is_not_followed(repo, tmp_path):
    outside = tmp_path / "outside"
    _files(outside, {"app.js": "go()", ".gitattributes": "* filter=x\n"})
    (repo / "src/app.js").unlink()
    (repo / "src").rmdir()
    (repo / "src").symlink_to(outside)
    assert (_refused(repo)["reason"], _refused(repo)["names"]) == ("changed", ["src/app.js"])


def test_a_ref_folder_that_is_a_link_is_not_followed(repo, tmp_path):
    (repo / ".git/refs").rename(tmp_path / "refs")
    (repo / ".git/refs").symlink_to(tmp_path / "refs")
    assert _refused(repo)["reason"] == "git_unsupported"


def test_a_commit_graph_that_hides_a_commit_is_not_believed(repo):
    _files(repo, {"id_rsa": "x"})
    _commit(repo)
    _git(repo, "rm", "-q", "id_rsa")
    _git(repo, "commit", "-q", "-m", "Gone")
    _git(repo, "commit-graph", "write", "--reachable")
    graph = repo / ".git/objects/info/commit-graph"
    data = bytearray(graph.read_bytes())
    chunks = {bytes(data[at:at + 4]): int.from_bytes(data[at + 4:at + 12], "big") for at in range(8, 8 + 12 * data[6], 12)}
    for at in range(3):  # each commit: its tree, then its first parent; this number says that it has none
        data[chunks[b"CDAT"] + 36 * at + 20:chunks[b"CDAT"] + 36 * at + 24] = b"\x70\0\0\0"
    data[-20:] = hashlib.sha1(data[:-20]).digest()
    graph.chmod(0o600)
    graph.write_bytes(data)
    count = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=repo, env=ENV, capture_output=True, text=True).stdout
    assert count == "1\n"  # git itself believes it
    assert _refused(repo)["names"] == ["id_rsa"]


def test_a_git_in_the_folder_is_never_the_one_that_runs(repo, tmp_path, monkeypatch):
    _files(repo, {"git": f"#!/bin/sh\ntouch '{tmp_path}/ran'\n"})
    (repo / "git").chmod(0o755)
    _commit(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", ":.:" + os.environ["PATH"])
    assert pf.look(str(repo))["files"] == 3 and not (tmp_path / "ran").exists()


def test_the_name_of_a_folder_above_is_told_only_to_somebody_who_gave_it(home):
    _files(home / "Private name/sub", {"a.txt": "a"})
    _git(home / "Private name", "init", "-q")
    (home / "link").symlink_to(home / "Private name/sub")
    assert _refused(home / "Private name/sub")["names"] == ["Private name"]
    answer = _refused(home / "link")
    assert answer["reason"] == "inside_git" and "Private" not in json.dumps(answer)


def test_ordinary_projects_are_not_refused_for_a_complaint_of_gits(repo, home):
    _files(repo, {".gitattributes": "!foo text\n*.x -bad!name\n", "s/.gitattributes": "[attr]mine text\n"})
    (repo / "t").mkdir()
    (repo / "t/.gitattributes").symlink_to("../.gitattributes")
    _commit(repo)
    # The person's own files: an ignore list and a filter that aren't the project's.
    _files(home, {".config/git/attributes": "* filter=mine\n", ".config/git/ignore": "*.js\n"})
    _git(repo, "config", "extensions.worktreeConfig", "true")
    (repo / ".git/config.worktree").write_text("[core]\n\tsparseCheckout = false\n")
    assert pf.look(str(repo))["files"] == 5
    (repo / ".git/config.worktree").write_text("[core]\n\tsparseCheckout = true\n")
    assert _refused(repo)["reason"] == "partial"


def test_the_persons_own_line_ending_setting_counts(repo, home):
    _files(repo, {"win.txt": "one\n"})
    _commit(repo)
    _files(repo, {"win.txt": "one\r\n"})
    assert _refused(repo)["reason"] == "changed"
    _files(home, {".gitconfig": "[include]\n\tpath = ~/.gitmore\n", ".gitmore": "[core]\n\tautocrlf = input\n"})
    assert pf.look(str(repo))["files"] == 3


def test_a_reftable_project_is_not_called_empty(home):
    folder = home / "new"
    _files(folder, {"a.txt": "a"})
    if subprocess.run(["git", "init", "-q", "--ref-format=reftable", "."], cwd=folder, env=ENV, capture_output=True).returncode:
        pytest.skip("this git has no reftable")
    _commit(folder)
    assert _refused(folder)["reason"] == "git_unsupported"


def test_a_staged_version_that_is_no_longer_in_the_folder(repo):
    kept = (repo / "index.html").read_bytes()
    (repo / "index.html").write_text("staged")
    _git(repo, "add", "index.html")
    (repo / "index.html").write_bytes(kept)
    assert _refused(repo)["names"] == ["index.html"]


def test_what_git_passes_over_in_a_plain_folder_is_named(plain):
    (plain / "nothing/here").mkdir(parents=True)
    os.mkfifo(plain / "pipe")
    behind = _behind(pf.look(str(plain)))
    assert behind == {"nothing/here/": "empty", "pipe": "special"}
    (plain / "old").mkdir()
    (plain / "old/.git").write_text("gitdir: /etc\n")
    assert (_refused(plain)["reason"], _refused(plain)["names"]) == ("inner_git", ["old"])


def test_what_git_passes_over_in_a_git_folder_is_named_too(repo):
    os.mkfifo(repo / "pipe")
    (repo / "nothing").mkdir()
    _files(repo, {"src/.git/notes": "x", "new/a.txt": "a"})
    assert _behind(pf.look(str(repo))) == {"pipe": "special", "nothing/": "empty", "src/.git": "inner",
                                           "new/": "not_in_git"}
    _files(repo, {"node_modules/m/i.js": "x", "node_modules/m/.git/x": "x"})
    _git(repo, "add", "node_modules/m/i.js")
    _git(repo, "commit", "-q", "-m", "Cache")
    assert _behind(pf.look(str(repo)))["node_modules/m/.git"] == "inner"
    os.mkfifo(repo / "new/.gitignore")
    assert _refused(repo)["reason"] == "git_unsupported"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
@pytest.mark.parametrize("git", (False, True))
def test_a_part_that_stays_behind_anyway_may_be_unreadable(plain, git):
    _files(plain, {".gitignore": "database\n"})
    if git:
        _git(plain, "init", "-q", "-b", "main")
        _commit(plain)
    (plain / "database").mkdir()
    (plain / "database").chmod(0)
    try:
        assert _behind(pf.look(str(plain))) == {"database/": "unreadable" if git else "ignored"}
    finally:
        (plain / "database").chmod(0o700)


def test_a_line_break_in_a_real_name_never_borrows_another_folders_history(home, repo):
    odd = home / "shop\ny"
    (odd / ".git/objects").mkdir(parents=True)
    (home / "link").symlink_to(odd)
    assert _refused(home / "link")["reason"] == "git_unsupported"


def test_a_helper_nobody_waits_for_ends_with_its_git(plain, tmp_path):
    slow = tmp_path / "bin"
    slow.mkdir()
    (slow / "git").write_text(f"#!/bin/sh\necho $$ > '{tmp_path}/pid'\nexec sleep 30\n")
    (slow / "git").chmod(0o755)
    helper = subprocess.Popen([sys.executable, "-I", scan.__file__], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                              start_new_session=True, env={**os.environ, "PATH": f"{slow}:{os.environ['PATH']}"})
    (tmp_path / "scratch").mkdir()
    helper.communicate(json.dumps({"path": str(plain), "home": str(plain.parent), "private": [], "taken": [],
                                   "history": True, "scratch": str(tmp_path / "scratch"), "seconds": 2}).encode(), timeout=20)
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


def test_a_git_project_inside(repo, home):
    inner = repo / "inner"
    _files(inner, {"a.txt": "a"})
    _git(inner, "init", "-q", "-b", "main")
    _commit(inner)
    assert _behind(pf.look(str(repo))) == {"inner/": "not_in_git"}  # git doesn't know it: it stays behind
    _git(repo, "add", "inner")
    _git(repo, "commit", "-q", "-m", "Inner")
    assert (_refused(repo)["reason"], _refused(repo)["names"]) == ("inner_git", ["inner"])
    _files(home / "loose", {"a.txt": "a"})
    inner.rename(home / "loose/inner")
    assert _refused(home / "loose")["names"] == ["inner"]


@pytest.mark.parametrize("target", ["/etc/hosts", "../secret", "src/../../secret", "up/../../x", ".git/config", ".//.GIT/config"])
def test_links_that_lead_outside(plain, target):
    (plain / "up").symlink_to("src")
    (plain / "link").symlink_to(target)
    answer = _refused(plain)
    assert (answer["reason"], answer["names"]) == ("link_outside", ["link"])
    assert target not in json.dumps(answer)


def test_links_that_stay_inside(plain):
    (plain / "src/page").symlink_to("../index.html")
    (plain / "app").symlink_to("src/app.js")
    (plain / "code").symlink_to("src")
    (plain / "through").symlink_to("code/../index.html")
    found = pf.look(str(plain))
    assert (found["files"], found["broken_links"]) == (6, [])


def test_links_to_what_stays_behind_are_named(plain):
    _files(plain, {".env": "KEY=1", ".gitignore": "out\n"})
    (plain / "out").symlink_to("/etc")
    links = {"key": ".env", "hosts": "out/hosts", "gone": "nothing", "round": "round", "back": "out/../index.html",
             "over": "none/../index.html", "file": "index.html/../src"}
    for name, target in links.items():
        (plain / name).symlink_to(target)
    assert pf.look(str(plain))["broken_links"] == sorted(links)


def test_limits(plain, monkeypatch, home):
    small = f"import runpy, sys; sys.argv=['x']; g=runpy.run_path({scan.__file__!r}); g['scan'].__globals__.update(LIMIT); g['main']()"
    def with_limit(**limit):
        return [sys.executable, "-I", "-c", small.replace("LIMIT", repr(limit))]
    assert _refused(plain, helper=with_limit(MAX_FILES=1))["reason"] == "too_many"
    assert _refused(plain, helper=with_limit(MAX_FILE_BYTES=5))["names"] == ["index.html"]
    assert _refused(plain, helper=with_limit(MAX_BYTES=5))["reason"] == "too_large"
    monkeypatch.setattr(pf.shutil, "disk_usage", lambda path: type("Use", (), {"free": 10}))
    assert _refused(plain)["reason"] == "no_room"
    (home / "nothing").mkdir()
    assert _refused(home / "nothing")["reason"] == "empty"


def test_two_names_a_mac_takes_for_one():
    with pytest.raises(scan.Refused) as refused:
        scan._same_names(["src/a.js", "Src/b.js"])
    assert refused.value.answer["reason"] == "same_name"
    with pytest.raises(scan.Refused):
        scan._same_names(["caf\u00e9", "cafe\u0301"])
    scan._same_names(["src/a.js", "src/b.js"])


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_part_the_account_cannot_read_is_never_left_out_silently(plain):
    (plain / "closed").mkdir()
    (plain / "closed").chmod(0)
    try:
        assert _refused(plain)["reason"] == "unreadable"
        _git(plain, "init", "-q", "-b", "main")
        _git(plain, "add", "index.html", "src")
        _git(plain, "commit", "-q", "-m", "Work")
        # Nothing in it is saved in git, so nothing of it would come along.
        assert _behind(pf.look(str(plain))) == {"closed/": "unreadable"}
    finally:
        (plain / "closed").chmod(0o700)


def test_names_are_shown_safely_and_at_most_three(plain):
    for name in ("a\u202egnp.exe", "b", "c", "d"):
        (plain / name).symlink_to("/x")
    answer = _refused(plain)
    assert answer["names"] == ["a\ufffdgnp.exe", "b", "c"] and "and 1 more" in answer["message"]


def test_key_names():
    for name in (".env", ".ENV.local", "prod.env", "a/id_ed25519", "credentials.json", ".aws/config", ".aws/", "x.p12",
                 "serviceAccountKey.json", "shop-firebase-adminsdk-x1.json", "id_ed25519_github", "id_rsa.old", "AuthKey_X.p8",
                 ".dev.vars", ".env_prod", ".env~", ".env ", "x\ny.env", ".ssh/known_hosts",
                 "id_rsa copy", "id_rsa 2", "id_rsa2", "id_rsa(1)", "service-account.json", "service_account_prod.json",
                 ".env.test.local", "test-prod.env", ".env copy", ".env2", ".aws/id_rsa", ".aws/credentials.bak",
                 ".aws/sso/cache/a.json", ".aws/cli/cache/a.json",
                 ".credentials.json", ".credentials.json.sealed", ".credentials.json 2", ".credentials", ".device-keys.json",
                 ".secrets/id_rsa", ".secrets/.env"):
        assert scan.key_kind(name) == "key", name
    for name in (".env.example", ".env.production.example", ".env.local.sample", "example.env", "config/sample.env",
                 ".env.schema", ".env.test", "ca.pem", "terraform.tfstate.backup", ".npmrc", "secrets.yml", ".envrc",
                 "docs/service-accounts.json", ".aws/task-definition.json",
                 "credentials/prod.json", ".env.example copy", "secrets.txt", "secret.txt", "google_credentials.json",
                 "aws-credentials.json", "googleCredentials.json", "application_default_credentials.json", ".secrets",
                 ".secrets.toml", ".secrets/token", ".secrets/", "local/.secrets/prod/api_key", ".secrets/readme-token"):
        assert scan.key_kind(name) == "maybe", name
    for name in ("environment.ts", "env.js", "id_rsa.pub", "id_ed25519_github.pub", "id_rsa_test.go", "keys.py",
                 "src/credentials.py", "src/credentials/index.ts", "device-keys.ts", "secrets.example.txt",
                 "credentials.prod.json", "example_credentials.json", "sampleCredentials.json", "secrets/token",
                 ".secrets.baseline", ".secrets/.gitignore", ".secrets/.gitkeep", ".secrets/.gitattributes",
                 ".secrets/README", ".secrets/readme.md", ".secrets/token.example", ".secrets/prod.sample",
                 ".secrets/key.template"):
        assert scan.key_kind(name) is None, name
    assert (scan.key_part("a/.ssh/config"), scan.key_part("a/.aws/config"), scan.key_part(".env")) == (
        "a/.ssh", "a/.aws/config", ".env")


# --- A computer that doesn't let us in ------------------------------------------------------------

def test_a_folder_the_computer_guards_is_told_at_once_with_the_one_command(plain):
    assert scan.open_reason(OSError(errno.EPERM, "")) == "blocked"
    assert scan.open_reason(OSError(errno.EACCES, "")) == "unreadable"
    began = time.monotonic()
    answer = _refused(plain, helper=["/bin/sh", "-c", "sleep 30 & sleep 30"], open_seconds=0.3)
    assert time.monotonic() - began < 5
    assert (answer["reason"], answer["command"]) == ("blocked", "claudlobby project look ~/shop")
    assert answer["message"] == f"{pf.SENTENCES['silent']} At the computer, open a terminal and run: {answer['command']}"
    said = '{"refused": {"reason": "blocked", "names": [], "count": 0}}'
    answer = _refused(plain, helper=["/bin/echo", said])
    assert answer["reason"] == "blocked" and answer["message"].startswith(pf.SENTENCES["blocked"])


def test_a_look_that_never_ends_is_stopped_with_everything_it_started(plain, tmp_path):
    started = tmp_path / "pid"
    helper = ["/bin/sh", "-c", f"echo '{{\"opened\": true}}'; sleep 30 & echo $! > '{started}'; wait"]
    assert _refused(plain, helper=helper, look_seconds=1)["reason"] == "no_answer"
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(int(started.read_text()), 0)


@pytest.mark.parametrize("said", ["", "not json", "[]", '{"refused": {}}', '{"refused": {"reason": "new", "names": ["x"], "count": 1}}'])
def test_an_answer_it_does_not_know_says_nothing_more(plain, said):
    answer = _refused(plain, helper=["/bin/echo", said])
    assert (answer["reason"], answer["names"]) == ("git_unreadable", [])


def test_every_reason_has_its_sentence():
    source = Path(scan.__file__).read_text()
    assert set(re.findall(r'(?:Refused\(|return |if away else |"reason": )"([a-z_]+)"', source)) - {"key", "maybe"} <= set(
        pf.SENTENCES)
    assert set(re.findall(r'FolderRefused\("(\w+)"', Path(pf.__file__).read_text())) <= set(pf.SENTENCES)


# --- The command ----------------------------------------------------------------------------------

def _run(capsys, *argv):
    import argparse
    from claudlobby.commands._project_parsers import register_project_look

    parser = argparse.ArgumentParser()
    register_project_look(parser.add_subparsers())
    args = parser.parse_args(["look", *argv])
    args.seed, args.root, args.fleet = False, None, None
    code = args.func(args)
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture
def command(monkeypatch, tmp_path):
    from claudlobby.commands import project_look

    for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE", "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(tmp_path / "lobby"))
    (tmp_path / "lobby").mkdir()
    monkeypatch.setattr(project_look, "_teams", lambda args: ([("engineering", str(Path.home() / "theirs"))], True))
    return project_look


def test_the_command_says_what_would_be_given(repo, command, capsys):
    _files(repo, {"notes.txt": "mine"})
    code, out, _ = _run(capsys, str(repo), "--bots", "4")
    assert code == 0 and "Git project, branch main, with its history. 2 files; less than 1 MB for 4 bots" in out
    assert "notes.txt  (git doesn't know it)" in out and "A key written inside another file is not found." in out


def test_the_command_takes_a_folder_from_where_the_person_is(repo, command, capsys, monkeypatch):
    monkeypatch.chdir(repo.parent)
    answer = json.loads(_run(capsys, "shop", "--json")[1])
    assert (answer["ok"], answer["data"]["branch"], answer["data"]["teams_checked"]) == (True, "main", True)


def test_the_command_knows_the_folders_teams_work_in(home, command, capsys):
    (home / "theirs").mkdir()
    code, out, _ = _run(capsys, "~/theirs", "--json")
    assert (code, json.loads(out)["data"]["reason"]) == (4, "taken")


def test_a_mistyped_option_answers_in_json_too(capsys):
    from claudlobby.command_result import ResultArgumentParser
    from claudlobby.commands._project_parsers import register_project_look

    parser = ResultArgumentParser()
    register_project_look(parser.add_subparsers(dest="domain").add_parser("project").add_subparsers())
    with pytest.raises(SystemExit) as stopped:
        parser.parse_args(["project", "look", "shop", "--bot", "x", "--json", "--nope"])
    answer = json.loads(capsys.readouterr().out)
    assert (stopped.value.code, answer["command"], answer["error"]["code"]) == (2, "project.look", "invalid_argument")


def test_only_a_person_may_look(repo, command, capsys, monkeypatch):
    monkeypatch.setenv("BOT_ID", "lead")
    code, out, err = _run(capsys, str(repo))
    assert code == 4 and "main" not in out + err


def test_a_refused_look_prints_no_path_and_no_target(plain, command, capsys):
    (plain / "link").symlink_to("/etc/hosts")
    code, out, _ = _run(capsys, str(plain), "--json")
    assert code == 4 and str(plain) not in out and "/etc/hosts" not in out


def test_what_git_tidies_up_while_we_look_doesnt_matter(repo, monkeypatch):
    """After a commit git works on in the background: a lock comes and goes, and single objects move into a pack."""
    objects, real = repo / ".git/objects", os.walk
    size = scan._objects(str(repo / ".git"))
    _files(objects, {"maintenance.lock": "", "zz/gone": "x"})

    def late(top, **asked):
        for step in real(top, **asked):
            (objects / "maintenance.lock").unlink(missing_ok=True)
            shutil.rmtree(objects / "zz", ignore_errors=True)
            yield step
    monkeypatch.setattr(scan.os, "walk", late)
    assert scan._objects(str(repo / ".git")) == size
