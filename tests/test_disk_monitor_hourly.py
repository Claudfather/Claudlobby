"""disk-monitor.sh as a job of every hour (#2484): one alert for one episode, also where it can't keep a note of
that, and the folders measured once a day. The disk is made up: a stand-in for `df` says how full it is."""

import os
import re
import time

import pytest

from tests.conftest import _write_exec
from tests.test_maintenance_jobs import _full_disk, _native_fixture, _one_script_error, _run, _signal_root

FOLDERS = "state/disk-monitor-folders.txt"
DAY = 86400


def _clock(hour):
    """A time zone in which it is half past this hour now."""
    west = int(time.time()) % DAY - hour * 3600 - 1800
    return f"AAA{'-' if west < 0 else '+'}{abs(west) // 3600}:{abs(west) // 60 % 60:02}:{abs(west) % 60:02}"


@pytest.fixture
def look(tmp_path, scratch_plane_env):
    """Run the script on a disk that is `full` percent full, at this hour: the alerts it sent, and the run."""
    sent = tmp_path / "tg-capture"

    def run(root, full, *args, hour=12, env=None, ends=0, serve=False):
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        _write_exec(bindir / "df", f"#!/bin/bash\nprintf 'Use%%\\n {full}%%\\n'\n")
        _write_exec(_native_fixture(tmp_path) / "tg-post.sh",
                    '#!/bin/bash\nulimit -S -f unlimited\nprintf "%s\\n" "$1" >> "$TG_CAPTURE"\n'
                    'exit "${TGPOST_RC:-0}"\n')
        sent.unlink(missing_ok=True)
        done = _run("disk-monitor.sh", list(args), root, tmp_path,
                    {"PATH": f"{bindir}:{os.environ['PATH']}", "TZ": _clock(hour), **(env or {})},
                    scratch_plane_env=scratch_plane_env, serve=serve)
        assert done.returncode == ends, done.stdout + done.stderr
        return sent.read_text().splitlines() if sent.exists() else [], done
    return run


def _note(root):
    """The script's note that the alert of this episode went out."""
    [note] = (root / "state").glob("disk-monitor-*.high")
    return note


def _a_day_passes(root):
    """The look of the same hour a day later, a little early."""
    note = _note(root)
    then = note.stat().st_mtime - DAY + 900
    os.utime(note, (then, then))
    since = note.with_name(note.name + ".since")
    start, bar, count = since.read_text().partition("|")
    since.write_text(f"{int(start) - DAY}|{count}" if bar else "")


def _log(root):
    return root / "state" / "logs" / "disk-monitor.log"


def test_a_disk_that_stays_above_the_limit_alerts_once_and_again_after_a_day(tmp_path, look):
    root = _signal_root(tmp_path)
    [first], _ = look(root, 93)
    assert re.fullmatch(r"FLEET ALERT \[disk_high\]: disk usage at 93% on / of \S+ \(threshold 90%\)", first)
    assert look(root, 97)[0] == []
    _a_day_passes(root)
    [again], _ = look(root, 95)
    assert "disk usage at 95% on / of " in again
    assert again.endswith(" (threshold 90%). Still true after 1 d, 2nd notice.")
    assert look(root, 95)[0] == []
    assert len(re.findall(r"^\S+ WARN — disk usage at ", _log(root).read_text(), re.M)) == 4


@pytest.mark.parametrize("args, limit", [((), 90), (("--threshold", "70"), 70)], ids=["as-shipped", "own-limit"])
def test_an_episode_ends_five_below_the_limit(tmp_path, look, args, limit):
    root = _signal_root(tmp_path)
    seen = [look(root, full, *args)[0]
            for full in (limit, limit + 1, limit, limit - 4, limit + 1, limit - 5, limit + 1)]
    assert [len(sent) for sent in seen] == [0, 1, 0, 0, 0, 0, 1], seen
    assert seen[-1][0].endswith(f" (threshold {limit}%)")          # another episode, so a first notice


def test_an_alert_that_no_channel_took_is_sent_again_at_the_next_look(tmp_path, look):
    root = _signal_root(tmp_path)
    for _ in range(2):
        assert len(look(root, 93, env={"TGPOST_RC": "3"})[0]) == 1
    assert len(look(root, 93)[0]) == 1
    assert look(root, 93)[0] == []


def test_where_the_note_cannot_be_made_each_look_alerts_and_the_run_goes_on(tmp_path, look):
    root = _signal_root(tmp_path)
    look(root, 93)
    for name in (_note(root), _note(root).with_name(_note(root).name + ".since")):
        name.unlink()
        name.mkdir()                                    # a folder has its name
    (root / FOLDERS).unlink()
    _log(root).unlink()
    for _ in range(2):
        [sent], _ = look(root, 93)
        assert sent.endswith(" (threshold 90%)")
    log = _log(root).read_text()
    assert log.count(" WARN — disk usage at 93% on / of ") == 2 and log.count(" BOT DATA SIZES:") == 1, log


