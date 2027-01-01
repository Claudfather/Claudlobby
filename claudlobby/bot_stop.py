"""`bot stop`: let a bot finish its step, then stop it (`--now` cuts the step).

The stop is written down first (`stop_request`), then tried. A bot with nothing running
stops in the same call. One in the middle of a step is left alone, and the every-minute
job (keepalive-all.sh, `bot stop BOT --carry-out`) looks again until the step ends. The
stop itself is `bot_operations.set_bot_running`, under its lock and with its proof.

- A stop that cannot be made this moment, because another command or an update is
  restarting bots, stays on record and is carried out after it; an update leaves such a
  bot down (`update_operation._asked_to_stop`). While an update replaces
  the code itself, the launcher refuses every command before this runs: then nothing is
  recorded, and the stop has to be asked for again.
- A stop refused before anything was stopped leaves nothing behind, unless it was already
  waiting or somebody joined it meanwhile: whoever reads "refused" must not find the bot
  stopped a minute later, and whoever reads "recorded" must not find it running.
- The every-minute job runs as the operator, so it lends its authority to nobody: it takes
  only a stop on record, and a bot that asked must still lead that team.
- Every command here refuses a bot its team no longer declares. `bot remove` does nothing
  today (#2947); whoever builds it has to clear the bot's stop too, or a bot declared
  again under the same name would meet it.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import time
from uuid import uuid4

from . import bot_operations, planned_restart, stop_request
from .activation_state import ActivationError
from .bot_operations import BotLifecycleError, BotLifecycleResult, SessionStillExiting, check_operator, stop_label
from .operation_context import resolve_operation_scope
from .stop_record import StopRecordError, check_reason, read_stop
from .stop_request import AFTER_STEP, NOW, StopRequest, StopRequestDenied, StopRequestError


class StopPending(BotLifecycleError):
    """`--now` did not stop the bot this moment; a stop is on record and comes next."""
    nobody_looks = False
    begun = False
    #: a person asked for it and a bot reads this: the bot can neither take it back ...
    fixed = False
    #: ... nor hurry one that lets the step end
    held = False
    waits_on: str | None = None

    @property
    def waits_for(self):
        return self.skip_reason


@dataclass(frozen=True)
class StopCancelResult:
    fleet: str
    bot: str
    #: cancelled, begun (too late: it is being stopped) or none_pending
    outcome: str
    #: the lead that keeps running too: its team was to stop, and this bot runs on
    lead_kept: str | None = None


@dataclass(frozen=True)
class _Scope:
    root: Path
    fleet: str
    manager: str
    bot: str
    bot_dir: Path
    label: str
    by: str
    destination: object


def _scope(root, fleet, bot) -> _Scope:
    if not isinstance(bot, str) or not bot or Path(bot).name != bot or bot in {".", ".."}:
        raise BotLifecycleError("supply one exact bot ID")
    destination, origin = resolve_operation_scope(root=root, fleet=fleet)
    by = check_operator(destination, origin, bot)
    return _Scope(destination.paths.root, destination.fleet.name, destination.fleet.manager, bot,
                  destination.paths.bot_runtime(bot), stop_label(destination, bot), by, destination)


def _refused(exc: StopRequestError) -> BotLifecycleError:
    return BotLifecycleError(str(exc), unavailable=not isinstance(exc, StopRequestDenied))


def stop_bot(*, root: Path, fleet: str | None, bot: str, now: bool = False,
             reason: str | None = None, past_note: bool = False) -> BotLifecycleResult:
    """Ask for a stop and try it at once. The result is ``stopped``, or ``stopping`` with
    what it waits for. ``past_note`` is for the website's stop of a whole team, which a note does not hold back."""
    try:
        reason = check_reason(reason)
    except StopRecordError as exc:
        raise BotLifecycleError(str(exc)) from exc
    scope = _scope(root, fleet, bot)
    if not past_note:
        bot_operations.heed_note(scope.bot_dir, bot, by=scope.by, done="stopped")
    mine = str(uuid4())
    try:
        request = stop_request.ask(scope.root, scope.label, request_id=mine, fleet=scope.fleet, bot=bot,
                                   mode=NOW if now else AFTER_STEP, by=scope.by, reason=reason)
    except OSError:
        # A full disk, say. A stop at once needs no record; one that waits does. What did get
        # written goes first: a stop that reads "refused" must not come true a minute later.
        try:
            written = stop_request.read_request(scope.root, scope.label)
            if written is not None and written.request_id == mine:
                stop_request.withdraw(scope.root, scope.label, asked=written)
        except (OSError, StopRequestError):
            pass
        if not now or scope.by != "operator" and stop_request.on_record(scope.root, scope.bot_dir) is not None:
            raise
        if planned_restart.held_by_update(scope.bot_dir, scope.root):  # as in _try
            raise BotLifecycleError(f"the computer is updating; stop {scope.bot} when the update is done", busy=True)
        return bot_operations.set_bot_running(root=scope.root, fleet=scope.fleet, bot=bot, running=False,
                                              reason=reason)
    except StopRequestError as exc:
        raise _refused(exc) from exc
    try:
        result = _try(scope, request)
        if now and result.state == "stopping":
            raise _held(scope, request, result.waits_for, result.waits_on)
        return result
    except StopPending as exc:
        _put_off(scope, request, exc)
        if now:
            raise exc if exc.held or request.mode == NOW or request.begun else _held(scope, request, exc.waits_for)
        return _stopping(scope, request, waits_for=exc.waits_for)
    except BaseException:
        if request.request_id == mine:  # nothing stopped: see _try, which keeps one that began
            stop_request.withdraw(scope.root, scope.label, asked=request)
        raise


