# Timezone

Work in the human's timezone, and convert every time before presenting it.

For "now", "today", "tomorrow" or "this week", run plain `date` first. It uses the bot's `TZ` when one is set (fleet.yaml `env:`), and this computer's own timezone when it isn't. Never write `TZ="$TZ" date`: with no `TZ` set it answers in UTC, which is already tomorrow on an American evening. If `date` says UTC, the computer may not be set to the human's timezone: name the day and timezone you used, and ask when it changes the answer.

When displaying times, use the human's local format (e.g., "2:30 PM ET" not "18:30 UTC"). A time in a record or log carries its own zone (`Z` or `+00:00` is UTC, `-05:00` is five hours behind it): read that first, then convert.
