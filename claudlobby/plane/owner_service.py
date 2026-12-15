"""Private owner serving through committed configuration and native enrollment."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import os
from pathlib import Path
import subprocess

from ..activation_state import ActivationError, ActivationRefusal


def service_command(root, cli, config):
    """Validate explicit host configuration, returning literal CLI arguments."""
    from .owner_browser import _origin
    from .owner_ingress import ServePrincipalVerifier
    from .owner_workspace_http import WorkspaceBootstrapConfig

    values = {key: config.get(key) for key in (
        "origin", "tailscale", "tailscale_socket", "socket", "workspace_issuer", "workspace_origin")}
    for key, value in values.items():
        if value is not None and (not isinstance(value, str) or not value or not value.isprintable()):
            raise ValueError(f"host.jobs.plane-owner.{key} must be a nonempty printable string")
    _origin(values["origin"])
    if values["tailscale"] is None:
        raise ValueError("host.jobs.plane-owner.tailscale requires an absolute native executable")
    ServePrincipalVerifier(tailscale_binary=Path(values["tailscale"]),
                           tailscale_socket=Path(values["tailscale_socket"]) if values["tailscale_socket"] else None)
    if values["socket"] is not None and not Path(values["socket"]).is_absolute():
        raise ValueError("host.jobs.plane-owner.socket requires an absolute private socket path")
    if values["workspace_issuer"] is not None or values["workspace_origin"] is not None:
        WorkspaceBootstrapConfig(values["workspace_issuer"], values["workspace_origin"])
    command = [str(cli), "--root", str(root), "host", "owner", "serve"]
    for key, value in values.items():
        if value is not None:
            command.extend(["--" + key.replace("_", "-"), value])
    return command


def unit_socket(unit):
    """Recognize only the bound CLI's exact host-owner command."""
    prefix = (str(Path(unit.argv[0]).with_name("claudlobby")), "--root", str(unit.root),
              "host", "owner", "serve")
    if unit.command[:6] != prefix:
        return None
    arguments = unit.command[6:]
    if len(arguments) % 2 or len(set(arguments[::2])) != len(arguments[::2]):
        raise ActivationRefusal("owner service has malformed frozen arguments")
    options = dict(zip(arguments[::2], arguments[1::2]))
    return Path(options.get("--socket", str(unit.root / "state/plane/owner.sock")))


def preflight(starts, *, managed=()):
    """Refuse foreground conflicts; normal activation quiesces managed units."""
    from .owner_server import check_listener_available, OwnerServerConfigurationError

    for _, _, unit in starts.values():
        path = unit_socket(unit)
        if path is None or (unit.unit, path) in managed:
            continue
        try:
            check_listener_available(path)
        except (OwnerServerConfigurationError, OSError) as exc:
            raise ActivationRefusal(
                "private owner service cannot start: stop the foreground owner server, "
                "inspect its private socket directory, and retry activation") from exc


# Process proof lasts for one synchronous adapter invocation, never a server
# instance/session. Context-local state keeps concurrent requests independent.
_ACTION_PROCESS = ContextVar('owner_action_process', default=None)
_OWNER_API_OPERATION = ContextVar('owner_api_operation', default=None)
_ACTION_SELECTORS = ('BOT_ID', 'BOT_NAME', 'BOT_DIR', 'BOT_SERVICE', 'FLEET_ROOT',
                     'FLEET_NAME', 'CLAUDLOBBY_FLEET', 'CLAUDLOBBY_TIMER_CONTEXT')
_GIT_ACTION_IDENTITY = ('CLAUDLOBBY_ROOT', 'CLAUDLOBBY_INSTALLATION', 'CLAUDLOBBY_CLI',
                        'CLAUDLOBBY_NATIVE_DIR', 'CLAUDLOBBY_LIBRARY_DIR')
_ACTION_MARKERS = ('CLAUDLOBBY_ROOT', 'CLAUDLOBBY_RELEASE_ID', 'CLAUDLOBBY_INSTALLATION')
#: How long a foreground action reads the operator gate again while the unit catalog still moves. Over the
#: owner API on SSH its page gives up after 15 s (45 s for a send, whose own work needs most of that), so the
#: gate's refusal comes first.
ACTION_GATE_SETTLE_S = 5


def _action_context(root, package):
    from .owner_access import AccessDenied

    if any(key in os.environ for key in _ACTION_SELECTORS):
        raise AccessDenied('generated_context_refused')
    if package.installation is None:
        raise AccessDenied('managed_installation_required')
    keys = _GIT_ACTION_IDENTITY
    if any(key in os.environ for key in
            ('CLAUDLOBBY_RELEASE_ID', 'CLAUDLOBBY_ARTIFACT_ID')):
        raise AccessDenied('generated_context_refused')
    return (root, package.native, package.artifact_id,
            tuple((key, os.environ.get(key)) for key in keys))


def check_action_process(root, package):
    """Recheck selectors at each authorization; never inherit another call's proof."""
    from .owner_access import AccessDenied

    context = _action_context(root, package)
    proof = _ACTION_PROCESS.get()
    if proof is not None and proof != context:
        raise AccessDenied('generated_context_refused')
    if any(key in os.environ for key in _ACTION_MARKERS) and proof != context:
        raise AccessDenied('generated_context_refused')


def enrolled_action_process(root, package):
    """Confirm the current invocation proved the enrolled owner service."""
    context = _action_context(root, package)
    return _ACTION_PROCESS.get() == context and all(value for _, value in context[3])


