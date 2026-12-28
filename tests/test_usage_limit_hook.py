"""usage-limit-hook.sh (#996): the bot's own record of a usage-limit stop.

The StopFailure payload is the shape Claude Code 2.1.292 sent a hook on a live
limit (captured in a hermetic run against a stand-in API; identifiers faked).
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "claudlobby/_runtime_scripts/usage-limit-hook.sh"
TURNS = REPO / "claudlobby/_runtime_scripts/turn-marker.sh"
LINE = "You've hit your session limit · resets 10:45am (America/New_York)"


def _payload(event: str, **extra) -> str:
    p = {
        "session_id": "00000000-0000-4000-8000-000000000000",
        "transcript_path": "/tmp/harness/transcript.jsonl",
        "cwd": "/tmp/harness",
        "hook_event_name": event,
        **extra,
    }
    return json.dumps(p, separators=(",", ":"))  # compact, as Claude Code sends it


def _env(bot: Path | None) -> dict[str, str]:
    env = {"PATH": "/usr/bin:/bin", "PLANE_EMIT_DISABLED": "1"}
    if bot is not None:
        env["BOT_DIR"] = str(bot)
    return env


def _run(
    bot: Path | None, payload: str, script: Path = HOOK, **env: str
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(script)],
        input=payload,
        capture_output=True,
        text=True,
        env={**_env(bot), **env},
        timeout=30,
    )


@pytest.fixture
def bot(tmp_path):
    (tmp_path / "data").mkdir()
    return tmp_path


STOP = _payload("Stop", stop_hook_active=False)
LIMIT = _payload("StopFailure", error="rate_limit", last_assistant_message=LINE)


def _earlier_stop(bot: Path) -> None:
    """The record of a limit stop from long before."""
    marker = bot / "data/.usage-limit"
    marker.write_text("1\nan earlier limit line\n")
    os.utime(marker, (1, 1))


def _prompt(bot: Path) -> None:
    """Input reaches the session: the hook that dates it, as composed."""
    _run(bot, _payload("UserPromptSubmit", prompt="/checkin"), TURNS)
    assert (bot / "data/.turn-input").is_file()


def _record(bot: Path) -> str:
    """The record's limit line, or "" when there is no record."""
    marker = bot / "data/.usage-limit"
    return marker.read_text().splitlines()[1] if marker.exists() else ""


@pytest.fixture(params=[False, True], ids=["no-old-record", "old-record"])
def prompted(request, bot):
    """A bot at work on a prompt that a limit is about to stop."""
    if request.param:
        _earlier_stop(bot)
    _prompt(bot)
    return bot


def test_a_rate_limit_stop_writes_the_record(bot):
    r = _run(
        bot,
        _payload(
            "StopFailure",
            error="rate_limit",
            last_assistant_message=LINE
            + "\n/usage-credits to finish what you're working on.",
        ),
    )
    assert (r.returncode, r.stdout) == (0, "")
    epoch, line = (bot / "data/.usage-limit").read_text().splitlines()
    assert epoch.isdigit() and line == LINE


def test_another_failure_leaves_the_record_as_it_is(bot):
    marker = bot / "data/.usage-limit"
    marker.write_text("1\n" + LINE + "\n")
    r = _run(
        bot,
        _payload(
            "StopFailure", error="server_error", last_assistant_message="API Error: 529"
        ),
    )
    assert (r.returncode, r.stdout) == (0, "")
    assert marker.read_text() == "1\n" + LINE + "\n"


def test_a_turn_that_ends_normally_clears_the_record(bot):
    marker = bot / "data/.usage-limit"
    _earlier_stop(bot)
    _prompt(bot)
    r = _run(bot, STOP)
    assert (r.returncode, r.stdout) == (0, "")
    assert not marker.exists()


# When a limit stops a forked slash command, Claude Code can run Stop hooks too:
# this hook runs twice for the one stop, for StopFailure and for Stop, in either
# order or at once (#3589).
def test_a_stop_after_the_limit_keeps_the_record(prompted):
    _run(prompted, LIMIT)
    _run(prompted, STOP)
    assert _record(prompted) == LINE


def test_a_stop_before_the_limit_keeps_the_record(prompted):
    _run(prompted, STOP)
    _run(prompted, LIMIT)
    assert _record(prompted) == LINE


