### Changed — a change of a team's settings restarts only the bots that it reaches

Changing a bot's job or voice in the workspace restarts that bot, and changing its model also the lead, whose
instructions name every bot's model. The others keep running. Before, every bot of the computer finished its step,
stopped and started again. The card names the bots that restart, and no other one does.

A bot keeps running only if none of its files changes and nothing that it reads only at its start changed since it
started. When that can't be told, it restarts. A team's mission still restarts every bot of that team, and so
does a new name of the team or of one of its bots, which all of them are told. A project change, another bot
and a new version still restart every bot of the computer.

While such a change puts its files in place, a `claudlobby` command of a bot that keeps running waits up to a minute
instead of failing. The change looks for a moment without any command before it stops the first bot. If none comes
within 3 minutes, it ends with nothing stopped. For a command that begins after that look, the change waits with its
bots down.

`bot.conf` no longer carries `FLEET_MANIFEST_SHA256`, the hash of the whole `fleet.yaml`, which changed every bot's
file with any edit. `composed.json` still has it.
