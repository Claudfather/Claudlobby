### Changed — a status reads the heartbeats it shows, not every one on record

`fleet status` and `bot status BOT` show each bot's busy share of the last 24 hours and since when it has been idle or working. For that they read every heartbeat still on record, up to 30 days for each bot, and then dropped the older ones.

Now they read the last day, and the seven days only of a bot whose present state is older than that day. `fleet utilization` and the utilization read of the local plane reader still show seven days, and no longer read what was recorded before them. All of these start at a place in the record instead of at its oldest heartbeat, with one day to spare.

The answers stay the same, also for a heartbeat that was recorded late, and after a start with an old clock that the network corrected a little later. Only a computer that kept recording for about a day or longer with a clock more than a day behind, or whose clock jumped back several times, can miss samples at the far end of the window. Then a busy share counts fewer of them, or "since" is later than it was. Nothing in Claudlobby decides by either of the two.

No new index, setting or field.
