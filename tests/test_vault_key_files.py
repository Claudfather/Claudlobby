"""The doctor names a key or credential file that a vault's repository holds or would take (#1968).

Made-up repositories only.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import doctor, project_folder_scan, vault_key_files


def git(folder, *args):
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


def repository(folder, *, new=(), committed=()):
    folder.mkdir(parents=True, exist_ok=True)
    git(folder, "init", "-q")
    write(folder, *committed, "notes.md")
    git(folder, "add", "-A", "-f")
    git(folder, "commit", "-qm", "made up")
    write(folder, *new)
    return folder


def write(folder, *names):
    for name in names:
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text("made up\n")


def rows(*vaults, engine=None):
    return vault_key_files.rows([str(vault) for vault in vaults], lambda vault: engine)


def test_a_clean_vault_is_said_to_be_clean(tmp_path):
    vault = repository(tmp_path / "vault", new=("ideas.md", ".env.example", "config/.env.sample"))
    assert rows(vault) == [("pass", f"{vault}: no file is named like a key or credential file")]


def test_new_and_committed_files_are_named_on_one_line(tmp_path):
    vault = repository(tmp_path / "vault", committed=("id_rsa", "old.pem"), new=(".env", "secrets.yaml"))
    (vault / "old.pem").unlink()  # gone from the folder, still in history and in the index
    write(vault, ".gitignore")
    (vault / ".gitignore").write_text(".netrc\n")
    write(vault, ".netrc")
    (row,) = rows(vault)
    assert row == ("warn", f"{vault}: .env has the name of a key or credential file and git does not ignore it. "
                           "secrets.yaml may hold a key and git does not ignore it. "
                           "Move them out of the vault or add them to the vault's .gitignore. "
                           "id_rsa is committed. old.pem is committed and may hold a key. "
                           "Removing them leaves them in history, so replace the keys.")


@pytest.mark.parametrize("engine, said", [("0.6.1", True), ("0.10.9", True), ("0.11.0", False), ("1.0", False),
                                          (None, False), ("unknown", False)])
def test_the_next_sync_is_named_only_for_an_engine_that_commits_everything(tmp_path, engine, said):
    vault = repository(tmp_path / "vault", new=(".env",))
    (row,) = rows(vault, engine=engine)
    assert row[1].endswith(" The next vault sync would commit it.") is said


def test_the_engine_is_asked_only_when_a_file_waits_to_be_committed(tmp_path):
    vault = repository(tmp_path / "vault", committed=("id_rsa",))

    def never(path):
        raise AssertionError("asked")

    assert vault_key_files.rows([str(vault)], never)[0][0] == "warn"


def test_the_whole_repository_is_looked_at_and_named_once_for_two_vaults(tmp_path):
    whole = repository(tmp_path / "whole", new=(".env", "a/notes.md", "b/notes.md"))
    (row,) = rows(whole / "a", whole / "b")
    assert row[1].startswith(f"{whole}: .env has the name")
    assert "out of the repository or add it to its .gitignore" in row[1]


def test_a_few_paths_and_then_how_many_more(tmp_path):
    vault = repository(tmp_path / "vault", new=[f"{letter}/.env" for letter in "abcde"])
    assert "a/.env, b/.env, c/.env and 2 more have the names of key or credential files" in rows(vault)[0][1]


def test_a_folder_outside_git_passes_and_says_why(tmp_path):
    folder = tmp_path / "plain"
    folder.mkdir()
    assert rows(folder) == [("pass", f"{folder}: not in a git repository, so nothing there can be committed")]


def test_a_repository_git_cannot_find_its_way_into_is_still_a_warning(tmp_path):
    folder = tmp_path / "broken"
    folder.mkdir()
    (folder / ".git").write_text(f"gitdir: {tmp_path / 'gone'}\n")
    assert rows(folder) == [("warn", f"{folder}: not checked: git cannot read it")]


@pytest.mark.parametrize("place", ["vault", "vault/inner", "outer/vault"])
def test_a_git_folder_git_cannot_use_is_never_a_pass_or_a_look_elsewhere(tmp_path, place):
    if place == "outer/vault":  # a bigger repository lies around the vault's own
        repository(tmp_path / "outer", committed=("older.pem",))
    top = tmp_path / place.removesuffix("/inner")
    repository(top, committed=("id_rsa",))
    (top / ".git" / "HEAD").write_text("")
    write(tmp_path / place, "notes.md")
    assert rows(tmp_path / place) == [("warn", f"{tmp_path / place}: not checked: git cannot read it")]


def test_a_branch_git_cannot_follow_is_not_taken_for_one_without_a_commit(tmp_path):
    vault = repository(tmp_path / "vault", committed=("id_rsa",))
    head = (vault / ".git" / "HEAD").read_text().removeprefix("ref: ").strip()
    (vault / ".git" / head).write_text("")
    assert rows(vault) == [("warn", f"{vault}: not checked: git cannot read it")]


def test_a_repository_without_a_commit_is_still_looked_at(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    git(vault, "init", "-q")
    write(vault, "id_rsa")
    assert rows(vault)[0][1].startswith(f"{vault}: id_rsa has the name of a key or credential file and git does not")


def test_a_staged_file_is_said_to_be_staged_and_the_advice_clears_it(tmp_path):
    vault = repository(tmp_path / "vault", new=("id_rsa",))
    (vault / ".gitignore").write_text("id_rsa\n")
    git(vault, "add", "-f", "id_rsa")
    assert rows(vault, engine="0.6.1") == [("warn", (
        f"{vault}: id_rsa has the name of a key or credential file and is staged, so a plain git commit takes it, "
        "whatever .gitignore says. Run `git rm --cached FILE`, then add it to the vault's .gitignore. "
        "The next vault sync would commit it."))]
    git(vault, "rm", "-q", "--cached", "id_rsa")
    assert rows(vault) == [("pass", f"{vault}: no file is named like a key or credential file")]


@pytest.mark.parametrize("born", [True, False], ids=["with a commit", "before the first commit"])
def test_an_announced_file_is_not_called_staged_and_the_advice_clears_it(tmp_path, born):
    vault = tmp_path / "vault"
    if born:
        repository(vault, new=("id_rsa",))
    else:
        vault.mkdir()
        git(vault, "init", "-q")
        write(vault, "id_rsa")
    git(vault, "add", "-N", "id_rsa")
    assert rows(vault, engine="0.6.1") == [("warn", (
        f"{vault}: id_rsa has the name of a key or credential file and was announced with `git add -N`: "
        "a plain git commit leaves it, `git commit -a` or `git add -A` takes it. "
        "Run `git rm --cached FILE`, then add it to the vault's .gitignore. The next vault sync would commit it."))]
    git(vault, "rm", "-q", "--cached", "id_rsa")  # no force flag, and the file stays
    assert (vault / "id_rsa").exists()
    (vault / ".gitignore").write_text("id_rsa\n")
    assert rows(vault) == [("pass", f"{vault}: no file is named like a key or credential file")]


def test_an_announced_file_that_is_gone_from_the_folder_gets_no_line(tmp_path):
    vault = repository(tmp_path / "vault", new=("id_rsa",))
    git(vault, "add", "-N", "id_rsa")
    (vault / "id_rsa").unlink()  # no commit takes it
    assert rows(vault, engine="0.6.1") == [("pass", f"{vault}: no file is named like a key or credential file")]


def test_new_staged_and_announced_files_are_told_apart(tmp_path):
    vault = repository(tmp_path / "vault", new=(".env", "a.pem", "b.pem", "c.pem"))
    git(vault, "add", "a.pem")
    git(vault, "add", "-N", "b.pem", "c.pem")
    assert rows(vault) == [("warn", (
        f"{vault}: .env has the name of a key or credential file and git does not ignore it. "
        "Move it out of the vault or add it to the vault's .gitignore. "
        "a.pem may hold a key and is staged, so a plain git commit takes it, whatever .gitignore says. "
        "Run `git rm --cached FILE`, then add it to the vault's .gitignore. "
        "b.pem, c.pem may hold keys and were announced with `git add -N`: a plain git commit leaves them, "
        "`git commit -a` or `git add -A` takes them. "
        "Run `git rm --cached FILE` for each, then add them to the vault's .gitignore."))]


def test_an_order_file_that_is_gone_does_not_stop_the_look(tmp_path):
    vault = repository(tmp_path / "vault", new=("id_rsa",))
    git(vault, "add", "id_rsa")
    git(vault, "config", "diff.orderFile", str(tmp_path / "gone"))
    assert rows(vault)[0][1].startswith(f"{vault}: id_rsa has the name of a key or credential file and is staged, ")


def test_a_staged_submodule_is_staged_whatever_the_diff_settings_say(tmp_path):
    vault = repository(tmp_path / "vault")
    head = subprocess.run(["git", "-C", str(vault), "rev-parse", "HEAD"], check=True, capture_output=True,
                          text=True).stdout.strip()
    git(vault, "update-index", "--add", "--cacheinfo", f"160000,{head},sub.pem")
    (vault / "sub.pem").mkdir()
    git(vault, "config", "diff.ignoreSubmodules", "all")
    assert rows(vault)[0][1].startswith(f"{vault}: sub.pem may hold a key and is staged, ")


def test_a_staged_file_that_is_gone_from_the_folder_is_still_named(tmp_path):
    vault = repository(tmp_path / "vault", new=("id_rsa",))
    git(vault, "add", "id_rsa")
    (vault / "id_rsa").unlink()  # the next commit still takes it from the index
    assert rows(vault, engine="0.6.1") == [("warn", (
        f"{vault}: id_rsa has the name of a key or credential file and is staged, so a plain git commit takes it, "
        "whatever .gitignore says. Run `git rm --cached FILE`, then add it to the vault's .gitignore."))]
    git(vault, "rm", "-q", "--cached", "id_rsa")
    assert rows(vault) == [("pass", f"{vault}: no file is named like a key or credential file")]


def test_the_next_sync_is_not_said_of_a_staged_file_that_is_gone(tmp_path):
    vault = repository(tmp_path / "vault", new=(".env", "id_rsa"))
    git(vault, "add", "id_rsa")
    (vault / "id_rsa").unlink()
    assert rows(vault, engine="0.6.1") == [("warn", (
        f"{vault}: .env has the name of a key or credential file and git does not ignore it. "
        "Move it out of the vault or add it to the vault's .gitignore. "
        "The next vault sync would commit it. "
        "id_rsa has the name of a key or credential file and is staged, so a plain git commit takes it, "
        "whatever .gitignore says. Run `git rm --cached FILE`, then add it to the vault's .gitignore."))]


def test_new_and_staged_files_each_get_their_own_advice(tmp_path):
    vault = repository(tmp_path / "vault", new=(".env", "a.pem", "b.pem"))
    git(vault, "add", "a.pem", "b.pem")
    assert rows(vault) == [("warn", (
        f"{vault}: .env has the name of a key or credential file and git does not ignore it. "
        "Move it out of the vault or add it to the vault's .gitignore. "
        "a.pem, b.pem may hold keys and are staged, so a plain git commit takes them, whatever .gitignore says. "
        "Run `git rm --cached FILE` for each, then add them to the vault's .gitignore."))]


@pytest.mark.parametrize("names, said", [
    (("old.pem",), "Removing it leaves it in history, so replace the key if it holds one."),
    (("old.pem", "older.pem"), "Removing them leaves them in history, so replace the keys if they hold any."),
    (("old.pem", "id_rsa"), "Removing them leaves them in history, so replace the keys."),
])
def test_a_key_is_only_surely_to_be_replaced_when_a_committed_name_is_surely_one(tmp_path, names, said):
    vault = repository(tmp_path / "vault", committed=names)
    assert rows(vault)[0][1].endswith(f" {said}")


def test_a_second_name_for_the_vaults_folder_is_the_same_folder(tmp_path, monkeypatch):
    vault = repository(tmp_path / "vault", new=(".env",))
    other = tmp_path / "other"
    other.symlink_to(vault)
    # A second name that realpath keeps, as with another case of letters on a disk that does not tell them apart.
    monkeypatch.setattr(vault_key_files.os.path, "realpath", lambda path, **how: os.fspath(path))
    assert rows(other)[0][1].startswith(f"{vault}: .env has the name")


def test_folders_that_cannot_be_compared_are_not_checked(tmp_path, monkeypatch):
    vault = repository(tmp_path / "vault", new=(".env",))

    def fail(*paths):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(vault_key_files.os.path, "samefile", fail)
    assert rows(vault) == [("warn", f"{vault}: not checked: part of it cannot be read")]


def test_a_worktree_is_looked_at_like_any_repository(tmp_path):
    main = repository(tmp_path / "main", committed=("id_rsa",))
    git(main, "worktree", "add", "-q", str(tmp_path / "tree"))
    assert rows(tmp_path / "tree") == [("warn", (
        f"{tmp_path / 'tree'}: id_rsa is committed. Removing it leaves it in history, so replace the key."))]


def test_one_time_limit_covers_the_whole_look_at_a_repository(tmp_path, monkeypatch):
    vault = repository(tmp_path / "vault", committed=("id_rsa",))
    clock, given, run = [0.0], [], subprocess.run

    def slow(command, **how):
        given.append(how["timeout"])
        assert how["env"]["GIT_ALLOW_PROTOCOL"] == ""
        clock[0] += 12
        return run(command, **how)

    monkeypatch.setattr(vault_key_files, "time", SimpleNamespace(monotonic=lambda: clock[0]), raising=False)
    monkeypatch.setattr(vault_key_files.subprocess, "run", slow)
    assert rows(vault) == [("warn", f"{vault}: not checked: git did not answer in time")]
    assert given == [30, 18, 6]


@pytest.mark.parametrize("raised, why", [(subprocess.TimeoutExpired("git", 1), "git did not answer in time"),
                                         (PermissionError(13, "Permission denied"), "git cannot be run")])
def test_git_that_does_not_answer_is_not_checked(tmp_path, monkeypatch, raised, why):
    vault = repository(tmp_path / "vault", new=(".env",))

    def fail(*args, **kwargs):
        raise raised

    monkeypatch.setattr(vault_key_files.subprocess, "run", fail)
    assert rows(vault) == [("warn", f"{vault}: not checked: {why}")]


def test_no_git_is_not_checked(tmp_path, monkeypatch):
    def refuse():
        raise project_folder_scan.Refused("no_git")

    monkeypatch.setattr(vault_key_files, "_program", refuse)
    assert rows(tmp_path) == [("warn", f"{tmp_path}: not checked: git is not installed")]


def test_a_folder_git_cannot_open_is_not_checked(tmp_path):
    vault = repository(tmp_path / "vault", new=("closed/.env",))
    (vault / "closed").chmod(0)
    try:
        if subprocess.run(["ls", str(vault / "closed")], capture_output=True).returncode == 0:
            pytest.skip("this user can open every folder")
        assert rows(vault) == [("warn", f"{vault}: not checked: part of it cannot be read")]
    finally:
        (vault / "closed").chmod(0o755)


def test_nothing_the_repositorys_own_settings_name_is_run(tmp_path):
    vault = repository(tmp_path / "vault", new=(".env",))
    marker, hook = tmp_path / "ran", tmp_path / "watch.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    git(vault, "config", "core.fsmonitor", str(hook))
    git(vault, "config", "core.hooksPath", str(tmp_path))
    assert rows(vault)[0][0] == "warn"
    assert not marker.exists()


def test_a_name_that_only_shows_what_belongs_in_an_env_file():
    for name in (".env.example", "app/.env.sample", ".env.template"):
        assert project_folder_scan.only_shows(name) and project_folder_scan.key_kind(name) == "maybe"
    for name in (".env", ".env.production", "example.txt"):
        assert not project_folder_scan.only_shows(name)


def test_the_doctor_reads_the_vaults_the_fleets_bots_are_wired_to(tmp_path, monkeypatch):
    vault = repository(tmp_path / "vault", new=(".env",))
    bots = {name: SimpleNamespace(claudron_vault_path=path)
            for name, path in (("a", str(vault)), ("b", str(vault)), ("c", str(tmp_path / "elsewhere")), ("d", None))}
    which = doctor.shutil.which
    monkeypatch.setattr(doctor.shutil, "which",
                        lambda name, **how: None if name == "claudron" else which(name, **how))
    report = doctor.DoctorReport()
    doctor.check_vault_key_files(SimpleNamespace(bots=bots), report)
    assert [(check.name, check.status) for check in report.checks] == [("vault key files", "warn")]
    assert "check_vault_key_files(fleet, report)" in Path(doctor.__file__).read_text()
