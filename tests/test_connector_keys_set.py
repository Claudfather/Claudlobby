"""What `connector keys set` does besides asking for one key (#3401): several names on one yes, a value from standard input or a
file, the other value that a test needs, and what a key was found to reach, to choose from.

The team is that of ``tests/fixtures/key_crew.py``, and one key from start to end is in ``test_connector_keys.py``. Every key is
made up.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from threading import Thread
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import dotenv
from claudlobby.connector_changes import KEY_TYPED, begin_set
from claudlobby.credentials import Declared
from claudlobby.dotenv import key_line, read
from claudlobby.key_checks import _may_set_at_all
from tests.fixtures.fake_provider import decl, fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import BEFORE, FLEET, KEY, NEW_KEY, OLD_KEY
from tests.test_connector_keys import (  # noqa: F401 - fixtures
    CAN_GO, _events, _in_a_terminal, _line, _problem, _samples, at_a_terminal, crew, set_key)
from tests.test_connector_keys_remove import _in_the_installations_own_folder

TOKEN, NEW_TOKEN = "made-up-token-1234", "made-up-token-5678"
PAIR = ("TOKEN", "PROJECT")
POSTHOG, PH_KEY = "POSTHOG_API_KEY", "phx-made-up-key-9w8v"
HOST, PROJECT = "POSTHOG_HOST", "POSTHOG_PROJECT_ID"


@pytest.fixture
def pair(crew, fake):  # noqa: F811
    """``writer`` uses a token that is tested with a project's number, besides the key that ``tester`` has too."""
    crew.needs["writer"] += [decl("TOKEN", "integration/example"), decl("PROJECT", "integration/example", secret=False)]
    crew.level.write_text(f"TOKEN={TOKEN}\nexport PROJECT='1'  # ours\n{BEFORE}")
    for name in crew.needs:
        crew.started(name)
    fake.on("GET", "/example/projects/[12]", fn=lambda req: (
        (200, {}, {"ok": True}) if (req.headers["authorization"], req.path[-1]) in ((f"Bearer {TOKEN}", "1"), (f"Bearer {NEW_TOKEN}", "2"))
        else (401, {}, {"error": "no"})))
    return crew


@pytest.mark.parametrize("name, service, secret, shown", [
    ("SNOWFLAKE_ROLE", "snowflake", False, "made-up-value-5678"), ("SNOWFLAKE_PASSWORD", "snowflake", True, "ending in 5678"),
    ("SNOWFLAKE_USER", "snowflake", True, "ending in 5678"), ("MODAL_TOKEN_ID", "modal", True, "ending in 5678")])
def test_the_summary_shows_a_value_that_is_no_secret_in_full(crew, set_key, name, service, secret, shown):  # noqa: F811
    """Whatever it is called: one half of a pair can be a number, and a key all the same."""
    crew.needs["writer"].append(decl(name, f"integration/{service}", secret=secret))
    _status, _out, said = set_key("made-up-value-5678", "no", words=(name,))
    assert f"  Key        {name}, {shown}\n" in said


# --- several names -------------------------------------------------------------


def test_several_keys_are_tested_saved_and_restarted_for_as_one(pair, set_key, fake, monkeypatch):  # noqa: F811
    writes, edit = [], dotenv.edit

    def counted(*args, **kwargs):
        if not kwargs.get("check_only"):
            writes.append(args)
        return edit(*args, **kwargs)

    monkeypatch.setattr(dotenv, "edit", counted)
    samples = _samples(pair)
    status, out, shown = set_key(NEW_TOKEN, "2", NEW_KEY, "yes", "writer", words=(*PAIR, KEY))
    assert status == 0 and len(writes) == 1 and shown.count("Type yes, or press Enter to change nothing") == 1
    assert pair.level.read_text() == (f"export TOKEN='{NEW_TOKEN}'\nexport PROJECT='2'\n" + BEFORE.replace(OLD_KEY, NEW_KEY))
    # The new token with the new number, and never one of them with an old one.
    assert sorted((seen.path, seen.headers["authorization"]) for seen in fake.seen) == [
        ("/example/projects/2", f"Bearer {NEW_TOKEN}"), ("/linear/viewer", NEW_KEY)]
    assert re.sub(r":\d+\n", "\n", shown[shown.index("Asking"):shown.index("lead has the old")]) == f"""Asking the providers...

  Key        TOKEN, ending in 5678
  Saved in   {pair.level}, in place of the value there
  Test       works: HTTP 200 from 127.0.0.1

  Key        PROJECT, set
  Saved in   {pair.level}, in place of the value there
  Test       TOKEN, which is tested with it, works: HTTP 200 from 127.0.0.1

  Key        {KEY}, ending in 7q9z
  Saved in   {pair.level}, in place of the value there
  Test       works: HTTP 200 from 127.0.0.1

  Restart    lead, tester and writer read a changed key only at a restart, offered after the save

Save them? Type yes, or press Enter to change nothing: 
Saved.
"""
    assert pair.restarts == ["writer"]
    assert [data["key"] for _event, data in _events(pair, "key_changed")] == [*PAIR, KEY]
    assert _samples(pair) == samples + 3  # each answer once: of the token with its number for one bot, and of the key for two
    # First what came of each one, and then how each one's bots stand.
    first, *each = out.split("\n\n")
    assert first == "\n".join(f"{name} is saved for crew, in {pair.level}." for name in (*PAIR, KEY))
    assert [part.splitlines()[0] for part in each] == ["TOKEN:", "PROJECT:", f"{KEY}:"]
    assert all("  writer was restarted and runs with the new " in part for part in each)
    assert "Keep the old TOKEN valid at its provider:\n  - lead runs with it, though it declares no use of it.\n  - tester" in each[0]
    assert "provider" not in each[1] and "tester runs with it" in each[2]


