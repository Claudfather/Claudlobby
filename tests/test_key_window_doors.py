"""The key window's doors (#3404): who gets a pass, what opens a window, what a window may ask, and what is left of it all. Also
how the page that gives a team its GitHub App goes to GitHub and comes back (#3403). There is no real GitHub here.

The owner, the link to the website and the session are the store's own, under a disposable root. Whom Tailscale names comes
from the test: a tagged computer, Funnel and another host's proxy are refused by the verifier itself (test_owner_ingress.py).
All but the last test have ``Process`` in place of the one that has the typed keys. Every key is made up.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
import threading

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

pytest.importorskip("fastapi")
from claudlobby.github_computer_window import ComputerWindow
from claudlobby.github_window import GithubWindow
from claudlobby.key_window import KeyWindow
from claudlobby.plane import key_page, owner_key_window as keys
from claudlobby.plane.ids import ensure_host_uid
from claudlobby.plane.key_process import KeyProcess
from claudlobby.plane.owner_access import AccessDenied, OwnerAccess
from claudlobby.plane.owner_key_window import OPEN_PATH, PASS_PATH, RETURN_PATH, WINDOW_PATH, Row
from claudlobby.plane.owner_source import bind_source
from claudlobby.plane.owner_workspace_http import WorkspaceBootstrapConfig
from tests.connected_session import (HOST, ISSUER, NEXT_OWNER, ORIGIN, OWNER, change_connection, connect, issue, owner_service,
                                     pair, raw_http)
from tests.fixtures.fake_provider import fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import FLEET, KEY, NEW_KEY, OLD_KEY
from tests.package_fixtures import source_package
from tests.test_connector_keys import crew  # noqa: F401 - a fixture
from tests.test_key_process import WAIT_S, _until, start  # noqa: F401 - a fixture
from tests.test_plane_two_fleets import _seed

ROW = {"fleet": FLEET, "bot": None, "key": KEY}
#: For the window that gives a team its GitHub App.
LINK = {"fleet": FLEET, "link": "github"}
#: For the one that links the computer itself.
OF_THE_COMPUTER = {"link": "github"}
ANOTHER = "https://another.example.test"
_PAGE = (Path(keys.__file__).with_name("key_window") / "window.html").read_text()


def page_with(token: str = "", link: str = "", account: str = "") -> str:
    return _PAGE.replace("@TOKEN@", token).replace("@LINK@", link).replace("@ACCOUNT@", account)


def token_in(page: str) -> str:
    return page.partition('name="key-window" content="')[2].partition('"')[0]


CLOSED_PAGE = page_with()


class Process:
    """Stands in for ``KeyProcess``. It takes every step, and says what the test has it say."""

    def __init__(self, root: Path, **row):
        self.root, self.row, self.asked, self.is_running, self.end_as = root, row, [], True, []
        self._told = (0, {})

    def ask(self, step: str, **given) -> bool:
        self.asked.append({"step": step, **given})
        self.say({"state": "started", "step": step})
        return True

    def say(self, state: dict) -> None:
        self._told = self._told[0] + 1, state

    def told(self) -> tuple[int, dict]:
        return self._told

    def end(self) -> None:
        self.end_as.append("end")
        self.is_running = False

    def stop(self) -> None:
        self.end_as.append("stop")


class Service:
    def __init__(self, root: Path):
        self.store = OwnerAccess.initialize(root)
        self.connected = connect(self.store, pair(self.store))
        self.app, self.client, self.person = owner_service(root, source_package(), self.connected.reader)
        self.windows, self.made, self.clock = self.app.key_windows, [], [1000.0]
        self.windows._now = lambda: self.clock[0]
        self.windows._start = self._start

    def _start(self, root: Path, **row) -> Process:
        self.made.append(Process(root, **row))
        return self.made[-1]

    def ask_for_a_pass(self, row: dict = ROW, *, method: str = "POST", **headers):
        return self.client.request(method, PASS_PATH, json=row, headers=_named(headers))

    def a_pass(self, **row) -> str:
        answer = self.ask_for_a_pass({**ROW, **row})
        assert answer.status_code == 200, answer.text
        return answer.json()["pass"]

    def send(self, value: str, *, method: str = "POST", path: str = OPEN_PATH, content: str | None = None, **headers):
        """What a browser sends when the website's page opens a tab with its form."""
        return self.client.request(method, path, content=f"pass={value}" if content is None else content, headers=_named({
            "Origin": ISSUER, "Content-Type": "application/x-www-form-urlencoded", "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document", "Authorization": None, "X-Claudlobby-Owner": None, **headers}))

    def open(self, value: str | None = None, **row) -> str:
        """A new window's token."""
        answer = self.send(value or self.a_pass(**row))
        assert (answer.status_code, answer.text) == (200, page_with(token_in(answer.text)))
        return token_in(answer.text)

    def ask(self, token: str, step: str = "open", *, method: str = "POST", path: str = WINDOW_PATH,
            content: bytes | None = None, headers: dict | None = None, **given):
        return self.client.request(method, path, content=json.dumps({"step": step, **given}) if content is None else content,
                                   headers=_named({"Origin": HOST, "X-Key-Window": token, "Authorization": None,
                                                   "X-Claudlobby-Owner": None, **(headers or {})}))

    def begin(self, **row) -> tuple[str, Process]:
        """A window whose page has asked for its first state."""
        token = self.open(**row)
        assert self.ask(token).json() == {"state": "started", "step": "open", "at": 1}
        return token, self.made[-1]

    def link(self, fleet: str | None = FLEET) -> tuple[str, Process]:
        """The same for GitHub, for no ``fleet`` that of the computer."""
        answer = self.send(self.ask_for_a_pass({**LINK, "fleet": fleet} if fleet else OF_THE_COMPUTER).json()["pass"])
        assert (answer.status_code, answer.text) == (200, page_with(token_in(answer.text), "github" if fleet else "computer"))
        assert self.ask(token_in(answer.text), again=False).json() == {"state": "started", "step": "open", "at": 1}
        return token_in(answer.text), self.made[-1]

    def go_to_github(self, fleet: str | None = FLEET, account: str = "Acme") -> str:
        """What the page of a new window takes along to GitHub. Its window ends, as every one does whose page goes away."""
        token, process = self.link(fleet)
        answer = self.ask(token, "away", account=account).json()
        assert answer.keys() == {"state", "back"} and answer["state"] == "away"
        assert process.asked == [{"step": "open", "again": False}]
        self.ask(token, "end")
        return answer["back"]

    def come_back(self, back: str, *, method: str = "GET", query: str = "code=made-up-code&state={}", **headers):
        """GitHub sends the browser back."""
        return self.client.request(method, f"{RETURN_PATH}?{query.format(back)}", headers=_named({
            "Content-Type": None, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "cross-site",
            **headers}))


