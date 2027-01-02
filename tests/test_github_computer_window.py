"""The window that links GitHub to a computer itself (#3403), for no team: what it does at each step, what its page says of
that, and what `claudlobby host github link` says at the end.

GitHub is the stand-in of ``test_github_window``, which also looks through every state for a key, a code or another secret. The
page is run as in ``test_key_window_page``, and its doors are in ``test_key_window_doors``. No browser opens, no test can ask
the real GitHub, and everything is made up.
"""

from __future__ import annotations

import errno
from functools import partial
import json
import os
from pathlib import Path
import re
import stat
from types import SimpleNamespace

import pytest

pytest.importorskip("uvicorn")
from claudlobby import github_computer, github_computer_window, github_window, key_checks
from claudlobby.caller_markers import BOT_OR_TIMER
from claudlobby.command_result import CommandFailure
from claudlobby.commands.host_github import _Window
from claudlobby.github_computer_window import ComputerWindow
from tests.fixtures.fake_provider import endpoints, fake  # noqa: F401 - a fixture
from tests.test_connector_keys import crew  # noqa: F401 - a fixture
from tests.test_connector_keys_window import NOTHING, Page, no_window, window  # noqa: F401 - fixtures
from tests.test_connector_link import TOKEN, keys  # noqa: F401 - a fixture
from tests.test_connector_link_window import _and_back
from tests.test_github_window import ASKED, CODE, UNUSED, Maker, pages
from tests.test_github_window_page import AWAY, BACK, GO_ON, _steps, back, there
from tests.test_host_github import ACME, BETA, repository
from tests.test_key_window_page import PC, _says

LINK, LIST = "claudlobby host github link", "claudlobby host github list"
PAGE, CHOOSE = "https://github.com/organizations/acme/settings/apps/crew-bots", "https://github.com/apps/crew-bots/installations/new"
OF_THE_PC = {"link": "computer"}
LINKED = [{"account": "acme", "app": "crew-bots"}]


@pytest.fixture
def root(tmp_path, monkeypatch):
    for name in BOT_OR_TIMER:
        monkeypatch.delenv(name, raising=False)
    (root := Path(os.path.realpath(tmp_path)) / "data").mkdir()
    return root


