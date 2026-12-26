"""#1089: a notice that comes again says how often it came and how long the problem has lasted.

A repeat used to read like the first one, so its reader could not tell a new problem from one that had
lasted for hours. Only the text of a repeat changes: the first notice reads as before, and when a notice
goes out stays as it was. What nobody knows is not said: a record that is missing, unreadable or dated in
the future leaves the old text.
"""

import os
import time
from pathlib import Path

import pytest

from tests.test_debounce_notify import _marker, _run

MIN = 60
HOUR = 60 * MIN
DAY = 24 * HOUR
DOWN = "bot1 is down"


def _notify(tmp_path, to="mgr-A", start="", send="_notify", text=DOWN):
    """One sweep that sees the problem; every line sent so far. The window for a repeat is 6 h."""
    return _run(tmp_path, f"""
        set -euo pipefail
        _fails() {{ return 1; }}
        _nobody() {{ _NOTICE_LOST=1; }}
        debounce_notify "$state" bot1 session_alerted {send} "{text}" "{to}" 21600 "{start}"
        """)


def _since(tmp_path):
    return Path(f"{_marker(tmp_path)}.since")


def _later(tmp_path, seconds):
    """The same episode, that many seconds on: each time on record moves back."""
    if _marker(tmp_path).exists():
        then = _marker(tmp_path).stat().st_mtime - seconds
        os.utime(_marker(tmp_path), (then, then))
    start, notices = _since(tmp_path).read_text().split("|")
    _since(tmp_path).write_text(f"{int(start) - seconds}|{notices}")


def test_a_repeat_says_how_often_and_how_long(tmp_path):
    assert _notify(tmp_path) == [DOWN]
    _later(tmp_path, 6 * HOUR + 5 * MIN)
    assert _notify(tmp_path)[1:] == ["bot1 is down. Still true after 6 h 5 min, 2nd notice."]
    _later(tmp_path, 6 * HOUR + 5 * MIN)
    assert _notify(tmp_path)[2:] == ["bot1 is down. Still true after 12 h 10 min, 3rd notice."]


def test_a_text_that_ends_in_a_full_stop_gets_no_second_one(tmp_path):
    _notify(tmp_path, text="Look at it.")
    _later(tmp_path, 7 * HOUR)
    assert _notify(tmp_path, text="Look at it.")[1:] == ["Look at it. Still true after 7 h, 2nd notice."]


def test_how_a_time_reads(tmp_path):
    ages = {-10 * MIN: "", 40: "", 61: "1 min", 20 * MIN: "20 min", HOUR: "1 h", HOUR + MIN: "1 h 1 min",
            DAY: "1 d", DAY + 59 * MIN: "1 d", 2 * DAY + 3 * HOUR: "2 d 3 h"}
    read = _run(tmp_path, "".join(
        f'_EPISODE_COUNT=1 _EPISODE_SINCE=$(( $(date +%s) - {age} )); _notify "$(episode_words)"\n' for age in ages))
    assert read == [text and f"still true after {text}, 2nd notice" for text in ages.values()]


def test_how_a_count_reads(tmp_path):
    counts = {0: "", 1: "2nd", 2: "3rd", 3: "4th", 10: "11th", 11: "12th", 12: "13th", 20: "21st", 21: "22nd",
              110: "111th", 111: "112th", 122: "123rd"}
    read = _run(tmp_path, "_EPISODE_SINCE=$(( $(date +%s) - 3600 ))\n" + "".join(
        f'_EPISODE_COUNT={count}; _notify "$(episode_words)"\n' for count in counts))
    assert read == [nth and f"still true after 1 h, {nth} notice" for nth in counts.values()]


def test_only_a_notice_that_went_out_counts_and_the_time_runs_from_the_first_sight(tmp_path):
    assert _notify(tmp_path, send="_fails") == []
    _later(tmp_path, 20 * MIN)
    assert _notify(tmp_path) == [DOWN]
    _later(tmp_path, 7 * HOUR)
    assert _notify(tmp_path, send="_fails") == [DOWN]
    _later(tmp_path, 5 * MIN)
    assert _notify(tmp_path)[1:] == ["bot1 is down. Still true after 7 h 25 min, 2nd notice."]


def test_a_notice_nobody_was_there_to_get_does_not_count(tmp_path):
    """It is marked all the same, and the reader who appears is told at once, as before."""
    assert _notify(tmp_path, to="", send="_nobody") == []
    _later(tmp_path, HOUR)
    assert _notify(tmp_path) == [DOWN]
    _later(tmp_path, 7 * HOUR)
    assert _notify(tmp_path)[1:] == ["bot1 is down. Still true after 8 h, 2nd notice."]


@pytest.mark.parametrize("reached", [False, True])
def test_a_fleet_alert_counts_when_a_reader_got_it(tmp_path, reached):
    """The shared alert primitive always reports success. Here no chat is set and only the manager's pane
    can take it."""
    _run(tmp_path, f"""
        set -euo pipefail
        emit_fleet_event() {{ :; }}; _disclose_alert_recipient() {{ :; }}; check_tmux_session() {{ :; }}
        first_bot_with_conf() {{ echo mgr; }}; bot_conf_get() {{ echo mgr; }}; resolve_peer_socket() {{ echo mgr; }}
        resolve_alert_target() {{ _alert_chat_id="" _alert_state_dir="" _alert_token=""; }}
        bot_tmux_send() {{ {'true' if reached else 'false'}; }}
        _page() {{ emit_failure_alert "$state" some_type "$1"; }}
        debounce_notify "$state" bot1 session_alerted _page "{DOWN}" "" 21600 ""
        """)
    assert _marker(tmp_path).exists()
    assert _since(tmp_path).read_text().split("|")[1] == f"{int(reached)}\n"


