"""`connector keys list` and `connector keys test` (#3401): where each key comes from, what its last test answered,
which running bots have another one, and the key check run by hand for one key or all.

The team, its level files, their resolver and the Plane are those of ``tests/fixtures/key_crew.py``. What a person
reads, and the names in ``--json``, are the contract. Every key is made up.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest

from claudlobby import credential_check, key_listing, key_problems
from claudlobby.commands.connector_keys_read import STEPS
from claudlobby.config import ConnectorEntry, GithubAppConfig, TelegramConfig
from claudlobby.connector_changes import stopped_shell, unreached
from claudlobby.credentials import DeclarationsUnreadable, Declared
from claudlobby.doctor import DoctorReport, check_credentials
from claudlobby.github_login import APP, COMPUTER, Login
from claudlobby.key_checks import SIGN_IN, FleetCheck, FleetPlan, KeyResult
from tests.fixtures.fake_provider import decl, fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import BEFORE, FLEET, KEY, NEW_KEY, OLD_KEY, like, tells_length
from tests.test_connector_keys import _events, _problem, _samples, at_a_terminal, crew, set_key  # noqa: F401

AT = datetime(2026, 12, 23, 9, 17, tzinfo=timezone.utc)
SET = f"claudlobby --fleet crew connector keys set {KEY}"


def _restart(bot: str) -> str:
    return f"claudlobby --fleet crew bot restart {bot}"


def _instead(monkeypatch, target: str, fake) -> None:
    """``fake`` in the place of ``target``, with the same parameters."""
    monkeypatch.setattr(target, like(target, fake))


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
        "key": KEY, "used_for": ["linear"], "level": "fleet", "file": str(crew.level), "set": True,
        "problem": None, "test": {"state": "works", "result": "works", "detail": "HTTP 200", "at": AT.isoformat(),
                                  "tested_with": None, "bots": None},
        "bots": [{"bot": "tester", "runs_with": "another", "stopping": False, "restart": _restart("tester"), "instead": None},
                 {"bot": "writer", "runs_with": "current", "stopping": False, "restart": None, "instead": None}]}]
    assert found["sign_ins"] == [{
        "service": "claude", "level": "account", "file": str(crew.home / ".claude"), "key": None, "problem": None, "test": None,
        "bots": [{"bot": name, "runs_with": None, "stopping": False, "restart": None} for name in ("lead", "tester", "writer")],
        "to_sign_in": "claude auth login", "refused": []}]
    assert set(found) == {"fleet", "keys", "sign_ins", "github_logins", "unread", "record_unusable"}


@pytest.mark.parametrize("how", ["pipe", "json", "bot"])
def test_no_part_of_a_key_leaves_a_persons_terminal(crew, keys, monkeypatch, how):  # noqa: F811
    crew.level.write_text(BEFORE.replace(OLD_KEY, NEW_KEY))
    if how == "bot":
        monkeypatch.setenv("BOT_ID", "writer")
    status, out = keys("list", *(["--json"] if how == "json" else []), person=how != "pipe")
    assert status == 0 and KEY in out
    assert NEW_KEY[-4:] not in out and OLD_KEY[-4:] not in out and not tells_length(out, NEW_KEY)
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
    assert ("claudlobby config apply" in block) == (place == "env") and SET not in block


def test_an_empty_line_of_a_bots_own_that_hides_nothing(crew, listed):  # noqa: F811
    crew.level.write_text("")
    own = crew.paths.bot_runtime("writer") / ".env"
    own.write_text(f"{KEY}=\n")
    crew.started("writer")
    assert listed("--bot", "writer", as_json=False)[KEY].splitlines()[1] == (
        f"  Not set    an empty line in {own} gives it no value. Delete that line, then set it for the team: {SET}")


@pytest.mark.parametrize("team, root, host, then", [
    ("", None, None, "nothing"), ("", NEW_KEY, None, "nothing"), (None, "", NEW_KEY, "nothing"),
    (None, NEW_KEY, None, "this installation"), (NEW_KEY, "", None, "the team")])
def test_what_a_bot_gets_without_its_empty_line_is_worked_out(crew, listed, team, root, host, then):  # noqa: F811
    """The next line that gives the name decides, and an empty one gives nothing, whatever is behind that."""
    own = crew.paths.bot_runtime("writer") / ".env"
    for path, value in ((crew.home / ".env", host), (crew.root / ".env", root), (crew.level, team), (own, "")):
        path.write_text("" if value is None else f"{KEY}={value}\n")
    said = listed("--bot", "writer", as_json=False)[KEY].splitlines()[1]
    assert said == f"  Not set    an empty line in {own} " + (
        f"gives it no value. Delete that line, then set it for the team: {SET}" if then == "nothing" else
        f"hides the value of {then}. Delete that line. writer reads that value when it next starts")
    own.unlink()  # and that is so
    row = listed("--bot", "writer")["keys"][0]
    assert (row["level"], row["set"]) == {"nothing": ("fleet" if team == "" else "root", False),
                                          "this installation": ("root", True), "the team": ("fleet", True)}[then]


def test_every_empty_line_of_a_bots_own_has_to_go(crew, listed):  # noqa: F811
    folder = crew.paths.bot_runtime("writer")
    (folder / ".claude").mkdir()
    settings = folder / ".claude/settings.json"
    settings.write_text(json.dumps({"env": {KEY: ""}}))
    (folder / ".env").write_text(f"{KEY}=\n")
    said = listed("--bot", "writer", as_json=False)[KEY].splitlines()[1]
    assert said == (f"  Not set    an empty line in {settings} and an empty line in {folder}/.env hide the value of the team. "
                    "Delete those lines. writer reads that value when it next starts")
    # One of its own with a value ends the search, and the place is named with the bot it is of.
    (folder / ".env").write_text(f"{KEY}=made-up-writers-own\n")
    assert f"in {settings} hides the value of writer itself. Delete that line. " in listed("--bot", "writer", as_json=False)[KEY]
    (folder / ".env").unlink()
    crew.fleet.bots["writer"].env[KEY] = NEW_KEY
    assert (f"in {settings} hides the value of the env: of writer in {crew.paths.fleet_yaml}. "
            in listed("--bot", "writer", as_json=False)[KEY])


def test_a_fleet_in_the_installations_own_folder_has_one_team_level(crew, listed):  # noqa: F811
    """Its one file is read as two levels, and is not named as if another place had the key too."""
    crew.paths = crew.contexts[0].paths = replace(crew.paths, fleet_dir=None)
    top = crew.root / ".env"
    top.write_text(f"OTHER=<your-token>\n{KEY}={NEW_KEY}\n")
    row, = listed()["keys"]
    assert (row["level"], row["file"]) == ("fleet", str(top)) and "Problem" not in listed(as_json=False)[KEY]


@pytest.mark.parametrize("above", ["OTHER=<your-token>\n", "if true; then\n"])
def test_a_line_that_a_bots_shell_does_not_reach_offers_no_restart(crew, listed, set_key, above):  # noqa: F811
    """`connector keys set` finds that line too, in the same words, and refuses."""
    (crew.root / ".env").write_text(f"{KEY}={OLD_KEY}\n")
    crew.level.write_text(f"{above}{KEY}={NEW_KEY}\n")
    for name in ("tester", "writer"):
        crew.started(name, **{KEY: OLD_KEY if name == "writer" else NEW_KEY})  # one began before that line was there
    block = listed(as_json=False)[KEY]
    problem = next(line for line in block.splitlines() if "Problem" in line)
    what = problem.removeprefix("  Problem    ").partition(", so ")[0]
    assert problem.endswith(f", so when they next start, tester and writer get the {KEY} of this installation, not this one")
    assert str(crew.level) in what and what in set_key()[1] and "your-token" not in block
    assert "  To fix     " in block and "bot restart" not in block
    row = listed()["keys"][0]
    assert [(bot["runs_with"], bot["restart"]) for bot in row["bots"]] == [("current", None), ("another", None)]
    assert problem == f"  Problem    {row['problem']}"  # so --json says why there is no restart
    crew.down("writer")
    assert listed(as_json=False)[KEY].splitlines()[-1] == "  Stopped    writer is not running"
    # With no other line for the name the bots get this one, and with an empty one they get none.
    (crew.root / ".env").write_text(f"{KEY}=\n")
    assert f", so when they next start, tester and writer get no {KEY}\n" in listed(as_json=False)[KEY]
    (crew.root / ".env").write_text("")
    assert "Problem" not in listed(as_json=False)[KEY]


def _gets(crew, name="writer", key=KEY) -> str | None:  # noqa: F811
    """What the bot has of the key when it starts now, as its shell reads the files."""
    crew.started(name)
    return crew.variables[crew.process[FLEET, name]].get(key)


def test_the_advice_for_an_empty_line_that_a_shell_does_not_reach_keeps_the_key(crew, listed):  # noqa: F811
    """What it says is done here, one step after the other, and after each the bot still has the key."""
    crew.shell = "bash"
    (crew.root / ".env").write_text(f"{KEY}={OLD_KEY}\n")
    crew.level.write_text(f"OTHER=<your-token>\n{KEY}=\n")
    assert _gets(crew) == OLD_KEY
    said = (f"an empty line in {crew.level}, which a bot's shell does not reach, so when it next starts, writer gets the {KEY} of this "
            "installation. Delete that line before you repair anything above it, or it gets none")
    shown = listed("--bot", "writer", as_json=False)
    assert shown[KEY] == f"{KEY}, for linear\n  Not set    {said}\n  Used by    writer" and STEPS not in str(shown)
    row, = listed("--bot", "writer")["keys"]
    assert (row["problem"], row["bots"][0]["runs_with"], row["bots"][0]["restart"]) == (said, "not_known", None)
    crew.level.write_text(f"OTHER='<your-token>'\n{KEY}=\n")
    assert not _gets(crew)  # so the other way round it is lost
    for text in ("OTHER=<your-token>\n", "OTHER='<your-token>'\n"):
        crew.level.write_text(text)
        assert _gets(crew) == OLD_KEY
        row, = listed("--bot", "writer")["keys"]
        assert (row["level"], row["problem"], row["bots"][0]["runs_with"]) == ("root", None, "current")
    # With no value behind it either there is none to lose.
    (crew.root / ".env").write_text(f"{KEY}=\n")
    crew.level.write_text(f"OTHER=<your-token>\n{KEY}=\n")
    block = listed(as_json=False)[KEY]
    assert f"so when they next start, tester and writer get no {KEY}. Delete that line before you repair anything above it\n" in block
    assert "  Still has  writer runs with a value that nothing gives it any more" in block


@pytest.mark.parametrize("above, repaired", [("OTHER=<your-token>\n", "OTHER='<your-token>'\n"), ("if true; then\n", "")])
def test_the_repair_begins_with_the_empty_lines_that_it_would_let_the_shell_reach(crew, listed, set_key, above, repaired):  # noqa: F811
    """Whatever key they are for: the list is of ``writer`` alone, and here ``lead`` would lose one."""
    crew.shell = "bash"
    crew.needs["lead"] = [decl("ACME_TOKEN", "mcp/acme")]
    (crew.root / ".env").write_text(f"{KEY}={OLD_KEY}\nACME_TOKEN=made-up-acme-token\n")
    line, empty = f"{KEY}={NEW_KEY}\n", "ACME_TOKEN=\n"

    def get(*parts):
        crew.level.write_text("".join(parts))
        return _gets(crew), _gets(crew, "lead", "ACME_TOKEN")

    assert get(above, line, empty) == (OLD_KEY, "made-up-acme-token")
    block = listed("--bot", "writer", as_json=False)[KEY]
    fix = next(one for one in block.splitlines() if one.startswith("  To fix ")).removeprefix("  To fix     ")
    assert re.fullmatch("first delete each line below (line 1|it) that has a name and no value, unless that is meant to take the key "
                        "away; then (put single quotes around the value on line 1, or delete line 1 if no bot needs it|end it, or "
                        "delete it)", fix) and "ACME_TOKEN" not in block
    assert f"{fix}; then run the command again" in set_key()[1]
    assert not get(repaired, line, empty)[1]  # so the other way round it is lost
    assert get(above, line) == (OLD_KEY, "made-up-acme-token")
    assert get(repaired, line) == (NEW_KEY, "made-up-acme-token")


@pytest.mark.parametrize("stops", [3, 0])
def test_both_repairs_begin_with_the_empty_lines(stops):
    assert stopped_shell(Path("/home/example/.env"), KEY, stops)[1].startswith(f"first delete each line below {'line 3' if stops else 'it'} ")


@pytest.mark.parametrize("first, second", [("tester", "writer"), ("writer", "tester")])
def test_what_is_not_known_of_one_bot_is_not_said_of_another(crew, listed, first, second):  # noqa: F811
    """Only the file of ``first`` may set the key in a way that is not read here."""
    crew.level.write_text(BEFORE.replace(OLD_KEY, NEW_KEY))
    (crew.paths.bot_runtime(first) / ".env").write_text(f"true; {KEY}=made-up-other\n")
    for name in ("tester", "writer"):
        crew.started(name, **{KEY: OLD_KEY})
    rows = {tuple(bot["bot"] for bot in row["bots"]): row["bots"][0]["restart"] for row in listed()["keys"]}
    assert rows == {(first,): None, (second,): _restart(second)}
    assert list(rows) == [("tester",), ("writer",)]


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
    assert listed()["keys"][0]["bots"][1] == {
        "bot": "writer", "runs_with": "another", "stopping": False, "restart": None, "instead": None}


def test_a_value_that_a_shell_may_read_otherwise_is_not_said_to_be_the_running_one(crew, listed):  # noqa: F811
    crew.level.write_text(f'{KEY}="$ANOTHER_NAME_7q9z"\n')
    crew.started("writer", **{KEY: "made-up-value"})
    crew.started("tester", **{KEY: ""})
    block, why = listed(as_json=False)[KEY], f"{KEY} names another value or a shell expansion"
    assert "  Value      set\n" in block and "bot restart" not in block
    assert f"  Not known  whether tester and writer run with it: {why}" in block and block.count(why) == 1
    assert listed()["keys"][0]["problem"] == f"{KEY} names another value or a shell expansion"
    # Nor is a key missing when a line may set it that is not read here.
    crew.level.write_text(f"true; {KEY}={NEW_KEY}\n")
    row = listed()["keys"][0]
    assert row["set"] is None and row["problem"].startswith(f"a line in {crew.level} may set {KEY}")
    shown = listed(as_json=False)
    assert "  Value      not known: a line in" in shown[KEY] and STEPS not in str(shown)


@pytest.mark.parametrize("state", ["current", "stopped", "unseen"])
def test_why_a_value_is_not_certain_is_said_whatever_the_bots_run_with(crew, listed, state):  # noqa: F811
    crew.level.write_text(f'{KEY}="$ANOTHER_NAME_7q9z"\n')
    for name in ("tester", "writer"):
        crew.started(name)  # with what stands there
        if state != "current":
            {"stopped": crew.down, "unseen": crew.unseen}[state](name)
    assert (f"  Not known  whether a bot gets this value: {KEY} names another value or a shell expansion"
            in listed(as_json=False)[KEY].splitlines())


def test_a_path_that_begins_at_home_is_the_one_a_bot_runs_with(crew, listed):  # noqa: F811
    crew.needs["writer"] = [decl("ACME_KEY_PATH", "mcp/acme")]
    crew.level.write_text("ACME_KEY_PATH=$HOME/acme.pem\n")
    crew.started("writer", ACME_KEY_PATH=str(crew.home / "acme.pem"))
    assert listed("--bot", "writer")["keys"][0]["bots"][0]["runs_with"] == "current"
    assert "  Value      the path of a file\n" in listed("--bot", "writer", as_json=False)["ACME_KEY_PATH"]
    crew.level.write_text("true; ACME_KEY_PATH=/made/up.pem\n")  # and one that may not be there is no path yet
    assert "  Value      not known: a line in" in listed("--bot", "writer", as_json=False)["ACME_KEY_PATH"]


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
                      "restart": _restart("writer") if state in ("another", "none") else None, "instead": None}
    block = listed(as_json=False)[KEY]
    assert block.splitlines()[-1] == said and block.count("Restart") == (state in ("another", "none"))


@pytest.mark.parametrize("state, said", [
    ("current", "  Stopping   tester and writer are stopping"), ("not set", "  Stopping   tester and writer are stopping"),
    ("still has", "  Still has  writer runs with a value that nothing gives it any more\n  Stopping   tester and writer are stopping"),
    ("unseen", "  Stopping   tester and writer are stopping\n  Not known  what writer runs with could not be seen"),
    ("stopped", "  Stopping   tester is stopping\n  Stopped    writer is not running, and gets it when started")])
def test_a_stopping_bot_is_always_named_as_that(crew, listed, state, said):  # noqa: F811
    if state in ("not set", "still has"):
        crew.level.write_text("")
        crew.started("tester")
        crew.started("writer", **({KEY: OLD_KEY} if state == "still has" else {}))
    if state == "unseen":
        crew.unseen("writer")
    for name in ("tester", "writer"):
        crew.stop(name)
    if state == "stopped":
        crew.down("writer")  # between the look at the stops and the one at the sessions
    assert listed(as_json=False)[KEY].endswith(f"  Used by    tester and writer\n{said}")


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


def test_a_missing_or_refused_key_comes_with_the_page_that_has_the_steps(crew, listed, keys):  # noqa: F811
    line = f"A key that is missing or does not work, step by step: {STEPS}"
    page = STEPS.removeprefix("https://github.com/Claudfather/Claudlobby/blob/main/")
    assert page.endswith("/replace-a-key.md") and (Path(__file__).parents[1] / page).is_file()
    for result, there in (("works", False), ("no_answer", False), ("rejected", True), ("lacks_permission", True)):
        _answer(crew, *((bot, KEY, "fleet", result, "") for bot in ("tester", "writer")))
        *_blocks, last = listed(as_json=False).values()
        assert (last == line) == there, result
    assert set(listed()) == {"fleet", "keys", "sign_ins", "github_logins", "unread", "record_unusable"}
    _works(crew, at=AT + timedelta(hours=1))
    crew.needs["lead"] = [decl("ACME_TOKEN", "mcp/acme"), decl("OTHER_TOKEN", "mcp/acme")]
    assert keys("list")[1].endswith(f"\n\n{line}\n") and keys("list")[1].count(STEPS) == 1  # though two are not set
    crew.level.write_text(f"{BEFORE}ACME_TOKEN=made-up-acme-token\nOTHER_TOKEN=made-up-other\n")
    assert STEPS not in str(listed(as_json=False))  # nothing tests these two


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


def _tested(listed) -> dict[str, str]:
    return {row["key"]: row["test"] and row["test"]["state"] for row in listed()["keys"]}


@pytest.mark.parametrize("before", [f"{KEY}=\n", ""])
def test_a_key_that_was_missing_when_it_was_tested_and_is_there_now_was_never_tested(crew, listed, keys, before):  # noqa: F811
    """The answer that it was missing is recorded, by the check itself, and then a person fills it in by hand."""
    crew.level.write_text(before)
    assert keys("test", KEY)[0] == 4
    assert _tested(listed) == {KEY: None}
    crew.level.write_text(f"{KEY}={NEW_KEY}\n")
    assert "  Last test  never tested\n" in listed(as_json=False)[KEY] and _tested(listed) == {KEY: "never_tested"}


def test_an_answer_that_another_value_was_missing_ends_when_that_is_there(crew, listed, keys, fake):  # noqa: F811
    crew.needs = {"lead": [], "tester": [], "writer": [decl("TOKEN", "mcp/example"), decl("PROJECT", "mcp/example", secret=False)]}
    crew.level.write_text("TOKEN=made-up-example-token\n")
    keys("test", "TOKEN")
    assert _tested(listed) == {"PROJECT": None, "TOKEN": "failing"}  # it is missing still, so that is the answer
    assert "  Last test  no level sets PROJECT, so TOKEN cannot be tested (" in listed(as_json=False)["TOKEN"]
    crew.level.write_text("TOKEN=made-up-example-token\nPROJECT=demo\n")
    assert _tested(listed) == {"PROJECT": "never_tested", "TOKEN": "never_tested"}
    crew.level.write_text("PROJECT=demo\n")
    keys("test", "TOKEN")
    assert _tested(listed) == {"PROJECT": "failing", "TOKEN": None}


def test_a_file_that_a_path_names_and_that_cannot_be_read_stays_the_answer(crew, listed, keys):  # noqa: F811
    """The provider was not asked, and still the value was there: it is what was tested."""
    names = {"GITHUB_APP_ID": "17", "GITHUB_APP_INSTALLATION_ID": "23", "GITHUB_APP_PRIVATE_KEY_PATH": "/home/example/none.pem"}
    crew.needs = {"lead": [], "tester": [], "writer": [decl(name, "mcp/github-app") for name in names]}
    crew.level.write_text("".join(f"{name}={value}\n" for name, value in names.items()))
    assert keys("test", "GITHUB_APP_PRIVATE_KEY_PATH")[0] == 4
    assert _tested(listed)["GITHUB_APP_PRIVATE_KEY_PATH"] == "failing"


def test_a_token_put_in_the_channels_folder_since_was_never_tested(crew, listed, keys):  # noqa: F811
    lead, folder = crew.fleet.bots["lead"], crew.home / ".claude/channels/telegram-lead_bot"
    lead.channels, lead.telegram = ["telegram"], TelegramConfig(handle="lead_bot")
    folder.mkdir(parents=True)
    assert keys("test", "TELEGRAM_BOT_TOKEN")[0] == 4
    (folder / ".env").write_text("TELEGRAM_BOT_TOKEN=made-up-token-7q9z\n")
    assert "  Last test  never tested\n" in listed(as_json=False)["TELEGRAM_BOT_TOKEN"]


def test_an_answer_for_some_of_the_bots_names_them(crew, listed):  # noqa: F811
    _answer(crew, ("tester", KEY, "fleet", "works", "HTTP 200"), ("writer", KEY, "fleet", "rejected", "HTTP 401"))
    assert "  Last test  for writer: the provider refuses it: HTTP 401 (" in listed(as_json=False)[KEY]
    _answer(crew, *((bot, KEY, "fleet", "rejected", f"HTTP 40{at}") for at, bot in enumerate(("tester", "writer"), 1)))
    assert "  Last test  for tester: the provider refuses it: HTTP 401 (" in listed(as_json=False)[KEY]
    assert listed()["keys"][0]["test"]["bots"] == ["tester"]
    _answer(crew, *((bot, KEY, "fleet", "rejected", "HTTP 401") for bot in ("tester", "writer")), at=AT + timedelta(hours=1))
    assert listed()["keys"][0]["test"]["bots"] is None


def test_an_answer_says_nothing_of_a_bot_that_has_none(crew, listed):  # noqa: F811
    """As of one that began to use the key since. Its test can be another one, with other values."""
    _answer(crew, ("tester", KEY, "fleet", "works", "HTTP 200"))
    assert "  Last test  for tester: works (" in listed(as_json=False)[KEY]
    assert listed()["keys"][0]["test"]["bots"] == ["tester"]
    assert "  Last test  works (" in listed("--bot", "tester", as_json=False)[KEY]


def test_a_bot_that_runs_without_a_token_by_design_misses_none(crew, listed):  # noqa: F811
    """By the key check's own rule, which has no test for it either."""
    lead = crew.fleet.bots["lead"]
    lead.channels, lead.telegram = ["telegram"], TelegramConfig(handle="lead_bot", token_env="LEAD_TG")
    crew.needs["lead"] = [decl("LEAD_TG", "telegram/lead")]
    assert "LEAD_TG" in _tested(listed)
    lead.env["EXPECT_NO_TOKEN"] = "1"
    assert "LEAD_TG" not in _tested(listed)
    crew.level.write_text("LEAD_TG=made-up-token-7q9z\n")  # and one that is there is listed
    assert _tested(listed)["LEAD_TG"] == "not_checked"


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
    assert list(listed(as_json=False)) == [
        "The keys of crew", "ACME_TOKEN", KEY, "ZETA_TOKEN", "How the bots sign in to GitHub", "Claude's sign-in",
        "A key that is missing or does not work"]


