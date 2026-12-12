"""A page render's proxy: `heavy-slot.py _proxy`, spoken to from raw sockets.

The render profile points a page render's browser at a proxy its runner starts for
the run. These tests start that proxy as the runner does (a socket listening on the
loopback address, a report pipe and a control pipe, this process as its runner),
with its origins on small servers of their own, and speak to it as a browser does:
CONNECT for a tunnel, an absolute-form request for plain http. No browser and no
scope is started here.
"""

from __future__ import annotations

import json
import os
import select
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.conftest import load_lib_module

REPO = Path(__file__).resolve().parent.parent
WRAPPER = REPO / "claudlobby/_runtime_scripts" / "heavy-slot.py"
LINUX = sys.platform.startswith("linux")

needs_linux = pytest.mark.skipif(not LINUX, reason="it reads /proc, or the kernel's "
                                 "parent-death signal or address-space cap: Linux only")


class _Page(BaseHTTPRequestHandler):
    """Answers every GET with the port it serves on, and keeps what it was sent."""

    def do_GET(self):  # noqa: N802 (the handler's own name)
        self.server.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        body = f"port {self.server.server_address[1]}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture()
def pages():
    """Two page servers on the loopback address: an origin and another port of its host."""
    servers = []
    for _ in range(2):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Page)
        server.daemon_threads = True
        server.seen = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
    yield servers
    for server in servers:
        server.shutdown()
        server.server_close()


def _port(server) -> int:
    return server.server_address[1]


class _Proxy:
    """The proxy, started as its runner starts it."""

    def __init__(self, *origins: str, opts=(), env=None):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self.rd, wr = os.pipe()
        crd, self.ctl = os.pipe()
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(WRAPPER), "_proxy", str(self.sock.fileno()), str(wr),
             str(crd), str(os.getpid()), *opts, "--", *origins],
            pass_fds=(self.sock.fileno(), wr, crd), stdin=subprocess.DEVNULL,
            env=env or {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"})
        os.close(wr)
        os.close(crd)
        self.sock.close()
        self.lines: list = []
        self.buf = b""

    def said(self, timeout: float = 15.0) -> list:
        """Every report line so far, waiting up to `timeout` for one more."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not select.select([self.rd], [], [], max(0.0, deadline - time.monotonic()))[0]:
                break
            chunk = os.read(self.rd, 65536)
            if not chunk:
                break
            self.buf += chunk
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                self.lines.append(json.loads(line))
            if self.lines:
                break
        return self.lines

    def ready(self) -> dict:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            for msg in self.said(1.0):
                if "ready" in msg or "error" in msg:
                    return msg
        raise AssertionError("the proxy said nothing")

    def end(self) -> dict:
        """Close the control pipe, as the runner does at its end; the proxy's counts."""
        os.close(self.ctl)
        self.ctl = None
        assert self.proc.wait(timeout=20) == 0
        while self.said(1.0) and not any("end" in m for m in self.lines):
            pass
        (end,) = [m["end"] for m in self.lines if "end" in m]
        return end

    def close(self) -> None:
        if self.ctl is not None:
            os.close(self.ctl)
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=20)
        os.close(self.rd)


@pytest.fixture()
def start():
    started = []

    def go(*origins, opts=(), env=None):
        p = _Proxy(*origins, opts=opts, env=env)
        started.append(p)
        return p

    yield go
    for p in started:
        p.close()


