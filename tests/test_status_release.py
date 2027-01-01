"""`fleet status` says which Claude Code release a session runs and which one a new start takes (#3262)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from claudlobby import env_tiers, native_session, nothing_to_do, session_release
from claudlobby.claude_doctor import ClaudeCode
from claudlobby.status import collect_fleet_status, format_json, format_table
from tests.test_status import mock_fleet, mock_paths, no_color  # noqa: F401
from tests.test_status_process import process_line, status

ROWS = {11: (1, 60, 1000), 12: (1, 60, 1000)}
PIDS = {"alice": 11, "bob": 12}
release_of = session_release.SessionRelease


def install(paths, release, *, under="claude/versions"):
    """A Claude Code that says ``release``, kept under ``state/<under>/<release>``, behind the fleet's link."""
    program = paths.root / "state" / under / release / "bin" / "claude"
    program.parent.mkdir(parents=True)
    program.write_text(f"#!/bin/bash\necho '{release} (Claude Code)'\n")
    program.chmod(0o755)
    link = paths.root / "state" / "bin" / "claude"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(program)


def running(monkeypatch, **answers):
    """What Claude Code's own record says of each bot's process."""
    monkeypatch.setattr(native_session, "running_version", lambda folder: answers.get(folder.name, (None, None)))


def read(fleet, paths, pids=PIDS):
    return {name: row[0] for name, row in status(fleet, paths, ROWS, pids=pids).items()}


def test_status_and_doctor_give_one_answer_for_the_next_start(mock_fleet, mock_paths, monkeypatch, no_color):
    install(mock_paths, "7.2.0")
    running(monkeypatch, alice=(True, "7.1.0"), bob=(True, "7.2.0"))
    bots = read(mock_fleet, mock_paths)
    assert bots["alice"].release == release_of("7.1.0", None, "7.2.0", None, "newer")
    assert bots["bob"].release == release_of("7.2.0", None, "7.2.0", None, "same")

    said = []
    ClaudeCode(mock_paths).check_fleet(mock_fleet, SimpleNamespace(add=lambda key, state, text: said.append(text)))
    assert said == ["1 of 2 bots run 7.2.0. alice runs 7.1.0 until its next start"]


def test_the_three_places_say_it(mock_fleet, mock_paths, monkeypatch, no_color):
    install(mock_paths, "7.2.0")
    running(monkeypatch, alice=(True, "7.1.0"), bob=(True, "7.2.0"))
    bots = read(mock_fleet, mock_paths)
    rows = list(bots.values())
    said = {row["name"]: row["release"] for row in json.loads(format_json(rows, "test-fleet"))["bots"]}
    assert said["alice"] == {"running": "7.1.0", "reason": None, "next_start": "7.2.0", "next_reason": None,
                             "change": "newer"}
    table = format_table(rows, "test-fleet")
    assert "  A restart would move to a newer Claude Code: alice\n" in table
    assert process_line(bots["alice"], "Release:") == (
        "Release:    Claude Code 7.1.0; a new start takes 7.2.0 (newer)")
    assert process_line(bots["bob"], "Release:") == "Release:    Claude Code 7.2.0, as a new start takes"


@pytest.mark.parametrize("answer, reason", [((False, None), session_release.GONE),
                                            ((None, None), session_release.NOT_TOLD)])
def test_a_running_release_that_is_not_told_has_its_reason(mock_fleet, mock_paths, monkeypatch, no_color,
                                                           answer, reason):
    install(mock_paths, "7.2.0")
    running(monkeypatch, alice=answer)
    alice = read(mock_fleet, mock_paths)["alice"]
    assert alice.release == release_of(None, reason, "7.2.0", None, None)
    assert process_line(alice, "Release:") == (
        f"Release:    Claude Code not known ({reason}); a new start takes 7.2.0")


def test_a_path_that_names_no_release_of_claude_is_not_known(mock_fleet, mock_paths, monkeypatch, no_color):
    install(mock_paths, "99.1.0", under="nodejs")  # a number in the path, and not Claude Code's
    running(monkeypatch, alice=(True, "7.1.0"))
    alice = read(mock_fleet, mock_paths)["alice"]
    assert alice.release == release_of("7.1.0", None, None, session_release.NOT_NAMED, None)
    assert "newer Claude Code" not in format_table([alice], "test-fleet")


@pytest.mark.parametrize("found, reason", [(None, session_release.NOT_FOUND),
                                           (OSError("x"), session_release.NOT_LOOKED_UP)])
def test_a_start_whose_program_is_not_found_is_not_known(mock_fleet, mock_paths, monkeypatch, no_color,
                                                         found, reason):
    def look(*given, timeout):
        if found:
            raise found
        return found

    monkeypatch.setattr(nothing_to_do, "_claude", look)
    running(monkeypatch, alice=(True, "7.1.0"))
    assert read(mock_fleet, mock_paths)["alice"].release == release_of("7.1.0", None, None, reason, None)


def test_a_bot_without_a_session_and_a_reader_that_shows_no_process_read_none(mock_fleet, mock_paths,
                                                                              monkeypatch, no_color):
    install(mock_paths, "7.2.0")
    running(monkeypatch, alice=(True, "7.1.0"), bob=(True, "7.1.0"))
    bots = read(mock_fleet, mock_paths, pids={"alice": 11})
    assert bots["alice"].release and bots["bob"].release is None

    with (patch("claudlobby.status._check_tmux_sessions", return_value=set()),
          patch.object(session_release, "read", side_effect=AssertionError("the brief shows no release"))):
        assert [bs.release for bs in collect_fleet_status(mock_fleet, mock_paths, processes=False)] == [None, None]


