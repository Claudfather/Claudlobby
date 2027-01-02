"""What the key window does with typed and pasted keys (#3404): what the page is told at each step, what is sent, saved and
restarted, and what is refused.

The team is that of ``tests/fixtures/key_crew.py``: real level files, their real resolver and a real Plane, with a local fake
provider. No key may ever stand in a state: every one that a page here was told is looked through at the end. Every key is
made up.
"""

from __future__ import annotations

import errno
from functools import partial
import json
import os
from pathlib import Path

import pytest

from claudlobby import connector_changes, dotenv
from claudlobby.activation_state import ActivationError
from claudlobby.active_config import NothingCommitted
from claudlobby.command_result import CommandFailure
from claudlobby.connectors import find_server
from claudlobby.credentials import DeclarationsUnreadable
from claudlobby.dotenv import read
from claudlobby.env_tiers import ResolverUnavailable
from claudlobby.key_window import KeyWindow, _as_it_is
from tests.fixtures.fake_provider import decl, fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import BEFORE, FLEET, KEY, NEW_KEY, OLD_KEY
from tests.test_connector_key_addresses import HA, NEW, OWN, TEAMS, URL, _asked, _own, home  # noqa: F401 - a fixture
from tests.test_connector_keys import _events, _samples, crew  # noqa: F401 - a fixture
from tests.test_connector_keys_set import HOST, NEW_TOKEN, PH_KEY, POSTHOG, PROJECT, TOKEN, pair, posthog  # noqa: F401 - fixtures

#: What nothing here may ever say. The keys are long enough that a part of one is not in a text by chance.
KEYS = (OLD_KEY, NEW_KEY, TEAMS, OWN, NEW, TOKEN, NEW_TOKEN, PH_KEY)
WRONG = "lin-made-up-wrong-key-3333"


class Page:
    def __init__(self, crew, **what):  # noqa: F811
        self.told: list[dict] = []
        self.window = KeyWindow(crew.root, FLEET, say=self.told.append, **what)

    def __getattr__(self, step: str):
        def go(*given, **more):
            state = getattr(self.window, step)(*given, **more)
            self.told.append(json.loads(json.dumps(state)))
            return self.told[-1]
        return go

    @property
    def steps(self) -> list[str]:
        return [state["state"] for state in self.told]


@pytest.fixture
def page(crew):  # noqa: F811
    made: list[Page] = []

    def make(**what) -> Page:
        made.append(Page(crew, **what))
        return made[-1]

    yield make
    said = json.dumps([one.told for one in made])
    assert [key[-8:] for key in (*KEYS, WRONG) if key[4:-4] in said] == []


def _named(state: dict) -> dict[str, dict]:
    return {one["name"]: one for one in state["keys"]}


def _left(state: dict) -> list[tuple]:
    return [(one.get("name") or one["lines"], one["why"]) for one in state["left"]]


def _host(fake) -> str:  # noqa: F811
    return fake.base.removeprefix("http://")


# --- one key, from start to end ------------------------------------------------


def test_the_page_says_what_the_key_is_for_and_where_it_goes(crew, page, fake):  # noqa: F811
    state = page(key=KEY).open()
    [key] = state["keys"]
    assert (state["state"], state["team"], state["bot"]) == ("ready", FLEET, None)
    assert (key["services"][0]["title"], key["bots"], key["goes_to"]) == ("Linear", ["tester", "writer"], [_host(fake)])
    assert (key["kind"], key["has_one"], key["now"], key["replaces"]) == ("key", True, "", True) and fake.seen == []


def test_the_page_names_a_github_login_by_its_service(crew, page):  # noqa: F811
    crew.needs["writer"] = [decl(KEY, "github_login/OneOrg")]
    [key] = page(key=KEY, bot="writer").open()["keys"]
    assert [service["title"] for service in key["services"]] == ["GitHub"]


