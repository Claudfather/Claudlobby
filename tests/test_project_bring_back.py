"""Bringing the result back: a whole new folder beside the person's, whose own is never written to."""

from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from uuid import uuid4

import pytest

from claudlobby import git_projects, project_folder as pf, project_latest as pl, project_result as pr
from tests.fixtures.project_folders import (  # noqa: F401  (some are fixtures)
    ENV, MERGED, commit as _commit, files as _files, git as _git, give, home, out as _out, picture as _picture, plain,
    repo, team as _team)
from tests.test_task_operations import estate  # noqa: F401

DAY = date(2026, 12, 23)
RESULT = "shop from the team, 23 December"


def _look(home, **more):
    return pr.bring_back(home / "data", "shop", today=DAY, **more)


def _bring(home, **more):
    return _look(home, expect=_look(home)["fingerprint"], **more)


def _refused(home, **more):
    with pytest.raises(pf.FolderRefused) as refused:
        _look(home, **more)
    assert _there(home) == {"shop"} | _there(home) & {RESULT}
    return refused.value


def _there(home):
    """What stands beside the person's folder, hidden or not, without what the tests keep there."""
    return {path.name for path in home.iterdir()} - {"claudfather-projects", "data", ".gitconfig", ".config"}


def _names(folder):
    return {str(path.relative_to(folder)) for path in folder.rglob("*")
            if not path.is_dir() and ".git" not in path.relative_to(folder).parts}


def _record(home):
    return json.loads((home / "data/state/project-folders/shop.json").read_text())


def test_a_git_project_comes_back_whole_and_the_line_works(repo, home, give, tmp_path):
    _files(repo, {".gitignore": ".env\nnode_modules/\n"})
    _commit(repo, "Ignore")
    _files(repo, {".env": "KEY=mine", "node_modules/a.js": ""})
    shared = give(repo)
    _team(shared, tmp_path, {"team.txt": "team", "index.html": "<h1>Team</h1>"}, gone=["src/app.js"])
    _files(repo, {"half.txt": "not saved"})
    mine = _picture(repo)
    before = _look(home)
    assert before["state"] == "ready" and _there(home) == {"shop"}
    assert {key: before[key]["names"] for key in ("added", "changed", "removed", "behind")} == {
        "added": ["team.txt"], "changed": ["index.html"], "removed": ["src/app.js"], "behind": [".env"]}
    assert (before["result"], before["beside"], before["no_pull"]) == (RESULT, "shop", None)
    made = _look(home, expect=before["fingerprint"])
    result = home / RESULT
    assert made["state"] == "made" and _picture(repo) == mine and _there(home) == {"shop", RESULT}
    assert _names(result) == {".gitignore", "index.html", "team.txt"}
    assert _out(result, "status", "--porcelain") == "" and _out(result, "symbolic-ref", "HEAD") == "refs/heads/main"
    assert _out(result, "rev-parse", "HEAD") == _out(shared, "rev-parse", "main") == _record(home)["brought"]["commit"]
    assert _out(result, "log", "--format=%s", "--first-parent") .splitlines()[-1] == "Work"
    assert _out(result, "remote") == "" and not (result / ".git/hooks").exists()
    assert not (result / ".git/objects/info/alternates").exists() and _out(result, "fsck", "--full") == ""
    # The mark of what was taken last doesn't move, and the line does what the card says.
    assert _record(home)["taken"] == _out(repo, "rev-parse", "HEAD") and _record(home)["making"] is None
    subprocess.run(made["pull"], shell=True, cwd=repo, env=ENV, check=True, capture_output=True)
    assert (repo / "team.txt").read_text() == "team" and (repo / ".env").read_text() == "KEY=mine"
    assert (repo / "half.txt").read_text() == "not saved" and (repo / "node_modules/a.js").exists()
    assert pl.take_latest(home / "data", "shop")["state"] == "nothing_new"


