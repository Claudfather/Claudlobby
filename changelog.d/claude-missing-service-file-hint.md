### Fixed — the bot installers say what brings a missing service file back

When a bot's own service file was missing, `install-bot.sh` and `install-bot-systemd.sh` named `claudlobby host update apply`. That command, `claudlobby config apply` and `claudlobby update` all refuse while the file is missing. The scripts now say so and name the copy in the service manager's folder, or a backup. When `claudlobby config diff` names `bot.conf` instead, `claudlobby config apply` is the way. What the scripts do hasn't changed.