def test_a_stop_under_way_keeps_the_record_written_meanwhile(bot):
    """At once, no old record: the Stop has started and looks after the write."""
    _prompt(bot)
    stop = subprocess.Popen(
        ["bash", str(HOOK)], stdin=subprocess.PIPE, text=True, env=_env(bot)
    )
    _run(bot, LIMIT)
    stop.communicate(STOP, timeout=30)
    assert _record(bot) == LINE


def test_a_stop_removing_an_older_record_keeps_the_new_one(bot, tmp_path):
    """At once, old record there: the Stop has judged the old record and is held
    at its removal while the limit's hook runs. That hook must not slip its
    record in between: a look and a removal with no lock over both lose it."""
    _earlier_stop(bot)
    _prompt(bot)
    held, go, stub = tmp_path / "held", tmp_path / "go", tmp_path / "bin/python3"
    hold = f"""import os, time
def unlink(path, real=os.unlink):
    open({str(held)!r}, "w").close()
    end = time.monotonic() + 2
    while time.monotonic() < end and not os.path.exists({str(go)!r}):
        time.sleep(0.01)
    real(path)
os.unlink = unlink
"""
    python = shutil.which("python3", path="/usr/bin:/bin")
    stub.parent.mkdir()
    # The hook runs `python3 -S -E -c PROGRAM RECORD`: the same, with the hold before it.
    stub.write_text(
        f'#!/bin/bash\nexec {python} -S -E -c {shlex.quote(hold)}"$4" "$5"\n'
    )
    stub.chmod(0o755)
    env = {**_env(bot), "PATH": f"{stub.parent}:/usr/bin:/bin"}
    stop = subprocess.Popen(
        ["bash", str(HOOK)], stdin=subprocess.PIPE, text=True, env=env
    )
    stop.stdin.write(STOP)
    stop.stdin.close()
    end = time.monotonic() + 20
    while not held.exists() and time.monotonic() < end:
        time.sleep(0.01)
    assert held.exists(), "the Stop never came to remove the old record"
    _run(bot, LIMIT)
    go.touch()
    assert stop.wait(timeout=30) == 0
    assert _record(bot) == LINE


@pytest.mark.parametrize("dated", [False, True], ids=["no-input", "same-tick"])
def test_a_stop_with_no_newer_input_keeps_the_record(bot, dated):
    """Two writes in one tick of the file clock carry one time: not newer."""
    _earlier_stop(bot)
    if dated:
        _prompt(bot)
        os.utime(bot / "data/.turn-input", (1, 1))
    _run(bot, STOP)
    assert _record(bot) == "an earlier limit line"


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a folder of any mode")
def test_without_the_lock_a_stop_removes_nothing_and_a_limit_is_recorded(bot):
    _earlier_stop(bot)
    _prompt(bot)
    (bot / "data").chmod(0o300)  # it cannot be opened, so it cannot be locked
    try:
        _run(bot, STOP)
        kept = _record(bot)
        _run(bot, LIMIT)
        assert (kept, _record(bot)) == ("an earlier limit line", LINE)
    finally:
        (bot / "data").chmod(0o700)


REFUSED = _payload("StopFailure", error="authentication_failed",
                   last_assistant_message="Please run /login · API Error: 401 OAuth token has expired.")


def test_a_refused_sign_in_is_recorded_until_a_turn_succeeds(bot):
    marker = bot / "data/.signed-out"
    _prompt(bot)
    r = _run(bot, REFUSED)
    assert (r.returncode, r.stdout) == (0, "")
    assert abs(int(marker.read_text()) - time.time()) < 60 and not (bot / "data/.usage-limit").exists()
    _run(bot, STOP)  # the same turn's own Stop: nothing succeeded
    assert marker.exists()
    marker.write_text("1791578400\n")
    os.utime(marker, (1, 1))
    _prompt(bot)
    _run(bot, REFUSED)  # refused again: since the first, and dated by the newest
    assert marker.read_text() == "1791578400\n" and time.time() - marker.stat().st_mtime < 60
    os.utime(marker, (1, 1))
    _run(bot, _payload("StopFailure", error="server_error", last_assistant_message="API Error: 529"))
    assert marker.exists()
    _run(bot, STOP)
    assert not marker.exists()


def test_an_account_limit_after_a_new_sign_in_is_not_a_refused_sign_in(bot):
    _prompt(bot)
    _run(bot, REFUSED)
    _run(bot, LIMIT)  # no input since the refusal: it proves nothing about it
    assert (bot / "data/.signed-out").exists()
    os.utime(bot / "data/.signed-out", (1, 1))
    _prompt(bot)
    _run(bot, LIMIT)
    assert not (bot / "data/.signed-out").exists() and (bot / "data/.usage-limit").exists()


