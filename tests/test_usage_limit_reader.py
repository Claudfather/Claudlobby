"""usage-limit.py (#996): the reader keepalive asks about a pane a usage limit may hold.

The frames under tests/fixtures/pane-states/usage-limit-*.txt are live captures
from Claude Code (2.1.292, 2.1.291 for the armed one, and 2.1.299 with the
server flag tengu_vellum_anchor on for press-to-continue, #2348), run with the
bots' renderer, flags, 80x24 pane and New York zone against a stand-in API that
answered 429 with the unified rate-limit headers; only the cwd line is
replaced by a placeholder. The variants below them are those frames edited to
the shapes a live run cannot be made to draw on demand (a server flag that puts
credits first, another menu over a limit).
"""

from __future__ import annotations

import datetime
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "claudlobby/_runtime_scripts/usage-limit.py"
FIXTURES = REPO / "tests/fixtures/pane-states"

_spec = importlib.util.spec_from_file_location("usage_limit", SCRIPT)
ul = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ul)

NY = "America/New_York"


def _epoch(iso: str) -> int:
    return int(datetime.datetime.fromisoformat(iso).timestamp())


def _frame(name: str) -> str:
    return (FIXTURES / f"usage-limit-{name}.txt").read_text()


# --- the reset time, in each form Claude Code prints it ----------------------------


@pytest.mark.parametrize(
    "text,anchor,tz,want",
    [
        # Within 24 hours: the time alone, with the zone the process ran in.
        (
            "10:50pm (America/New_York)",
            "2026-10-07T01:46:16+00:00",
            None,
            "2026-10-07T02:50:00+00:00",
        ),
        (
            "10:36am (America/New_York)",
            "2026-10-07T14:34:20+00:00",
            None,
            "2026-10-07T14:36:00+00:00",
        ),
        # Minutes are drawn only when they are not :00.
        (
            "3am (America/New_York)",
            "2026-10-07T05:00:00+00:00",
            None,
            "2026-10-07T07:00:00+00:00",
        ),
        # No zone printed: the bot's TZ decides.
        ("3am", "2026-10-07T05:00:00+00:00", NY, "2026-10-07T07:00:00+00:00"),
        ("2:50am", "2026-10-07T05:00:00+00:00", "UTC", "2026-10-08T02:50:00+00:00"),
        # Midnight and noon.
        ("12am (UTC)", "2026-10-07T20:00:00+00:00", None, "2026-10-08T00:00:00+00:00"),
        ("12pm (UTC)", "2026-10-07T09:00:00+00:00", None, "2026-10-07T12:00:00+00:00"),
        # The anchor is the hit that printed the line, and the print drops the
        # seconds: a reset in the minute before the anchor is that minute.
        (
            "10:36am (America/New_York)",
            "2026-10-07T14:36:59+00:00",
            None,
            "2026-10-07T14:36:00+00:00",
        ),
        # Beyond 24 hours: the date too.
        (
            "Oct 8, 2:50am (America/New_York)",
            "2026-10-07T01:00:00+00:00",
            None,
            "2026-10-08T06:50:00+00:00",
        ),
        (
            "Oct 9, 4pm (America/New_York)",
            "2026-10-07T01:00:00+00:00",
            None,
            "2026-10-09T20:00:00+00:00",
        ),
        # The year only when it is not this one, and a date past New Year without it.
        (
            "Jan 2, 2027, 3am (UTC)",
            "2026-12-30T00:00:00+00:00",
            None,
            "2027-01-02T03:00:00+00:00",
        ),
        (
            "Jan 2, 3am (UTC)",
            "2026-12-30T00:00:00+00:00",
            None,
            "2027-01-02T03:00:00+00:00",
        ),
        # A zone with three parts, and one with a sign.
        (
            "9am (America/Argentina/Buenos_Aires)",
            "2026-10-07T10:00:00+00:00",
            None,
            "2026-10-07T12:00:00+00:00",
        ),
        (
            "9am (Etc/GMT+5)",
            "2026-10-07T10:00:00+00:00",
            None,
            "2026-10-07T14:00:00+00:00",
        ),
    ],
)
def test_the_reset_time_parses_in_each_form_it_takes(text, anchor, tz, want):
    assert ul.reset_epoch(text, _epoch(anchor), tz) == _epoch(want)