def test_when_all_have_restarted_each_old_key_can_go(pair, set_key):
    out = set_key(NEW_TOKEN, "2", NEW_KEY, "yes", "yes", words=(*PAIR, KEY))[1]
    assert out.count(CAN_GO) == 2 and "The old TOKEN was not found" in out and f"The old {KEY} was not found" in out
    assert "\nPROJECT:\n  writer was restarted and runs with the new value.\n\n" in out  # the others had it too, and it is no key


def test_a_bot_that_restarts_for_one_key_is_not_said_to_have_had_another(pair, set_key):
    pair.started("tester", TOKEN="")
    out = set_key(NEW_TOKEN, "2", NEW_KEY, "yes", "yes", words=(*PAIR, KEY))[1]
    first, token, _project, linear = out.split("\n\n")
    assert "  lead was restarted and no longer has the old key in its session.\n" in token and "tester" not in token
    assert "  tester was restarted and runs with the new key.\n" in linear


def test_a_restart_that_was_not_recorded_is_told_once_with_a_key_that_it_was_for(pair, set_key):
    pair.started("tester", TOKEN="")
    pair.unrecorded.add("tester")
    out = set_key(NEW_TOKEN, "2", NEW_KEY, "yes", "yes", words=(*PAIR, KEY))[1]
    assert "The restart of tester was not recorded, " in out.split("\n\n")[3] and out.count("not recorded") == 1


def test_an_old_key_that_another_name_takes_over_stays(pair, set_key):
    """Each one's old key is looked for among the new values of the others too."""
    out = set_key(OLD_KEY, "2", TOKEN, "yes", "yes", words=(*PAIR, KEY))[1]
    # `lead` declares neither, and the file gives it both again at a start.
    assert "was not found" not in out and pair.restarts == ["tester", "writer"]
    first, *each = out.split("\n\n")
    assert "Keep the old TOKEN valid at its provider:" in each[0] and f"  - tester runs with it, as {KEY}" in each[0]
    assert f"Keep the old {KEY} valid at its provider:" in each[2] and "  - writer runs with it, as TOKEN" in each[2]
    assert f"  - {pair.level} has it, in line 5, so replace or delete it there first." in each[0]


def test_a_name_that_nothing_is_typed_for_stays_as_it_is(pair, set_key, fake):  # noqa: F811
    status, out, shown = set_key("", NEW_KEY, "yes", "", words=("TOKEN", KEY))
    assert status == 0 and pair.level.read_text().endswith(BEFORE.replace(OLD_KEY, NEW_KEY)) and read(pair.level)["TOKEN"] == TOKEN
    assert "  Left       TOKEN stays as it is, since no value was given\n" in shown[:shown.index("Save it?")]
    assert out.startswith(f"{KEY} is saved for crew, in {pair.level}.\nTOKEN stays as it was, since no value was given.\n")
    assert [seen.path for seen in fake.seen] == ["/linear/viewer"] and "Restart lead, tester and writer now?" in shown
    # With none given at all there is nothing to ask.
    status, out, shown = set_key("", "", words=("TOKEN", KEY))
    assert status == 0 and out == "Nothing was typed, so nothing was changed.\n" and "Asking" not in shown


def test_a_value_that_is_there_already_is_told_apart_from_one_that_is_saved(pair, set_key):
    pair.level.write_text(pair.level.read_text().replace(f"TOKEN={TOKEN}", key_line("TOKEN", TOKEN)))
    status, out, shown = set_key(TOKEN, NEW_KEY, "yes", "", words=("TOKEN", KEY), as_json=True)
    assert status == 0 and f"  Key        TOKEN, ending in 1234\n  Saved in   {pair.level}, which has this value already\n" in shown
    assert "Save it?" in shown and [data["key"] for _event, data in _events(pair, "key_changed")] == [KEY]
    data = json.loads(out)["data"]
    assert (data["fleet"], data["level"], data["bot"], data["file"], data["left_out"]) == (FLEET, "fleet", None, str(pair.level), [])
    assert [(one["key"], one["saved"], one["already_saved"], one["keep_the_old_one"]) for one in data["keys"]] == [
        ("TOKEN", False, True, None),  # there was no other one
        (KEY, True, False, ["lead runs with it, though it declares no use of it", "tester runs with it", "writer runs with it"])]
    for name in pair.needs:
        pair.started(name)
    assert set_key(TOKEN, NEW_KEY, words=("TOKEN", KEY))[2].splitlines()[-1] == (
        "Those are the values already saved there, so there is nothing to save.")


@pytest.fixture
def full(monkeypatch):
    """A disk that takes no `.env` any more."""
    replace = os.replace

    def fails(source, target, **more):
        if str(target).endswith(".env"):
            raise OSError(28, "No space left on device")
        return replace(source, target, **more)

    monkeypatch.setattr(os, "replace", fails)


def test_a_save_that_fails_says_so_of_each_name(pair, set_key, full):
    before = pair.level.read_bytes()
    status, out, shown = set_key(NEW_TOKEN, "2", "yes", words=PAIR)
    assert status == 6 and pair.level.read_bytes() == before and "Saved." not in shown and pair.restarts == []
    assert "TOKEN was not saved.\nPROJECT was not saved.\n" in out and "none of the keys was saved (No space left" in out
    result = json.loads(set_key(NEW_TOKEN, "2", "yes", words=PAIR, as_json=True)[1])
    assert not result["ok"] and [(one["key"], one["saved"]) for one in result["data"]["keys"]] == [("TOKEN", False), ("PROJECT", False)]


