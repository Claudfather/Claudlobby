### Changed — an update stops up to four bots at the same time

An update stopped its bots one after the other. Most of a stop is waiting until the session has ended, so each bot was away for the stops of all bots after it. Now up to four stop at the same time: the teams' leads first, then their bots. As soon as one is down, the next one's turn comes. They still start one after the other.

- When a stop fails, or a person ends the run, no other stop begins. Those under way go on to their end, and `claudlobby host update continue` goes on with the rest.
- A bot that takes up work just before its own stop is waited for, even when it already stands in line for its turn. It keeps one of the four places meanwhile, so the others go on stopping unless four bots are at work at once. If it is a lead, all bots that are not leads wait for it.

The update that installs this change still stops the bots one after the other, because the version before it does the stopping. The next one does not.
