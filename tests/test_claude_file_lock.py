"""A start enters its answers in Claude's own files under Claude's own lock.

Claude locks .claude.json and settings.json with a FOLDER named FILE.lock: made
to take the lock, removed to give it back, taken over once older than 10 s
(measured on 2.1.358). start-bot.sh used to lock a plain file of that name and
leave it there, and from then on Claude could not make its folder: it saved
without a lock, and Claudes that saved at the same time lost each other's
entries. A bot whose trusted folder went missing that way waited at "Trust this
folder?" until its start gave up.

No real Claude runs here. The holder of the lock is a folder this test makes.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from tests.conftest import _write_exec, constructed_env

LIB = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts"
START_BOT = LIB / "start-bot.sh"
BOT = "/bots/alpha"
TRUST = f'seed_workspace_trust "{BOT}"'
CONSENT = "seed_permission_consent"
ENTERED = {
    TRUST: {"projects": {BOT: {"hasTrustDialogAccepted": True}}},
    CONSENT: {"skipAutoPermissionPrompt": True, "skipDangerousModePermissionPrompt": True},
}
both = pytest.mark.parametrize("seed", [TRUST, CONSENT], ids=["claude-json", "settings-json"])


def _file(home: Path, seed: str, text: str | None = None) -> Path:
    path = home / (".claude.json" if seed == TRUST else ".claude/settings.json")
    path.parent.mkdir(exist_ok=True)
    if text is not None:
        path.write_text(text)
    return path


def _lock(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


def _bash(home: Path, script: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/bash", "-c", f'. "{LIB}/lib-common.sh"; {script}'],
                          env=constructed_env(HOME=home, **env), capture_output=True, text=True, timeout=60)


def _only(path: Path) -> bool:
    """Neither a lock nor an unfinished copy is left beside the file."""
    return [p.name for p in path.parent.iterdir() if p.name.startswith(path.name)] == [path.name]


@both
def test_a_start_waits_for_claudes_lock_and_keeps_what_claude_saved_under_it(tmp_path, seed):
    path = _file(tmp_path, seed, '{"theme":"dark"}')
    lock = _lock(path)
    lock.mkdir()
    early = []

    def claude_saves():
        time.sleep(1.5)
        early.append(path.read_text())
        path.write_text('{"theme":"light","numStartups":3}')
        lock.rmdir()

    claude = threading.Thread(target=claude_saves)
    claude.start()
    result = _bash(tmp_path, seed)
    claude.join()

    assert result.returncode == 0, result.stderr
    assert early == ['{"theme":"dark"}']  # nothing was written while Claude held it
    assert json.loads(path.read_text()) == {"theme": "light", "numStartups": 3, **ENTERED[seed]}
    assert f"entered in {path}" in result.stderr
    assert _only(path)


@both
def test_a_lock_that_stays_held_leaves_the_file_alone_and_the_start_says_so(tmp_path, seed):
    path = _file(tmp_path, seed, '{"theme":"dark"}')
    _lock(path).mkdir()
    result = _bash(tmp_path, seed, WITH_LOCK_WAIT_S="0.3")
    assert result.returncode == 0  # never fatal
    assert path.read_text() == '{"theme":"dark"}'
    assert f"not entered in {path}: {_lock(path)} was held for 0.3 s" in result.stderr
    assert _lock(path).is_dir()


def test_a_held_lock_is_no_reason_to_wait_when_the_entry_is_there(tmp_path):
    path = _file(tmp_path, TRUST, json.dumps(ENTERED[TRUST]))
    _lock(path).mkdir()
    result = _bash(tmp_path, TRUST, WITH_LOCK_WAIT_S="0")
    assert (result.returncode, result.stderr) == (0, "")
    assert _lock(path).is_dir()


@both
def test_a_lock_that_a_dead_claude_left_is_taken_over_after_ten_seconds(tmp_path, seed):
    path = _file(tmp_path, seed, "{}")
    _lock(path).mkdir()
    then = time.time() - 11
    os.utime(_lock(path), (then, then))
    result = _bash(tmp_path, seed, WITH_LOCK_WAIT_S="0")
    assert json.loads(path.read_text()) == ENTERED[seed], result.stderr
    assert _only(path)


@both
@pytest.mark.parametrize("entered", [False, True], ids=["to-enter", "entered-already"])
def test_the_empty_file_of_an_earlier_version_goes(tmp_path, seed, entered):
    path = _file(tmp_path, seed, json.dumps(ENTERED[seed] if entered else {}))
    before = path.stat()
    _lock(path).touch()
    result = _bash(tmp_path, seed)
    assert f"removed {_lock(path)}" in result.stderr
    assert json.loads(path.read_text()) == ENTERED[seed]
    assert (path.stat().st_mtime_ns == before.st_mtime_ns) is entered
    assert _only(path)


def test_an_earlier_versions_file_stays_while_a_start_of_that_version_holds_it(tmp_path):
    path = _file(tmp_path, TRUST, "{}")
    with _lock(path).open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = _bash(tmp_path, TRUST, WITH_LOCK_WAIT_S="0.3")
        assert f"{_lock(path)} was held for 0.3 s" in result.stderr
        assert (path.read_text(), _lock(path).is_file()) == ("{}", True)
        release = threading.Timer(1, lambda: fcntl.flock(held, fcntl.LOCK_UN))
        release.start()
        result = _bash(tmp_path, TRUST)
        release.join()
    assert json.loads(path.read_text()) == ENTERED[TRUST], result.stderr
    assert _only(path)


@pytest.mark.parametrize("kind", ["text", "symlink", "hardlink", "pipe"])
@pytest.mark.parametrize("entered", [False, True], ids=["to-enter", "entered-already"])
def test_anything_else_at_that_path_stays_and_is_named(tmp_path, kind, entered):
    path = _file(tmp_path, TRUST, json.dumps(ENTERED[TRUST]) if entered else "{}")
    saved = path.read_text()
    lock, other = _lock(path), tmp_path / "other"
    other.touch()
    if kind == "text":
        lock.write_text("somebody's notes")
    elif kind == "symlink":
        lock.symlink_to(other)
    elif kind == "hardlink":
        lock.hardlink_to(other)
    else:
        os.mkfifo(lock)
    before = lock.lstat()
    started = time.monotonic()
    result = _bash(tmp_path, TRUST)
    assert time.monotonic() - started < 20  # waiting would not change it
    assert result.returncode == 0
    assert f"{lock} is in the way of Claude's lock" in result.stderr
    assert ("not entered" in result.stderr) is not entered
    assert (path.read_text(), lock.lstat()) == (saved, before)


def test_starts_at_the_same_time_keep_every_entry(tmp_path):
    """The earlier version's file is there too, so they also race to remove it."""
    path = _file(tmp_path, TRUST, '{"theme":"dark"}')
    _lock(path).touch()
    bots = [f"/bots/b{n}" for n in range(6)]
    starts = [subprocess.Popen(["/bin/bash", "-c", f'. "{LIB}/lib-common.sh"; seed_workspace_trust {bot}'],
                               env=constructed_env(HOME=tmp_path), stderr=subprocess.DEVNULL) for bot in bots]
    assert [start.wait(60) for start in starts] == [0] * len(bots)
    saved = json.loads(path.read_text())
    assert saved["theme"] == "dark"
    assert sorted(saved["projects"]) == bots
    assert _only(path)


