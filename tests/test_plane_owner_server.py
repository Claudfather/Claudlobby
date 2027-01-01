"""Real private-socket server; only the native Tailscale CLI is a synthetic stand-in."""

import asyncio
from contextlib import contextmanager
import gc
import http.client
import os
import select
import json
from pathlib import Path
import socket
import shutil
import signal
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from claudlobby.__main__ import main
from claudlobby.plane.owner_access import OwnerAccess, PrincipalRef
from claudlobby.plane.owner_server import (
    OwnerServerConfigurationError, _serve_authority_app, private_listener,
)
from claudlobby.plane.owner_source import bind_source
from tests.conftest import _short_test_directory, constructed_env
from tests.connected_session import HOST, ISSUER, ORIGIN, connect, pair, session_headers
from tests.test_plane_two_fleets import _seed


@pytest.fixture
def socket_path():
    # Reuse the shared allocator without the unrelated CLI shebang preflight.
    directory = _short_test_directory("owner-")
    try:
        yield directory / "owner.sock"
    finally:
        shutil.rmtree(directory)


def test_private_listener_permissions_and_owned_cleanup(socket_path):
    with private_listener(socket_path) as listener:
        assert listener.family == socket.AF_UNIX
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(socket_path.parent.stat().st_mode) == 0o700
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(socket_path))
            peer, _ = listener.accept()
            peer.close()
    assert not socket_path.exists()
    lease = socket_path.with_name(socket_path.name + ".lock")
    assert lease.read_bytes() == b"" and stat.S_IMODE(lease.stat().st_mode) == 0o600


def test_private_listener_preserves_existing_and_replacement_paths(socket_path):
    socket_path.write_text("foreign path")
    with pytest.raises(ValueError, match="exists"):
        with private_listener(socket_path):
            pytest.fail("clobbered an existing path")
    assert socket_path.read_text() == "foreign path"
    socket_path.unlink()
    with private_listener(socket_path):
        socket_path.unlink()
        socket_path.write_text("replacement")
    assert socket_path.read_text() == "replacement"


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o770])
def test_private_listener_rejects_accessible_parent(socket_path, mode):
    socket_path.parent.chmod(mode)
    with pytest.raises(ValueError, match="owner-only"):
        with private_listener(socket_path):
            pytest.fail("opened accessible listener")
    assert not socket_path.exists()


def test_private_listener_rejects_symlink_parent_and_relative_path(socket_path):
    link = socket_path.parent / "alias"
    link.symlink_to(socket_path.parent, target_is_directory=True)
    with pytest.raises(ValueError, match="owner-only"):
        with private_listener(link / "owner.sock"):
            pytest.fail("followed final parent symlink")
    with pytest.raises(ValueError, match="absolute"):
        with private_listener(Path("owner.sock")):
            pytest.fail("accepted relative path")


def test_private_listener_failed_bind_does_not_remove_unowned_path(socket_path, monkeypatch):
    class FailedSocket:
        def bind(self, path):
            Path(path).write_text("raced before bind")
            raise OSError("bind refused")
        def close(self):
            pass
    monkeypatch.setattr(socket, "socket", lambda *a: FailedSocket())
    with pytest.raises(OSError, match="bind refused"):
        with private_listener(socket_path):
            pytest.fail("bound failed socket")
    assert socket_path.read_text() == "raced before bind"


def test_cli_serve_requires_explicit_configuration_and_refuses_json(tmp_path):
    assert main(["--json", "--root", str(tmp_path), "host", "owner", "serve",
                 "--origin", "https://plane.example.test", "--tailscale", "/not/a/binary"]) == 2
    assert not list(tmp_path.iterdir())


def test_missing_server_dependency_has_actionable_cli_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "uvicorn", None)
    assert main(["--root", str(tmp_path), "host", "owner", "serve",
                 "--origin", "https://plane.example.test", "--tailscale", "/not/a/binary"]) == 6
    captured = capsys.readouterr()
    assert "[plane-ui]" in captured.err
    assert "Traceback" not in captured.err
    assert not list(tmp_path.iterdir())


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("plane.example.test", timeout=5)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


@contextmanager
def running_server(root, socket_path, binary, *, origin="https://plane.example.test", pairing_origin=None,
                   workspace=(), parent_fd=None):
    with (root / "server.log").open("w+") as log:
        command = [sys.executable, "-m", "claudlobby", "--root", str(root),
            "host", "owner", "serve", "--socket", str(socket_path),
            "--origin", origin, "--tailscale", str(binary)]
        if pairing_origin is not None:
            command += ["--bootstrap-pairing-origin", pairing_origin]
        if workspace:
            command += ["--workspace-issuer", workspace[0], "--workspace-origin", workspace[1]]
        if parent_fd is not None:
            command += ["--_parent-liveness-fd", str(parent_fd)]
        process = subprocess.Popen(command,
            env=constructed_env(), stdout=log, stderr=subprocess.STDOUT,
            pass_fds=() if parent_fd is None else (parent_fd,))
        try:
            deadline = time.monotonic() + 10
            ready = False
            # bind creates the path before listen and application startup.
            # Wait for the actual read route, not merely the filesystem entry.
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    ready = request(socket_path, "/owner", headers={
                        "Host": origin.removeprefix("https://")})[0] == 200
                except (OSError, http.client.HTTPException):
                    ready = False
                if ready:
                    break
                time.sleep(0.02)
            log.flush()
            assert process.poll() is None and ready, (root / "server.log").read_text()
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                pytest.fail("owner server did not shut down")
        assert process.returncode == 0, (root / "server.log").read_text()
        assert not socket_path.exists()


