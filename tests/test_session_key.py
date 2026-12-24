"""Which key a bot has, and whether an old one can go (#3401), on plain data: no fleet and no terminal. And the
reader under it, on real processes that this test starts. Every key is made up."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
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
from claudlobby.connector_changes import (ANOTHER, NEW, NONE, OLD, OWN, SETTINGS, STOPPED, UNSEEN, KeyChange, Seen,
                                          _names_a_key, _processes, _told, start_files, what_it_has, written_in)
from claudlobby.env_tiers import Resolution
from claudlobby.key_checks import FleetCheck, KeyResult
from claudlobby.supervision_inventory import Adapter

KEY, OLD_KEY, NEW_KEY = "MADE_UP_KEY", "made-up-old-key-0001", "made-up-new-key-7q9z"
#: Old keys in the other forms a provider gives them. What stands before ``=`` or ``:`` looks like a variable's name.
FORMS = ("QWxhMADEb3BlUPsesOLDamZQ==", "madeupid7031:9secretOld5512", "madeUpOldKey4471Zx", "x9/made+up=old:key%22")
FLEET_FILE = Path("/home/example/fleet/.env")
ADAS_FILE = Path("/home/example/fleet/runtime/bots/ada/.env")


# --- the reader, on real processes ---------------------------------------------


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
    started = []

    def run(*command, **variables):
        started.append(subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env={
            "PATH": os.defpath, **variables}))
        return started[-1]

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
    process = start(claude, "-c", "input()", **variables)
    had = session_environment.read(process.pid)
    assert {name: had.get(name) for name in variables} == variables
    process.communicate(b"\n")
    assert session_environment.read(process.pid) is None


def test_a_pane_is_not_read_before_its_shell_has_become_claude(claude, start):
    """The shell's command line has the program's path in it, and its variables are not yet what the bot gets."""
    process = start("bash", "-c", f"read -r _; export {KEY}={NEW_KEY}; exec '{claude}' -c 'input()'", **{KEY: OLD_KEY})
    assert session_environment.read(process.pid) is None
    process.stdin.write(b"\n")
    process.stdin.flush()
    assert _comes(lambda: session_environment.read(process.pid))[KEY] == NEW_KEY


def test_a_program_that_is_not_claude_or_not_this_users_is_not_read(claude, start):
    assert session_environment.read(start(sys.executable, "-c", "input()", claude, **{KEY: OLD_KEY}).pid) is None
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
    start(claude, "-c", "input()", "--name", "ada", **{KEY: "made-up-by-hand"})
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
    assert written_in([path], {OLD_KEY}, True) == ([(path, line) for line in lines], [])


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
    written, unreadable = written_in([path], {old}, True)
    assert (written, unreadable) == ([(path, 2)], [])
    change = _change(old={old}, written=written)
    lines, rows = connector_keys._after(change)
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
    assert written_in([folder, tmp_path / "none", path / "under a file", path], {OLD_KEY}, True) == ([(path, 1)], [folder])


def test_every_file_a_bot_starts_from_is_looked_in(tmp_path, monkeypatch):
    from claudlobby.config import FleetConfig
    from tests.fixtures.fake_provider import bot

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(connector_changes, "managed_settings_path", lambda: tmp_path / "computer/managed-settings.json")
    ada = bot("ada", telegram=True, handle="ada_bot", secret_files={"BANK_FILE": "secrets/bank"})
    ada.account = "work"
    paths = SimpleNamespace(root=tmp_path / "root", fleet_config_dir=tmp_path / "crew", bot_runtime=tmp_path.joinpath)
    fleet = FleetConfig(name="crew", manager="ada", service_prefix="t", bots={"ada": ada},
                        accounts={"work": str(tmp_path / "work")})
    assert {str(path.relative_to(tmp_path)) for path in start_files([SimpleNamespace(paths=paths, fleet=fleet)])} == {
        "home/.env", "root/.env", "crew/.env", "ada/.env", "ada/bot.conf", "ada/.mcp.json", "ada/.claude/settings.json",
        "ada/.claude/settings.local.json", "work/settings.json", "work/.claude.json", "work/.config.json",
        "computer/managed-settings.json", "home/.claude/channels/telegram-ada_bot/.env", "crew/secrets/bank"}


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
AT_ADA = dict(bots=("ben",), own={"ada": str(ADAS_FILE)}, own_values={"ada": "made-up-third-key"}, source={"ada": "bot"})


@pytest.mark.parametrize("fields, says", [
    ({}, []),
    (dict(old=set()), None),                                    # there was none before it
    (dict(what="value"), None),                                  # nobody can delete a number
    (dict(kept=True, old={NEW_KEY}), None),
    # A bot has it, or may have it.
    (dict(seen=_with(*ADA, has=OLD, old_in=(KEY,))), ["ada runs with it"]),
    (dict(seen=_with(*ADA, has=NEW, old_in=("SECOND", "THIRD"))), ["ada runs with it, as SECOND"]),
    (dict(seen=_with(*ADA, has=OLD, old_in=(KEY, "SECOND"))), [f"ada runs with it, as {KEY} and SECOND"]),
    (dict(seen=_with(*CLEO, has=NEW, old_in=("SECOND",))), ["cleo runs with it, as SECOND"]),
    (dict(seen=_with(*OTHERS, has=OLD, old_in=(KEY,))), [f"dan of others runs with it, as {KEY}"]),
    (dict(seen=_with(*OTHERS, has=NONE, old_in=("THIRD",))), ["dan of others runs with it, as THIRD"]),
    (dict(seen=_with(*ADA, has=UNSEEN)), ["what ada runs with could not be seen"]),
    (dict(seen=_with(*OTHERS, has=UNSEEN)), ["what dan of others runs with could not be seen"]),
    (dict(seen={}), ["what ada runs with could not be seen", "what ben runs with could not be seen",
                     "whether a bot of another team runs with it is not known: no running bot could be looked at"]),
    (dict(seen=_with(*ADA, has=STOPPED)), ["ada is not running, so what it gets has not been seen"]),
    (dict(seen=_with(*ADA, has=STOPPED), **AT_ADA), ["ada is not running, so what it gets has not been seen"]),
    # A bot that does not use it, or not by that name, is no reason, and its files are searched all the same.
    (dict(seen=_with(*CLEO, has=OLD, old_in=(KEY,))), []),
    (dict(seen=_with(*CLEO, has=UNSEEN)), []),
    (dict(seen=_with(*CLEO, has=STOPPED)), []),
    (dict(seen=_with(*ADA, has=NEW, old_in=("THIRD",))), []),
    (dict(seen=_with(*OTHERS, has=STOPPED)), []),
    (dict(seen=_with(*ADA, has=OWN), **AT_ADA), []),
    (dict(seen=_with(*ADA, has=NONE), bots=("ben",), blank={"ada": ADAS_FILE}), []),
    # A channel read its token when it began, whatever its folder has by now.
    (dict(seen=_with(*ADA, has=NONE), channel=frozenset({"ada"})), [
        "what ada's Telegram channel runs with is not in its session, and it read its token when it started"]),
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
    # Which one it was is not known.
    (dict(old=set(), unclear=(FLEET_FILE, "$OTHER")), [f"what it was cannot be told from {FLEET_FILE}"]),
    (dict(unclear=(FLEET_FILE, "$OTHER")), [f"what it was cannot be told from {FLEET_FILE}"]),
    (dict(unclear=(FLEET_FILE, OLD_KEY)), []),                    # a bot was seen with what it looks like
    (dict(unclear=(ADAS_FILE, None), unreadable=[ADAS_FILE]), [f"{ADAS_FILE} could not be read, and may have it"]),
    # It is the same one.
    (dict(old={NEW_KEY}), ["this one looks like the same key"]),
    (dict(old={f"Bearer:{NEW_KEY}"}), ["this one looks like the same key"]),
    (dict(old={NEW_KEY[:-4]}), ["this one looks like the same key"]),
    # The new one is not known to work.
    (dict(result="rejected"), ["this one is not known to work"]),
    (dict(result="no_answer"), ["this one is not known to work"]),
    (dict(check=None), ["this one is not known to work"]),
    (dict(seen=_with(*ADA, has=NONE), restarted={"ada": None}), ["ada was restarted and was not seen with this one"]),
    (dict(seen=_with(*ADA, has=ANOTHER), restarted={"ada": None}), ["ada was restarted and was not seen with this one"]),
    (dict(seen=_with(*ADA, has=NONE), restarted={"ada": "the restart failed"}), []),  # and has no old one all the same
    (dict(result="rejected", seen=_with(*ADA, has=OLD, old_in=(KEY,))), ["ada runs with it", "this one is not known to work"]),
])
def test_an_old_key_can_go_only_when_nothing_here_has_it_or_may_have_it(fields, says):
    change = _change(**fields)
    assert change.keep == says
    text = "\n".join(connector_keys._after(change)[0])
    assert ("You can delete it" in text) == (says == []) and ("Keep the old key valid" in text) == bool(says)
    assert all(why in text for why in says or ()) and OLD_KEY not in text and NEW_KEY not in text + repr(change)


@pytest.mark.parametrize("seen, unused, says", [
    ({CLEO: Seen(OLD, (KEY,))}, ["cleo"], " cleo still has it too, until its next start, though nothing it declares uses it."),
    ({CLEO: Seen(OLD, (KEY,)), ("crew", "dot"): Seen(OLD, (KEY,))}, ["cleo", "dot"],
     " cleo and dot still have it too, until their next start, though nothing they declare uses it."),
    ({ADA: Seen(NEW, ("THIRD",))}, ["ada"], " ada still has it too, until its next start, though nothing it declares uses it."),
    ({CLEO: Seen(NEW, (KEY, "SECOND"))}, [], None),      # it uses the second name, so it is a reason to keep it
    ({OTHERS: Seen(OLD, (KEY,))}, [], None),               # and what another team's bot uses is not known here
    ({CLEO: Seen(UNSEEN)}, [], " What cleo runs with could not be seen."),
    ({CLEO: Seen(UNSEEN), ADA: Seen(NEW, ("THIRD",))}, ["ada"], " ada still has it too, until its next start, though nothing it "
     "declares uses it. What cleo runs with could not be seen."),
    ({CLEO: Seen(STOPPED)}, [], ""),
    ({}, [], ""),
])
def test_a_bot_that_has_an_old_key_and_does_not_use_it_is_told_and_keeps_nothing_back(seen, unused, says):
    change = _change(seen={**_change().seen, **seen})
    last = connector_keys._after(change)[0][-1]
    assert change.unused_in == unused
    assert change.unused_not_seen == (["cleo"] if change.saw("cleo").has == UNSEEN else [])
    assert last.startswith("Keep the old key valid") if says is None else last.endswith(f"unless something else uses it.{says}")


def test_bots_that_do_not_use_a_key_and_could_not_be_seen_are_told_together():
    change = _change(reads={**_change().reads, "dot": set()})
    change.seen.pop(CLEO)
    assert change.unused_not_seen == ["cleo", "dot"] and change.keep == []
    assert connector_keys._after(change)[0][-1].endswith("it. What cleo and dot run with could not be seen.")
    assert _change(what="value", seen={}).unused_not_seen == []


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
        paths = SimpleNamespace(root=tmp_path, bot_runtime=tmp_path.joinpath)
        monkeypatch.setattr(connector_changes, "_sessions", lambda _root: ((), {ADA: (session, lambda: next(asked))}))
        monkeypatch.setattr(connector_changes, "_is_stopping", lambda *_: False)
        monkeypatch.setattr(connector_changes, "start_files", lambda _contexts: [])
        monkeypatch.setattr(session_environment, "read", lambda _process: {"PATH": "/bin", **variables})
        change = _change(context=SimpleNamespace(paths=paths, fleet=SimpleNamespace(name="crew")), **fields)
        change.look()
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
