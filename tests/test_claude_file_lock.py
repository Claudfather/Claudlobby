"""A start enters its answers in Claude's own files under Claude's own lock.

Claude locks .claude.json and settings.json with a FOLDER named FILE.lock: made
to take the lock, removed to give it back, taken over once older than 10 s
(measured on 2.1.358). start-bot.sh used to lock a plain file of that name and
leave it there, and from then on Claude could not make its folder and saved
without a lock, so two Claudes could overwrite each other's saves. With that file
there, a bot's trusted folder went missing, and the bot waited at "Trust this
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

from claudlobby.config_evidence import account_after_start
from claudlobby.config_plan import path_state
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


@pytest.mark.parametrize("text,mode", [
    (None, None), ("", 0o644), ("{}", 0o640), ('{"theme":"dark","permissions":{"allow":["Bash(ls)"]}}\n', 0o600),
    ('{"note": "\u00fc \U0001f642", "skipAutoPermissionPrompt": false}', 0o644),
    ('{"skipDangerousModePermissionPrompt": true, "n": 1.50}', 0o644),
    (json.dumps(ENTERED[CONSENT]), 0o644), ('{"a": 1, "skipDangerousModePermissionPrompt":true, "skipAutoPermissionPrompt":true}', 0o600),
])
@pytest.mark.parametrize("linked", [False, True])
def test_a_publication_foresees_what_a_start_enters_in_the_account(tmp_path, text, mode, linked):
    """Byte for byte: a computer is published before its first bot starts, and compared with this ever after."""
    path = _file(tmp_path, CONSENT)
    if linked:
        path.symlink_to(tmp_path / "kept.json")
    if text is not None:
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
    before = path_state(path, source=True)
    foreseen = account_after_start(before, path.read_bytes() if text is not None else None)
    assert _bash(tmp_path, CONSENT).returncode == 0
    after = path_state(path, source=True)
    assert (foreseen or before) == after
    assert (foreseen is None) == (before == after)
    assert account_after_start(after, path.read_bytes()) is None, "and the next start changes nothing"


@pytest.mark.parametrize("text", ['["a list"]', "not json", '{"n": NaN}'])
def test_a_publication_foresees_nothing_for_settings_that_it_cannot_read(tmp_path, text):
    path = _file(tmp_path, CONSENT, text)
    assert account_after_start(path_state(path, source=True), path.read_bytes()) is None


@both
def test_a_lock_that_stays_held_leaves_the_file_alone_and_the_start_says_so(tmp_path, seed):
    path = _file(tmp_path, seed, '{"theme":"dark"}')
    _lock(path).mkdir()
    result = _bash(tmp_path, seed, WITH_LOCK_WAIT_S="0.3")
    assert result.returncode == 0  # never fatal
    assert path.read_text() == '{"theme":"dark"}'
    assert f"not entered in {path}: {_lock(path)} was held for 0.3 s" in result.stderr
    assert _lock(path).is_dir()


@pytest.mark.parametrize("held_by", ["claude", "earlier-version"])
def test_a_held_lock_is_no_reason_to_wait_when_the_entry_is_there(tmp_path, held_by):
    path = _file(tmp_path, TRUST, json.dumps(ENTERED[TRUST]))
    if held_by == "claude":
        _lock(path).mkdir()
        result = _bash(tmp_path, TRUST)
    else:
        with _lock(path).open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = _bash(tmp_path, TRUST)
    assert (result.returncode, result.stderr) == (0, "")
    assert _lock(path).exists()


@pytest.mark.parametrize("wait", ["nan", "inf", "soon"])
def test_a_wait_that_is_no_time_is_named_and_waits_for_nothing(tmp_path, wait):
    path = _file(tmp_path, TRUST, "{}")
    _lock(path).mkdir()
    result = _bash(tmp_path, TRUST, WITH_LOCK_WAIT_S=wait)
    assert result.returncode == 0 and f"not entered in {path}: " in result.stderr and wait in result.stderr


@both
def test_a_lock_that_a_dead_claude_left_is_taken_over_after_ten_seconds(tmp_path, seed):
    path = _file(tmp_path, seed, "{}")
    _lock(path).mkdir()
    then = time.time() - 11
    os.utime(_lock(path), (then, then))
    result = _bash(tmp_path, seed, WITH_LOCK_WAIT_S="0")
    assert json.loads(path.read_text()) == ENTERED[seed], result.stderr
    assert _only(path)


def test_a_lock_that_is_not_ten_seconds_old_is_somebodys(tmp_path):
    path = _file(tmp_path, TRUST, "{}")
    _lock(path).mkdir()
    then = time.time() - 7
    os.utime(_lock(path), (then, then))
    result = _bash(tmp_path, TRUST, WITH_LOCK_WAIT_S="0.3")
    assert "was held for 0.3 s" in result.stderr
    assert (path.read_text(), _lock(path).is_dir()) == ("{}", True)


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
                               env=constructed_env(HOME=tmp_path), stderr=subprocess.PIPE, text=True) for bot in bots]
    said = "".join(start.communicate(timeout=60)[1] for start in starts)
    assert [start.returncode for start in starts] == [0] * len(bots), said
    saved = json.loads(path.read_text())
    assert saved["theme"] == "dark"
    assert sorted(saved["projects"]) == bots, said
    assert _only(path)


def _merge_with(path: Path, meddler: str, *more: str) -> subprocess.CompletedProcess:
    """The script's own merge of {"a": 1}, with another process coming in between:
    a step of it is replaced, since no timing would hit the moment."""
    text = (LIB / "lib-common.sh").read_text().split("<<'PYMERGE'\n", 1)[1].split("\nPYMERGE\n", 1)[0]
    before = f"import os, tempfile\npath, lock = {str(path)!r}, {str(_lock(path))!r}\n{meddler}\n"
    return subprocess.run(["python3", "-I", "-S", "-", "now", "1", "x", str(path), '{"a":1}', *more],
                          input=before + text, capture_output=True, text=True, timeout=60)


FASTER = {
    "it made the earlier version's file its lock": """import time
