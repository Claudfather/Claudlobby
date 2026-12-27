"""`fleet stop`: every bot of a team finishes its step and stops, its lead last.

Every stop is written down first (`stop_request`), then each is tried, so a closed page or a
restarted computer loses nothing and one bot that cannot stop yet holds up only the lead. The
every-minute job goes on with what is left (`bot_stop.carry_out`), where the lead's own part
waits for its team, or is taken back because one of its bots runs on.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from . import bot_stop, leave_alone, stop_request
from .bot_leave_alone import take_away
from .bot_operations import BotLifecycleError, BotLifecycleResult, LeftAlone, stop_label
from .fleet_operations import FleetLifecycleError, FleetLifecycleResult, scope_for_sweep
from .runtime_admission import runtime_provenance
from .stop_record import read_stop


@dataclass(frozen=True)
class FleetStopCancelResult:
    fleet: str
    workers_only: bool
    #: per bot: kept, begun (being stopped now), stopped (it was down already), running (it had
    #: no stop), refused (a person's stop, and a bot asks), or failed (it could not be read or changed)
    bots: tuple[tuple[str, str], ...]
    #: the lead that keeps running too, when only its workers' stops were taken back
    lead_kept: str | None = None


def stop_fleet(*, root: Path, fleet: str | None, workers_only: bool = False,
               now: bool = False, past_notes: bool = False) -> FleetLifecycleResult:
    """A bot with a note to leave it alone (leave_alone.py) is left out, and then the lead runs on with it, as it
    stops only after its whole team. ``past_notes`` is the website's: it stops them too and ends the notes."""
    destination, by, selected, targets = scope_for_sweep(root, fleet, workers_only=workers_only)
    root, fleet, lead = destination.paths.root, destination.fleet.name, destination.fleet.manager
    notes = {} if past_notes else {bot: note for bot in targets if (
        note := leave_alone.standing(destination.paths.bot_runtime(bot))) is not None}
    kept_by = next((bot for bot in targets if bot in notes and bot != lead), None)
    if not now:
        _record(root, fleet, destination,
                [bot for bot in targets if bot not in notes and not (bot == lead and kept_by)], by)
    if past_notes:
        _end_notes(destination, targets, by)
    rows, failed = [], []

    def left_out(bot):
        keeps_lead = bot == kept_by and lead in targets and lead not in notes and _state(destination, lead) == "running"
        return BotLifecycleResult(
            fleet, bot, None, "", "skipped", False, "not_checked", reason="left_alone", left_alone=notes[bot].data(),
            lead_kept=lead if keeps_lead else None)

    for bot in targets:
        if bot in notes:
            rows.append(left_out(bot))
            continue
        if bot == lead and kept_by:
            rows.append(BotLifecycleResult(fleet, bot, None, "", _state(destination, bot), False, "not_checked"))
            continue
        try:
            row = (bot_stop.stop_bot(root=root, fleet=fleet, bot=bot, now=True, past_note=past_notes) if now
                   else bot_stop.carry_out(root=root, fleet=fleet, bot=bot))
        except LeftAlone as exc:  # --now, and the note came after the look above
            notes[bot] = exc.note
            kept_by = kept_by or (bot if bot != lead else None)
            row = left_out(bot)
        except bot_stop.StopPending as exc:  # --now, and it is not down yet
            row = BotLifecycleResult(fleet, bot, None, "", "stopping", False, "not_checked", reason=str(exc),
                                     waits_for=exc.waits_for, waits_on=exc.waits_on,
                                     nobody_looks=exc.nobody_looks or None)
            failed.append((bot, exc))
        except Exception as exc:  # its text can hold private values: the command names only what it may
            row = BotLifecycleResult(fleet, bot, None, getattr(exc, "target", None) or "", "unverified", False,
                                     "not_checked")
            failed.append((bot, exc))
        if isinstance(row, bot_stop.StopCancelResult) or row.state == "running":
            # The every-minute job was faster, or somebody took it back meanwhile.
            row = BotLifecycleResult(fleet, bot, None, "", _state(destination, bot), False, "not_checked")
        rows.append(row)
    if failed:
        names = ", ".join(bot for bot, _ in failed)
        kept = [row.bot for row in rows if row.state == "running"]
        bot, first = failed[0]
        raise FleetLifecycleError(
            f"not every bot is down: {names}" if now else
            f"a stop did not work for {names}. The others go on, and what is still on record is tried again "
            "every minute" + "".join(f"; {bot} keeps running" for bot in kept), completed=rows, bot=bot,
            failed=[bot for bot, _ in failed],
            effect_attempted=any(getattr(exc, "effect_attempted", False) for _, exc in failed),
            unavailable=getattr(first, "unavailable", True),
            **runtime_provenance(selected)) from first
    return FleetLifecycleResult(fleet, None, "stop", workers_only, tuple(rows), **runtime_provenance(selected))


