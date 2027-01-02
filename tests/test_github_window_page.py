"""What the page of the window for GitHub says and sends (#3403), with its real program on the small page of
``tests/fixtures/key_page.mjs``.

Most states are those that the real ``GithubWindow`` gives, for the team and the stand-in for GitHub of
``test_github_window.py``. There is no real browser and no real GitHub here. Everything is made up.
"""

from __future__ import annotations

import json

import pytest

from claudlobby.config import ProjectConfig
from claudlobby.plane import key_page
from tests.fixtures.fake_provider import fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import FLEET
from tests.test_connector_keys import crew  # noqa: F401 - a fixture
from tests.test_connector_link import keys  # noqa: F401 - a fixture
from tests.test_github_window import CODE, _means_the_app, github, page  # noqa: F401 - fixtures
from tests.test_key_window_page import HERE, LET_IN, OPENED, PC, _says, run

BACK = "b" * 43
AWAY = {"state": "away", "back": BACK}
COMMAND = f"claudlobby --fleet {FLEET} connector link github --existing"
APP = {"number": "42", "name": "crew-bots", "owner": "acme", "page": "https://github.com/settings/apps/crew-bots",
       "install_page": "https://github.com/apps/crew-bots/installations/new"}
READY = {"state": "ready", "team": FLEET, "accounts": ["acme"], "bots": [], "hides": [], "missing": [], "number": 0,
         "is_saved": False, "asks": [{"name": "Contents", "level": "write", "why": "to push branches"},
                                     {"name": "Checks", "level": "read", "why": "to see whether the checks passed"}]}
GO = {"state": "go", "team": FLEET, "account": "Acme", "number": 0, "is_saved": False,
      "address": "https://github.com/organizations/Acme/settings/apps/new", "form": {"name": "crew-bots-1a2b", "public": False}}
WAITS = {"state": "waits", "team": FLEET, "app": APP, "can_begin_again": True, "wanted_for": None, "suspended": [],
         "of_others": [], "gaps": [], "number": 0, "is_saved": True}
#: What ``open`` says of a team that has an App. GitHub was not asked yet.
HAS_ONE = {"state": "waits", "team": FLEET, "app": None, "number": 0, "is_saved": True}
LINKED = {"state": "linked", "team": FLEET, "account": "acme", "repositories": ["acme/site", "acme/api"], "not_reached": [],
          "lacks": [], "bots": [], "restarts": {"now": [], "left_alone": [], "stopping": [], "not_running": []},
          "restarted": {}, "next": ["writer uses crew-bots."], "app": APP, "gaps": [], "number": 0, "is_saved": True}
UNSAVED = {"state": "unsaved", "team": FLEET, "command": COMMAND, "why": "No space left on device", "hint": None, "number": 0,
           "is_saved": False}
NOT_MADE = {"state": "not_made", "team": FLEET, "account": "acme", "command": COMMAND, "why": "GitHub: HTTP 404", "hint": None,
            "number": 0, "is_saved": False}
GO_ON, HAS_ITS_NAME = {"press": "Go on at GitHub"}, f"{FLEET} has its own name on GitHub"


def there(answers: list, *does: dict, **more) -> dict:
    """The page before GitHub, or for a team that has an App."""
    return run(answers, *does, **{"link": "github", **more})


def back(answers: list, *does: dict, **more) -> dict:
    """The page that GitHub sent the browser back to."""
    return run(answers, *does, **{"link": "github", "account": "Acme", "path": "/key/return",
                                  "search": f"?code={CODE}&state={BACK}", **more})


def _steps(told: dict) -> list[dict]:
    return [one["body"] for one in told["asked"]]


# --- the way there and back -------------------------------------------------------------------