def _merge_with(path: Path, meddler: str) -> subprocess.CompletedProcess:
    """The script's own merge of {"a": 1}, with another process coming in between:
    a step of it is replaced, since no timing would hit the moment."""
    text = (LIB / "lib-common.sh").read_text().split("<<'PYMERGE'\n", 1)[1].split("\nPYMERGE\n", 1)[0]
    before = f"import os, tempfile\npath, lock = {str(path)!r}, {str(_lock(path))!r}\n{meddler}\n"
    return subprocess.run(["python3", "-I", "-S", "-", "now", "1", "x", str(path), '{"a":1}'],
                          input=before + text, capture_output=True, text=True, timeout=60)


def test_a_save_between_the_look_and_the_lock_is_kept(tmp_path):
    path = _file(tmp_path, TRUST, "{}")
    result = _merge_with(path, """real = os.mkdir
def mkdir(name, *mode):
    if name == lock:
        open(path, "w").write('{"saved":true}')
    real(name, *mode)
os.mkdir = mkdir""")
    assert json.loads(path.read_text()) == {"saved": True, "a": 1}, result.stderr
    assert _only(path)


def test_a_lock_that_somebody_takes_right_before_this_start_is_theirs(tmp_path):
    path = _file(tmp_path, TRUST, "{}")
    result = _merge_with(path, """real = os.mkdir
def mkdir(name, *mode):
    if name == lock:
        os.mkdir = real
        real(name)
    real(name, *mode)
os.mkdir = mkdir""")
    assert f"{_lock(path)} was held for 1 s" in result.stderr
    assert (path.read_text(), _lock(path).is_dir()) == ("{}", True)


