"""Best-effort accidental bot-context guard for operator-only commands.

Trusted local callers remain the boundary. On an activated host, ask the
existing native ancestry owner about each selected installed unit instead of
trusting an environment variable that a child process can unset.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

from ..command_result import CommandFailure


def require_operator_context(root: str | Path | None = None, *, settle_s: float | None = None,
                             puts_back: bool = False) -> None:
    """The operator gate: refuse a caller inside generated bot context or a managed unit.

    A read refused while the installed/loaded catalog changed under its inventory
    (``CatalogChanged``: services and timers a Launch or a services restart just started
    are still loading, perhaps with per-unit issues that are the same movement) proves
    nothing either way, so it is read again, whole, after a growing wait; the last
    refusal, which names the units that appeared or went, then stands (``read_settled``),
    with a hint to run the command again. On a Mac any job that comes or goes counts,
    and a new process or exit status of a declared one.

    A whole read refused only because loaded jobs could not be observed
    (``UnobservableLoadedJobs``, which a Mac can raise while Spotlight indexes) is also
    read again, a few times within a few seconds (``read_observed``). A refusal that stands
    keeps its message and data, and its hint names the jobs and the number of reads.

    Both kinds of re-read share one budget, ``settle_s`` seconds from the gate's start
    (``None``: ``supervision_inventory.SETTLE_S``, 120 s): no re-read starts once it is
    spent, and a refusal then stands, so the gate answers within ``settle_s`` plus one
    whole read. A caller whose page gives up sooner passes less, so the refusal comes first.

    Only a later complete read passes. Every other answer is final at once: a bot
    ancestry, an unverifiable unit, any other inventory refusal (alone or beside an
    unobservable job) in a read whose catalog held still. Nothing is skipped or trusted
    from an earlier read.

    ``puts_back`` is for `config apply`, which writes a missing published service file again.
    Such a file then refuses nothing here, as long as the service manager's copy is the
    published one, or the unit has none there and is not loaded.
    """
    from .. import supervision_inventory as inventory

    reads = 0

    def read():
        nonlocal reads
        reads += 1
        try:
            return _read_operator_context(root, puts_back=puts_back)
        except subprocess.TimeoutExpired as exc:
            raise CommandFailure(
                "unavailable", "operator ancestry could not be verified: this computer's service manager "
                               f"gave no answer within {exc.timeout:g} seconds",
                hint="the computer may be very busy: run the command again") from exc

    try:
        inventory.read_observed(read, settle_s=inventory.SETTLE_S if settle_s is None else settle_s)
    except CommandFailure as failure:
        unobservable = inventory.unobservable_jobs(failure)
        if unobservable is not None:
            raise CommandFailure(
                "unavailable", failure.error.message, data=failure.data,
                hint=f"{reads} reads found only loaded jobs whose ownership could not be observed "
                     f"({unobservable}); on a Mac this can last while Spotlight indexes: retry",
            ) from unobservable
        if inventory._moved(failure):
            raise CommandFailure(
                failure.error.code, failure.error.message, data=failure.data,
                hint=f"services or apps kept starting or stopping during the check ({reads} "
                     f"{'read' if reads == 1 else 'reads'}): run the command again") from failure.__cause__
        raise


def _read_operator_context(root, *, adapter=None, puts_back=False):
    """One whole read of the gate, with an adapter of its own unless the caller brings one.

    Its own adapter reads a Mac's launchd jobs in groups, as the update forecast does
    (``batch_launchd``): the same questions and parsers, a few processes, and one fresh job
    list for the ancestry questions. Linux already answers in a few processes and keeps that way.
    """
    if any(name in os.environ for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE")):
        raise CommandFailure("conflict", "operation requires an operator shell outside generated bot context")
    if root is None:
        return  # Cold setup has no selected unit ancestry to inspect.

    from ..config_units import UnitDriftError, current_git_declarations
    from ..context import resolve_paths
    from ..supervision_inventory import Adapter, _catalog, collect_enrollment, is_unit_template

    try:
        root_path = Path(root).expanduser().resolve()
        package = resolve_paths(root=root_path).package if adapter is None else adapter.package
        installation = package.installation
        if installation is None:
            from ..plane.owner_source import fresh_owner_setup
            fresh_owner_setup(root_path, allow_absent=True)
            return  # Cold authoring has no current consumers; execution still requires Git.
        from ..active_config import read_current_config
        snapshot = read_current_config(root_path, installation=installation, revision=package.source_revision)
        own = adapter is None
        if own:
            adapter = Adapter(package)
        catalog = adapter.read("svc_inventory_catalog")
        manager, _, _, _, _ = _catalog(catalog)
        one_pass = getattr(adapter, "one_pass", None)
        if one_pass is not None:
            if own:
                adapter.batch_launchd = manager == "Darwin"
            adapter = one_pass(catalog)  # the same reads, in a few processes
        absent = {} if puts_back else None
        declarations = current_git_declarations(snapshot, manager, absent)
        inventory = collect_enrollment(root_path, declarations, adapter=adapter, absent=absent).require_complete()
        # a template runs nothing, so it can host no caller
        units = [unit for unit in inventory.units if unit.installed and not is_unit_template(unit.target)]
        for status in _external_statuses(adapter, units, str(os.getpid())):
            if status == 1:
                raise CommandFailure("conflict", "operation requires an operator shell outside a managed unit")
            if status != 0:
                raise CommandFailure("unavailable", "operator ancestry could not be verified")
        if not units:
            raise CommandFailure("unavailable", "selected host has no native unit ancestry evidence")
        return snapshot, inventory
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
        if isinstance(exc, UnitDriftError):  # the files are all there is to say
            raise CommandFailure("unavailable", cause, data=data, hint=exc.way_out) from exc
        raise CommandFailure("unavailable", f"operator ancestry could not be verified: {cause}", data=data) from exc


def _external_statuses(adapter, units, caller):
    """Each unit's ``svc_activation_assert_external`` status, in order: 0 external, 1 it hosts the caller.

    One ``svc_activation_assert_external_each`` asks about every unit, as that verb asks about
    one; an answer other than one 0, 1 or 3 per unit is set aside, and each unit is then asked
    alone, in order, until one is not external.
    """
    if not units:
        return
    pairs = [(str(unit.installed[0].path), unit.target) for unit in units]
    batch = adapter.call("svc_activation_assert_external_each", caller,
                         *(part for pair in pairs for part in pair), timeout=30 * len(pairs))
    lines = (getattr(batch, "stdout", None) or "").split("\n")
    if (getattr(batch, "returncode", None) == 0 and len(lines) == len(pairs) + 1 and lines[-1] == ""
            and all(line in ("0", "1", "3") for line in lines[:-1])):
        yield from (int(line) for line in lines[:-1])
        return
    for path, target in pairs:
        yield adapter.call("svc_activation_assert_external", path, target, caller).returncode