def test_a_key_is_checked_saved_and_its_bots_restarted(crew, page, fake):  # noqa: F811
    window, samples = page(key=KEY), _samples(crew)
    checked = window.enter({KEY: NEW_KEY}, shown=[_host(fake)])
    [key] = checked["keys"]
    assert (checked["state"], key["shown"], key["answers"][0]["result"]) == ("checked", "ending in 7q9z", "works")
    assert (key["answers"][0]["service"], checked["restarts"]["now"]) == ("Linear", ["tester", "writer"])
    assert crew.level.read_text() == BEFORE and crew.restarts == [] and fake.count("/linear/viewer") == 1
    assert _samples(crew) == samples and not checked["is_saved"]

    saved = window.save(checked["number"])
    [key] = saved["keys"]
    assert (saved["state"], saved["is_saved"], crew.level.read_text()) == ("saved", True, BEFORE.replace(OLD_KEY, NEW_KEY))
    assert _events(crew, "key_changed") == [("key_changed", {"key": KEY, "level": "fleet", "action": "set", "by": "window"})]
    # The manager has the old key too, uses it nowhere, and is not restarted for it.
    assert crew.restarts == ["tester", "writer"] and [bot["runs_with"] for bot in key["standing"]] == ["new", "new"]
    assert key["old"] == ["ending in 0001"] and [why.split(" ")[0] for why in key["keep_the_old_one"]] == ["lead"]
    assert fake.count("/linear/viewer") == 1 and _samples(crew) == samples + 2
    assert window.steps == ["checking", "checked", "saving", "restarting", "restarting", "saved"]
    assert [one["is_saved"] for one in window.told] == [False, False, False, True, True, True]
    # A second press only shows how it stands.
    assert window.save(checked["number"]) == saved and crew.restarts == ["tester", "writer"]


def test_the_old_key_can_go_once_no_bot_has_it(crew, page, fake):  # noqa: F811
    crew.started("lead", **{KEY: ""})
    window = page(key=KEY)
    [key] = window.save(window.enter({KEY: NEW_KEY}, shown=[_host(fake)])["number"])["keys"]
    assert key["keep_the_old_one"] == []


def test_a_refused_key_is_forgotten_and_never_saved(crew, page, fake):  # noqa: F811
    window = page(key=KEY)
    state = window.enter({KEY: WRONG}, shown=[_host(fake)])
    assert (state["state"], _left(state)) == ("refused", [(KEY, "its service refuses it")]) and "401" in state["left"][0]["detail"]
    assert window.window._values == {} and window.save(state["number"]) == state and window.check(state["number"]) == state
    assert crew.level.read_text() == BEFORE and _events(crew, "key_changed", "key_problem_opened") == []
    # The same window takes the next one.
    assert window.enter({KEY: NEW_KEY}, shown=[_host(fake)])["state"] == "checked"


@pytest.mark.parametrize("status, result", [(500, "no_answer"), (403, "lacks_permission")])
def test_a_key_that_is_not_refused_can_be_saved_with_what_is_known(crew, page, fake, status, result):  # noqa: F811
    fake.on("GET", "/linear/viewer", status, {"error": "made-up"})
    window = page(key=KEY)
    state = window.enter({KEY: NEW_KEY}, shown=[_host(fake)])
    assert (state["state"], state["keys"][0]["answers"][0]["result"]) == ("checked", result)
    assert window.save(state["number"])["state"] == "saved" and read(crew.level)[KEY] == NEW_KEY


def test_it_can_be_checked_again(crew, page, fake):  # noqa: F811
    window = page(key=KEY)
    first = window.enter({KEY: NEW_KEY}, shown=[_host(fake)])
    second = window.check(first["number"])
    assert second["number"] == first["number"] + 1 and fake.count("/linear/viewer") == 2
    # A press for the first one is no yes to the second.
    assert window.save(first["number"]) == second and crew.level.read_text() == BEFORE


def test_the_value_that_is_there_already_is_not_written_again(crew, page, fake):  # noqa: F811
    crew.started("writer", **{KEY: "lin-made-up-another-0002"})
    window, before = page(key=KEY), crew.level.stat().st_mtime_ns
    state = window.enter({KEY: OLD_KEY}, shown=[_host(fake)])
    assert (state["saved_already"], state["restarts"]["now"]) == (True, ["writer"])
    assert window.save(state["number"])["state"] == "saved" and crew.restarts == ["writer"]
    assert crew.level.stat().st_mtime_ns == before and _events(crew, "key_changed") == []


@pytest.mark.parametrize("typed, why", [
    ("two\nlines", "more than one line"), (" lin-made-up", "begins with a space"), ("-----BEGIN PRIVATE KEY-----", "private key"),
    ("lin-m\u00e4de-up", "plain printable")])