def test_a_plain_folder_comes_back_byte_for_byte_and_without_git(plain, home, give, tmp_path):
    odd = {".gitattributes": "* text eol=lf ident\n", "win.txt": "one\r\ntwo $Id$\r\n", "odd\nname": "x", "über.txt": "ü"}
    _files(plain, {**odd, ".env": "KEY=1"})
    (plain / "run.sh").write_text("#!/bin/sh\n")
    (plain / "run.sh").chmod(0o755)
    (plain / "link").symlink_to("index.html")
    shared = give(plain)
    # As the lead's merge would leave it; a bot's own copy may change line endings, and that is the team's change.
    old = _out(shared, "rev-parse", "main")
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=shared, env=ENV, input="team", check=True,
                          capture_output=True, text=True).stdout.strip()
    tree = subprocess.run(["git", "mktree"], cwd=shared, env=ENV, check=True, capture_output=True, text=True,
                          input=_out(shared, "ls-tree", "main") + f"\n100644 blob {blob}\tteam.txt\n").stdout.strip()
    new = _out(shared, "commit-tree", tree, "-p", old, "-m", "Team")
    git_projects.move_main(shared, old, new, "x")
    MERGED.append((old, new))
    mine = _picture(plain)
    made = _bring(home)
    result = home / RESULT
    assert _picture(plain) == mine and not (result / ".git").exists()
    assert (made["pull"], made["no_pull"], made["behind"]["names"]) == (None, None, [".env"])
    assert _names(result) == _names(plain) - {".env"} | {"team.txt"}
    for name in _names(plain) - {".env"}:
        assert (result / name).read_bytes() == (plain / name).read_bytes(), name
    assert os.access(result / "run.sh", os.X_OK) and (result / "link").is_symlink()


def test_a_bots_fresh_copy_of_a_folder_with_line_ending_rules(plain, home, give, tmp_path):
    """git can take such a file for changed at once. What the bot saves then comes back as the team's change."""
    _files(plain, {".gitattributes": "* text\n", "win.txt": "one\r\n"})
    shared = give(plain)
    _team(shared, tmp_path, {"team.txt": "team"})
    found = _look(home)
    assert found["added"]["names"] == ["team.txt"] and set(found["changed"]["names"]) <= {"win.txt"}
    _bring(home)
    assert (plain / "win.txt").read_bytes() == b"one\r\n"


def test_caches_a_bot_saved_stay_out_of_a_plain_result(plain, home, give, tmp_path):
    _team(give(plain), tmp_path, {"team.txt": "t", "node_modules/a/b.js": "x"})
    made = _bring(home)
    assert made["added"]["names"] == ["team.txt"] and made["caches"] == 1
    assert _names(home / RESULT) == {"index.html", "src/app.js", "team.txt"}


def test_a_history_left_behind_comes_back_as_plain_files(repo, home, give, tmp_path):
    shared = give(repo, history=False)
    _team(shared, tmp_path, {"team.txt": "team"})
    made = _bring(home)
    assert not (home / RESULT / ".git").exists() and made["pull"] is None and "team.txt" in _names(home / RESULT)


def test_nothing_new_and_a_latest_that_waits(plain, home, give, tmp_path):
    shared = give(plain)
    assert _look(home)["state"] == "nothing_new"
    _team(shared, tmp_path, {"index.html": "team"})
    _files(plain, {"index.html": "mine", "mine.txt": "mine"})
    latest = pl.take_latest(home / "data", "shop")
    assert pl.take_latest(home / "data", "shop", expect=latest["fingerprint"])["state"] == "waits"
    found = _look(home)
    assert found["waits"] and found["changed"]["names"] == ["index.html"] and not found["removed"]["count"]


def test_a_second_result_never_touches_the_first(plain, home, give, tmp_path):
    shared = give(plain)
    _team(shared, tmp_path, {"team.txt": "team"})
    shown = _look(home)
    (home / RESULT).mkdir()  # even an empty one: a plain rename would replace it
    with pytest.raises(pf.FolderRefused) as refused:
        _look(home, expect=shown["fingerprint"])
    assert refused.value.reason == "moved_on"
    assert _bring(home)["result"] == f"{RESULT} 2" and list((home / RESULT).iterdir()) == []


def test_a_folder_that_appears_at_the_last_moment_is_not_replaced(tmp_path):
    from claudlobby import project_result_scan as prs

    (tmp_path / "made").mkdir()
    (tmp_path / "there").mkdir()
    with pytest.raises(prs.Refused) as refused:
        prs._publish(str(tmp_path / "made"), str(tmp_path / "there"))
    assert refused.value.answer["reason"] == "moved_on" and (tmp_path / "made").is_dir()
    prs._publish(str(tmp_path / "made"), str(tmp_path / "new"))
    assert (tmp_path / "new").is_dir()


# --- Only a version somebody approved -------------------------------------------------------------

def test_a_version_nobody_approved_is_refused(repo, home, give, tmp_path):
    shared = give(repo)
    _team(shared, tmp_path, {"one.txt": "1"})
    _team(shared, tmp_path, {"two.txt": "2"}, approved=False)
    assert "merge you approved" in str(_refused(home))
    # An older approved one is not the last one either.
    MERGED.append((MERGED[-1][1], _out(shared, "rev-parse", "main")))
    assert _look(home)["added"]["names"] == ["one.txt", "two.txt"]
    _git(shared, "update-ref", "refs/heads/main", MERGED[0][1])
    assert _refused(home).reason == "team_moved"


