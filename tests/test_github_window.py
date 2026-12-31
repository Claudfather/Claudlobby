"""What the key window does to give a team a GitHub App of its own (#3403): what the page is told at each step, what GitHub is
asked, what is saved, and how a link goes on that broke off.

The team is that of ``tests/fixtures/key_crew.py``, and the stand-in for GitHub that of ``test_connector_link``, which also has
the page where a person confirms a new App. No key, code or other secret may ever stand in a state: every one that a page here
was told is looked through at the end. Everything is made up.
"""

from __future__ import annotations

import errno
from functools import partial
import json
from pathlib import Path
import re

import pytest

from claudlobby import dotenv, github_computer, github_login, github_window
from claudlobby.config import ConnectorEntry, ProjectConfig
from claudlobby.connector_changes import KeyChanges, read_for
from claudlobby.credentials import needed_by_the_app
from claudlobby.dotenv import read
from claudlobby.github_app import NEEDS, Installation, to_make
from claudlobby.github_window import GithubWindow
from tests.fixtures.fake_provider import fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import BEFORE, FLEET
from tests.test_connector_keys import _events, crew  # noqa: F401 - a fixture
from tests.test_connector_link import (  # noqa: F401 - a fixture
    INSTALLATION, KEY, NUMBER, TOKEN, GitHub, _settings, _use, keys)

CODE = "made-up-one-time-code-a1b2c3"
UNUSED = {"client_secret": "made-up-client-secret-77", "webhook_secret": "made-up-webhook-secret-88"}
ASKED = "/gh/app-manifests/[^/]*/conversions"


class Maker(GitHub):
    """GitHub, with its page for new Apps. The person confirmed there, and the App is on no account yet."""

    def __init__(self, fake, keys, folder: Path):  # noqa: F811
        super().__init__(fake, keys, folder)
        self.installations, self.code, self.fake = [], CODE, fake
        self.app["owner"]["type"] = "Organization"
        self.pem = (keys / "app.pem").read_text()
        fake.on("GET", "/gh/users/acme", 200, {"login": "Acme", "type": "Organization"})
        fake.on("POST", ASKED, fn=self._made)

    def _made(self, req):
        its, self.code = self.code, None  # once
        if req.path.split("/")[3] != its:
            return 404, {}, {"message": "Not Found"}
        return 201, {}, self.app | UNUSED | {"pem": self.pem, "client_id": "Iv1.madeup"}


class Page:
    def __init__(self, window):
        self.told: list[dict] = []
        self.window = window(say=self.told.append)

    def __getattr__(self, step: str):
        def take(*given, **more):
            state = getattr(self.window, step)(*given, **more)
            self.told.append(json.loads(json.dumps(state)))
            return self.told[-1]
        return take


@pytest.fixture
def github(crew, fake, keys, tmp_path):  # noqa: F811
    crew.paths.fleet_yaml.write_text(_settings())
    return Maker(fake, keys, tmp_path)


@pytest.fixture
def page(crew, github):  # noqa: F811
    yield from pages(github, partial(GithubWindow, crew.root, FLEET))


def pages(github: Maker, window):
    """Makes a page of such a window, as often as a test asks for one, and looks through what they were told at the end."""
    made: list[Page] = []

    def make() -> Page:
        made.append(Page(window))
        return made[-1]

    yield make
    said = json.dumps([one.told for one in made])
    secret = [line for line in github.pem.splitlines() if len(line) > 20 and "-----" not in line]
    assert [one for one in (*secret, *github.signed, *UNUSED.values(), CODE, TOKEN) if one in said] == []


def _made(page) -> Page:
    """A page whose App GitHub just made."""
    one = page()
    assert one.made(CODE, "acme")["state"] == "waits"
    return one


def _copies(crew) -> list[Path]:  # noqa: F811
    return sorted(crew.root.glob(f"state/keys/{FLEET}/*"))


# --- from the first page to the last -------------------------------------------