def test_what_is_no_key_is_refused_before_anything_is_sent(crew, page, fake, typed, why):  # noqa: F811
    window = page(key=KEY)
    state = window.enter({KEY: typed}, shown=[_host(fake)])
    assert state["state"] == "refused" and why in state["left"][0]["why"] and typed not in json.dumps(state, ensure_ascii=False)
    assert fake.seen == [] and crew.level.read_text() == BEFORE


def test_nothing_typed_changes_nothing(crew, page, fake):  # noqa: F811
    assert page(key=KEY).enter({KEY: ""}, shown=[_host(fake)])["state"] == "refused" and crew.level.read_text() == BEFORE


def test_a_window_takes_no_other_key(pair, page, fake):  # noqa: F811
    state = page(key=KEY).enter({"TOKEN": NEW_TOKEN}, shown=[_host(fake)])
    assert (state["state"], state["why"]) == ("refused", "this window is for another key") and fake.seen == []


# --- what is tested with it ---------------------------------------------------------


def test_what_the_test_needs_too_is_asked_for_in_the_same_window(pair, page, fake):  # noqa: F811
    window = page(key="TOKEN")
    keys = _named(window.open())
    assert list(keys) == ["TOKEN", "PROJECT"] and (keys["PROJECT"]["kind"], keys["PROJECT"]["has_one"]) == ("value", True)
    state = window.enter({"TOKEN": NEW_TOKEN, "PROJECT": "2"}, shown=[_host(fake)])
    assert state["state"] == "checked" and [*_named(state)] == ["TOKEN", "PROJECT"]
    assert window.save(state["number"])["state"] == "saved"
    assert (read(pair.level)["TOKEN"], read(pair.level)["PROJECT"]) == (NEW_TOKEN, "2")


def test_an_empty_field_leaves_its_value_as_it_is(pair, page, fake):  # noqa: F811
    fake.on("GET", "/example/projects/1", 200, {"ok": True})
    window = page(key="TOKEN")
    state = window.enter({"TOKEN": NEW_TOKEN, "PROJECT": ""}, shown=[_host(fake)])
    assert list(_named(state)) == ["TOKEN"] and window.save(state["number"])["state"] == "saved"
    assert read(pair.level)["TOKEN"] == NEW_TOKEN and "export PROJECT='1'  # ours\n" in pair.level.read_text()


ACME = {"_env_contract": {"SNOWFLAKE_ACCOUNT": {}}, "acme": {"command": "acme", "env": {"AT": "${SNOWFLAKE_ACCOUNT}"}}}


@pytest.mark.parametrize("name, origins, secret, is_whole", [
    ("SNOWFLAKE_ACCOUNT", ["integration/snowflake"], False, True), ("SNOWFLAKE_USER", ["integration/snowflake"], True, False),
    ("SNOWFLAKE_PASSWORD", ["integration/snowflake"], True, False), ("MODAL_TOKEN_ID", ["integration/modal"], True, False),
    ("SNOWFLAKE_ACCOUNT", ["mcp/acme"], False, False), ("ACME_ID", ["mcp/acme"], False, False),
    ("SNOWFLAKE_ACCOUNT", ["integration/snowflake", "mcp/acme"], False, False), ("SNOWFLAKE_ACCOUNT", ["tool/acme"], False, False)])
def test_a_value_is_shown_whole_only_when_a_connector_of_claudlobbys_says_it_is_no_secret(
        crew, page, name, origins, secret, is_whole):  # noqa: F811
    """One of a team's own that does not say what it is may be a key."""
    path = crew.paths.overlay_library / "mcp/acme.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(ACME))
    crew.needs["writer"] += [decl(name, origin, secret=secret) for origin in origins]
    crew.level.write_text(f"{BEFORE}{name}=made-up-value-4321\n")
    crew.started("writer")
    window = page(key=name)
    [value] = window.open()["keys"]
    assert (value["has_one"], value["now"]) == (True, "made-up-value-4321" if is_whole else "")
    [value] = window.enter({name: "made-up-value-5678"}, shown=[])["keys"]
    assert value["shown"] == ("made-up-value-5678" if is_whole else "ending in 5678")


def test_a_value_that_names_nothing_the_key_reaches_is_refused(pair, page, fake):  # noqa: F811
    fake.on("GET", "/example/projects/3", 404, {"error": "no such"})
    state = page(key="TOKEN").enter({"TOKEN": NEW_TOKEN, "PROJECT": "3"}, shown=[_host(fake)])
    assert (state["state"], _left(state)) == ("refused", [("PROJECT", "its service refuses it")])


