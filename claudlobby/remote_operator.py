"""One explicitly chosen SSH account, one bounded operator operation."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import yaml

from .command_result import CommandFailure, CommandOutput
from .operator_protocol import INPUT_LIMIT, MESSAGE_OPERATIONS, OUTPUT_LIMIT, require_operator, validate_params
from .stdio_json import unique_object, wire
from .host_directory import (HostDirectoryError, HostTarget, hosts_path, load_hosts,
                             parse_host_target, validate_host_label)
from .operation_context import _valid_human_alias
from .plane.ids import ID_PATTERNS


REPLY_SECONDS = 10

# Keep advice local. Even a well-formed refusal can precede the identity check.
_HINTS = {
    "release_mismatch": ("check the selected route and installed version of the stable launcher "
                         "for operator stdio support before reviewing with host add"),
    "launcher": "verify SSH access and use host add NAME --cli ABSOLUTE_PATH for the stable launcher",
    "unavailable": "verify SSH access to the selected route and check its stable launcher",
    "incomplete": "reply incomplete or malformed, check the stable launcher and its output",
    "timeout": "check reachability and the selected launcher before repeating a read",
    "conflict": ("verify the operator account and installation before using host add, "
                 "keeping the original route for pending requests"),
}


@dataclass(frozen=True)
class HostBinding:
    host: str
    target: HostTarget
    host_uid: str
    operator: str
    launcher: str

    @property
    def identity(self):
        return {"host_uid": self.host_uid, "operator": self.operator, "launcher": self.launcher}

    @property
    def fingerprint(self):
        return hashlib.sha256(wire(asdict(self))).hexdigest()


def _identity_valid(value):
    return (isinstance(value, dict) and value.keys() == {"host_uid", "operator", "launcher"}
            and all(isinstance(item, str) and item.isprintable() for item in value.values())
            and re.fullmatch(ID_PATTERNS["host"], value["host_uid"])
            and _valid_human_alias(value["operator"]) and Path(value["launcher"]).is_absolute())


def _approval_path(host):
    return hosts_path().parent / f"host-{validate_host_label(host)}.json"


def _contents(path: Path, *, private=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or (private and stat.S_IMODE(info.st_mode) != 0o600)):
            raise CommandFailure("conflict", "expected an owned host directory and private approval")
        return stream.read()


def bound_host(host: str) -> HostBinding:
    """Always resolve the current route. An old approval cannot redirect a selection."""
    require_operator()
    try:
        approval = _approval_path(host)
        target = load_hosts().get(host)
    except HostDirectoryError as exc:
        raise CommandFailure("invalid_argument", str(exc)) from exc
    if not target:
        raise CommandFailure("not_found", "unknown host",
                             hint=f"check claudlobby host list before running claudlobby host add {host}")
    content = _contents(approval, private=True)
    reason = "no private approval" if content is None else "invalid private approval"
    if content:
        try:
            record = json.loads(content, object_pairs_hook=unique_object)
            identity = record["identity"]
            if _identity_valid(identity):
                binding = HostBinding(host, target, **identity)
                if record["fingerprint"] == binding.fingerprint:
                    return binding
                reason = "private approval no longer matches the route"
        except (KeyError, TypeError, ValueError, RecursionError):
            pass
    raise CommandFailure("conflict", "host route needs review",
                         hint=f"{reason}. Keep the original route for pending requests. "
                              f"Review in a terminal with claudlobby host add {host}")


def confirm(prompt: str) -> bool:
    """Use only a controlling terminal. Keep both command output streams clean."""
    if not sys.stdin.isatty():
        return False
    try:
        with io.TextIOWrapper(io.FileIO("/dev/tty", "r+"), encoding="utf-8",
                              line_buffering=True) as terminal:
            if not terminal.isatty():
                return False
            terminal.write(prompt + "\nType yes to confirm: ")
            terminal.flush()
            return terminal.readline().strip() == "yes"
    except (OSError, EOFError, KeyboardInterrupt):
        return False


def _replace(path, content):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _save(binding, before, hosts):
    """Serialize writers after confirmation. Interrupted publication fails closed.

    The route is visible first. Only an approval for this exact route can use it.
    """
    path = hosts_path()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    approval = _approval_path(binding.host)
    fd = os.open(path.parent / ".hosts.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if before != (_contents(path), _contents(approval, private=True)):
            raise CommandFailure("conflict", "host directory changed during review; review again")
        from .pending_requests import check_rebind
        check_rebind(binding.host, binding.fingerprint)
        if hosts.get(binding.host) != binding.target:
            hosts[binding.host] = binding.target
            entries = {name: {k: v for k, v in asdict(route).items() if v is not None}
                       for name, route in hosts.items()}
            _replace(path, yaml.safe_dump({"external_hosts": entries}).encode())
        _replace(approval, wire({"fingerprint": binding.fingerprint, "identity": binding.identity}))
    finally:
        os.close(fd)


def dispatch(args):
    """Preview an existing installation and require interactive review before writing."""
    require_operator()
    if args.seed or args.fleet is not None:
        raise CommandFailure("invalid_argument", "host add is account-wide")
    try:
        host = validate_host_label(args.label)
        before = _contents(hosts_path()), _contents(_approval_path(host), private=True)
        hosts = load_hosts()
        existing = hosts.get(host, HostTarget(host))
        raw = {k: v for k, v in asdict(existing).items() if v is not None}
        raw.update({key: getattr(args, key) for key in ("ssh", "cli") if getattr(args, key) is not None})
        target = parse_host_target(host, raw)
    except HostDirectoryError as exc:
        raise CommandFailure("invalid_argument", str(exc)) from exc
    reply = _exchange(target, "identity", {}, None)
    binding = HostBinding(host, target, **reply["identity"])
    preview = (f"Save {host} via {target.ssh} as {binding.operator}?\n"
               f"Installation {binding.host_uid}\nLauncher {binding.launcher}\n"
               f"Operations {', '.join(reply['operations'])}")
    if not confirm(preview):
        raise CommandFailure("conflict", "host approval was not saved",
                             hint="run host add in an operator terminal and review the installation")
    _save(binding, before, hosts)
    return CommandOutput({"host": host, **binding.identity, "operations": reply["operations"]},
                         lines=(f"Saved {host} as {binding.operator} on {binding.host_uid}.",))


def _pump(process, payload, deadline):
    """Keep the pipe bounded in both directions, even if the launcher never reads."""
    reply = bytearray()
    diagnostics = bytearray()
    with selectors.DefaultSelector() as selector:
        for stream, event in ((process.stdin, selectors.EVENT_WRITE),
                              (process.stdout, selectors.EVENT_READ),
                              (process.stderr, selectors.EVENT_READ)):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, event)
        while selector.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            for key, _ in selector.select(left):
                if key.fileobj is process.stdin:
                    try:
                        payload = payload[os.write(key.fd, payload):]
                    except BrokenPipeError:
                        payload = b""  # Drain the refusal and preserve the actual exit status.
                    if not payload:
                        selector.unregister(key.fd)
                        process.stdin.close()
                else:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fd)
                    if key.fileobj is process.stderr:
                        # Drain diagnostics but never relay arbitrary SSH or remote text.
                        diagnostics.extend(chunk[:8192 - len(diagnostics)])
                        continue
                    reply.extend(chunk)
                    if len(reply) > OUTPUT_LIMIT:
                        raise CommandFailure("unavailable", "remote result exceeds the reply limit",
                                             hint=_HINTS["incomplete"])
    status = process.wait(timeout=max(0, deadline - time.monotonic()))
    if status == 255 and re.search(
            rb"(?:connection timed out|operation timed out|connection timeout|timed out during banner exchange)\s*$",
            diagnostics, re.IGNORECASE | re.MULTILINE):
        raise TimeoutError
    return status, bytes(reply)


def _ssh(target, payload, extra_wait=0):
    # OpenSSH gives its final argument to the remote shell. Only the validated
    # launcher can vary there. Selectors, identity and all inputs go over stdin.
    argv = ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oConnectTimeout=5", "-oConnectionAttempts=1", "-oClearAllForwardings=yes",
            "-oForwardAgent=no", "-oForwardX11=no", "--", target.ssh,
            f"exec {shlex.quote(target.cli or 'claudlobby')} host operator-stdio --json"]
    try:
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env={**os.environ, "LC_ALL": "C"}) as process:
            try:
                return _pump(process, memoryview(payload), time.monotonic() + REPLY_SECONDS + extra_wait)
            finally:
                if process.poll() is None:
                    process.kill()
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        raise CommandFailure("timeout", "remote operator reply timed out",
                             hint=_HINTS["timeout"]) from exc
    except OSError as exc:
        raise CommandFailure("unavailable", "SSH operation unavailable",
                             hint=_HINTS["unavailable"]) from exc


def _exchange(target, command, params, expected):
    request = {"version": 1, "id": uuid4().hex, "operation": command,
               "params": params, "expected": expected}
    payload = wire(request)
    if len(payload) > INPUT_LIMIT:
        raise CommandFailure("invalid_argument", "operator request exceeds input limit")
    if command == "message.send":
        from .application_messages import OPERATOR_SEND_BUDGET_S
        status, raw = _ssh(target, payload, OPERATOR_SEND_BUDGET_S)
    else:
        status, raw = _ssh(target, payload)
    if status == 2 and not raw:
        raise CommandFailure("release_mismatch", "destination CLI does not support operator stdio",
                             hint=_HINTS["release_mismatch"])
    if status in (126, 127, 255) or not raw:
        raise CommandFailure("unavailable", "remote launcher unavailable",
                             hint=_HINTS["launcher" if status in (126, 127) else "unavailable"])
    try:
        result = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise CommandFailure("unavailable", "incomplete operator reply",
                             hint=_HINTS["incomplete"]) from exc
    try:
        if (type(result["schema_version"]) is not int or result["schema_version"] != 1
                or result["command"] != "host.operator-stdio"):
            raise ValueError
        if result["ok"] is False:
            code = result["error"]["code"]
            if code not in ("invalid_argument", "unavailable", "conflict", "not_found",
                            "release_mismatch", "timeout"):
                code = "unavailable"
            retryable = result["error"].get("retryable") is True and command in ("fleet.list", "bot.list")
            hint = "retry the same inventory read" if retryable else _HINTS.get(code)
            raise CommandFailure(code, f"destination refused {command}", retryable=retryable, hint=hint)
        reply = result["data"]
        if (status or result["ok"] is not True or result["error"] is not None
                or type(reply["version"]) is not int or reply["version"] != 1 or reply["operation"] != command
                or reply["params_digest"] != hashlib.sha256(wire(params)).hexdigest()
                or reply["id"] != request["id"] or not _identity_valid(reply["identity"])
                or not isinstance(reply["operations"], list) or command not in reply["operations"]
                or not all(op in reply["operations"] for op in ("identity", "fleet.list", "bot.list"))
                or not all(isinstance(op, str) and re.fullmatch(r"[a-z.]+", op)
                           for op in reply["operations"]) or not isinstance(reply["data"], dict)):
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise CommandFailure("release_mismatch", "expected a compatible operator reply",
                             hint=_HINTS["release_mismatch"]) from exc
    if expected is not None and expected != reply["identity"]:
        raise CommandFailure("conflict", "destination identity changed; review the host again",
                             hint=_HINTS["conflict"])
    return reply


def _shown(name):
    return isinstance(name, str) and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", name)


def _validate_directory(command, params, data):
    """Do not mistake a legacy roster, a stray scope or a truncated list for an inventory."""
    try:
        if (type(data["directory_version"]) is not int or data["directory_version"] != 1
                or data["source"] != "committed"
                or not isinstance(data["items"], list)
                or not re.fullmatch(r"[a-f0-9]{64}", data["config_fingerprint"])
                or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", data["source_revision"])
                or not datetime.fromisoformat(data["observed_at"]).tzinfo):
            raise ValueError
        seen = set()
        sessions = Counter()
        for item in data["items"]:
            if (item["host"] != "local" or not isinstance(item["fleet"], str)
                    or not item["fleet"].isprintable()
                    or (params["fleet"] and params["fleet"] != item["fleet"])):
                raise ValueError
            if command == "fleet.list":
                if (not isinstance(item["manager"], str) or not item["manager"].isprintable()
                        or type(item["bot_count"]) is not int or item["bot_count"] < 1
                        # Absent from a computer that wasn't updated, null for a team without one.
                        or item.get("display_name") is not None and not _shown(item["display_name"])):
                    raise ValueError
                key = item["fleet"]
            else:
                key = item["fleet"], item["bot_id"]
                if (item["session"] not in ("ready", "absent", "unknown")
                        or item["role"] not in ("manager", "worker")
                        or item["observed_at"] != data["observed_at"]
                        or not all(isinstance(item[k], str) and item[k].isprintable()
                                   for k in ("bot_id", "activity"))
                        or not _shown(item["display_name"])
                        or (item["last_heartbeat"] is not None
                            and not datetime.fromisoformat(item["last_heartbeat"]).tzinfo)):
                    raise ValueError
                sessions[item["session"]] += 1
            if key in seen:
                raise ValueError
            seen.add(key)
        if command == "fleet.list" and params["fleet"] and len(seen) != 1:
            raise ValueError
        if command == "bot.list":
            counts = data["coverage"]
            if params["fleet"] and not counts["declared"]:
                raise ValueError
            if (not isinstance(data["warnings"], list)
                    or not all(isinstance(w, str) and w.isprintable() for w in data["warnings"])
                    or not all(type(counts[key]) is int and counts[key] >= 0
                               for key in ("declared", "ready", "absent", "unknown"))
                    or counts["declared"] != counts["ready"] + counts["absent"] + counts["unknown"]
                    or sessions["ready"] != counts["ready"]
                    or any(sessions[k] != (0 if params["running"] else counts[k])
                           for k in ("absent", "unknown"))):
                raise ValueError
    except (ValueError, KeyError, TypeError) as exc:
        raise CommandFailure("release_mismatch", "remote directory version or scope mismatch",
                             hint=_HINTS["release_mismatch"]) from exc


def remote_operation(host, command, params, *, binding=None):
    validate_params(command, params)
    if command == "identity":
        raise CommandFailure("invalid_argument", "review an identity using host add")
    selected = bound_host(host)
    if binding is not None and selected != binding:
        raise CommandFailure("conflict", "reviewed host binding changed",
                             hint=_HINTS["conflict"])
    reply = _exchange(selected.target, command, params, selected.identity)
    data = reply["data"]
    if command in MESSAGE_OPERATIONS:
        return data
    _validate_directory(command, params, data)
    for item in data["items"]:
        item["host"] = host
    return data
