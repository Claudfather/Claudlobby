"""#4075: the note that a bot is to be left alone: its file, when it is over, who may take it away, and its words.

Python reads the file in ``leave_alone.standing``, the scripts in ``bot_left_alone`` (lib-common.sh). ``_both`` and
``test_both_readers_give_the_same_end`` hold the two together.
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
from claudlobby.stop_record import write_line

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


def _sourced(script, *argv):
    done = subprocess.run(["bash", "-c", f'. "{LIB}"; {script}', "_", *map(str, argv)],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and not done.stderr
    return done.stdout


def _shell(*bots, now=None):
    """What the scripts read for each of these bots: until when, or None."""
    clock = "" if now is None else f'date() {{ if [ "$*" = +%s ]; then echo {now}; else command date "$@"; fi; }}; '
    ends = _sourced(clock + 'for bot; do bot_left_alone "$bot" || { [ "$?" = 1 ] && echo none; }; done', *bots)
    return [None if end == "none" else end for end in ends.splitlines()]


def _python(bot, now=None):
    note = leave_alone.standing(bot, now=now)
    return None if note is None else _iso(note.until)


def _both(bot, now=None):
    """The end of the note that stands, as both readers see it."""
    until = _python(bot, now)
    assert _shell(bot, now=now) == [until]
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


def _record(at=None, **changes):
    now = int(time.time()) if at is None else at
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


def _in_its_place(at):
    """What a file of the time ``at`` can hold, and for how many hours from then it counts."""
    line = _record(at)
    record, bare = json.loads(line), line.removesuffix("\n")
    own = [(line, 1), (line.replace("a look", r"\u0041 look"), 1), (_record(at + 30 * HOUR), 31)]
    return own + [(held, 72) for held in (
        _record(at + 100 * HOUR), _record(at + 8760 * HOUR), _record(0), _record(at, until=_iso(at + 9 * HOUR)),
        _record(at, set_at=_iso(at - 9 * HOUR)), _record(at, until="0" * 20), _record(at, until_epoch=at + 3600.0),
        json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n",
        json.dumps(record, sort_keys=True, indent=2) + "\n", json.dumps(dict(reversed(record.items()))) + "\n",
        bare, bare + " \n", bare + "\r\n", line + "\n", line + "more\n", line + _record(at + HOUR),
        "\ufeff" + line, line.encode("utf-16"), line + "\0",
        *(line.replace("a look", reason) for reason in (
            r"a \q look", "a\tlook", 'a "look', "a l\u00f6ok", r"a \u00E9 look", r"a \/ look", "a\0look",
            'a look", "reason": "b')),
        line.encode().replace(b"a look", b"a \xff look"), _record(at, reason="x" * 17000))]


def test_both_readers_give_the_same_end(tmp_path):
    at = int(time.time()) - 600
    bots, ends = [], []
    for number, (held, hours) in enumerate(_in_its_place(at)):
        bots.append(tmp_path / str(number))
        ends.append(_iso(at + hours * HOUR))
        (bots[-1] / "data").mkdir(parents=True)
        _file(bots[-1]).write_bytes(held if isinstance(held, bytes) else held.encode())
        os.utime(_file(bots[-1]), (at, at))
    assert [_python(bot) for bot in bots] == ends
    assert _shell(*bots) == ends


def test_both_readers_have_one_pattern():
    assert _sourced('printf %s "$_LEAVE_ALONE_LINE"') == f"^{leave_alone._LINE.pattern.decode()}$"


@pytest.mark.parametrize("by", ["operator", "human:alex", ARI, "bot:" + "aZ09:/._@-" * 12 + "abcd"])
def test_a_note_that_was_written_counts_until_its_own_end(tmp_path, by):
    bots, notes = [], []
    for number, reason in enumerate(["x" * 200, 'it says "done"', r"a \ and a \n", "caf\u00e9 \u4e2d\u6587",
                                     "~ / </b> {} []", "\N{GRINNING FACE}" * 200]):
        bots.append(tmp_path / str(number))
        bots[-1].mkdir()
        notes.append(leave_alone.leave(bots[-1], by=by, reason=reason, seconds=(72 if number % 2 else 1) * HOUR))
    assert [leave_alone.standing(bot) for bot in bots] == notes
    assert _shell(*bots) == [note.end for note in notes]


def test_any_character_of_a_reason_leaves_a_note_its_own_end(bot):
    now = int(time.time())
    reason = "".join(map(chr, [*range(0x300), *range(0x300, 0x110000, 0x800)]))
    write_line(bot, leave_alone.RECORD_NAME, leave_alone._record(
        Note(until=now + HOUR, by="operator", reason=reason, set_at=now)))
    assert leave_alone.standing(bot) == Note(until=now + HOUR)
    assert _both(bot) == _iso(now + HOUR)


def test_a_note_from_an_earlier_release_keeps_its_end_and_its_words(bot):
    _file(bot).write_text(
        r'{"by": "bot:acme/ari", "reason": "why \"busy\"? \\ caf\u00e9 \ud83d\ude42", '
        '"set_at": "2030-01-01T00:00:00Z", "set_epoch": 1893456000, '
        '"until": "2030-01-01T04:00:00Z", "until_epoch": 1893470400}\n')
    os.utime(_file(bot), (1893456000, 1893456000))
    assert leave_alone.standing(bot, now=1893456060) == Note(
        until=1893470400, by=ARI, reason='why "busy"? \\ caf\u00e9 \U0001f642', set_at=1893456000)
    assert _both(bot, now=1893456060) == _both(bot, now=1893470399) == "2030-01-01T04:00:00Z"
    assert _both(bot, now=1893470400) is None


def test_a_note_never_counts_longer_than_72_hours_from_the_time_of_its_file(bot):
    at = int(time.time()) - HOUR
    _file(bot).write_text(_record(at + 100 * HOUR))
    os.utime(_file(bot), (at, at))
    assert leave_alone.standing(bot) == Note(
        until=at + 72 * HOUR, by="operator", reason="a look", set_at=at + 100 * HOUR)
    assert _both(bot, now=at + 72 * HOUR - 1) == _iso(at + 72 * HOUR)
    assert _both(bot, now=at + 72 * HOUR) is None
    # The time of a file can lag a moment behind the clock.
    _file(bot).write_text(_record(at, until=_iso(at + 72 * HOUR), until_epoch=at + 72 * HOUR))
    os.utime(_file(bot), (at - 0.01, at - 0.01))
    assert _both(bot) == _iso(at + 72 * HOUR)


@pytest.mark.parametrize("made", [lambda file: file.write_text(_record()), os.mkfifo,
                                  lambda file: file.symlink_to("no")], ids=["file", "pipe", "link"])
def test_a_new_session_ends_a_note_from_the_next_second_on(bot, made):
    made(_file(bot))
    spawn = bot / "data/.spawn"
    spawn.write_text("boot\n")
    second = (int(time.time()) - 60) * 10**9
    os.utime(_file(bot), ns=(second + 2 * 10**8,) * 2, follow_symlinks=False)
    os.utime(spawn, ns=(second + 7 * 10**8,) * 2)
    assert _both(bot) is not None
    os.utime(spawn, ns=(second + 11 * 10**8,) * 2)
    assert _both(bot) is None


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