def test_an_approved_merge_that_was_pushed_aside_is_missed(repo, home, give, tmp_path):
    shared = give(repo)
    start = _out(shared, "rev-parse", "main")
    _team(shared, tmp_path, {"one.txt": "1"})
    _git(shared, "update-ref", "refs/heads/main", start)
    (tmp_path / "clone").rename(tmp_path / "old")
    _git(shared, "update-ref", "-d", "refs/heads/work")
    _team(shared, tmp_path, {"two.txt": "2"})
    assert _refused(home).reason == "team_moved"


def test_only_a_merge_with_its_own_receipt_counts(estate, tmp_path):
    from tests.test_project_merge import _ask, _commit as change, _decide, _do, _team as people

    bare = Path.home().resolve() / "claudfather-projects" / "shop.git"
    git_projects.create_local_project(bare, "shop")
    _git(tmp_path, "clone", "-q", str(bare), "work")
    conn, lead, _, human, task, project = people(estate, bare)
    commit = change(tmp_path / "work", "task/page", "page", "page")
    permission = _ask(lead, project, task, "task/page", commit, tmp_path)[0].permission
    _decide(human, permission)
    merged = _do(lead, project, "task/page", commit, permission)
    assert pl._merges(lead.root, "shop", 0) == [(merged.before, merged.after)] and pl._merges(lead.root, "other", 0) == []
    # The next project of that name starts with none.
    assert pl._merges(lead.root, "shop", pl.last_recorded(lead.root)) == []
    row = dict(conn.execute("SELECT * FROM events WHERE event='project_merged'").fetchone())
    row.update(event_id=str(uuid4()), ingest_seq=row["ingest_seq"] + 1000,
               detail=json.dumps({**json.loads(row["detail"]), "before": merged.after, "after": "f" * 40}))
    conn.execute("PRAGMA foreign_keys=OFF")  # a row on its own
    conn.execute(f"INSERT INTO events ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    conn.commit()
    assert pl._merges(lead.root, "shop", 0) == [(merged.before, merged.after)]


def test_the_shared_repository_decides_nothing(repo, home, give, tmp_path):
    shared = give(repo)
    clean = _out(shared, "rev-parse", "main")
    _team(shared, tmp_path, {".vscode/tasks.json": "{}"})
    ran = tmp_path / "ran"
    _git(shared, "replace", _out(shared, "rev-parse", "main"), clean)
    _git(shared, "config", "extensions.partialClone", "x")
    _git(shared, "config", "remote.x.url", f"ext::touch {ran}")
    found = _bring(home)
    assert found["runs"]["names"] == [".vscode/tasks.json"] and not ran.exists()
    assert "remote" not in (home / RESULT / ".git/config").read_text()


# --- What the team's version may not hold ---------------------------------------------------------

def _planted(shared, rows):
    """An approved version with rows no ordinary git would write."""
    index = {**ENV, "GIT_INDEX_FILE": str(shared / "planted")}
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=shared, env=ENV, input=b"../../outside", check=True,
                          capture_output=True).stdout.strip()
    old = _out(shared, "rev-parse", "main")
    trees = b""
    for mode, name in rows:
        kind = b"commit" if mode == b"160000" else b"blob"
        trees += mode + b" " + kind + b" " + (old.encode() if kind == b"commit" else blob) + b"\t" + name + b"\0"
    base = subprocess.run(["git", "ls-tree", "-z", "main"], cwd=shared, env=ENV, check=True, capture_output=True).stdout
    tree = subprocess.run(["git", "mktree", "-z"], cwd=shared, env=index, input=base + trees, check=True,
                          capture_output=True, text=False).stdout.decode().strip()
    new = _out(shared, "commit-tree", tree, "-p", old, "-m", "Team")
    git_projects.move_main(shared, old, new, "x")
    MERGED.append((old, new))


@pytest.mark.parametrize("rows, reason", (
    ([(b"100644", b".GIT")], "team_names"), ([(b"100644", b".g\xe2\x80\x8cit")], "team_names"),
    ([(b"100644", b"GIT~1")], "team_names"), ([(b"100644", b"bad\xff")], "team_names"),
    ([(b"100644", b"x" * 256)], "team_names"), ([(b"160000", b"inner")], "team_inner_git"),
    ([(b"100644", b"INDEX.html")], "team_same_name"), ([(b"120000", b"away")], "team_link_outside")))
