"""`connector keys set NAME` from start to end (#3401): asked for, tested, summed up, saved on a yes,
recorded, and the bots that use it offered a restart.

The level files, their resolver and the Plane are real, and the provider is a local fake
(``tests/fixtures/key_crew.py``). What a person sees, what the files hold and what the Plane keeps are
the contract. Every key is made up.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from functools import partial
import io
import json
import os
from pathlib import Path
import re
import select
import signal
import shutil
import subprocess
import sys
import termios
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import connector_changes, key_problems, leave_alone
from claudlobby.commands import connector_keys
from claudlobby.commands.operator_context import require_operator_context
from claudlobby.config import FleetPulseConfig
from claudlobby.connector_changes import KEY_TYPED
from claudlobby.dotenv import key_line, read
from claudlobby.key_checks import FleetCheck, KeyResult
from claudlobby.plane.registries import SYSTEM_EVENT_SEVERITY
from claudlobby.plane.retention import PRUNABLE_SYSTEM_EVENTS
from tests.conftest import constructed_env
from tests.fixtures.fake_provider import bot, decl, fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import BEFORE, FLEET, KEY, NEW_KEY, OLD_KEY, Crew, scripted
from tests.plane_fixtures import plane_root, ro

REPO = Path(__file__).resolve().parents[1]
CAN_GO = "you can delete it at its provider"
LOOKED = (f"The old {KEY} was not found. This looked at the variables of every running bot in the teams of this installation and, "
          "for the key as plain text outside a comment, at:\n  - the files that their bots start from: "
          "each .env, their bot.conf and .mcp.json, Claude's settings and account files, secret files and Telegram folders; and this "
          "account's settings for a GitHub App.\n")
#: The ends of what it says when it saw the old key nowhere: with nothing left out, and with what it could not look at.
NOWHERE = f"{LOOKED}If nothing else uses it, you can delete it at its provider.\n"
NOT_ALL = LOOKED + ("It could not look at:\n{}If it is in none of that and nothing else uses it, you can delete it at its provider.\n")
#: Which files that others name it looked in.
IN_THESE = "  - the files that it found named there: {}.\n"

#: What it says of a bot that a file still gives the old key, so that a restart alone takes none out.
AGAIN = (", and a file named below may give it that at each start: change that one first, then restart it: claudlobby --fleet crew "
         "bot restart {}.")


@pytest.fixture
def crew(tmp_path, fake, monkeypatch):  # noqa: F811
    for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE"):
        monkeypatch.delenv(name, raising=False)
    plane_root(tmp_path, initialize=True)
    made = Crew(tmp_path, fake.base, monkeypatch.setattr, monkeypatch.setenv)
    fake.on("GET", "/linear/viewer", fn=lambda req: (
        (200, {}, {"ok": True}) if req.headers["authorization"] in (NEW_KEY, OLD_KEY) else (401, {}, {"error": "no"})))
    return made


@pytest.fixture
def at_a_terminal(crew, monkeypatch, capsys):
    """Run a command with a script of answers: its status, its output and what the terminal showed."""
    from claudlobby.__main__ import main

    def run(verb, *answers, words=(KEY,), as_json=False):
        shown: list[str] = []
        monkeypatch.setattr(connector_keys, "open_terminal", lambda piped: scripted(answers, shown))
        status = main(["--root", str(crew.root), "--fleet", FLEET, "connector", "keys", verb, *words,
                       *(["--json"] if as_json else [])])
        out = capsys.readouterr()
        return status, out.out + out.err, "\n".join(shown)
    return run


@pytest.fixture
def set_key(at_a_terminal):
    return partial(at_a_terminal, "set")


def _events(crew, *names) -> list[tuple[str, dict]]:
    with ro(crew.root) as conn:
        rows = conn.execute("SELECT event, detail FROM events WHERE kind = 'system' ORDER BY ingest_seq").fetchall()
    return [(event, json.loads(detail)["data"]) for event, detail in rows if event in names]


def _samples(crew) -> int:
    with ro(crew.root) as conn:
        return conn.execute("SELECT count(*) FROM metric_samples").fetchone()[0]


def _line(out: str, bot: str) -> str:
    return next(line for line in out.splitlines() if line.startswith(f"  {bot} "))


def _problem(crew, key=KEY, bots=("writer", "tester")) -> None:
    """An open problem, as an hourly run leaves it."""
    rows = [KeyResult(name, key, "linear", "fleet", "rejected", "HTTP 401") for name in bots]
    context = SimpleNamespace(fleet=crew.fleet, paths=crew.paths)
    key_problems.report(context, FleetCheck(tuple(rows), None, 1, 0.1))
    crew.told.clear()


# --- start to end ------------------------------------------------------------


def test_a_key_is_replaced_and_one_of_its_two_bots_restarted(crew, set_key, fake):  # noqa: F811
    _problem(crew)
    crew.started("lead", **{KEY: ""})
    status, out, shown = set_key(NEW_KEY, "yes", "writer")
    assert status == 0
    # The one line changed, and nothing else in the file.
    assert crew.level.read_text() == BEFORE.replace(OLD_KEY, NEW_KEY)
    # The yes came after the provider's answer and the bots that need a restart.
    summary = shown[:shown.index("Save it?")]
    assert "works" in summary and "writer" in summary and "tester" in summary
    assert crew.restarts == ["writer"]
    # The end names the bot that runs the new key, and the other with the command that restarts it.
    assert _line(out, "writer") == "  writer was restarted and runs with the new key."
    assert "old key" in _line(out, "tester") and _line(out, "tester").endswith("claudlobby --fleet crew bot restart tester")
    assert out.splitlines()[-1] == f"Keep the old {KEY} valid at its provider: tester runs with it."
    # One request in all: both bots' test, asked once, before the save, and nothing asked again after it.
    assert fake.count("/linear/viewer") == 1
    assert _events(crew, "key_changed") == [
        ("key_changed", {"key": KEY, "level": "fleet", "action": "set", "by": "terminal"})]
    # The test's answer ended the problem, and the bots that paused were told what they still run with.
    assert _events(crew, "key_problem_recovered")[0][1]["problem"] == f"{KEY}@fleet"
    assert {name for name, _ in crew.told} == {"key_problem_recovered", "writer", "tester"}
    assert all("next starts" in text for name, text in crew.told if name in ("writer", "tester"))


def test_when_every_bot_restarted_the_old_key_can_go(set_key, crew):
    status, out, _shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and crew.restarts == ["lead", "tester", "writer"]
    assert out.endswith(NOWHERE) and "bot restart" not in out


@pytest.mark.parametrize("answer", ["", "no", "n", "maybe"])
def test_anything_but_yes_changes_nothing(crew, set_key, answer):
    _problem(crew)
    samples = _samples(crew)
    status, out, _shown = set_key(NEW_KEY, answer)
    assert status == 0 and "Nothing was changed" in out
    assert crew.level.read_text() == BEFORE
    assert not _events(crew, "key_changed", "key_problem_recovered") and _samples(crew) == samples
    assert crew.restarts == [] and crew.told == []


def test_nothing_typed_changes_nothing_and_asks_the_provider_nothing(crew, set_key, fake):  # noqa: F811
    status, _out, _shown = set_key("")
    assert status == 0 and crew.level.read_text() == BEFORE and fake.seen == []


def test_a_value_with_a_space_at_an_end_is_asked_for_again_and_not_changed(crew, set_key, fake):  # noqa: F811
    status, out, shown = set_key(f" {NEW_KEY}", f"{NEW_KEY} ", " ", NEW_KEY, "yes", "")
    assert status == 0 and read(crew.level)[KEY] == NEW_KEY
    assert shown.count("with a space") == 3 and "begins with a space" in shown and "ends with a space" in shown
    assert [seen.headers["authorization"] for seen in fake.seen] == [NEW_KEY]  # only what will be saved is tested
    assert NEW_KEY not in out + shown
    crew.level.write_text(BEFORE)
    assert set_key(f"{NEW_KEY} ", "")[0] == 0 and crew.level.read_text() == BEFORE


@pytest.mark.parametrize("name, value, why", [
    ("LINEAR_API_KEY", "lin-one\n", "more than one line"),
    ("LINEAR_API_KEY", " lin-one ", "begins and ends with a space"),
    ("APP_KEY_PATH", "~/app.pem", "begin with /"),
    ("APP_KEY_PATH", "app.pem", "begin with /"),
    ("LINEAR_API_KEY", "k" * (128 * 1024), "longer"),
    ("APP_KEY_PATH", "/keys/app.pem", None),
    ("LINEAR_API_KEY", "~/no-path", None),
    ("LINEAR_API_KEY", "k" * 5000, None),
    ("APP_KEY_PATH", "", None),  # nothing typed is an answer of its own
])
def test_what_is_asked_for_again(name, value, why):
    said = connector_changes.why_again(name, value)
    assert why in said if why else said is None


def test_a_key_files_path_that_a_bot_could_not_follow_is_asked_for_again(crew, set_key):
    """The check would open `~/app.pem`, and the bot, which gets the text as it is, would not."""
    crew.needs["writer"] = [decl("APP_KEY_PATH", "integration/none")]
    status, _out, shown = set_key("~/app.pem", "app.pem", "/keys/app.pem", "yes", "", words=("APP_KEY_PATH",))
    assert status == 0 and shown.count("begin with /") == 2 and read(crew.level)["APP_KEY_PATH"] == "/keys/app.pem"


# --- the value that is saved already ------------------------------------------


def test_the_value_already_saved_is_not_a_change_and_shows_which_bots_run_with_another(crew, set_key):
    for name in ("writer", "tester"):
        crew.started(name, **{KEY: "lin-made-up-earlier-key"})
    status, out, shown = set_key(OLD_KEY, "tester")
    assert status == 0 and "nothing was saved" in out and "Save it?" not in shown and "in place of" not in shown
    assert crew.level.read_text() == BEFORE and not _events(crew, "key_changed") and crew.restarts == ["tester"]
    assert "Restart tester and writer now?" in shown and "runs with the new key" in _line(out, "tester")
    assert "runs with the old key" in _line(out, "writer") and "bot restart writer" in _line(out, "writer")
    assert out.splitlines()[-1] == f"Keep the old {KEY} valid at its provider: writer runs with it."
    # Again, once the other one was restarted too: there is nothing left to do, and nobody saw an old key.
    crew.started("writer")
    status, out, shown = set_key(OLD_KEY)
    assert status == 0 and "Restart" not in shown and "bot restart" not in out and "old key" not in out


def test_a_refused_value_that_is_saved_already_does_not_let_an_earlier_one_go(crew, set_key):
    """Both bots still run with the one before it."""
    crew.level.write_text(key_line(KEY, "lin-made-up-refused") + "\n")
    out = set_key("lin-made-up-refused", "yes")[1]
    assert crew.restarts == ["lead", "tester", "writer"]
    assert out.splitlines()[-1] == f"Keep the old {KEY} valid at its provider: this one is not known to work."


def test_a_first_key_makes_the_file_and_leaves_no_old_key_to_speak_of(crew, set_key):
    crew.level.unlink()
    crew.started("writer")
    crew.started("tester")
    status, out, _shown = set_key(NEW_KEY, "yes", "")
    assert status == 0 and read(crew.level) == {KEY: NEW_KEY}
    assert "old key" not in out and out.count("bot restart") == 2


# --- what the provider says --------------------------------------------------


def test_a_refused_key_can_be_saved_and_the_old_one_is_still_wanted(crew, set_key):
    status, out, shown = set_key("lin-made-up-refused", "yes", "yes")
    assert status == 0 and read(crew.level)[KEY] == "lin-made-up-refused"
    assert "the provider refuses it" in shown and "HTTP 401" in shown
    assert [data["key"] for _event, data in _events(crew, "key_problem_opened")] == [KEY]
    assert f"Keep the old {KEY} valid" in out and "delete" not in out
    # The bots are told to pause, and not that a restart would give them something better.
    assert {name for name, _ in crew.told} == {"key_problem_opened", "writer", "tester"}
    assert not any("next starts" in text for _name, text in crew.told)


def test_no_answer_is_not_told_as_a_refusal(crew, set_key, fake):  # noqa: F811
    fake.on("GET", "/linear/viewer", 503, "down")
    status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and read(crew.level)[KEY] == NEW_KEY
    assert "no answer" in shown and "refuses" not in shown
    assert not _events(crew, "key_problem_opened") and "delete" not in out


def test_a_test_that_breaks_stops_nothing(crew, set_key, monkeypatch):
    from claudlobby.key_checks import FleetPlan

    def broken(self):
        raise RuntimeError(NEW_KEY)

    monkeypatch.setattr(FleetPlan, "run", broken)
    status, out, shown = set_key(NEW_KEY, "yes", "")
    assert status == 0 and read(crew.level)[KEY] == NEW_KEY
    assert "RuntimeError" in shown and NEW_KEY not in out + shown


def test_a_value_the_key_is_tested_with_is_tested_through_that_key(crew, set_key, fake):  # noqa: F811
    """A project's number is no key, but the key's check reads it: the test runs with the new number,
    and no other key's provider is asked anything."""
    crew.needs["writer"] = [decl("TOKEN", "integration/example"), decl("PROJECT", "integration/example", secret=False)]
    crew.level.write_text(f"export TOKEN='made-up-token-1234'\nexport PROJECT='1'\n{key_line(KEY, OLD_KEY)}\n")
    crew.started("writer")
    fake.on("GET", "/example/projects/1", 404, {"error": "none"})
    fake.on("GET", "/example/projects/2", 200, {"ok": True})
    status, out, shown = set_key("2", "yes", "", words=("PROJECT",))
    assert status == 0 and "TOKEN" in shown and "works" in shown and read(crew.level)["PROJECT"] == "2"
    assert [seen.path for seen in fake.seen] == ["/example/projects/2"]
    # It is called a value, and nothing is said of a provider that could delete it.
    assert "runs with the old value" in _line(out, "writer") and "valid at its provider" not in out and CAN_GO not in out
    assert "tester" not in out + shown  # it does not use this one


