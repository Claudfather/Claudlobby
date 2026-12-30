"""Public selected-release bot start, persistent stop and intentional restart."""

from dataclasses import asdict, replace
from pathlib import Path
import sys

from ..command_result import CommandFailure, CommandOutput
from ..reference_hints import APPLY_SETTINGS


def lead_line(result) -> str:
    """The team was to stop, and one of its bots runs on."""
    because = getattr(result, "bot", None)
    return (f"{result.lead_kept} was to stop after its team; it keeps running too"
            + (f", because {because} does." if because else "."))


def lifecycle_notes(result) -> tuple[str, ...]:
    """What a stop or a start owes its caller when its record did not land (#2243)."""
    if result.lead_kept:
        return (*lifecycle_notes(replace(result, lead_kept=None)), lead_line(result))
    if result.stop_withdrawn:
        kept = "" if result.changed else f"; {result.bot} keeps running"
        return (f"The stop that was waiting is taken back{kept}.",
                *lifecycle_notes(replace(result, stop_withdrawn=None)))
    if result.stop_record_kept:
        return ("The start could not remove this bot's stop record (data/.stopped in its "
                "directory); until it is removed, a loss of the bot's unit reads as a "
                "deliberate stop and pages no one.",)
    if result.state == "stopped" and result.recording == "degraded":
        return ("The stop's local record or its plane row did not land; "
                f"run bot stop {result.bot} --now again to record it.",)
    return ()


def restart_notes(result) -> tuple[str, ...]:
    """What a restart owes its caller when its row did not land (#1583)."""
    if result.recording != "degraded":
        return ()
    return ("The restart's plane row did not land, so the events don't show who asked for it; "
            "there is nothing to run again.",)


def _old(seconds: int) -> str:
    """An age in its largest whole unit."""
    size, unit = next(((size, unit) for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute"))
                       if seconds >= size), (1, "second"))
    count = seconds // size
    return f"{count} {unit}{'' if count == 1 else 's'} old"


def handoff_words(saved: str, age_s: int | None) -> str:
    """What a fresh session will find of the one it replaces (#1638)."""
    if saved == "read":
        return f"the new session will be told to read the saved handoff, which is {_old(age_s)}"
    if saved == "unknown":
        return ("it could not be checked whether the new session will be told to read a saved handoff; if there "
                "is one, the RESUME line in its startup.log says what became of it")
    return "the new session starts with nothing: " + {
        "none": "there is no saved handoff to read",
        "too_old": f"the saved handoff is {_old(age_s or 0)}, too old to be read",
        "no_command": f"the saved handoff is {_old(age_s or 0)}, but this bot has no working command to read it",
    }[saved]


