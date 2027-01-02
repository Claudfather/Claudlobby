"""`claudlobby host github` (#3403): GitHub linked to a computer itself, before there is a team or beside one.

The App and the stand-in that answers for GitHub are those of ``tests/test_connector_link.py``: it takes only what the App's own
key signed. No test here can ask the real one. Every key, name and number is made up.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from claudlobby import composer, github_computer, key_checks
from claudlobby.__main__ import main
from claudlobby.caller_markers import BOT_OR_TIMER
from claudlobby.commands import connector_keys
from claudlobby.plane import key_process
from claudlobby.plane.owner_source import fresh_owner_setup
from tests.fixtures.fake_provider import endpoints, fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import scripted
from tests.fixtures.provider_status import PAGES
from tests.test_connector_link import TOKEN, GitHub, keys  # noqa: F401 - a fixture
from tests.test_operator_context import _gate_stand_ins
from tests.test_team_from_choices import _choices, _marks, made  # noqa: F401 - a fixture

ACME, BETA = str(GitHub.account("acme")["id"]), str(GitHub.account("beta")["id"])
LINK, LIST, WINDOW = ("link", "--existing"), ("list",), ("link",)


@pytest.fixture(autouse=True)
def nobody_asks_github(monkeypatch):
    for name in BOT_OR_TIMER:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(github_computer, "session", lambda: pytest.fail("the real GitHub would be asked"))


def repository(name: str, number: int, pushed: str | None = "2026-12-01T00:00:00Z", **more) -> dict:
    return {"id": number, "full_name": name, "default_branch": "main", "private": True, "archived": False, "size": 12,
            "pushed_at": pushed} | more


class Computer:
    """A computer without a team, and its operator's shell."""

    def __init__(self, root: Path, github: GitHub, monkeypatch, capsys):
        self.root, self.github, self._patch, self._out = root, github, monkeypatch, capsys
        self.folder = root / "state/keys/.github"
        root.mkdir()

    def run(self, words, *answers):
        shown: list[str] = []
        self._patch.setattr(connector_keys, "open_terminal", lambda *_: scripted(answers, shown))
        status = main(["--root", str(self.root), "host", "github", *words])
        out = self._out.readouterr()
        return status, out.out + out.err, "\n".join(shown)

    def link(self, *answers, **more):
        return self.run(LINK, *answers, **more)

    def list(self, *words) -> dict:
        status, out, _shown = self.run((*LIST, *words, "--json"))
        assert status == 0, out
        return json.loads(out)["data"]


@pytest.fixture
def github(fake, keys, tmp_path, monkeypatch):  # noqa: F811
    github = GitHub(fake, keys, tmp_path)
    github.repositories = [repository("acme/site", 11), repository("acme/api", 12, "2026-12-30T00:00:00Z", private=False,
                                                                  default_branch="trunk/ä", archived=True)]
    monkeypatch.setattr(github_computer, "session", lambda: key_checks._Session(endpoints(fake), None))
    return github


@pytest.fixture
def computer(github, tmp_path, monkeypatch, capsys):
    return Computer(Path(os.path.realpath(tmp_path)) / "data", github, monkeypatch, capsys)


@pytest.fixture
def pem(keys):  # noqa: F811
    return str(keys / "app.pem")