def test_setup_commands_see_a_running_service_without_a_session(tmp_path, socket_path):
    from claudlobby.commands.host_owner_setup import _ready

    _seed(tmp_path)
    bind_source(tmp_path)
    OwnerAccess.initialize(tmp_path)
    origin = "https://plane.example.test"
    assert not _ready(socket_path, origin)
    with running_server(tmp_path, socket_path, sys.executable, origin=origin):
        assert _ready(socket_path, origin)
        assert not _ready(socket_path, "https://other.example.test")
        code, headers, body = request(socket_path, "/owner")
        assert code == 200 and headers["content-type"].startswith("text/plain")
        assert body == b"This computer's private Claudlobby service is running.\n"


def test_parent_pipe_eof_drains_real_foreground_server(tmp_path, socket_path):
    _seed(tmp_path)
    bind_source(tmp_path)
    OwnerAccess.initialize(tmp_path)
    reader, writer = os.pipe()
    try:
        with running_server(tmp_path, socket_path, sys.executable, parent_fd=reader) as process:
            os.close(writer)
            writer = None
            assert process.wait(timeout=10) == 0
        assert not socket_path.exists()
        assert socket_path.with_name(socket_path.name + ".lock").exists()
    finally:
        os.close(reader)
        if writer is not None:
            os.close(writer)