def say_before_stop(bot: str):
    """Say it on stderr while the old session still runs; stdout is for the command's one answer."""
    def say(fleet: str, saved: str, age_s: int | None) -> None:
        if sys.stderr is None:  # closed when Python started: print would write to stdout
            return
        try:
            print(f"{fleet}/{bot}: {handoff_words(saved, age_s)}.", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # nobody hears it now, and the answer has it too
    return say


def restart_unrecorded(exc, data: dict, message: str) -> str:
    """``message`` of a restart that was not proved, which says so too when its row did not land."""
    recording = getattr(exc, "recording", None)
    if recording is not None:
        data["recording"] = recording
    return f"{message}; the restart's plane row did not land" if recording == "degraded" else message


def stopping_lines(result) -> tuple[str, ...]:
    """A stop that waits: what for, and how to end the wait."""
    from ..stop_request import NOBODY_LOOKS, waiting_hints, waiting_line

    now, waits, begun = bool(result.stopping_now), result.waits_for, bool(result.stopping_begun)
    said = waiting_line(since=result.stopping_since, by=result.stopping_by, now=now, waits_for=waits,
                        waits_on=result.waits_on, begun=begun)
    if result.stopping_fixed:
        return (f"{result.fleet}/{result.bot}: {said}", "A person asked for this stop, so a bot cannot change it.",
                *((f"{NOBODY_LOOKS} Tell a person.",) if result.nobody_looks else ()))
    return (f"{result.fleet}/{result.bot}: {said}",
            *waiting_hints(result.bot, now=now, waits_for=waits, nobody=bool(result.nobody_looks), begun=begun))


_CAUSE_LIMIT = 500


def failure_cause(exc: BaseException) -> str:
    """The failure's own message, as a refusal shows it (#2487).

    That message names the unit or file that stopped a native read. An inventory
    message can carry a native tool's whole stderr, so a refusal keeps only its first
    line, cut to 500 characters, or names the exception's class when it has no message.
    """
    text = next(iter(str(exc).strip().splitlines()), "")
    if len(text) > _CAUSE_LIMIT:
        text = text[:_CAUSE_LIMIT - 3] + "..."
    return text or type(exc).__name__


def drift_cause(exc: BaseException | None, data: dict) -> str | None:
    """Name generated units that differ from the committed configuration (#2954).

    Only a drift refusal (`UnitDriftError`) is named: its text is built from the
    units' paths and fixed state words, so it carries no configuration value. Its
    first line, cut as `failure_cause` cuts it, goes in `data` as `cause`, and every
    unit as `drift`, as `host update` names them (#2945). Any other failure returns
    None, and its text stays out of the refusal (#2487).
    """
    from ..config_units import UnitDriftError

    if not isinstance(exc, UnitDriftError):
        return None
    data["cause"] = failure_cause(exc)
    data["drift"] = [dict(row) for row in exc.rows]
    return data["cause"]


def exiting_hint(command: str) -> str:
    """What to do while a stopped bot's session is still exiting (#2981): wait as
    long as a stop waits for it, then run the command again."""
    from ..bot_operations import _STOP_SETTLE_S

    return (f"a stopped bot's session is still exiting: wait {_STOP_SETTLE_S} s, then run "
            f"{command} again; until the session has gone, the lifecycle doors refuse "
            "that bot before any effect")


def native_state_refusal(subject: str, exc: Exception, data: dict) -> CommandFailure:
    """A native read that failed, refused with the failure's own message (#2487).

    Without that message the caller holds exit 6 and nothing to inspect. The JSON
    result also carries it as `data.cause`. A read refused only because a stopped
    bot's session is still exiting is temporary (#2981): it is retryable, its hint
    names the wait, and `data.exiting` counts each unit's processes.
    """
    from ..supervision_inventory import SessionExiting

    cause = failure_cause(exc)
    message = f"{subject} native state cannot be established: {cause}"
    if isinstance(exc, SessionExiting):
        return CommandFailure("unavailable", message, retryable=True, hint=exiting_hint("the same command"),
                              data={**data, "cause": cause, "exiting": exc.processes})
    return CommandFailure("unavailable", message, data={**data, "cause": cause})


def still_exiting_failure(exc, action: str, bot: str, reason: str | None, data: dict,
                          flags: tuple[str, ...] = ()) -> CommandFailure:
    """A stopped bot's session still in its unit's cgroup after the quiet check (#2981).

    A stop that ran made every native step and the unit is gone; only the session
    it started had not exited when the stop's wait ended. The answer says so,
    counts what is left, and names the wait and the command to run again, with
    the ``flags`` it was run with, so the hint run as written does what was asked
    (#2713: `bot start BOT --fresh`).
    """
    data.update(native_outcome="unknown" if exc.effect_attempted else "unattempted",
                release_id=exc.release_id, target=exc.target, session="exiting",
                remaining_processes=exc.processes)
    if exc.recording is not None:
        data["recording"] = exc.recording
    left = f"{exc.processes} {'process' if exc.processes == 1 else 'processes'} left in its unit's cgroup"
    if action == "stop" and exc.effect_attempted:
        message = (f"bot stop de-enrolled {bot}, and its session was still exiting when the "
                   f"stop's {exc.settle_s} s wait ended: {left}")
        keep = " (with the same --reason: a stop records its reason again)" if reason else ""
        hint = (f"the stop is recorded and needs nothing more; to confirm it, wait {exc.settle_s} s "
                f"and run bot stop {bot} --now again{keep}: while the session is still exiting, that and "
                "every other lifecycle door refuse this bot before any effect and say so")
    else:
        message = f"{bot}'s stopped session is still exiting: {left}; this is temporary"
        hint = exiting_hint(" ".join(("bot", action, bot, *flags)))
    return CommandFailure("unavailable", message, data=data, release_id=exc.release_id,
                          retryable=True, hint=hint)


def _canonical_uuid(value: str) -> bool:
    from uuid import UUID

    try:
        return str(UUID(value)) == value
    except (TypeError, ValueError, AttributeError):
        return False


def own_compaction_lines(result) -> tuple[str, ...]:
    """What a bot's `compact` on itself recorded (#1053). It never types."""
    who = f"{result.fleet}/{result.bot}"
    request_id = (result.request or {}).get("request_id")
    carry_on = (result.request or {}).get("carry_on") is True
    line = {
        "requested": f"{who}: compaction requested (request {request_id}); nothing was typed. keepalive "
                     "types /compact once you are idle" + (
                         ", then sends you one line to carry on." if carry_on
                         else "; you then stay idle until somebody writes to you."),
        "pending": f"{who}: a compaction request is already pending, {'with' if carry_on else 'without'} "
                   f"--carry-on (request {request_id}); no second one was recorded.",
        "replayed": f"{who}: this request ID was already recorded; nothing new was recorded.",
        "cancelled": f"{who}: compaction request {request_id} cancelled.",
        "none_pending": f"{who}: no compaction request is pending; nothing was cancelled.",
    }[result.outcome]
    if result.recording == "degraded":
        line += " Its plane row did not land; the request file stands."
    return (line,)


def dispatch(args) -> CommandOutput:
    try:
        return _dispatch(args)
    except CommandFailure as failure:
        # Whichever refusal it is: the start had already taken a waiting stop back.
        if getattr(failure.__cause__, "stop_withdrawn", False):
            failure.data["stop_withdrawn"] = True
            failure.error = replace(failure.error, message=f"{failure.error.message}; the stop that was "
                                    "waiting is taken back")
        if args.public_command == "bot.restart":
            failure.error = replace(failure.error, message=restart_unrecorded(
                failure.__cause__, failure.data, failure.error.message))
        raise


def _dispatch(args) -> CommandOutput:
    from ..activation_state import ActivationError
    from ..bot_operations import (BotLifecycleError, HandoffDirectoryRefused, HandoffRequestRefused, LeftAlone,
                                  SessionStillExiting, TelegramTokenMissing, BotWaitsAtFirstUse, check_handoff, control_bot, handoff_bot,
                                  set_bot_running)
    from ..bot_stop import StopCancelResult, StopPending, cancel_stop, carry_out, stop_bot
    from ..stop_request import NOBODY_LOOKS, keep_hint
    from ..compact_request import CompactRequestResult
    from ..config_plan import PlanError
    from ..context import resolve_paths
    from ..operation_context import OperationContextError
    from ..paths import InvalidPathSelector
    from ..releases import ReleaseError
    from ..supervision_inventory import InventoryError

    if args.seed:
        raise CommandFailure("conflict", "bot lifecycle requires an active host, not seed configuration")
    if not args.bot_id or Path(args.bot_id).name != args.bot_id or args.bot_id in {".", ".."}:
        raise CommandFailure("invalid_argument", "supply one exact bot ID")
    action = args.public_command.removeprefix("bot.")
    ceiling = getattr(args, "ceiling", None)
    if ceiling is not None and ceiling <= 0:
        raise CommandFailure("invalid_argument", "--ceiling must be a positive integer")
    reason = getattr(args, "reason", None)
    if reason is not None:
        from ..stop_record import StopRecordError, check_reason
        try:
            check_reason(reason)
        except StopRecordError as exc:
            raise CommandFailure("invalid_argument", str(exc)) from exc
    request_id = getattr(args, "request_id", None)
    if request_id is not None and not _canonical_uuid(request_id):
        raise CommandFailure("invalid_argument", "--request-id requires a canonical UUID")
    cancel = getattr(args, "cancel", False)
    if action == "stop" and reason is not None and (cancel or args.carry_out):
        raise CommandFailure("invalid_argument", "--reason goes with a stop, not with taking one back")
    data = {"fleet": args.fleet, "bot": args.bot_id, "requested": action,
            "native_outcome": "unattempted", "runtime_state": "unknown"}
    try:
        root = resolve_paths(root=args.root).root
        if action == "handoff" and getattr(args, "check", False):
            result = check_handoff(root=root, fleet=args.fleet, bot=args.bot_id)
        elif action == "handoff":
            result = handoff_bot(root=root, fleet=args.fleet, bot=args.bot_id)
        elif action in {"interrupt", "compact"}:
            result = control_bot(root=root, fleet=args.fleet, bot=args.bot_id, control=action,
                                 request_id=request_id, cancel=cancel,
                                 carry_on=getattr(args, "carry_on", False))
        elif action == "stop":
            result = (cancel_stop(root=root, fleet=args.fleet, bot=args.bot_id) if cancel
                      else carry_out(root=root, fleet=args.fleet, bot=args.bot_id) if args.carry_out
                      else stop_bot(root=root, fleet=args.fleet, bot=args.bot_id, now=args.now, reason=reason))
        else:
            result = set_bot_running(root=root, fleet=args.fleet, bot=args.bot_id,
                                     running=True, restart=action == "restart",
                                     ceiling=ceiling,
                                     before_stop=say_before_stop(args.bot_id), fresh=getattr(args, "fresh", False),
                                     adopt=getattr(args, "adopt", False))
    except BotLifecycleError as exc:
        if exc.source_revision is not None:
            data.update(source_revision=exc.source_revision, config_fingerprint=exc.config_fingerprint)
        if action == "stop" and exc.skip_reason == "stopping":
            data["state"] = "stopping"
        if isinstance(exc, LeftAlone):
            data["left_alone"] = exc.note.data()
            raise CommandFailure("conflict", str(exc), data=data, hint=exc.hint) from exc
        if isinstance(exc, StopPending):
            data.update(state="stopping", waits_for=exc.waits_for)
            if exc.waits_on:
                data["waits_on"] = exc.waits_on
            todo = "wait for it, or ask a person" if exc.held else "nothing more is needed"
            if exc.nobody_looks:
                data["nobody_looks"] = True
                todo = f"{NOBODY_LOOKS} " + ("Tell a person" if exc.held else
                                             f"Run bot stop {args.bot_id} --now again when that is over")
            keep = ("a person asked for this stop, so a bot cannot take it back" if exc.fixed
                    else keep_hint(args.bot_id, begun=exc.begun))
            raise CommandFailure("conflict", str(exc), data=data, retryable=not exc.held,
                                 hint=f"{todo}; {keep}") from exc
        if exc.busy and not exc.effect_attempted:
            raise CommandFailure("conflict", str(exc), data=data, retryable=True,
                                 hint="retry after the running bot lifecycle operation finishes") from exc
        if isinstance(exc, SessionStillExiting):
            flags = ((f"--ceiling {ceiling}",) if ceiling is not None else ()) + (
                ("--fresh",) if getattr(args, "fresh", False) else ())
            raise still_exiting_failure(exc, action, args.bot_id, reason, data, flags) from exc
        if isinstance(exc, TelegramTokenMissing):
            data.update(native_outcome="unknown", release_id=exc.release_id, target=exc.target)
            raise CommandFailure(
                "unavailable", f"{exc}, so no Telegram message can reach it", data=data,
                release_id=exc.release_id,
                hint=(f"in {exc.env_file}, give the token to the variable that telegram.token_env names "
                      f"for {args.bot_id} in fleet.yaml, in place of its empty line if there is one "
                      "(with no token_env there, choose a name for it, and once the token is in place add it "
                      f"to fleet.yaml and run {APPLY_SETTINGS}); then run "
                      f"bot stop {args.bot_id} --now and bot start {args.bot_id}")) from exc
        if isinstance(exc, BotWaitsAtFirstUse):
            data.update(native_outcome="unknown", release_id=exc.release_id, target=exc.target)
            raise CommandFailure("unavailable", f"{exc}, and does not get past it by itself", data=data,
                                 release_id=exc.release_id,
                                 hint=exc.seen.way_on(args.bot_id, args.fleet, exc.bot_dir)) from exc
        if exc.effect_attempted:
            data["native_outcome"] = "unknown"
            data["release_id"] = exc.release_id
            data["target"] = exc.target
            if action in {"interrupt", "compact"}:
                data["outcome"] = "unknown"
                message = f"bot {action} submission is unverified; inspect its private session"
                hint = "inspect the exact private session before considering another control"
            elif action == "handoff":
                data["handoff"] = "unknown"
                data["reason"] = exc.handoff_reason or "unverified"
                message = str(exc) if exc.handoff_reason else "bot handoff outcome is unverified; inspect its private session"
                if exc.handoff_reason == "pending":
                    # #2924, #2927: a save in the file the readers read resolves the earlier
                    # request: the session's own file when it has one, else .claude/session.md.
                    hint = (f"the earlier request resolves once {args.bot_id}'s session saves a handoff: "
                            f"ask it to save one, then read claudlobby --json bot handoff {args.bot_id} "
                            "--check until it reads saved; do not automatically resend the handoff")
                elif isinstance(exc, HandoffDirectoryRefused):
                    # #2927: --check cannot read saved until the directory is repaired, so "until it
                    # reads saved" would name a wait with no end. It reads a refused directory unknown
                    # (file_unverified), and is itself refused while .claude is redirected, at its read
                    # of the effective configuration (#2935). The session's own directory is refused
                    # only when it is redirected or not this user's.
                    hint = (f"a directory on the way to {args.bot_id}'s session handoff is redirected "
                            "or not this user's, or one above the session's own directory cannot be "
                            "searched or read, and --check cannot read the handoff as saved until it "
                            "is repaired: repair it first, then read claudlobby --json bot handoff "
                            f"{args.bot_id} --check; do not automatically resend the handoff")
                else:
                    hint = (f"the handoff can still land: read claudlobby --json bot handoff {args.bot_id} "
                            "--check until it reads saved; do not automatically resend the handoff")
            elif exc.stop_refused:
                message = str(exc)
                then = f", then bot start {args.bot_id} --fresh" if action == "start" else ""
                hint = (f"it is tried again every minute; bot stop {args.bot_id} --now tries at once"
                        if exc.stop_on_record else
                        f"run bot stop {args.bot_id} --now again{then}, or keepalive starts the bot again; "
                        "if the stop refuses again, inspect what is left")
            else:
                message = str(exc) if exc.busy else "bot lifecycle effect is unverified; inspect native state"
                hint = "inspect the exact bot's native unit and private session before retrying"
            raise CommandFailure("unavailable", message, data=data, release_id=exc.release_id,
                                 hint=hint) from exc
        if isinstance(exc, HandoffRequestRefused):
            # #2935: nothing was recorded or sent, so --check has nothing to read. The answer
            # names the directory and its repair, and the handoff is asked again after it.
            raise CommandFailure(
                "unavailable", str(exc), data=data,
                hint=(f"{exc.repair} ({args.bot_id}'s {exc.directory} directory), then ask for the "
                      f"handoff again: claudlobby --json bot handoff {args.bot_id}. Nothing was sent, "
                      "so --check has no request to read")) from exc
        if exc.unavailable:
            # A refused stop or restart says why (#2748): a restart refusal is often a
            # checkpoint refusal, and the generic line hid which. So does a fresh start,
            # the way out of a start that refuses (#2713), and its hint does not name bot
            # restart, which refuses the failed or activating unit such a start leaves.
            fresh = action == "start" and getattr(args, "fresh", False)
            if getattr(args, "adopt", False):
                raise CommandFailure("unavailable", str(exc), data=data,
                                     hint="Run fleet reconcile to check the service and private session before retrying.") from exc
            message = (str(exc) if action in {"stop", "restart"} or fresh
                       else "bot native or session readiness cannot be established")
            hint = (f"inspect the exact bot's native unit and private session; the way out is "
                    f"bot stop {args.bot_id} --now, then bot start {args.bot_id} --fresh" if fresh
                    else "inspect the exact private session; use bot restart for an intentional bounce")
            raise CommandFailure("unavailable", message, data=data, hint=hint) from exc
        raise CommandFailure("conflict", str(exc), data=data) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid bot root or fleet selector", data=data) from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected bot release differs from this executable", data=data) from exc
    except (ActivationError, PlanError, OperationContextError) as exc:
        message = "selected bot configuration or activation is incomplete"
        hint = None
        if drift_cause(exc, data):  # a drifted unit stopped the bot's binding (#2954)
            message = f"{message}: {data['cause']}"
            missing = next((row["path"] for row in exc.rows if row["state"] == "missing"), None)
            if missing and action in {"start", "restart"}:
                source = "a backup"
                if exc.installed_directory:
                    copy = Path(exc.installed_directory) / Path(missing).name
                    source = f"the matching copy at {copy} if available, or a backup"
                hint = (f"Updates cannot replace a missing service file. Restore {missing} from {source}. "
                        f"Run claudlobby config diff. If it lists bot.conf instead, run {APPLY_SETTINGS}.")
        raise CommandFailure("conflict", message, data=data, hint=hint) from exc
    except (InventoryError, OSError) as exc:
        raise native_state_refusal("bot", exc, data) from exc
    if action == "handoff" and getattr(args, "check", False):
        data = {key: value for key, value in asdict(result).items() if value is not None}
        when = "".join((f"; requested {result.requested_at}" if result.requested_at else "",
                        f"; written {result.written_at}" if result.written_at else ""))
        return CommandOutput(data, release_id=result.release_id,
                             lines=(f"{result.fleet}/{result.bot}: handoff {result.handoff} "
                                    f"({result.reason}){when}.",))
    if action == "handoff":
        data = asdict(result)
        data["native_outcome"] = "observed" if result.handoff == "saved" else "skipped"
        lines = (f"{result.fleet}/{result.bot}: handoff saved and verified in the private session."
                 if result.handoff == "saved" else
                 f"{result.fleet}/{result.bot}: handoff skipped ({result.reason}); no new handoff verified.",)
        return CommandOutput(data, release_id=result.release_id, lines=lines)
    if action == "compact" and isinstance(result, CompactRequestResult):
        data = asdict(result)
        data["native_outcome"] = "unattempted"
        return CommandOutput(data, release_id=result.release_id, lines=own_compaction_lines(result))
    if action in {"interrupt", "compact"}:
        data = asdict(result)
        data["native_outcome"] = "submitted"
        return CommandOutput(data, release_id=result.release_id,
                             lines=(f"{result.fleet}/{result.bot}: {action} submitted to private session; completion unverified.",))
    if isinstance(result, StopCancelResult):
        line = {"cancelled": "the stop is taken back; it keeps running.",
                "begun": "too late: it is already being stopped.",
                "none_pending": "no stop is waiting; nothing was changed."}[result.outcome]
        data = {key: value for key, value in asdict(result).items() if value is not None}
        return CommandOutput({**data, "native_outcome": "unattempted"},
                             lines=(f"{result.fleet}/{result.bot}: {line}",
                                    *((lead_line(result),) if result.lead_kept else ())))
    data = {key: value for key, value in asdict(result).items() if value is not None}
    attempted = result.state not in {"requested", "stopping"} and result.readiness != "not_checked"
    data["native_outcome"] = "observed" if attempted else "unattempted"
    data["runtime_state"] = result.state if attempted else "unknown"
    if result.state == "stopping":
        lines = stopping_lines(result)
    elif result.state == "requested":
        kind = " into a fresh session" if result.handoff == "fresh_session" else ""
        finds = f"{handoff_words(result.saved_handoff, result.saved_handoff_age_s)}; " if result.saved_handoff else ""
        lines = (f"{result.fleet}/{result.bot}: self restart{kind} requested; {finds}"
                 f"request={result.request_id}; final outcome in {result.log_path}.",)
    elif result.readiness == "not_checked":
        lines = (f"{result.fleet}/{result.bot}: the stop was taken back; it keeps running.",)
    elif result.state == "stopped":
        lines = (f"{result.fleet}/{result.bot}: de-enrolled and stopped; "
                 "the declared bot and retained identity remain selected.",)
    elif result.handoff == "fresh_session":
        verb = "restarted" if action == "restart" else "started"
        lines = (f"{result.fleet}/{result.bot}: {verb} into a fresh session; readiness="
                 f"{result.readiness}; {handoff_words(result.saved_handoff or 'unknown', result.saved_handoff_age_s)}.",)
    elif action == "restart":
        lines = (f"{result.fleet}/{result.bot}: supervised session restarted; "
                 f"readiness={result.readiness}; handoff={result.handoff}.",)
    else:
        lines = (f"{result.fleet}/{result.bot}: supervised running; "
                 f"readiness={result.readiness}.",)
    return CommandOutput(data, release_id=result.release_id, lines=(
        *lines, *lifecycle_notes(result), *(restart_notes(result) if action == "restart" else ())))