def test_a_person_links_github_before_there_is_a_team_and_sees_their_projects(computer, pem):
    assert "`claudlobby host github link` links it in a window" in computer.run(LIST)[1] and computer.list() == {
        "accounts": [], "projects": [], "total": 0}
    status, out, shown = computer.link("042", pem, "yes")
    assert status == 0, out
    assert f"""
  App        crew-bots, number 42, of acme
  Reaches    2 projects of acme: acme/site and acme/api
  Saves      its number and its key, in {computer.folder}/{ACME}.key
""" in shown
    assert "Saved. The file that you gave still has the key in it.\nGitHub is linked for acme: 2 projects." in out
    # One file, for this account of the computer alone, with all of it. The computer still counts as one that never ran a team.
    [file] = computer.folder.iterdir()
    assert file.name == f"{ACME}.key" and stat.S_IMODE(file.stat().st_mode) == 0o600
    assert {stat.S_IMODE(one.stat().st_mode) for one in (computer.folder, computer.folder.parent)} == {0o700}
    lines = [line for line in Path(pem).read_text().splitlines() if line]
    assert max(sum(one in line for one in lines) for line in file.read_text().splitlines()) == 1  # and no line has all of the key
    fresh_owner_setup(computer.root, allow_absent=True)
    page = "https://github.com/apps/crew-bots/installations/new"
    assert computer.list() == {
        "accounts": [{"id": int(ACME), "name": "acme", "state": "linked", "suspended": False, "why": None, "hint": None,
                      "page": page, "all_projects": False, "lacks": [], "projects": 2}],
        "projects": [
            {"id": 12, "name": "acme/api", "main_branch": "trunk/ä", "private": False, "archived": True, "size_kb": 12},
            {"id": 11, "name": "acme/site", "main_branch": "main", "private": True, "archived": False, "size_kb": 12}],
        "total": 2}
    assert computer.run(LIST)[1] == (f"GitHub is linked for acme: 2 projects. Choose others at {page}\n\n"
                                     "  acme/api   public, archived\n  acme/site  private\n")
    assert [one["name"] for one in computer.list("SITE")["projects"]] == ["acme/site"]
    assert "None of these projects has that in its name." in computer.run((*LIST, "nothing"))[1]


@pytest.mark.parametrize("answers", [("",), ("42", ""), ("42", "PEM", ""), ("42", "PEM", "no"), (KeyboardInterrupt(),),
                                     ("42", KeyboardInterrupt()), ("42", "PEM", KeyboardInterrupt())])
def test_nothing_is_saved_without_a_yes(computer, pem, answers):
    _status, out, _shown = computer.link(*(pem if one == "PEM" else one for one in answers))
    assert "nothing was changed" in out.lower() or "`claudlobby host github list` says how it stands" in out
    assert not (computer.root / "state").exists()


@pytest.mark.parametrize("case, says", [
    ("refused", "GitHub knows no App with that number and this key"), ("no answer", "GitHub: HTTP 502"),
    ("no list", "GitHub: HTTP 503"), ("two accounts, neither chosen", "no account was chosen")])
def test_a_link_that_does_not_come_about_leaves_nothing(computer, github, pem, fake, case, says):  # noqa: F811
    if case == "refused":
        fake.on("GET", "/gh/app", 401, {})
    elif case == "no answer":
        fake.on("GET", "/gh/app", 502, {})
    elif case == "no list":
        fake.on("GET", r"/gh/installation/repositories.*", 503, {})
    else:
        github.installations = [github.on("acme"), github.on("beta", 778)]
    status, out, _shown = computer.link("42", pem, "")
    assert status == 4 and says in out and "nothing was changed" in out and not (computer.root / "state").exists()


