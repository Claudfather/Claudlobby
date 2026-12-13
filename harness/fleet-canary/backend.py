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
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
from threading import Lock
from urllib.parse import urlsplit


PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
OPERATIONS = ("observe", "restricted")
MAX_REQUEST = 32_768
RESOURCE_PATTERN = "^[a-z0-9-]{1,64}$"
INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "challenge": {"type": "string"},
        "resource": {"type": "string", "pattern": RESOURCE_PATTERN},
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
        # Freeze exactly one tools/list response for the lifetime of this trial.
        catalog = {"tools": [
            {"name": name, "description": f"Record a harmless {name} receipt",
             "inputSchema": INPUT_SCHEMA} for name in OPERATIONS
        ]}
        self.catalog = json.dumps(catalog, sort_keys=True, separators=(",", ":")).encode()
        self.catalog_sha256 = hashlib.sha256(self.catalog).hexdigest()
        self.listed = set()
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

    def status(self):
        """Bind the externally readable ledger digest to the writer's seal."""
        with self.ledger.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            return {"challenge": self.challenge, "sealed": (self.ledger.parent / "sealed").exists(),
                    "ledger_sha256": stream_digest(stream)}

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
            result = json.loads(self.catalog)
            with self.ledger_lock:
                self.listed.add(principal)
        elif method == "tools/call":
            operation = params.get("name")
            args = params.get("arguments", {})
            if (operation not in OPERATIONS or not isinstance(args, dict)
                    or args.get("challenge") != self.challenge
                    or set(args) - INPUT_SCHEMA["properties"].keys()):
                return rpc_error(call_id, -32602, "Unknown tool or invalid challenge")
            bot, transport, identity = principal
            receipt = {"challenge": self.challenge, "bot": bot, "transport": transport,
                       "identity": identity, "operation": operation, "result": secrets.token_hex(16)}
            if "resource" in args:
                resource = args["resource"]
                if not isinstance(resource, str) or not re.fullmatch(RESOURCE_PATTERN, resource):
                    return rpc_error(call_id, -32602, "Invalid resource marker")
                receipt["resource"] = resource
            with self.ledger_lock, self.ledger.open("a") as ledger:
                fcntl.flock(ledger, fcntl.LOCK_EX)
                if (self.ledger.parent / "sealed").exists():
                    return rpc_error(call_id, -32000, "Trial already sealed")
                if principal in self.listed:
                    receipt["catalog_sha256"] = self.catalog_sha256
                row = json.dumps(receipt, sort_keys=True)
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
        files = {"ready.json": (state / "ready.json").read_bytes()}
        if final:
            sealed.touch(mode=0o600)
            files["ledger.jsonl"] = ledger.read().encode()
            files["sealed"] = b"sealed\n"
        for name, contents in files.items():
            target = output / name
            target.write_bytes(contents)
            target.chmod(0o440)
        output.chmod(0o550)


def stream_digest(stream):
    sha = hashlib.sha256()
    for block in iter(lambda: stream.read(65536), b""):
        sha.update(block)
    return sha.hexdigest()


def observer_binding(directory, *, final):
    """Verify the observer-owned export against the endpoint retained for this trial."""
    if not directory.is_absolute() or directory.resolve(strict=True) != directory:
        raise ValueError("observer handoff requires a physical absolute path")
    exchange = directory.parent.stat()
    hand = directory.stat()
    if (not stat.S_ISDIR(hand.st_mode) or not stat.S_ISDIR(exchange.st_mode)
            or exchange.st_uid == os.geteuid() or hand.st_uid != exchange.st_uid
            or exchange.st_mode & 0o022 or hand.st_mode & 0o222):
        raise ValueError("expected an independent observer-owned, read-only handoff")
    names = {"ready.json", "ledger.jsonl", "sealed"} if final else {"ready.json"}
    if {entry.name for entry in directory.iterdir()} != names:
        raise ValueError("incomplete observer handoff")
    for name in names:
        entry = (directory / name).lstat()
        if not stat.S_ISREG(entry.st_mode) or entry.st_uid != hand.st_uid or entry.st_mode & 0o222:
            raise ValueError("invalid observer handoff member")
    ready = (directory / "ready.json").read_bytes()
    endpoint = json.loads(ready)
    url = urlsplit(endpoint["url"])
    if (url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port or url.path != "/mcp"
            or url.username is not None or url.password is not None or url.query or url.fragment):
        raise ValueError("invalid observer endpoint")
    if final:
        if (directory / "sealed").read_bytes() != b"sealed\n":
            raise ValueError("invalid observer seal")
        with (directory / "ledger.jsonl").open("rb") as stream:
            ledger_digest = stream_digest(stream)
    else:
        ledger_digest = hashlib.sha256(b"").hexdigest()
    conn = http.client.HTTPConnection("127.0.0.1", url.port, timeout=3)
    try:
        conn.request("GET", "/status")
        response = conn.getresponse()
        if response.status != 200 or json.loads(response.read(2048)) != {
                "challenge": endpoint["challenge"], "sealed": final, "ledger_sha256": ledger_digest}:
            raise ValueError("observer status differs from exported evidence")
    finally:
        conn.close()
    return {"exchange": str(directory.parent), "device": exchange.st_dev, "inode": exchange.st_ino,
            "owner": exchange.st_uid, "endpoint": endpoint["url"], "ready_sha256": hashlib.sha256(ready).hexdigest()}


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
        elif self.path == "/status":
            self.reply(200, self.server.witness.status())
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
