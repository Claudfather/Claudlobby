### Changed — `bot create` sends a running team to `bot add`

`bot create` wrote a bot into the file of a team that already runs, and the next update then refused it. It now writes nothing there and names the command that works: `--fleet TEAM bot add --config FILE`. For a team that has not started yet it works as before. The `add-bot` skill follows the same two ways.

`fleet add` and `bot add` also refuse while a running bot is signed out of Claude, and name it: a restart would not sign it in.
