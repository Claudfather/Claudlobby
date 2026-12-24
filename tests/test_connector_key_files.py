"""A key that is a file (#3401): `connector keys set NAME --file` saves a copy of it, and tells what still has the old one.

The team is that of ``tests/fixtures/key_crew.py``. Its two bots use Google's Search Console, whose key is a file, with the row
that is shipped for it, and a local stand-in answers for Google. Every key is made here.
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import stat

import pytest

from claudlobby import dotenv
from claudlobby.dotenv import key_line, read
from tests.fixtures.fake_provider import decl, fake, table  # noqa: F401 - a fixture
from tests.fixtures.key_crew import FLEET
from tests.test_connector_keys import CAN_GO, at_a_terminal, crew, set_key  # noqa: F401 - fixtures
from tests.test_key_checks_services import GOOGLE_TOKEN, google_file, pem, shipped  # noqa: F401 - fixtures

NAME = "GSC_SA_KEY_PATH"
#: The key before the new one. Nobody signs with it, so it need not be a real one.
OLD_TEXT = json.dumps({"private_key": "-----BEGIN PRIVATE KEY-----\nmade0up0old0key\n-----END PRIVATE KEY-----\n"}, indent=2)
OTHERS = "claudlobby --fleet others bot restart dan"


@pytest.fixture
def files(crew, fake, google_file, tmp_path, monkeypatch):  # noqa: F811
    """The old file, which the team runs with, and the new one, which works."""
    rows = {**table(fake), "google-search-console": shipped(fake.base)["google-search-console"]}
    monkeypatch.setattr("tests.fixtures.key_crew.table", lambda _provider: rows)
    fake.on("POST", GOOGLE_TOKEN, body={"access_token": "not-a-real-access-token"})
    fake.on("GET", "/www.googleapis.com/webmasters/v3/sites", body={"siteEntry": [{"siteUrl": "made-up"}]})
    (old := tmp_path / "old.json").write_text(OLD_TEXT)
    for bot in ("writer", "tester"):
        crew.needs[bot] = [decl(NAME, "mcp/google-search-console")]
    crew.level.write_text(key_line(NAME, str(old)) + "\n")
    crew.another_team("dan")
    crew.contexts[1].paths.fleet_config_dir.mkdir(parents=True, exist_ok=True)
    for bot in ("writer", "tester"):
        crew.started(bot)
    crew.started("lead", **{NAME: ""})
    crew.started("dan", "others", ITS="own")
    return old, google_file


def _copies(crew) -> list[Path]:
    return sorted((crew.root / "state/keys" / FLEET).glob("*"))


def _why(out: str) -> list[str]:
    """The reasons to keep the old key."""
    after = out.partition(f"Keep the old {NAME} valid at its provider:\n")[2]
    return [line[4:] for line in after.splitlines() if line[:4] == "  - "]


@pytest.mark.parametrize("typed", [False, True])
def test_a_new_file_is_saved_and_whatever_still_has_the_old_one_is_named(crew, files, set_key, typed):  # noqa: F811
    old, new = files
    conf = crew.home / ".config/claudlobby/github-app.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(f"# made up\nGITHUB_APP_PRIVATE_KEY_PATH={old}\n")
    crew.started("lead", **{NAME: ""}, HANDED_ON=OLD_TEXT)  # the text itself, as `secret_files:` gives it
    crew.started("dan", "others", SOME_FILE=str(old))
    answers, words = (["yes", "writer"], [NAME, "--file", str(new)]) if not typed else ([str(new), "yes", "writer"], [NAME])
    status, out, shown = set_key(*answers, words=words)
    assert status == 0 and f"  Key        {NAME}, the one in {new}\n" in shown and "  Test       works" in shown
    assert "  Restart    lead, tester and writer read a changed key only at a restart" in shown
    path = Path(read(crew.level)[NAME])
    if typed:
        assert path == new and _copies(crew) == [] and "Copied to" not in shown and "that you gave" not in out
    else:
        assert _copies(crew) == [path] and path.read_bytes() == new.read_bytes() and stat.S_IMODE(path.stat().st_mode) == 0o600
        assert f"  Copied to  {path.parent}, for your user only." in shown and f"at {path}.\n" in out
        assert out.endswith("The file that you gave still has the key in it.\n")
    assert _why(out) == [
        "lead runs with it, as HANDED_ON, though it declares no use of it.",  # with its restart in the line above for it
        "tester was started before the new file was saved, and runs with the old one.",
        f"dan of others runs with it, as SOME_FILE, until it restarts: {OTHERS}.",
        f"{conf} still names the old file, {old}, in line 2, so change that there first."]
    assert "  writer was restarted and runs with the new key." in out and "made0up0old0key" not in out + shown
    assert all(f"claudlobby --fleet {FLEET} bot restart {bot}\n" in out for bot in ("lead", "tester"))
    assert f"Older file of {NAME}, still there: {old}. Leave it there until" in out and old.read_text() == OLD_TEXT


def test_the_old_one_can_go_once_nothing_names_it_and_no_file_is_deleted(crew, files, set_key):  # noqa: F811
    old, new = files
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"The old {NAME} was not found." in out and "and for the path of its old file, at:" in out and CAN_GO in out
    assert f"Older file of {NAME}, still there: {old}. Delete it too once nothing uses it: no file is deleted here." in out
    assert old.exists()


@pytest.mark.parametrize("line", ['{}="$HOME/old.json"', "export {}=~/old.json"])
def test_a_line_that_begins_with_the_home_folder_names_the_old_file_too(crew, files, set_key, line):  # noqa: F811
    _old, new = files
    (old := crew.home / "old.json").write_text(OLD_TEXT)
    crew.level.write_text(line.format(NAME) + "\n")
    crew.started("dan", "others", HANDED_ON=OLD_TEXT)
    crew.down("writer"), crew.down("tester")  # so that only the line tells which file it was
    out = set_key("yes", words=(NAME, "--file", str(new)))[1]
    assert f"  - dan of others runs with it, as HANDED_ON, until it restarts: {OTHERS}.\n" in out
    assert f"Older file of {NAME}, still there: {old}. Leave it" in out


def test_a_bot_whose_own_line_still_names_the_old_file_is_offered_no_restart(crew, files, set_key, tmp_path):  # noqa: F811
    """It would start with the old key again."""
    old, new = files
    (link := tmp_path / "link.json").symlink_to(old)
    (own := crew.paths.bot_runtime("writer") / ".env").write_text(key_line(NAME, str(link)) + "\n")
    crew.started("writer", **{NAME: str(old)})
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert crew.restarts == ["tester"] and f"{own} still names the old file, {link}, in line 1, so change that there first" in out


def test_an_old_file_with_more_than_a_key_in_it_is_looked_for_as_a_whole(crew, files, set_key):  # noqa: F811
    """What of it is the key cannot be told, so it says that it did not look for a part of it."""
    old, new = files
    old.write_text("user = made-up-user\npassword = made0up0old0password\n")
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert "It could not look at:\n  - a text with only a part of the old file in it, since which part of it is the key" in out


def test_every_older_copy_is_named_and_a_bot_that_names_one_counts(crew, files, set_key, pem):  # noqa: F811
    old, new = files
    set_key("yes", "yes", words=(NAME, "--file", str(new)))
    first, = _copies(crew)
    first.write_text("-----BEGIN PRIVATE KEY-----\nmade0up0older0key\n-----END PRIVATE KEY-----\n")
    (second := first.with_name(f"{NAME}.2026-12-24-000000")).write_text(OLD_TEXT)
    (third := first.with_name(f"{NAME}.2026-12-23-000000")).write_bytes(new.read_bytes())  # the new key, from an earlier try
    crew.level.write_text(key_line(NAME, str(second)) + "\n")
    crew.started("dan", "others", SOME_FILE=str(first))
    crew.started("lead", **{NAME: ""}, SOME_FILE=str(third))
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"valid at its provider: dan of others runs with it, as SOME_FILE, until it restarts: {OTHERS}.\n" in out
    older = ", ".join(sorted(map(str, (first, second, third))))
    assert f"Older files of {NAME}, still there: {older}. Leave them there until" in out


@pytest.mark.parametrize("given", ["the same file", "the same content", "the same key in another file", "its own copy"])
def test_the_same_key_again_is_never_one_to_delete(crew, files, set_key, pem, given):  # noqa: F811
    old, new = files
    if given == "its own copy":
        set_key("yes", "yes", words=(NAME, "--file", str(new)))
        copy, = _copies(crew)
        (older := copy.with_name(f"{NAME}.2025-01-01-000000")).write_text(OLD_TEXT)
        for file in (copy, new):
            status, out, _shown = set_key(words=(NAME, "--file", str(file)))
            assert status == 0 and f"{NAME} already named a file with this key for {FLEET}" in out
            assert _copies(crew) == [older, copy]
            assert "Keep the old" not in out and CAN_GO not in out and f"still there: {older}. Leave it" in out
            assert ("The file that you gave still has" in out) == (file == new)  # the bots read the other
        return
    before = {"the same file": new, "the same content": old, "the same key in another file": old}[given]
    before.write_text(pem.read_text() if given == "the same key in another file" else new.read_text())
    crew.level.write_text(key_line(NAME, str(before)) + "\n")
    (older := crew.root / "state/keys" / FLEET / f"{NAME}.2025-01-01-000000").parent.mkdir(parents=True, mode=0o700)
    older.write_text(OLD_TEXT)  # another key, which nothing uses any more: that says nothing of the one before this
    for bot in ("writer", "tester"):
        crew.started(bot)
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"Keep the old {NAME} valid at its provider: this one looks like the same key.\n" in out and CAN_GO not in out
    assert f"Older files of {NAME}, still there: {', '.join(sorted(map(str, (before, older))))}. Leave them" in out
    assert crew.restarts == ["tester", "writer"]
    assert ("The file that you gave still has" in out) == (before != new)


@pytest.mark.parametrize("gone", [True, False])
def test_an_old_file_that_cannot_be_read_keeps_its_key(crew, files, set_key, gone):  # noqa: F811
    old, new = files
    old.unlink() if gone else old.chmod(0)
    (own := crew.contexts[1].paths.bot_runtime("dan") / ".env").write_text(f"SOME_FILE={old}\n")
    out = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"the old file, {old}, could not be read, so what its key was cannot be told" in out
    assert (f"{own} still names the old file, {old}, in line 1" in out) == (not gone)
    assert (f"still there: {old}" in out) == (not gone)


def test_an_old_file_that_is_moved_away_while_the_question_is_open_is_still_looked_for(crew, files, set_key):  # noqa: F811
    old, new = files
    crew.started("dan", "others", HANDED_ON=OLD_TEXT)
    out = set_key(lambda: old.unlink() or "yes", "yes", words=(NAME, "--file", str(new)))[1]
    assert f"valid at its provider: dan of others runs with it, as HANDED_ON, until it restarts: {OTHERS}.\n" in out


def test_a_file_that_changes_while_it_is_tested_is_not_known_to_work(crew, files, set_key, fake):  # noqa: F811
    _old, new = files
    before = new.read_bytes()
    fake.on("POST", GOOGLE_TOKEN, fn=lambda _req: new.write_text("another") and (
        200, {}, {"access_token": "not-a-real-access-token"}))
    out, shown = set_key("yes", "yes", words=(NAME, "--file", str(new)))[1:]
    assert "the file changed while it was tested" in shown and "this one is not known to work" in out
    assert _copies(crew)[0].read_bytes() == before


def test_a_save_that_fails_leaves_no_copy(crew, files, set_key, monkeypatch):  # noqa: F811
    old, new = files

    def full(*_args, last_check, **_more):
        assert len(_copies(crew)) == 1  # which is there first, so that no bot gets a path to nothing
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(dotenv, "edit", lambda *args, check_only=False, **more: check_only or full(*args, **more))
    status, out, _shown = set_key("yes", words=(NAME, "--file", str(new)))
    assert status == 6 and "the key was not saved" in out and _copies(crew) == [] and read(crew.level)[NAME] == str(old)


def test_a_bot_whose_shell_cannot_open_the_copy_is_named_before_the_yes(crew, files, set_key):  # noqa: F811
    _old, new = files
    bot = crew.fleet.bots["writer"]
    bot.isolation, crew.fleet.bots["tester"].sandbox.enabled = replace(bot.isolation, shared_config=True), True
    assert "Not for" not in set_key("", words=(NAME, "--file", str(new)))[2]  # it takes both
    bot.sandbox.enabled = True
    shown = set_key("", words=(NAME, "--file", str(new)))[2]
    assert "\n  Not for    the shell of writer: with isolation and the sandbox on" in shown
    assert "Not for" not in set_key(str(new), "", words=(NAME,))[2] and _copies(crew) == []


@pytest.mark.parametrize("what, why", [("made-up-typed-here", "No such file or directory"), ("folder", "it is no plain file"),
                                       ("empty", "the file has nothing in it"), ("a\0b", "could not be read (ValueError)")])
def test_what_is_no_file_with_a_key_is_refused(crew, files, set_key, tmp_path, monkeypatch, what, why):  # noqa: F811
    """And not repeated, since it can be a key that was typed there."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "folder").mkdir()
    (tmp_path / "empty").write_text("\n")
    before = crew.level.read_text()
    status, out, shown = set_key(words=(NAME, "--file", what))
    assert status in (2, 6) and why in out and "nothing was changed" in out and str(tmp_path / what) not in out + shown
    assert crew.level.read_text() == before and not os.path.lexists(crew.root / "state/keys")


def test_a_folder_that_is_typed_is_a_value_like_any_other(crew, files, set_key, tmp_path):  # noqa: F811
    out = set_key(str(tmp_path), "yes", "yes", words=(NAME,))[1]
    assert f"{NAME} is saved" in out and "Keep the old" not in out and CAN_GO not in out and "Older file" not in out