def test_on_a_full_disk_the_alert_goes_out_once_a_day(tmp_path, look):
    """The note can be made there and stays empty. How long it lasts is not on record then, so no notice says it."""
    root = _signal_root(tmp_path)
    env = _full_disk(tmp_path)
    assert len(look(root, 100, env=env, ends=1)[0]) == 1
    assert _note(root).read_text() == ""
    assert look(root, 100, env=env, ends=1)[0] == []
    _a_day_passes(root)
    [again], _ = look(root, 100, env=env, ends=1)
    assert again.endswith(" (threshold 90%)")


def _measured(root, hours):
    """The folders were last measured so many hours ago."""
    (root / "state").mkdir(exist_ok=True)
    (root / FOLDERS).write_text(f"{int(time.time() - hours * 3600)} 2000-01-02 05:01\n")


@pytest.mark.parametrize("hour, hours, due", [
    (5, 0.4, False), (5, 0.6, True), (12, 7.4, False), (12, 7.6, True), (4, 23.4, False), (4, 23.6, True),
    (0, 19.4, False), (3, -1, True),
], ids=["today-0506", "today-0454", "noon-0506", "noon-0454", "before-five-0506", "before-five-0454", "midnight-0506",
        "a-time-ahead"])
def test_the_folders_are_measured_where_the_last_time_was_before_the_last_five(tmp_path, look, hour, hours, due):
    root = _signal_root(tmp_path)
    _measured(root, hours)
    _, done = look(root, 50, hour=hour)
    log = _log(root).read_text()
    assert log.count(" OK — disk usage at 50% on /") == 1 and log.count(" BOT DATA SIZES:") == due, log
    kept = (root / FOLDERS).read_text().split()
    if due:
        assert done.stdout == ""
        assert abs(int(kept[0]) - time.time()) < 300 and kept[1] != "2000-01-02" and kept[2] == f"{hour:02}:30"
    else:
        assert done.stdout == ("disk-monitor: the folders were last measured on 2000-01-02 at 05:01; "
                               f"their sizes are in {_log(root)}\n")
        assert kept[1:] == ["2000-01-02", "05:01"]


def test_a_daily_look_before_five_measures_the_folders_each_day(tmp_path, look):
    """A `schedule` of one's own at 03:30. A second run in the same night, by hand, measures nothing."""
    root = _signal_root(tmp_path)
    for day in (1, 2, 3):
        for hour in (3, 4):
            look(root, 50, hour=hour)
            assert _log(root).read_text().count(" BOT DATA SIZES:") == day
        at, rest = (root / FOLDERS).read_text().split(" ", 1)
        (root / FOLDERS).write_text(f"{int(at) - DAY} {rest}")


@pytest.mark.parametrize("text", [None, "", "words\n", "2000-01-02 05:01\n"],
                         ids=["none", "empty", "words", "no-seconds"])
def test_with_no_time_on_record_the_folders_are_measured_at_any_hour(tmp_path, look, text):
    root = _signal_root(tmp_path)
    (root / "state").mkdir(exist_ok=True)
    if text is not None:
        (root / FOLDERS).write_text(text)
    look(root, 50, hour=3)
    assert " BOT DATA SIZES:" in _log(root).read_text()
    assert re.fullmatch(r"\d+ \d{4}-\d\d-\d\d 03:3\d\n", (root / FOLDERS).read_text())


def test_a_run_for_one_fleet_measures_its_folders_each_time_and_leaves_the_record(tmp_path, look):
    root = _signal_root(tmp_path, bots_at="local/eng/runtime/bots")
    for _ in range(2):
        assert look(root, 50, env={"CLAUDLOBBY_FLEET": "eng"})[1].stdout == ""
    assert _log(root).read_text().count(" BOT DATA SIZES:") == 2
    assert not (root / FOLDERS).exists()


def test_where_the_day_cannot_be_kept_the_folders_are_not_measured(tmp_path, look):
    """Every look would measure them. The job fails and says what it could not write."""
    root = _signal_root(tmp_path)
    (root / FOLDERS).mkdir(parents=True)                # a folder has its name
    [sent], _ = look(root, 93, ends=1, serve=True)
    assert "disk usage at 93%" in sent
    assert " BOT DATA SIZES:" not in _log(root).read_text()
    _one_script_error(root, "disk-monitor.sh", f"could not write {root / FOLDERS}")


def test_a_log_that_takes_no_more_leaves_the_record_of_the_error_whole(tmp_path, look):
    """bash 3.2 (macOS) puts what it could not write in front of the next text. The line is longer than a file may be
    here. A short file can still be written: that bash needs one to record the error."""
    root = _signal_root(tmp_path)
    limit = tmp_path / "limit"                          # bash reads it before the script
    limit.write_text("trap '' XFSZ\nulimit -S -f 2\n")  # 2 KiB a file
    look(root, 50, "--mount", "/" + "x" * 2100, env={"BASH_ENV": str(limit)}, ends=1, serve=True)
    assert 0 < _log(root).stat().st_size < 2100         # it could be opened, and took a part of the line
    _one_script_error(root, "disk-monitor.sh", f"could not write {_log(root)}")
