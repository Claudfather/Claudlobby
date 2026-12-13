"""Best-effort accidental bot-context guard for operator-only commands.

Trusted local callers remain the boundary. On an activated host, ask the
existing native ancestry owner about each selected installed unit instead of
trusting an environment variable that a child process can unset.
"""

from __future__ import annotations

import os
from pathlib import Path

from ..command_result import CommandFailure


def require_operator_context(root: str | Path | None = None, *, settle_s: float | None = None) -> None:
    """The operator gate: refuse a caller inside generated bot context or a managed unit.

    A read refused while the installed/loaded catalog changed under its inventory
    (``CatalogChanged``: services and timers a Launch or a services restart just started
    are still loading, perhaps with per-unit issues that are the same movement) proves
    nothing either way, so it is read again, whole, after a growing wait, for up to
    ``settle_s`` seconds (``None``: ``supervision_inventory.SETTLE_S``, 120 s); the last
    refusal, which names the units that appeared or went, then stands (``read_settled``).
    A caller whose page gives up sooner passes less, so the refusal comes first. Only a
    later complete read passes. Every other answer is final at once: a bot ancestry, an
    unverifiable unit, any inventory refusal in a read whose catalog held still. Nothing
    is skipped or trusted from an earlier read.
    """
    from ..supervision_inventory import SETTLE_S, read_settled

    read_settled(lambda: _read_operator_context(root), settle_s=SETTLE_S if settle_s is None else settle_s)


def _read_operator_context(root):
    """One whole read of the gate."""
    if any(name in os.environ for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE")):
        raise CommandFailure("conflict", "operation requires an operator shell outside generated bot context")
    if root is None:
        return  # Cold setup has no selected unit ancestry to inspect.

    from ..config_units import current_git_declarations
    from ..context import resolve_paths
    from ..supervision_inventory import Adapter, _catalog, collect_enrollment, is_unit_template

    try:
        root_path = Path(root).expanduser().resolve()
        package = resolve_paths(root=root_path).package
        installation = package.installation
        if installation is None:
            from ..plane.owner_source import fresh_owner_setup
            fresh_owner_setup(root_path, allow_absent=True)
            return  # Cold authoring has no current consumers; execution still requires Git.
        from ..active_config import read_current_config
        snapshot = read_current_config(root_path, installation=installation, revision=package.source_revision)
        adapter = Adapter(package)
        manager, _, _, _, _ = _catalog(adapter.read("svc_inventory_catalog"))
        declarations = current_git_declarations(snapshot, manager)
        inventory = collect_enrollment(root_path, declarations, adapter=adapter).require_complete()
        checked = 0
        for unit in inventory.units:
            if not unit.installed or is_unit_template(unit.target):
                continue  # a template runs nothing, so it can host no caller
            checked += 1
            verdict = adapter.call("svc_activation_assert_external", unit.installed[0].path,
                                   unit.target, str(os.getpid()))
            if verdict.returncode == 1:
                raise CommandFailure("conflict", "operation requires an operator shell outside a managed unit")
            if verdict.returncode != 0:
                raise CommandFailure("unavailable", "operator ancestry could not be verified")
        if not checked:
            raise CommandFailure("unavailable", "selected host has no native unit ancestry evidence")
    except CommandFailure:
        raise
    except (OSError, KeyError, ValueError, RuntimeError) as exc:
        # Name what stopped the read, as the lifecycle doors do (#2487): a drifted unit
        # or a foreign launchd job otherwise reached `host update apply` as this line
        # alone (#2945). The kind, and what is refused, are unchanged.
        from .bot_runtime import failure_cause
        from ..supervision_inventory import UnobservableLoadedJobs
        cause = failure_cause(exc)
        data = {"cause": cause}
        # The displayed cause can lose whole issues at its length limit.
        if isinstance(exc, UnobservableLoadedJobs):
            data["loaded_ownership_unobservable"] = True
        raise CommandFailure("unavailable", f"operator ancestry could not be verified: {cause}",
                             data=data) from exc
