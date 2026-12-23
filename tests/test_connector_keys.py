"""`connector keys set NAME` from start to end (#3401): asked for, tested, summed up, saved on a yes,
recorded, and the bots that use it offered a restart.

The level files, their resolver and the Plane are real, and the provider is a local fake
(``tests/fixtures/key_crew.py``). What a person sees, what the files hold and what the Plane keeps are
the contract. Every key is made up.
"""

from __future__ import annotations

from contextlib import contextmanager, suppress
import io
import json
import math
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

from claudlobby import connector_changes, key_problems
from claudlobby.commands import connector_keys
from claudlobby.commands.operator_context import require_operator_context
from claudlobby.dotenv import key_line, read
from claudlobby.key_checks import FleetCheck, KeyResult
from claudlobby.plane.registries import SYSTEM_EVENT_SEVERITY
from claudlobby.plane.retention import PRUNABLE_SYSTEM_EVENTS
from tests.conftest import constructed_env
from tests.fixtures.fake_provider import bot, decl, fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import FLEET, KEY, NEW_KEY, OLD_KEY, Crew, scripted
from tests.plane_fixtures import plane_root, ro

REPO = Path(__file__).resolve().parents[1]
BEFORE = f"# keys\nOTHER=kept  # a comment\n{key_line(KEY, OLD_KEY)}\nLAST=1\n"


@pytest.fixture
def crew(tmp_path, fake, monkeypatch):  # noqa: F811
    for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE"):
        monkeypatch.delenv(name, raising=False)
    plane_root(tmp_path, initialize=True)
    made = Crew(tmp_path, fake.base, monkeypatch.setattr, monkeypatch.setenv)
    made.level.write_text(BEFORE)
    for name in ("writer", "tester"):
        made.started(name, seconds_ago=3600)
    fake.on("GET", "/linear/viewer", fn=lambda req: (
        (200, {}, {"ok": True}) if req.headers["authorization"] in (NEW_KEY, OLD_KEY) else (401, {}, {"error": "no"})))
    return made


@pytest.fixture
def set_key(crew, monkeypatch, capsys):
    """Run the command with a script of answers: its status, its output and what the terminal showed."""
    from claudlobby.__main__ import main

    def run(*answers, words=(KEY,), as_json=False):
        shown: list[str] = []
        monkeypatch.setattr(connector_keys, "open_terminal", lambda: scripted(answers, shown))
        status = main(["--root", str(crew.root), "--fleet", FLEET, "connector", "keys", "set", *words,
                       *(["--json"] if as_json else [])])
        out = capsys.readouterr()
        return status, out.out + out.err, "\n".join(shown)
    return run


def _events(crew, *names) -> list[tuple[str, dict]]:
    with ro(crew.root) as conn:
        rows = conn.execute("SELECT event, detail FROM events WHERE kind = 'system' ORDER BY ingest_seq").fetchall()
    return [(event, json.loads(detail)["data"]) for event, detail in rows if event in names]


def _samples(crew) -> int:
    with ro(crew.root) as conn:
        return conn.execute("SELECT count(*) FROM metric_samples").fetchone()[0]


def _problem(crew, key=KEY, bots=("writer", "tester")) -> None:
    """An open problem, as an hourly run leaves it."""
    rows = [KeyResult(name, key, "linear", "fleet", "rejected", "HTTP 401") for name in bots]
    context = SimpleNamespace(fleet=crew.fleet, paths=crew.paths)
    key_problems.report(context, FleetCheck(tuple(rows), None, 1, 0.1))
    crew.told.clear()


# --- start to end ------------------------------------------------------------


def test_a_key_is_replaced_and_one_of_its_two_bots_restarted(crew, set_key, fake):  # noqa: F811
    _problem(crew)
    status, out, shown = set_key(NEW_KEY, "yes", "writer")
    assert status == 0
    # The one line changed, and nothing else in the file.
    assert crew.level.read_text() == BEFORE.replace(OLD_KEY, NEW_KEY)
    # The yes came after the provider's answer and the bots that need a restart, and no bot without the key.
    summary = shown[:shown.index("Save it?")]
    assert "works" in summary and "writer" in summary and "tester" in summary and "lead" not in summary
    assert crew.restarts == ["writer"]
    # The end names the bot that runs the new key, and the other with the command that restarts it.
    of = {line.split()[0]: line for line in out.splitlines() if line.startswith("  ")}
    assert "new key" in of["writer"] and "bot restart" not in of["writer"]
    assert "old key" in of["tester"] and of["tester"].endswith("claudlobby --fleet crew bot restart tester")
    assert "Keep the old key valid" in out and "tester" in out.splitlines()[-1]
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
    assert status == 0 and crew.restarts == ["tester", "writer"]
    assert "No bot of crew that uses LINEAR_API_KEY runs with the old key any more" in out and "bot restart" not in out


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


