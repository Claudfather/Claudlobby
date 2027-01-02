"""Bounded read of published private bot sessions and recorded activity."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
from typing import TYPE_CHECKING

from .bot_operations import _bind_committed_target, _stop_recorded
from .claude_signin import signed_out
from .config_units import unit_declaration
from .fleet_operations import observe_bound_session
from .paths import tmux_socket_for_bot
from .plane.db import open_ro
from .planned_restart import active as restarting
from .status import _newest_heartbeat_rows, _latest_heartbeats, presence_by_alias
from .stop_record import deliberate_stop
from .supervision_inventory import (Adapter, InventoryError, _catalog, collect_enrollment,
                                    exact_systemd_blocks)

if TYPE_CHECKING:
    from collections.abc import Callable

    from .directory import PublishedDirectory


LOCAL_SECONDS = 5.0
MAX_PROBES = 4
# Refuse drifted configuration artifacts before they can take a worker's budget.
MAX_CONFIG_BYTES = 1024 * 1024
_UNAVAILABLE = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)
_LIVE = {"ready": "up", "absent": "down", "unknown": "sampling"}


#: What one question for a session's process may take, whatever the look before it took.
_PROCESS_S = 5.0


def _adapter(package, deadline, gui=None):
    # The adapter's runner owns the entire process group on timeout. Its
    # selected-GUI form also reuses this runner, including the same deadline.
    def run(command, *, timeout, **kwargs):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("directory observation expired")
        if "svc_bot_bridge_ready" in command:
            # A timeout kills the native process group before its EXIT trap runs.
            with TemporaryDirectory(prefix="session-") as scratch:
                kwargs["env"] = {**kwargs["env"], "TMPDIR": scratch}
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("directory observation expired")
                return Adapter._run(command, timeout=min(remaining, timeout), **kwargs)
        return Adapter._run(command, timeout=min(remaining, timeout), **kwargs)

    return Adapter(package, runner=run, _selected_gui_uid=gui)


class _InventoryStart:
    """One directory inventory, with a fresh catalog at the end."""

    def __init__(self, adapter, initial, filters):
        self.package = adapter.package
        self.call = adapter.call
        self.read = adapter.read
        self._query = adapter.properties
        self.unit_owner = adapter.unit_owner
        self.disabled = adapter.disabled
        self.observe_quiet = adapter.observe_quiet
        self.stopped_members = adapter.stopped_members
        self._catalog = adapter.catalog
        self._initial = initial
        self._filters = filters
        self._properties = None

    def catalog(self):
        if self._initial is None:
            return self._catalog(*self._filters)
        initial, self._initial = self._initial, None
        return initial

    def properties(self, name):
        from .standalone.supervisor import PropertyRead
        # A stalled batch must leave time for independent per-unit retries.
        if len(self._filters) > 1:
            if self._properties is None:
                self._properties = {}
                text = self._query(*self._filters, timeout=1).require()
                self._properties = exact_systemd_blocks(text, self._filters)
            if name not in self._properties:
                # Reject the whole batch. The per-unit retry runs in parallel
                # and must not repeat a stalled request serially here.
                raise InventoryError("incomplete native properties batch")
            return PropertyRead(0, self._properties[name], "")
        return self._query(name, timeout=1)


def _sessions(directory, targets, deadline, pool, process_s=_PROCESS_S):
    if not targets or monotonic() >= deadline:
        return {}
    package = targets[0][0].paths.package
    snapshot = directory.snapshot
    if (package.installation is None or package.source_revision != snapshot["revision"]
            or package.native != package.installation.native):
        return {}
    try:
        adapter = _adapter(package, deadline)
        selected = {context.fleet.name for context in directory.contexts}
        filters = tuple(Path(item["source"]).name for item in snapshot["units"]
                        if item["scope"] == "bot" and item["fleet"] in selected
                        and item["platform"] == "Linux" and item["enroll"])
        initial = adapter.catalog(*filters)
        catalog = _catalog(initial)
        if catalog[0] != "Linux":
            filters = ()
        committed = {item["source"]: item for item in snapshot["units"]
                     if item["scope"] == "bot" and item["fleet"] in selected
                     and item["platform"] == catalog[0]}
        declarations = tuple(unit_declaration(item) for item in committed.values())
    except _UNAVAILABLE:
        return {}

    def enroll(group, native):
        return collect_enrollment(
            targets[0][0].paths.root, group, adapter=native,
            only_names=frozenset(item.source.name for item in group),
            stop_recorded=_stop_recorded, max_unit_bytes=MAX_CONFIG_BYTES).require_complete()

    # Share only a complete, stable inventory in the same native domain.
    # On any issue, isolate the units so healthy peers remain observable.
    shared = None
    group = tuple(declaration for declaration, item in zip(declarations, committed.values(), strict=True)
                  if item["enroll"])
    placement = snapshot.get("supervision")
    # Cross-domain and legacy placement checks can block per bot. Keep those
    # and loaded launchd jobs (one print each) in the worker pool.
    if (len(group) > 1 and placement and placement["domain"] == catalog[1]
            and (filters or not any(d.source.name in catalog[4] for d in group))):
        try:
            # Reserve at least half the remaining native budget for peers
            # if a stopped unit hangs while proving its cgroup is quiet.
            batch = _adapter(package, (monotonic() + deadline) / 2)
            shared = enroll(group, _InventoryStart(batch, initial, filters))
        except _UNAVAILABLE:
            pass

    def probe(context, bot):
        """The bot's session, whether it is there without enrollment, and how to ask for the process in it."""
        fleet, process = context.fleet.name, None
        if monotonic() >= deadline:
            return "unknown", False, process
        try:
            binding = _bind_committed_target(
                context.paths.root, snapshot, context, bot, adapter, catalog, declarations,
                max_unit_bytes=MAX_CONFIG_BYTES)
            process = partial(_process, binding, process_s)
            inventory = shared if binding.adapter is adapter else None
            if inventory is None:
                native = binding.adapter
                if native is adapter:
                    names = (binding.declaration.source.name,) if filters else ()
                    native = _InventoryStart(adapter, initial, names)
                inventory = enroll((binding.declaration,), native)
            units = [u for u in inventory.units if u.declaration.source == binding.declaration.source]
            if len(units) != 1 or monotonic() >= deadline:
                return "unknown", False, process
            actual = units[0].generated
            expected = committed[binding.entry["source"]]
            if (actual.link is not None or actual.path != expected["source"]
                    or actual.resolved != actual.path or actual.sha256 != expected["sha256"]
                    or actual.mode != expected["mode"]):
                return "unknown", False, process
            # Bracket the native probe with config checks so late
            # drift cannot turn an unverified observation into a ready session.
            config = binding.verify_configuration(max_bytes=MAX_CONFIG_BYTES)
            unit, session = observe_bound_session(
                binding, inventory, fleet, bot, socket_deadline=deadline, verified_config=config)
            binding.verify_configuration(max_bytes=MAX_CONFIG_BYTES)
            if monotonic() >= deadline:
                return "unknown", False, process
            return session, session == "ready" and not unit.installed, process
        except _UNAVAILABLE:
            return "unknown", False, process

    return {(ctx.fleet.name, bot): pool.submit(probe, ctx, bot) for ctx, bot in targets}