def test_one_bot_alone(crew, listed, keys):  # noqa: F811
    crew.needs["lead"] = [decl("ACME_TOKEN", "mcp/acme")]
    found = listed("--bot", "writer")
    assert [(row["key"], [bot["bot"] for bot in row["bots"]]) for row in found["keys"]] == [(KEY, ["writer"])]
    assert [[bot["bot"] for bot in one["bots"]] for one in found["sign_ins"]] == [["writer"]]
    assert "The keys of writer, a bot of crew" in listed("--bot", "writer", as_json=False).values()
    status, out = keys("list", "--bot", "nobody")
    assert status != 0 and out == "crew has no bot by that name\nits bots are lead, tester, writer\n"


def test_a_team_with_no_key_says_so(crew, listed):  # noqa: F811
    crew.needs = {name: [] for name in crew.needs}
    assert listed()["keys"] == []
    assert list(listed(as_json=False)) == ["No bot of crew uses a key.", "How the bots sign in to GitHub", "Claude's sign-in"]
    assert "writer uses no key." in listed("--bot", "writer", as_json=False)


def test_a_tool_that_cannot_be_read_is_named_and_the_rest_listed(crew, listed, set_key):  # noqa: F811
    crew.needs["writer"] = Declared(crew.needs["writer"])
    crew.needs["writer"].unread["report"] = "tool 'report' not in any library/tools/"
    found, screen = listed(), listed(as_json=False)
    assert [row["key"] for row in found["keys"]] == [KEY]
    assert found["unread"] == [{"bot": "writer", "tool": "report", "problem": "tool 'report' not in any library/tools/"}]
    assert ("The keys that writer's tool report reads are not listed, because it cannot be read: "
            "tool 'report' not in any library/tools/\nUntil it can be read, `connector keys` sets and removes no key of this team."
            ) in screen.values()
    assert "tool 'report' not in any library/tools/" in set_key()[1]


