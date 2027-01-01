"""Serial selected-fleet lifecycle and read-only supervision reconciliation.

Each mutation delegates to the single-bot owner, which admits the current
runtime, proves native effects, and preserves stopped or disabled intent.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
import sys
import time

from .standalone.supervision_runtime import assert_private_endpoint_quiet, assert_quiescent
from .activation_state import ActivationError
from .bot_operations import (AskedStart, BotLifecycleError, BotLifecycleResult, LeftAlone,
                             _current_bot_binding, _is_stopping, _start_ahead_of_stop, _stop_recorded,
                             set_bot_running, stops_on_record, watch_start)
from .operation_context import resolve_operation_scope
from .runtime_admission import GitCurrentRuntime, runtime_provenance
from . import planned_restart
from .stop_record import read_stop
from .standalone.supervision_inventory import Adapter, InventoryError, private_socket_path
from .supervision_inventory import collect_enrollment


#: systemd takes a start without waiting for it; launchd has nothing like that.
_TOGETHER = sys.platform.startswith("linux")


class FleetLifecycleError(RuntimeError):
    """A refused or incomplete sweep retains every earlier bot's result."""

    def __init__(self, reason: str, *, completed=(), bot: str | None = None,
                 effect_attempted: bool = False, unavailable: bool = False,
                 release_id: str | None = None, source_revision: str | None = None,
                 config_fingerprint: str | None = None, stops_withdrawn=(), failed=()):
        self.completed = tuple(completed)
        #: every bot that did not come up, where one failure does not end the sweep; ``bot`` is the first of them
        self.failed = tuple(failed) or ((bot,) if bot else ())
        #: bots this start took a waiting stop back from, and then never got to
        self.stops_withdrawn = tuple(stops_withdrawn)
        self.bot = bot
        self.effect_attempted = effect_attempted
        self.unavailable = unavailable
        self.release_id = release_id
        self.source_revision, self.config_fingerprint = source_revision, config_fingerprint
        super().__init__(reason)


@dataclass(frozen=True)
class FleetLifecycleResult:
    fleet: str
    release_id: str | None
    action: str
    workers_only: bool
    completed: tuple[BotLifecycleResult, ...]
    source_revision: str | None = None
    config_fingerprint: str | None = None


@dataclass(frozen=True)
class FleetBotObservation:
    bot: str
    declared: bool
    enrolled: bool
    native_active: str
    session: str
    state: str
    target: str


@dataclass(frozen=True)
class FleetReconcileResult:
    fleet: str
    release_id: str | None
    bots: tuple[FleetBotObservation, ...]
    source_revision: str | None = None
    config_fingerprint: str | None = None


def _scope(root: Path, fleet: str | None, *, mutating: bool):
    destination, origin = resolve_operation_scope(root=root, fleet=fleet)
    if mutating and origin is not None and (origin.fleet.name != destination.fleet.name
                                            or origin.bot_id != destination.fleet.manager):
        raise FleetLifecycleError("only the selected fleet manager may operate its fleet")
    package = destination.paths.package
    if package.installation is None:
        raise FleetLifecycleError("fleet lifecycle requires a managed Git installation")
    from .active_config import read_current_config
    snapshot = read_current_config(destination.paths.root, installation=package.installation,
                                   revision=package.source_revision)
    current = GitCurrentRuntime(package.installation, snapshot["revision"], snapshot["fingerprint"], snapshot)
    return destination, origin, current


def _release_id(current):
    return None


def _targets(destination, *, workers_only: bool) -> tuple[str, ...]:
    manager = destination.fleet.manager
    workers = tuple(sorted(bot for bot in destination.fleet.bots if bot != manager))
    return workers if workers_only else (*workers, manager)