def test_what_github_does_not_give_is_said_with_what_to_do(computer, github, pem, fake):  # noqa: F811
    """An App on no account yet, then one with no projects, a suspended one, one on everything, one that may only read, and one
    that GitHub doesn't tell of. The link stays as it is through all of it."""
    def stands(**has):
        [one] = computer.list()["accounts"]
        assert {name: one[name] for name in has} == has
        return computer.run(LIST)[1]

    github.installations, repositories = [], github.repositories
    status, out, shown = computer.link("42", pem, "yes")
    assert status == 0 and "nothing yet: no projects are chosen" in shown
    assert "GitHub waits for you to choose projects of acme: https://github.com/apps/crew-bots/installations/new" in out
    file = computer.folder / f"{ACME}.key"
    before = file.read_bytes()
    assert "waits for you to choose" in stands(state="waits", suspended=False, name="acme")
    github.installations, github.repositories = [github.on("acme")], []
    assert "waits for you to choose projects of acme" in stands(state="waits", suspended=False, projects=0)
    github.installations = [github.on("acme", suspended="2026-01-01T00:00:00Z")]
    assert "suspended for acme. Lift that at GitHub" in stands(state="waits", suspended=True)
    github.repositories, github.installations = repositories, [github.on("acme") | {"repository_selection": "all"}]
    assert "all its projects, later ones too" in stands(state="linked", all_projects=True, projects=2)
    assert "all projects of acme, later ones too: acme/site and acme/api" in computer.link("42", pem)[2]
    github.installations = [github.on("acme", contents="read")]
    lacks = "Contents: Read and write, to fetch a project and to bring work back to it"
    assert f"It lacks {lacks}." in stands(state="linked", lacks=[lacks])
    assert f"  Lacks      {lacks}" in computer.link("42", pem)[2]
    fake.on("GET", r"/gh/installation/repositories.*", 502, {})
    assert "is not known now: GitHub: HTTP 502" in stands(state="not_told", name="acme", projects=0)
    fake.on("GET", "/gh/app", 401, {})
    says = stands(state="not_told", page=None, hint="link it again with `claudlobby host github link`")
    assert "GitHub doesn't know this link any more: the App or its key was deleted there" in says
    fake.on("GET", "/ghstatus", body=json.loads((PAGES / "github-api-incident.json").read_text(), object_hook=lambda one: one | (
        {"name": "Down\x1b[2J\x9b now"} if "impact" in one else {})))
    assert "an open incident at the provider: Down [2J now." in stands(state="not_told", name="acme")
    assert file.read_bytes() == before


def test_the_next_app_of_an_account_takes_the_place_of_the_first(computer, github, keys, pem):  # noqa: F811
    assert computer.link("42", pem, "yes")[0] == 0
    file = computer.folder / f"{ACME}.key"
    assert "That is saved already." in computer.link("42", pem)[1]
    file.write_text(json.dumps(json.loads(file.read_text()) | {"key": (keys / "other.pem").read_text().split("\n")}))
    assert "in place of its older key" in computer.link("42", pem, "")[2]
    file.write_text(json.dumps(json.loads(file.read_text()) | {"app": "41"}))
    (computer.folder / ".tmp-github-x1").write_text("what a save that was cut off left")
    assert "in place of the App 41" in computer.link("42", pem, "yes")[2]
    assert [*computer.folder.iterdir()] == [file] and json.loads(file.read_text())["app"] == "42"


def test_each_account_has_its_own_link_and_its_own_state(computer, github, pem):
    """An App that is on two accounts, linked for both. Then one of them can't be read."""
    github.installations = [github.on("acme"), github.on("beta", 778)]
    for pick in "12":
        status, out, shown = computer.link("42", pem, pick, "yes")
        assert status == 0 and "Type the number of the one that has your projects" in shown, out
    assert "no account was chosen" in computer.link("42", pem, "")[1]
    data = computer.list()
    assert sorted(one["name"] for one in data["accounts"]) == ["acme", "beta"] and data["total"] == 4
    (computer.folder / f"{BETA}.key").write_text('{"account": "beta", "app": "42", "key": ["-----BEGIN')
    acme, beta = sorted(computer.list()["accounts"], key=lambda one: one["name"] is None)
    assert acme["state"] == "linked" and (beta["id"], beta["state"], beta["projects"]) == (int(BETA), "not_told", 0)
    assert f"account number {BETA} is not known now: what is saved for it on this computer can't be read" in computer.run(LIST)[1]
    status, out, shown = computer.link("42", pem, "2", "yes")
    assert status == 0 and "in place of what can't be read there" in shown, out
    assert {one["state"] for one in computer.list()["accounts"]} == {"linked"}


def test_an_enterprises_app_that_is_nowhere_yet_is_not_saved(computer, github, pem):
    """Its owner is no account that has projects, so nobody could tell later whose link it is."""
    github.installations, github.app["owner"] = [], {"slug": "big-co", "id": 5}
    status, out, _shown = computer.link("42", pem)
    assert status == 4 and "on no account yet; nothing was changed" in out and not (computer.root / "state").exists()