def test_abrupt_guide_process_exit_closes_liveness_and_owned_listener(tmp_path, socket_path):
    _seed(tmp_path)
    bind_source(tmp_path)
    OwnerAccess.initialize(tmp_path)
    reader, writer = os.pipe()
    holder = subprocess.Popen([sys.executable, "-I", "-c",
        "import os,sys;sys.stdout.write('ready\\n');sys.stdout.flush();sys.stdin.buffer.read(1);os._exit(0)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        pass_fds=(writer,), env=constructed_env())
    os.close(writer)
    try:
        assert holder.stdout.readline() == b"ready\n"
        with running_server(tmp_path, socket_path, sys.executable, parent_fd=reader) as server:
            holder.stdin.write(b"x"); holder.stdin.flush()
            assert holder.wait(timeout=5) == 0
            assert server.wait(timeout=10) == 0
        assert not socket_path.exists()
    finally:
        os.close(reader)
        if holder.poll() is None:
            holder.terminate(); holder.wait(timeout=5)
        for stream in (holder.stdin, holder.stdout, holder.stderr):
            stream.close()


def request(path, route, *, action=False, headers=None):
    values = {"Host": "plane.example.test", "X-Forwarded-For": "100.64.0.42"}
    if action:
        values.update({"Origin": "https://plane.example.test", "Content-Type": "application/json",
                       "X-Claudlobby-Owner": "1"})
    values.update(headers or {})
    connection = UnixHTTP(path)
    try:
        connection.request("POST" if action else "GET", route,
                           body=b"{}" if action else None, headers=values)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def raw_request(path, route, headers):
    """Keep repeated HTTP fields visible to uvicorn instead of folding them into a dict."""
    connection = UnixHTTP(path)
    try:
        connection.putrequest("GET", route, skip_host=True)
        for name, value in headers:
            connection.putheader(name, value)
        connection.endheaders()
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def test_serve_unix_forwarded_authority_is_exact_and_keeps_browser_origin(tmp_path, socket_path):
    _seed(tmp_path)
    bind_source(tmp_path)
    OwnerAccess.initialize(tmp_path)
    authority = "plane.example.test:8443"
    # Captured twice from installed Tailscale 1.104.1 Serve over a Unix backend:
    # Host localhost, one X-Forwarded-Host with external :8443, one HTTPS proto.
    # The hostname is synthetic; the port and header cardinality preserve capture.
    forwarded = [("Host", "localhost"), ("X-Forwarded-Host", authority),
                 ("X-Forwarded-Proto", "https"), ("X-Forwarded-For", "100.64.0.42")]
    with running_server(tmp_path, socket_path, sys.executable,
                        origin="https://" + authority):
        assert raw_request(socket_path, "/owner", forwarded)[0] == 200
        cases = {
            "duplicate host": forwarded + [("Host", "localhost")],
            "duplicate forwarded host": forwarded + [("X-Forwarded-Host", authority)],
            "duplicate forwarded proto": forwarded + [("X-Forwarded-Proto", "https")],
            "wrong host": [("Host", authority), *forwarded[1:]],
            "wrong forwarded host": [forwarded[0], ("X-Forwarded-Host", "other.example.test:8443"), *forwarded[2:]],
            "wrong forwarded proto": [*forwarded[:2], ("X-Forwarded-Proto", "http"), forwarded[3]],
            "funnel": forwarded + [("Tailscale-Funnel-Request", "?1")],
            "foreign browser origin": forwarded + [("Origin", "https://other.example.test")],
        }
        for label, headers in cases.items():
            code, response_headers, body = raw_request(socket_path, "/owner", headers)
            if label == "duplicate host" and code == 400:
                continue  # Uvicorn's HTTP parser may reject before the adapter.
            assert code == 403 and json.loads(body) == {"state": "denied"}, label
            assert response_headers["cache-control"] == "no-store", label


def test_serve_authority_adapter_refuses_tcp_even_with_exact_headers():
    async def unexpected(*_):
        pytest.fail("TCP request reached browser app")

    async def probe():
        messages = []
        async def send(message):
            messages.append(message)
        scope = {"type": "http", "method": "GET", "path": "/owner",
                 "client": ("127.0.0.1", 5555), "headers": [
                     (b"host", b"localhost"), (b"x-forwarded-host", b"plane.example.test:8443"),
                     (b"x-forwarded-proto", b"https")]}
        await _serve_authority_app(unexpected, "plane.example.test:8443")(
            scope, unexpected, send)
        return messages

    assert asyncio.run(probe())[0]["status"] == 403


def _tailscale(root, name, **changes):
    """A stand-in native client, which tells the name it has now; ``None``: signed out."""
    status = ({"BackendState": "NeedsLogin", "Self": {"Online": False, "DNSName": ""}} if name is None else
              {"BackendState": "Running", "Self": {"Online": True, "DNSName": name + ".example-net.ts.net."}})
    (root / "status.next").write_text(json.dumps({**status, **changes}))
    (root / "status.next").replace(root / "status.json")
    binary = root / "synthetic-tailscale"
    if not binary.exists():
        binary.write_text("#!/bin/sh\ncase \"$1\" in\n"
            "debug) printf '%s\\n' '{\"ControlURL\":\"https://controlplane.tailscale.com\"}';;\n"
            f"status) cat '{root}/status.json';;\n*) exit 1;;\nesac\n")
        binary.chmod(0o700)
    return binary


@contextmanager
def own_name_server(root, socket_path, binary):
    with (root / "own.log").open("w") as log:
        process = subprocess.Popen([sys.executable, "-m", "claudlobby", "--root", str(root), "host", "owner", "serve",
            "--socket", str(socket_path), "--tailscale", str(binary)],
            env=constructed_env(), stdout=log, stderr=subprocess.STDOUT)
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)


def _until(answer, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if answer():
                return
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(0.05)
    pytest.fail("the owner server did not get there")


def _forwarded(name):
    return [("Host", "localhost"), ("X-Forwarded-Host", name + ".example-net.ts.net"),
            ("X-Forwarded-Proto", "https"), ("X-Forwarded-For", "192.0.2.10")]


@pytest.fixture
def bound_root(tmp_path):
    _seed(tmp_path)
    bind_source(tmp_path)
    OwnerAccess.initialize(tmp_path)
    return tmp_path


def test_without_an_origin_it_waits_for_tailscale_then_serves_its_own_name(bound_root, socket_path):
    binary, log = _tailscale(bound_root, None), bound_root / "own.log"
    with own_name_server(bound_root, socket_path, binary) as process:
        _until(lambda: "Waiting for this computer's name on Tailscale: Tailscale is signed out" in log.read_text())
        assert process.poll() is None and not socket_path.exists()
        _tailscale(bound_root, "first")
        _until(lambda: raw_request(socket_path, "/owner", _forwarded("first"))[0] == 200)
        assert log.read_text().count("Waiting") == 1
    assert process.returncode == 0 and not socket_path.exists()


def test_no_answer_from_tailscale_is_ever_replaced_by_a_guess(monkeypatch, capsys):
    from claudlobby.plane import owner_server
    from claudlobby.plane.owner_access import AccessDenied, AccessUnavailable

    running = {"BackendState": "Running", "Self": {"Online": True, "DNSName": "first.example-net.ts.net."}}
    answers = [AccessUnavailable("owner_identity_lookup_unavailable"), AccessUnavailable("owner_identity_lookup_unavailable"),
               {"BackendState": "Stopped"}, {**running, "Self": {**running["Self"], "DNSName": ""}},
               AccessDenied("owner_identity_control_refused"), running]
    waits = []

    class Verifier:
        async def server_status(self):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(owner_server, "time", SimpleNamespace(sleep=waits.append))
    assert owner_server._wait_for_own_origin(Verifier()) == "https://first.example-net.ts.net"
    assert not answers and waits == [2, 4, 8, 16, 30]
    assert [line.split(": ")[1] for line in capsys.readouterr().err.splitlines()] == [
        "Tailscale does not answer.", "Tailscale is signed out, offline or gives this computer no .ts.net name.", "Tailscale uses another control server."]


def test_a_given_origin_wins_over_the_name_tailscale_reports(bound_root, socket_path):
    binary = _tailscale(bound_root, "second")
    with running_server(bound_root, socket_path, binary, origin="https://first.example-net.ts.net") as process:
        assert raw_request(socket_path, "/owner", _forwarded("first"))[0] == 200
        assert raw_request(socket_path, "/owner", _forwarded("second"))[0] == 403
        assert raw_request(socket_path, "/owner", _forwarded("first"))[0] == 200 and process.poll() is None


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGINT])
def test_a_service_that_waits_for_its_name_can_be_stopped(bound_root, socket_path, stop):
    with own_name_server(bound_root, socket_path, _tailscale(bound_root, None)) as process:
        _until(lambda: "Waiting" in (bound_root / "own.log").read_text())
        process.send_signal(stop)
        assert process.wait(timeout=10) == 0
    assert "Owner server stopped." in (bound_root / "own.log").read_text() and not socket_path.exists()


def test_stopping_while_it_asks_for_its_name_leaves_no_lookup_behind(bound_root, socket_path):
    binary, asked = bound_root / "synthetic-tailscale", bound_root / "asked"
    binary.write_text(f"#!/bin/sh\necho $$ > '{asked}.next'\nmv '{asked}.next' '{asked}'\nexec sleep 60\n")
    binary.chmod(0o700)
    with own_name_server(bound_root, socket_path, binary) as process:
        _until(asked.exists)
        process.terminate()
        assert process.wait(timeout=10) == 0
    with pytest.raises(ProcessLookupError):
        os.kill(int(asked.read_text()), 0)