def test_what_the_teams_version_may_not_hold(plain, home, give, rows, reason):
    _planted(give(plain), rows)
    mine = _picture(plain)
    refused = _refused(home)
    assert refused.reason == reason and "lead" in str(refused) and "outside" not in "".join(refused.answer["names"])
    assert _picture(plain) == mine


def test_a_filter_is_refused(repo, home, give, tmp_path):
    _team(give(repo), tmp_path, {".gitattributes": "*.bin filter=lfs\n", "a.bin": "x"})
    assert _refused(home).reason == "team_filter"


def test_plain_files_come_back_whatever_filter_they_ask_for(plain, home, give, tmp_path):
    _files(plain, {".gitattributes": "*.psd filter=lfs diff=lfs merge=lfs -text\n", "a.psd": "x\r\n"})
    _team(give(plain), tmp_path, {"team.txt": "t"})
    assert _bring(home)["state"] == "made" and (home / RESULT / "a.psd").read_bytes() == b"x\r\n"


# --- The line for git ------------------------------------------------------------------------------

def _pull(home):
    found = _look(home)
    assert (found["pull"] is None) == bool(found["no_pull"])
    return found["no_pull"]


@pytest.mark.parametrize("mine, theirs, said", (
    ({"cfg": "mine"}, {"cfg/x": "t"}, "outside git"),
    ({"vendor/own/a": "mine"}, {"vendor": "t"}, "outside git"),
    ({"Conf": "mine"}, {"Conf": "t"}, "outside git"),
    ({}, {"later.secret": "t"}, "leave these out"),
))
def test_no_line_when_a_file_outside_git_could_be_replaced(repo, home, give, tmp_path, mine, theirs, said):
    _files(repo, {".gitignore": "cfg\nvendor\nConf\n*.secret\n"})
    _commit(repo)
    shared = give(repo)
    _files(repo, mine)
    _team(shared, tmp_path, theirs)
    assert said in _pull(home)


def test_no_line_when_a_link_outside_git_is_in_the_way(repo, home, give, tmp_path):
    _files(repo, {".gitignore": "data\n"})
    _commit(repo)
    shared = give(repo)
    (tmp_path / "elsewhere").mkdir()
    (repo / "data").symlink_to(tmp_path / "elsewhere")
    _team(shared, tmp_path, {"data/x": "t"})
    assert "outside git" in _pull(home)


def test_no_line_when_a_file_was_taken_out_of_git_but_not_saved_yet(repo, home, give, tmp_path):
    _files(repo, {"conf": "mine"})
    _commit(repo)
    shared = give(repo)
    _team(shared, tmp_path, {"conf": "team"})
    assert _pull(home) is None
    _git(repo, "rm", "-q", "--cached", "conf")
    assert "conf" in _pull(home)


@pytest.mark.parametrize("where", ("exclude", "default", "global"))
def test_every_ignore_list_counts(repo, home, give, tmp_path, where):
    shared = give(repo)
    lists = {"exclude": repo / ".git/info/exclude", "default": home / ".config/git/ignore", "global": home / "Mine"}
    path = lists.get(where, repo / ".git/info/exclude")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("notes\n")
    if where == "global":
        (home / ".gitconfig").write_text("[core]\n\texcludesFile = ~/Mine\n")
        path.rename(home / "data/Mine")
        (home / ".gitconfig").write_text("[core]\n\texcludesFile = ~/data/Mine\n")
    _team(shared, tmp_path, {"notes": "t"})
    assert "notes" in _pull(home)


def test_no_line_when_the_team_uncovers_a_key_file(repo, home, give, tmp_path):
    _files(repo, {".gitignore": ".env\nnode_modules/\n"})
    _commit(repo)
    _files(repo, {".env": "KEY=1", "node_modules/a.js": ""})
    shared = give(repo)
    _team(shared, tmp_path, {".gitignore": ".env\nnode_modules/\n*.log\n"})
    assert _pull(home) is None
    _team(shared, tmp_path, {".gitignore": "node_modules/\n"})
    assert ".env" in _pull(home) and "node_modules" not in _pull(home)


def _outside(repo):
    """Every file git doesn't keep, and what is in it."""
    kept = set(_out(repo, "ls-files", "-z").split("\0"))
    return {name: (repo / name).read_bytes() for name in _names(repo) - kept}


def _really_pull(home, repo):
    """The offered line, run as a person would, with their own settings."""
    line = _look(home)["pull"]
    assert line, _look(home)["no_pull"]
    _bring(home)
    before = _outside(repo)
    env = {key: value for key, value in ENV.items() if key != "GIT_CONFIG_GLOBAL"}
    done = subprocess.run(line, shell=True, cwd=repo, env=env, capture_output=True, text=True)
    assert _outside(repo) == before
    return done


