"""`connector keys list` and `connector keys test` (#3401): where each key comes from, what its last test answered,
which running bots have another one, and the key check run by hand for one key or all.

The team, its level files, their resolver and the Plane are those of ``tests/fixtures/key_crew.py``. What a person
reads, and the names in ``--json``, are the contract. Every key is made up.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
import sys
from types import SimpleNamespace

import pytest

from claudlobby import credential_check, key_listing, key_problems
from claudlobby.config import TelegramConfig
from claudlobby.connector_changes import unreached
from claudlobby.credentials import DeclarationsUnreadable, Declared
from claudlobby.doctor import DoctorReport, check_credentials
from claudlobby.key_checks import SIGN_IN, FleetCheck, KeyResult
from tests.fixtures.fake_provider import decl, fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import BEFORE, FLEET, KEY, NEW_KEY, OLD_KEY
from tests.test_connector_keys import _events, _problem, _samples, crew, set_key  # noqa: F401 - fixtures

AT = datetime(2026, 12, 23, 9, 17, tzinfo=timezone.utc)
SET = f"claudlobby --fleet crew connector keys set {KEY}"


def _restart(bot: str) -> str:
    return f"claudlobby --fleet crew bot restart {bot}"


@pytest.fixture
def keys(crew, monkeypatch, capsys):  # noqa: F811
    """Run a command of the family: its status, and what it printed. ``person`` is one at a terminal."""
    from claudlobby.__main__ import main

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    def run(*words, person=True):
        monkeypatch.setattr(sys.stdout, "isatty", lambda: person)
        status = main(["--root", str(crew.root), "--fleet", FLEET, "connector", "keys", *words])
        out = capsys.readouterr()
        return status, out.out + out.err
    return run


@pytest.fixture
def listed(keys):
    """The rows of `list --json`, or its blocks as a person reads them, by key."""
    def run(*words, as_json=True, person=True):
        status, out = keys("list", *words, *(["--json"] if as_json else []), person=person)
        assert status == 0, out
        if as_json:
            return json.loads(out)["data"]
        return {block.partition(",")[0].partition("\n")[0]: block for block in out.rstrip("\n").split("\n\n")}
    return run


def _answer(crew, *rows, at=AT, whole=True):  # noqa: F811
    """A run of the key check that recorded these answers: (bot, key, level, result, detail)."""
    results = tuple(KeyResult(bot, key, "linear", level, result, detail) for bot, key, level, result, detail in rows)
    key_problems.report(SimpleNamespace(fleet=crew.fleet, paths=crew.paths), FleetCheck(results, None, 1, 0.1, whole), now=at)
    crew.told.clear()


def _works(crew, at=AT, level="fleet", **more):  # noqa: F811
    _answer(crew, *((bot, KEY, level, "works", "HTTP 200") for bot in ("tester", "writer")), at=at, **more)


# --- one key, as a person reads it -------------------------------------------


def test_a_key_is_one_block_with_its_place_its_last_test_and_its_bots(crew, listed):  # noqa: F811
    _works(crew)
    crew.level.write_text(BEFORE.replace(OLD_KEY, NEW_KEY))
    crew.started("writer")
    assert listed(as_json=False)[KEY] == f"""{KEY}, for linear
  From       the team: {crew.level}
  Value      ending in 7q9z
  Last test  works (2026-12-23 09:17 UTC)
  Used by    tester and writer
  Restart    tester runs with another value: {_restart('tester')}"""


def test_the_names_in_json_are_these(crew, listed):  # noqa: F811
    _works(crew)
    crew.started("tester", **{KEY: "made-up-other"})
    found = listed()
    assert found["keys"] == [{
        "key": KEY, "used_for": ["linear"], "level": "fleet", "file": str(crew.level), "set": True, "instead": None,
        "test": {"state": "works", "result": "works", "detail": "HTTP 200", "at": AT.isoformat(), "tested_with": None},
        "bots": [{"bot": "tester", "runs_with": "another", "stopping": False, "restart": _restart("tester")},
                 {"bot": "writer", "runs_with": "current", "stopping": False, "restart": None}]}]
    assert set(found) == {"fleet", "keys", "sign_ins", "unread", "record_unusable"}


@pytest.mark.parametrize("how", ["pipe", "json", "bot"])
def test_no_part_of_a_key_leaves_a_persons_terminal(crew, keys, monkeypatch, how):  # noqa: F811
    crew.level.write_text(BEFORE.replace(OLD_KEY, NEW_KEY))
    if how == "bot":
        monkeypatch.setenv("BOT_ID", "writer")
    status, out = keys("list", *(["--json"] if how == "json" else []), person=how != "pipe")
    assert status == 0 and KEY in out
    assert NEW_KEY[-4:] not in out and OLD_KEY[-4:] not in out and str(len(NEW_KEY)) not in out
    if how != "json":
        assert "  Value      set\n" in out


def test_a_short_value_says_only_that_it_is_set(crew, listed):  # noqa: F811
    crew.level.write_text(f"{KEY}=short-7q9z\n")
    assert "  Value      set\n" in listed(as_json=False)[KEY] and "7q9z" not in str(listed(as_json=False))


# --- where a value comes from ------------------------------------------------


def _give(crew, level: str) -> tuple[str, str]:  # noqa: F811
    """Give ``writer`` a Linear key at ``level``: the file that has it, and the words for the place."""
    folder, fleet_yaml = crew.paths.bot_runtime("writer"), crew.paths.fleet_yaml
    crew.level.write_text("")
    line = f"{KEY}={NEW_KEY}\n"
    if level in ("host", "root", "fleet", "bot"):
        path, words = {"host": (crew.home / ".env", "this computer"), "root": (crew.root / ".env", "this installation"),
                       "fleet": (crew.level, "the team"), "bot": (folder / ".env", "writer itself")}[level]
        path.write_text(line)
    elif level == "env":
        crew.fleet.bots["writer"].env[KEY] = NEW_KEY
        path, words = fleet_yaml, f"the env: of writer in {fleet_yaml}"
        (folder / "bot.conf").write_text(line)
    elif level == "secret_files":
        crew.fleet.bots["writer"].secret_files[KEY] = "secrets/linear"
        path, words = fleet_yaml, f"the secret_files: of writer, or of defaults:, in {fleet_yaml}"
        (folder / "bot.conf").write_text(f"{KEY}={crew.paths.fleet_config_dir}/secrets/linear\n")
    else:
        path, words = folder / ".claude/settings.json", "a Claude settings file"
        path.parent.mkdir()
        path.write_text(json.dumps({"env": {KEY: NEW_KEY}}))
    crew.started("writer")
    return str(path), words if path == fleet_yaml else f"{words}: {path}"


@pytest.mark.parametrize("level", ["host", "root", "fleet", "bot", "env", "secret_files", "settings"])
def test_a_value_is_found_at_each_place(crew, listed, level):  # noqa: F811
    file, words = _give(crew, level)
    found = listed("--bot", "writer")
    row, = found["keys"]
    assert (row["level"], row["file"], row["set"]) == (level, file, True)
    # Claude puts a value of its settings over the session's, which so shows nothing of what a connector gets.
    assert row["bots"][0]["runs_with"] == ("not_known" if level == "settings" else "current")
    block = listed("--bot", "writer", as_json=False)[KEY]
    assert f"  From       {words}\n" in block
    assert ("  Value      the path of a file\n" if level == "secret_files" else "  Value      ending in 7q9z\n") in block
    assert ("Not known  whether writer runs with it: Claude reads that file itself" in block) == (level == "settings")


def test_a_telegram_channel_has_its_token_in_its_own_folder(crew, listed):  # noqa: F811
    lead = crew.fleet.bots["lead"]
    lead.channels, lead.telegram = ["telegram"], TelegramConfig(handle="lead_bot")
    folder = crew.home / ".claude/channels/telegram-lead_bot"
    folder.mkdir(parents=True)
    # With no token anywhere the place to put it is named, since `set` keeps none for a channel.
    row = listed("--bot", "lead")["keys"][0]
    assert (row["key"], row["level"], row["set"], row["test"]) == ("TELEGRAM_BOT_TOKEN", "channel", False, None)
    assert listed("--bot", "lead", as_json=False)["TELEGRAM_BOT_TOKEN"].splitlines()[1:] == [
        f"  Not set    to set it: put it in {folder}/.env as TELEGRAM_BOT_TOKEN. lead reads it when it next starts", "  Used by    lead"]
    (folder / ".env").write_text("TELEGRAM_BOT_TOKEN=made-up-token-7q9z\n")
    row = listed("--bot", "lead")["keys"][0]
    assert (row["used_for"], row["file"], row["set"]) == (["Telegram"], str(folder / ".env"), True)
    assert row["bots"][0]["runs_with"] == "not_known" and row["bots"][0]["restart"] is None
    assert "its Telegram channel read that file when it started" in listed("--bot", "lead", as_json=False)["TELEGRAM_BOT_TOKEN"]
    (folder / ".env").write_bytes(b"\xff")
    assert listed("--bot", "lead")["keys"][0]["set"] is None


def test_one_name_with_two_values_is_two_rows(crew, listed):  # noqa: F811
    (crew.paths.bot_runtime("writer") / ".env").write_text(f"{KEY}=made-up-writers-own\n")
    crew.started("writer")

    def rows():
        return [(row["level"], [(bot["bot"], bot["runs_with"]) for bot in row["bots"]]) for row in listed()["keys"]]

    assert rows() == [("fleet", [("tester", "current")]), ("bot", [("writer", "current")])]
    # Two bots that each have a value of their own in the one fleet.yaml do not share a row either.
    for name in ("tester", "writer"):
        crew.fleet.bots[name].env[KEY] = f"made-up-for-{name}"
        (crew.paths.bot_runtime(name) / "bot.conf").write_text(f"{KEY}=made-up-for-{name}\n")
        crew.started(name)
    assert rows() == [("env", [("tester", "current")]), ("env", [("writer", "current")])]


@pytest.mark.parametrize("place", ["bot", "env", "settings"])
def test_an_empty_line_of_a_bots_own_hides_the_teams_value(crew, listed, place):  # noqa: F811
    folder = crew.paths.bot_runtime("writer")
    if place == "bot":
        (folder / ".env").write_text(f"{KEY}=\n")
    elif place == "env":
        crew.fleet.bots["writer"].env[KEY] = ""
        (folder / "bot.conf").write_text(f"{KEY}=''\n")
    else:
        (folder / ".claude").mkdir()
        (folder / ".claude/settings.json").write_text(json.dumps({"env": {KEY: ""}}))
    crew.started("writer")
    rows = listed()["keys"]
    assert [(row["level"], row["set"], [bot["bot"] for bot in row["bots"]]) for row in rows] == [
        ("fleet", True, ["tester"]), (place, False, ["writer"])]
    assert rows[1]["test"] is None and rows[1]["bots"][0]["restart"] is None
    block = listed("--bot", "writer", as_json=False)[KEY]
    assert "  Not set    an empty line in " in block and " hides the value of the team. Delete that line" in block
    assert block.splitlines()[1].endswith(". writer reads that value when it next starts")
    assert ("claudlobby host update apply" in block) == (place == "env") and SET not in block


def test_an_empty_line_of_a_bots_own_that_hides_nothing(crew, listed):  # noqa: F811
    crew.level.write_text("")
    own = crew.paths.bot_runtime("writer") / ".env"
    own.write_text(f"{KEY}=\n")
    crew.started("writer")
    assert listed("--bot", "writer", as_json=False)[KEY].splitlines()[1] == (
        f"  Not set    an empty line in {own} gives it no value. Delete that line, then set it for the team: {SET}")


def test_a_key_that_nothing_sets_names_the_command_that_does(crew, listed):  # noqa: F811
    crew.level.write_text("")
    for name in ("tester", "writer"):
        crew.started(name)
    assert listed(as_json=False)[KEY] == f"""{KEY}, for linear
  Not set    to set it: {SET}
  Used by    tester and writer"""
    row, = listed()["keys"]
    assert (row["level"], row["file"], row["set"], row["test"]) == ("", None, False, None)
    # An empty line of the team's is one that the command replaces.
    crew.level.write_text(f"{KEY}=\n")
    assert f"  Not set    an empty line in {crew.level} gives it no value. To set it: {SET}\n" in listed(as_json=False)[KEY]
    # A bot that still has one is said to, and offered no restart, which would take it away.
    crew.started("writer", **{KEY: OLD_KEY})
    block = listed(as_json=False)[KEY]
    assert "  Still has  writer runs with a value that nothing gives it any more" in block and "bot restart" not in block
    assert listed()["keys"][0]["bots"][1] == {"bot": "writer", "runs_with": "another", "stopping": False, "restart": None}


def test_a_value_that_a_shell_may_read_otherwise_is_not_said_to_be_the_running_one(crew, listed):  # noqa: F811
    crew.level.write_text(f'{KEY}="$ANOTHER_NAME_7q9z"\n')
    crew.started("writer", **{KEY: "made-up-value"})
    crew.started("tester", **{KEY: ""})
    block = listed(as_json=False)[KEY]
    assert "  Value      set\n" in block and "bot restart" not in block
    assert f"  Not known  whether tester and writer run with it: {KEY} names another value or a shell expansion" in block
    # Nor is a key missing when a line may set it that is not read here.
    crew.level.write_text(f"true; {KEY}={NEW_KEY}\n")
    assert listed()["keys"][0]["set"] is None
    assert "  Value      not known: a line in" in listed(as_json=False)[KEY]


def test_a_path_that_begins_at_home_is_the_one_a_bot_runs_with(crew, listed):  # noqa: F811
    crew.needs["writer"] = [decl("ACME_KEY_PATH", "mcp/acme")]
    crew.level.write_text("ACME_KEY_PATH=$HOME/acme.pem\n")
    crew.started("writer", ACME_KEY_PATH=str(crew.home / "acme.pem"))
    assert listed("--bot", "writer")["keys"][0]["bots"][0]["runs_with"] == "current"
    assert "  Value      the path of a file\n" in listed("--bot", "writer", as_json=False)["ACME_KEY_PATH"]


@pytest.mark.parametrize("origin, label", [
    ("mcp/linear", "linear"), ("integration/linear", "linear"), ("tool/report", "the tool report"),
    ("project/site", "project site"), ("git_credentials/acme", "git pushes to acme"), ("telegram/writer", "Telegram")])
def test_a_key_is_for_what_declares_it(origin, label):
    assert key_listing._used_for(KEY, [decl(KEY, origin), decl("OTHER", "mcp/else")], ()) == {label}


# --- what the running bots have ----------------------------------------------


@pytest.mark.parametrize("state, runs_with, said", [
    ("another", "another", f"  Restart    writer runs with another value: {_restart('writer')}"),
    ("none", "none", f"  Restart    writer runs without it: {_restart('writer')}"),
    ("stopping", "another", "  Stopping   writer runs with another value and is stopping: it gets this value when it next starts"),
    ("stopped", "not_running", "  Stopped    writer is not running, and gets it when started"),
    ("no rows", "not_known", "  Not known  what tester and writer run with could not be seen"),
    ("no process", "not_known", "  Not known  what writer runs with could not be seen"),
    ("not Claude yet", "not_known", "  Not known  what writer runs with could not be seen"),
    ("restarts meanwhile", "not_known", "  Not known  what writer runs with could not be seen"),
])
def test_a_bot_without_this_value_is_named_with_what_is_known(crew, listed, monkeypatch, state, runs_with, said):  # noqa: F811
    crew.level.write_text(BEFORE.replace(OLD_KEY, NEW_KEY))
    for name in ("tester", "writer"):
        crew.started(name)
    if state in ("another", "stopping"):
        crew.started("writer", **{KEY: OLD_KEY})
    if state == "none":
        crew.started("writer", **{KEY: ""})
    elif state == "stopping":
        crew.stop("writer")
    elif state == "stopped":
        crew.down("writer")
    elif state == "no rows":
        crew.sessions.clear()
    elif state == "no process":
        crew.sessions[FLEET, "writer"] = "unknown"
        crew.process.pop((FLEET, "writer"))
    elif state == "not Claude yet":
        crew.unseen("writer")
    elif state == "restarts meanwhile":
        plan = key_listing.plan_fleet
        monkeypatch.setattr(key_listing, "plan_fleet", lambda *a, **k: (crew.started("writer"), plan(*a, **k))[1])
    writer = next(bot for bot in listed()["keys"][0]["bots"] if bot["bot"] == "writer")
    assert writer == {"bot": "writer", "runs_with": runs_with, "stopping": state == "stopping",
                      "restart": _restart("writer") if state in ("another", "none") else None}
    block = listed(as_json=False)[KEY]
    assert block.splitlines()[-1] == said and block.count("Restart") == (state in ("another", "none"))


def test_a_look_is_at_this_team_alone(crew, listed, monkeypatch):  # noqa: F811
    from claudlobby import connector_changes

    asked, sessions = [], connector_changes._sessions
    monkeypatch.setattr(connector_changes, "_sessions", lambda *scope: (asked.append(scope), sessions(*scope))[1])
    crew.another_team("neighbour")
    crew.started("neighbour", "others", **{KEY: "made-up-other"})
    assert "neighbour" not in json.dumps(listed()) and asked == [(crew.root, FLEET)]


# --- the last test -----------------------------------------------------------


@pytest.mark.parametrize("result, detail, state, said", [
    ("works", "HTTP 200", "works", "works"),
    ("rejected", "HTTP 401", "failing", "the provider refuses it: HTTP 401"),
    ("lacks_permission", "HTTP 403", "failing", "valid, but it may not do what the bots need: HTTP 403"),
    ("no_answer", "a timeout", "unverified",
     "not known: the provider gave no answer, which says nothing about the key: a timeout"),
])
def test_the_last_answer_is_told_with_its_time(crew, listed, result, detail, state, said):  # noqa: F811
    _answer(crew, *((bot, KEY, "fleet", result, detail) for bot in ("tester", "writer")))
    assert f"  Last test  {said} (2026-12-23 09:17 UTC)\n" in listed(as_json=False)[KEY]
    test = listed()["keys"][0]["test"]
    assert (test["state"], test["result"], test["detail"], test["at"]) == (state, result, detail, AT.isoformat())


def test_an_answer_since_the_last_whole_run_has_its_own_time(crew, listed):  # noqa: F811
    crew.needs["lead"] = [decl("RAILWAY_TOKEN", "mcp/railway")]
    _answer(crew, ("lead", "RAILWAY_TOKEN", "", "missing", "no level sets RAILWAY_TOKEN"),
            *((bot, KEY, "fleet", "rejected", "HTTP 401") for bot in ("tester", "writer")))
    _works(crew, at=AT + timedelta(hours=2), whole=False)
    assert "works (2026-12-23 11:17 UTC)" in listed(as_json=False)[KEY]
    run = key_problems.last_run(crew.root, FLEET)
    assert run.at == AT == run.times["lead", "RAILWAY_TOKEN"] and run.times["writer", KEY] == AT + timedelta(hours=2)


def test_a_bot_that_the_key_fails_for_is_the_answer(crew, listed):  # noqa: F811
    _answer(crew, ("tester", KEY, "fleet", "works", "HTTP 200"), ("writer", KEY, "fleet", "rejected", "HTTP 401"))
    assert listed()["keys"][0]["test"]["state"] == "failing"
    # Also of two keys that are tested with one value.
    for name in ("tester", "writer"):
        crew.needs[name] = [decl("TOKEN", "mcp/example"), decl("PROJECT", "mcp/example", secret=False)]
    crew.level.write_text("TOKEN=made-up-example-token\nPROJECT=demo\n")
    (crew.paths.bot_runtime("writer") / ".env").write_text("TOKEN=made-up-writers-own\n")
    _answer(crew, ("tester", "TOKEN", "fleet", "works", "HTTP 200"), ("writer", "TOKEN", "bot", "rejected", "HTTP 401"))
    assert [(row["key"], row["level"], row["test"]["state"]) for row in listed()["keys"]] == [
        ("PROJECT", "fleet", "failing"), ("TOKEN", "fleet", "works"), ("TOKEN", "bot", "failing")]


def test_never_tested_not_checked_and_tested_elsewhere_are_three_answers(crew, listed):  # noqa: F811
    crew.needs["lead"] = [decl("ACME_TOKEN", "mcp/acme")]
    crew.level.write_text(f"{BEFORE}ACME_TOKEN=made-up-acme-token\n")
    found = listed(as_json=False)
    assert "  Last test  never tested\n" in found[KEY]
    assert "  Last test  not checked: nothing tests this value\n" in found["ACME_TOKEN"]
    _works(crew, level="root")  # and since then the team has got one of its own
    assert ("  Last test  not tested yet: the last test was of a value from another place\n"
            in listed(as_json=False)[KEY])
    assert [(row["key"], row["test"]["state"]) for row in listed()["keys"]] == [
        ("ACME_TOKEN", "not_checked"), (KEY, "never_tested")]
    _give(crew, "settings")
    assert "not checked: the key check does not read a Claude settings file" in listed("--bot", "writer", as_json=False)[KEY]


@pytest.mark.parametrize("declared", [True, False])
def test_a_value_is_told_the_test_of_the_key_that_uses_it(crew, listed, declared):  # noqa: F811
    """Also one that no bot declares and only that test reads."""
    crew.needs["writer"] = [decl("TOKEN", "mcp/example"), *([decl("PROJECT", "mcp/example", secret=False)] * declared)]
    crew.level.write_text("TOKEN=made-up-example-token\nPROJECT=demo\n")
    crew.started("writer")
    _answer(crew, ("writer", "TOKEN", "fleet", "rejected", "HTTP 401"))
    found = listed("--bot", "writer", as_json=False)
    assert "  Last test  the provider refuses it: HTTP 401 (" in found["TOKEN"]
    assert "  Last test  TOKEN, which is tested with it, the provider refuses it: HTTP 401 (" in found["PROJECT"]
    assert found["PROJECT"].startswith("PROJECT, for example\n")
    assert [row["test"]["tested_with"] for row in listed("--bot", "writer")["keys"]] == ["TOKEN", None]


def test_a_plane_that_cannot_be_read_leaves_the_rest(crew, listed):  # noqa: F811
    _works(crew)
    for path in (crew.root / "state/plane").glob("*.db*"):
        path.write_bytes(b"not a database")
    found, screen = listed(), listed(as_json=False)
    assert found["record_unusable"] and found["keys"][0]["test"]["state"] == "not_known"
    assert found["keys"][0]["bots"][1]["runs_with"] == "current"
    assert "  Last test  not known\n" in screen[KEY] and "The last tests cannot be read: " in next(iter(screen.values()))


# --- the whole list ----------------------------------------------------------


def test_the_keys_come_sorted_by_name_and_the_sign_ins_last(crew, listed):  # noqa: F811
    crew.needs["lead"] = [decl("ZETA_TOKEN", "mcp/zeta"), decl("ACME_TOKEN", "mcp/acme")]
    assert list(listed(as_json=False)) == ["The keys of crew", "ACME_TOKEN", KEY, "ZETA_TOKEN", "Claude's sign-in"]


def test_one_bot_alone(crew, listed, keys):  # noqa: F811
    crew.needs["lead"] = [decl("ACME_TOKEN", "mcp/acme")]
    found = listed("--bot", "writer")
    assert [(row["key"], [bot["bot"] for bot in row["bots"]]) for row in found["keys"]] == [(KEY, ["writer"])]
    assert [one["bots"] for one in found["sign_ins"]] == [["writer"]]
    assert "The keys of writer, a bot of crew" in listed("--bot", "writer", as_json=False).values()
    status, out = keys("list", "--bot", "nobody")
    assert status != 0 and out == "crew has no bot by that name\nits bots are lead, tester, writer\n"


def test_a_team_with_no_key_says_so(crew, listed):  # noqa: F811
    crew.needs = {name: [] for name in crew.needs}
    assert listed()["keys"] == []
    assert list(listed(as_json=False)) == ["No bot of crew uses a key.", "Claude's sign-in"]
    assert "writer uses no key." in listed("--bot", "writer", as_json=False)


def test_a_tool_that_cannot_be_read_is_named_and_the_rest_listed(crew, listed):  # noqa: F811
    crew.needs["writer"] = Declared(crew.needs["writer"])
    crew.needs["writer"].unread["report"] = "tool 'report' not in any library/tools/"
    found, screen = listed(), listed(as_json=False)
    assert [row["key"] for row in found["keys"]] == [KEY]
    assert found["unread"] == [{"bot": "writer", "tool": "report", "problem": "tool 'report' not in any library/tools/"}]
    assert ("The keys that writer's tool report reads are not listed, because it cannot be read: "
            "tool 'report' not in any library/tools/") in screen.values()


def test_declarations_that_cannot_be_read_refuse_the_list(crew, keys, monkeypatch):  # noqa: F811
    def broken(*_args, **_kwargs):
        raise DeclarationsUnreadable("writer", ValueError("made up"))

    monkeypatch.setattr("claudlobby.credentials.declared_by_bot", broken)
    status, out = keys("list")
    assert status != 0 and out.startswith("which keys the bots use cannot be told: ") and KEY not in out


def test_a_bot_lists_the_keys_of_its_own_team_alone(crew, keys, monkeypatch):  # noqa: F811
    crew.another_team("neighbour")
    monkeypatch.setattr(key_listing, "resolve_operation_scope", lambda **_k: (crew.contexts[0], crew.contexts[1]))
    status, out = keys("list")
    assert status != 0 and out == "a bot can list the keys of its own fleet only\n"
    monkeypatch.setattr(key_listing, "resolve_operation_scope", lambda **_k: (crew.contexts[0], crew.contexts[0]))
    assert keys("list")[0] == 0


def test_a_key_with_another_in_its_place_is_not_asked_for(crew, listed):  # noqa: F811
    crew.needs["writer"] = [decl(name, "mcp/snowflake") for name in ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY")]
    crew.level.write_text("SNOWFLAKE_PRIVATE_KEY=made-up-private-key\n")
    crew.started("writer")
    block = listed("--bot", "writer", as_json=False)["SNOWFLAKE_PRIVATE_KEY_PATH"]
    assert "  Not set    not needed: writer has SNOWFLAKE_PRIVATE_KEY in its place\n" in block


def test_listing_asks_no_provider_and_writes_nothing(crew, listed, fake):  # noqa: F811
    _works(crew)
    listed()  # what a first read of the Plane leaves beside it
    fake.seen.clear()

    def written() -> dict:  # but for the file that SQLite's readers share, which each of them opens
        return {str(path): path.stat().st_mtime_ns for path in crew.root.parent.rglob("*") if path.name != "plane.db-shm"}

    before, samples = written(), _samples(crew)
    listed()
    after = written()
    assert [path for path in {**before, **after} if before.get(path) != after.get(path)] == []
    assert _samples(crew) == samples and fake.seen == [] and crew.told == [] and crew.restarts == []


# --- the sign-ins ------------------------------------------------------------


def _claude(listed, *words) -> list[str]:
    return listed(*words, as_json=False)["Claude's sign-in"].splitlines()[1:]


def test_claudes_sign_in_is_the_account_of_the_bots(crew, listed, monkeypatch):  # noqa: F811
    usual = crew.home / ".claude"
    assert _claude(listed) == [f"  From       the account in {usual}", "  State      no refusal by Claude is on record",
                               "  Used by    lead, tester and writer", "  Sign in    claude auth login"]
    # A person whose own Claude uses another account would sign that one in.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(crew.home / "mine"))
    assert _claude(listed)[3:] == ["  Sign in    env -u CLAUDE_CONFIG_DIR claude auth login",
                                   f"             that is not the account claude uses in this terminal, which is in {crew.home}/mine"]
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    crew.fleet.accounts = {"work": str(crew.home / ".claude-work")}
    crew.fleet.bots["writer"].account = "work"
    found = listed()["sign_ins"]
    assert [(one["service"], one["level"], one["file"], one["key"], one["bots"]) for one in found] == [
        ("claude", "account", str(usual), None, ["lead", "tester"]),
        ("claude", "account", f"{crew.home}/.claude-work", None, ["writer"])]
    assert _claude(listed, "--bot", "writer")[3:] == [
        f"  Sign in    CLAUDE_CONFIG_DIR={crew.home}/.claude-work claude auth login",
        f"             that is not the account claude uses in this terminal, which is in {usual}"]
    # A bot that is given the usual folder signs in apart from one that is given none.
    crew.fleet.accounts = {"work": str(usual)}
    assert [one["to_sign_in"] for one in listed()["sign_ins"]] == [
        "claude auth login", f"CLAUDE_CONFIG_DIR={usual} claude auth login"]


def test_claude_that_refuses_a_bot_is_said_with_since_when(crew, listed):  # noqa: F811
    since = int(datetime(2026, 12, 22, 8, 5, tzinfo=timezone.utc).timestamp())
    (crew.paths.bot_runtime("writer") / "data/.signed-out").write_text(f"{since}\n{since - 60}\n")
    assert "  State      Claude refuses it for writer, since 2026-12-22 08:05 UTC" in _claude(listed)
    assert listed()["sign_ins"][0]["refused"] == [{"bot": "writer", "since": "2026-12-22T08:05:00Z"}]


@pytest.mark.parametrize("name, level, page, how", [
    ("CLAUDE_CODE_OAUTH_TOKEN", "root", False, "run `claude setup-token` and put what it prints in the line for "),
    ("CLAUDE_CODE_OAUTH_TOKEN", "root", True, "on this computer's setup page, when it offers a new sign-in; or run `claude "),
    ("CLAUDE_CODE_OAUTH_TOKEN", "fleet", True, "run `claude setup-token` and put what it prints in the line for "),
    ("ANTHROPIC_API_KEY", "root", True, "make a new one in the Claude Console and put it in the line for "),
])
def test_a_sign_in_that_is_a_variable_wins_over_the_account(crew, listed, monkeypatch, name, level, page, how):  # noqa: F811
    monkeypatch.setattr(key_listing, "_page_signs_in", lambda _paths: page)
    path = {"root": crew.root / ".env", "fleet": crew.level}[level]
    path.write_text(f"{name}=made-up-sign-in-7q9z\n")
    lines = _claude(listed)
    assert lines[0] == f"  From       {name}, from {'this installation' if level == 'root' else 'the team'}: {path}"
    assert lines[3].startswith(f"  Sign in    {how}") and str(path) in lines[3] and "claude auth login" not in lines[3]
    assert "7q9z" not in "".join(lines) + json.dumps(listed())
    assert listed()["sign_ins"][0]["key"] == name


def test_a_sign_in_that_a_line_may_set_unseen_is_not_known(crew, listed):  # noqa: F811
    crew.level.write_text(f"{BEFORE}. ./more.env\n")
    lines = _claude(listed)
    assert lines[0].startswith(f"  From       not known: a line in {crew.level} may set ANTHROPIC_AUTH_TOKEN")
    assert not any("Sign in" in line for line in lines) and listed()["sign_ins"][0]["to_sign_in"] is None


def test_a_sign_in_in_fleet_yaml_has_to_be_applied(crew, listed):  # noqa: F811
    crew.fleet.bots["writer"].env["CLAUDE_CODE_OAUTH_TOKEN"] = "made-up-sign-in"
    assert "and apply that with `claudlobby host update apply`" in _claude(listed, "--bot", "writer")[3]


def test_the_setup_page_is_named_only_where_it_can_sign_in(crew, monkeypatch):  # noqa: F811
    monkeypatch.setattr("claudlobby.plane.owner_setup._linux", lambda: True)
    monkeypatch.setattr("claudlobby.plane.owner_source.start_state", lambda *_a: "started")
    assert key_listing._page_signs_in(crew.paths)
    monkeypatch.setattr("claudlobby.plane.owner_source.start_state", lambda *_a: "other")
    assert not key_listing._page_signs_in(crew.paths)
    monkeypatch.setattr("claudlobby.plane.owner_source.start_state", lambda *_a: "started")
    monkeypatch.setattr("claudlobby.plane.owner_setup._linux", lambda: False)
    assert not key_listing._page_signs_in(crew.paths)


def test_githubs_sign_in_comes_before_claudes(crew, listed):  # noqa: F811
    crew.gh = "/usr/bin/false"
    crew.fleet.bots["writer"].projects = [SimpleNamespace(github="acme/site", name="site")]
    assert listed(as_json=False)["This computer's GitHub sign-in"].splitlines()[1:] == [
        "  Last test  never tested", "  Used by    writer", "  Sign in    gh auth login"]
    _answer(crew, ("writer", SIGN_IN, "computer", "missing", "gh is signed out on this computer"))
    found = listed()["sign_ins"]
    assert [one["service"] for one in found] == ["github", "claude"]
    assert (found[0]["test"]["state"], found[0]["to_sign_in"]) == ("failing", "gh auth login")


# --- connector keys test -----------------------------------------------------


@pytest.fixture
def two(crew):  # noqa: F811
    """A second key, of ``lead``, which its provider refuses."""
    crew.needs["lead"] = [decl("RAILWAY_TOKEN", "mcp/railway")]
    crew.level.write_text(f"{BEFORE}RAILWAY_TOKEN=made-up-railway-token\n")
    return crew


@pytest.fixture
def refused(fake):  # noqa: F811
    fake.on("POST", "/railway/graphql", 200, {"errors": [{"message": "Not Authorized"}]})
    fake.page("/railwaystatus", "railway-operational")
    return fake


def test_with_no_name_it_is_the_whole_key_check(two, keys, refused, monkeypatch):
    asked, check = [], credential_check.check_credentials
    monkeypatch.setattr(credential_check, "check_credentials", lambda **given: (asked.append(given["name"]), check(**given))[1])
    status, out = keys("test")
    assert status == 4 and asked == [None]  # a key fails, as for `host credentials check`
    assert refused.count("/linear/viewer") == refused.count("/railway/graphql") == 1
    assert out.startswith(f"The keys of crew, tested now\n\n{KEY}\n  From       the team\n  Test       works\n"
                          "  Used by    tester and writer\n\nRAILWAY_TOKEN\n")
    assert "  To fix     a person runs `claudlobby --fleet crew connector keys set RAILWAY_TOKEN`" in out
    assert "This is a new problem: RAILWAY_TOKEN (fleet)." in out and "1 key problem(s) in crew" in out
    assert not re.search(r"key_problem|episode|group|tier|rung", out)
    assert _events(two, "key_problem_opened")[0][1]["key"] == "RAILWAY_TOKEN"


def test_with_a_name_it_is_that_key_alone_and_its_problem_ends(two, keys, refused, listed):
    _problem(two)
    status, out = keys("test", KEY)
    assert status == 0 and refused.count("/linear/viewer") == 1 and refused.count("/railway/graphql") == 0
    assert out == (f"{KEY}\n  From       the team\n  Test       works\n  Used by    tester and writer\n\n"
                   f"The problem with {KEY} (fleet) has ended. Its bots and the manager get a message.\n")
    assert _events(two, "key_problem_recovered")[0][1]["problem"] == f"{KEY}@fleet"
    assert {row["key"]: row["test"]["state"] for row in listed()["keys"]} == {KEY: "works", "RAILWAY_TOKEN": "never_tested"}


def _doctor(crew) -> tuple[str, str]:  # noqa: F811
    """What `host doctor` says of the keys: its status, and its words with each time as T and its age as N."""
    report = DoctorReport()
    check_credentials(crew.fleet, crew.paths, report)
    (row,) = report.checks
    return row.status, re.sub(r"\d{4}-\d\d-\d\d \d\d:\d\d UTC \(\d+\w+ ago\)", "T (N ago)", row.detail)


NOW = "`claudlobby --fleet crew host doctor --live` checks now"


def test_a_saved_key_was_tested_also_before_any_whole_check(crew, set_key, listed):  # noqa: F811
    assert _doctor(crew) == ("warn", f"no key answer is recorded for this fleet: the hourly creds-check job records one; {NOW}")
    assert set_key(NEW_KEY, "yes", "")[0] == 0
    assert "  Last test  works (" in listed(as_json=False)[KEY]
    assert _doctor(crew) == ("pass", "recorded T (N ago): 1 work, 0 without a check")


def test_one_key_of_two_tested_alone_before_any_whole_check(two, keys, refused, listed):
    assert keys("test", KEY)[0] == 0
    assert {row["key"]: row["test"]["state"] for row in listed()["keys"]} == {KEY: "works", "RAILWAY_TOKEN": "never_tested"}
    assert _doctor(two) == ("warn", "recorded T (N ago): 1 work, 0 without a check; 1 not in this record: RAILWAY_TOKEN "
                                    f"(for lead); {NOW}, `host credentials check` checks and records")
    assert keys("test", "RAILWAY_TOKEN")[0] == 4
    assert {row["key"]: row["test"]["state"] for row in listed()["keys"]} == {KEY: "works", "RAILWAY_TOKEN": "failing"}
    status, said = _doctor(two)
    assert status == "fail" and said.startswith("recorded T (N ago): 1 failing: RAILWAY_TOKEN (fleet): rejected, ")
    assert said.endswith(" [lead]; 1 work, 0 without a check")


def test_a_failing_key_ends_it_non_zero(crew, keys):  # noqa: F811
    crew.level.write_text(f"{KEY}=made-up-refused-key\n")
    status, out = keys("test", KEY)
    assert status == 4 and "  Test       the provider refuses it: " in out and "made-up-refused-key" not in out
    status, out = keys("test", KEY, "--json")
    found = json.loads(out)
    assert status == 4 and found["data"]["failing"] == 1 and found["command"] == "connector.keys.test"


def test_a_value_is_tested_with_the_key_that_uses_it(crew, keys, fake):  # noqa: F811
    crew.needs["writer"] = [decl("TOKEN", "mcp/example"), decl("PROJECT", "mcp/example", secret=False)]
    crew.level.write_text("TOKEN=made-up-example-token\nPROJECT=demo\n")
    fake.on("GET", "/example/projects/demo", body={})
    status, out = keys("test", "PROJECT")
    assert status == 0 and out.startswith("TOKEN\n") and fake.count("/example/projects/demo") == 1


def test_a_name_no_bot_uses_is_refused_with_the_names_they_use(two, keys, refused):
    status, out = keys("test", "NOBODYS_KEY")
    assert status != 0 and "NOBODYS_KEY" not in out and refused.seen == []
    assert out.startswith("no bot of crew reads a key by that name, so nothing was tested\n"
                          f"its bots read {KEY}, RAILWAY_TOKEN. ")
    two.needs["writer"] = Declared(two.needs["writer"])
    two.needs["writer"].unread["report"] = "made up"
    assert "Which keys these tools read cannot be told: report" in keys("test", "NOBODYS_KEY")[1]


def test_a_telegram_bots_own_token_can_be_tested(crew, keys, fake):  # noqa: F811
    lead = crew.fleet.bots["lead"]
    lead.channels, lead.telegram = ["telegram"], TelegramConfig(handle="lead_bot")
    folder = crew.home / ".claude/channels/telegram-lead_bot"
    folder.mkdir(parents=True)
    (folder / ".env").write_text("TELEGRAM_BOT_TOKEN=made-up-token-7q9z\n")
    fake.on("GET", "/tg/.*", body={"ok": True, "result": {"username": "lead_bot"}})
    fake.on("POST", "/tg/.*", body={"ok": True, "result": {"username": "lead_bot"}})
    status, out = keys("test", "TELEGRAM_BOT_TOKEN")
    assert status == 0 and "  From       the Telegram channel of lead\n  Test       works\n" in out
    assert "its bots read LINEAR_API_KEY, TELEGRAM_BOT_TOKEN. " in keys("test", "NOBODYS_KEY")[1]


def test_a_key_that_nothing_tests_says_so(crew, keys):  # noqa: F811
    crew.needs["lead"] = [decl("ACME_TOKEN", "mcp/acme"), decl("ACME_REGION", "mcp/acme", secret=False)]
    crew.level.write_text("ACME_TOKEN=made-up-acme-token\nACME_REGION=west\n")
    assert "  Test       not checked: nothing tests this value\n" in keys("test", "ACME_TOKEN")[1]
    assert keys("test", "ACME_REGION")[1] == "ACME_REGION: not checked, because nothing tests this value.\n"


def test_an_answer_that_was_not_recorded_says_so(crew, keys, monkeypatch):  # noqa: F811
    for path in (crew.root / "state/plane").glob("*.db*"):
        path.write_bytes(b"not a database")
    status, out = keys("test", KEY)
    assert "  Test       works\n" in out and "The answers were not recorded: " in out
    assert "So no problem was opened or ended." in out


def test_a_message_that_did_not_arrive_is_told_without_the_lines_of_a_log(two, keys, refused, monkeypatch):
    def notify(_context, _check, event, _text):
        print("for a job's log", file=sys.stderr)
        return f"{event}: manager failed, telegram unconfigured"

    monkeypatch.setattr(key_problems, "_notify", notify)
    _status, out = keys("test")
    assert "A message about a key did not reach the manager.\n" in out and "job's log" not in out


def test_whom_a_message_did_not_reach_is_read_from_its_carriers():
    sent = ("key_problem_opened: manager failed, telegram failed", "writer: submitted", "tester: not sent (OSError)",
            "lead: failed", "key_problem_recovered: manager submitted, telegram unconfigured")
    assert unreached(sent, "lead") == ["lead", "the Telegram chat", "tester", "lead"]


def test_a_seed_has_no_keys(crew, capsys):  # noqa: F811
    from claudlobby.__main__ import main

    for words in (["list"], ["test"]):
        assert main(["--root", str(crew.root), "--seed", "connector", "keys", *words]) != 0
        assert "keeps no keys" in capsys.readouterr().err