def _held(scope: _Scope, request: StopRequest, waits_for: str | None, waits_on: str | None = None) -> StopPending:
    """A person's stop that waits for the step stays that, whatever a bot asks."""
    held = StopPending(f"a person asked for {scope.bot} to finish its step first, and a bot cannot change that; "
                       "it is not down yet", skip_reason=waits_for)
    held.held = held.fixed = True
    held.waits_on, held.nobody_looks = waits_on, stop_request.nobody_looks(scope.bot_dir)
    return held


def _fixed(scope: _Scope, request: StopRequest) -> bool:
    return scope.by != "operator" and request.by == "operator"


def carry_out(*, root: Path, fleet: str | None, bot: str) -> BotLifecycleResult | StopCancelResult:
    """The every-minute job's look at a stop on record. Never asks for one."""
    scope = _scope(root, fleet, bot)
    try:
        request = stop_request.read_request(scope.root, scope.label)
        if request is None:
            return StopCancelResult(scope.fleet, bot, "none_pending")
        if request.by.startswith("bot:") and request.by != f"bot:{scope.fleet}/{scope.manager}":
            stop_request.withdraw(scope.root, scope.label, asked=request)
            return StopCancelResult(scope.fleet, bot, "cancelled")
        if request.team and not request.begun and bot == scope.manager:
            goes = team_goes(scope.destination)
            if goes is None:
                kept = bot_operations.keep_lead(scope.destination, None, by=scope.by, asked_ns=request.asked_ns)
                return StopCancelResult(scope.fleet, bot, "cancelled" if kept else "none_pending")
            # Noted before the look: from here on messages are turned away, so none slips in behind it.
            request = stop_request.looked(scope.root, scope.label, request_id=request.request_id,
                                          waits_for=None if goes else "team") or request
            if not goes:
                return _stopping(scope, request, waits_for="team")
        return _try(scope, request)
    except StopPending as exc:
        _put_off(scope, request, exc)
        return _stopping(scope, request, waits_for=exc.waits_for)
    except StopRequestError as exc:
        raise _refused(exc) from exc


def team_goes(destination) -> bool | None:
    """May the lead go now? True once its team is down, False while a stop still waits for one
    of them, None when one runs on: started again, taken back, or new in the team."""
    down = True
    for bot in destination.fleet.bots:
        if bot == destination.fleet.manager:
            continue
        if stop_request.request_path(destination.paths.root, stop_label(destination, bot)).exists():
            down = False
        elif read_stop(destination.paths.bot_runtime(bot)) is None:
            return None
    return down


def cancel_stop(*, root: Path, fleet: str | None, bot: str) -> StopCancelResult:
    scope, asked_ns = _scope(root, fleet, bot), time.time_ns()
    try:
        outcome, _ = stop_request.cancel(scope.root, scope.label, by=scope.by)
    except StopRequestError as exc:
        raise _refused(exc) from exc
    kept = (bot_operations.keep_lead(scope.destination, bot, by=scope.by, asked_ns=asked_ns)
            if outcome == "cancelled" else None)
    return StopCancelResult(scope.fleet, bot, outcome, kept)


def _try(scope: _Scope, request: StopRequest) -> BotLifecycleResult:
    def updating():
        return StopPending(f"the computer is updating; {scope.bot}'s stop is recorded, and it stops when the "
                           "update is done", busy=True, skip_reason="update")

    if planned_restart.held_by_update(scope.bot_dir, scope.root):
        # The update stops this bot and brings it back itself: a stop of ours would break it.
        # Its restore finds this one on record and leaves the bot down, unless it has asked for the bot's start already.
        raise updating()
    try:
        result = bot_operations.set_bot_running(root=scope.root, fleet=scope.fleet, bot=scope.bot, running=False,
                                                _request_id=request.request_id)
    except SessionStillExiting:
        raise
    except BotLifecycleError as exc:
        if exc.busy:
            holder = str(exc).partition(": ")[2]  # when it is the lock, its refusal names who holds it (#2228)
            raise StopPending(f"another command is changing a bot on this computer{f' ({holder})' if holder else ''}; "
                              f"{scope.bot}'s stop is recorded and comes after it",
                              busy=True, skip_reason="other_command") from exc
        raise
    except StopRequestError as exc:
        raise _refused(exc) from exc
    except ActivationError:
        if planned_restart.held_by_update(scope.bot_dir, scope.root):
            raise updating() from None
        raise
    if result.state != "stopping":
        return result
    return _stopping(scope, request, result=result)


def _put_off(scope: _Scope, request: StopRequest, exc: StopPending) -> None:
    """Note what the stop waits for, so a page can tell a long wait from a forgotten stop."""
    if exc.held:
        return  # its own look has noted it
    exc.nobody_looks, exc.begun = stop_request.nobody_looks(scope.bot_dir), request.begun
    exc.fixed = _fixed(scope, request)
    try:
        stop_request.looked(scope.root, scope.label, request_id=request.request_id, waits_for=exc.waits_for)
    except (OSError, StopRequestError):
        pass  # the stop itself is on record


def _stopping(scope, request, *, waits_for=None, result=None) -> BotLifecycleResult:
    if result is None:
        result = BotLifecycleResult(scope.fleet, scope.bot, None, scope.label, "stopping", False,
                                    "not_checked", waits_for=waits_for)
    return replace(result, stopping_since=stop_request.iso(request.requested_ns), stopping_by=request.by,
                   stopping_now=request.mode == NOW or None, stopping_begun=request.begun or None,
                   stopping_fixed=_fixed(scope, request) or None,
                   nobody_looks=stop_request.nobody_looks(scope.bot_dir) or None)