def test_the_value_already_saved_is_not_a_change_and_shows_which_bots_began_before_it(crew, set_key):
    """Both bots began before the file was last changed: with this key or an earlier one, nobody can tell."""
    status, out, shown = set_key(OLD_KEY, "tester")
    assert status == 0 and "nothing was saved" in out and "Save it?" not in shown and "in place of" not in shown
    assert crew.level.read_text() == BEFORE and not _events(crew, "key_changed") and crew.restarts == ["tester"]
    assert "Restart tester and writer now?" in shown and "runs with this key" in _line(out, "tester")
    assert "may still run with an earlier key" in _line(out, "writer") and "bot restart writer" in _line(out, "writer")
    assert "old key" not in out + shown and "new key" not in out and "writer may still use it" in out.splitlines()[-1]
    # Again, once the other one was restarted too: there is nothing left to do.
    crew.started("writer")
    status, out, shown = set_key(OLD_KEY)
    assert status == 0 and "Restart" not in shown and "bot restart" not in out
    assert out.splitlines()[-1] == "No bot of crew that reads LINEAR_API_KEY runs with an earlier key."


def test_a_file_put_back_from_a_copy_is_as_new_as_its_return(crew, set_key):
    """It keeps the time it was modified, which is before the bots began; they had what was there in between."""
    copy = crew.level.with_name("copy")
    copy.write_text(BEFORE)
    os.utime(copy, (time.time() - 7200,) * 2)
    copy.rename(crew.level)
    _status, out, _shown = set_key(OLD_KEY, "")
    for name in ("writer", "tester"):
        assert "may still run with an earlier key" in _line(out, name)


def test_a_refused_value_that_is_saved_already_does_not_let_an_earlier_one_go(crew, set_key):
    crew.level.write_text(key_line(KEY, "lin-made-up-refused") + "\n")
    out = set_key("lin-made-up-refused", "yes")[1]
    assert crew.restarts == ["tester", "writer"] and out.splitlines()[-1].startswith("Keep any earlier key valid")


def test_a_first_key_makes_the_file_and_leaves_no_old_key_to_speak_of(crew, set_key):
    crew.level.unlink()
    status, out, _shown = set_key(NEW_KEY, "yes", "")
    assert status == 0 and read(crew.level) == {KEY: NEW_KEY}
    assert "old key" not in out and out.count("bot restart") == 2


# --- what the provider says --------------------------------------------------


def test_a_refused_key_can_be_saved_and_the_old_one_is_still_wanted(crew, set_key):
    status, out, shown = set_key("lin-made-up-refused", "yes", "yes")
    assert status == 0 and read(crew.level)[KEY] == "lin-made-up-refused"
    assert "the provider refuses it" in shown and "HTTP 401" in shown
    assert [data["key"] for _event, data in _events(crew, "key_problem_opened")] == [KEY]
    assert "Keep the old key valid" in out and "delete" not in out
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
    fake.on("GET", "/example/projects/1", 404, {"error": "none"})
    fake.on("GET", "/example/projects/2", 200, {"ok": True})
    status, out, shown = set_key("2", "yes", "", words=("PROJECT",))
    assert status == 0 and "TOKEN" in shown and "works" in shown and read(crew.level)["PROJECT"] == "2"
    assert [seen.path for seen in fake.seen] == ["/example/projects/2"]
    # It is called a value, and no provider is spoken of.
    assert "runs with the old value" in _line(out, "writer") and out.splitlines()[-1] == "writer may still use the old value."
    crew.level.write_text(crew.level.read_text().replace("PROJECT='2'", "PROJECT=2; # ours"))
    out = set_key("2", "yes", "yes", words=("PROJECT",))[1]
    assert out.splitlines()[-1] == "The value before it looks like the same one."
    crew.level.write_text(crew.level.read_text().replace("PROJECT='2'", "PROJECT='1'"))
    out = set_key("2", "yes", "yes", words=("PROJECT",))[1]
    assert out.splitlines()[-1] == "No bot of crew that uses PROJECT runs with the old value any more."


# --- levels ------------------------------------------------------------------


def test_a_bot_with_its_own_value_is_named_and_not_restarted_or_tested(crew, set_key, fake):  # noqa: F811
    own = crew.paths.bot_runtime("tester") / ".env"
    own.write_text(key_line(KEY, OLD_KEY) + "\n")
    crew.started("tester")
    status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and crew.restarts == ["writer"]
    assert re.search(r"Unchanged +tester", shown)
    assert {seen.headers["authorization"] for seen in fake.seen} == {NEW_KEY}
    # Its own value is the one being replaced, so the old key is still in use.
    assert "looks like the old key" in _line(out, "tester")
    assert "Keep the old key valid" in out.splitlines()[-1] and "tester" in out.splitlines()[-1]


