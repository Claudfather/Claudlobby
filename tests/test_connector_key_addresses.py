"""`connector keys set` and `remove` when a value says where a key is sent (#3401): the summary names that address and the
saved keys that will go there, and none is sent there before the person's yes.

The team is that of ``tests/fixtures/key_crew.py``, with Home Assistant, whose address is a value of its own. Every key is made up.
"""

from __future__ import annotations

import io
import json
import re

import pytest

from claudlobby import connector_changes, key_addresses
from claudlobby.credentials import shown_address
from claudlobby.dotenv import read
from claudlobby.env_tiers import Resolution
from tests.fixtures.fake_provider import decl, fake  # noqa: F401 - a fixture
from tests.test_connector_keys import (  # noqa: F401 - fixtures
    _events, _samples, at_a_terminal, crew, set_key)
from tests.test_connector_keys_remove import remove  # noqa: F401 - a fixture

URL, HA = "HA_URL", "HA_TOKEN"
TEAMS, OWN, NEW = "ha-made-up-teams-key-0001", "ha-made-up-own-key-5555", "ha-made-up-new-key-7q9z"
BOT = ("--bot", "writer")
ASKED = "Type yes, or press Enter"


def _asked(fake) -> list[tuple[str, str]]:  # noqa: F811
    return [(seen.path.partition("/api")[0], seen.headers["authorization"].removeprefix("Bearer ")) for seen in fake.seen]


def _addresses(shown: str) -> list[str]:
    """What the summary says of where saved keys go, each without its port."""
    said = re.findall(r"^  Address    (.*(?:\n {13}\S.*)*)", shown[:shown.index(ASKED)], re.M)
    return re.sub(r":\d+/", "/", "\n".join(said)).split("\n             ") if said else []


def _goes(bot: str, where: str) -> str:
    """That for one bot's key at an address that no bot sends it to yet."""
    return (f"{bot} sends the saved {HA} to http://127.0.0.1/{where} ({URL}) from its next start on. "
            "It was not tested there")


@pytest.fixture
def home(crew, fake):  # noqa: F811
    """``writer`` and ``tester`` use the team's Home Assistant, at ``/old``."""
    for name in ("writer", "tester"):
        crew.needs[name] = [decl(HA, "mcp/homeassistant"), decl(URL, "mcp/homeassistant", secret=False)]
    crew.level.write_text(f"{HA}={TEAMS}\n{URL}={fake.base}/old\n")
    _start(crew)
    fake.on("GET", "/(old|new|own)/api/states", fn=lambda req: (
        (200, {}, [{"entity_id": "sun.sun"}]) if req.headers["authorization"][7:] in (TEAMS, OWN, NEW) else (401, {}, "")))
    return crew


def _start(crew) -> None:  # noqa: F811
    for name in crew.needs:
        crew.started(name)


def _own(crew, **has) -> None:  # noqa: F811
    """``writer`` has these in its own file."""
    (crew.paths.bot_runtime("writer") / ".env").write_text("".join(f"{name}={value}\n" for name, value in has.items()))
    crew.started("writer")


# --- a new address alone --------------------------------------------------------


def test_a_saved_key_is_tested_at_a_new_address_only_after_the_yes(home, set_key, fake):  # noqa: F811
    samples = _samples(home)

    def yes() -> str:
        assert fake.seen == []
        return "yes"

    status, out, shown = set_key(f"{fake.base}/new", yes, "", words=(URL,))
    assert status == 0 and _asked(fake) == [("/new", TEAMS)] and "Asking the providers" not in shown
    assert re.sub(r"from 127.*", "from here", shown[shown.index("  Key  "):]) == f"""  Key        {URL}, {fake.base}/new
  Saved in   {home.level}, in place of the value there
  Test       {HA}, which is tested with it, not tested: a saved key is sent to no new address before your yes
  Address    tester and writer send the saved {HA} to {fake.base}/new ({URL}) from their next start on. It was not tested there
  Restart    tester and writer read a changed value only at a restart, offered after the save

Save it? Type yes, or press Enter to change nothing: 
Saved.
  Asking at the new address...
  Test       {HA}, which is tested with it, works: HTTP 200 from here
A restart stops what tester and writer of crew are doing. Each then goes on in the same conversation.
Restart tester and writer now? Type yes for all, or the names of some, or press Enter to leave them running: """
    assert read(home.level) == {HA: TEAMS, URL: f"{fake.base}/new"} and TEAMS not in shown + out
    assert _samples(home) == samples + 2  # that answer, for both bots