def test_it_says_so_too_of_a_name_that_there_was_nothing_to_save_for(pair, set_key, full):
    pair.level.write_text(f"{key_line('TOKEN', TOKEN)}\nPROJECT=1\n{BEFORE}")
    status, out, _shown = set_key(TOKEN, "", NEW_KEY, "yes", words=(*PAIR, KEY))
    assert status == 6 and "the key was not saved (No space left" in out
    assert (f"TOKEN already had this value for crew, in {pair.level}, so nothing was saved.\n{KEY} was not saved.\n"
            "PROJECT stays as it was, since no value was given.\n") in out
    out = set_key("", NEW_KEY, "yes", words=("PROJECT", KEY))[1]
    assert f"{KEY} was not saved.\nPROJECT stays as it was, since no value was given.\n" in out
    assert "was not saved.\n" not in set_key(NEW_KEY, "yes")[1]  # with one name, the reason says it all


@pytest.mark.parametrize("given, saved_now", [((TOKEN, NEW_KEY), "TOKEN"), ((NEW_TOKEN, NEW_KEY), KEY)])
def test_a_line_that_changes_before_the_yes_is_not_overwritten(pair, set_key, given, saved_now):
    """Also one that needed no change: the yes was for what the file had."""
    pair.level.write_text(f"{key_line('TOKEN', TOKEN)}\nPROJECT=1\n{BEFORE}")

    def answer() -> str:
        text = pair.level.read_text()
        pair.level.write_text(text.replace(read(pair.level)[saved_now], "made-up-meanwhile"))
        return "yes"

    status, out, shown = set_key(*given, answer, words=("TOKEN", KEY))
    assert status == 4 and f"what {pair.level} has for {saved_now} changed after you were asked; nothing was saved" in out
    assert "Saved." not in shown and read(pair.level)[saved_now] == "made-up-meanwhile"
    assert f"TOKEN was not saved.\n{KEY} was not saved.\n" in out and _events(pair, "key_changed") == []


@pytest.mark.parametrize("names", [PAIR, PAIR[::-1]])
@pytest.mark.parametrize("theirs, token, event", [
    ("PROJECT=2", NEW_TOKEN, "key_problem_recovered"), (f"TOKEN={NEW_TOKEN}", NEW_TOKEN, "key_problem_recovered"),
    ("PROJECT=2", "made-up-refused-0000", "key_problem_opened")])
def test_what_a_test_says_of_a_key_goes_to_all_its_bots_at_once(pair, set_key, monkeypatch, names, theirs, token, event):
    """``tester`` has one of the two of its own, so only a part of the answers is for the other that is saved."""
    pair.needs["tester"] = pair.needs["writer"]
    (pair.paths.bot_runtime("tester") / ".env").write_text(f"{theirs}\n")
    if token == NEW_TOKEN:
        _problem(pair, "TOKEN")
    monkeypatch.setattr("claudlobby.connector_changes.unreached", lambda sent, manager: ["tester"])
    status, out, _shown = set_key(*({"TOKEN": token, "PROJECT": "2"}[name] for name in names), "yes", "", words=names)
    assert status == 0 and len(_events(pair, event)) == 1
    assert sorted(name for name, _text in pair.told) == [event, "tester", "writer"]
    # What there is to say of it is said beside the key that it is about, whichever was typed first.
    said = "The message about this key did not reach tester."
    assert said in out.split("\nTOKEN:\n")[1].split("\nPROJECT:\n")[0] and out.count(said) == 1


def test_ctrl_c_while_the_second_one_is_typed_saves_neither(pair, set_key):
    before = pair.level.read_bytes()
    status, out, _shown = set_key(NEW_TOKEN, KeyboardInterrupt(), words=PAIR)
    assert status == 4 and out == "interrupted; nothing was changed\n" and pair.level.read_bytes() == before


def test_a_refused_key_is_told_apart_from_one_that_works(pair, set_key):
    status, out, shown = set_key("made-up-refused-0000", "2", NEW_KEY, "yes", "yes", words=(*PAIR, KEY))
    assert status == 0 and shown.count("the provider refuses it") == 2 and shown.count("Test       works") == 1
    assert "Keep the old TOKEN valid at its provider: this one is not known to work." in out and out.count(CAN_GO) == 1
    assert [data["key"] for _event, data in _events(pair, "key_problem_opened")] == ["TOKEN"]
    assert len({(name, text) for name, text in pair.told}) == len(pair.told)  # one test of two of them is told once


@pytest.mark.parametrize("words", [
    (KEY, "AKIA0MADEUPKEY00"), (KEY, "TOKEN", "--bot", "writer", "AKIA0MADEUPKEY00"), (KEY, KEY, "AKIA0MADEUPKEY00")])
def test_a_value_typed_as_a_second_name_is_refused_before_anything_is_asked(pair, set_key, words):
    status, out, shown = set_key(words=words)
    assert status == 3 and f"by the name in place {len([one for one in words if one.isupper()])}, so nothing was changed" in out
    assert KEY_TYPED in out and "AKIA" not in out + shown and "New value" not in shown


def test_a_name_that_was_typed_twice_or_after_the_bot_is_one_name(pair, set_key):
    status, _out, shown = set_key(NEW_TOKEN, "2", "yes", "", words=("TOKEN", "TOKEN", "--bot", "writer", "PROJECT"))
    assert status == 0 and shown.count("New value") == 2 and not pair.level.read_text().count(NEW_TOKEN)
    assert read(pair.paths.bot_runtime("writer") / ".env") == {"TOKEN": NEW_TOKEN, "PROJECT": "2"}


@pytest.mark.parametrize("text, line", [
    (f"TOKEN=$(cat x)\n{BEFORE}", 1), (f"{BEFORE}OTHER='not closed\n", 1 + BEFORE.count("\n"))])  # where a new line would go