def _process(binding, seconds: float) -> int | None:
    """The process in the bot's session now, 0 or None when that is not known (``session_process``)."""
    spec, native = binding.spec, binding.adapter
    adapter = _adapter(native.package, monotonic() + seconds, native._selected_gui_uid)
    try:
        return adapter.session_process(spec.bot_dir, spec.label, spec.environment["TMUX_TMPDIR"])
    except _UNAVAILABLE:
        return 0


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


def _absent_activity(bot_dir, root):
    """A bot with no session was stopped on purpose, is down for an update that brings it back, or went down;
    ``unknown`` when its stop record can't tell."""
    try:
        label = tmux_socket_for_bot(bot_dir)  # the unit's label by construction
    except (OSError, ValueError):
        label = ""
    stop = deliberate_stop(bot_dir, label)
    if stop is None:
        return "restarting" if restarting(bot_dir, root) else "down"
    return "stopped" if stop["state"] == "recorded" else "unknown"


def observe_sessions(directory: PublishedDirectory, deadline: float,
                     process_s: float = _PROCESS_S) -> dict[tuple[str, str], tuple[str, Callable]]:
    """Each bot's session as ``observe_bots`` has it, by fleet and bot, with a call that asks tmux for the process
    in it at that moment, in ``process_s`` at most. A bot can start or restart in between, so it is there to be asked
    again."""
    targets = [(ctx, bot) for ctx in directory.contexts for bot in sorted(ctx.fleet.bots)]
    with ThreadPoolExecutor(max_workers=MAX_PROBES) as pool:
        probes = _sessions(directory, targets, deadline, pool, process_s)
    directory.check()
    found = {(ctx.fleet.name, bot): ("unknown", lambda: None) for ctx, bot in targets}
    for key, job in probes.items():
        session, _, process = job.result()
        found[key] = session, process or found[key][1]
    return found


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
        evidence = {bot: sessions.get((fleet.name, bot), ("unknown", False, None))[:2]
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
            if session == "absent":
                activity = _absent_activity(context.paths.bot_runtime(bot), context.paths.root)
            elif signed_out(context.paths.bot_runtime(bot)) is not None:
                activity = "signed_out"
            beat = beats.get(bot.lower())
            items.append({
                "host": "local", "fleet": fleet.name, "bot_id": bot,
                "display_name": fleet.bots[bot].display_name or fleet.bots[bot].name,
                "role": "manager" if bot == fleet.manager else "worker",
                "session": session, "activity": "unknown" if activity == "sampling" else activity,
                "last_heartbeat": beat[0].isoformat() if beat else None,
                "observed_at": observed,
            })
    directory.check()
    return {"items": items, "coverage": coverage, "warnings": warnings, "observed_at": observed}
