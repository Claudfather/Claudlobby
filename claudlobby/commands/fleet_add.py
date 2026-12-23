"""``fleet add``: plan, then start, one more team on a computer already in use."""

from __future__ import annotations

from pathlib import Path

from ..command_result import CommandFailure, CommandOutput


def _lines(plan):
    yield f"Team {plan['team']}, led by {plan['lead']}."
    if plan["mission"]:
        yield f"Mission: {' '.join(plan['mission'].split())}"
    for bot in plan["bots"]:
        yield f"  {bot['name']}: {', '.join(bot['expertise'])}"
    if plan["restart"]:
        yield "Every running bot on this computer finishes its step, stops and starts again:"
        for name in plan["restart"]:
            yield f"  {name}" + (" (asked to stop: it stops again once it is back)" if name in plan["stopping"] else "")
        yield "A bot that is stopped now stays stopped."


def fleet_add(args) -> CommandOutput:
    from ..git_update import UpdateError, _redacted
    from ..resources import get_resources
    from ..team_add import TeamAddRefused, plan_team, start_team
    from .operator_context import require_operator_context
    from .setup import _root

    root = _root(args)
    require_operator_context(root)
    if args.seed or args.fleet:
        raise CommandFailure("invalid_argument", "invalid argument: fleet add takes the team's name from its file")
    package = get_resources()
    if package.installation is None or package.installation.data_root != root:
        raise CommandFailure("release_mismatch", "fleet add requires this data root's managed Git CLI")
    source = Path(args.config).expanduser()
    if source.is_symlink() or not source.is_file():
        raise CommandFailure("not_found", "the team file must be a regular file")
    content = source.read_bytes()
    try:
        plan = plan_team(package, content) if args.start is None else start_team(package, content, args.start)
    except TeamAddRefused as exc:
        shown = ", ".join(exc.files[:5]) + (f" and {len(exc.files) - 5} more" if len(exc.files) > 5 else "")
        raise CommandFailure("conflict", str(exc), hint=f"what isn't live: {shown}" if shown else None,
                             data={"reason": exc.code, "names": list(exc.names), "files": list(exc.files)}) from exc
    except (UpdateError, OSError, ValueError, RuntimeError) as exc:
        raise CommandFailure("conflict", f"The team was not started: {_redacted(str(exc))[:500]}") from exc
    if args.start is None:
        lines = (*_lines(plan), f"Nothing has started. To start it, add: --start {plan['review']}")
    else:
        lines = (*_lines(plan), "Started. Follow it with host update status.")
    return CommandOutput(plan, None, lines)
