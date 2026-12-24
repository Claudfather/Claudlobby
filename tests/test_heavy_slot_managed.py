"""Managed Chromium startup and CDP relay with loopback fixtures."""

import asyncio
import ctypes.util
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import pytest

from tests.conftest import constructed_env, load_lib_module
from tests.test_heavy_slot_render import EX_REFUSED, EX_STOPPED, WRAPPER, _last_line, _record
from tests.test_heavy_slot_render import pages, rs, stub_chromium, user_scope  # noqa: F401

managed = load_lib_module("heavy-slot-managed")

# A busy runner can be slow to start the browser; no other refusal gets a second try.
SLOW_BROWSER = ("heavy-slot: NOT RUN: the render could not start: "
                "Chromium did not open its private DevTools endpoint in time")


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_socket_backed_output_refuses_the_script_before_launch(stream):
    code = """
import runpy
import sys

managed = runpy.run_path(sys.argv[1])
try:
    managed["run_managed"]([], [], "about:blank", None, None, None)
except managed["ManagedRenderError"] as exc:
    print(exc, file=sys.stderr if sys.argv[2] == "stdout" else sys.stdout)
    raise SystemExit(80)
"""
    bound, peer = socket.socketpair()
    with bound, peer:
        output = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, stream: bound}
        result = subprocess.run(
            [sys.executable, "-I", "-c", code, managed.__file__, stream], **output,
            env=constructed_env(), text=True, timeout=5,
        )
    diagnostic = result.stderr if stream == "stdout" else result.stdout
    assert result.returncode == EX_REFUSED, diagnostic
    assert f"require a pipe, terminal or file for {stream}" in diagnostic


FAKE_CHROMIUM = """\
import pathlib, socket, sys

profile = pathlib.Path(next(arg.split('=', 1)[1] for arg in sys.argv
                            if arg.startswith('--user-data-dir=')))
with socket.socket() as listener:
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    port = listener.getsockname()[1]
    (profile / 'DevToolsActivePort').write_text(f'{port}\\n/devtools/browser/abcd\\n')
    with listener.accept()[0] as client:
        request = client.makefile('rb')
        if request.readline() == b'GET /devtools/browser/abcd HTTP/1.1\\r\\n':
            client.sendall(b'HTTP/1.1 101 Switching Protocols\\r\\n\\r\\n')
"""

CDP_CLIENT = """\
import os, socket, urllib.parse

endpoint = urllib.parse.urlsplit(os.environ['HEAVY_SLOT_CDP_ENDPOINT'])
assert endpoint.scheme == 'ws' and endpoint.hostname == '127.0.0.1'
assert os.environ['HEAVY_SLOT_PAGE'] == 'about:blank'
with socket.create_connection((endpoint.hostname, endpoint.port), timeout=3) as client:
    client.sendall(f'GET {endpoint.path} HTTP/1.1\\r\\nUpgrade: websocket\\r\\n\\r\\n'.encode())
    assert client.makefile('rb').readline() == b'HTTP/1.1 101 Switching Protocols\\r\\n'
raise SystemExit(23)
"""

NODE_WEBSOCKET = "globalThis.WebSocket ?? require('undici').WebSocket"
REAL_CDP_CLIENT = """\
const assert = require('node:assert/strict');
const WebSocket = NODE_WEBSOCKET;
const socket = new WebSocket(process.env.HEAVY_SLOT_CDP_ENDPOINT);
const pending = new Map();
let nextId = 0;

function command(method, params, sessionId) {
    const id = ++nextId;
    return new Promise((resolve, reject) => {
        pending.set(id, { resolve, reject });
        socket.send(JSON.stringify({ id, method, params, sessionId }));
    });
}

socket.addEventListener('message', ({ data }) => {
    const { id, result, error } = JSON.parse(data);
    if (!pending.has(id)) return;
    const { resolve, reject } = pending.get(id);
    pending.delete(id);
    if (error) reject(new Error(error.message));
    else resolve(result);
});

async function render() {
    await new Promise((resolve, reject) => {
        socket.addEventListener('open', resolve, { once: true });
        socket.addEventListener('error', reject, { once: true });
    });
    const { targetId } = await command('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await command('Target.attachToTarget', { targetId, flatten: true });
    const page = await command('Page.navigate', { url: process.env.HEAVY_SLOT_PAGE }, sessionId);
    assert.equal(page.errorText, undefined);
    await command('Page.navigate', { url: process.argv[2] }, sessionId);
}

render().catch(error => {
    console.error(error);
    process.exitCode = 1;
}).finally(() => socket.close());
""".replace("NODE_WEBSOCKET", NODE_WEBSOCKET)