def test_a_refusal_keeps_when_its_session_started(bot):
    marker, spawn = bot / "data/.signed-out", bot / "data/.spawn"
    spawn.touch()
    os.utime(spawn, ns=(5, 1791578400123456789))
    marker.write_text("1791578000\n")
    _run(bot, REFUSED)
    assert marker.read_text() == "1791578000\n1791578400123456789\n"
    os.utime(spawn, ns=(5, 1791578500000000000))
    _run(bot, REFUSED)  # another session, refused as well: the first time stays
    assert marker.read_text() == "1791578000\n1791578500000000000\n"


def test_a_damaged_refusal_record_starts_again_at_the_next_refusal(bot):
    (bot / "data/.signed-out").write_bytes(b"\xffnot a time")
    _run(bot, REFUSED)
    assert abs(int((bot / "data/.signed-out").read_text()) - time.time()) < 60


@pytest.mark.parametrize("payload", [
    "", "not json", "[]", _payload("SessionStart"),
    # The common case, answered before python starts: a turn that ended with no record to clear.
    _payload("Stop", stop_hook_active=False),
    _payload("StopFailure", error="server_error", last_assistant_message="API Error: 529"),
])
def test_anything_else_writes_nothing(bot, payload):
    r = _run(bot, payload)
    assert (r.returncode, r.stdout) == (0, "")
    assert list((bot / "data").iterdir()) == []


def test_without_bot_dir_it_writes_nowhere(tmp_path):
    r = subprocess.run(
        ["bash", str(HOOK)],
        input=_payload("StopFailure", error="rate_limit", last_assistant_message=LINE),
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
        cwd=tmp_path,
        timeout=30,
    )
    assert (r.returncode, r.stdout) == (0, "")
    assert list(tmp_path.iterdir()) == []


def test_it_is_composed_for_stopfailure_and_stop():
    import yaml

    hooks = yaml.safe_load((REPO / "claudlobby/system.yaml").read_text())["defaults"][
        "hooks"
    ]
    for event in ("StopFailure", "Stop"):
        commands = [h["command"] for h in hooks[event]]
        assert "$CLAUDLOBBY_NATIVE_DIR/usage-limit-hook.sh" in commands, (
            event,
            commands,
        )


# --- with no room for a temporary file ------------------------------------------------


@pytest.fixture
def no_here_documents(tmp_path):
    """Shell settings under which bash cannot make a here-document: no byte gets into a file, and BASH_COMPAT=5.0 makes
    a here-document a temporary file, as in the bash 3.2 that macOS ships. The hook's Python is started with the limit
    lifted, so that it can write its record."""
    limit = tmp_path / "no-bytes"  # bash reads it before the script
    limit.write_text("trap '' XFSZ\nulimit -S -f 0\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    python = shutil.which("python3", path=_env(None)["PATH"])
    shim = bindir / "python3"
    shim.write_text(f'#!/bin/sh\nulimit -S -f "$(ulimit -H -f)"\nexec {shlex.quote(python)} "$@"\n')
    shim.chmod(0o755)
    env = {"PATH": f"{bindir}:{_env(None)['PATH']}", "BASH_ENV": str(limit), "BASH_COMPAT": "5.0"}
    tried = subprocess.run(["bash", "-c", "read -r _ <<A\nx\nA"], env=env, capture_output=True, timeout=30)
    assert tried.returncode != 0, "this bash still makes a here-document, so the test would show nothing"
    return env


def test_a_limit_is_recorded_where_no_temporary_file_can_be_made(bot, no_here_documents):
    done = _run(bot, LIMIT, **no_here_documents)
    assert (done.returncode, done.stdout) == (0, ""), done.stderr
    assert _record(bot) == LINE


def test_a_refused_sign_in_is_recorded_where_no_temporary_file_can_be_made(bot, no_here_documents):
    done = _run(bot, _payload("StopFailure", error="authentication_failed"), **no_here_documents)
    assert (done.returncode, done.stdout) == (0, ""), done.stderr
    assert (bot / "data/.signed-out").is_file()


def test_a_newer_turn_clears_the_record_where_no_temporary_file_can_be_made(bot, no_here_documents):
    _earlier_stop(bot)
    _prompt(bot)
    done = _run(bot, STOP, **no_here_documents)
    assert (done.returncode, done.stdout) == (0, ""), done.stderr
    assert not (bot / "data/.usage-limit").exists()