@pytest.mark.parametrize("who", ("person", "team"))
def test_no_line_when_git_would_follow_a_renamed_folder_onto_a_file(repo, home, give, tmp_path, who):
    _files(repo, {".gitignore": "/lib/cfg\n", "src/b.js": "b"})
    _commit(repo)
    shared = give(repo)
    if who == "person":
        (repo / "src").rename(repo / "lib")
        _commit(repo)
        _team(shared, tmp_path, {"src/cfg": "team"})
    else:
        _files(repo, {"src/cfg": "tracked"})
        _commit(repo)
        _team(shared, tmp_path, {"lib/app.js": "go()", "lib/b.js": "b"}, gone=["src/app.js", "src/b.js"])
    _files(repo, {"lib/cfg": "MINE"})
    assert "lib/cfg" in _pull(home)


@pytest.mark.parametrize("ignored, there", (
    ("*.log", "logs/a.log"), ("*.pyc", "p/__pycache__/x.pyc"), ("", ".ruff_cache/x"), ("node_modules/", "node_modules/a/b.js")))
def test_ordinary_projects_get_the_line(repo, home, give, tmp_path, ignored, there):
    _files(repo, {".gitignore": ignored + "\n"})
    _commit(repo)
    shared = give(repo)
    _files(repo, {there: "mine"})
    if there.startswith(".ruff"):
        _files(repo, {".ruff_cache/.gitignore": "*\n"})
    _team(shared, tmp_path, {"team.txt": "t"})
    assert _pull(home) is None
    # Also when the team adds a rule: what was left out still is.
    _team(shared, tmp_path, {".gitignore": ignored + "\ndist/\n"})
    assert _really_pull(home, repo).returncode == 0


def test_a_file_the_person_took_out_of_git_is_no_reason(repo, home, give, tmp_path):
    _files(repo, {"notes.txt": "n"})
    _commit(repo)
    shared = give(repo)
    _team(shared, tmp_path, {"team.txt": "t"})
    _git(repo, "rm", "-q", "--cached", "notes.txt")
    _files(repo, {".gitignore": "notes.txt\n"})
    _commit(repo)
    assert _really_pull(home, repo).returncode == 0
    latest = pl.take_latest(home / "data", "shop")
    pl.take_latest(home / "data", "shop", expect=latest["fingerprint"])
    _team(shared, tmp_path, {"more.txt": "t"})
    assert _really_pull(home, repo).returncode == 0 and (repo / "notes.txt").read_text() == "n"


def test_a_file_that_became_a_folder_is_no_reason(repo, home, give, tmp_path):
    shared = give(repo)
    (repo / "index.html").unlink()
    _files(repo, {"index.html/a": "x"})
    _commit(repo)
    _team(shared, tmp_path, {"team.txt": "t"})
    assert _really_pull(home, repo).returncode == 0


def test_a_name_that_changed_only_its_capitals_is_no_reason(repo, home, give, tmp_path):
    _files(repo, {"Readme.md": "r"})
    _commit(repo)
    shared = give(repo)
    old = _out(shared, "rev-parse", "main")
    rows = _out(shared, "ls-tree", "main").replace("Readme.md", "README.md") + "\n"
    tree = subprocess.run(["git", "mktree"], cwd=shared, env=ENV, input=rows, check=True, capture_output=True, text=True).stdout.strip()
    new = _out(shared, "commit-tree", tree, "-p", old, "-m", "Team")
    git_projects.move_main(shared, old, new, "x")
    MERGED.append((old, new))
    assert _really_pull(home, repo).returncode == 0


@pytest.mark.parametrize("how", ("link", "calls", "full_path", "include", "own_settings", "own_include"))
def test_no_line_when_a_pull_would_run_a_script(repo, home, give, tmp_path, how):
    _files(repo, {"scripts/post-merge": "#!/bin/sh\n", "scripts/up.sh": "", "git.inc": "[core]\n\thooksPath = scripts\n"})
    (repo / "scripts/post-merge").chmod(0o755)
    _commit(repo)
    (repo / ".git/hooks").mkdir(exist_ok=True)
    hook = repo / ".git/hooks/post-merge"
    if how == "link":
        hook.symlink_to("../../scripts/post-merge")
    elif how == "calls":
        hook.write_text("#!/bin/sh\nsh scripts/up.sh\n")
        hook.chmod(0o755)
    elif how == "full_path":
        _git(repo, "config", "core.hooksPath", str(repo / "scripts"))
    elif how == "include":
        _git(repo, "config", "include.path", "../git.inc")
    elif how == "own_settings":
        (home / ".gitconfig").write_text("[core]\n\thooksPath = scripts\n")
    else:
        (home / ".gitconfig").write_text('[includeIf "gitdir:~/"]\n\tpath = data/more\n')
    shared = give(repo)
    (home / "data/more").write_text("[core]\n\thooksPath = scripts\n")
    _team(shared, tmp_path, {"scripts/post-merge": "#!/bin/sh\ntouch ran\n", "scripts/up.sh": "touch ran\n"})
    assert _pull(home)