def record_fleet_stop(*, root: Path, fleet: str | None) -> None:
    """Write the whole team's stop down and touch no bot: every bot's, or none. For whoever then cuts the
    team off: when that is cut short, nobody runs on, since the every-minute job has a stop for each.
    It goes past every note to leave a bot alone, and ends it."""
    destination, by, _, targets = scope_for_sweep(root, fleet, workers_only=False)
    _record(destination.paths.root, destination.fleet.name, destination, targets, by)
    _end_notes(destination, targets, by)


def _end_notes(destination, targets, by: str) -> None:
    for bot in targets:
        try:
            take_away(destination.paths.root, destination.fleet.name, bot, destination.paths.bot_runtime(bot), by=by)
        except leave_alone.LeaveAloneError:
            pass  # it can't be removed; the stop goes past it all the same


def _state(destination, bot: str) -> str:
    """Of a bot with no stop on record."""
    return "running" if read_stop(destination.paths.bot_runtime(bot)) is None else "stopped"


def _record(root: Path, fleet: str, destination, targets, by: str) -> None:
    """All or none: whoever reads "refused" must not find half a team stopped later. The lead
    comes last, so no look finds it with a bot of its team that has no stop yet."""
    mine, written = str(uuid4()), []
    lead = destination.fleet.manager
    labels = {bot: stop_label(destination, bot) for bot in targets}
    try:
        for bot, label in labels.items():
            written.append(label)
            stop_request.ask(root, label, request_id=mine, fleet=fleet, bot=bot, mode=stop_request.AFTER_STEP,
                             by=by, team=bot == lead)
    except BaseException as exc:  # also when the run itself is ended here
        for label in written:
            try:
                standing = stop_request.read_request(root, label)
                if standing is not None and standing.request_id == mine:
                    stop_request.withdraw(root, label, asked=standing)
            except (OSError, stop_request.StopRequestError):
                pass
        if not isinstance(exc, (OSError, stop_request.StopRequestError)):
            raise
        why = f": {exc}" if isinstance(exc, stop_request.StopRequestError) else ""  # fixed words
        raise FleetLifecycleError(f"the team's stop could not be recorded, so nothing was stopped{why}",
                                  bot=bot, unavailable=True) from exc


def cancel_fleet_stop(*, root: Path, fleet: str | None, workers_only: bool = False) -> FleetStopCancelResult:
    """Take back every stop that still waits, whoever pressed it and for whichever bot. Starts none."""
    destination, _, _, targets = scope_for_sweep(root, fleet, workers_only=workers_only)
    outcomes, kept, failed = {}, None, {}
    for bot in reversed(targets):  # the lead first: its team's bots would take its stop back themselves
        try:
            result = bot_stop.cancel_stop(root=destination.paths.root, fleet=destination.fleet.name, bot=bot)
            outcome, kept = result.outcome, kept or result.lead_kept
        except BotLifecycleError as exc:
            if not isinstance(exc.__cause__, stop_request.StopRequestDenied):
                failed[bot] = exc
            outcome = "failed" if bot in failed else "refused"
        except OSError as exc:
            failed[bot], outcome = exc, "failed"
        if outcome == "none_pending":
            outcome = _state(destination, bot)
        outcomes[bot] = "kept" if outcome == "cancelled" else outcome
    result = FleetStopCancelResult(destination.fleet.name, workers_only,
                                   tuple((bot, outcomes[bot]) for bot in targets), kept)
    if failed:
        names = [bot for bot in targets if bot in failed]
        first = failed[names[0]]
        why = f": {first}" if isinstance(first, BotLifecycleError) else ""  # an OSError is named by the command
        error = FleetLifecycleError(f"the stop was not taken back for {', '.join(names)}{why}", bot=names[0],
                                    unavailable=getattr(first, "unavailable", True),
                                    stops_withdrawn=[bot for bot in targets if outcomes[bot] == "kept"])
        error.cancelled = result
        raise error from first
    return result