def test_an_app_is_made_and_linked_and_nobody_types_or_sees_a_key(crew, github, page, keys, fake):  # noqa: F811
    crew.fleet.projects = {"site": ProjectConfig("site", "Site", repos=["Acme/Site", "acme/api", "acme/docs", "else/tool"])}
    _means_the_app(crew, "writer")
    one = page()
    ready = one.open()
    assert (ready["state"], ready["team"], ready["accounts"], ready["bots"]) == ("ready", FLEET, ["acme", "else"], ["writer"])
    assert [ask["name"] for ask in ready["asks"]] == [title for title, _least, _why in NEEDS.values()] and fake.seen == []
    go = one.go("acme")
    assert (go["state"], go["account"]) == ("go", "Acme")
    assert go["address"] == "https://github.com/organizations/Acme/settings/apps/new"
    assert crew.level.read_text() == BEFORE and not one.window.is_done

    # GitHub sends the browser back, and another process than the one before goes on.
    one = page()
    waits = one.made(CODE, "Acme")
    assert (waits["state"], waits["is_saved"], waits["wanted_for"], waits["suspended"]) == ("waits", True, None, [])
    assert waits["app"] == {"number": "42", "name": "crew-bots", "owner": "acme",
                            "page": "https://github.com/organizations/acme/settings/apps/crew-bots",
                            "install_page": "https://github.com/apps/crew-bots/installations/new"}
    assert waits["of_others"] == ["else/tool"] and [state["state"] for state in one.told[:2]] == ["fetching", "saving"]
    [copy], has = _copies(crew), read(crew.level)
    assert (has[NUMBER], has[KEY]) == ("42", str(copy)) and INSTALLATION not in has and crew.restarts == []
    assert copy.read_bytes() == (keys / "app.pem").read_bytes() and copy.stat().st_mode & 0o777 == 0o600
    assert one.look()["state"] == "waits" and not one.window.is_done

    github.installations = [github.on("acme", statuses="read")]
    done = one.look()
    assert (done["state"], done["account"], done["repositories"]) == ("linked", "acme", ["acme/site", "acme/api"])
    assert done["not_reached"] == ["acme/docs", "else/tool"] and len(done["lacks"]) == 1 and one.window.is_done
    assert read(crew.level) == has | {INSTALLATION: "777"} and crew.level.read_text().startswith(BEFORE)
    assert crew.restarts == ["writer"] and done["restarted"] == {"writer": None} and done["gaps"] == []
    assert "slug: crew-bots" in "\n".join(done["next"]) and "bot_user_id: 9001" in "\n".join(done["next"])
    # The code was sent once and to that one address. What needs no key was asked without one.
    assert fake.count(ASKED) == 1
    assert [req.path for req in fake.seen if "authorization" not in req.headers and "ghstatus" not in req.path] == [
        "/gh/users/acme", f"/gh/app-manifests/{CODE}/conversions"]
    events = _events(crew, "key_changed")
    assert [(data["key"], data["by"]) for _event, data in events] == [(NUMBER, "window"), (KEY, "window"),
                                                                     (INSTALLATION, "window")]
    kept = "".join(path.read_text(errors="replace") for path in crew.root.rglob("*") if path.is_file() and path != copy)
    secret = [line for line in github.pem.splitlines() if "-----" not in line]
    assert [each for each in (*secret, *github.signed, *UNUSED.values(), CODE, TOKEN) if each in kept] == []


# --- before GitHub --------------------------------------------------------------


@pytest.mark.parametrize("account, answer, kind, says", [
    ("bo", (200, {"login": "bo", "type": "User"}), None, "https://github.com/settings/apps/new"),
    ("bo", (503, {}), None, "which"), ("bo", (200, {"login": "bo", "type": "Something"}), None, "which"),
    ("bo", (503, {}), "person", "https://github.com/settings/apps/new"),
    ("bo", (503, {}), "organization", "https://github.com/organizations/bo/settings/apps/new"),
    ("bo", (200, {"login": "bo", "type": "User"}), "organization", "https://github.com/settings/apps/new"),
    ("bo", (404, {"message": "Not Found"}), None, "GitHub knows no account called bo"),
    ("bo", (200, {"login": "bo\x1b[2J", "type": "User"}), None, "a form that it doesn't use"),
    ("../bo", None, None, "no name of an account"), ("", None, None, "no name of an account")])
def test_the_account_decides_the_page_at_github(fake, page, account, answer, kind, says):  # noqa: F811
    if answer:
        fake.on("GET", "/gh/users/bo", *answer)
    one = page()
    one.open()
    state = one.go(account, kind=kind)
    if says == "which":
        assert (state["state"], state["account"]) == ("which", "bo")
    elif says.startswith("https"):
        assert (state["state"], state["address"]) == ("go", says)
    else:
        assert state["state"] == "ready" and says in state["why"] and state["asks"]
    assert len(fake.seen) == bool(answer)


