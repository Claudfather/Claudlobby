"""The one writer of .env files (claudlobby/dotenv.py), against documentation/env-file-grammar.md.

Every key here is made up. A failed comparison never prints one: these values protect nothing.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import random
import re
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from claudlobby import boot, composer, context, dotenv
from claudlobby.command_result import CommandFailure
from claudlobby.dotenv import read, remove_key, set_key, set_key_file
from claudlobby.known_values import HEADLESS_TRIM_VARS
from tests.conftest import constructed_env

REPO = Path(__file__).resolve().parent.parent
PACKAGE = REPO / "claudlobby"
SCRIPTS = PACKAGE / "_runtime_scripts"
LIB_COMMON = SCRIPTS / "lib-common.sh"

OLD = "fake-old-key"
NEW = "fake-new-key"
SAVED = f"export KEY='{NEW}'\n".encode()
#: The four characters a shell parser may refuse outside the written form.
SHELL_CHARACTERS = {"substitution": "$(touch pwned)", "backtick": "`touch pwned`", "pipe": "|tee pwned", "semicolon": ";touch pwned"}


def _env(tmp_path: Path, content: bytes | str = f"export KEY='{OLD}'\n") -> Path:
    path = tmp_path / ".env"
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    path.chmod(0o600)
    return path


def _names(folder: Path) -> list[str]:
    return sorted(item.name for item in folder.iterdir())


def _refusal(call, *args, **kwargs) -> str:
    with pytest.raises(CommandFailure) as caught:
        call(*args, **kwargs)
    return f"{caught.value} {caught.value.error.hint}"


# --- what a change touches ---------------------------------------------------

ODD = b"# KEY=not this one\n\n  indented words\nKEY_TWO=2\nMY_KEY=3\n# export KEY=<value>\nLATIN=caf\xe9\nNEL=a\xc2\x85b\r\n"


@pytest.mark.parametrize("old", [
    b"export KEY='fake-old-key'\n", b"KEY=fake-old-key\n", b'  export  KEY = "fake old key"\n', b"KEY=fake$old`key;\n",
    b"KEY=\n", b"KEY=fake-old-key # rotated in March\n", b"KEY=fake-old-key\r\n",
], ids=["written", "no-export", "spaced", "shell-characters", "empty", "comment", "carriage-return"])
def test_a_key_is_replaced_in_place_and_no_other_byte_changes(tmp_path, old):
    env = _env(tmp_path, b"FIRST=1\n" + old + ODD + b"LAST=no newline")
    set_key(env, "KEY", NEW)
    assert env.read_bytes() == b"FIRST=1\n" + SAVED + ODD + b"LAST=no newline"
    remove_key(env, "KEY")
    assert env.read_bytes() == b"FIRST=1\n" + ODD + b"LAST=no newline"


def test_duplicate_lines_become_one_where_the_first_was(tmp_path):
    env = _env(tmp_path, b"KEY=a\nB=2\nexport KEY=b\nC=3\nKEY='c'")
    set_key(env, "KEY", NEW)
    assert env.read_bytes() == SAVED + b"B=2\nC=3\n"
    env.write_bytes(b"KEY=a\nB=2\nexport KEY=b")
    remove_key(env, "KEY")
    assert env.read_bytes() == b"B=2\n"


@pytest.mark.parametrize("before", [None, b"", b"A=1\n", b"A=1", ODD], ids=["no-file", "empty", "newline", "no-newline", "odd"])
def test_a_new_key_goes_last_and_can_be_taken_out_again(tmp_path, before):
    env = tmp_path / ".env"
    if before is not None:
        env.write_bytes(before)
    set_key(env, "KEY", NEW)
    kept = before or b""
    kept += b"" if not kept or kept.endswith(b"\n") else b"\n"
    assert env.read_bytes() == kept + SAVED
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    remove_key(env, "KEY")
    assert env.read_bytes() == kept


def test_removing_what_is_not_there_changes_nothing(tmp_path):
    env = _env(tmp_path, ODD)
    node = env.stat()
    remove_key(env, "KEY")
    assert env.read_bytes() == ODD and env.stat().st_ino == node.st_ino
    remove_key(tmp_path / "absent.env", "KEY")
    assert not (tmp_path / "absent.env").exists()


def test_saving_the_same_key_again_only_makes_the_file_private(tmp_path):
    env = _env(tmp_path, SAVED)
    env.chmod(0o644)
    node = env.stat()
    set_key(env, "KEY", NEW)
    assert env.read_bytes() == SAVED
    assert env.stat().st_ino == node.st_ino and stat.S_IMODE(env.stat().st_mode) == 0o600


@pytest.mark.parametrize("line, says", [
    ("export KEY=fake-old-key OTHER=b\n", "line 2 of"), ("KEY=fake-old-key; OTHER=b\n", "something else"),
    ("KEY='fake-old\nkey'\n", "does not end on that line"), ("KEY=fake-old-key\\\nmore\n", "does not end on that line"),
], ids=["two-names", "two-commands", "open-quote", "continued"])
def test_a_line_that_carries_more_than_the_key_is_left_alone(tmp_path, line, says):
    env = _env(tmp_path, "A=1\n" + line)
    for call in (lambda **k: set_key(env, "KEY", NEW, **k), lambda **k: remove_key(env, "KEY", **k)):
        for only in (True, False):
            message = _refusal(call, check_only=only)
            assert says in message and "OTHER" not in message and "fake" not in message
    assert env.read_text() == "A=1\n" + line


# --- what is refused ---------------------------------------------------------


@pytest.mark.parametrize("value, says", [
    ("fake'secret", "single quote"), ("fake\nsecret", "printable"), ("fake\tsecret", "printable"),
    ("fakes\xe9cret", "printable"), ("fake\x7fsecret", "printable"), ("fake\0secret", "printable"),
], ids=["quote", "newline", "tab", "accent", "delete", "nul"])
def test_a_value_outside_the_grammar_is_refused_without_being_shown(tmp_path, value, says):
    env = _env(tmp_path)
    before = env.read_bytes()
    for only in (True, False):
        message = _refusal(set_key, env, "KEY", value, check_only=only)
        assert says in message and "KEY" in message
        assert "fake" not in message and "cret" not in message
    assert env.read_bytes() == before and _names(tmp_path) == [".env"]


@pytest.mark.parametrize("name", ["", "my_key", "9KEY", "MY-KEY", "KEY\n", "FOO;ls", "8888888:AAAAAAAAAAAAAAAAAAAA"],
                         ids=["empty", "lowercase", "digit", "hyphen", "newline", "semicolon", "a-token"])
def test_a_name_outside_the_grammar_is_refused_without_being_repeated(tmp_path, name):
    env = _env(tmp_path)
    for call in ((set_key, env, name, NEW), (remove_key, env, name), (set_key_file, tmp_path, "crew", name, b"x")):
        message = _refusal(*call)
        assert "capital letters" in message and (not name.strip() or name.strip() not in message)
    assert _names(tmp_path) == [".env"]


def test_a_reserved_name_is_refused_and_can_be_removed(tmp_path):
    env = _env(tmp_path, "PATH=/nowhere\nKEY=1\n")
    for name in ("PATH", "HOME", "UID", "BOT_DIR", "FLEET_ROOT", "PROJECT_TIER_SHOP", "BRIEFING_SECTIONS_AM"):
        assert name in _refusal(set_key, env, name, "x", check_only=True)
        assert name in _refusal(set_key, env, name, "x")
    assert env.read_text() == "PATH=/nowhere\nKEY=1\n"
    remove_key(env, "PATH")
    assert env.read_text() == "KEY=1\n"


def test_every_name_bot_conf_sets_is_reserved():
    """Read from the code that writes bot.conf, so a name added there and not here fails."""
    code = "\n".join(line for owner in (composer.compose_bot_conf, boot.bot_conf_lines)
                     for line in inspect.getsource(owner).splitlines() if not line.lstrip().startswith("#"))
    names = set(re.findall(r"""["'](?:export )?([A-Z][A-Z0-9_]*)=""", code)) | set(HEADLESS_TRIM_VARS)
    names |= set(re.findall(r'"([A-Z][A-Z0-9_]+)"', inspect.getsource(context.native_environment)))
    # bot.conf only repeats what a .env file says about these two.
    names -= {"PLANE_EMIT_DISABLED", "SESSION_RESUME_COMMAND"}
    assert len(names) > 50 and {"BOT_DIR", "FLEET_NAME", "MCP_TIMEOUT", "CLAUDLOBBY_CLI"} <= names  # the read works
    assert not {name for name in names if dotenv.name_refusal(name) is None}
    made = set(re.findall(r"([A-Z_]+_)\{", code))
    assert {"PROJECT_TIER_", "PROJECT_REPOS_", "BRIEFING_SECTIONS_", "MODEL_STRATEGY_"} <= made
    assert not {prefix for prefix in made if dotenv.name_refusal(prefix + "X") is None}


