"""The whole ``host owner connect`` and ``disconnect``, on a stand-in computer: its system programs, Tailscale and the
service are played by ``Machine``; the storage, the questions and the order are the real ones."""
import io
import json
from pathlib import Path
import select
import signal
from threading import Timer

import pytest

from claudlobby import owner_address
from claudlobby.command_result import CommandFailure
from claudlobby.commands import host_owner_connect as command
from claudlobby.standalone.installation import InstallationError
from claudlobby.owner_address import AddressRefused, INSTALL, LOGINCTL, REMOVE, SYSTEMCTL, TAILSCALE, TIMEOUT, TRUE
from claudlobby.plane.ids import ensure_host_uid
from claudlobby.plane.owner_access import AccessDenied, AccessUnavailable, OwnerAccess
from claudlobby.plane.owner_replacement import Connection, OwnerReplacement
from claudlobby.runtime_admission import ReleaseMismatch
from tests.connected_session import ISSUER, NEXT_OWNER, ORIGIN, OWNER, ask, code_of, connect, pair

NAME = "home-server.example.ts.net"
ADDRESS = "192.0.2.7"
NOT_TEXT = UnicodeDecodeError("utf-8", b"\xc3chris", 0, 1, "invalid continuation byte")


class Machine:
    """What root's programs do to a computer. ``steps`` is what ran, without ``sudo`` and ``timeout``."""

    def __init__(self, folder, monkeypatch):
        self.units, self.lingering = folder / "units", folder / "linger"
        for made in (self.units, self.lingering):
            made.mkdir()
        self.proxy = folder / "systemd-socket-proxyd"
        self.proxy.touch()
        self.name, self.shared, self.funnel = NAME, {}, {}
        self.running, self.enabled, self.loaded = set(), set(), {}
        self.password, self.ticket, self.asked = "right", False, 0
        self.service_up, self.reachable = True, True
        self.steps, self.breaks, self.interrupts = [], None, None
        self.at_each_change, self.tailscale_on = lambda: None, True
        self.storage = None
        for name, value in {"UNITS": self.units, "LINGER": self.lingering, "PROXY": str(self.proxy), "LISTENERS": (),
                            "_ROOT": folder.stat().st_uid, "_sudo": self.sudo, "_look": self.look,
                            "service_answers": self.service, "answers": self.reach, "trusted": lambda path: None}.items():
            monkeypatch.setattr(owner_address, name, value)
        monkeypatch.setattr(owner_address.Relay, "_only_root_connects", lambda relay: relay.units[0] in self.running)
        monkeypatch.setattr(command.sys, "platform", "linux")
        monkeypatch.setattr(command, "_tailscale", lambda: (self.name, (ADDRESS,), OWNER, "sam@example.com"))

    def service(self, path, name, line, *, seconds=0):
        return self.service_up and self.storage()

    def reach(self, name, address, line):
        relay = next(iter(self.shared.get(name, {}).values()), None)
        if not (self.reachable and relay and self.running and self.service_up):
            raise AddressRefused(f"https://{name} doesn't work yet: nothing answers there.")

    def look(self, *argv):
        if argv[0] == TAILSCALE and not self.tailscale_on:
            raise AddressRefused("tailscale doesn't answer on this computer.")
        if argv == (TAILSCALE, "status", "--json", "--peers=false"):
            return json.dumps({"Self": {"DNSName": self.name + "."}})
        if argv == (TAILSCALE, "serve", "status", "--json"):
            return json.dumps({"TCP": {"443": {"HTTPS": True}} if self.shared else {},
                               "Web": {f"{name}:443": {"Handlers": {at: {"Proxy": to} for at, to in handlers.items()}}
                                       for name, handlers in self.shared.items()}, "AllowFunnel": self.funnel})
        assert argv[:2] == (SYSTEMCTL, "show")
        unit = argv[2]
        if argv[3] == "--property=ActiveState":
            return f"ActiveState={'active' if unit in self.running else 'inactive'}\n"
        relay = command.Relay(command.os.getuid(), command._account(), self.socket)
        if self.loaded.get(unit) != relay.texts()[unit]:
            return "LoadState=not-found\n"
        return "".join(f"{key}={value}\n" for key, value in {
            "LoadState": "loaded", "ActiveState": "active" if unit in self.running else "inactive",
            "UnitFileState": "enabled" if unit in self.enabled else "disabled", **relay.loaded_as()[unit]}.items())

    def sudo(self, *argv, data=None, shown=False):
        if argv == ("-k",):
            self.ticket = False
            return 0, ""
        if argv[:2] == ("-n", "-k"):
            return int(self.password is not None), ""
        if argv == ("-n", TRUE):
            return int(not self.ticket), ""
        if argv[0] == "-p":
            self.asked += 1
            self.ticket = self.password in ("right", None)
            return int(not self.ticket), ""
        assert self.ticket, "nothing runs as root without the password"
        assert argv[0] == TIMEOUT and argv[1].isdigit()
        program, *rest = argv[2:]
        step = " ".join((Path(program).name, *rest))
        self.steps.append(step)
        self.at_each_change()
        if self.breaks and self.breaks in step:
            return 1, "it is broken"
        code = self.run(program, rest, data) or 0
        if self.interrupts and self.interrupts in step:
            signal.raise_signal(signal.SIGHUP)
        return code, "it isn't loaded" if code else ""

    def run(self, program, rest, data):
        if program == REMOVE:
            for path in rest[1:]:
                Path(path).unlink(missing_ok=True)
        elif program == INSTALL:
            assert rest[:-1] == ["-o", "root", "-g", "root", "-m", "0644", "-T", "/dev/stdin"]
            Path(rest[-1]).write_text(data)
            Path(rest[-1]).chmod(0o644)
        elif program == LOGINCTL:
            (self.lingering / rest[1]).touch()
        elif program == TAILSCALE and rest[-1] == "off":
            del self.shared[self.name]
        elif program == TAILSCALE:
            assert rest[:3] == ["serve", "--bg", "--https=443"]
            self.shared[self.name] = {"/": rest[3]}
        else:
            verb, names = [word for word in rest if not word.startswith("-")][0], [w for w in rest if w.startswith("claud")]
            if verb == "daemon-reload":
                self.loaded = {path.name: path.read_text() for path in self.units.iterdir()}
            elif verb == "enable":
                self.enabled.update(names), self.running.update(names)
            else:  # systemd refuses a unit that has no file, and still does the others
                there = {name for name in names if name in self.loaded or (self.units / name).exists()}
                self.running.difference_update(there)
                self.enabled.difference_update(there if verb == "disable" else ())
                return 5 if len(there) < len(names) else 0


