### Changed — `fleet stop` lets every bot finish its step, the lead last

`fleet stop` no longer cuts a team off in the middle of its work. Each bot stops when its step has ended, as with
`bot stop`, and the lead goes last: it keeps working and taking messages until its team is down, so their last reports
reach it. One bot that is busy, or can't stop, holds up only the lead. The answer has a row for each bot: stopped, or
stopping and what it waits for.

- `fleet stop --now` stops them all at once, as a plain `fleet stop` did until now. Use it wherever the team must be
  down when the command returns.
- `fleet stop --cancel` takes back every stop in the team that still waits, also one that was pressed for a single bot,
  and names each bot. It starts none of those that are down: `fleet start` does.
- With `--workers` each of them leaves the lead running. A lead can't hurry or take back a stop that a person asked for.
- A bot that is started, kept running or added while its team stops keeps the lead running too. The answer to that start
  or cancel says so.
- An update doesn't bring back a bot that was asked to stop before the update got to starting it again, however long the
  update takes.
- `presence` has a new `stopping_waits_for`, `team`, for a lead that stops after its team.
- When a bot did not come back after an update, `host update continue` now accepts that a person has stopped it since.
  Before, the update kept reporting the bot, and no later update could start. The same holds for a bot that was asked to
  stop during the update and that somebody has started since.
