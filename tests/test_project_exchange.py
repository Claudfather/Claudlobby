"""`project bring-back` and `project take-latest`: what a person reads, and that nothing happens before their yes."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re

import pytest

from claudlobby import project_folder as pf, project_folder_scan, project_result as pr, project_result_scan
from tests.fixtures.project_folders import (  # noqa: F401  (some are fixtures)
    commit as _commit, files as _files, git as _git, give, home, out as _out, picture as _picture, plain, repo,
    team as _team)


@pytest.fixture
def run(home, monkeypatch, capsys):
    from claudlobby.commands._project_parsers import register_project_exchange

    for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE", "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT"):
        monkeypatch.delenv(name, raising=False)
    (home / "data").mkdir()
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(home / "data"))

    def run(*argv):
        parser = argparse.ArgumentParser()
        register_project_exchange(parser.add_subparsers())
        args = parser.parse_args(argv)
        args.seed, args.root, args.fleet = False, None, None
        code = args.func(args)
        said = capsys.readouterr()
        return code, said.out + said.err
    return run


def _yes(run, *argv):
    """Do what the review's own last line says."""
    code, said = run(*argv)
    assert code == 0, said
    again = re.search(r"claudlobby project (.+ --yes \w+)$", said.strip()).group(1).split()
    assert again[:len(argv)] == list(argv)
    return said, run(*again)[1]


def test_the_result_with_git(repo, home, give, run, tmp_path):
    _files(repo, {".gitignore": ".env\n"})
    _commit(repo)
    _files(repo, {".env": "KEY=1"})
    shared = give(repo)
    assert run("bring-back", "shop") == (0, "The team has nothing new in shop for you.\n")
    _team(shared, tmp_path, {"team.txt": "t"}, gone=["src/app.js"])
    before = _picture(repo)
    shown, done = _yes(run, "bring-back", "shop")
    assert _picture(repo) == before
    for line in ("New from the team:\n  team.txt", "Taken out by the team:\n  src/app.js", "shop itself isn't changed.",
                 "Your .env isn't in it. Copy it over yourself if the project needs it to run.",
                 "If you go on working in the new folder: the team still takes your latest from shop."):
        assert line in shown and line in done
    result = re.search(r'Your result is in the new folder "(.+)", beside shop\. Open it there\.', done).group(1)
    assert (home / result / "team.txt").exists() and "If you use git: you can take it all over" in done
    assert f'\n  git pull --no-rebase "../{result}" main\n' in done and "Nothing has happened yet" not in done
    _git(repo, "checkout", "-q", "-b", "other")
    assert "If you use git: Another branch is checked out in your folder. Switch to main" in run("bring-back", "shop")[1]


def test_the_result_without_git_says_nothing_about_git(plain, give, run, tmp_path):
    _team(give(plain), tmp_path, {"team.txt": "t", ".vscode/tasks.json": "{}"})
    shown, done = _yes(run, "bring-back", "shop")
    assert "git" not in (shown + done).lower()
    assert "when a program opens the folder: .vscode/tasks.json." in shown


def test_the_latest(plain, give, run, tmp_path):
    shared = give(plain)
    assert run("take-latest", "shop") == (0, "The team has your latest of shop already.\n")
    _files(plain, {"mine.txt": "m", ".env": "KEY=1"})
    (plain / "src/app.js").unlink()
    shown, done = _yes(run, "take-latest", "shop")
    assert "New:\n  mine.txt" in shown and "Removed:\n  src/app.js" in shown and ".env  (key file)" in shown
    assert "has your latest now." in done and _out(shared, "show", "main:mine.txt") == "m"
    _team(shared, tmp_path, {"index.html": "team"})
    _files(plain, {"index.html": "mine"})
    shown, done = _yes(run, "take-latest", "shop")
    assert "changed the same places: index.html." in shown and "would wait beside it" in shown
    branch = re.search(r'Tell the team\'s lead: "Combine the branch (\S+) with main\."', done).group(1)
    assert _out(shared, "show", f"{branch}:index.html") == "mine"
    assert "until the team's lead combines it" in run("bring-back", "shop")[1]


@pytest.mark.parametrize("verb", ("bring-back", "take-latest"))
def test_refusals(plain, home, give, run, monkeypatch, verb):
    give(plain)
    for name, code in (("nothing", "not_found"), ("../x", "invalid_argument")):
        said = json.loads(run(verb, name, "--json")[1])
        assert (said["ok"], said["error"]["code"]) == (False, code)
    said = json.loads(run(verb, "shop", "--yes", "0" * 64, "--json")[1])
    assert said["data"]["reason"] == "moved_on" and str(home) not in json.dumps(said)
    plain.rename(home / "data/gone")
    if verb == "take-latest":
        assert "Put it back" in run(verb, "shop")[1]
    monkeypatch.setenv("BOT_ID", "lead")
    code, said = run(verb, "shop")
    assert code == 4 and "operator" in said


def test_every_reason_has_its_sentence():
    said = "".join(Path(module.__file__).read_text() for module in (project_folder_scan, project_result_scan))
    reasons = set(re.findall(r'Refused\("(\w+)"', said)) | {"beside_closed", "beside_blocked", "not_found", "beside_unsupported"}
    assert reasons - {"team_"} <= set(pf.SENTENCES)
    why = set(re.findall(r'(?:return |\()"(\w+)", (?:names|\[)', Path(project_result_scan.__file__).read_text()))
    assert why and why - set(pf.SENTENCES) <= set(pr.NO_PULL)