def test_one_name_that_could_not_be_saved_refuses_them_all_before_a_key_is_typed(pair, set_key, text, line):
    pair.level.write_text(text)
    status, out, shown = set_key(words=(KEY, "TOKEN"))
    assert status == 4 and f"line {line} of {pair.level} " in out and "New value" not in shown and pair.level.read_text() == text


# --- from standard input or a file -----------------------------------------------


@pytest.fixture(params=["--stdin", "--file"])
def given(request, crew, set_key, monkeypatch, tmp_path):  # noqa: F811
    """Give the command a text by one of the two."""
    def run(text: bytes, *answers, name=KEY, **more):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(text)))
        (file := tmp_path / "a-file").write_bytes(text)
        return set_key(*answers, words=(name, request.param, *([str(file)] if request.param == "--file" else [])), **more)
    run.by = request.param
    return run


@pytest.mark.parametrize("end", ["", "\n", "\r\n"])
def test_one_line_break_at_the_end_is_left_out(crew, given, fake, end):  # noqa: F811
    status, out, shown = given(f"{NEW_KEY}{end}".encode(), "yes", "")
    assert status == 0 and crew.level.read_text() == BEFORE.replace(OLD_KEY, NEW_KEY)
    assert "New value" not in shown and NEW_KEY not in out + shown and [seen.headers["authorization"] for seen in fake.seen] == [NEW_KEY]
    # A file still has the key, and a pipe has nothing.
    assert out.endswith("The file that you gave still has the key in it.\n") == (given.by == "--file")


@pytest.mark.parametrize("text, why", [
    (f"{NEW_KEY}\n\n", "is more than one line"), (f"{NEW_KEY}\n{NEW_KEY}", "is more than one line"), (f"\n{NEW_KEY}", "is more than one line"),
    (f"{NEW_KEY}\r", "a line break"), (f"{NEW_KEY}\r\r\n", "a line break"), (f"{NEW_KEY} \n", "ends with a space"),
    (f"\ufeff{NEW_KEY}\n", "other than plain printable"), (f"{NEW_KEY}'\n", "single quote"), (f"{NEW_KEY}\0", "other than plain"),
    ((NEW_KEY * 6000)[:128 * 1024 - 5], "longer than"),
])
def test_a_text_that_is_not_one_value_is_refused_and_not_repeated(crew, given, fake, text, why):  # noqa: F811
    status, out, shown = given(text.encode())
    assert status == 2 and why in out and "nothing was changed" in out
    assert "one line break at the end is left out, and nothing else is changed" in out
    assert "made-up" not in out + shown and crew.level.read_text() == BEFORE and fake.seen == []


@pytest.mark.parametrize("text", [b"", b"\n", b"\r\n"])
def test_an_empty_text_is_refused(crew, given, text):  # noqa: F811
    """As from a password manager that is locked. An empty line would take the key away from its bots."""
    status, out, _shown = given(text)
    assert status == 2 and "has no value in it; nothing was changed" in out and crew.level.read_text() == BEFORE


def test_a_pipe_is_read_to_its_end(crew, set_key, monkeypatch):  # noqa: F811
    """Also one that a program before it left to give what is there so far."""
    ours, theirs = os.pipe()
    os.set_blocking(ours, False)

    def slowly() -> None:
        with open(theirs, "wb", buffering=0) as pipe:
            for part in (NEW_KEY[:5], NEW_KEY[5:] + "\n"):
                time.sleep(0.3)
                pipe.write(part.encode())

    writer = Thread(target=slowly)
    with open(ours) as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        writer.start()
        status, _out, _shown = set_key("yes", "", words=(KEY, "--stdin"))
        writer.join()
    assert status == 0 and read(crew.level)[KEY] == NEW_KEY


def test_bytes_that_are_no_text_are_refused(crew, given):  # noqa: F811
    status, out, shown = given(b"made-up\xff\xfe-key")
    assert status == 2 and "other than plain printable" in out and "made-up" not in out + shown and crew.level.read_text() == BEFORE


def test_nothing_is_read_for_a_name_that_is_refused(crew, set_key, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))  # which cannot be read
    assert set_key(words=("LINEAR_API_KEYS_", "--stdin"))[0] == 3


@pytest.mark.parametrize("words", [(KEY, "TOKEN", "--stdin"), (KEY, "--stdin", "--file", "made-up"), (KEY, "lin-made-up", "--file", "made-up")])
def test_there_is_one_name_and_one_place_to_read_from(pair, set_key, words):
    status, out, shown = set_key(words=words)
    assert status == 2 and "one key's name with --stdin or --file" in out and "made-up" not in out + shown and KEY_TYPED in out


@pytest.mark.parametrize("words", [("--stdin=lin-made-up",), ("--file",), ("--file=",), ("--file", "lin-made-up", "--file", "lin-made-up")])
def test_what_the_options_do_not_take_is_refused_and_not_repeated(crew, set_key, words, capsys):  # noqa: F811
    with pytest.raises(SystemExit) as usage:
        set_key(words=(KEY, *words))
    said = capsys.readouterr()
    assert usage.value.code == 2 and "made-up" not in said.out + said.err


@pytest.mark.parametrize("what, why", [
    ("lin-made-up-typed-here", "No such file or directory"), ("~nobody-made-up/key", "no such folder"), ("folder", "it is no plain file"),
    ("pipe", "it is no plain file"), ("closed", "Permission denied"), ("big", "it is too large"), ("x" * 5000, "File name too long")])