@pytest.mark.parametrize(("status", "connected"), [
    (b"101 Switching Protocols", True),
    (b"200 OK", False),
    (b"1010 Unexpected", False),
])
def test_only_a_websocket_upgrade_counts_as_a_cdp_connection(status, connected):
    async def exchange():
        upgraded = asyncio.Event()
        request = b"GET /devtools/browser/test HTTP/1.1\r\nUpgrade: websocket\r\n\r\n"
        response = b"HTTP/1.1 " + status + b"\r\nConnection: upgrade\r\n\r\n"

        async def upstream(reader, writer):
            try:
                assert await reader.readexactly(len(request)) == request
                writer.write(response[:10])
                await writer.drain()
                # Wait until the client reads the fragment before completing the status line.
                assert await reader.readexactly(1) == b"!"
                writer.write(response[10:])
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(upstream, "127.0.0.1", 0) as cdp:
            relay = managed.Relay(cdp.sockets[0].getsockname(), upgraded)
            async with await asyncio.start_server(relay.forward, "127.0.0.1", 0) as listener:
                reader, writer = await asyncio.open_connection(*listener.sockets[0].getsockname())
                try:
                    writer.write(request)
                    assert await reader.readexactly(10) == response[:10]
                    assert not upgraded.is_set()
                    writer.write(b"!")
                    assert await reader.readexactly(len(response) - 10) == response[10:]
                    assert upgraded.is_set() is connected
                    assert await reader.read() == b""
                finally:
                    writer.close()
                    await writer.wait_closed()

    asyncio.run(asyncio.wait_for(exchange(), timeout=5))


@pytest.mark.parametrize("connect", [True, False], ids=["connected", "never-connected"])
def test_adapter_requires_a_connection_to_the_trusted_endpoint(tmp_path, monkeypatch, connect):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("HEAVY_SLOT_CDP_ENDPOINT", "ws://127.0.0.1:1/caller-provided")
    monkeypatch.setenv("HEAVY_SLOT_PAGE", "about:blank")
    messages = []
    control = SimpleNamespace(send=messages.append)

    async def run():
        return await asyncio.wait_for(managed._inside_run(
            control, [sys.executable, "-I", "-c", FAKE_CHROMIUM],
            [sys.executable, "-I", "-c", CDP_CLIENT if connect else "pass"],
        ), timeout=10)

    if connect:
        assert asyncio.run(run()) == 23
    else:
        with pytest.raises(managed.ManagedRenderError, match="did not connect"):
            asyncio.run(run())
    assert messages == [b"started"]