@pytest.mark.parametrize("answer", ["", "no", KeyboardInterrupt()])
def test_without_a_yes_nothing_is_sent_or_recorded(home, set_key, fake, answer):  # noqa: F811
    before, samples = home.level.read_bytes(), _samples(home)
    _status, out, _shown = set_key(f"{fake.base}/new", answer, words=(URL,))
    assert fake.seen == [] and home.level.read_bytes() == before and _samples(home) == samples
    assert "othing was changed" in out
    assert _events(home, "key_changed", "key_problem_opened") == []


def test_a_key_that_the_new_address_refuses_is_a_problem_like_any_other(home, set_key, fake):  # noqa: F811
    fake.on("GET", "/new/api/states", 401, "no")
    status, out, shown = set_key(f"{fake.base}/new", "yes", "", words=(URL,))
    after = shown[shown.index("Asking at the new address"):]
    assert status == 0 and "HTTP 401: the provider refused the key" in after and "Restart tester" in after
    assert [data["bots"] for _event, data in _events(home, "key_problem_opened")] == [["tester", "writer"]]


def test_ctrl_c_during_that_test_keeps_the_save_and_records_no_answer(home, set_key, fake, monkeypatch):  # noqa: F811
    samples, real = _samples(home), connector_changes.ask

    def ask(targets):
        if any(target.pending for target in targets):
            raise KeyboardInterrupt
        return real(targets)

    monkeypatch.setattr(connector_changes, "ask", ask)
    status, _out, shown = set_key(f"{fake.base}/new", "yes", "", words=(URL,))
    assert status == 0 and read(home.level)[URL] == f"{fake.base}/new" and _samples(home) == samples
    assert "Restart tester and writer now?" in shown
    assert [data["key"] for _event, data in _events(home, "key_changed")] == [URL] and fake.seen == []


def test_a_test_that_breaks_after_the_yes_loses_no_other_answer(home, set_key, fake, monkeypatch):  # noqa: F811
    _own(home, **{HA: OWN})
    samples, real = _samples(home), connector_changes.ask

    def ask(targets):
        if any(target.pending and target.bot == "writer" for target in targets):
            raise OSError
        return real(targets)

    monkeypatch.setattr(connector_changes, "ask", ask)
    status, _out, shown = set_key(NEW, f"{fake.base}/new", "yes", "", words=(HA, URL))
    assert status == 0 and _asked(fake) == [("/new", NEW)] and _samples(home) == samples + 1
    assert "  Test       not known: the test could not run (OSError)\n" in shown[shown.index("Asking at the new address"):]
    assert [data["bots"] for _event, data in _events(home, "key_problem_opened")] == []


def test_the_same_address_again_takes_no_key_anywhere(home, set_key, fake):  # noqa: F811
    home.started("lead", **{URL: "http://another"})
    _status, _out, shown = set_key(f"{fake.base}/old", "", words=(URL,))
    assert _addresses(shown) == [] and _asked(fake) == [("/old", TEAMS)] and "Asking its provider..." in shown


def test_an_address_that_another_bot_sends_the_key_to_already_is_tested_before_the_yes(home, set_key, fake):  # noqa: F811
    _own(home, **{URL: f"{fake.base}/new"})
    _status, _out, shown = set_key(f"{fake.base}/new", "", words=(URL,))
    assert _addresses(shown) == [_goes("tester", "new").replace(". It was not tested there", ", as another bot does already")]
    assert _asked(fake) == [("/new", TEAMS)]


def test_an_address_for_one_bot_is_said_of_that_bot(home, set_key, fake):  # noqa: F811
    status, _out, shown = set_key(f"{fake.base}/new", "yes", "", words=(URL, *BOT))
    assert status == 0 and _addresses(shown) == [_goes("writer", "new")] and _asked(fake) == [("/new", TEAMS)]