class Terminal:
    """A person who answers each question with the next of ``answers``; one may be a function that is called then."""

    def __init__(self, *answers):
        self.answers, self.text, self.question = list(answers), "", ""

    def write(self, text):
        self.text += text

    def flush(self):
        pass

    def fileno(self):
        raise io.UnsupportedOperation

    def readline(self, _):
        assert self.answers, "one question too many: " + self.text[-200:]
        answer = self.answers.pop(0)
        answer = answer() if callable(answer) else answer
        if isinstance(answer, BaseException):
            raise answer
        self.text += answer + "\n"
        return answer + "\n"


@pytest.fixture
def machine(tmp_path, monkeypatch):
    root = tmp_path / "root"
    ensure_host_uid(root / "state")
    made = Machine(tmp_path, monkeypatch)
    made.store = OwnerAccess(root)
    made.socket = root / "state/owner/owner.sock"
    made.settings = {"workspace_issuer": ISSUER, "workspace_origin": ORIGIN, "tailscale": TAILSCALE}
    made.bound = []
    monkeypatch.setattr(command, "_service", lambda _root: ((made.settings, made.socket), ("front-desk", "store")))

    def history(_root):
        if not made.bound:
            from claudlobby.plane.owner_source import SourceNeedsBinding
            raise SourceNeedsBinding("not bound")
    monkeypatch.setattr("claudlobby.plane.owner_source.inspect_source", history)

    def bind(root):
        made.at_each_change()
        made.bound.append(root)
    monkeypatch.setattr("claudlobby.plane.owner_source.bind_source", bind)

    def storage():
        """The service starts for a website only once its storage is there."""
        try:
            made.store.workspace().status()
            return True
        except Exception:  # noqa: BLE001
            return False
    made.storage = storage
    made.now = lambda: made.store.replacement().connection()
    # Who may write is asked only about teams that nobody may write to yet; the tests of that question empty ``may``.
    made.may, made.people, made.refuses = {"front-desk": "sam", "store": "sam"}, {"reviewer": "other", "kim": "person"}, {}
    made.answers = dict(made.may)

    def allow(_store, connection, team, name, *, actions=("message", "answer")):
        if connection != made.now():
            raise AccessDenied("connection_changed")
        if team in made.refuses:
            raise made.refuses[team]
        for action in actions:
            {"message": made.may, "answer": made.answers}[action][team] = name
    for name, value in {"names": lambda _store, connection, teams: {team: (made.may.get(team), made.answers.get(team))
                                                                   for team in teams}, "allow": allow,
                        "known": lambda _store, name: made.people.get(name)}.items():
        monkeypatch.setattr(command.writes, name, value)
    monkeypatch.setattr(command, "_account", lambda: "sam")
    made.digits = lambda person=OWNER, **who: lambda: code_of(ask(made.store, person, **who))
    return made


def connected(machine, *answers):
    terminal = Terminal(*(answers or ("y", machine.digits(), "y")))
    done = command.connect(machine.store, terminal)
    assert not terminal.answers and not machine.ticket
    return done, terminal.text


def refused(machine, *answers, what=command.connect):
    terminal = Terminal(*answers)
    with pytest.raises(CommandFailure) as stopped:
        what(machine.store, terminal)
    assert not terminal.answers, "a question wasn't asked"
    assert not machine.ticket, "root's rights ended with the command"
    return str(stopped.value), terminal.text


def test_a_first_connection_from_nothing(machine):
    done, text = connected(machine)
    assert done.data == {"state": "connected", "address": f"https://{NAME}"}
    now = machine.now()
    assert now.works and now.owner.principal == OWNER
    assert (now.binding.issuer, now.binding.operational_origin) == (ISSUER, ORIGIN)
    listens, relays = command.Relay(command.os.getuid(), command._account(), machine.socket).units
    assert machine.steps == [
        f"install -o root -g root -m 0644 -T /dev/stdin {machine.units / listens}",
        f"install -o root -g root -m 0644 -T /dev/stdin {machine.units / relays}",
        "systemctl daemon-reload", f"systemctl --quiet enable --now {listens}",
        f"tailscale serve --bg --https=443 unix:/run/claudlobby-owner-{command.os.getuid()}.sock",
        f"loginctl enable-linger {command._account()}"]
    assert machine.bound == [machine.store.root] and machine.asked == 1
    for said in (NAME, "sam@example.com", "front-desk, store", str(machine.units / listens), "Your bots keep working",
                 "Only you can read anything there", "Never type digits that somebody or a bot sends you",
                 "answer no", "can read everything in your teams"):
        assert said in " ".join(text.split())
    assert "old connection" not in text and "without a password" not in text


def test_connected_and_in_order_changes_nothing_after_a_no(machine):
    connected(machine)
    before, machine.steps = machine.now(), []
    done, text = connected(machine, "")
    assert done.data["state"] == "connected" and "It is connected to accounts.example.test, since" in text
    assert "This will" not in text
    assert (machine.now(), machine.steps, machine.asked) == (before, [], 1)


def test_another_website_account_takes_over_with_the_password_and_no_new_files(machine):
    connected(machine)
    before, machine.steps = machine.now(), []
    connected(machine, "y", machine.digits(), "yes")
    assert machine.now().binding.subject != before.binding.subject
    assert machine.steps == [] and machine.asked == 2, "the password is asked for every time"


@pytest.mark.parametrize("broken", ["relay", "address", "service", "name"])
def test_a_connection_out_of_reach_is_repaired_without_digits(machine, broken):
    connected(machine)
    before, machine.steps = machine.now(), []
    if broken == "relay":
        machine.running.clear()
    elif broken == "address":
        machine.shared.clear()
    elif broken == "name":
        machine.name = "kitchen.example.ts.net"
    else:
        answers = iter((False,))  # the look finds it stopped, and it is up again afterwards
        works = machine.service
        owner_address.service_answers = lambda *a, **k: next(answers, None) is not False and works(*a, **k)
    done, text = connected(machine, "y")
    assert "connected again" in done.lines[0] and f"https://{machine.name}" in done.lines[0]
    assert "can't reach it now" in text and machine.now() == before
    assert text.count("  - ") == 1 and ("  - wait for the service here" in text) is (broken == "service")
    assert machine.name in machine.shared
    assert ("remove this computer there" in done.lines[-1]) is (broken == "name")


