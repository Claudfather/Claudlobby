"""The process that has the typed keys (#3404): what it takes and says through its pipe, whom it works for, and when it ends.

Each test starts the real process. ``child`` is what it runs before ``main``: with the test team of ``key_crew`` and its fake
provider, or with ``Slow``, a window whose steps wait until the test lets them go on. Only the last tests ask for the proof
that it belongs to the owner service, which needs an installation. Every key is made up.
"""

from __future__ import annotations

from importlib import import_module
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import time

import pytest

from claudlobby.dotenv import read
from claudlobby.plane import key_process
from claudlobby.plane.key_process import KeyProcess
from claudlobby.plane.owner_access import AccessDenied
from tests.fixtures.current_runtime import current_runtime as cold  # noqa: F401 - a fixture
from tests.fixtures.fake_provider import fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import FLEET, KEY, NEW_KEY, OLD_KEY, Crew, _set
from tests.test_connector_keys import _events, crew  # noqa: F401 - a fixture
from tests.test_connector_link import _settings, keys  # noqa: F401 - a fixture
from tests.test_github_window import CODE, UNUSED, Maker
from tests.test_plane_owner_messages import active, native_owner_gateway  # noqa: F401 - fixtures

ENTRY = """import sys
sys.path.insert(0, sys.argv[1])
from tests.test_key_process import child
child(sys.argv[2], **{given!r})
"""
WAIT_S = 60


# --- what the process runs -------------------------------------------------------------


def child(root: str, *, folder: str, base: str | None = None, forget: float | None = None) -> None:
    def admitted(_root, step):
        if Path(folder, "update").exists():
            raise AccessDenied("generated_context_refused")
        with open(Path(folder, "admitted"), "a") as log:
            print("begins", file=log, flush=True)
            try:
                return step()
            finally:
                print("ends", file=log, flush=True)

    key_process._for_the_service = admitted
    if base:
        Crew(Path(folder), base, _set, os.environ.__setitem__)
    else:
        import_module("claudlobby.key_window").KeyWindow = import_module("claudlobby.github_window").GithubWindow = Slow
    if forget is not None:
        key_process.FORGET_AFTER_S = forget
    key_process.main(root)


class Slow:
    def __init__(self, root, fleet, *, say, leave, **_row):
        self.folder, self.say, self.leave = root, say, leave
        self.is_done, self.state = False, {"state": "found", "number": 1}
        self.is_saved = True  # as with an App that is on no account yet

    def _at(self, name: str) -> None:
        (self.folder / name).touch()
        while not (self.folder / f"{name}.go").exists():
            time.sleep(0.01)

    def enter(self, values: dict, shown: list) -> dict:
        self.say({"state": "checking"})
        self._at("check")
        return {"state": "checked"}

    def paste(self, text: str) -> dict:
        print(text)
        print(text, file=sys.stderr)
        subprocess.run(["/bin/sh", "-c", f"echo {text}; echo {text} >&2"], check=True)
        raise RuntimeError(text)

    def check(self, number: int) -> dict:
        import ctypes

        return {"state": "checked", "core": resource.getrlimit(resource.RLIMIT_CORE)[0],
                "dumpable": ctypes.CDLL(None).prctl(3, 0, 0, 0, 0) if sys.platform == "linux" else 0,
                "usual": [os.path.sameopenfile(usual, os.open(os.devnull, os.O_RDWR)) for usual in (0, 1, 2)]}

    def save(self, number: int) -> dict:
        self._at("write")
        self.is_done = True
        restarted: list[str] = []
        for bot in ("writer", "tester"):
            if self.leave():
                break
            self._at(bot)
            restarted.append(bot)
        (self.folder / "saved").write_text(json.dumps(restarted))
        return {"state": "saved", "restarted": restarted}

    def made(self, **given) -> dict:
        return self.save(1)

    keep = look = made


# --- what a test does ------------------------------------------------------------------


def _until(true, what: str) -> None:
    deadline = time.monotonic() + WAIT_S
    while not true():
        assert time.monotonic() < deadline, f"never: {what}"
        time.sleep(0.01)