@pytest.mark.parametrize(
    "text,anchor,want",
    [
        # A hit at 10:00 EDT and a reset 23 h 55 m ahead. Claude Code prints no
        # date up to and including 24 hours, so the 9:55am already behind the hit
        # is not it: read from there, an armed bot was prompted at once (#2222).
        (
            "9:55am (America/New_York)",
            "2026-10-07T14:00:00+00:00",
            "2026-10-08T13:55:00+00:00",
        ),
        # 23 h 59 m ahead, the last minute that reads tomorrow.
        (
            "9:59am (America/New_York)",
            "2026-10-07T14:00:00+00:00",
            "2026-10-08T13:59:00+00:00",
        ),
        # The minute the line was printed in is that minute, not tomorrow's.
        (
            "10am (America/New_York)",
            "2026-10-07T14:00:59+00:00",
            "2026-10-07T14:00:00+00:00",
        ),
    ],
)
def test_a_reset_with_no_date_is_within_24_hours_after_its_hit(text, anchor, want):
    assert ul.reset_epoch(text, _epoch(anchor)) == _epoch(want)


@pytest.mark.parametrize(
    "text,anchor",
    [
        # New York, 2026-11-01: 1:00 to 2:00am happens twice, EDT then EST, and
        # 1:20am is 05:20Z or 06:20Z. A hit at 1:30am EDT has the first pass
        # behind it: that used to move on to the next day, a day late.
        ("1:20am (America/New_York)", "2026-11-01T05:30:02+00:00"),
        # A hit at 12:30am EDT has both passes ahead: the first read an hour early.
        ("1:20am (America/New_York)", "2026-11-01T04:30:02+00:00"),
        # A date printed beyond 24 hours lands in the same hour.
        ("Nov 1, 1:20am (America/New_York)", "2026-10-30T12:00:00+00:00"),
    ],
)
def test_a_reset_in_the_hour_dst_repeats_reads_its_later_pass(text, anchor):
    """The later pass, whichever the reset is: read an hour late, a resume waits
    an hour; read an hour early, it is typed while the limit still holds."""
    assert ul.reset_epoch(text, _epoch(anchor)) == _epoch("2026-11-01T06:20:00+00:00")


@pytest.mark.parametrize(
    "text",
    [
        "soon",
        "",
        "Oct 8",
        "13pm",
        "0am",
        "25:00",
        "10:61am",
        "Feb 30, 3am (UTC)",
        "10:50pm (Not/A_Zone) extra",
        "in 3 hours",
    ],
)
def test_a_reset_it_cannot_read_is_none(text):
    # None is fail-closed: keepalive reads LIMIT with no reset, and sends no key.
    assert ul.reset_epoch(text, _epoch("2026-10-07T00:00:00+00:00"), NY) is None


def test_the_printed_minute_plus_sixty_seconds_is_never_before_the_true_reset():
    """The print drops the seconds, so keepalive waits for the printed minute plus
    60 s: never early, whatever the second the limit really resets at."""
    for second in range(60):
        true_reset = _epoch(f"2026-10-07T14:36:{second:02d}+00:00")
        printed = datetime.datetime.fromtimestamp(true_reset, datetime.timezone.utc)
        text = printed.strftime("%-I:%M%p").lower() + " (UTC)"
        got = ul.reset_epoch(text, true_reset - 120)
        assert got is not None and got <= true_reset <= got + 60, (second, text, got)


# --- the pane -----------------------------------------------------------------------


def _read(text: str, anchor: str = "2026-10-07T14:34:20+00:00", tz: str = NY):
    return ul.read_pane(text, _epoch(anchor), tz)


def test_the_bots_frame_reads_limit_with_its_reset():
    """No menu and no countdown: what --remote-control leaves (measured, 2.1.292)."""
    state, reset, pointer, native, name, text = _read(_frame("held"))
    assert (state, pointer, native, name, text) == (
        "limit",
        "-",
        "-",
        "session limit",
        "10:36am (America/New_York)",
    )
    assert int(reset) == _epoch("2026-10-07T14:36:00+00:00")


def test_claude_codes_own_armed_continue_is_seen():
    state, _r, _p, native, _n, text = _read(
        _frame("native-armed"), "2026-10-07T04:31:00+00:00"
    )
    assert (state, native, text) == ("limit", "armed", "12:34am (America/New_York)")


def test_the_usage_limit_menu_reads_menu_with_the_pointer_on_the_wait_option():
    state, _r, pointer, _nat, _n, text = _read(
        _frame("menu"), "2026-10-07T14:43:00+00:00"
    )
    assert (state, pointer, text) == ("menu", "wait", "10:45am (America/New_York)")


