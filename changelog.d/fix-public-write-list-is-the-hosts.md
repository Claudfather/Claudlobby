### Fixed — the public-write guard always reads this computer's own list

The words to keep out of public places are in one file on the computer, `~/.config/claudlobby/public-write-terms`. The guard now reads that file and no other, and keeps what it remembers about repositories in this computer's Claudlobby folder. A team's file that tries to set either place (a bot's `env:` or `secret_files:` with a key that starts with `PUBLIC_WRITE_GUARD_`, or with `HOME` or `CLAUDLOBBY_ROOT` for a bot that has the guard) is refused when it is checked, with the bot, the key and what to do: remove the key.
