"""A host hold on new heavy runs (#2160): the one file, and what each door does with it.

Driven through the real script by its path. Every test has its own slot directory
(HEAVY_SLOT_DIR), so no hold here reaches the computer's own slot.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import constructed_env

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "claudlobby/_runtime_scripts" / "heavy-slot.py"
GUARD = REPO / "claudlobby/_runtime_scripts" / "heavy-slot-guard.sh"
REASON = "made-up-reason-7f3a"
SETTER = "made-up-setter-9c1b"

STUB = """#!/bin/bash
touch "$STUB_DIR/ran.$$"
if [ -n "${STUB_WAIT:-}" ]; then
  while [ ! -e "$STUB_WAIT" ] && [ -d "$STUB_DIR" ] && [ "$SECONDS" -lt 60 ]; do sleep 0.05; done
fi
exit 0
"""

# Every run of a heavy tool, the ones the slot lets through among them.
HELD = [
    "pytest",
    "pytest -q tests/test_a.py",
    "python3 -m pytest tests/test_a.py::test_one",
    "cd app && pytest tests/test_a.py",
    "bash -c 'pytest tests/test_a.py'",
    "timeout 60 pytest -v tests/test_a.py",
    "uv run pytest tests/test_a.py",
    "vitest run src/a.test.ts",
    "npx vitest related src/a.ts",
    "pnpm vitest src/a.test.ts",
    "pnpm lint:a/pytest",
    "npm test -- src/a.test.ts",
    "npm run test:watch",
    "npm run build:watch",
    "yarn test src/a.test.ts",
    "playwright test tests/a.spec.ts",
    "npm ci",
    "pip install requests",
    "uv sync",
    "next build",
    "chromium --headless https://example.test/",
]

# A hold refuses none of these: no heavy tool runs, or one is only asked about itself.
LIGHT = [
    "git status",
    "ls tests/test_pytest_notes.py",
    "cat pytest.ini",
    "grep -rn pytest .",
    "rg 'vitest run' docs",
    "echo pytest",
    "git log --grep=pytest",
    "which pytest",
    "command -v pytest",
    "vim tests/test_a.py",
    "pytest --version",
    "pytest --help",
    "python3 -m pytest --collect-only tests/test_a.py",
    "vitest --version",
    "vitest -v",
    "vitest --help",
    "vitest list",
    "vitest init",
    "npm --version",
    "npm test --help",
    "npm run dev",
    "yarn --version",
    "yarn -v",
    "yarn why react",
    "pnpm --version",
    "pip list",
    "pip show requests",
    "pip install --help",
    "uv sync --dry-run",
    "uv add --frozen requests",
    "chromium --version",
    "playwright --version",
    "python3 manage.py runserver",
    # a type check or a lint: the slot runs it only when asked (#2043)
    "npx tsc --noEmit",
    "eslint .",
    "next lint",
    "npm run lint",
    "yarn lint:test",
    "pnpm typecheck",
    "npm run 'lint: test'",
]


@pytest.fixture(scope="module")
def hs():
    spec = importlib.util.spec_from_file_location("heavy_slot_hold", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture()
def se(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "pytest").write_text(STUB)
    (bin_dir / "pytest").chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    env = constructed_env(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        HEAVY_SLOT_DIR=state,
        HEAVY_SLOT_EVENTS_FILE=tmp_path / "events.jsonl",
        HEAVY_SLOT_BOOT_ID="this-boot",
        FLEET_NAME="testfleet",
        BOT_ID="alpha",
        STUB_DIR=tmp_path,
        PLANE_EMIT_DISABLED="1",
        TZ="UTC",
    )
    yield SimpleNamespace(env=env, tmp=tmp_path, state=state)
    (tmp_path / "release").touch()


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _put(se, *, ago: int = 0, minutes: int = 60) -> int:
    """A hold as `host hold set` writes it, set `ago` seconds back. Returns its end."""
    since = int(time.time()) - ago
    until = since + minutes * 60
    (se.state / "hold").write_text(json.dumps(
        {"reason": REASON, "set_by": SETTER, "set_at": _iso(since), "until": _iso(until)}))
    return until


def _when(epoch: float) -> str:
    clock = time.strftime("%H:%M", time.gmtime(epoch))
    day = time.strftime("%Y-%m-%d", time.gmtime(epoch))
    return clock if day == time.strftime("%Y-%m-%d", time.gmtime()) else f"{day} {clock}"


def _sentence(until: float) -> str:
    return (f"heavy-slot: NOT RUN: a host hold on heavy jobs stands until {_when(until)}, "
            "so nothing was started.")


def _hook(se, command: str, guard: bool = False):
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    argv = ["bash", str(GUARD)] if guard else [str(SCRIPT), "hook"]
    p = subprocess.run(argv, input=json.dumps(payload), env=se.env, capture_output=True, text=True,
                       timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else None


def _script(se, *args: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(SCRIPT), *args], env={**se.env, **env}, capture_output=True, text=True,
                          timeout=60)


def _events(se) -> list:
    f = se.tmp / "events.jsonl"
    return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []


def _ran(se) -> list:
    return list(se.tmp.glob("ran.*"))


# --- the two doors --------------------------------------------------------------

@pytest.mark.parametrize("command", HELD)
def test_the_hook_refuses_a_run_of_a_heavy_tool_and_rewrites_nothing(se, command):
    until = _put(se)
    assert _hook(se, command) == {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                  "permissionDecisionReason": _sentence(until)}


@pytest.mark.parametrize("command", LIGHT)
def test_a_hold_refuses_no_light_command(se, command):
    _put(se)
    assert _hook(se, command) is None


def test_the_guard_hands_a_targeted_run_to_the_hold(se):
    until = _put(se)
    assert _hook(se, "pytest tests/test_a.py", guard=True)["permissionDecisionReason"] == _sentence(until)


@pytest.mark.parametrize("args", [
    ("--", "pytest"),
    ("--", "pytest", "tests/test_a.py"),
    ("--", "tsc", "--noEmit"),
    ("--profile", "render", "--", "chromium", "http://127.0.0.1:9/"),
])
def test_run_refuses_at_75_and_starts_nothing(se, args):
    until = _put(se)
    p = _script(se, "run", *args)
    assert (p.returncode, p.stderr.strip()) == (75, _sentence(until))
    assert not _ran(se)
    assert [x.name for x in se.state.iterdir()] == ["hold"]  # neither the slot nor the queue


def test_a_command_of_no_heavy_tool_still_answers_80(se):
    _put(se)
    p = _script(se, "run", "--", "ls")
    assert p.returncode == 80 and "`ls` is not on the slot's list of heavy jobs" in p.stderr


def test_a_refusal_row_names_the_hold_and_its_end_and_nothing_from_the_file(se):
    until = _put(se)
    _hook(se, "pytest -q")
    _script(se, "run", "--", "pytest", "tests/test_a.py")
    rows = _events(se)
    assert [r["type"] for r in rows] == ["heavy_slot_refused"] * 2
    assert [sorted(r["data"]) for r in rows] == [["shape", "until", "where"]] * 2
    assert {(r["data"]["where"], r["data"]["until"]) for r in rows} == {("host_hold", _iso(until))}
    text = (se.tmp / "events.jsonl").read_text()
    assert REASON not in text and SETTER not in text


def test_a_run_under_way_finishes(se):
    job = subprocess.Popen([str(SCRIPT), "run", "--", "pytest"],
                           env={**se.env, "STUB_WAIT": str(se.tmp / "release")},
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 15
        while not _ran(se):
            assert time.monotonic() < deadline and job.poll() is None
            time.sleep(0.05)
        _put(se)
        (se.tmp / "release").touch()
        assert job.wait(timeout=30) == 0
    finally:
        (se.tmp / "release").touch()
        job.communicate(timeout=30)


def test_a_hold_that_has_ended_holds_nothing_and_writes_no_row(se):
    _put(se, ago=3600, minutes=59)
    assert _hook(se, "pytest tests/test_a.py") is None
    assert _script(se, "run", "--", "pytest").returncode == 0
    assert not [r for r in _events(se) if r["data"].get("where") == "host_hold"]
    assert "host hold: ended at " in _script(se, "status").stdout


def test_with_disabled_only_an_explicit_run_is_held_and_status_names_both(se):
    _put(se)
    (se.state / "disabled").touch()
    assert _hook(se, "pytest tests/test_a.py") is None
    assert _script(se, "run", "--", "pytest").returncode == 75
    text = _script(se, "status").stdout
    assert "DISABLED:" in text and "HOST HOLD:" in text and "only an explicit run is held" in text


# --- status ----------------------------------------------------------------------

def test_status_shows_the_operator_why_and_who(se):
    until = _put(se)
    text = _script(se, "status", BOT_ID="").stdout
    line, = [x for x in text.splitlines() if x.startswith("HOST HOLD:")]
    assert f"until {_when(until)}" in line and REASON in line and SETTER in line
    held = json.loads(_script(se, "status", "--json", BOT_ID="").stdout)["host_hold"]
    assert held == {"standing": True, "readable": True, "until": _iso(until), "reason": REASON,
                    "set_by": SETTER, "set_at": _iso(until - 3600)}


def test_status_gives_a_bot_the_end_only(se):
    until = _put(se)
    text = _script(se, "status").stdout
    assert f"until {_when(until)}" in text and REASON not in text and SETTER not in text
    out = _script(se, "status", "--json").stdout
    assert json.loads(out)["host_hold"] == {"standing": True, "readable": True, "until": _iso(until)}
    assert REASON not in out and SETTER not in out


def test_status_with_no_hold_file_says_nothing_of_one(se):
    assert "HOST HOLD" not in _script(se, "status").stdout
    assert json.loads(_script(se, "status", "--json").stdout)["host_hold"] is None


def test_what_the_operator_is_shown_is_one_plain_line(se):
    (se.state / "hold").write_text(json.dumps({
        "reason": "one\ntwo\u001b[2Jthree", "set_by": "a\rb", "set_at": _iso(time.time()),
        "until": _iso(time.time() + 600)}))
    text = _script(se, "status", BOT_ID="").stdout
    line, = [x for x in text.splitlines() if x.startswith("HOST HOLD:")]
    assert "three" in line and "\u001b" not in text and "\r" not in text


# --- the reader's clock and odd files -------------------------------------------

SINCE = 1_900_000_000  # a made-up moment


def _entry(d: Path, since: int, until: int) -> None:
    (d / "hold").write_text(json.dumps(
        {"reason": "r", "set_by": "s", "set_at": _iso(since), "until": _iso(until)}))


def test_a_hold_stands_from_its_time_to_its_end(hs, tmp_path):
    _entry(tmp_path, SINCE, SINCE + 3600)
    assert hs.host_hold(tmp_path, SINCE).standing
    assert hs.host_hold(tmp_path, SINCE + 3599).standing
    assert not hs.host_hold(tmp_path, SINCE + 3600).standing
    assert hs.host_hold(tmp_path, SINCE - 300).standing  # a clock set back a little
    assert not hs.host_hold(tmp_path, SINCE - 301).standing  # dated ahead of the clock: not yet


def test_no_hold_file_is_no_hold(hs, tmp_path):
    assert hs.host_hold(tmp_path, SINCE) is None
    assert hs.host_hold(tmp_path / "absent", SINCE) is None


def _odd(d: Path, how: str) -> Path:
    f = d / "hold"
    whole = {"reason": "r", "set_by": "s", "set_at": _iso(SINCE), "until": _iso(SINCE + 600)}
    texts = {
        "empty": "",
        "not-json": "until six",
        "a-list": "[1]",
        "nested": "[" * 5000,
        "no-until": json.dumps({k: v for k, v in whole.items() if k != "until"}),
        "a-number-for-a-time": json.dumps({**whole, "until": 7}),
        "nobody-set-it": json.dumps({**whole, "set_by": ""}),
        "over-a-day": json.dumps({**whole, "until": _iso(SINCE + 1441 * 60)}),
        "ends-before-it-starts": json.dumps({**whole, "until": _iso(SINCE - 1)}),
        "too-big": json.dumps({**whole, "reason": "r" * 20000}),
    }
    if how in texts:
        f.write_text(texts[how])
    elif how == "unreadable":
        f.write_text(json.dumps(whole))
        f.chmod(0)
    elif how == "a-folder":
        f.mkdir()
    elif how == "a-link":
        (d / "elsewhere").write_text(json.dumps(whole))
        f.symlink_to(d / "elsewhere")
    elif how == "a-pipe":
        os.mkfifo(f)
    return f


@pytest.mark.parametrize("how", [
    "empty", "not-json", "a-list", "nested", "no-until", "a-number-for-a-time", "nobody-set-it",
    "over-a-day", "ends-before-it-starts", "too-big", "unreadable", "a-folder", "a-link", "a-pipe",
])
def test_an_odd_file_holds_for_an_hour_from_its_own_time(hs, tmp_path, how):
    if how == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads any file")
    at = os.lstat(_odd(tmp_path, how)).st_mtime
    hold = hs.host_hold(tmp_path, at + 3599)
    assert (hold.standing, hold.until, hold.entry) == (True, at + 3600, None)
    assert not hs.host_hold(tmp_path, at + 3600).standing


def test_a_file_dated_ahead_holds_nothing_until_then_and_never_past_its_hour(hs, tmp_path):
    ahead = SINCE + 7200
    (tmp_path / "hold").write_text("")
    os.utime(tmp_path / "hold", (ahead, ahead))
    assert not hs.host_hold(tmp_path, SINCE).standing
    assert hs.host_hold(tmp_path, ahead + 3599).standing
    assert not hs.host_hold(tmp_path, ahead + 3600).standing


def test_an_odd_file_refuses_with_the_same_sentence_and_status_says_it_does_not_read(se):
    (se.state / "hold").write_text(f"not a hold {REASON}")
    until = os.stat(se.state / "hold").st_mtime + 3600
    assert _hook(se, "pytest")["permissionDecisionReason"] == _sentence(until)
    text = _script(se, "status", BOT_ID="").stdout
    assert "the hold file does not read" in text and REASON not in text
    held = json.loads(_script(se, "status", "--json", BOT_ID="").stdout)["host_hold"]
    assert held == {"standing": True, "readable": False, "until": _iso(until)}


# --- the writer -------------------------------------------------------------------

def test_a_second_hold_replaces_the_file_whole(hs, tmp_path):
    d = tmp_path / "state"
    assert hs.write_host_hold(d, "first", "someone", 60, SINCE) == SINCE + 3600
    first = os.stat(d / "hold").st_ino
    assert hs.write_host_hold(d, "second", "someone", 30, SINCE) == SINCE + 1800
    assert os.stat(d / "hold").st_ino != first  # put in place, not written over
    assert [p.name for p in d.iterdir()] == ["hold"]
    hold = hs.host_hold(d, SINCE)
    assert (hold.entry["reason"], hold.until) == ("second", SINCE + 1800)


def test_a_write_that_fails_leaves_the_old_hold_and_no_scrap(hs, tmp_path, monkeypatch):
    hs.write_host_hold(tmp_path, "first", "someone", 60, SINCE)

    def broken(*_args):
        raise OSError("no room")

    monkeypatch.setattr(hs.os, "replace", broken)
    with pytest.raises(OSError):
        hs.write_host_hold(tmp_path, "second", "someone", 30, SINCE)
    assert [p.name for p in tmp_path.iterdir()] == ["hold"]
    assert hs.host_hold(tmp_path, SINCE).entry["reason"] == "first"