class Held:
    """A process under test, and the folder in which its ``Slow`` window waits."""

    def __init__(self, folder: Path, process: KeyProcess):
        self.folder, self.process, self.pid = folder, process, process._process.pid

    def began(self, name: str) -> None:
        _until((self.folder / name).exists, name)

    def go(self, *names: str) -> None:
        for name in names:
            (self.folder / f"{name}.go").touch()

    def go_through(self, step: str, **given) -> dict:
        assert self.process.ask(step, **given)
        return self.settled()

    def settled(self) -> dict:
        _until(lambda: self.process._step is None, "the end of the step")
        return self.state

    @property
    def state(self) -> dict:
        return self.process.told()[1]

    def ended(self) -> dict:
        """What it came to, once it is gone."""
        _until(lambda: not self.process.is_running, "its end")
        with pytest.raises(ProcessLookupError):
            os.kill(self.pid, 0)
        return self.state

    @property
    def restarted(self) -> list[str]:
        return json.loads((self.folder / "saved").read_text())


@pytest.fixture
def start(tmp_path, monkeypatch):
    made: list[Held] = []

    def begin(root: Path = tmp_path, link: str | None = None, **given) -> Held:
        monkeypatch.setattr(key_process, "_ENTRY", ENTRY.replace("{given!r}", repr({"folder": str(tmp_path), **given})))
        made.append(Held(tmp_path, KeyProcess(root, fleet=FLEET, link=link, key=None if given.get("base") else KEY)))
        return made[-1]

    yield begin
    for held in made:
        if held.process.is_running:
            os.kill(held.pid, signal.SIGKILL)


# --- a key goes through it ------------------------------------------------------------


@pytest.fixture
def team(crew, start, fake):  # noqa: F811
    return lambda: start(crew.root, base=fake.base)


def test_a_key_goes_from_the_pipe_to_the_file_and_the_process_is_gone(crew, team):  # noqa: F811
    held, told = team(), []
    told.append(held.go_through("open"))
    told.append(held.go_through("paste", text=f"{KEY}={NEW_KEY}"))
    told.append(held.go_through("check", number=told[-1]["number"]))
    told.append(held.go_through("save", number=told[-1]["number"]))
    assert [state["state"] for state in told] == ["ready", "found", "checked", "saved"]
    assert held.ended() == told[-1] and told[-1]["is_saved"]
    assert read(crew.level)[KEY] == NEW_KEY
    said = json.dumps([told, held.process._process.args, _events(crew)])
    assert [key for key in (NEW_KEY, OLD_KEY) if key in said] == []


def test_a_new_app_goes_from_github_to_the_file_and_the_process_is_gone(crew, start, fake, keys, tmp_path):  # noqa: F811
    github = Maker(fake, keys, tmp_path)
    crew.paths.fleet_yaml.write_text(_settings())
    held = start(crew.root, base=fake.base, link="github")
    told = [held.go_through("open"), held.go_through("go", account="acme"), held.go_through("made", code=CODE, account="acme")]
    github.installations = [github.on("acme")]
    told.append(held.go_through("look"))
    assert [state["state"] for state in told] == ["ready", "go", "waits", "linked"] and held.ended() == told[-1]
    assert read(crew.level)["GITHUB_APP_INSTALLATION_ID"] == "777"
    said = json.dumps([told, held.process._process.args])
    assert [one for one in (CODE, *UNUSED.values(), *github.pem.splitlines()[1:-1]) if one in said] == []


def test_it_asks_anew_for_each_step_whether_it_may_and_holds_that_no_longer(crew, team):  # noqa: F811
    held, log = team(), crew.home.parent / "admitted"
    for number, (step, given) in enumerate([("open", {}), ("paste", {"text": f"{KEY}={NEW_KEY}"}), ("check", {"number": 1})], 1):
        held.go_through(step, **given)
        assert log.read_text().split() == ["begins", "ends"] * number


def test_an_update_that_begins_meanwhile_costs_nothing_that_was_taken_before(crew, team):  # noqa: F811
    held, update = team(), crew.home.parent / "update"
    found = held.go_through("paste", text=f"{KEY}={NEW_KEY}")
    update.touch()
    assert held.go_through("check", number=found["number"]) == {"state": "not_now", "before": found}
    # A list that comes in just then is not kept. The page sends it again.
    assert held.go_through("paste", text=f"{KEY}=lin-made-up-another-0002") == {"state": "not_now", "before": found}
    update.unlink()
    checked = held.go_through("check", number=found["number"])
    assert checked["state"] == "checked"
    update.touch()
    held.go_through("save", number=checked["number"])
    os.kill(held.pid, signal.SIGKILL)
    assert held.ended() == {"state": "lost", "may_be_saved": False, "before": checked}


# --- when it ends -----------------------------------------------------------------------