def test_from_the_first_page_to_github_and_back_to_the_last(crew, github, page):  # noqa: F811
    crew.fleet.projects = {"site": ProjectConfig("site", "Site", repos=["Acme/Site", "acme/api", "acme/docs", "else/tool"])}
    _means_the_app(crew, "writer")
    one = page()
    ready, go = one.open(), one.go("acme", workflows=True)
    told = there([ready, go, AWAY], {"tick": "workflows"}, GO_ON)
    [first, _ticked, goes] = told["views"]
    assert first["title"] == f"Give {FLEET} its own name on GitHub" and first["fields"]["account"]["value"] == "acme"
    _says(first, f"On {PC}.", f"{FLEET} works on repositories of acme and else. One App reaches those of one account.",
          "Contents: read and write, to push branches", "Actions: read, to read why one failed",
          "Such a file can read the repository’s secrets.", "writer is to use an App already. It gets this one, and restarts once",
          "Sign in to GitHub in this browser first.", "GitHub gives the App’s key only once", f"so {PC} saves it at once",
          "GitHub gives the App’s key straight to it.")
    assert _steps(told) == [{"step": "open", "again": False}, {"step": "go", "account": "acme", "workflows": True, "kind": None},
                            {"step": "away", "account": "Acme"}]
    # One form, in this tab, with what GitHub asks for and the address to come back to.
    [sent] = told["sent"]
    assert (sent["method"], sent["action"]) == ("post", f"{go['address']}?state={BACK}") and "target" not in sent
    assert sent["fields"].keys() == {"manifest"} and goes["title"] == "To GitHub…"
    assert json.loads(sent["fields"]["manifest"]) == go["form"] | {"redirect_url": f"https://{PC}.example.test/key/return"}

    one = page()
    waits, before = one.made(CODE, "Acme"), len(one.told)
    github.installations = [github.on("acme", statuses="read")]
    told = back([*one.told, one.look(), "never"], {}, {}, {})
    assert before == 3 and [view["title"] for view in told["views"][:1]] == ["Choose its repositories"]
    [choose, done, *_] = told["views"]
    _says(choose, f"For {FLEET}, on {PC}.", f"{waits['app']['name']} is there, and its key is on {PC}.",
          "It can’t reach else/tool, which doesn’t belong to acme.", "This page sees by itself when that is done.")
    assert choose["links"] == [{"words": "Choose at GitHub", "href": waits["app"]["install_page"], "target": "_blank",
                                "rel": "noopener noreferrer", "class": "primary"}]
    assert done["title"] == HAS_ITS_NAME
    _says(done, "crew-bots reaches 2 repositories of acme: acme/site and acme/api.",
          f"acme/docs and else/tool are not among them, and {FLEET} works there.", "It lacks Commit statuses: Read and write",
          "writer was restarted with it.")
    assert [link["href"] for link in done["links"]] == [waits["app"]["install_page"], waits["app"]["page"]]
    # What is for the settings file stands as it is to be written there.
    lines = "".join(done["pre"]).strip("\n").split("\n")
    assert "        slug: crew-bots" in lines and all(line.startswith("  ") for line in lines)
    # The code was sent once and stands nowhere now, and neither does what brought the page back.
    assert _steps(told)[0] == {"step": "made", "code": CODE, "account": "Acme"} and told["address"] == "/key/return"
    assert json.dumps(told["asked"]).count(CODE) == 1 and CODE not in json.dumps(told["views"])


def test_on_the_computers_own_screen_the_code_from_the_terminal_comes_first():
    told = there([OPENED, READY, GO, AWAY], *LET_IN, GO_ON, token="", host=HERE)
    assert [view["title"] for view in told["views"]][:3] == ["Type the code from your terminal"] * 2 + [
        f"Give {FLEET} its own name on GitHub"]
    assert json.loads(told["sent"][0]["fields"]["manifest"])["redirect_url"] == "http://127.0.0.1:51234/key/return"
    # And it isn't asked for again on the way back.
    told = back([WAITS], host=HERE)
    assert told["views"][0]["title"] == "Choose its repositories" and told["views"][0]["fields"] == {}


def test_a_page_that_went_to_github_ends_its_window_without_a_word_of_an_end():
    told = there([READY, GO, AWAY], GO_ON, {"page": "pagehide"})
    assert _steps(told)[-1] == {"step": "end"} and told["asked"][-1]["keepalive"] is True
    assert told["views"][2]["title"] == "To GitHub…"
    # Who goes back to it from GitHub finds it over, whatever the browser kept of it.
    told = there([READY, GO, AWAY], GO_ON, {"page": "pagehide"}, {"page": "pageshow", "persisted": True})
    assert told["views"][3]["title"] == "This window has ended"
    _says(told["views"][3], "To go on, open the window for GitHub in the app again.")


