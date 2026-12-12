"""Operations and input constraints shared by both ends of operator stdio."""

from pathlib import Path
import re

from .command_result import CommandFailure
from .operation_context import is_generated_caller
from .request_ids import canonical_request_id


MESSAGE_OPERATIONS = ("message.send", "request.show")
OPERATIONS = ("identity", "fleet.list", "bot.list", *MESSAGE_OPERATIONS)
INPUT_LIMIT = 512 * 1024
OUTPUT_LIMIT = 1024 * 1024


def require_operator():
    if is_generated_caller():
        raise CommandFailure("conflict", "remote operations require an operator shell")


def validate_params(command, params):
    if command in MESSAGE_OPERATIONS:
        return validate_message(command, params)
    if isinstance(params, dict):
        if command == "identity" and not params:
            return
        fleet = params.get("fleet")
        if fleet is None or (isinstance(fleet, str) and fleet.strip() and fleet.isprintable()
                             and Path(fleet).name == fleet and fleet not in (".", "..")):
            if command == "fleet.list" and params.keys() == {"fleet"}:
                return
            if (command == "bot.list" and params.keys() == {"fleet", "running"}
                    and isinstance(params["running"], bool)):
                return
    raise CommandFailure("invalid_argument", "unsupported remote operation or scope")


def recipient_alias(fleet, bot):
    if not all(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value)
               for value in (fleet, bot)):
        raise CommandFailure("invalid_argument", "select one fleet and one bot")
    return f"bot:{fleet}/{bot}"


def validate_message(command, params):
    """The destination accepts inline text only. No files, caller settings or retries."""
    if not isinstance(params, dict):
        raise CommandFailure("invalid_argument", "invalid message parameters")
    canonical_request_id(params.get("request_id"))
    fleet = params.get("fleet")
    if not isinstance(fleet, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", fleet):
        raise CommandFailure("invalid_argument", "select one fleet")
    if command == "message.send":
        if (params.keys() == {"request_id", "fleet", "to", "text", "kind", "replay_only"}
                and isinstance(params["replay_only"], bool)
                and params["kind"] in ("question", "notice", "chat")
                and isinstance(params["text"], str)):
            recipient_alias(fleet, params["to"])
            return
    elif command == "request.show" and params.keys() == {"request_id", "fleet", "recipient"}:
        peer = params["recipient"]
        if peer is None or isinstance(peer, str) and peer == recipient_alias(fleet, peer.split("/")[-1]):
            return
    raise CommandFailure("invalid_argument", "invalid operator message parameters")
