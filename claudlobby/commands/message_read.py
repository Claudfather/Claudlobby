"""Public message observations over the existing read-only query owner."""

from __future__ import annotations

from dataclasses import asdict
import sqlite3

from ..command_result import CommandFailure, CommandOutput
from ..reference_hints import note_prefix


def _receipt_data(observation) -> dict:
    return {"message_id": observation.message_id, "root": observation.root,
            "sender": asdict(observation.sender) if observation.sender else None,
            "destination": asdict(observation.destination) if observation.destination else None,
            "receipt_observation": observation.receipt_observation,
            "integrity_verdict": observation.integrity_verdict}


def _list_lines(data: dict, since_at: str, until: str | None, fleet_uid: str) -> tuple[str, ...]:
    """One line per message, tab-separated: ID, time, from, to, kind, receipt observation and integrity verdict,
    then what the page holds.

    The last two are the words of `message receipt`, both `not_applicable` where the receiver is no bot. A bot of
    the selected fleet goes by its name and another as FLEET/NAME, which --from and --to take. Times are written
    as `task list` writes them, in this computer's zone.
    """
    from datetime import datetime, timezone

    from ..message_queries import _utc_key
    from ..plain_words import local_zone, visible, when

    try:
        zone = local_zone()
    except (OSError, ValueError):
        zone = timezone.utc

    def clock(recorded: str) -> str:
        moment = datetime.fromisoformat(_utc_key(recorded))  # as the query reads it: any number of fraction digits
        try:
            return when(moment, zone)
        except OverflowError:  # year 9999 or 1, where the zone's own time falls outside the calendar
            return when(moment, timezone.utc)

    def party(identity: dict | None) -> str:
        if identity is None:
            return "-"
        alias = identity["alias"]
        if alias.startswith("bot:"):
            alias = alias[4:]
            if identity["fleet_uid"] == fleet_uid:
                alias = alias.split("/", 1)[1]
        return visible(alias)

    lines = []
    for item in data["items"]:
        to = item["destination"]
        observation, verdict = item["receipt_observation"], item["integrity_verdict"]
        if to is None or not to["alias"].startswith("bot:"):
            observation = verdict = "not_applicable"
        elif observation == "pending":
            observation = "unavailable"  # as `message receipt` words proof that is still queued
        lines.append("\t".join((item["message_id"], clock(item["occurred_at"]), party(item["sender"]), party(to),
                                visible(item["message_class"]), observation, verdict)))
    summary = f"Messages on this page: {len(lines)}, since {clock(since_at)}"
    if until is not None:
        summary += f" until {clock(until)}"
    if not data["next_cursor"]:
        return (*lines, summary + ". This is the last page.")
    return (*lines, summary + ". The list goes on: --cursor continues it.", f"next_cursor: {data['next_cursor']}")


def _reply_lines(reply) -> tuple[str, ...]:
    """The reply in the form of `message show`: its ID, from, to and whether the text is whole, then the text."""
    from ..plain_words import visible, visible_lines

    header = "\t".join((reply.message_id, visible(reply.sender.alias), visible(reply.destination.alias), reply.content))
    if reply.content == "withheld":
        return header, "[content withheld]"
    if reply.body is None:
        return header, "[content unavailable]"
    words = (header, visible_lines(reply.body))
    return (*words, "[content partial]") if reply.content == "partial" else words