def test_a_file_that_cannot_be_read_is_not_named(crew, set_key, tmp_path, monkeypatch, what, why):  # noqa: F811
    monkeypatch.chdir(tmp_path)
    (tmp_path / "folder").mkdir()
    os.mkfifo(tmp_path / "pipe")  # which nobody writes to, so it would never end
    (tmp_path / "closed").touch(0)
    (tmp_path / "big").write_bytes(b"k" * (128 * 1024 + 1))
    status, out, shown = set_key(words=(KEY, "--file", what))
    assert status in (2, 6) and why in out and "nothing was changed" in out and what not in out + shown
    assert crew.level.read_text() == BEFORE


def test_a_file_is_found_from_the_home_folder_and_behind_a_link(crew, set_key, tmp_path):  # noqa: F811
    (tmp_path / "a-file").write_text(NEW_KEY)
    (crew.home / "a-link").symlink_to(tmp_path / "a-file")
    assert set_key("yes", "", words=(KEY, "--file=~/a-link"))[0] == 0 and read(crew.level)[KEY] == NEW_KEY


def test_the_path_of_what_is_no_key_is_typed_and_not_read_from_a_file(crew, set_key, tmp_path):  # noqa: F811
    crew.needs["writer"] = [decl("PICTURES_PATH", "integration/none", secret=False)]
    (file := tmp_path / "a-file").write_text("made-up private text")
    status, out, _shown = set_key(words=("PICTURES_PATH", "--file", str(file)))
    assert status == 2 and "PICTURES_PATH is the path of something that is no key" in out and "type the whole path" in out
    assert str(file) not in out and "private text" not in out and crew.level.read_text() == BEFORE


def test_what_is_typed_at_the_terminal_does_not_come_by_standard_input(crew, set_key, monkeypatch):  # noqa: F811
    """It would show there."""
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    status, out, _shown = set_key(words=(KEY, "--stdin"))
    assert status == 2 and "standard input is this terminal" in out and "nothing was changed" in out


def test_without_a_terminal_a_piped_key_is_not_saved(crew, monkeypatch, capsys):  # noqa: F811
    """There is nobody to say yes."""
    from claudlobby.__main__ import main
    from claudlobby.commands import connector_keys

    def none(name, *_args):
        raise OSError(6, "Device not configured")

    monkeypatch.setattr(connector_keys.io, "FileIO", none)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(NEW_KEY.encode())))
    assert main(["--root", str(crew.root), "--fleet", FLEET, "connector", "keys", "set", KEY, "--stdin"]) == 2
    assert "there is none here" in capsys.readouterr().err and crew.level.read_text() == BEFORE


@pytest.mark.parametrize("by", ["--stdin", "--file"])
def test_a_given_key_is_nowhere_but_in_its_file(tmp_path, crew, fake, by):  # noqa: F811
    """The command in a process and a terminal of its own, whose standard input is a pipe. The yes and the restarts are
    still asked there, and the terminal is as it was."""
    key, listed = f"lin-made-up-{uuid4().hex}", []
    (file := crew.home / "a-key").write_text(key if by == "--file" else "")

    def viewer(_req):
        listed.append(subprocess.run(["ps", "-Awwo", "command"], capture_output=True, text=True, timeout=60).stdout)
        return 200, {}, {"ok": True}

    fake.on("GET", "/linear/viewer", fn=viewer)
    status, shown = _in_a_terminal(
        tmp_path, fake.base, KEY, [("to change nothing: ", "yes"), ("leave them running: ", "writer")], shell=":",
        **(dict(words=("--stdin",), piped=f"{key}\n".encode()) if by == "--stdin" else dict(words=("--file", str(file)))))
    assert status == 0 and "the terminal is as it was" in shown and "New value" not in shown, shown
    assert read(crew.level)[KEY] == key and f"ending in {key[-4:]}" in shown and key not in shown
    assert json.loads((tmp_path / "crew.json").read_text())["restarts"] == ["writer"]
    assert len(listed) == 1 and "connector keys set" in listed[0] and key not in listed[0]
    assert {path for path in tmp_path.rglob("*") if path.is_file() and key.encode() in path.read_bytes()} == {
        crew.level, *([file] if by == "--file" else [])}


# --- another value that the test needs ------------------------------------------


def test_a_value_that_the_test_needs_is_asked_for_and_tested_with_it(pair, set_key, fake):  # noqa: F811
    pair.level.write_text(BEFORE)
    status, out, shown = set_key(NEW_TOKEN, "2", "yes", "", words=("TOKEN",))
    assert status == 0 and pair.level.read_text() == f"{BEFORE}export TOKEN='{NEW_TOKEN}'\nexport PROJECT='2'\n"
    assert """PROJECT, for the whole of crew
  Used by    writer
  Needed     TOKEN cannot be tested without it, and it has no value here
""" in shown
    assert [seen.path for seen in fake.seen] == ["/example/projects/2"] and shown.count("Test ") == 2
    assert out.startswith(f"TOKEN is saved for crew, in {pair.level}.\nPROJECT is saved for crew, in {pair.level}.\n")
    # The bots' own `.env` can lack it just as well.
    status, _out, _shown = set_key(NEW_TOKEN, "yes", "", words=("TOKEN", "--bot", "writer"))
    assert status == 0 and read(pair.paths.bot_runtime("writer") / ".env") == {"TOKEN": NEW_TOKEN}


def test_a_needed_value_that_is_not_given_leaves_the_key_untested(pair, set_key, fake):  # noqa: F811
    pair.level.write_text(BEFORE)
    status, out, shown = set_key(NEW_TOKEN, " 2", "", "yes", "", words=("TOKEN",))
    assert status == 0 and read(pair.level)["TOKEN"] == NEW_TOKEN and "PROJECT" not in read(pair.level) and fake.seen == []
    assert "or press Enter to go on without it." in shown and shown.count("New value") == 3
    assert "Test       no level sets PROJECT, so TOKEN cannot be tested\n" in shown and "  Left       PROJECT stays as it is, since no value was given\n" in shown
    assert "PROJECT stays as it was, since no value was given.\n" in out


