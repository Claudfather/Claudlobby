### Changed — A start sees that its bot is ready within half a second

- `bot start`, `bot restart`, `fleet start`, `fleet restart` and an update looked for a bot's ready line every three seconds. They now look twice a second, so each bot is reported as started up to three seconds sooner, with a channel or without one.
- The time a start waits before it gives up is now counted to the second it was given, plus the time its looks take. Before, a number that three does not divide was rounded up to the next one that it does: 7 seconds waited 9.
- Only the read of the bot's log runs twice a second. The two looks that start other programs (whether the bot's token is there, whether a first-use screen stands) run every three seconds, as before, and once more when the wait ends at its limit.
