"""The private address: what counts as ours, and how root's programs are run. On a real systemd and sudo:
``harness/owner-relay-canary.py``."""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
from pathlib import Path
import shutil
import signal
import ssl
import sys
from threading import Thread

import pytest

from claudlobby import owner_address as address
from claudlobby.owner_address import AddressRefused, Relay
from tests.ingest_listener import short_socket_dir

NAME = "home-server.example.ts.net"
RELAY = Relay(1000, "sam", Path("/home/user/claudlobby/state/plane/owner.sock"))
OURS = {"Handlers": {"/": {"Proxy": "unix:/run/claudlobby-owner-1000.sock"}}}
HTTPS = {"443": {"HTTPS": True}}


@pytest.fixture
def sealed(monkeypatch):
    """The website's own root setup for Ubuntu, which is never changed and never imported by the product."""
    folder = Path(address.__file__).parent
    versions = _module(folder / "plane/native_versions.py", "native_versions")
    monkeypatch.setitem(sys.modules, "native_versions", versions)
    return _module(folder / "preinstall/linux_system_payload.py", "sealed_linux_system_payload")


def _module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_website_s_setup_makes_the_same_units_and_the_same_entry(sealed):
    relay = Relay(1000, "sam", Path("/home/user" + sealed.RELAY_TAIL))
    assert relay.texts() == sealed.relay_units(1000, "sam", "/home/user")
    assert relay.loaded_as() == sealed.relay_expected(1000, "sam", "/home/user")
    assert address._shared_as(sealed.ingress_after(None, NAME, "/home/user", 1000), relay) == {NAME}


@pytest.mark.parametrize("now, names", [
    ({}, set()),
    ({"TCP": None, "Web": None}, set()),
    ({"TCP": HTTPS, "Web": {f"{NAME}:443": OURS}}, {NAME}),
    # The computer had another name: that entry is ours too.
    ({"TCP": HTTPS, "Web": {"old-name.example.ts.net:443": OURS}}, {"old-name.example.ts.net"}),
    ({"TCP": {**HTTPS, "8443": {"HTTPS": True}}, "Web": {f"{NAME}:443": OURS, f"{NAME}:8443": {"Handlers": {}}},
      "AllowFunnel": {f"{NAME}:8443": True}}, {NAME}),
])
def test_port_443_is_free_or_ours(now, names):
    assert address._shared_as(now, RELAY) == names