def test_a_bot_that_began_before_its_own_line_may_have_the_old_key_and_is_offered_a_restart(crew, set_key):
    own = crew.paths.bot_runtime("tester") / ".env"
    own.write_text(key_line(KEY, "lin-made-up-third-key") + "\n")
    _status, out, shown = set_key(NEW_KEY, "yes", "writer")
    assert "Restart tester and writer now?" in shown and "Used by    writer" in shown
    assert "may still run with the old key" in _line(out, "tester") and "bot restart tester" in _line(out, "tester")
    assert out.splitlines()[-1].endswith("tester may still use it.")
    crew.level.write_text(BEFORE)
    out = set_key(NEW_KEY, "yes", "yes")[1]
    assert "tester was restarted and runs with a value of its own, at the bot level." in out
    row = json.loads(set_key(NEW_KEY, as_json=True)[1])["data"]["bots"][0]
    assert (row["bot"], row["reads"], row["runs_with"], row["may_use_the_old_one"]) == ("tester", "own_value", "current", False)


@pytest.mark.parametrize("since", ["", None])
def test_a_line_taken_out_after_its_bot_began_leaves_a_bot_to_restart(crew, set_key, since):
    """As the command advises. The value is saved already, and the bot still runs with what its line said."""
    own = crew.paths.bot_runtime("tester") / ".env"
    own.write_text(key_line(KEY, "lin-made-up-third-key") + "\n")
    crew.started("tester")
    crew.started("writer")
    own.write_text(since) if since is not None else own.unlink()
    out = set_key(OLD_KEY, "")[1]
    assert "may still run with an earlier key" in _line(out, "tester") and "runs with this key" in _line(out, "writer")
    assert out.splitlines()[-1] == "Keep any earlier key valid at its provider for now: tester may still use it."


