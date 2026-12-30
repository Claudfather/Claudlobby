"""The computer run (`host owner setup --stdio-computer`) and its admission.

The computer is tests/no_team_start.py's: the updater's own stages run, and only
the native layer, the operator gate and job dispatch are stand-ins. The run's
cards go through the typed guide's consent; the guide's own listener is a
stand-in that hands the pairing and workspace codes a browser would.
"""

from __future__ import annotations

from contextlib import contextmanager
import http.server
import json
import os
from pathlib import Path
import shutil
import socketserver
import sqlite3
import tempfile
import threading
from types import SimpleNamespace

import pytest

from claudlobby import git_update as updater, resources
from claudlobby.command_result import CommandFailure
from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands.owner_setup_consent import FixedOwnerProfile, StdioGuideConsent, admitted_update
from claudlobby.commands.owner_stdio import OwnerStdio, StdioRefused
from claudlobby.git_update import UpdateStore, read_update
from claudlobby.installation import _runtime_lock
from claudlobby.paths import Paths
from claudlobby.plane.owner_access import OwnerAccess
from claudlobby.plane.owner_source import start_state
from tests.connected_session import CHANGES, approve_signin, change_connection, pair
from tests.no_team_start import Case, _commit
from tests.test_plane_owner_start import OWNER, _paired
from tests.test_plane_owner_workspace import ISSUER, ORIGIN, proposed
from tests.test_package_resources import _run
from tests.settle_clock import moving_catalog_gate

HOST = "https://host.example.test"
#: Fork S2-B's cards, in order.
CARDS = ["prepare_directories", "initialize_owner", "pair_owner", "initialize_link_storage",
         "bind_workspace", "start_workspace"]
NEVER = {"install_provider", "provider_signin", "allow_setup", "initialize_workspace", "initialize_connected"}


class Channel:
    """The typed channel's side the guide calls: every card recorded, approved unless declined."""

    def __init__(self, codes, *, decline=(), cancel=False):
        self.codes, self.decline, self.cards, self.states, self.events = codes, set(decline), [], [], []
        self.scopes = []
        self.cancel, self.cancel_checks = cancel, 0

    def approve(self, action, scope, **kwargs):
        self.cards.append(action)
        self.scopes.append(scope)
        self.events.append(("card", action))
        if action in self.decline:
            raise StdioRefused("declined")
        return kwargs.get("original", True)

    def token(self, kind):
        return self.codes[kind]

    def emit(self, kind, **body):
        self.states.append(body.get("state"))

    def check_cancel(self):
        self.cancel_checks += 1
        if self.cancel:
            raise StdioRefused("disconnected")


class Computer:
    """A fresh computer, its typed profile, and the guide's listener as a stand-in."""

    def __init__(self, tmp_path, monkeypatch, *, store=False):
        self.case = case = Case(tmp_path, monkeypatch)
        self.monkeypatch, self.tmp_path = monkeypatch, tmp_path
        if not store:
            for path in case.access.path.parent.glob(case.access.path.name + "*"):
                path.unlink()
        self.access = OwnerAccess(case.root)
        self.revision = case.target
        original = resources.get_resources
        # This computer's own package for the guide's reads; the updater asks for its own.
        monkeypatch.setattr(resources, "get_resources", lambda *args, **kwargs: (
            original(*args, **kwargs) if args or kwargs else case.package(self.revision)))
        monkeypatch.setattr(guide, "_WORKSPACE_ORIGINS", (ISSUER, ORIGIN))
        monkeypatch.setattr(guide, "LINUX_TAILSCALE", case.python)
        home = tmp_path / "home"
        home.mkdir(mode=0o700)
        family = home / ".local/share/claudlobby-browser"
        family.mkdir(parents=True, mode=0o700)
        profile = SimpleNamespace(runtime=None, units=case.directory, _computer=True,
            projects=home / "claudfather-projects", project=home / "claudfather-projects/first-team",
            account=family / "provider-profile", policy=family / "host-policy/system.yaml",
            provider=family / "provider-bin/claude", data=case.root, receipt_revision=case.target,
            origin=lambda: HOST)
        profile.prepare_directories = lambda consent, paths, **kw: FixedOwnerProfile.prepare_directories(
            profile, consent, paths, **kw)
        profile.prepare_provider = lambda *_: pytest.fail("the computer run asked for Claude")
        self.profile = profile
        self.codes, self.listeners = {}, []
        monkeypatch.setattr(guide, "_serving", self._serving)

    @contextmanager
    def _serving(self, command, *_args, **_kwargs):
        self.listeners.append(command)
        owner = self.access.current_grant()
        if owner is None or not owner.active:
            self.codes["pairing"] = self.access.begin_pairing(OWNER).token
        else:
            self.codes["workspace"] = proposed((self.access, self.access.workspace(), owner, None)).nonce
        try:
            yield SimpleNamespace()
        finally:
            self.channel.events.append(("listener drained", len(self.listeners)))

    def paths(self):
        return Paths(self.case.root, package=self.case.package(self.revision))

    def run(self, *, decline=(), update_record=None, consent=None, cancel=False):
        self.channel = Channel(self.codes, decline=decline, cancel=cancel)
        return guide.run_computer(SimpleNamespace(update_record=update_record), self.paths(), self.access,
                                  consent=consent or StdioGuideConsent(self.channel), profile=self.profile)


def _files(root):
    return sorted((path, path.stat().st_mtime_ns) for path in root.rglob("*")
                  if path.is_file() and not path.name.endswith(("-shm", "-wal")))