def test_declarations_that_cannot_be_read_refuse_the_list(crew, keys, monkeypatch):  # noqa: F811
    def broken(*_args, **_kwargs):
        raise DeclarationsUnreadable("writer", ValueError("made up"))

    _instead(monkeypatch, "claudlobby.credentials.declared_by_bot", broken)
    status, out = keys("list")
    assert status != 0 and out.startswith("which keys the bots use cannot be told: ") and KEY not in out


def test_a_bot_lists_the_keys_of_its_own_team_alone(crew, keys, monkeypatch):  # noqa: F811
    crew.another_team("neighbour")
    for context, bot in zip(crew.contexts, ("lead", "neighbour")):
        context.bot_id = bot
    _instead(monkeypatch, "claudlobby.key_listing.resolve_operation_scope", lambda **_k: (crew.contexts[0], crew.contexts[1]))
    status, out = keys("list")
    assert status != 0 and out == "a bot can list the keys of its own fleet only\n"
    _instead(monkeypatch, "claudlobby.key_listing.resolve_operation_scope", lambda **_k: (crew.contexts[0], crew.contexts[0]))
    assert keys("list")[0] == 0


@pytest.mark.parametrize("asks, restart", [
    ("lead", _restart("writer")), ("writer", _restart("writer")), ("tester", f"a person or lead runs `{_restart('writer')}`")])
