"""`fleet status`, `bot status` and the brief say that a menu or a question waits on a bot's screen (#1598).

keepalive reads every screen about once a minute. It leaves two times in data/.menu: when it looked, and since when its
looks have seen one. The commands read that file and look at no screen themselves. The keepalive cases drive the REAL
tick on the tests' own frames, with recording off.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from datetime import timedelta
from pathlib import Path

import pytest

from claudlobby.first_use import FirstUse
from claudlobby.screen_menu import Look, last_look
from claudlobby.status import BotStatus, _health_indicator, format_bot_detail, format_table, screen_facts
from tests.test_activity_stuck_no_turn import _rig, _show
from tests.test_brief_bots import MIN, NOW, _bot, _team, _turn, _z
from tests.test_status import mock_fleet, mock_paths, no_color  # noqa: F401
from tests.test_status_restart_and_turn import _iso, team  # noqa: F401

REPO = Path(__file__).resolve().parent.parent
LINE = re.compile(r"([0-9]+) ([0-9]+|-)\n")


# --- what keepalive leaves -------------------------------------------------------------


def _left(r):
    """The two times of data/.menu, which holds nothing else."""
    at, since = LINE.fullmatch(r.data(".menu").read_text()).groups()
    assert 0 <= time.time() - int(at) < 60
    return int(at), None if since == "-" else int(since)


def _before(r, ago, since=None):
    """The file as a tick *ago* seconds back left it; returns its second time."""
    at = int(time.time()) - ago
    r.data(".menu").write_text(f"{at} {'-' if since is None else at - since}\n")
    return None if since is None else at - since


def test_a_menu_counts_from_the_second_look_that_sees_it(tmp_path):
    r = _rig(tmp_path)
    _show(r, "menu-option.txt")
    r.tick()
    at, since = _left(r)
    assert since == at and last_look(r.bot) == Look(_iso(at), None, True)
    first = _before(r, 60, since=0)
    r.tick()
    at, since = _left(r)
    assert since == first and last_look(r.bot) == Look(_iso(at), _iso(first), True)
    assert r.keys() == []


@pytest.mark.parametrize("ago, goes_on", [(240, True), (400, False)], ids=["within five minutes", "after a gap"])
def test_a_look_goes_on_from_a_recent_one_only(tmp_path, ago, goes_on):
    r = _rig(tmp_path)
    _show(r, "menu-option.txt")
    first = _before(r, ago, since=600)
    r.tick()
    at, since = _left(r)
    assert since == (first if goes_on else at)


def test_a_screen_without_one_ends_it(tmp_path):
    r = _rig(tmp_path)
    _show(r, "idle-prompt.txt")
    _before(r, 60, since=600)
    r.tick()
    assert _left(r)[1] is None and last_look(r.bot).menu_since is None


def test_a_look_that_fails_leaves_the_file_as_it_is(tmp_path):
    r = _rig(tmp_path)
    failing = tmp_path / "tmux-fails"
    failing.write_text('#!/bin/bash\ncase " $* " in *" has-session "*) exit 0 ;; esac\nexit 1\n')
    failing.chmod(0o755)
    r.env["TMUX_BIN"] = str(failing)
    _before(r, 60, since=600)
    said = r.data(".menu").read_text()
    r.tick()
    assert r.data(".menu").read_text() == said


def test_a_link_in_its_place_is_neither_read_nor_followed(tmp_path):
    r = _rig(tmp_path)
    _show(r, "menu-option.txt")
    _before(r, 60, since=600)
    other = tmp_path / "other"
    r.data(".menu").rename(other)
    said = other.read_text()
    r.data(".menu").symlink_to(other)
    r.data(".menu.new").symlink_to(other)
    r.tick()
    at, since = _left(r)
    assert since == at and other.read_text() == said
    assert not r.data(".menu").is_symlink() and not r.data(".menu.new").is_symlink()


def test_a_tick_that_cannot_write_it_goes_on_as_before(tmp_path):
    r = _rig(tmp_path)
    _show(r, "idle-prompt.txt")
    r.data(".menu").mkdir()
    r.tick()
    assert list(r.data(".menu").iterdir()) == [] and not r.data(".menu.new").exists()
    assert r.data(".idle").exists() and r.data(".last-no-turn").exists()


def test_a_start_removes_it(tmp_path):
    source = (REPO / "claudlobby/_runtime_scripts/start-bot.sh").read_text()
    block = source[source.index("# A new session's pane is not the last one's."):].split("# One record per session", 1)[0]
    (tmp_path / "data").mkdir()
    for name in (".held", ".unknown", ".menu", ".limit"):
        (tmp_path / "data" / name).write_text("1700000000\n")
    subprocess.run(["/bin/bash", "-euo", "pipefail", "-c", block], env={"BOT_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
                   check=True, timeout=20)
    assert [path.name for path in (tmp_path / "data").iterdir()] == [".limit"]


# --- how it is read --------------------------------------------------------------------


@pytest.mark.parametrize("text", ["", "junk\n", "5\n", "5 5", "5 -\n5 -\n", "5 6\n", "99999999999 -\n", "5  5\n", "-5 -\n"])
def test_a_file_that_keepalive_did_not_write_so_says_nothing(tmp_path, text):
    (tmp_path / "data").mkdir()
    (tmp_path / "data/.menu").write_text(text)
    assert last_look(tmp_path) == Look()


@pytest.mark.parametrize("kind", ["none", "link", "pipe", "folder"])
def test_what_is_no_plain_file_says_nothing(tmp_path, kind):
    (tmp_path / "data").mkdir()
    path, now = tmp_path / "data/.menu", int(time.time())
    if kind == "link":
        (tmp_path / "other").write_text(f"{now} {now - 60}\n")
        path.symlink_to(tmp_path / "other")
    elif kind == "pipe":
        os.mkfifo(path)
    elif kind == "folder":
        path.mkdir()
    assert last_look(tmp_path) == Look()


# --- `fleet status` and `bot status` ---------------------------------------------------

BOB = "Screen not read in the last 5 minutes: bob. Whether a menu waits there is unknown."


def _look(team, ago, since=None):  # noqa: F811
    at = team.now - ago
    team.mark(".menu", ago, f"{at} {'-' if since is None else at - since}\n")
    return _iso(at), None if since is None else _iso(at - since)


def _said(table):
    return [line.strip() for line in table.splitlines()]


def test_a_bot_at_a_menu_is_named_with_what_to_do(team):  # noqa: F811
    before = team.alice()[0].state
    at, since = _look(team, 10, since=240)
    bs, row, table = team.alice()
    assert (row["menu"], row["screen_read_at"], bs.state) == ({"since": since}, at, before)
    note, = [line for line in _said(table) if line.startswith("alice: ")]
    assert re.fullmatch(r"alice: a menu or a question on its screen waits for an answer \(seen for 4m\)\. Look at its screen and"
                        r" choose by the label, not by the position; no message reaches it until then\.", note)
    assert BOB in _said(table) and table.rstrip().endswith("1 waiting at a menu or a question")
    assert _health_indicator(BotStatus("pixel", "unknown", tmux_alive=True, service_active=True, screen=bs.screen)) == "!"
    assert "  Screen:     a menu or a question waits for an answer (seen for 4m)" in format_bot_detail(bs).splitlines()


def test_a_look_that_saw_none_is_given_as_its_time_alone(team):  # noqa: F811
    for since in (None, 0):  # none, or the first look that sees one
        at, _ = _look(team, 10, since=since)
        bs, row, table = team.alice()
        assert (row["menu"], row["screen_read_at"]) == (None, at)
        assert BOB in _said(table) and "a menu or a question" not in table and "Screen:" not in format_bot_detail(bs)


def test_an_old_look_is_unknown_and_never_no_menu(team):  # noqa: F811
    at, _ = _look(team, 400, since=600)
    bs, row, table = team.alice()
    assert (row["menu"], row["screen_read_at"]) == (None, at)
    assert BOB.replace("bob", "alice, bob") in _said(table)
    assert ("  Screen:     not read in the last 5 minutes, so whether a menu waits there is unknown"
            in format_bot_detail(bs).splitlines())


def test_a_bot_whose_session_is_gone_has_no_line_for_its_screen(team):  # noqa: F811
    _look(team, 10, since=240)
    bs, row, table = team.alice(up=False)
    assert (row["menu"], row["screen_read_at"]) == (None, None) and BOB in _said(table)
    assert "a menu or a question" not in table and "Screen:" not in format_bot_detail(bs)


@pytest.mark.parametrize("state, facts", [
    ("signed_out", {}), ("first_use", {"first_use": FirstUse("text-style"), "first_use_do": "Open it once."})])
@pytest.mark.parametrize("look", [Look("2026-05-04T11:59:00Z", "2026-05-04T11:55:00Z", True), Look()], ids=["seen", "unread"])
def test_a_bot_with_a_line_of_its_own_gets_no_second_one(no_color, state, facts, look):  # noqa: F811
    bs = BotStatus("pixel", state, tmux_alive=True, service_active=True, screen=look, **facts)
    said = format_table([bs], "acme") + format_bot_detail(bs)
    assert "a menu or a question" not in said and "not read in the last" not in said
    assert screen_facts(bs)["screen_read_at"] == look.read_at


# --- the brief -------------------------------------------------------------------------


def _seen(minutes):
    return Look(_z(NOW), _z(NOW - timedelta(minutes=minutes)), True)


def test_the_brief_puts_a_bot_at_a_menu_with_those_that_need_a_person():
    rows, lines = _team(
        _bot("lead", "idle", idle_since=NOW - MIN, screen=Look(_z(NOW), None, True)),
        _bot("brook", "working", "Fix the export", busy_age_secs=60, screen=Look()),
        _bot("pixel", "unknown", "Draw the start page", screen=_seen(4)),
        _bot("reed", "working", "Test it", screen=_seen(20), turn=_turn("quiet", 30 * MIN)))
    assert [(row["bot"], row["group"]) for row in rows][:2] == [("pixel", "needs_a_person"), ("reed", "needs_a_person")]
    assert rows[0]["menu"] == {"since": _z(NOW - 4 * MIN)} and rows[0]["since"] == _z(NOW - 4 * MIN)
    assert rows[0]["unreadable"] == {} and rows[1]["turn"]["state"] == "quiet"
    assert "2 at a menu or a question" in lines[0]
    assert lines[1].split(None, 1)[1].startswith("at a menu or a question on its screen, seen for 4m; 1 open: Draw the start page")
    assert lines[2].split(None, 1)[1].startswith("at a menu or a question on its screen, seen for 20m; in the middle of a turn")
    assert all("menu" not in line for line in lines[3:]) and {row["bot"]: row["menu"] for row in rows}["brook"] is None


@pytest.mark.parametrize("state, facts, behind", [
    ("unknown", {"pane_state": "LIMIT"}, "its usage limit is reached; "),
    ("unknown", {"pane_state": "HELD"}, "a text in its input box was never sent; "),
    ("idle", {"turn": _turn("failed", 40 * MIN, "server_error")}, "its last turn ended on an error (server_error); "),
    ("working", {"turn": _turn("quiet", 130 * MIN)}, "in the middle of a turn; "),
    ("blocked", {}, "its task is blocked; "),
    ("idle", {"pane_state": "IDLE"}, "")],
    ids=["usage limit", "unsent text", "failed turn", "quiet turn", "blocked task", "nothing else"])
def test_the_brief_says_behind_the_menu_what_else_it_knows(state, facts, behind):
    (row,), lines = _team(_bot("pixel", state, "Draw the start page", screen=_seen(4), **facts))
    assert (row["group"], row["seconds"]) == ("needs_a_person", 240)
    assert lines[1] == (f"  pixel  at a menu or a question on its screen, seen for 4m; {behind}"
                        "1 open: Draw the start page; context 40k")


def test_the_brief_keeps_the_words_of_a_missing_sign_in():
    rows, lines = _team(_bot("pixel", "signed_out", signed_out_since=_z(NOW - 9 * MIN), screen=_seen(4)))
    assert rows[0]["since"] == _z(NOW - 9 * MIN) and lines[1].split(None, 1)[1].startswith("signed out of Claude for 9m")
