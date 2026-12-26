"""Which key a bot has, and whether an old one can go (#3401), on plain data: no fleet and no terminal. And the
reader under it, on real processes that this test starts. Every key is made up."""

from __future__ import annotations

import ctypes
from functools import partial
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import time
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from claudlobby import connector_changes, dotenv, session_environment
from claudlobby.commands import connector_keys
from claudlobby.connector_changes import (ANOTHER, NEW, NONE, OLD, OWN, SETTINGS, STOPPED, UNSEEN, KeyChange, KeyChanges, KeyFiles, Reader, Seen,
                                          _names_a_key, _processes, _told, named_in, start_files, what_it_has, written_in)
from claudlobby.env_tiers import Resolution
from claudlobby.key_checks import FleetCheck, KeyResult
from claudlobby.supervision_inventory import Adapter

KEY, OLD_KEY, NEW_KEY = "MADE_UP_KEY", "made-up-old-key-0001", "made-up-new-key-7q9z"
#: Old keys in the other forms a provider gives them. What stands before ``=`` or ``:`` looks like a variable's name.
FORMS = ("QWxhMADEb3BlUPsesOLDamZQ==", "madeupid7031:9secretOld5512", "madeUpOldKey4471Zx", "x9/made+up=old:key%22")
FLEET_FILE = Path("/home/example/fleet/.env")
ADAS_FILE = Path("/home/example/fleet/runtime/bots/ada/.env")


# --- the reader, on real processes ---------------------------------------------

#: What a started program does: it says a line, and then waits for one.
WAITS = "print(flush=True); input()"


@pytest.fixture(scope="module")
def claude(tmp_path_factory) -> str:
    """A program by that name: this interpreter, which reads a line and ends."""
    program = sys.executable
    if sys.platform == "darwin":  # a framework's `python3` starts another program, by another name
        path = ctypes.create_string_buffer(4096)
        ctypes.CDLL(None).proc_pidpath(os.getpid(), path, len(path))
        program = os.fsdecode(path.value)
    link = tmp_path_factory.mktemp("bin") / "claude"
    link.symlink_to(program)
    return str(link)


@pytest.fixture
def start():
    """Starts a program and hands it over once it has said its first line, so each one has to say one. When
    `Popen` returns, the system may not yet have given the program its name and its variables."""
    started = []

    def run(*command, **variables):
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={
            "PATH": os.defpath, **variables})
        started.append(process)
        said, _, _ = select.select([process.stdout], [], [], 20)
        assert said and process.stdout.readline() == b"\n", f"it has not said an empty line within 20 seconds: {command}"
        return process

    yield run
    for process in started:
        process.kill()
        process.communicate()


def _comes(find, seconds=20):
    end = time.monotonic() + seconds
    while (found := find()) is None and time.monotonic() < end:
        time.sleep(0.02)
    return found


def test_a_running_claudes_variables_are_read_whole_and_a_gone_ones_not_at_all(claude, start):
    variables = {"LONG": "a b='\"\\$ " * 150, "EMPTY": "", "TAB": "a\tb", KEY: OLD_KEY}
    process = start(claude, "-c", WAITS, **variables)
    had = session_environment.read(process.pid)
    assert {name: had.get(name) for name in variables} == variables
    process.communicate(b"\n")
    assert session_environment.read(process.pid) is None


def test_a_pane_is_not_read_before_its_shell_has_become_claude(claude, start):
    """The shell's command line has the program's path in it, and its variables are not yet what the bot gets."""
    process = start("bash", "-c", f"echo; read -r _; export {KEY}={NEW_KEY}; exec '{claude}' -c 'input()'", **{KEY: OLD_KEY})
    assert session_environment.read(process.pid) is None
    process.stdin.write(b"\n")
    process.stdin.flush()
    assert _comes(lambda: session_environment.read(process.pid))[KEY] == NEW_KEY


def test_a_program_that_is_not_claude_or_not_this_users_is_not_read(claude, start):
    assert session_environment.read(start(sys.executable, "-c", WAITS, claude, **{KEY: OLD_KEY}).pid) is None
    assert session_environment.read(1) is None


@pytest.mark.parametrize("names, variables, had", [
    (["claude"], ["PATH=/bin", f"{KEY}={OLD_KEY}"], {"PATH": "/bin", KEY: OLD_KEY}),
    (["claude"], [], None), (["claude"], [""], None),   # the system keeps them back: that is not "has no key"
    (["zsh"], ["PATH=/bin", f"{KEY}={OLD_KEY}"], None),
])
def test_variables_that_the_system_does_not_give_are_not_known(monkeypatch, names, variables, had):
    for system in ("_macos", "_linux"):
        monkeypatch.setattr(session_environment, system, lambda _process: (names, variables))
    assert session_environment.read(1) == had


def _macos_gives(path: str, *strings: str, count: int) -> bytes:
    return count.to_bytes(4, sys.byteorder) + "\0".join((path, "", "", *strings, "")).encode()


@pytest.mark.parametrize("found, names, variables", [
    (_macos_gives("/x/claude", "claude", "-c", "A=not one", "A=1", "B=", "", "ptr_munge=2", count=3), {"claude"}, ["A=1", "B="]),
    (_macos_gives("/x/claude", "claude", "", "", "", "", "A=1", "", "ptr_munge=2", count=2), {"claude"}, ["A=1"]),  # a title
    (_macos_gives("/bin/zsh", "-zsh", count=1), {"zsh", "-zsh"}, []),  # the system's own program
    (b"", {""}, []),
])
def test_what_macos_gives_is_taken_apart(found, names, variables):
    told, had = session_environment._taken_apart(found)
    assert ({os.path.basename(one) for one in told}, had) == (names, variables)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
def test_a_bots_session_is_asked_for_its_process_and_a_claude_beside_it_is_not(tmp_path, claude, start):
    """On a tmux server of the test's own, as `start-bot.sh` makes one: a shell that becomes Claude."""
    bot_dir = tmp_path / "ada"
    bot_dir.mkdir()
    start(claude, "-c", WAITS, "--name", "ada", **{KEY: "made-up-by-hand"})
    with TemporaryDirectory(dir="/tmp") as folder:  # a socket's path has to be short
        env = {"PATH": os.environ["PATH"], "TMUX_TMPDIR": folder, "HOME": folder}

        def tmux(*words):
            return subprocess.run(["tmux", "-L", "t-ada", *words], env=env, capture_output=True, text=True, timeout=30)

        def process():
            return Adapter(SimpleNamespace()).session_process(bot_dir, "t-ada", folder)

        def begins(key):
            made = tmux("-f", "/dev/null", "new-session", "-d", "-s", "ada", f"export {KEY}={key}; exec '{claude}' -c 'input()'")
            assert made.returncode == 0, made.stderr

        try:
            assert process() is None
            begins(OLD_KEY)
            first = process()
            assert _comes(lambda: session_environment.read(first))[KEY] == OLD_KEY
            tmux("new-window", "-t", "=ada:", "sleep 60")
            assert process() == 0  # which one is the bot, nobody can tell
            tmux("kill-session", "-t", "=ada")
            assert not process()
            begins(NEW_KEY)
            assert process() != first and _comes(lambda: session_environment.read(process()))[KEY] == NEW_KEY
        finally:
            tmux("kill-server")


