"""Model tailscaled LocalAPI's stable DialTCP exchange on a local Unix socket."""

import asyncio
import socketserver
import ssl
import threading
import subprocess
import tempfile
from pathlib import Path

import httpx
import pytest

from claudlobby.plane.owner_entry_dial import ConnectorTransport


def test_connector_dial_upgrades_on_private_socket_then_verifies_owner_tls(tmp_path, monkeypatch):
    host = "xn--bcher-kva.fixture.ts.net"
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    # Avoid depending on openssl req -addext (absent on older LibreSSL).
    config = tmp_path / "openssl.cnf"
    config.write_text(f"[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
                      f"[dn]\nCN={host}\n[ext]\nsubjectAltName=DNS:{host}\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-config", str(config), "-out", str(cert), "-keyout", str(key)],
                   check=True, capture_output=True)
    client_tls = ssl.create_default_context(cafile=str(cert))
    def fixture_context(*, verify, trust_env):
        assert verify is True
        assert trust_env is False
        return client_tls

    monkeypatch.setattr(httpx, "create_ssl_context", fixture_context)
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert, key)
    seen = []
    server_tls.set_servername_callback(lambda _socket, name, _context: seen.append(name))

    async def run(path):
        attempts = []
        direct = False

        class Daemon(socketserver.StreamRequestHandler):
            def handle(self):
                def headers(stream):
                    lines = []
                    while line := stream.readline(8192):
                        if line == b"\r\n":
                            break
                        lines.append(line)
                    return b"".join(lines)

                self.request.settimeout(3)
                attempts.append(headers(self.rfile))
                if direct:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nDial-Self: true\r\nDial-Addr: 127.0.0.1:443\r\nContent-Length: 0\r\n\r\n")
                    return
                self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nConnection: upgrade\r\nUpgrade: ts-dial\r\n\r\n")
                try:
                    with server_tls.wrap_socket(self.request, server_side=True) as tls, tls.makefile("rb") as stream:
                        attempts.append(headers(stream))
                        tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                except ssl.SSLError:
                    pass  # The client rejected a mismatched certificate.

        with socketserver.UnixStreamServer(path, Daemon) as listener:
            worker = threading.Thread(target=listener.serve_forever, daemon=True)
            worker.start()
            try:
                async with httpx.AsyncClient(transport=ConnectorTransport(path, f"https://{host}")) as client:
                    assert (await client.get(f"https://{host}/read")).text == "ok"
                    assert seen == [host]
                    assert attempts[0].startswith(b"POST /localapi/v0/dial HTTP/1.1\r\n")
                    for field in (b"Host: local-tailscaled.sock", b"Connection: upgrade", b"Upgrade: ts-dial",
                                  f"Dial-Host: {host}".encode("ascii"), b"Dial-Port: 443", b"Dial-Network: tcp"):
                        assert field + b"\r\n" in attempts[0]
                    assert attempts[1].startswith(b"GET /read HTTP/1.1\r\n")
                    with pytest.raises(httpx.ConnectError):
                        await client.get("https://different.fixture.ts.net/read")
                    assert len(attempts) == 2
                    direct = True
                    with pytest.raises(httpx.ConnectError):
                        await client.get(f"https://{host}/read")
                    assert len(attempts) == 3
                direct = False
                other = "https://different.fixture.ts.net"
                async with httpx.AsyncClient(transport=ConnectorTransport(path, other)) as client:
                    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                        await client.get(other + "/read")
            finally:
                listener.shutdown()
                worker.join()

    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        asyncio.run(run(str(Path(short) / "daemon.sock")))