@pytest.mark.parametrize("team, workflows", [(FLEET, False), ("a-team-with-a-name-that-is-much-too-long", True)])
def test_what_github_is_asked_for(crew, team, workflows):  # noqa: F811
    _address, form = to_make("acme", of_an_organization=True, workflows=workflows, **GithubWindow(crew.root, team)._what_for())
    assert re.fullmatch(rf"{team[:24]}-bots-[0-9a-f]{{4}}", form["name"]) and len(form["name"]) <= 34
    assert form["description"] == f"What the bots of the team {team} work as."
    needs = {"contents": "write", "issues": "write", "pull_requests": "write", "statuses": "write", "checks": "read",
             "actions": "read", "metadata": "read"}
    assert form["default_permissions"] == needs | ({"workflows": "write"} if workflows else {})
    assert form["public"] is False and form["url"] == "https://github.com/acme" and "hook_attributes" not in form
    assert Installation("1", "acme", form["default_permissions"], False).lacks == []


@pytest.mark.parametrize("case", ["a part", "a form", "in use", "another App's settings", "all teams", "no openssl", "no gh"])
def test_what_stands_in_the_way_is_said_before_github(crew, fake, github, page, monkeypatch, case):  # noqa: F811
    if case == "a part":
        crew.level.write_text(f"{BEFORE}{NUMBER}=42\n")
    elif case == "a form":
        crew.level.write_text(f"{BEFORE}{NUMBER}=$OTHER\n{KEY}=/k\n{INSTALLATION}=7\n")
    elif case == "in use":
        _means_the_app(crew, "writer")
        (crew.root / ".env").write_text(f"{NUMBER}=43\n")
    elif case == "another App's settings":
        _use(crew, "writer", slug="old-bots")
    elif case == "all teams":
        crew.needs["other"] = []
        crew.another_team("other")
        monkeypatch.setattr("claudlobby.github_link.read_for", lambda **asked: read_for(**asked)._replace(of_all_teams=True))
    elif case == "no openssl":
        monkeypatch.setattr(github_window, "_SEARCH_PATH", "/nowhere")
    else:
        monkeypatch.setattr(github_window, "installed_program", lambda name: None)
    state = page().open()
    if case == "no gh":
        assert state["state"] == "ready" and state["missing"] == ["gh"]
        return
    says = {"a part": "only a part of a GitHub App", "a form": "only a part of a GitHub App", "in use": "in use already (writer)",
            "another App's settings": "in use already (writer)", "no openssl": "openssl is not on this computer",
            "all teams": "every team of this computer reads the file"}[case]
    assert state["state"] == "closed" and says in state["why"] and state["hint"] and fake.seen == []


# --- the App is made ------------------------------------------------------------


@pytest.mark.parametrize("case, says", [
    ("spent", "HTTP 404"), ("no answer", "HTTP 503"), ("no key", "a form that it doesn't use"),
    ("another key", "a form that it doesn't use"), ("no number", "a form that it doesn't use"),
    ("an odd code", "a form that it doesn't use")])
def test_an_app_whose_key_did_not_come_is_said_to_be_one(crew, fake, github, page, case, says):  # noqa: F811
    if case == "spent":
        github.code = "another"
    elif case == "no answer":
        fake.on("POST", ASKED, 503, {"message": CODE})
    elif case == "no number":
        github.app["id"] = "42"
    elif case.endswith("key"):
        github.pem = "made-up-key-that-is-none" if case == "another key" else None
    state = page().made("../../user" if case == "an odd code" else CODE, "acme")
    github.pem = github.pem or ""
    assert (state["state"], state["account"], state["is_saved"]) == ("not_made", "acme", False) and says in state["why"]
    assert state["command"] == f"claudlobby --fleet {FLEET} connector link github --existing"
    assert crew.level.read_text() == BEFORE and _copies(crew) == [] and fake.count(ASKED) == (case != "an odd code")


