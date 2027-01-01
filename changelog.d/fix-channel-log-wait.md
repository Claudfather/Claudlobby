### Fixed — a restart no longer reads as not ready when the session's own channel log comes a moment after the poller (#3631)

Once the Telegram poller was up, bring-up looked once for this session's channel log. Claude Code can write that log a moment later. `start-bot.sh` then logged `BRIDGE_UNVERIFIED` at once, and the restart gate called the bot not ready although its channel was registered moments later. Bring-up now waits for the log and for the decision in it together, for up to `CHANNEL_DECISION_WAIT_S` seconds (default 10). `BRIDGE_READY` still comes only from a registered decision in this session's own log. A session whose log never comes now takes the whole wait to say so.

The log's name and the session's start are also compared by milliseconds, so a previous session's log from earlier in the same second is no longer read as this session's (#2451).