def test_a_key_that_works_is_said_to_work_though_a_tools_use_of_it_has_no_check(crew, set_key):
    """The tool's bot comes first. The key still ends its problem, and the old one can go."""
    crew.needs["lead"] = [decl(KEY, "tool/bank")]
    _problem(crew)
    status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and re.search(r"Test +works", shown) and "Used by    lead, tester and writer" in shown
    assert "not known to work" not in out and CAN_GO in out.splitlines()[-1]
    assert [event for event, _data in _events(crew, "key_problem_recovered")] == ["key_problem_recovered"]


# --- levels ------------------------------------------------------------------


def test_a_bot_with_its_own_value_is_named_and_not_restarted_or_tested(crew, set_key, fake):  # noqa: F811
    own = crew.paths.bot_runtime("tester") / ".env"
    own.write_text(key_line(KEY, OLD_KEY) + "\n")
    crew.started("tester")
    status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and crew.restarts == ["lead", "writer"]
    assert f"Unchanged  tester keeps a value of its own, in {own}" in shown
    assert {seen.headers["authorization"] for seen in fake.seen} == {NEW_KEY}
    # Its own value is the one being replaced, so the old key is still in use, and that file has it.
    assert _line(out, "tester") == f"  tester runs with the old key, which is the value of its own in {own}."
    assert out.endswith(f"Keep the old {KEY} valid at its provider:\n  - tester runs with it{AGAIN.format('tester')}\n"
                        f"  - {own} has it, in line 1, so replace or delete it there first.\n")


def test_a_bot_that_began_before_its_own_line_has_the_old_key_and_is_offered_a_restart(crew, set_key):
    own = crew.paths.bot_runtime("tester") / ".env"
    own.write_text(key_line(KEY, "lin-made-up-third-key") + "\n")
    _status, out, shown = set_key(NEW_KEY, "yes", "writer")
    assert "Restart lead, tester and writer now?" in shown and "Used by    writer" in shown
    assert "runs with the old key" in _line(out, "tester") and "bot restart tester" in _line(out, "tester")
    assert out.splitlines()[-1].endswith("tester runs with it.")
    # Saved now, so nobody can say which key it was, but it is still not the bot's own.
    result = json.loads(set_key(NEW_KEY, "", as_json=True)[1])["data"]["keys"][0]
    assert (result["bots"][0]["runs_with"], result["keep_the_old_one"]) == ("another", None)
    row = json.loads(set_key(NEW_KEY, "yes", as_json=True)[1])["data"]["keys"][0]["bots"][0]
    assert (row["bot"], row["reads"], row["runs_with"], row["may_use_the_old_one"]) == ("tester", "own_value", "own", False)


@pytest.mark.parametrize("since", ["", None])
def test_a_line_taken_out_after_its_bot_began_leaves_a_bot_to_restart(crew, set_key, since):
    """As the command advises. The value is saved already, and the bot still runs with what its line said."""
    own = crew.paths.bot_runtime("tester") / ".env"
    own.write_text(key_line(KEY, "lin-made-up-third-key") + "\n")
    crew.started("tester")
    own.write_text(since) if since is not None else own.unlink()
    out = set_key(OLD_KEY, "")[1]
    assert "bot restart tester" in _line(out, "tester") and "runs with the new key." in _line(out, "writer")
    assert out.splitlines()[-1] == f"Keep the old {KEY} valid at its provider: tester runs with it."


# --- for one bot -------------------------------------------------------------


def test_a_key_for_one_bot_is_saved_in_its_own_file_and_hides_the_teams(crew, set_key, fake):  # noqa: F811
    own = crew.paths.bot_runtime("writer") / ".env"
    status, out, shown = set_key(NEW_KEY, "yes", "yes", words=(KEY, "--bot", "writer"))
    assert status == 0 and own.read_text() == key_line(KEY, NEW_KEY) + "\n" and crew.level.read_text() == BEFORE
    assert f"{KEY}, for writer alone\n  Used by    writer\n" in shown
    assert (f"  Saved in   {own}\n  Test       works: HTTP 200 from {fake.base[7:]}\n"
            "  Hides      the value of the team, for writer alone\n") in shown
    # The other bots of the team have the old one too, and a restart would give it to them again.
    assert crew.restarts == ["writer"] and "tester" not in shown
    assert out.splitlines()[:3] == [f"{KEY} is saved for writer alone, in {own}.",
                                    "  writer was restarted and runs with the new key.",
                                    f"Keep the old {KEY} valid at its provider:"]
    # Nothing asks a person to take the team's line away: the other bot lives on it.
    assert f"\n  - {crew.level} has it, in line 3, and other bots read it there, so give them another one first." in out
    assert f"  - tester runs with it{AGAIN.format('tester')}\n" in out
    assert f"  - lead runs with it, though it declares no use of it{AGAIN.format('lead')}\n" in out
    assert "delete it" not in out
    assert [seen.headers["authorization"] for seen in fake.seen] == [NEW_KEY]
    assert _events(crew, "key_changed") == [
        ("key_changed", {"key": KEY, "level": "bot", "bot": "writer", "action": "set", "by": "terminal"})]


def test_the_key_of_one_bot_is_replaced_and_no_other_one_is_let_go(crew, set_key):
    own = crew.paths.bot_runtime("writer") / ".env"
    own.write_text(f"# its own\n{key_line(KEY, 'lin-made-up-third-key')}\n")
    (crew.home / ".env").write_text(key_line(KEY, "lin-made-up-host-key") + "\n")
    crew.started("writer")
    status, out, shown = set_key(NEW_KEY, "yes", "yes", words=(KEY, "--bot", "writer"), as_json=True)
    data = json.loads(out)["data"]
    (its,) = data["keys"]
    assert status == 0 and own.read_text() == f"# its own\n{key_line(KEY, NEW_KEY)}\n"
    assert f"{own}, in place of the value there\n" in shown
    assert "  Hides      the values of this computer and the team, for writer alone\n" in shown
    assert (data["level"], data["bot"], its["saved"], its["keep_the_old_one"]) == ("bot", "writer", True, [])
    assert [(row["bot"], row["reads"], row["runs_with"]) for row in its["bots"]] == [("writer", "bot", "new")]


def test_a_bot_that_has_the_key_from_fleet_yaml_gets_none_from_its_own_file(crew, set_key, fake):  # noqa: F811
    crew.fleet.bots["writer"].env[KEY] = "lin-made-up-third-key"
    status, out, shown = set_key(NEW_KEY, "", words=(KEY, "--bot", "writer"))
    assert status == 0 and "Used by    no bot from here" in shown and "Hides" not in shown and fake.seen == []
    assert "Unchanged  writer keeps a value of its own, in the env: of writer in" in shown


@pytest.mark.parametrize("verb", ["set", "remove"])
@pytest.mark.parametrize("bot, why", [("lead", "lead reads no key by that name"), ("AKIA0MADEUP", "crew has no bot by that name")])
def test_a_bot_that_is_not_the_teams_or_does_not_use_the_key_is_refused_first(crew, at_a_terminal, verb, bot, why):
    status, out, shown = at_a_terminal(verb, words=(KEY, "--bot", bot))
    assert status == 3 and why in out and "AKIA" not in out + shown and len(shown.splitlines()) == 1
    assert not (crew.paths.bot_runtime("lead") / ".env").exists() and crew.level.read_text() == BEFORE


SHELLS = [shell for shell in ("bash", "zsh") if shutil.which(shell)]


@pytest.mark.parametrize("shell", SHELLS)
def test_a_bot_is_told_as_its_own_shell_read_the_files(crew, set_key, shell):
    """zsh reads past such a line, and bash ends there, so the same files give two bots two keys."""
    crew.shell = shell
    own = crew.paths.bot_runtime("tester") / ".env"
    own.write_text(f"OTHER=your(token)\n{key_line(KEY, 'lin-made-up-third-key')}\n")
    out = set_key(NEW_KEY, "yes", "yes")[1]
    has = crew.variables[crew.process[FLEET, "tester"]][KEY]
    assert has == (NEW_KEY if shell == "bash" else "lin-made-up-third-key")
    assert _line(out, "tester") == "  tester was restarted and runs with " + (
        "the new key." if has == NEW_KEY else f"the value of its own in {own}.")
    assert CAN_GO in out


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("line, elsewhere", [
    (f"{KEY}=$OTHER_KEY", "OTHER_KEY"), (f"{KEY}=lin-made-'up-old'-key-0001", None), (f"{KEY}=lin\\-made-up-old-key-0001", None)])
def test_an_old_key_written_in_a_form_that_only_a_shell_reads_is_known_from_the_bots(crew, set_key, shell, line, elsewhere):
    crew.shell = shell
    crew.level.write_text(f"OTHER_KEY='{OLD_KEY}'\n{line}\n" if elsewhere else f"{line}\n")
    crew.started("writer")
    crew.started("tester")
    out = set_key(NEW_KEY, "yes", "writer")[1]
    assert "runs with the old key" in _line(out, "tester") and CAN_GO not in out
    crew.level.write_text(f"OTHER_KEY='{OLD_KEY}'\n{line}\n" if elsewhere else f"{line}\n")
    crew.started("writer")
    out = set_key(NEW_KEY, "yes", "yes")[1]
    assert (CAN_GO in out) == (elsewhere is None)
    assert (f"{crew.level} has it, in line 1," in out) == bool(elsewhere)


def test_an_old_key_under_a_second_name_is_found_in_this_team_and_in_another(crew, set_key):
    """In a session, and in the files of a bot that is not running. Neither bot uses the name that is changed."""
    crew.needs["lead"] = [decl("SECOND", "integration/none")]
    crew.started("lead", SECOND=OLD_KEY)
    crew.another_team("dan", env={"THIRD": OLD_KEY})
    conf = crew.contexts[1].paths.bot_runtime("dan") / "bot.conf"
    conf.write_text(f"export THIRD='{OLD_KEY}'\n")
    crew.started("dan", team="others")
    out = set_key(NEW_KEY, "yes", "yes")[1]
    assert "- dan of others runs with it, as THIRD, until it restarts: claudlobby --fleet others bot restart dan." in out
    assert "\n  lead was restarted and no longer has the old key in its session.\n" in out and CAN_GO not in out
    assert f"- {conf} has it, in line 1, so replace or delete it first in the fleet's own files" in out
    crew.sessions["others", "dan"] = "absent"
    crew.process.pop(("others", "dan"))
    crew.level.write_text(BEFORE)
    crew.started("lead", SECOND=OLD_KEY)
    out = set_key(NEW_KEY, "yes", "")[1]
    assert "dan of others" not in out and "- lead runs with it, as LINEAR_API_KEY and SECOND.\n" in out
    assert f"- {conf} has it" in out and CAN_GO not in out


