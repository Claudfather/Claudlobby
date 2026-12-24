### Fixed — a bot's start prompt is used exactly as written

- `startup_prompt` in a team's file now reaches the bot word for word, with `$`, backticks, quotes,
  accents and dashes as they were typed. A line break becomes a space, because the prompt is sent as
  one line. A prompt that counted on `$NAME` being filled in now shows it as written; use the
  placeholders, such as `{{ bot_name }}`, instead.
- `CLAUDLOBBY_NATIVE_DIR` can no longer be set in a bot's `env:` or `secret_files:`. Claudlobby sets
  it for every bot. Remove the key if a team's file has it.