@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
@pytest.mark.parametrize("bots", [1, 20])
def test_one_look_sees_every_running_bot(tmp_path, claude, monkeypatch, record_property, bots):
    """Each on a tmux server of its own, as bots are. The run's report keeps how long the look took, without the part
    before it that finds the sessions."""
    names = [f"bot-{number}" for number in range(bots)]
    with TemporaryDirectory(dir="/tmp") as folder:  # a socket's path has to be short
        env = {"PATH": os.environ["PATH"], "TMUX_TMPDIR": folder, "HOME": folder}

        def tmux(name, *words):
            command = ["tmux", "-L", f"t-{name}", *words]
            return subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)

        asks = {name: partial(Adapter(SimpleNamespace()).session_process, tmp_path / name, f"t-{name}", folder)
                for name in names}
        monkeypatch.setattr(connector_changes, "_sessions", lambda: (
            (), {("example", name): ("ready", ask) for name, ask in asks.items()}))
        try:
            for name in names:
                made = tmux(name, "-f", "/dev/null", "new-session", "-d", "-s", name,
                            f"export {KEY}=made-up-{name}; exec '{claude}' -c 'input()'")
                assert made.returncode == 0, made.stderr
            for ask in asks.values():  # its shell has become Claude
                assert _comes(lambda: session_environment.read(ask()))
            begun = time.monotonic()
            look = connector_changes.Look()
            missed = look.missed()
            record_property("seconds of one look", round(time.monotonic() - begun, 3))
        finally:
            for name in names:
                tmux(name, "kill-server")
    assert {bot: had and had[KEY] for (_, bot), had in look.had.items()} == {
        name: f"made-up-{name}" for name in names}
    assert set(missed.values()) == {None}


# --- what a session has --------------------------------------------------------


@pytest.mark.parametrize("variables, has, old_in", [
    ({KEY: NEW_KEY}, NEW, ()),
    ({KEY: OLD_KEY}, OLD, (KEY,)),
    ({KEY: "made-up-third-key"}, ANOTHER, ()),
    ({}, NONE, ()),
    ({KEY: ""}, NONE, ()),
    ({KEY: NEW_KEY, "SECOND": OLD_KEY}, NEW, ("SECOND",)),
    ({"SECOND": OLD_KEY}, NONE, ("SECOND",)),
    ({KEY: NEW_KEY, "URL": f"https://me:{OLD_KEY}@example.com/"}, NEW, ("URL",)),
    ({KEY: f"Bearer {OLD_KEY}"}, OLD, (KEY,)),
])
def test_what_a_session_has_of_a_key(variables, has, old_in):
    assert what_it_has({"PATH": "/bin", **variables}, KEY, NEW_KEY, {OLD_KEY}, True) == Seen(has, old_in)


@pytest.mark.parametrize("old", FORMS)
def test_a_key_of_any_form_is_found_in_an_address_too_where_it_is_percent_encoded(old):
    variables = {KEY: old, "URL": f"https://me:{quote(old, safe='')}@example.com/", "PATH": "/bin"}
    assert what_it_has(variables, KEY, NEW_KEY, {old}, True) == Seen(OLD, (KEY, "URL"))


@pytest.mark.parametrize("has, own, says", [
    ("made-up-third-key", "made-up-third-key", OWN), ("made-up-third-key", "made-up-fourth-key", ANOTHER),
    (OLD_KEY, OLD_KEY, OLD), (NEW_KEY, NEW_KEY, NEW), ("made-up-third-key", None, ANOTHER)])
def test_a_value_is_called_the_bots_own_only_when_it_is_what_its_file_says(has, own, says):
    assert what_it_has({KEY: has}, KEY, NEW_KEY, {OLD_KEY}, True, own).has == says


def test_a_short_key_is_found_whole_and_a_value_that_is_no_key_under_its_own_name_only():
    variables = {KEY: "x", "SECOND": "ab12", "OTHER": "tab12c", "PORTS": "1:ab12", "LEVEL": "1", "URL": "db://me:ab12@host/"}
    assert what_it_has(variables, KEY, NEW_KEY, {"ab12"}, True).old_in == ("SECOND", "URL")
    assert what_it_has(variables, KEY, "2", {"1"}, False) == Seen(ANOTHER)
    assert what_it_has({KEY: "1", "LEVEL": "1"}, KEY, "2", {"1"}, False) == Seen(OLD, (KEY,))


# --- where an old key is written -----------------------------------------------


@pytest.mark.parametrize("text, lines", [
    (f"{KEY}={OLD_KEY}\n", [1]),
    (f"A=1\n\n  export SECOND='{OLD_KEY}'  # mine\n", [3]),
    ("SECOND=made-up-'old-key'-0001\n", [1]),
    ("A=1\nSECOND=made\\-up-old-key\\\n-0001\nB=1\n", [2]),     # carried on to the next line
    (f"run \\\n  --key={OLD_KEY}\n", [2]),                       # it is whole in the second
    (f'export URL="https://me:{OLD_KEY}@example.com/"\n', [1]),
    (f"if true; then export SECOND={OLD_KEY}; fi\n", [1]),
    (f"A={OLD_KEY}\nB={OLD_KEY}\n", [1, 2]),
    (f"#{KEY}={OLD_KEY}\n  # was {OLD_KEY} \\\n", []),            # a comment gives it to nobody
    (f"# mine \\\n{KEY}={OLD_KEY}\n", [2]),                      # and no backslash carries one on
    (f"{KEY}={NEW_KEY}\nSECOND=$OTHER\n", []),
])
def test_an_old_key_is_found_as_text_in_its_line(tmp_path, text, lines):
    path = tmp_path / "a file"
    path.write_text(text)
    assert written_in([path], {OLD_KEY}, True) == ([(path, line) for line in lines], [], [])


def _shows(text: str, *secrets: str) -> list[str]:
    """The parts of ``secrets`` that ``text`` has, six characters each, and so from any place in them."""
    return [secret[at:at + 6] for secret in secrets for at in range(len(secret) - 5) if secret[at:at + 6] in text]


@pytest.mark.parametrize("old", [*FORMS, "sh0rt=="])
@pytest.mark.parametrize("name, line", [
    (".env", "HUSHNAME={}"), (".env", "HUSHNAME='{}'"), (".env", 'export HUSHNAME="{}"'),
    (".env", "HUSHNAME={}  # hushword"), (".env", "{}"),
    ("bot.conf", "export HUSHNAME='{}'"),
    (".mcp.json", '      "HUSHNAME": "{}",'), (".mcp.json", '      "{}"'),
    (".mcp.json", '      "args": ["--hushword", "{}"],'),
    ("settings.json", '    "HUSHNAME": "{}"'), ("settings.local.json", '{{"env": {{"HUSHNAME": "{}"}}}}'),
    ("secrets/linear", "{}"), ("channels/telegram-ada/.env", "TELEGRAM_BOT_TOKEN={}"),
])
def test_no_text_of_a_file_is_ever_said_or_kept(tmp_path, old, name, line):
    """Whatever kind of line has the old key, only the file and the line's number are named."""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"hushword\n{line.format(old)}\n")
    written, unreadable, _closed = written_in([path], {old}, True)
    assert (written, unreadable) == ([(path, 2)], [])
    change = _change(old={old}, written=written)
    lines, rows = connector_keys._after(KeyChanges([change]))
    said = "\n".join((*lines, repr(rows), repr(change.keep), repr(change), repr(written)))
    assert f"{path} has it, in line 2, so replace or delete it " in said
    assert _shows(said.replace(str(path), ""), old, NEW_KEY, "HUSHNAME", "hushword") == []


def test_a_short_key_is_not_found_inside_another_text(tmp_path):
    path = tmp_path / ".env"
    path.write_text("A=tab12c\nB='ab12'\nC=ab12 # mine\nab12\nD=db://me:ab12@host/\nE=1:ab12\n")
    assert written_in([path], {"ab12"}, True)[0] == [(path, line) for line in (2, 3, 4, 5)]


def test_a_file_that_cannot_be_read_is_told_and_stops_no_other(tmp_path):
    folder, path = tmp_path / "folder", tmp_path / ".env"
    folder.mkdir()
    path.write_text(f"{KEY}={OLD_KEY}\n")
    assert written_in([folder, tmp_path / "none", path / "under a file", path], {OLD_KEY}, True) == ([(path, 1)], [folder], [])