def test_a_key_that_a_server_and_a_guide_share_is_named_once(home, set_key, fake):  # noqa: F811
    home.needs["writer"] += [decl(HA, "integration/homeassistant"), decl(URL, "integration/homeassistant", secret=False)]
    _status, _out, shown = set_key(f"{fake.base}/new", "", words=(URL,))
    assert [line.count("writer") for line in _addresses(shown)] == [1] and fake.seen == []


# --- an address and a key together ------------------------------------------------


def test_a_bot_that_keeps_a_key_of_its_own_is_named_with_the_new_address(home, set_key, fake):  # noqa: F811
    _own(home, **{HA: OWN})

    def yes() -> str:
        assert _asked(fake) == [("/new", NEW)]  # what was typed is tested as always, and nothing else
        return "yes"

    status, out, shown = set_key(NEW, f"{fake.base}/new", yes, "", words=(HA, URL))
    assert status == 0 and _asked(fake) == [("/new", NEW), ("/new", OWN)]
    assert _addresses(shown) == [_goes("writer", "new")]
    after = shown[shown.index("Asking at the new address"):]
    assert after.count("works") == 1 and OWN not in shown + out


def test_a_new_key_alone_goes_where_its_bots_send_one_already(home, set_key, fake):  # noqa: F811
    _status, _out, shown = set_key(NEW, "", words=(HA,))
    assert _addresses(shown) == [] and _asked(fake) == [("/old", NEW)]


# --- a removal --------------------------------------------------------------------


def test_a_removal_that_uncovers_the_teams_address_says_where_a_bots_own_key_goes(home, remove, fake):  # noqa: F811
    _own(home, **{HA: OWN, URL: f"{fake.base}/own"})

    def yes() -> str:
        assert fake.seen == []
        return "yes"

    status, _out, shown = remove(yes, "", words=(URL, *BOT))
    assert status == 0 and _asked(fake) == [("/old", OWN)] and "Asking" not in shown[:shown.index(ASKED)]
    assert f"  Removes    {URL}, {fake.base}/own\n" in shown and f"writer gets the value of the team, {fake.base}/old: " in shown
    assert _addresses(shown) == [_goes("writer", "old")]


def test_a_removal_that_uncovers_another_key_says_that_it_goes_to_the_bots_own_address(home, remove, fake):  # noqa: F811
    _own(home, **{HA: OWN, URL: f"{fake.base}/own"})
    status, _out, shown = remove("", words=(HA, *BOT))
    assert status == 0 and fake.seen == []
    assert _addresses(shown) == [_goes("writer", "own")]


def test_a_removal_that_leaves_the_providers_usual_address_says_so(crew, remove, fake):  # noqa: F811
    crew.needs["writer"] = [decl("GITGUARDIAN_API_KEY", "integration/gitguardian"),
                            decl("GITGUARDIAN_API_URL", "integration/gitguardian", secret=False)]
    crew.level.write_text(f"GITGUARDIAN_API_KEY={TEAMS}\nGITGUARDIAN_API_URL=https://api.eu1.gitguardian.com\n")
    _start(crew)
    fake.on("GET", "/api.gitguardian.com/v1/incidents/.*", body=[])
    status, _out, shown = remove(lambda: "yes" if fake.seen == [] else "", "", words=("GITGUARDIAN_API_URL",))
    assert status == 0 and [seen.headers["authorization"] for seen in fake.seen] == [f"Token {TEAMS}"]
    assert _addresses(shown) == ["writer sends the saved GITGUARDIAN_API_KEY to the provider's usual address from its next start "
                                 "on. It was not tested there"]


def test_a_removal_that_leaves_no_address_takes_no_key_anywhere(home, remove, fake):  # noqa: F811
    status, _out, shown = remove("", words=(URL,))
    assert status == 0 and _addresses(shown) == [] and fake.seen == []


# --- a value of which nothing says what it is ----------------------------------------


IT_GOES = ("tester and writer send the saved ACME_TOKEN to b.example.com (ACME_PLACE) from their next start on. "
           "It was not tested there")


@pytest.mark.parametrize("told, says", [
    ({}, [f"if ACME_PLACE is an address, {IT_GOES}"]), ({"address": True}, [IT_GOES]), ({"address": False}, [])])