@pytest.mark.parametrize("fails", [False, True])
def test_bots_with_one_program_share_one_look_up(mock_fleet, mock_paths, monkeypatch, no_color, fails):
    asked = []

    def look(root, installation, library, given, timeout):
        asked.append(given)
        if fails:
            raise OSError("x")

    monkeypatch.setattr(nothing_to_do, "_claude", look)
    running(monkeypatch)
    read(mock_fleet, mock_paths)
    assert asked == [""]

    asked.clear()
    mock_fleet.bots["bob"].env["CLAUDE_BIN"] = "/opt/bob/claude"
    read(mock_fleet, mock_paths)
    assert asked == ["", "/opt/bob/claude"]


@pytest.mark.parametrize("silent, asked", [("alice", ["alice"]), ("bob", ["alice", "bob"])])
def test_the_next_start_of_the_whole_team_has_one_short_limit(mock_fleet, mock_paths, monkeypatch, no_color,
                                                             silent, asked):
    install(mock_paths, "7.2.0")
    running(monkeypatch, alice=(True, "7.1.0"), bob=(True, "7.1.0"))
    monkeypatch.setattr(session_release, "LOOK_UP_SECS", 1)
    seen, limits = [], []

    def search(*given, timeout):
        limits.append(timeout)
        return mock_paths.root / "state" / "bin" / "claude"

    def program_of(self, name, bot, paths, timeout=None):
        seen.append(name)
        limits.append(timeout)
        if name == silent:  # its settings are not given, and the reader gives up at the limit it was handed
            time.sleep(timeout)
            raise env_tiers.ResolverUnavailable("made up")
        return None, True

    monkeypatch.setattr(nothing_to_do, "_claude", search)
    monkeypatch.setattr(ClaudeCode, "program_of", program_of)
    bots = read(mock_fleet, mock_paths)

    unknown = release_of("7.1.0", None, None, session_release.NOT_LOOKED_UP, None)
    known = release_of("7.1.0", None, "7.2.0", None, "newer")
    assert bots["alice"].release == (unknown if silent == "alice" else known)
    assert bots["bob"].release == unknown
    assert seen == asked  # after the limit no other bot is asked about
    assert limits == sorted(limits, reverse=True) and 0 < limits[-1] <= limits[0] <= 1  # each gets what is left


def blocks(folder):
    """A script that says which process it is and then never ends by itself, and the file it says it in."""
    pid, never = folder / "pid", folder / "never"
    os.mkfifo(never)
    return f'echo $$ >> "{pid}"; read -r _ < "{never}"\n', pid


def ended(pid_file):
    """Whether each process that wrote itself into ``pid_file`` is gone. One that is not is ended here."""
    pids = [int(one) for one in pid_file.read_text().split()]
    left = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            continue
        left.append(pid)
    return pids, left


def test_a_settings_reader_that_hangs_is_ended_at_the_limit(mock_fleet, mock_paths, tmp_path, monkeypatch, no_color):
    install(mock_paths, "7.2.0")
    running(monkeypatch, alice=(True, "7.1.0"), bob=(True, "7.1.0"))
    monkeypatch.setattr(session_release, "LOOK_UP_SECS", 1)
    body, pid = blocks(tmp_path)
    script = tmp_path / "env-tiers.sh"
    script.write_text(body)
    monkeypatch.setattr(env_tiers, "resolver_path", lambda paths: script)
    bots = read(mock_fleet, mock_paths)
    started, left = ended(pid)
    assert len(started) == 1 and left == []  # one child, and it is gone; none was started for the other bot
    assert [bot.release.next_reason for bot in bots.values()] == [session_release.NOT_LOOKED_UP] * 2
    assert [bot.release.running for bot in bots.values()] == ["7.1.0"] * 2


def test_a_search_that_hangs_is_ended_at_the_limit(mock_paths, tmp_path):
    body, pid = blocks(tmp_path)
    library = tmp_path / "lib-common.sh"
    library.write_text("fleet_claude_path() { " + body + "}\n")
    with pytest.raises(subprocess.TimeoutExpired):
        nothing_to_do._claude(mock_paths.root, "", library, "", timeout=1)
    started, left = ended(pid)
    assert len(started) == 1 and left == []


@pytest.mark.parametrize("odd", [OverflowError, RecursionError, (True, "7" * 5000 + ".0.0")],
                         ids=["a process id too large", "a record nested too deep", "a number too long"])
def test_one_odd_record_does_not_end_the_read_for_the_team(mock_fleet, mock_paths, monkeypatch, no_color, odd):
    install(mock_paths, "7.2.0")

    def version(folder):
        if folder.name != "alice":
            return True, "7.1.0"
        if isinstance(odd, type):
            raise odd("made up")
        return odd

    monkeypatch.setattr(native_session, "running_version", version)
    bots = read(mock_fleet, mock_paths)
    assert bots["alice"].release == release_of(None, session_release.NOT_TOLD, "7.2.0", None, None)
    assert bots["bob"].release == release_of("7.1.0", None, "7.2.0", None, "newer")


@pytest.mark.parametrize("old, new, change", [("7.1.9", "7.1.10", "newer"), ("7.2.0", "7.1.358", "older")])
def test_releases_are_ordered_as_numbers(old, new, change):
    assert session_release._change(old, new) == change
