"""Read the published directory without inspecting authored files."""

from datetime import datetime, timezone
from time import monotonic

from ..command_result import CommandFailure, CommandOutput
from ..directory import published_directory


def local_data(command, root, fleet, running=False):
    started = monotonic()
    directory = published_directory(root, fleet)
    if command == "bot.list":
        from ..directory_observations import LOCAL_SECONDS, observe_bots
        data = observe_bots(directory, deadline=started + LOCAL_SECONDS)
        if running:
            data["items"] = [row for row in data["items"] if row["session"] == "ready"]
    else:
        items = [{"host": "local", "fleet": c.fleet.name, "display_name": c.fleet.display_name,
                  "manager": c.fleet.manager, "bot_count": len(c.fleet.bots)} for c in directory.contexts]
        directory.check()
        data = {"observed_at": datetime.now(timezone.utc).isoformat(), "items": items}
    return {"directory_version": 1, "source": "committed", **directory.stamp.provenance, **data}


def _lines(command, data):
    if command == "fleet.list":
        lines = ["HOST  FLEET  MANAGER  BOTS"]
        lines.extend("{host}  {fleet}  {manager}  {bot_count}".format(**row) for row in data["items"])
    else:
        lines = ["HOST  FLEET  BOT  ROLE  SESSION  ACTIVITY  LAST HEARTBEAT"]
        for row in data["items"]:
            lines.append("{host}  {fleet}  {bot_id}  {role}  {session}  {activity}  ".format(**row)
                         + (row["last_heartbeat"] or "-"))
        lines.extend(f"Warning: {warning}" for warning in data["warnings"])
        counts = data["coverage"]
        lines.append("{ready} ready, {absent} absent, {unknown} unknown of {declared} bots".format(**counts))
    return tuple(lines)


def render(command, data):
    """Apply the same partial-result policy to local and remote inventories."""
    lines = _lines(command, data)
    if command == "bot.list" and data["coverage"]["unknown"]:
        message = "Incomplete inventory: {unknown} of {declared} sessions could not be observed"
        raise CommandFailure("unavailable", message.format(**data["coverage"]), data=data,
                             retryable=True, partial_lines=lines)
    return CommandOutput(data, lines=lines)


def dispatch(args):
    if args.seed:
        raise CommandFailure("invalid_argument", "use claudlobby --seed config bots for authored bots")
    data = local_data(args.public_command, args.root, args.fleet, args.running)
    return render(args.public_command, data)