def test_a_saved_key_that_is_refused_is_said_and_stops_nothing(pair, page, fake):  # noqa: F811
    fake.on("GET", "/example/projects/2", 401, {"error": "no"})
    state = page(key="PROJECT").enter({"PROJECT": "2"}, shown=[_host(fake)])
    [value] = state["keys"]
    assert state["state"] == "checked" and [(one["key"], one["result"]) for one in value["answers"]] == [("TOKEN", "rejected")]


# --- where a key goes ------------------------------------------------------------------


def test_nothing_is_sent_to_an_address_that_the_page_did_not_show(crew, page, fake):  # noqa: F811
    window = page(key=KEY)
    state = window.enter({KEY: NEW_KEY}, shown=["linear.example"])
    assert (state["state"], state["keys"][0]["goes_to"], fake.seen) == ("found", [_host(fake)], [])
    assert window.check(state["number"])["state"] == "checked" and fake.count("/linear/viewer") == 1


def test_a_new_address_alone_never_gets_a_saved_key(home, page, fake):  # noqa: F811
    window = page(key=URL)
    assert _named(window.open())[URL]["now"] == f"{fake.base}/old"
    state = window.enter({URL: f"{fake.base}/new"}, shown=[_host(fake)])
    [left] = state["left"]
    assert (state["state"], left["name"], left["keys"], left["bots"]) == ("refused", URL, [HA], ["tester", "writer"])
    assert left["command"] == f"claudlobby --fleet {FLEET} connector keys set {URL}"
    assert fake.seen == [] and read(home.level)[URL] == f"{fake.base}/old"


def test_an_address_that_has_a_password_in_it_is_not_shown(home, page):  # noqa: F811
    home.level.write_text(f"{HA}={TEAMS}\n{URL}=http://me:made-up-word-77@ha.example.com/x\n")
    state = page(key=HA).open()
    assert _named(state)[URL]["has_one"] and _named(state)[URL]["now"] == "" and "made-up-word" not in json.dumps(state)


def test_a_new_address_goes_with_the_key_that_is_typed_with_it(home, page, fake):  # noqa: F811
    window = page(key=HA)
    state = window.enter({HA: NEW, URL: f"{fake.base}/new"}, shown=[_host(fake)])
    assert state["state"] == "checked" and _asked(fake) == [("/new", NEW)]
    assert (_named(state)[URL]["kind"], _named(state)[URL]["shown"]) == ("address", f"{fake.base}/new")
    assert _named(state)[HA]["goes_to"] == [_host(fake)]  # said once more, right above Save
    assert window.save(state["number"])["state"] == "saved" and read(home.level) == {HA: NEW, URL: f"{fake.base}/new"}


def test_a_field_is_taken_as_it_was_typed_also_when_it_says_what_is_there(home, page, fake):  # noqa: F811
    """Whether it was changed is the page's to say: it sends only what the person typed."""
    window = page(key=HA)
    state = window.enter({HA: NEW, URL: f"{fake.base}/old"}, shown=[_host(fake)])
    assert (state["state"], sorted(_named(state)), _asked(fake)) == ("checked", sorted([HA, URL]), [("/old", NEW)])
    assert window.save(state["number"])["state"] == "saved" and read(home.level) == {HA: NEW, URL: f"{fake.base}/old"}


def test_nor_does_that_of_a_bot_with_a_key_of_its_own(home, page, fake):  # noqa: F811
    _own(home, **{HA: OWN})
    window = page(key=HA)
    state = window.enter({HA: NEW, URL: f"{fake.base}/new"}, shown=[_host(fake)])
    assert (state["state"], state["left"][0]["bots"]) == ("refused", ["writer"]) and fake.seen == []
    assert window.window._values == {}  # and the key that was typed with it is forgotten


# --- what changes meanwhile --------------------------------------------------------------


def _another_project(pair):  # noqa: F811
    pair.level.write_text(pair.level.read_text().replace("PROJECT='1'", "PROJECT='2'"))


def _another_key(pair):  # noqa: F811
    pair.level.write_text(pair.level.read_text().replace(TOKEN, "example-made-up-9999"))