@pytest.mark.parametrize("path", [
    pytest.param(lambda path: os.mkfifo(path), id="a pipe that nobody writes to"), pytest.param(Path.mkdir, id="a folder"),
    pytest.param(lambda path: path.symlink_to(path), id="a link to itself"),
    pytest.param(lambda path: path.symlink_to("/dev/null"), id="a device"),
    pytest.param(lambda path: path.touch() or os.truncate(path, 16 * 1024 * 1024 + 1), id="a file that is too large"),
    pytest.param(lambda path: path.touch(0), id="a file of somebody else")])
def test_what_stands_in_the_place_of_a_file_hangs_and_stops_nothing(tmp_path, path):
    """It was not looked in, and that is said of it."""
    odd, last = tmp_path / ".env", tmp_path / "last"
    path(odd)
    last.write_text(f"{KEY}={OLD_KEY}\n")
    assert written_in([odd, last], {OLD_KEY}, True) == ([(last, 1)], [odd], [])
    assert named_in({odd: ()}, [("made up", {"KEY_PATH": str(last)}, None)]) == ({last: {"made up"}}, [])
    assert connector_changes._settings_env(odd) == {}


@pytest.mark.parametrize("path, finds", [(lambda path, real: path.symlink_to(real), True),
                                         (lambda path, real: path.symlink_to(real.with_name("gone")), False)])
def test_a_link_is_followed_as_a_shell_does(tmp_path, path, finds):
    """One that leads nowhere now, as to a disk that is not there, was not looked in, and that is said."""
    real = tmp_path / "real"
    real.write_text(f"{KEY}={OLD_KEY}\n")
    path(tmp_path / ".env", real)
    assert written_in([tmp_path / ".env"], {OLD_KEY}, True) == (
        ([(tmp_path / ".env", 1)], [], []) if finds else ([], [tmp_path / ".env"], []))


def test_a_file_behind_a_linked_folder_that_is_away_is_said_not_to_be_looked_at(tmp_path):
    folder, path = tmp_path / "secrets", tmp_path / ".env"
    folder.symlink_to(tmp_path / "a-disk")
    path.write_text(f"KEY_FILE={folder}/one --token hushword\n")
    assert written_in([folder / "one"], {OLD_KEY}, True) == ([], [folder / "one"], [])
    assert named_in({path: ()}) == ({}, [f"the file that line 1 of {path} names in {folder}, which this account cannot look into"])
    (tmp_path / "a-disk").mkdir()  # which is back, without that file
    assert written_in([folder / "one"], {OLD_KEY}, True) == ([], [], []) and named_in({path: ()}) == ({}, [])


def test_a_large_file_is_looked_in_without_a_wait(tmp_path):
    """Each of these texts has much of what a search can try over and over again. What counts is the time that this
    process works: the clock goes on while a busy computer does other things."""
    path, settings = tmp_path / ".env", tmp_path / ".mcp.json"
    bots = [tmp_path / str(bot) for bot in range(30)]
    for folder in bots:
        folder.mkdir()
    for text in (" ", "\n", "\\\n", "one two \\\n", "-----BEGIN PRIVATE KEY-----\n", '"A":"', "$HOME/", '\\"', '" ', "' ", "$(", "< ",
                 "then . ", "/ ", "A=/x:", "~/", "${A:-", " #", "\\", "`", "{"):
        text *= 100_000 // len(text)
        for begins in ("A=", 'A="'):  # and a quote that nobody closed
            # The old key is there, but only in a comment, so each way to find it is tried on all of the rest.
            path.write_text(f"# {OLD_KEY}\n{begins}{text}\nB=x\n")
            settings.write_text(json.dumps({"mcpServers": {"bank": {"args": ["-c", f"{begins}{text}"], "env": {"A_PATH": text}}}}))
            began = time.process_time()
            assert written_in([path, settings], {OLD_KEY}, True) == ([], [], []) and named_in({path: bots, settings: bots})[0] == {}
            path.write_text(f"{begins}{text}{OLD_KEY}\n")  # and in a line that has it, which is taken apart
            assert written_in([path], {OLD_KEY}, True)[0]
            assert time.process_time() - began < 20
    assert connector_changes._whole("/a" * 5000) is None  # which no system opens, and each part of it would be looked for


@pytest.mark.parametrize("line", [
    "KEY_PATH={}", "export KEY_PATH='{}'", 'ANYTHING="{}"  # its comment', "KEY_PATH={}  # its comment", "A={}; export A",
    "export A=1 KEY_PATH={}", "if true; then export KEY_PATH={}; fi", '[ "$A" = 1 ] && export KEY_PATH={}', ': "${{KEY_PATH:={}}}"',
    "KEY_PATH=/none:{}", "HELPER='print-key --from {}'", "print-key --from={}",
    ". {}", "  source '{}'", '[ -r {0} ] && . "{0}"', "[ -s {0} ] && \\. {0}", "if [ -r x ]; then . {}; fi", "if . {}; then A=1; fi",
    "builtin source {}", "set -a; . {}; set +a", "read -r A < {}; export A", 'while IFS= read -r one; do export "$one"; done < {}',
    "KEY_PATH=${{OTHER:-{}}}", "HELPER=@{}", "bash -c '. {}; run'", "A='cat {}; true'", "A='cat {}|head'", "A='head <{}'",
    "A='{};/none'", """A='["--key", "{}"]'""", "A='db://host/x?sslkey={}&x=y'"])
def test_a_file_that_a_start_file_names_is_looked_in_too(tmp_path, monkeypatch, line):
    """However the line is written, a whole path in it is one that a bot can read."""
    monkeypatch.setenv("HOME", str(tmp_path))
    path, key, folder = tmp_path / ".env", tmp_path / "a-key", tmp_path / "a-folder"
    key.touch()
    folder.mkdir()
    for form in (str(key), "~/a-key", "$HOME/a-key", "${HOME}/a-key"):
        path.write_text(f"A=1\n{line.format(form)}\n")
        assert named_in({path: ()}) == ({key: {path}}, [])
        assert named_in({path: (), key: ()}) == ({}, [])  # which is looked in already
        path.write_text(f"# {line.format(form)}\n")
        assert named_in({path: ()}) == ({}, [])
    path.write_text(line.format(f"file://{key}"))
    assert named_in({path: ()})[0] == {key: {path}}
    # Of a folder it is the file of variables in there.
    path.write_text(f"{line.format(folder)}\n")
    assert named_in({path: ()}) == ({}, [])
    (folder / ".env").touch()
    assert named_in({path: ()}) == ({folder / ".env": {path}}, [])
    path.with_name("settings.json").write_text(json.dumps({"env": {"KEY_PATH": str(key)}}))
    assert named_in({tmp_path / "settings.json": ()}, [("made up", {"OTHER": str(folder)}, None)]) == (
        {key: {tmp_path / "settings.json"}, folder / ".env": {"made up"}}, [])


@pytest.mark.parametrize("line", ["KEY_PATH='{}/My Keys/a key'", "KEY_PATH={}/'My Keys/a key'", "KEY_PATH={}/My\\ Keys/a\\ key",
                                  ". '{}/My Keys/a key'", '. "{}/My Keys"/a\\ key', ". {}/My\\ Keys/a\\ key"])
def test_a_named_file_can_have_spaces_in_its_path(tmp_path, line):
    path, key = tmp_path / ".env", tmp_path / "My Keys/a key"
    key.parent.mkdir()
    key.touch()
    path.write_text(f"{line.format(tmp_path)}\n")
    assert named_in({path: ()}) == ({key: {path}}, [])
    for text in (str(key), f"db?sslkey={quote(str(key), safe='')}"):
        assert named_in({}, [("made up", {"A": text}, None)]) == ({key: {"made up"}}, [])
    path = tmp_path / ".mcp.json"
    for settings in ({"args": ["--key", str(key)]}, {"args": [f"--key-file={key}"]}, {"command": f"'{key}' --now"}):
        path.write_text(json.dumps({"mcpServers": {"deny-list": settings}}))  # a name like that says nothing
        assert named_in({path: ()}) == ({key: {path}}, [])


