"""``connector keys set --window`` (#3404): what the terminal says, when the command ends, and what it says then.

No browser opens. A program in place of ``open`` keeps the address that it was given, and ``Page`` asks from a thread what the
page would ask, over the real address and with the code from the terminal. The command and its server are the real ones. So is the
program that has the typed keys, on the test team of ``key_crew`` with its fake provider, wherever a test looks at a file, at a
save that is under way or at a program that cannot begin. Elsewhere a ``StandIn`` says what it would. Every key is made up.
``test_connector_link_window.py`` has the same for `connector link github`.
"""

from __future__ import annotations

from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("uvicorn")
from claudlobby.command_result import CommandFailure
from claudlobby.commands import connector_keys, connector_keys_window
from claudlobby.dotenv import read
from claudlobby.plane import key_process
from claudlobby.plane.key_page import OPEN_PATH, WINDOW_PATH
from tests.fixtures.fake_provider import fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import BEFORE, FLEET, KEY, NEW_KEY, OLD_KEY, scripted
from tests.test_connector_keys import _events, crew, NOWHERE  # noqa: F401 - a fixture
from tests.test_key_process import ENTRY, WAIT_S
from tests.test_key_window import _host

LIST = f"`claudlobby --fleet {FLEET} connector keys list`"
NOTHING = "Nothing was changed."


def _all_saved(*keys: dict, **more) -> dict:
    return {"state": "saved", "is_saved": True, "keys": list(keys), "restarts": {"now": [], "left_alone": []}, **more}


def _standing(bot: str, runs_with: str) -> dict:
    return {"bot": bot, "reads": "fleet", "runs_with": runs_with, "may_use_the_old_one": runs_with == "old", "stopping": False,
            "restarted": True, "problem": None}


def _saved(name: str, **more) -> dict:
    """What that has for one key."""
    return {"name": name, "saved_already": False, "keep_the_old_one": None, "not_looked_in": [], "gaps": [], "standing": [
        _standing(bot, has) for bot, has in more.pop("run", {}).items()], **more}


#: The states that a step goes through, and those with which the program ends by itself.
UNDER_WAY, LAST = ("checking", "fetching", "saving", "restarting"), ("saved", "linked", "forgotten")


class StandIn:
    """In place of the program that ``KeyProcess`` starts, and that has the typed keys: it takes the same lines, and answers a
    step with the states that ``answers`` has for it. ``test_key_process`` and ``test_key_window`` have what the real one does."""

    def __init__(self):
        self.answers = {"open": [{"state": "ready"}], "enter": [{"state": "checking"}, {"state": "checked", "number": 1}],
                        "save": [{"state": "restarting", "is_saved": True}]}
        self.began, self._said, self._saves = None, None, False

    def begin(self, _program, *, cwd, stdin, stdout, start_new_session) -> StandIn:
        assert (cwd, stdin, stdout, start_new_session) == ("/", subprocess.PIPE, subprocess.PIPE, True)
        (asked, its), (ours, said) = os.pipe(), os.pipe()
        self.stdin, self.stdout, self._said = open(its, "wb"), open(ours, "rb"), open(said, "wb")
        threading.Thread(target=self._answer, args=(open(asked, "rb"),), daemon=True).start()
        return self

    def _answer(self, asked) -> None:
        with asked:
            self.began = json.loads(asked.readline())
            for line in asked:
                step = json.loads(line)["step"]
                for state in self.answers.get(step, [{"state": "failed", "why": f"no answer to {step}"}]):
                    self.says(state)
        if not self._saves:  # which it would finish first
            self.dies()

    def says(self, state: dict) -> None:
        self._saves = state["state"] == "restarting"
        is_done, is_last = state["state"] not in UNDER_WAY, state["state"] in LAST
        self._said.write(json.dumps({"state": state, "is_done": is_done, "is_last": is_last}).encode() + b"\n")
        self._said.flush()
        if is_last:
            self.dies()

    def dies(self) -> None:
        if self._said:
            self._said.close()

    def terminate(self) -> None:
        """It hears the same from its end of the pipe, which is closed right after this."""

    def wait(self) -> int:
        return 0


