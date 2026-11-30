"""Foreground runner for the separate workspace read entry."""

from contextlib import contextmanager
from dataclasses import fields
import json
import os
import signal
import stat

from ..command_result import CommandFailure, CommandOutput
from ..plane.owner_server import OwnerServerConfigurationError, private_listener


def load_config(path):
    from ..plane.owner_read_entry import ExpectedEntryTicket, WorkspaceReadEntryConfig
    from ..plane.workspace_assertion import _unique_object

    if not path.is_absolute():
        raise ValueError
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags), "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError
        raw = source.read(8193)
    if len(raw) > 8192:
        raise ValueError
    value = json.loads(raw, object_pairs_hook=_unique_object)
    ticket_fields = {field.name for field in fields(ExpectedEntryTicket)}
    private_fields = {"private_origin", "host_uid", "binding_generation"}
    required = ticket_fields | private_fields
    if type(value) is not dict or set(value) not in (required, required | {"connector_socket"}):
        raise ValueError
    ticket = ExpectedEntryTicket(**{key: value[key] for key in ticket_fields})
    if "connector_socket" in value:
        if not isinstance(value["connector_socket"], str):
            raise ValueError
        private_fields.add("connector_socket")
    return WorkspaceReadEntryConfig(ticket, **{key: value[key] for key in private_fields})


def serve(config, socket_path):
    import uvicorn
    from ..plane.owner_read_entry import WorkspaceReadEntry

    class EntryServer(uvicorn.Server):
        @contextmanager
        def capture_signals(self):
            # Unwind the listener lease instead of re-raising SIGTERM first.
            previous = {sig: signal.signal(sig, self.handle_exit)
                        for sig in (signal.SIGINT, signal.SIGTERM)}
            try:
                yield
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)

    app = WorkspaceReadEntry(config)
    with private_listener(socket_path) as listener:
        server = EntryServer(uvicorn.Config(app, log_level="warning", access_log=False,
            proxy_headers=False, limit_concurrency=24, timeout_graceful_shutdown=5))
        try:
            server.run(sockets=[listener])
        except SystemExit:
            if server.started:
                raise
        if not server.started:
            raise OwnerServerConfigurationError("workspace read entry failed to start")


def dispatch(args):
    from .host_owner import _GENERATED

    if any(key in os.environ for key in _GENERATED):
        raise CommandFailure("conflict", "workspace read entry requires an operator shell")
    if any(getattr(args, key, None) for key in ("root", "fleet", "seed", "json")):
        raise CommandFailure("invalid_argument", "workspace read entry uses only its explicit entry configuration")
    try:
        config = load_config(args.config)
    except (OSError, ValueError, RecursionError):
        raise CommandFailure("invalid_argument", "workspace read entry requires an exact owner-only configuration") from None
    except ImportError:
        raise CommandFailure("unavailable", "workspace read entry requires the optional [plane-ui] dependencies") from None
    try:
        serve(config, args.socket)
    except ImportError:
        raise CommandFailure("unavailable", "workspace read entry requires the optional [plane-ui] dependencies") from None
    except (OSError, ValueError):
        raise CommandFailure("unavailable", "workspace read entry could not serve on the configured socket") from None
    return CommandOutput({"state": "stopped"}, lines=("Workspace read entry stopped.",))