def test_the_librarys_own_key_names_are_not_reserved():
    names = {name for source in (REPO / "library" / "mcp").glob("*.json")
             for name in re.findall(r"\$\{([A-Z][A-Z0-9_]*)", source.read_text())}
    names -= {"FLEET_ROOT", "CLAUDLOBBY_ROOT", "BOT_DIR", "HOME"}  # places, not keys
    assert "GITHUB_PAT" in names
    assert not {name for name in names | {"CLAUDE_CODE_OAUTH_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN_WORKER"}
                if dotenv.name_refusal(name)}


@pytest.mark.parametrize("only", [True, False], ids=["check-only", "for-real"])
def test_a_file_the_writer_may_not_replace_is_refused_and_untouched(tmp_path, monkeypatch, only):
    target = _env(tmp_path)
    folder = tmp_path / "bot"
    folder.mkdir()
    env = folder / ".env"
    env.symlink_to(target)
    message = _refusal(set_key, env, "KEY", NEW, check_only=only)
    assert f"{env} is a symlink to {target.resolve()}; left unchanged" in message
    assert f"make the change in {target.resolve()} yourself, or replace the link" in message
    assert env.is_symlink() and target.read_text() == f"export KEY='{OLD}'\n"
    env.unlink()
    os.link(target, env)
    assert "hard link" in (message := _refusal(set_key, env, "KEY", NEW, check_only=only)) and "a file of its own" in message
    assert env.samefile(target) and target.read_text() == f"export KEY='{OLD}'\n"
    env.unlink()
    env.mkdir()
    assert "not a regular file" in _refusal(set_key, env, "KEY", NEW, check_only=only)
    env.rmdir()
    assert "missing" in _refusal(set_key, folder / "gone" / ".env", "KEY", NEW, check_only=only)
    assert _names(folder) == []
    with monkeypatch.context() as patched:
        patched.setattr(os, "geteuid", lambda: os.getuid() + 1)
        assert "another account" in _refusal(set_key, target, "KEY", NEW, check_only=only)
    assert target.read_text() == f"export KEY='{OLD}'\n"


