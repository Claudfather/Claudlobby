### Fixed — a stop, start or restart reads again when the bot's service moves under it (#3646)

On macOS, `bot stop`, `bot start` and `bot restart` could refuse with "declared launchd activity changed during
inventory", with nothing stopped or started, when the bot's launchd job started or exited while the command was
still reading. That movement is now reported as a catalog change, as it already was on Linux, and each such read is
taken again for up to 30 seconds. `bot handoff`, `bot interrupt` and `bot compact` on another bot read the same
way. On macOS the operator check and a host update, which already read again on a catalog change, now do so for
this movement too, within their existing limits. Only a complete read passes: a service that never holds still is
still refused, and every other fault is refused at once.
