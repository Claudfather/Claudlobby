"""#4075: the note that a bot is to be left alone: its file, when it is over, who may take it away, and its words.

Python reads the file in ``leave_alone.standing``, the scripts in ``bot_left_alone`` (lib-common.sh). The cases of
``FILES`` hold the two together.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from claudlobby import leave_alone
from claudlobby.leave_alone import LeaveAloneError, Note

LIB = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts/lib-common.sh"
HOUR = 3600
ALEX, ARI = "bot:acme/alex", "bot:acme/ari"


@pytest.fixture
def bot(tmp_path):
    folder = tmp_path / "alex"
    (folder / "data").mkdir(parents=True)
    return folder


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _file(bot):
    return bot / "data/.leave-alone"


def _shell(bot):
    """What the scripts read: until when, or None."""
    done = subprocess.run(["bash", "-c", f'. "{LIB}"; bot_left_alone "$1"', "_", str(bot)],
                          capture_output=True, text=True, timeout=20)
    assert done.returncode in (0, 1) and not done.stderr
    return done.stdout.strip() if done.returncode == 0 else None


def _both(bot):
    """The end of the note that stands, as both readers see it."""
    note = leave_alone.standing(bot)
    until = None if note is None else _iso(note.until)
    assert _shell(bot) == until
    return until


def test_a_note_stands_for_its_time_and_is_one_json_line(bot):
    now = int(time.time())
    note = leave_alone.leave(bot, by="operator", reason='it says "done" {twice}', seconds=4 * HOUR, now=now)
    assert note == Note(until=now + 4 * HOUR, by="operator", reason='it says "done" {twice}', set_at=now)
    assert _both(bot) == _iso(now + 4 * HOUR)
    raw = _file(bot).read_text()
    assert raw.count("\n") == 1 and json.loads(raw)["until"] == _iso(now + 4 * HOUR)
    assert leave_alone.standing(bot, now=now + 4 * HOUR - 1) == note
    assert leave_alone.standing(bot, now=now + 4 * HOUR) is None


def test_no_file_or_no_folder_is_no_note(bot, tmp_path):
    assert _both(bot) is None and _both(tmp_path / "nobody") is None


def test_a_note_is_over_when_its_time_is_or_when_the_bot_has_a_new_session(bot):
    now = int(time.time())
    leave_alone.leave(bot, by="operator", reason="a look", seconds=HOUR, now=now - HOUR)
    assert _both(bot) is None
    leave_alone.leave(bot, by="operator", reason="a look", seconds=HOUR)
    spawn = bot / "data/.spawn"
    spawn.write_text("boot\n")
    at = _file(bot).stat().st_mtime_ns
    os.utime(spawn, ns=(at, at))
    assert _both(bot) is not None
    os.utime(spawn, ns=(at + 10**9, at + 10**9))  # a whole second: the bash that a Mac has compares nothing finer
    assert _both(bot) is None
    # A session from before the note is the one it protects.
    os.utime(spawn, ns=(at - HOUR * 10**9, at - HOUR * 10**9))
    assert _both(bot) is not None


def _record(**changes):
    now = int(time.time())
    record = {"by": "operator", "reason": "a look", "set_at": _iso(now), "set_epoch": now,
              "until": _iso(now + HOUR), "until_epoch": now + HOUR} | changes
    return json.dumps(record, sort_keys=True) + "\n"


NO_REASONS = ["  ", "two\nlines", "x" * 201, "a\N{ZERO WIDTH SPACE}b", "\x1b[2J"]  # not one line that can be seen
FILES = {
    "empty": lambda file: file.write_text(""),
    "no json": lambda file: file.write_text("until tomorrow\n"),
    "cut short": lambda file: file.write_text(_record()[:-30]),
    "no name": lambda file: file.write_text(_record(by="some body")),
    "no reason": lambda file: file.write_text(_record(reason="")),
    "a key more": lambda file: file.write_text(_record(zeal=1)),
    "longer than a note may be": lambda file: file.write_text(_record(
        until_epoch=int(time.time()) + 73 * HOUR, until=_iso(time.time() + 73 * HOUR))),
    "ends before it begins": lambda file: file.write_text(_record(until_epoch=5, until=_iso(5))),
    "a link": lambda file: file.symlink_to(file.parent / "elsewhere"),
    "a link to a note": lambda file: ((file.parent / "elsewhere").write_text(_record()),
                                      file.symlink_to(file.parent / "elsewhere")),
    "a pipe": os.mkfifo,
    "a folder": lambda file: file.mkdir(),
}


@pytest.mark.parametrize("made", FILES.values(), ids=FILES)
def test_a_note_that_cannot_be_read_counts_for_72_hours_and_a_person_takes_it_away(bot, made):
    file = _file(bot)
    made(file)
    at = int(time.time()) - HOUR
    os.utime(file, (at, at), follow_symlinks=False)
    assert leave_alone.standing(bot) == Note(until=at + 72 * HOUR)
    assert _both(bot) == _iso(at + 72 * HOUR)
    with pytest.raises(LeaveAloneError, match="^the note can't be read, and it may be a person's, so a bot can't"):
        leave_alone.end(bot, by=ARI)
    assert leave_alone.end(bot, by="operator") == Note(until=at + 72 * HOUR)
    assert not os.path.lexists(file) and _both(bot) is None
    made(file)
    os.utime(file, (at - 72 * HOUR,) * 2, follow_symlinks=False)
    assert _both(bot) is None
    # A new note takes the place of whatever is there.
    assert leave_alone.leave(bot, by="operator", reason="a look", seconds=HOUR).reason == "a look"
    assert _both(bot) is not None


@pytest.mark.parametrize("reason", NO_REASONS)
def test_a_note_whose_reason_breaks_the_rules_counts_as_one_that_cannot_be_read(bot, reason):
    now = int(time.time())
    _file(bot).write_text(_record(reason=reason))
    note = leave_alone.standing(bot)
    assert note == Note(until=note.until) and 0 <= note.until - now - HOUR <= 5
    assert _both(bot) == note.end  # its own end, which the scripts read too
    with pytest.raises(LeaveAloneError, match="^the note can't be read, and it may be a person's, so a bot can't"):
        leave_alone.end(bot, by=ARI)
    assert leave_alone.end(bot, by="operator") == note


def test_a_file_that_cannot_be_removed_is_named(bot):
    (_file(bot) / "kept").mkdir(parents=True)
    for change in (lambda: leave_alone.end(bot, by="operator"),
                   lambda: leave_alone.leave(bot, by="operator", reason="a look", seconds=HOUR)):
        with pytest.raises(LeaveAloneError, match=r"^data/\.leave-alone in the bot's folder can't be removed; "):
            change()
    assert (_file(bot) / "kept").is_dir()


def test_a_manager_changes_its_own_note_but_not_a_persons(bot):
    leave_alone.leave(bot, by=ARI, reason="a look", seconds=HOUR)
    assert leave_alone.leave(bot, by=ARI, reason="a longer look", seconds=2 * HOUR).reason == "a longer look"
    leave_alone.leave(bot, by="operator", reason="mine", seconds=HOUR)
    for change in (lambda: leave_alone.end(bot, by=ARI),
                   lambda: leave_alone.leave(bot, by=ARI, reason="a look", seconds=HOUR)):
        with pytest.raises(LeaveAloneError, match="^a person set this note, so a bot can't change it or take it away$"):
            change()
    assert leave_alone.standing(bot).reason == "mine"
    assert leave_alone.end(bot, by="operator").by == "operator" and leave_alone.end(bot, by="operator") is None


def test_a_note_that_is_over_is_anybodys_to_replace(bot):
    leave_alone.leave(bot, by="operator", reason="mine", seconds=HOUR, now=time.time() - HOUR)
    assert leave_alone.end(bot, by=ARI) is None and not _file(bot).exists()


@pytest.mark.parametrize("reason", ["", *NO_REASONS])
def test_a_reason_is_one_line_that_can_be_seen(bot, reason):
    with pytest.raises(LeaveAloneError, match="^--reason must be one line of 1 to 200 characters that can be seen$"):
        leave_alone.leave(bot, by="operator", reason=reason, seconds=HOUR)
    assert not _file(bot).exists()


@pytest.mark.parametrize("text, seconds", [("1m", 60), ("30m", 1800), ("4h", 4 * HOUR), ("72h", 72 * HOUR),
                                           ("3d", 72 * HOUR), ("4320m", 72 * HOUR)])
def test_a_time_is_minutes_hours_or_days(text, seconds):
    assert leave_alone.seconds(text) == seconds


@pytest.mark.parametrize("text", ["", "0m", "4", "h", "-1h", "1.5h", "73h", "4d", "4321m", "4 h", "4H", "99999999999h",
                                  "\N{ARABIC-INDIC DIGIT FOUR}h"])
def test_another_time_is_refused(text):
    with pytest.raises(LeaveAloneError, match="^--for takes a time from 1m to 72h, such as 30m, 4h or 3d$"):
        leave_alone.seconds(text)


def test_the_words_of_a_note():
    note, theirs, broken = (Note(until=1_800_000_000, by=by, reason=reason, set_at=set_at) for by, reason, set_at in (
        ("operator", "why it stops", 1_799_985_600), (ARI, "a look", 1_799_985_600), (None, None, None)))
    assert note.line("alex") == "left alone until 2027-01-15T08:00:00Z (set by operator): why it stops"
    assert note.line("alex", gone=True) == (
        "left alone until 2027-01-15T08:00:00Z (set by operator): why it stops. Its session is gone, and keepalive "
        "does not bring it back before then.")
    assert broken.line("alex") == (
        "a note to leave it alone is on record but can't be read; it counts until 2027-01-15T08:00:00Z. To take it "
        "away, run bot leave-alone alex --end.")
    assert note.refusal("alex", "restarted") == (
        "alex is left alone until 2027-01-15T08:00:00Z (set by operator: why it stops), so it was not restarted")
    assert broken.refusal("alex", "stopped") == (
        "a note to leave alex alone is on record but can't be read; it counts until 2027-01-15T08:00:00Z, so it was "
        "not stopped")
    way = "to do it anyway, take the note away first: bot leave-alone alex --end"
    person = "only a person can take this note away"
    assert [note.way_on("alex", by) for by in ("operator", ARI, ALEX)] == [way, person, person]
    assert [theirs.way_on("alex", by) for by in ("operator", ARI, ALEX)] == [
        way, way, "your team's manager or a person can take this note away"]
    assert [broken.way_on("alex", by) for by in ("operator", ARI, ALEX)] == [way, person, person]
