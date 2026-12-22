### Added — presence says which bots are in the middle of a step

Each bot in the `presence` read has a new field, `step`: `running`, `none` or `cant_tell`. It comes from the marks
the bot's own hooks leave as a step begins and ends, so it is right at that moment, where `presence` follows a
heartbeat that can be minutes old. A page can use it to say what a stop would interrupt. `none` needs a step that is
known to have ended with nothing after it; anything less is `cant_tell`. A command left running in the background is
not counted.
