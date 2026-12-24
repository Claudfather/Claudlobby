### Added — a bot can carry on by itself after its own compaction

`claudlobby bot compact BOT --request-id UUID --carry-on`, for the bot's own ID: once the compaction is proven, keepalive sends the bot one fixed line, "Your compaction is done. Carry on with your open work." Before, a bot that asked for its compaction in the middle of its work stood idle until somebody wrote to it. On a request that is already pending, such as the one its close made, the flag adds the line to that request.

Without the flag nothing changes. The line is not sent when a turn has begun since the compaction, it goes out at most once per request, and each outcome is an event: `compaction_carry_on_sent`, `compaction_carry_on_skipped` or the critical `compaction_carry_on_failed`. For another bot the flag is refused.

The command's answer now says what follows a request. It still said that nothing acts on one.
