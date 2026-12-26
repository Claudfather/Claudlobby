### Added — a fresh restart says first whether the new session will read the saved handoff (#1638)

`claudlobby bot restart BOT --fresh` now says, while the old session still runs, what the new one will find: that it will be told to read the saved handoff and how old that is, or that it starts with nothing, and why (the handoff is too old, no command can read it, or there is none). Before, the answer pointed to a line in the bot's `startup.log`, written after the old session was gone.

The line comes on stderr before the stop and again in the answer; in the JSON it is `saved_handoff` and `saved_handoff_age_s`. A bot that restarts itself gets it in the answer to its request, and `bot start BOT --fresh` has it in its answer too. The command asks the same rule that the start follows, by the settings of the bot that is restarted. It only tells: nothing is refused that was not refused before, and when it cannot be checked, the command says that and the restart goes on.

### Fixed — a bot that restarts itself is told that its restart is requested

Without `--json`, the answer to a bot's own `bot restart` read "the stop was taken back; it keeps running", although the restart was on its way. Now it says that the restart is requested, with the request's ID and the log that tells how it ended. The JSON was right before.

### Fixed — a connector change says when a restart it asked for was not recorded (#1583)

`bot restart` says so when the record of who asked for the restart did not land. `connector keys set` and `connector keys remove` restart a bot through the same code and kept quiet about it; now their answer says it too, for each such bot.
