"""``connector link github`` (#3403): the way to GitHub and back from this computer's own screen, and what is said at the end.

The person, the browser and the ``StandIn`` are those of ``test_connector_keys_window``, which also has what holds for every
window of a command: the terminal, the signals and a page that never asks again. GitHub is the stand-in of
``test_github_window``. No browser opens, nothing reaches the real GitHub, and every App, key and code is made up.
"""

from __future__ import annotations

from http.client import HTTPConnection
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("uvicorn")
from claudlobby.command_result import CommandFailure
from claudlobby.commands.connector_link_window import AppWindowHere
from claudlobby.dotenv import read
from claudlobby.plane import key_page
from claudlobby.plane.key_page import OPEN_PATH, RETURN_PATH
from tests.fixtures.fake_provider import fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import BEFORE, FLEET
from tests.test_connector_keys import _events, crew  # noqa: F401 - a fixture
from tests.test_connector_keys_window import (  # noqa: F401 - fixtures
    NOTHING, Page, _interrupt, _is_the_process_gone, no_window, stand_in, window)
from tests.test_connector_link import KEY, NUMBER, TOKEN, _settings, keys  # noqa: F401 - a fixture
from tests.test_github_window import CODE, UNUSED, Maker
from tests.test_github_window_page import APP, GO, LINKED, NOT_MADE, READY, UNSAVED, WAITS
from tests.test_key_window_doors import token_in

COMMAND = f"claudlobby --fleet {FLEET} connector link github"
LOST = {"state": "lost", "may_be_saved": True}
AT_GITHUB = f"look at GitHub for an App that was made for {FLEET} just now. Without its key it is of no use here: delete it"


def _to_github(page: Page) -> str:
    """From the code on the terminal to GitHub: what the page took along."""
    page.let_in()
    page.go("open", again=False)
    assert page.go("go", account="acme", workflows=False, kind=None)["state"] == "go"
    back = page.step("away", account="Acme")["back"]
    page.step("end")
    return back


def _and_back(page: Page) -> str:
    back = _to_github(page)
    page.until(_is_the_process_gone, "the end of the first process")
    status, said = page.ask(f"{RETURN_PATH}?code={CODE}&state={back}")
    assert status == 200 and page.token != token_in(said)
    page.token = token_in(said)
    return back


@pytest.fixture
def program(stand_in):  # noqa: F811
    stand_in.answers = {"open": [READY], "go": [GO], "made": [WAITS], "look": [LINKED]}
    return stand_in


# --- start to end -----------------------------------------------------------------------------


def test_an_app_goes_from_github_to_its_file_and_a_person_types_the_code_alone(crew, window, fake, keys, tmp_path):  # noqa: F811
    crew.paths.fleet_yaml.write_text(_settings())
    github, took = Maker(fake, keys, tmp_path), []

    def person(page: Page) -> None:
        took.append(_and_back(page))
        assert page.go("made", code=CODE, account="Acme")["state"] == "waits"
        github.installations = [github.on("acme")]
        assert page.go("look")["state"] == "linked"

    status, out, shown, page = window(person, link=True)
    assert status == 0 and out.startswith(
        f"{FLEET} has its own name on GitHub: crew-bots. It reaches 2 repositories of acme.\n\n") and "slug: crew-bots" in out
    [copy], has = [*(crew.root / "state/keys" / FLEET).iterdir()], read(crew.level)
    assert (has[NUMBER], has[KEY]) == ("42", str(copy)) and copy.read_bytes() == (keys / "app.pem").read_bytes()
    assert {event[1]["by"] for event in _events(crew, "key_changed")} == {"window"}
    # No part of the key, and nothing else that GitHub or this computer gave out, is anywhere but in that one copy.
    said = {"output": out, "terminal": shown, "page": json.dumps([one for one in page.seen if "back" not in one])} | {
        str(path): path.read_bytes().decode(errors="replace") for path in tmp_path.rglob("*")
        if path.is_file() and keys not in path.parents and path != copy}
    never = (*github.pem.splitlines()[1:-1], *UNUSED.values(), TOKEN, CODE, page.token, *took)
    assert [(where, it[:9]) for where, text in said.items() for it in never if it in text] == []