@pytest.fixture
def anothers(machine):
    """This computer is still another person's, and nothing leads to it, as after an old setup."""
    OwnerAccess.initialize(machine.store.root)
    connect(machine.store, pair(machine.store, NEXT_OWNER))
    return machine


def test_another_person_s_connection_ends_before_anything_else(anothers):
    seen = []
    anothers.at_each_change = lambda: seen.append(anothers.now().works)
    done, text = connected(anothers)
    assert len(seen) == 7 and not any(seen), "the records were marked and six steps ran as root"
    assert anothers.now().owner.principal == OWNER
    assert "for another Tailscale account. That happens first." in " ".join(text.split())
    assert "stays" in done.lines[-1]


def test_a_failed_run_never_brings_another_person_back(anothers):
    said, _ = refused(anothers, "y", anothers.digits(), "n")
    assert "No website can read this computer now." in said
    assert NAME in anothers.shared and not anothers.now().owner.active


@pytest.fixture
def anothers_with_an_address(machine):
    """Another person's connection behind an address that is all there, and only its relay is stopped."""
    connected(machine)
    machine.store.replacement().end(expected=machine.now())
    connect(machine.store, pair(machine.store, NEXT_OWNER))
    machine.running.clear()
    return machine


def test_an_address_from_before_never_leads_another_person_back(anothers_with_an_address):
    machine = anothers_with_an_address
    machine.interrupts = "enable --now"
    said, _ = refused(machine, "y")
    assert machine.running and not machine.now().works and "No website can read this computer now." in said


def test_the_wrong_password_ends_nobody_s_connection(anothers_with_an_address):
    machine = anothers_with_an_address
    before, machine.password, machine.bound[:] = machine.now(), "forgotten", ["marked"]
    said, _ = refused(machine, "y")
    assert said.endswith("Nothing was changed.") and machine.now() == before and before.works


def test_another_person_can_t_ask_while_this_one_may(machine):
    """Nor do they learn anything by it: digits that somebody else could show are answered as any others."""
    def another_asks():
        with pytest.raises(AccessDenied) as told:
            ask(machine.store, NEXT_OWNER)
        assert told.value.code == "workspace_replacement_open"
        with machine.store._connection() as conn:
            assert conn.execute("SELECT count(*) FROM workspace_challenges").fetchone()[0] == 0
        return "12345678"
    _, text = connected(machine, "y", another_asks, "87654321", machine.digits(), "y")
    assert text.count("No waiting request has those digits, or its time ran out.") == 2


def test_a_request_that_became_another_person_s_is_refused(machine, monkeypatch):
    from dataclasses import replace
    workspace = type(machine.store.workspace())
    find = workspace.inspect_code

    def theirs(self, code):
        found = find(self, code)
        return replace(found, owner=replace(found.owner, principal=NEXT_OWNER))
    monkeypatch.setattr(workspace, "inspect_code", theirs)
    said, text = refused(machine, "y", machine.digits())
    assert "changed by something else" in said and "Connect? [y/N]" not in text


def test_the_same_person_keeps_the_connection_until_the_second_yes(machine):
    connected(machine)
    before = machine.now()
    said, _ = refused(machine, "y", machine.digits(), "n")
    assert machine.now() == before and "The connection that was there is unchanged." in said
    with pytest.raises(AccessDenied):  # the opening ended with the command
        ask(machine.store)


def test_no_is_the_default_and_then_nothing_was_changed(machine):
    for answer in ("", "n", "yep", "Y es"):
        said, _ = refused(machine, answer)
        assert said == "Nothing was changed."
    assert machine.steps == [] and machine.asked == 0 and not machine.store.path.exists() and not machine.bound


def test_the_wrong_password_sets_nothing_up(machine):
    machine.password = "forgotten"
    said, _ = refused(machine, "y")
    assert "password" in said and "`sudo`" in said and said.endswith("Nothing was changed.")
    assert machine.steps == [] and not machine.bound and not machine.store.path.exists()


def test_a_computer_that_asks_no_password_says_what_that_means(machine):
    machine.password = None
    _, text = connected(machine)
    assert "a bot here could do this too" in " ".join(text.split())


STEPS = ["install", "daemon-reload", "enable --now", "serve --bg", "enable-linger"]


@pytest.mark.parametrize("step", STEPS)
def test_a_step_that_fails_is_named_and_the_next_run_finishes(machine, step):
    machine.breaks = step
    said, _ = refused(machine, "y")
    assert "didn't work: it is broken" in said and "No website can read this computer now." in said
    there = [str(path) for path in machine.units.iterdir()] + [f"https://{name}" for name in machine.shared]
    assert all(one in said for one in there) and ("Set up so far" in said) is bool(there)
    machine.breaks = None
    connected(machine)
    assert machine.now().works


@pytest.mark.parametrize("step", STEPS)
def test_a_lost_line_during_a_step_is_cleaned_up_and_the_next_run_finishes(anothers, step):
    anothers.interrupts = step
    said, _ = refused(anothers, "y")
    assert said.startswith("Stopped.") and str(next(anothers.units.iterdir())) in said
    assert ("Your bots now keep running" in said) is (step == "enable-linger")
    anothers.interrupts = None
    connected(anothers)
    assert anothers.now().owner.principal == OWNER


@pytest.mark.parametrize("step", STEPS)
def test_disconnect_takes_away_what_a_stopped_run_left(machine, step):
    machine.interrupts = step
    refused(machine, "y")
    machine.interrupts = None
    done = command.disconnect(machine.store, Terminal("y"))
    assert done.lines[0] == "Disconnected. No website can read this computer any more."
    assert not machine.shared and not machine.running and not machine.enabled and not list(machine.units.iterdir())


@pytest.mark.parametrize("again", [False, True])
def test_ctrl_c_while_the_last_write_ends_says_that_it_is_connected(machine, monkeypatch, again):
    from claudlobby.plane.owner_replacement import OwnerReplacement
    if again:
        connected(machine)
    before, write = machine.now() if again else None, OwnerReplacement.replace

    def late(self, *args, **kwargs):
        write(self, *args, **kwargs)
        raise KeyboardInterrupt
    monkeypatch.setattr(OwnerReplacement, "replace", late)
    said, _ = refused(machine, "y", machine.digits(), "y")
    assert machine.now().works and machine.now() != before
    assert "It was connected just before that. `claudlobby host owner disconnect` ends it." in said


def test_storage_that_can_t_be_read_is_never_called_ended(machine):
    connected(machine)
    machine.running.clear()
    machine.breaks = "enable --now"
    machine.at_each_change = lambda: machine.store.path.write_bytes(b"not a database")
    said, _ = refused(machine, "y")
    assert "isn't known whether a website can still read this computer" in said and "No website" not in said