@pytest.fixture
def github(fake, keys, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(github_computer, "session", lambda: key_checks._Session(endpoints(fake), None))
    github = Maker(fake, keys, tmp_path)
    github.repositories = [repository("acme/site", 11), repository("acme/api", 12, "2026-12-30T00:00:00Z")]
    return github


@pytest.fixture
def page(root, github):
    yield from pages(github, partial(ComputerWindow, root))


def _file(root: Path, account: str = ACME) -> Path:
    return root / "state/keys/.github" / f"{account}.key"


def _link(root: Path, keys: Path, number: str = "42", key: str = "app.pem", of: str = ACME, name: str = "acme") -> bytes:  # noqa: F811
    github_computer.save(root, github_computer.Link(of, name, number, (keys / key).read_text()))
    return _file(root, of).read_bytes()


# --- from the first page to the last ------------------------------------------------------------


def test_github_is_linked_and_nobody_types_or_sees_a_key(root, github, page, fake):  # noqa: F811
    one = page()
    ready, go = one.open(), one.go("acme", workflows=True)
    assert (ready["state"], ready["linked"], ready["team"], ready["is_saved"]) == ("ready", [], None, False)
    told = there([ready, go, AWAY], {"type": {"account": " acme "}}, {"tick": "workflows"}, GO_ON, **OF_THE_PC)
    [first, *_, goes] = told["views"]
    assert first["title"] == "Link GitHub" and first["buttons"] == [["Go on at GitHub", False], ["Not now", True]]
    _says(first, f"On {PC}.", f"You choose at GitHub which of your projects {PC} may reach.",
          "It can read and change their files, on their main branch too unless GitHub protects it. It can’t open pull requests or "
          "change a project’s settings.", "Whose projects?",
          "Your name at GitHub, or your organization’s.", "More", "Only if the team should also change how GitHub tests",
          f"so {PC} saves it at once. No bot is given it, but it lies under the account that your bots run in.")
    assert _steps(told) == [{"step": "open", "again": False}, {"step": "go", "account": "acme", "workflows": True, "kind": None},
                            {"step": "away", "account": "Acme"}]
    [sent] = told["sent"]
    assert goes["title"] == "To GitHub…" and sent["action"] == f"{go['address']}?state={BACK}" and go["address"] == (
        "https://github.com/organizations/Acme/settings/apps/new")
    form = json.loads(sent["fields"]["manifest"])
    assert re.fullmatch("claudlobby-[0-9a-f]{4}", form["name"]) and form["public"] is False
    assert form["default_permissions"] == {"contents": "write", "metadata": "read", "workflows": "write"}
    assert one.go("acme")["form"]["default_permissions"] == {"contents": "write", "metadata": "read"}
    assert not (root / "state").exists()  # nothing of that is anywhere yet

    # GitHub sends the browser back, and another process than the one before goes on.
    one = page()
    waits = one.made(CODE, "Acme")
    assert (waits["state"], waits["is_saved"], waits["account"], waits["replaced"]) == ("waits", True, "acme", None)
    assert waits["app"] == {"name": "crew-bots", "owner": "acme", "page": PAGE, "install_page": CHOOSE}
    [file] = [path for path in root.rglob("*") if path.is_file()]
    assert file == _file(root) and stat.S_IMODE(file.stat().st_mode) == 0o600
    before = file.read_bytes()
    assert one.look()["state"] == "waits" and not one.window.is_done
    github.installations, chosen = [github.on("acme")], github.repositories
    github.repositories = []
    # A link that reaches no project waits, in the data that a screen reads as in the words.
    assert (none := one.look())["state"] == "waits" and none["accounts"][0]["state"] == "waits"
    github.repositories = chosen
    done = one.look()
    assert done["state"] == "linked" and one.window.is_done and file.read_bytes() == before
    look = github_computer.look(github_computer.session(), ACME, github_computer.saved(root)[ACME])
    assert {name: done[name] for name in ("accounts", "projects", "total")} == github_computer.told([look])

    told = back([*one.told, "never"], {}, {}, {}, {}, **OF_THE_PC)
    views = {view["title"]: view for view in told["views"]}
    assert [*views] == ["Choose your projects", "GitHub is linked"]
    first, last = told["views"][0], views["GitHub is linked"]
    _says(first, f"On {PC}.", f"Now say at GitHub which projects {PC} may reach.", "This page sees by itself when that is done.")
    assert [link["href"] for link in first["links"]] == [CHOOSE] and first["buttons"] == [["Close", True]]
    for view in (first, last):  # among other Apps there it is known by its name
        _says(view, "At GitHub this link is called crew-bots.")
    assert [view for view in told["views"] if "It reaches no project of acme yet." in " ".join(view["text"])]
    _says(last, "It reaches 2 projects of acme: api and site.")
    assert last["buttons"] == [["Close this window", True]] and [link["href"] for link in last["links"]] == [CHOOSE]
    # The code was sent once. What needs no key was asked without one.
    assert fake.count(ASKED) == 1 and json.dumps(told["asked"]).count(CODE) == 1 and CODE not in json.dumps(told["views"])
    assert {req.path for req in fake.seen if "authorization" not in req.headers and "ghstatus" not in req.path} == {
        "/gh/users/acme", f"/gh/app-manifests/{CODE}/conversions"}


def test_on_the_computers_own_screen_a_person_types_the_code_alone(root, window, fake, keys, tmp_path):  # noqa: F811
    github, took = Maker(fake, keys, tmp_path), []
    github.repositories = [repository("acme/site", 11)]

    def person(page: Page) -> None:
        took.append(_and_back(page))
        assert page.go("made", code=CODE, account="Acme")["state"] == "waits"
        github.installations = [github.on("acme")]
        assert page.go("look")["state"] == "linked"

    status, out, shown, page = window(person, computer=root)
    assert status == 0 and out == f"GitHub is linked for acme: 1 project. Choose others at {CHOOSE}\n"
    said = {"output": out, "terminal": shown, "page": json.dumps([one for one in page.seen if "back" not in one])} | {
        str(path): path.read_bytes().decode(errors="replace") for path in tmp_path.rglob("*")
        if path.is_file() and keys not in path.parents and path != _file(root)}
    never = (*github.pem.splitlines()[1:-1], *UNUSED.values(), TOKEN, CODE, page.token, *took)
    assert _file(root).is_file() and [(where, it[:9]) for where, text in said.items() for it in never if it in text] == []


def test_a_link_that_github_does_not_know_opens_the_window_there_too(root, window, fake, keys, tmp_path):  # noqa: F811
    Maker(fake, keys, tmp_path)
    _link(root, keys, key="other.pem")

    def person(page: Page) -> None:
        page.let_in()
        assert page.go("open", again=False)["state"] == "gone"
        page.step("end")

    status, out, _shown, _page = window(person, computer=root)
    assert status == 0 and "GitHub doesn't know this link any more" in out and f"link it again with `{LINK}`" in out


# --- a computer that has a link already -----------------------------------------------------------


@pytest.mark.parametrize("case", ["fine", "all of them", "none chosen", "suspended", "gone", "no answer"])
def test_the_first_link_that_waits_for_the_person_comes_before_a_new_one(root, github, page, fake, keys, case):  # noqa: F811
    before = _link(root, keys)
    github.installations = [github.on("acme", suspended="2026-01-01T00:00:00Z" if case == "suspended" else None)]
    if case == "all of them":
        github.installations[0]["repository_selection"], github.repositories = "all", []
    elif case == "none chosen":
        github.installations = []
    elif case == "gone":
        fake.on("GET", "/gh/app", 401, {})
    elif case == "no answer":
        fake.on("GET", "/gh/app", 503, {})
    one = page()
    state = one.open()
    [view, *_] = there([state, "never"], **OF_THE_PC)["views"]
    if case in ("fine", "all of them"):
        assert (state["state"], state["linked"], view["title"]) == ("ready", LINKED, "Link GitHub")
        _says(view, "GitHub is linked for acme (App crew-bots). This can add another account.")
        told = there([state], {"type": {"account": "ACME"}}, {"type": {"account": "else"}}, **OF_THE_PC)["views"]
        _says(told[1], "GitHub is linked for acme (App crew-bots) already. A new link for acme takes its place.")
        _says(told[2], "This can add another account.")
        return
    comes_to, title, says = {
        "none chosen": ("waits", "Choose your projects", "Now say at GitHub which projects"),
        "suspended": ("waits", "acme paused this at GitHub", "Lift that in the settings there"),
        "gone": ("gone", "GitHub doesn’t know this link any more", "It was for acme. The App or its key was deleted there."),
        "no answer": ("waits", "Waiting for GitHub", "GitHub didn’t say how it stands: GitHub: HTTP 503.")}[case]
    # The link was there before: this window shows it and saved nothing.
    assert (state["state"], state["is_saved"], view["title"]) == (comes_to, False, title)
    _says(view, says)
    if case == "gone":
        _says(there([state], {"page": "pagehide"}, **OF_THE_PC)["views"][-1], "Nothing was changed.")
    press = "Link again" if case == "gone" else "Link another account"
    assert [press, True] in view["buttons"] and view["waits"] == ([] if case == "gone" else [5000])
    ready = one.open(again=True)
    # One that GitHub knows no more is not called linked, and one that it said nothing of has no name.
    linked = {"gone": [], "no answer": [{"account": "acme", "app": None}]}.get(case, LINKED)
    assert (ready["state"], ready["linked"], ready["is_saved"]) == ("ready", linked, False)
    told = there([state, ready], {"press": press, "at_once": True}, {}, **OF_THE_PC)
    assert _steps(told) == [{"step": "open", "again": False}, {"step": "open", "again": True}]
    assert told["views"][-1]["title"] == "Link GitHub"
    assert ("GitHub is linked for acme" in " ".join(told["views"][-1]["text"])) is (case != "gone")
    assert told["views"][-1]["fields"]["account"]["value"] == ("acme" if case == "gone" else "")
    assert _file(root).read_bytes() == before


@pytest.mark.parametrize("known", ["known", "no answer", "unknown", "unreadable", "in use for beta"])
def test_the_new_app_of_an_account_takes_the_place_of_the_one_before(root, github, page, fake, keys, known):  # noqa: F811
    """GitHub can need a moment until it knows the new one, and that is no link that is gone."""
    before = _link(root, keys)
    _link(root, keys, of=BETA, name="beta", number=(its := "42" if known == "in use for beta" else "7"))
    github.app["id"], github.pem = 43, (keys / "other.pem").read_text()  # so the stand-in takes nothing that is signed for it
    if known == "unreadable":
        _file(root).write_text("{")
    elif known in ("no answer", "unknown"):
        fake.on("GET", "/gh/app", 503 if known == "no answer" else 401, {})
    state = page().made(CODE, "acme")
    assert (state["state"], state["is_saved"]) == ("waits", True) and _file(root).read_bytes() != before
    assert json.loads(_file(root).read_text())["app"] == "43" and json.loads(_file(root, BETA).read_text())["app"] == its
    assert state["replaced"] == {"known": {"number": "42", "name": "crew-bots", "page": PAGE},
                                 "no answer": {"number": "42", "name": None, "page": None},
                                 "unreadable": {"number": None, "name": None, "page": None}}.get(known)
    view = back([state, "never"], **OF_THE_PC)["views"][0]
    if known != "no answer":
        assert state["why"] == "it doesn't know the new App yet" and view["title"] == "Waiting for GitHub"
    assert ("pp from before" in " ".join(view["text"])) is bool(state["replaced"])
    if state["replaced"]:
        _says(view, {"known": "from before is still at GitHub. If nothing else uses it, you can delete it there: crew-bots. "
                              "Only this window says so.",
                     "no answer": "Its App ID is 42. Only this window says so.",
                     "unreadable": "Its name can’t be read here any more."}[known])
    if known == "known":
        assert view["links"][0]["href"] == PAGE


def test_what_goes_wrong_after_the_save_does_not_undo_it(root, github, page, keys, monkeypatch):  # noqa: F811
    _link(root, keys)
    _file(root).with_name(".tmp-github-x").mkdir()  # what a save removes, had an earlier one left it as a file
    github.app["id"], github.pem = 43, (keys / "other.pem").read_text()
    state = page().made(CODE, "acme")
    assert (state["state"], state["is_saved"], state["replaced"]["name"]) == ("waits", True, "crew-bots")
    _link(root, keys)
    github.code, one = CODE, page()
    with monkeypatch.context() as patch:
        patch.setattr(github_computer_window, "look_up", lambda *_given: (_ for _ in ()).throw(OSError(errno.ENOSPC, "x")))
        state = one.made(CODE, "acme")
    assert (state["state"], state["is_saved"]) == ("failed", True) and json.loads(_file(root).read_text())["app"] == "43"
    _says(back([state], **OF_THE_PC)["views"][0], "The key is saved. Open the window again to go on.")
    assert one.open()["replaced"] == {"number": "42", "name": None, "page": None}


def test_only_the_app_that_was_just_made_can_be_new_to_github(root, github, page, keys):  # noqa: F811
    _link(root, keys, key="other.pem")  # as after its key was deleted there
    github.app["owner"], github.app["id"], github.pem = github.account("beta"), 43, (keys / "other.pem").read_text()
    one = page()
    assert one.made(CODE, "beta")["why"] == "it doesn't know the new App yet"
    assert ((state := one.open())["state"], state["account"]) == ("gone", "acme")
    assert one.made(CODE, "beta")["stays"] == [{"number": "43", "name": None, "page": None}]  # that code was used
    _file(root).unlink()
    assert one.open()["why"] == "it doesn't know the new App yet"


def test_what_took_the_place_of_an_app_is_said_of_its_own_account(root, github, page, keys):  # noqa: F811
    _link(root, keys)
    one, github.pem = page(), (keys / "other.pem").read_text()
    github.app["id"] = 43
    assert one.made(CODE, "acme")["replaced"]["number"] == "42"
    github.app["owner"], github.app["id"], github.code = github.account("beta"), 44, CODE
    assert ((state := one.made(CODE, "beta"))["account"], state["replaced"]) == ("beta", None)


# --- what goes wrong ----------------------------------------------------------------------------


def test_an_app_of_another_account_links_nothing(root, github, page, keys):  # noqa: F811
    """Whoever is signed in at GitHub decides whose App it is. What that account has here already may be in use."""
    before = _link(root, keys, number="7")
    one = page()
    state = one.made(CODE, "beta")
    assert (state["state"], state["account"], state["app"]["owner"], state["is_saved"]) == ("of_another", "beta", "acme", False)
    assert [path.read_bytes() for path in _file(root).parent.iterdir()] == [before]
    assert one.keep()["state"] == "of_another"  # and nothing is left to be saved
    told = back([state, one.open(again=True)], {"press": "Start again"}, account="beta", **OF_THE_PC)
    assert told["views"][0]["title"] == "GitHub made it for acme, not for beta"
    _says(told["views"][0], "Nothing was linked. Sign in to GitHub as beta, and start again. You can delete that App there.")
    assert told["views"][0]["links"][0]["href"] == PAGE and told["views"][1]["title"] == "Link GitHub"
    assert told["views"][1]["fields"]["account"]["value"] == "beta" and _steps(told)[-1] == {"step": "open", "again": True}
    _says(back([state], {"page": "pagehide"}, **OF_THE_PC)["views"][-1], "Nothing was changed.")


@pytest.mark.parametrize("before, keeps", [
    (200, "Don’t delete crew-bots there: PC uses it."), (503, "Don’t delete the App with the ID 42 there: PC uses it."), (401, "")])
def test_no_page_has_the_person_delete_the_app_that_is_linked(root, github, page, fake, keys, before, keeps):  # noqa: F811
    was, github.code = _link(root, keys), "another"
    _link(root, keys, of=BETA, name="beta")  # by the same App
    if before != 200:
        fake.on("GET", "/gh/app", before, {})
    state = page().made(CODE, "acme")
    assert (state["state"], state["is_saved"]) == ("not_made", False) and _file(root).read_bytes() == was
    told, keeps = back([state], {"page": "pagehide"}, **OF_THE_PC)["views"], keeps.replace("PC", PC)
    for view in told[0], told[-1]:  # also once the window has ended
        assert "Nothing was linked." in (text := " ".join(view["text"])) and "delete it" in text.lower()
        assert keeps in text and ("Don’t delete" in text) is bool(keeps)


@pytest.mark.parametrize("case, says", [("spent", "GitHub: HTTP 404"), ("no owner", "GitHub didn't say whose App that is")])
def test_without_a_key_or_an_owner_there_is_no_link(root, github, page, case, says):
    if case == "spent":
        github.code = "another"
    else:
        github.app["owner"] = {"slug": "big-co", "id": 5}
    state = page().made(CODE, "acme")
    assert (state["state"], state["account"], state["why"], state["stays"]) == ("not_made", "acme", says, [])
    assert not (root / "state").exists()
    told = back([state, {"state": "ready", "team": None, "linked": []}], {"press": "Start again"}, **OF_THE_PC)
    _says(told["views"][0], "Nothing was linked. GitHub may have made the App, and without its key it is of no use.",
          "Delete it, and start again.")
    assert told["views"][0]["code"] == [] and told["views"][1]["title"] == "Link GitHub"


def test_a_key_that_the_disk_refuses_is_kept_until_it_is_saved(root, github, page, fake, monkeypatch):  # noqa: F811
    def full(*_given):
        raise OSError(errno.ENOSPC, "No space left", CODE)

    one = page()
    with monkeypatch.context() as patch:
        patch.setattr(github_computer, "save", full)
        state = one.made(CODE, "acme")
        assert (state["state"], state["is_saved"], state["why"]) == ("unsaved", False, "No space left on device")
        assert [getattr(one, step)()["state"] for step in ("look", "keep", "open", "look")] == ["unsaved"] * 4
        assert not (root / "state").exists() and not one.window.is_done and "PRIVATE KEY" not in repr(one.window._new)
    github.code = "another-made-up-code"  # a further App costs this one nothing
    for step, comes_to in ((lambda: one.go("acme"), "closed"), (lambda: one.made(github.code, "acme"), "not_made")):
        waits = step()
        assert waits["state"] == comes_to and "not saved yet" in waits["why"]
    assert one.keep()["state"] == "waits" and _file(root).is_file() and fake.count(ASKED) == 1
    view, *_, ended = back([state], {"page": "pagehide"}, **OF_THE_PC)["views"]
    _says(view, "No space left on device.",
          "If you close it, crew-bots stays at GitHub. It is of no use without its key, and you can delete it there.")
    _says(ended, "crew-bots is of no use without it, and you can delete it at GitHub.")
    assert [link["href"] for link in view["links"]] == [PAGE]
    assert view["code"] == [] and view["buttons"] == [["Save it again", True], ["Close, and lose the key", True]]


def test_what_else_stands_in_the_way(root, github, page, keys, monkeypatch):  # noqa: F811
    one = page()
    state = one.go("../acme")
    assert (state["state"], state["linked"]) == ("ready", []) and "no name of an account" in state["why"]
    # The step that takes the new App checks the account too: it decides whose App this may be, and a terminal prints it.
    state = page().made(CODE, "acme\x1b[2J")
    assert (state["state"], state["account"], state["is_saved"]) == ("not_made", "", False)
    assert "no name of an account" in state["why"] and not _file(root).exists()
    _link(root, keys)
    one = page()
    assert (waits := one.open())["state"] == "waits"
    _file(root).unlink()  # somebody took it away meanwhile
    state = one.look()
    assert (state["state"], state["is_saved"], state["hint"]) == ("closed", False, LINK)
    view = there([waits, state], {}, **OF_THE_PC)["views"][-1]
    _says(view, "The link is gone from this computer", "Nothing was changed.")
    assert "The key is saved" not in " ".join(view["text"])
    monkeypatch.setattr(github_window, "_SEARCH_PATH", "/nowhere")
    state = page().open()
    assert (state["state"], state["team"]) == ("closed", None) and "openssl is not on this computer" in state["why"]


@pytest.mark.parametrize("everything", [True, False])
def test_the_last_page_says_what_the_link_reaches(root, github, page, keys, everything):  # noqa: F811
    _link(root, keys)
    github.repositories = [repository(f"acme/p{at}", at + 1, f"2026-01-01T00:00:0{at}Z") for at in range(5)]
    one = page()
    assert one.open()["state"] == "waits"
    its = {"repository_selection": "all" if everything else "selected"}
    # What it lacks is allowed on one page at GitHub and approved on another, and until then the window goes on.
    github.installations = [github.on("acme", contents="read") | its]
    assert (state := one.look())["state"] == "waits" and not one.window.is_done and page().open()["state"] == "waits"
    [view, *_] = there([state, "never"], **OF_THE_PC)["views"]
    assert view["title"] == "One more step at GitHub" and [link["href"] for link in view["links"]] == [PAGE, CHOOSE]
    _says(view, "It may not change the files of acme’s projects yet. Allow that at GitHub, then approve it for acme.",
          "This page sees by itself when that is done.")
    github.installations = [github.on("acme") | its]
    told = there([one.look()], {}, {"page": "pagehide"}, **OF_THE_PC)
    view = told["views"][0]
    _says(view, "It reaches all projects of acme, later ones too." if everything
          else "It reaches 5 projects of acme: p4, p3, p2 and 2 more.")
    assert [link["href"] for link in view["links"]] == [CHOOSE]
    _says(told["views"][2], "GitHub is linked.")


# --- what the command says at the end ----------------------------------------------------------------


ITS = {"id": int(ACME), "name": "acme", "state": "waits", "suspended": False, "why": None, "hint": None, "page": CHOOSE,
       "all_projects": False, "lacks": [], "projects": 0}
APP = {"name": "crew-bots", "owner": "acme", "page": PAGE, "install_page": CHOOSE}
WAITS = {"state": "waits", "is_saved": True, "accounts": [ITS], "projects": [], "total": 0, "replaced": None, "app": APP}
DELETE = f"look at GitHub for an App that was made just now, which is of no use without its key: delete it there, then run `{LINK}`"

MAY_BE = (f"`{LIST}` shows what is linked, with the App's name in each address. If the App that was made just now is not among "
          f"them, it is of no use without its key: delete that one at GitHub, then run `{LINK}`")


def _ended(state: dict) -> _Window:
    window = object.__new__(_Window)  # noqa: F811
    window.process = SimpleNamespace(told=lambda: (1, state))
    return window


@pytest.mark.parametrize("state, says", [
    ({"state": "ready", "linked": [], "is_saved": False}, [NOTHING]),
    ({"state": "closed", "why": "x", "is_saved": True}, [f"The key is saved. How it stands: `{LIST}`"]),
    ({"state": "go", "is_saved": False}, [f"The page did not come back from GitHub. If you made an App there, {DELETE}.", NOTHING]),
    (WAITS, [f"GitHub waits for you to choose projects of acme: {CHOOSE}"]),
    (WAITS | {"state": "gone", "accounts": [ITS | {"state": "not_told", "why": "it is gone", "hint": "link it again"}]},
     ["What this computer reaches of acme is not known now: it is gone.", "  link it again."]),
    (WAITS | {"replaced": {"number": "7", "name": "old", "page": "https://github.com/x"}},
     [f"GitHub waits for you to choose projects of acme: {CHOOSE}",
      "The App from before may still be at GitHub (old, https://github.com/x). If nothing else uses it, you can delete it there."]),
    (WAITS | {"replaced": {"number": "7", "name": None, "page": None}},
     [f"GitHub waits for you to choose projects of acme: {CHOOSE}",
      "The App from before may still be at GitHub (its App ID is 7). If nothing else uses it, you can delete it there."]),
    (WAITS | {"replaced": {"number": None, "name": None, "page": None}},
     [f"GitHub waits for you to choose projects of acme: {CHOOSE}",
      "An App from before may still be at GitHub. If nothing else uses it, you can delete it there. Its name can't be read here "
      "any more."])], ids=str)
def test_the_end_says_how_the_link_stands(state, says):
    output = _ended(state).end()
    assert [*output.lines] == says and output.data.keys() == {"is_saved", "accounts", "projects", "total"}
    assert output.data["is_saved"] is state["is_saved"]


@pytest.mark.parametrize("state, says, does", [
    ({"state": "unsaved", "why": "No space left on device", "app": APP}, "could not be saved: No space left on device",
     f"delete it at GitHub ({PAGE}), then run `{LINK}`"),
    ({"state": "not_made", "why": "GitHub: HTTP 404", "stays": []}, "GitHub: HTTP 404; nothing was linked", DELETE),
    ({"state": "not_made", "why": "x", "stays": [{"name": "crew-bots", "number": "42"}, {"name": None, "number": "7"}]},
     "nothing was linked", f"{DELETE}. Don't delete crew-bots and the App with the ID 7: this computer uses them"),
    ({"state": "of_another", "account": "beta", "app": APP}, "GitHub made the App for acme, not for beta; nothing was linked",
     f"sign in to GitHub as beta, then run `{LINK}` again. You can delete that App: {PAGE}"),
    ({"state": "lost", "may_be_saved": True}, "may be saved or not", MAY_BE),
    ({"state": "fetching", "is_saved": False}, "may be saved or not", MAY_BE), ({}, "may be saved or not", MAY_BE),
    ({"state": "failed", "why": "KeyError", "is_saved": True}, "the link is saved, but then something went wrong: KeyError",
     f"how it stands: `{LIST}`")])
def test_an_app_that_may_be_at_github_for_nothing_is_never_kept_quiet(state, says, does):
    window = _ended(state)  # noqa: F811
    assert window.is_done  # so it is told after Ctrl-C too
    with pytest.raises(CommandFailure) as failed:
        window.end()
    assert says in str(failed.value) and does in failed.value.error.hint


def test_without_a_browser_here_it_names_the_other_way(root, no_window, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SSH_CONNECTION", "x")
    status, out, _shown = no_window(computer=root)
    assert status == 2 and "nothing was changed" in out and f"`{LINK} --existing`" in out