@pytest.fixture
def stand_in(monkeypatch):
    program = StandIn()
    monkeypatch.setattr(key_process, "subprocess", SimpleNamespace(Popen=program.begin, PIPE=subprocess.PIPE))
    yield program
    program.dies()


class Page:
    """What the page asks, in a browser that opened the address."""

    def __init__(self, opened: Path, shown: list[str], over: threading.Event):
        self._opened, self._shown, self._over = opened, shown, over
        self.token, self.at, self.seen = "", 0, []

    def until(self, true, what: str) -> None:
        deadline = time.monotonic() + WAIT_S
        while not true():
            assert time.monotonic() < deadline and not self._over.is_set(), f"never: {what}"
            time.sleep(0.01)

    @property
    def address(self) -> str:
        return self._opened.read_text().strip()

    @property
    def code(self) -> str:
        return next(line for line in self._shown if "this code:" in line).partition(":")[2].strip()

    def ask(self, path: str, body: dict | None = None) -> tuple[int, str]:
        at = self.address.removeprefix("http://").partition("/")[0]
        connection = HTTPConnection(at, timeout=WAIT_S)
        connection.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), {
            "Origin": f"http://{at}", "Content-Type": "application/json", "X-Key-Window": self.token})
        answer = connection.getresponse()
        said = answer.status, answer.read().decode()
        connection.close()
        return said

    def opens(self) -> None:
        """The program in place of ``open`` makes its file first and writes the address after that: wait for the address."""
        self.until(lambda: self._opened.exists() and self.address, "that a browser opens")

    def let_in(self) -> None:
        self.opens()
        status, said = self.ask(OPEN_PATH, {"code": self.code})
        assert status == 200 and json.loads(said)["state"] == "open"
        self.token = json.loads(said)["token"]

    def step(self, step: str, **given) -> dict:
        """The state at once."""
        status, said = self.ask(WINDOW_PATH, {"step": step, **given})
        assert status == 200, said
        self.at = json.loads(said).get("at", self.at)
        self.seen.append(json.loads(said))
        return self.seen[-1]

    def go(self, step: str, *, to: str = "", **given) -> dict:
        """The state once it is settled, or at ``to``."""
        state = self.step(step, **given)
        while state["state"] in ("started", *UNDER_WAY) and state["state"] != to:
            state = self.step("state", seen=self.at)
        return state

    def types(self, value: str, fake) -> dict:  # noqa: F811
        self.let_in()
        assert self.go("open")["state"] == "ready"
        checked = self.go("enter", values={KEY: value}, shown=[_host(fake)])
        assert checked["state"] == "checked", checked
        return checked

    def saves(self, value: str, fake, *, to: str = "") -> dict:  # noqa: F811
        """All that a person does for one key."""
        return self.go("save", to=to, number=self.types(value, fake)["number"])


def _opens_with(monkeypatch, program: str) -> None:
    monkeypatch.setattr(connector_keys_window, "MAC_OPENS" if sys.platform == "darwin" else "LINUX_OPENS", program)


@pytest.fixture
def window(crew, fake, monkeypatch, capsys, tmp_path):  # noqa: F811
    """Run the command while ``does`` is what the person does in the browser: its status, its output, what the terminal
    showed, and the page."""
    from claudlobby.__main__ import main

    opened, program = tmp_path / "opened", tmp_path / "browser"
    program.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> '{opened}'\n")
    program.chmod(0o755)
    _opens_with(monkeypatch, str(program))
    for name in ("SSH_CONNECTION", "SSH_TTY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DISPLAY", ":0")  # which Linux asks for
    monkeypatch.setattr(connector_keys_window, "_LAST_LOOK_S", 0.2)

    def run(does=lambda _page: None, *words, as_json: bool = False, link: bool = False, computer: Path | None = None, **given):
        monkeypatch.setattr(key_process, "_ENTRY", ENTRY.replace("{given!r}", repr(
            {"folder": str(tmp_path), "base": fake.base, **given})))
        shown, over, went_wrong = [], threading.Event(), []
        monkeypatch.setattr(connector_keys, "open_terminal", lambda piped: scripted((), shown))
        page = Page(opened, shown, over)

        def person() -> None:
            try:
                does(page)
                if not over.wait(WAIT_S):
                    raise AssertionError("the command never ended")
            except BaseException as exc:  # noqa: BLE001 - the test has to hear of it, and the command to end
                went_wrong.append(exc)
                if not over.is_set():
                    signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)

        thread = threading.Thread(target=person)
        thread.start()
        command = ["link", "github", *words] if link else ["keys", "set", *(words or [KEY]), "--window"]
        command = ["--root", str(crew.root), "--fleet", FLEET, "connector", *command]
        if computer:  # its own link to GitHub, for no team
            command = ["--root", str(computer), "host", "github", "link"]
        try:
            status = main([*command, *(["--json"] if as_json else [])])
        finally:
            over.set()
            thread.join()
        if went_wrong:
            raise went_wrong[0]
        said = capsys.readouterr()
        return status, said.out + said.err, "\n".join(shown), page
    run.opened = opened
    return run


