"""Read the published directory without inspecting authored files."""

from datetime import datetime, timezone

from ..command_result import CommandFailure, CommandOutput
from ..directory import published_directory


def local_data(command, root, fleet):
    directory = published_directory(root, fleet)
    items = [{"host": "local", "fleet": c.fleet.name, "manager": c.fleet.manager,
              "bot_count": len(c.fleet.bots)} for c in directory.contexts]
    directory.check()
    return {"directory_version": 1, "source": "committed", **directory.stamp.provenance,
            "observed_at": datetime.now(timezone.utc).isoformat(), "items": items}


def dispatch(args):
    if args.seed:
        raise CommandFailure("invalid_argument", "use claudlobby --seed config bots for authored bots")
    data = local_data(args.public_command, args.root, args.fleet)
    lines = ["HOST  FLEET  MANAGER  BOTS"]
    lines.extend("{host}  {fleet}  {manager}  {bot_count}".format(**row) for row in data["items"])
    return CommandOutput(data, lines=tuple(lines))