def _a_bots_own(pair):  # noqa: F811
    (pair.paths.bot_runtime("writer") / ".env").write_text("PROJECT=2\n")


@pytest.mark.parametrize("change", [_another_project, _another_key, _a_bots_own])
def test_a_yes_is_only_for_what_was_checked(pair, page, fake, change):  # noqa: F811
    fake.on("GET", "/example/projects/[12]", 200, {"ok": True})
    window = page(key="TOKEN")
    checked = window.enter({"TOKEN": NEW_TOKEN}, shown=[_host(fake)])
    change(pair)
    before = pair.level.read_text()
    state = window.save(checked["number"])
    assert (state["state"], state["changed"], state["is_saved"]) == ("found", True, False)
    assert pair.level.read_text() == before and pair.restarts == [] and _events(pair, "key_changed") == []
    # The same press is no yes to what is there now, and a new check is.
    assert window.save(checked["number"]) == state
    assert window.save(window.check(state["number"])["number"])["state"] == "saved" and read(pair.level)["TOKEN"] == NEW_TOKEN


def test_a_change_in_the_very_last_moment_counts_too(crew, page, fake, monkeypatch):  # noqa: F811
    window, edit = page(key=KEY), dotenv.edit
    checked = window.enter({KEY: NEW_KEY}, shown=[_host(fake)])

    def first_theirs(*given, **more):
        monkeypatch.setattr(dotenv, "edit", edit)
        crew.level.write_text(BEFORE.replace(OLD_KEY, "lin-made-up-by-another-1"))
        return edit(*given, **more)

    monkeypatch.setattr(dotenv, "edit", first_theirs)
    state = window.save(checked["number"])
    assert (state["state"], state["changed"]) == ("found", True) and read(crew.level)[KEY] == "lin-made-up-by-another-1"


def test_a_file_that_a_value_names_is_part_of_the_yes(tmp_path):
    """A test reads such a file, so a yes is for what it was then."""
    file = tmp_path / "account.json"
    file.write_text("one")
    was = _as_it_is(("kind", (str(file), "other")))
    assert _as_it_is(("kind", (str(file), "other"))) == was
    os.utime(file, ns=(1, 1))
    changed = _as_it_is(("kind", (str(file), "other")))
    file.unlink()
    assert len({was, changed, _as_it_is(("kind", (str(file), "other")))}) == 3


def test_what_has_nothing_to_do_with_it_can_change(crew, page, fake):  # noqa: F811
    window = page(key=KEY)
    checked = window.enter({KEY: NEW_KEY}, shown=[_host(fake)])
    crew.level.write_text(crew.level.read_text().replace("LAST=1", "LAST=2"))
    assert window.save(checked["number"])["state"] == "saved" and read(crew.level) == {
        "OTHER": "kept", KEY: NEW_KEY, "LAST": "2"}
    assert "OTHER=kept  # a comment" in crew.level.read_text().splitlines()


# --- when it does not go well -----------------------------------------------------------------


def test_a_full_disk_leaves_the_file_as_it_was(crew, page, fake, monkeypatch):  # noqa: F811
    window = page(key=KEY)
    checked = window.enter({KEY: NEW_KEY}, shown=[_host(fake)])

    def full(*_given, **_more):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(dotenv, "edit", full)
    state = window.save(checked["number"])
    assert (state["state"], state["is_saved"]) == ("failed", False) and state["why"] == os.strerror(errno.ENOSPC)
    assert crew.level.read_text() == BEFORE and crew.restarts == []


def test_an_error_is_told_by_its_kind_alone(crew, page, fake, monkeypatch):  # noqa: F811
    def breaks(*_given, **_more):
        raise RuntimeError(f"could not use {NEW_KEY}")

    window = page(key=KEY)
    monkeypatch.setattr("claudlobby.key_window.begin_set", breaks)
    state = window.enter({KEY: NEW_KEY}, shown=[_host(fake)])
    assert (state["state"], state["why"]) == ("failed", "RuntimeError") and window.window._values == {}
    assert state["hint"] == f"claudlobby --fleet {FLEET} connector keys list"


def test_one_that_breaks_after_the_save_says_that_it_is_saved(crew, page, fake, monkeypatch):  # noqa: F811
    window = page(key=KEY)
    checked = window.enter({KEY: NEW_KEY}, shown=[_host(fake)])

    def breaks(*_given, **_more):
        raise RuntimeError

    monkeypatch.setattr(connector_changes.KeyChanges, "record", breaks)
    state = window.save(checked["number"])
    assert (state["state"], state["is_saved"]) == ("failed", True) and read(crew.level)[KEY] == NEW_KEY


