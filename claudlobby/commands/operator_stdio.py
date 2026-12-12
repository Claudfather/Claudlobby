"""Serve one operator request on the destination's stable launcher."""

import hashlib
import json
import os
import re
import select
import sys
import time

from ..command_result import CommandFailure, CommandOutput
from ..context import resolve_paths
from ..operation_context import OperationContextError, _local_operator_alias
from ..plane.ids import read_host_uid
from ..remote_operator import (INPUT_LIMIT, OPERATIONS, OUTPUT_LIMIT, _operator_only,
                               validate_params)
from .owner_stdio import _unique, _wire


def current_identity(root):
    """Take authority from the installed runtime and OS, never from the frame."""
    _operator_only()
    try:
        paths = resolve_paths(root=root)
        installation = paths.package.installation
        if (installation is None or installation.data_root != paths.root
                or not paths.package.source_revision):
            raise ValueError
        return {"host_uid": read_host_uid(paths.root / "state"), "operator": _local_operator_alias(),
                "launcher": str(installation.cli.resolve(strict=True))}
    except (OSError, ValueError, OperationContextError) as exc:
        raise CommandFailure("unavailable", "managed installation identity is unavailable") from exc


def _read(fd):
    deadline = time.monotonic() + 5
    payload = bytearray()
    while len(payload) <= INPUT_LIMIT:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            raise CommandFailure("timeout", "operator request did not complete")
        chunk = os.read(fd, 65536)
        if not chunk:
            return bytes(payload)
        payload.extend(chunk)
    raise CommandFailure("invalid_argument", "operator request exceeds input limit")


def _invoke(root, command, params, identity):
    if command == "identity":
        return {}
    if command == "request.show":
        from .request_read import remote_show
        return remote_show(root, identity=identity, **params)
    if command == "message.send":
        from .operator_messages import receive
        return receive(root, params, identity)
    if command in ("bot.list", "fleet.list"):
        from .directory_read import local_data
        return local_data(command, root, params["fleet"], running=params.get("running", False))
    raise CommandFailure("release_mismatch", "unsupported operator command")


def serve(root, raw):
    """No command-line reconstruction, forwarding, user-supplied paths or actor overrides."""
    try:
        frame = json.loads(raw, object_pairs_hook=_unique)
        if (not isinstance(frame, dict)
                or frame.keys() != {"version", "id", "operation", "params", "expected"}
                or not re.fullmatch(r"[a-f0-9]{32}", frame["id"])):
            raise ValueError
    except (ValueError, TypeError, RecursionError) as exc:
        raise CommandFailure("invalid_argument", "invalid operator request") from exc
    command = frame["operation"]
    if type(frame["version"]) is not int or frame["version"] != 1 or command not in OPERATIONS:
        raise CommandFailure("release_mismatch", "unsupported operator protocol")
    validate_params(command, frame["params"])
    identity = current_identity(root)
    if frame["expected"] != (None if command == "identity" else identity):
        raise CommandFailure("conflict", "operator account or installation changed")
    data = _invoke(root, command, frame["params"], identity)
    reply = {"version": 1, "id": frame["id"], "identity": identity, "operation": command,
             "params_digest": hashlib.sha256(_wire(frame["params"])).hexdigest(),
             "operations": list(OPERATIONS), "data": data}
    if len(_wire(reply)) > OUTPUT_LIMIT - 512:
        raise CommandFailure("unavailable", "operator result exceeds the reply limit")
    return CommandOutput(reply)


def dispatch(args):
    _operator_only()
    if args.seed or args.fleet is not None or args.operator_host is not None or not args.json:
        raise CommandFailure("invalid_argument", "operator adapter requires an unscoped JSON channel")
    return serve(args.root, _read(sys.stdin.fileno()))