@pytest.mark.parametrize("now, says", [
    ({"TCP": {"443": {"TCPForward": "127.0.0.1:22"}}}, "Something else uses"),
    ({"TCP": HTTPS, "Web": {f"{NAME}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}}}, "Something else uses"),
    ({"TCP": HTTPS, "Web": {f"{NAME}:443": {"Handlers": {**OURS["Handlers"], "/files": {"Path": "/srv"}}}}}, "Something else uses"),
    ({"Foreground": {"a": {"TCP": HTTPS}}}, "End it first"),
    ({"TCP": HTTPS, "Web": {f"{NAME}:443": OURS}, "AllowFunnel": {f"{NAME}:443": True}}, "public"),
])
def test_any_other_use_of_port_443_is_named_and_left_alone(now, says):
    with pytest.raises(AddressRefused, match=says):
        address._shared_as(now, RELAY)


@pytest.mark.parametrize("answer", ["", "[]", '{"TCP": 7}', '{"Web": {"x:443": 1}, "TCP": []}'])
def test_a_list_that_can_t_be_read_is_never_taken_as_empty(monkeypatch, answer):
    monkeypatch.setattr(address, "_look", lambda *argv: answer)
    with pytest.raises(AddressRefused):
        address.shared_as(RELAY)


@pytest.mark.parametrize("account, target", [
    ("sam", "/home/user/a b/owner.sock"), ("sam", "/home/user/%h/owner.sock"), ("sam", "state/owner.sock"),
    ("sam\nUser=root", "/home/user/owner.sock"), ("", "/home/user/owner.sock"),
])
def test_a_name_that_a_unit_file_could_read_otherwise_is_refused(account, target):
    with pytest.raises(AddressRefused):
        Relay(1000, account, Path(target))


# How a listener shows in /proc/net/tcp and tcp6 on a computer whose bytes go little end first.
@pytest.mark.skipif(sys.byteorder != "little", reason="the rows below were taken from such a computer")
@pytest.mark.parametrize("local, state, hidden", [
    ("00000000:01BB", "0A", True), ("0700A864:01BB", "0A", False), ("070200C0:01BB", "0A", True),
    ("00000000000000000000000000000000:01BB", "0A", True), ("0000000000000000FFFF0000070200C0:01BB", "0A", True),
    ("0100007F:01BB", "0A", False), ("00000000:01BC", "0A", False), ("070200C0:01BB", "01", False),
])
def test_a_web_server_that_tailscale_would_hide_is_seen(tmp_path, monkeypatch, local, state, hidden):
    table = tmp_path / "tcp"
    table.write_text("  sl  local_address rem_address   st tx_queue rx_queue\n"
                     f"   0: {local} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000     0        0 1\n")
    monkeypatch.setattr(address, "LISTENERS", (table, tmp_path / "no-such-table"))
    assert address.web_server_here(["192.0.2.7", "fd7a:115c:a1e0::7"]) is hidden


@pytest.fixture
def units(tmp_path, monkeypatch):
    monkeypatch.setattr(address, "UNITS", tmp_path)
    monkeypatch.setattr(address, "_ROOT", tmp_path.stat().st_uid)
    for name, text in RELAY.texts().items():
        (tmp_path / name).write_text(text)
        (tmp_path / name).chmod(0o644)
    return tmp_path


def test_a_file_whose_writing_was_cut_off_is_written_again(units):
    listens, relays = RELAY.units
    assert RELAY.missing() == []
    (units / listens).write_text(RELAY.texts()[listens][:20])
    (units / relays).write_text("")
    assert RELAY.missing() == [listens, relays]
    for name in RELAY.units:
        (units / name).unlink()
    (units / relays).touch(0o600)  # as ``install`` makes it before it writes
    (units / relays).chmod(0o600)
    assert RELAY.missing() == [listens, relays]
    (units / relays).write_text(RELAY.texts()[relays])  # and as it is just before it is opened to all
    assert RELAY.missing() == address.Relay(RELAY.uid, RELAY.account, Path("/")).missing() == [listens, relays]


def test_the_relay_that_stands_here_leads_where_its_own_file_says(units):
    relays = units / RELAY.units[1]
    assert address.Relay.standing(RELAY.uid, RELAY.account) == RELAY and RELAY.missing() == []
    for other in ("", f"ExecStart={address.PROXY} /a b\n", f"ExecStart=/bin/sh {RELAY.target}\n", RELAY.texts()[relays.name] * 2):
        relays.write_text(other)
        assert address.Relay.standing(RELAY.uid, RELAY.account).target == Path("/")
    relays.unlink()
    assert address.Relay.standing(RELAY.uid, RELAY.account).units == RELAY.units


@pytest.mark.parametrize("other", ["text", "longer", "folder", "link", "second name", "account"])
def test_a_file_under_our_name_that_isn_t_ours_is_refused(units, monkeypatch, other):
    path = units / RELAY.units[0]
    if other == "text":
        path.write_text("[Socket]\nListenStream=/run/other.sock\n")
    elif other == "longer":
        path.write_text(path.read_text() + "SocketMode=0666\n")
    elif other == "account":
        monkeypatch.setattr(address, "_ROOT", -1)
    elif other == "second name":
        (units / "again").hardlink_to(path)
    else:
        path.unlink()
        path.mkdir() if other == "folder" else path.symlink_to(units / RELAY.units[1])
    with pytest.raises(AddressRefused, match="isn't ours"):
        RELAY.missing()


@pytest.fixture
def sudo(tmp_path, monkeypatch):
    """A stand-in for ``sudo`` that writes down how it was called and then does what ``body`` says."""
    def make(body="exit 0"):
        program, calls = tmp_path / "sudo", tmp_path / "calls"
        program.write_text(f'#!/bin/sh\nprintf "%s\\\\n" "$*" >> {calls}\n{body}\n')
        program.chmod(0o755)
        monkeypatch.setattr(address, "SUDO", str(program))
        return lambda: calls.read_text().splitlines() if calls.exists() else []
    return make


def test_root_s_rights_begin_with_the_password_and_end_with_the_last_step(sudo):
    calls, said = sudo("cat; echo done"), []
    with address.administrator(said.append) as root:
        assert root(address.INSTALL, "/dev/stdin", "/x", data="text\n") == "text done"
        with pytest.raises(ValueError):
            with address.administrator(said.append):
                raise ValueError
    assert calls() == ["-k", "-p This computer's password for %p:  /usr/bin/true", "-n /usr/bin/true",
                       "/usr/bin/timeout 30 /usr/bin/install /dev/stdin /x",
                       "-k", "-p This computer's password for %p:  /usr/bin/true", "-n /usr/bin/true", "-k", "-k"]
    assert said == []


def test_root_s_programs_get_nothing_of_this_account_s_surroundings(sudo, monkeypatch):
    monkeypatch.setenv("PATH", "/home/user/bin")
    monkeypatch.setenv("LD_PRELOAD", "/home/user/other.so")
    sudo('case "$*" in */usr/bin/true*) ;; *) /usr/bin/env; pwd;; esac')
    with address.administrator(print) as root:
        said = root(address.REMOVE)
    assert "PATH=/usr/sbin:/usr/bin:/sbin:/bin " in said and "/home/" not in said and said.endswith(" /")


def test_what_root_s_programs_say_can_t_steer_the_terminal(sudo):
    sudo('case "$*" in */usr/bin/rm*) printf "no\\033[2J\\nway"; exit 1;; esac')
    with address.administrator(print) as root:
        with pytest.raises(AddressRefused) as refused:
            root(address.REMOVE)
        assert str(refused.value) == "rm didn't work: no?[2J way" and root(address.REMOVE, may_fail=True) == "no?[2J way"


@pytest.mark.parametrize("answer, name", [
    ('{"Self": {"DNSName": "home-server.example.ts.net."}}', NAME), ('{"Self": {"DNSName": ""}}', None), ('{"Self": null}', None),
    ("", None), ("[]", None),
])
def test_the_name_this_computer_has_now(monkeypatch, answer, name):
    monkeypatch.setattr(address, "_look", lambda *argv: answer)
    monkeypatch.setattr(address, "trusted", lambda path: None)
    assert address.own_name() == name

    def unsafe(path):
        raise AddressRefused(f"{path} isn't safe to run")
    monkeypatch.setattr(address, "trusted", unsafe)
    with pytest.raises(AddressRefused):  # so root never runs it to close that name
        address.own_name()


def test_without_the_password_nothing_runs(sudo):
    calls = sudo('[ "$1" != -p ]')
    with pytest.raises(AddressRefused, match="password"):
        with address.administrator(print):
            raise AssertionError("not reached")
    assert [call.split()[0] for call in calls()] == ["-k", "-p", "-k"]


def test_a_computer_that_asks_every_time_says_so_once(sudo):
    sudo('[ "$1" != -n ]')
    said = []
    with address.administrator(said.append) as root:
        root(address.TRUE)
        root(address.TRUE)
    assert len(said) == 1 and "every step" in said[0]


@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM])
def test_a_step_that_runs_is_waited_for_before_the_command_stops(sudo, tmp_path, sent):
    sudo(f"kill -{int(sent)} $PPID; sleep 0.3; touch {tmp_path}/finished")
    before = signal.getsignal(sent)
    with pytest.raises(KeyboardInterrupt):
        address._sudo(address.TRUE)
    assert (tmp_path / "finished").exists() and signal.getsignal(sent) is before


def test_a_step_that_got_ctrl_c_itself_stops_the_command_too(sudo):
    sudo("trap - INT; kill -INT $$")
    with pytest.raises(KeyboardInterrupt):
        address._sudo(address.TRUE)


def test_nobody_there_to_type_the_password_ends_it(sudo, monkeypatch):
    monkeypatch.setattr(address, "NOBODY_THERE", 0.2)
    sudo('[ "$1" = -k ] || exec sleep 2')
    with pytest.raises(AddressRefused, match="Nobody typed"):
        with address.administrator(print):
            raise AssertionError("not reached")


def test_no_sudo_is_said(monkeypatch):
    monkeypatch.setattr(address, "SUDO", "/no/such/sudo")
    with pytest.raises(AddressRefused, match="no `sudo`"):
        address.asks_no_password()


def test_a_relay_that_doesn_t_start_is_turned_off_again(units, monkeypatch):
    ran = []
    monkeypatch.setattr(address, "_look", lambda *argv: "LoadState=loaded\nActiveState=failed\nUnitFileState=enabled\n"
                        + "".join(f"{key}={value}\n" for key, value in RELAY.loaded_as()[argv[2]].items()))
    with pytest.raises(AddressRefused, match="turned off again"):
        address.put_up(RELAY, lambda program, *rest, **_: ran.append(rest))
    assert ran == [("daemon-reload",), ("--quiet", "enable", "--now", RELAY.units[0]),
                   ("--quiet", "disable", "--now", RELAY.units[0])]


def test_tailscale_s_own_words_are_shown_when_it_set_nothing(monkeypatch):
    monkeypatch.setattr(address, "_look", lambda *argv: "{}")
    with pytest.raises(AddressRefused, match="It said: visit a page"):
        address.share(RELAY, NAME, lambda *argv, **_: "visit a page")


def test_only_a_program_that_root_alone_can_change_is_trusted(tmp_path):
    address.trusted("/bin/sh")
    mine = tmp_path / "tailscale"
    mine.write_text("#!/bin/sh\n")
    mine.chmod(0o755)
    for path in (str(mine), "/no/such/program", "/usr/bin"):
        with pytest.raises(AddressRefused):
            address.trusted(path)


LINE = b"This computer's service is running.\n"


@pytest.fixture
def site(tmp_path):
    """A web server on this computer with a certificate for ``name``; ``says`` is its answer to each request."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    running = []

    def start(name, *says):
        answers, asked = list(says), []

        class Answer(BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append((self.path, self.headers["Host"]))
                status, body = answers.pop(0) if len(answers) > 1 else answers[0]
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        key, now = ec.generate_private_key(ec.SECP256R1()), datetime.now(timezone.utc)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
        made = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
                .serial_number(1).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        pem = tmp_path / "site.pem"
        pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()) + made.public_bytes(serialization.Encoding.PEM))
        server = HTTPServer(("127.0.0.1", 0), Answer)
        serves = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        serves.load_cert_chain(pem)
        server.socket = serves.wrap_socket(server.socket, server_side=True)
        Thread(target=server.serve_forever, daemon=True).start()
        running.append(server)
        return server.server_address[1], ssl.create_default_context(cafile=pem), asked

    yield start
    for server in running:
        server.shutdown()
        server.server_close()


def test_it_answers_once_the_service_behind_it_is_up(site):
    port, trusts, asked = site(NAME, (502, b""), (200, LINE))
    address.answers(NAME, "127.0.0.1", LINE, port=port, verify=trusts)
    assert asked == [("/owner", NAME)] * 2


@pytest.mark.parametrize("name, answer, says", [
    (NAME, (502, b""), "owner service doesn't answer"),
    (NAME, (200, b"another page"), "something else answers"),
    ("another-name.example.ts.net", (200, LINE), "certificate isn't valid"),
])
def test_what_is_wrong_is_said_when_the_time_is_over(site, name, answer, says):
    port, trusts, _ = site(name, answer)
    with pytest.raises(AddressRefused, match=says):
        address.answers(NAME, "127.0.0.1", LINE, seconds=0.3, port=port, verify=trusts)


def test_nothing_there_is_said_too(site):
    port, trusts, _ = site(NAME, (200, LINE))
    with pytest.raises(AddressRefused, match="nothing answers there"):
        address.answers(NAME, "127.0.0.1", LINE, seconds=0.3, port=1, verify=trusts)


@pytest.fixture
def short():
    """A folder whose name leaves room for a socket's."""
    made = short_socket_dir()
    yield made
    shutil.rmtree(made, ignore_errors=True)


def test_the_service_is_asked_as_tailscale_asks_it(short):
    """The real service, on its own socket: under its name it answers; under another it refuses and is told."""
    import asyncio
    import uvicorn
    from claudlobby.plane.owner_browser import ALIVE_LINE, _alive_response
    from claudlobby.plane.owner_server import _serve_authority_app

    told = []

    async def other_name():
        told.append(True)

    async def alive(scope, receive, send):
        await _alive_response(scope)(scope, receive, send)
    path = short / "s"
    server = uvicorn.Server(uvicorn.Config(_serve_authority_app(alive, NAME, other_name=other_name), uds=str(path),
                                           lifespan="off", log_level="error", proxy_headers=False))
    runs = Thread(target=lambda: asyncio.run(server.serve()), daemon=True)
    assert not address.service_answers(path, NAME, ALIVE_LINE)
    runs.start()
    assert address.service_answers(path, NAME, ALIVE_LINE, seconds=10) and told == []
    assert not address.service_answers(path, "old-name.example.ts.net", ALIVE_LINE) and told == [True]
    assert not address.service_answers(path, NAME, b"another line")
    server.should_exit = True
    runs.join(10)
