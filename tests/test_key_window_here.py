"""The door of the key window on the computer's own screen (#3404): who gets in with the code, and who never does. Also how the
page that gives a team its GitHub App goes to GitHub and comes back (#3403).

``Process`` stands in for the one that has the typed keys. The last tests have the real server at a real address of this
computer. What the command does around it is in ``test_connector_keys_window.py``. Every key is made up.
"""

from __future__ import annotations

import asyncio
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import threading

import pytest

pytest.importorskip("fastapi")
from starlette.testclient import TestClient

from claudlobby.plane import key_page, key_window_here
from claudlobby.plane.key_page import OPEN_PATH, RETURN_PATH, WINDOW_PATH
from claudlobby.plane.key_window_here import LETTERS, KeyWindowHere, NotServed, served
from tests.connected_session import raw_http
from tests.test_key_window_doors import CLOSED_PAGE, Process, page_with, token_in

PORT = 51234
HERE = f"http://127.0.0.1:{PORT}"
#: What a browser sends when the page itself asks.
ASKS = {"Host": f"127.0.0.1:{PORT}", "Origin": HERE, "Content-Type": "application/json", "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty"}


class Door:
    def __init__(self, **options):
        self.process = Process(Path("/nowhere"))
        self.window = KeyWindowHere(self.process, PORT, **options)
        self.client = TestClient(self.window, base_url=HERE)
        for name in ("user-agent", "accept", "accept-encoding", "connection"):
            del self.client.headers[name]

    def send(self, path: str, content=None, *, method: str = "POST", **headers):
        """A request as the page sends it. A header that is None is left out."""
        sent = {name.replace("_", "-"): value for name, value in {**ASKS, **{
            name.replace("_", "-"): value for name, value in headers.items()}}.items() if value is not None}
        return self.client.request(method, path, headers=sent,
                                   content=content if isinstance(content, (bytes, type(None))) else json.dumps(content))

    def let_in(self) -> str:
        answer = self.send(OPEN_PATH, {"code": self.window.code})
        assert answer.status_code == 200 and answer.json().keys() == {"state", "token"}
        return answer.json()["token"]

    def step(self, token: str, step: str, **given):
        return self.send(WINDOW_PATH, {"step": step, **given}, X_Key_Window=token)

    def come_back(self, query: str, **headers):
        """GitHub sends the browser back."""
        by_a_link = {"method": "GET", "Origin": None, "Content_Type": None,
                     "Sec_Fetch_Mode": "navigate", "Sec_Fetch_Dest": "document"}
        return self.send(f"{RETURN_PATH}?{query}", **{**by_a_link, **headers})


@pytest.fixture
def door():
    return Door()


@pytest.fixture
def github():
    """The door of the window for GitHub, with the processes that it began for a page that came back."""
    door = Door(link="github", begin=lambda: door.begun.append(Process(Path("/nowhere"))) or door.begun[-1])
    door.begun = []
    return door


def _is_refused(answer, status: int = 403) -> None:
    assert (answer.status_code, answer.json()) == (status, {"state": {403: "denied", 400: "invalid_request"}[status]})


# --- the way in ------------------------------------------------------------------------