def test_a_bot_is_told_that_a_person_runs_what_is_refused_for_a_bot(crew, keys, monkeypatch, asks, restart):  # noqa: F811
    monkeypatch.setenv("BOT_ID", asks)
    origin = SimpleNamespace(fleet=crew.fleet, bot_id=asks)
    _instead(monkeypatch, "claudlobby.key_listing.resolve_operation_scope", lambda **_k: (crew.contexts[0], origin))
    crew.gh = "/usr/bin/false"
    crew.fleet.bots["writer"].projects = [SimpleNamespace(github="acme/site", name="site")]
    crew.needs["lead"] = [decl("ACME_TOKEN", "mcp/acme")]
    crew.fleet.bots["tester"].env["CLAUDE_CODE_OAUTH_TOKEN"] = "made-up-sign-in"
    crew.fleet.bots["tester"].env[KEY] = ""
    crew.started("writer", **{KEY: NEW_KEY, TOKEN: "made-up-sign-in"})
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(crew.home / "of-the-bot-that-asks"))
    text = keys("list")[1]
    assert "in this terminal" not in text
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert keys("list")[1] == text  # the command is right in any terminal
    assert f"  Restart    writer runs with another value: {restart}\n" in text
    assert f"  Restart    writer runs with another sign-in. Once this account is signed in: {restart}\n" in text
    assert "to set it: a person runs `claudlobby --fleet crew connector keys set ACME_TOKEN`\n" in text
    assert "Delete that line, which a person applies with `claudlobby config apply`. tester" in text
    assert "  Sign in    a person runs `gh auth login`" in text
    assert "  Sign in    a person runs `env -u CLAUDE_CONFIG_DIR claude auth login`" in text
    assert "  Sign in    a person does this: run `claude setup-token`" in text
    refused = [line for line in text.splitlines() if re.search("keys set|config apply|auth login|setup-token", line)]
    assert len(refused) == 5 and all("a person" in line for line in refused)