def test_a_browser_startup_failure_never_starts_the_script(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    marker = tmp_path / "script-ran"
    messages = []
    control = SimpleNamespace(send=messages.append)

    async def run():
        await asyncio.wait_for(managed._inside_run(
            control, [sys.executable, "-I", "-c", "raise SystemExit(3)"],
            [sys.executable, "-I", "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
        ), timeout=10)

    with pytest.raises(managed.ManagedRenderError, match="Chromium exited"):
        asyncio.run(run())
    assert messages == []
    assert not marker.exists()


@pytest.mark.parametrize("proxy_port", [31001, 31002], ids=["browser", "relay"])
def test_proxy_port_collision_refuses_before_start(tmp_path, monkeypatch, proxy_port):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    started = []

    async def launch(*argv, **kwargs):
        started.append(argv[0])
        return SimpleNamespace(returncode=0)

    async def browser_address(browser, profile):
        return 31001, "/devtools/browser/abcd"

    class RelayServer:
        sockets = [SimpleNamespace(getsockname=lambda: ("127.0.0.1", 31002))]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

    async def start_relay(*args):
        return RelayServer()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(asyncio, "start_server", start_relay)
    monkeypatch.setattr(managed, "_cdp_address", browser_address)
    with pytest.raises(managed.ManagedRenderError, match="ports overlap"):
        asyncio.run(managed._inside_run(None, ["browser"], ["script"], proxy_port=proxy_port))
    assert started == ["browser"]


def test_old_landlock_abi_is_refused(monkeypatch):
    class Syscall:
        def __call__(self, number, *args):
            assert number == 1
            return 3

    monkeypatch.setattr(managed.ctypes, "CDLL", lambda *args, **options: SimpleNamespace(syscall=Syscall()))
    lookup = {b"landlock_create_ruleset": 1, b"landlock_add_rule": 2, b"landlock_restrict_self": 3}
    with pytest.raises(managed.ManagedRenderError, match="Landlock network access control"):
        managed._restrict_cdp((31001, 31002), lookup.__getitem__)


def test_missing_bubblewrap_names_the_package_to_install(monkeypatch):
    monkeypatch.setattr(managed.shutil, "which", lambda *args, **options: None)
    with pytest.raises(managed.ManagedRenderError) as raised:
        managed._sandbox_argv(["/usr/bin/chromium"], ["python3"], "about:blank", None, None, "/x")
    assert str(raised.value) == (
        "managed script renders require bubblewrap (bwrap), which is not installed; "
        "install it with `sudo apt install bubblewrap`")


def _fake_bwrap(tmp_path, stderr, status):
    fake = tmp_path / "bwrap"
    fake.write_text(f"#!/bin/sh\necho '{stderr}' >&2\nexit {status}\n")
    fake.chmod(0o755)
    return fake


def _run_with_failing_bwrap(monkeypatch, fake):
    # The fake exits before connecting. A stream listener on macOS exercises
    # the same wait for child exit without requiring Linux packet sockets.
    if sys.platform == "darwin":
        monkeypatch.setattr(managed, "socket", SimpleNamespace(
            socket=socket.socket, AF_UNIX=socket.AF_UNIX, SOCK_SEQPACKET=socket.SOCK_STREAM))
    monkeypatch.setattr(managed, "_sandbox_argv", lambda *args: [str(fake)])
    monkeypatch.setattr(managed, "SYSTEM_PATH", "/usr/bin:/bin")
    return managed._run_managed(["/usr/bin/chromium"], ["python3"], "about:blank", None, None,
                                lambda pid: None)


@pytest.mark.parametrize(("stderr", "status", "refused"), [
    ("bwrap: setting up uid map: Permission denied", 1, True),
    ("bwrap: No permissions to creating new namespace, likely because the kernel does not allow "
     "non-privileged user namespaces.", 1, True),
    ("bwrap: No permissions to create a new namespace, likely because the kernel does not allow "
     "unprivileged user namespaces.", 1, True),
    ("bwrap: Creating new namespace failed: Operation not permitted", 1, True),
    ("bwrap: something else went wrong", 1, False),
    ("bwrap: setting up uid map: Permission denied", 0, False),
])
def test_bubblewrap_refusal_is_read_from_its_own_failure_output(monkeypatch, tmp_path, stderr, status, refused):
    fake = _fake_bwrap(tmp_path, stderr, status)
    monkeypatch.setattr(managed, "SYSTEM_PATH", "/usr/bin:/bin")
    assert managed._bwrap_refusal(str(fake)) is refused


@pytest.mark.parametrize("stderr", [
    "bwrap: setting up uid map: Permission denied",
    "bwrap: No permissions to creating new namespace, likely because the kernel does not allow "
    "non-privileged user namespaces.",
    "bwrap: Creating new namespace failed: Operation not permitted",
])
def test_installed_bubblewrap_refused_its_namespace_says_an_administrator_must_allow_it(
        monkeypatch, tmp_path, stderr):
    fake = _fake_bwrap(tmp_path, stderr, 1)
    with pytest.raises(managed.ManagedRenderError) as raised:
        asyncio.run(_run_with_failing_bwrap(monkeypatch, fake))
    assert str(raised.value) == (
        "bubblewrap is installed, but the system blocks the private user namespace it needs; "
        "an administrator must allow it for bwrap (see \"Managed script renders\" in "
        "documentation/fleet-yaml-schema.md)")


def test_other_bubblewrap_failures_keep_the_generic_message(monkeypatch, tmp_path):
    fake = _fake_bwrap(tmp_path, "bwrap: something else went wrong", 1)
    with pytest.raises(managed.ManagedRenderError, match="did not start a private script namespace"):
        asyncio.run(_run_with_failing_bwrap(monkeypatch, fake))


@pytest.mark.harness
def test_managed_script_reaches_only_its_declared_page_in_a_real_scope(rs, pages, user_scope):  # noqa: F811
    bwrap = shutil.which("bwrap", path=managed.SYSTEM_PATH)
    node = shutil.which("node", path=managed.SYSTEM_PATH)
    if not bwrap or not os.access("/usr/bin/chromium", os.X_OK):
        pytest.skip("managed render requires system bubblewrap and /usr/bin/chromium")
    if not ctypes.util.find_library("seccomp"):
        pytest.skip("managed render requires libseccomp")
    if not node:
        pytest.skip("real CDP client requires system Node with a WebSocket implementation")
    probe = subprocess.run([node, "-e", f"if (typeof ({NODE_WEBSOCKET}) !== 'function') process.exit(1)"],
                           env=rs.env, capture_output=True, text=True, timeout=10)
    if probe.returncode:
        pytest.skip("system Node has neither its own WebSocket implementation nor Undici")
    probe = subprocess.run([bwrap, "--unshare-user", "--unshare-net", "--ro-bind", "/usr", "/usr",
                            "--ro-bind-try", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
                            "--", "/usr/bin/true"],
                           env=rs.env, capture_output=True, text=True, timeout=10)
    if probe.returncode:
        pytest.skip(f"bubblewrap cannot create the private namespace: {probe.stderr.strip()}")

    # Both listeners are present in the same network namespace. This isolates
    # the kernel port filter from any routing restriction imposed by bwrap.
    check_filter = """
import errno
import runpy
import socket
import sys

managed = runpy.run_path(sys.argv[1])
with socket.socket() as allowed, socket.socket() as denied:
    for listener in (allowed, denied):
        listener.bind(("127.0.0.1", 0))
        listener.listen()
    try:
        managed["_restrict_caller"]((allowed.getsockname()[1],))
    except managed["ManagedRenderError"] as exc:
        if "require Landlock network access control" in str(exc):
            raise SystemExit(77)
        raise
    with socket.create_connection(allowed.getsockname(), timeout=3):
        pass
    try:
        socket.create_connection(denied.getsockname(), timeout=3)
    except PermissionError as exc:
        assert exc.errno == errno.EACCES
    else:
        raise AssertionError("outside TCP port is permitted")
    try:
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except PermissionError as exc:
        assert exc.errno == errno.EPERM
    else:
        raise AssertionError("datagram sockets are permitted")
"""
    probe = subprocess.run([sys.executable, "-I", "-c", check_filter, managed.__file__],
                           env=rs.env, capture_output=True, text=True, timeout=10)
    if probe.returncode == 77:
        pytest.skip("managed render requires Landlock network access control (ABI 4)")
    assert probe.returncode == 0, probe.stderr

    project = rs.tmp / "project"
    project.mkdir()
    client = project / "render.cjs"
    client.write_text(REAL_CDP_CLIENT)
    (page_port, denied_port), (page_server, denied_server) = pages
    page = f"http://127.0.0.1:{page_port}/declared"
    denied = f"http://127.0.0.1:{denied_port}/undeclared"

    def render(*args):
        return subprocess.run([str(WRAPPER), "run", "--profile", "render", *args],
                              cwd=project, env=rs.env, capture_output=True, text=True, timeout=60)

    def start(*args):
        """A render that starts the browser: try once more when it was only slow to."""
        result = render(*args)
        if result.returncode == EX_REFUSED and _last_line(result.stderr) == SLOW_BROWSER:
            result = render(*args)
        return result

    (rs.state / "require-script-page").touch()
    legacy_marker = project / "legacy-ran"
    refused = render("--", "/usr/bin/touch", str(legacy_marker))
    assert refused.returncode == EX_REFUSED and "--page" in refused.stderr, refused.stderr
    assert not legacy_marker.exists()

    connected = start("--page", page, "--", node, client.name, denied)
    if connected.returncode == EX_REFUSED and "No usable sandbox!" in connected.stderr:
        # Distinguish an independently unusable host sandbox from a regression in
        # the managed launcher. Run stock Chromium in a separate offline namespace,
        # with its own profile and the keeper's no-new-privileges condition.
        control = ["setpriv", "--no-new-privs", bwrap, "--die-with-parent", "--unshare-user",
                   "--unshare-net", "--unshare-pid", "--new-session", "--clearenv",
                   "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/dev/shm", "--tmpfs", "/tmp",
                   "--dir", "/tmp/home", "--chdir", "/tmp", "--setenv", "HOME", "/tmp/home",
                   "--setenv", "PATH", "/usr/bin:/bin"]
        for path in ("/usr", "/bin", "/lib", "/lib64", "/opt/google/chrome", "/etc/fonts",
                     "/etc/chromium", "/etc/chromium.d"):
            control.extend(["--ro-bind-try", path, path])
        control.extend(["--", "/usr/bin/chromium", "--headless", "--dump-dom",
                        "--user-data-dir=/tmp/profile", "about:blank"])
        baseline = subprocess.run(control, env=rs.env, capture_output=True, text=True, timeout=30)
        assert baseline.returncode != 0 and "No usable sandbox!" in baseline.stderr, (
            f"standalone Chromium did not confirm the same restriction: {baseline.stderr}")
        record = _record(rs)
        assert (record["state"], record["ended"], record["exit"]) == ("released", "not-started", EX_REFUSED)
        assert record["stop"]["line"] == "reach"
        assert page_server.seen == [] and denied_server.seen == []
        pytest.skip("stock Chromium cannot sandbox here; the wrapper's pre-start refusal was verified")
    assert connected.returncode == 0, connected.stderr
    assert "/declared" in page_server.seen
    assert denied_server.seen == []
    assert any(row.startswith(f"http://127.0.0.1:{denied_port} (") for row in _record(rs)["refused"])

    marker = project / "without-cdp"
    stopped = start("--page", "about:blank", "--", "/usr/bin/touch", str(marker))
    assert stopped.returncode == EX_STOPPED and marker.exists(), stopped.stderr
    assert _record(rs)["stop"]["line"] == "reach"