@pytest.mark.parametrize("stops", [1, 2], ids=["one stop", "a second stop"])
def test_a_stop_while_the_name_lookup_is_being_started(tmp_path, monkeypatch, stops):
    """The stop lands after the lookup's process runs and before the service has taken it over."""
    from claudlobby.plane.owner_ingress import ServePrincipalVerifier
    from claudlobby.plane.owner_server import _wait_for_own_origin

    binary = tmp_path / "synthetic-tailscale"
    binary.write_text("#!/bin/sh\nexec sleep 60\n")
    binary.chmod(0o700)
    lookups, went_on, start = [], [], subprocess.Popen._execute_child
    before = {each: signal.getsignal(each) for each in (signal.SIGTERM, signal.SIGINT)}

    def stopped_while_starting(process, *args, **kwargs):
        start(process, *args, **kwargs)
        lookups.append(process.pid)
        for _ in range(stops):
            signal.raise_signal(signal.SIGTERM)
        went_on.append(True)

    monkeypatch.setattr(subprocess.Popen, "_execute_child", stopped_while_starting)
    try:
        assert _wait_for_own_origin(ServePrincipalVerifier(tailscale_binary=binary)) is None
        if stops == 2:
            assert not went_on  # the second one broke in at once, as a stop did before
        else:
            with pytest.raises(ProcessLookupError):
                os.kill(lookups[0], 0)
    finally:
        for pid in lookups:
            try:
                os.killpg(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            except (ProcessLookupError, ChildProcessError):
                pass
        # The second stop leaves its own signal handlers, which hold asyncio's half-started process. Freed later, in the
        # middle of another test's import, that process can break the import on Python 3.10. Twice, because what the
        # first round frees puts the lookup's own handlers back.
        for _ in range(2):
            for each, handler in before.items():
                signal.signal(each, handler)
            gc.collect()


@pytest.mark.parametrize("fails", [True, False], ids=["it fails", "it answers"])
def test_a_stop_that_comes_as_the_name_lookup_ends_is_not_lost(tmp_path, fails):
    """The lookup ends by itself as the stop comes, so there is no next wait to cancel it at.

    It runs through the resolver's own time limit on a lookup: on older Python the ``wait_for`` there drops a
    cancel that comes as the lookup ends, and hands back the answer."""
    from claudlobby.plane.owner_access import AccessUnavailable
    from claudlobby.plane.owner_ingress import ServePrincipalVerifier
    from claudlobby.plane.owner_server import _wait_for_own_origin

    binary = tmp_path / "synthetic-tailscale"
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o700)
    verifier, asked = ServePrincipalVerifier(tailscale_binary=binary), []

    async def lookup():
        assert not asked, "asked again after the stop"
        asked.append(True)
        signal.raise_signal(signal.SIGTERM)
        if fails:
            raise AccessUnavailable("no answer")
        return {}

    status = SimpleNamespace(server_status=lambda: verifier._bounded(lookup))
    assert _wait_for_own_origin(status) is None
    assert asked


def test_a_renamed_computer_ends_the_server_and_the_next_start_serves_the_new_name(bound_root, socket_path):
    binary = _tailscale(bound_root, "first")
    with own_name_server(bound_root, socket_path, binary) as process:
        _until(lambda: raw_request(socket_path, "/owner", _forwarded("first"))[0] == 200)
        _tailscale(bound_root, "second")
        assert raw_request(socket_path, "/owner", _forwarded("first"))[0] == 200  # nobody asked for another name
        assert raw_request(socket_path, "/owner", _forwarded("second"))[0] == 403
        assert process.wait(timeout=10) == 6
    assert "this computer's name on Tailscale changed" in (bound_root / "own.log").read_text()
    assert not socket_path.exists()
    with own_name_server(bound_root, socket_path, binary):
        _until(lambda: raw_request(socket_path, "/owner", _forwarded("second"))[0] == 200)
        assert raw_request(socket_path, "/owner", _forwarded("first"))[0] == 403


def test_a_request_for_another_name_changes_nothing_while_the_name_is_the_same(bound_root, socket_path):
    binary = _tailscale(bound_root, "first")
    with own_name_server(bound_root, socket_path, binary) as process:
        _until(lambda: raw_request(socket_path, "/owner", _forwarded("first"))[0] == 200)
        assert raw_request(socket_path, "/owner", _forwarded("other"))[0] == 403
        assert raw_request(socket_path, "/owner", _forwarded("first"))[0] == 200 and process.poll() is None
    assert process.returncode == 0


def test_only_the_exact_serve_tuple_for_another_host_asks_for_the_name():
    asked = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def other_name():
        asked.append(True)

    def status(*headers, client=None):
        sent = []

        async def send(message):
            sent.append(message)
        scope = {"type": "http", "method": "GET", "path": "/owner", "client": client,
                 "headers": [(key.lower().encode(), value.encode()) for key, value in headers]}
        asyncio.run(_serve_authority_app(app, "first.example-net.ts.net", other_name)(scope, None, send))
        return sent[0]["status"]

    other = _forwarded("other")
    assert status(*_forwarded("first")) == 200 and not asked
    for headers, client in ((other + [("Tailscale-Funnel-Request", "?1")], None), (other, ("127.0.0.1", 5555)),
                            ([("Host", "other.example-net.ts.net"), *other[1:]], None),
                            ([*other[:2], ("X-Forwarded-Proto", "http"), other[3]], None),
                            (other + _forwarded("first")[1:2], None)):
        assert status(*headers, client=client) == 403 and not asked
    assert status(*other) == 403 and asked == [True]


