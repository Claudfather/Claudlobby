"""What the key window's page says and sends (#3404), with its real program on the small page of ``tests/fixtures/key_page.mjs``.

Most states are those that the real ``KeyWindow`` gives, for the team of ``tests/fixtures/key_crew.py``. How it looks, and what
a browser keeps of a field, is not to be learned here. Every key is made up.
"""

from __future__ import annotations

from pathlib import Path
import json
import re
import subprocess

import pytest

from claudlobby import github_computer_window, github_window, key_window, pasted_keys
from claudlobby.plane import key_page, key_process, owner_key_window
from tests.fixtures.fake_provider import fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import FLEET, KEY, NEW_KEY
from tests.test_connector_key_addresses import HA, NEW, URL, home  # noqa: F401 - a fixture
from tests.test_connector_keys import crew  # noqa: F401 - a fixture
from tests.test_connector_keys_set import NEW_TOKEN, PH_KEY, POSTHOG, pair, posthog  # noqa: F401 - fixtures
from tests.test_key_window import WRONG, Page, _host, page  # noqa: F401 - a fixture

FOLDER = Path(key_page.__file__).with_name("key_window")
PROGRAM = (FOLDER / "window.js").read_text()
TOKEN_OF_IT = "t" * 43
PC = "studio-pc"
#: What the page is told when something is under way, and where it stops asking.
READY = {"state": "ready", "team": FLEET, "bot": None, "key": KEY, "number": 0, "is_saved": False, "keys": [
    {"name": KEY, "kind": "key", "is_open": False, "services": [{"title": "Linear", "about": ""}], "from_the_team": False,
     "bots": ["tester", "writer"], "keep_their_own": [], "without_one": [], "hides": [], "replaces": True,
     "goes_to": ["api.linear.app"], "has_one": True, "now": ""}]}
CHECKED = {"state": "checked", "left": [], "saved_already": False, "number": 1, "is_saved": False,
           "restarts": {"now": ["tester", "writer"], "left_alone": [], "stopping": [], "not_running": []},
           "keys": [{**READY["keys"][0], "shown": "ending in 7q9z", "saved_already": False, "is_found": False, "untested": None,
                     "answers": [{"key": KEY, "service": "Linear", "result": "works", "detail": "HTTP 200", "bots": ["tester"]}]}]}
FIELD = f"the-{KEY}"


def shown(answers: list, *does: dict, **more) -> tuple[list[dict], list[dict]]:
    """What stood on the page at first and after each thing that the person did, and what it asked."""
    told = run(answers, *does, **more)
    return told["views"], told["asked"]