def test_check_only_passes_and_changes_nothing(tmp_path):
    env = _env(tmp_path, "KEY=old\n")
    env.chmod(0o644)
    before = env.stat()
    set_key(env, "KEY", NEW, check_only=True)
    remove_key(env, "KEY", check_only=True)
    set_key(tmp_path / "new.env", "KEY", NEW, check_only=True)
    after = env.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_ctime_ns) == (before.st_ino, before.st_mtime_ns, before.st_ctime_ns)
    assert _names(tmp_path) == [".env"]


def test_the_last_check_runs_right_before_the_rename_and_can_stop_it(tmp_path):
    env = _env(tmp_path)
    seen = []

    def stop():
        copy, = tmp_path.glob(".env.tmp-*")
        assert copy.read_bytes() == SAVED and stat.S_IMODE(copy.stat().st_mode) == 0o600
        assert env.read_text() == f"export KEY='{OLD}'\n"
        assert subprocess.run([sys.executable, "-c", TRY_LOCK, str(tmp_path / ".env.lock")]).returncode == 7  # held
        seen.append("ran")
        raise PermissionError("not today")

    before = env.stat()
    with pytest.raises(PermissionError, match="not today"):
        set_key(env, "KEY", NEW, last_check=stop)
    assert seen == ["ran"] and env.read_text() == f"export KEY='{OLD}'\n"
    assert (env.stat().st_ino, env.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert _names(tmp_path) == [".env", ".env.lock"]
    set_key(env, "KEY", NEW, last_check=lambda: seen.append("passed"))
    assert seen == ["ran", "passed"] and env.read_bytes() == SAVED


def test_the_last_check_also_runs_when_the_line_is_already_there_and_never_in_a_check_only_call(tmp_path):
    env = _env(tmp_path, SAVED)

    def stop():
        raise PermissionError("not today")

    set_key(env, "KEY", NEW, check_only=True, last_check=stop)
    with pytest.raises(PermissionError):
        set_key(env, "KEY", NEW, last_check=stop)


def _edited(env):
    with env.open("ab") as stream:
        stream.write(b"MINE=1\n")


def _replaced(env):
    copy = env.with_name("mine")
    copy.write_text("MINE=1\n")
    copy.replace(env)


def _linked(env):
    env.rename(env.with_name("real"))
    env.symlink_to("real")


@pytest.mark.parametrize("change, says", [
    (_edited, "changed while it was being updated; nothing was saved run the command again"),
    (_replaced, "changed while it was being updated"), (Path.unlink, "changed while it was being updated"),
    (_linked, "is a symlink to"), (lambda env: os.link(env, env.with_name("second")), "hard link"),
], ids=["edited", "replaced", "deleted", "symlink", "hard-link"])
def test_a_file_that_changes_after_it_was_read_is_refused(tmp_path, change, says):
    """An editor saves the file between the writer's read and its rename."""
    env = _env(tmp_path)
    found = {}

    def save():
        change(env)
        found.update({name: (tmp_path / name).read_bytes() for name in _names(tmp_path) if ".tmp-" not in name})

    assert says in _refusal(set_key, env, "KEY", NEW, last_check=save)
    assert {name: (tmp_path / name).read_bytes() for name in _names(tmp_path)} == found
    assert env.is_symlink() == (change is _linked)


TRY_LOCK = """
import fcntl, sys
with open(sys.argv[1], "r+") as lock:
    try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: sys.exit(7)
"""


# --- one step ----------------------------------------------------------------


def _fail_write(monkeypatch):
    real = os.fdopen

    class Full:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stream.close()

        def write(self, content):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fdopen", lambda fd, *a, **k: Full(real(fd, *a, **k)))


def _fail_sync(monkeypatch):
    def fsync(fd):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, "fsync", fsync)


