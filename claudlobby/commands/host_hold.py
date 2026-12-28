"""Public `host hold set` and `lift` (#2160): the operator holds new heavy runs on this computer.

The hold is one file that the heavy-job slot reads. `heavy-slot.py` owns its format, so both commands
load that script. Both refuse a bot session, and each changes the file first and then records the row.
"""

import os
import socket
import time
from uuid import uuid4

from ..command_result import CommandFailure, CommandOutput

_REASON_MAX, _BY_MAX = 200, 64


def dispatch(args) -> CommandOutput:
    from ..context import resolve_paths
    from ..paths import InvalidPathSelector, load_lib_module
    from .operator_context import require_operator_context

    if args.seed or args.fleet is not None:
        raise CommandFailure("invalid_argument", "a host hold belongs to this computer and to no team: "
                                                 "leave --fleet and --seed out")
    lifting = args.public_command == "host.hold.lift"
    if not lifting:
        require_operator_context()  # the quick check: a very busy computer can still be held
    try:
        paths = resolve_paths(root=args.root)
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid root selector") from exc
    if lifting:
        require_operator_context(paths.root)
    slot = load_lib_module(paths.lib, "heavy-slot.py")
    if slot is None:
        raise CommandFailure("unavailable", "the script of the heavy-job slot cannot be read")
    return (_lift if lifting else _set)(args, paths.root, slot, slot.slot_dir(paths.root), time.time())


def _set(args, root, slot, d, now) -> CommandOutput:
    reason, by = _line(args.reason, "reason", _REASON_MAX), _line(args.by, "by", _BY_MAX)
    minutes = slot.HOLD_DEFAULT_MIN if args.minutes is None else args.minutes
    if not 1 <= minutes <= slot.HOLD_MAX_MIN:
        raise CommandFailure("invalid_argument",
                             f"--minutes is 1 to {slot.HOLD_MAX_MIN}: every hold ends by itself")
    try:
        until = slot.write_host_hold(d, reason, by, minutes, now)
    except OSError as exc:
        raise CommandFailure("unavailable", f"the hold is NOT set: {exc.strerror or exc}") from exc
    lines = [f"Host hold set: until {slot.hold_when(until, now)} no new heavy run starts that asks this "
             "computer's heavy-job slot.",
             "It holds whoever asks the slot: a bot with heavy_slot: true, and any `heavy-slot.py run`. "
             "A run under way finishes, and other commands run as before."]
    if (d / "disabled").exists():
        lines.append(f"{d / 'disabled'} stands, so the hook is off: only an explicit run is held.")
    lines.append("To lift it: claudlobby host hold lift --by NAME")
    data = {"until": _stamp(slot, until)}
    _record(root, "host_hold_set", {"reason": reason, "by": by, "until": data["until"]}, "set", data, lines)
    return CommandOutput(data, lines=tuple(lines))


def _lift(args, root, slot, d, now) -> CommandOutput:
    by = _line(args.by, "by", _BY_MAX)
    hold = slot.host_hold(d, now)
    none = "no host hold stands on this computer. A render hold is another thing: see heavy-slot.py lift-hold"
    if hold is None:
        raise CommandFailure("not_found", none)
    try:
        os.unlink(d / slot.HOLD_FILE)
    except OSError as exc:
        raise CommandFailure("unavailable", f"the hold is NOT lifted: {exc.strerror or exc}") from exc
    if not hold.standing and hold.until <= now:
        raise CommandFailure("not_found", f"{none}. The file of an ended hold is removed.")
    since = None if hold.entry is None else _stamp(slot, hold.entry["set_at"])
    data = {"hold_since": since}
    lines = [f"Host hold lifted. It would have stood until {slot.hold_when(hold.until, now)}."]
    _record(root, "host_hold_lifted", {"by": by, "hold_since": since}, "lifted", data, lines)
    return CommandOutput(data, lines=tuple(lines))


def _line(value: str, flag: str, limit: int) -> str:
    value = value.strip()
    if not value or len(value) > limit or not value.isprintable():
        raise CommandFailure("invalid_argument", f"--{flag} is one line of 1 to {limit} characters")
    return value


def _stamp(slot, epoch: float) -> str:
    return time.strftime(slot.HOLD_TIME, time.gmtime(epoch))


def _record(root, kind: str, row: dict, done: str, data: dict, lines: list) -> None:
    """One row of no team. The file is already changed: a record that fails is said, never undone."""
    from ..plane import emit_api
    from ..plane.fleet_events import fleet_event_request
    from ..runtime_admission import RuntimeIdentity, mutation_admission

    try:
        with mutation_admission(root, identity=RuntimeIdentity.current(),
                                expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")):
            emit_api.emit_batch(root, [fleet_event_request(
                kind, fleet="_host", subject_kind="host", subject=socket.gethostname(), source="host-hold",
                key=str(uuid4()), data=row)], require_commit=True)
    except Exception as exc:  # the type only: a message can carry what a config holds
        raise CommandFailure("recording_degraded", f"the hold is {done}, not recorded ({type(exc).__name__})",
                             data=data, partial_lines=tuple(lines)) from exc