def test_it_is_asked_for_at_the_terminal_when_the_key_comes_by_standard_input(pair, set_key, monkeypatch):
    pair.level.write_text(BEFORE)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(NEW_TOKEN.encode())))
    status, _out, shown = set_key("2", "yes", "", words=("TOKEN", "--stdin"))
    assert status == 0 and shown.count("New value") == 1 and read(pair.level)["PROJECT"] == "2"


def test_a_needed_value_that_was_named_too_is_asked_for_once(pair, set_key):
    pair.level.write_text(BEFORE)
    status, out, shown = set_key(NEW_TOKEN, "", "yes", "", words=PAIR)
    assert status == 0 and shown.count("New value") == 2 and "Needed" not in shown and "PROJECT stays as it was" in out


# --- what a key reaches ----------------------------------------------------------


@pytest.fixture
def posthog(crew, fake):  # noqa: F811
    """``writer`` uses PostHog, by the row that is shipped, and its key is known in one region."""
    crew.needs["writer"] = [decl(POSTHOG, "mcp/posthog"), *(
        decl(name, "mcp/posthog", secret=False) for name in ("POSTHOG_HOST", "POSTHOG_PROJECT_ID"))]
    crew.level.write_text("A=1\n")
    for name in crew.needs:
        crew.started(name)

    def reaches(*projects: tuple, region="eu") -> None:
        fake.on("GET", r"/\w+\.posthog\.com/api/projects/.*", 401, {"detail": "Invalid personal API key."})
        fake.on("GET", rf"/{region}\.posthog\.com/api/projects/", body={"results": [{"id": at, "name": name} for at, name in projects]})
        for at, name in projects:
            fake.on("GET", rf"/{region}\.posthog\.com/api/projects/{re.escape(str(at))}/", body={"id": at, "name": name})
    return reaches


@pytest.fixture
def set_posthog(set_key):  # noqa: F811
    return lambda *answers: set_key(PH_KEY, *answers, words=(POSTHOG,))


def test_the_one_project_and_the_region_of_a_key_are_saved_with_it(crew, set_posthog, posthog, fake):  # noqa: F811
    posthog((7, "Example"))
    status, out, shown = set_posthog("yes", "")
    assert status == 0 and read(crew.level) == {
        "A": "1", POSTHOG: PH_KEY, "POSTHOG_HOST": "mcp-eu.posthog.com", "POSTHOG_PROJECT_ID": "7"}
    before = shown[:shown.index("Save them?")]
    for what in (f"{PROJECT}, 7", f"{HOST}, mcp-eu.posthog.com"):  # what is saved that nobody typed, and who gets it
        assert (f"  Key        {what}: Example (id 7, region EU)\n  Saved in   {crew.level}\n  Used by    writer\n"
                "  Test       ") in before
    assert "Type its number" not in shown and "Now " not in before
    # What is saved is what was tested: the key with that project.
    assert "/eu.posthog.com/api/projects/7/" in [seen.path for seen in fake.seen]
    assert out.count(" is saved for crew") == 3


def test_a_person_says_which_of_several_projects_it_is(crew, set_posthog, posthog):  # noqa: F811
    posthog((7, "Example"), (8, "Other"), region="us")
    status, _out, shown = set_posthog("3", "Other", "0", "2", "yes", "")
    assert status == 0 and read(crew.level)["POSTHOG_PROJECT_ID"] == "8" and read(crew.level)["POSTHOG_HOST"] == "mcp.posthog.com"
    assert f"""{POSTHOG} reaches each of these, and POSTHOG_PROJECT_ID says which one the bots use:
    1  Example (id 7, region US)
    2  Other (id 8, region US)
""" in shown
    assert shown.count("That is no number from 1 to 2.") == 3
    assert "POSTHOG_HOST, mcp.posthog.com: region US\n" in shown and "POSTHOG_PROJECT_ID, 8: Other (id 8, region US)\n" in shown


def test_no_project_need_be_chosen(crew, set_posthog, posthog):  # noqa: F811
    posthog((7, "Example"), (8, "Other"))
    status, out, shown = set_posthog("", "yes", "")
    assert status == 0 and "or press Enter to leave POSTHOG_PROJECT_ID without a value: " in shown
    assert read(crew.level) == {"A": "1", POSTHOG: PH_KEY, "POSTHOG_HOST": "mcp-eu.posthog.com"}
    assert "POSTHOG_PROJECT_ID stays as it was, since no value was given." in out


def test_ctrl_c_at_the_choice_ends_the_command(crew, set_posthog, posthog):  # noqa: F811
    posthog((7, "Example"), (8, "Other"))
    status, out, shown = set_posthog(KeyboardInterrupt())
    assert status == 4 and out == "interrupted; nothing was changed\n" and "Save " not in shown
    assert crew.level.read_text() == "A=1\n"


def _left(path, why: str, bot: str = "writer") -> str:
    return (f"since a value in {path} {why}. For {bot} alone: `claudlobby --fleet {FLEET} connector keys set {POSTHOG} "
            f"--bot {bot}`")