@pytest.mark.parametrize("content", [
    "", "[]", "{}", '{"account": "acme", "app": 42, "key": ["k"]}', "[" * 100_000, '{"account": "acme", "app": "42", "key": [" "]}',
    '{"account": "acme", "app": "42", "key": "k"}', '{"account": "a\\u001b[2J", "app": "42", "key": ["k"]}'],
    ids=["empty", "a list", "nothing in it", "a number", "too deep", "no key", "a key in one piece", "an odd name"])
def test_a_file_that_is_no_whole_link_is_told_and_nobody_is_asked(computer, fake, content):  # noqa: F811
    computer.folder.mkdir(parents=True)
    (computer.folder / f"{ACME}.key").write_text(content)
    for other in (".tmp-github-x1", "notes.key", "007.key"):  # what a save that was cut off left, and what isn't of here
        (computer.folder / other).write_text("{")
    [one] = computer.list()["accounts"]
    assert (one["name"], one["state"]) == (None, "not_told") and "link it again" in one["hint"] and fake.seen == []


def test_one_answer_fits_the_websites_line(computer, github, pem):
    """GitHub is asked for every page of them. The newest come first, and how many there are is told all the same."""
    computer.link("42", pem, "yes")
    github.repositories = [repository(f"acme/p{at}", at + 1, f"2026-01-01T00:{at // 60:02}:{at % 60:02}Z" if at else None)
                           for at in range(205)]
    data = computer.list()
    assert len(data["projects"]) == github_computer.MOST and data["total"] == data["accounts"][0]["projects"] == 205
    assert [data["projects"][at]["name"] for at in (0, -1)] == ["acme/p204", "acme/p105"]
    assert "105 more. `claudlobby host github list WORD` shows only those" in computer.run(LIST)[1]
    assert "205 projects of acme: acme/p0, acme/p1," in (shown := computer.link("42", pem)[2]) and "acme/p9 and 195 more" in shown
    assert [one["name"] for one in computer.list("P20")["projects"]] == [
        "acme/p204", "acme/p203", "acme/p202", "acme/p201", "acme/p200", "acme/p20"]
    odd = ["--upload-pack=x", "ma\u202ein", "ma\x9bin", "two words", "", None, 7]  # a branch that one of them has hides no project
    github.repositories = [repository(f"acme/p{at}", at + 1, default_branch=name) for at, name in enumerate(odd)]
    assert [one["main_branch"] for one in computer.list()["projects"]] == [None] * len(odd)
    github.repositories = [repository(f"acme/{'n' * 95}{at}", at + 1, default_branch="ä" * 200) for at in range(100)]
    status, out, _shown = computer.run((*LIST, "--json"))
    assert status == 0 and len(out.encode()) <= 32 * 1024 and 0 < len(json.loads(out)["data"]["projects"]) < 100
    assert json.loads(out)["data"]["total"] == 100


@pytest.mark.parametrize("words", [LINK, LIST, WINDOW])
@pytest.mark.parametrize("name", BOT_OR_TIMER)
def test_a_bot_is_refused_before_anything_is_read(computer, fake, monkeypatch, words, name):  # noqa: F811
    monkeypatch.setenv(name, "worker")
    monkeypatch.setenv("SSH_CONNECTION", "x")  # where no window opens
    monkeypatch.setattr(github_computer, "saved", lambda _root: pytest.fail("read"))
    status, out, shown = computer.run(words)
    assert status == 4 and "require an operator shell" in out and "App ID" not in shown and fake.seen == []