@pytest.mark.parametrize("how", ["end", "stop", "SIGTERM", "SIGHUP", "SIGINT", "SIGKILL"])
@pytest.mark.parametrize("during", ["nothing", "check"])
def test_it_ends_at_once_when_it_saves_nothing(start, how, during):
    """One that something else ended is lost, also between two steps: a page that got its last answer again would ask on."""
    held, checked = start(), None
    if during == "check":
        held.process.ask("enter", values={KEY: NEW_KEY}, shown=[])
        held.began("check")
    else:
        checked = held.go_through("check", number=1)
    _tell(held, how)
    lost = {"state": "lost", "may_be_saved": False}
    assert held.ended() == (lost if checked is None else lost | {"before": checked} if how.startswith("SIG") else checked)


def test_one_that_does_not_read_yet_ends_at_once_too(start, monkeypatch):
    """Until then its window's row would count as taken, for a person who opens the same one again."""
    begin = KeyProcess.__init__
    monkeypatch.setattr(KeyProcess, "__init__", lambda self, *given, **more: (
        monkeypatch.setattr(key_process, "_ENTRY", f"import time\ntime.sleep({10 * WAIT_S})\n"), begin(self, *given, **more))[1])
    held = start()
    held.process.end()
    held.ended()


def _tell(held: Held, how: str) -> None:
    os.kill(held.pid, getattr(signal, how)) if how.startswith("SIG") else getattr(held.process, how)()


@pytest.mark.parametrize("how, restarted", [("end", ["writer", "tester"]), ("stop", []), ("SIGTERM", []), ("SIGHUP", [])])
def test_an_end_never_cuts_off_a_save(start, how, restarted):
    """The window's own end leaves the save its restarts. The service's stop leaves it the file and the record."""
    held = start()
    held.process.ask("save", number=1)
    held.began("write")
    _tell(held, how)
    held.go("write", "writer", "tester")
    assert held.ended() == {"state": "saved", "restarted": restarted}
    assert held.restarted == restarted


@pytest.mark.parametrize("step, given", [("made", {"code": "made-up", "account": "acme"}), ("keep", {}), ("look", {})])
def test_what_github_gave_is_saved_whoever_closes_the_window(start, step, given):
    held = start(link="github")
    held.process.ask(step, **given)
    held.began("write")
    held.process.end()
    held.go("write", "writer", "tester")
    assert held.ended()["state"] == "saved"


def test_a_restart_that_has_begun_ends_before_the_process_does(start):
    held = start()
    held.process.ask("save", number=1)
    held.go("write")
    held.began("writer")
    held.process.stop()
    held.go("writer")
    assert held.ended()["restarted"] == held.restarted == ["writer"]


def test_after_a_save_it_ends_by_itself(start):
    held = start()
    held.go("write", "writer", "tester")
    assert held.go_through("save", number=1)["state"] == "saved"
    assert held.ended()["state"] == "saved"
    assert not held.process.ask("check", number=1) and held.state["state"] == "saved"


def test_a_key_that_nobody_saves_is_forgotten(start):
    held = start(forget=0.5)
    held.go("check")
    held.process.ask("enter", values={KEY: NEW_KEY}, shown=[])
    assert held.ended() == {"state": "forgotten", "before": {"state": "found", "number": 1}}


def test_a_step_that_takes_longer_than_that_is_not_cut_off(start):
    held = start(forget=0.05)
    held.process.ask("save", number=1)
    held.began("write")
    time.sleep(0.2)
    held.go("write", "writer", "tester")
    assert held.ended() == {"state": "saved", "restarted": ["writer", "tester"]}


@pytest.mark.parametrize("step, given, waits_at, may_be_saved", [
    ("enter", {"values": {KEY: NEW_KEY}, "shown": []}, "check", False), ("save", {"number": 1}, "write", True)])
def test_a_killed_process_is_told_from_one_that_answered(start, step, given, waits_at, may_be_saved):
    held = start()
    held.process.ask(step, **given)
    held.began(waits_at)
    os.kill(held.pid, signal.SIGKILL)
    assert held.ended() == {"state": "lost", "may_be_saved": may_be_saved}


def test_it_takes_one_step_at_a_time_and_none_after_its_end(start):
    held = start()
    assert held.process.ask("enter", values={KEY: NEW_KEY}, shown=[])
    held.began("check")
    _until(lambda: held.state == {"state": "checking"}, "that it checks")
    assert not held.process.ask("save", number=1)
    held.go("check")
    assert held.settled() == {"state": "checked"}
    held.process.end()
    assert not held.process.ask("check", number=1)
    held.ended()
    assert not held.process.ask("check", number=1)


