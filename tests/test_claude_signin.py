"""The reader of the record usage-limit-hook.sh keeps when Claude refuses a bot's sign-in."""
import pytest

from claudlobby.claude_signin import signed_out


@pytest.mark.parametrize("text, answer", [
    (None, None), (b"1791578400\n", {"since": "2026-10-09T20:40:00Z"}),
    # There is a record, so the bot is signed out; only the time is lost.
    (b"", {"since": None}), (b"soon\n", {"since": None}), (b"\xff\xfe", {"since": None}), (b"9" * 40, {"since": None})])
def test_the_record_says_signed_out_and_since_when(tmp_path, text, answer):
    (tmp_path / "data").mkdir()
    if text is not None:
        (tmp_path / "data/.signed-out").write_bytes(text)
    assert signed_out(tmp_path) == answer