def _read(args) -> CommandOutput:
    from ..activation_state import ActivationError
    from ..active_config import runtime_read_stamp
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..message_queries import (MessageQueryError, list_messages, receipt, resolve_message_reference,
                                   show_message_and_request, wait_for_reply)
    from ..operation_context import (
        OperationContextError, OperationContextUnavailableError, _MissingHumanIdentity,
        _local_operator_alias, bind_task_context, resolve_operation_scope,
    )
    from ..paths import InvalidPathSelector
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError
    from ..releases import ReleaseError
    from ..waiting_messages import UNTIL, standing

    release_id = None
    try:
        if args.seed:
            raise CommandFailure("conflict", "seed configuration has no operational message history")
        destination, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
        if destination.paths.seed:
            raise CommandFailure("conflict", "seed configuration has no operational message history")
        selected = runtime_read_stamp(destination.paths.root, package=destination.paths.package)
        if selected is None:
            raise CommandFailure("conflict", "active message selection is unavailable")
        release_id = selected.release_id
        caller_alias = None if origin is not None else _local_operator_alias()
        ctx = bind_task_context(destination, origin=origin, operator_alias=caller_alias)
        failure = None
        if args.public_command == "message.list":
            data = list_messages(ctx, since=args.since, until=args.until, sender=args.sender,
                                 recipient=args.recipient, kind=args.kind, limit=args.limit,
                                 cursor=args.cursor, selection=selected.cursor_scope,
                                 not_arrived=args.not_arrived)
            since_at = data.pop("since_at")  # for the lines only: --json keeps its fields
            lines = () if args.json else _list_lines(data, since_at, args.until, ctx.fleet_uid)
        else:
            # A point read also takes a prefix of a readable message's ID (#2380).
            message_id = resolve_message_reference(ctx, args.message_id)

        if args.public_command == "message.show":
            message, sent = show_message_and_request(ctx, message_id)
            data = {"message": {**asdict(message), **sent}}
            header = (f"{message.message_id}\t{message.sender.alias}\t"
                      f"{message.destination.alias if message.destination else '-'}\t{message.content}")
            if message.content == "withheld":
                lines = (header, "[content withheld]")
            elif message.content == "partial":
                lines = (header, message.body or "", "[content partial]")
            else:
                lines = (header, message.body if message.body is not None else "[content unavailable]")
            if sent:  # always the second line, so a body cannot pose as it
                lines = (header, f"request {sent['request_id'] or '-'}", *lines[1:])
            lines = note_prefix(data, lines, args.message_id, message.message_id)
        elif args.public_command == "message.receipt":
            observation = receipt(ctx, message_id, destination=args.destination, wait=args.wait)
            data = _receipt_data(observation)
            waits = standing(destination.paths.root, message_id)
            if waits is not None:
                data["waiting"] = waits
            if observation.code is not None:
                failure = (observation.code, observation.reason or "message receipt is incomplete")
                if waits is not None:
                    until = UNTIL[waits["held_for"]].format("its recipient")
                    failure = (observation.code, f"the message was not typed yet: it waits until {until}, at the latest until "
                                                 f"{waits['held_until']}")
            lines = note_prefix(data, (f"{observation.message_id}\t{observation.receipt_observation}\t"
                                       f"{observation.integrity_verdict}",),
                                args.message_id, observation.message_id)
        elif args.public_command == "message.wait":
            observation = wait_for_reply(ctx, message_id, timeout=args.timeout)
            data = {"message_id": observation.message_id,
                    "reply": asdict(observation.reply) if observation.reply else None}
            if observation.code is not None:
                failure = (observation.code, observation.reason or "direct reply is unavailable")
            lines = note_prefix(data, ((f"{observation.message_id}\t{observation.reply.message_id}",)
                                       if observation.reply else ()),
                                args.message_id, observation.message_id)
            if observation.reply:  # the command's own lines first, then the reply
                lines = (*lines, *_reply_lines(observation.reply))
        selected.check(destination.paths.root, package=destination.paths.package, message='active message selection changed during read')
        data.update(selected.provenance)
        if failure is not None:
            raise CommandFailure(*failure, data=data, release_id=release_id,
                                 retryable=failure[0] in {"unavailable", "timeout"})
        return CommandOutput(data, release_id=release_id, lines=lines)
    except CommandFailure:
        raise
    except _MissingHumanIdentity as exc:
        raise CommandFailure("unavailable", "local operator identity is not recorded; message reads do not register it",
                             release_id=release_id) from exc
    except OperationContextUnavailableError as exc:
        raise CommandFailure("unavailable", "message identity registry is unavailable",
                             retryable=True, release_id=release_id) from exc
    except OperationContextError as exc:
        raise CommandFailure("conflict", "generated message caller context conflicts with active scope",
                             release_id=release_id) from exc
    except MessageQueryError as exc:
        raise CommandFailure(exc.code, str(exc), retryable=exc.retryable, hint=exc.hint,
                             release_id=release_id) from exc
    except BotNotFoundError as exc:
        raise CommandFailure("conflict", "generated bot origin is not in the active fleet",
                             release_id=release_id) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid message root or fleet selector",
                             release_id=release_id) from exc
    except ActivationError as exc:
        message = str(exc)
        if "executing package differ" in message or "selected release differ" in message:
            raise CommandFailure("release_mismatch", "selected release differs from this CLI") from exc
        if "unavailable" in message:
            raise CommandFailure("unavailable", "active message scope is unavailable",
                                 retryable=True, release_id=release_id) from exc
        raise CommandFailure("conflict", "active message scope is incomplete",
                             release_id=release_id) from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected release is unavailable or mismatched") from exc
    except PlanError as exc:
        raise CommandFailure("conflict", "active message configuration is incomplete",
                             release_id=release_id) from exc
    except (PendingMigrationError, DowngradeError, OSError, sqlite3.Error) as exc:
        raise CommandFailure("unavailable", "Plane message storage is unavailable",
                             retryable=True, release_id=release_id) from exc
    except ValueError as exc:
        raise CommandFailure("invalid_argument", "invalid generated message selector",
                             release_id=release_id) from exc


def dispatch(args) -> CommandOutput:
    return _read(args)