def test_a_value_of_a_teams_own_connector(crew, set_key, fake, told, says):  # noqa: F811
    path = crew.paths.overlay_library / "mcp/acme.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"_env_contract": {"ACME_TOKEN": {"secret": True}, "ACME_PLACE": {"secret": False, **told}},
                                "acme": {"command": "acme", "env": {"AT": "${ACME_PLACE}", "WITH": "${ACME_TOKEN}"}}}))
    for name in ("writer", "tester"):
        crew.needs[name] = [decl("ACME_TOKEN", "mcp/acme"), decl("ACME_PLACE", "mcp/acme", secret=False)]
    crew.level.write_text(f"ACME_TOKEN={TEAMS}\nACME_PLACE=a.example.com\n")
    _start(crew)
    status, _out, shown = set_key("b.example.com", "yes", "", words=("ACME_PLACE",))
    assert status == 0 and _addresses(shown) == says and "Asking" not in shown and fake.seen == []
    assert ("  Key        ACME_PLACE, b.example.com\n" in shown) == bool(says)


# --- what the terminal shows of an address ---------------------------------------------


@pytest.mark.parametrize("value, shown", [
    ("https://home.example.com:8123/ha", "https://home.example.com:8123/ha"),
    ("mystore.myshopify.com", "mystore.myshopify.com"),
    ("https://ann:made-up@home.example.com/ha", "https://...@home.example.com/ha"),
    ("ann:made-up@home.example.com", "...@home.example.com"),
    ("https://home.example.com/ha?key=made-up", "https://home.example.com/ha?..."),
    ("https://home.example.com#made-up", "https://home.example.com?..."),
    ("https://home.example.com/@ha", "https://home.example.com/..."),
    ("https://good.example.com:made-up@home.example.com?a@b", "https://...@home.example.com?..."),
    ("http://[fd00::1]:8123/ha", "http://[fd00::1]:8123/ha"),
    ("home.example.com:8123", "home.example.com:8123"),
    ("http:/home.example.com", "http:/home.example.com"),
    # A password with one of the characters that end the computer's part: the address is broken, and its rest is not shown.
    ("https://ann:made/up@home.example.com", "https://ann:..."),
    ("https://ann:made?up@home.example.com/ha", "https://ann:..."),
    ("https://ann:made#up@home.example.com/ha", "https://ann:..."),
    ("https://ann:1234/up@home.example.com/ha", "https://ann:..."),
    ("ann:made/up@home.example.com", "ann:..."),
    # The end of a computer's name is what counts, so it is never cut.
    ("https://home.example.com" + ".a" * 60 + ".example.net/" + "b" * 80,
     "https://home.example.com" + ".a" * 60 + ".example.net/" + "b" * 59 + "...")])
def test_an_address_is_shown_whole_but_for_what_can_be_a_key(value, shown):
    assert shown_address(value) == shown


def test_the_bots_of_other_teams_are_told_of_too(home, set_key, fake):  # noqa: F811
    """A team in the installation's own folder shares its file with every other one."""
    home.paths = home.contexts[0].paths = type(home.paths)(root=home.root, fleet_dir=None, package=home.paths.package)
    home.needs["dan"] = [decl(HA, "mcp/homeassistant"), decl(URL, "mcp/homeassistant", secret=False)]
    (home.root / ".env").write_text(f"{HA}={TEAMS}\n{URL}={fake.base}/old\n")
    home.another_team("dan")
    _status, _out, shown = set_key(f"{fake.base}/new", "", words=(URL,))
    assert ("every team of this installation reads this file, so this reaches them too, and their keys for it are used at the new "
            "address, untested") in shown


# --- a value that its service's test would not take ---------------------------------------


@pytest.fixture
def shop(crew, fake):  # noqa: F811
    """``writer`` uses Shopify, whose test takes only the name of a shop."""
    crew.needs["writer"] = [decl("SHOPIFY_ACCESS_TOKEN", "integration/shopify"),
                            decl("SHOPIFY_STORE_DOMAIN", "integration/shopify", secret=False)]
    crew.needs["writer"][1].description = "Shopify store domain (e.g. mystore.myshopify.com). More words"
    crew.level.write_text("A=1\n")
    _start(crew)
    return crew


