### Fixed — who a bot may mention on GitHub always comes from this computer's own lists

A bot writes a name on GitHub without notifying anybody, unless the name is in a team's `github.mention_allowlist` and is not a bot's. The bot names and that allowlist are now always read from this computer's Claudlobby folder, for the GitHub server's tools and for `gh` alike. The guards for vault git, signals, credentials on screen and GitHub mentions start Python without a bot's own Python settings.

A bot's `env:` or `secret_files:` can no longer set `CLAUDLOBBY_ROOT`, which Claudlobby sets itself for every bot, or a key that starts with `GH_MENTION_`. A team whose file has one has to take it out before its next update: until then the update is refused before anything stops, and names the bot and the key.