def test_a_file_that_came_in_place_of_the_earlier_versions_stays(tmp_path):
    path = _file(tmp_path, TRUST, "{}")
    _lock(path).touch()
    result = _merge_with(path, """import fcntl
real = fcntl.flock
def flock(*args):
    os.rename(lock, lock + "-gone")
    open(lock, "w").write("another one")
    real(*args)
fcntl.flock = flock""")
    assert "is in the way of Claude's lock" in result.stderr
    assert (path.read_text(), _lock(path).read_text()) == ("{}", "another one")


def test_a_lock_that_was_taken_over_in_the_meantime_is_not_written_under(tmp_path):
    """A start that stood still for more than ten seconds holds nothing any more."""
    path = _file(tmp_path, TRUST, "{}")
    result = _merge_with(path, """real = tempfile.mkstemp
def mkstemp(**kw):
    os.rename(lock, lock + "-gone")
    os.mkdir(lock)
    return real(**kw)
tempfile.mkstemp = mkstemp""")
    assert result.returncode == 1
    assert "somebody else took" in result.stderr
    assert path.read_text() == "{}"
    lock = _lock(path)  # the other one's, and still theirs
    assert sorted(p.name for p in tmp_path.iterdir()) == [path.name, lock.name, lock.name + "-gone"]


def test_every_other_value_and_the_files_mode_stay(tmp_path):
    """Half of an emoji is how a cut-off prompt ends in Claude's own history."""
    text = '{"id":12345678901234567890,"name":"J\u00fcrgen","cut":"\\ud83d","deep":{"b":[1,null,2.5]},"projects":null}'
    path = _file(tmp_path, TRUST, text)
    path.chmod(0o640)
    result = _bash(tmp_path, TRUST)
    assert json.loads(path.read_text()) == {**json.loads(text), **ENTERED[TRUST]}, result.stderr
    assert path.stat().st_mode & 0o777 == 0o640
    plain = _file(tmp_path, CONSENT, '{"name":"J\u00fcrgen"}')
    _bash(tmp_path, CONSENT)
    assert "J\u00fcrgen" in plain.read_text()  # a person reads this one


def test_a_linked_settings_file_stays_a_link(tmp_path):
    """As Claude does: it writes through the link, and locks the link's own name."""
    target = tmp_path / "dotfiles" / "settings.json"
    target.parent.mkdir()
    target.write_text('{"model":"opus"}')
    path = _file(tmp_path, CONSENT)
    path.symlink_to(target)
    _lock(path).touch()
    result = _bash(tmp_path, CONSENT)
    assert path.is_symlink(), result.stderr
    assert json.loads(target.read_text()) == {"model": "opus", **ENTERED[CONSENT]}
    assert _only(path) and _only(target)