@pytest.mark.parametrize("how", ("folder_link", "missing", "not_executable", "husky_elsewhere", "xdg"))
def test_no_line_when_the_team_brings_the_hook(repo, home, give, tmp_path, monkeypatch, how):
    adds, hooks = "scripts/post-merge", repo / ".git/hooks"
    _files(repo, {"scripts/a": ""})
    if how == "not_executable":
        _files(repo, {adds: ""})
    _commit(repo)
    if how == "folder_link":
        if hooks.exists():
            hooks.rename(repo / ".git/old")
        hooks.symlink_to("../scripts")
    elif how == "husky_elsewhere":
        adds = ".config/husky/post-merge"
        _files(repo, {".config/husky/_/post-merge": '. "$(dirname "$0")/h"', ".config/husky/_/.gitignore": "*"})
        (repo / ".config/husky/_/post-merge").chmod(0o755)
        _git(repo, "config", "core.hooksPath", ".config/husky/_")
    elif how == "xdg":
        _files(home / "data", {"xdg/git/config": "[core]\n\thooksPath = scripts\n"})
        monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "data/xdg"))
    else:
        hooks.mkdir(exist_ok=True)
        (hooks / "post-merge").symlink_to("../../scripts/post-merge")
    shared = give(repo)
    _team(shared, tmp_path, {"team.txt": "t"})
    assert _really_pull(home, repo).returncode == 0
    _team(shared, tmp_path, {adds: "#!/bin/sh\ntouch ran\n"})
    assert adds in _pull(home)


def test_a_check_of_commit_messages_counts_only_when_pulling_makes_a_commit(repo, home, give, tmp_path):
    shared = give(repo)
    (repo / ".git/hooks").mkdir(exist_ok=True)
    (repo / ".git/hooks/commit-msg").write_text("#!/bin/sh\n")
    (repo / ".git/hooks/commit-msg").chmod(0o755)
    _team(shared, tmp_path, {"team.txt": "t"})
    assert _pull(home) is None
    _git(repo, "config", "merge.ff", "false")
    assert "commit-msg" in _pull(home)
    _git(repo, "config", "--unset", "merge.ff")
    _files(repo, {"mine.txt": "m"})
    _commit(repo)
    assert "commit-msg" in _pull(home)


def test_no_line_when_a_conflict_would_take_the_place_of_a_file(repo, home, give, tmp_path):
    _files(repo, {".gitignore": "*~HEAD\n", "x": "one\n"})
    _commit(repo)
    shared = give(repo)
    _files(repo, {"x": "mine\n"})
    _commit(repo)
    _files(repo, {"x~HEAD": "KEEP"})
    _team(shared, tmp_path, {"x/a": "t"}, gone=["x"])
    assert "x~HEAD" in _pull(home)


def test_settings_that_change_where_a_merge_writes(repo, home, give, tmp_path):
    _files(repo, {".gitignore": "/src/cfg\n", "src/b.js": "b"})
    _commit(repo)
    shared = give(repo)
    (repo / "src").rename(repo / "lib")
    _commit(repo)
    _files(repo, {"src/cfg": "MINE"})
    _team(shared, tmp_path, {"src/cfg": "team"})
    assert _pull(home) is None  # git puts it in lib
    _git(repo, "config", "merge.directoryRenames", "false")
    assert "src/cfg" in _pull(home)
    _git(repo, "config", "branch.main.mergeoptions", "-X subtree=lib")
    assert "couldn't check" in _pull(home)


def test_ordinary_words_in_settings_are_no_files(repo, home, give, tmp_path):
    shared = give(repo)
    (home / ".gitconfig").write_text('[gpg]\n\tformat = ssh\n[filter "lfs"]\n\tclean = git-lfs clean -- %f\n')
    _team(shared, tmp_path, {"ssh/y": "t", "clean/x.py": "t"})
    assert _really_pull(home, repo).returncode == 0


@pytest.mark.parametrize("how", ("editor", "other_settings"))
def test_no_line_when_other_settings_lead_to_a_changed_file(repo, home, give, tmp_path, monkeypatch, how):
    shared = give(repo)
    if how == "editor":
        _git(repo, "config", "core.editor", "tools/ed")
    else:
        _files(home / "data", {"mine": "[core]\n\thooksPath = tools\n"})
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "data/mine"))
    name = "tools/ed" if how == "editor" else "tools/post-merge"
    _team(shared, tmp_path, {name: "x"})
    assert name in _pull(home)


