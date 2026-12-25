"""Public commands for the selected team or member mission."""
import json
from pathlib import Path

from yaml import YAMLError

from .. import mission_edit
from ..standalone import resources
from ..command_result import CommandFailure, CommandOutput
from .operator_context import require_operator_context


def dispatch(args):
    package = resources.get_resources()
    if (not args.fleet or args.seed or package.installation is None or
            args.root and Path(args.root).resolve() != package.installation.data_root):
        raise CommandFailure("invalid_argument", "select a launched --fleet in its managed installation")
    write_target = getattr(args, "target", None) or mission_edit.ENGINEER
    try:
        if args.action == "status":
            value = mission_edit.mission_status(package, args.fleet, args.request_id)
        elif args.action == "read":
            value = mission_edit.read_mission(package, args.fleet, args.target)
        elif args.action == "history":
            value = mission_edit.mission_history(package, args.fleet, args.target)
        elif args.action == "preview":
            value = mission_edit.preview_mission(package, args.fleet, args.mission,
                                                 earlier=args.earlier, target=write_target)
        else:
            require_operator_context(package.installation.data_root)
            value = mission_edit.recompose_mission(package, args.fleet, args.mission, args.request_id, args.review,
                                                  earlier=args.earlier, target=write_target)
    except mission_edit.MissionError as exc:
        raise CommandFailure("conflict", str(exc)) from exc
    except (OSError, ValueError, RuntimeError, YAMLError) as exc:
        raise CommandFailure("unavailable", "the host could not complete this operation",
                             hint="inspect the original request with config mission status") from exc
    return CommandOutput(value, lines=(json.dumps(value, ensure_ascii=False, indent=2),))
