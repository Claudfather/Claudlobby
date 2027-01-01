### Changed — A start sees that its bot is ready within half a second

- `bot start`, `bot restart`, `fleet start`, `fleet restart` and an update looked for a bot's ready line every three seconds. They now look twice a second, so each bot is reported as started up to three seconds sooner, with a channel or without one.
- The time a start waits before it gives up is now exactly the number of seconds it was given. Before, a number that three does not divide was rounded up to the next one that it does: 7 seconds waited 9.