def test_a_browser_that_stays_can_be_sent_again():
    told = there([READY, GO, AWAY], GO_ON, {"press": "If nothing happens, press here"})
    assert len(told["sent"]) == 2 and told["sent"][0] == told["sent"][1]


def test_without_what_brings_it_back_nobody_is_sent_to_github():
    for answer in ("gone", {"status": 400}, {"state": "not_now"}):
        told = there([READY, GO, answer], GO_ON)
        assert told["sent"] == [] and told["views"][1]["title"] == f"Give {FLEET} its own name on GitHub"
        _says(told["views"][1], "is busy just now", "Nothing was changed.")
    told = there([READY, GO, {"status": 403}], GO_ON)
    assert told["sent"] == [] and told["views"][1]["title"] == "This window has ended"


def test_a_team_on_a_computer_with_a_link_hears_what_its_own_name_adds():
    says = f"{PC} has a link to GitHub already, for your projects. With a name of its own, {FLEET} can open pull requests"
    for has in (True, False):
        view = there([{**READY, "has_the_computer_a_link": has}])["views"][0]
        assert (says in " ".join(view["text"])) is has


def test_who_owns_an_account_is_asked_when_github_does_not_say():
    which = {"state": "which", "team": FLEET, "account": "bo", "number": 0, "is_saved": False}
    told = there([READY, which, GO, AWAY], {"type": {"account": " bo "}}, GO_ON, {"press": "An organization"})
    assert told["views"][2]["title"] == "Is bo a person or an organization?"
    assert _steps(told)[1:3] == [{"step": "go", "account": "bo", "workflows": False, "kind": None},
                                 {"step": "go", "account": "bo", "workflows": False, "kind": "organization"}]


def test_a_name_that_github_does_not_know_stays_to_be_put_right():
    said = {**READY, "why": "GitHub knows no account called acmee", "hint": None}
    told = there([READY, said], {"type": {"account": "acmee"}}, {"tick": "workflows"}, GO_ON)
    assert told["views"][3]["fields"]["account"]["value"] == "acmee"
    _says(told["views"][3], "GitHub knows no account called acmee.")


# --- a return that brings nothing, or comes twice ---------------------------------------------------


@pytest.mark.parametrize("host", [f"{PC}.example.test", HERE])
def test_a_return_that_is_loaded_again_asks_for_nothing_and_has_nobody_delete_the_saved_app(host):
    """The address has no code any more, and the door gives such a page no window."""
    for search in ("", f"?code={CODE}&state={BACK}"):
        told = back([], link="", account="", token="", search=search, host=host)
        [view] = told["views"]
        assert told["asked"] == [] and told["address"] == "/key/return" and view["title"] == "This page opens once"
        _says(view, "Don’t delete an App at GitHub yet. If one is saved here, the window shows it when you open it again.", MAY_BE,
              "To go on, run the command again." if host == HERE else "To go on, open the window for GitHub in the app again.")
        assert view["fields"] == {} and CODE not in json.dumps(view)


def test_an_app_that_is_saved_is_shown_before_anybody_is_to_delete_one():
    """As after a code that was used before: the App of this team can be the very one that the person sees at GitHub."""
    told = back([{**NOT_MADE, "is_saved": True}, HAS_ONE, WAITS, "never"], {"press": "See the one that is saved"}, {})
    view = told["views"][0]
    assert view["title"] == "No key came for that App"
    _says(view, "GitHub: HTTP 404.", f"{PC} has an App for this team, and that one stays as it is. Look at it first")
    assert "Start again" not in json.dumps(view["buttons"])
    assert [one["step"] for one in _steps(told)] == ["made", "open", "look", "look"]
    assert told["views"][2]["title"] == "Choose its repositories"


def test_an_app_without_its_key_is_named_with_both_ways_out():
    told = back([NOT_MADE, READY], {"press": "Start again"})
    _says(told["views"][0], "GitHub may have made the App, and without its key it is of no use.", "Delete it, and start again.")
    assert told["views"][0]["code"] == [COMMAND] and told["views"][1]["fields"]["account"]["value"] == "Acme"


# --- when the computer can't just now ------------------------------------------------------------