def test_the_page_that_comes_back_has_a_process_of_its_own(window, program):  # noqa: F811
    began = []

    def person(page: Page) -> None:
        _and_back(page)
        page.until(lambda: program.began, "the second process")
        began.append(program.began)
        assert page.go("made", code=CODE, account="Acme")["state"] == "waits" and page.go("look")["state"] == "linked"

    status, out, shown, _page = window(person, link=True, as_json=True)
    assert began == [{"is_admitted": True, "link": "github", "row": {"fleet": FLEET}}]
    assert status == 0 and "It asks for this code:" in shown and json.loads(out)["data"] == {
        "fleet": FLEET, "is_saved": True, "app": {"id": 42, "name": "crew-bots", "owner": "acme", "account": "acme",
                                                  "repositories": ["acme/site", "acme/api"], "lacks": []}}


def test_it_waits_while_the_page_is_at_github_and_ctrl_c_ends_that(window, program):  # noqa: F811
    def person(page: Page) -> None:
        _to_github(page)
        page.until(_is_the_process_gone, "the end of its process")
        time.sleep(0.3)  # in which the command would end if it did not wait
        assert page.ask(OPEN_PATH)[0] == 200
        _interrupt()

    status, out, shown, page = window(person, link=True)
    assert "The save has begun" not in shown
    assert status == 0 and out.startswith(f"The page did not come back from GitHub. If you made an App there, {AT_GITHUB}")
    assert out.endswith(f"\n{NOTHING}\n")
    with pytest.raises(ConnectionRefusedError):
        page.ask(OPEN_PATH)


def test_a_page_that_comes_back_and_goes_at_once_leaves_a_word_of_the_app(window, program):  # noqa: F811
    def person(page: Page) -> None:
        _and_back(page)
        page.step("end")

    status, out, _shown, _page = window(person, link=True)
    assert status == 6 and "an App may be saved here or not" in out and AT_GITHUB in out


def test_it_waits_no_longer_than_a_page_can_be_there(window, program, monkeypatch):  # noqa: F811
    monkeypatch.setattr("claudlobby.plane.key_window_here.AWAY_SECONDS", 0.5)
    status, out, _shown, _page = window(_to_github, link=True)
    assert status == 0 and "did not come back" in out and NOTHING in out and key_page.AWAY_SECONDS == 3600


def test_a_team_that_has_an_app_gets_the_page_too(window, program):  # noqa: F811
    program.answers["open"] = [{**WAITS, "app": None}]

    def person(page: Page) -> None:
        page.let_in()
        assert page.go("open", again=False)["state"] == "waits" and page.go("look")["state"] == "linked"

    assert window(person, link=True)[0] == 0


# --- where it cannot work -------------------------------------------------------------------------


def test_what_stands_against_it_is_said_before_a_browser_opens(crew, window):  # noqa: F811
    crew.paths.fleet_yaml.write_text(_settings())
    crew.level.write_text(f"{BEFORE}{NUMBER}=42\n")
    status, out, shown, _page = window(link=True)
    assert status == 4 and "the window cannot open: only a part of a GitHub App is saved" in out and f"{COMMAND} --existing" in out
    assert "this code" not in shown and not window.opened.exists() and _is_the_process_gone(10)


