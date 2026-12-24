### Fixed — who a bot may mention on GitHub always comes from this computer's own lists

A bot writes a name on GitHub without notifying anybody, unless the name is in a team's `github.mention_allowlist`. The bot names and that allowlist are now always read from this computer's Claudlobby folder, for the GitHub server's tools and for `gh` alike. A bot's `env:` or `secret_files:` can no longer set a key that starts with `GH_MENTION_`. The check of the team's file names the bot and the key, and says what to use instead.