real, nap = os.open, time.sleep
def opens(name, *how):
    if name == lock:
        os.open = real
        os.unlink(lock)
        os.mkdir(lock)
    return real(name, *how)
def saves(seconds):
    time.sleep = nap
    open(path, "w").write('{"saved":true}')
    os.rmdir(lock)
os.open, time.sleep = opens, saves""",
    "it is just removing the earlier version's file": """real = os.lstat
def lstat(name):
    if name != lock:
        return real(name)
    os.lstat = real
    fd = os.open(name, os.O_RDONLY)
    os.unlink(name)
    open(path, "w").write('{"saved":true}')
    return os.fstat(fd)
os.lstat = lstat""",
    "it took a dead Claude's lock away, and an earlier version made its file": """real = os.rmdir
os.unlink(lock)
os.mkdir(lock)
os.utime(lock, (0, 0))
def rmdir(name):
    os.rmdir = real
    real(name)
    open(name, "w").close()
    open(path, "w").write('{"saved":true}')
    real(name)
os.rmdir = rmdir""",
}


@pytest.mark.parametrize("faster", FASTER.values(), ids=FASTER)
def test_a_start_that_was_not_the_fastest_looks_again(tmp_path, faster):
    """What stood in the lock's place at the look is gone at the next step, and another kind of thing can be there."""
    path = _file(tmp_path, TRUST, "{}")
    _lock(path).touch()
    result = _merge_with(path, faster)
    assert json.loads(path.read_text()) == {"saved": True, "a": 1}, result.stderr
    assert _only(path)


def test_a_file_that_comes_back_each_time_ends_the_looks(tmp_path):
    path = _file(tmp_path, TRUST, "{}")
    _lock(path).touch()
    result = _merge_with(path, """real = os.unlink
def unlink(name):
    real(name)
    open(name, "w").close()
os.unlink = unlink""")
    assert f"{_lock(path)} was held for 1 s" in result.stderr
    assert path.read_text() == "{}"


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


@pytest.mark.parametrize("step", ["os.lstat", "os.open", "fcntl.flock"])
def test_a_file_that_came_in_place_of_the_earlier_versions_stays(tmp_path, step):
    """Whenever it came: while the start looked, before it opened what it had seen, or after that."""
    path = _file(tmp_path, TRUST, "{}")
    _lock(path).touch()
    result = _merge_with(path, f"""import fcntl
fcntl_flock, real = fcntl.flock, {step}
def meets(what, *how):
    if what != lock and real is not fcntl_flock:
        return real(what, *how)
    {step} = real
    seen = os.open(lock, os.O_RDONLY)
    os.unlink(lock)
    open(lock, "w").write("another one")
    return os.fstat(seen) if real is os.lstat else real(what, *how)
{step} = meets""")
    assert "is in the way of Claude's lock" in result.stderr
    assert (path.read_text(), _lock(path).read_text()) == ("{}", "another one")