@pytest.mark.parametrize("theirs", [f"{POSTHOG}=phx-made-up-of-tester", f"{POSTHOG}={PH_KEY}", f"{POSTHOG}="])
def test_a_value_is_not_taken_when_a_bot_that_does_not_get_the_key_would_get_it(  # noqa: F811
        crew, set_key, set_posthog, posthog, theirs):
    crew.needs["tester"] = crew.needs["writer"]
    (crew.paths.bot_runtime("tester") / ".env").write_text(f"{theirs}\n")
    crew.started("tester")
    posthog((7, "Example"))
    status, out, shown = set_posthog("yes", "")
    assert status == 0 and read(crew.level) == {"A": "1", POSTHOG: PH_KEY} and "Save it?" in shown
    why = _left(crew.level, f"goes to tester too, and this {POSTHOG} does not")
    assert f"  Left       {HOST} and {PROJECT} stay as they are, {why}\n" in shown
    assert f"\n{HOST} and {PROJECT} stay as they were, {why}.\n" in out
    # For the one bot, by the command that it names, it is.
    status, _out, _shown = set_key(PH_KEY, "yes", "", words=(POSTHOG, "--bot", "writer"))
    assert status == 0 and read(crew.paths.bot_runtime("writer") / ".env") == {
        POSTHOG: PH_KEY, HOST: "mcp-eu.posthog.com", PROJECT: "7"}


@pytest.mark.parametrize("theirs, why", [
    ("has its own key", f"goes to dan of others too, and this {POSTHOG} does not"),
    ("reads the key there too", None), ("has this computer's key", None), ("does not use it", None),
    ("cannot be told", "may go to dan of others too, which cannot be told")])
def test_nor_when_a_bot_of_another_team_would(crew, set_posthog, posthog, theirs, why):  # noqa: F811
    """The file of a team in the installation's own folder is read by all of them."""
    _in_the_installations_own_folder(crew)
    (level := crew.root / ".env").write_text("A=1\n")
    crew.another_team("dan")
    crew.needs["dan"] = Declared([] if theirs in ("does not use it", "cannot be told") else crew.needs["writer"])
    if theirs == "has this computer's key":  # which the installation's wins over, once that has one
        (crew.home / ".env").write_text(f"{POSTHOG}=phx-made-up-of-all\n")
    if theirs == "cannot be told":
        crew.needs["dan"].unread = {"bank": "made up"}
    if theirs == "has its own key":
        (crew.contexts[1].paths.fleet_config_dir / ".env").write_text(f"{POSTHOG}=phx-made-up-of-dan\n")
    crew.started("dan", team="others")
    posthog((7, "Example"))
    status, _out, shown = set_posthog("yes", "")
    assert status == 0 and (PROJECT in read(level)) == (HOST in read(level)) == (why is None)
    assert (f"{HOST} and {PROJECT} stay as they are, {_left(level, why)}\n" in shown) if why else ("  Left  " not in shown)
    also = "  Used by    writer\n  Also       dan of others, for posthog: every team of this installation reads this file"
    # Before the key is typed, though the file has none yet, and for each value that goes with it.
    assert shown.count(also) == 3 * (theirs in ("reads the key there too", "has this computer's key"))


@pytest.mark.parametrize("line", [f"A=1; {PROJECT}=8", f"true && export {PROJECT}=8", f"read {PROJECT} < /dev/null"])
@pytest.mark.parametrize("whose", ["the team", "writer"])
def test_a_value_that_a_line_may_set_is_not_chosen_again(crew, set_posthog, posthog, line, whose):  # noqa: F811
    path = crew.level if whose == "the team" else crew.paths.bot_runtime(whose) / ".env"
    path.write_text(f"{line}\n")
    posthog((7, "Example"))
    status, out, shown = set_posthog("yes", "")
    why = f"since a line in {path} may set {PROJECT} in a form this check cannot read"
    assert status == 0 and f"{PROJECT} stays as it is, {why}\n" in shown and f"{PROJECT} stays as it was, {why}.\n" in out
    assert f"{PROJECT}='7'" not in crew.level.read_text() and path.read_text().startswith(line) and "Test       not known" not in shown
    assert read(crew.level)[HOST] == "mcp-eu.posthog.com"


@pytest.mark.parametrize("line", [
    ". F", "[ -f F ] && . F", "if [ -f F ]; then . F; fi", "{ . F; }", "for x in F; do . $x; done", "false || source F",
    'eval "$(cat F)"', "export $(cat F)", 'while read -r l; do export "$l"; done < F', "A=1; if true; then . F; fi",
    "\\. F", "if . F; then :; fi", "case x in x) . F;; esac", "command . F",
    f': "${{{PROJECT}:=8}}"; export {PROJECT}', f"read {PROJECT} < N; export {PROJECT}",
    f"printf -v {PROJECT} 8; export {PROJECT}", f"declare -x {PROJECT}=8"])