@pytest.mark.parametrize("answers", [("y", KeyboardInterrupt()), ("y", EOFError()), ("y", "digits", KeyboardInterrupt()),
                                     ("y", "digits", OSError())])
def test_ctrl_c_and_a_lost_line_at_a_question_close_the_opening(machine, answers):
    said, _ = refused(machine, *(machine.digits() if one == "digits" else one for one in answers))
    assert said.startswith("Stopped.") and not machine.now().works
    with pytest.raises(AccessDenied):
        ask(machine.store)


def test_three_wrong_codes_end_it_and_a_late_one_isn_t_one_of_them(machine):
    connected(machine, "y", "12", "00000000", machine.digits(), "y")
    said, text = refused(machine, "y", "12", "00000000", "0000 0000")
    assert "That was 3 times." in said and "That isn't eight digits." in text


def test_a_request_whose_time_ran_out_at_the_yes_is_asked_for_again(machine):
    def late():
        with machine.store._connection(write=True) as conn:
            conn.execute("UPDATE workspace_challenges SET created_at=created_at-300,expires_at=expires_at-300")
        return "y"
    _, text = connected(machine, "y", machine.digits(), late, machine.digits(), "y")
    assert "Its time ran out" in text


def test_a_connection_changed_meanwhile_is_left_alone(machine):
    connected(machine)

    def meanwhile():
        machine.store.replacement().end(expected=machine.now())
        return "y"
    said, _ = refused(machine, meanwhile)
    assert "changed by something else meanwhile" in said and not machine.now().works


def test_an_address_that_doesn_t_answer_lets_nobody_ask(machine):
    machine.reachable = False
    said, _ = refused(machine, "y")
    assert "doesn't work yet" in said
    with pytest.raises(AccessDenied):
        ask(machine.store)
    machine.reachable = True
    connected(machine)


@pytest.mark.parametrize("wrong, says", [
    ({"settings": {}}, "doesn't know which website"),
    ({"settings": {"workspace_issuer": ISSUER, "workspace_origin": ORIGIN, "origin": "https://old.example.ts.net"}},
     "origin: null"),
    ({"settings": {"workspace_issuer": ISSUER, "workspace_origin": ORIGIN, "tailscale_socket": "/run/other.sock"}},
     "second Tailscale"),
    ({"funnel": {f"{NAME}:443": True}}, "public"),
    ({"shared": {NAME: {"/": "http://127.0.0.1:3000"}}}, "Something else uses"),
    ({"web_server": True}, "already uses port 443"),
    ({"proxy": None}, "which passes requests on"),
])
def test_what_stands_in_the_way_is_said_before_any_question(machine, monkeypatch, wrong, says):
    for name, value in wrong.items():
        if name == "web_server":
            monkeypatch.setattr(owner_address, "web_server_here", lambda addresses: ADDRESS in addresses)
        elif name == "proxy":
            machine.proxy.unlink()
        else:
            setattr(machine, name, value)
    said, _ = refused(machine)
    assert says in said and said.endswith("Nothing was changed.") and machine.steps == []
    assert said.count("Nothing was changed") == 1


def test_a_file_that_isn_t_ours_is_left_alone(machine):
    listens = command.Relay(command.os.getuid(), command._account(), machine.socket).units[0]
    (machine.units / listens).write_text("[Socket]\nListenStream=/run/something-else.sock\n")
    said, _ = refused(machine)
    assert "isn't ours" in said and "something-else" in (machine.units / listens).read_text()


def test_disconnect_takes_away_what_connect_made(machine):
    connected(machine)
    machine.steps = []
    terminal = Terminal("y")
    done = command.disconnect(machine.store, terminal)
    assert done.data == {"state": "disconnected"} and not machine.now().works
    assert machine.shared == {} and list(machine.units.iterdir()) == [] and not machine.running and not machine.enabled
    assert f"close https://{NAME}" in terminal.text and "stay as they are" in terminal.text
    assert command.disconnect(machine.store, Terminal()).lines == ("This computer isn't connected to a website.",)
    connected(machine)


def test_disconnect_ends_the_connection_first_and_says_what_is_left(machine):
    connected(machine)
    assert "Nothing was changed." in refused(machine, "n", what=command.disconnect)[0]
    assert machine.now().works
    machine.password = "forgotten"
    said, _ = refused(machine, "y", what=command.disconnect)
    assert "No website can read this computer any more. Still there: " in said and not machine.now().works
    assert f"https://{NAME}" in said and all(str(path) in said for path in machine.units.iterdir())
    machine.password = "right"
    command.disconnect(machine.store, Terminal("y"))
    assert machine.shared == {}


def test_disconnect_after_a_new_name_says_which_entry_stays(machine):
    connected(machine)
    machine.name = "kitchen.example.ts.net"
    connected(machine, "y")
    terminal = Terminal("y")
    done = command.disconnect(machine.store, terminal)
    assert list(machine.shared) == [NAME] and f"close https://{NAME}" not in terminal.text
    assert any(f"https://{NAME}, a name this computer had before." in line for line in done.lines)
    again = command.disconnect(machine.store, Terminal())  # nothing left to do, so neither a question nor the password
    assert again.lines[0] == "This computer isn't connected to a website." and NAME in again.lines[1]


def test_disconnect_closes_the_address_of_storage_it_can_t_read(machine):
    connected(machine)
    machine.store.path.write_bytes(b"not a database")
    machine.password = "forgotten"
    said, text = refused(machine, "y", what=command.disconnect)
    assert said.endswith("Nothing was changed.") and "end the connection" not in text
    machine.password = "right"
    said, _ = refused(machine, "y", what=command.disconnect)
    assert machine.shared == {} and said.startswith("The address is closed.") and "can't be read now" in said
    assert "Run this again" in said and "Still there" not in said and "No website" not in said
    said, _ = refused(machine, what=command.disconnect)  # nothing to do, so no question
    assert "can't be read now" in said and said.endswith("Nothing was changed.")


def test_disconnect_never_says_done_while_the_connection_stands(machine, monkeypatch):
    connected(machine)
    now, reads = command._now, []
    monkeypatch.setattr(command, "_now", lambda store: now(store) if reads else reads.append(1))
    said, _ = refused(machine, "y", what=command.disconnect)
    assert machine.shared == {} and said == ("The address is closed. This computer's connection still stands. "
                                             "Run this again to finish.")
    assert command.disconnect(machine.store, Terminal("y")).data == {"state": "disconnected"} and not machine.now().works