def _exchange(port: int, data: bytes, timeout: float = 15.0) -> bytes:
    """Send `data` on one connection to the proxy, and read until it closes."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.sendall(data)
        got = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return got
            got += chunk


def _get(proxy_port: int, url: str, extra: str = "") -> bytes:
    return _exchange(proxy_port, f"GET {url} HTTP/1.1\r\nHost: x\r\n{extra}\r\n".encode())


def _status(answer: bytes) -> int:
    return int(answer.split(b" ", 2)[1])


def _tunnel(proxy_port: int, target: str):
    """A CONNECT: (the proxy's answer head, the open socket, the bytes past the head)."""
    s = socket.create_connection(("127.0.0.1", proxy_port), timeout=15)
    s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    got = b""
    while b"\r\n\r\n" not in got:
        chunk = s.recv(65536)
        if not chunk:
            break
        got += chunk
    head, _, rest = got.partition(b"\r\n\r\n")
    return head, s, rest


def _refused_lines(proxy) -> list:
    return [m["refused"] for m in proxy.lines if "refused" in m]


def test_a_page_s_origin_is_reached_and_another_port_of_its_host_is_refused(pages, start):
    page, other = pages
    proxy = start(f"http://127.0.0.1:{_port(page)}")
    assert "ready" in proxy.ready()
    answer = _get(proxy.port, f"http://127.0.0.1:{_port(page)}/p?q=1")
    assert _status(answer) == 200 and answer.endswith(f"port {_port(page)}".encode())
    refused = _get(proxy.port, f"http://127.0.0.1:{_port(other)}/")
    assert refused.startswith(b"HTTP/1.1 403 ") and refused.endswith(b"\r\n\r\n")
    assert b"Content-Length: 0" in refused
    assert other.seen == []
    end = proxy.end()
    assert end["reached"] == {f"http://127.0.0.1:{_port(page)}": 1}
    assert end["refused"] == {f"http://127.0.0.1:{_port(other)}": 1}
    assert _refused_lines(proxy) == [f"http://127.0.0.1:{_port(other)}"]
    hop = end["hop"]  # the proxy's own counters: an upstream's open, and the largest answer
    assert hop["connects"] == 1 and 0 <= hop["connect_ms_p95"] == hop["connect_ms_max"] < 10000
    assert hop["largest_bytes"] == len(answer) and hop["largest_mb_s"] >= 0


def test_a_tunnel_reaches_only_its_origin_s_host_and_port(pages, start):
    page, other = pages
    proxy = start(f"https://127.0.0.1:{_port(page)}")
    proxy.ready()
    head, s, rest = _tunnel(proxy.port, f"127.0.0.1:{_port(page)}")
    with s:
        assert head == b"HTTP/1.1 200 Connection established" and rest == b""
        s.sendall(b"GET /t HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        got = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            got += chunk
    assert got.endswith(f"port {_port(page)}".encode()) and page.seen[0][0] == "/t"
    head, s, _ = _tunnel(proxy.port, f"127.0.0.1:{_port(other)}")
    s.close()
    assert head.startswith(b"HTTP/1.1 403 ")
    # an https origin admits no plain http request
    assert _status(_get(proxy.port, f"http://127.0.0.1:{_port(page)}/")) == 403
    end = proxy.end()
    assert end["reached"] == {f"tunnel 127.0.0.1:{_port(page)}": 1}
    assert set(end["refused"]) == {f"tunnel 127.0.0.1:{_port(other)}",
                                   f"http://127.0.0.1:{_port(page)}"}
    assert other.seen == []


def test_a_request_goes_on_with_the_host_of_its_own_url_and_connection_close(pages, start):
    page, _ = pages
    proxy = start(f"http://127.0.0.1:{_port(page)}")
    proxy.ready()
    answer = _get(proxy.port, f"http://127.0.0.1:{_port(page)}/a/b?c=d",
                  "Proxy-Connection: keep-alive\r\nProxy-Authorization: Basic eDp5\r\n"
                  "Connection: keep-alive\r\nX-Kept: 1\r\n")
    assert _status(answer) == 200
    ((path, headers),) = page.seen
    assert path == "/a/b?c=d"
    assert headers["host"] == f"127.0.0.1:{_port(page)}" and headers["connection"] == "close"
    assert "proxy-connection" not in headers and "proxy-authorization" not in headers
    assert headers["x-kept"] == "1"
    proxy.end()


def test_a_second_request_on_a_connection_closes_it_and_another_origin_counts_refused(
        pages, start):
    page, other = pages
    proxy = start(f"http://127.0.0.1:{_port(page)}")
    proxy.ready()
    first = f"GET http://127.0.0.1:{_port(page)}/one HTTP/1.1\r\nHost: x\r\n\r\n"
    second = f"GET http://127.0.0.1:{_port(other)}/two HTTP/1.1\r\nHost: x\r\n\r\n"
    assert _exchange(proxy.port, (first + second).encode()) == b""
    assert other.seen == []
    end = proxy.end()
    assert end["refused"] == {f"http://127.0.0.1:{_port(other)}": 1}


@pytest.mark.parametrize("raw", [
    "GET / HTTP/1.1\r\nHost: x\r\n\r\n",  # origin form: no origin to judge
    "GET https://127.0.0.1:{p}/ HTTP/1.1\r\n\r\n",  # absolute form names plain http only
    "CONNECT 127.0.0.1:0 HTTP/1.1\r\n\r\n",
    "CONNECT 127.0.0.1:0{p} HTTP/1.1\r\n\r\n",  # a leading zero
    "CONNECT 127.0.0.1:99999 HTTP/1.1\r\n\r\n",
    "CONNECT 127.0.0.1 HTTP/1.1\r\n\r\n",  # no port
    "CONNECT 127.1:{p} HTTP/1.1\r\n\r\n",  # an address in a short form
    "CONNECT [::ffff:127.0.0.1]:{p} HTTP/1.1\r\n\r\n",  # an IPv4 address mapped to IPv6
    "CONNECT [127.0.0.1]:{p} HTTP/1.1\r\n\r\n",  # brackets around IPv4
    "CONNECT ::1:{p} HTTP/1.1\r\n\r\n",  # IPv6 without its brackets
    "CONNECT localhost.:{p} HTTP/1.1\r\n\r\n",  # a trailing dot
    "CONNECT under_score.example:443 HTTP/1.1\r\n\r\n",
    "GET http://user@127.0.0.1:{p}/ HTTP/1.1\r\n\r\n",
    "GET http://127.0.0.1:{p}/ HTTP/2.0\r\n\r\n",
    "get http://127.0.0.1:{p}/ HTTP/1.1\r\n\r\n",
    "GET http://127.0.0.1:{p}/ HTTP/1.1\r\nBad Name: 1\r\n\r\n",
    "GET http://127.0.0.1:{p}/ HTTP/1.1\r\n folded: 1\r\n\r\n",
    "GET http://127.0.0.1:{p}/ HTTP/1.1\r\nX: a\x01b\r\n\r\n",
    "GET http://127.0.0.1:{p}/ HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n",
    "GET http://127.0.0.1:{p}/ HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n",
    "GET http://127.0.0.1:{p}/ HTTP/1.1\r\nContent-Length: -1\r\n\r\n",
    "GET http://127.0.0.1:{p}/\xe9 HTTP/1.1\r\n\r\n",
    "GET http://127.0.0.1:{p}/" + "a" * 9000 + " HTTP/1.1\r\n\r\n",
    "GET http://127.0.0.1:{p}/ HTTP/1.1\r\n" + "X: 1\r\n" * 101 + "\r\n",
])
def test_a_request_the_proxy_cannot_read_is_refused_and_never_named(pages, start, raw):
    page, _ = pages
    proxy = start(f"http://127.0.0.1:{_port(page)}", f"https://127.0.0.1:{_port(page)}",
                  "https://localhost:443")
    proxy.ready()
    answer = _exchange(proxy.port, raw.replace("{p}", str(_port(page))).encode("latin-1"))
    assert answer == b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    assert page.seen == []
    end = proxy.end()
    assert end["malformed"] == 1 and end["refused"] == {} and end["reached"] == {}
    assert _refused_lines(proxy) == []


def test_a_host_compares_as_the_browser_compares_it(pages, start):
    """A name is compared in lower case, as the browser writes it; a port is
    compared exactly, and a refused one is named as the proxy normalized it."""
    page, _ = pages
    proxy = start(f"http://localhost:{_port(page)}")
    assert proxy.ready()["ready"]["origins"] == [f"http://localhost:{_port(page)}"]
    assert _status(_get(proxy.port, f"http://LocalHost:{_port(page)}/")) == 200
    assert _status(_get(proxy.port, f"http://localhost:{_port(page) + 1}/")) == 403
    end = proxy.end()
    assert end["reached"] == {f"http://localhost:{_port(page)}": 1}
    assert end["refused"] == {f"http://localhost:{_port(page) + 1}": 1}


def test_a_connection_past_the_limit_is_answered_at_once_and_closed(pages, start):
    page, _ = pages
    proxy = start(f"http://127.0.0.1:{_port(page)}")
    proxy.ready()
    open_conns = [socket.create_connection(("127.0.0.1", proxy.port), timeout=15) for _ in range(64)]
    try:
        time.sleep(0.5)  # every one accepted before the next
        answer = _exchange(proxy.port, b"")
        assert answer.startswith(b"HTTP/1.1 503 ")
        # An already admitted client still receives its response.
        open_conns[0].sendall(f"GET http://127.0.0.1:{_port(page)}/ HTTP/1.1\r\n\r\n".encode())
        with open_conns[0].makefile("rb") as response:
            assert response.readline(1024) == b"HTTP/1.0 200 OK\r\n"
    finally:
        for s in open_conns:
            s.close()
    end = proxy.end()
    assert end["over_cap"] == 1


def test_an_idle_connection_is_closed(pages, start):
    page, _ = pages
    proxy = start(f"http://127.0.0.1:{_port(page)}", opts=("--idle-s=1",))
    proxy.ready()
    began = time.monotonic()
    assert _exchange(proxy.port, b"GET http://127.0.0.1", timeout=20) == b""
    assert 0.9 <= time.monotonic() - began < 10
    proxy.end()


def test_an_active_connection_is_closed_at_its_lifetime_bound(pages, start):
    page, _ = pages
    proxy = start(f"http://127.0.0.1:{_port(page)}", opts=("--total-s=1", "--idle-s=30"))
    assert "ready" in proxy.ready()
    began = time.monotonic()
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as client:
        client.sendall(f"GET http://127.0.0.1:{_port(page)}/".encode())
        # Keep extending the request path. Only the lifetime can expire while
        # bytes are arriving and the request is still too short to reject.
        try:
            while not select.select([client], [], [], 0.1)[0]:
                assert time.monotonic() - began < 8, "active connection outlived --total-s"
                client.sendall(b"a")
            assert client.recv(1) == b""
        except (BrokenPipeError, ConnectionResetError):
            pass  # The peer closed while the client was sending or reading.
    assert 0.9 <= time.monotonic() - began < 8
    assert not page.seen
    proxy.end()


def test_a_host_that_cannot_be_looked_up_ends_the_proxy_before_it_is_ready(start):
    proxy = start("https://nonexistent-host.invalid:443")
    msg = proxy.ready()
    assert "nonexistent-host.invalid could not be looked up" in msg["error"], msg
    assert proxy.proc.wait(timeout=20) == 3


def test_the_proxy_ends_when_its_control_pipe_closes_and_reports_its_counts(pages, start):
    page, _ = pages
    proxy = start(f"http://127.0.0.1:{_port(page)}")
    ready = proxy.ready()["ready"]
    assert ready["addresses"] == {f"127.0.0.1:{_port(page)}": ["127.0.0.1"]}
    end = proxy.end()
    assert end == {"reached": {}, "refused": {}, "failed": {}, "refused_more": 0,
                   "malformed": 0, "over_cap": 0,
                   "hop": {"connects": 0, "connect_ms_p95": None, "connect_ms_max": None,
                           "largest_bytes": 0, "largest_mb_s": None}}


def test_an_admitted_origin_nobody_serves_is_answered_502(start):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens there now
    proxy = start(f"http://127.0.0.1:{port}")
    proxy.ready()
    assert _status(_get(proxy.port, f"http://127.0.0.1:{port}/")) == 502
    assert proxy.end()["failed"] == {f"http://127.0.0.1:{port}": 1}


@pytest.mark.parametrize("args", [[], ["1", "2"], ["1", "2", "3", "4", "--"],
                                  ["1", "2", "3", "4", "--", "ftp://example.com:21"],
                                  ["1", "2", "3", "4", "--idle-s=0", "--", "http://a.example:80"],
                                  ["1", "2", "3", "4", "--", "http://a.example"]])
def test_the_proxy_is_the_profile_s_own_step(args):
    r = subprocess.run([sys.executable, "-I", str(WRAPPER), "_proxy", *args],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "the render profile's own step" in r.stderr, r.stderr


@needs_linux
def test_the_proxy_ends_with_its_runner(pages, tmp_path):
    """Its runner killed outright: the proxy goes too, at once."""
    page, _ = pages
    runner = subprocess.Popen([sys.executable, "-c", f"""
import os, socket, subprocess, sys, time
s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(8)
rd, wr = os.pipe(); crd, cwr = os.pipe()
p = subprocess.Popen([sys.executable, "-I", {str(WRAPPER)!r}, "_proxy", str(s.fileno()), str(wr),
                      str(crd), str(os.getpid()), "--", "http://127.0.0.1:{_port(page)}"],
                     pass_fds=(s.fileno(), wr, crd))
os.read(rd, 65536)
print(p.pid, flush=True)
time.sleep(60)
"""], stdout=subprocess.PIPE, text=True)
    try:
        pid = int(runner.stdout.readline())
        assert Path(f"/proc/{pid}").exists()
        runner.kill()
        runner.wait(timeout=20)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                stat = Path(f"/proc/{pid}/stat").read_text()
            except OSError:
                break
            if stat[stat.rindex(")") + 2] in "ZX":
                break
            time.sleep(0.1)
        else:
            raise AssertionError("the proxy outlived its runner")
    finally:
        if runner.poll() is None:
            runner.kill()


@needs_linux
def test_the_proxy_holds_64_tunnels_inside_its_address_space_cap(start):
    """64 tunnels open at once, each carrying bytes both ways, inside the 256 MiB the
    proxy caps its own address space at."""
    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen(128)
    port = upstream.getsockname()[1]
    accepted = []
    done = threading.Event()

    def echo():
        """One thread echoes every connection: a thread each would not fit this
        test's own address space."""
        sel = selectors.DefaultSelector()
        sel.register(upstream, selectors.EVENT_READ)
        while not done.is_set():
            for key, _ in sel.select(0.2):
                if key.fileobj is upstream:
                    conn, _ = upstream.accept()
                    accepted.append(conn)
                    sel.register(conn, selectors.EVENT_READ)
                    continue
                data = key.fileobj.recv(65536)
                if data:
                    key.fileobj.sendall(data)
                else:
                    sel.unregister(key.fileobj)

    threading.Thread(target=echo, daemon=True).start()
    proxy = start(f"https://127.0.0.1:{port}")
    proxy.ready()
    tunnels = []
    try:
        for _ in range(64):
            head, s, _ = _tunnel(proxy.port, f"127.0.0.1:{port}")
            assert head == b"HTTP/1.1 200 Connection established"
            tunnels.append(s)
        for i, s in enumerate(tunnels):
            s.sendall(b"x" * 4096 + str(i).encode())
        for i, s in enumerate(tunnels):
            want, got = 4096 + len(str(i)), b""
            while len(got) < want:
                got += s.recv(65536)
            assert got.endswith(str(i).encode())
        status = Path(f"/proc/{proxy.proc.pid}/status").read_text()
        peak = int(next(x for x in status.splitlines() if x.startswith("VmPeak:")).split()[1])
        assert peak < 256 * 1024, peak
        limits = Path(f"/proc/{proxy.proc.pid}/limits").read_text()
        assert any(x.startswith("Max address space") and str(256 * 1024 * 1024) in x
                   for x in limits.splitlines()), limits
    finally:
        for s in tunnels:
            s.close()
        done.set()
        time.sleep(0.5)
        for c in accepted:
            c.close()
        upstream.close()
    assert proxy.end()["reached"] == {f"tunnel 127.0.0.1:{port}": 64}


def test_a_signal_ends_the_proxy_with_its_counts(pages, start):
    page, _ = pages
    proxy = start(f"http://127.0.0.1:{_port(page)}")
    proxy.ready()
    proxy.proc.send_signal(signal.SIGTERM)
    assert proxy.proc.wait(timeout=20) == 0
    while proxy.said(1.0) and not any("end" in m for m in proxy.lines):
        pass
    assert any("end" in m for m in proxy.lines)


def test_the_proxy_keeps_its_first_open_times_and_counts_every_open():
    """The proxy keeps PROXY_TIMINGS_KEPT open times for the 95th percentile, and
    counts every open and the largest past them. Its server object is built in
    this process: no proxy is started."""
    hs = load_lib_module("heavy-slot")
    server = hs._ProxyServer(None, -1, -1, [], 1.0, 1.0)
    try:
        assert server.counts()["hop"] == {"connects": 0, "connect_ms_p95": None,
                                          "connect_ms_max": None, "largest_bytes": 0,
                                          "largest_mb_s": None}
        kept = hs.PROXY_TIMINGS_KEPT
        assert kept == 4096  # the number the fragment and the commit message state
        for _ in range(kept):
            server.timed(1.0)
        for _ in range(1000):
            server.timed(9000.0)
        assert len(server.connect_ms) == kept
        assert server.counts()["hop"] == {"connects": kept + 1000, "connect_ms_p95": 1.0,
                                          "connect_ms_max": 9000.0, "largest_bytes": 0,
                                          "largest_mb_s": None}
    finally:
        server.sel.close()