def test_a_guided_server_needs_its_exact_origin(bound_root, socket_path, capsys):
    assert main(["--root", str(bound_root), "host", "owner", "serve", "--tailscale", sys.executable,
                 "--socket", str(socket_path), "--bootstrap-pairing-origin", "https://plane.example.test"]) == 6
    assert "requires its exact origin" in capsys.readouterr().err


def test_foreground_cli_read_revoke_and_restart_over_real_unix_socket(tmp_path, socket_path):
    _seed(tmp_path)
    bind_source(tmp_path)
    store = OwnerAccess.initialize(tmp_path)
    # Shape grounded in an installed native WhoIs capture; every value here is
    # synthetic. No real daemon, proxy configuration or external HTTPS is used.
    identity = {"Node": {"User": 1234, "Addresses": ["100.64.0.42/32"]},
                "UserProfile": {"ID": 1234, "LoginName": "example@example.test"}, "CapMap": {}}
    binary = tmp_path / "synthetic-tailscale"
    binary.write_text("#!/bin/sh\ncase \"$1 $2\" in\n"
        "'debug prefs') printf '%s\\n' '{\"ControlURL\":\"https://controlplane.tailscale.com\"}';;\n"
        "'whois --json') printf '%s\\n' '" + json.dumps(identity) + "';;\n*) exit 1;;\nesac\n")
    binary.chmod(0o700)
    principal = PrincipalRef("tailscale:controlplane.tailscale.com", "1234")
    grant = pair(store, principal)
    session = connect(store, grant)
    host = {"Host": HOST.removeprefix("https://")}
    signed = {**session_headers(session.token), **host}
    summary = "/api/owner/connected/read/summary"
    serving = dict(origin=HOST, workspace=(ISSUER, ORIGIN))
    with running_server(tmp_path, socket_path, binary, **serving):
        assert request(socket_path, "/owner", headers=host)[0] == 200
        assert request(socket_path, summary, headers={**host, "Origin": ORIGIN})[0] == 403
        assert request(socket_path, summary, headers=signed)[0] == 200
        assert request(socket_path, summary, headers={**signed, "X-Forwarded-For": "192.0.2.11"})[0] == 403
        assert request(socket_path, summary, headers={**signed, "Tailscale-Funnel-Request": "?1"})[0] == 403
    with running_server(tmp_path, socket_path, binary, **serving):
        assert request(socket_path, summary, headers=signed)[0] == 200
        store.revoke_owner(expected_revision=grant.revision)
        assert request(socket_path, summary, headers=signed)[0] == 403


@pytest.mark.parametrize("problem", ["binary", "origin", "existing-socket", "parent"])
def test_cli_configuration_failure_has_specific_local_remediation(tmp_path, socket_path, capsys, problem):
    _seed(tmp_path)
    bind_source(tmp_path)
    OwnerAccess.initialize(tmp_path)
    binary = sys.executable
    origin = "https://plane.example.test"
    expected = ""
    if problem == "binary":
        binary = str(tmp_path / "missing")
        expected = "absolute configured native Tailscale executable"
    elif problem == "origin":
        origin = "http://plane.example.test"
        expected = "canonical external HTTPS origin"
    elif problem == "existing-socket":
        socket_path.write_text("retained")
        expected = "socket path exists"
    else:
        socket_path.parent.chmod(0o755)
        expected = "owner-only directory"
    assert main(["--root", str(tmp_path), "host", "owner", "serve", "--origin", origin,
                 "--tailscale", binary, "--socket", str(socket_path)]) == 6
    error = capsys.readouterr().err
    assert expected in error
    assert "owner authority is unavailable" not in error and "Traceback" not in error


def test_cli_runtime_oserror_is_not_mislabeled_as_socket_open(tmp_path, monkeypatch, capsys):
    from claudlobby.plane import owner_server
    def failed(*a, **k):
        raise OSError("private runtime diagnostic")
    monkeypatch.setattr(owner_server, "serve", failed)
    assert main(["--root", str(tmp_path), "host", "owner", "serve",
                 "--origin", "https://plane.example.test", "--tailscale", sys.executable]) == 6
    error = capsys.readouterr().err
    assert "owner server failed" in error
    assert "open its configured private socket" not in error and "private runtime diagnostic" not in error


def test_actual_uvicorn_lifespan_failure_exits_unavailable_and_cleans_owned_socket(tmp_path, socket_path):
    """Real uvicorn failure; synthetic app startup, no Tailscale command or ingress."""
    _seed(tmp_path)
    bind_source(tmp_path)
    OwnerAccess.initialize(tmp_path)
    program = r"""
from contextlib import asynccontextmanager
from pathlib import Path
import sys
from starlette.applications import Starlette
from claudlobby.plane import owner_browser
from claudlobby.__main__ import main
@asynccontextmanager
async def failed_startup(app):
    raise RuntimeError("synthetic sampler startup failure")
    yield
owner_browser.create_owner_browser_app = lambda *a, **k: Starlette(lifespan=failed_startup)
raise SystemExit(main(["--root", sys.argv[1], "host", "owner", "serve", "--socket", sys.argv[2],
    "--origin", "https://plane.example.test", "--tailscale", sys.executable]))
"""
    result = subprocess.run([sys.executable, "-c", program, str(tmp_path), str(socket_path)],
        env=constructed_env(), capture_output=True, text=True, timeout=15)
    assert result.returncode == 6, result.stdout + result.stderr
    assert "owner server startup failed" in result.stderr
    assert "Owner server stopped" not in result.stdout + result.stderr
    assert not socket_path.exists()