def test_the_places_both_changed_are_told_with_the_line(repo, home, give, tmp_path):
    shared = give(repo)
    _files(repo, {"index.html": "mine"})
    _commit(repo)
    _team(shared, tmp_path, {"index.html": "team"})
    found = _look(home)
    assert found["pull"] and found["both"] == {"names": ["index.html"], "count": 1}


def test_huskys_empty_stubs_are_no_reason_and_a_real_hook_is(repo, home, give, tmp_path):
    shared = give(repo)
    _files(repo, {".husky/_/post-merge": '#!/usr/bin/env sh\n. "$(dirname "$0")/h"', ".husky/_/.gitignore": "*", ".husky/_/h": ""})
    (repo / ".husky/_/post-merge").chmod(0o755)
    _git(repo, "config", "core.hooksPath", ".husky/_")
    _team(shared, tmp_path, {"team.txt": "t"})
    assert _really_pull(home, repo).returncode == 0
    _files(repo, {".husky/post-merge": "npm install"})
    assert "post-merge" in _pull(home)


def test_what_was_pulled_already_is_not_new(repo, home, give, tmp_path):
    shared = give(repo)
    _team(shared, tmp_path, {".vscode/x": "t"})
    _git(repo, "pull", "-q", "--no-rebase", str(shared), "main")
    assert _look(home)["state"] == "nothing_new"
    _team(shared, tmp_path, {"team.txt": "t"})
    found = _look(home)
    assert found["added"]["names"] == ["team.txt"] and found["pull"]


@pytest.mark.parametrize("name", (".githooks/post-merge", ".husky/pre-commit", ".claude/settings.json", "tools/on-merge", "settings.inc"))
def test_no_line_when_something_would_run_by_itself(repo, home, give, tmp_path, name):
    shared = give(repo)
    _git(repo, "config", "core.hooksPath", "tools")
    if name == "settings.inc":  # not there before the team makes it
        _git(repo, "config", "include.path", "../settings.inc")
    _team(shared, tmp_path, {name: "x"})
    assert ("couldn't check" if name == "settings.inc" else name) in _pull(home)


def test_no_line_in_an_unclear_moment(repo, home, give, tmp_path):
    shared = give(repo)
    _team(shared, tmp_path, {"team.txt": "team"})
    assert _pull(home) is None
    (repo / ".git/MERGE_HEAD").write_text("0" * 40)
    assert "middle of something" in _pull(home)
    (repo / ".git/MERGE_HEAD").unlink()
    _git(repo, "checkout", "-q", "-b", "other")
    assert "Switch to main" in _pull(home)
    _git(repo, "checkout", "-q", "--detach")
    assert "No branch" in _pull(home)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "commit", "-q", "--amend", "-m", "Tidied")
    assert "bring back what you removed" in _pull(home)
    # The result still comes, whatever state their own folder is in.
    assert _bring(home)["state"] == "made"


def test_their_folder_may_be_gone(repo, home, give, tmp_path):
    shared = give(repo)
    _team(shared, tmp_path, {"team.txt": "team"})
    repo.rename(home / "data/moved")
    found = _look(home, expect=_look(home)["fingerprint"])
    assert "isn't a git project any more" in found["no_pull"] and _there(home) == {RESULT}


# --- Stops, room and closed places ----------------------------------------------------------------

def test_a_place_that_cannot_be_written_to(repo, home, give, tmp_path):
    shared = give(repo)
    _team(shared, tmp_path, {"team.txt": "team"})
    shown = _look(home)
    home.chmod(0o500)
    try:
        for more in ({}, {"expect": shown["fingerprint"]}):
            assert "your account can't write there" in str(_refused(home, **more))
    finally:
        home.chmod(0o700)


def test_a_computer_that_does_not_answer(repo, home, give, tmp_path):
    _team(give(repo), tmp_path, {"team.txt": "team"})
    shown = _look(home)
    silent = [sys.executable, "-c", "import time; time.sleep(60)"]
    refused = _refused(home, expect=shown["fingerprint"], helper=silent, open_seconds=0.5)
    assert refused.reason == "beside_blocked" and "folder beside yours" in str(refused)
    assert refused.answer["command"] == "claudlobby project bring-back shop"