def _named(headers: dict) -> list[tuple[str, str]]:
    """The headers of one request. None takes away one that the client sends otherwise, and it does not send those that are
    not named here."""
    usual = {"Authorization": None, "X-Claudlobby-Owner": None, "Origin": None, "Content-Type": "application/json"}
    return [(name.replace("_", "-"), value) for name, value in {**usual, **headers}.items() if value is not None]


@pytest.fixture
def service(tmp_path):
    _seed(tmp_path)
    bind_source(tmp_path)
    service = Service(tmp_path)
    session = dict(service.client.headers)
    for name in ("authorization", "origin", "content-type", "x-claudlobby-owner"):
        del service.client.headers[name]
    asks = service.ask_for_a_pass
    service.ask_for_a_pass = lambda row=ROW, **more: asks(row, **{
        "Authorization": session["authorization"], "X-Claudlobby-Owner": "1", "Origin": ORIGIN, **more})
    return service


def _is_closed(answer) -> bool:
    return (answer.status_code, answer.text) == (403, CLOSED_PAGE)


# --- from the app's button to the window -----------------------------------------------


@pytest.mark.parametrize("row", [ROW, {**ROW, "bot": "writer"}, {**ROW, "key": None}, LINK, OF_THE_COMPUTER],
                         ids=["the team", "one bot", "several", "GitHub", "the computer's GitHub"])
def test_a_pass_opens_a_window_for_its_row(service, row):
    answer = service.ask_for_a_pass(row)
    assert answer.json().keys() == {"version", "pass", "expires_in"} and answer.json()["expires_in"] == 120
    assert answer.headers["access-control-allow-origin"] == ORIGIN
    page = service.send(answer.json()["pass"])
    its = {"link": "computer"} if row == OF_THE_COMPUTER else row
    assert (page.status_code, page.text) == (200, page_with(token_in(page.text), its.get("link", "")))
    assert service.made == []  # no process before the page asks
    given = {"again": False} if "link" in row else {}
    assert service.ask(token_in(page.text), **given).json()["state"] == "started"
    [process] = service.made
    assert (process.root, process.row, process.asked) == (
        service.store.root, {"fleet": None, "bot": None, "key": None, "link": None, **its}, [{"step": "open", **given}])


STEPS = [{"step": "enter", "values": {KEY: NEW_KEY}, "shown": ["api.linear.app"]}, {"step": "paste", "text": f"{KEY}: {NEW_KEY}"},
         {"step": "check", "number": 1}, {"step": "choose", "number": 1, "option": None},
         {"step": "choose", "number": 1, "option": 0},
         {"step": "save", "number": 2}]


def test_the_window_hands_each_step_to_its_process(service):
    token, process = service.begin()
    for asked in STEPS:
        assert service.ask(token, **asked).json()["state"] == "started"
    assert process.asked == [{"step": "open"}, *STEPS] and len(service.made) == 1
    process.say({"state": "saved"})
    assert service.ask(token, "state", seen=1).json() == {"state": "saved", "at": 8}


@pytest.mark.parametrize("window, link", [(KeyWindow, None), (GithubWindow, "github"), (ComputerWindow, "computer")])
def test_the_steps_are_those_of_the_window_with_what_each_takes(window, link):
    assert {name: [*takes] for name, takes in key_page.STEPS[link].items()} == {
        name: [*inspect.signature(step).parameters][1:] for name, step in inspect.getmembers(window, inspect.isfunction)
        if not name.startswith("_")}
    assert key_page.BEGIN[link] < {*key_page.STEPS[link]}
    # What the app names can't say that the process is admitted.
    assert {*inspect.signature(KeyProcess).parameters} - {*Row._fields} == {"root", "is_admitted"}


# --- who gets a pass ---------------------------------------------------------------------


@pytest.mark.parametrize("change", [
    {"Authorization": None}, {"Authorization": "Bearer " + "A" * 43}, {"Origin": None}, {"Origin": HOST}, {"Origin": ISSUER},
    {"Origin": ANOTHER}, {"Host": "another.example.test"}, {"X-Claudlobby-Owner": None}, {"Cookie": "a=b"},
    {"Content-Type": "text/plain"}], ids=str)
def test_no_pass_without_the_apps_own_request(service, change):
    assert service.ask_for_a_pass(**change).status_code == 403 and service.windows._passes == {}


def test_no_pass_for_a_session_over_the_websites_page(service):
    lent = issue(service.store, lent=True)
    assert service.ask_for_a_pass(Authorization=f"Bearer {lent.token}").status_code == 403
    direct = issue(service.store)
    assert service.ask_for_a_pass(Authorization=f"Bearer {direct.token}").status_code == 200