@contextmanager
def owner_api_operation(operation):
    """Bind the policy app task to the compiled SSH operation for its lifetime."""
    token = _OWNER_API_OPERATION.set(operation)
    try:
        yield
    finally:
        _OWNER_API_OPERATION.reset(token)


def ssh_mission_recompose_process(root, package):
    """A proved foreground caller may recompose during a one-operation SSH request."""
    return (_OWNER_API_OPERATION.get() == "action-mission-recompose"
            and _ACTION_PROCESS.get() == _action_context(root, package))


def action_runtime_identity(package):
    """Retain current Git provenance; transitional sealed callers keep their binding."""
    from ..runtime_admission import RuntimeIdentity
    from .owner_access import AccessDenied

    identity = RuntimeIdentity.current()
    if (package.installation is None or identity.installation != package.installation
            or identity.native != package.native or identity.source_revision != package.source_revision
            or identity.artifact_id != package.artifact_id):
        raise AccessDenied('generated_context_refused')
    return identity


# One provenance comparison for CLI and owner adapters; this grants no action.
from ..runtime_admission import runtime_route_matches as action_runtime_matches


def admitted_action(method):
    """Admit direct operators as before; positively prove generated owner service."""
    @wraps(method)
    def invoke(self, *args, **kwargs):
        from ..config_plan import PlanError
        from ..config_units import current_git_declarations
        from ..command_result import CommandFailure
        from ..runtime_admission import GitCurrentRuntime, mutation_admission
        from ..installation import parse_git_unit_argv
        from ..supervision_inventory import Adapter, FileSnapshot, InventoryError, _catalog, collect_enrollment
        from .owner_access import AccessDenied

        context = _action_context(self.root, self.package)
        # Marker-free imported operators retain their existing contract. The
        # public launcher also binds foreground commands to root/installation;
        # those two markers alone do not prove a native owner service.
        if not any(key in os.environ for key in _ACTION_MARKERS):
            return method(self, *args, **kwargs)
        installation = self.package.installation
        foreground = (str(self.root), str(installation.directory), None, None, None)
        if tuple(value for _, value in context[3]) == foreground:
            from ..commands.operator_context import require_operator_context

            # A bot can clear its selectors. Prove external ancestry just as
            # local owner approvals do; matching launcher markers do not grant it.
            try:
                action_runtime_identity(self.package)
                require_operator_context(self.root, settle_s=ACTION_GATE_SETTLE_S)
            except (ActivationError, CommandFailure, OSError) as exc:
                raise AccessDenied('generated_context_refused') from exc
            token = _ACTION_PROCESS.set(context)
            try:
                return method(self, *args, **kwargs)
            finally:
                _ACTION_PROCESS.reset(token)
        try:
            identity = action_runtime_identity(self.package)
            installation = self.package.installation
            expected = (str(self.root), str(installation.directory), str(identity.cli),
                        str(identity.native), str(installation.source / 'library'))
            if not expected[1] or tuple(value for _, value in context[3]) != expected:
                raise AccessDenied('generated_context_refused')
            with mutation_admission(self.root, identity=identity) as current:
                adapter = Adapter(self.package)
                manager = _catalog(adapter.read('svc_inventory_catalog'))[0]
                if not isinstance(current, GitCurrentRuntime) or current.installation != installation:
                    raise AccessDenied('generated_context_refused')
                metadata = {item['source']: item for item in current.snapshot['units']}
                units = [(declaration, metadata[str(declaration.source)]) for declaration in
                         current_git_declarations(current.snapshot, manager)]
                owners = []
                for declaration, item in units:
                    if item['admission'] is None:
                        continue  # a unit template (#2522) has no admission and is never the owner
                    unit = parse_git_unit_argv(item['admission']['argv'])
                    if (item['enroll'] and declaration.scope == 'host'
                            and declaration.fleet is None and declaration.bot is None
                            and declaration.service is None and unit.phase == 'producers'
                            and unit.mode == 'exec' and unit.root == self.root
                            and tuple(dict(declaration.environment).get(key)
                                      for key, _ in context[3]) == expected
                            and unit.command[:6] == (str(identity.cli), '--root',
                                str(self.root), 'host', 'owner', 'serve')
                            and unit_socket(unit) is not None):
                        owners.append((declaration, item))
                if len(owners) != 1:
                    raise AccessDenied('generated_context_refused')
                declaration, item = owners[0]
                frozen = FileSnapshot.read(declaration.source)
                if (frozen.link is not None or frozen.sha256 != item['sha256']
                        or frozen.mode != item['mode']):
                    raise AccessDenied('generated_context_refused')
                inventory = collect_enrollment(self.root, (declaration,), adapter=adapter,
                    only_names=frozenset({declaration.source.name}))
                inventory.require_complete()
                if len(inventory.units) != 1 or len(inventory.units[0].installed) != 1:
                    raise AccessDenied('generated_context_refused')
                enrolled = inventory.units[0]
                if enrolled.generated != frozen:
                    raise AccessDenied('generated_context_refused')
                proof = adapter.call('svc_activation_assert_external', enrolled.installed[0].path,
                                     enrolled.target, str(os.getpid()))
                if proof.returncode != 1:
                    raise AccessDenied('generated_context_refused')
                token = _ACTION_PROCESS.set(context)
                try:
                    return method(self, *args, **kwargs)
                finally:
                    _ACTION_PROCESS.reset(token)
        except (ActivationError, PlanError, InventoryError, OSError,
                subprocess.SubprocessError) as exc:
            raise AccessDenied('generated_context_refused') from exc
    return invoke
