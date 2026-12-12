"""Operations and input constraints shared by both ends of operator stdio."""

from pathlib import Path

from .command_result import CommandFailure
from .operation_context import is_generated_caller


OPERATIONS = ("identity", "fleet.list", "bot.list")
INPUT_LIMIT = 512 * 1024
OUTPUT_LIMIT = 1024 * 1024


def require_operator():
    if is_generated_caller():
        raise CommandFailure("conflict", "remote operations require an operator shell")


def validate_params(command, params):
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
