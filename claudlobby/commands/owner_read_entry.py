"""Foreground runner for the separate workspace read entry."""

from contextlib import contextmanager
from dataclasses import asdict, fields
import json
import os
import signal
import stat
import sys
from pathlib import Path
from urllib.parse import urlsplit

from ..command_result import CommandFailure, CommandOutput
from ..plane.owner_server import OwnerServerConfigurationError, private_listener


def load_config(path, *, _expected_links=1):
    from ..plane.owner_read_entry import AttachmentEntryConfig, ExpectedEntryTicket, WorkspaceReadEntryConfig
    from ..plane.workspace_assertion import _unique_object
    from ..plane.workspace_entry_assertion import ExpectedAttachment

    if not path.is_absolute():
        raise ValueError
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags), "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != _expected_links):
            raise ValueError
        raw = source.read(8193)
    if len(raw) > 8192:
        raise ValueError
    value = json.loads(raw, object_pairs_hook=_unique_object)
    if type(value) is dict and "attachment_id" in value:
        names = {field.name for field in fields(ExpectedAttachment)}
        if set(value) != names | {"connector_socket"}:
            raise ValueError
        return AttachmentEntryConfig(ExpectedAttachment(**{key: value[key] for key in names}), value["connector_socket"])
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
    if job is None or isinstance(job, dict) and job.get("enroll") is False and job.get("origin") is None:
        raise AccessDenied("workspace_entry_listener_absent")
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


def derive_config(access, profile, *, observed, expected_binding, expected_grant, reference_id, revision):
    """Derive restart-safe settings once the approved connector and native listener exist.

    The owner guide supplies a fresh authenticated connector observation and its
    binding/grant snapshot. A prospective first grant must still be absent.
    Reference and revision are routing filters. The public entry authenticates
    the website's signed selection during the existing exchange.
    """
    from ..plane.owner_access import AccessDenied
    from ..plane.owner_connector_observation import CONNECTOR_SOCKET, ConnectorObservation
    from ..plane.owner_read_entry import ExpectedEntryTicket, WorkspaceReadEntryConfig
    from ..plane.owner_setup import managed_setup

    if type(observed) is not ConnectorObservation:
        raise AccessDenied("workspace_entry_connector_changed")
    managed_setup(access.root)
    state, binding = access.workspace().status()
    if state != "active" or binding is None or binding != expected_binding:
        raise AccessDenied("workspace_entry_connector_changed")
    workspace = {"issuer": binding.issuer, "subject": binding.subject,
                 "workspace_id": binding.workspace_id}
    connector = access.connected().connector
    current, grant = connector.current(workspace, include_ungranted=True)
    if current != binding or grant != expected_grant or (grant is not None and grant.peer != observed.peer):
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

    # Native status and the socket check ran after the first snapshot.
    # Refuse a binding or connector that changed during either read.
    if connector.current(workspace, include_ungranted=True) != (binding, grant):
        raise AccessDenied("workspace_entry_connector_changed")
    return config


def config_document(config):
    """Flat restart configuration accepted by load_config; no proof material."""
    values = asdict(config)
    ticket = values.pop("ticket")
    if values["connector_socket"] is None:
        del values["connector_socket"]
    return {**ticket, **values}


def serve(config, socket_path, *, root=None):
    import uvicorn
    from ..plane.owner_read_entry import AttachmentEntryConfig, AttachmentReadEntry, WorkspaceReadEntry
    from ..preinstall.workspace_holder_provisioning import InstalledHolder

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

    if isinstance(config, InstalledHolder):
        from ..plane.owner_managed_attachment import ManagedConsentEntry

        app = ManagedConsentEntry(config)
    elif type(config) is AttachmentEntryConfig:
        app = AttachmentReadEntry(config, root)
    else:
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


def _require_installed_launcher(root):
    from ..installation import read_installation

    directory = os.environ.get("CLAUDLOBBY_INSTALLATION")
    if not directory:
        raise ValueError
    installation = read_installation(Path(directory))
    if (Path(root) != installation.data_root
            or os.environ.get("CLAUDLOBBY_ROOT") != str(installation.data_root)
            or Path(sys.argv[0]).absolute() != installation.cli):
        raise ValueError


