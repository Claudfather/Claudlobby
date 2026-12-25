### Changed — an update waits for every bot before it stops the first one

An update stopped the bots one by one and waited for each at its turn. One busy bot kept those that were already stopped away for as long as its turn took, and when it did not finish in time, the update ended with part of the bots down. Now the update first waits until every bot is idle, up to 30 minutes, and only then stops the first one.

- When a bot is at work, each team's lead is told once that the restart is near, and once more if the update gives up before it stops anything.
- When the wait runs out, no bot was stopped and no timer touched. The alert and `claudlobby host update status` say which bots were still at work, and what helps: look at the bot's pane, or stop it with `claudlobby bot stop NAME`. An ordinary update closes itself, so timers and bots start as usual, and `claudlobby host update apply` starts again. An added team or bot and a projects change stay open for `claudlobby host update continue`, and so does an update during whose wait a bot's session went down. If the computer goes down in between, the next `apply` or `continue` closes the update, so that the bots can start.
- A bot whose session can't be read now ends the update before the first stop, in the same way.

The update that installs this change still stops the bots one by one, because the version before it does the stopping. The next one does not.
