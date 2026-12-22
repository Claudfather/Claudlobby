### Fixed — a stop, start or restart reads again when the bot's service moves under it (#3646)

On macOS, `bot stop`, `bot start` and `bot restart` could refuse with "declared launchd activity changed during
inventory", with nothing stopped or started, when the bot's launchd job started or exited while the command was
still reading. That movement is now reported as a catalog change, as it already was on Linux, and each command
reads again for up to the 30 seconds a stop already allows a session to exit. Only a complete read passes. A
service that never holds still, and every other fault, is refused with the same words as before.
