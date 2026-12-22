### Added — presence says which bots are in the middle of a step

Each bot in the `presence` read has a new field, `step`: `running`, `none` or `cant_tell`. It comes from the marks the
bot's own hooks leave as a step begins and ends, and the live poll's look at its screen, where `presence` follows a
heartbeat that can be minutes old. A page can use it to say what a stop would interrupt. `none` needs a step marked
ended and a later screen that shows an empty box and no step running, or a stop on record. With no open step marked,
anything less is `cant_tell`. A command or a helper left running in the background is not counted. No command prints the
field yet.