@pytest.mark.parametrize("verb", ["set", "remove"])
@pytest.mark.parametrize("answer", ["yes", "tester writer", ""])
def test_a_bot_that_declares_no_use_of_the_key_has_it_too_and_only_a_yes_restarts_it(crew, at_a_terminal, verb, answer):
    """The whole team's file is in every session, and any program there can use it."""
    status, out, shown = at_a_terminal(verb, *([NEW_KEY] * (verb == "set")), "yes", answer)
    asked = shown[shown.index("lead has the old"):]
    assert asked.startswith(f"lead has the old {KEY} in its session, though it declares no use of it.\n"
                            "A restart stops what lead, tester and writer of crew are doing. Each then goes on in the same "
                            "conversation.\nRestart lead, tester and writer now? Type yes for all, or the names of some, ")
    assert status == 0 and crew.restarts == {"yes": ["lead", "tester", "writer"], "": []}.get(answer, ["tester", "writer"])
    if answer == "yes":
        assert "\n  lead was restarted and no longer has the old key in its session.\n" in out and CAN_GO in out
    else:
        assert ("\n  lead has the old key in its session, though it declares no use of it. Only a restart takes it out: claudlobby "
                "--fleet crew bot restart lead\n") in out
        assert "lead runs with it, though it declares no use of it." in out and CAN_GO not in out


def test_a_bot_that_declares_no_use_of_the_key_and_was_not_seen_keeps_it(crew, set_key):
    crew.unseen("lead")
    status, out, _shown = set_key(NEW_KEY, "yes", "yes", as_json=True)
    (data,) = json.loads(out)["data"]["keys"]
    assert status == 0 and crew.restarts == ["tester", "writer"] and [row["bot"] for row in data["bots"]] == ["tester", "writer"]
    assert (data["keep_the_old_one"], data["not_looked_in"]) == ([
        "what lead runs with could not be seen, so restart it: claudlobby --fleet crew bot restart lead"], [])


BOTH = pytest.mark.parametrize("verb, typed", [("set", (NEW_KEY,)), ("remove", ())])
#: What it says of a file that another one names, and of a line that does not tell which.
NAMES = "  - {} has it too, and a file that the bots start from names that one, so give it another one first."
NOT_TOLD = "  - what {} names or reads, since its text does not tell which file that is.\n"


@BOTH
@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "GH_TOKEN"])
def test_a_bot_that_signs_in_with_the_old_key_keeps_it(crew, at_a_terminal, verb, typed, name):
    """Its start file makes that variable from this one, which no declaration says."""
    (crew.paths.bot_runtime("lead") / ".env").write_text(f"export {name}=${KEY}\n")
    crew.started("lead", **{name: OLD_KEY})
    crew.another_team("dan")
    crew.started("dan", team="others", **{name: OLD_KEY})
    out = at_a_terminal(verb, *typed, "yes", "tester writer")[1]
    assert f"  - lead runs with it, as {' and '.join(sorted((name, KEY)))}.\n" in out
    assert f"  - dan of others runs with it, as {name}, until it restarts: claudlobby --fleet others bot restart dan.\n" in out
    assert "tester runs with it" not in out and CAN_GO not in out


@BOTH
@pytest.mark.parametrize("says", ["the old key", "another key", "nothing", "that it is signed out"])
def test_this_computers_github_sign_in_is_looked_at_too(crew, at_a_terminal, tmp_path, verb, typed, says):
    """Any program on it can use that. What `gh` prints is said nowhere."""
    old, gh = "ghp_" + "madeupOLD" * 4, tmp_path / "gh"
    prints = {"the old key": f"echo {old}", "another key": "echo ghp_hushword", "nothing": "echo hushword-locked >&2; exit 1",
              "that it is signed out": "echo 'not logged in to hushword' >&2; exit 1"}[says]
    gh.write_text(f"#!/bin/sh\n{prints}\n")
    gh.chmod(0o700)
    crew.gh = str(gh)
    crew.level.write_text(key_line(KEY, old) + "\n")
    for name in crew.needs:
        crew.started(name)
    out, shown = at_a_terminal(verb, *typed, "yes", "yes")[1:]
    assert "hushword" not in out + shown and old not in out + shown
    if says == "the old key":
        assert out.splitlines()[-1] == (f"Keep the old {KEY} valid at its provider: this computer's GitHub sign-in is the same token, "
                                        "so sign `gh` in with another one first.")
    elif says == "nothing":
        assert out.endswith(NOT_ALL.format("  - this computer's GitHub sign-in, which could not be read.\n"))
    else:
        assert out.endswith(NOWHERE)


@BOTH
def test_the_folder_of_the_one_who_sends_the_alerts_is_looked_in(crew, at_a_terminal, verb, typed):
    path = crew.home / "alerts/.env"
    path.parent.mkdir()
    path.write_text(f"TELEGRAM_BOT_TOKEN={OLD_KEY}\n")
    crew.fleet.fleet_pulse = FleetPulseConfig(escalation_state_dir=str(path.parent))
    assert at_a_terminal(verb, *typed, "yes", "yes")[1].endswith(
        f"Keep the old {KEY} valid at its provider: {path} has it, in line 1, so replace or delete it there first.\n")


@BOTH
@pytest.mark.parametrize("where, line, holds", [
    *((where, line, True) for where in ("this team", "another team")
      for line in ("ANY_NAME_PATH={}", "export TELEGRAM_STATE_DIR={}", ". {}")),
    ("fleet.yaml", "ANY_NAME_PATH={}", True), ("fleet.yaml", "TELEGRAM_STATE_DIR={}", True), ("this team", "ANY_NAME_PATH={}", False)])
def test_the_file_that_a_start_file_names_is_looked_in_and_nothing_else_of_it_is_said(  # noqa: PLR0913
        crew, at_a_terminal, verb, typed, where, line, holds):
    path = crew.home / "HUSHDIR/key.env"
    path.parent.mkdir()
    path.write_text(f"HUSHNAME=hushword\nHUSHKEY={OLD_KEY if holds else 'hushword'}\n")
    named = path
    if "DIR" in line:
        named = path.parent
        path = path.rename(path.with_name(".env"))
    crew.another_team("dan")
    if where == "fleet.yaml":
        crew.fleet.bots["lead"].env[line.partition("=")[0]] = str(named)
    else:
        file = crew.contexts[where == "another team"].paths.bot_runtime("dan" if where == "another team" else "lead") / ".env"
        file.write_text(line.format(named) + "\n")
    for name in ("lead", "tester", "writer"):
        crew.started(name)
    out, shown = at_a_terminal(verb, *typed, "yes", "yes")[1:]
    if holds and where != "another team":  # and that bot has the old key, which it may be given again from there
        names = " and ".join(sorted((KEY, line.partition("=")[0].removeprefix("export "))))
        also = f", as {names}, from {path}" if "=" in line and where == "this team" else ""  # its variable leads there too
        assert out.endswith(
            f"\n  - lead runs with it{also}, though it declares no use of it{AGAIN.format('lead')}\n{NAMES.format(path)}\n")
        assert crew.restarts == ["tester", "writer"]
    else:
        assert out.endswith(f"\nKeep the old {KEY} valid at its provider:{NAMES[3:].format(path)}\n" if holds else
                            NOWHERE.replace(LOOKED, LOOKED + IN_THESE.format(path)))
        assert crew.restarts == ["lead", "tester", "writer"]
    assert "hushword" not in out + shown and "HUSHNAME" not in out + shown and "HUSHKEY" not in out + shown


@BOTH
@pytest.mark.parametrize("line", [". secrets.env", "bash -c '. secrets.env; run'", ". $(touch ran; echo secrets.env)",
                                  "ANY_NAME_PATH=$(touch ran)/key"])
def test_a_line_that_does_not_tell_its_file_is_not_run_and_is_said_not_to_be_looked_in(  # noqa: PLR0913
        crew, at_a_terminal, monkeypatch, tmp_path, verb, typed, line):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "secrets.env").write_text(f"SECOND={OLD_KEY}\n")
    path = crew.paths.bot_runtime("lead") / ".env"
    crew.down("lead")  # so no session shows what that line gave
    path.write_text(f"A=1\n{line}\n")
    out = at_a_terminal(verb, *typed, "yes", "yes")[1]
    assert out.endswith(NOT_ALL.format(NOT_TOLD.format(f"line 2 of {path}")))
    assert not (tmp_path / "ran").exists()


@BOTH
@pytest.mark.parametrize("place", [".env", "bot.conf", ".mcp.json", ".claude/settings.json", "what a variable names"])
@pytest.mark.parametrize("what", ["a pipe", "a folder", "a link to itself", "a link to what is gone", "too large", "not readable"])
def test_what_stands_in_the_place_of_a_file_neither_hangs_nor_stops_it(crew, at_a_terminal, verb, typed, place, what):  # noqa: PLR0913
    folder = crew.paths.bot_runtime("lead")
    path = folder / ("odd" if " " in place else place)
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    if " " in place:
        (folder / ".env").write_text(f"ANY_NAME_PATH={path}\n")
    {"a pipe": lambda: os.mkfifo(path), "a folder": path.mkdir, "a link to itself": lambda: path.symlink_to(path),
     "a link to what is gone": lambda: path.symlink_to("/none/key.env"),
     "too large": lambda: path.touch() or os.truncate(path, 16 * 1024 * 1024 + 1), "not readable": lambda: path.touch(0)}[what]()
    status, out, _shown = at_a_terminal(verb, *typed, "yes", "yes")
    assert status == 0 and read(crew.level).get(KEY) == (NEW_KEY if verb == "set" else None)
    if " " not in place:
        assert f"Keep the old {KEY} valid at its provider" in out and f" {path} could not be read, and may have it.\n" in out
    elif what == "a folder":  # in which it is the file of variables that counts, and there is none
        assert out.endswith(NOWHERE)
    else:
        assert out.endswith(NOT_ALL.format(f"  - {path}, which is too large or could not be read.\n"))


@BOTH
def test_a_secret_file_in_a_linked_folder_that_is_away_keeps_the_old_key(crew, at_a_terminal, verb, typed):
    crew.fleet.bots["lead"].secret_files["ONE_FILE"] = "secrets/one"
    path = crew.paths.fleet_config_dir / "secrets/one"
    path.parent.symlink_to(crew.home / "a-disk")
    assert at_a_terminal(verb, *typed, "yes", "yes")[1].endswith(
        f"Keep the old {KEY} valid at its provider: {path} could not be read, and may have it.\n")


@BOTH
@pytest.mark.parametrize("team", ["this team", "another team"])
def test_an_odd_text_in_a_file_neither_hangs_nor_stops_it(crew, at_a_terminal, verb, typed, team):
    """A quote that nobody closed, half a character in a path, and a command with very many empty lines."""
    crew.another_team("dan")
    crew.down("dan", "others")
    paths, name = crew.contexts[team == "another team"].paths, "dan" if team == "another team" else "lead"
    (paths.bot_runtime(name) / ".env").write_text('GREETING="Hello to everybody who reads this line' + " and to you" * 20_000 + "\n")
    odd = paths.bot_runtime(name) / ".mcp.json"
    odd.write_text('{"mcpServers": {"bank": {"command": "bank", "args": ["-c", "%s"], "env": {"KEY_PATH": "/keys/\\udc80"}}}}' % (
        "\\n" * 100_000))
    began = time.monotonic()
    status, out, _shown = at_a_terminal(verb, *typed, "yes", "yes")
    assert status == 0 and out.endswith(NOT_ALL.format(NOT_TOLD.format(f"a variable or a command in {odd}")))
    assert time.monotonic() - began < 20


@BOTH
def test_the_files_that_it_found_named_and_looked_in_are_listed(crew, at_a_terminal, tmp_path, verb, typed):
    """And no others: neither what is not there, nor what this program is installed with."""
    program = tmp_path / "installed"
    object.__setattr__(crew.paths, "package", replace(crew.paths.package, installation=SimpleNamespace(
        directory=program, data_root=crew.root)))
    files = [crew.home / "My Keys/one", crew.home / "two", program / "src/a-hook.sh"]
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("nothing\n")
    (crew.paths.bot_runtime("lead") / ".mcp.json").write_text(json.dumps({"mcpServers": {"bank": {
        "command": "bank", "args": [f"--key-file={files[0]}", f"--more={crew.home}/none"]}}}))
    (crew.paths.bot_runtime("lead") / ".env").write_text(f"bash -c '. {files[1]}; run'\n")
    (crew.paths.bot_runtime("lead") / ".claude").mkdir()
    (crew.paths.bot_runtime("lead") / ".claude/settings.json").write_text(json.dumps({"hooks": {"Stop": str(files[2])}}))
    assert at_a_terminal(verb, *typed, "yes", "yes")[1].endswith(
        NOWHERE.replace(LOOKED, LOOKED + IN_THESE.format(f"{files[1]}, {files[0]}")))


@BOTH
@pytest.mark.parametrize("there", [True, False])
def test_a_file_that_a_running_bots_variable_names_is_looked_in(crew, at_a_terminal, verb, typed, there):
    """Whatever the files say that the bot started from: they can have changed since."""
    (path := crew.home / "made-up.conf").write_text(f"token {OLD_KEY}\n")
    path.chmod(0o600 if there else 0)
    crew.another_team("dan")
    crew.started("dan", "others", ITS_CONF=str(path))
    out = at_a_terminal(verb, *typed, "yes", "yes")[1]
    assert (f"valid at its provider: dan of others runs with it, as ITS_CONF, from {path}, until it restarts: claudlobby --fleet "
            "others bot restart dan.\n" in out) if there else out.endswith(NOT_ALL.format(
                f"  - {path}, which is too large or could not be read.\n")) or os.geteuid() == 0