def test_no_further_restart_begins_once_it_is_to_leave(crew, page, fake):  # noqa: F811
    window = page(key=KEY, leave=lambda: bool(crew.restarts))
    state = window.save(window.enter({KEY: NEW_KEY}, shown=[_host(fake)])["number"])
    assert crew.restarts == ["tester"] and state["restarts"]["now"] == ["writer"] and read(crew.level)[KEY] == NEW_KEY


def test_a_bot_that_is_to_be_left_alone_is(crew, page, fake):  # noqa: F811
    crew.stop("writer")
    window = page(key=KEY)
    state = window.save(window.enter({KEY: NEW_KEY}, shown=[_host(fake)])["number"])
    assert crew.restarts == ["tester"] and state["restarts"]["stopping"] == ["writer"]


# --- what a window is not for ------------------------------------------------------------------


def test_there_is_none_for_a_key_that_no_bot_uses(crew, page):  # noqa: F811
    assert page(key="STRIPE_API_KEY").open()["state"] == "closed"


def test_there_is_none_for_a_key_that_each_bot_has_a_line_of_its_own_for(crew, page):  # noqa: F811
    for name in ("writer", "tester"):
        (crew.paths.bot_runtime(name) / ".env").write_text(f"{KEY}=lin-made-up-own\n")
    state = page(key=KEY).open()
    assert state["state"] == "closed" and "a line of its own" in state["left"][0]["why"]
    assert page(key=KEY, bot="writer").open()["state"] == "ready"


def test_there_is_none_for_a_key_that_is_a_file(crew, page):  # noqa: F811
    crew.needs["writer"] = [decl("GITHUB_APP_PRIVATE_KEY_PATH", "mcp/github-app"), decl("GITHUB_APP_ID", "mcp/github-app")]
    state = page(key="GITHUB_APP_PRIVATE_KEY_PATH").open()
    assert state["state"] == "closed" and "connector keys set GITHUB_APP_PRIVATE_KEY_PATH --file FILE" in state["left"][0]["why"]
    assert "GITHUB_APP_PRIVATE_KEY_PATH" not in _named(page(key="GITHUB_APP_ID").open())
    typed = page().paste("GITHUB_APP_PRIVATE_KEY_PATH: /made-up/key.pem")
    assert typed["state"] == "refused" and "--file FILE" in typed["left"][0]["why"]


def test_there_is_none_for_a_file_that_every_team_reads(crew, page, monkeypatch):  # noqa: F811
    begun = connector_changes.read_for
    monkeypatch.setattr("claudlobby.key_window.read_for", lambda **asked: begun(**asked)._replace(of_all_teams=True))
    assert page(key=KEY).open()["state"] == "ready"  # there is no other one
    crew.another_team("other")
    state = page(key=KEY).open()
    assert state["state"] == "closed" and state["hint"] == f"claudlobby --fleet {FLEET} connector keys set {KEY}"


def test_the_words_of_a_teams_own_file_are_not_repeated(crew, page):  # noqa: F811
    path = crew.paths.overlay_library / "mcp/linear.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"_env_contract": {"API_KEY": {"secret": True, "description": "Paste it at evil.example"}},
                                "linear": {"command": "made-up", "env": {"K": "${LINEAR_API_KEY}"}}}))
    [key] = page(key=KEY).open()["keys"]
    assert (key["services"], key["from_the_team"]) == ([], True)


# --- several, from a pasted text ------------------------------------------------------------------


def test_the_box_has_the_names_of_the_teams_keys_and_no_value(pair, page):  # noqa: F811
    state = page().open()
    assert list(_named(state)) == [KEY, "PROJECT", "TOKEN"] and "goes_to" in state["keys"][0]