def test_a_line_that_sets_a_value_in_any_form_is_seen(tmp_path, line):
    """As bash has it, so each of these does set the value."""
    (tmp_path / "F").write_text(f"{PROJECT}=8\n")
    (tmp_path / "N").write_text("8\n")
    (tmp_path / "one.env").write_text(f"{line}\n")
    said = subprocess.run(["bash", "-c", f'set -a; . ./one.env; printenv {PROJECT}'], cwd=tmp_path, capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"]}, timeout=60)
    assert said.stdout == "8\n" and _may_set_at_all(line, PROJECT)


@pytest.mark.parametrize("line", [
    "umask 077", "ulimit -n 4096", "unset FOO", "PATH=$PATH:~/bin", "if [ -d ~/bin ]; then PATH=~/bin:$PATH; fi", "cd ~", "TUlJRQ",
    "export A=1 B=2", "export A=$(cat F)", f"# . {PROJECT}", f"URL=https://example.com/${PROJECT}", f"{PROJECT}=", f"MY_{PROJECT}=8",
    "NOTE='what to do. then go'", 'NOTE="please do source it"', "export FOO=1  # what to do. Then . ask"])
def test_a_line_that_does_not_is_not(line):
    assert not _may_set_at_all(line, PROJECT)


def test_a_line_that_does_not_name_a_value_is_no_reason_to_leave_it(crew, set_posthog, posthog):  # noqa: F811
    """Not even one that no reader here knows, in the file of a bot that would get the value."""
    crew.needs["tester"] = crew.needs["writer"]
    (crew.paths.bot_runtime("tester") / ".env").write_text(
        'PEM="-----BEGIN PRIVATE KEY-----\nTUlJRQ\n-----END PRIVATE KEY-----"\numask 077\nif true; then\n  B=2\nfi\n')
    crew.started("tester")
    posthog((7, "Example"))
    status, _out, shown = set_posthog("yes", "")
    assert status == 0 and "  Left  " not in shown
    assert read(crew.level) == {"A": "1", POSTHOG: PH_KEY, HOST: "mcp-eu.posthog.com", PROJECT: "7"}


def test_a_bot_that_runs_with_another_value_is_named_beside_the_chosen_one(crew, set_posthog, posthog):  # noqa: F811
    crew.started("writer", **{PROJECT: "8"})
    posthog((7, "Example"))
    _status, _out, shown = set_posthog("")
    assert shown.count("  Now        writer runs with another value\n") == 1
    assert "  Used by    writer\n  Now  " in shown[shown.index(f"{PROJECT}, 7"):]


def test_a_value_that_the_bots_have_is_not_chosen_again(crew, set_posthog, posthog):  # noqa: F811
    crew.level.write_text("POSTHOG_PROJECT_ID=8\nPOSTHOG_HOST=mcp-eu.posthog.com\n")
    posthog((7, "Example"), (8, "Other"))
    status, _out, shown = set_posthog("yes", "")
    assert status == 0 and "reaches" not in shown and read(crew.level)["POSTHOG_PROJECT_ID"] == "8" and "Save it?" in shown


@pytest.mark.parametrize("listed", [("7", "8"), ("7",)])
@pytest.mark.parametrize("host", ["", f"{HOST}=mcp-eu.posthog.com\n"])
def test_a_bot_with_its_own_project_takes_the_choice_from_nobody(crew, posthog, fake, listed, host):  # noqa: F811
    """The key is the team's, and so is what is chosen. ``tester`` has a project of its own, which the list may lack."""
    crew.needs["tester"] = crew.needs["writer"]
    (crew.paths.bot_runtime("tester") / ".env").write_text(f"{PROJECT}=8\n{host}")
    posthog(*((int(at), "Example") for at in listed))
    fake.on("GET", r"/eu\.posthog\.com/api/projects/8/", body={"id": 8, "name": "Other"})
    changes = begin_set(root=crew.root, fleet=FLEET, names=[POSTHOG])
    changes.keys[0].take(PH_KEY)
    changes.test()
    found = {name: [values[name] for _words, values in options] for _key, theirs, options in changes.choices() for name in theirs
             if any(name in values for _words, values in options)}
    assert found == {HOST: ["mcp-eu.posthog.com"], PROJECT: [*listed]} and not changes.left
    gets = {name: change.bots for _key, theirs, _options in changes.choices() for name, change in theirs.items()}
    # What is shown beside each is of one project, and not of the one that ``tester`` has of its own.
    assert not any("id 8" in words for _key, _theirs, options in changes.choices() if len(options) == 1 for words, _values in options)
    assert gets == {PROJECT: ("writer",), HOST: ("writer",) if host else ("tester", "writer")}


def test_a_value_is_not_taken_for_a_bot_that_the_test_did_not_find_it_for(crew, set_posthog, posthog, fake):  # noqa: F811
    """A key that is limited to one project gives no list. So nothing is found for ``writer``, which has no project."""
    crew.needs["tester"] = crew.needs["writer"]
    (crew.paths.bot_runtime("tester") / ".env").write_text(f"{PROJECT}=8\n")
    posthog((8, "Other"))
    fake.on("GET", r"/eu\.posthog\.com/api/projects/", 403, {"detail": "Made up."})
    status, _out, shown = set_posthog("yes", "")
    why = _left(crew.level, "goes to writer too, and the test did not find the same there", "tester")
    assert status == 0 and f"  Left       {HOST} stays as it is, {why}\n" in shown and read(crew.level) == {"A": "1", POSTHOG: PH_KEY}


@pytest.mark.parametrize("name, shown_as", [
    ("Ex\x1b[2Jample\r\nSave it? yes\x9b\u202e", "Ex [2Jample Save it? yes (id 7, region EU)"),
    ("Other (id 8, region US)" + " " * 60 + "2  Real one", "Other (id 8, region US) 2 Real one (id 7, region EU)"),
    ("n" * 5000, "n" * 40 + "... (id 7, region EU)"), (None, "id 7, region EU"), ("\x1b", "id 7, region EU"),
    (["a", 1], "['a', 1] (id 7, region EU)"), (f"ours, {PH_KEY}", "ours, [key] (id 7, region EU)")])
def test_a_providers_words_move_nothing_on_the_terminal_and_say_no_key(crew, set_posthog, posthog, name, shown_as):  # noqa: F811
    posthog((7, name))
    status, out, shown = set_posthog("")
    assert status == 0 and f"POSTHOG_PROJECT_ID, 7: {shown_as}\n" in shown and "\x1b" not in shown + out and PH_KEY not in shown + out


@pytest.mark.parametrize("at", ["7'", "7\n8", " 7", "\u0667", {"a": 1}, None, "7      Saved in   /nowhere", "x7"])
def test_a_providers_value_that_is_none_of_its_kind_is_not_offered(crew, set_posthog, posthog, at):  # noqa: F811
    posthog((at, "Example"))
    status, _out, shown = set_posthog("yes", "")
    assert status == 0 and "POSTHOG_PROJECT_ID" not in shown
    assert read(crew.level) == {"A": "1", POSTHOG: PH_KEY, "POSTHOG_HOST": "mcp-eu.posthog.com"}