def test_server_run_returning_without_startup_is_not_a_clean_stop(tmp_path, socket_path, monkeypatch, capsys):
    import uvicorn
    _seed(tmp_path)
    bind_source(tmp_path)
    OwnerAccess.initialize(tmp_path)
    monkeypatch.setattr(uvicorn.Server, "run", lambda *a, **k: None)
    assert main(["--root", str(tmp_path), "host", "owner", "serve", "--socket", str(socket_path),
        "--origin", "https://plane.example.test", "--tailscale", sys.executable]) == 6
    output = capsys.readouterr()
    assert "startup failed" in output.err and "Owner server stopped" not in output.out
    assert not socket_path.exists()


def test_private_listener_recovers_after_real_sigkill_and_excludes_second_owner(socket_path):
    code = ("from pathlib import Path; import sys,time; "
            "from claudlobby.plane.owner_server import private_listener\n"
            "with private_listener(Path(sys.argv[1])):\n"
            " print('ready',flush=True)\n"
            " time.sleep(60)\n")
    process = subprocess.Popen([sys.executable, "-c", code, str(socket_path)],
        env=constructed_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert select.select([process.stdout], [], [], 10)[0], "listener did not become ready"
        assert process.stdout.readline().strip() == "ready"
        process.kill()
        process.wait(timeout=5)
        assert socket_path.exists()
        with private_listener(socket_path) as listener:
            with pytest.raises(OwnerServerConfigurationError, match="running server"):
                with private_listener(socket_path):
                    pytest.fail("second owner acquired a live listener")
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(str(socket_path))
                peer, _ = listener.accept()
                peer.close()
        assert not socket_path.exists()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        process.stdout.close()
        process.stderr.close()


def test_private_listener_preserves_unrecorded_dead_and_recorded_live_sockets(socket_path):
    lease = socket_path.with_name(socket_path.name + ".lock")
    # Legacy/unrecorded listeners are never ours to reclaim, even when dead.
    with socket.socket(socket.AF_UNIX) as other:
        other.bind(str(socket_path))
        socket_path.chmod(0o600)
        other.listen(1)
        stamp = socket_path.stat()
        parent = socket_path.parent.stat()
        with pytest.raises(OwnerServerConfigurationError, match="path exists"):
            with private_listener(socket_path):
                pytest.fail("replaced an unrecorded listener")
        # A matching record is insufficient when the kernel still has a listener.
        lease.write_text(json.dumps({"version": 1, "parent": [parent.st_dev, parent.st_ino],
                                     "socket": [stamp.st_dev, stamp.st_ino]}))
        with pytest.raises(OwnerServerConfigurationError, match="running server"):
            with private_listener(socket_path):
                pytest.fail("replaced a live listener")
    lease.write_text("")
    with pytest.raises(OwnerServerConfigurationError, match="path exists"):
        with private_listener(socket_path):
            pytest.fail("replaced an unrecorded dead socket")
    assert socket_path.stat().st_ino == stamp.st_ino


def test_private_listener_reclaims_its_dead_socket_after_a_reboot_renumbers_the_volume(socket_path):
    # macOS assigns a volume's st_dev when it mounts, so after a reboot a recorded dead socket keeps its
    # inodes but not its device number (#3488). The inodes still name it; an inode the record does not
    # name is still refused.
    lease = socket_path.with_name(socket_path.name + ".lock")
    with socket.socket(socket.AF_UNIX) as dead:
        dead.bind(str(socket_path))
    socket_path.chmod(0o600)
    stamp, parent = socket_path.stat(), socket_path.parent.stat()

    def record(socket_inode):
        lease.write_text(json.dumps({"version": 1, "parent": [parent.st_dev + 1, parent.st_ino],
                                     "socket": [stamp.st_dev + 1, socket_inode]}))
        lease.chmod(0o600)

    record(stamp.st_ino + 1)
    with pytest.raises(OwnerServerConfigurationError, match="path exists"):
        with private_listener(socket_path):
            pytest.fail("reclaimed a socket the record does not name")
    assert socket_path.stat().st_ino == stamp.st_ino
    record(stamp.st_ino)
    with private_listener(socket_path) as listener:
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(socket_path))
            listener.accept()[0].close()
    assert not socket_path.exists()


def test_private_listener_refuses_invalid_or_shared_lock_record(socket_path):
    lease = socket_path.with_name(socket_path.name + ".lock")
    lease.write_text('{"version":1,"version":1,"parent":[1,2],"socket":[3,4]}')
    lease.chmod(0o600)
    with pytest.raises(OwnerServerConfigurationError, match="record is invalid"):
        with private_listener(socket_path):
            pytest.fail("accepted corrupt ownership record")
    lease.write_text("")
    os.link(lease, lease.with_name("foreign-lock"))
    with pytest.raises(OwnerServerConfigurationError, match="private regular file"):
        with private_listener(socket_path):
            pytest.fail("modified a shared file")
    assert not socket_path.exists()


def test_service_handover_refuses_live_foreground_without_changing_it(socket_path):
    from types import SimpleNamespace
    from claudlobby.activation_state import ActivationRefusal
    from claudlobby.plane.owner_service import preflight

    root = socket_path.parent
    unit = SimpleNamespace(argv=("/example/bin/python",), root=root, unit="example-plane-owner",
        command=("/example/bin/claudlobby", "--root", str(root), "host", "owner", "serve",
                 "--origin", "https://host.example.test", "--socket", str(socket_path)))
    starts = {"unit": (None, None, unit)}
    preflight(starts)
    assert not list(root.iterdir()), "preflight must not create sockets or lock files"
    with private_listener(socket_path):
        before = {p.name: p.stat().st_ino for p in root.iterdir()}
        with pytest.raises(ActivationRefusal, match="stop the foreground"):
            preflight(starts)
        # An already-managed unit is quiesced by the existing activation owner.
        preflight(starts, managed={(unit.unit, socket_path)})
        assert {p.name: p.stat().st_ino for p in root.iterdir()} == before
    preflight(starts)