@pytest.mark.parametrize("line", ["A=/none:\\\n{}", "print-key \\\n  --from {}", "A=\\\n{}"])
def test_a_line_that_goes_on_in_the_next_one_is_one(tmp_path, line):
    path, key = tmp_path / ".env", tmp_path / "a-key"
    key.touch()
    path.write_text(f"{line.format(key)}\nB=1 \\\nKEY_PATH=keys/a\n")
    assert named_in({path: ()}) == ({key: {path}}, [
        f"what line 3 of {path} names or reads, since its text does not tell which file that is"])


@pytest.mark.parametrize("name", ["bot.conf", "a-secret"])
def test_what_no_person_wrote_for_a_shell_is_no_line_that_does_not_tell(tmp_path, name):
    """The paths in ``bot.conf`` have variables of this program's own in them, and no shell reads a secret file."""
    (tmp_path / name).write_text('BOT_DIR=$CLAUDLOBBY_ROOT/a-bot\nexport KEY_PATH="$HOME_OF_IT/a-key"\n')
    assert named_in({tmp_path / name: ()}) == ({}, [])


@pytest.mark.parametrize("place, settings", [
    (".mcp.json", {"mcpServers": {"bank": {"command": "bank", "env": {"key_file": "{}"}}}}),
    (".mcp.json", {"mcpServers": {"bank": {"command": "{}"}}}),
    (".mcp.json", {"mcpServers": {"bank": {"command": "bank", "args": ["--key", "{}"]}}}),
    (".mcp.json", {"mcpServers": {"bank": {"command": "bank", "args": ["--key={}"]}}}),
    (".claude.json", {"projects": {"/a/folder": {"mcpServers": {"bank": {"env": {"KEY_PATH": "{}"}}}}}}),
    (".config.json", {"apiKeyHelper": "print-key --from {}"}), ("settings.json", {"apiKeyHelper": "print-key --from {}"}),
    ("settings.json", {"env": {"lower_case": "{}"}}), ("managed-settings.json", {"permissions": {"allow": ["Read({})"]}}),
    ("settings.local.json", {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "sh -c 'tell --key {}'"}]}]}}),
    ("bot.conf", 'export KEY_PATH="{}"'), ("a-secret", "# made up\nkey_file: {}\n"), ("a-secret.json", {"key_file": "{}"})])
def test_a_file_that_a_setting_names_is_looked_in_too(tmp_path, place, settings):
    path, key = tmp_path / place, tmp_path / "a-key"
    key.touch()
    path.write_text((settings if isinstance(settings, str) else json.dumps(settings)).replace("{}", str(key)))
    assert named_in({path: ()}) == ({key: {path}}, [])


@pytest.mark.parametrize("name, settings", [
    (".claude.json", {"projects": {"{}": {"history": ["{}"]}}}),
    ("settings.json", {"permissions": {"deny": ["Read({})", "Bash({} *)"]}, "sandbox": {"filesystem": {"denyRead": ["{}"]}}})])
def test_what_claude_remembers_or_denies_is_no_file_that_it_gives(tmp_path, name, settings):
    """Such as the many folders that a person worked in, and the programs that a team's settings keep from its bots."""
    path, key = tmp_path / name, tmp_path / "a-key"
    key.touch()
    path.write_text(json.dumps(settings).replace("{}", str(key)))
    assert named_in({path: ()}) == ({}, [])


@pytest.mark.parametrize("mode, size, is_one", [(0o700, 2 * 1024 * 1024, True), (0o600, 2 * 1024 * 1024, False), (0o100, 100, False)])
def test_a_large_program_or_a_device_is_told_from_what_could_have_a_key(tmp_path, mode, size, is_one):
    path = tmp_path / "a program"
    path.write_bytes(b"0" * size)
    path.chmod(mode)
    assert connector_changes._holds_no_key(path) == is_one and connector_changes._holds_no_key(Path("/dev/tty"))
    assert not any(map(connector_changes._holds_no_key, (tmp_path, tmp_path / "none")))


@pytest.mark.parametrize("text, told", [
    ("", True), ('{"env": "x"}', True), ('{"env": {"ABOUT": "an open source tool, `made` $(here)"}}', True),
    ('{"mcpServers": {"bank": {"command": "sh", "args": ["-c", ". secrets.env"]}}}', False),
    ('{"apiKeyHelper": "cat $(find . -name key)"}', False), ('{"mcpServers": {"bank": {"env": {"KEY_PATH": "keys/a"}}}}', False),
    ("{// mine\n}", False), ("[" * 100_000, False), ('{"env": {"A": "/keys/\\ud83d"}}', False), ('{"env": {"A": "/keys/\\udc80"}}', False),
    ('{"a":' * 900 + "1" + "}" * 900, True)])
def test_a_setting_that_does_not_tell_its_file_is_said_and_no_other(tmp_path, text, told):
    """Nor is one that cannot be read as JSON, which Claude may read all the same."""
    path = tmp_path / "settings.json"
    path.write_text(text)
    assert named_in({path: ()}) == ({}, [] if told else [
        f"what a variable or a command in {path} names or reads, since its text does not tell which file that is"])


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
def test_a_named_file_in_a_closed_folder_is_not_taken_for_none(tmp_path):
    folder, path = tmp_path / "closed", tmp_path / ".env"
    folder.mkdir()
    folder.chmod(0)
    try:
        for named in ("a-key", "folder/a-key", "", "a-key --token hushword"):
            path.write_text(f"KEY_PATH={folder}/{named}\n")
            assert named_in({path: ()}) == ({}, [f"the file that line 1 of {path} names in {folder}, which this account cannot look into"])
    finally:
        folder.chmod(0o700)


@pytest.mark.parametrize("line", [
    ". secrets.env", "source ./secrets.env", '. "$HERE/secrets.env"', ". $(touch {0}; echo {0})", "A=$(touch {0})", "A=`touch {0}`",
    'eval "touch {0}"', ". <(touch {0})", "KEY_PATH=keys/a-key", 'KEY_PATH="$HERE/a-key"', "A=${{HERE}}/a-key",
    "export A=1 KEY_PATH=keys/a-key", "KEY_CREDENTIALS=~someone/a-key", "read -r A < secrets.env", "if . secrets.env; then A=1; fi",
    'A=/none:"$HERE/a-key"', "bash -c '. secrets.env; run'", 'bash -c "source ./secrets.env && run"', "sh -c 'run <keys/a'",
    "KEYFILE=keys/a", "KEY_PATH=${{OTHER:-keys/a}}", "A=./conf/$STAGE.toml", "A=../conf/*.toml"])
def test_a_line_that_does_not_tell_which_file_it_reads_is_named_and_not_run(tmp_path, line):
    path, ran = tmp_path / ".env", tmp_path / "ran"
    path.write_text(f"A=1\n{line.format(ran)}\n")
    assert named_in({path: ()}) == ({}, [f"what line 2 of {path} names or reads, since its text does not tell which file that is"])
    assert not ran.exists()


@pytest.mark.parametrize("text", ["KEY_PATH=$OTHER_PATH", "KEY_PATH=", "A=db://$USER@host/", "A='ends in $(this)'", "A=$((1+1))",
                                  "A='.  x'", "A=1.2 ", "KEY_PATH=/none", "DATA_DIR=./data"])
def test_a_line_that_names_no_file_is_not_said_to(tmp_path, text):
    (tmp_path / ".env").write_text(f"{text}\n")
    assert named_in({tmp_path / ".env": ()}) == ({}, [])


