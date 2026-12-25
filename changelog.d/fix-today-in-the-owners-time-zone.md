### Fixed — Bots no longer take tomorrow for today in the evening

Every bot was told to read the day with `TZ="$TZ" date`. With no `TZ` set for the bot, that command answers in UTC, so on an American evening "today" was already tomorrow. The shared `timezone` text now names plain `date`, which uses the bot's `TZ` when one is set and the computer's own timezone when it isn't. A lead's note about a quota reset now gives the time in the human's timezone too.