def test_unreadable_settings_are_replaced_and_an_unreadable_claude_json_is_not(tmp_path):
    settings, config = _file(tmp_path, CONSENT, "{oops"), _file(tmp_path, TRUST, "[1]")
    _bash(tmp_path, CONSENT)
    result = _bash(tmp_path, TRUST)
    assert json.loads(settings.read_text()) == ENTERED[CONSENT]
    assert config.read_text() == "[1]"
    assert f"not entered in {config}: it does not hold a JSON object" in result.stderr


def test_a_folder_that_cannot_be_made_is_named_at_once(tmp_path):
    (tmp_path / ".claude").symlink_to(tmp_path / "nowhere")
    started = time.monotonic()
    result = _bash(tmp_path, CONSENT)
    assert time.monotonic() - started < 20
    assert result.returncode == 0
    assert f"not entered in {tmp_path}/.claude/settings.json: " in result.stderr


def test_without_python_the_start_says_that_nothing_was_entered(tmp_path):
    result = _bash(tmp_path, TRUST, CLAUDLOBBY_NATIVE_PYTHON="/nowhere/python3")
    assert result.returncode == 0
    assert "no Python" in result.stderr
    assert not (tmp_path / ".claude.json").exists()


def _from(source: str, first: str, last: str) -> str:
    start = source.index(first)
    return source[start:source.index("\n", source.index(last, start)) + 1]


def test_an_entry_that_goes_missing_during_the_start_is_entered_again_before_the_launch(tmp_path):
    """The start's own text: its first look, then from its launch command through
    the launch. The plugin command between them saves Claude's files the way a
    Claude without a lock did, from an old copy."""
    source = START_BOT.read_text()
    bot, home = tmp_path / "bot", tmp_path / "home"
    bot.mkdir()
    claude = tmp_path / "claude"
    _write_exec(claude, '#!/bin/bash\n[ "$1" = plugin ] || exit 0\n'
                        'cp "$HOME/.claude.json" "$SEEN"; echo \'{"theme":"dark"}\' > "$HOME/.claude.json"\n')
    (home / ".claude/plugins").mkdir(parents=True)
    (home / ".claude/plugins/installed_plugins.json").write_text(
        '{"version":2,"plugins":{"a@M":[{"scope":"user","installPath":"/x","version":"1"}]}}')
    text = (_from(source, 'cd "$BOT_DIR"', 'seed_claude_profile "$BOT_DIR"')
            + _from(source[source.index("\nCLAUDE_CMD="):].split("\n", 2)[2], "", 'bot_session_spawn "$TMUX_SOCKET"'))
    seen, launched = tmp_path / "seen", tmp_path / "launched"
    result = _bash(home, 'set -Eeuo pipefail; bot_session_spawn() { cp "$HOME/.claude.json" "$LAUNCHED"; }\n' + text,
                   BOT_DIR=bot, CLAUDE=claude, CLAUDE_CMD="claude", SEEN=seen, LAUNCHED=launched,
                   FLEET_PLUGINS_REQUIRED="a@M", BOOT_PLUGIN_UPDATE_ONCE="0", _sb_plugin_startup_policy="manage",
                   TMUX_SOCKET="s", TMUX_SESSION="w")
    entry = {str(bot): ENTERED[TRUST]["projects"][BOT]}
    assert json.loads(seen.read_text())["projects"] == entry, result.stderr
    assert json.loads(launched.read_text()) == {"theme": "dark", "projects": entry}
    assert (bot / "logs/startup.log").read_text().count(f"PROFILE {bot} as trusted: entered in") == 2
    assert json.loads((home / ".claude/settings.json").read_text()) == ENTERED[CONSENT]