def test_a_word_that_is_a_files_name_is_looked_for_in_what_a_person_writes(tmp_path):
    """The generated ``bot.conf`` has the prompt that a bot begins with, which speaks of another generated file."""
    (tmp_path / "CLAUDE.md").touch()
    for name in ("bot.conf", ".env"):
        (path := tmp_path / name).write_text("A='Read your CLAUDE.md first'\n")
        assert named_in({path: [tmp_path]}) == ({tmp_path / "CLAUDE.md": {path}} if name == ".env" else {}, [])


@pytest.mark.parametrize("mode", [0o700, 0o300])
def test_a_secret_file_is_followed_from_the_folder_of_its_bot(tmp_path, mode):
    """Also when that folder can only be entered."""
    (path := tmp_path / "app.toml").write_text('key_file = "conf/a-key"\n')
    (named := (folder := tmp_path / "dan") / "conf/a-key").parent.mkdir(parents=True)
    named.touch()
    folder.chmod(mode)
    try:
        assert named_in({path: [folder]}) == ({named: {path}}, [])
        if mode == 0o700:  # What nothing there is called by is not asked for, since each word of a long text would be.
            assert connector_changes._from(folder, "one of many words, such as conf/a-key") == [named]
    finally:
        folder.chmod(0o700)


def test_what_is_not_told_of_a_variable_elsewhere_names_the_place(tmp_path):
    path, says = tmp_path / ".mcp.json", "what {} names or reads, since its text does not tell which file that is"
    path.write_text(json.dumps({"env": {"KEY_PATH": "${HERE}/a-key", "OTHER_PATH": "${OTHER_PATH}"}}))
    assert named_in({path: ()}, [("the env: of ada in fleet.yaml", {"A_FILE": "keys/x", "PORT": 1}, None)]) == (
        {}, [says.format(f"a variable or a command in {path}"), says.format("the env: of ada in fleet.yaml")])


#: Two private keys that openssl cannot open.
PEM = "-----BEGIN PRIVATE KEY-----\nTUFERS1VUC1PTkUxTUFERS1VUC1PTkUx\nTUFERS1VUC1UV08=\n-----END PRIVATE KEY-----"
OTHER_PEM = PEM.replace("TUFERS", "QU5PVEhFUi")


@pytest.mark.parametrize("kept", ["as it is", "in one line", "in JSON"])
@pytest.mark.parametrize("held", ["as it is", "in one line"])
@pytest.mark.parametrize("kind", ["", "RSA "])
def test_a_private_key_is_known_by_what_is_between_its_marks(tmp_path, kept, held, kind):
    """A file has it with its line breaks, and a variable often in one line. A file can have another one before it."""
    pem = PEM.replace("PRIVATE", f"{kind}PRIVATE")
    other = OTHER_PEM.replace("PRIVATE", f"{kind}PRIVATE")
    forms = {"as it is": pem, "in one line": pem.replace("\n", "\\n"), "in JSON": json.dumps({"private_key": pem})}
    path = tmp_path / "a-key"
    path.write_text(f"hushword\n{forms[kept]}\n")
    assert written_in([path], {forms[held]}, True) == ([(path, 2)], [], [])
    # Openssl cannot open these, so another one may be the same key in another form, and it is not said that it is none.
    assert written_in([path], {forms[held].replace("TUFERS", "QU5PVEhFUi")}, True) == ([], [], [path])
    assert written_in([path], {forms[held].replace("TUFERS", "QU5PVEhFUi")}, True, new={pem}) == ([], [], [])  # but it is the new one
    path.write_text(f"{other}\n{forms[kept]}\n")
    assert written_in([path], {forms[held]}, True) == ([(path, 5)], [], [])
    # A session has it in the one form while the file that gave it has the other.
    seen = what_it_has({"A": "1", "SECOND": forms[kept], "THIRD": other}, KEY, NEW_KEY, {forms[held]}, True)
    assert seen == Seen(NONE, ("SECOND",))


@pytest.mark.parametrize("text, line", [
    ("A=1\nTHEIR_KEY='TUFERS1VUC1PTkUxTUFERS1VUC1PTkUxTUFERS1VUC1UV08='\n", 2),                       # as some settings take it
    ("# mine\nkey: |\n  TUFERS1VUC1PTkUxTUFERS1VUC1PTkUx\n  TUFERS1VUC1UV08=\nB: 1\n", 3),
    ("# THEIR_KEY=TUFERS1VUC1PTkUxTUFERS1VUC1PTkUxTUFERS1VUC1UV08=\n", None), (f"# {PEM}".replace("\n", "\\n"), None),
    ("Why does it begin with -----BEGIN PRIVATE KEY----- and not with RSA as the older ones still do?\n----- | -----\n", None),
    (OTHER_PEM[:60], None),
    ("A_KEY='-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----'\n", None),
    ("> -----BEGIN PRIVATE KEY-----\n> {0}\n> {0}\n> -----END PRIVATE KEY-----\n".format("QU5PVEhF" * 8), 0)])  # as in a mail
def test_a_private_key_without_its_marks_is_found_and_marks_without_a_key_are_none(tmp_path, text, line):
    """Nor is there one to say of that it may be the old one, as of a key that something else stands in."""
    path = tmp_path / "a-key"
    path.write_text(text)
    assert written_in([path], {PEM}, True) == ([(path, line)] if line else [], [], [path] * (line == 0))


@pytest.mark.parametrize("name, text, may_be", [
    ("old.json", "--key ./keys/old.json", True), ("old.json", "file:keys%2Fold.json", True), ("old.json", "/app/old.json", True),
    ("old.json", "{}/other/old.json", False), ("old.json", "very-old.json", False), ("old.json", "old.json.bak", False),
    ("old.json", "--key ./keys/old.json --other {}/other/old.json", True), ("old.json", "--key=./other/old.json", False),
    ("my old.json", "./keys/my\\ old.json", True),
    ("key", "a key of mine", False), ("key", "./keys/key", True), ("key", "https://example.com/v1/key", False), ("", "./keys/", False)])
def test_a_text_with_the_name_of_an_old_file_may_mean_it(tmp_path, name, text, may_be):
    """But not in a web address or in a path to another file by that name, and a mere word has to be in a path."""
    (tmp_path / "other").mkdir()
    (tmp_path / "other/old.json").touch()
    assert KeyFiles.at(f"{tmp_path}/{name}").may_be_meant_by(text.format(tmp_path), [tmp_path]) == may_be
    assert KeyFiles.at("/keys/my old.json").named_by("-v /keys/my\\ old.json:/app/key")  # which is certain, though it is not there


@pytest.mark.parametrize("text", ["db?sslkey=%2Fmade-up%2Fmy%20old.json&x=1", 'ssh -i"/made-up/my old.json"'])
def test_an_old_file_that_is_gone_is_known_by_its_name(text):
    assert KeyFiles.at("/made-up/my old.json").named_by(text)


def test_a_key_of_many_lines_is_found_as_it_is(tmp_path):
    path = tmp_path / "a-key"
    path.write_text("hushword\nmade-up-first-line\nmade-up-second-line\n")
    assert written_in([path], {"made-up-first-line\nmade-up-second-line"}, True) == ([(path, 2)], [], [])
    assert written_in([path], {"made-up-first-line\nmade-up-other-line"}, True) == ([], [], [])


@pytest.mark.parametrize("line, found", [("{}", True), ("A={}", True), ("  {}  ", True), ("# {}", False), ("#A={}", False)])
def test_a_key_that_begins_as_a_comment_does_is_found(tmp_path, line, found):
    path = tmp_path / "a-key"
    path.write_text(line.format("#made-up-old-key") + "\n")
    assert written_in([path], {"#made-up-old-key"}, True)[0] == [(path, 1)] * found


