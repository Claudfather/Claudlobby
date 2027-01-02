"""``bot add``: plan, then start, one more bot in a team already running here."""

from __future__ import annotations

from ..command_result import CommandFailure, CommandOutput
from .fleet_add import add, restart_lines


def _lines(plan):
    import yaml
    yield f"Bot {plan['bot']} joins the team {plan['team']} and reports to {plan['lead']}. Its settings:"
    for line in yaml.safe_dump(plan["entry"], sort_keys=False, allow_unicode=True, width=float("inf")).splitlines():
        yield f"  {line}"
    if "permissions" in plan:
        from ..bot_add import task_limits
        yield task_limits(plan["permissions"])
    if plan["every_command"]:
        yield "Its job lets it run any command on this computer without asking."
    yield from restart_lines(plan)


def bot_add(args) -> CommandOutput:
    from ..bot_add import plan_bot, start_bot
    if args.seed or not args.fleet:
        raise CommandFailure("invalid_argument", "bot add needs the bot's team: claudlobby --fleet TEAM bot add")

    def with_team(call):
        return lambda package, *rest: call(package, args.fleet, *rest)
    return add(args, "bot", with_team(plan_bot), with_team(start_bot), _lines)