def test_without_a_browser_here_it_names_the_guide(no_window, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SSH_CONNECTION", "x")
    status, out, _shown = no_window(link=True)
    [guide] = [word for word in out.split() if word.endswith(".md,")]
    assert status == 2 and "nothing was changed" in out and "with --existing" in out
    assert (Path(__file__).parents[1] / guide.rstrip(",")).is_file()


# --- what is said at the end --------------------------------------------------------------------------


def _ended(state: dict) -> AppWindowHere:
    window = object.__new__(AppWindowHere)  # noqa: F811
    window.fleet, window.process = FLEET, SimpleNamespace(told=lambda: (1, state))
    return window


@pytest.mark.parametrize("state, is_done", [
    (READY, False), ({"state": "started", "step": "open"}, False), ({"state": "started", "step": "go"}, False), (GO, True),
    ({"state": "started", "step": "made"}, True), ({"state": "fetching", "is_saved": False}, True),
    (UNSAVED, True), (NOT_MADE, True),
    ({"state": "not_now", "before": UNSAVED}, True), ({"state": "not_now", "before": READY}, False),
    ({"state": "forgotten", "before": READY}, False), ({}, True), ({"state": "forgotten", "before": {}}, True),
    (WAITS, True), (LINKED, True), (LOST, True),
    ({"state": "lost", "may_be_saved": False}, False), ({"state": "closed", "why": "x", "is_saved": False}, False)], ids=str)
def test_whatever_can_have_left_an_app_somewhere_is_told_also_after_ctrl_c(state, is_done):
    assert _ended(state).is_done is is_done


@pytest.mark.parametrize("state, says", [
    (READY, [NOTHING]),
    ({"state": "forgotten", "before": READY}, [NOTHING]),
    ({"state": "failed", "why": "KeyError", "is_saved": False}, [NOTHING]),
    (WAITS, [f"{FLEET} has the App crew-bots, and its key is on this computer.",
             f"It reaches nothing yet. Choose its repositories at {APP['install_page']}, then run `{COMMAND}` again."]),
    ({**WAITS, "app": None}, [f"{FLEET} has a GitHub App, and its key is on this computer.", f"How it stands: `{COMMAND}`"]),
    ({**GO, "is_saved": True}, [f"The page did not come back from GitHub. If you made an App there, {AT_GITHUB} there, or have "
                                f"GitHub make a key for it and run `{COMMAND} --existing`.",
                                f"{FLEET} has a GitHub App, and its key is on this computer.", f"How it stands: `{COMMAND}`"]),
    ({**GO, "is_saved": True, "app": APP}, [
        f"The page did not come back from GitHub. If you made an App there, {AT_GITHUB} there, or have GitHub make a key for it "
        f"and run `{COMMAND} --existing`.", f"{FLEET} has the App crew-bots, and its key is on this computer.",
        f"It reaches nothing yet. Choose its repositories at {APP['install_page']}, then run `{COMMAND}` again."]),
    ({**LINKED, "not_reached": ["acme/docs"], "lacks": ["Issues: Read and write, to file"], "gaps": ["One gap."],
      "restarted": {"writer": None, "tester": "it did not come back"},
      "restarts": {"now": ["a"], "left_alone": ["b"], "stopping": [], "not_running": []}},
     [f"{FLEET} has its own name on GitHub: crew-bots. It reaches 2 repositories of acme.",
      f"acme/docs, which {FLEET} works on, is not among them. Add it to the App at GitHub if its bots are to push there.",
      "It lacks Issues: Read and write, to file.", "tester was not restarted: it did not come back",
      "a and b get it at the next restart.", "One gap.", "", "writer uses crew-bots."])])
def test_the_end_says_what_there_is_now(state, says):
    assert [*_ended(state).end().lines] == says


@pytest.mark.parametrize("state, says, does", [
    (UNSAVED, "could not be saved: No space left on device",
     f"make another key on the App's page, then run `{COMMAND} --existing`"),
    ({"state": "not_now", "before": UNSAVED}, "GitHub gives it to nobody again", "make another key"),
    (NOT_MADE, "did not come: GitHub: HTTP 404; nothing was changed", AT_GITHUB),
    ({**NOT_MADE, "is_saved": True}, "nothing was changed",
     f"`{COMMAND}` shows the App that is saved, which stays as it is. For another one, {AT_GITHUB}"),
    (LOST, "an App may be saved here or not", f"`{COMMAND}` shows the one that is saved. If that is none, or an earlier one, "
     f"{AT_GITHUB}"),
    ({"state": "fetching", "is_saved": False}, "an App may be saved here or not", AT_GITHUB),
    ({"state": "failed", "why": "KeyError", "is_saved": True}, "the App is saved, but then something went wrong: KeyError",
     f"how it stands: `{COMMAND}`")])
def test_an_app_that_may_be_at_github_for_nothing_is_never_kept_quiet(state, says, does):
    with pytest.raises(CommandFailure) as failed:
        _ended(state).end()
    assert says in str(failed.value) and does in failed.value.error.hint


def test_nothing_else_is_at_the_way_back_of_a_window_for_a_key(window, stand_in):  # noqa: F811
    def person(page: Page) -> None:
        page.let_in()
        connection = HTTPConnection(page.address.removeprefix("http://").partition("/")[0], timeout=10)
        connection.request("GET", f"{RETURN_PATH}?code=x&state=y")
        assert connection.getresponse().status == 403
        connection.close()
        page.step("end")

    assert window(person)[0] == 0