def test_every_file_a_bot_starts_from_is_looked_in(tmp_path, monkeypatch):
    from claudlobby.config import FleetConfig
    from tests.fixtures.fake_provider import bot

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("CLAUDE_CONFIG_DIR", "CLAUDLOBBY_GITHUB_APP_CONF"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(connector_changes, "managed_settings_path", lambda: tmp_path / "computer/managed-settings.json")
    ada = bot("ada", telegram=True, handle="ada_bot", secret_files={"BANK_FILE": "secrets/bank"})
    ada.account = "work"
    paths = SimpleNamespace(root=tmp_path / "root", fleet_config_dir=tmp_path / "crew", bot_runtime=tmp_path.joinpath)
    fleet = FleetConfig(name="crew", manager="ada", service_prefix="t", bots={"ada": ada},
                        accounts={"work": str(tmp_path / "work")},
                        fleet_pulse=SimpleNamespace(escalation_state_dir="~/alerts"))
    (tmp_path / "computer/managed-settings.d").mkdir(parents=True)
    (tmp_path / "computer/managed-settings.d/10-ours.json").touch()
    teams = [SimpleNamespace(paths=paths, fleet=fleet)]
    assert {str(path.relative_to(tmp_path)) for path in start_files(teams)} == {
        "home/.config/claudlobby/github-app.conf", "home/.env", "root/.env", "crew/.env", "ada/.env", "ada/bot.conf", "ada/.mcp.json", "ada/.claude/settings.json",
        "ada/.claude/settings.local.json", "work/settings.json", "work/.claude.json", "work/.config.json",
        "computer/managed-settings.json", "computer/managed-mcp.json", "computer/managed-settings.d/10-ours.json", "home/.claude/channels/telegram-ada_bot/.env", "crew/secrets/bank", "home/alerts/.env"}
    monkeypatch.setenv("CLAUDLOBBY_GITHUB_APP_CONF", str(tmp_path / "an-app.conf"))
    assert tmp_path / "an-app.conf" in start_files(teams) and Path.home() / ".config/claudlobby/github-app.conf" not in start_files(teams)


@pytest.mark.parametrize("name, declared, is_key", [
    (KEY, [True], True), (KEY, [True, True], True),
    (KEY, [True, False], False),                  # one connector says it is a key, and another that it is not
    (KEY, [False], False), (KEY, [], False),
    ("GITHUB_APP_ID", [True], False), ("SNOWFLAKE_USER", [True], False), ("GITHUB_APP_PRIVATE_KEY_PATH", [True], False),
])
def test_only_what_every_declaration_calls_a_key_is_one_to_delete(name, declared, is_key):
    assert _names_a_key(name, [SimpleNamespace(secret=secret) for secret in declared]) == is_key


@pytest.mark.parametrize("line, told", [
    (f"{KEY}={OLD_KEY}", OLD_KEY), (f"export {KEY}='a key with $signs'", "a key with $signs"),
    (f"{KEY}=$OTHER_KEY", None), (f"{KEY}=made-up-'old'-key-0001", None), (f"{KEY}=made\\-up-old-key-0001", None),
    (f"{KEY}={OLD_KEY}  # mine", OLD_KEY), (f'{KEY}="{OLD_KEY}"\t# mine', OLD_KEY), (f"{KEY}='a # b' # mine", "a # b"),
    (f"{KEY}={OLD_KEY}#1", None), (f"{KEY}= # none", ""), *((f"export {KEY}='{old}'  # mine", old) for old in FORMS),
])
def test_what_a_line_gives_is_told_only_when_every_shell_reads_it_so(tmp_path, line, told):
    path = tmp_path / ".env"
    path.write_text(f"{line}\n")
    assert _told(Resolution(KEY, dotenv.read(path)[KEY], "fleet", path)) == told


# --- whether the old one can go, and what is said of each bot --------------------


def _change(result="works", **fields) -> KeyChange:
    """After the save, with both bots that use it restarted onto the new key: the old one can go. ``cleo`` does not
    use it, and has only the new one."""
    return KeyChange(**{**dict(
        context=SimpleNamespace(fleet=SimpleNamespace(name="crew")), name=KEY, path=FLEET_FILE, bots=("ada", "ben"), own={},
        blank={}, reads={"ada": {KEY, "SECOND"}, "ben": {KEY}, "cleo": {"SECOND"}},
        old={OLD_KEY}, hides=(), replaces=True, what="key", value=NEW_KEY, changed_at=1.0,
        seen={("crew", bot): Seen(NEW) for bot in ("ada", "ben", "cleo")},
        check=FleetCheck((KeyResult("ada", KEY, "made-up", "fleet", result, ""),), None, 1, 0.1)), **fields})


def _with(*bot, has, old_in=()):
    return {**_change().seen, bot: Seen(has, old_in)}


ADA, CLEO, OTHERS = ("crew", "ada"), ("crew", "cleo"), ("others", "dan")
ADAS, CLEOS, DANS = (f"claudlobby --fleet {team} bot restart {bot}" for team, bot in (ADA, CLEO, OTHERS))
STARTED = "is not running, so what it gets has not been seen: `claudlobby --fleet {} connector keys list` says that once it runs"
AT_ADA = dict(bots=("ben",), own={"ada": str(ADAS_FILE)}, own_values={"ada": "made-up-third-key"}, source={"ada": "bot"})


@pytest.mark.parametrize("fields, says", [
    ({}, []),
    (dict(old=set()), None),                                    # there was none before it
    (dict(what="value"), None),                                  # nobody can delete a number
    (dict(kept=True, old={NEW_KEY}), None),
    # A bot has it, or may have it.
    (dict(seen=_with(*ADA, has=OLD, old_in=(KEY,))), ["ada runs with it"]),
    (dict(seen=_with(*ADA, has=NEW, old_in=("SECOND", "THIRD"))), [
        f"ada runs with it, as SECOND and THIRD, until it restarts: {ADAS}"]),
    (dict(seen=_with(*ADA, has=OLD, old_in=(KEY, "SECOND"))), [f"ada runs with it, as {KEY} and SECOND"]),
    (dict(seen=_with(*CLEO, has=NEW, old_in=("SECOND",))), ["cleo runs with it, as SECOND"]),
    (dict(seen=_with(*OTHERS, has=OLD, old_in=(KEY,))), [f"dan of others runs with it, as {KEY}, until it restarts: {DANS}"]),
    (dict(seen=_with(*OTHERS, has=NONE, old_in=("THIRD",))), [f"dan of others runs with it, as THIRD, until it restarts: {DANS}"]),
    (dict(seen=_with(*ADA, has=UNSEEN)), [f"what ada runs with could not be seen, so restart it: {ADAS}"]),
    (dict(seen=_with(*OTHERS, has=UNSEEN)), [f"what dan of others runs with could not be seen, so restart it: {DANS}"]),
    (dict(seen={}), [*(f"what {bot} runs with could not be seen, so restart it: claudlobby --fleet crew bot restart {bot}"
                       for bot in ("ada", "ben", "cleo")),
                     "whether a bot of another team runs with it is not known: no running bot could be looked at"]),
    (dict(seen=_with(*ADA, has=STOPPED)), [f"ada {STARTED.format('crew')}"]),
    (dict(seen=_with(*ADA, has=STOPPED), **AT_ADA), [f"ada {STARTED.format('crew')}"]),
    # Who has it counts, and not who declares it: any program of a session can use what is in there.
    (dict(seen=_with(*CLEO, has=OLD, old_in=(KEY,))), ["cleo runs with it, though it declares no use of it"]),
    (dict(seen=_with(*CLEO, has=UNSEEN)), [f"what cleo runs with could not be seen, so restart it: {CLEOS}"]),
    (dict(seen=_with(*ADA, has=NEW, old_in=("THIRD",))), [
        f"ada runs with it, as THIRD, though it declares no use of it, until it restarts: {ADAS}"]),
    *((dict(seen=_with(*CLEO, has=NONE, old_in=(name,))), [f"cleo runs with it, as {name}"])  # Claude's, or gh's, sign-in
      for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")),
    # One that does not run has nothing, and the files that it starts from are looked in. One that is to get the change is
    # named all the same.
    (dict(seen=_with(*CLEO, has=STOPPED)), []),
    (dict(seen=_with(*OTHERS, has=STOPPED)), []),
    (dict(seen=_with(*OTHERS, has=STOPPED), also=(Reader("dan of others", OTHERS, "linear"),)), [
        f"dan of others {STARTED.format('others')}"]),
    (dict(also=(Reader("the team others", why="its keys cannot be read"),)), [
        "whether the team others uses it is not known: its keys cannot be read"]),
    (dict(seen=_with(*ADA, has=OWN), **AT_ADA), []),
    (dict(seen=_with(*ADA, has=NONE), bots=("ben",), blank={"ada": ADAS_FILE}), []),
    # A channel read its token when it began, whatever its folder has by now.
    (dict(seen=_with(*ADA, has=NONE), channel=frozenset({"ada"})), [
        f"what ada's Telegram channel runs with is not in its session, and it read its token when it started, so restart it: {ADAS}"]),
    (dict(seen=_with(*ADA, has=NONE, old_in=("SECOND",)), channel=frozenset({"ada"})), ["ada runs with it, as SECOND"]),
    (dict(channel=frozenset({"ada"})), []),
    (dict(seen=_with("others", "ada", has=NONE), channel=frozenset({"ada"})), []),
    # A file has it, or may have it.
    (dict(written=[(ADAS_FILE, 4)]), [f"{ADAS_FILE} has it, in line 4, so replace or delete it there first"]),
    (dict(written=[(ADAS_FILE, 4), (FLEET_FILE, 1), (ADAS_FILE, 9)]), [
        f"{ADAS_FILE} has it, in lines 4, 9, so replace or delete it there first",
        f"{FLEET_FILE} has it, in line 1, so replace or delete it there first"]),
    *((dict(written=[(ADAS_FILE.with_name(name), 4)]), [
        f"{ADAS_FILE.with_name(name)} has it, in line 4, so replace or delete it there first, and restart the bots "
        "that start from it"])
      for name in ("settings.json", "settings.local.json", "managed-settings.json", ".claude.json", ".config.json")),
    (dict(written=[(ADAS_FILE.with_name("bot.conf"), 7)]), [
        f"{ADAS_FILE.with_name('bot.conf')} has it, in line 7, so replace or delete it first in the fleet's own files, which "
        "that one is made from"]),
    (dict(written=[(FLEET_FILE, 1)], shared=(FLEET_FILE,)), [
        f"{FLEET_FILE} has it, in line 1, and other bots read it there, so give them another one first"]),
    (dict(unreadable=[ADAS_FILE]), [f"{ADAS_FILE} could not be read, and may have it"]),
    (dict(named={ADAS_FILE: {FLEET_FILE}}), [f"{ADAS_FILE} has it too, and a file that the bots start from names that one, so give it another "
                               "one first"]),
    (dict(signed_in=True), ["this computer's GitHub sign-in is the same token, so sign `gh` in with another one first"]),
    # Which one it was is not known.
    (dict(old=set(), unclear=(FLEET_FILE, "$OTHER")), [f"what it was cannot be told from {FLEET_FILE}"]),
    (dict(unclear=(FLEET_FILE, "$OTHER")), [f"what it was cannot be told from {FLEET_FILE}"]),
    (dict(unclear=(FLEET_FILE, OLD_KEY)), []),                    # a bot was seen with what it looks like
    (dict(unclear=(ADAS_FILE, None), unreadable=[ADAS_FILE]), [f"{ADAS_FILE} could not be read, and may have it"]),
    # It is the same one.
    (dict(old={NEW_KEY}), ["this one looks like the same key"]),
    (dict(old={f"Bearer:{NEW_KEY}"}), ["this one looks like the same key"]),
    (dict(old={NEW_KEY[:-4]}), ["this one looks like the same key"]),
    (dict(old={OTHER_PEM}, value=PEM), [
        "whether this one is the same key cannot be told, since openssl cannot open one of the two, as with a passphrase: compare "
        "what `openssl pkey -in FILE -pubout` or `ssh-keygen -y -f FILE` prints for each"]),
    # The new one is not known to work.
    (dict(result="rejected"), ["this one is not known to work"]),
    (dict(result="no_answer"), ["this one is not known to work"]),
    (dict(check=None), ["this one is not known to work"]),
    *((dict(seen=_with(*ADA, has=has), restarted=restarted), ["ada has not been seen with this one"])
      for has in (NONE, ANOTHER) for restarted in ({"ada": None}, {"ada": "the restart failed"}, {})),
    (dict(result="rejected", seen=_with(*ADA, has=OLD, old_in=(KEY,))), ["ada runs with it", "this one is not known to work"]),
])
def test_an_old_key_can_go_only_when_nothing_here_has_it_or_may_have_it(fields, says):
    change = _change(**fields)
    assert change.keep == says
    text = "\n".join(connector_keys._after(KeyChanges([change]))[0])
    assert ("you can delete it" in text) == (says == []) and (f"Keep the old {KEY} valid" in text) == bool(says)
    assert all(why in text for why in says or ()) and OLD_KEY not in text and NEW_KEY not in text + repr(change)


@pytest.mark.parametrize("seen, restarted, late, says", [
    (Seen(OLD, (KEY,)), {}, True, f"has the old key in its session, though it declares no use of it. Only a restart takes it out: {CLEOS}"),
    (Seen(NONE, ("THIRD",)), {}, True, f"has the old key in its session, though it declares no use of it. Only a restart takes it "
     f"out: {CLEOS}"),
    (Seen(OLD, (KEY,)), {"cleo": "it did not come up"}, True, "has the old key in its session, though it declares no use of it. Only "
     f"a restart takes it out: {CLEOS}\n    Its restart reported: it did not come up."),
    (Seen(OLD, (KEY,)), {"cleo": None}, True, "was restarted and has the old key in its session."),
    (Seen(NONE), {"cleo": None}, False, "was restarted and no longer has the old key in its session."),
    (Seen(UNSEEN), {"cleo": None}, False, "was restarted and could not be looked at, so what it runs with is not known."),
])
def test_a_bot_that_declares_no_use_of_the_key_is_told_of_the_old_one_all_the_same(seen, restarted, late, says):
    change = _change(seen=_with(*CLEO, has=seen.has, old_in=seen.old_in), restarted=restarted, had_it={"cleo"})
    assert (change.late("cleo"), change.holders) == (late, ["cleo"] if late else [])
    assert f"\n  cleo {says}\n" in "\n".join(connector_keys._after(KeyChanges([change]))[0])


def test_a_bot_that_declares_no_use_of_a_number_is_not_told_of_an_old_one():
    assert _change(what="value", seen=_with(*CLEO, has=OLD, old_in=(KEY,))).holders == []


BLANK_ADA = dict(bots=("ben",), blank={"ada": str(ADAS_FILE)}, source={"ada": "bot"})
AGAIN = "claudlobby --fleet crew bot restart ada"


@pytest.mark.parametrize("fields, has, late, says", [
    ({}, NEW, False, "runs with the new key."),
    ({}, OLD, True, f"runs with the old key. It reads the new key when it is restarted: {AGAIN}"),
    ({}, ANOTHER, True, f"runs with another key. It reads the new key when it is restarted: {AGAIN}"),
    ({}, NONE, True, f"runs without {KEY}. It reads the new key when it is restarted: {AGAIN}"),
    ({}, UNSEEN, True, "could not be looked at, so what it runs with is not known. It reads the new key when it is restarted: "
     + AGAIN),
    ({}, STOPPED, False, "is not running, and when it starts it reads the new key."),
    # It has a value of its own.
    (AT_ADA, OWN, False, f"runs with the value of its own in {ADAS_FILE}."),
    (AT_ADA, ANOTHER, True, f"runs with another key. It reads the value of its own in {ADAS_FILE} when it is restarted: {AGAIN}"),
    ({**AT_ADA, "own_values": {}}, ANOTHER, False,                 # it is written in a form that only a shell reads
     f"runs with another key. It reads the value of its own in {ADAS_FILE} when it starts."),
    (AT_ADA, OLD, True, f"runs with the old key. It reads the value of its own in {ADAS_FILE} when it is restarted: {AGAIN}"),
    # A restart gives it nothing better when its own line has an old key, or one that nobody can tell.
    ({**AT_ADA, "own_values": {"ada": OLD_KEY}}, OLD, False,
     f"runs with the old key, which is the value of its own in {ADAS_FILE}."),
    ({**AT_ADA, "own_values": {"ada": OLD_KEY}}, ANOTHER, False,
     f"runs with another key. It reads the value of its own in {ADAS_FILE} when it starts."),
    ({**AT_ADA, "own_values": {}}, OLD, False,
     f"runs with the old key. It reads the value of its own in {ADAS_FILE} when it starts."),
    ({**AT_ADA, "own_values": {}, "restarted": {"ada": None}}, OLD, False,
     f"was restarted and runs with the old key, which is the value of its own in {ADAS_FILE}."),
    # Another line of that file has the old key, and its own one does not.
    ({**AT_ADA, "written": [(ADAS_FILE, 3)]}, OLD, True, "runs with the old key. It reads the value of its own"),
    # Claude's settings win over the session, so what that has is not what its connectors get.
    ({**AT_ADA, "source": {"ada": SETTINGS}}, OWN, False,
     f"gets the value of its own in {ADAS_FILE}, which wins over what its session has."),
    ({**AT_ADA, "source": {"ada": SETTINGS}, "restarted": {"ada": None}}, OWN, False,
     f"was restarted and gets the value of its own in {ADAS_FILE}, which wins over what its session has."),
    (AT_ADA, NONE, True, f"runs without {KEY}. It reads the value of its own in {ADAS_FILE} when it is restarted: {AGAIN}"),
    (AT_ADA, UNSEEN, False, "could not be looked at, so what it runs with is not known. It reads the value of its own in "
     f"{ADAS_FILE} when it starts."),
    (AT_ADA, STOPPED, False, f"is not running, and when it starts it reads the value of its own in {ADAS_FILE}."),
    # An empty line of its own hides the fleet's.
    (BLANK_ADA, NONE, False, f"runs without {KEY}."),
    (BLANK_ADA, OLD, True, "runs with the old key. It reads no key when it is restarted."),
    (BLANK_ADA, UNSEEN, False, "could not be looked at, so what it runs with is not known. It reads no key when it starts."),
    ({**BLANK_ADA, "source": {"ada": "env"}}, NONE, False, f"runs without {KEY}.\n    The line for {KEY} in {ADAS_FILE} is empty, "
     "and hides the one saved here. Delete that line and apply that with `claudlobby host update apply`, then restart it: "
     + AGAIN),
    # It is stopping, or it was restarted and something else won.
    (dict(stopping=frozenset({"ada"})), OLD, True, "runs with the old key, and is stopping. It reads the new key at its next start. "
     "If you take the stop back, restart it."),
    (dict(stopping=frozenset({"ada"})), NEW, False, "runs with the new key."),
    (dict(restarted={"ada": None}), NEW, False, "was restarted and runs with the new key."),
    (dict(restarted={"ada": None}), OLD, True, "was restarted and runs with the old key, so something in the files it starts from "
     f"wins over {FLEET_FILE}."),
    (dict(restarted={"ada": None}), ANOTHER, True, "was restarted and runs with another key, so something in the files it starts "
     f"from wins over {FLEET_FILE}."),
    (dict(restarted={"ada": None}), UNSEEN, True, "was restarted and could not be looked at, so what it runs with is not known. "
     "It reads the new key when it starts."),
    (dict(restarted={"ada": "it did not come up"}), OLD, True, f"runs with the old key. It reads the new key when it is restarted: "
     f"{AGAIN}\n    Its restart reported: it did not come up."),
])
def test_each_bot_is_told_as_it_was_seen(fields, has, late, says):
    change = _change(**fields, seen=_with(*ADA, has=has, old_in=(KEY,) if has == OLD else ()))
    said = connector_keys._stands(change, "ada")
    assert change.late("ada") == late and said.startswith(f"  ada {says}"), said
    assert (f"The line for {KEY} in {ADAS_FILE} is empty" in said) == ("blank" in fields)


# --- one look at the sessions ---------------------------------------------------


@pytest.fixture
def look(tmp_path, monkeypatch):
    """One look at ``ada``: what `bot list` says of its session, the process it is found with each time it is asked,
    and the variables of that."""
    def run(session: str, processes: list, variables: dict, **fields) -> KeyChange:
        asked = iter(processes)
        paths = SimpleNamespace(root=tmp_path, bot_runtime=tmp_path.joinpath, package=SimpleNamespace(installation=None))
        monkeypatch.setattr(connector_changes, "_sessions", lambda _root: ((), {ADA: (session, lambda: next(asked))}))
        monkeypatch.setattr(connector_changes, "_is_stopping", lambda *_: False)
        monkeypatch.setattr(connector_changes, "start_files", lambda _contexts: [])
        monkeypatch.setattr(session_environment, "read", lambda _process: {"PATH": "/bin", **variables})
        change = _change(context=SimpleNamespace(paths=paths, fleet=SimpleNamespace(name="crew", bots={})), **fields)
        KeyChanges([change]).look()
        return change
    return run


@pytest.mark.parametrize("changed_at, has, old", [
    (None, OLD, {OLD_KEY, "made-up-third-key"}),        # before the save, what a bot has is an old key
    (1.0, ANOTHER, {OLD_KEY}),                          # and after it, a key that came from elsewhere
])
def test_a_key_seen_before_the_save_is_an_old_one(look, changed_at, has, old):
    change = look("ready", [7, 7], {KEY: "made-up-third-key"}, changed_at=changed_at)
    assert (change.saw("ada").has, change.old) == (has, old)


@pytest.mark.parametrize("session, processes, has", [
    ("absent", [0, 0], STOPPED), ("absent", [None, None], STOPPED),
    ("absent", [7, 0], UNSEEN),                         # it was there a moment ago, so nobody knows what it is now
    ("absent", [0, 7], UNSEEN), ("ready", [7, 8], UNSEEN), ("unknown", [0, 0], UNSEEN), ("ready", [7, 7], NEW),
])
def test_a_bot_is_called_stopped_only_when_no_process_was_there(look, session, processes, has):
    assert look(session, processes, {KEY: NEW_KEY}).saw("ada").has == has


@pytest.mark.parametrize("variables, has", [({KEY: NEW_KEY}, OWN), ({}, OWN), ({KEY: "made-up-other"}, OWN), ({KEY: OLD_KEY}, OLD)])
def test_a_bot_with_a_value_in_claudes_settings_is_never_said_to_run_with_the_new_key(look, variables, has):
    """Claude puts that value over what the session has, which so does not show what a connector gets."""
    change = look("ready", [7, 7], variables, **{**AT_ADA, "source": {"ada": SETTINGS}})
    assert change.saw("ada").has == has and "the new key" not in connector_keys._stands(change, "ada")
    blank = look("ready", [7, 7], variables, **{**BLANK_ADA, "source": {"ada": SETTINGS}})
    assert blank.saw("ada").has == (OLD if has == OLD else NONE)


def test_a_session_that_hangs_holds_up_no_other():
    both = Barrier(2, timeout=20)  # each waits until the other was asked too
    assert _processes({who: ("ready", lambda: 7 + 0 * both.wait()) for who in (ADA, CLEO)}) == {ADA: 7, CLEO: 7}