def test_the_box_back_after_the_menu_reads_limit():
    state, *_ = _read(_frame("menu-closed"), "2026-10-07T14:43:00+00:00")
    assert state == "limit"


def test_a_resumed_bot_reads_none():
    """The resume prompt echoed under the limit line: the bot has moved on."""
    assert _read(_frame("resumed"))[0] == "none"


def test_a_pane_with_no_limit_reads_none():
    assert _read((FIXTURES / "idle-prompt.txt").read_text())[0] == "none"


def _menu_with(options: list[str]) -> str:
    """The live menu frame with its option lines replaced."""
    lines = _frame("menu").split("\n")
    start = next(i for i, l in enumerate(lines) if "1. Stop and wait" in l)
    end = next(i for i, l in enumerate(lines) if "Enter to confirm" in l) - 1
    return "\n".join(lines[:start] + options + lines[end:])


def test_credits_first_with_the_pointer_on_credits_is_not_the_wait_option():
    """A server flag puts the credits options first, where the pointer starts:
    keepalive must see that its pointer is NOT on the wait option."""
    frame = _menu_with(
        [
            "   ❯ 1. Switch to usage credits",
            "     2. Stop and wait for limit to reset",
            "     3. Wait here, then continue automatically at 10:45am",
        ]
    )
    state, _r, pointer, *_ = _read(frame, "2026-10-07T14:43:00+00:00")
    assert (state, pointer) == ("menu", "other")


def test_the_wait_option_is_found_by_its_label_wherever_it_sits():
    frame = _menu_with(
        [
            "     1. Add funds to continue with usage credits",
            "   ❯ 2. Stop and wait for limit to reset",
            "     3. Upgrade your plan",
        ]
    )
    state, _r, pointer, *_ = _read(frame, "2026-10-07T14:43:00+00:00")
    assert (state, pointer) == ("menu", "wait")


@pytest.mark.parametrize(
    "pointed, want",
    [
        ("Wait for limit to reset", "wait"),
        ("Adjust monthly spend limit", "other"),
        ("Switch to usage credits", "other"),
    ],
)
def test_the_spend_limit_menus_wait_option_counts_and_no_other_row_of_it(pointed, want):
    """#2339. The menu at a monthly spend limit calls its wait option "Wait for limit to reset",
    beside rows that raise the limit or buy credits. Rebuilt from the usage-limit menu with that
    label, not a capture."""
    rows = ("Adjust monthly spend limit", "Wait for limit to reset", "Switch to usage credits")
    frame = _menu_with([f"   {'❯' if row == pointed else ' '} {i}. {row}" for i, row in enumerate(rows, 1)])
    state, _r, pointer, *_ = _read(frame, "2026-10-07T14:43:00+00:00")
    assert (state, pointer) == ("menu", want)


@pytest.mark.parametrize(
    "row", ["Wait for limit to reset, then use credits", "Wait for limit", "wait for limit to reset"]
)
def test_a_row_that_only_looks_like_the_wait_option_is_not_it(row):
    frame = _menu_with([f"   ❯ 1. {row}", "     2. Switch to usage credits"])
    assert _read(frame, "2026-10-07T14:43:00+00:00")[0] == "modal"


def test_a_menu_without_the_exact_wait_label_is_another_dialog():
    """The usage-billed account's label is "Stop": not the exact label, so not ours."""
    frame = _menu_with(
        [
            "   ❯ 1. Stop",
            "     2. Switch to usage credits",
        ]
    )
    assert _read(frame, "2026-10-07T14:43:00+00:00")[0] == "modal"


def test_another_menu_over_a_limit_is_another_dialog():
    frame = _frame("menu").replace("What do you want to do?", "Do you want to proceed?")
    assert _read(frame, "2026-10-07T14:43:00+00:00")[0] == "modal"


def test_a_frame_with_neither_the_box_nor_the_menu_is_another_dialog():
    """A safeguards pause, a permission prompt, any dialog Claude Code draws in
    place of the box: no box under the limit line and no usage-limit menu, so
    the reader claims nothing it could send a key to."""
    lines = _frame("held").split("\n")
    cut = next(i for i, l in enumerate(lines) if set(l.strip()) == {"─"})
    frame = "\n".join(lines[:cut] + ["▔" * 80, "   This conversation is paused.", "",
                                     "   Esc to dismiss"])
    assert _read(frame)[0] == "modal"