@BOTH
def test_a_named_file_in_a_closed_folder_is_said_not_to_be_looked_at_and_a_large_program_is_none(crew, at_a_terminal, verb, typed):
    folder, program = crew.home / "closed", crew.home / "a-program"
    folder.mkdir()
    program.touch(0o700)
    os.truncate(program, 2 * 1024 * 1024)
    (crew.paths.bot_runtime("lead") / ".mcp.json").write_text(json.dumps({"mcpServers": {"bank": {
        "command": str(program), "env": {"key": str(folder / "a-key")}}}}))
    folder.chmod(0)
    try:
        out = at_a_terminal(verb, *typed, "yes", "yes")[1]
    finally:
        folder.chmod(0o700)
    said = f"the file that a variable or a command in {crew.paths.bot_runtime('lead') / '.mcp.json'} names in {folder}"
    assert out.endswith(NOT_ALL.format(f"  - {said}, which this account cannot look into.\n")) or os.geteuid() == 0


@BOTH
@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("place, text", [
    (".env", "export KEY_FILE={0}/k BANK_TOKEN={1}"), (".env", "KEY_FILE={0}/k; BANK_TOKEN={1}"), (".env", ". {0}/k  # {1}"),
    (".env", "run --from {0}/k \\\n  --token {1}"), ("bot.conf", "KEY_FILE={0}/k BANK_TOKEN={1}"),
    (".mcp.json", '{{"mcpServers": {{"bank": {{"command": "sh", "args": ["-c", "exec {0}/k --token {1}"]}}}}}}'),
    (".claude/settings.json", '{{"apiKeyHelper": "{0}/k --password {1}"}}'),
    (".claude/settings.json", '{{"hooks": {{"Stop": [{{"hooks": [{{"command": "sudo {0}/k/{1}"}}]}}]}}}}'), ("fleet.yaml", "{0}/k {1}")])
def test_nothing_that_stands_behind_a_path_in_a_closed_folder_is_said(  # noqa: PLR0913
        crew, at_a_terminal, verb, typed, as_json, place, text):
    """Whether there is a file by that name cannot be told, and it can be a key as well: of another service, or the old one."""
    folder, path = crew.home / "closed", crew.paths.bot_runtime("lead") / place
    folder.mkdir()
    folder.chmod(0)
    if place == "fleet.yaml":
        crew.fleet.bots["lead"].env["KEY_FILE"] = text.format(folder, "hushword")
    try:
        for word in ("hushword", OLD_KEY):
            if place != "fleet.yaml":
                path.parent.mkdir(exist_ok=True)
                path.write_text(text.format(folder, word) + "\n")
            crew.level.write_text(BEFORE)
            crew.started("lead")
            out, shown = at_a_terminal(verb, *typed, "yes", "yes", as_json=as_json)[1:]
            assert "hushword" not in out + shown and OLD_KEY not in out + shown
            assert f"names in {folder}, which this account cannot look into" in out or word == OLD_KEY or os.geteuid() == 0
    finally:
        folder.chmod(0o700)


@BOTH
def test_a_private_key_is_known_in_a_session_whose_file_had_it_in_one_line(crew, at_a_terminal, verb, typed):
    pem = "-----BEGIN PRIVATE KEY-----\nTUFERS1VUC1PTkUxTUFERS1VUC1PTkUxTUFERS1VUC1PTkU=\n-----END PRIVATE KEY-----"
    line = pem.replace("\n", "\\n")
    crew.level.write_text(f"{KEY}='{line}'\n")
    for name in crew.needs:
        crew.started(name)
    crew.another_team("dan")
    crew.started("dan", team="others", THIRD=pem)
    out, shown = at_a_terminal(verb, *typed, "yes", "yes")[1:]
    assert out.splitlines()[-1].startswith(f"Keep the old {KEY} valid at its provider: dan of others runs with it, as THIRD, until")
    assert "ending in ----" not in shown  # which says nothing of it


@BOTH
def test_a_short_key_is_said_not_to_be_looked_for_inside_another_text(crew, at_a_terminal, verb, typed):
    crew.level.write_text(f"{KEY}=ab12cd\nOTHER=grab12cdef\n")
    for name in crew.needs:
        crew.started(name)
    assert at_a_terminal(verb, *typed, "yes", "yes")[1].endswith(
        NOT_ALL.format("  - a longer text with it inside, since it is too short to tell that from chance.\n"))


TOKEN = "12345678:made-up-telegram-token"
CHANNEL = "  - what the Telegram channel of {} read in its own folder when it started.\n"


@BOTH
def test_what_the_channel_of_another_teams_bot_read_at_its_start_is_said_not_to_be_known(crew, at_a_terminal, verb, typed):
    """Its folder can have another token by now, or none, and its session has none that tells."""
    crew.level.write_text(f"{KEY}={TOKEN}\n")
    for name in crew.needs:
        crew.started(name)
    crew.another_team("dan", telegram=True, handle="dan")
    for has, said in ((TOKEN[:-1] + "x", False), ("", True)):
        crew.started("dan", team="others", TELEGRAM_BOT_TOKEN=has)
        out = at_a_terminal(verb, *typed, "yes", "yes")[1]
        assert (CHANNEL.format("dan of others") in out) == said and out.endswith(NOWHERE) == (not said)
        crew.level.write_text(f"{KEY}={TOKEN}\n")
        for name in crew.needs:
            crew.started(name)
    crew.down("dan", "others")  # and one that does not run reads its folder when it starts
    assert at_a_terminal(verb, *typed, "yes", "yes")[1].endswith(NOWHERE)


@pytest.mark.parametrize("token, said", [(TOKEN, True), (OLD_KEY, False)])
def test_so_is_what_the_channel_of_a_bot_of_this_team_read(crew, at_a_terminal, token, said):
    """One that was restarted here read what its folder has now."""
    for name in ("lead", "writer"):
        crew.fleet.bots[name] = bot(name, telegram=True, handle=name)
    crew.level.write_text(key_line(KEY, NEW_KEY) + "\n")
    (crew.paths.bot_runtime("writer") / ".env").write_text(f"{KEY}={token}\n")
    for name in crew.needs:
        crew.started(name)
    out = at_a_terminal("remove", "yes", "yes", words=(KEY, "--bot", "writer"))[1]
    assert crew.restarts == ["writer"] and (CHANNEL.format("lead") in out) == said and CAN_GO in out
    assert CHANNEL.format("writer") not in out


@BOTH
@pytest.mark.parametrize("line", ["declare -x {}={}", "if true; then export {}={}; fi", ". {2}"])
def test_a_key_of_a_bots_own_in_a_form_that_only_a_shell_reads_is_not_the_old_one(  # noqa: PLR0913
        crew, at_a_terminal, tmp_path, verb, typed, line):
    """Nobody is to delete it, or to stop that bot for it. What it runs with is not what was saved here."""
    crew.shell, live, more = "bash", "lin-made-up-live-key", tmp_path / "live.env"
    more.write_text(f"{KEY}={live}\n")
    own = crew.paths.bot_runtime("tester") / ".env"
    own.write_text(line.format(KEY, live, more) + "\n")
    crew.started("tester")
    out, shown = at_a_terminal(verb, *typed, "yes", "yes")[1:]
    assert f"{own} has it" not in out and f"{more} has it" not in out and "tester runs with it" not in out and live not in out + shown
    assert CAN_GO not in out and "runs with another key" in _line(out, "tester")


@BOTH
def test_each_line_that_goes_had_an_old_key(crew, at_a_terminal, verb, typed):
    """A bot can have started before the last one was written."""
    crew.level.write_text(f"{KEY}=lin-made-up-first-line\n{key_line(KEY, OLD_KEY)}\n")
    for name in crew.needs:
        crew.started(name)
    crew.another_team("dan")
    crew.started("dan", team="others", THIRD="lin-made-up-first-line")
    out = at_a_terminal(verb, *typed, "yes", "yes")[1]
    assert crew.level.read_text().count(KEY) == (verb == "set")
    assert out.splitlines()[-1].startswith(f"Keep the old {KEY} valid at its provider: dan of others runs with it, as THIRD, ")


@BOTH
def test_a_bot_that_restarted_by_itself_with_another_key_keeps_the_old_one(crew, at_a_terminal, verb, typed):
    """It began while the question stood open, and what it got then is not what was tested."""
    own = crew.paths.bot_runtime("tester") / ".env"

    def meanwhile() -> str:
        own.write_text(key_line(KEY, "lin-made-up-refused") + "\n")
        crew.started("tester")
        return "yes"

    out = at_a_terminal(verb, *typed, "yes", meanwhile)[1]
    assert f"Keep the old {KEY} valid at its provider" in out and CAN_GO not in out
    assert ("tester has not been seen with this one." if verb == "set" else "what the bots get instead has changed since") in out


@pytest.mark.parametrize("where", ["its own file", "a file of the team"])
def test_no_restart_is_offered_for_an_old_key_that_a_file_gives_a_bot_again(crew, set_key, where):
    """It would stop its work for nothing. What has to go first is said."""
    path = crew.paths.bot_runtime("lead") / ".env" if where == "its own file" else crew.level
    path.write_text((path.read_text() if path.exists() else "") + f"SECOND={OLD_KEY}\n")
    crew.started("lead")
    out, shown = set_key(NEW_KEY, "yes", "yes")[1:]
    assert crew.restarts == ["tester", "writer"] and "lead" not in shown.partition("Save it?")[2]
    assert f"{AGAIN.format('lead')}\n" in out and "Only a restart takes it out" not in out
    assert f"  - {path} has it, in line {len(path.read_text().splitlines())}, so replace or delete it there first." in out


@pytest.mark.parametrize("where, value", [("env", "lin-made-up-third-key"), ("secret_files", "secrets/linear"), ("env", "")])
def test_what_fleet_yaml_gives_a_bot_wins_over_every_env_file(crew, set_key, where, value):
    """`bot.conf` has it and is read last, so that bot keeps it, whatever is saved here or in the bot's own .env."""
    folder, whose = crew.paths.bot_runtime("tester"), ", or of defaults:," if where == "secret_files" else ""
    place = f"in the {where}: of tester{whose} in {crew.paths.fleet_yaml}"
    setattr(crew.fleet.bots["tester"], where, {KEY: value})
    (folder / ".env").write_text(key_line(KEY, OLD_KEY) + "\n")
    gives = crew.paths.fleet_config_dir / value if where == "secret_files" else value
    (folder / "bot.conf").write_text(f"export {KEY}='{gives}'\n")
    crew.started("tester")
    out, shown = set_key(NEW_KEY, "yes", "yes")[1:]
    assert crew.restarts == ["lead", "writer"] and "Used by    writer" in shown and place in shown
    if value:
        assert _line(out, "tester") == f"  tester runs with the value of its own {place}."
    else:
        assert f"runs without {KEY}." in _line(out, "tester")
        assert f"{place} is empty" in out and "Delete that line and apply that with `claudlobby host update apply`, then" in out
    assert f"{folder / '.env'} has it, in line 1," in out  # which is of no use to it, and still holds the old key


@pytest.mark.parametrize("name", [".claude/settings.json", ".claude/settings.local.json", "the account's settings"])
def test_a_value_in_claudes_settings_wins_over_the_session(crew, set_key, name):
    """So nobody can say which key that bot's connectors get by its session, and it keeps the one there."""
    crew.fleet.accounts = {"default": str(crew.home / ".claude"), "testers": str(crew.home / "testers")}
    crew.fleet.bots["tester"].account = "testers"
    path = crew.home / "testers/settings.json" if "account" in name else crew.paths.bot_runtime("tester") / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"env": {KEY: "lin-made-up-third-key"}}))
    out, shown = set_key(NEW_KEY, "yes", "yes")[1:]
    assert f"Unchanged  tester keeps a value of its own, in {path}" in shown and "Used by    writer" in shown
    assert crew.restarts == ["lead", "tester", "writer"]  # it had the old key in its session
    assert _line(out, "tester") == ("  tester was restarted and gets the value of its own in "
                                    f"{path}, which wins over what its session has.")
    assert CAN_GO in out and "lin-made-up-third-key" not in out + shown