def test_a_bot_whose_shell_never_gets_to_its_own_line_has_the_fleets_key(crew, set_key):
    own = crew.paths.bot_runtime("tester") / ".env"
    own.write_text(f"OTHER=<your-token>\n{key_line(KEY, 'lin-made-up-third-key')}\n")
    crew.started("tester")
    _status, out, shown = set_key(NEW_KEY, "yes", "writer")
    assert "Used by    tester and writer" in shown and "may still run with the old key" in _line(out, "tester")
    for shell in filter(shutil.which, ("bash", "zsh")):
        script = f'. "{crew.level}"; . "{own}"; printf %s "${KEY}"'
        assert subprocess.run([shell, "-c", script], stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout == NEW_KEY


def test_a_telegram_token_in_the_channels_own_folder_is_the_old_key(crew, set_key, fake):  # noqa: F811
    """The channel reads that folder while the bot's own variable is unset."""
    fake.on("GET", r"/tg/bot.+/getMe", 200, {"ok": True, "result": {"username": "writer_bot"}})
    crew.fleet.bots["writer"] = bot("writer", telegram=True, handle="writer", token_env="WRITER_TG")
    crew.needs["writer"] = [decl("WRITER_TG", "telegram")]
    folder = crew.home / ".claude/channels/telegram-writer"
    folder.mkdir(parents=True)
    (folder / ".env").write_text("TELEGRAM_BOT_TOKEN=made-up-old-token\n")
    out = set_key("made-up-new-token", "yes", "", words=("WRITER_TG",))[1]
    assert "old key" in _line(out, "writer") and "Keep the old key valid" in out
    crew.level.write_text("")
    out = set_key("made-up-old-token", "yes", "yes", words=("WRITER_TG",))[1]
    assert "looks like the same one" in out and "delete" not in out


@pytest.mark.parametrize("restarted", ["yes", ""])
def test_an_old_key_the_whole_computer_has_is_never_offered_for_deletion(crew, set_key, restarted):
    """Other fleets read it there, whatever the bots of this one run with."""
    (crew.home / ".env").write_text(key_line(KEY, OLD_KEY) + "\n")
    crew.level.write_text("")
    _status, out, shown = set_key(NEW_KEY, "yes", restarted)
    assert re.search(r"Hides .*host level", shown)
    last = out.splitlines()[-1]
    assert f"at the host level, in {crew.home / '.env'}, looks like the old key" in last and "keep it valid" in last
    assert "delete" not in out and OLD_KEY[-4:] not in out


def test_another_key_the_whole_computer_has_is_not_called_the_old_one(crew, set_key):
    (crew.home / ".env").write_text(key_line(KEY, "lin-made-up-host-key") + "\n")
    last = set_key(NEW_KEY, "yes", "yes")[1].splitlines()[-1]
    assert "No bot of crew that uses LINEAR_API_KEY runs with the old key" in last and "looks like" not in last
    assert "Another LINEAR_API_KEY is saved at the host level" in last and "delete" not in last


def test_a_bot_whose_own_line_is_empty_has_no_key_and_is_told_which_line(crew, set_key):
    own = crew.paths.bot_runtime("tester") / ".env"
    own.write_text(f"export {KEY}=\n")
    crew.started("tester")
    status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and crew.restarts == ["writer"] and re.search(r"No key +tester", shown)
    assert "has no key" in _line(out, "tester") and str(own) in _line(out, "tester")
    assert "Delete that line" in _line(out, "tester") and "value of its own" not in out + shown


def test_a_key_every_bot_has_for_itself_is_not_tested_and_that_is_why(crew, set_key, fake):  # noqa: F811
    for name in ("writer", "tester"):
        (crew.paths.bot_runtime(name) / ".env").write_text(key_line(KEY, OLD_KEY) + "\n")
        crew.started(name)
    status, _out, shown = set_key(NEW_KEY, "yes")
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


def test_a_bot_that_began_by_itself_under_such_a_line_may_have_the_old_key(crew, set_key):
    """It has what start-bot.sh read before the first of the two files that tell when it began."""
    began = "yes", lambda: crew.started("tester") or "writer"
    out = set_key(NEW_KEY, *began)[1]
    assert "runs with the new key" in _line(out, "tester") and "runs with the new key" in _line(out, "writer")
    crew.level.write_text(f"OTHER=<your-token>\n{key_line(KEY, OLD_KEY)}\n")
    crew.started("tester", seconds_ago=3600)
    crew.started("writer", seconds_ago=3600)
    out = set_key(NEW_KEY, *began)[1]
    assert "may still run with the old key" in _line(out, "tester") and "runs with the new key" in _line(out, "writer")
    assert "tester may still use it" in out.splitlines()[-1]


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
    assert status == 0 and crew.restarts == ["tester", "writer"]
    assert out.startswith(f"{KEY} is saved") and "de-enrolled; use bot start" in out
    assert "bot restart tester" in out and "bot restart writer" not in out


def test_a_save_that_fails_says_that_nothing_was_saved(crew, set_key, monkeypatch):
    def full(*_args, **kwargs):
        if not kwargs.get("check_only"):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr("claudlobby.dotenv.set_key", full)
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

    save = dotenv.set_key

    def interrupted_after(*args, **kwargs):
        save(*args, **kwargs)
        if not kwargs.get("check_only"):
            raise KeyboardInterrupt

    monkeypatch.setattr(dotenv, "set_key", interrupted_after)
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
    def opened():
        with open(its, "r+b", buffering=0) as raw:
            yield Leaves(io.TextIOWrapper(raw, line_buffering=True))

    monkeypatch.setattr(connector_keys, "open_terminal", opened)
    assert main(["--root", str(crew.root), "--fleet", FLEET, "connector", "keys", "set", KEY]) == 0
    assert capsys.readouterr().out.startswith(f"{KEY} is saved") and read(crew.level)[KEY] == NEW_KEY
    assert _events(crew, "key_changed") and _events(crew, "key_problem_recovered") and crew.restarts == []


def test_ctrl_c_during_a_restart_still_ends_with_where_each_bot_stands(crew, set_key):
    crew.refuses["tester"] = KeyboardInterrupt()
    status, out, _shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and crew.restarts == ["tester"] and out.startswith(f"{KEY} is saved")
    assert "bot restart tester" in out and "bot restart writer" in out


@pytest.mark.parametrize("typed, saved", [((NEW_KEY, "yes"), True), ((OLD_KEY,), False)])
def test_ctrl_c_after_the_restarts_does_not_say_nothing_changed(crew, set_key, monkeypatch, typed, saved):
    look = connector_changes.KeyChange.look

    def interrupted(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(connector_changes.KeyChange, "look", lambda self: (interrupted if crew.restarts else look)(self))
    status, out, _shown = set_key(*typed, "tester")
    assert status == 0 and ("is saved for crew" in out) == saved and ("nothing was saved" in out) != saved
    assert "tester was restarted and runs with" in out and "may still run with" in _line(out, "writer")
    monkeypatch.setattr(connector_changes.KeyChange, "look", look)
    monkeypatch.setattr(connector_keys, "_after", interrupted)
    crew.level.write_text(BEFORE)
    status, out, _shown = set_key(*typed, "writer")
    assert status == 4 and "nothing was changed" not in out and "with the same value" in out


def test_a_bot_that_is_not_running_is_not_offered_a_restart(crew, set_key):
    crew.sessions["tester"] = "absent"
    status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and crew.restarts == ["writer"] and "Restart writer now?" in shown
    assert "tester is not running" in out and "No bot of crew that uses LINEAR_API_KEY runs with the old key" in out


@pytest.mark.parametrize("seen", [{}, {"lead": "unknown", "writer": "unknown", "tester": "unknown"}])
def test_a_bot_that_cannot_be_seen_is_one_that_may_run(crew, set_key, seen):
    crew.sessions = seen
    out = set_key(NEW_KEY, "yes", "")[1]
    assert "not running" not in out and "may still run with the old key" in _line(out, "tester")
    assert out.splitlines()[-1].startswith("Keep the old key valid")


def test_a_bot_that_started_while_the_question_stood_open_is_not_called_stopped(crew, set_key):
    """It started with the key as it was then, so it is offered a restart like any other."""
    crew.sessions["tester"] = "absent"
    _status, out, shown = set_key(NEW_KEY, lambda: crew.sessions.update(tester="ready") or "yes", "writer")
    assert "tester reads it when started" in shown and "Restart tester and writer now?" in shown
    assert "tester runs with the old key" in out and "delete" not in out


# --- a bot that is stopping ---------------------------------------------------


def _line(out: str, bot: str) -> str:
    return next(line for line in out.splitlines() if line.startswith(f"  {bot} "))


def test_a_stopping_bot_counts_as_on_the_old_key_and_is_not_offered_a_restart(crew, set_key):
    crew.stop("tester")
    status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert status == 0 and "Restart writer now?" in shown and crew.restarts == ["writer"]
    assert re.search(r"Stopping +tester", shown)  # said before the yes, too
    assert "is stopping" in _line(out, "tester") and "old key" in _line(out, "tester") and "bot restart" not in out
    assert "Keep the old key valid" in out.splitlines()[-1] and "tester" in out.splitlines()[-1]


def test_a_stopping_bot_is_told_apart_in_the_json(crew, set_key):
    crew.stop("tester")
    rows = json.loads(set_key(NEW_KEY, "yes", "yes", as_json=True)[1])["data"]["bots"]
    assert [(row["bot"], row["runs_with"], row["stopping"]) for row in rows] == [
        ("tester", "restart", True), ("writer", "current", False)]


def test_a_stopping_bot_that_had_no_key_is_not_said_to_have_an_old_one(crew, set_key):
    crew.level.unlink()
    crew.stop("tester")
    out = set_key(NEW_KEY, "yes", "")[1]
    assert "no key" in _line(out, "tester") and "old key" not in out


def test_a_stop_taken_back_before_the_offer_leaves_a_bot_that_is_offered_a_restart(crew, set_key):
    """It never went down, so it still has the old key."""
    crew.stop("tester")
    _status, out, shown = set_key(NEW_KEY, lambda: crew.take_back("tester") or "yes", "tester")
    assert re.search(r"Stopping +tester", shown) and "Restart tester and writer now?" in shown
    assert crew.restarts == ["tester"] and "new key" in _line(out, "tester")


def test_a_stop_taken_back_after_the_offer_leaves_a_bot_to_restart(crew, set_key):
    crew.stop("tester")
    _status, out, shown = set_key(NEW_KEY, "yes", lambda: crew.take_back("tester") or "yes")
    assert "Restart writer now?" in shown and crew.restarts == ["writer"]
    assert "old key" in _line(out, "tester") and _line(out, "tester").endswith("bot restart tester")
    assert "Keep the old key valid" in out and "stopping" not in out


def test_a_stop_that_ended_meanwhile_leaves_a_bot_that_is_not_running(crew, set_key):
    crew.stop("tester")
    out = set_key(NEW_KEY, "yes", lambda: crew.has_stopped("tester") or "yes")[1]
    assert "is not running" in _line(out, "tester") and "bot restart" not in out
    assert "No bot of crew that uses LINEAR_API_KEY runs with the old key" in out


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
    assert "is not running" in _line(out, "tester") and "No bot of crew that uses LINEAR_API_KEY runs with the old key" in out


def test_a_stop_that_came_after_the_offer_refuses_the_restart_and_is_told(crew, set_key):
    status, out, _shown = set_key(NEW_KEY, "yes", lambda: crew.stop("tester") or "yes")
    assert status == 0 and crew.restarts == ["writer"]
    assert "is stopping" in _line(out, "tester") and "bot start tester" in out and "bot restart" not in out
    assert "Keep the old key valid" in out.splitlines()[-1]


def test_a_stop_that_cannot_be_read_is_a_stop(crew, set_key):
    """`bot restart` refuses that bot too."""
    crew.stop("tester")
    next((crew.root / "state/stop-requests").glob("*.json")).write_text("{")
    _status, out, shown = set_key(NEW_KEY, "yes", "yes")
    assert "Restart writer now?" in shown and "is stopping" in _line(out, "tester")


def test_an_answer_that_names_no_bot_offered_restarts_none_and_is_asked_again(crew, set_key):
    status, _out, shown = set_key(NEW_KEY, "yes", "lead", "tester writer")
    assert status == 0 and crew.restarts == ["tester", "writer"] and shown.count("Restart tester and writer now?") == 2


# --- who, and what may be typed ----------------------------------------------


@pytest.mark.parametrize("words", [(KEY, NEW_KEY), (f"{KEY}={NEW_KEY}",), (NEW_KEY,), ("AKIA0MADEUPKEY00",), (KEY, "--" + NEW_KEY)])
@pytest.mark.parametrize("as_json", [False, True])
def test_a_value_on_the_command_line_is_refused_and_not_repeated(crew, set_key, words, as_json, capsys):
    try:
        status, out, shown = set_key(words=words, as_json=as_json)
    except SystemExit as usage:  # argparse's own refusal of an option
        captured = capsys.readouterr()
        status, out, shown = usage.code, captured.out + captured.err, ""
    assert status in (2, 3) and "New value" not in shown and crew.level.read_text() == BEFORE
    assert not any(word.removeprefix(KEY).strip("=-") in out + shown for word in words if word != KEY)


def test_a_name_no_bot_reads_is_refused_with_the_names_they_do(crew, set_key):
    status, out, shown = set_key(words=("LINEAR_API_KEYS_",))
    assert status == 3 and "LINEAR_API_KEYS_" not in out and KEY in out and "New value" not in shown


def test_a_value_no_line_can_hold_is_refused_without_it(crew, set_key):
    status, out, shown = set_key("lin-made-up'quote")
    assert status == 2 and "single quote" in out and "made-up" not in out + shown and crew.level.read_text() == BEFORE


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
    assert status == 0 and result["ok"] and result["data"]["saved"]
    assert "Checking this computer's services" in shown and "Checking" not in out
    assert [row["runs_with"] for row in result["data"]["bots"]] == ["restart", "restart"]
    assert NEW_KEY[-4:] in shown and NEW_KEY not in shown and NEW_KEY[-4:] not in out
    crew.level.write_text(BEFORE)
    assert "7q9z" not in set_key("short7q9z", "")[2]


def test_the_key_is_nowhere_but_in_its_file(tmp_path, crew, fake):  # noqa: F811
    """The command in a process and a terminal of its own, with every process listed while its provider
    is being asked: the key is in no terminal output, process, record, log or other file."""
    key, listed = f"lin-made-up-{uuid4().hex}", []  # its own, so no other process here can hold it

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
    assert key not in shown
    assert [line.split()[0] for line in listed[0].splitlines() if key in line] == []
    holds = [path for path in tmp_path.rglob("*") if path.is_file() and key.encode() in path.read_bytes()]
    assert holds == [crew.level]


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
    status, shown = _in_a_terminal(tmp_path, fake.base, KEY, [
        ("not shown as you type: ", OLD_KEY), ("leave them running: ", "yes"), ("Restarting tester...", signal.SIGHUP)])
    assert status == 0, shown
    assert json.loads((tmp_path / "crew.json").read_text())["restarts"] == ["tester", "writer"]


def test_the_rest_of_a_pasted_key_does_not_reach_the_shell(tmp_path, crew, fake):  # noqa: F811
    """A shell would show it, run it and keep it in its history. Here no question came to drop it."""
    crew.started("writer")
    crew.started("tester")
    terminal = _typed_while_asked(fake, "made-up-second-line\n")
    status, shown = _in_a_terminal(tmp_path, fake.base, KEY, [("not shown as you type: ", OLD_KEY)], terminal, shell=True)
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
        os.set_blocking(self.mine, False)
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
    ([b"made-up\x03"], ""),                            # Ctrl-C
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


@pytest.mark.parametrize("script, code", [
    ([("not shown as you type: ", NEW_KEY), ("to change nothing: ", "")], 0),
    ([("not shown as you type: ", b"made-up\x03")], 0),
    ([("not shown as you type: ", "made-up'quote")], 2),                      # an error
    ([("not shown as you type: ", signal.SIGTERM)], 128 + signal.SIGTERM),
    ([("not shown as you type: ", signal.SIGHUP)], 128 + signal.SIGHUP),
    ([("not shown as you type: ", "slow"), ("Asking its provider...", signal.SIGTERM)], 128 + signal.SIGTERM),
    ([("not shown as you type: ", "slow"), ("Asking its provider...", b"\x1c")], 128 + signal.SIGQUIT),
    ([("not shown as you type: ", "slow"), ("Asking its provider...", b"\x03")], 4),
])
def test_the_terminal_is_left_as_it_was_found(tmp_path, crew, fake, script, code):  # noqa: F811
    """However the command ends, or the person's shell would go on without showing what is typed."""
    fake.on("GET", "/linear/viewer", fn=lambda _req: time.sleep(1.5) or (200, {}, {"ok": True}))
    status, shown = _in_a_terminal(tmp_path, fake.base, KEY, script, shell=True)
    assert "the terminal is as it was" in shown and status == code, shown
    assert crew.level.read_text() == BEFORE


def _in_a_terminal(folder: Path, base: str, name: str, script: list[tuple], opened: list[int] | None = None,
                   shell: bool = False) -> tuple[int, str]:
    """Run `connector keys set NAME` on a new terminal, typing each answer when its prompt ends: text and Enter, bytes
    as they are, or a signal, which the command gets instead. An answer of None closes the terminal there. ``opened``
    is given the terminal, to type on at any time. With ``shell``, a shell runs it, and then says how much it finds
    typed and whether the terminal is as it was."""
    import fcntl

    mine, its = os.openpty()
    if opened is not None:
        opened.append(mine)
    command = [sys.executable, "-m", "tests.fixtures.key_crew", str(folder), base, "connector", "keys", "set", name]
    if shell:
        then = ('trap : INT QUIT; before=$(stty -g); "$@"; code=$?; [ "$before" = "$(stty -g)" ] && echo "the terminal is '
                'as it was"; IFS= read -r -t 1 typed; echo "the shell got ${#typed} characters"; exit $code')
        command = ["bash", "-c", then, "_", *command]
    child = subprocess.Popen(
        command, stdin=its, stdout=its, stderr=its, cwd=REPO, start_new_session=True,
        preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0), env=constructed_env())
    os.close(its)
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


# --- old key or new key ------------------------------------------------------


NO_KEYS = ("GITHUB_APP_ID", "SNOWFLAKE_USER", "GITHUB_APP_PRIVATE_KEY_PATH")
ALL_WELL = dict(line="", written="before", session="again", other="")
OLD_CAN_GO = [
    *[{**ALL_WELL, "session": session} for session in ("left", "again", "unreadable", "stopped")],
    *[{**ALL_WELL, "line": line, "written": written, "session": session}
      for line in ("third", "old", "empty") for written in ("before", "since", "taken out")
      for session in ("left", "again", "unreadable", "stopped")],
    *[{**ALL_WELL, "other": other} for other in (
        "old at host", "another at host", "same", "same in quotes", "same with a comment", "part of the same",
        "not secret", *NO_KEYS,
        "refused", "no answer")],
    {**ALL_WELL, "line": "third", "session": "left", "other": "old at host"},
    {**ALL_WELL, "line": "empty", "session": "stopped", "other": "same with a comment"},
]


@pytest.mark.parametrize("case", OLD_CAN_GO, ids=lambda case: "-".join(filter(None, case.values())))
def test_the_old_key_is_offered_for_deletion_only_when_nothing_here_can_need_it(crew, set_key, fake, monkeypatch, case):  # noqa: F811
    """What tester's files and session are, with writer restarted, and one thing more that says keep it."""
    line, written, session, other = case.values()
    gives_old = line == "old" and written != "taken out"
    keeps_old = {"stopped": False, "again": False, "unreadable": True, "left": not line or written != "before"}[session]
    can_go = not (gives_old or keeps_old or other)

    name = other if other in NO_KEYS else KEY
    if name != KEY or other == "not secret":  # nothing tests such a value, so that alone would be a reason
        crew.needs.update({bot: [decl(name, "integration/none", secret=name != KEY)] for bot in ("writer", "tester")})
        monkeypatch.setattr(connector_changes.KeyChange, "works", True)
    forms = {"same": f"{KEY}={OLD_KEY}", "same in quotes": f'export {KEY}="{OLD_KEY}"',
             "same with a comment": f"{KEY}={OLD_KEY}  # shared", "part of the same": f"{KEY}=Bearer:{OLD_KEY}"}
    crew.level.write_text(forms.get(other, key_line(name, OLD_KEY)) + "\n")
    if other.endswith("at host"):
        (crew.home / ".env").write_text(f"{KEY}={OLD_KEY if other.startswith('old') else 'lin-made-up-host'}  # shared\n")
    if other == "no answer":
        fake.on("GET", "/linear/viewer", 503, "down")
    typed = {**dict.fromkeys(forms, OLD_KEY), "refused": "lin-made-up-refused", NO_KEYS[-1]: "/keys/new.pem"}.get(other, NEW_KEY)

    own = crew.paths.bot_runtime("tester") / ".env"
    text = {"third": f"{KEY}=lin-made-up-third-key\n", "old": f"{KEY}={OLD_KEY}  # mine\n", "empty": f"export {KEY}=\n"}.get(line)
    if text and written != "since":
        own.write_text(text)
    crew.started("tester")
    if text and written == "since":
        time.sleep(0.02)
        own.write_text(text)
    elif text and written == "taken out":
        own.unlink()
    if session == "stopped":
        crew.sessions["tester"] = "absent"
    if session == "unreadable":
        (own.parent / "data/.spawn").unlink()

    def at_the_offer():
        if session == "again":
            crew.started("tester")
        return "writer"

    status, out, _shown = set_key(typed, "yes", at_the_offer, words=(name,))
    assert status == 0 and crew.restarts == ["writer"]
    assert ("You can delete it at its provider" in out) == can_go, out


@pytest.mark.parametrize("spawned, prepared, changed, own, says", [
    (100, 90, 5000, None, "restart"),               # began long before the change
    (5000, 4990, 100, None, "current"),             # and long after
    (5000, 4990, 4995, None, "restart_to_be_sure"),  # between its two files: its shell may have read either
    (5000, 4990, 4980, None, "current"),            # just before its shell was started
    (5000, 4990, 5030, None, "restart_to_be_sure"),  # within a minute after
    (5000, 4800, 4900, None, "restart_to_be_sure"),  # between its two files, with minutes of plugins after it
    (5000, 5100, 4980, None, "restart_to_be_sure"),  # a later start that never got to its session
    (5000, None, 100, None, "restart_to_be_sure"),
    (None, 4990, 100, None, "restart_to_be_sure"),   # no session start to read
    (5000, 4990, math.inf, None, "restart_to_be_sure"),  # not changed yet
    (9500, 9490, 100, None, "restart_to_be_sure"),   # a start still to come: the clock went back
    (5000, 4990, 9500, None, "restart_to_be_sure"),
    (5000, 4990, 4980, "not named", "restart_to_be_sure"),  # made while the start file was being written
    (5000, 4990, 100, (True, 80), "current"),       # the bot's own file, there when its shell was told what to read
    (5000, 4990, 100, (True, 4995), "restart_to_be_sure"),   # changed since
    (5000, 4990, 100, (True, None), "restart_to_be_sure"),   # taken away since
    (5000, 4990, 100, (False, 80), "restart_to_be_sure"),    # made while the start file was being written
    (100, 90, 5000, (True, None), "restart_to_be_sure"),     # it ran with what that file said, not with the old key
    (100, 90, None, (True, 80), "current"),         # its own line decides, whatever the fleet's file says
    (100, 90, None, (True, 5000), "restart_to_be_sure"),
])
def test_what_a_session_has_of_a_changed_key(tmp_path, monkeypatch, spawned, prepared, changed, own, says):
    level = tmp_path / "level.env"
    (tmp_path / "data").mkdir()
    named, at = own if isinstance(own, tuple) else (False, None)
    monkeypatch.setattr(connector_changes, "_changed_at", lambda path: at)
    told = ([] if own == "not named" else [level]) + ([tmp_path / ".env"] if named else [])
    for path, text, when in ((tmp_path / "data/.spawn", "", spawned),
                             (tmp_path / ".tmux-env", "".join(f". {one}\n" for one in told), prepared)):
        if when is not None:
            path.write_text(text)
            os.utime(path, (when, when))
    assert connector_changes.session_has(tmp_path, changed and (level, changed), now=9000) == says


@pytest.mark.parametrize("folder, read", [("plain", True), ("a b", True), ("it's $HOME", True), ("tab\there", False)])
def test_a_start_file_is_read_as_bash_writes_it(tmp_path, folder, read):
    path, start_file = tmp_path / folder / ".env", tmp_path / ".tmux-env"
    written = subprocess.run(["bash", "-c", "printf '. %q\\n' \"$1\"; printf 'set -a\\n'", "_", path], capture_output=True, text=True)
    start_file.write_text(written.stdout)
    assert connector_changes._told_to_read(start_file) == ({os.path.realpath(path)} if read else None)


def test_a_start_writes_its_two_files_on_either_side_of_the_session():
    """What ``session_has`` reads into them, held against the script that writes them."""
    text = (REPO / "claudlobby/_runtime_scripts/start-bot.sh").read_text()
    prepared = text.rindex('>> "$BOT_ENV_FILE"')
    session = text.index('\nbot_session_spawn "$TMUX_SOCKET"')
    assert prepared < session < text.index('>"$BOT_DIR/data/.spawn"')
    assert text.count('BOT_ENV_FILE="$BOT_DIR/.tmux-env"') == 1
    assert """printf '. %q\\n' "$_sb_env_tier" >> "$BOT_ENV_FILE\"""" in text