def _interrupt() -> None:
    signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)


def _close_the_terminal(page: Page) -> None:
    page.until(lambda: signal.getsignal(signal.SIGHUP) is not signal.SIG_DFL, "that the command hears of it")
    signal.pthread_kill(threading.main_thread().ident, signal.SIGHUP)


# --- start to end ------------------------------------------------------------------------


def test_a_key_goes_from_the_browser_to_the_file_and_stands_nowhere_else(crew, window, fake, tmp_path):  # noqa: F811
    (tmp_path / "update").touch()  # with which the stand-in for the service's proof refuses each step

    def person(page: Page) -> None:
        page.opens()
        assert [page.ask(path)[0] for path in (OPEN_PATH, "/key/window.js", "/key/window.css")] == [200] * 3
        assert page.saves(NEW_KEY, fake)["state"] == "saved"
        assert next(one for one in page.seen if one["state"] == "ready")["key"] == KEY

    status, out, shown, page = window(person)
    assert (status, out.splitlines()) == (0, [
        f"{KEY} is saved for {FLEET}, in {crew.level}.",
        f"Keep the old {KEY} valid at its provider: lead runs with it, though it declares no use of it.",
        f"How the bots stand: {LIST}"])
    assert crew.level.read_text() == BEFORE.replace(OLD_KEY, NEW_KEY)
    assert _events(crew, "key_changed") == [
        ("key_changed", {"key": KEY, "level": "fleet", "action": "set", "by": "window"})]
    # The terminal has the address and the code before a browser opens, and shows nothing of what is typed there from then on.
    lines = [line for line in shown.splitlines() if line]
    assert lines[1:3] == [f"The window is at {page.address}", f"  It asks for this code:  {page.code}"]
    assert "Ctrl-C" in lines[3] and lines[4:] == ["(what is typed from here on is not shown)"]
    # The address holds no secret, and the key, the code and the window's token are in no file, answer or line besides.
    assert page.address.startswith("http://127.0.0.1:") and page.address.endswith(f"/{OPEN_PATH[1:]}")
    said = {"output": out, "terminal": shown, "address": page.address, "page": json.dumps(page.seen)} | {
        str(path): path.read_bytes().decode(errors="replace") for path in tmp_path.rglob("*") if path.is_file()}
    code = page.code.replace(" ", "")
    has = {what: [where for where, text in said.items() if it in text or it in text.replace(" ", "")]
           for what, it in {"key": NEW_KEY, "code": code, "token": page.token}.items()}
    assert has == {"key": [str(crew.level)], "code": ["terminal"], "token": []}
    with pytest.raises(ConnectionRefusedError):
        page.ask(OPEN_PATH)
    # The command is admitted since its start, and an update waits for it: nothing that is typed is lost to one that begins.
    assert not (tmp_path / "admitted").exists()


