### Changed — `bot stop` lets a bot finish its step first

`bot stop BOT` no longer cuts a bot off in the middle of a step. A bot with nothing running stops at once, as before.
A busy one answers `stopping`, says what it is waiting for, and stops within about a minute of its step ending. That
holds while a turn runs, a message is queued or sits unsent in its box, a command it started is still running, its
conversation is being compacted, or its screen can't be read. There is no time limit.

- `bot stop BOT --now` stops it at once, as a plain stop did until now. Use it wherever the bot must be down when the
  command returns.
- `bot stop BOT --cancel` takes back a stop that is still waiting. So does `bot start BOT`.
- The stop is kept in `state/stop-requests/`, so it survives a closed page and a restarted computer. The every-minute
  job carries it out; `bot stop` says so when that job isn't looking at the bot.
- Nothing restarts, reloads or prompts a bot that is stopping, new messages, handoffs and compactions for it
  are refused, and a stop pressed while a start or a restart is on its way wins, for a whole team's start too.
- `bot status` and `fleet status` show a stop that waits: who asked, since when, what it waits for, and whether the
  every-minute job has stopped looking at the bot. They say so too when that stop can't be read.
- `presence` carries `stopping` (`waiting` or `unreadable`), `stopping_since`, `stopping_by`, `stopping_waits_for`,
  `stopping_waits_on` and `stopping_looked_at`.
- A lead may take back a stop that a bot asked for, and never one that a person asked for. Its `--now` doesn't hurry a
  person's plain stop either: that is refused, and says why.

While an update replaces Claudlobby itself every command is refused, as before; a stop pressed then is not recorded.
A step cancelled by hand in the bot's own window still counts as running, so stop that bot with `--now`.
`fleet stop` still stops every bot at once.