def _entry_config(root, config_path, socket_path):
    from ..preinstall.workspace_holder_provisioning import HOLDER_MANIFEST, load_installed_holder
    from ..preinstall.workspace_trial_units import ENTRY_SOCKET

    if root is not None:
        _require_installed_launcher(root)
    if config_path == HOLDER_MANIFEST:
        # The application service may use the package CLI without an installed
        # Git launcher. Its authority comes from the fixed root-owned manifest
        # and the reserved service identity, independent of a customer root.
        if socket_path != ENTRY_SOCKET:
            raise ValueError
        return load_installed_holder()

    if root is not None and config_path != _installed_config_paths(Path(root))[0]:
        raise ValueError
    config = load_config(config_path)
    if root is not None:
        from ..plane.owner_connector_observation import CONNECTOR_SOCKET

        if getattr(config, "connector_socket", None) != str(CONNECTOR_SOCKET):
            raise ValueError
    return config


def dispatch(args):
    from ..installation import InstallationError
    from .host_owner import _GENERATED

    if any(key in os.environ for key in _GENERATED):
        raise CommandFailure("conflict", "workspace read entry requires an operator shell")
    if any(getattr(args, key, None) for key in ("fleet", "seed", "json")):
        raise CommandFailure("invalid_argument", "workspace read entry uses only its explicit entry configuration")
    try:
        config = _entry_config(args.root, args.config, args.socket)
    except (InstallationError, OSError, ValueError, RecursionError):
        raise CommandFailure("invalid_argument", "workspace read entry requires an exact owner-only configuration") from None
    except ImportError:
        raise CommandFailure("unavailable", "workspace read entry requires the optional [plane-ui] dependencies") from None
    try:
        from ..plane.owner_read_entry import AttachmentEntryConfig
        if type(config) is AttachmentEntryConfig:
            if args.root is None:
                raise ValueError
            serve(config, args.socket, root=Path(args.root))
        else:
            serve(config, args.socket)
    except ImportError:
        raise CommandFailure("unavailable", "workspace read entry requires the optional [plane-ui] dependencies") from None
    except (OSError, ValueError):
        raise CommandFailure("unavailable", "workspace read entry could not serve on the configured socket") from None
    return CommandOutput({"state": "stopped"}, lines=("Workspace read entry stopped.",))


def _installed_config_paths(root):
    from ..plane.owner_server import _private_directory

    directory = root / "state/owner"
    _private_directory(directory)
    return directory / "workspace-read-entry.json", directory / ".workspace-read-entry.pending"


def check_installed_config(root, config):
    """Refuse a foreign or changed selection before requesting consent."""
    from ..plane.owner_access import AccessDenied

    try:
        path, pending = _installed_config_paths(root)
        if not os.path.lexists(path):
            return
        info = path.lstat()
        # A crash after the hard link but before unlinking the staging name
        # can leave an identical two-link file for an approved retry to recover.
        links = 2 if info.st_nlink == 2 and os.path.samestat(info, pending.lstat()) else 1
        if load_config(path, _expected_links=links) == config:
            return
    except (OSError, ValueError):
        pass
    raise AccessDenied("workspace_entry_config_changed")


def persist_installed_config(root, config):
    """Publish once under the enrollment transaction's writer lock; retry only the identical config."""
    from ..plane.owner_access import AccessDenied
    path, pending = _installed_config_paths(root)
    dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # The only writer uses SQLite BEGIN IMMEDIATE. An interrupted hard-link
        # publication may leave both names for the same private inode.
        if os.path.lexists(pending):
            info = pending.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_nlink != 1 and not (info.st_nlink == 2 and os.path.samestat(info, path.lstat()))):
                raise AccessDenied("workspace_entry_config_changed")
            pending.unlink()
        if os.path.lexists(path):
            if load_config(path) != config:
                raise AccessDenied("workspace_entry_config_changed")
        else:
            data = json.dumps(config_document(config), sort_keys=True, separators=(",", ":")).encode("ascii")
            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(pending, path, follow_symlinks=False)
            finally:
                pending.unlink()
        os.fsync(dirfd)
    finally:
        os.close(dirfd)