def test_disconnect_without_tailscale_ends_the_access_and_tells_what_stays(machine, monkeypatch):
    connected(machine)
    with monkeypatch.context() as patched:
        patched.setattr(owner_address, "own_name", lambda: None)
        done = command.disconnect(machine.store, Terminal("y"))
    assert not machine.now().works and list(machine.shared) == [NAME] and not list(machine.units.iterdir())
    assert any("Run this again when Tailscale is on" in line for line in done.lines)
    assert not any("had before" in line for line in done.lines)
    connected(machine)
    machine.tailscale_on = False
    done = command.disconnect(machine.store, Terminal("y"))
    again = command.disconnect(machine.store, Terminal())
    assert not machine.now().works and again.lines[0] == "This computer isn't connected to a website."
    assert all(any("tailscale doesn't answer" in line and "is still on Tailscale's list" in line for line in one.lines)
               for one in (done, again))


@pytest.mark.parametrize("why", ["it fails", "it isn't safe"])
def test_an_entry_that_tailscale_doesn_t_close_never_keeps_the_relay_running(machine, monkeypatch, why):
    connected(machine)
    if why == "it fails":
        machine.breaks = "--https=443 off"
        said, _ = refused(machine, "y", what=command.disconnect)
        assert said.endswith(f"Still there: https://{NAME}. Run this again to finish.")
    else:
        def unsafe(path):
            raise AddressRefused(f"{path} isn't safe to run")
        monkeypatch.setattr(owner_address, "trusted", unsafe)
        machine.steps = []
        lines = command.disconnect(machine.store, Terminal("y")).lines
        assert any("isn't safe to run" in line for line in lines) and not any(step.startswith("tailscale") for step in machine.steps)
    assert list(machine.shared) == [NAME] and not machine.running and not list(machine.units.iterdir())


def test_another_use_of_port_443_never_keeps_our_files_here(machine):
    connected(machine)
    machine.funnel = {f"{NAME}:443": True}
    done = command.disconnect(machine.store, Terminal("y"))
    assert not list(machine.units.iterdir()) and not machine.running and not machine.now().works
    assert any("Funnel" in line and "Run this again" in line for line in done.lines)


def test_disconnect_asks_neither_the_settings_nor_an_update_that_didn_t_finish(machine, monkeypatch):
    connected(machine)

    def updating(_root):
        raise AddressRefused("This computer's setup is being changed")
    monkeypatch.setattr(command, "_service", updating)
    command.disconnect(machine.store, Terminal("y"))
    assert not machine.now().works and machine.shared == {} and not list(machine.units.iterdir())


def test_an_account_that_no_service_file_can_name_still_ends_its_connection(machine, monkeypatch):
    connected(machine)
    for path in machine.units.iterdir():
        path.unlink()
    monkeypatch.setattr(command, "_account", lambda: "sam@example.com")
    command.disconnect(machine.store, Terminal("y"))
    assert not machine.now().works


def test_disconnect_also_ends_a_connect_that_waits_in_another_terminal(machine):
    def meanwhile():
        command.disconnect(machine.store, Terminal("y"))
        machine.ticket = False
        return "y"
    said, _ = refused(machine, "y", machine.digits(), meanwhile)
    assert "No website can read this computer now." in said and not machine.now().works and machine.shared == {}


def test_ctrl_c_as_the_connection_ends_is_never_called_unchanged(machine, monkeypatch):
    connected(machine)
    end = OwnerReplacement.end

    def ended(self, **expected):
        end(self, **expected)
        raise KeyboardInterrupt
    monkeypatch.setattr(OwnerReplacement, "end", ended)
    said, _ = refused(machine, "y", what=command.disconnect)
    assert said.startswith("Stopped. No website can read this computer any more. Still there: ")


def test_disconnect_names_what_keeps_the_bots_running(machine):
    connected(machine)
    command_line = f"`sudo loginctl disable-linger {command._account()}`"
    assert any(command_line in line for line in command.disconnect(machine.store, Terminal("y")).lines)
    assert (machine.lingering / command._account()).exists()
    connected(machine)
    (machine.lingering / command._account()).unlink()
    assert not any("disable-linger" in line for line in command.disconnect(machine.store, Terminal("y")).lines)


def test_disconnect_that_leaves_something_running_doesn_t_say_done(machine, monkeypatch):
    connected(machine)
    run = machine.run
    monkeypatch.setattr(machine, "run", lambda program, rest, data: None if "stop" in rest or "disable" in rest
                        else run(program, rest, data))
    said, _ = refused(machine, "y", what=command.disconnect)
    assert "still runs" in said and "No website can read this computer any more." in said


@pytest.mark.parametrize("fails, says", [
    ("denied", "came from another one"), ("unavailable", "can't be read or written now"),
])
def test_records_that_can_t_be_marked_are_said_as_what_they_are(machine, monkeypatch, fails, says):
    from claudlobby.plane.owner_source import SourceDenied, SourceUnavailable

    def bind(_root):
        raise {"denied": SourceDenied, "unavailable": SourceUnavailable}[fails]("no")
    monkeypatch.setattr("claudlobby.plane.owner_source.bind_source", bind)
    said, _ = refused(machine, "y")
    assert says in said and "something else meanwhile" not in said