def test_a_key_with_another_in_its_place_is_not_asked_for(crew, listed):  # noqa: F811
    crew.needs["writer"] = [decl(name, "mcp/snowflake") for name in ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY")]
    crew.level.write_text("SNOWFLAKE_PRIVATE_KEY=made-up-private-key\n")
    crew.started("writer")
    block = listed("--bot", "writer", as_json=False)["SNOWFLAKE_PRIVATE_KEY_PATH"]
    assert "  Not set    not needed: writer has SNOWFLAKE_PRIVATE_KEY in its place\n" in block
    assert STEPS not in str(listed("--bot", "writer", as_json=False))
    # A bot with neither key shares that block, and is told what it needs and that one of the two is enough.
    crew.needs["tester"] = crew.needs["writer"]
    crew.level.write_text("")
    (crew.paths.bot_runtime("writer") / ".env").write_text("SNOWFLAKE_PRIVATE_KEY=made-up-private-key\n")
    command = "claudlobby --fleet crew connector keys set SNOWFLAKE_PRIVATE_KEY"
    found = listed(as_json=False)
    assert found["SNOWFLAKE_PRIVATE_KEY_PATH"].splitlines()[1:4] == [
        f"  Not set    to set it: {command}_PATH", "             SNOWFLAKE_PRIVATE_KEY in its place is enough",
        "             not needed by writer, which has SNOWFLAKE_PRIVATE_KEY in its place"]
    assert [bot["instead"] for bot in next(row for row in listed()["keys"] if row["key"].endswith("_PATH"))["bots"]] == [
        None, "SNOWFLAKE_PRIVATE_KEY"]
    # The other one of the pair says it too, and names the bots when it is not enough for each.
    crew.needs["lead"] = [decl("SNOWFLAKE_PRIVATE_KEY", "tool/report")]
    assert listed(as_json=False)["SNOWFLAKE_PRIVATE_KEY"].splitlines()[1:3] == [
        f"  Not set    to set it: {command}", "             for tester, SNOWFLAKE_PRIVATE_KEY_PATH in its place is enough"]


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
    assert [(one["service"], one["level"], one["file"], one["key"], [bot["bot"] for bot in one["bots"]]) for one in found] == [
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
    assert listed()["sign_ins"][0]["refused"] == [{"bot": "writer", "since": "2026-12-22T08:05:00Z", "sign_in": "current",
                                                     "saved": None}]


TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
OLD_SIGN_IN, NEW_SIGN_IN = "made-up-sign-in-0001", "made-up-sign-in-7q9z"


def _at(path: Path, minutes: int) -> None:
    """``path`` was last saved so many minutes after the refused session started."""
    when = int(AT.timestamp()) + 60 * minutes
    os.utime(path, (when, when))


def _refuses(crew, name="writer", since=5) -> None:  # noqa: F811
    """Claude refuses the bot's session, which started at ``AT``."""
    data = crew.paths.bot_runtime(name) / "data"
    (data / ".spawn").write_text("made-up\n")
    _at(data / ".spawn", 0)
    began = int(AT.timestamp())
    (data / ".signed-out").write_text(f"{began + 60 * since}\n{began * 10**9}\n")
    _at(data / ".signed-out", since)


@pytest.fixture
def signs_in(crew):  # noqa: F811
    """``writer`` alone signs in with a variable of its team, which was saved before its session started."""
    crew.needs = {name: [] for name in crew.needs}
    crew.level.write_text(f"{TOKEN}={OLD_SIGN_IN}\n")
    _at(crew.level, -9)
    crew.started("writer")
    _refuses(crew)
    return crew


def _writer(listed) -> tuple[list[str], str]:
    """The block of the sign-in that ``writer`` has, but for its first and last line, and which one Claude refused."""
    lines = _claude(listed, "--bot", "writer")
    return lines[1:-1], listed("--bot", "writer")["sign_ins"][0]["refused"][0]["sign_in"]


def _saved(listed) -> str | None:
    return listed("--bot", "writer")["sign_ins"][0]["refused"][0]["saved"]


SINCE = "since 2026-12-23 09:22 UTC"
REFUSES = [f"  State      Claude refuses it for writer, {SINCE}", "  Used by    writer"]


def test_another_key_saved_in_the_same_file_leaves_the_refused_sign_in_refused(signs_in, listed):
    signs_in.level.write_text(signs_in.level.read_text() + "OTHER=made-up\n")
    _at(signs_in.level, 30)
    assert _writer(listed) == (REFUSES, "current")


def test_a_new_sign_in_is_not_the_one_that_was_refused(signs_in, listed):
    """The session still has the one that it started with."""
    signs_in.level.write_text(f"{TOKEN}={NEW_SIGN_IN}\n")
    _at(signs_in.level, 30)
    assert _writer(listed) == ([
        f"  State      Claude refused writer, {SINCE}, with the sign-in that it started with, which is another one",
        "  Used by    writer", f"  Restart    writer runs with another value: {_restart('writer')}"], "another")
    bot, = listed("--bot", "writer")["sign_ins"][0]["bots"]
    assert bot == {"bot": "writer", "runs_with": "another", "stopping": False, "restart": _restart("writer")}
    signs_in.stop("writer")
    assert _writer(listed)[0][-1] == (
        "  Stopping   writer runs with another value and is stopping: it gets this value when it next starts")


def _not_about_this(saved: Path) -> str:
    return (f"  State      Claude refused writer, {SINCE}, in a session that started before {saved} was last saved, so that may "
            "not be about this sign-in")


STOPPED = "  Stopped    writer is not running, and gets it when started"


def test_a_bot_that_is_not_running_was_refused_the_sign_in_of_the_files_when_none_was_saved_since(signs_in, listed):
    signs_in.down("writer")
    assert _writer(listed) == ([*REFUSES, STOPPED], "current") and _saved(listed) is None
    _at(signs_in.level, 30)
    assert _writer(listed) == ([_not_about_this(signs_in.level), "  Used by    writer", STOPPED], "not_known")
    assert _saved(listed) == str(signs_in.level)
    signs_in.started("writer")  # a session that cannot be looked at is no better known
    signs_in.unseen("writer")
    assert _writer(listed) == ([_not_about_this(signs_in.level), "  Used by    writer",
                                "  Not known  what writer runs with could not be seen"], "not_known")


@pytest.mark.parametrize("running", [True, False])
def test_a_line_of_the_bots_own_that_is_gone_had_the_refused_sign_in(signs_in, listed, running):
    """The file that has the sign-in now is as it was."""
    own = signs_in.paths.bot_runtime("writer") / ".env"
    own.write_text(f"{TOKEN}=made-up-writers-own\n")
    signs_in.started("writer")
    own.write_text("")
    _at(own, 30)
    if running:
        assert _writer(listed)[1] == "another" and "  Restart  " in _writer(listed)[0][-1]
    else:
        signs_in.down("writer")
        assert _writer(listed) == ([_not_about_this(own), "  Used by    writer", STOPPED], "not_known")


def _without_its_line(crew) -> None:  # noqa: F811
    """The line for the sign-in of ``writer`` is gone since its session started, which leaves the account."""
    crew.level.write_text("")
    _at(crew.level, 30)


@pytest.mark.parametrize("refused, state", [
    (True, f"Claude refused writer, {SINCE}, with the sign-in that it started with, which is another one"),
    (False, "no refusal by Claude is on record")])
def test_a_bot_whose_variable_is_gone_goes_back_to_the_account_once_that_is_signed_in(signs_in, listed, refused, state):
    """Whether it is, is not known here, and a restart before that takes away a sign-in that may work."""
    _without_its_line(signs_in)
    if not refused:
        (signs_in.paths.bot_runtime("writer") / "data/.signed-out").unlink()
    assert _claude(listed, "--bot", "writer") == [
        f"  From       the account in {signs_in.home}/.claude", f"  State      {state}", "  Used by    writer",
        "  Sign in    claude auth login",
        f"  Restart    writer runs with another sign-in. Once this account is signed in: {_restart('writer')}"]
    found = listed("--bot", "writer")["sign_ins"][0]
    assert found["bots"] == [{"bot": "writer", "runs_with": "another", "stopping": False, "restart": None}]
    assert [one["sign_in"] for one in found["refused"]] == ["another"] * refused
    signs_in.stop("writer")  # which a restart would be refused for
    assert "Restart" not in "".join(_claude(listed, "--bot", "writer"))


def test_a_bot_without_a_variable_in_its_session_was_refused_the_account(signs_in, listed):
    """Or with none that could be seen."""
    _without_its_line(signs_in)
    for change in (signs_in.unseen, signs_in.down, signs_in.started):
        change("writer")
        assert _writer(listed) == (REFUSES, "current")
        assert listed("--bot", "writer")["sign_ins"][0]["bots"][0]["runs_with"] is None


def test_the_folder_of_an_account_is_no_file_that_was_saved(signs_in, listed):
    _without_its_line(signs_in)
    _at(signs_in.paths.bot_runtime("writer") / "data/.spawn", 9)  # a session after the refused one
    (signs_in.home / ".claude").mkdir(exist_ok=True)
    _at(signs_in.home / ".claude", 40)
    assert _saved(listed) == str(signs_in.level)


@pytest.mark.parametrize("first", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_a_session_with_a_key_that_claude_takes_first_was_not_refused_its_token(signs_in, listed, first):
    signs_in.started("writer", **{first: "made-up-key"})
    lines, which = _writer(listed)
    assert which == "another" and lines[-1] == f"  Restart    writer runs with another value: {_restart('writer')}"
    # An empty one in a Claude settings file takes it away again, and then Claude did sign in with the token.
    folder = signs_in.paths.bot_runtime("writer") / ".claude"
    folder.mkdir()
    (folder / "settings.json").write_text(json.dumps({"env": {first: ""}}))
    assert _writer(listed) == (REFUSES, "current")


def test_a_session_after_the_refused_one_does_not_say_what_was_refused(signs_in, listed):
    """It was saved while the refused one ran, and Claude has not answered the new one yet."""
    _at(signs_in.level, 3)
    _at(signs_in.paths.bot_runtime("writer") / "data/.spawn", 9)
    assert _writer(listed) == ([_not_about_this(signs_in.level), "  Used by    writer"], "not_known")


def test_a_refused_session_whose_start_is_not_known_is_said_to_be_that(signs_in, listed):
    data = signs_in.paths.bot_runtime("writer") / "data"
    (data / ".signed-out").write_text(f"{int(AT.timestamp()) + 300}\n")  # as an older version kept it
    _at(data / ".signed-out", 5)
    _at(data / ".spawn", 9)
    signs_in.down("writer")
    assert _writer(listed) == ([f"  State      Claude refused writer, {SINCE}, and which sign-in that was is not known",
                                "  Used by    writer", STOPPED], "not_known")


def test_a_sign_in_of_a_claude_settings_file_goes_by_the_time_of_that_file(signs_in, listed):
    """The session does not show it, and the files that a bot starts from say nothing of it."""
    settings = signs_in.paths.bot_runtime("writer") / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"env": {TOKEN: NEW_SIGN_IN}}))
    _at(settings, -9)
    assert _writer(listed)[1] == "current"
    _at(signs_in.level, 20)
    _at(settings, 30)  # the newest is named
    lines, which = _writer(listed)
    assert (lines[0], which) == (_not_about_this(settings), "not_known")
    assert lines[-1].startswith("  Not known  whether writer runs with it: Claude reads that file itself")