@pytest.mark.parametrize("earlier", [False, True])
def test_a_key_that_the_disk_refuses_is_kept_until_it_is_saved(crew, fake, github, page, keys, monkeypatch, earlier):  # noqa: F811
    """Also when the team has an earlier App, on no account: that one is saved, and this one is not."""
    def full(*_given, check_only=False, **_more):
        if not check_only:
            raise OSError(errno.ENOSPC, "No space left", CODE)

    if earlier:
        github.app["id"], github.pem = 41, (keys / "other.pem").read_text()
        page().made(CODE, "acme")
        github.app["id"], github.pem, github.code = 42, (keys / "app.pem").read_text(), CODE
    had, copies, asked = crew.level.read_text(), _copies(crew), fake.count(ASKED) + 1
    one = page()
    assert one.open(again=True)["state"] == "ready"
    with monkeypatch.context() as patch:
        patch.setattr(dotenv, "set_keys", full)
        state = one.made(CODE, "acme")
        assert (state["state"], state["is_saved"]) == ("unsaved", False) and "No space left" in state["why"]
        assert state["command"] == f"claudlobby --fleet {FLEET} connector link github --existing"
        assert [getattr(one, step)()["state"] for step in ("look", "keep", "open", "look")] == ["unsaved"] * 4
        patch.setattr(github_window, "begin_link", full)  # and whatever else goes wrong
        assert one.keep()["state"] == "unsaved"
    assert crew.level.read_text() == had and _copies(crew) == copies and not one.window.is_done
    github.code = "another-made-up-code"  # a further App costs this one nothing
    for step, comes_to in ((lambda: one.go("acme"), "closed"), (lambda: one.made(github.code, "acme"), "not_made")):
        state = step()
        assert (state["state"], state["is_saved"]) == (comes_to, False) and "not saved yet" in state["why"]
    assert one.keep()["is_saved"] and len(_copies(crew)) == len(copies) + 1 and read(crew.level)[NUMBER] == "42"
    assert one.keep()["state"] == "waits" and len(_copies(crew)) == len(copies) + 1 and fake.count(ASKED) == asked


def test_what_goes_wrong_after_the_save_does_not_undo_it(crew, page, monkeypatch):  # noqa: F811
    def fails(*_given, **_more):
        raise OSError(errno.EIO, "x")

    monkeypatch.setattr(KeyChanges, "record", fails)
    state = page().made(CODE, "acme")
    assert (state["state"], state["is_saved"]) == ("failed", True) and len(_copies(crew)) == 1


@pytest.mark.parametrize("case, says", [("no openssl", "openssl is not"), ("an odd answer", "a form that it doesn't use")])
def test_what_keeps_an_app_from_being_looked_at_costs_no_key(crew, github, page, monkeypatch, case, says):  # noqa: F811
    if case == "no openssl":
        monkeypatch.setattr("claudlobby.key_checks._SEARCH_PATH", "/nowhere")
    else:
        github.app["slug"] = "two words"
    state = page().made(CODE, "acme")
    assert (state["state"], state["is_saved"], state["app"]) == ("waits", True, None) and says in state["why"]
    assert len(_copies(crew)) == 1


def test_the_computers_own_link_is_one_more_sentence_and_never_in_the_way(crew, page, keys):  # noqa: F811
    assert page().open()["has_the_computer_a_link"] is False
    github_computer.save(crew.root, github_computer.Link("777", "acme", "42", (keys / "app.pem").read_text()))
    assert page().open()["has_the_computer_a_link"] is True
    (folder := crew.root / github_computer.FOLDER).rename(folder.with_name("aside"))
    folder.write_text("in the way")
    state = page().open()
    assert (state["state"], state["has_the_computer_a_link"]) == ("ready", False)


# --- a link that goes on --------------------------------------------------------


def test_a_team_that_has_an_app_sees_it_and_gets_no_second_one(crew, fake, github, page):  # noqa: F811
    _made(page)
    github.installations = [github.on("acme")]
    one = page()  # the window was closed, and is opened again
    assert (one.open()["state"], one.look()["state"]) == ("waits", "linked")
    before, asked = crew.level.read_text(), fake.count(ASKED)
    assert page().open(again=True)["state"] == "waits"  # it is on an account, whichever bots use it
    _use(crew, "writer")
    one = page()
    for again in (False, True):
        assert one.open(again=again)["state"] == "waits"
    done = one.look()
    assert (done["state"], done["bots"], done["restarts"]["now"]) == ("linked", ["writer"], ["writer"])
    assert crew.level.read_text() == before and crew.restarts == []  # nobody asked for that
    for step, comes_to in ((lambda: one.go("acme"), "closed"), (lambda: one.made(CODE, "acme"), "not_made")):
        state = step()
        assert (state["state"], state["why"]) == (comes_to, f"{FLEET} has a GitHub App already")
    assert fake.count(ASKED) == asked and crew.level.read_text() == before