def scope_for_sweep(root: Path, fleet: str | None, *, workers_only: bool):
    """The team, who asks, the running configuration and the bots in order, the lead last."""
    destination, origin, selected = _scope(root, fleet, mutating=True)
    if origin is not None and not workers_only:
        # A manager's own stop cuts off this process; its detached self-restart
        # witnesses only that one bot, not a fleet sweep. Refuse before effects.
        raise FleetLifecycleError("manager-origin fleet lifecycle requires --workers; "
                                  "run the full sweep from an operator process",
                                  release_id=_release_id(selected), **runtime_provenance(selected))
    by = "operator" if origin is None else f"bot:{origin.fleet.name}/{origin.bot_id}"
    return destination, by, selected, _targets(destination, workers_only=workers_only)


def _watched(start: AskedStart, **how) -> BotLifecycleResult:
    """Another command may hold the lock for a moment. The bot comes up all the same, so wait and look again."""
    while True:
        try:
            return watch_start(asked=start, **how)
        except BotLifecycleError as exc:
            if not exc.busy or time.monotonic() >= start.until:
                raise
        time.sleep(1)


def set_fleet_running(*, root: Path, fleet: str | None, action: str,
                      workers_only: bool = False) -> FleetLifecycleResult:
    """Start or restart every bot; a later refusal cannot erase earlier outcomes.

    A restart takes one bot at a time and ends at the first that fails. So does a start on a Mac. On Linux a start
    asks for every bot's start first, the lead last, and only then waits for them one by one. The lock is free
    between two bots, so a stop pressed meanwhile gets in. A bot that fails holds none of the others up.
    A stop that was carried out since the press stands, whichever way the bots are taken.
    """
    if action not in {"start", "restart"} or type(workers_only) is not bool:
        raise FleetLifecycleError("select start or restart and a boolean worker scope")
    asked_ns = time.time_ns()
    destination, _, selected, targets = scope_for_sweep(root, fleet, workers_only=workers_only)
    team = {"root": destination.paths.root, "fleet": destination.fleet.name, "_asked_ns": asked_ns,
            "_expected_provenance": (None, runtime_provenance(selected))}
    together = action == "start" and _TOGETHER
    rows, asked, failed, taken, stops = {}, {}, {}, set(), {}
    if action == "start":
        stops = {bot: stops_on_record(destination.paths.root, destination.paths.bot_runtime(bot)) for bot in targets}

    def refused(reason, bot, exc, **known):
        gone = [name for name in sorted(taken)
                if not _is_stopping(destination.paths.root, destination.fleet.name, name)]
        raise FleetLifecycleError(reason, completed=[rows[name] for name in targets if name in rows],
                                  bot=bot, stops_withdrawn=gone, **known,
                                  release_id=getattr(exc, "release_id", None) or _release_id(selected),
                                  **runtime_provenance(selected)) from exc

    def turn(bot, door):
        try:
            result = door(**team)
        except Exception as exc:
            known = isinstance(exc, BotLifecycleError)
            if (known and not exc.effect_attempted
                    and (exc.skip_reason in {"stopping", "left_alone"}
                         or action == "restart" and exc.skip_reason in {"de_enrolled", "disabled"})):
                # Like the native rolling/weekly restart doors, a deliberately
                # stopped or disabled bot stays untouched; continue past it. So does one
                # that is stopping, for a start too: its stop came later, or is a person's. So does one
                # with a note to leave it alone.
                taken.discard(bot)
                rows[bot] = BotLifecycleResult(
                    destination.fleet.name, bot, exc.release_id or _release_id(selected),
                    exc.target or "", "skipped", False, "not_checked", reason=exc.skip_reason,
                    left_alone=exc.note.data() if isinstance(exc, LeftAlone) else None,
                    **runtime_provenance(selected))
                return
            if getattr(exc, "stop_withdrawn", False):
                taken.add(bot)
            if together:
                failed[bot] = exc
            elif known:
                refused("fleet lifecycle stopped at an unverified bot", bot, exc,
                        effect_attempted=exc.effect_attempted, unavailable=exc.unavailable)
            else:
                refused("fleet lifecycle stopped at unavailable bot evidence", bot, exc, unavailable=True)
            return
        if isinstance(result, AskedStart):
            asked[bot] = result
            if result.stop_withdrawn:
                taken.add(bot)
            return
        rows[bot] = replace(result, stop_withdrawn=True) if bot in taken else result
        taken.discard(bot)

    if action == "start":
        # All of them first: a busy lock can keep the sweep from one bot, while the every-minute
        # job is about to carry out another's older stop.
        for bot in targets:
            if _start_ahead_of_stop(destination.paths.root, destination.fleet.name, bot, asked_ns):
                taken.add(bot)
    for bot in targets:
        turn(bot, partial(set_bot_running, bot=bot, running=True, restart=action == "restart", _ask=together,
                          _stops_known=stops.get(bot)))
    for bot, start in asked.items():
        turn(bot, partial(_watched, start))
    if failed:
        names = tuple(bot for bot in targets if bot in failed)
        refused(f"{', '.join(names)} did not come up", names[0], failed[names[0]], failed=names,
                effect_attempted=any(bot in asked or getattr(exc, "effect_attempted", False)
                                     for bot, exc in failed.items()),
                unavailable=getattr(failed[names[0]], "unavailable", True))
    return FleetLifecycleResult(destination.fleet.name, _release_id(selected), action, workers_only,
                                tuple(rows[bot] for bot in targets), **runtime_provenance(selected))


