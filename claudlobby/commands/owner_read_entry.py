"""Foreground runner for the separate workspace read entry."""

import asyncio
from contextlib import contextmanager
from dataclasses import asdict, fields
import json
import os
import signal
import stat
import time
from pathlib import Path
from urllib.parse import urlsplit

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


def _installed_origin(binding, native_origin):
    """Use the same enrolled Linux owner listener checked by the normal guide."""
    from ..config import load_host_jobs
    from ..plane.owner_access import AccessDenied
    from ..plane.workspace_assertion import _origin
    from .host_owner_setup import _ready

    job = load_host_jobs().get("plane-owner")
    if type(job) is not dict:
        raise AccessDenied("workspace_entry_listener_unavailable")
    origin = job.get("origin")
    socket = job.get("socket")
    if (job.get("enroll") is not True or job.get("unit") != "service"
            or job.get("script") != "$CLAUDLOBBY_CLI"
            or not _origin(origin, False) or origin != native_origin
            or urlsplit(origin).port is not None or not urlsplit(origin).hostname.endswith(".ts.net")
            or job.get("workspace_issuer") != binding.issuer
            or job.get("workspace_origin") != binding.operational_origin
            or not isinstance(socket, str) or not Path(socket).is_absolute()
            or not _ready(Path(socket), origin)):
        raise AccessDenied("workspace_entry_listener_unavailable")
    return origin


def derive_config(access, profile, *, peer, reference_id, revision, selection_ticket):
    """Derive restart-safe settings once the approved connector and native listener exist.

    The owner guide supplies its fixed native profile and the verified LocalAPI
    peer. The signed selection names only the saved reference and its exact
    public audience. The existing listener does not retain the selection ticket.
    """
    from ..plane.owner_access import AccessDenied
    from ..plane.owner_connector import ConnectorPeer
    from ..plane.owner_connector_observation import CONNECTOR_SOCKET
    from ..plane.owner_read_entry import ExpectedEntryTicket, WorkspaceReadEntryConfig
    from ..plane.owner_setup import managed_setup
    from ..plane.owner_workspace_jwks import WorkspaceKeyset
    from ..plane.workspace_entry_assertion import verify_entry_enrollment_ticket

    if type(peer) is not ConnectorPeer:
        raise AccessDenied("workspace_entry_connector_changed")
    managed_setup(access.root)
    state, binding = access.workspace().status()
    if state != "active" or binding is None:
        raise AccessDenied("workspace_entry_connector_changed")
    workspace = {"issuer": binding.issuer, "subject": binding.subject,
                 "workspace_id": binding.workspace_id}
    connector = access.connected().connector
    current, grant = connector.current(workspace)
    if current != binding or grant is None or grant.peer != peer:
        raise AccessDenied("workspace_entry_connector_changed")

    native_origin = profile.origin()
    private_origin = _installed_origin(binding, native_origin)
    # The website derives the public enrollment audience from this exact
    # saved private hostname and its fixed Funnel port (8443).
    ticket = ExpectedEntryTicket(**workspace, reference_id=reference_id,
        revision=revision, operational_origin=binding.operational_origin,
        entry_origin=private_origin + ":8443")
    config = WorkspaceReadEntryConfig(ticket, private_origin, binding.owner.host_uid,
        binding.generation, str(CONNECTOR_SOCKET))

    keys = asyncio.run(WorkspaceKeyset(binding.issuer).get(selection_ticket))
    proof = verify_entry_enrollment_ticket(selection_ticket, keys, expected=ticket)
    # Recheck both installed listener and the full binding/grant snapshot
    # after the only external request. An older snapshot cannot configure
    # a replacement binding, even if its account and reference still match.
    if (_installed_origin(binding, native_origin) != private_origin
            or connector.current(workspace) != (binding, grant) or time.time() >= proof.expires_at):
        raise AccessDenied("workspace_entry_connector_changed")
    return config


def config_document(config):
    """Flat restart configuration accepted by load_config; no proof material."""
    values = asdict(config)
    ticket = values.pop("ticket")
    if values["connector_socket"] is None:
        del values["connector_socket"]
    return {**ticket, **values}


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