@pytest.mark.parametrize("words", [LINK, LIST, WINDOW])
def test_on_a_computer_with_a_team_a_program_of_a_bots_unit_is_refused(computer, fake, monkeypatch, words):  # noqa: F811
    """Also when it took the marks of a bot out of its environment."""
    from claudlobby import context, supervision_inventory

    _gate_stand_ins(monkeypatch, computer.root, [None])
    package = context.resolve_paths().package
    monkeypatch.setattr(context, "resolve_paths", lambda **_: SimpleNamespace(root=computer.root, package=package))
    # Every unit's answer says that it hosts the caller.
    monkeypatch.setattr(supervision_inventory.Adapter, "caller_statuses", lambda _self, _pid, pairs, **_k: (1,) * len(pairs))
    (computer.root / "state").mkdir()
    (computer.root / "state/config.json").write_text("{}")
    monkeypatch.setattr(github_computer, "saved", lambda _root: pytest.fail("read"))
    monkeypatch.setattr(key_process, "KeyProcess", lambda *_a, **_k: pytest.fail("a window began"))
    for name in ("SSH_CONNECTION", "SSH_TTY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DISPLAY", ":0")  # which Linux asks for
    status, out, _shown = computer.run(words)
    assert status == 4 and "outside a managed unit" in out and fake.seen == []


def test_without_a_terminal_it_asks_nothing(computer, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", None)
    assert main(["--root", str(computer.root), "host", "github", *LINK]) == 2
    assert "asks its questions at a terminal" in capsys.readouterr().err
    monkeypatch.setenv("BOT_ID", "worker")
    assert main(["--root", str(computer.root), "host", "github", *LINK]) == 4
    assert "require an operator shell" in capsys.readouterr().err


def test_a_link_in_place_of_the_file_is_left_alone(computer, pem, tmp_path):
    """Else what it leads to would keep its old key, and nobody would know."""
    computer.folder.mkdir(parents=True, mode=0o755)
    (other := tmp_path / "elsewhere").write_text("mine")
    (computer.folder / f"{ACME}.key").symlink_to(other)
    status, out, _shown = computer.link("42", pem, "yes")
    assert status == 4 and "is a symlink to" in out and other.read_text() == "mine"
    assert (computer.folder / f"{ACME}.key").is_symlink()
    assert stat.S_IMODE(computer.folder.stat().st_mode) == 0o700  # it was open to others


def test_no_bot_is_given_any_of_it(computer, github, pem, made, fake, monkeypatch):  # noqa: F811
    """What every bot of two teams starts with, beside a linked computer: no file of it has the App's key, its number or a token,
    and each one's settings have the rules about its folder. Nor does what the commands say have them, also when GitHub
    refuses the App, or the file is only half there."""
    teams = [made(_choices(_marks("online-store"), team="online-store")), made(_choices(["cast.ivo"]))]
    computer.root = teams[0][2].root
    computer.folder = computer.root / "state/keys/.github"
    github.app["id"] = number = 4_242_424_242  # one that nothing else has by chance
    monkeypatch.setattr(github, "_as_app", lambda req, answer, status=200: (status, {}, answer))
    status, linked, _shown = computer.link(str(number), pem, "yes")
    assert status == 0, linked
    said = [linked, computer.run(LIST)[1], json.dumps(computer.list())]
    fake.on("GET", "/gh/app", 401, {"message": f"no App {number}"})
    said += [computer.run(LIST)[1], json.dumps(computer.list()), computer.link(str(number), pem)[1]]
    file = computer.folder / f"{ACME}.key"
    file.write_bytes(file.read_bytes()[:-40])
    said += [computer.run(LIST)[1], json.dumps(computer.list())]
    secret = [line for line in Path(pem).read_text().splitlines() if "-----" not in line] + [str(number), TOKEN]
    rules, bots = {*github_computer.deny_rules(computer.root)}, 0
    assert rules == {f"Read(/{computer.folder}/**)", f"Edit(/{computer.folder}/**)", "Bash(*state/keys/.github*)"}
    for _it, fleet, paths in teams:
        for bot in fleet.bots.values():
            folder, bots = composer.compose_bot(bot, fleet, paths, log=lambda _line: None), bots + 1
            assert rules | {"Bash(claudlobby host github *)", "Bash(claudlobby * host github *)"} <= {
                *json.loads((folder / ".claude/settings.local.json").read_text())["permissions"]["deny"]}
    kept = "".join(path.read_text(errors="replace") for path in computer.root.rglob("*") if path.is_file() and path != file)
    assert bots > 2 and "github" in kept
    for one in secret:
        assert one not in kept and not [text for text in said if one in text]