def test_a_newer_prompt_under_the_limit_line_reads_none():
    """A bot explaining a limit (this issue's own bots will) answers a newer
    prompt, drawn under the limit line: the bot has moved on."""
    answered = _frame("held").replace(
        "✻ Baked for 0s · done 10:34 AM",
        "✻ Baked for 0s · done 10:34 AM\n\n❯ what did the pane show?\n\n● That line is what the pane showed tonight.\n  It printed the reset without seconds.\n\n✻ Baked for 2s · done 10:40 AM",
    )
    assert _read(answered)[0] == "none"


def test_a_line_claude_code_adds_under_the_limit_line_is_not_moving_on():
    """#2348: Claude Code draws more under the limit line than #996 measured,
    and changes it from release to release and from the server. With a server
    flag on, 2.1.299 adds "Press ⏎ to continue after reset" (and "progress
    saved" to the limit line). The reader took any line it did not know for the
    bot having moved on, so a stop with its hook record in place read IDLE.
    Only a newer prompt is moving on."""
    state, reset, pointer, native, name, text = _read(
        _frame("press-to-continue"), "2026-10-14T14:19:30+00:00"
    )
    assert (state, pointer, native, name, text) == (
        "limit",
        "-",
        "-",
        "session limit",
        "10:21am (America/New_York)",
    )
    assert int(reset) == _epoch("2026-10-14T14:21:00+00:00")


def test_a_reworded_continue_notice_is_still_the_limit():
    """The server words Claude Code's own continue notices (#996): a notice the
    reader has no pattern for is still not a newer prompt."""
    frame = _frame("native-armed").replace(
        "● Usage limit reached · continuing automatically at 12:34am · esc to\n  cancel",
        "● Paused for your usage limit · picks up again at 12:34am",
    )
    state, _r, _p, native, _n, text = _read(frame, "2026-10-07T04:31:00+00:00")
    assert (state, native, text) == ("limit", "armed", "12:34am (America/New_York)")


def test_an_answer_with_no_newer_prompt_is_left_to_the_hook_record():
    """An answer under the limit line with no newer prompt over it is Claude
    Code's own continue at work, or a notice drawn like an answer: the reader
    does not call it moving on, since the two look alike. keepalive asks the
    reader only while the hook's record is newer than the last tool call, and
    the end of that turn removes the record (usage-limit-hook.sh, on Stop)."""
    answered = _frame("held").replace(
        "✻ Baked for 0s · done 10:34 AM",
        "● That line is what the pane showed tonight.\n  It printed the reset without seconds.\n\n✻ Baked for 0s · done 10:34 AM",
    )
    assert _read(answered)[0] == "limit"


def test_claude_codes_resumed_notice_reads_none():
    frame = _frame("held").replace(
        "✻ Baked for 0s · done 10:34 AM",
        "● Usage limit available again · continuing now\n\n✻ Baked for 0s · done 10:34 AM",
    )
    assert _read(frame)[0] == "none"


def test_a_wrapped_limit_line_still_parses():
    long_zone = _frame("held").replace(
        "  ⎿  You've hit your session limit · resets 10:36am (America/New_York)",
        "  ⎿  You've hit your session limit · resets 10:36am\n     (America/New_York)",
    )
    state, reset, *_ = _read(long_zone)
    assert state == "limit" and int(reset) == _epoch("2026-10-07T14:36:00+00:00")


def test_the_command_line_prints_one_tab_separated_line():
    out = subprocess.run(
        [
            sys.executable,
            "-S",
            "-E",
            str(SCRIPT),
            "read",
            "--anchor",
            str(_epoch("2026-10-07T14:34:20+00:00")),
            "--tz",
            NY,
        ],
        input=_frame("held"),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.rstrip("\n").split("\t") == [
        "limit",
        str(_epoch("2026-10-07T14:36:00+00:00")),
        "-",
        "-",
        "session limit",
        "10:36am (America/New_York)",
    ]
    epoch = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "epoch",
            "3am (UTC)",
            "--anchor",
            str(_epoch("2026-10-07T00:00:00+00:00")),
        ],
        capture_output=True,
        text=True,
    )
    assert (epoch.returncode, epoch.stdout.strip()) == (
        0,
        str(_epoch("2026-10-07T03:00:00+00:00")),
    )
    bad = subprocess.run(
        [sys.executable, str(SCRIPT), "epoch", "soon"], capture_output=True, text=True
    )
    assert (bad.returncode, bad.stdout) == (1, "")