def test_the_service_s_settings_and_the_teams_come_from_the_committed_configuration(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from claudlobby.activation_state import ActivationError
    from tests.test_host_commands import _owner_stop_family
    monkeypatch.setattr(command.sys, "platform", "linux")
    _, current, _, _, _, sock, _ = _owner_stop_family(tmp_path, monkeypatch, state="never-bound")
    current.snapshot["fleets"] = {"store": {}, "front-desk": {}}

    @contextmanager
    def admitted(root, *, identity):
        yield current
    monkeypatch.setattr("claudlobby.runtime_admission.RuntimeIdentity.current", lambda: None)
    monkeypatch.setattr("claudlobby.runtime_admission.mutation_admission", admitted)
    (settings, target), teams = command._service(tmp_path)
    assert (settings["workspace_issuer"], settings["workspace_origin"], settings["origin"]) == (
        "https://website.example.test", "https://plane.example.test", "https://owner.example.test")
    assert target == sock and teams == ("front-desk", "store")

    for unit in current.snapshot["units"]:
        unit["enroll"] = False
    assert command._service(tmp_path)[0] is None

    @contextmanager
    def updating(root, *, identity):
        raise ActivationError("maintenance")
        yield
    monkeypatch.setattr("claudlobby.runtime_admission.mutation_admission", updating)
    with pytest.raises(AddressRefused, match="host update status"):
        command._service(tmp_path)
    monkeypatch.setattr(command.sys, "platform", "darwin")
    for what in (command.connect, command.disconnect):
        with pytest.raises(CommandFailure, match="Linux for now. Nothing was changed."):
            what(OwnerAccess(tmp_path), Terminal())


STATUS = {"BackendState": "Running", "Version": "1.104.7-tfb3b9b296-g0651cc45e", "CertDomains": [NAME],
          "Self": {"Online": True, "DNSName": NAME + ".", "TailscaleIPs": [ADDRESS, "fd7a:115c:a1e0::7"]}}
WHO = {"Node": {"User": 1001, "Addresses": [ADDRESS + "/32"]}, "UserProfile": {"ID": 1001, "LoginName": "sam@example.com"}}


@pytest.mark.parametrize("status, who, control, says", [
    ({}, {}, None, None),
    ({}, {}, "https://headscale.example.test", "isn't run by Tailscale itself"),
    ({"BackendState": "NeedsLogin"}, {}, None, "isn't signed in"),
    ({"Version": "1.60.0-t0123456789-g0123456789"}, {}, None, "needs 1.104.7 or newer"),
    ({"CertDomains": None}, {}, None, "HTTPS Certificates"),
    ({}, {"Node": {**WHO["Node"], "Tags": ["tag:server"]}}, None, "belongs to a tag"),
    ({"Self": {**STATUS["Self"], "TailscaleIPs": []}}, {}, None, "doesn't answer"),
])
def test_tailscale_names_the_computer_and_its_owner(tmp_path, monkeypatch, status, who, control, says):
    answers = {"debug prefs": {"ControlURL": control or "https://controlplane.tailscale.com"},
               "status --json --peers=false": {**STATUS, **status}, f"whois --json --proto=tcp {ADDRESS}": {**WHO, **who}}
    program = tmp_path / "tailscale"
    program.write_text('#!/bin/sh\ncase "$*" in\n' + "".join(
        f"  '{asked}') cat <<'END'\n{json.dumps(answer)}\nEND\n  ;;\n" for asked, answer in answers.items())
        + "  *) exit 7;;\nesac\n")
    program.chmod(0o755)
    checked = []
    monkeypatch.setattr(owner_address, "TAILSCALE", str(program))
    monkeypatch.setattr(owner_address, "trusted", checked.append)
    if says is None:
        assert command._tailscale() == (NAME, (ADDRESS, "fd7a:115c:a1e0::7"), OWNER, "sam@example.com")
    else:
        with pytest.raises(AddressRefused, match=says):
            command._tailscale()
    assert checked == [str(program)]


def test_a_tailscale_that_others_can_change_is_never_asked(monkeypatch):
    def refuse(path):
        raise AddressRefused(f"{path} isn't safe to run")
    monkeypatch.setattr(owner_address, "trusted", refuse)
    monkeypatch.setattr("claudlobby.plane.owner_ingress.NativePrincipalResolver", None)
    with pytest.raises(AddressRefused, match="isn't safe"):
        command._tailscale()


def test_nothing_steers_the_terminal_or_the_reader(machine, monkeypatch):
    monkeypatch.setattr(command, "_tailscale", lambda: (NAME, (ADDRESS,), OWNER, "sam\x1b[2J\u202emoc@"))
    monkeypatch.setattr(command, "_service", lambda _root: ((machine.settings, machine.socket), ("front\x1b]0;desk",)))
    done, text = connected(machine, "y", machine.digits(), "y", "y", "")
    text += " ".join(done.lines)
    assert "sam?[2J?moc@" in text and text.count("front?]0;desk") == 4 and "\x1b" not in text and "\u202e" not in text


def test_a_question_nobody_answers_ends_by_itself():
    """An update waits for every command that still runs."""
    import os
    import pty
    mine, theirs = pty.openpty()
    try:
        with io.TextIOWrapper(io.FileIO(theirs, "r+"), encoding="utf-8", line_buffering=True) as terminal:
            with pytest.raises(command._Declined, match="Nobody answered"):
                command._yes(terminal, "Go ahead?", 0.1)
            os.write(mine, b"yes\n")
            assert select.select([terminal.fileno()], [], [], 5)[0]
            with pytest.raises(command._Declined, match="Nobody answered"):  # typed before the question: it answers nothing
                command._yes(terminal, "Go ahead?", 0.1)
            Timer(0.2, os.write, (mine, b"yes\n")).start()
            assert command._yes(terminal, "Go ahead?", 5)
    finally:
        os.close(mine)


def test_nothing_stored_is_no_connection():
    assert not Connection(None, None).works


@pytest.fixture
def silent(machine):
    """This computer, where nobody may write to a team from the website yet."""
    machine.may.clear()
    machine.answers.clear()
    return machine


def asked_to_write(machine, *answers):
    done, text = connected(machine, "y", machine.digits(), "y", *answers)
    assert text.index("\nConnected.\n") < text.index("You can also write to your teams")
    assert machine.now().works and done.data["state"] == "connected"
    return " ".join(done.lines), " ".join(text.split())


@pytest.mark.parametrize("answers, may, says", [
    (("",), {}, "The website can only read for now. Run `claudlobby host owner connect` again if you want to write"),
    (("n",), {}, "only read for now"),
    (("NO",), {}, "only read for now"),
    (("y", ""), {"front-desk": "sam", "store": "sam"}, "From the website you can write to front-desk, store as sam, and answer their questions."),
    (("YES", "Chris"), {"front-desk": "chris", "store": "chris"}, "front-desk, store as chris, and"),
    (("store", ""), {"store": "sam"}, "you can write to store as sam, and answer its questions."),
    (("store, front-desk", ""), {"front-desk": "sam", "store": "sam"}, "front-desk, store as sam, and"),
    (("kitchen", "store", ""), {"store": "sam"}, "store as sam, and"),
    (("kitchen", "y store", "all"), {}, "That was 3 times. The website can only read"),
    (("y", "lead", "reviewer", "sam"), {"front-desk": "sam", "store": "sam"}, "as sam, and"),
    (("y", "lead", "x", "human:sam"), {}, "That was 3 times. The website can only read"),
    (("y", "kim", "y"), {"front-desk": "kim", "store": "kim"}, "as kim, and"),
    (("y", "kim", "", ""), {"front-desk": "sam", "store": "sam"}, "as sam, and"),
    # A line that isn't text is a wrong answer, never the default: neither a no nor the account's own name.
    ((NOT_TEXT, "store", ""), {"store": "sam"}, "store as sam, and"),
    (("y", NOT_TEXT, "chris"), {"front-desk": "chris", "store": "chris"}, "as chris, and"),
    ((command._Declined("Nobody answered."),), {}, "Nobody answered. The website can only read"),
    ((KeyboardInterrupt(),), {}, "Stopped. The website can only read"),
    (("y", EOFError()), {}, "Stopped. The website can only read"),
])
def test_who_may_write_is_asked_after_the_connection_and_no_is_the_default(silent, answers, may, says):
    said, text = asked_to_write(silent, *answers)
    assert silent.may == silent.answers == may and says in said and said.endswith("your teams are there.")
    assert "write to your teams from the website, and answer what your bots ask you" in text
    assert "as your own words, and as your yes when they ask you something" in text
    assert "None of it answers a request that waits for your approval" in text


def test_a_computer_without_teams_has_nothing_to_ask_about(silent, monkeypatch):
    monkeypatch.setattr(command, "_service", lambda _root: ((silent.settings, silent.socket), ()))
    done, text = connected(silent)
    assert "Allow it" not in text and done.lines[0].startswith("This computer has no teams yet. The website can only read")
    assert done.lines[-1] == "Go back to the website."


@pytest.mark.parametrize("answer", ["", "y", "store"])
@pytest.mark.parametrize("later", [False, True])
def test_a_connection_that_ended_during_the_question_is_never_called_connected(silent, answer, later):
    if later:
        asked_to_write(silent, "")

    def meanwhile():
        silent.store.replacement().end(expected=silent.now())
        return answer
    answers = [*(() if later else ("y", silent.digits(), "y")), meanwhile, *([""] if later or answer else [])]
    said, _ = refused(silent, *answers)
    assert said.startswith("This computer's connection was changed by something else meanwhile. No website can read this")
    assert silent.may == {} and "your teams are there" not in said


def test_a_name_that_can_t_be_used_isn_t_offered(silent, monkeypatch):
    for account in ("root", "reviewer", "Sam_1"):
        monkeypatch.setattr(command, "_account", lambda account=account: account)
        terminal = Terminal("", "", "")
        with pytest.raises(AddressRefused):
            command._which_name(silent.store, terminal)
        assert "[" not in terminal.text and "not a role such as lead" in terminal.text


def test_a_team_that_refuses_stops_there_and_the_others_stay(silent):
    silent.refuses["store"] = AddressRefused("It is being changed.")
    said, _ = asked_to_write(silent, "y", "")
    assert silent.may == {"front-desk": "sam"}
    assert "write to front-desk as sam, and answer its questions. store: It is being changed. Run `claudlobby host owner connect` again" in said
    silent.refuses = {"store": OSError("disk")}
    done, _ = connected(silent, "y")
    assert done.lines == ("From the website you can write to front-desk as sam, and answer its questions.",
                          "store: Stopped. Run `claudlobby host owner connect` again to go on.")
    silent.refuses = {"front-desk": KeyboardInterrupt()}
    silent.may.clear()
    silent.answers.clear()
    done, _ = connected(silent, "y", "")
    assert done.lines == ("The website can only read.",
                          "front-desk: Stopped. Run `claudlobby host owner connect` again to go on.")


def test_the_next_run_asks_only_about_teams_without_it_and_then_ends(silent):
    asked_to_write(silent, "store", "chris")
    before, silent.asked = silent.now(), 0
    done, text = connected(silent, "y")
    assert silent.may == {"front-desk": "chris", "store": "chris"} and "[sam]" not in text, "the name is known already"
    assert "Allow it for all of these, as chris? [y/N" in text, "a yes covers only a name that the question said"
    assert "Teams  front-desk\n" in text and done.lines == (
        "From the website you can write to front-desk, store as chris, and answer their questions.",)
    done, text = connected(silent, "")
    assert "you can write to front-desk, store as chris, and answer their questions." in text and "Allow it" not in text
    assert (silent.now(), silent.asked) == (before, 0)


@pytest.mark.parametrize("held", [{"front-desk": "sam", "store": "chris"}, {"front-desk": "lead"}, {"front-desk": "reviewer"}])
def test_a_name_that_isn_t_the_same_everywhere_or_can_t_be_one_is_asked_for(silent, monkeypatch, held):
    asked_to_write(silent, "")
    monkeypatch.setattr(command, "_service", lambda _root: ((silent.settings, silent.socket), ("front-desk", "kitchen", "store")))
    silent.may.update(held)
    silent.answers.update(held)
    done, text = connected(silent, "kitchen", "robin")
    assert "Allow it for all of these? [y/N" in text and silent.may["kitchen"] == "robin"
    assert "kitchen as robin" in done.lines[0]


GARDEN = ("front-desk", "garden", "store")


@pytest.mark.parametrize("answers, may, answered, says", [
    # Two questions, the one about writing first: "store" gets both, "garden" only what it lacks.
    (("y", "y"), {"store", "garden", "front-desk"}, {"store", "garden", "front-desk"},
     ("From the website you can write to front-desk, garden, store as sam, and answer their questions.",)),
    (("y", ""), {"store", "garden", "front-desk"}, {"store", "front-desk"},
     ("From the website you can write to front-desk, store as sam, and answer their questions. "
      "You can write to garden as sam, but not answer its questions.",)),
    (("", "garden"), {"garden", "front-desk"}, {"garden", "front-desk"},
     ("From the website you can write to front-desk, garden as sam, and answer their questions.",)),
    (("n", "n", ""), {"garden", "front-desk"}, {"front-desk"}, ("Nothing was changed.",)),
])
def test_a_team_that_may_only_be_written_to_is_asked_about_on_its_own(silent, monkeypatch, answers, may, answered, says):
    asked_to_write(silent, "")
    monkeypatch.setattr(command, "_service", lambda _root: ((silent.settings, silent.socket), GARDEN))
    silent.may.update({"front-desk": "sam", "garden": "sam"})
    silent.answers.update({"front-desk": "sam"})
    done, text = connected(silent, *answers)
    assert "You can write to garden as sam, but not answer its questions.\n" in text, "what stands is said first"
    assert text.index("Teams  store\n") < text.index("Teams  garden\n") < text.index("Allow answering their questions too?")
    assert (set(silent.may), set(silent.answers), done.lines) == (may, answered, says)


def test_a_line_that_ends_at_the_second_question_has_stored_nothing(silent, monkeypatch):
    asked_to_write(silent, "")
    silent.may["store"] = "sam"
    said, _ = refused(silent, "y", KeyboardInterrupt())
    assert said == "Stopped. Nothing new was allowed. The connection that was there is unchanged."
    assert (silent.may, silent.answers) == ({"store": "sam"}, {})


def test_a_name_that_answers_already_stays_and_stops_no_other_team(silent, monkeypatch):
    asked_to_write(silent, "")
    monkeypatch.setattr(command, "_service", lambda _root: ((silent.settings, silent.socket), GARDEN))
    silent.may["garden"] = "sam"
    silent.answers.update({"garden": "sam", "front-desk": "kim"})
    done, _ = connected(silent, "y", "sam")
    assert silent.may == dict.fromkeys(GARDEN, "sam")
    assert silent.answers == {"front-desk": "kim", "garden": "sam", "store": "sam"}
    assert done.lines[0].endswith("You can write to front-desk as sam. You can answer what the bots ask in front-desk as kim.")


def test_what_the_other_commands_allowed_is_said_as_it_is():
    assert command._written({"a": ("sam", "kim"), "b": (None, "sam"), "c": (None, None)}) == (
        "From the website you can write to a as sam. You can answer what the bots ask in a as kim; b as sam.")


def test_no_to_writing_still_offers_another_account(silent):
    asked_to_write(silent, "")
    done, text = connected(silent, "", "")
    assert text.index("Allow it for all") < text.index("another website account") and done.lines == ("Nothing was changed.",)
    said, _ = refused(silent, KeyboardInterrupt())
    assert said == "Stopped. The connection that was there is unchanged." and silent.now().works


def test_what_can_t_be_read_back_is_never_claimed(silent, monkeypatch):
    names, reads = command.writes.names, []

    def once(*args):
        reads.append(args)
        if len(reads) > 1:
            raise AccessUnavailable()
        return names(*args)
    monkeypatch.setattr(command.writes, "names", once)
    said, _ = asked_to_write(silent, "y", "")
    assert "`claudlobby host owner status` shows what this person may write to" in said and "you can write to" not in said


# The storing itself, with a real team, its records and its committed configuration.
from claudlobby.commands import host_owner_writes as writes  # noqa: E402
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: E402,F401,F811
from tests.test_host_owner import message_owner  # noqa: E402,F401
from tests.test_releases import installed  # noqa: E402,F401
from tests.test_task_read_cli import active  # noqa: E402,F401


@pytest.mark.parametrize("name", ["local-owner", "sam"])
def test_a_yes_is_stored_for_that_team_messages_and_answers_only(message_owner, name):  # noqa: F811
    store, _, _, ctx = message_owner
    owner = store.replacement().connection()
    assert writes.names(store, owner, ("example",)) == {"example": (None, None)}
    assert writes.known(store, name) == ("person" if name == "local-owner" else None)
    writes.allow(store, owner, "example", name)
    assert writes.names(store, owner, ("example",)) == {"example": (name, name)} and writes.known(store, name) == "person"
    status = store.local_action_status()
    for grants in (status.message_grants, status.answer_grants):
        assert [(grant.fleet_uid, grant.actor_alias) for grant in grants] == [(ctx.fleet_uid, f"human:{name}")]
    store.revoke_messages(expected_owner=status.owner, fleet_uid=ctx.fleet_uid)
    writes.allow(store, owner, "example", name, actions=("answer",))
    assert writes.names(store, owner, ("example",)) == {"example": (None, name)}, "a yes to answering gives no writing back"
    assert not (status.nudge_grants or status.feedback_grants or status.permission_grants or status.mission_grants)


def test_a_bot_s_name_is_never_a_person_s(message_owner):  # noqa: F811
    store, _, _, ctx = message_owner
    assert ctx.bots and all(writes.known(store, name) == "other" for name in ctx.bots)
    assert writes.refused("lead") and writes.refused("Sam") and writes.refused("") and not writes.refused("sam")


@pytest.mark.parametrize("meanwhile", ["ended", "another person", "no website account", "another website account"])
@pytest.mark.parametrize("step", ["names", "before the name is recorded", "right before it is stored"])
def test_nothing_is_stored_for_a_connection_that_changed(message_owner, monkeypatch, meanwhile, step):  # noqa: F811
    store = message_owner[0]
    store.revoke_owner(expected_revision=message_owner[2].revision)
    owner = pair(store)
    connect(store, owner)
    asked_for = store.replacement().connection()

    def change():
        if meanwhile in ("ended", "another person"):
            store.revoke_owner(expected_revision=owner.revision)
        else:
            store.workspace().revoke(expected_binding=asked_for.binding, expected_owner=owner)
        if meanwhile == "another person":
            pair(store, NEXT_OWNER)
        elif meanwhile == "another website account":
            connect(store, owner)
    if step == "names":
        change()
        with pytest.raises(AccessDenied, match="connection_changed"):
            writes.names(store, asked_for, ("example",))
    else:
        reads = {"before the name is recorded": 1, "right before it is stored": 2}[step]
        real, seen = writes.stands, []

        def stands(*args):
            seen.append(args)
            if len(seen) == reads:
                change()
            real(*args)
        monkeypatch.setattr(writes, "stands", stands)
        with pytest.raises(AccessDenied, match="connection_changed"):
            writes.allow(store, asked_for, "example", "sam")
        assert (writes.known(store, "sam") is None) == (reads == 1)
    status = store.local_action_status()
    assert status.message_grants == status.answer_grants == ()


@pytest.mark.parametrize("trouble, says", [
    (InstallationError("git took too long"), "This computer's setup can't be read now."),
    (ReleaseMismatch("the release changed", "one", "two"), "This computer was updated meanwhile."),
    (OSError("disk"), "This computer's records can't be read or written now."),
])
def test_what_stops_the_storing_is_said_plainly(message_owner, monkeypatch, trouble, says):  # noqa: F811
    def refuses(*_):
        raise trouble
    monkeypatch.setattr("claudlobby.commands.host_owner._grant_preview", refuses)
    with pytest.raises(AddressRefused) as stopped:
        writes.allow(message_owner[0], message_owner[0].replacement().connection(), "example", "sam")
    assert str(stopped.value) == says


def test_a_name_that_changed_hands_or_a_team_that_is_gone_is_said_in_words(message_owner):  # noqa: F811
    store = message_owner[0]
    owner = store.replacement().connection()
    writes.allow(store, owner, "example", "sam")
    with pytest.raises(AddressRefused, match="^Message grant changed or already belongs to another actor"):
        writes.allow(store, owner, "example", "kim")
    with pytest.raises(AddressRefused):
        writes.names(store, owner, ("kitchen",))