LOOKS = "does not look like SHOPIFY_STORE_DOMAIN, which is: Shopify store domain (e.g. mystore.myshopify.com)"


def test_a_value_with_another_form_is_asked_for_again(shop, set_key, fake):  # noqa: F811
    status, _out, shown = set_key("mystore.example.com", "mystore.myshopify.com", "yes", "", words=("SHOPIFY_STORE_DOMAIN",))
    assert status == 0 and read(shop.level)["SHOPIFY_STORE_DOMAIN"] == "mystore.myshopify.com"
    assert f"  What you typed {LOOKS}. It was not tested.\n" in shown and "mystore.example.com" not in shown


def test_from_a_command_or_a_file_it_is_refused(shop, set_key, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"mystore.example.com\n")))
    status, out, _shown = set_key(words=("SHOPIFY_STORE_DOMAIN", "--stdin"))
    assert status == 2 and LOOKS in out and "nothing was changed" in out
    (tmp_path / "shop").write_text("mystore.example.com\n")
    status, out, _shown = set_key(words=("SHOPIFY_STORE_DOMAIN", "--file", str(tmp_path / "shop")))
    assert status == 2 and LOOKS in out and shop.level.read_text() == "A=1\n"


# --- by what each bot gets ----------------------------------------------------------------


def _bots(crew, service, needs, **bots) -> dict:  # noqa: F811
    """`credentials.declared_and_resolved` of these bots, each with its values."""
    return {bot: ([decl(name, f"mcp/{service}", secret=secret, instance=instance) for name, secret, instance in needs],
                  {name: Resolution(name, value, "fleet", None) for name, value in values.items()}) for bot, values in bots.items()}


def test_a_key_that_only_signs_is_not_said_to_be_sent(crew, set_key, fake, monkeypatch):  # noqa: F811
    crew.needs["writer"] = [decl("SNOWFLAKE_PRIVATE_KEY", "integration/snowflake"), decl("SNOWFLAKE_USER", "integration/snowflake"),
                            decl("SNOWFLAKE_ACCOUNT", "integration/snowflake", secret=False)]
    crew.level.write_text("SNOWFLAKE_PRIVATE_KEY=made-up\nSNOWFLAKE_USER=ann\nSNOWFLAKE_ACCOUNT=ab12345\n")
    _start(crew)
    asked = []
    monkeypatch.setattr(connector_changes, "ask", lambda targets: asked.extend(one for one in targets if one.pending))
    status, _out, shown = set_key("cd67890.eu-west-1", "", words=("SNOWFLAKE_ACCOUNT",))
    assert status == 0 and asked == []
    assert _addresses(shown) == ["writer signs in at cd67890.eu-west-1 (SNOWFLAKE_ACCOUNT) with the saved SNOWFLAKE_PRIVATE_KEY "
                                 "from its next start on. It was not tested there"]


def test_an_instance_has_an_address_of_its_own(crew):  # noqa: F811
    path = crew.paths.overlay_library / "mcp/acme.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"_env_contract": {"TOKEN": {"secret": True, "scope": "instance"}, "HOST": {"secret": False}},
                                "acme": {"type": "http", "url": "https://${HOST}/mcp"}}))
    needs = [(name, name.endswith("TOKEN"), "work" if "WORK" in name else None)
             for name in ("ACME_TOKEN", "ACME_HOST", "ACME_WORK_TOKEN", "ACME_WORK_HOST")]
    have = {"ACME_TOKEN": "a", "ACME_HOST": "one.example.com", "ACME_WORK_TOKEN": "b", "ACME_WORK_HOST": "two.example.com"}
    before = _bots(crew, "acme", needs, writer=have)
    after = _bots(crew, "acme", needs, writer={**have, "ACME_WORK_HOST": "three.example.com"})
    assert key_addresses.names(crew.paths, before) == {"ACME_HOST", "ACME_WORK_HOST"}
    assert key_addresses.elsewhere(crew.paths, before, after, lambda *_: False) == [
        ("writer", "ACME_WORK_TOKEN", (("ACME_WORK_HOST", "three.example.com"),), True, True, False)]