def test_the_last_of_claudes_settings_files_is_the_one_that_wins(crew):
    """In the order Claude reads them: the account's, the bot folder's two, and the computer's."""
    folder = crew.paths.bot_runtime("tester") / ".claude"
    folder.mkdir()
    (crew.home / ".claude").mkdir(exist_ok=True)
    for path in (crew.home / ".claude/settings.json", folder / "settings.json", folder / "settings.local.json",
                 crew.home / "managed-settings.json"):
        path.write_text(json.dumps({"env": {KEY: f"made-up, of {path}"}}))
        assert connector_changes._own_line(crew.contexts[0], "tester", KEY, None, "fleet") == (
            connector_changes.SETTINGS, str(path), f"made-up, of {path}")


def _telegram_writer(crew, fake) -> Path:  # noqa: F811
    """``writer`` is a Telegram bot with no token by the name that is changed: its channel's folder has the token."""
    fake.on("GET", r"/tg/bot.+/getMe", 200, {"ok": True, "result": {"username": "writer"}})
    crew.fleet.bots["writer"] = bot("writer", telegram=True, handle="writer", token_env="WRITER_TG")
    crew.needs["writer"] = [decl("WRITER_TG", "telegram/writer")]
    path = crew.home / ".claude/channels/telegram-writer/.env"
    path.parent.mkdir(parents=True)
    path.write_text("TELEGRAM_BOT_TOKEN=made-up-old-token\n")
    crew.started("writer")
    return path


@pytest.mark.parametrize("folders_file", ["stays", "cannot be read", "is gone"])
def test_a_telegram_token_in_the_channels_own_folder_is_the_old_key(crew, set_key, fake, folders_file):  # noqa: F811
    """The channel reads that folder while the bot's own variable is unset."""
    path = _telegram_writer(crew, fake)
    if folders_file == "cannot be read":
        path.write_bytes(b"TELEGRAM_BOT_TOKEN=\xff\n")
    out = set_key("made-up-new-token", "yes", lambda: folders_file == "is gone" and path.unlink() or "yes", words=("WRITER_TG",))[1]
    assert _line(out, "writer") == "  writer was restarted and runs with the new key."
    assert {"stays": f"\nKeep the old WRITER_TG valid at its provider: {path} has it, in line 1, so replace or delete it there",
            "cannot be read": f"\nKeep the old WRITER_TG valid at its provider: what it was cannot be told from {path}",
            "is gone": "\nThe old WRITER_TG was not found. This looked at "}[folders_file] in out
    assert (CAN_GO in out) == (folders_file == "is gone")


def test_a_telegram_bot_that_runs_on_with_its_channel_folders_token_keeps_that_valid(crew, set_key, fake):  # noqa: F811
    """Its session has no token, and its channel read the folder when it began, so the file can be gone by now."""
    path = _telegram_writer(crew, fake)
    out = set_key("made-up-new-token", "yes", lambda: path.unlink() or "", words=("WRITER_TG",))[1]
    assert crew.restarts == [] and "runs without WRITER_TG" in _line(out, "writer")
    assert out.splitlines()[-1] == ("Keep the old WRITER_TG valid at its provider: what writer's Telegram channel runs with is not "
                                    "in its session, and it read its token when it started, so restart it: claudlobby --fleet crew "
                                    "bot restart writer.")


def test_the_token_of_a_channel_that_was_not_restarted_since_its_folder_was_emptied_is_kept(crew, at_a_terminal, fake):  # noqa: F811
    """It moved from the folder to the team's file, so no file has the one that the channel read, and neither has a session."""
    path = _telegram_writer(crew, fake)
    path.unlink()
    for verb, *answers in (("set", "made-up-new-token", "yes", ""), ("remove", "yes")):
        crew.level.write_text("WRITER_TG=made-up-old-token\n")
        out = at_a_terminal(verb, *answers, words=("WRITER_TG",))[1]
        assert "what writer's Telegram channel runs with is not in its session, and it read its token when" in out
        assert CAN_GO not in out and crew.restarts == []


def test_the_token_of_a_plain_telegram_bot_can_be_saved_again(crew, at_a_terminal, fake):  # noqa: F811
    """No line of fleet.yaml names that variable, which its plugin reads."""
    fake.on("GET", r"/tg/bot.+/getMe", 200, {"ok": True, "result": {"username": "writer"}})
    crew.fleet.bots["writer"], crew.needs["writer"] = bot("writer", telegram=True, handle="writer"), []
    words = ("TELEGRAM_BOT_TOKEN", "--bot", "writer")
    crew.started("writer")
    status, out, shown = at_a_terminal("set", "made-up-new-token", "yes", "yes", words=words)
    assert status == 0 and "  Used by    writer\n" in shown and "  Test       works: " in shown
    assert _line(out, "writer") == "  writer was restarted and runs with the new key."


def test_a_telegram_token_counts_under_the_channels_name_and_cannot_be_saved_under_it(crew, set_key, fake):  # noqa: F811
    _telegram_writer(crew, fake)
    crew.started("writer", TELEGRAM_BOT_TOKEN="made-up-old-token")
    out = set_key("made-up-new-token", "yes", "", words=("WRITER_TG",))[1]
    assert "- writer runs with it, as TELEGRAM_BOT_TOKEN." in out
    before = crew.level.read_text()
    status, out, shown = set_key(words=("TELEGRAM_BOT_TOKEN",))
    assert status == 3 and "WRITER_TG" in out and "New value" not in shown and crew.level.read_text() == before


@pytest.mark.parametrize("name", [".mcp.json", ".claude/settings.json", ".claude/settings.local.json",
                                  "the account's settings.json", "the account's .claude.json", "the account's .config.json",
                                  "the home folder's .claude.json"])
def test_a_connectors_own_value_is_found_in_the_file_that_gives_it(crew, set_key, name):
    """The session does not have it, so only the file can tell."""
    path = {"the account's settings.json": crew.home / ".claude/settings.json",
            "the account's .claude.json": crew.home / ".claude/.claude.json",
            "the home folder's .claude.json": crew.home / ".claude.json",
            "the account's .config.json": crew.home / ".claude/.config.json"}.get(name, crew.paths.bot_runtime("lead") / name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"env": {"SECOND": OLD_KEY}}, indent=2))
    out = set_key(NEW_KEY, "yes", "yes")[1]
    last = out.splitlines()[-1]
    assert f"- lead runs with it, though it declares no use of it{AGAIN.format('lead')}\n" in out
    assert last.startswith(f"  - {path} has it, in line 3,")
    assert last.endswith("so replace or delete it there first, and restart the bots that start from it.") == (
        name != ".mcp.json")


def test_an_old_key_the_whole_computer_has_is_not_let_go(crew, set_key):
    """Other teams read it there, whatever the bots of this one run with."""
    (crew.home / ".env").write_text(key_line(KEY, OLD_KEY) + "\n")
    crew.level.write_text("")
    _status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert "  Hides      the value of this computer, for this team alone\n" in shown and OLD_KEY[-4:] not in out
    assert f"  - {crew.home / '.env'} has it, in line 1," in out.splitlines()[-1]
    # Another key there is not the old one, and says nothing about it.
    (crew.home / ".env").write_text(key_line(KEY, "lin-made-up-host-key") + "\n")
    crew.level.write_text(BEFORE)
    crew.started("lead")
    assert set_key(NEW_KEY, "yes", "yes")[1].endswith(NOWHERE)


def test_an_earlier_line_that_only_a_shell_reads_keeps_the_old_key(crew, set_key):
    """It goes too, and a bot that began before the last one was written can have what it gave."""
    crew.shell = "bash"
    crew.level.write_text(f"{KEY}=lin\\-made-up-one\n{key_line(KEY, OLD_KEY)}\n")
    for name in crew.needs:
        crew.started(name)
    out = set_key(NEW_KEY, "yes", "yes")[1]
    assert CAN_GO not in out and f"what it was cannot be told from {crew.level}" in out
    assert read(crew.level) == {KEY: NEW_KEY}


def test_a_bot_whose_own_line_is_empty_has_no_key_and_is_told_which_line(crew, set_key):
    own = crew.paths.bot_runtime("tester") / ".env"
    own.write_text(f"export {KEY}=\n")
    crew.started("tester")
    status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and crew.restarts == ["lead", "writer"] and re.search(rf"No key +tester: an empty line in {own}", shown)
    assert f"runs without {KEY}." in _line(out, "tester") and f"The line for {KEY} in {own} is empty" in out
    assert "Delete that line, then restart it: claudlobby --fleet crew bot restart tester" in out and CAN_GO in out


def test_a_key_every_bot_has_for_itself_is_not_tested_and_that_is_why(crew, set_key, fake):  # noqa: F811
    for name in ("writer", "tester"):
        (crew.paths.bot_runtime(name) / ".env").write_text(key_line(KEY, OLD_KEY) + "\n")
        crew.started(name)
    status, _out, shown = set_key(NEW_KEY, "yes", "")
    assert status == 0 and "no bot reads it from here" in shown and "nothing checks" not in shown and fake.seen == []


def test_a_line_that_would_keep_the_bots_on_another_levels_key_is_named_first(crew, set_key):
    crew.level.write_text(f"# one\nOTHER=<your-token>\n{key_line(KEY, OLD_KEY)}\n")
    # With no other level's value, the bots do get the key, so nothing stops it (tests/test_env_writer.py).
    assert set_key(NEW_KEY, "yes", "")[0] == 0
    (crew.home / ".env").write_text(key_line(KEY, "lin-made-up-host-key") + "\n")
    before = crew.level.read_text()
    status, out, shown = set_key()  # refused before a value is asked for
    assert status == 4 and f"line 2 of {crew.level}" in out and "your-token" not in out + shown
    assert crew.level.read_text() == before
    # An empty one there would leave the bots with no key at all.
    (crew.home / ".env").write_text(f"{KEY}=\n")
    assert set_key()[0] == 4 and crew.level.read_text() == before
    # Its own line is the one replaced, so it is in nobody's way.
    crew.level.write_text(f"{KEY}=<your-token>\n")
    assert set_key(NEW_KEY, "yes", "")[0] == 0 and read(crew.level) == {KEY: NEW_KEY}