def test_two_bots_that_claude_refused_at_one_time_share_a_line(signs_in, listed):
    signs_in.started("tester")
    _refuses(signs_in, "tester")
    signs_in.level.write_text(f"{TOKEN}={NEW_SIGN_IN}\n")
    _at(signs_in.level, 30)
    assert _claude(listed)[1] == (f"  State      Claude refused tester and writer, {SINCE}, with the sign-in that each "
                                  "started with, which is another one")
    for name in ("tester", "writer"):
        signs_in.down(name)
    assert _claude(listed)[1] == (f"  State      Claude refused tester and writer, {SINCE}, in sessions that started before "
                                  f"{signs_in.level} was last saved, so that may not be about this sign-in")


def test_each_bot_that_claude_refused_has_its_own_time(signs_in, listed):
    signs_in.started("tester")
    _refuses(signs_in, "tester", since=7)
    lead = signs_in.paths.bot_runtime("lead") / "data/.signed-out"
    lead.write_text("made up\n")
    assert _claude(listed)[1:4] == ["  State      Claude refused lead, and which sign-in that was is not known",
                                    "             Claude refuses it for tester, since 2026-12-23 09:24 UTC",
                                    f"             Claude refuses it for writer, {SINCE}"]


@pytest.mark.parametrize("name, level, page, how", [
    ("CLAUDE_CODE_OAUTH_TOKEN", "root", False, "run `claude setup-token` and put what it prints in the line for "),
    ("CLAUDE_CODE_OAUTH_TOKEN", "root", True, "on this computer's setup page, when it offers a new sign-in; or run `claude "),
    ("CLAUDE_CODE_OAUTH_TOKEN", "fleet", True, "run `claude setup-token` and put what it prints in the line for "),
    ("ANTHROPIC_API_KEY", "root", True, "make a new one in the Claude Console and put it in the line for "),
])
def test_a_sign_in_that_is_a_variable_wins_over_the_account(crew, listed, monkeypatch, name, level, page, how):  # noqa: F811
    _instead(monkeypatch, "claudlobby.key_listing._page_signs_in", lambda _paths: page)
    path = {"root": crew.root / ".env", "fleet": crew.level}[level]
    path.write_text(f"{name}=made-up-sign-in-7q9z\n")
    lines = _claude(listed)
    assert lines[0] == f"  From       {name}, from {'this installation' if level == 'root' else 'the team'}: {path}"
    assert lines[-1].startswith(f"  Sign in    {how}") and str(path) in lines[-1] and "claude auth login" not in lines[-1]
    assert "7q9z" not in "".join(lines) + json.dumps(listed())
    assert listed()["sign_ins"][0]["key"] == name


def test_a_sign_in_that_a_line_may_set_unseen_is_not_known(crew, listed):  # noqa: F811
    crew.level.write_text(f"{BEFORE}. ./more.env\n")
    lines = _claude(listed)
    assert lines[0].startswith(f"  From       not known: a line in {crew.level} may set ANTHROPIC_AUTH_TOKEN")
    found = listed()["sign_ins"][0]
    assert not any("Sign in" in line for line in lines) and found["to_sign_in"] is None
    assert lines[0] == f"  From       not known: {found['problem']}"
    # Also when the team has an empty line for it.
    crew.level.write_text(f"{TOKEN}=\nexport ANOTHER=1 {TOKEN}=made-up-sign-in\n")
    assert _claude(listed)[0] == (f"  From       not known: a line in {crew.level} may set {TOKEN} in a form this check cannot "
                                  "read")


def test_a_sign_in_that_a_bots_shell_does_not_reach_is_told_as_a_key_is(signs_in, listed):
    (signs_in.root / ".env").write_text(f"{TOKEN}={OLD_SIGN_IN}\n")
    signs_in.level.write_text(f"OTHER=<your-token>\n{TOKEN}={NEW_SIGN_IN}\n")
    lines, found = _claude(listed, "--bot", "writer"), listed("--bot", "writer")["sign_ins"][0]
    assert found["problem"].startswith(f"line 1 of {signs_in.level} ") and found["problem"].endswith(
        f", so when it next starts, writer gets the {TOKEN} of this installation, not this one")
    assert f"  Problem    {found['problem']}" in lines and "bot restart" not in "".join(lines)
    assert found["bots"][0]["restart"] is None


