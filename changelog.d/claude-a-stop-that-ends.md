### Fixed — a stop ends although other Claude sessions wait for their person

`bot stop`, `fleet stop` and an update wait until a bot has nothing running. They read that from the line under the bot's box, where Claude Code counts what still runs, such as "1 shell". On a computer where background sessions of the same login wait for their person, Claude Code also shows "← 1 agent" there, on every bot. That was taken for the bot's own work, so a stop never ended, although `--now` worked. The item with the arrow no longer counts. "1 shell", "2 background tasks" and "1 agent" without the arrow still do.

### Fixed — on a Mac a stop no longer reads as failed while the bot is just going down

After a stop, one look says whether the bot's session is gone. On Linux the stop first waits for the bot's processes to end; a Mac can't do that, so the look could come too early. `fleet stop --now` then answered "not every bot is down" about a bot that was down a moment later. The stop now looks again for up to 5 seconds. A session that is still there after that is reported as before.