def run(answers: list, *does: dict, token: str = TOKEN_OF_IT, host: str = f"{PC}.example.test", **more) -> dict:
    """All that ``key_page.mjs`` gives back. ``more`` is what it takes for a page for GitHub."""
    done = subprocess.run(["node", str(Path(__file__).with_name("fixtures") / "key_page.mjs")], input=json.dumps(
        {"source": PROGRAM, "token": token, "host": host, "answers": answers, "does": does, **more}), capture_output=True,
        text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    told = json.loads(done.stdout)
    for view in told["views"]:  # a value that is not there must not become a word
        assert not re.search(r"undefined|\bnull\b|NaN|\[object", "\n".join(view["text"])), view["text"]
    # The door refuses cookies, and those of any other web app on the computer would come along.
    assert {one.get("credentials") for one in told["asked"]} <= {"omit"}
    return told


def _says(view: dict, *words: str) -> None:
    text = " ".join(view["text"])
    assert [one for one in words if one not in text] == [], text


def _type(value: str, name: str = KEY) -> dict:
    return {"type": {f"the-{name}": value}}


# --- one key ------------------------------------------------------------------------


def test_one_key_from_the_field_to_the_bots(crew, page, fake):  # noqa: F811
    window = page(key=KEY)
    window.save(window.enter({KEY: NEW_KEY}, shown=[_host(fake)])["number"])
    told = [page(key=KEY).open(), *window.told]
    [asks, checks, checked, saves, *_, saved], asked = shown(
        told, _type(NEW_KEY), {"press": "Check the key"}, {"press": "Save"}, {})
    assert (asks["title"], asks["buttons"]) == ("A new key for Linear", [["Check the key", False], ["Not now", True]])
    _says(asks, f"For {FLEET}, on {PC}. tester and writer use it.", f"{PC} sends it only to {_host(fake)}, to check it.",
          f"This window comes from {PC} itself.")
    assert asks["fields"][FIELD]["type"] == "password" and checks["buttons"][0] == ["Check the key", True]
    assert checked["title"] == "Linear accepts this key" and checked["buttons"] == [["Save", True], ["Not now", True]]
    _says(checked, "Nothing is saved yet.", "ending in 7q9z", "Saving restarts tester and writer.",
          f"Kept in a file on {PC} that only the bots’ account can open.")
    assert saves["title"] == "Saved" and saved["buttons"] == [["Close this window", True]]
    _says(saved, "A key is never shown again", "tester has it.", "writer has it.",
          "Keep the old key for now, the one ending in 0001")
    # Each step once, with what it needs, and then the state until there is one.
    assert [one["body"]["step"] for one in asked] == ["open", "enter", "state", "save", "state", "state", "state"]
    assert asked[1]["body"] == {"step": "enter", "values": {KEY: NEW_KEY}, "shown": [_host(fake)]}
    assert (asked[2]["body"], asked[3]["body"]) == ({"step": "state", "seen": 2}, {"step": "save", "number": 1})
    assert {(one["path"], one["method"], one["cache"], json.dumps(one["headers"])) for one in asked} == {(
        "/key/window", "POST", "no-store", json.dumps({"Content-Type": "application/json", "X-Key-Window": TOKEN_OF_IT}))}


def test_a_typed_key_is_sent_once_and_stands_nowhere_after_that():
    views, asked = shown([READY, "never"], _type(NEW_KEY), {"key": "Enter", "in": FIELD})
    assert asked[1]["body"]["values"] == {KEY: NEW_KEY} and len(asked) == 2
    assert not views[0]["isMarked"]  # nor does the window's token, from the start
    assert NEW_KEY in json.dumps(views[1]) and NEW_KEY not in json.dumps(views[2])
    # The next form, too, begins with an empty field.
    refused = {"state": "refused", "left": [{"name": KEY, "why": "its service refuses it", "detail": "HTTP 401"}]}
    views, _ = shown([READY, refused], _type(WRONG), {"press": "Check the key"})
    assert views[2]["fields"][FIELD]["value"] == "" and WRONG not in json.dumps(views[2])
    _says(views[2], "Linear refuses that key.", "HTTP 401", "Nothing was saved. Enter it again, or get a new one.")


def test_a_key_of_several_lines_is_not_put_in_without_a_word():
    views, asked = shown([READY], {"paste": "one\ntwo", "in": FIELD}, {"paste": f"{NEW_KEY}\n", "in": FIELD}, _type(NEW_KEY))
    assert [view.get("isStopped") for view in views] == [None, True, False, False] and len(asked) == 1
    _says(views[1], "That has more than one line.", "A key that is a file can’t go in here.")
    assert "more than one line" not in " ".join([*views[0]["text"], *views[3]["text"]])


def test_only_a_field_that_the_person_changed_is_sent(crew, page, home, fake):  # noqa: F811
    ready = page(key=HA).open()
    views, asked = shown([ready, "never"], _type(NEW, HA), {"press": "Check the key"})
    fields = {name: (one["type"], one["value"]) for name, one in views[0]["fields"].items()}
    assert fields == {f"the-{HA}": ("password", ""), f"the-{URL}": ("text", f"{fake.base}/old")}
    assert asked[1]["body"]["values"] == {HA: NEW}


@pytest.mark.parametrize("fields", ["one key", "several"])
def test_a_browser_is_asked_to_keep_and_send_nothing_of_what_is_typed(fields):
    ready = READY if fields == "one key" else {**READY, "key": None}
    [view], _ = shown([ready])
    [field] = view["fields"].values()
    wanted = {"autocomplete": "off", "spellcheck": "false", "autocorrect": "off", "autocapitalize": "off",
              "writingsuggestions": "false"}
    assert {name: field.get(name) for name in wanted} == wanted


def test_what_a_connector_says_of_its_key_is_there_to_read_with_no_address_to_press():
    about = "A personal key. Settings > API <b>keys</b>, or https://linear.app"
    [view], _ = shown([{**READY, "keys": [{**READY["keys"][0], "services": [{"title": "Linear", "about": about}]}]}])
    assert view["text"][view["text"].index("What is this, and where do I get one?") + 1] == about
    assert view["links"] == [] and PROGRAM.count("href") == 1  # for the pages of GitHub that its own window names


def test_who_does_not_get_it_and_whose_words_describe_it_is_said_before_the_field():
    key = {**READY["keys"][0], "name": "OURS", "services": [], "from_the_team": True, "bots": ["writer"], "hides": ["the team"],
           "keep_their_own": ["tester"], "without_one": ["lead"], "has_one": False, "goes_to": []}
    [view], _ = shown([{**READY, "bot": "writer", "key": "OURS", "keys": [key]}])
    assert view["title"] == "A key for OURS"
    _says(view, f"For writer alone, in {FLEET}, on {PC}.", "A file of your team’s own describes this one, not Claudlobby.",
          "There is one for the team too. writer gets this one instead.", "tester has one of its own and keeps it.",
          "lead has an empty line for it, and so gets none.", f"Nothing here can check it, so {PC} sends it nowhere.")


# --- several, that a person pastes ------------------------------------------------------


def test_a_list_from_the_box_to_the_save(crew, page, pair, fake):  # noqa: F811
    text = (f"# mine\n{KEY}: {NEW_KEY}\nTOKEN: {NEW_TOKEN} # old\nNOBODYS: abc-made-up\nPROJECT: 2\n"
            f"A_NAME: one\nA_NAME: two\nother:\n  {KEY}: x\n")
    window = page()
    ready = window.open()
    found = window.paste(text)
    checked = window.check(found["number"])
    views, asked = shown([ready, found, checked], {"type": {"text": text}}, {"press": "Go on"}, {"press": "Check"})
    assert views[0]["title"] == "Paste several keys" and views[0]["buttons"][0] == ["Go on", False]
    # The names that the bots need stand in the box, so that a person can also just fill them in.
    assert views[0]["fields"]["text"]["value"] == f"# {FLEET}\n" + "".join(f"{one['name']}:\n" for one in ready["keys"])
    _says(views[0], f"For {FLEET}, on {PC}.", "Anyone who sees this screen can read what you paste.")
    assert asked[1]["body"] == {"step": "paste", "text": text} and asked[2]["body"] == {"step": "check", "number": 1}

    after = views[2]
    assert after["title"] == "3 keys and values found"
    assert [name for name, _ in after["buttons"]] == ["Check", "Paste again", "Not now"]
    _says(after, "asks each service whether its key works", f"Goes to {_host(fake)}.", "Everything after # was left out.")
    left = after["text"][after["text"].index("Left out") + 1:]
    assert left[:3] == ["Line 4: No bot here uses a key by that name.", "Lines 6 and 7: Different values for one name.",
                        "Lines 8 and 9: Under a heading, which can mean one bot alone."]
    assert views[3]["title"] == "All 3 work" and views[3]["buttons"][0] == ["Save these 3", True]


def test_one_that_its_service_refuses_is_left_out_by_name(crew, page, pair, fake):  # noqa: F811
    window = page()
    ready, found = window.open(), window.paste(f"{KEY}={WRONG}\nTOKEN={NEW_TOKEN}\nPROJECT=2\n")
    views, _ = shown([ready, found, window.check(found["number"])], {"type": {"text": "x"}}, {"press": "Go on"}, {"press": "Check"})
    _says(views[3], f"{KEY} (line 1): Its service refuses it.", "Example accepts it.")
    assert views[3]["title"] == "Both work" and views[3]["buttons"][0] == ["Save these 2", True]


# --- addresses --------------------------------------------------------------------------


def test_a_new_address_is_named_once_more_right_above_save(crew, page, home, fake):  # noqa: F811
    window, address = page(key=HA), f"{fake.base}/new"
    ready = window.open()
    checked = window.enter({HA: NEW, URL: address}, shown=[_host(fake)])
    views, _ = shown([ready, checked], _type(NEW, HA), {"press": "Check the key"})
    assert views[2]["title"] == "Both work"
    at = views[2]["text"].index("Save these 2")
    assert views[2]["text"][at - 2:at] == [f"A new address: {address}",
                                           "tester and writer send the key there from now on. Go on only if you know it."]


def test_a_new_address_alone_gets_the_command_that_can_do_it(crew, page, home, fake):  # noqa: F811
    window = page(key=URL)
    ready, refused = window.open(), window.enter({URL: f"{fake.base}/new"}, shown=[_host(fake)])
    views, _ = shown([ready, refused], _type("x", URL), {"press": "Check the address"})
    _says(views[2], "this window takes one only together with every key that goes there",
          f"tester and writer would send the saved {HA} there. The command does that, and asks you first:")
    assert f"claudlobby --fleet {FLEET} connector keys set {URL}" in views[2]["code"]


def test_what_a_key_was_found_to_reach_is_chosen_and_is_no_address_that_somebody_typed(crew, page, posthog, fake):  # noqa: F811
    posthog((7, "Example"), (8, "Other"))
    window = page(key=POSTHOG)
    ready, choose = window.open(), window.enter({POSTHOG: PH_KEY}, shown=[_host(fake)])
    checked = window.choose(choose["number"], 1)
    views, asked = shown([ready, choose, checked], _type(PH_KEY, POSTHOG), {"press": "Check the key"},
                         {"press": choose["options"][1]})
    assert views[2]["title"] == "Which one should your bots use?"
    assert [name for name, _ in views[2]["buttons"]] == [*choose["options"], "None of these", "Not now"]
    assert asked[2]["body"] == {"step": "choose", "number": choose["number"], "option": 1}
    assert views[3]["title"] == "All 3 work" and "A new address" not in " ".join(views[3]["text"])


# --- what a service said, and how the bots stand --------------------------------------------


@pytest.mark.parametrize("result, says, title", [
    ("works", "Linear accepts it.", "Linear accepts this key"),
    ("lacks_permission", "Linear accepts it, but it can’t do all that the bots need.", "Look at this before you save"),
    ("no_answer", "Linear didn’t answer, so it isn’t known whether it works.", "Look at this before you save"),
    ("missing", "Linear wasn’t asked.", "Look at this before you save"),
    ("one that is new", "Linear didn’t say whether it works.", "Look at this before you save")])
def test_an_answer_is_never_said_better_than_it_was(result, says, title):
    key = CHECKED["keys"][0]
    answer = {**key["answers"][0], "result": result, "detail": "HTTP 500 <b>"}
    views, _ = shown([READY, {**CHECKED, "keys": [{**key, "answers": [answer]}]}], _type(NEW_KEY), {"press": "Check the key"})
    assert views[2]["title"] == title
    _says(views[2], says)
    assert ("HTTP 500 <b>" in views[2]["text"]) == (result != "works")


def test_nothing_that_can_check_a_key_is_said_too():
    key = {**CHECKED["keys"][0], "answers": [], "untested": "an update is under way"}
    views, _ = shown([READY, {**CHECKED, "keys": [key]}], _type(NEW_KEY), {"press": "Check the key"})
    assert views[2]["title"] == "Nothing here can check this key"
    _says(views[2], "Not checked: An update is under way.")


@pytest.mark.parametrize("standing, says", [
    ({"runs_with": "new"}, "b has it."),
    ({"runs_with": "old"}, "b still runs with the old one, and gets this one at its next restart."),
    ({"runs_with": "none"}, "b runs without one, and gets it at its next restart."),
    ({"runs_with": "another"}, "b runs with a different one, and gets this one at its next restart."),
    ({"runs_with": "not_running"}, "b isn’t running, and gets it when it starts."),
    ({"runs_with": "not_known"}, "b couldn’t be looked at, so what it runs with isn’t known."),
    ({"runs_with": "old", "stopping": True}, "b is being stopped, and gets it at its next start."),
    ({"runs_with": "old", "restarted": True}, "b was restarted and still runs without it"),
    ({"runs_with": "old", "restarted": True, "problem": "no answer"},
     "b still runs with the old one, and gets this one at its next restart. Its restart said: No answer."),
    ({"runs_with": "own", "reads": "own_value"}, "b keeps the one of its own."),
    ({"runs_with": "none", "reads": "no_key"}, "b gets none: its own line for it is empty.")])
def test_how_each_bot_stands(standing, says):
    bot = {"bot": "b", "reads": "fleet", "stopping": False, "restarted": False, "problem": None, **standing}
    key = {**CHECKED["keys"][0], "standing": [bot], "old": ["ending in 0001"], "keep_the_old_one": [],
           "not_looked_in": ["x"], "gaps": []}
    views, _ = shown([READY, CHECKED, {**CHECKED, "state": "saved", "keys": [key]}], _type(NEW_KEY),
                     {"press": "Check the key"}, {"press": "Save"})
    _says(views[3], says, "No bot here has the old key any more, the one ending in 0001.", f"{PC} couldn’t look at: x.")


def test_every_way_a_bot_can_stand_and_every_state_has_its_words():
    """The page falls back on one general line, so a new one would not be seen to lack its own."""
    source = {module: Path(module.__file__).read_text() for module in (
        key_window, github_window, github_computer_window, key_process, key_page, owner_key_window)}
    shared = [key_process, key_page, owner_key_window]
    for windows, name in ([key_window], "VIEWS"), ([github_window, github_computer_window], "OF_GITHUB"):
        code = "".join(source[one] for one in (*windows, *shared))
        told = {"restarting", *re.findall(r'(?:"state": |\bstate = |_tell\()"(\w+)"', code)}
        views = PROGRAM.partition(f"const {name} = {{")[2].partition("\n};")[0]
        has = {*re.findall(r"^  (\w+): ", views, re.M), *", ".join(re.findall(r"^  ([\w, ]+),$", views, re.M)).split(", ")}
        states = {*told, "closed"} | ({"refused"} if name == "VIEWS" else set())
        # The page is no view of its own for a refusal, and asks for `away` on its way. The other two only it knows of.
        assert states - {"denied", "away"} == has - {"offline", "unopened"}, name
    standing = Path(key_window.__file__).with_name("connector_changes.py").read_text()
    said = {*re.findall(r"^  (\w+): \[", PROGRAM.partition("const STANDS = {")[2].partition("};")[0], re.M)}
    assert {name for name in said if f'"{name}"' not in standing} == set()
    assert f'"{pasted_keys.TWICE}"' in PROGRAM and '"its service refuses it"' in source[key_window]


# --- when something is in the way -------------------------------------------------------------


@pytest.mark.parametrize("state, title, says", [
    ({"state": "busy"}, "A new key for Linear", "Other key windows are in use."),
    ({"state": "too_long", "most": 1}, "A new key for Linear", "That is too long."),
    ({"state": "not_now", "before": READY}, "A new key for Linear", "can’t do that right now"),
    ({"state": "refused", "left": []}, "A new key for Linear", "There is no key in that."),
    ({"state": "refused", "why": "no team by that name", "hint": "claudlobby fleet list"}, "A new key for Linear",
     "No team by that name."),
    ({"state": "forgotten"}, "What you typed is forgotten", "nothing was saved"),
    ({"state": "lost", "may_be_saved": False}, "It stopped before the end", "Nothing was saved."),
    ({"state": "failed", "why": "KeyError", "is_saved": False, "hint": "x"}, "Something went wrong", "Nothing was saved."),
    ({"status": 400}, f"{PC} didn’t get that", "Nothing was changed."),
    ({"status": 403}, "This window has ended", "No key was changed.")])
def test_what_was_typed_is_asked_for_again_when_it_did_not_get_through(state, title, says):
    views, _ = shown([READY, state], _type(NEW_KEY), {"press": "Check the key"})
    assert views[2]["title"] == title and not any(field["value"] for field in views[2]["fields"].values())
    _says(views[2], says)
    if not views[2]["fields"]:  # so it is a view of its own, from where the window begins again unless it has ended
        assert [button for button, _ in views[2]["buttons"]] == ([] if state.get("status") == 403 else ["Try again", "Not now"])


def test_a_check_that_an_update_holds_up_stays_to_be_pressed_again():
    views, asked = shown([READY, CHECKED, {"state": "not_now", "before": CHECKED}, "never"], _type(NEW_KEY),
                         {"press": "Check the key"}, {"press": "Save"}, {"press": "Save"})
    assert views[3]["title"] == "Linear accepts this key" and asked[3]["body"] == {"step": "save", "number": 1}
    _says(views[3], "It may be updating itself. Try again in a minute. Nothing was saved.")


@pytest.mark.parametrize("state", [{"state": "lost", "may_be_saved": True}, {"status": 403}, "gone"])
def test_a_save_that_nobody_heard_the_end_of_may_have_been_saved(state):
    views, _ = shown([READY, CHECKED, state], _type(NEW_KEY), {"press": "Check the key"}, {"press": "Save"})
    _says(views[3], "It may have been saved. Look at the list of keys and at your bots.")
    assert "Nothing was saved" not in " ".join(views[3]["text"])


def test_a_problem_after_the_save_does_not_unsay_it():
    failed = {"state": "failed", "why": "KeyError", "hint": "claudlobby x", "number": 1, "is_saved": True}
    views, _ = shown([READY, CHECKED, failed], _type(NEW_KEY), {"press": "Check the key"}, {"press": "Save"},
                     {"press": "Close this window"})
    assert views[3]["title"] == "Saved, but something went wrong after that"
    _says(views[4], "What you entered is saved.")


def test_without_an_answer_it_asks_for_the_state_and_never_sends_a_step_twice():
    views, asked = shown([READY, "gone", "gone", CHECKED], _type(NEW_KEY), {"press": "Check the key"}, {}, {})
    assert views[2]["title"] == f"No answer from {PC}" and views[2]["waits"] == [2000]
    _says(views[2], "This window goes on asking.")
    assert [one["body"] for one in asked[2:]] == [{"step": "state", "seen": -1}] * 2
    assert views[4]["title"] == "Linear accepts this key"


def test_one_who_went_back_to_enter_it_again_is_asked_for_it_again():
    found = {**CHECKED, "state": "found"}
    views, _ = shown([READY, found, {"state": "not_now", "before": found}], _type(NEW_KEY), {"press": "Check the key"},
                     {"press": "Enter it again"}, _type(NEW_KEY), {"press": "Check the key"})
    assert views[2]["title"] == "Look where it goes" and views[3]["title"] == views[5]["title"] == "A new key for Linear"
    _says(views[5], "Nothing was saved, and what you typed is gone.")


# --- on the computer's own screen ---------------------------------------------------------------


HERE = "127.0.0.1"
CODE = "abcde fghjk"
OPENED = {"state": "open", "token": TOKEN_OF_IT}
LET_IN = ({"type": {"code": CODE}}, {"press": "Go on"})


def test_the_code_is_asked_for_first_and_gives_the_page_its_token():
    [asks, typed, ready], asked = shown([OPENED, READY], *LET_IN, token="", host=HERE)
    assert (asks["title"], asks["focus"]) == ("Type the code from your terminal", "code")
    assert asks["fields"]["code"]["autocomplete"] == asks["fields"]["code"]["autocapitalize"] == "off"
    assert [asks["buttons"], typed["buttons"]] == [[["Go on", False]], [["Go on", True]]]
    _says(asks, "It’s in the terminal where you ran the command. If you ran none, close this page.",
          "To stop, press Ctrl-C in the terminal.")
    assert ready["title"] == "A new key for Linear" and CODE not in json.dumps(ready)
    assert [(one["path"], one["body"], one["headers"]["X-Key-Window"]) for one in asked] == [
        ("/key/open", {"code": CODE}, ""), ("/key/window", {"step": "open"}, TOKEN_OF_IT)]


@pytest.mark.parametrize("press", [{"press": "Go on"}, {"key": "Enter", "in": "code"}])
def test_the_code_is_sent_once_for_each_press(press):
    _, asked = shown(["never"], {"key": "Enter", "in": "code"}, {"type": {"code": "  "}}, {"key": "Enter", "in": "code"}, LET_IN[0],
                     press, {"key": "Enter", "in": "code"}, token="", host=HERE)
    assert [one["body"] for one in asked] == [{"code": CODE}]


def test_a_wrong_code_is_asked_for_again():
    views, asked = shown([{"state": "wrong_code"}, OPENED, READY], *LET_IN, *LET_IN, token="", host=HERE)
    _says(views[2], "That isn’t the code.", "Look at the terminal, and type it again.")
    assert views[2]["fields"]["code"]["value"] == "" and views[4]["title"] == "A new key for Linear" and len(asked) == 3


@pytest.mark.parametrize("answer", [{"status": 403}, {"status": 400}, "gone"])
def test_a_code_that_opens_nothing_any_more_ends_it(answer):
    views, asked = shown([answer], *LET_IN, token="", host=HERE)
    assert views[2]["title"] == "This window has ended" and views[2]["fields"] == {} and len(asked) == 1
    _says(views[2], "The terminal says what came of it.", "To add a key, run the command again.")
    assert "was changed" not in str(views[2]["text"])  # the page can't know: a window can have saved one with that code


def test_before_the_code_there_is_nothing_to_end():
    views, asked = shown([], LET_IN[0], {"page": "pagehide"}, token="", host=HERE)
    assert asked == [] and views[2]["title"] == "This window is closed" and CODE not in json.dumps(views[2])


def test_when_the_command_has_ended_the_page_does_not_go_on_asking():
    views, asked = shown([OPENED, READY, "gone", "gone"], *LET_IN, _type(NEW_KEY), {"press": "Check the key"}, {}, token="",
                         host=HERE)
    assert views[4]["title"] == "No answer from this computer" and "Tailscale" not in " ".join(views[4]["text"])
    assert views[5]["title"] == "This window has ended" and views[5]["waits"] == [] and len(asked) == 4
    # One silence can have another reason.
    views, _ = shown([OPENED, READY, "gone", CHECKED, "gone", {**CHECKED, "number": 2}], *LET_IN, _type(NEW_KEY),
                     {"press": "Check the key"}, {}, {"press": "Save"}, {}, token="", host=HERE)
    assert [view["title"] for view in views[5:]] == ["Linear accepts this key", "No answer from this computer",
                                                     "Linear accepts this key"]


@pytest.mark.parametrize("state, says", [
    ({"state": "forgotten"}, "nothing was saved in that time."),
    ({"state": "lost", "may_be_saved": False}, "Nothing was saved."),
    ({"state": "lost", "may_be_saved": True}, "It may have been saved.")])
def test_here_nothing_is_offered_once_the_process_has_ended(state, says):
    """The command ends with it, so that a press could only find nobody there."""
    checked = [OPENED, READY, CHECKED, state]
    views, _ = shown(checked, *LET_IN, _type(NEW_KEY), {"press": "Check the key"}, {"press": "Save"}, token="", host=HERE)
    assert views[-1]["buttons"] == [] and views[-1]["waits"] == []
    _says(views[-1], says, "To add a key, run the command again.")


def test_here_it_speaks_of_this_computer_in_every_state():
    unsure = {**CHECKED, "keys": [{**CHECKED["keys"][0], "answers": [], "goes_to": []}]}
    saved = {**CHECKED, "state": "saved", "keys": [{**CHECKED["keys"][0], "standing": [], "old": [], "keep_the_old_one": [],
                                                    "not_looked_in": ["x"], "gaps": []}]}
    several = {**READY, "key": None}
    untested = {**READY, "keys": [{**READY["keys"][0], "goes_to": []}]}
    before = [[READY], [untested], [several]]
    after = [CHECKED, unsure, saved, {**CHECKED, "state": "found"}, {"state": "checking"}, {"state": "busy"},
             {"state": "forgotten"}, {"state": "not_now", "before": READY}, {"status": 400}, "gone",
             {"state": "failed", "why": "x", "is_saved": True}, {"state": "closed", "why": "x"}, {"status": 403}]
    said = [shown([OPENED, *one], *LET_IN, token="", host=HERE)[0][2] for one in before] + [
        shown([OPENED, READY, one], *LET_IN, _type(NEW_KEY), {"press": "Check the key"}, token="", host=HERE)[0][4]
        for one in after]
    for text in (text for view in said for text in view["text"]):
        assert not re.search(r"127|in the app|Tailscale|(^|[.!?] )this computer|[a-z,] This computer", text), text
    assert sum("his computer" in " ".join(view["text"]) for view in said) == len(said) - 1  # the last one has ended


# --- the end ------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", [{"press": "Not now"}, {"page": "pagehide"}])
def test_a_page_that_goes_away_says_so_and_is_empty(how):
    views, asked = shown([READY], _type(NEW_KEY), how, {"page": "pagehide"})
    assert asked[1:] == [{**asked[0], "body": {"step": "end"}, "keepalive": True}]  # once
    assert views[2]["title"] == "This window is closed" and views[2]["fields"] == {}
    assert views[2]["isClosed"] == ("press" in how)
    _says(views[2], "No key was changed.")


def test_what_comes_after_the_end_is_not_shown():
    views, asked = shown([READY, "gone", CHECKED], _type(NEW_KEY), {"press": "Check the key"}, {"page": "pagehide"}, {})
    assert views[3]["title"] == views[4]["title"] == "This window is closed"
    assert [one["body"]["step"] for one in asked] == ["open", "enter", "end", "state"]  # its wait was over already


@pytest.mark.parametrize("does", [[{"press": "Check the key"}], [{"press": "Not now"}], [{"page": "pagehide"}],
                                  [{"page": "pageshow", "persisted": True}]])
def test_no_field_that_is_taken_off_the_page_still_has_what_was_typed(does):
    """A browser can offer to keep what stands in a field when the field goes."""
    views, _ = shown([READY, "never"], _type(NEW_KEY), *does)
    assert views[1]["fields"][FIELD]["value"] == NEW_KEY and views[2]["taken"] == []
    views, _ = shown([{**READY, "key": None}, "never"], {"type": {"text": NEW_KEY}}, *(
        [{"press": "Go on"}] if does == [{"press": "Check the key"}] else does))
    assert views[1]["fields"]["text"]["value"] == NEW_KEY and views[2]["taken"] == []


@pytest.mark.parametrize("told, says", [
    (["never"], "It may have been saved."), ([{"state": "saving", "is_saved": False}], "It may have been saved."),
    ([{"state": "restarting", "bot": "tester", "is_saved": True}], "What you entered is saved."),
    ([{"state": "restarting", "bot": "tester", "is_saved": True}, "gone"], "What you entered is saved."),
    ([{"state": "not_now", "before": CHECKED}], "No key was changed.")])
def test_leaving_after_save_was_pressed_says_as_much_as_is_known(told, says):
    """The word that the page goes can get there before the press for the save, which is then dropped."""
    views, _ = shown([READY, CHECKED, *told], _type(NEW_KEY), {"press": "Check the key"}, {"press": "Save"}, {"page": "pagehide"})
    assert views[4]["title"] == "This window is closed"
    _says(views[4], says)


def test_a_page_that_the_browser_shows_again_from_its_memory_has_ended():
    views, asked = shown([READY], _type(NEW_KEY), {"page": "pageshow"}, {"page": "pageshow", "persisted": True})
    assert views[2]["title"] == "A new key for Linear"  # its first showing
    assert views[3]["title"] == "This window has ended" and views[3]["fields"] == {}


def test_a_link_that_opens_no_window_asks_for_nothing():
    [view], asked = shown([], token="")
    assert asked == [] and view["title"] == "This link no longer opens the window"
    _says(view, "Press the button in the app again.")
    assert "was changed" not in str(view["text"])  # nor what the window did that the link opened


def test_what_the_window_cannot_take_is_said_at_once_with_the_command(crew, page):  # noqa: F811
    [view], _ = shown([page(key="NOBODYS").open()])
    assert view["title"] == "This window can’t take it" and view["buttons"] == [["Close this window", True]]


# --- the program itself ----------------------------------------------------------------------------


def test_the_page_writes_text_only_keeps_nothing_and_asks_no_other_address():
    """The headers forbid most of this too. A browser that a person set up otherwise might not."""
    for never in ("innerHTML", "outerHTML", "insertAdjacent", "document.write", "eval(", "Function(", "DOMParser", "Storage",
                  "indexedDB", "cookie", "serviceWorker", "caches", "pushState", "console", "postMessage", "window.opener",
                  "XMLHttp", "WebSocket", "sendBeacon", "import(", ".src", "clipboard."):
        assert never not in PROGRAM, never
    assert PROGRAM.count("history") == 1  # where GitHub's code leaves the address
    assert re.findall(r"https?://[^\"'` ]+", PROGRAM) == ["http://www.w3.org/2000/svg", "https://github.com/"]
    assert re.findall(r"fetch\(([^,]+),", PROGRAM) == ['token ? "/key/window" : "/key/open"']
    html = (FOLDER / "window.html").read_text()
    assert re.findall(r'(?:src|href)="([^"]+)"', html) == ["/key/window.css", "/key/window.js"]
    assert not re.search(r"<style|<script(?! src)|\son\w+=|style=", html) and html.count("@TOKEN@") == 1
    assert "url(" not in (FOLDER / "window.css").read_text() and "@import" not in (FOLDER / "window.css").read_text()