def test_a_dead_claudes_lock_that_somebody_else_takes_over_first_is_theirs(tmp_path):
    """They took it over while this start read the file."""
    path = _file(tmp_path, TRUST, "{}")
    lock = _lock(path)
    lock.mkdir()
    then = time.time() - 11
    os.utime(lock, (then, then))
    result = _merge_with(path, """import json
real = json.loads
def loads(text):
    if text == "{}" and not os.path.exists(lock + "-gone"):
        os.rename(lock, lock + "-gone")
        os.mkdir(lock)
    return real(text)
json.loads = loads""")
    assert f"{lock} was held for 1 s" in result.stderr
    assert (path.read_text(), lock.is_dir()) == ("{}", True)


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
    lock = _lock(path)  # the other one's, still theirs, and waited for
    assert f"{lock} was held for 1 s" in result.stderr
    assert path.read_text() == "{}"
    assert sorted(p.name for p in tmp_path.iterdir()) == [path.name, lock.name, lock.name + "-gone"]


def test_a_write_that_fails_leaves_the_file_and_no_unfinished_copy(tmp_path):
    path = _file(tmp_path, TRUST, "{}")
    result = _merge_with(path, """def full(*args):
    raise OSError(28, "No space left on device")
os.replace = full""")
    assert result.returncode == 1 and "No space left on device" in result.stderr
    assert path.read_text() == "{}" and _only(path)


def test_a_lock_that_is_lost_each_time_ends_the_tries(tmp_path):
    path = _file(tmp_path, TRUST, "{}")
    result = _merge_with(path, """real = tempfile.mkstemp
def mkstemp(**kw):
    os.rmdir(lock)
    return real(**kw)
tempfile.mkstemp = mkstemp""")
    assert f"somebody else took {_lock(path)} over each time" in result.stderr
    assert path.read_text() == "{}" and _only(path)


def test_a_copy_that_cannot_be_kept_leaves_the_settings_and_no_empty_copy(tmp_path):
    path = _file(tmp_path, CONSENT, "{oops")
    result = _merge_with(path, """real = os.fdopen
def fdopen(fd, mode):
    file, name = real(fd, mode), os.path.dirname(path)
    if any(".unreadable-" in entry for entry in os.listdir(name)):
        file.close()  # as a full disk: the write fails
    return file
os.fdopen = fdopen""", "replace-unreadable")
    assert result.returncode == 1
    assert path.read_text() == "{oops" and _only(path)


def test_every_other_value_and_the_files_mode_stay(tmp_path):
    """Half of an emoji is how a cut-off prompt ends in Claude's own history."""
    text = '{"id":12345678901234567890,"name":"J\u00fcrgen","cut":"\\ud83d","deep":{"b":[1,null,2.5]},"projects":null}'
    path = _file(tmp_path, TRUST, text)
    path.chmod(0o640)
    before = path.stat().st_ino
    result = _bash(tmp_path, TRUST)
    assert json.loads(path.read_text()) == {**json.loads(text), **ENTERED[TRUST]}, result.stderr
    assert path.stat().st_mode & 0o777 == 0o640
    assert path.stat().st_ino != before  # put in place in one step: a kill never leaves half a file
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


def test_unreadable_settings_are_replaced_with_a_copy_kept_and_an_unreadable_claude_json_is_not(tmp_path):
    settings, config = _file(tmp_path, CONSENT, '{"model":"opus",}'), _file(tmp_path, TRUST, "[1]")
    result = _bash(tmp_path, CONSENT)
    assert json.loads(settings.read_text()) == ENTERED[CONSENT]
    (kept,) = settings.parent.glob("settings.json.unreadable-*")
    assert kept.read_text() == '{"model":"opus",}' and f"what it held is in {kept}" in result.stderr
    assert kept.stat().st_mode & 0o777 == 0o600
    result = _bash(tmp_path, TRUST)
    assert config.read_text() == "[1]"
    assert f"not entered in {config}: it does not hold a JSON object" in result.stderr