def test_an_app_of_the_wrong_account_can_be_made_anew(crew, github, page):  # noqa: F811
    github.app["owner"] = github.account("bo") | {"type": "User"}
    crew.fleet.projects = {"site": ProjectConfig("site", "Site", repos=["acme/site"])}
    one = page()
    state = one.made(CODE, "acme")
    assert (state["wanted_for"], state["app"]["owner"], state["of_others"]) == ("acme", "bo", ["acme/site"])
    assert state["app"]["page"] == "https://github.com/settings/apps/crew-bots" and state["can_begin_again"]
    assert one.open(again=True)["state"] == "ready"
    go = one.go("acme")  # which names the App that is saved, for whoever stops here
    assert (go["state"], go["app"], go["is_saved"]) == ("go", state["app"], True)
    crew.level.write_text(crew.level.read_text().replace(f"{NUMBER}='42'", f"{NUMBER}='43'"))
    assert "app" not in one.go("acme")  # it is another one by now
    github.app["owner"], github.code = github.account("acme") | {"type": "Organization"}, CODE
    assert page().made(CODE, "acme")["wanted_for"] is None and crew.restarts == []


@pytest.mark.parametrize("case", ["no answer", "suspended", "several", "another App"])
def test_what_github_or_the_settings_say_meanwhile(crew, fake, github, page, case):  # noqa: F811
    one = _made(page)
    before = crew.level.read_text()
    github.installations = [github.on("acme", suspended="2026-01-01T00:00:00Z" if case == "suspended" else None)]
    if case == "no answer":
        fake.on("GET", "/gh/app", 503, {})
    elif case == "several":
        github.installations.append(github.on("else", 888))
    elif case == "another App":
        crew.level.write_text(before := before.replace(f"{NUMBER}='42'", f"{NUMBER}='43'"))
    state = one.look()
    assert crew.level.read_text() == before and state["is_saved"] and not one.window.is_done and crew.restarts == []
    if case == "no answer":
        assert (state["state"], state["app"], state["why"]) == ("waits", None, "GitHub: HTTP 503")
        fake.on("GET", "/gh/app", fn=lambda req: github._as_app(req, github.app))
        assert one.look()["state"] == "linked"
    elif case == "suspended":
        assert (state["state"], state["suspended"]) == ("waits", ["acme"])
    else:
        says = {"several": "on several accounts", "another App": "another GitHub App was saved"}[case]
        assert state["state"] == "closed" and says in state["why"] and state["hint"]


@pytest.mark.parametrize("now, comes_to", [
    ([("else", 888)], "closed"), ([("acme", 777, True), ("else", 888)], "waits"), ([("else", 888), ("acme", 777)], "linked")])
def test_a_team_changes_to_no_other_account_unasked(crew, github, page, now, comes_to):  # noqa: F811
    _means_the_app(crew, "writer")
    one = _made(page)
    github.installations = [github.on("acme")]
    assert one.look()["state"] == "linked"
    before, _ = crew.level.read_text(), crew.restarts.clear()
    github.installations = [github.on(account, number, "2026-01-01T00:00:00Z" if off else None)
                            for account, number, off in ((*its, False)[:3] for its in now)]
    one = page()
    one.open()
    state = one.look()
    assert (state["state"], state.get("account", "acme")) == (comes_to, "acme")
    assert crew.level.read_text() == before and crew.restarts == []
    if comes_to == "closed":
        assert "taken off the account where crew had it" in state["why"] and "to work on else now" in state["why"] and state["hint"]
    assert state.get("suspended", ["acme"]) == ["acme"]


def test_a_window_that_was_left_restarts_nobody(crew, github, page):  # noqa: F811
    _means_the_app(crew, "writer")
    one = _made(page)
    one.window._is_leaving, github.installations = lambda: True, [github.on("acme")]
    done = one.look()
    assert (done["state"], done["restarts"]["now"], crew.restarts) == ("linked", ["writer"], [])


def _means_the_app(crew, name: str) -> None:  # noqa: F811
    """The bot's settings give it the team's App, whichever that is."""
    crew.needs[name] = needed_by_the_app()
    crew.fleet.bots[name].connectors = [ConnectorEntry("github", server=False, login=github_login.APP)]