def test_each_state_has_a_number_of_its_own_so_that_a_page_misses_none(start):
    held = start()
    assert held.process.told() == (0, {})
    held.process.ask("enter", values={KEY: NEW_KEY}, shown=[])
    held.began("check")
    _until(lambda: held.process.told() == (2, {"state": "checking"}), "that it checks")
    held.go("check")
    assert held.settled() == {"state": "checked"} and held.process.told()[0] == 3
    held.go_through("check", number=1)
    assert held.process.told()[0] == 5
    held.process.ask("save", number=1)
    held.began("write")
    os.kill(held.pid, signal.SIGKILL)
    held.ended()
    assert held.process.told() == (7, {"state": "lost", "may_be_saved": True})


# --- what it leaves nowhere -------------------------------------------------------------


def test_what_goes_wrong_or_is_printed_in_it_is_told_without_its_words(start, capfd):
    held = start()
    assert held.go_through("paste", text=NEW_KEY) == {"state": "failed", "why": "RuntimeError", "is_saved": True}
    assert held.go_through("check", number=1)["state"] == "checked"  # and the pipe is still in order
    assert NEW_KEY not in "".join(capfd.readouterr())


def test_it_leaves_no_dump_and_has_only_its_own_pipe(start):
    soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
    resource.setrlimit(resource.RLIMIT_CORE, (hard, hard))
    try:
        held = start()
    finally:
        resource.setrlimit(resource.RLIMIT_CORE, (soft, hard))
    assert held.go_through("check", number=1) == {"state": "checked", "core": 0, "dumpable": 0,
                                                  "usual": [True, True, True]}


def test_one_that_cannot_begin_says_why_where_the_service_writes(tmp_path, monkeypatch, capfd):
    """It has read nothing yet that could be a key."""
    monkeypatch.setattr(key_process, "_ENTRY", "raise SystemExit('no such module')")
    held = Held(tmp_path, KeyProcess(tmp_path, fleet=FLEET, key=KEY))
    held.process.ask("enter", values={KEY: NEW_KEY}, shown=[])
    assert held.ended() == {"state": "lost", "may_be_saved": False}
    assert capfd.readouterr().err.strip() == "no such module"


# --- whom it works for ------------------------------------------------------------------


@pytest.mark.parametrize("who", ["service", "a bot", "another process", "nobody knows", "without a sign"])
def test_it_works_for_the_owner_service_alone(native_owner_gateway, monkeypatch, who):  # noqa: F811
    (adapter, *_), host, _ = native_owner_gateway
    if who == "a bot":
        monkeypatch.setenv("BOT_ID", "fleet/bot")
    elif who == "without a sign":  # for a command, that is the operator at a terminal
        for name in [name for name in os.environ if name.startswith("CLAUDLOBBY_")]:
            monkeypatch.delenv(name)
    else:
        host.external_result = {"service": 1, "another process": 0, "nobody knows": 3}[who]
    monkeypatch.setattr("claudlobby.standalone.resources.get_resources", lambda: adapter.package)
    taken: list[str] = []

    def step() -> dict:
        taken.append(who)
        return {"state": "ready"}

    if who == "service":
        assert key_process._for_the_service(adapter.root, step) == {"state": "ready"}
    else:
        with pytest.raises(AccessDenied):
            key_process._for_the_service(adapter.root, step)
    assert taken == (["service"] if who == "service" else [])


def test_the_program_itself_refuses_who_is_not_the_service(monkeypatch, tmp_path):
    """The other tests put their own beginning in front of it."""
    for name in [name for name in os.environ if name.startswith("CLAUDLOBBY_")]:
        monkeypatch.delenv(name)
    held = Held(tmp_path, KeyProcess(tmp_path, fleet=FLEET, key=KEY))
    assert held.go_through("open") == {"state": "not_now", "before": {}}
    held.process.end()
    held.ended()


def test_for_a_command_that_is_admitted_it_asks_for_no_proof_of_its_own(monkeypatch, tmp_path):
    """The window itself refuses this folder, which has no team."""
    held = Held(tmp_path, KeyProcess(tmp_path, fleet=FLEET, key=KEY, is_admitted=True))
    assert held.go_through("open")["state"] in ("closed", "failed")
    held.process.end()
    held.ended()