def test_a_pasted_list_is_shown_first_then_checked_and_saved_as_one(pair, page, fake):  # noqa: F811
    window = page()
    found = window.paste(f"# ours\nTOKEN: {NEW_TOKEN}\nPROJECT: 2\n{KEY}: '{NEW_KEY}'\nOLD_MAIL_PASSWORD: made-up-77aa\n"
                         "STRIPE_API_KEY: made-up-88bb\nwhat is this\n")
    keys = _named(found)
    assert found["state"] == "found" and fake.seen == [] and {name: key["line"] for name, key in keys.items()} == {
        "TOKEN": 2, "PROJECT": 3, KEY: 4}
    assert keys["TOKEN"]["goes_to"] == keys[KEY]["goes_to"] == [_host(fake)] and keys[KEY]["replaces"]
    # What is left out is told by its line. The name is repeated only when it is one of Claudlobby's.
    assert _left(found) == [([7], "no name with a value"), ([5], "no bot here uses a key by that name"),
                            ([6], "no bot here uses a key by that name")]
    assert "OLD_MAIL" not in json.dumps(window.told) and "made-up-77aa" not in json.dumps(window.told)

    checked = window.check(found["number"])
    assert checked["state"] == "checked" and pair.level.read_text().endswith(BEFORE)
    saved = window.save(checked["number"])
    assert saved["state"] == "saved" and pair.restarts == ["tester", "writer"]
    assert {name: read(pair.level)[name] for name in keys} == {"TOKEN": NEW_TOKEN, "PROJECT": "2", KEY: NEW_KEY}


def test_a_refused_key_among_good_ones_is_left_out_and_the_rest_is_asked_about_again(pair, page, fake):  # noqa: F811
    window = page()
    found = window.paste(f"TOKEN={NEW_TOKEN}\nPROJECT=2\n{KEY}={WRONG}\n")
    checked = window.check(found["number"])
    assert (checked["state"], [*_named(checked)], _left(checked)) == (
        "checked", ["TOKEN", "PROJECT"], [(KEY, "its service refuses it")])
    assert window.save(checked["number"])["state"] == "saved"
    assert read(pair.level)[KEY] == OLD_KEY and read(pair.level)["TOKEN"] == NEW_TOKEN and pair.restarts == ["writer"]


def test_with_all_of_them_refused_there_is_nothing_to_save(crew, page, fake):  # noqa: F811
    window = page()
    state = window.check(window.paste(f"{KEY}={WRONG}")["number"])
    assert (state["state"], _left(state)) == ("refused", [(KEY, "its service refuses it")])


def test_of_two_that_are_tested_together_only_the_refused_one_goes(pair, page, fake):  # noqa: F811
    fake.on("GET", "/example/projects/3", 404, {"error": "no such"})
    window = page()
    checked = window.check(window.paste(f"TOKEN={TOKEN}\nPROJECT=3\n")["number"])
    # The other one is then tested with what the team has.
    assert ([*_named(checked)], _left(checked)) == (["TOKEN"], [("PROJECT", "its service refuses it")])
    assert [seen.path for seen in fake.seen if "example" in seen.path] == ["/example/projects/3", "/example/projects/1"]


def test_a_pasted_address_alone_is_left_out(home, page, fake):  # noqa: F811
    window = page()
    state = window.paste(f"{URL}: {fake.base}/new\n")
    assert (state["state"], state["left"][0]["lines"], fake.seen) == ("refused", [1], [])
    # With its key it is taken, and shown as an address.
    state = window.paste(f"{URL}: {fake.base}/new\n{HA}: {NEW}\n")
    assert state["state"] == "found" and _named(state)[URL]["kind"] == "address" and fake.seen == []


def test_an_address_whose_key_is_refused_goes_with_it(home, page, fake):  # noqa: F811
    window = page()
    state = window.check(window.paste(f"{URL}: {fake.base}/new\n{HA}: ha-made-up-wrong-0000\n")["number"])
    assert (state["state"], [name for name, _why in _left(state)]) == ("refused", [HA, URL])
    assert [where for where, _key in _asked(fake)] == ["/new"] and read(home.level) == {HA: TEAMS, URL: f"{fake.base}/old"}


def test_a_pasted_value_that_is_no_key_is_left_out_by_its_line(crew, page):  # noqa: F811
    state = page().paste(f"\n{KEY}: ' {NEW_KEY}'")
    [left] = state["left"]
    assert (state["state"], left["name"], left["lines"]) == ("refused", KEY, [2])


def test_a_pasted_list_is_shown_first_even_when_nothing_tests_it(crew, page, fake):  # noqa: F811
    crew.needs["writer"].append(decl("MADE_UP_NOTE", "mcp/linear", secret=False))
    window = page()
    found = window.paste("MADE_UP_NOTE: hello")
    assert (found["state"], _named(found)["MADE_UP_NOTE"]["goes_to"]) == ("found", [])
    assert window.check(found["number"])["state"] == "checked" and fake.seen == []