def test_an_empty_sign_in_that_a_bots_shell_does_not_reach_leaves_the_next_one(signs_in, listed):
    above = signs_in.root / ".env"
    above.write_text(f"{TOKEN}={OLD_SIGN_IN}\n")
    signs_in.level.write_text(f"OTHER=<your-token>\n{TOKEN}=\n")
    for path in (above, signs_in.level):
        _at(path, -9)
    assert _claude(listed, "--bot", "writer") == [
        f"  From       {TOKEN}: an empty line in {signs_in.level}, which a bot's shell does not reach, so when it next starts, writer "
        f"gets the {TOKEN} of this installation. Delete that line before you repair anything above it, or it gets none", *REFUSES]
    found = listed("--bot", "writer")["sign_ins"][0]
    assert (found["key"], found["to_sign_in"], found["refused"][0]["sign_in"]) == (TOKEN, None, "current")
    above.write_text(f"{TOKEN}=\n")  # and an empty one leaves the account
    assert _claude(listed, "--bot", "writer")[0].startswith("  From       the account in ")


def test_a_sign_in_in_fleet_yaml_has_to_be_applied(crew, listed):  # noqa: F811
    crew.fleet.bots["writer"].env["CLAUDE_CODE_OAUTH_TOKEN"] = "made-up-sign-in"
    assert "and apply that with `claudlobby config apply`" in _claude(listed, "--bot", "writer")[-1]


def test_the_setup_page_is_named_only_where_it_can_sign_in(crew, monkeypatch):  # noqa: F811
    _instead(monkeypatch, "claudlobby.plane.owner_setup._linux", lambda: True)
    _instead(monkeypatch, "claudlobby.plane.owner_source.start_state", lambda *_a: "started")
    assert key_listing._page_signs_in(crew.paths)
    _instead(monkeypatch, "claudlobby.plane.owner_source.start_state", lambda *_a: "other")
    assert not key_listing._page_signs_in(crew.paths)
    _instead(monkeypatch, "claudlobby.plane.owner_source.start_state", lambda *_a: "started")
    _instead(monkeypatch, "claudlobby.plane.owner_setup._linux", lambda: False)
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
    # No level gives it, so no words of an answer make it one about a value that a level lacked.
    refused = "HTTP 401: no level sets GH_TOKEN"
    _answer(crew, ("writer", SIGN_IN, "computer", "rejected", refused), at=AT + timedelta(hours=1))
    test = listed()["sign_ins"][0]["test"]
    assert (test["state"], test["detail"]) == ("failing", refused)


def _logs_in(crew, bot: str, *lines, **settings):  # noqa: F811
    """Give ``bot`` these connectors and settings, as its fleet.yaml would."""
    its = crew.fleet.bots[bot]
    its.connectors = [*lines]
    for name, value in settings.items():
        setattr(its, name, value)


def test_each_bot_is_listed_with_its_github_login(crew, listed):  # noqa: F811
    assert listed(as_json=False)["How the bots sign in to GitHub"].splitlines()[1:] == [
        "  lead, tester and writer: gh and git use this computer's sign-in"]
    line = ConnectorEntry("github", server=False, login=APP, owners={"OtherOrg": Login("key", "OTHER_KEY"), "OneOrg": COMPUTER})
    _logs_in(crew, "tester", line)
    _logs_in(crew, "writer", line)
    crew.needs["lead"] = [decl("GITHUB_PAT", "mcp/github")]
    _logs_in(crew, "lead", ConnectorEntry("github"), ConnectorEntry("github-app"),
             github_app=GithubAppConfig(orgs=["OneOrg"]), git_credentials={"OtherOrg": "OTHER_KEY"})
    assert listed(as_json=False)["How the bots sign in to GitHub"].splitlines()[1:] == [
        "  lead: gh uses the team's GitHub App; git uses what this computer has for it, for OneOrg the team's GitHub App, "
        "for OtherOrg the key OTHER_KEY; its GitHub server uses the key GITHUB_PAT; its GitHub server uses the team's GitHub App",
        "  tester and writer: gh and git use the team's GitHub App, for OneOrg this computer's sign-in, "
        "for OtherOrg the key OTHER_KEY"]
    app, computer, key = ({"login": kind, "key": name} for kind, name in (("app", None), ("computer", None), ("key", "OTHER_KEY")))
    both = {**app, "owners": {"OneOrg": computer, "OtherOrg": key}}
    assert listed()["github_logins"] == [
        {"bot": "lead", "gh": {**app, "owners": {}}, "git": {**computer, "owners": {"OneOrg": app, "OtherOrg": key}},
         "servers": [{"login": "key", "key": "GITHUB_PAT"}, app]},
        *({"bot": bot, "gh": both, "git": both, "servers": []} for bot in ("tester", "writer"))]


@pytest.mark.parametrize("name", ["GH_TOKEN", "GITHUB_TOKEN"])
def test_a_token_that_gh_takes_first_is_its_login_unless_the_line_names_one(crew, listed, name):  # noqa: F811
    crew.level.write_text(f"{BEFORE}{name}=made-up-token-7q9z\n")
    _logs_in(crew, "lead", github_app=GithubAppConfig())
    _logs_in(crew, "writer", ConnectorEntry("github", server=False, login=COMPUTER))
    found = listed(as_json=False)["How the bots sign in to GitHub"]
    assert found.splitlines()[1:] == [
        f"  lead: gh uses the key {name}; git uses the team's GitHub App",
        f"  tester: gh uses the key {name}; git uses what this computer has for it",
        "  writer: gh and git use this computer's sign-in"]
    assert "7q9z" not in found


def test_a_token_in_a_claude_settings_file_is_the_login_of_gh_with_a_line_too(crew, listed):  # noqa: F811
    """Claude gives it to each command, and such a token counts before the line's login. One by the name of the line's own key
    can't be told from that."""
    for bot, login in (("lead", APP), ("tester", COMPUTER), ("writer", Login("key", "GH_TOKEN"))):
        _logs_in(crew, bot, ConnectorEntry("github", server=False, login=login, owners={} if bot != "writer" else {"OneOrg": APP}))
        path = crew.paths.bot_runtime(bot) / ".claude/settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"env": {"GITHUB_TOKEN" if bot == "lead" else "GH_TOKEN": "made-up-7q9z"}}))
    found = listed(as_json=False)["How the bots sign in to GitHub"]
    assert found.splitlines()[1:] == [
        "  lead: gh uses the key GITHUB_TOKEN; git uses the team's GitHub App",
        "  tester: gh uses the key GH_TOKEN; git uses what this computer has for it",
        "  writer: gh and git use the key GH_TOKEN, for OneOrg the team's GitHub App"]
    assert "7q9z" not in found


def test_a_key_that_the_line_names_is_listed_as_githubs(crew, listed):  # noqa: F811
    crew.needs["lead"] = [decl("ONE_KEY", "github_login/OneOrg"), decl("MAIN_KEY", "github_login/*")]
    shown = listed(as_json=False)
    assert shown["ONE_KEY"].startswith("ONE_KEY, for GitHub for OneOrg\n")
    assert shown["MAIN_KEY"].startswith("MAIN_KEY, for GitHub\n")
    assert "  Not set    to set it: claudlobby --fleet crew connector keys set MAIN_KEY\n" in shown["MAIN_KEY"]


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


def _meanwhile(monkeypatch, what) -> None:
    """``what`` happens while the first test is out, which takes a minute."""
    run, first = FleetPlan.run, []

    def takes_long(plan):
        found = run(plan)
        if not first:
            first.append(plan)
            what()
        return replace(found, seconds=found.seconds + 60)
    monkeypatch.setattr(FleetPlan, "run", takes_long)


