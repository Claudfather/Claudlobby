"""``fleet add``: plan, then start, one more team on a computer already in use."""

from __future__ import annotations

from pathlib import Path

from ..command_result import CommandFailure, CommandOutput


def restart_lines(plan):
    if plan["restart"]:
        yield "Every running bot on this computer finishes its step, stops and starts again:"
        for name in plan["restart"]:
            yield f"  {name}"
    for name in plan["stopping"]:
        yield f"  {name} (asked to stop: it stays down)"
    if plan["stopped"]:
        yield f"Stopped now, and stays stopped: {', '.join(plan['stopped'])}"


def _lines(plan):
    yield f"Team {plan['team']}, led by {plan['lead']}."
    if plan["mission"]:
        yield f"Mission: {' '.join(plan['mission'].split())}"
    for bot in plan["bots"]:
        yield f"  {bot['name']}: {', '.join(bot['expertise'])}"
    if plan["uses"]:
        yield f"Already in {Path(plan['path']).parent}, and used by the team: {', '.join(plan['uses'])}"
    yield from restart_lines(plan)


def fleet_add(args) -> CommandOutput:
    from ..team_add import plan_team, start_team
    if args.seed or args.fleet:
        raise CommandFailure("invalid_argument", "invalid argument: fleet add takes the team's name from its file")
    return add(args, "team", plan_team, start_team, _lines)


def add(args, what, plan_it, start_it, shown_as) -> CommandOutput:
    """Plan, or with ``--start`` start, the ``what`` (team or bot) that ``--config`` describes."""
    from ..git_update import UpdateError, _redacted
    from ..standalone.resources import get_resources
    from ..team_add import TeamAddRefused
    from .operator_context import require_operator_context
    from .setup import _root

    root = _root(args)
    require_operator_context(root)
    package = get_resources()
    if package.installation is None or package.installation.data_root != root:
        command = "fleet add" if what == "team" else "bot add"
        raise CommandFailure("release_mismatch", f"{command} requires this data root's managed Git CLI")
    source = Path(args.config).expanduser()
    if source.is_symlink() or not source.is_file():
        raise CommandFailure("not_found", f"the {what} file must be a regular file")
    content = source.read_bytes()
    try:
        plan = plan_it(package, content) if args.start is None else start_it(package, content, args.start)
    except TeamAddRefused as exc:
        shown = ", ".join(exc.files[:5]) + (f" and {len(exc.files) - 5} more" if len(exc.files) > 5 else "")
        raise CommandFailure("conflict", str(exc), hint=f"what isn't live: {shown}" if shown else None,
                             data={"reason": exc.code, "names": list(exc.names), "files": list(exc.files)}) from exc
    except (UpdateError, OSError, ValueError, RuntimeError) as exc:
        raise CommandFailure("conflict", f"The {what} was not started: {_redacted(str(exc))[:500]}") from exc
    if args.start is None:
        lines = (*shown_as(plan), f"Nothing has started. To start it, add: --start {plan['review']}")
    else:
        lines = (*shown_as(plan), "Started. Follow it with host update status.")
    return CommandOutput(plan, None, lines)