@pytest.mark.parametrize("answer", [{"state": "not_now", "before": {}}, {"state": "busy"}, {"status": 400}])
def test_the_code_is_kept_until_the_computer_takes_it(answer):
    """The App is at GitHub already, so the page waits by itself, as long as it takes. Only GitHub's no ends that."""
    told = back([answer, answer, answer, WAITS, "never"], {}, {}, {})
    for view in told["views"][:3]:
        assert view["title"] == "GitHub made the App" and view["waits"] == [5000] and view["buttons"] == []
        _says(view, f"{PC} is busy just now, maybe with an update.", "It fetches the App’s key as soon as it can.",
              "Leave this page open.")
    assert _steps(told)[:4] == [{"step": "made", "code": CODE, "account": "Acme"}] * 4
    assert told["views"][3]["title"] == "Choose its repositories"
    told = back([answer, NOT_MADE], {}, {})
    assert told["views"][1]["title"] == "No key came for the App" and len(told["asked"]) == 2


def test_a_code_that_never_arrived_is_sent_again_and_one_that_did_is_not():
    # The computer has no process for this window, so it took nothing.
    told = back(["gone", {"status": 400}, WAITS, "never"], {}, {})
    assert [one["step"] for one in _steps(told)][:3] == ["made", "state", "made"]
    told = back(["gone", {"state": "fetching", "is_saved": False}, WAITS, "never"], {}, {})
    assert [one["step"] for one in _steps(told)][:4] == ["made", "state", "state", "look"]


def test_a_key_that_is_not_saved_can_be_saved_again():
    held = {"state": "not_now", "before": UNSAVED}
    told = back([UNSAVED, held, WAITS, "never"], {"press": "Save it again"}, {"press": "Save it again"})
    first, second, third = told["views"]
    assert first["title"] == second["title"] == "The key isn’t saved yet" and third["title"] == "Choose its repositories"
    _says(first, "No space left on device.", f"{PC} still has it, for 15 minutes or until this window closes.")
    _says(second, "is busy just now")
    assert first["code"] == [COMMAND] and [one["step"] for one in _steps(told)][:3] == ["made", "keep", "keep"]


# --- until the repositories are chosen ---------------------------------------------------------------


def test_it_looks_every_few_seconds_and_changes_nothing_on_the_page_for_that():
    told = there([HAS_ONE, WAITS, {**WAITS}, {**WAITS}, LINKED, "never"], {}, {}, {}, {}, {})
    titles = [view["title"] for view in told["views"]]
    assert titles == ["One moment…", *["Choose its repositories"] * 3, *[HAS_ITS_NAME] * 2]
    assert [view["waits"] for view in told["views"]] == [[0], [5000], [5000], [5000], [], []]
    assert [one["step"] for one in _steps(told)] == ["open", "look", "look", "look", "look"]


def test_nobody_is_asked_while_the_page_is_not_seen():
    told = there([HAS_ONE, WAITS, LINKED], {}, {"is_seen": False, "at_once": True}, {}, {}, {"is_seen": True})
    assert [one["step"] for one in _steps(told)] == ["open", "look", "look"]
    assert [view["title"] for view in told["views"]][-2:] == ["Choose its repositories", HAS_ITS_NAME]


def test_an_update_during_a_look_is_said_and_it_looks_on():
    told = there([HAS_ONE, WAITS, {"state": "not_now", "before": WAITS}, {"state": "busy"}, WAITS, "never"], {}, {}, {}, {})
    for view in told["views"][2:4]:
        assert view["title"] == "Choose its repositories" and view["waits"] == [5000]
        _says(view, "is busy just now")
    assert "busy" not in json.dumps(told["views"][4]["text"])