def _plain_session(config: bytes, label: str, tmpdir: str) -> bool:
    """Only the literal composer form can skip shell config and bridge reads."""
    if b"\0" in config:
        return False
    expected = {b"BOT_SERVICE": label.encode(), b"TMUX_SOCKET": label.encode(),
                b"TMUX_TMPDIR": tmpdir.encode()}
    seen = set()
    for line in config.split(b"\n"):
        key, _, value = line.removeprefix(b"export ").partition(b"=")
        if key == b"TELEGRAM_BOT_HANDLE":
            return False
        if key in expected:
            if key in seen or value != expected[key]:
                return False
            seen.add(key)
    # Older snapshots can omit TMUX_SOCKET and use BOT_SERVICE directly.
    return b"BOT_SERVICE" in seen and b"TMUX_TMPDIR" in seen


def observe_bound_session(binding, inventory, fleet: str, bot: str, *, socket_deadline=None, verified_config=None):
    """Read one exact private session from complete enrollment evidence."""
    adapter = binding.adapter
    entry = binding.entry
    units = [unit for unit in inventory.units if unit.declaration.scope == "bot"
             and unit.declaration.fleet == fleet
             and unit.declaration.bot == bot]
    if (len(units) != 1 or units[0].target != entry["target"]
            or len(units[0].installed) > 1
            or units[0].installed and units[0].installed[0].path != entry["installed"]):
        raise InventoryError("selected bot placement differs from native inventory")
    unit = units[0]
    spec = binding.spec
    if spec.bot_dir != unit.declaration.working_directory:
        raise InventoryError("selected bot directory differs from native inventory")
    tmpdir = spec.environment["TMUX_TMPDIR"]
    session = None
    if verified_config and _plain_session(verified_config, spec.label, tmpdir):
        session = adapter.plain_session(spec.bot_dir, spec.label, tmpdir)
    if session is None:
        observation = adapter.call("svc_bot_session_observe", spec.bot_dir, spec.label,
                                   tmpdir, entry["installed"], entry["target"])
        session = observation.stdout.strip()
        if observation.returncode or session not in {"ready", "absent", "unknown"}:
            raise InventoryError("private bot session observation is unavailable")
    if session == "ready":
        return unit, session
    socket = private_socket_path(tmpdir, spec.label)
    if session == "absent":
        # A negative shell existence check also fails on inaccessible parents.
        try:
            assert_private_endpoint_quiet(socket, target=entry["target"], deadline=socket_deadline)
        except (RuntimeError, OSError):
            session = "unknown"
    elif session == "unknown":
        # A clean stop leaves tmux's socket file (bot stop keeps it), and the
        # observer reads that as unknown. As bot move does, only the kernel
        # proof (inactive exact unit, empty cgroup where witnessed, socket
        # refusing connections) reads it as absent; nothing is removed (#2227).
        try:
            assert_quiescent(adapter, installed_file=Path(entry["installed"]),
                             target=entry["target"], socket_path=socket, socket_deadline=socket_deadline)
            session = "absent"
        except (RuntimeError, OSError):
            pass
    return unit, session