def test_a_list_for_one_bot_with_json(crew, window, stand_in):  # noqa: F811
    left = [{"name": "ANOTHER", "why": "made up"}, {"line": 3, "why": "made up"}]
    stand_in.answers["save"] = [_all_saved(_saved(KEY, run={"writer": "new"}, keep_the_old_one=["one"]),
                                           _saved("THERE_ALREADY", saved_already=True), left=left)]

    def person(page: Page) -> None:
        page.let_in()
        page.go("save", number=1)

    status, out, _shown, _page = window(person, "--bot", "writer", as_json=True)
    assert stand_in.began == {"is_admitted": True, "link": None, "row": {"fleet": FLEET, "bot": "writer", "key": None}}
    assert status == 0 and json.loads(out)["data"] == {
        "fleet": FLEET, "level": "bot", "bot": "writer", "file": str(crew.paths.bot_runtime("writer") / ".env"),
        "left_out": ["ANOTHER"], "keys": [
            {"key": KEY, "saved": True, "already_saved": False, "bots": [_standing("writer", "new")],
             "keep_the_old_one": ["one"], "not_looked_in": [], "gaps": []},
            {"key": "THERE_ALREADY", "saved": False, "already_saved": True, "bots": [], "keep_the_old_one": None,
             "not_looked_in": [], "gaps": []}]}


def test_the_page_can_ask_for_the_last_state(window, stand_in, monkeypatch):
    monkeypatch.setattr(connector_keys_window, "_LAST_LOOK_S", 30)

    def person(page: Page) -> None:
        page.let_in()
        assert page.go("save", to="restarting", number=1)["state"] == "restarting"
        stand_in.says(_all_saved(_saved(KEY)))
        page.until(_is_the_process_gone, "the process's end")
        time.sleep(0.3)
        assert page.step("state", seen=page.at)["state"] == "saved"

    status, out, _shown, _page = window(person)
    assert status == 0 and " is saved for " in out


def test_a_page_that_never_asks_again_holds_nothing_up(crew, window, fake):  # noqa: F811
    crew.slow_restart.touch()
    status, out, _shown, _page = window(lambda page: page.saves(NEW_KEY, fake, to="restarting"), KEY, "--bot", "writer",
                                        as_json=True)
    # The file that the command names is the one that the program wrote.
    own, said = crew.paths.bot_runtime("writer") / ".env", json.loads(out)["data"]
    assert (status, said["level"], said["file"], said["keys"][0]["saved"]) == (0, "bot", str(own), True)
    assert read(own)[KEY] == NEW_KEY and crew.level.read_text() == BEFORE


def _is_the_process_gone(at_most: float = 0) -> bool:
    """Whether the window's process has ended, or does within ``at_most`` seconds. No other thread has the name of its own."""
    until = time.monotonic() + at_most
    while (runs := any(one.name == "key-process" for one in threading.enumerate())) and time.monotonic() < until:
        time.sleep(0.01)
    return not runs


def test_without_a_browser_the_address_on_the_terminal_does(window, stand_in, monkeypatch):
    _opens_with(monkeypatch, "/nowhere/open")

    def person(page: Page) -> None:
        page.until(lambda: any("at http" in line for line in page._shown), "the address")
        window.opened.write_text(next(line for line in page._shown if "at http" in line).partition(" at ")[2])
        page.let_in()
        page.step("end")

    assert window(person)[0] == 0


# --- where it cannot work ---------------------------------------------------------------------


@pytest.fixture
def no_window(window, monkeypatch):
    """The same command, where neither a browser nor a process may start."""
    def never(*_a, **_k):
        raise AssertionError("a process began")

    def run(*words, **more):
        monkeypatch.setattr(key_process, "KeyProcess", never)
        status, out, shown, _page = window(lambda _page: None, *words, **more)
        assert not window.opened.exists()
        return status, out, shown
    return run


@pytest.mark.parametrize("name", ["SSH_CONNECTION", "SSH_TTY"])
def test_over_ssh_the_browser_would_be_on_the_wrong_computer(no_window, monkeypatch, name):
    monkeypatch.setenv(name, "x")
    status, out, _shown = no_window()
    assert status == 2 and "signed in from another computer" in out and "leave --window out" in out