@pytest.mark.parametrize("when", ["between two looks", "during one"])
def test_another_app_can_be_made_in_place_of_a_wrong_one(when):
    """The computer takes one step at a time, so a press during a look must not be lost."""
    wrong = {**WAITS, "wanted_for": "Other", "of_others": ["Other/x"]}
    ready = {**READY, "is_saved": True}
    if when == "between two looks":
        told = there([HAS_ONE, wrong, ready], {}, {"press": "Start again", "at_once": True}, {})
        steps = ["open", "look", "open"]
    else:  # the press comes after the page began to look again
        told = there([HAS_ONE, wrong, wrong, ready], {}, {"press": "Start again"}, {})
        steps = ["open", "look", "look", "open"]
    assert [one["step"] for one in _steps(told)] == steps and _steps(told)[-1] == {"step": "open", "again": True}
    _says(told["views"][1], "crew-bots belongs to acme, not to Other.", "So it can’t reach repositories of Other.")
    last = told["views"][-1]
    assert last["title"] == f"Give {FLEET} its own name on GitHub"
    _says(last, "crew-bots stays saved until the new one is there. Then delete it: its page at GitHub.")
    assert last["links"][0]["href"] == APP["page"]


def test_a_press_for_another_app_waits_for_what_this_computer_knows_of_the_one_there_is():
    """A new process on the computer doesn't know it before it has looked, and the App can be on an account by then."""
    wrong = {**WAITS, "wanted_for": "Other"}
    told = there([HAS_ONE, wrong, {"state": "forgotten", "before": wrong}, HAS_ONE, wrong, {**READY, "is_saved": True}], {},
                 {"press": "Start again"}, {}, {}, {})
    assert [one.get("again", one["step"]) for one in _steps(told)] == [False, "look", "look", False, "look", True]
    assert told["views"][-1]["title"] == f"Give {FLEET} its own name on GitHub"
    chosen = {**WAITS, "can_begin_again": False}
    told = there([HAS_ONE, wrong, chosen, WAITS, "never"], {}, {"press": "Start again"}, {})  # which that ends
    assert [one["step"] for one in _steps(told)] == ["open", "look", "look", "look", "look"]
    assert told["views"][2]["title"] == "Choose its repositories" and told["views"][2]["waits"] == [5000]
    told = there([HAS_ONE, wrong, "never"], {}, {"press": "Start again"}, {})
    assert [one["step"] for one in _steps(told)] == ["open", "look", "look"]  # nothing else while that look lasts


@pytest.mark.parametrize("change, title, says", [
    ({"suspended": ["acme"]}, "crew-bots is suspended", "GitHub stopped it for acme."),
    ({"app": None, "why": "GitHub: HTTP 500", "hint": "Set the clock"}, "The App is saved",
     "GitHub didn’t say how it stands: GitHub: HTTP 500."),
    ({"gaps": ["That it was saved is not in the record."]}, "Choose its repositories", "That it was saved is not in the record."),
    ({"can_begin_again": False}, "Choose its repositories", "an owner has to approve it")])
def test_what_else_an_app_can_wait_for(change, title, says):
    told = there([HAS_ONE, {**WAITS, **change}, "never"], {})
    view = told["views"][1]
    assert view["title"] == title and view["waits"] == [5000]
    _says(view, says)
    assert ("Make another App instead" in [name for name, _ in view["buttons"]]) == (
        "app" not in change and "can_begin_again" not in change)


def test_a_process_that_slept_is_followed_by_another_one():
    asleep = {"state": "forgotten", "before": WAITS}
    told = there([HAS_ONE, WAITS, asleep, HAS_ONE, WAITS, "never"], {}, {}, {}, {})
    assert [one["step"] for one in _steps(told)][:5] == ["open", "look", "look", "open", "look"]
    assert told["views"][4]["title"] == "Choose its repositories"
    # But a key that waited to be saved is gone with it, and that is said.
    told = back([UNSAVED, {"state": "forgotten", "before": UNSAVED}], {"press": "Save it again"})
    assert told["views"][1]["title"] == "It waited for 15 minutes"
    _says(told["views"][1], "The key of the new App was not saved, and it is gone with this window.")


def test_a_process_that_was_killed_is_told_and_a_press_begins_another_one():
    lost = {"state": "lost", "may_be_saved": False}
    told = there([HAS_ONE, WAITS, {**lost, "before": WAITS}, HAS_ONE, WAITS, "never"], {}, {}, {"press": "Try again"}, {})
    assert [one["step"] for one in _steps(told)][:5] == ["open", "look", "look", "open", "look"]
    assert told["views"][2]["title"] == "It stopped before the end" and told["views"][2]["waits"] == []
    _says(told["views"][2], "The App is saved.")
    assert told["views"][4]["title"] == "Choose its repositories"
    told = back([UNSAVED, {**lost, "before": UNSAVED}], {"press": "Save it again"})
    _says(told["views"][1], "The key of the new App was not saved, and it is gone with this window.")


