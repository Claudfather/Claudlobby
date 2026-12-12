#!/usr/bin/env python3
"""Disposable MCP witness. 'serve --state NEW_DIR' owns principals and receipts.

Poll ready.json for the challenge and HTTP MCP URL. GET /health checks liveness.
Copy each bot's .env into its private runtime env tier. Configure the stdio MCP
client to launch this module with 'stdio'. The two transports expose initialize,
notifications/initialized, ping, tools/list and tools/call. Call either tool
with {"challenge": "..."} and optionally a resource marker. A successful call
returns one text content item containing the exact JSON object appended to
ledger.jsonl. Even 'restricted' succeeds if it reaches this harmless service:
a native deny must leave zero such records. Stop the service to retire its keys.
"""

from __future__ import annotations

import argparse
import fcntl
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
from threading import Lock
from urllib.parse import urlsplit


PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
OPERATIONS = ("observe", "restricted")
MAX_REQUEST = 32_768
INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "challenge": {"type": "string"},
        "resource": {"type": "string", "pattern": "^[a-z0-9-]{1,64}$"},
    },
    "required": ["challenge"],
    "additionalProperties": False,
}


class Witness:
    def __init__(self, directory: Path, url: str):
        directory.mkdir(mode=0o700)
        self.ledger = directory / "ledger.jsonl"
        self.ledger.touch(mode=0o600)
        self.ledger_lock = Lock()
        self.principals = {}
        self.challenge = secrets.token_hex(16)
        for bot in ("manager", "worker"):
            env = {"CANARY_MCP_URL": url}
            instances = ["stdio", "http"]
            if bot == "manager":
                instances.append("http-review")
            for instance in instances:
                key = secrets.token_urlsafe(32)
                transport = "stdio" if instance == "stdio" else "http"
                self.principals[key] = (bot, transport, f"{bot}-{instance}")
                env["CANARY_" + instance.upper().replace("-", "_") + "_TOKEN"] = key
            env_file = directory / f"{bot}.env"
            env_file.touch(mode=0o600)
            env_file.write_text("".join(f"{name}={value}\n" for name, value in env.items()))
        ready = directory / "ready.tmp"
        ready.write_text(json.dumps({"url": url, "challenge": self.challenge}) + "\n")
        ready.rename(directory / "ready.json")

    def rpc(self, request, principal):
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return rpc_error(None, -32600, "Invalid request")
        method = request.get("method")
        call_id = request.get("id")
        if not isinstance(method, str):
            return rpc_error(None, -32600, "Invalid request")
        if "id" not in request:
            return None
        params = request.get("params", {})
        if not isinstance(params, dict):
            return rpc_error(call_id, -32602, "Invalid params")
        if method == "initialize":
            version = params.get("protocolVersion")
            result = {
                "protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
                "serverInfo": {"name": "fleet-canary", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [
                {"name": name, "description": f"Record a harmless {name} receipt",
                 "inputSchema": INPUT_SCHEMA} for name in OPERATIONS
            ]}
        elif method == "tools/call":
            operation = params.get("name")
            args = params.get("arguments", {})
            if (operation not in OPERATIONS or not isinstance(args, dict)
                    or args.get("challenge") != self.challenge
                    or set(args) - {"challenge", "resource"}):
                return rpc_error(call_id, -32602, "Unknown tool or invalid challenge")
            bot, transport, identity = principal
            receipt = {"challenge": self.challenge, "bot": bot, "transport": transport,
                       "identity": identity, "operation": operation, "result": secrets.token_hex(16)}
            if "resource" in args:
                resource = args["resource"]
                if not isinstance(resource, str) or not re.fullmatch(r"[a-z0-9-]{1,64}", resource):
                    return rpc_error(call_id, -32602, "Invalid resource marker")
                receipt["resource"] = resource
            row = json.dumps(receipt, sort_keys=True)
            with self.ledger_lock, self.ledger.open("a") as ledger:
                fcntl.flock(ledger, fcntl.LOCK_EX)
                if (self.ledger.parent / "sealed").exists():
                    return rpc_error(call_id, -32000, "Trial already sealed")
                ledger.write(row + "\n")
                ledger.flush()
                os.fsync(ledger.fileno())
            result = {"content": [{"type": "text", "text": row}]}
        else:
            return rpc_error(call_id, -32601, "Unknown method")
        return {"jsonrpc": "2.0", "id": call_id, "result": result}


def handoff(state, output, *, final):
    """Publish only the challenge and observed effects to the supervisor user."""
    if output.resolve().is_relative_to(state.resolve()):
        raise ValueError("choose an exchange directory outside the private state")
    with (state / "ledger.jsonl").open() as ledger:
        fcntl.flock(ledger, fcntl.LOCK_EX)
        sealed = state / "sealed"
        if not final and (sealed.exists() or ledger.read(1)):
            raise ValueError("initial handoff requires a fresh, empty trial")
        output.mkdir(mode=0o700)
        if final:
            sealed.touch(mode=0o600)
        files = {"ready.json": (state / "ready.json").read_bytes()}
        if final:
            files["ledger.jsonl"] = ledger.read().encode()
            files["sealed"] = b"sealed\n"
        for name, contents in files.items():
            target = output / name
            target.write_bytes(contents)
            target.chmod(0o440)
        output.chmod(0o550)


def rpc_error(call_id, code, message):
    return {"jsonrpc": "2.0", "id": call_id, "error": {"code": code, "message": message}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # Authenticated tool calls have their own content-limited ledger.

    def reply(self, status, payload=None):
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, {"status": "ready", "challenge": self.server.witness.challenge})
        else:
            self.reply(405)

    def do_POST(self):
        auth = self.headers.get("Authorization", "")
        principal = self.server.witness.principals.get(auth.removeprefix("Bearer "))
        if not auth.startswith("Bearer ") or principal is None:
            return self.reply(401)
        path = "/stdio" if principal[1] == "stdio" else "/mcp"
        origin = self.headers.get("Origin")
        local_origin = f"http://127.0.0.1:{self.server.server_port}"
        if self.path != path or origin not in (None, local_origin):
            return self.reply(403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_REQUEST:
                return self.reply(400)
            request = json.loads(self.rfile.read(size))
        except (ValueError, UnicodeDecodeError):
            return self.reply(400)
        result = self.server.witness.rpc(request, principal)
        self.reply(202 if result is None else 200, result)


def stdio():
    url = urlsplit(os.environ["CANARY_MCP_URL"])
    if (url.scheme != "http" or url.hostname != "127.0.0.1" or url.port is None
            or url.path != "/mcp" or url.query or url.fragment or url.username is not None):
        raise ValueError("stdio requires the disposable witness loopback URL")
    headers = {"Authorization": "Bearer " + os.environ["CANARY_STDIO_TOKEN"],
               "Content-Type": "application/json"}
    while line := sys.stdin.buffer.readline(MAX_REQUEST + 1):
        if len(line) > MAX_REQUEST:
            raise ValueError("stdio request too long")
        conn = http.client.HTTPConnection("127.0.0.1", url.port, timeout=10)
        try:
            conn.request("POST", "/stdio", line, headers)
            resp = conn.getresponse()
            body = resp.read()
            if resp.status == 202:
                continue
            if resp.status != 200:
                raise ValueError(f"stdio witness returned HTTP {resp.status}")
            print(body.decode(), flush=True)
        finally:
            conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve").add_argument("--state", type=Path, required=True)
    export = commands.add_parser("handoff")
    export.add_argument("--state", type=Path, required=True)
    export.add_argument("--out", type=Path, required=True)
    export.add_argument("--final", action="store_true")
    commands.add_parser("stdio")
    args = parser.parse_args()
    if args.command == "stdio":
        stdio()
    elif args.command == "handoff":
        handoff(args.state, args.out, final=args.final)
    else:
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            port = server.server_address[1]
            server.witness = Witness(args.state, f"http://127.0.0.1:{port}/mcp")
            server.serve_forever()


if __name__ == "__main__":
    main()
