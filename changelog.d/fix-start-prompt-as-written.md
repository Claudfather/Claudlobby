### Fixed — a bot's start prompt is used exactly as written

- `startup_prompt` in a team's file now reaches the bot word for word, with every character as
  it was typed, accents and dashes too. A line break becomes a space, because the prompt is sent as
  one line. A prompt that counted on `$NAME` being filled in now shows it as written; use the
  placeholders, such as `{{ bot_name }}`, instead.
- `CLAUDLOBBY_NATIVE_DIR` can no longer be set in a bot's `env:` or `secret_files:`. Claudlobby sets
  it for every bot. Remove the key if a team's file has it.
- A section under `briefing.sections` follows the same naming rule as a slot: letters, digits and `_`, with no digit first.
  An update refuses any other name and says which one.