# --- the end, and what there may be at GitHub ---------------------------------------------------------


NOTHING, SAVED = "Nothing was changed.", "The App is saved."
MAY_BE = "Once the window has shown whether one is saved, you can delete any other one that was made at GitHub just now"
GONE = "GitHub gives it to nobody again."


@pytest.mark.parametrize("told, says", [
    ([READY], NOTHING), ([HAS_ONE, WAITS, "never"], SAVED), ([LINKED], SAVED)])
def test_leaving_says_what_became_of_the_app(told, says):
    view = there(told, {}, {"page": "pagehide"})["views"][2]
    assert view["title"] == "This window is closed"
    _says(view, says)


@pytest.mark.parametrize("told, says", [
    (["never"], MAY_BE), ([{"state": "fetching", "is_saved": False}, "never"], MAY_BE), (["gone", "never"], MAY_BE),
    ([{"state": "fetching", "is_saved": True}, "never"], MAY_BE), ([{"state": "saving", "is_saved": False}, "never"], MAY_BE),
    ([{"state": "busy"}, "never"], MAY_BE), ([NOT_MADE], MAY_BE), ([{**NOT_MADE, "is_saved": True}], MAY_BE), ([UNSAVED], GONE),
    ([WAITS, "never"], SAVED), ([{"state": "lost", "may_be_saved": True}], MAY_BE),
    ([{"state": "saving", "is_saved": True}, "never"], SAVED),
    ([{"state": "restarting", "bot": "x", "is_saved": True}, "never"], SAVED),
    ([{"state": "failed", "why": "KeyError", "is_saved": False}], MAY_BE),
    ([{"state": "failed", "why": "KeyError", "is_saved": True}], SAVED),
    ([{"state": "closed", "why": "x", "hint": COMMAND, "team": FLEET, "is_saved": True}], SAVED)])
def test_leaving_after_github_says_what_there_may_be_there(told, says):
    view = back(told, {"page": "pagehide"})["views"][1]
    assert view["title"] == "This window is closed"
    _says(view, says)


def test_when_the_window_has_ended_the_page_says_what_there_may_be_at_github():
    view = back([{"status": 403}])["views"][0]
    assert view["title"] == "This window has ended" and view["buttons"] == []
    _says(view, MAY_BE, "To go on, open the window for GitHub in the app again.")


def test_what_the_window_cannot_do_is_for_the_command():
    told = there([{"state": "closed", "why": "only a part of a GitHub App is saved", "hint": COMMAND, "team": FLEET,
                   "is_saved": False}])
    assert told["views"][0]["title"] == "This window can’t go on" and told["views"][0]["code"] == [COMMAND]
    assert told["views"][0]["buttons"] == [["Close this window", True]]


def test_every_restart_is_told_as_it_went():
    state = {**LINKED, "restarted": {"writer": None, "tester": "it did not come back"}, "gaps": ["One gap."],
             "repositories": [f"acme/r{at}" for at in range(12)],
             "restarts": {"now": ["a"], "left_alone": ["b"], "stopping": ["c"], "not_running": []}}
    view = there([state])["views"][0]
    _says(view, "crew-bots reaches 12 repositories of acme: acme/r0", "acme/r9 and 2 more.", "writer was restarted with it.",
          "tester was not restarted: It did not come back.", "a and b get it at the next restart.",
          "c gets it at the next start.", "One gap.", "writer uses crew-bots.")


def test_a_link_never_leads_anywhere_but_to_github():
    odd = {**APP, "install_page": "javascript:alert(1)", "page": "https://github.com.example.test/x"}
    view = there([{**LINKED, "app": odd, "not_reached": ["acme/x"], "lacks": ["Issues: Read and write, to file"]}])["views"][0]
    assert view["links"] == [] and view["code"] == [odd["install_page"], odd["page"]]


def test_the_page_for_keys_is_told_of_no_link():
    page_ = key_page.page("t").body.decode()
    assert 'data-link=""' in page_ and 'data-account=""' in page_