def _fail_read_back(monkeypatch):
    real = os.fsync

    def fsync(fd):
        real(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.pwrite(fd, b"X", 0)  # the disk holds something else than what was written

    monkeypatch.setattr(os, "fsync", fsync)


def _fail_rename(monkeypatch):
    def replace(source, target):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(os, "replace", replace)


@pytest.mark.parametrize("fail", [_fail_write, _fail_sync, _fail_read_back, _fail_rename],
                         ids=["write", "sync", "read-back", "rename"])
def test_a_failed_replacement_leaves_the_old_key_and_nothing_else(tmp_path, monkeypatch, fail):
    env = _env(tmp_path, f"A=1\nexport KEY='{OLD}'\n")
    before = env.stat()
    with monkeypatch.context() as patched:
        fail(patched)
        with pytest.raises(OSError) as caught:
            set_key(env, "KEY", NEW)
    assert NEW not in str(caught.value) and OLD not in str(caught.value)
    assert env.read_text() == f"A=1\nexport KEY='{OLD}'\n"
    assert (env.stat().st_ino, env.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert _names(tmp_path) == [".env", ".env.lock"]
    assert (tmp_path / ".env.lock").read_bytes() == b""
    set_key(env, "KEY", NEW)  # and the next try works
    assert read(env) == {"A": "1", "KEY": NEW}


def _child(code: str, *args) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code, *map(str, args)], cwd=REPO,
                            env=constructed_env(PYTHONPATH=REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_a_writer_killed_before_the_rename_leaves_the_old_file_whole(tmp_path):
    env = _env(tmp_path)
    child = _child("""
import os, signal, sys
from pathlib import Path
from claudlobby.dotenv import set_key
os.replace = lambda *a: os.kill(os.getpid(), signal.SIGKILL)
set_key(Path(sys.argv[1]), "KEY", "fake-killed-key")
""", env)
    _, errors = child.communicate(timeout=60)
    assert child.returncode == -signal.SIGKILL, errors
    assert env.read_text() == f"export KEY='{OLD}'\n"
    leftover, = tmp_path.glob(".env.tmp-*")
    assert stat.S_IMODE(leftover.stat().st_mode) == 0o600
    set_key(env, "KEY", NEW)  # the dead writer's lock is free, and its leftover goes
    assert env.read_bytes() == SAVED
    assert _names(tmp_path) == [".env", ".env.lock"]


def test_writers_at_once_all_land(tmp_path):
    env = _env(tmp_path, "# kept\nKEY=old\n")
    children = [_child("""
import sys
from pathlib import Path
from claudlobby.dotenv import set_key
for turn in range(15):
    set_key(Path(sys.argv[1]), f"KEY_{sys.argv[2]}_{turn}", sys.argv[2])
    set_key(Path(sys.argv[1]), "KEY", sys.argv[2])
""", env, writer) for writer in range(4)]
    for child in children:
        _, errors = child.communicate(timeout=120)
        assert child.returncode == 0, errors
    saved = read(env)
    assert saved.pop("KEY") in {"0", "1", "2", "3"}
    assert saved == {f"KEY_{writer}_{turn}": str(writer) for writer in range(4) for turn in range(15)}
    assert env.read_text().startswith("# kept\nexport KEY='") and env.read_text().count("export KEY=") == 1


# --- every reader takes what was written -------------------------------------

DUMP = "import json, os, sys; json.dump(dict(os.environ), open(sys.argv[1], 'w'))"
SHELLS = [shell for shell in ("bash", "zsh", "dash") if shutil.which(shell)]


def _environment(tmp_path: Path, shell: str, script: str, *args, **env) -> dict[str, str]:
    """What a program started at the end of ``script`` finds in its environment."""
    out = tmp_path / f"{shell}.json"
    done = subprocess.run([shell, "-c", script + '\n"$PYTHON" -c "$DUMP" "$OUT"\n', "_", *map(str, args)], cwd=tmp_path,
                          env=constructed_env(PYTHON=sys.executable, DUMP=DUMP, OUT=out, **env),
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert "disallowed" not in done.stderr and "invalid" not in done.stderr
    return json.loads(out.read_text())


def test_every_value_in_the_grammar_reads_the_same_everywhere(tmp_path):
    letters = [chr(code) for code in range(0x20, 0x7F) if chr(code) != "'"]
    chance = random.Random(3401)
    values = ["", " ", "\\", '"', "#", "a # b", "~/x", "$HOME", "${HOME}", "!!", "=", "a=b", "export X=1", " both ends ",
              "".join(letters), *SHELL_CHARACTERS.values(), *letters]
    values += ["".join(chance.choices(letters, k=chance.randrange(1, 60))) for _ in range(60)]
    saved = {f"KEY_{number}": value for number, value in enumerate(values)}
    env = tmp_path / ".env"
    for name, value in saved.items():
        set_key(env, name, value)
    assert read(env) == saved
    readers = {"parse_env_file": _environment(tmp_path, "bash", f'set -euo pipefail\n. "{LIB_COMMON}"\nparse_env_file "$1"', env)}
    readers |= {shell: _environment(tmp_path, shell, 'set -e\n. "$1"', env) for shell in SHELLS}
    for reader, found in readers.items():
        assert {name: found.get(name) for name in saved} == saved, reader
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize("line", ["export KEY='a;b' # note", "export KEY=a;b", 'export KEY="a;b"', " export KEY='a;b'", "KEY='a;b'",
                                  "export key='a;b'", "export KEY='a;b' ", "export KEY='a''b;'", "export KEY='caf\u00e9;'"])
def test_only_the_exact_form_is_taken_as_text_by_the_launch(tmp_path, line):
    env = _env(tmp_path, line + "\n")
    done = subprocess.run(["bash", "-c", f'. "{LIB_COMMON}"; parse_env_file "$1"; printf "<%s>" "${{KEY-unset}}"', "_", str(env)],
                          env=constructed_env(), capture_output=True, text=True, timeout=60)
    assert done.stdout == "<unset>" and "disallowed shell syntax" in done.stderr


# --- the environment a bot gets ----------------------------------------------


def _start_bot_lines(first: str, last: str) -> str:
    lines = (SCRIPTS / "start-bot.sh").read_text().splitlines()
    start = lines.index(first)
    return "\n".join(lines[start:lines.index(last, start) + 1]) + "\n"


@pytest.mark.parametrize("shell", [shell for shell in SHELLS if shell != "dash"])  # the shells a session runs in
def test_a_saved_key_reaches_a_bot_through_every_level(tmp_path, shell):
    """From set_key to a program the bot's session starts, through the lines start-bot.sh itself runs."""
    home, root = tmp_path / "home", tmp_path / "root"
    fleet = root / "local" / "crew"
    bot = fleet / "runtime" / "bots" / "solo"
    bot.mkdir(parents=True)
    home.mkdir()
    (bot / "bot.conf").write_text(f"CLAUDLOBBY_ROOT='{root}'\nFLEET_ROOT='{fleet}'\nFLEET_NAME=crew\nBOT_DIR='{bot}'\n"
                                  "TELEGRAM_TOKEN_ENV_NAME=TELEGRAM_TOKEN_SOLO\n")
    levels = dict(zip((home, root, fleet, bot), SHELL_CHARACTERS.items()))
    keys = {}
    for folder, (character, text) in levels.items():
        keys[f"KEY_{character.upper()}"] = f"fake-{text}-key"
        set_key(folder / ".env", f"KEY_{character.upper()}", keys[f"KEY_{character.upper()}"])
        set_key(folder / ".env", "KEY_EVERYWHERE", f"{character}{text}")
    keys["KEY_EVERYWHERE"] = f"semicolon{SHELL_CHARACTERS['semicolon']}"  # the bot's own level wins
    keys["TELEGRAM_TOKEN_SOLO"] = "8888888:" + "".join(SHELL_CHARACTERS.values())
    set_key(fleet / ".env", "TELEGRAM_TOKEN_SOLO", keys["TELEGRAM_TOKEN_SOLO"])

    launch = 'set -euo pipefail\n. "$1"\nload_bot_conf "$2"\n' + _start_bot_lines("source_env_tiered", "source_env_tiered")
    launch += _start_bot_lines('BOT_ENV_FILE="$BOT_DIR/.tmux-env"', "TGTOKEOF")
    launcher = _environment(tmp_path, "bash", launch, LIB_COMMON, bot, HOME=home)
    session = _environment(tmp_path, shell, '. "$1"', bot / ".tmux-env", HOME=home)
    for found in (launcher, session):
        assert {name: found.get(name) for name in keys} == keys
    assert session["TELEGRAM_BOT_TOKEN"] == keys["TELEGRAM_TOKEN_SOLO"]
    assert not list(tmp_path.rglob("pwned"))


# --- keys that are files -----------------------------------------------------


def test_a_key_file_is_private_and_replaced_in_one_step(tmp_path, monkeypatch):
    body = b"-----BEGIN FAKE KEY-----\nit's \xff\n-----END FAKE KEY-----\n"
    old_umask = os.umask(0)
    try:
        path = set_key_file(tmp_path, "crew", "GITHUB_APP_KEY", body)
        mine = set_key_file(tmp_path, "crew", "GITHUB_APP_KEY", b"mine", bot="solo")
    finally:
        os.umask(old_umask)
    keys = tmp_path / "state" / "keys"
    assert path == keys / "crew" / "GITHUB_APP_KEY" and mine == keys / "crew" / "solo" / "GITHUB_APP_KEY"
    assert path.read_bytes() == body and mine.read_bytes() == b"mine"
    assert {stat.S_IMODE(folder.stat().st_mode) for folder in (keys, keys / "crew", keys / "crew" / "solo")} == {0o700}
    assert {stat.S_IMODE(saved.stat().st_mode) for saved in (path, mine)} == {0o600}
    with monkeypatch.context() as patched:
        _fail_rename(patched)
        with pytest.raises(OSError):
            set_key_file(tmp_path, "crew", "GITHUB_APP_KEY", b"next")
    assert path.read_bytes() == body and _names(path.parent) == ["GITHUB_APP_KEY", "solo"]
    (keys / "crew").chmod(0o755)
    set_key_file(tmp_path, "crew", "GITHUB_APP_KEY", b"next")
    assert path.read_bytes() == b"next" and stat.S_IMODE((keys / "crew").stat().st_mode) == 0o700


def test_a_key_file_never_leaves_its_folder(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    for fleet, bot in (("..", None), ("a/b", None), ("", None), ("crew", ".."), ("crew", "a/b")):
        assert "plain name" in _refusal(set_key_file, tmp_path, fleet, "KEY", b"x", bot=bot)
    (tmp_path / "state" / "keys").mkdir(parents=True)
    (tmp_path / "state" / "keys" / "crew").symlink_to(outside)
    assert "not a folder" in _refusal(set_key_file, tmp_path, "crew", "KEY", b"x")
    (outside / "target").write_text("kept")
    set_key_file(tmp_path, "other", "FIRST", b"x")
    (tmp_path / "state" / "keys" / "other" / "KEY").symlink_to(outside / "target")
    assert "symlink" in _refusal(set_key_file, tmp_path, "other", "KEY", b"x")
    assert _names(outside) == ["target"] and (outside / "target").read_text() == "kept"


# --- there is one writer -----------------------------------------------------


def _calls(function: ast.AST):
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            called = node.func
            yield (called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", "")), node


def _writes(function: ast.AST) -> bool:
    """Whether a function writes, makes or moves a file itself."""
    for name, call in _calls(function):
        text = ast.unparse(call)
        if name in {"write_text", "write_bytes", "touch", "link", "symlink", "symlink_to", "hardlink_to", "rename", "copy",
                    "copy2", "copyfile", "move", "mkstemp", "NamedTemporaryFile", "_write_config"}:
            return True
        if name == "replace" and (text.startswith("os.") or len(call.args) == 1 and not call.keywords):
            return True
        if name == "open" and re.search(r"O_WRONLY|O_RDWR|O_CREAT|O_APPEND|(?:, |\(|mode=)'[^']*[wax+][^']*'", text):
            return True
    return False


def _functions():
    for source in sorted(PACKAGE.rglob("*.py")):
        if "_resources" in source.parts:
            continue
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield f"{source.relative_to(PACKAGE).as_posix()}:{node.name}", node


def test_only_these_functions_write_a_env_file():
    """A function that changes a .env file calls the writer; nothing else names one and writes a file."""
    through, private, others = set(), set(), set()
    for where, function in _functions():
        names = {name for name, _ in _calls(function)}
        if names & {"set_key", "remove_key"} or "dotenv.edit(" in ast.unparse(function):
            through.add(where)
        if "_write_config" in names:
            private.add(where)
        texts = {node.value for node in ast.walk(function) if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        attributes = {node.attr for node in ast.walk(function) if isinstance(node, ast.Attribute)}
        if (any(re.search(r"(^|/)\.env$", text) for text in texts) or attributes & {"env_file"}) and _writes(function):
            others.add(where)
    assert through == {
        "commands/scaffolding.py:cmd_new_bot",         # bot create: a Telegram token
        "composer.py:_scaffold_env_merge",             # a render: the empty lines of missing keys
        "canary_fixture.py:_env_tiers",                # the canary's made-up keys
    }
    assert private == {
        "dotenv.py:edit", "dotenv.py:set_key_file",
        "commands/scaffolding.py:cmd_new_bot", "commands/setup.py:_copy_config", "commands/setup.py:_restore_config",  # fleet.yaml
    }
    assert others == {
        "commands/scaffolding.py:cmd_new_bot",         # writes fleet.yaml, and .env through set_key
        "canary_fixture.py:_env_tiers",                # makes an empty file, then set_key
        "commands/owner_setup_consent.py:prepare_directories",  # makes an empty private file for a new computer
        "plane/provider_signin.py:store_token",        # Claude's sign-in: adds its one line to a file that has none
    }


def test_no_script_writes_a_env_file():
    writes = re.compile(r"""(>>?|\btee\b(?: -a)?|\bsed -i\b.*|\bmv\b.*|\bcp\b.*)\s*"?[^"\s]*\.env"?(\s|;|$)""")
    assert writes.search('printf x >> "$ROOT/.env"')  # the search works
    found = [f"{script.name}: {line.strip()}" for folder in (SCRIPTS, REPO / "library") for script in sorted(folder.rglob("*.sh"))
             for line in script.read_text().splitlines() if not line.lstrip().startswith("#") and writes.search(line)]
    assert not found