@contextmanager
def lasting_service(computer):
    """The started computer's lasting service: answers `/owner` on the socket its settings name.

    The settings' socket is moved to a short path, because a Unix socket path
    under pytest's temporary directory can pass the platform's length limit.
    """
    import yaml
    directory = Path(tempfile.mkdtemp(prefix="cl-", dir="/tmp"))
    path = directory / "owner.sock"
    settings = computer.case.settings
    document = yaml.safe_load(settings.read_text())
    document["host"]["jobs"]["plane-owner"]["socket"] = str(path)
    settings.write_text(yaml.safe_dump(document))
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers["Host"]))
            self.send_response(200 if self.path == "/owner" else 404)
            self.end_headers()

        def log_message(self, *_args):
            pass

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

        def get_request(self):
            request, _ = super().get_request()
            return request, ("local", 0)

    server = Server(str(path), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield seen
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(directory, ignore_errors=True)


def test_a_fresh_computer_asks_the_computer_cards_and_returns_at_quiesce_before_the_cutover(tmp_path, monkeypatch):
    """In this process: the run returns at ``quiesce`` with nothing published, the
    guide's listeners close before the start card, and the updater waits on a
    reader lease. The lease here is the test's own; the run's own process and
    its lease are the next test's."""
    computer = Computer(tmp_path, monkeypatch)
    case = computer.case
    lease = _runtime_lock(case.installation)  # A reader lease, as the launcher holds one for the run.
    result = computer.run()
    channel = computer.channel
    assert channel.cards == CARDS and not NEVER & set(channel.cards)
    # The folders card lists the projects folder, and no first-team folder: the team start makes its project.
    home = tmp_path / "home"
    assert channel.scopes[0]["directories"][0] == str(home / "claudfather-projects")
    assert not any("first-team" in path for path in channel.scopes[0]["directories"])
    assert channel.states == ["pairing_ready", "workspace_ready"]
    # Both of the guide's listeners were drained before the start card was asked.
    assert channel.events[-1] == ("card", "start_workspace")
    assert ("listener drained", 2) in channel.events[:-1] and len(computer.listeners) == 2
    record = read_update(case.installation)
    assert result.data == {"state": "computer_starting", "request_id": record["request_id"],
                           "config_fingerprint": record["config_fingerprint"], "target": record["target"]}
    assert case.dispatches == [record["request_id"]] and record["phase"] == "quiesce"
    # The run returned with the start dispatched and nothing cut over: it never waited.
    assert "publish" not in case.trace and not (case.root / "state/config.json").exists()
    seen = []

    def run_exits():
        seen.append((read_update(case.installation)["phase"], "quiesce" in case.trace))
        os.close(lease)
    finished = case.run_job(at={3: run_exits})
    # The updater waited at its drain while a reader lease was held, and cut over
    # only after it was released. Counted in polls, never in seconds.
    assert seen == [("quiesce", False)] and case.polls == 3
    drain, cutover = finished["runtime_waits"]
    assert (drain["gate"], drain["outcome"], cutover["gate"], cutover["outcome"]) == (
        "drain", "taken", "cutover", "taken")
    assert finished["phase"] == "done" and finished["health_errors"] == {}
    assert start_state(case.root, case.installation) == "started"
    # The way back in: no card, no listener of a guide, and the lasting service answers.
    monkeypatch.setattr(guide, "_serving", lambda *_a, **_k: pytest.fail("a guide started a listener"))
    with lasting_service(computer) as requests:
        again = computer.run()
    assert again.data == {"state": "computer_ready", "origin": HOST}
    assert computer.channel.cards == [] and computer.channel.states == []
    assert requests and all(item == ("/owner", "host.example.test") for item in requests)
    assert case.dispatches == [record["request_id"]]


def test_the_typed_channel_carries_the_computer_runs_frames(tmp_path, monkeypatch):
    """The frames a client reads: fork S2-B's proposals, the ready states, then computer_starting."""
    computer = Computer(tmp_path, monkeypatch)
    incoming, client = os.pipe()
    observer, outgoing = os.pipe()
    channel = OwnerStdio(incoming, outgoing)
    frames = []

    def drive():
        seq = 0

        def send(kind, **body):
            nonlocal seq
            seq += 1
            os.write(client, (json.dumps({**body, "version": 1, "type": kind, "seq": seq,
                "session_id": channel.session_id}, sort_keys=True, separators=(",", ":")) + "\n").encode())
        with os.fdopen(observer, "rb", buffering=0) as stream:
            while True:
                line = b""
                while not line.endswith(b"\n"):
                    part = stream.read(1)
                    if not part:
                        return
                    line += part
                frame = json.loads(line)
                frames.append(frame)
                if frame["type"] == "hello":
                    send("start", profile="owner-setup-v1", expected_uid=501, source_revision="a" * 40,
                         binding_sha256="b" * 64, finish_setup=None, update_record=None)
                elif frame["type"] == "proposal":
                    send("decide", proposal_id=frame["proposal_id"], digest=frame["digest"], approve=True)
                elif frame.get("state") == "awaiting_pairing":
                    send("submit_pairing", challenge=computer.codes["pairing"])
                elif frame.get("state") == "awaiting_workspace":
                    send("submit_workspace", nonce=computer.codes["workspace"])
                elif frame["type"] in {"result", "error"}:
                    return
    thread = threading.Thread(target=drive)
    thread.start()
    computer.channel = Channel({})  # receives the listener stand-in's notes only
    try:
        channel.hello()
        assert channel.start(computer=True)["update_record"] is None
        result = guide.run_computer(SimpleNamespace(update_record=None), computer.paths(), computer.access,
                                    consent=StdioGuideConsent(channel), profile=computer.profile)
        channel.emit("result", **result.data)  # As owner_stdio.dispatch sends it.
    finally:
        thread.join(30)
        for fd in (incoming, outgoing, client):
            os.close(fd)
    assert not thread.is_alive()
    seen = [(frame["type"], frame["proposal"]["action"] if frame["type"] == "proposal" else frame.get("state"))
            for frame in frames]
    assert seen == [("hello", None), ("proposal", "prepare_directories"), ("proposal", "initialize_owner"),
                    ("state", "pairing_ready"), ("state", "awaiting_pairing"), ("proposal", "pair_owner"),
                    ("proposal", "initialize_link_storage"), ("state", "workspace_ready"),
                    ("state", "awaiting_workspace"), ("proposal", "bind_workspace"),
                    ("proposal", "start_workspace"), ("result", "computer_starting")]
    storage = next(frame["proposal"]["scope"] for frame in frames
                   if frame["type"] == "proposal" and frame["proposal"]["action"] == "initialize_link_storage")
    assert storage["storages"] == ["workspace", "connected"]
    assert sorted(frames[-1]) == ["config_fingerprint", "request_id", "seq", "session_id", "state", "target",
                                  "type", "version"]
    assert computer.access.connected().preparation_state() == "ready"


def test_a_computer_whose_start_is_under_way_asks_nothing_and_dispatches_nothing(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    first = computer.run()
    computer.case.job_state = "running"
    before = _files(computer.case.root)
    again = computer.run()
    assert again.data == first.data and computer.channel.cards == []
    assert computer.channel.states == [] and len(computer.listeners) == 2
    assert computer.case.dispatches == [first.data["request_id"]] and _files(computer.case.root) == before


def test_a_failed_start_is_reported_with_cores_line_and_continued_only_by_its_request(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    case = computer.case
    first = computer.run()
    case.run_job()
    with UpdateStore(case.installation) as store:
        record = store.load()
        record["health_errors"] = {"claudlobby-plane-daemon.service": "unit failed to start"}
        store.save(record)
    with pytest.raises(StdioRefused) as refused:
        computer.run()
    assert refused.value.code == "start_failed"
    assert refused.value.data["request_id"] == first.data["request_id"]
    line = refused.value.data["line"]
    assert "The recorder (plane-daemon) of this computer was started, but it does not answer" in line
    assert f"claudlobby host update continue --expected-request {first.data['request_id']} " in line
    assert computer.channel.cards == [] and case.dispatches == [first.data["request_id"]]
    # Continued over the account channel by its own request id, never by a guide run.
    updater.apply_or_continue(case.installation, expected_request_id=first.data["request_id"])
    case.run_job()
    assert start_state(case.root, case.installation) == "started"
    with lasting_service(computer):
        assert computer.run().data["state"] == "computer_ready"
    assert computer.channel.cards == []


def test_a_computer_run_after_an_earlier_one_asks_only_what_is_left(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    with pytest.raises(StdioRefused, match="declined"):
        computer.run(decline={"start_workspace"})
    assert computer.channel.cards == CARDS
    assert read_update(computer.case.installation) is None
    assert start_state(computer.case.root, computer.case.installation) == "fresh"
    result = computer.run()
    assert computer.channel.cards == ["start_workspace"] and computer.channel.states == []
    assert result.data["state"] == "computer_starting" and len(computer.listeners) == 2


def test_a_started_computer_whose_service_does_not_answer_has_a_code_of_its_own(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.run()
    computer.case.run_job()
    monkeypatch.setattr(guide, "READY_SECONDS", 0)
    with pytest.raises(StdioRefused) as refused:
        computer.run()
    assert refused.value.code == "service_silent" and not refused.value.data
    # And when the address native Tailscale reads is no longer the one the service serves.
    with lasting_service(computer) as requests:
        computer.profile.origin = lambda: "https://renamed.example.test"
        with pytest.raises(StdioRefused, match="^service_silent$"):
            computer.run()
    assert requests == [] and computer.channel.cards == []


@pytest.mark.parametrize("link", ["ended", "an earlier pairing's", "another website's"])
def test_a_link_that_is_not_this_one_has_a_code_of_its_own_and_stays(tmp_path, monkeypatch, link):
    computer = Computer(tmp_path, monkeypatch)
    with pytest.raises(StdioRefused, match="declined"):
        computer.run(decline={"start_workspace"})
    if link == "another website's":
        monkeypatch.setattr(guide, "_WORKSPACE_ORIGINS", ("https://other.example.test", ORIGIN))
    if link == "an earlier pairing's":
        computer.access.revoke_owner(expected_revision=computer.access.local_status()[0].revision)
        pair(computer.access, OWNER)
    with sqlite3.connect(computer.access.path) as conn:
        if link == "ended":
            conn.execute("UPDATE workspace_bindings SET active=0")
        kept = conn.execute("SELECT * FROM workspace_bindings").fetchall()
    with pytest.raises(StdioRefused) as refused:
        computer.run()
    assert refused.value.code == "workspace_link_differs" and not refused.value.data
    assert computer.channel.cards == [] and read_update(computer.case.installation) is None
    with sqlite3.connect(computer.access.path) as conn:
        assert conn.execute("SELECT * FROM workspace_bindings").fetchall() == kept


@pytest.mark.parametrize("retained", ["allowed", "other"])
def test_a_computer_todays_guide_set_up_is_use_full_guide_with_nothing_written(tmp_path, monkeypatch, retained):
    computer = Computer(tmp_path, monkeypatch, store=True)
    case = computer.case
    if retained == "allowed":
        owner = _paired(case)
        case.access.connected().initialize(expected_owner=owner)
        from claudlobby.plane.owner_setup import OwnerSetup
        setup = OwnerSetup(case.access)
        setup.allow(setup.candidate(owner.principal, template="revenue-web-app", fleet="shop",
                                    repository="example-org/shop", install_directory=str(case.directory)))
    else:
        (case.root / "state/config.json").write_text("{}")
    before = _files(case.root)
    with pytest.raises(StdioRefused, match="use_full_guide"):
        computer.run()
    assert computer.channel.cards == [] and _files(case.root) == before
    assert read_update(case.installation) is None


def _moved(computer):
    """Start the computer at its receipt's revision, then update it to a later one."""
    case = computer.case
    computer.run()
    case.run_job()
    later = case.add_target()
    updated = case.update(later)
    assert updated["phase"] == "done" and updated["health_errors"] == {}
    computer.revision = later
    return updated["request_id"], later


def test_a_computer_moved_by_a_finished_update_is_admitted_only_when_the_run_names_it(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    request_id, later = _moved(computer)
    assert computer.profile.receipt_revision == computer.case.target != later
    for named in (None, ["00000000-0000-4000-8000-0000000000ff", later], [request_id, computer.case.target]):
        with pytest.raises(StdioRefused, match="installation_changed"):
            computer.run(update_record=named)
    with lasting_service(computer):
        assert computer.run(update_record=[request_id, later]).data == {"state": "computer_ready", "origin": HOST}
    assert computer.channel.cards == []


def test_admission_at_a_later_revision_checks_the_record_on_disk(tmp_path, monkeypatch):
    """The record and ancestry checks themselves, against the updater's own records."""
    computer = Computer(tmp_path, monkeypatch)
    case = computer.case
    request_id, later = _moved(computer)
    receipt = case.target
    named = [request_id, later]
    assert admitted_update(case.installation, receipt, later, named)["request_id"] == request_id
    refusals = {
        "nothing named": (receipt, later, None),
        "another id": (receipt, later, ["00000000-0000-4000-8000-0000000000ff", later]),
        "another target": (receipt, later, [request_id, receipt]),
        "not the installed revision": (receipt, receipt, named),
        "a receipt that is not an ancestor": ("f" * 40, later, named),
    }
    for reason, (revision, installed, value) in refusals.items():
        with pytest.raises(StdioRefused, match="installation_changed"):
            admitted_update(case.installation, revision, installed, value)
    with UpdateStore(case.installation) as store:
        record = store.load()
        record["health_errors"] = {"claudlobby-plane-daemon.service": "unit failed to start"}
        store.save(record)
    with pytest.raises(StdioRefused, match="installation_changed"):
        admitted_update(case.installation, receipt, later, named)


def test_a_checkout_moved_by_hand_is_not_admitted(tmp_path, monkeypatch):
    case = Case(tmp_path, monkeypatch)
    _run(["git", "-C", case.installation.source, "checkout", "--quiet", case.target], case.root)
    assert read_update(case.installation) is None
    with pytest.raises(StdioRefused, match="installation_changed"):
        admitted_update(case.installation, case.before, case.target,
                        ["00000000-0000-4000-8000-000000000001", case.target])


def test_the_runs_own_process_exits_and_frees_its_lease_before_the_updater_runs(tmp_path, monkeypatch):
    """A separate process holds the reader lease as the launcher holds it (released
    only by the kernel when the process ends), runs the computer run, and exits.
    The updater then finds the lease free and never waits. The launcher itself is
    not run here: its lease is the same ``_runtime_lock``."""
    import traceback
    computer = Computer(tmp_path, monkeypatch)
    case = computer.case
    reader, writer = os.pipe()
    pid = os.fork()
    if pid == 0:  # The run's own process.
        code = 1
        try:
            os.close(reader)
            _runtime_lock(case.installation)  # Never released by hand.
            os.write(writer, json.dumps(computer.run().data).encode())
            code = 0
        except BaseException:
            os.write(writer, traceback.format_exc().encode())
        finally:
            os._exit(code)
    os.close(writer)
    with os.fdopen(reader, "rb") as stream:
        said = stream.read().decode()
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, said
    record = read_update(case.installation)
    assert json.loads(said) == {"state": "computer_starting", "request_id": record["request_id"],
                                "config_fingerprint": record["config_fingerprint"], "target": record["target"]}
    assert record["phase"] == "quiesce" and "publish" not in case.trace
    # The process is gone, and so is its lease: the cutover's exclusive lock is free now.
    os.close(_runtime_lock(case.installation, exclusive=True))
    finished = case.run_job()
    assert case.polls == 0 and finished["phase"] == "done" and finished["health_errors"] == {}


class _Once:
    """`start_state` says ``value`` the first time, then what core reads."""

    def __init__(self, monkeypatch, value):
        from claudlobby.plane import owner_source
        self.real, self.value, self.calls = owner_source.start_state, value, 0
        monkeypatch.setattr(owner_source, "start_state", self)

    def __call__(self, *args):
        self.calls += 1
        return self.value if self.calls == 1 else self.real(*args)


def test_a_start_whose_record_is_gone_when_read_asks_nothing_and_dispatches_nothing(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    with pytest.raises(StdioRefused, match="declined"):
        computer.run(decline={"start_workspace"})  # Paired and linked; nothing started.
    before = _files(computer.case.root)
    once = _Once(monkeypatch, "starting")
    with pytest.raises(StdioRefused) as refused:
        computer.run()
    assert refused.value.code == "unavailable" and once.calls == 2
    assert computer.channel.cards == [] and computer.channel.states == []
    assert computer.case.dispatches == [] and read_update(computer.case.installation) is None
    # Core's reader takes the update lock to read; its lock file is all that is new.
    assert [item for item in _files(computer.case.root) if item[0].name != "update.lock"] == before


def test_a_start_read_as_under_way_that_has_finished_is_computer_ready(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    first = computer.run()
    computer.case.run_job()
    _Once(monkeypatch, "starting")
    with lasting_service(computer):
        assert computer.run().data == {"state": "computer_ready", "origin": HOST}
    assert computer.channel.cards == [] and computer.case.dispatches == [first.data["request_id"]]


@pytest.mark.parametrize("where", ["local/web-app", "local/system/web-app", "."])
def test_a_team_file_no_start_has_taken_in_is_named_before_any_card(tmp_path, monkeypatch, where):
    computer = Computer(tmp_path, monkeypatch)
    waiting = computer.case.root / where / "fleet.yaml"
    waiting.parent.mkdir(parents=True, exist_ok=True)
    waiting.write_text("# somebody's own team\n")
    with pytest.raises(StdioRefused) as refused:
        computer.run()
    assert refused.value.code == "start_failed" and refused.value.data["request_id"] is None
    assert str(waiting) in refused.value.data["line"]
    assert computer.channel.cards == [] and computer.channel.states == [] and not computer.listeners
    assert not os.path.lexists(computer.access.path) and read_update(computer.case.installation) is None
    waiting.rename(tmp_path / "kept.yaml")
    assert computer.run().data["state"] == "computer_starting" and computer.channel.cards == CARDS


def test_a_fresh_run_whose_computer_was_started_meanwhile_is_unavailable(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    first = computer.run()
    computer.case.run_job()
    _Once(monkeypatch, "fresh")
    with pytest.raises(StdioRefused) as refused:
        computer.run()
    assert refused.value.code == "unavailable"
    assert "start_workspace" not in computer.channel.cards
    assert computer.case.dispatches == [first.data["request_id"]]


def test_a_start_that_fails_after_approval_is_asked_again_with_a_new_settings_plan(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    original = updater._prepare_update_locked
    failures = []

    def prepare(*args, **kwargs):
        if not failures:
            failures.append(True)
            raise RuntimeError("stopped after the settings were saved")
        return original(*args, **kwargs)
    monkeypatch.setattr(updater, "_prepare_update_locked", prepare)
    with pytest.raises(CommandFailure, match="settings were saved and nothing was started"):
        computer.run()
    assert computer.channel.cards == CARDS and read_update(computer.case.installation) is None
    result = computer.run()  # Its settings plan is built again from the saved file.
    assert computer.channel.cards == ["start_workspace"] and computer.channel.states == []
    record = read_update(computer.case.installation)
    assert result.data["state"] == "computer_starting" and result.data["request_id"] == record["request_id"]
    assert computer.case.dispatches == [record["request_id"]]


@pytest.mark.parametrize("declined", CARDS[:-1])
def test_a_declined_card_is_asked_again_with_exactly_the_rest(tmp_path, monkeypatch, declined):
    computer = Computer(tmp_path, monkeypatch)
    with pytest.raises(StdioRefused, match="declined"):
        computer.run(decline={declined})
    rest = CARDS[CARDS.index(declined):]
    assert computer.channel.cards == CARDS[:CARDS.index(declined) + 1]
    result = computer.run()
    assert computer.channel.cards == rest and result.data["state"] == "computer_starting"


def test_a_retained_launch_whose_approval_is_withdrawn_is_use_full_guide(tmp_path, monkeypatch):
    import sqlite3
    computer = Computer(tmp_path, monkeypatch, store=True)
    case = computer.case
    owner = _paired(case)
    case.access.connected().initialize(expected_owner=owner)
    from claudlobby.plane.owner_setup import OwnerSetup
    setup = OwnerSetup(case.access)
    setup.allow(setup.candidate(owner.principal, template="revenue-web-app", fleet="shop",
                                repository="example-org/shop", install_directory=str(case.directory)))
    with sqlite3.connect(case.access.path) as db:
        db.execute("UPDATE setup_grant SET active=0, launch_id=?, launch_plan=? WHERE singleton=1",
                   ("00000000-0000-4000-8000-0000000000aa", "d" * 64))
    retained = setup.retained_state()
    assert retained.state == "revoked" and retained.launch_id is not None
    before = _files(case.root)
    with pytest.raises(StdioRefused, match="use_full_guide"):
        computer.run()
    assert computer.channel.cards == [] and _files(case.root) == before


def test_waiting_for_the_started_service_stops_when_the_client_leaves(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.run()
    computer.case.run_job()
    with pytest.raises(StdioRefused) as refused:
        computer.run(cancel=True)  # Nothing answers; the full wait would end in service_silent.
    assert refused.value.code == "disconnected" and computer.channel.cancel_checks == 1


def test_admission_refuses_a_receipt_on_a_sibling_branch(tmp_path, monkeypatch):
    import subprocess
    computer = Computer(tmp_path, monkeypatch)
    case = computer.case
    request_id, later = _moved(computer)
    source = str(case.installation.source)
    tree = subprocess.run(["git", "-C", source, "rev-parse", f"{case.before}^{{tree}}"],
                          capture_output=True, text=True, check=True).stdout.strip()
    sibling = subprocess.run(["git", "-C", source, "commit-tree", tree, "-p", case.before, "-m", "Sibling"],
                             capture_output=True, text=True, check=True,
                             env={**os.environ, "GIT_AUTHOR_NAME": "Example", "GIT_AUTHOR_EMAIL": "example@example.test",
                                  "GIT_COMMITTER_NAME": "Example", "GIT_COMMITTER_EMAIL": "example@example.test"}
                             ).stdout.strip()
    # A real commit that git knows, and not an ancestor: git answers 1, not 128.
    assert subprocess.run(["git", "-C", source, "merge-base", "--is-ancestor", sibling, later]).returncode == 1
    with pytest.raises(StdioRefused, match="installation_changed"):
        admitted_update(case.installation, sibling, later, [request_id, later])


@pytest.mark.parametrize("named", ["x", 7, [], {}, [None, None], [1, 2]])
def test_admission_refuses_a_malformed_update_record(tmp_path, monkeypatch, named):
    computer = Computer(tmp_path, monkeypatch)
    _request_id, later = _moved(computer)
    with pytest.raises(StdioRefused, match="installation_changed"):
        admitted_update(computer.case.installation, computer.case.target, later, named)


@pytest.mark.parametrize("damage", ["symlink", "unreadable", "malformed", "not an object"])
def test_admission_refuses_a_record_it_cannot_read(tmp_path, monkeypatch, damage):
    computer = Computer(tmp_path, monkeypatch)
    request_id, later = _moved(computer)
    path = computer.case.root / "state/update.json"
    if damage == "symlink":
        elsewhere = tmp_path / "update.json"
        path.rename(elsewhere)
        path.symlink_to(elsewhere)
    elif damage == "unreadable":
        path.chmod(0)
    elif damage == "malformed":
        path.write_text("{")
    else:
        path.write_text("[]")
    try:
        with pytest.raises(StdioRefused, match="installation_changed"):
            admitted_update(computer.case.installation, computer.case.target, later, [request_id, later])
    finally:
        if path.exists() and not path.is_symlink():
            path.chmod(0o600)


@pytest.mark.parametrize("field, value", [
    ("health_errors", None), ("health_errors", []), ("maintenance", True), ("maintenance", None),
    ("config_committed", False), ("config_committed", None), ("stage_error", "render failed"),
])
def test_admission_reads_a_finished_record_as_strictly_as_todays_finish(tmp_path, monkeypatch, field, value):
    computer = Computer(tmp_path, monkeypatch)
    request_id, later = _moved(computer)
    record = read_update(computer.case.installation)
    # A real finished start and a real finished update both meet every condition.
    assert (record["maintenance"], record["config_committed"], record.get("stage_error"), record["health_errors"]) == (
        False, True, None, {})
    path = computer.case.root / "state/update.json"
    document = json.loads(path.read_text())
    document[field] = value
    path.write_text(json.dumps(document))
    if field == "maintenance":  # Core's own read already refuses a done record in maintenance.
        with pytest.raises(updater.UpdateError):
            read_update(computer.case.installation)
    else:  # Core reads it; the admission's own condition is what refuses.
        assert read_update(computer.case.installation)[field] == value
    with pytest.raises(StdioRefused, match="installation_changed"):
        admitted_update(computer.case.installation, computer.case.target, later, [request_id, later])


def test_computer_run_after_link_still_ready(tmp_path, monkeypatch):
    """A link approval is its own record (setup_link), never a team approval: the computer run
    still reads a started computer with no team setup, asks nothing and answers computer_ready."""
    import hashlib
    from claudlobby.plane import provider_signin
    from claudlobby.plane.owner_setup import OwnerSetup
    computer = Computer(tmp_path, monkeypatch)
    computer.run()
    computer.case.run_job()
    assert start_state(computer.case.root, computer.case.installation) == "started"
    digest = hashlib.sha256(b"a synthetic provider").hexdigest()
    monkeypatch.setattr(provider_signin, "SUPPORTED", {digest: "2.1.325"})
    scope = {"binary": str(tmp_path / "provider/claude"), "sha256": digest, "version": "2.1.325",
             "home": str(tmp_path / "home"), "account_directory": str(tmp_path / "home/.claude"),
             "environment": str(computer.case.root / ".env")}
    approval = approve_signin(provider_signin.LinkStore(computer.access), scope)
    with computer.access._connection() as conn:
        assert provider_signin.LinkStore._read(conn) == approval
    assert OwnerSetup(computer.access).retained_state().state == "absent"
    monkeypatch.setattr(guide, "_serving", lambda *_a, **_k: pytest.fail("a guide started a listener"))
    with lasting_service(computer):
        again = computer.run()
    assert again.data == {"state": "computer_ready", "origin": HOST}
    assert computer.channel.cards == [] and computer.channel.states == []


# The computer run with the link intent (C2). A synthetic provider stands in for
# Claude: its bytes are the only supported digest, and nothing runs it here.
LINK_PROVIDER = b"#!/bin/sh\n# a synthetic provider; the link run never executes it\nexit 3\n"
LINK_CARDS = {"install_provider", "link_provider"}


class _Clock:
    """provider_signin's ``time`` with a hook on ``sleep``: the lease's re-probe sleeps between probes."""

    def __init__(self, hook):
        import time
        self.hook, self.time, self.sleeps = hook, time, 0

    def __getattr__(self, name):
        return getattr(self.time, name)

    def sleep(self, seconds):
        self.sleeps += 1
        self.hook(self.sleeps)
        self.time.sleep(seconds)


@contextmanager
def _lease_elsewhere(root):
    """The sign-in lease, held by another process, as a worker in the lasting service holds it.

    Yields a function that makes that process close it (as its worker does after its last row)."""
    import subprocess
    import sys
    from claudlobby.plane.provider_signin import _lease_path
    holder = subprocess.Popen([sys.executable, "-c", "import fcntl,os,sys\n"
        "fd=os.open(sys.argv[1],os.O_RDWR|os.O_CREAT,0o600);fcntl.flock(fd,fcntl.LOCK_EX)\n"
        "print('held',flush=True);sys.stdin.readline()", str(_lease_path(root))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def release():
        if holder.poll() is None:
            holder.stdin.write("go\n")
            holder.stdin.flush()
            holder.wait(timeout=30)
    try:
        assert holder.stdout.readline().strip() == "held"
        yield release
    finally:
        release()
        holder.stdin.close()
        holder.stdout.close()


def _attempt_row(access, state, reason=None):
    """One current sign-in attempt of an earlier approval."""
    from uuid import uuid4
    from claudlobby.plane.provider_signin import ProviderSignin
    with access._connection(write=True) as conn:
        ProviderSignin.initialize(conn)
        conn.execute("INSERT INTO setup_provider VALUES(?,?,?,?,0,0,NULL)", (str(uuid4()), str(uuid4()), state, reason))


def _link_rows(access):
    if not os.path.lexists(access.path):  # a fresh computer has no authority database yet
        return []
    with access._connection() as conn:
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        return [row[0] for row in conn.execute("SELECT snapshot FROM setup_link")] if "setup_link" in names else []


class LinkComputer:
    """A started computer (no team) whose run carries the link intent; Claude installed or missing."""

    def __init__(self, tmp_path, monkeypatch, *, installed=True, started=True):
        import hashlib
        from claudlobby.commands import operator_context
        from claudlobby.plane import owner_setup, provider_signin
        self.computer = computer = Computer(tmp_path, monkeypatch)
        if started:
            computer.run()
            computer.case.run_job()
            assert start_state(computer.case.root, computer.case.installation) == "started"
        computer.case.root.chmod(0o700)
        monkeypatch.setattr(owner_setup, "_linux", lambda: True)  # the link is Linux's for now
        monkeypatch.setattr(provider_signin, "SUPPORTED", {hashlib.sha256(LINK_PROVIDER).hexdigest(): "2.1.325"})
        self.gates, self.writes = [], []
        monkeypatch.setattr(operator_context, "require_operator_context", lambda root=None: self.gates.append(root))
        write = provider_signin.LinkStore.write

        def recorded(store, scope, **kwargs):
            self.writes.append([event for event in computer.channel.events])
            return write(store, scope, **kwargs)
        monkeypatch.setattr(provider_signin.LinkStore, "write", recorded)
        profile = computer.profile
        if installed and started:
            self._install()
        profile.prepare_provider = self._prepare_provider

    def _install(self):
        provider = self.computer.profile.provider
        provider.write_bytes(LINK_PROVIDER)
        provider.chmod(0o700)

    def _prepare_provider(self, consent, paths):
        """FixedOwnerProfile.prepare_provider's shape: the install card only when Claude is missing."""
        if self.computer.profile.provider.exists():
            return
        consent.approve("install_provider", {"version": "2.1.325", "platform": "linux-x64"})
        consent.state("provider_installing", provider_version="2.1.325", platform="linux-x64")
        self.computer.profile._provider_attempted = True
        self._install()

    def run(self, *, decline=(), update_record=None, expire=(), link_claude=True):
        computer = self.computer
        computer.channel = channel = Channel(computer.codes, decline=decline)
        approve = channel.approve

        def answered(action, scope, **kwargs):
            if action in expire:
                channel.cards.append(action)
                raise StdioRefused("expired")
            return approve(action, scope, **kwargs)
        channel.approve = answered
        return guide.run_computer(SimpleNamespace(update_record=update_record, link_claude=link_claude),
                                  computer.paths(), computer.access, consent=StdioGuideConsent(channel),
                                  profile=computer.profile)


def test_computer_run_without_link_unchanged(tmp_path, monkeypatch):
    """Without the intent (absent, false, or anything but True) the run is today's, to the byte."""
    from claudlobby.stdio_json import wire
    computer = Computer(tmp_path, monkeypatch)
    first = computer.run()
    assert computer.channel.cards == CARDS and first.data["state"] == "computer_starting"
    computer.case.run_job()
    for args in ({}, {"link_claude": False}, {"link_claude": "true"}, {"link_claude": 1}):
        computer.channel = Channel(computer.codes)
        with lasting_service(computer):
            result = guide.run_computer(SimpleNamespace(update_record=None, **args), computer.paths(), computer.access,
                                        consent=StdioGuideConsent(computer.channel), profile=computer.profile)
        assert wire(result.data) == b'{"origin":"https://host.example.test","state":"computer_ready"}\n'
        assert computer.channel.cards == [] and computer.channel.states == []
    assert _link_rows(computer.access) == []


@pytest.mark.parametrize("refusal", ["use_full_guide", "not_here", "not_started", "already_linked", "signin_live",
                                     "signin_unconfirmed", "busy", "credential_present", "environment_format",
                                     "environment_unreadable"])
def test_link_refusals_before_any_card(tmp_path, monkeypatch, refusal):
    """Each refusal is decided before any card and writes nothing; none answers a computer result."""
    from claudlobby import installation
    from claudlobby.plane import owner_setup
    link = LinkComputer(tmp_path, monkeypatch, installed=False, started=refusal not in ("not_started", "use_full_guide"))
    computer = link.computer
    root = computer.case.root
    env = root / ".env"
    expected = {"environment_unreadable": "environment_format"}.get(refusal, refusal)
    holding = None
    if refusal == "use_full_guide":  # a computer today's guide has state on
        (root / "state/config.json").write_text("{}")
    elif refusal == "not_here":
        monkeypatch.setattr(owner_setup, "_linux", lambda: False)
    elif refusal == "already_linked":
        env.write_text("CLAUDE_CODE_OAUTH_TOKEN=synthetic\n")
    elif refusal in ("signin_live", "signin_unconfirmed"):
        if refusal == "signin_unconfirmed":
            _attempt_row(computer.access, "unknown", "child_quiet_unproven")
        holding = _lease_elsewhere(root)
        holding.__enter__()
    elif refusal == "busy":
        def maintenance(*_args, **_kwargs):
            raise installation.InstallationError("maintenance is active")
        monkeypatch.setattr(installation, "_check_maintenance", maintenance)
    elif refusal == "credential_present":
        env.write_text("CLAUDE_CODE_OAUTH_TOKEN=\n")
    elif refusal == "environment_format":
        env.write_text("not a settings line\n")
    elif refusal == "environment_unreadable":
        env.chmod(0o644)
    before = _files(root)
    try:
        with pytest.raises(StdioRefused) as refused:
            link.run()
    finally:
        if holding is not None:
            holding.__exit__(None, None, None)
    assert refused.value.code == expected and refused.value.data == {}
    assert computer.channel.cards == [] and computer.channel.states == []
    assert link.gates == [] and link.writes == [] and _link_rows(computer.access) == []
    assert _files(root) == before
    assert not computer.profile.provider.exists()


def test_link_install_then_link_two_cards(tmp_path, monkeypatch):
    from claudlobby.plane.provider_signin import LinkStore
    link = LinkComputer(tmp_path, monkeypatch, installed=False)
    computer = link.computer
    result = link.run()
    assert computer.channel.cards == ["install_provider", "link_provider"]
    assert computer.channel.states == ["provider_installing"]
    with computer.access._connection() as conn:
        approval = LinkStore._read(conn)
    assert result.data == {"state": "link_ready", "generation": approval.generation}
    assert link.gates == [computer.case.root], "the started computer's own gate, before the first card"


def test_link_reads_its_gate_again_while_the_unit_catalog_still_moves(tmp_path, monkeypatch):
    """Link Claude just after a services restart: the started computer's gate reads again until the unit
    catalog holds still, then the card is asked as before."""
    link = LinkComputer(tmp_path, monkeypatch)
    computer = link.computer
    reads, waits = moving_catalog_gate(monkeypatch)
    result = link.run()
    assert result.data["state"] == "link_ready" and computer.channel.cards == ["link_provider"]
    assert reads == [computer.case.root] * 2 and waits == [1.0]


def test_link_one_card_when_installed(tmp_path, monkeypatch):
    from claudlobby.plane.provider_signin import LinkStore
    link = LinkComputer(tmp_path, monkeypatch)
    computer = link.computer
    proposals = []
    approve = Channel.approve
    monkeypatch.setattr(Channel, "approve", lambda self, action, scope, **kw: (proposals.append(scope),
                                                                                approve(self, action, scope, **kw))[1])
    result = link.run()
    assert computer.channel.cards == ["link_provider"] and computer.channel.states == []
    with computer.access._connection() as conn:
        approval = LinkStore._read(conn)
    assert result.data == {"state": "link_ready", "generation": approval.generation}
    # The card carries details only: the sign-in scope the approval holds, the active revision and its times.
    assert proposals == [{"provider_signin": approval.provider_signin, "source_revision": approval.source_revision,
                          "unused_seconds": 900, "seconds": 1500}]
    assert approval.provider_signin["binary"] == str(computer.profile.provider)


@pytest.mark.parametrize("card, answer", [("install_provider", "declined"), ("install_provider", "expired"),
                                          ("link_provider", "declined"), ("link_provider", "expired")])
def test_link_decline_writes_nothing(tmp_path, monkeypatch, card, answer):
    """A no or no answer on the first card writes nothing: today's words, ``declined`` and ``expired``."""
    link = LinkComputer(tmp_path, monkeypatch, installed=card == "link_provider")
    computer = link.computer
    with pytest.raises(StdioRefused) as refused:
        link.run(**({"decline": {card}} if answer == "declined" else {"expire": {card}}))
    assert refused.value.code == answer and computer.channel.cards == [card]
    assert link.writes == [] and _link_rows(computer.access) == []
    # Claude is there only when it was there before.
    assert computer.profile.provider.exists() is (card == "link_provider")


@pytest.mark.parametrize("answer", ["declined", "expired"])
def test_link_install_yes_then_decline_keeps_install_only(tmp_path, monkeypatch, answer):
    """After Claude was installed by this run, a no or no answer is told apart from "nothing was changed"."""
    link = LinkComputer(tmp_path, monkeypatch, installed=False)
    computer = link.computer
    with pytest.raises(StdioRefused) as refused:
        link.run(**({"decline": {"link_provider"}} if answer == "declined" else {"expire": {"link_provider"}}))
    assert refused.value.code == "installed_" + answer and refused.value.data == {}
    assert computer.channel.cards == ["install_provider", "link_provider"]
    assert computer.channel.states == ["provider_installing"]
    assert computer.profile.provider.read_bytes() == LINK_PROVIDER
    assert link.writes == [] and _link_rows(computer.access) == []


def test_link_cards_only_with_intent(tmp_path, monkeypatch):
    """Without the key no Claude card can be asked, on a fresh computer or a started one."""
    link = LinkComputer(tmp_path, monkeypatch, installed=False, started=False)
    computer = link.computer

    def plain(**args):
        computer.channel = Channel(computer.codes)
        return guide.run_computer(SimpleNamespace(update_record=None, **args), computer.paths(), computer.access,
                                  consent=StdioGuideConsent(computer.channel), profile=computer.profile)
    assert plain(link_claude=False).data["state"] == "computer_starting"
    assert computer.channel.cards == CARDS
    computer.case.run_job()
    for args in ({}, {"link_claude": False}, {"link_claude": "true"}):
        with lasting_service(computer):
            assert plain(**args).data["state"] == "computer_ready"
        assert computer.channel.cards == [] and computer.channel.states == []
    assert not computer.profile.provider.exists() and _link_rows(computer.access) == []


def test_link_approval_written_only_after_yes(tmp_path, monkeypatch):
    link = LinkComputer(tmp_path, monkeypatch)
    computer = link.computer
    seen = []
    approve = Channel.approve

    def card(self, action, scope, **kwargs):
        seen.append((action, _link_rows(computer.access)))
        return approve(self, action, scope, **kwargs)
    monkeypatch.setattr(Channel, "approve", card)
    result = link.run()
    assert seen == [("link_provider", [])], "nothing was written while the card was open"
    assert link.writes == [[("card", "link_provider")]], "written once, after the yes"
    assert len(_link_rows(computer.access)) == 1 and result.data["state"] == "link_ready"


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("card", ["install_provider", "link_provider"])
def test_a_connection_that_changes_while_a_signin_card_is_open_stores_no_approval(tmp_path, monkeypatch, card, change):
    link = LinkComputer(tmp_path, monkeypatch, installed=card == "link_provider")
    computer = link.computer
    approve = Channel.approve

    def shown(self, action, scope, **kwargs):
        if action == card:
            change_connection(computer.access, change)
        return approve(self, action, scope, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Channel, "approve", shown)
        with pytest.raises(StdioRefused, match="^setup_denied$" if card == "link_provider" else "^installed_setup_denied$"):
            link.run()
    assert computer.channel.cards == ["install_provider", "link_provider"][card == "link_provider":]
    assert _link_rows(computer.access) == []


def test_a_computer_whose_connection_ended_shows_no_signin_card(tmp_path, monkeypatch):
    link = LinkComputer(tmp_path, monkeypatch, installed=False)
    change_connection(link.computer.access, "ended")
    with pytest.raises(StdioRefused, match="^setup_denied$"):
        link.run()
    assert link.computer.channel.cards == [] and link.writes == [] and _link_rows(link.computer.access) == []


def test_link_admitted_after_update(tmp_path, monkeypatch):
    """Receipt at the first revision, active source at a later one: the run names its finished update and
    gets the card; the approval holds the active revision, and nothing reads the receipt's for the link."""
    from claudlobby.plane.provider_signin import LinkStore
    link = LinkComputer(tmp_path, monkeypatch, started=False)
    computer = link.computer
    request_id, later = _moved(computer)
    link._install()
    assert computer.profile.receipt_revision == computer.case.target != later
    with pytest.raises(StdioRefused, match="installation_changed"):
        link.run(update_record=None)
    assert computer.channel.cards == []
    result = link.run(update_record=[request_id, later])
    assert computer.channel.cards == ["link_provider"]
    with computer.access._connection() as conn:
        approval = LinkStore._read(conn)
    assert result.data == {"state": "link_ready", "generation": approval.generation}
    assert approval.source_revision == later


def test_link_signin_live_from_guide_process(tmp_path, monkeypatch):
    """Another process holds a live attempt's lease: this run, in its own process, refuses before any card."""
    link = LinkComputer(tmp_path, monkeypatch)
    computer = link.computer
    _attempt_row(computer.access, "waiting")
    with _lease_elsewhere(computer.case.root):
        before = _files(computer.case.root)
        with pytest.raises(StdioRefused, match="^signin_live$"):
            link.run()
    assert computer.channel.cards == [] and _link_rows(computer.access) == [] and _files(computer.case.root) == before


@pytest.mark.parametrize("released", [True, False])
def test_link_lease_released_after_its_last_row_reads_ended(tmp_path, monkeypatch, released):
    """A worker elsewhere between its last row and closing its lease: probed again before concluding."""
    from claudlobby.plane import provider_signin
    link = LinkComputer(tmp_path, monkeypatch)
    computer = link.computer
    _attempt_row(computer.access, "needs_attention", "provider_failed")
    with _lease_elsewhere(computer.case.root) as release:
        clock = _Clock(lambda count: release() if released and count == 3 else None)
        monkeypatch.setattr(provider_signin, "time", clock)
        if released:
            assert link.run().data["state"] == "link_ready"
            assert computer.channel.cards == ["link_provider"] and clock.sleeps == 3
        else:
            with pytest.raises(StdioRefused, match="^signin_unconfirmed$"):
                link.run()
            assert computer.channel.cards == [] and clock.sleeps == 50


def test_the_typed_channel_carries_the_link_runs_frames(tmp_path, monkeypatch):
    """The frames the website's client admits in a link run, with exactly their keys: the hello, the two
    cards, ``provider_installing`` and ``link_ready``; never a pairing, workspace or computer frame."""
    import re
    link = LinkComputer(tmp_path, monkeypatch, installed=False)
    computer = link.computer
    incoming, client = os.pipe()
    observer, outgoing = os.pipe()
    channel = OwnerStdio(incoming, outgoing)
    frames = []

    def drive():
        seq = 0

        def send(kind, **body):
            nonlocal seq
            seq += 1
            os.write(client, (json.dumps({**body, "version": 1, "type": kind, "seq": seq,
                "session_id": channel.session_id}, sort_keys=True, separators=(",", ":")) + "\n").encode())
        with os.fdopen(observer, "rb", buffering=0) as stream:
            while True:
                line = b""
                while not line.endswith(b"\n"):
                    part = stream.read(1)
                    if not part:
                        return
                    line += part
                frame = json.loads(line)
                frames.append(frame)
                if frame["type"] == "hello":
                    send("start", profile="owner-setup-v1", expected_uid=501, source_revision="a" * 40,
                         binding_sha256="b" * 64, finish_setup=None, update_record=None, link_claude=True)
                elif frame["type"] == "proposal":
                    send("decide", proposal_id=frame["proposal_id"], digest=frame["digest"], approve=True)
                elif frame["type"] in {"result", "error"}:
                    return
    thread = threading.Thread(target=drive)
    thread.start()
    computer.channel = Channel({})
    try:
        channel.hello()
        request = channel.start(computer=True)
        assert request["link_claude"] is True
        result = guide.run_computer(SimpleNamespace(update_record=None, link_claude=request["link_claude"] is True),
                                    computer.paths(), computer.access, consent=StdioGuideConsent(channel),
                                    profile=computer.profile)
        channel.emit("result", **result.data)  # As owner_stdio.dispatch sends it.
    finally:
        thread.join(30)
        for fd in (incoming, outgoing, client):
            os.close(fd)
    assert not thread.is_alive()
    base = ["seq", "session_id", "type", "version"]
    assert [sorted(frame) for frame in frames] == [
        sorted(base + ["profile"]), sorted(base + ["proposal_id", "digest", "proposal"]),
        sorted(base + ["state", "platform", "provider_version"]), sorted(base + ["proposal_id", "digest", "proposal"]),
        sorted(base + ["state", "generation"])]
    assert [frame["proposal"]["action"] for frame in frames if frame["type"] == "proposal"] == [
        "install_provider", "link_provider"]
    assert frames[2]["state"] == "provider_installing" and frames[-1]["state"] == "link_ready"
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", frames[-1]["generation"])


def _hold(link, monkeypatch, condition, stack):
    """Make one pre-card refusal hold on a LinkComputer (as test_link_refusals_before_any_card does)."""
    from claudlobby import installation
    from claudlobby.plane import owner_setup
    computer = link.computer
    root = computer.case.root
    if condition == "not_here":
        monkeypatch.setattr(owner_setup, "_linux", lambda: False)
    elif condition == "already_linked":
        (root / ".env").write_text("CLAUDE_CODE_OAUTH_TOKEN=synthetic\n")
    elif condition == "signin_live":
        _attempt_row(computer.access, "waiting")
        stack.enter_context(_lease_elsewhere(root))
    elif condition == "busy":
        def maintenance(*_args, **_kwargs):
            raise installation.InstallationError("maintenance is active")
        monkeypatch.setattr(installation, "_check_maintenance", maintenance)
    elif condition == "credential_present":
        (root / ".env").write_text("CLAUDE_CODE_OAUTH_TOKEN=\n")
    elif condition != "not_started":
        raise AssertionError(condition)


@pytest.mark.parametrize("first, second", [("not_here", "not_started"), ("not_started", "busy"),
                                           ("already_linked", "signin_live"), ("signin_live", "busy"),
                                           ("busy", "credential_present")])
def test_link_refusal_order_when_two_hold(tmp_path, monkeypatch, first, second):
    """Two refusals at once: the earlier in the documented order is the answer, before any card."""
    from contextlib import ExitStack
    link = LinkComputer(tmp_path, monkeypatch, installed=False, started="not_started" not in (first, second))
    computer = link.computer
    with ExitStack() as stack:
        _hold(link, monkeypatch, first, stack)
        _hold(link, monkeypatch, second, stack)
        with pytest.raises(StdioRefused) as refused:
            link.run()
    assert refused.value.code == first and refused.value.data == {}
    assert computer.channel.cards == [] and link.gates == [] and _link_rows(computer.access) == []
    assert not computer.profile.provider.exists()


def test_link_not_here_over_ssh_and_admitted_on_linux(tmp_path, monkeypatch):
    """Over SSH the link run is not here yet (Linux's website path first); the same computer without SSH links."""
    link = LinkComputer(tmp_path, monkeypatch)
    computer = link.computer
    computer.profile.runtime = SimpleNamespace()  # an SSH-controlled run's managed profile, so admission passes
    computer.channel = channel = Channel(computer.codes)
    with pytest.raises(StdioRefused, match="^not_here$"):
        guide.run_computer(SimpleNamespace(update_record=None, link_claude=True), computer.paths(), computer.access,
                           consent=StdioGuideConsent(channel), profile=computer.profile, ssh=SimpleNamespace())
    assert channel.cards == [] and link.gates == [] and _link_rows(computer.access) == []
    computer.profile.runtime = None
    assert link.run().data["state"] == "link_ready"  # ssh None on Linux: the website's path, admitted
    assert computer.channel.cards == ["link_provider"] and len(_link_rows(computer.access)) == 1


def test_link_reread_after_reprobe_reads_a_new_attempt_as_live(tmp_path, monkeypatch):
    """An ended attempt's lease still held, and a begin elsewhere commits a new attempt during the re-probe:
    the run reads the row again and answers ``signin_live``, not ``signin_unconfirmed``."""
    from uuid import uuid4
    from claudlobby.plane import provider_signin
    link = LinkComputer(tmp_path, monkeypatch)
    computer = link.computer
    _attempt_row(computer.access, "needs_attention", "provider_failed")

    def begin(count):
        if count == 3:  # the new attempt's worker holds the lease from here on
            with computer.access._connection(write=True) as conn:
                conn.execute("UPDATE setup_provider SET retired=1")
                conn.execute("INSERT INTO setup_provider VALUES(?,?,?,NULL,0,0,NULL)",
                             (str(uuid4()), str(uuid4()), "starting"))
    clock = _Clock(begin)
    monkeypatch.setattr(provider_signin, "time", clock)
    with _lease_elsewhere(computer.case.root):
        with pytest.raises(StdioRefused) as refused:
            link.run()
    assert refused.value.code == "signin_live" and clock.sleeps == 50
    assert computer.channel.cards == [] and link.gates == [] and _link_rows(computer.access) == []


def _real_install(link, monkeypatch):
    """FixedOwnerProfile.prepare_provider itself on the computer's profile: only the download is a stand-in.

    Returns the list of downloads (one per install)."""
    import hashlib
    from claudlobby import provider_install
    from claudlobby.commands import owner_setup_consent
    from claudlobby.provider_install import ProviderResult
    profile = link.computer.profile
    profile.account_name, profile.uid = "synthetic", 501
    profile.request = {"source_revision": "a" * 40, "binding_sha256": "b" * 64}
    digest = hashlib.sha256(LINK_PROVIDER).hexdigest()
    missing = ProviderResult("missing", "synthetic_fixture", str(profile.provider), digest, "2.1.325", "linux-x64")
    ready = ProviderResult("ready", "synthetic_fixture", str(profile.provider), digest, "2.1.325", "linux-x64")
    downloads = []

    def prepare(account, uid, *, cancel=None):
        downloads.append(account)
        link._install()
        return ready
    monkeypatch.setattr(provider_install, "status", lambda *_: ready if profile.provider.exists() else missing)
    monkeypatch.setattr(provider_install, "prepare", prepare)
    monkeypatch.setattr(owner_setup_consent, "FixedOwnerProfile", lambda *_a, **_k: None)  # the recheck
    monkeypatch.setattr(Channel, "install_provider", lambda self, operation: operation(threading.Event()),
                        raising=False)
    profile.prepare_provider = lambda consent, paths: FixedOwnerProfile.prepare_provider(profile, consent, paths)
    return downloads


@pytest.mark.parametrize("ending", ["link_ready", "declined", "unsupported_provider", "not_started", "cancelled",
                                    "internal_error"])
def test_link_installed_endings_from_the_real_install(tmp_path, monkeypatch, ending):
    """Claude installed by this run (prepare_provider's own decision) and then no approval: every ending is
    ``installed_`` and its word; the scope's refusal after the install card, the writer's after the yes,
    a signal and an unexpected failure on the link card included."""
    from claudlobby.plane import owner_source, provider_signin
    link = LinkComputer(tmp_path, monkeypatch, installed=False)
    computer = link.computer
    downloads = _real_install(link, monkeypatch)
    if ending == "unsupported_provider":
        monkeypatch.setattr(provider_signin, "SUPPORTED", {})
    approve = Channel.approve

    def card(self, action, scope, **kwargs):
        answer = approve(self, action, scope, **kwargs)
        if action == "link_provider":
            if ending == "not_started":  # the writer, inside its transaction, finds the computer no longer started
                monkeypatch.setattr(owner_source, "start_state", lambda *_a, **_k: "fresh")
            elif ending == "cancelled":
                raise KeyboardInterrupt  # what interrupted() makes of SIGTERM or SIGHUP
            elif ending == "internal_error":
                raise RuntimeError("a synthetic failure")
        return answer
    monkeypatch.setattr(Channel, "approve", card)
    if ending == "link_ready":
        result = link.run()
        assert result.data["state"] == "link_ready" and len(_link_rows(computer.access)) == 1
    else:
        with pytest.raises(StdioRefused) as refused:
            link.run(**({"decline": {"link_provider"}} if ending == "declined" else {}))
        assert refused.value.code == "installed_" + ending and refused.value.data == {}
        assert _link_rows(computer.access) == []
        assert len(link.writes) == (1 if ending == "not_started" else 0)
    assert computer.channel.cards == (["install_provider"] if ending == "unsupported_provider"
                                      else ["install_provider", "link_provider"])
    assert computer.channel.states == ["provider_installing"]
    assert downloads == ["synthetic"] and computer.profile.provider.read_bytes() == LINK_PROVIDER


def test_link_endings_without_this_runs_install_stay_plain(tmp_path, monkeypatch):
    """Claude was already there: the same writer refusal after the yes is the plain word."""
    from claudlobby.plane import owner_source
    link = LinkComputer(tmp_path, monkeypatch)
    _real_install(link, monkeypatch)
    approve = Channel.approve

    def card(self, action, scope, **kwargs):
        monkeypatch.setattr(owner_source, "start_state", lambda *_a, **_k: "fresh")
        return approve(self, action, scope, **kwargs)
    monkeypatch.setattr(Channel, "approve", card)
    with pytest.raises(StdioRefused, match="^not_started$"):
        link.run()
    assert link.computer.channel.cards == ["link_provider"] and _link_rows(link.computer.access) == []


def test_installed_ending_maps_as_dispatch_does():
    from claudlobby.plane.owner_access import AccessDenied, AccessUnavailable
    ending = guide._installed_ending
    assert ending(StdioRefused("scope_changed")) == "installed_scope_changed"
    assert ending(StdioRefused("start_failed", data={"line": "x"})) == "installed_internal_error"
    assert ending(CommandFailure("invalid_argument", "synthetic")) == "installed_invalid_argument"
    for exc in (AccessDenied("setup_denied"), AccessUnavailable(), OSError(), ValueError(), TimeoutError()):
        assert ending(exc) == "installed_unavailable"
    assert ending(EOFError()) == ending(KeyboardInterrupt()) == "installed_cancelled"
    assert ending(RuntimeError()) == "installed_internal_error"
    assert ending(StdioRefused("a" * 86)) == "installed_" + "a" * 86  # 96 characters, the client's bound
    assert ending(StdioRefused("a" * 87)) == ending(StdioRefused("Bad")) == "installed_internal_error"


# The project intent: routed to its own run, counted in the one-intent rule, and an intent-first start.
PROJECT = {"intent": "new_project", "fleet": "web-app", "name": "notes"}


def _routed(tmp_path, monkeypatch):
    from claudlobby.command_result import CommandOutput
    from claudlobby.plane import owner_setup
    computer = Computer(tmp_path, monkeypatch)
    computer.run()
    computer.case.run_job()
    monkeypatch.setattr(owner_setup, "_linux", lambda: True)
    seen = []

    def project_run(paths, store, package, state, project, *, consent, ssh):
        seen.append((state, project, ssh))
        return CommandOutput({"state": "projects_changing", "request_id": "33333333-3333-4333-8333-333333333333"})
    monkeypatch.setattr(guide, "_project_run", project_run)
    monkeypatch.setattr(guide, "_team_running_run", project_run)
    monkeypatch.setattr(guide, "_settings_run", project_run)
    monkeypatch.setattr(guide, "_bot_run", project_run)
    monkeypatch.setattr(guide, "_lead_run", project_run)
    monkeypatch.setattr(guide, "_off_run", project_run)
    monkeypatch.setattr(guide, "_merges_run", project_run)
    monkeypatch.setattr(guide, "_answer_run", lambda *a, **k: pytest.fail("routed to the answer run"))
    monkeypatch.setattr(guide, "_team_run", lambda *a, **k: pytest.fail("routed to the team run"))

    def run(**args):
        computer.channel = Channel(computer.codes)
        return guide.run_computer(SimpleNamespace(update_record=None, **args), computer.paths(), computer.access,
                                  consent=StdioGuideConsent(computer.channel), profile=computer.profile)
    return computer, seen, run


def test_the_project_intent_goes_to_its_own_run(tmp_path, monkeypatch):
    computer, seen, run = _routed(tmp_path, monkeypatch)
    assert run(project=PROJECT).data["state"] == "projects_changing"
    assert seen == [("started", PROJECT, None)] and computer.channel.cards == []
    # Anything but an object is no project intent: the plain run.
    for value in (None, True, "notes", [PROJECT]):
        with lasting_service(computer):
            assert run(project=value).data["state"] == "computer_ready"
    assert len(seen) == 1


RUNNING = {"fleet": "web-app", "do": "stop"}


def test_the_running_team_intent_goes_to_its_own_run_also_intent_first(tmp_path, monkeypatch):
    computer, seen, run = _routed(tmp_path, monkeypatch)
    monkeypatch.setattr(guide, "_project_run", lambda *a, **k: pytest.fail("routed to the project run"))
    run(run_team=RUNNING)
    with lasting_service(computer):
        run(run_team=RUNNING, intent_first=True)
        assert run(run_team=True).data["state"] == "computer_ready"  # no intent: the plain run
    assert seen == [("started", RUNNING, None)] * 2 and computer.channel.cards == []


SETTINGS = {"fleet": "web-app", "target": "team", "set": {"mission": "Sell tea."}}


def test_the_settings_intent_goes_to_its_own_run_also_intent_first(tmp_path, monkeypatch):
    computer, seen, run = _routed(tmp_path, monkeypatch)
    monkeypatch.setattr(guide, "_project_run", lambda *a, **k: pytest.fail("routed to the project run"))
    run(settings=SETTINGS)
    with lasting_service(computer):
        run(settings=SETTINGS, intent_first=True)
        assert run(settings=True).data["state"] == "computer_ready"  # no intent: the plain run
    assert seen == [("started", SETTINGS, None)] * 2 and computer.channel.cards == []


MORE = {"fleet": "web-app", "bot": {"from": "cast.sol", "name": "Sol", "voice": None, "model": "sonnet", "job": ""}}


def test_the_new_bot_intent_goes_to_its_own_run_also_intent_first(tmp_path, monkeypatch):
    computer, seen, run = _routed(tmp_path, monkeypatch)
    monkeypatch.setattr(guide, "_settings_run", lambda *a, **k: pytest.fail("routed to the settings run"))
    run(add_bot=MORE)
    with lasting_service(computer):
        run(add_bot=MORE, intent_first=True)
        assert run(add_bot=True).data["state"] == "computer_ready"  # no intent: the plain run
    assert seen == [("started", MORE, None)] * 2 and computer.channel.cards == []


LEADS = {"fleet": "web-app", "lead": "engineer"}


def test_the_lead_intent_goes_to_its_own_run_also_intent_first(tmp_path, monkeypatch):
    computer, seen, run = _routed(tmp_path, monkeypatch)
    monkeypatch.setattr(guide, "_bot_run", lambda *a, **k: pytest.fail("routed to the new-bot run"))
    run(set_lead=LEADS)
    with lasting_service(computer):
        run(set_lead=LEADS, intent_first=True)
        assert run(set_lead=True).data["state"] == "computer_ready"  # no intent: the plain run
    assert seen == [("started", LEADS, None)] * 2 and computer.channel.cards == []


LEAVES = {"fleet": "web-app", "bot": "reviewer"}


def test_the_off_intent_goes_to_its_own_run_also_intent_first(tmp_path, monkeypatch):
    computer, seen, run = _routed(tmp_path, monkeypatch)
    monkeypatch.setattr(guide, "_lead_run", lambda *a, **k: pytest.fail("routed to the lead run"))
    run(take_off=LEAVES)
    with lasting_service(computer):
        run(take_off=LEAVES, intent_first=True)
        assert run(take_off=True).data["state"] == "computer_ready"  # no intent: the plain run
    assert seen == [("started", LEAVES, None)] * 2 and computer.channel.cards == []


MERGES = {"fleet": "web-app", "do": "allow"}


def test_the_merges_intent_goes_to_its_own_run_also_intent_first(tmp_path, monkeypatch):
    computer, seen, run = _routed(tmp_path, monkeypatch)
    monkeypatch.setattr(guide, "_lead_run", lambda *a, **k: pytest.fail("routed to the lead run"))
    run(checked_merges=MERGES)
    with lasting_service(computer):
        run(checked_merges=MERGES, intent_first=True)
        assert run(checked_merges=True).data["state"] == "computer_ready"  # no intent: the plain run
    assert seen == [("started", MERGES, None)] * 2 and computer.channel.cards == []


@pytest.mark.parametrize("other", [{"link_claude": True}, {"start_team": {}}, {"run_team": RUNNING}, {"settings": SETTINGS}, {"add_bot": MORE},
                                   {"set_lead": LEADS}, {"take_off": LEAVES}, {"checked_merges": MERGES},
                                   {"answer": {"permission_id": "perm_" + "0" * 32, "decision": "approve"}}])
def test_the_project_intent_never_goes_with_another(tmp_path, monkeypatch, other):
    computer, seen, run = _routed(tmp_path, monkeypatch)
    with pytest.raises(StdioRefused, match="^invalid_request$"):
        run(project=PROJECT, **other)
    assert seen == [] and computer.channel.cards == []


def test_an_intent_first_project_run_is_admitted_by_the_computer_s_own_reads(tmp_path, monkeypatch):
    computer, seen, run = _routed(tmp_path, monkeypatch)
    with lasting_service(computer) as requests:
        assert run(project=PROJECT, intent_first=True).data["state"] == "projects_changing"
    assert seen == [("started", PROJECT, None)] and requests == [("/owner", "host.example.test")]
    # Without a running service the intent-first run stops before the project run.
    monkeypatch.setattr(guide, "INTENT_FIRST_READY_SECONDS", 0)
    with pytest.raises(StdioRefused, match="^start_failed$"):
        run(project=PROJECT, intent_first=True)
    assert len(seen) == 1
