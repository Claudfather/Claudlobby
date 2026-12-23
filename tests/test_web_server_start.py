"""A web server in a test starts without asking for the name of its own computer (conftest.py)."""

import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def test_a_test_web_server_looks_up_no_name(monkeypatch):
    asked = []
    monkeypatch.setattr(socket, "getfqdn", lambda name="": asked.append(name) or name)
    with ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as server:
        assert (server.server_name, server.server_port) == server.server_address
    assert asked == []