def _session_reads(crew, shell: str) -> str:
    """What a bot's own shell has of the key once it read both levels."""
    script = f'. "{crew.home}/.env"; . "{crew.level}"; printf %s "${KEY}"'
    return subprocess.run([shell, "-c", script], stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout


@pytest.mark.parametrize("above, below", [
    ("A=1\n", "B=2\n"),
    ("OTHER=<your-token>\n", ""),
    ("if true; then\n", "B=2\n"),
    ("f() {\n", "B=2\n"),
    (": <<END\n", ""),
    ("", "OTHER=<your-token>\n"),
    ("", "if true; then\n"),
    ("", "f() {\n"),
])
def test_only_what_keeps_a_bots_shell_from_the_key_is_refused(crew, set_key, above, below):
    """Held against the shells themselves. What is broken below the key keeps none from it."""
    (crew.home / ".env").write_text(key_line(KEY, "lin-made-up-host-key") + "\n")
    crew.level.write_text(f"{above}{key_line(KEY, OLD_KEY)}\n{below}")
    had = {shell: _session_reads(crew, shell) for shell in ("bash", "zsh") if shutil.which(shell)}
    refused = set(had.values()) == {"lin-made-up-host-key"}
    assert refused or set(had.values()) == {OLD_KEY}, had
    status, out, shown = set_key(*(() if refused else (NEW_KEY, "yes", "yes")))
    if refused:
        assert status == 4 and "nothing was changed" in out and "New value" not in shown and "your-token" not in out
    else:
        assert status == 0 and {_session_reads(crew, shell) for shell in had} == {NEW_KEY}


def test_a_new_key_after_something_that_has_no_end_is_refused(crew, set_key):
    """It would go last, inside what is open."""
    (crew.home / ".env").write_text(key_line(KEY, "lin-made-up-host-key") + "\n")
    crew.level.write_text("A=1\nif true; then\nB=2\n")
    status, out, _shown = set_key()
    assert status == 4 and ("has no end" in out or f"line 2 of {crew.level}" in out)  # newer shells name the line


def test_a_bot_that_restarted_by_itself_meanwhile_is_told_as_it_runs_now(crew, set_key):
    """A yes is for a bot that runs without the new key, so one that has it by then is left alone."""
    out = set_key(NEW_KEY, "yes", lambda: crew.started("tester") or "yes")[1]
    assert crew.restarts == ["lead", "writer"] and _line(out, "tester") == "  tester runs with the new key." and CAN_GO in out


def test_a_bot_that_restarts_while_it_is_looked_at_was_not_seen(crew, set_key, monkeypatch):
    """What was read is of a session that is gone, and what is said has to fit the one that runs."""
    have = crew.variables.get

    def read_and_restart(process):
        found = have(process)
        if crew.restarts and process == crew.process[FLEET, "tester"]:
            crew.started("tester")
        return found

    monkeypatch.setattr("claudlobby.session_environment.read", read_and_restart)
    out = set_key(NEW_KEY, "yes", "yes")[1]
    assert "was restarted and could not be looked at" in _line(out, "tester") and CAN_GO not in out
    assert "runs with the new key" in _line(out, "writer")


@pytest.mark.parametrize("verb", ["set", "remove"])
def test_a_level_file_that_cannot_be_read_is_named_and_nothing_is_asked(crew, at_a_terminal, verb):
    crew.level.chmod(0)
    status, out, shown = at_a_terminal(verb)
    crew.level.chmod(0o600)
    assert status != 0 and str(crew.level) in out and "could not be read" in out and KEY not in out
    assert shown == "Checking this computer's services first. This can take some seconds."
    assert crew.level.read_text() == BEFORE and _events(crew, "key_changed") == []


def test_a_linked_file_is_refused_before_a_value_is_asked_for(crew, set_key, tmp_path):
    real = tmp_path / "elsewhere.env"
    crew.level.rename(real)
    crew.level.symlink_to(real)
    status, out, shown = set_key()
    assert status == 4 and "symlink" in out and "New value" not in shown and real.read_text() == BEFORE


# --- after the save ----------------------------------------------------------


def test_a_plane_that_is_down_does_not_stop_or_hide_the_save(tmp_path, fake, crew, set_key):  # noqa: F811
    (crew.root / "state/plane").rename(tmp_path / "plane-away")
    (crew.root / "state/plane").write_text("not a folder")
    status, out, _shown = set_key(NEW_KEY, "yes", "writer")
    assert status == 0 and read(crew.level)[KEY] == NEW_KEY and crew.restarts == ["writer"]
    assert out.startswith(f"{KEY} is saved") and out.count("was not recorded") == 2
    assert "host credentials check" in out  # what to do about it


@pytest.mark.parametrize("telegram, told", [("unconfigured", False), ("carrier_accepted", False), ("failed", True)])
def test_the_notifiers_own_lines_stay_off_the_screen(crew, set_key, monkeypatch, telegram, told):
    def notify(_context, _check, event, _text):
        print(f"fleet-notify: root=/somewhere status={telegram}", file=sys.stderr)
        return f"{event}: manager submitted, telegram {telegram}"

    _problem(crew)
    monkeypatch.setattr(key_problems, "_notify", notify)
    _status, out, shown = set_key(NEW_KEY, "yes", "")
    assert "fleet-notify" not in out + shown
    assert ("did not reach the Telegram chat" in out) == told


def test_a_bot_the_message_did_not_reach_is_named(crew, set_key, monkeypatch):
    _problem(crew)
    monkeypatch.setattr(key_problems, "_deliver", lambda _c, name, _text: f"{name}: " + (
        "failed" if name == "tester" else "submitted"))
    out = set_key(NEW_KEY, "yes", "")[1]
    assert "did not reach tester." in out


def test_a_change_the_plane_takes_later_is_said_to_wait(crew, set_key, monkeypatch):
    from claudlobby.plane import emit_api

    monkeypatch.setattr(emit_api, "emit_batch", lambda root, raws, **_k: [
        emit_api.EmitOutcome("e", "spooled") for _raw in raws])
    status, out, _shown = set_key(NEW_KEY, "yes", "")
    assert status == 0 and "waits until the Plane can take it" in out


def test_a_restart_that_fails_stops_neither_the_next_one_nor_the_word_that_it_is_saved(crew, set_key):
    from claudlobby.bot_operations import BotLifecycleError

    crew.refuses["tester"] = BotLifecycleError("bot is de-enrolled; use bot start")
    status, out, _shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and crew.restarts == ["lead", "tester", "writer"]
    assert out.startswith(f"{KEY} is saved") and "de-enrolled; use bot start" in out
    assert "bot restart tester" in out and "bot restart writer" not in out
    assert "was restarted" not in _line(out, "tester") and "was restarted" in _line(out, "writer")


def test_a_restart_that_was_not_recorded_is_told_whether_the_bot_is_back_or_not(crew, set_key):
    from claudlobby.bot_operations import BotLifecycleError

    crew.unrecorded.add("writer")
    crew.refuses["tester"] = BotLifecycleError("it was not seen to come up", recording="degraded")
    status, out, _shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and crew.restarts == ["lead", "tester", "writer"]
    told = "The restart of {} was not recorded, so the events don't show who asked for it.\n"
    assert [out.count(told.format(bot)) for bot in crew.restarts] == [0, 1, 1]


def test_a_save_that_fails_says_that_nothing_was_saved(crew, set_key, monkeypatch):
    def full(*_args, **kwargs):
        if not kwargs.get("check_only"):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr("claudlobby.dotenv.set_keys", full)
    status, out, _shown = set_key(NEW_KEY, "yes")
    assert status == 6 and "not saved" in out and "No space left" in out
    assert crew.level.read_text() == BEFORE and not _events(crew, "key_changed") and crew.restarts == []


def test_ctrl_c_while_the_provider_is_asked_changes_nothing(crew, set_key, monkeypatch):
    from claudlobby.key_checks import FleetPlan

    def interrupted(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(FleetPlan, "run", interrupted)
    status, out, _shown = set_key(NEW_KEY)
    assert status == 4 and "nothing was changed" in out and crew.level.read_text() == BEFORE


def test_ctrl_c_just_after_the_file_was_replaced_does_not_say_nothing_changed(crew, set_key, monkeypatch):
    from claudlobby import dotenv

    save = dotenv.set_keys

    def interrupted_after(*args, **kwargs):
        save(*args, **kwargs)
        if not kwargs.get("check_only"):
            raise KeyboardInterrupt

    monkeypatch.setattr(dotenv, "set_keys", interrupted_after)
    status, out, _shown = set_key(NEW_KEY, "yes", "")
    assert status == 0 and out.startswith(f"{KEY} is saved") and _events(crew, "key_changed")


def test_ctrl_c_between_the_save_and_its_time_does_not_say_nothing_changed(crew, set_key, monkeypatch):
    came = []

    class Clock(connector_changes.datetime):
        @classmethod
        def now(cls, tz=None):
            if not came and read(crew.level).get(KEY) == NEW_KEY:
                came.append(True)
                raise KeyboardInterrupt
            return super().now(tz)

    monkeypatch.setattr(connector_changes, "datetime", Clock)
    status, out, _shown = set_key(NEW_KEY, "yes", "")
    assert came and status == 0 and out.startswith(f"{KEY} is saved") and _events(crew, "key_changed")


def test_a_terminal_that_goes_away_after_the_yes_loses_neither_record(crew, monkeypatch, capsys):
    from claudlobby.__main__ import main

    _problem(crew)
    mine, its = os.openpty()

    class Leaves(connector_keys.Terminal):
        def hidden(self, _prompt):
            return NEW_KEY

        def ask(self, prompt):
            if not prompt.startswith("Save it?"):
                return super().ask(prompt)
            os.close(mine)
            return "yes"

    @contextmanager
    def opened(_piped):
        with open(its, "r+b", buffering=0) as raw:
            yield Leaves(io.TextIOWrapper(raw, line_buffering=True))

    monkeypatch.setattr(connector_keys, "open_terminal", opened)
    assert main(["--root", str(crew.root), "--fleet", FLEET, "connector", "keys", "set", KEY]) == 0
    assert capsys.readouterr().out.startswith(f"{KEY} is saved") and read(crew.level)[KEY] == NEW_KEY
    assert _events(crew, "key_changed") and _events(crew, "key_problem_recovered") and crew.restarts == []


def test_ctrl_c_during_a_restart_still_ends_with_where_each_bot_stands(crew, set_key):
    crew.refuses["tester"] = KeyboardInterrupt()
    status, out, _shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and crew.restarts == ["lead", "tester"] and out.startswith(f"{KEY} is saved")
    assert "bot restart tester" in out and "bot restart writer" in out


@pytest.mark.parametrize("typed, saved", [((NEW_KEY, "yes"), True), ((OLD_KEY,), False)])
def test_ctrl_c_after_the_restarts_does_not_say_nothing_changed(crew, set_key, monkeypatch, typed, saved):
    look = connector_changes.KeyChanges.look

    def interrupted(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(connector_changes.KeyChanges, "look", lambda self: (interrupted if crew.restarts else look)(self))
    if not saved:
        for name in ("writer", "tester"):
            crew.started(name, **{KEY: "lin-made-up-earlier-key"})
    status, out, _shown = set_key(*typed, "tester")
    assert status == 0 and ("is saved for crew" in out) == saved and ("nothing was saved" in out) != saved
    assert all("could not be looked at" in _line(out, name) for name in ("writer", "tester")) and CAN_GO not in out
    monkeypatch.setattr(connector_changes.KeyChanges, "look", look)
    monkeypatch.setattr(connector_keys, "_after", interrupted)
    crew.level.write_text(BEFORE)
    status, out, _shown = set_key(*typed, "writer")
    assert status == 4 and "nothing was changed" not in out and "with the same value" in out


def test_a_bot_that_is_not_running_is_not_offered_a_restart(crew, set_key):
    crew.down("tester")
    crew.down("lead")
    status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and crew.restarts == ["writer"] and "Restart writer now?" in shown
    assert "A restart stops what writer of crew is doing. It then goes on in the same conversation.\n" in shown
    assert "tester is not running, and when it starts it reads the new key" in out
    assert out.splitlines()[-1] == (f"Keep the old {KEY} valid at its provider: tester is not running, so what it gets has not "
                                    "been seen: `claudlobby --fleet crew connector keys list` says that once it runs.")


@pytest.mark.parametrize("why", ["no rows", "no process", "not Claude yet"])
def test_a_bot_that_cannot_be_seen_is_one_that_may_run(crew, set_key, why):
    if why == "no rows":
        crew.sessions.clear()
    elif why == "no process":
        crew.sessions[FLEET, "tester"] = "unknown"
        crew.process.pop((FLEET, "tester"))
    else:
        crew.unseen("tester")
    _status, out, shown = set_key(NEW_KEY, "yes", "")
    assert "not running" not in out and "could not be looked at" in _line(out, "tester") and "tester" in shown
    assert "what tester runs with could not be seen" in out and CAN_GO not in out


def test_a_bot_that_started_while_the_question_stood_open_is_not_called_stopped(crew, set_key):
    """It started with the key as it was then, so it is offered a restart like any other."""
    crew.down("tester")
    _status, out, shown = set_key(NEW_KEY, lambda: crew.started("tester") or "yes", "writer")
    assert "tester reads it when started" in shown and "Restart lead, tester and writer now?" in shown
    assert "tester runs with the old key" in out and CAN_GO not in out


# --- a bot that is stopping ---------------------------------------------------


def test_a_stopping_bot_counts_as_on_the_old_key_and_is_not_offered_a_restart(crew, set_key):
    crew.stop("tester")
    status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and "Restart lead and writer now?" in shown and crew.restarts == ["lead", "writer"]
    assert re.search(r"Stopping +tester", shown)  # said before the yes, too
    assert "is stopping" in _line(out, "tester") and "old key" in _line(out, "tester") and "bot restart" not in out
    assert out.splitlines()[-1] == f"Keep the old {KEY} valid at its provider: tester runs with it."


def test_a_stopping_bot_is_told_apart_in_the_json(crew, set_key):
    crew.stop("tester")
    rows = json.loads(set_key(NEW_KEY, "yes", "yes", as_json=True)[1])["data"]["keys"][0]["bots"]
    assert [(row["bot"], row["runs_with"], row["stopping"]) for row in rows] == [
        ("tester", "old", True), ("writer", "new", False)]


def test_a_stopping_bot_that_had_no_key_is_not_said_to_have_an_old_one(crew, set_key):
    crew.level.unlink()
    crew.started("tester")
    crew.started("writer")
    crew.stop("tester")
    out = set_key(NEW_KEY, "yes", "")[1]
    assert f"runs without {KEY}, and is stopping" in _line(out, "tester") and "old key" not in out


def test_a_bot_that_is_left_alone_keeps_the_old_key_for_now_and_is_not_offered_a_restart(crew, set_key):
    note = leave_alone.leave(crew.paths.bot_runtime("tester"), by="operator", reason="a look", seconds=3600)
    status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and "Restart lead and writer now?" in shown and crew.restarts == ["lead", "writer"]
    assert "  Left alone tester is left alone for now and reads a changed key at its next restart after that" in shown
    assert _line(out, "tester").strip() == (
        f"tester runs with the old key, and is left alone until {note.end}. It reads the new key at its next restart after "
        f"that: claudlobby --fleet {FLEET} bot restart tester")
    assert out.splitlines()[-1] == f"Keep the old {KEY} valid at its provider: tester runs with it."


def test_a_bot_left_alone_after_the_offer_is_not_restarted_on_that_yes(crew, set_key):
    def noted():
        leave_alone.leave(crew.paths.bot_runtime("tester"), by="operator", reason="a look", seconds=3600)
        return "yes"
    _status, out, shown = set_key(NEW_KEY, "yes", noted)
    assert "Restart lead, tester and writer now?" in shown and crew.restarts == ["lead", "writer"]
    assert "is left alone until" in _line(out, "tester")


def test_a_stop_taken_back_before_the_offer_leaves_a_bot_that_is_offered_a_restart(crew, set_key):
    """It never went down, so it still has the old key."""
    crew.stop("tester")
    _status, out, shown = set_key(NEW_KEY, lambda: crew.take_back("tester") or "yes", "tester")
    assert re.search(r"Stopping +tester", shown) and "Restart lead, tester and writer now?" in shown
    assert crew.restarts == ["tester"] and "new key" in _line(out, "tester")


def test_a_stop_taken_back_after_the_offer_leaves_a_bot_to_restart(crew, set_key):
    crew.stop("tester")
    _status, out, shown = set_key(NEW_KEY, "yes", lambda: crew.take_back("tester") or "yes")
    assert "Restart lead and writer now?" in shown and crew.restarts == ["lead", "writer"]
    assert "old key" in _line(out, "tester") and _line(out, "tester").endswith("bot restart tester")
    assert f"Keep the old {KEY} valid" in out and "stopping" not in out


def test_a_stop_that_ended_meanwhile_leaves_a_bot_that_is_not_running(crew, set_key):
    crew.stop("tester")
    out = set_key(NEW_KEY, "yes", lambda: crew.has_stopped("tester") or "yes")[1]
    assert "is not running" in _line(out, "tester") and "bot restart" not in out and "stopping" not in out


def test_a_stop_that_ends_between_the_two_looks_is_not_read_as_a_bot_that_runs_on(crew, set_key, monkeypatch):
    """The stop is on record until the session is gone, so it is read before the session."""
    from claudlobby import stop_request

    seen = stop_request.on_record

    def ends_right_after(root, bot_dir):
        found = seen(root, bot_dir)
        if found is not None and crew.restarts:
            crew.has_stopped("tester")
        return found

    monkeypatch.setattr(stop_request, "on_record", ends_right_after)
    crew.stop("tester")
    out = set_key(NEW_KEY, "yes", "yes")[1]
    assert "is not running" in _line(out, "tester") and "runs with it" not in out


def test_a_stop_that_came_after_the_offer_leaves_the_bot_to_stop(crew, set_key):
    status, out, _shown = set_key(NEW_KEY, "yes", lambda: crew.stop("tester") or "yes")
    assert status == 0 and crew.restarts == ["lead", "writer"]
    assert "is stopping" in _line(out, "tester") and "bot restart" not in out and "tester runs with it" in out


def test_a_stop_that_came_just_before_the_restart_refuses_it_and_is_told(crew, set_key, monkeypatch):
    restart = connector_changes.KeyChanges.restart

    def stopped_first(change, name):
        if name == "tester":
            crew.stop(name)
        restart(change, name)

    monkeypatch.setattr(connector_changes.KeyChanges, "restart", stopped_first)
    out = set_key(NEW_KEY, "yes", "yes")[1]
    assert crew.restarts == ["lead", "writer"] and "is stopping" in _line(out, "tester") and "bot start tester" in out


def test_a_stop_that_cannot_be_read_is_a_stop(crew, set_key):
    """`bot restart` refuses that bot too."""
    crew.stop("tester")
    next((crew.root / "state/stop-requests").glob("*.json")).write_text("{")
    _status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert "Restart lead and writer now?" in shown and "is stopping" in _line(out, "tester")


def test_an_answer_that_names_no_bot_offered_restarts_none_and_is_asked_again(crew, set_key):
    crew.down("lead")
    status, _out, shown = set_key(NEW_KEY, "yes", "lead", "tester writer")
    assert status == 0 and crew.restarts == ["tester", "writer"] and shown.count("Restart tester and writer now?") == 2
    assert shown.count("A restart stops what tester and writer of crew are doing. Each then goes on in the same conversation.") == 1


# --- who, and what may be typed ----------------------------------------------


@pytest.mark.parametrize("words, says", [
    ((KEY, NEW_KEY), KEY_TYPED), ((f"{KEY}={NEW_KEY}",), f"it asks for each value, which then stays out of this shell's history and "
                                  f"the computer's process list. {KEY_TYPED}"),
    ((NEW_KEY,), KEY_TYPED), (("AKIA0MADEUPKEY00",), "no bot of crew reads a key by that name"), ((KEY, "--" + NEW_KEY), "")])
@pytest.mark.parametrize("as_json", [False, True])
def test_a_value_on_the_command_line_is_refused_and_not_repeated(crew, set_key, words, says, as_json, capsys):
    try:
        status, out, shown = set_key(words=words, as_json=as_json)
    except SystemExit as usage:  # argparse's own refusal of an option
        captured = capsys.readouterr()
        status, out, shown = usage.code, captured.out + captured.err, ""
    assert status in (2, 3) and says in out and "New value" not in shown and crew.level.read_text() == BEFORE
    assert not any(word.removeprefix(KEY).strip("=-") in out + shown for word in words if word != KEY)


def test_a_name_no_bot_reads_is_refused_with_the_names_they_do(crew, set_key):
    status, out, shown = set_key(words=("LINEAR_API_KEYS_",))
    assert status == 3 and "LINEAR_API_KEYS_" not in out and KEY in out and "New value" not in shown


@pytest.mark.parametrize("typed, why", [("lin-made-up'quote", "holds a single quote"), ("lin-made-up\u00e9", "an accented letter")])
def test_a_value_no_line_can_hold_is_asked_for_again_without_it(crew, set_key, fake, typed, why):  # noqa: F811
    status, out, shown = set_key(typed, NEW_KEY, "yes", "")
    assert status == 0 and why in shown and typed[:11] not in out + shown and read(crew.level)[KEY] == NEW_KEY
    assert [seen.headers["authorization"] for seen in fake.seen] == [NEW_KEY]


def test_a_bot_is_refused_before_anything_is_read(crew, set_key, monkeypatch):
    """By then a person has been told what takes time: the check reads every service of the computer."""
    monkeypatch.setattr("claudlobby.commands.operator_context.require_operator_context", require_operator_context)
    monkeypatch.setenv("BOT_ID", "writer")
    status, out, shown = set_key()
    assert status == 4 and "generated bot context" in out
    assert len(shown.splitlines()) == 1 and "services" in shown and KEY not in shown


def test_a_bot_without_a_terminal_is_refused_as_a_bot(crew, monkeypatch, capsys):
    from claudlobby.__main__ import main

    monkeypatch.setattr("claudlobby.commands.operator_context.require_operator_context", require_operator_context)
    monkeypatch.setenv("BOT_ID", "writer")
    assert main(["--root", str(crew.root), "--fleet", FLEET, "connector", "keys", "set", KEY]) == 4
    assert "generated bot context" in capsys.readouterr().err


def test_without_a_terminal_it_says_so_and_changes_nothing(crew, capsys):
    from claudlobby.__main__ import main

    assert main(["--root", str(crew.root), "--fleet", FLEET, "connector", "keys", "set", KEY]) == 2
    assert "terminal" in capsys.readouterr().err and crew.level.read_text() == BEFORE


# --- the value, nowhere ------------------------------------------------------


def test_only_the_terminal_shows_the_last_four_characters(crew, set_key):
    status, out, shown = set_key(NEW_KEY, "yes", "", as_json=True)
    result = json.loads(out)  # and so nothing else: what a person is told is on the terminal alone
    (its,) = result["data"]["keys"]
    assert status == 0 and result["ok"] and its["saved"]
    assert "Checking this computer's services" in shown and "Checking" not in out
    assert [row["runs_with"] for row in its["bots"]] == ["old", "old"]
    assert NEW_KEY[-4:] in shown and NEW_KEY not in shown and NEW_KEY[-4:] not in out
    crew.level.write_text(BEFORE)
    assert "7q9z" not in set_key("short7q9z", "")[2]


@pytest.mark.parametrize("as_json", [False, True])
def test_no_text_of_a_file_that_has_the_old_key_is_shown(crew, set_key, as_json):
    """Each kind of file a bot starts from has it, on a line of another form. The end names each file and line."""
    old = "QWxhMADEb3BlUPsesOLDamZQ=="  # what stands before = looks like a variable's name
    lead, secret = crew.paths.bot_runtime("lead"), crew.paths.fleet_config_dir / "secrets/linear"
    crew.fleet.bots["lead"].secret_files = {"HUSHFILE": "secrets/linear"}
    files = {crew.level: f"HUSHNAME=hushword\nHUSHLINK={old}  # hushword\n{key_line(KEY, old)}\n",
             crew.root / ".env": f'\nHUSHNAME="{old}"\n', lead / ".env": f"HUSHNAME=hushword\n{old}\n",
             lead / "bot.conf": f"TMUX_SOCKET=t-lead\nexport HUSHNAME='{old}'\n",
             lead / ".mcp.json": json.dumps({"mcpServers": {"hushword": {"args": ["--hushword", old]}}}, indent=2),
             lead / ".claude/settings.local.json": json.dumps({"env": {"HUSHNAME": old}}, indent=2),
             secret: f"\n{old}\n"}
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    for name in crew.needs:
        crew.started(name)
    status, out, shown = set_key(NEW_KEY, "yes", "yes", as_json=as_json)
    said = re.sub(r", as HUSH(NAME|LINK)( and \w+)*", "", out + shown)  # the names by which a session has it, as `env` shows them
    assert status == 0 and "has it, in line" in out
    for path, text in files.items():
        lines = [at for at, line in enumerate(text.splitlines(), 1) if old in line and line != key_line(KEY, old)]
        assert f"{path} has it, in line {lines[0]}, so" in out
    for hidden in (old, NEW_KEY, "HUSHNAME", "HUSHLINK", "hushword"):
        assert not [hidden[at:at + 6] for at in range(len(hidden) - 5) if hidden[at:at + 6] in said]
    # Nor in what is said of a line that cannot be replaced.
    crew.level.write_text(f"HUSHNAME=hushword\n{KEY}=$(echo {old})\n")
    status, out, shown = set_key(as_json=as_json)
    assert status == 4 and "line 2" in out
    assert not [old[at:at + 6] for at in range(len(old) - 5) if old[at:at + 6] in out + shown] and "hushword" not in out + shown


def test_neither_key_is_anywhere_but_in_its_file(tmp_path, crew, fake):  # noqa: F811
    """The command in a process and a terminal of its own, with every process listed while its provider
    is being asked: no key is in any terminal output, process, record, log or other file."""
    key, old, listed = f"lin-made-up-{uuid4().hex}", f"lin-made-up-{uuid4().hex}", []  # its own: no other process has them
    crew.level.write_text(BEFORE.replace(OLD_KEY, old))
    kept = crew.paths.bot_runtime("lead") / ".mcp.json"
    kept.write_text(json.dumps([old]))

    def viewer(req):
        found = subprocess.run(["ps", "-Awwo", "pid,command"], capture_output=True, text=True, timeout=60)
        listed.append(found.stdout)
        return 200, {}, {"echo": req.headers["authorization"]}

    fake.on("GET", "/linear/viewer", fn=viewer)
    _problem(crew)
    status, shown = _in_a_terminal(tmp_path, fake.base, KEY, [
        ("not shown as you type: ", key), ("to change nothing: ", "yes"), ("leave them running: ", "writer")])
    assert status == 0, shown
    assert read(crew.level)[KEY] == key and f"ending in {key[-4:]}" in shown
    assert json.loads((tmp_path / "crew.json").read_text())["restarts"] == ["writer"]
    assert len(listed) == 1 and "connector keys set" in listed[0]
    assert key not in shown and old not in shown and f"{kept} has it, in line 1," in shown
    assert [line.split()[0] for line in listed[0].splitlines() if key in line or old in line] == []
    for one, file in ((key, crew.level), (old, kept)):
        assert [path for path in tmp_path.rglob("*") if path.is_file() and one.encode() in path.read_bytes()] == [file]


def _typed_while_asked(fake, text: str) -> list[int]:  # noqa: F811
    """The provider answers once ``text`` was typed on the terminal, which the list gives when it is open."""
    terminal: list[int] = []

    def viewer(_req):
        os.write(terminal[0], text.encode())
        time.sleep(0.3)  # it has reached the terminal by now, and would show
        return 200, {}, {"ok": True}

    fake.on("GET", "/linear/viewer", fn=viewer)
    return terminal


@pytest.mark.parametrize("answers, saved", [([""], False), (["yes\nyes", ""], True)])
def test_what_was_typed_before_a_question_answers_nothing_and_is_not_shown(
        tmp_path, crew, fake, answers, saved):  # noqa: F811
    """The rest of a pasted key, and a yes typed while the provider was asked, or while the key was saved."""
    rest = f"made-up-second-line-{uuid4().hex}"
    terminal = _typed_while_asked(fake, f"yes\n{rest}\nyes\n")
    status, shown = _in_a_terminal(tmp_path, fake.base, KEY, [
        ("not shown as you type: ", f"{NEW_KEY}\n{rest}"), ("not shown as you type: ", NEW_KEY),
        *zip(("to change nothing: ", "leave them running: "), answers)], terminal)
    assert status == 0 and "more than one line" in shown, shown
    assert crew.level.read_text() == (BEFORE.replace(OLD_KEY, NEW_KEY) if saved else BEFORE)
    assert json.loads((tmp_path / "crew.json").read_text())["restarts"] == []
    assert rest not in shown and NEW_KEY not in shown
    assert [path for path in tmp_path.rglob("*") if path.is_file() and rest.encode() in path.read_bytes()] == []


def test_a_window_closed_while_the_save_is_recorded_loses_neither_record(tmp_path, crew, fake):  # noqa: F811
    """Closing it ends whatever runs in it, unless that has something to finish."""
    _problem(crew)
    status, shown = _in_a_terminal(tmp_path, fake.base, KEY, [
        ("not shown as you type: ", NEW_KEY), ("to change nothing: ", "yes"), ("Saved.", None)])
    assert "Saved." in shown and status != -signal.SIGHUP
    assert read(crew.level)[KEY] == NEW_KEY
    assert _events(crew, "key_changed") and _events(crew, "key_problem_recovered")


def test_a_window_closed_while_a_bot_restarts_stops_no_restart(tmp_path, crew, fake):  # noqa: F811
    """Nor when the value was saved already, so that no question was asked before that one."""
    crew.slow_restart.write_text("")
    (tmp_path / "began-with").write_text(f"{KEY}=lin-made-up-earlier-key\n")
    status, shown = _in_a_terminal(tmp_path, fake.base, KEY, [
        ("not shown as you type: ", OLD_KEY), ("leave them running: ", "yes"), ("Restarting lead...", signal.SIGHUP)])
    assert status == 0, shown
    assert json.loads((tmp_path / "crew.json").read_text())["restarts"] == ["lead", "tester", "writer"]


def test_the_rest_of_a_pasted_key_does_not_reach_the_shell(tmp_path, crew, fake):  # noqa: F811
    """A shell would show it, run it and keep it in its history. Here no question came to drop it."""
    terminal = _typed_while_asked(fake, "made-up-second-line\n")
    status, shown = _in_a_terminal(tmp_path, fake.base, KEY, [("not shown as you type: ", OLD_KEY)], terminal,
                                   shell="IFS= read -r -t 1 typed; echo \"the shell got ${#typed} characters\"")
    assert status == 0 and "already saved" in shown
    assert "the shell got 0 characters" in shown and "made-up-second-line" not in shown


# --- the terminal --------------------------------------------------------------


class Person:
    """Someone at a real terminal, who types once the prompt is there."""

    def __init__(self):
        self.mine, its = os.openpty()
        self.terminal = connector_keys.Terminal(
            io.TextIOWrapper(io.FileIO(its, "r+"), encoding="utf-8", errors="replace", line_buffering=True))
        self.before = termios.tcgetattr(its)

    def off(self) -> set[str]:
        """Which settings are off that were on."""
        now = termios.tcgetattr(self.mine)[3]
        return {name for name in ("ECHO", "ICANON", "ISIG")
                if self.before[3] & getattr(termios, name) and not now & getattr(termios, name)}

    def types(self, *pieces: bytes):
        """What `hidden` gives back for ``pieces``, typed a little apart, and what was on screen."""
        shown, over = b"", threading.Event()

        def person():
            nonlocal shown
            while b"Value: " not in shown:
                shown += os.read(self.mine, 1024)
            self.while_typing = self.off()
            for piece in pieces:
                while piece:
                    piece = piece[os.write(self.mine, piece[:512]):]
                time.sleep(0.05)
            if not over.wait(10):  # nobody waits for a line that never ends
                os.close(self.mine)

        typist = threading.Thread(target=person)
        typist.start()
        try:
            value = self.terminal.hidden("Value: ")
        finally:
            over.set()
            typist.join()
            os.set_blocking(self.mine, False)  # what is left on screen, which would hold up the terminal's next change
            with suppress(BlockingIOError):
                shown += os.read(self.mine, 1024)
            os.set_blocking(self.mine, True)
        return value, shown.decode()


@pytest.fixture
def person():
    found = Person()
    yield found
    found.terminal.show()
    found.terminal._stream.close()
    with suppress(OSError):  # closed already, when a line never ended
        os.close(found.mine)


@pytest.mark.parametrize("typed, value", [
    ([b"made-up-key\r"], "made-up-key"),
    ([b"m", b"a", b"de-up\n"], "made-up"),
    ([b"made-up\n\n"], "made-up"),                    # a second Enter is no second line
    ([b"k" * 5000 + b"\r"], "k" * 5000),              # longer than a line the system would edit
    ([b"made-up-1\rmade-up-2\r"], "made-up-1\n"),     # two lines, told by the break at the end
    ([b"made-up-1\r", b"made-up-2\r"], "made-up-1\n"),
    ([b"\rmade-up-2\r"], "\n"),
    ([b"made-upp\x7f\r"], "made-up"),                  # Backspace, in both its forms
    ([b"made-up\xc3\xa9\x08\r"], "made-up"),
    ([b"\x7fmade-up\r"], "made-up"),
    ([b"wrong\x15made-up\r"], "made-up"),              # Ctrl-U
    ([b"made-up\x04"], ""),                            # Ctrl-D
    ([b"made\x1a-up\r"], "made-up"),                   # Ctrl-Z
    ([b"made\t-up\r"], "made\t-up"),                   # anything else stays, to be refused and not changed
    ([b"made-up\xc3", b"\xa9\r"], "made-up\u00e9"),     # one letter that came in two pieces
])
def test_the_value_is_read_as_it_is_typed_and_never_shown(person, typed, value):
    meant = [signal.getsignal(one) for one in connector_keys._ENDS]
    got, shown = person.types(*typed)
    assert got == value and shown.replace("\r\n", "\n") == "Value: \n"
    assert person.while_typing == {"ECHO", "ICANON", "ISIG"} and person.off() == {"ECHO"}
    person.terminal.show()
    assert termios.tcgetattr(person.mine) == person.before
    assert [signal.getsignal(one) for one in connector_keys._ENDS] == meant


def test_what_is_typed_while_a_window_is_open_is_not_shown_and_reaches_no_shell(person):
    """A key that somebody pastes into the terminal by mistake."""
    meant = [signal.getsignal(one) for one in connector_keys._ENDS]
    person.terminal.silence()
    assert person.off() == {"ECHO"}  # so Ctrl-C ends it, as ever
    os.write(person.mine, b"made-up-key\n")
    typed = person.terminal._stream.fileno()
    assert select.select([typed], [], [], 5)[0]
    person.terminal.show()
    assert select.select([typed, person.mine], [], [], 0.2)[0] == []
    assert termios.tcgetattr(person.mine) == person.before
    assert [signal.getsignal(one) for one in connector_keys._ENDS] == meant


def test_a_terminal_that_cannot_be_silenced_stops_nothing(monkeypatch):
    with open(os.devnull, "r+") as nothing:
        connector_keys.Terminal(nothing).silence()


def test_ctrl_c_ends_it_where_a_value_is_typed_too(person):
    with pytest.raises(KeyboardInterrupt):
        person.types(b"made-up\x03")
    assert person.off() == {"ECHO", "ICANON", "ISIG"}
    person.terminal.show()  # as `open_terminal` does whatever ends it
    assert termios.tcgetattr(person.mine) == person.before


@pytest.mark.parametrize("ends", [False, True])
def test_ctrl_c_at_a_question_is_enter_unless_that_would_go_on(person, monkeypatch, ends):
    def interrupted() -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(person.terminal._stream, "readline", interrupted)
    with pytest.raises(KeyboardInterrupt) if ends else nullcontext():
        assert person.terminal.ask("Which one? ", ends=ends) == ""


@pytest.mark.parametrize("script, code", [
    ([("not shown as you type: ", NEW_KEY), ("to change nothing: ", "")], 0),
    ([("not shown as you type: ", b"made-up\x03")], 4),
    ([("not shown as you type: ", "made-up'quote"), ("not shown as you type: ", "")], 0),
    ([("not shown as you type: ", signal.SIGTERM)], 128 + signal.SIGTERM),
    ([("not shown as you type: ", signal.SIGHUP)], 128 + signal.SIGHUP),
    ([("not shown as you type: ", "slow"), ("Asking its provider...", signal.SIGTERM)], 128 + signal.SIGTERM),
    ([("not shown as you type: ", "slow"), ("Asking its provider...", b"\x1c")], 128 + signal.SIGQUIT),
    ([("not shown as you type: ", "slow"), ("Asking its provider...", b"\x03")], 4),
])
def test_the_terminal_is_left_as_it_was_found(tmp_path, crew, fake, script, code):  # noqa: F811
    """However the command ends, or the person's shell would go on without showing what is typed."""
    fake.on("GET", "/linear/viewer", fn=lambda req: time.sleep(0.5 * (req.headers["authorization"] == "slow")) or (
        200, {}, {"ok": True}))
    status, shown = _in_a_terminal(tmp_path, fake.base, KEY, script, shell=":")
    assert "the terminal is as it was" in shown and status == code, shown
    assert crew.level.read_text() == BEFORE


def _in_a_terminal(folder: Path, base: str, name: str, script: list[tuple], opened: list[int] | None = None,
                   shell: str = "", verb: str = "set", words: tuple[str, ...] = (), piped: bytes | None = None) -> tuple[int, str]:
    """Run `connector keys set NAME`, or another ``verb`` and with more ``words``, on a new terminal, typing each answer when its
    prompt ends: text and Enter, bytes as they are, or a signal, which the command gets instead. An answer of None closes the
    terminal there. ``opened`` is given the terminal, to type on at any time. With ``shell``, a shell runs it, says whether the
    terminal is as it was, and then does that. ``piped`` is what comes on standard input, which so is not the terminal."""
    import fcntl

    mine, its = os.openpty()
    if opened is not None:
        opened.append(mine)
    command = [sys.executable, "-m", "tests.fixtures.key_crew", str(folder), base, "connector", "keys", verb, name, *words]
    if shell:
        then = ('trap : INT QUIT; before=$(stty -g <&2); "$@"; code=$?; [ "$before" = "$(stty -g <&2)" ] && echo "the terminal is '
                f'as it was"; {shell}; exit $code')
        command = ["bash", "-c", then, "_", *command]
    child = subprocess.Popen(
        command, stdin=its if piped is None else subprocess.PIPE, stdout=its, stderr=its, cwd=REPO, start_new_session=True,
        preexec_fn=lambda: fcntl.ioctl(1, termios.TIOCSCTTY, 0), env=constructed_env())
    os.close(its)
    if piped is not None:
        with child.stdin:
            child.stdin.write(piped)
    shown = b""
    try:
        for prompt, answer in [*script, (None, None)]:
            waited = shown.count(prompt.encode()) if prompt else 0
            while prompt is None or shown.count(prompt.encode()) == waited:
                assert select.select([mine], [], [], 60)[0], f"nothing for a minute, waiting for {prompt!r}: {shown!r}"
                try:
                    more = os.read(mine, 4096)
                except OSError:  # Linux's word for a terminal whose program is gone
                    more = b""
                if not more:
                    break
                shown += more
            if prompt is None or answer is None:
                break
            time.sleep(0.2)  # a question drops what was typed before it was on screen
            if isinstance(answer, signal.Signals):
                os.kill(int((folder / "crew.pid").read_text()), answer)
            else:
                os.write(mine, answer if isinstance(answer, bytes) else answer.encode() + b"\n")
        if script[-1][1] is None:
            os.close(mine)
            mine = None
        return child.wait(timeout=60), shown.decode(errors="replace").replace("\r\n", "\n")
    finally:
        child.kill()
        child.wait()
        if mine is not None:
            os.close(mine)


def test_the_change_is_kept_for_good():
    assert "key_changed" in SYSTEM_EVENT_SEVERITY and "key_changed" not in PRUNABLE_SYSTEM_EVENTS