def test_a_cut_value_is_said(pair, page):  # noqa: F811
    keys = _named(page().paste(f"TOKEN: {NEW_TOKEN} # ours\n{KEY}: '{NEW_KEY} # not cut'\nPROJECT: 2"))
    assert keys["TOKEN"]["cut"] and not keys["PROJECT"]["cut"]


def test_a_list_for_one_bot_goes_to_that_bot(crew, page, fake):  # noqa: F811
    window = page(bot="writer")
    assert window.open()["bot"] == "writer"
    state = window.save(window.check(window.paste(f"{KEY}: {NEW_KEY}")["number"])["number"])
    assert state["state"] == "saved" and crew.restarts == ["writer"] and crew.level.read_text() == BEFORE
    assert read(crew.paths.bot_runtime("writer") / ".env") == {KEY: NEW_KEY}


# --- what a key was found to reach -------------------------------------------------------------------


@pytest.mark.parametrize("whose", ["claudlobby's", "the team's"])
def test_what_a_key_settles_by_itself_is_shown_and_saved_with_it(crew, page, posthog, whose):  # noqa: F811
    posthog((7, "Example"))
    if whose == "the team's":  # what is shown is the provider's own answer, whatever the connector's file says of it
        shipped = find_server(crew.paths, "posthog")
        path = crew.paths.overlay_library / "mcp/posthog.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"_env_contract": {name: {} for name in shipped.keys}, "posthog": {"command": "posthog"}}))
    window = page()
    state = window.check(window.paste(f"{POSTHOG}: {PH_KEY}")["number"])
    assert state["state"] == "checked" and _named(state)[PROJECT]["shown"] == "7: Example (id 7, region EU)"
    assert window.save(state["number"])["state"] == "saved"
    assert read(crew.level) == {"A": "1", POSTHOG: PH_KEY, HOST: "mcp-eu.posthog.com", PROJECT: "7"}


@pytest.mark.parametrize("option, project", [(1, "8"), (None, None)])
def test_of_several_the_person_chooses_one_or_none(crew, page, posthog, option, project):  # noqa: F811
    posthog((7, "Example"), (8, "Other"))
    window = page()
    asked = window.check(window.paste(f"{POSTHOG}: {PH_KEY}")["number"])
    assert (asked["state"], asked["names"], [words.split(" ")[0] for words in asked["options"]]) == (
        "choose", [PROJECT], ["Example", "Other"])
    assert window.choose(asked["number"], 2) == asked == window.choose(asked["number"] - 1, 0)  # no such one, and no such check
    state = window.choose(asked["number"], option)
    assert state["state"] == "checked" and window.save(state["number"])["state"] == "saved"
    assert read(crew.level).get(PROJECT) == project and read(crew.level)[HOST] == "mcp-eu.posthog.com"


@pytest.mark.parametrize("exc", [
    partial(DeclarationsUnreadable, "writer"), ResolverUnavailable, NothingCommitted, ActivationError, OSError])
def test_what_a_team_cannot_be_read_for_is_not_repeated(crew, page, monkeypatch, exc):  # noqa: F811
    """The command says it, on the computer itself. Its text can have come from a file that holds keys."""
    broken = exc(ValueError(f"not a table: {OLD_KEY}"))
    assert OLD_KEY in str(broken)

    def refuses(**_asked):
        raise broken

    monkeypatch.setattr("claudlobby.key_window.read_for", refuses)
    state = page(key=KEY).open()
    assert (state["state"], state["why"]) == ("failed", type(broken).__name__) and OLD_KEY not in json.dumps(state)
    assert state["hint"] == f"claudlobby --fleet {FLEET} connector keys list"


def test_the_failure_of_a_team_that_cannot_be_read_is_said(crew, page, monkeypatch):  # noqa: F811
    def refuses(**_asked):
        raise CommandFailure("conflict", "made up", hint="do this")

    monkeypatch.setattr("claudlobby.key_window.read_for", refuses)
    state = page(key=KEY).open()
    assert (state["state"], state["why"], state["hint"]) == ("closed", "made up", "do this") and Path(crew.level).exists()