@pytest.mark.parametrize("row", [
    {}, {"fleet": FLEET, "bot": None}, {**ROW, "address": "https://x"}, {**ROW, "fleet": None}, {**ROW, "fleet": "../crew"},
    {**ROW, "fleet": "crew\n"}, {**ROW, "bot": ""}, {**ROW, "bot": 1}, {**ROW, "key": "A KEY"}, {**ROW, "key": ["A"]},
    {**ROW, "link": "github"}, {**LINK, "link": None}, {**LINK, "link": "linear"}, {**LINK, "link": ["github"]},
    {**LINK, "fleet": "../crew"}, {**LINK, "bot": "writer"}, {**LINK, "fleet": None}, {"link": "computer"}, {"link": None},
    {**LINK, "link": "computer"}, {**OF_THE_COMPUTER, "bot": None}], ids=str)
def test_no_pass_for_what_is_no_row(service, row):
    answer = service.ask_for_a_pass(row)
    assert (answer.status_code, answer.json()) == (400, {"state": "invalid_request"}) and service.windows._passes == {}


def test_a_browser_may_send_the_app_s_request_and_no_other(service):
    def asks(**change):
        return service.client.options(PASS_PATH, headers=_named({
            "Origin": ORIGIN, "Content-Type": None, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type,x-claudlobby-owner", **change}))
    may = asks()
    assert (may.status_code, may.content, may.headers["access-control-allow-headers"]) == (
        204, b"", "Authorization, Content-Type, X-Claudlobby-Owner")
    for change in ({"Origin": ISSUER}, {"Access-Control-Request-Method": "PUT"}, {"Authorization": "Bearer x"},
                   {"Access-Control-Request-Headers": "authorization,content-type,x-claudlobby-owner,x-key-window"}):
        assert asks(**change).status_code == 403, change


# --- what opens a window --------------------------------------------------------------------


@pytest.mark.parametrize("change", [
    {"Host": "another.example.test"}, {"Origin": None}, {"Origin": "null"}, {"Origin": ORIGIN}, {"Origin": HOST},
    {"Origin": ANOTHER}, {"Sec-Fetch-Mode": "cors"}, {"Sec-Fetch-Mode": "no-cors"}, {"Sec-Fetch-Dest": "iframe"},
    {"Sec-Fetch-Dest": "empty"},
    {"Content-Type": "application/json"}, {"Authorization": "Bearer x"}, {"method": "GET"},
    {"path": OPEN_PATH + "?pass=x"}], ids=str)
def test_only_the_websites_own_page_opens_it_in_a_tab_of_its_own(service, change):
    """Whatever is refused before the pass is looked at does not spend it."""
    value = service.a_pass()
    for more in ({}, {"Cookie": f"a=b; pass={value}"}):
        assert _is_closed(service.send(value, **change, **more)) and service.windows._windows == {}
    service.open(value)


@pytest.mark.parametrize("cookies", [[b"a=b"], [b"a=b", b"c=d"], ["name=J\u00f6rg".encode()], [b"pass=" + b"A" * 43]],
                         ids=["one", "two headers", "not ASCII", "a pass"])
def test_a_cookie_of_another_web_app_on_this_computer_changes_nothing(service, capsys, cookies):
    """Cookies belong to a name, not to a port, and a browser sends them with the form whatever the website does."""
    def sent(value: str):
        return service.client.post(OPEN_PATH, content=f"pass={value}", headers=[
            ("Origin", ISSUER), ("Content-Type", "application/x-www-form-urlencoded"), ("Sec-Fetch-Mode", "navigate"),
            ("Sec-Fetch-Dest", "document"), *(("Cookie", one) for one in cookies)])
    value = service.a_pass()
    answer, usual = sent(value), service.send(service.a_pass(bot="writer"))
    assert (answer.status_code, answer.headers) == (200, usual.headers)
    assert answer.text == page_with(token_in(answer.text))
    assert service.ask(token_in(answer.text)).json()["state"] == "started" and service.made[-1].row == {**ROW, "link": None}
    assert "".join(capsys.readouterr()) == ""
    for wrong in (value, "x"):  # spent, and none
        assert _is_closed(sent(wrong))
    assert "".join(capsys.readouterr()) == "key-window: open refused (AccessDenied)\n" * 2


def test_a_browser_that_does_not_say_how_it_opens_is_let_through(service):
    assert service.send(service.a_pass(), **{"Sec-Fetch-Mode": None, "Sec-Fetch-Dest": None}).status_code == 200


@pytest.mark.parametrize("content", ["", "pass=", "pass=x", "pass=" + "A" * 43, "token={}", "pass={}&a=b", "pass={}=",
                                     "pass={}" + "A" * 50])
def test_no_other_words_open_it(service, content):
    value = service.a_pass()
    assert _is_closed(service.send("", content=content.format(value), Cookie=f"pass={value}"))


def test_a_pass_opens_one_window_once(service):
    value = service.a_pass()
    service.open(value)
    assert _is_closed(service.send(value)) and len(service.windows._windows) == 1


def test_a_pass_that_two_send_at_the_same_moment_opens_one_window(service):
    whose = service.connected.binding
    for _ in range(20):
        value, begin, opened = service.windows.new_pass(Row(**ROW), whose), threading.Barrier(8), []

        def spend():
            begin.wait()
            opened.append(service.windows.open(value, whose))

        threads = [threading.Thread(target=spend) for _ in range(8)]
        for each in threads:
            each.start()
        for each in threads:
            each.join()
        assert len([token for token in opened if token]) == 1


def test_a_pass_has_two_minutes(service):
    early, late = service.a_pass(), service.a_pass(bot="writer")
    service.clock[0] += 119.9
    service.open(early)
    service.clock[0] += 0.1
    assert _is_closed(service.send(late))


def test_a_newer_pass_for_the_same_row_ends_the_one_before_and_no_other(service):
    first, for_a_bot, several, second = (service.a_pass(**row) for row in ({}, {"bot": "writer"}, {"key": None}, {}))
    assert _is_closed(service.send(first))
    for value in (for_a_bot, several, second):
        service.open(value)


@pytest.mark.parametrize("change", ["the same person", "another person"])
def test_a_pass_and_a_window_end_with_the_owner_or_the_link_that_they_were_for(service, change):
    value, (token, process) = service.a_pass(bot="writer"), service.begin()
    new = change_connection(service.store, change)
    service.person[0] = new.reader.principal
    assert _is_closed(service.send(value))
    assert service.ask(token, "check", number=1).status_code == 403
    assert process.asked == [{"step": "open"}] and process.end_as == ["end"]


@pytest.mark.parametrize("who", ["another person", "nobody"])
def test_another_person_opens_nothing_and_ends_what_stands(service, who, monkeypatch):
    async def refuses(_scope):
        raise AccessDenied("owner_identity_denied")

    value, (token, process) = service.a_pass(bot="writer"), service.begin()
    if who == "nobody":
        for door in (service.app.key_pass, service.app.key_window):
            monkeypatch.setattr(door, "verify_principal", refuses)
    else:
        service.person[0] = NEXT_OWNER
    assert _is_closed(service.send(value)) and service.ask_for_a_pass(bot=None).status_code == 403
    assert service.ask(token, "save", number=1).status_code == 403
    monkeypatch.undo()
    service.person[0] = OWNER
    assert service.ask(token, "save", number=1).status_code == 403  # the page was told that it has ended, so it has
    assert process.asked == [{"step": "open"}] and process.end_as == ["end"]
    service.open(value)


@pytest.mark.parametrize("what", ["computer", "issuer", "operational_origin"])
def test_a_service_that_is_set_up_for_another_website_or_computer_opens_nothing(service, monkeypatch, what):
    value, (token, process) = service.a_pass(bot="writer"), service.begin()
    for door in (service.app.key_pass, service.app.key_window):
        if what == "computer":
            monkeypatch.setattr(door, "_source", lambda: "host_" + "9" * 32)
        else:
            monkeypatch.setattr(door, "config", WorkspaceBootstrapConfig(**{
                "issuer": ISSUER, "operational_origin": ORIGIN, what: ANOTHER}))
    of_the_app = {"Origin": ANOTHER} if what == "operational_origin" else {}
    assert service.ask_for_a_pass(**of_the_app).status_code == 403
    assert _is_closed(service.send(value, **({"Origin": ANOTHER} if what == "issuer" else {})))
    assert service.ask(token, "check", number=1).status_code == 403 and len(process.asked) == 1


# --- what a window may ask --------------------------------------------------------------------


@pytest.mark.parametrize("change", [
    {"Origin": None}, {"Origin": ISSUER}, {"Origin": ORIGIN}, {"Origin": ANOTHER}, {"Origin": "null"},
    {"Host": "another.example.test"}, {"X-Key-Window": None}, {"X-Key-Window": "A" * 43}, {"X-Key-Window": "x"},
    {"Content-Type": "text/plain"}, {"Cookie": "a=b"},
    {"Authorization": "Bearer x"}], ids=str)
@pytest.mark.parametrize("step", [{"step": "save", "number": 1}, {"step": "state", "seen": 0}, {"step": "end"}],
                         ids=lambda one: one["step"])
def test_only_the_window_itself_is_heard(service, change, step):
    token, process = service.begin()
    answer = service.ask(token, **step, headers=change)
    assert (answer.status_code, answer.json()) == (403, {"state": "denied"})
    assert process.asked == [{"step": "open"}] and process.end_as == []
    assert service.ask(token, "check", number=1).status_code == 200


def test_a_window_reaches_its_own_process_alone(service):
    (one, first), (other, second) = service.begin(), service.begin(bot="writer")
    first.say({"state": "first"})
    second.say({"state": "second"})
    assert service.ask(one, "state", seen=0).json()["state"] == "first"
    assert service.ask(other, "state", seen=0).json()["state"] == "second"
    service.ask(other, "save", number=1)
    assert first.asked == [{"step": "open"}]


@pytest.mark.parametrize("asked", [
    b"", b"[]", b"{", b'{"step": "open", "step": "open"}', {"step": "open", "key": KEY}, {"step": ["open"]}, {"step": None}, {},
    {"step": "enter", "values": {KEY: NEW_KEY}}, {"step": "enter", "values": {KEY: 1}, "shown": []},
    {"step": "enter", "values": [KEY], "shown": []}, {"step": "enter", "values": {KEY: NEW_KEY}, "shown": [1]},
    {"step": "paste", "text": None}, {"step": "check"}, {"step": "check", "number": "1"}, {"step": "check", "number": True},
    {"step": "save", "number": 1.0}, {"step": "save", "number": 1, "by": "x"}, {"step": "choose", "number": 1, "option": "0"},
    {"step": "state"}, {"step": "state", "seen": True}, {"step": "end", "seen": 1},
    {"step": "away", "account": "acme"}, {"step": "look"}, {"step": "open", "again": False}], ids=str)
def test_what_is_no_step_is_refused_before_the_process_hears_of_it(service, asked):
    token, process = service.begin()
    answer = service.ask(token, content=asked if isinstance(asked, bytes) else json.dumps(asked).encode())
    assert (answer.status_code, answer.json()) == (400, {"state": "invalid_request"})
    assert process.asked == [{"step": "open"}] and process.end_as == []


def test_no_name_in_a_request_becomes_one_in_the_program(service):
    """The process takes the step by its name."""
    token, process = service.begin()
    others = {*dir(KeyWindow(service.store.root, FLEET)), *dir(process), *dir(KeyProcess)} - {*key_page.STEPS[None], "end", "state"}
    assert len(others) > 40
    for step in others:
        for given in ({}, {"number": 1}):
            assert service.ask(token, step, **given).status_code == 400, step
    assert process.asked == [{"step": "open"}] and process.end_as == []


@pytest.mark.parametrize("too_long", [True, False])
def test_a_list_above_the_fixed_size_is_refused_whole(service, monkeypatch, too_long):
    token, process = service.begin()
    text = "A" * (key_page.MOST_BYTES - len(json.dumps({"step": "paste", "text": ""})) + too_long)
    answer = service.ask(token, "paste", text=text)
    if too_long:
        assert (answer.status_code, answer.json()) == (200, {"state": "too_long", "most": 512 * 1024})
        assert process.asked == [{"step": "open"}]
    else:
        assert process.asked[-1] == {"step": "paste", "text": text}


# --- to GitHub and back ---------------------------------------------------------------------------


def test_the_page_goes_to_github_and_comes_back_to_a_window_of_its_own(service, capsys):
    """Its window and its process end meanwhile, and what it brings back opens the next one: for the same team, once."""
    token, before = service.link()
    asked = {"step": "go", "account": "acme", "workflows": True, "kind": None}
    assert service.ask(token, **asked).json()["state"] == "started" and before.asked[-1] == asked
    back = service.ask(token, "away", account="Acme").json()["back"]
    assert len(back) == 43 and back != token and before.end_as == []
    assert service.ask(token, "end").json() == {"state": "ended"} and before.end_as == ["end"]
    assert service.windows._windows == {}
    page = service.come_back(back, Cookie="a=b")  # which another web app on this computer has left
    new = token_in(page.text)
    assert (page.status_code, page.text) == (200, page_with(new, "github", "Acme")) and new not in ("", token, back)
    assert len(service.made) == 1  # no process before the page asks
    made = {"step": "made", "code": "made-up-code", "account": "Acme"}
    assert service.ask(new, **made).json()["state"] == "started"
    after = service.made[-1]
    assert after is not before and after.row == before.row == {**LINK, "bot": None, "key": None} and after.asked == [made]
    assert service.ask(token, "look").status_code == 403
    assert "".join(capsys.readouterr()) == "key-window: window refused (AccessDenied)\n"
    # A page that is loaded again has the same address, or the one that the page's program made of it.
    assert _is_closed(service.come_back(back)) and _is_closed(service.client.get(RETURN_PATH))
    assert after.end_as == [] and service.ask(new, "look").json()["state"] == "started"
    assert "".join(capsys.readouterr()) == "key-window: return refused (AccessDenied)\n" * 2


@pytest.mark.parametrize("change, status", [
    ({"back": "A" * 43}, 403), ({"back": "x"}, 403), ({"back": ""}, 403), ({"method": "POST"}, 403), ({"method": "HEAD"}, 403),
    ({"Host": "another.example.test"}, 403), ({"Authorization": "Bearer x"}, 403), ({"Sec-Fetch-Dest": "iframe"}, 403),
    ({"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}, 403), ({"query": "state={}"}, 400), ({"query": "code=x"}, 400),
    ({"query": "state={}&else=x"}, 400),
    ({"query": "code=x&state={0}&state={0}"}, 400), ({"query": "code=x&state={}&account=else"}, 400), ({"query": "{}"}, 400),
    ({"query": "code=x&state={}&"}, 400), ({"query": "code=x&state={}é"}, 403)], ids=str)
def test_what_does_not_bring_back_what_the_page_took_along_opens_nothing(service, change, status):
    """That is checked before the code beside it goes to any process, and a wrong one does not spend the right one."""
    back = service.go_to_github()
    more = dict(change)
    answer = service.come_back(more.pop("back", back), **more)
    assert (answer.status_code, answer.text) == (status, "" if change == {"method": "HEAD"} else CLOSED_PAGE)
    assert len(service.made) == 1 and service.windows._windows == {}
    assert service.come_back(back).status_code == 200


def test_what_a_page_took_along_is_for_its_own_window_alone(service):
    left = [(service.go_to_github(*whose), *whose) for whose in ((FLEET, "Acme"), ("other-team", "else"), (None, "Acme"))]
    for begun, (back, fleet, account) in enumerate(reversed(left), len(left)):
        page, link = service.come_back(back), "github" if fleet else "computer"
        assert page.text == page_with(token_in(page.text), link, account)
        service.ask(token_in(page.text), "look")  # nothing begins with that
        assert len(service.made) == begun and service.ask(token_in(page.text), again=False).status_code == 200
        assert (service.made[-1].row["fleet"], service.made[-1].row["link"]) == (fleet, link)
        service.ask(token_in(page.text), "end")
    # Neither does it stand for a pass or a token, nor one of these for it.
    back, value, (token, process) = service.go_to_github(), service.a_pass(), service.begin()
    assert _is_closed(service.send(back)) and service.ask(back).status_code == 403
    assert _is_closed(service.come_back(value)) and _is_closed(service.come_back(token)) and len(process.asked) == 1


def test_a_page_can_be_at_github_for_an_hour(service):
    early, late = service.go_to_github(), service.go_to_github()  # a second try ends none from before
    service.clock[0] += 3599.9
    assert service.come_back(early).status_code == 200
    service.clock[0] += 0.1
    assert _is_closed(service.come_back(late))


@pytest.mark.parametrize("change", ["the same person", "another person", "someone else asks", "the service stops"])
def test_the_way_back_ends_with_the_owner_or_the_link_that_it_was_for(service, change):
    back, begun = service.go_to_github(), len(service.made)
    if change == "the service stops":
        service.windows.stop()
    elif change == "someone else asks":
        service.person[0] = NEXT_OWNER
    else:
        service.person[0] = change_connection(service.store, change).reader.principal
    assert _is_closed(service.come_back(back)) and len(service.made) == begun


@pytest.mark.parametrize("asked", [
    {"step": "open"}, {"step": "open", "again": 0}, {"step": "go", "account": "acme", "workflows": False},
    {"step": "go", "account": "acme", "workflows": 1, "kind": None},
    {"step": "go", "account": None, "workflows": True, "kind": None},
    {"step": "go", "account": "acme", "workflows": True, "kind": ["person"]}, {"step": "made", "code": "x"},
    {"step": "made", "code": None, "account": "acme"}, {"step": "keep", "number": 1}, {"step": "enter", "values": {}, "shown": []},
    {"step": "away"}, {"step": "away", "account": 1}, {"step": "away", "account": ""}, {"step": "away", "account": 'x" y'},
    {"step": "away", "account": "a" * 101}, {"step": "away", "account": "acme\n"},
    # The step that takes the new App is given the account by the page itself: another form is no step either.
    {"step": "made", "code": "x", "account": ""}, {"step": "made", "code": "x", "account": 'x" y'},
    {"step": "made", "code": "x", "account": "a" * 101}, {"step": "made", "code": "x", "account": "acme\n"},
    {"step": "made", "code": "x", "account": "acme\x1b[2J"}], ids=str)
def test_what_is_no_step_of_the_window_for_github_is_refused(service, asked):
    token, process = service.link()
    assert service.ask(token, content=json.dumps(asked).encode()).status_code == 400
    assert len(process.asked) == 1 and service.windows._away == {}


def test_nobody_waits_for_a_page_that_is_at_github(service):
    """Its process is not among those at work. When there are too many on its way back, the page has the code still."""
    back, held = service.go_to_github(), [service.begin(bot=bot) for bot in ("a", "b", "c")]
    token = token_in(service.come_back(back).text)
    made = {"code": "made-up-code", "account": "Acme"}
    assert service.ask(token, "made", **made).json() == {"state": "busy"}
    service.ask(held[0][0], "end")
    assert service.ask(token, "made", **made).json()["state"] == "started" and service.made[-1].asked == [{"step": "made", **made}]


# --- its processes ------------------------------------------------------------------------------


def test_with_three_at_work_another_window_opens_and_says_so(service):
    held = [service.begin(bot=bot) for bot in ("a", "b", "c")]
    token = service.open()
    assert service.ask(token).json() == {"state": "busy"} and len(service.made) == 3
    service.ask(held[1][0], "end")
    assert service.ask(token).json()["state"] == "started" and len(service.made) == 4


def test_a_window_that_ended_during_a_save_still_counts(service, monkeypatch):
    monkeypatch.setattr(Process, "end", lambda self: self.end_as.append("end"))  # it goes on, as the real one does then
    token, saving = service.begin()
    service.ask(token, "end")
    again = service.open()
    assert service.ask(again).json() == {"state": "busy"}  # one process for each row
    saving.is_running = False
    assert service.ask(again).json()["state"] == "started"


@pytest.mark.parametrize("step, begins", [({"step": "open"}, True), ({"step": "enter", "values": {}, "shown": []}, True),
                                          ({"step": "paste", "text": ""}, True), ({"step": "check", "number": 1}, False),
                                          ({"step": "save", "number": 1}, False)], ids=lambda one: str(one))
def test_after_the_process_has_ended_only_what_brings_its_own_keys_begins_a_new_one(service, step, begins):
    token, process = service.begin()
    process.is_running = False
    service.ask(token, **step)
    assert len(service.made) == 1 + begins


def test_a_newer_window_for_the_same_row_ends_the_one_before(service):
    (one, first), (other, second) = service.begin(), service.begin(bot="writer")
    service.open()
    assert first.end_as == ["end"] and second.end_as == []
    assert service.ask(one, "state", seen=0).status_code == 403 and service.ask(other, "check", number=1).status_code == 200


def test_a_page_that_goes_away_ends_its_window(service):
    token, process = service.begin()
    assert service.ask(token, "end").json() == {"state": "ended"} and process.end_as == ["end"]
    assert service.ask(token).status_code == 403 and service.ask(token, "end").status_code == 403


@pytest.mark.parametrize("how", ["it went away", "a newer one", "the service stops"])
def test_a_step_that_was_on_its_way_when_the_window_ended_starts_nothing(service, how):
    """A process without a window could be ended by nobody, and its row would count as taken."""
    windows, whose = service.windows, service.connected.binding
    token = service.open()
    window = windows.of(token, whose)
    newer = None
    if how == "it went away":
        windows.end(token)
    elif how == "a newer one":
        newer = service.open()
    else:
        windows.stop()
    for late in (lambda: windows.ask(window, "open", {}), lambda: windows.away(window, "acme")):
        with pytest.raises(AccessDenied):
            late()
    assert service.made == [] and windows._processes == windows._away == {}
    if newer:
        assert service.ask(newer).json()["state"] == "started"


def test_no_request_holds_up_the_others_while_a_process_starts(service, monkeypatch):
    """The service has one loop for all of its doors. Whatever can wait for a process that starts does so on a thread."""
    on_the_loop = {}

    def watched(name: str):
        method = getattr(service.windows, name)

        def call(*given, **more):
            try:
                asyncio.get_running_loop()
                on_the_loop[name] = True
            except RuntimeError:
                on_the_loop.setdefault(name, False)
            return method(*given, **more)
        return call

    names = ("new_pass", "open", "of", "ask", "end", "away")
    for name in names:
        monkeypatch.setattr(service.windows, name, watched(name))
    service.come_back(service.go_to_github())
    assert on_the_loop == dict.fromkeys(names, False)
    del on_the_loop["end"]
    token, _process = service.begin()
    service.person[0] = NEXT_OWNER
    assert service.ask(token, "state", seen=0).status_code == 403 and not on_the_loop["end"]


def test_the_service_itself_keeps_no_pass_and_no_token(service):
    value, back, (token, _process) = service.a_pass(bot="writer"), service.go_to_github(), service.begin()
    windows = service.windows
    kept = repr((windows._passes, windows._away, windows._windows, windows._processes))
    assert len(windows._passes) == len(windows._away) == len(windows._windows) == 1
    assert [one for one in (value, back, token) if one in kept] == []


def test_the_service_ends_them_all_when_it_stops(service):
    with service.client:
        value, _back, (token, process) = service.a_pass(bot="writer"), service.go_to_github(), service.begin()
    assert process.end_as == ["stop"]
    assert service.windows._passes == service.windows._windows == service.windows._away == {}
    assert service.windows.open(service.windows.new_pass(Row(**ROW), service.connected.binding), service.connected.binding) is None
    assert service.ask(token).status_code == 503 and service.send(value).status_code == 503


# --- how a request waits ---------------------------------------------------------------------------


def _raw(service, path: str, body: dict, **headers):
    host = HOST.removeprefix("https://")
    return raw_http(service.app, path, chunks=[{"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}],
                    headers=[(name.lower().encode(), value.encode()) for name, value in _named({"Host": host, **headers})])


def _answer(messages: list[dict]) -> dict:
    return json.loads(b"".join(one.get("body", b"") for one in messages))


def test_a_request_for_the_state_waits_for_the_next_one_and_holds_nothing_meanwhile(service, monkeypatch):
    """No place of the app's other requests, no look at whom Tailscale names, and none of the service's worker threads."""
    held = [service.begin(bot=bot) for bot in ("a", "b", "c")]
    window, looks, jobs, told = service.app.key_window, [], [], []
    verify, blocking, tell = window.verify_principal, type(window)._blocking, Process.told

    async def looked(scope):
        looks.append("begins")
        try:
            return await verify(scope)
        finally:
            looks.append("ends")

    async def counted(self, *given, **more):
        jobs.append("begins")
        try:
            return await blocking(self, *given, **more)
        finally:
            jobs.append("ends")

    monkeypatch.setattr(window, "verify_principal", looked)
    monkeypatch.setattr(type(window), "_blocking", counted)
    monkeypatch.setattr(Process, "told", lambda self: told.append(self) or tell(self))
    # On a slow computer, too, none of the three gives up while the test waits for the others.
    monkeypatch.setattr(key_page, "WAIT_SECONDS", 3 * WAIT_S)
    monkeypatch.setattr(keys.KeyWindowHTTP, "response_seconds", lambda *_a: 3 * WAIT_S)

    async def go():
        waiting = [asyncio.create_task(_raw(service, WINDOW_PATH, {"step": "state", "seen": 1}, Origin=HOST,
                                            **{"X-Key-Window": token})) for token, _process in held]

        def all_wait_or_one_is_done() -> bool:
            """A request asks its process again only while it waits."""
            return any(one.done() for one in waiting) or all(told.count(process) > 1 for _token, process in held)

        try:
            await asyncio.to_thread(_until, all_wait_or_one_is_done, "three requests that wait")
            assert not any(one.done() for one in waiting)
            assert all(one.count("begins") == one.count("ends") for one in (looks, jobs)) and len(looks) == 6
            doors = service.app.connected_reads, service.app.connected_actions, window
            assert [len(door._workers) for door in doors] == [0, 0, 3]
        finally:
            for _token, process in held:
                process.say({"state": "checked"})
        return await asyncio.wait_for(asyncio.gather(*waiting), WAIT_S)

    assert [_answer(one) for one in asyncio.run(go())] == [{"state": "checked", "at": 2}] * 3


@pytest.mark.parametrize("wait, whole", [(0.2, 15), (60, 1.5)], ids=["its own wait", "the time of a request"])
def test_a_request_for_the_state_gives_the_same_one_after_a_while(service, monkeypatch, wait, whole):
    monkeypatch.setattr(key_page, "WAIT_SECONDS", wait)
    monkeypatch.setattr(keys.KeyWindowHTTP, "response_seconds", lambda *_a: whole)
    token, _process = service.begin()
    assert service.ask(token, "state", seen=1).json() == {"state": "started", "step": "open", "at": 1}


# --- what the answers and the log hold ------------------------------------------------------------------


def test_every_answer_of_the_window_has_the_same_strict_headers(service):
    value, (token, _process) = service.a_pass(bot="writer"), service.begin()
    files = {path: service.client.get(path, headers=_named({"Content-Type": None})) for path in key_page.FILES}
    for path, answer in files.items():
        name = path.rpartition("/")[2]
        assert (answer.status_code, answer.text) == (200, (Path(keys.__file__).with_name("key_window") / name).read_text())
        assert answer.headers["content-type"].startswith(key_page.FILES[path])
        for refused in (service.client.post(path), service.client.get(path + "?a"),
                        service.client.get(path, headers={"Host": "x"})):
            assert (refused.status_code, refused.json()) == (403, {"state": "denied"})
    answers = [service.send(value), service.send(value), service.ask(token), service.ask("x"), service.ask(token, "x")]
    assert [one.status_code for one in answers] == [200, 403, 200, 403, 400]
    for answer in (*answers, *files.values()):
        assert {name: answer.headers.get(name) for name in key_page.HEADERS} == key_page.HEADERS
        assert {"set-cookie", "location", "access-control-allow-origin"}.isdisjoint(answer.headers)
    policy = dict(rule.split(" ", 1) for rule in key_page.HEADERS["Content-Security-Policy"].split("; "))
    assert policy == {"default-src": "'none'", "script-src": "'self'", "style-src": "'self'", "connect-src": "'self'",
                      "form-action": "'none'", "base-uri": "'none'", "frame-ancestors": "'none'"}
    assert {name: value for name, value in key_page.HEADERS.items() if name != "Content-Security-Policy"} == {
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin"}


def test_the_page_for_github_alone_may_send_a_form_there_and_says_no_more_than_where_it_comes_from(service):
    first = service.send(service.ask_for_a_pass(LINK).json()["pass"])
    back = service.ask(token_in(first.text), "away", account="acme").json()["back"]
    after = service.come_back(back)
    for page in (first, after):
        assert page.status_code == 200 and page.headers["referrer-policy"] == "strict-origin"
        assert page.headers["content-security-policy"] == key_page.HEADERS["Content-Security-Policy"].replace(
            "form-action 'none'", "form-action https://github.com")
        assert {name: page.headers[name] for name in key_page.HEADERS if name[:3] not in ("Ref", "Con")} == {
            name: value for name, value in key_page.HEADERS.items() if name[:3] not in ("Ref", "Con")}
        assert {"set-cookie", "location", "access-control-allow-origin"}.isdisjoint(page.headers)
    # Not one that opens nothing, nor what a page asks for, nor a page for a key.
    for other in (service.come_back(back), service.ask(token_in(after.text), again=False), service.send(service.a_pass())):
        assert {name: other.headers.get(name) for name in key_page.HEADERS} == key_page.HEADERS


def test_an_installed_copy_has_every_file_of_the_page():
    """The package names its data. A file that it leaves out would be missing where it was installed, and nowhere else."""
    root = Path(__file__).parents[1]
    named = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["claudlobby.plane"]
    plane = root / "claudlobby/plane"
    assert {path.name for path in (plane / "key_window").iterdir()} == {"window.html", "window.js", "window.css"}
    assert {*(plane / "key_window").iterdir()} <= {path for each in named for path in plane.glob(each)}


def test_a_refusal_leaves_one_line_with_the_step_and_the_kind(service, monkeypatch, capfd):
    value, (token, process) = service.a_pass(bot="writer"), service.begin()

    def breaks(step, **given):
        raise OSError(f"cannot write {given}")

    monkeypatch.setattr(process, "ask", breaks)
    capfd.readouterr()
    assert service.ask(token, "paste", text=NEW_KEY).json() == {"state": "unavailable"}
    service.ask(token, "paste", text=NEW_KEY, by=NEW_KEY)
    service.send(value, Origin=HOST)
    service.ask_for_a_pass(Authorization="Bearer " + "B" * 43)
    out, err = capfd.readouterr()
    assert (out, err.splitlines()) == ("", [
        "key-window: window refused (OSError)", "key-window: window refused (InvalidRequest)",
        "key-window: open refused (AccessDenied)", "key-window: key-window refused (AccessDenied)"])


# --- all of it together --------------------------------------------------------------------------------------


def test_a_key_goes_through_the_doors_to_its_file_and_stands_nowhere_else(crew, start, fake, monkeypatch, capfd):  # noqa: F811
    """With the real process and the real operation, in the test team. Only its proof that it works for this service, which
    needs an installation, has a stand-in (``test_key_process.py`` has that one)."""
    start(base=fake.base)  # puts the test's own beginning in front of each process
    ensure_host_uid(crew.root / "state")
    (crew.root / "state/plane").chmod(0o700)
    bind_source(crew.root)
    service, answers = Service(crew.root), []
    for name in ("authorization", "origin", "content-type", "x-claudlobby-owner"):
        del service.client.headers[name]
    service.windows._start = KeyProcess
    value = service.windows.new_pass(Row(FLEET, None, KEY), service.connected.binding)
    token = service.open(value)

    def step(name: str, **given) -> dict:
        answers.append(service.ask(token, name, **given))
        while answers[-1].json()["state"] in ("started", "checking", "saving", "restarting"):
            answers.append(service.ask(token, "state", seen=answers[-1].json()["at"]))
        assert {one.status_code for one in answers} == {200}
        return answers[-1].json()

    ready = step("open")
    refused = step("enter", values={KEY: "lin-made-up-wrong-key-3333"}, shown=ready["keys"][0]["goes_to"])
    checked = step("enter", values={KEY: NEW_KEY}, shown=ready["keys"][0]["goes_to"])
    saved = step("save", number=checked["number"])
    assert [one["state"] for one in (ready, refused, checked, saved)] == ["ready", "refused", "checked", "saved"]
    assert KeyWindow(crew.root, FLEET, key=KEY).open()["state"] == "ready" and NEW_KEY in crew.level.read_text()
    [process] = service.windows._processes.values()
    _until(lambda: not process.is_running, "the end of the process")

    left = {"answers": "".join(one.text for one in answers), "output": "".join(capfd.readouterr()),
            "arguments": str(process._process.args)}
    folder = crew.root.parent
    left |= {str(path.relative_to(folder)): path.read_bytes().decode("latin-1") for path in folder.rglob("*")
             if path.is_file() and path != crew.level}
    never = (NEW_KEY, "wrong-key-3333", value, token)
    assert [(where, one[-4:]) for where, text in left.items() for one in never if one in text] == []
    assert OLD_KEY not in left["answers"]