@both
@pytest.mark.parametrize("raw", [b'{"model":"opus","by":"J\xfcrgen"}', b'\xef\xbb\xbf{"model":"opus"}'],
                         ids=["not-utf-8", "byte-order-mark"])
def test_a_file_in_another_encoding_keeps_its_values(tmp_path, seed, raw):
    """Claude reads and saves such a file too."""
    path = _file(tmp_path, seed)
    path.write_bytes(raw)
    result = _bash(tmp_path, seed)
    saved = json.loads(path.read_text())
    assert saved.pop("by", "J\ufffdrgen") == "J\ufffdrgen"
    assert saved == {"model": "opus", **ENTERED[seed]}, result.stderr
    assert _only(path)


def test_the_folder_is_entered_as_claude_names_it(tmp_path):
    """Under the name on disk, with every link in its path resolved: Claude finds no other entry (measured on
    2.1.358). A Mac opens the folder under another spelling too, where Linux has no such folder."""
    (tmp_path / "Real/Bot").mkdir(parents=True)
    (tmp_path / "link").symlink_to("Real")
    typed = [name for name in ("link/Bot", "Real/Bot", "real/bot") if (tmp_path / name).exists()]
    for name in typed:
        path = _file(tmp_path, TRUST, "{}")
        result = _bash(tmp_path, f'seed_workspace_trust "{tmp_path}/{name}"')
        assert list(json.loads(path.read_text())["projects"]) == [f"{os.path.realpath(tmp_path)}/Real/Bot"], result.stderr


def test_a_linked_claude_json_is_named_and_is_no_script_error(tmp_path):
    (tmp_path / "elsewhere").write_text("{}")
    (tmp_path / ".claude.json").symlink_to(tmp_path / "elsewhere")
    result = _bash(tmp_path, f'set -Eeuo pipefail; emit_script_error() {{ echo "$*" >> "$HOME/errors"; }}; '
                             f'install_error_trap /bots/alpha; {TRUST}')
    assert result.returncode == 0 and "not seeded for /bots/alpha" in result.stderr
    assert not (tmp_path / "errors").exists()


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
    # Follow the Claude branch through the second seed, then the common spawn.
    after_command = source[source.index("\nCLAUDE_CMD="):].split("\n", 2)[2]
    spawn = 'bot_session_spawn "$TMUX_SOCKET"'
    text = (_from(source, '\ncd "$BOT_DIR"', 'seed_claude_profile "$BOT_DIR"')
            + _from(after_command, "", '_session_command="$CLAUDE_CMD"')
            + _from(after_command, spawn, spawn))
    seen, launched = tmp_path / "seen", tmp_path / "launched"
    result = _bash(home, 'set -Eeuo pipefail; bot_session_spawn() { cp "$HOME/.claude.json" "$LAUNCHED"; }\n' + text,
                   BOT_DIR=bot, CLAUDE=claude, CLAUDE_CMD="claude", SEEN=seen, LAUNCHED=launched,
                   FLEET_PLUGINS_REQUIRED="a@M", BOOT_PLUGIN_UPDATE_ONCE="0", _sb_plugin_startup_policy="manage",
                   TMUX_SOCKET="s", TMUX_SESSION="w")
    entry = {os.path.realpath(bot): ENTERED[TRUST]["projects"][BOT]}
    assert json.loads(seen.read_text())["projects"] == entry, result.stderr
    assert json.loads(launched.read_text()) == {"theme": "dark", "projects": entry}
    assert (bot / "logs/startup.log").read_text().count(f"PROFILE {os.path.realpath(bot)} as trusted: entered in") == 2
    assert json.loads((home / ".claude/settings.json").read_text()) == ENTERED[CONSENT]


def test_a_start_whose_log_cannot_be_opened_enters_its_answers_all_the_same(tmp_path):
    bot, home = tmp_path / "bot", tmp_path / "home"
    (bot / "logs/startup.log").mkdir(parents=True)
    home.mkdir()
    looks = [line for line in START_BOT.read_text().splitlines() if line.startswith("seed_claude_profile ")]
    assert len(looks) == 2
    for look in looks:
        (home / ".claude.json").unlink(missing_ok=True)
        result = _bash(home, f"set -Eeuo pipefail; {look}", BOT_DIR=bot)
        assert result.returncode == 0, result.stderr
        assert list(json.loads((home / ".claude.json").read_text())["projects"]) == [os.path.realpath(bot)]