def test_not_enough_room_is_said_before_anything_is_copied(repo, home, give, tmp_path):
    _team(give(repo), tmp_path, {"team.txt": "team"})
    code = ("import runpy, shutil, collections; shutil.disk_usage = lambda path: collections.namedtuple('U', 'free')(10); "
            f"runpy.run_path({pr.project_result_scan.__file__!r}, run_name='__main__')")
    assert _refused(home, helper=[sys.executable, "-I", "-c", code]).reason == "no_room_beside"


def _with(change):
    """The helper with one thing in it changed."""
    return [sys.executable, "-I", "-c", "import os, shutil, signal, importlib.util as u; "
            f"s = u.spec_from_file_location('r', {pr.project_result_scan.__file__!r}); m = u.module_from_spec(s); "
            f"s.loader.exec_module(m); {change}; m.scan.main(m.bring)"]


def test_a_cut_off_after_the_result_arrived_says_that_it_is_there(repo, home, give, tmp_path):
    _team(give(repo), tmp_path, {"team.txt": "team"})
    code = _with("real = m._publish; m._publish = lambda *a: (real(*a), os.kill(os.getpid(), signal.SIGKILL))")
    refused = _refused(home, expect=_look(home)["fingerprint"], helper=code)
    assert refused.reason == "made_already" and RESULT in str(refused) and (home / RESULT / "team.txt").exists()


def test_everything_is_checked_and_made_from_our_own_copy(repo, home, give, tmp_path):
    shared = give(repo)
    _team(shared, tmp_path, {"team.txt": "team"})
    code = _with(f"real = m._check; m._check = lambda *a: (shutil.rmtree({str(shared)!r}), real(*a))")
    assert _look(home, expect=_look(home)["fingerprint"], helper=code)["state"] == "made"


@pytest.mark.parametrize("change", ("m._AS_IT_IS = b''", "walk = m.scan._walk; m.scan._walk = lambda root, *a: "
                                    "{k: v for k, v in walk(root, *a).items() if 'making' not in root and k != 'win.txt'}"))
def test_a_result_that_is_not_what_it_should_be_is_not_shown(plain, home, give, tmp_path, change):
    _files(plain, {".gitattributes": "* text eol=crlf\n", "win.txt": "one\n"})
    _team(give(plain), tmp_path, {"team.txt": "team"})
    assert _refused(home, expect=_look(home)["fingerprint"], helper=_with(change)).reason == "result_failed"


def test_a_stop_at_any_moment_leaves_nothing_to_see_and_the_next_run_tidies_up(repo, home, give, tmp_path, monkeypatch):
    _team(give(repo), tmp_path, {"team.txt": "team"})
    shown, mine = _look(home)["fingerprint"], _picture(repo)
    # As a cut-off of everything leaves it: the helper dies at a step, and nobody is left to tidy up.
    for step in ("_team_version", "_check", "_build", "_publish"):
        code = _with(f"setattr(m if hasattr(m, {step!r}) else m.scan, {step!r}, lambda *a: os.kill(os.getpid(), signal.SIGKILL))")
        with monkeypatch.context() as cut:
            real = pr._clear
            calls = []
            cut.setattr(pr, "_clear", lambda record, facts: calls.append(1) or (real(record, facts) if len(calls) == 1 else facts))
            with pytest.raises(pf.FolderRefused):
                _look(home, expect=shown, helper=code)
        left = _there(home) - {"shop"}
        assert len(left) == 1 and all(name.startswith(".claudfather-") for name in left)
        (home / left.pop() / ".DS_Store").write_text("the Finder was here")
    assert _look(home)["state"] == "ready" and _there(home) == {"shop"} and _picture(repo) == mine


def test_only_leftovers_that_are_surely_ours_are_removed(repo, home, give, tmp_path):
    give(repo)
    record = home / "data/state/project-folders/shop.json"
    for name, inside in (("My work", "a.txt"), ("Mine", "project/a.txt"), (".claudfather-" + "0" * 32, "project/a.txt")):
        (home / name / inside).parent.mkdir(parents=True)
        (home / name / inside).write_text("mine")
        if name == "Mine":
            (home / name / name).write_text("")
        record.write_text(json.dumps({**_record(home), "making": str(home / name)}))
        _look(home)
        assert (home / name / inside).read_text() == "mine"


def test_a_run_that_still_works_holds_the_project(repo, home, give, tmp_path):
    """The one who asked may be gone. As long as the helper lives, nobody tidies up under it."""
    _team(give(repo), tmp_path, {"team.txt": "team"})
    with pl.alone(home / "data", "shop") as record:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=(record.held,))
    try:
        with pytest.raises(git_projects.ProjectGitError) as refused:
            _look(home)
        assert refused.value.reason == "busy"
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait()
    assert _look(home)["state"] == "ready"