@pytest.mark.parametrize("explicit_default", [False, True])
def test_fresh_server_socket_stays_outside_activation_storage(socket_path, monkeypatch, explicit_default):
    import uvicorn
    from claudlobby.plane.ids import ensure_host_uid
    from claudlobby.plane import owner_server
    root = socket_path.parent
    ensure_host_uid(root / "state")
    OwnerAccess.initialize(root).prepare_first_fleet()
    seen = []
    def stopped(server, *, sockets):
        server.started = True
        seen.append(Path(sockets[0].getsockname()))
    monkeypatch.setattr(uvicorn.Server, "run", stopped)
    owner_server.serve(root, origin="https://plane.example.test", tailscale_binary=Path(sys.executable),
                       socket_path=root / "state/owner/owner.sock" if explicit_default else None)
    assert seen == [root / "state/owner/owner.sock"]
    assert not seen[0].exists()
    assert {p.name for p in (root / "state/plane").iterdir()} == {"owner-access.db"}
    with pytest.raises(OwnerServerConfigurationError, match="existing owner-only directory"):
        owner_server.serve(root, origin="https://plane.example.test", tailscale_binary=Path(sys.executable),
                           socket_path=root / "custom/owner.sock")
    assert not (root / "custom").exists()
    with pytest.raises(OwnerServerConfigurationError, match="outside Plane"):
        owner_server.serve(root, origin="https://plane.example.test", tailscale_binary=Path(sys.executable),
                           socket_path=root / "state/plane/owner.sock")


def test_guided_owner_child_waits_for_real_unix_readiness_and_cleans_owned_socket(tmp_path, socket_path, capfd):
    from claudlobby.commands.host_owner_setup import _serving
    from claudlobby.plane.ids import ensure_host_uid
    ensure_host_uid(tmp_path / "state")
    OwnerAccess.initialize(tmp_path, before_first_fleet=True)
    command = [sys.executable, "-m", "claudlobby", "--root", str(tmp_path), "host", "owner", "serve",
        "--socket", str(socket_path), "--origin", "https://plane.example.test", "--tailscale", sys.executable]
    with _serving(command, socket_path, "https://plane.example.test") as child:
        assert child.poll() is None
        assert request(socket_path, "/owner")[0] == 200
    assert child.poll() is not None and not socket_path.exists()
    from claudlobby.command_result import CommandFailure
    failed = command + ["--workspace-issuer", "https://accounts.example.test", "--workspace-origin", "https://browser.example.test"]
    with pytest.raises(CommandFailure, match="did not become ready"):
        with _serving(failed, socket_path, "https://plane.example.test"):
            pytest.fail("uninitialized workspace server was admitted")
    assert "workspace bootstrap authority unavailable" in capfd.readouterr().err
    assert not socket_path.exists()


def test_fresh_pairing_precursor_uses_real_unix_server_and_native_verifier(tmp_path, socket_path):
    from claudlobby.plane.ids import ensure_host_uid
    ensure_host_uid(tmp_path / "state")
    access = OwnerAccess.initialize(tmp_path, before_first_fleet=True)
    identity = {"Node": {"User": 1234, "Addresses": ["192.0.2.10/32"]}, "UserProfile": {"ID": 1234}}
    binary = tmp_path / "synthetic-tailscale"
    binary.write_text("#!/bin/sh\ncase \"$1 $2\" in\n"
        "'debug prefs') printf '%s\\n' '{\"ControlURL\":\"https://controlplane.tailscale.com\"}';;\n"
        "'whois --json') printf '%s\\n' '" + json.dumps(identity) + "';;\n*) exit 1;;\nesac\n")
    binary.chmod(0o700)
    with running_server(tmp_path, socket_path, binary, pairing_origin="https://browser.example.test"):
        status, headers, body = request(socket_path, "/api/owner/bootstrap/pair", action=True,
            headers={"Origin": "https://browser.example.test", "X-Forwarded-For": "192.0.2.10"})
        assert status == 202, body
        challenge = json.loads(body)
        assert challenge["principal"] == {"namespace": "tailscale:controlplane.tailscale.com", "subject": "1234"}
        assert "Set-Cookie" not in headers
        assert request(socket_path, "/api/owner/bootstrap/pair", action=True,
            headers={"Origin": "https://browser.example.test", "X-Forwarded-For": "192.0.2.11"})[0] == 403
    assert access.current_grant() is None
    with access._connection() as conn:
        assert conn.execute("SELECT count(*) FROM challenges").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'workspace_%'").fetchone()


