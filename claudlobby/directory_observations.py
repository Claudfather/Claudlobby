"""Bounded read of published private bot sessions and recorded activity."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
from typing import TYPE_CHECKING

from .bot_operations import _bind_committed_target, _stop_recorded
from .config_units import unit_declaration
from .fleet_operations import observe_bound_session
from .plane.db import open_ro
from .status import _newest_heartbeat_rows, _latest_heartbeats, presence_by_alias
from .supervision_inventory import Adapter, _catalog, collect_enrollment

if TYPE_CHECKING:
    from .directory import PublishedDirectory


LOCAL_SECONDS = 5.0
MAX_PROBES = 4
# Refuse drifted configuration artifacts before they can take a worker's budget.
MAX_CONFIG_BYTES = 1024 * 1024
_UNAVAILABLE = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)
_LIVE = {"ready": "up", "absent": "down", "unknown": "sampling"}


def _adapter(package, deadline):
    # The adapter's runner owns the entire process group on timeout. Its
    # selected-GUI form also reuses this runner, including the same deadline.
    def run(command, *, timeout, **kwargs):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("directory observation expired")
        if "svc_bot_session_observe" in command:
            # A timeout kills the native process group before its EXIT trap runs.
            with TemporaryDirectory(prefix="session-") as scratch:
                kwargs["env"] = {**kwargs["env"], "TMPDIR": scratch}
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("directory observation expired")
                return Adapter._run(command, timeout=min(remaining, timeout), **kwargs)
        return Adapter._run(command, timeout=min(remaining, timeout), **kwargs)

    return Adapter(package, runner=run)


class _InventoryStart:
    """Reuse a catalog only at the start of one target's ownership check.

    Each inventory still re-reads the native manager at the end. This wrapper
    never crosses bootstrap domains and is private to this read-only probe.
    """

    def __init__(self, adapter, initial):
        self.package = adapter.package
        self.call = adapter.call
        self._read = adapter.read
        self._initial = initial

    def read(self, function, *args):
        if function == "svc_inventory_catalog" and self._initial is not None:
            initial, self._initial = self._initial, None
            return initial
        return self._read(function, *args)


def _sessions(directory, targets, deadline, pool):
    if not targets or monotonic() >= deadline:
        return {}
    package = targets[0][0].paths.package
    snapshot = directory.snapshot
    if (package.installation is None or package.source_revision != snapshot["revision"]
            or package.native != package.installation.native):
        return {}
    try:
        adapter = _adapter(package, deadline)
        initial = adapter.read("svc_inventory_catalog")
        catalog = _catalog(initial)
        selected = {context.fleet.name for context in directory.contexts}
        committed = {item["source"]: item for item in snapshot["units"]
                     if item["scope"] == "bot" and item["fleet"] in selected
                     and item["platform"] == catalog[0]}
        declarations = tuple(unit_declaration(item) for item in committed.values())
    except _UNAVAILABLE:
        return {}

    def probe(context, bot):
        if monotonic() >= deadline:
            return "unknown", False
        try:
            binding = _bind_committed_target(context.paths.root, snapshot, context, bot,
                                             adapter, catalog, declarations,
                                             max_unit_bytes=MAX_CONFIG_BYTES)
            if monotonic() >= deadline:
                return "unknown", False
            # Share the host catalog and declarations, but require independent
            # installed/effective ownership so one bad unit cannot veto a peer.
            native = (_InventoryStart(adapter, initial)
                      if binding.adapter is adapter else binding.adapter)
            inventory = collect_enrollment(
                context.paths.root, (binding.declaration,), adapter=native,
                only_names=frozenset({binding.declaration.source.name}),
                stop_recorded=_stop_recorded, max_unit_bytes=MAX_CONFIG_BYTES).require_complete()
            # Inventory ownership and stability still need the committed bytes.
            if len(inventory.units) != 1 or monotonic() >= deadline:
                return "unknown", False
            actual = inventory.units[0].generated
            expected = committed[binding.entry["source"]]
            if (actual.link is not None or actual.path != expected["source"]
                    or actual.resolved != actual.path or actual.sha256 != expected["sha256"]
                    or actual.mode != expected["mode"]):
                return "unknown", False
            # The native helper consults bot.conf. Bracket that read so late
            # drift cannot turn an unverified observation into a ready session.
            binding.verify_configuration(max_bytes=MAX_CONFIG_BYTES)
            unit, session = observe_bound_session(
                binding, inventory, context.fleet.name, bot, socket_deadline=deadline)
            binding.verify_configuration(max_bytes=MAX_CONFIG_BYTES)
            if monotonic() >= deadline:
                return "unknown", False
            return session, session == "ready" and not unit.installed
        except _UNAVAILABLE:
            return "unknown", False

    return {(ctx.fleet.name, bot): pool.submit(probe, ctx, bot) for ctx, bot in targets}


def _heartbeats(context, deadline):
    """Bound both SQLite lock waits and query work. No history or transcripts."""
    remaining = deadline - monotonic()
    if remaining <= 0:
        return {}
    conn, _ = open_ro(context.paths.root, timeout=min(remaining, 0.05))
    if conn is None:
        return {}
    with closing(conn):
        conn.set_progress_handler(lambda: monotonic() >= deadline, 1000)
        try:
            return _newest_heartbeat_rows(conn, context.fleet.name,
                                          {b.lower() for b in context.fleet.bots})
        except (sqlite3.Error, OSError, ValueError):
            return {}


def observe_bots(directory: PublishedDirectory, deadline: float | None = None) -> dict:
    """Return unfiltered rows under a monotonic observation budget.

    Budgeted probes assume responsive local storage for filesystem calls.
    """
    deadline = monotonic() + LOCAL_SECONDS if deadline is None else deadline
    targets = [(ctx, bot) for ctx in directory.contexts for bot in sorted(ctx.fleet.bots)]
    # Read telemetry while the native probes run. A hung unit should not
    # lose activity for the entire host. Join every worker before returning.
    def read_activity():
        return {ctx.fleet.name: _heartbeats(ctx, deadline) for ctx in directory.contexts}

    with ThreadPoolExecutor(max_workers=MAX_PROBES) as pool:
        telemetry = pool.submit(read_activity)
        probes = _sessions(directory, targets, deadline, pool)
    recorded = telemetry.result()
    sessions = {key: job.result() for key, job in probes.items()}
    now = datetime.now(timezone.utc)
    observed = now.isoformat()
    coverage = dict(declared=len(targets), ready=0, absent=0, unknown=0)
    items, warnings = [], []
    for context in directory.contexts:
        fleet = context.fleet
        rows = recorded[fleet.name]
        evidence = {bot: sessions.get((fleet.name, bot), ("unknown", False))
                    for bot in sorted(fleet.bots)}
        live = {bot: _LIVE[session] for bot, (session, _) in evidence.items()}
        try:
            presence = presence_by_alias(fleet.name, rows, live, now)
            beats = _latest_heartbeats(None, fleet.name, rows)
        except (TypeError, ValueError, OverflowError, RecursionError):
            presence = presence_by_alias(fleet.name, {}, live, now)
            beats = {}
        for bot, (session, orphan) in evidence.items():
            coverage[session] += 1
            if orphan:
                warnings.append(f"{fleet.name}/{bot} has a ready session without enrollment")
            activity = presence[f"bot:{fleet.name}/{bot}".lower()].presence
            beat = beats.get(bot.lower())
            items.append({
                "host": "local", "fleet": fleet.name, "bot_id": bot,
                "display_name": fleet.bots[bot].name,
                "role": "manager" if bot == fleet.manager else "worker",
                "session": session, "activity": "unknown" if activity == "sampling" else activity,
                "last_heartbeat": beat[0].isoformat() if beat else None,
                "observed_at": observed,
            })
    directory.check()
    return {"items": items, "coverage": coverage, "warnings": warnings, "observed_at": observed}