def reconcile_fleet(*, root: Path, fleet: str | None, bot: str | None = None,
                    adapter: Adapter | None = None) -> FleetReconcileResult:
    """Report declared, enrolled, native-active and private-session evidence separately."""
    destination, _, selected = _scope(root, fleet, mutating=False)
    if bot is not None and bot not in destination.fleet.bots:
        raise FleetLifecycleError("bot is not declared in the selected fleet")
    bindings = {}
    # The single-bot owner already binds committed placement, native domain,
    # generated bytes and bot.conf. Reconciliation uses those same checks.
    for name in ((bot,) if bot is not None else _targets(destination, workers_only=False)):
        try:
            binding = _current_bot_binding(destination.paths.root, selected, destination, name, adapter)
            binding.verify_configuration()
        except (BotLifecycleError, ValueError, OSError) as exc:
            raise FleetLifecycleError("fleet reconciliation has unavailable committed bot evidence",
                                      bot=name, unavailable=True, **runtime_provenance(selected)) from exc
        bindings[name] = binding
        adapter = binding.adapter
    declarations = next(iter(bindings.values())).declarations
    platform = next(iter(bindings.values())).manager
    bot_names = frozenset(declaration.source.name for declaration in declarations
                          if declaration.scope == "bot" and declaration.fleet == destination.fleet.name
                          and (bot is None or declaration.bot == bot))
    inventory = collect_enrollment(destination.paths.root, declarations, adapter=adapter,
                                   only_names=bot_names,
                                   stop_recorded=_stop_recorded).require_complete()
    completed = []
    for bot in ((bot,) if bot is not None else _targets(destination, workers_only=False)):
        try:
            binding = bindings[bot]
            entry, spec = binding.entry, binding.spec
            unit, session = observe_bound_session(binding, inventory, destination.fleet.name, bot)
            enrolled = bool(unit.installed)
            active = dict(unit.properties).get("ActiveState", "unknown")
            if active not in {"active", "inactive", "unknown"}:
                raise InventoryError("native active state is unfamiliar")
            # #2243 F8: the stop door's record beside no enrolled unit and no ready
            # session is a deliberate stop, whatever the probe could tell (absent,
            # or unknown where the quiet proof fails); the session field says which.
            stopped = not enrolled and session != "ready" and read_stop(spec.bot_dir) is not None
            # An update stopping this bot to bring it back is neither a fault nor a stop.
            restarting = not stopped and session != "ready" and planned_restart.active(
                spec.bot_dir, destination.paths.root) is not None
            state = ("stopped" if stopped else "restarting" if restarting else
                     "indeterminate" if session == "unknown" or active == "unknown" else
                     "healthy" if enrolled and session == "ready" else
                     "orphan" if session == "ready" else
                     "missing" if enrolled else "unsupervised_down")
            completed.append(FleetBotObservation(bot, True, enrolled, active, session,
                                                 state, entry["target"]))
        except (ActivationError, InventoryError, OSError) as exc:
            raise FleetLifecycleError("fleet reconciliation stopped at unavailable bot evidence",
                                      completed=completed, bot=bot,
                                      unavailable=True,
                                      release_id=_release_id(selected), **runtime_provenance(selected)) from exc
    from .active_config import read_current_config
    if read_current_config(destination.paths.root, installation=selected.installation,
                           revision=selected.revision) != selected.snapshot:
        raise FleetLifecycleError("committed fleet configuration changed during reconciliation",
                                  completed=completed, unavailable=True, **runtime_provenance(selected))
    return FleetReconcileResult(destination.fleet.name, _release_id(selected), tuple(completed),
                                **runtime_provenance(selected))