@pytest.mark.parametrize("screen", ["DISPLAY", "WAYLAND_DISPLAY", None])
def test_linux_needs_a_screen(no_window, monkeypatch, screen):
    for name in ("DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    if screen:
        monkeypatch.setenv(screen, "x")
        monkeypatch.setattr(connector_keys_window, "at_a_terminal", lambda *_a, **_k: pytest.fail("a screen", pytrace=False))
    monkeypatch.setattr(sys, "platform", "linux")
    if screen:
        with pytest.raises(pytest.fail.Exception):
            no_window()
    else:
        status, out, _shown = no_window()
        assert status == 2 and "no screen" in out and "leave --window out" in out


@pytest.mark.parametrize("words", [[KEY, "OTHER"], [KEY, "--stdin"], [KEY, "--file", "x"], ["--stdin"]])
def test_it_takes_one_name_or_none_and_no_value(no_window, words):
    status, out, _shown = no_window(*words)
    assert status == 2 and "one key's name or none with --window" in out and "nothing was changed" in out


def test_a_name_is_needed_without_it(capsys):
    from claudlobby.__main__ import main

    assert main(["--fleet", FLEET, "connector", "keys", "set"]) == 2
    out = "".join(capsys.readouterr())
    assert "the name of each key, or --window" in out and "nothing was changed" in out


def test_with_no_terminal_there_is_nowhere_to_show_the_code(no_window, monkeypatch):
    real = connector_keys.open_terminal
    monkeypatch.setattr(connector_keys_window, "at_a_terminal", lambda *given, **named: (
        monkeypatch.setattr(connector_keys, "open_terminal", real), connector_keys.at_a_terminal(*given, **named))[1])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    status, out, shown = no_window()
    assert status == 2 and "there is none here" in out and shown == ""


def test_a_bot_is_refused_before_anything_starts(no_window, monkeypatch):
    def refuses(_root):
        raise CommandFailure("conflict", "a bot may not")

    monkeypatch.setattr("claudlobby.commands.operator_context.require_operator_context", refuses)
    status, out, shown = no_window()
    assert status == 4 and "a bot may not" in out and "this code" not in shown


def test_what_the_window_cannot_take_is_said_before_a_browser_opens(crew, window):  # noqa: F811
    for bot in ("writer", "tester"):
        (crew.paths.bot_runtime(bot) / ".env").write_text(f"{KEY}=lin-made-up-own-{bot}\n")
    status, out, shown, _page = window()
    assert status == 4 and f"the window cannot open: {KEY}: each bot that uses it has a line of its own" in out
    assert "nothing was changed" in out and "this code" not in shown and not window.opened.exists() and _is_the_process_gone(10)


def test_a_process_that_never_begins_is_said_too(window, monkeypatch):
    begin = key_process.KeyProcess.__init__
    monkeypatch.setattr(key_process.KeyProcess, "__init__", lambda self, *given, **more: (
        monkeypatch.setattr(key_process, "_ENTRY", "raise SystemExit(1)"), begin(self, *given, **more))[1])
    status, out, _shown, _page = window()
    assert status == 4 and "the window cannot open: it stopped at once" in out and not window.opened.exists()


def test_no_address_for_it_is_said(window, stand_in, monkeypatch):
    monkeypatch.setattr("uvicorn.Server.run", lambda *_a, **_k: None)
    status, out, _shown, _page = window()
    assert status == 6 and "no address could be opened" in out and "leave --window out" in out and _is_the_process_gone(10)


# --- its end ----------------------------------------------------------------------------------------


def _up_to(where: str, page: Page) -> None:
    page.opens()
    if where != "the code":
        page.let_in()
        page.go("open")
    if where in ("checking", "checked"):
        page.go("enter", to=where, values={KEY: NEW_KEY}, shown=[])


def test_a_key_that_was_typed_is_not_saved_by_ctrl_c(crew, window, fake):  # noqa: F811
    status, out, _shown, _page = window(lambda page: (page.types(NEW_KEY, fake), _interrupt()))
    assert status == 4 and "interrupted; nothing was changed" in out and _is_the_process_gone(10)
    assert crew.level.read_text() == BEFORE and _events(crew, "key_changed") == []


@pytest.mark.parametrize("where", ["the code", "ready", "checking"])
def test_ctrl_c_ends_it_and_changes_nothing(window, stand_in, where):
    if where == "checking":
        stand_in.answers["enter"].pop()
    status, out, _shown, page = window(lambda page: (_up_to(where, page), _interrupt()))
    assert status == 4 and "interrupted; nothing was changed" in out and _is_the_process_gone(10)
    with pytest.raises(ConnectionRefusedError):
        page.ask(OPEN_PATH)


def test_not_now_ends_it_and_changes_nothing(window, stand_in):
    status, out, _shown, _page = window(lambda page: (_up_to("checked", page), page.step("end")))
    assert (status, out.strip()) == (0, NOTHING)


def test_ctrl_c_during_the_save_finishes_that_and_restarts_no_further_bot(crew, window, fake):  # noqa: F811
    crew.slow_restart.touch()
    status, out, shown, _page = window(lambda page: (page.saves(NEW_KEY, fake, to="restarting"), _interrupt()))
    assert status == 0 and "The save has begun, so it is finished first." in shown
    assert out.startswith(f"{KEY} is saved for ") and f"\nwriter still runs without it.\nHow the bots stand: {LIST}\n" in out
    assert read(crew.level)[KEY] == NEW_KEY and _events(crew, "key_changed")


@pytest.mark.parametrize("state, is_done", [
    ({"state": "started", "step": "enter"}, False), ({"state": "started", "step": "save"}, True), ({"state": "saving"}, True),
    ({"state": "restarting", "is_saved": True}, True), ({"state": "lost", "may_be_saved": True}, True),
    ({"state": "lost", "may_be_saved": False}, False), ({"state": "refused", "is_saved": False}, False)])
def test_a_save_that_has_begun_counts_as_a_change(state, is_done):
    assert connector_keys_window._Window.is_done.fget(SimpleNamespace(state=state)) is is_done


def test_a_second_ctrl_c_does_not_say_that_nothing_changed(window, stand_in):
    def person(page: Page) -> None:
        page.let_in()
        page.go("save", to="restarting", number=1)
        _interrupt()
        page.until(lambda: any("finished first" in line for line in page._shown), "that it hears of the first")
        _interrupt()

    status, out, _shown, _page = window(person)
    assert status == 4 and "nothing was changed" not in out
    assert f"interrupted; what was done until then stands: {LIST} shows which keys are there" in out


def test_a_closed_terminal_ends_it(window, stand_in):
    before = signal.getsignal(signal.SIGHUP)
    status, out, _shown, _page = window(lambda page: (_up_to("ready", page), _close_the_terminal(page)))
    assert status == 6 and "nothing was changed" in out and signal.getsignal(signal.SIGHUP) == before


def test_a_save_goes_on_with_its_restarts_when_the_terminal_is_closed(crew, window, fake):  # noqa: F811
    crew.slow_restart.touch()
    before = signal.getsignal(signal.SIGHUP)
    status, out, _shown, _page = window(lambda page: (page.saves(NEW_KEY, fake, to="restarting"), _close_the_terminal(page)),
                                        as_json=True)
    assert status == 0 and signal.getsignal(signal.SIGHUP) == before and read(crew.level)[KEY] == NEW_KEY
    [key] = json.loads(out)["data"]["keys"]
    assert (key["key"], key["saved"]) == (KEY, True) and [bot["restarted"] for bot in key["bots"]] == [True, True]


def test_a_window_that_nobody_uses_ends_by_itself(window, stand_in):
    status, out, _shown, _page = window(lambda page: (_up_to("the code", page), stand_in.says({"state": "forgotten"})))
    assert (status, out.strip()) == (0, f"{NOTHING} The window ends 15 minutes after its last answer.")


def test_a_program_that_dies_before_a_save_is_not_told_as_a_choice(window, stand_in):
    stand_in.answers["enter"].pop()
    status, out, _shown, _page = window(lambda page: (_up_to("checking", page), stand_in.dies()))
    assert status == 6 and "the window stopped before its end; nothing was changed" in out and LIST not in out


def test_one_that_dies_while_it_saves_may_have_saved(crew, window, fake, monkeypatch):  # noqa: F811
    crew.slow_restart.touch()
    made: list = []
    begin = key_process.KeyProcess.__init__
    monkeypatch.setattr(key_process.KeyProcess, "__init__", lambda self, *given, **more: (made.append(self), begin(
        self, *given, **more))[1])

    def person(page: Page) -> None:
        page.saves(NEW_KEY, fake, to="restarting")
        os.kill(made[0]._process.pid, signal.SIGKILL)

    status, out, _shown, _page = window(person)
    assert status == 6 and "the window stopped while it saved, so what you entered may be in " in out and LIST in out


def test_the_end_says_whether_each_old_one_can_go_and_who_runs_without_a_new_one():
    # The page has it too, but it is gone once that is closed, and no command says it again later.
    ended = SimpleNamespace(fleet=FLEET, bot=None, level="fleet", path="/made-up/.env", is_done=True, state={
        "state": "saved",
        "restarts": {"now": ["coder", "writer"], "left_alone": ["tester"], "stopping": ["lead"], "not_running": []},
        "keys": [_saved(KEY, keep_the_old_one=[], run={"writer": "new", "tester": "none", "lead": "old"}),
                 _saved("ALSO_A_KEY", keep_the_old_one=["one", "two"], run={"writer": "old", "coder": "not_known"}),
                 _saved("AN_ID"), _saved("THERE_ALREADY", saved_already=True)]})
    lines = connector_keys_window._end(ended).lines
    assert "\n".join(lines) + "\n" == (
        f"{KEY}, ALSO_A_KEY and AN_ID are saved for {FLEET}, in /made-up/.env.\n"
        f"THERE_ALREADY was there already, in /made-up/.env.\n{NOWHERE}"
        f"Keep the old ALSO_A_KEY valid at its provider:\n  - one.\n  - two.\n"
        f"writer and tester still run without at least one of them.\nHow the bots stand: {LIST}\n")


def test_where_all_was_there_already_nothing_is_said_to_be_saved():
    ended = SimpleNamespace(fleet=FLEET, bot=None, level="fleet", path="/made-up/.env", is_done=True, state=_all_saved(
        _saved(KEY, saved_already=True)))
    assert connector_keys_window._end(ended).lines == (
        f"{KEY} was there already, in /made-up/.env.", f"How the bots stand: {LIST}")


class _Runs:
    """A process as `_wait` has it. ``left`` is how often it says that it runs, before it ends by itself."""

    def __init__(self, left: int, *, stop=lambda: None):
        self.left, self.stop, self.was_ended = left, stop, False

    @property
    def is_running(self) -> bool:
        self.left -= 1
        return self.left >= 0

    def end(self) -> None:
        self.left, self.was_ended = 0, True


def test_a_page_that_comes_back_while_it_is_asked_for_is_waited_for():
    """Its process is another one than the one that was asked first, and by then it is not away any more."""
    second = _Runs(3)
    window = SimpleNamespace(process=_Runs(0), is_done=False, state={})

    class Door:
        @property
        def is_away(self) -> bool:
            window.process = second
            return False

    connector_keys_window._wait(None, window, Door())
    assert second.left < 0 and not second.was_ended


def test_ctrl_c_also_ends_what_a_page_begins_at_that_moment():
    second = _Runs(5)

    class Asked(_Runs):
        @property
        def is_running(self) -> bool:
            raise KeyboardInterrupt

    window = SimpleNamespace(is_done=False, state={})
    window.process = Asked(1, stop=lambda: setattr(window, "process", second))
    with pytest.raises(KeyboardInterrupt):  # since nothing was saved
        connector_keys_window._wait(None, window, SimpleNamespace(is_away=False, give_up=lambda: None))
    assert window.process is second and second.was_ended


def test_what_goes_wrong_after_the_save_does_not_unsay_it():
    ended = SimpleNamespace(fleet=FLEET, bot=None, level="fleet", path="/made-up/.env", is_done=True, state={
        "state": "failed", "why": "KeyError", "is_saved": True})
    with pytest.raises(CommandFailure, match="what you entered is saved in /made-up/.env, but then something went wrong: KeyError"):
        connector_keys_window._end(ended)
