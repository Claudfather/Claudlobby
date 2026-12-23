"""The reader of the record usage-limit-hook.sh keeps when Claude refuses a bot's sign-in."""
import os

import pytest

from claudlobby.claude_signin import signed_out


@pytest.mark.parametrize("text, answer", [
    (None, None), (b"1791578400\n", {"since": "2026-10-09T20:40:00Z"}),
    # There is a record, so the bot is signed out; only the time is lost.
    (b"1791578400\n1791570000000000000\n", {"since": "2026-10-09T20:40:00Z"}),
    (b"", {"since": None}), (b"soon\n", {"since": None}), (b"\xff\xfe", {"since": None}), (b"9" * 40, {"since": None})])
def test_the_record_says_signed_out_and_since_when(tmp_path, text, answer):
    (tmp_path / "data").mkdir()
    if text is not None:
        (tmp_path / "data/.signed-out").write_bytes(text)
    assert signed_out(tmp_path) == answer


@pytest.mark.parametrize("later, refused", [
    ((), True),
    (("bot/data/.last-tool-call",), False),  # Claude answered since
    (("bot/data/.spawn",), True),  # started again with the same sign-in
    (("root/.env",), True),  # saved, and this session started before it
    (("root/.env", "bot/data/.spawn"), False), (("bot/.env", "bot/data/.spawn"), False),
    (("home/.env", "bot/data/.spawn"), False), (("fleet/.env", "bot/data/.spawn"), False),
    (("other/.env", "bot/data/.spawn"), True),  # no session reads that one
    (("bot/data/.spawn", "root/.env"), True)])
def test_a_record_older_than_what_ended_the_refusal_says_nothing(tmp_path, monkeypatch, later, refused):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    bot = tmp_path / "local/f/runtime/bots/b"
    (bot / "data").mkdir(parents=True)
    paths = {"bot": bot, "root": tmp_path, "home": tmp_path / "home", "fleet": tmp_path / "local/f", "other": tmp_path / "local"}
    paths["home"].mkdir()
    names = ("bot/data/.last-tool-call", "bot/data/.spawn", *(f"{where}/.env" for where in paths))
    for name in (*names, "bot/data/.signed-out"):
        where, _, rest = name.partition("/")
        file = paths[where] / rest
        file.write_text("1791578400\n")
        os.utime(file, (200, 200) if rest == "data/.signed-out" else (100, 100))
    for order, name in enumerate(later):
        where, _, rest = name.partition("/")
        os.utime(paths[where] / rest, (300 + order, 300 + order))
    assert (signed_out(bot) is not None) is refused


def test_a_folder_that_cannot_be_looked_at_is_not_a_refusal(tmp_path):
    (tmp_path / "data").write_text("a file where the folder should be")
    assert signed_out(tmp_path) is None


@pytest.mark.parametrize("kind", ["pipe", "link", "folder"])
def test_a_record_that_is_not_a_plain_file_has_no_time(tmp_path, kind):
    record = tmp_path / "data/.signed-out"
    record.parent.mkdir()
    if kind == "pipe":
        os.mkfifo(record)
    elif kind == "link":
        (tmp_path / "other").write_text("1791578400\n")
        record.symlink_to(tmp_path / "other")
    else:
        record.mkdir()
    assert signed_out(tmp_path) == {"since": None}