@pytest.mark.parametrize("typed", [False, True])
def test_guided_owner_shutdown_drains_started_workspace_work_without_kill_deadline(tmp_path, socket_path, monkeypatch, typed):
    import threading
    from contextlib import nullcontext
    from claudlobby.commands.host_owner_setup import _serving
    from claudlobby.commands.owner_stdio import StdioRefused
    from claudlobby.plane.ids import ensure_host_uid
    ensure_host_uid(tmp_path / "state")
    access = OwnerAccess.initialize(tmp_path, before_first_fleet=True)
    principal = PrincipalRef("tailscale:controlplane.tailscale.com", "1234")
    pair = access.begin_pairing(principal)
    owner = access.confirm_pairing(pair.token, expected_principal=principal)
    access.workspace().initialize(expected_owner=owner)
    # Exercise the real consumer's started synchronous-work drain, with a
    # private file effect in place of activation. No native work is launched.
    script = r'''
import sys, time
from pathlib import Path
from claudlobby.plane import owner_browser, owner_server
root, path = map(Path, sys.argv[1:3])
original = owner_browser.create_owner_browser_app
def app(*args, **kwargs):
    browser = original(*args, **kwargs)
    def held():
        (root / "started").touch()
        deadline = time.monotonic() + 30
        while not (root / "release").exists():
            if time.monotonic() > deadline:
                raise RuntimeError("test work was not released")
            time.sleep(0.01)
        (root / "finished").touch()
    async def perform(scope, receive):
        await browser.workspace_bootstrap._blocking(held)
        return {"state": "complete"}, 202
    browser.workspace_bootstrap._perform = perform
    return browser
owner_browser.create_owner_browser_app = app
owner_server.serve(root, origin="https://plane.example.test", tailscale_binary=Path(sys.executable),
    socket_path=path, workspace_issuer="https://accounts.example.test",
    workspace_origin="https://browser.example.test",
    **({"parent_liveness_fd": int(sys.argv[-1])} if "--_parent-liveness-fd" in sys.argv else {}))
'''
    command = [sys.executable, "-c", script, str(tmp_path), str(socket_path)]
    answers = []
    def work():
        answers.append(request(socket_path, "/api/owner/workspace/challenge", action=True,
            headers={"Origin": "https://browser.example.test"})[0])
    child = None
    request_thread = None
    original_wait = None
    try:
        from types import SimpleNamespace
        typed_options = {"consent": SimpleNamespace(check_cancel=lambda: None)} if typed else {}
        outcome = pytest.raises(StdioRefused, match="interrupted_unknown") if typed else nullcontext()
        with outcome, _serving(command, socket_path, "https://plane.example.test", **typed_options) as child:
            original_wait = child.wait
            assert os.getpgid(child.pid) == child.pid  # Terminal Ctrl-C cannot signal it directly.
            request_thread = threading.Thread(target=work)
            request_thread.start()
            deadline = time.monotonic() + 10
            while not (tmp_path / "started").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert (tmp_path / "started").exists()
            waits = []
            def drain(*args, **kwargs):
                assert not args and not kwargs, "admitted work must have no kill deadline"
                waits.append(True)
                if len(waits) == 1:
                    raise KeyboardInterrupt  # A repeated operator Ctrl-C cannot abandon drainage.
                (tmp_path / "release").touch()
                return original_wait()
            monkeypatch.setattr(child, "wait", drain)
        assert len(waits) == 2 and child.returncode == 0
        assert (tmp_path / "finished").exists() and not socket_path.exists()
    finally:
        (tmp_path / "release").touch()
        if child is not None and child.poll() is None:
            child.terminate()
            original_wait(timeout=10)
        if request_thread is not None:
            request_thread.join(timeout=10)
    assert answers and answers[0] in (202, 503)


# A guarded reopen's own orphan: the typed browser guide serving Preview and Launch holds a private record,
# and a reopen of the same approval asks it to stop by naming that record's token.
def test_setup_guide_record_names_its_guide_only_while_held(socket_path):
    from claudlobby.plane.owner_server import guide_record, guide_stop_requested, held_guide, request_guide_stop
    record = socket_path.with_name(socket_path.name + ".guide")
    assert held_guide(socket_path) is None
    with guide_record(socket_path, "generation-1") as token:
        assert held_guide(socket_path) == ("generation-1", token)
        assert stat.S_IMODE(record.lstat().st_mode) == 0o600
        with pytest.raises(OwnerServerConfigurationError):
            with guide_record(socket_path, "generation-2"):
                pytest.fail("a second guide held the record")
        assert not guide_stop_requested(socket_path, token)
        request_guide_stop(socket_path, "another guide's token")
        assert not guide_stop_requested(socket_path, token), "a stop names exactly one guide"
        request_guide_stop(socket_path, token)
        assert guide_stop_requested(socket_path, token)
        record.chmod(0o644)
        assert held_guide(socket_path) is None, "a record that is not private names nobody"
        record.chmod(0o600)
    assert record.exists() and held_guide(socket_path) is None, "a record nobody holds names nobody"
    with guide_record(socket_path, "generation-1") as again:
        assert again != token and not guide_stop_requested(socket_path, again), "an old request never stops a later guide"


def test_setup_guide_record_held_by_a_real_process_ends_with_it(socket_path):
    from claudlobby.plane.owner_server import check_listener_available, held_guide, request_guide_stop
    code = ("from pathlib import Path; import sys,time\n"
            "from claudlobby.plane.owner_server import private_listener, guide_record, guide_stop_requested\n"
            "path = Path(sys.argv[1])\n"
            "with private_listener(path), guide_record(path, sys.argv[2]) as token:\n"
            " print(token, flush=True)\n"
            " while not guide_stop_requested(path, token): time.sleep(0.05)\n")
    for ending in ("asked", "killed"):
        process = subprocess.Popen([sys.executable, "-c", code, str(socket_path), "generation-1"],
            env=constructed_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            assert select.select([process.stdout], [], [], 10)[0], "the guide did not start serving"
            token = process.stdout.readline().strip()
            assert held_guide(socket_path) == ("generation-1", token)
            with pytest.raises(OwnerServerConfigurationError, match="running server"):
                check_listener_available(socket_path)
            if ending == "asked":
                request_guide_stop(socket_path, token)
                assert process.wait(timeout=10) == 0
            else:
                process.kill()
                process.wait(timeout=5)
            assert held_guide(socket_path) is None, ending
            check_listener_available(socket_path)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()