def test_the_page_comes_without_a_token_and_the_code_gives_it_one(door):
    page = door.client.get(OPEN_PATH, headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
    assert (page.status_code, page.text) == (200, CLOSED_PAGE)
    token = door.let_in()
    assert token not in (door.window.code, "") and len(token) == 43
    assert door.send(WINDOW_PATH, {"step": "open"}, X_Key_Window=token).json() == {"state": "started", "step": "open", "at": 1}
    door.process.say({"state": "ready"})
    assert door.send(WINDOW_PATH, {"step": "state", "seen": 1}, X_Key_Window=token).json() == {"state": "ready", "at": 2}
    assert door.process.asked == [{"step": "open"}]


def test_the_code_is_ten_letters_that_nobody_mistakes_and_is_not_in_the_address(door):
    codes = {KeyWindowHere(door.process, PORT).code for _ in range(200)}
    assert len(codes) == 200 and {*"".join(codes)} == {*LETTERS} and {len(code) for code in codes} == {10}
    assert len(LETTERS) == 23 and {*"ILO"}.isdisjoint(LETTERS)
    assert door.window.address == f"{HERE}{OPEN_PATH}"


@pytest.mark.parametrize("typed", [str, str.lower, lambda code: f" {code[:5]} {code[5:]}\n", lambda code: f"{code[:5]}-{code[5:]}"])
def test_the_code_is_taken_however_it_is_typed(door, typed):
    assert door.send(OPEN_PATH, {"code": typed(door.window.code)}).json()["state"] == "open"


@pytest.mark.parametrize("typed", [
    lambda code: "", lambda code: code[:-1], lambda code: code + "A", lambda code: code[::-1] if code != code[::-1] else "A",
    lambda code: "é" * 10, lambda code: "\ud800" * 10, lambda code: "None"])
def test_another_code_opens_nothing_and_is_asked_for_again(door, typed):
    assert door.send(OPEN_PATH, {"code": typed(door.window.code)}).json() == {"state": "wrong_code"}
    for token in (None, "", "None", door.window.code):
        _is_refused(door.send(WINDOW_PATH, {"step": "open"}, X_Key_Window=token))
    assert door.process.asked == []


def test_wrong_codes_keep_nobody_out(door):
    for _ in range(100):
        assert door.send(OPEN_PATH, {"code": "AAAAABBBBB"}).json() == {"state": "wrong_code"}
    door.let_in()


def test_a_code_opens_one_window_and_the_first_one_goes_on(door):
    token = door.let_in()
    _is_refused(door.send(OPEN_PATH, {"code": door.window.code}))
    _is_refused(door.send(OPEN_PATH, {"code": "AAAAABBBBB"}))
    assert door.send(WINDOW_PATH, {"step": "open"}, X_Key_Window=token).status_code == 200


# --- who never gets in -------------------------------------------------------------------


STRANGE = [
    {"Host": f"localhost:{PORT}"}, {"Host": "127.0.0.1"}, {"Host": f"127.0.0.1:{PORT + 1}"}, {"Host": f"[::1]:{PORT}"},
    {"Host": f"rebound.example.test:{PORT}"}]
#: What a page of another website can have its browser send.
FOREIGN = [
    {"Origin": None}, {"Origin": "null"}, {"Origin": "https://another.example.test"}, {"Origin": f"http://localhost:{PORT}"},
    {"Origin": f"https://127.0.0.1:{PORT}"}, {"Origin": f"http://127.0.0.1:{PORT + 1}"},
    {"Content-Type": None}, {"Content-Type": "text/plain"}, {"Content-Type": "application/x-www-form-urlencoded"},
    {"Content-Type": "text/plain; application/json"}]


@pytest.mark.parametrize("change", [*STRANGE, *FOREIGN], ids=str)
def test_what_does_not_come_from_the_page_itself_is_refused(door, change):
    """Before its code is looked at, so that nobody learns there whether it is the right one."""
    for code in (door.window.code, "AAAAABBBBB"):
        _is_refused(door.send(OPEN_PATH, {"code": code}, **change))
    token = door.let_in()
    _is_refused(door.send(WINDOW_PATH, {"step": "open"}, X_Key_Window=token, **change))
    assert door.process.asked == []


@pytest.mark.parametrize("change", STRANGE, ids=str)
def test_under_another_name_not_even_the_page_is_there(door, change):
    for path in (OPEN_PATH, RETURN_PATH, *key_page.FILES):
        _is_refused(door.send(path, method="GET", Origin=None, Content_Type=None, Sec_Fetch_Mode=None, Sec_Fetch_Dest=None,
                              **change))


@pytest.mark.parametrize("hosts", [[], [f"127.0.0.1:{PORT}", "another.example.test"], [f"127.0.0.1:{PORT}"] * 2])
def test_a_request_names_its_host_once(door, hosts):
    sent = asyncio.run(raw_http(door.window, OPEN_PATH, method="GET", headers=[(b"host", one.encode()) for one in hosts]))
    assert sent[0]["status"] == 403


@pytest.mark.parametrize("dest, mode", [("iframe", "navigate"), ("frame", "navigate"), ("object", "navigate"), ("empty", "cors"),
                                        ("script", "no-cors")])
def test_nothing_puts_the_page_inside_another_one(door, dest, mode):
    _is_refused(door.send(OPEN_PATH, method="GET", Sec_Fetch_Dest=dest, Sec_Fetch_Mode=mode))


@pytest.mark.parametrize("method", ["OPTIONS", "PUT", "DELETE", "HEAD", "PATCH"])
def test_a_browser_that_asks_whether_another_site_may_gets_no_yes(door, method):
    token = door.let_in()
    for path in (OPEN_PATH, WINDOW_PATH, *key_page.FILES):
        answer = door.send(path, method=method, X_Key_Window=token, Origin="https://another.example.test",
                           Access_Control_Request_Method="POST", Access_Control_Request_Headers="content-type")
        assert answer.status_code == 403 and not [name for name in answer.headers if name.startswith("access-control")]


@pytest.mark.parametrize("path", ["/", "/key", "/key/pass", "/key/window.html", "/key/open/", "/api/owner/v1/read",
                                  OPEN_PATH + "?a", WINDOW_PATH + "?a", "/key/window.js?a"])
def test_there_is_nothing_else_at_this_address(door, path):
    token = door.let_in()
    for method in ("GET", "POST"):
        _is_refused(door.send(path, {"step": "open"} if method == "POST" else None, method=method, X_Key_Window=token))


@pytest.mark.parametrize("content", [
    b"", b"[]", b"{", b"{}", b'{"code": 1}', b'{"code": "A", "more": 1}', b'{"code": "A", "code": "B"}',
    b'{"code": "' + b"A" * 1024 + b'"}'], ids=lambda content: content[:20].decode())
def test_what_is_no_code_is_refused(door, content):
    _is_refused(door.send(OPEN_PATH, content), 400)
    door.let_in()


def test_a_request_that_never_ends_is_refused(door, monkeypatch):
    async def is_late(*_a):
        raise TimeoutError

    monkeypatch.setattr(key_page, "body", is_late)
    _is_refused(door.send(OPEN_PATH, {"code": door.window.code}), 400)


@pytest.mark.parametrize("asked", [{"step": "stop"}, {"step": "open", "is_admitted": True}, {"step": "enter", "values": {}},
                                   {"step": "state"}, {"step": "end", "seen": 1}])
def test_the_steps_are_those_of_the_other_door(door, asked):
    """Which has the tests of every form that a step can have: both take them in ``key_page``."""
    token = door.let_in()
    _is_refused(door.send(WINDOW_PATH, asked, X_Key_Window=token), 400)
    assert door.process.asked == []


def test_a_cookie_of_another_program_at_this_address_is_in_nobodys_way(door):
    token = door.send(OPEN_PATH, {"code": door.window.code}, Cookie="session=another-program").json()["token"]
    answer = door.send(WINDOW_PATH, {"step": "open"}, X_Key_Window=token, Cookie="session=another-program")
    assert answer.status_code == 200 and "set-cookie" not in answer.headers


def test_every_answer_has_the_strict_headers(door):
    answers = [door.client.get(path) for path in (OPEN_PATH, *key_page.FILES, "/")] + [
        door.send(OPEN_PATH, {"code": "A"}), door.send(OPEN_PATH, {}), door.send(WINDOW_PATH, {"step": "open"}),
        door.send(WINDOW_PATH, {"step": "open"}, X_Key_Window=door.let_in())]
    assert [one.status_code for one in answers] == [200, 200, 200, 403, 200, 400, 403, 200]
    for answer in answers:
        assert {name: answer.headers.get(name) for name in key_page.HEADERS} == key_page.HEADERS


# --- to GitHub and back ---------------------------------------------------------------------------


def test_the_page_goes_to_github_and_comes_back_without_another_code(github):
    page = github.client.get(OPEN_PATH, headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
    assert page.text == page_with(link="github")
    token = github.let_in()
    assert github.step(token, "open", again=False).json()["state"] == "started" and not github.window.is_away
    back = github.step(token, "away", account="Acme").json()["back"]
    assert github.window.is_away and back not in (token, github.window.code)
    github.step(token, "end")  # as every page does that goes away
    assert github.process.end_as == ["end"] and not github.window.is_left and github.begun == []
    _is_refused(github.step(token, "look"))
    after = github.come_back(f"code=made-up&state={back}", Cookie="session=another-program")
    new = token_in(after.text)
    assert (after.status_code, after.text) == (200, page_with(new, "github", "Acme")) and new not in ("", token, back)
    assert not github.window.is_away and not github.window.is_left
    assert github.step(new, "made", code="made-up", account="Acme").json()["state"] == "started"
    [process] = github.begun
    assert github.window.process is process and process.asked == [{"step": "made", "code": "made-up", "account": "Acme"}]
    for again in (f"code=made-up&state={back}", ""):
        closed = github.come_back(again)
        assert (closed.status_code, closed.text) == (403, CLOSED_PAGE)
    assert process.end_as == [] and len(github.begun) == 1
    _is_refused(github.send(OPEN_PATH, {"code": github.window.code}))
    github.step(new, "end")
    assert github.window.is_left
    for one in (page, after):
        assert {name: one.headers.get(name) for name in key_page.LINK_HEADERS} == key_page.LINK_HEADERS
    assert {name: closed.headers.get(name) for name in key_page.HEADERS} == key_page.HEADERS


@pytest.mark.parametrize("query, change", [
    ("code=x&state=" + "A" * 43, {}), ("code=x&state=", {}), ("state={}", {}), ("code=x&state={0}&state={0}", {}),
    ("code=x&state={}&account=else", {}), ("code=x&state={}", {"method": "POST"}),
    ("code=x&state={}", {"Host": f"localhost:{PORT}"}), ("code=x&state={}", {"Sec_Fetch_Dest": "iframe"}),
    ("code=x&state={}", {"Sec_Fetch_Mode": "cors", "Sec_Fetch_Dest": "empty"})], ids=str)
def test_nothing_but_what_the_page_took_along_brings_it_back(github, query, change):
    back = github.step(github.let_in(), "away", account="acme").json()["back"]
    answer = github.come_back(query.format(back), **change)
    assert answer.status_code == 403 and back not in answer.text and token_in(answer.text) == "" and github.begun == []
    assert github.come_back(f"code=x&state={back}").status_code == 200
    assert github.process.end_as == ["end"]  # also when the page before could not say that it went


def test_who_waits_for_the_page_does_so_for_an_hour_or_until_the_person_is_back_at_the_terminal(github, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(key_window_here.time, "monotonic", lambda: clock[0])
    token = github.let_in()
    back = github.step(token, "away", account="acme").json()["back"]
    github.step(token, "end")
    clock[0] += 3599.9
    assert github.window.is_away and not github.window.is_left
    clock[0] += 0.1
    assert not github.window.is_away and github.window.is_left
    assert github.come_back(f"code=x&state={back}").status_code == 403 and github.begun == []
    clock[0] -= 1
    github.window.give_up()
    assert github.window.is_left and github.come_back(f"code=x&state={back}").status_code == 403 and github.begun == []


def test_a_window_for_a_key_has_no_way_to_github(door):
    token = door.let_in()
    _is_refused(door.step(token, "away", account="acme"), 400)
    assert not door.window.is_away
    _is_refused(door.come_back("code=x&state=" + "A" * 43))


# --- its end -----------------------------------------------------------------------------------


def test_the_page_ends_the_window_and_nothing_opens_it_again(door):
    token = door.let_in()
    assert not door.window.is_left
    assert door.send(WINDOW_PATH, {"step": "end"}, X_Key_Window=token).json() == {"state": "ended"}
    assert door.window.is_left and door.process.end_as == ["end"]
    for again in (token, "", None):
        _is_refused(door.send(WINDOW_PATH, {"step": "open"}, X_Key_Window=again))
    _is_refused(door.send(OPEN_PATH, {"code": door.window.code}))


def test_it_is_known_whether_the_page_has_the_last_state(door):
    door.process.say({"state": "ready"})
    assert door.window.is_up_to_date  # nobody is there yet to hear it
    token = door.let_in()
    assert not door.window.is_up_to_date
    door.send(WINDOW_PATH, {"step": "save", "number": 1}, X_Key_Window=token)
    assert door.window.is_up_to_date
    door.process.say({"state": "saved"})
    assert not door.window.is_up_to_date
    _is_refused(door.send(WINDOW_PATH, {"step": "state"}, X_Key_Window=token), 400)
    assert not door.window.is_up_to_date
    assert door.send(WINDOW_PATH, {"step": "state", "seen": 2}, X_Key_Window=token).json()["state"] == "saved"
    assert door.window.is_up_to_date
    door.process.say({"state": "saved"})
    door.send(WINDOW_PATH, {"step": "end"}, X_Key_Window=token)
    assert door.window.is_up_to_date  # nobody is there any more


# --- the real address ------------------------------------------------------------------------------


def test_it_is_served_on_this_computer_alone_and_only_as_long_as_the_command_wants(monkeypatch, capfd):
    bound: list[tuple] = []

    class Listener(socket.socket):
        def bind(self, address):
            bound.append(address)
            super().bind(address)

    monkeypatch.setattr("claudlobby.plane.key_window_here.socket.socket", Listener)
    threads = {*threading.enumerate()}
    with served(Process(Path("/nowhere"))) as window:
        assert bound == [("127.0.0.1", 0)] and not window.authority.endswith(":0")
        connection = HTTPConnection(window.authority, timeout=10)
        connection.request("POST", OPEN_PATH, json.dumps({"code": window.code}), {
            "Origin": f"http://{window.authority}", "Content-Type": "application/json"})
        answer = connection.getresponse()
        assert answer.status == 200 and json.loads(answer.read())["state"] == "open"
        assert answer.getheader("Server") is None
        connection.close()
    assert {*threading.enumerate()} <= threads
    with pytest.raises(ConnectionRefusedError):
        HTTPConnection(window.authority, timeout=10).request("GET", OPEN_PATH)
    assert "".join(capfd.readouterr()) == ""


def test_a_request_that_goes_wrong_shows_nothing_on_the_terminal_and_the_next_one_is_answered(
        monkeypatch, capfd, caplog):
    process = Process(Path("/nowhere"))
    monkeypatch.setattr(process, "ask", lambda _step, **given: int(given["text"]))  # whose error has the text
    with served(process) as window:
        connection, token = HTTPConnection(window.authority, timeout=10), None
        for path, body, status in ((OPEN_PATH, {"code": window.code}, 200), (WINDOW_PATH, {"step": "paste", "text": "a-key"}, 500),
                                   (WINDOW_PATH, {"step": "end"}, 200)):
            connection.request("POST", path, json.dumps(body), {
                "Origin": f"http://{window.authority}", "Content-Type": "application/json", "X-Key-Window": token or ""})
            answer = connection.getresponse()
            said = answer.read().decode()
            assert answer.status == status and "a-key" not in said
            token = token or json.loads(said)["token"]
            connection.close()
    assert "".join(capfd.readouterr()) == caplog.text == ""


@pytest.mark.parametrize("why", ["no address", "no server"])
def test_an_address_that_cannot_be_served_is_no_window(monkeypatch, why):
    def fails(*_a, **_k):
        raise OSError("made up")

    if why == "no address":
        monkeypatch.setattr("claudlobby.plane.key_window_here.socket.socket.bind", fails, raising=False)
    else:
        monkeypatch.setattr("uvicorn.Server.run", lambda *_a, **_k: None)
    with pytest.raises(NotServed), served(Process(Path("/nowhere"))):
        pass