def test_a_new_manager_session_gets_the_count(tmp_path):
    _notify(tmp_path)
    _later(tmp_path, 10 * MIN)
    assert _notify(tmp_path) == [DOWN]
    assert _notify(tmp_path, to="mgr-B")[1:] == ["bot1 is down. Still true after 10 min, 2nd notice."]


def test_an_episode_from_before_the_update_keeps_the_old_text_until_it_ends(tmp_path):
    _run(tmp_path, f'debounce_notify "$state" bot1 session_alerted _notify "{DOWN}" mgr-A 21600')
    for _ in range(2):
        os.utime(_marker(tmp_path), (0, 0))
        assert set(_notify(tmp_path, start=str(int(time.time()) - DAY))) == {DOWN}
        assert not _since(tmp_path).exists()
    _run(tmp_path, 'debounce_clear "$state" bot1 session_alerted')
    _notify(tmp_path)
    _later(tmp_path, 7 * HOUR)
    assert _notify(tmp_path)[-1] == "bot1 is down. Still true after 7 h, 2nd notice."


@pytest.mark.parametrize("record", ["", "x|1", "12|", "|1", "12345678901|1", "1|1234567890", "5|1|2", "-5|1"])
def test_a_record_nobody_can_read_leaves_the_old_text_and_stays(tmp_path, record):
    _notify(tmp_path)
    _since(tmp_path).write_text(record)
    os.utime(_marker(tmp_path), (0, 0))
    assert _notify(tmp_path) == [DOWN, DOWN]
    assert _since(tmp_path).read_text() == record


def test_a_start_in_the_future_leaves_the_old_text(tmp_path):
    _notify(tmp_path)
    _since(tmp_path).write_text(f"{int(time.time()) + HOUR}|1\n")
    os.utime(_marker(tmp_path), (0, 0))
    assert _notify(tmp_path) == [DOWN, DOWN]


@pytest.mark.parametrize("send", ["_notify", "_fails"])
def test_the_end_of_a_problem_ends_its_count(tmp_path, send):
    """Also where no notice ever went out, so that only the start is on record."""
    _notify(tmp_path, send=send)
    _later(tmp_path, 7 * HOUR)
    _run(tmp_path, 'debounce_clear "$state" bot1 session_alerted')
    assert not _marker(tmp_path).exists() and not _since(tmp_path).exists()
    assert _notify(tmp_path)[-1] == DOWN
    _later(tmp_path, 8 * HOUR)
    assert _notify(tmp_path)[-1] == "bot1 is down. Still true after 8 h, 2nd notice."


def test_the_time_runs_from_the_start_the_caller_knows(tmp_path):
    """An earlier one than on record is taken, and one nobody can read is none."""
    began = int(time.time()) - 2 * HOUR
    assert _notify(tmp_path, start="1x") == [DOWN]
    assert _notify(tmp_path, start=str(began)) == [DOWN]
    os.utime(_marker(tmp_path), (0, 0))
    assert _notify(tmp_path, start=str(began))[1:] == ["bot1 is down. Still true after 2 h, 2nd notice."]


def test_a_later_start_is_another_problem(tmp_path):
    """The first one ended between two sweeps, so its notices do not count for this one."""
    now = int(time.time())
    _notify(tmp_path, start=str(now - DAY))
    assert _notify(tmp_path, start=str(now - 2 * HOUR)) == [DOWN]
    os.utime(_marker(tmp_path), (0, 0))
    assert _notify(tmp_path, start=str(now - 2 * HOUR)) == [DOWN, DOWN]
    os.utime(_marker(tmp_path), (0, 0))
    assert _notify(tmp_path, start=str(now - 2 * HOUR))[2:] == ["bot1 is down. Still true after 2 h, 2nd notice."]


def test_a_count_whose_marker_is_gone_is_not_carried_on(tmp_path):
    """An older pulse ended that episode: it knows nothing of the record beside the marker."""
    _notify(tmp_path)
    _later(tmp_path, 7 * HOUR)
    _marker(tmp_path).unlink()
    assert _notify(tmp_path) == [DOWN, DOWN]
    _later(tmp_path, 8 * HOUR)
    assert _notify(tmp_path)[2:] == ["bot1 is down. Still true after 8 h, 2nd notice."]


def test_a_caller_that_does_not_ask_keeps_its_text(tmp_path):
    asked = 'debounce_notify "$state" bot1 session_alerted _notify "down" mgr-A 21600'
    _run(tmp_path, asked)
    os.utime(_marker(tmp_path), (0, 0))
    assert _run(tmp_path, asked) == ["down", "down"]
    assert not _since(tmp_path).exists()


@pytest.mark.parametrize("start", ["", ' ""'])
def test_when_a_notice_goes_out_stays_as_it_was(tmp_path, start):
    """The first, one for a new session, none for the next one inside the window, one after 6 h."""
    ask = f'debounce_notify "$state" bot1 session_alerted _notify "$to" "$to" 21600{start}'
    _run(tmp_path, f"for to in A A B B C; do {ask}; done")
    os.utime(_marker(tmp_path), (0, 0))
    sent = _run(tmp_path, f"for to in B B; do {ask}; done")
    assert [line[0] for line in sent] == ["A", "B", "B"]