@pytest.mark.parametrize("words", [(KEY,), ()])
def test_a_key_that_is_saved_while_the_old_one_is_tested_has_its_own_answer(crew, keys, set_key, listed, monkeypatch, words):  # noqa: F811
    crew.level.write_text(f"{KEY}=made-up-refused-key\n")
    _meanwhile(monkeypatch, lambda: set_key(NEW_KEY, "yes", ""))
    status, out = keys("test", *words)
    assert status == 0 and "  Test       works\n" in out and _tested(listed) == {KEY: "works"}
    assert _events(crew, "key_problem_opened") == []


def test_the_old_key_tested_while_the_new_one_is_saved_does_not_answer_for_it(crew, keys, set_key, listed, monkeypatch):  # noqa: F811
    crew.level.write_text(f"{KEY}=made-up-refused-key\n")
    _meanwhile(monkeypatch, lambda: keys("test", KEY))
    assert set_key(NEW_KEY, "yes", "")[0] == 0
    assert _tested(listed) == {KEY: "works"}
    assert [event for event, _data in _events(crew, "key_problem_opened", "key_problem_recovered")] == [
        "key_problem_opened", "key_problem_recovered"]


@pytest.mark.parametrize("value, said", [(NEW_KEY, f"writer has {KEY} from %s, which was not tested"),
                                         ("", f"writer has no {KEY}: the line for it in %s is empty")])
def test_a_bot_whose_value_was_not_tested_is_not_said_to_use_the_tested_one(crew, keys, value, said):  # noqa: F811
    settings = crew.paths.bot_runtime("writer") / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"env": {KEY: value}}))
    status, out = keys("test", KEY)
    assert status == 0 and out == f"{KEY}\n  From       the team\n  Test       works\n  Used by    tester\n             {said % settings}\n"
    crew.fleet.bots["tester"].account = "work"
    crew.fleet.accounts = {"work": str(settings.parent)}
    assert "  Used by    no bot\n             tester has " in keys("test")[1]


def test_an_answer_that_some_bots_get_names_them(crew, keys, fake):  # noqa: F811
    crew.needs = {"lead": [], **{name: [decl("TOKEN", "mcp/example"), decl("PROJECT", "mcp/example", secret=False)]
                                 for name in ("tester", "writer")}}
    crew.level.write_text("TOKEN=made-up-example-token\nPROJECT=demo\n")
    (crew.paths.bot_runtime("writer") / ".env").write_text("PROJECT=other\n")
    fake.on("GET", "/example/projects/demo", body={})
    fake.on("GET", "/example/projects/other", 403, {"error": "no"})
    out = keys("test", "TOKEN")[1]
    assert "  Test       for writer: valid, but it may not do what the bots need" in out
    assert "  Used by    tester and writer\n" in out


def _pair(crew, *more) -> tuple[str, str]:  # noqa: F811
    """``writer`` needs one of these two keys."""
    pair = "SNOWFLAKE_PRIVATE_KEY", "SNOWFLAKE_PRIVATE_KEY_PATH"
    crew.needs = {"lead": [], "tester": [], "writer": [decl(name, "mcp/snowflake") for name in (*pair, *more)]}
    crew.level.write_text("")
    return pair


def test_a_key_that_another_one_stands_in_for_is_not_tested_and_that_is_said(crew, keys, fake):  # noqa: F811
    key, path = _pair(crew, "SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER")
    crew.level.write_text(f"{key}=made-up-private-key\n")
    said = f"{path}: not tested for writer, because {key} is used in its place.\n"
    assert keys("test", path) == (0, said)
    # A bot that has the path itself comes first, and the other one is still told.
    crew.needs["tester"] = [decl(path, "tool/report")]
    (crew.paths.bot_runtime("tester") / ".env").write_text(f"{path}=/home/example/none.pem\n")
    out = keys("test", path)[1]
    assert out.startswith(f"{path}\n  From       tester itself\n") and out.endswith(f"\n\n{said}")
    assert fake.seen == []


def test_the_answer_for_a_bot_with_neither_key_of_a_pair_is_the_one_for_both(crew, keys, fake):  # noqa: F811
    key, path = _pair(crew, "SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER")
    said = f"{path}: for writer, the answer of {key} is that of both, because one of the two is enough.\n"
    status, out = keys("test", path)
    assert status == 4 and out.startswith(f"{key}\n  Test       not tested: no level sets {key}\n  To fix     a person runs ")
    assert f"  Used by    writer\n\n{said}" in out and out.endswith("\n1 key problem(s) in crew\n")
    assert [data["key"] for _event, data in _events(crew, "key_problem_opened")] == [key]
    for words in ((key,), ()):  # its own answer, which a check of every key has once
        status, out = keys("test", *words)
        assert status == 4 and f"no level sets {key}\n" in out and path not in out and "of both" not in out
    # Where a line may set one of them that is not read here, neither is missing.
    crew.level.write_text(f"true; {path}=/home/example/none.pem\n")
    status, out = keys("test", path)
    assert status == 0 and f"  Test       not known: a line in {crew.level} may set " in out and out.endswith(said)
    assert fake.seen == []


def test_a_key_of_a_pair_in_a_claude_settings_file_is_named_as_not_tested(crew, keys):  # noqa: F811
    """The key check does not read that file, so to it the key is missing."""
    _key, path = _pair(crew)
    settings = crew.paths.bot_runtime("writer") / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"env": {path: "/home/example/none.pem"}}))
    for words in ((path,), ()):
        status, out = keys("test", *words)
        assert status == 4 and f"  Used by    no bot\n             writer has {path} from {settings}, which was not tested\n" in out


@pytest.mark.parametrize("at", [0, 1])
def test_setting_one_key_of_a_pair_asks_about_that_one_alone(crew, at):  # noqa: F811
    from claudlobby.connector_changes import begin_set

    name = _pair(crew)[at]
    changes = begin_set(root=crew.root, fleet=FLEET, names=[name])
    changes.keys[0].take("/home/example/none.pem")
    changes.test()
    assert [(row.bot, row.key) for row in changes.keys[0].check.results] == [("writer", name)]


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

    _instead(monkeypatch, "claudlobby.key_problems._notify", notify)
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


def test_before_the_first_start_it_says_so_and_what_comes_next(tmp_path, monkeypatch, capsys):
    from claudlobby import context
    from claudlobby.__main__ import main
    from claudlobby.standalone.installation import Installation
    from tests.package_fixtures import source_package

    for name in ("FLEET_NAME", "CLAUDLOBBY_FLEET", "CLAUDLOBBY_ROOT", "FLEET_ROOT", "BOT_ID", "BOT_NAME", "BOT_DIR"):
        monkeypatch.delenv(name, raising=False)
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    package = replace(source_package(), installation=Installation(tmp_path / "installation", data), source_revision="a" * 40)
    monkeypatch.setattr(context, "get_resources", lambda: package)

    def told(*words):
        assert main(["--root", str(data), *words, "connector", "keys", "list"]) == 4
        return capsys.readouterr().err

    for words in ((), ("--fleet", "crew")):
        assert told(*words) == (
            "no team of this installation has started yet, so no bot uses a key\n"
            "prepare the first team with claudlobby fleet setup and its --plan-only, unless that is done, then start it with "
            "claudlobby host update continue\n")
    (data / "state/config.json").write_text("{")  # there, and it cannot be read: that is not the same
    assert told() == "the selected fleet cannot be verified\neffective configuration is missing or invalid\n"
